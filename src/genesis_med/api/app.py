import re
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Protocol, runtime_checkable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from genesis_med.eval.entitlement import SlotState
from genesis_med.evidence import EvidenceError, ReleaseRecord, RunSnapshot, RunSpec
from genesis_med.holdout_service import Allocation
from genesis_med.orchestrator import OrchestrationError, WorkflowGraph, WorkflowProjection
from genesis_med.policy import CASConflictError, StoreError, TransitionDeniedError
from genesis_med.schemas import (
    DomainModel,
    Phase,
    ResearchPlan,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)
from genesis_med.schemas.models import Arm
from genesis_med.validator.policy import Policy, public_content

type CohortID = Literal["dev-01", "dev-02", "dev-03"]
type ProviderMode = Literal["scripted", "live"]


class RunRequest(DomainModel):
    question: Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]
    cohort_id: CohortID = "dev-01"
    arm: Arm = "C"
    provider_mode: ProviderMode = "scripted"


class Authorization(DomainModel):
    expected_version: Annotated[int, Field(ge=0)]


class PreparedRun(DomainModel):
    run: RunSpec
    cohort_id: CohortID
    arm: Arm
    provider_mode: ProviderMode


class ExecutionUnavailableError(RuntimeError):
    def __init__(self, code: str = "executor-unavailable") -> None:
        self.code = code
        super().__init__(code)


class ExecutionCompletion(DomainModel):
    run_id: str
    namespace: str
    action: Literal["executed"]
    terminal_state: Literal["terminal_ok"]
    workflow_state: WorkflowState


class RunExecutor(Protocol):
    def prepare(self, request: RunRequest) -> PreparedRun: ...

    def execute(self, run_id: str) -> ExecutionCompletion | None: ...


class _TerminalSlot(Protocol):
    @property
    def state(self) -> SlotState: ...


class _TerminalStore(Protocol):
    def read(self, allocation: Allocation) -> _TerminalSlot: ...


class _TerminalRunner(Protocol):
    @property
    def store(self) -> _TerminalStore: ...

    def allocation_for(self, run_id: str) -> Allocation: ...

    def execute(self, allocation: Allocation, *, resume: bool = False) -> DomainModel: ...


@runtime_checkable
class _BenchmarkHost(RunExecutor, Protocol):
    @property
    def runner(self) -> _TerminalRunner: ...


@dataclass(frozen=True, slots=True)
class APIConfig:
    catalog_path: Path
    graphs: Mapping[str, WorkflowGraph]
    policy: Policy


class RunEntry(DomainModel):
    run_id: str
    namespace: str
    cohort_id: CohortID
    arm: Arm
    provider_mode: ProviderMode


class RunView(DomainModel):
    run_id: str
    namespace: str
    mode: Literal["LIVE", "PERSISTED", "REPLAY"] = "PERSISTED"
    cohort_id: CohortID
    arm: Arm
    provider_mode: ProviderMode
    state: WorkflowState
    completed_phases: tuple[Phase, ...]
    plan: ResearchPlan
    release: ReleaseRecord | None


@dataclass(frozen=True, slots=True)
class RunAccess:
    entry: RunEntry
    graph: WorkflowGraph
    snapshot: RunSnapshot
    projection: WorkflowProjection

    def view(self) -> RunView:
        view = RunView(run_id=self.entry.run_id, namespace=self.entry.namespace,
                       cohort_id=self.entry.cohort_id,
                       arm=self.entry.arm, provider_mode=self.entry.provider_mode,
                       state=self.projection.state,
                       completed_phases=self.projection.completed_phases,
                       plan=self.snapshot.run.plan, release=self.snapshot.release)
        public_content(view.model_dump_json().encode())
        return view


def failure(code: str, status: int = 503, access: RunAccess | None = None) -> HTTPException:
    return HTTPException(status, detail={"code": code, **(
        access.view().model_dump(mode="json") if access is not None else {})})


def check_id(run_id: str) -> None:
    if len(run_id) > 256 or re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", run_id) is None:
        raise failure("invalid-run-id", 422)


@dataclass(frozen=True, slots=True)
class API:
    config: APIConfig | None
    executor: RunExecutor | None

    def configured(self) -> APIConfig:
        if self.config is None:
            raise failure("executor-unavailable")
        return self.config

    def execution(self) -> RunExecutor:
        if self.executor is None:
            raise failure("executor-unavailable")
        return self.executor

    def entries(self) -> tuple[RunEntry, ...]:
        with closing(sqlite3.connect(self.configured().catalog_path, timeout=5.0)) as db:
            return tuple(RunEntry.model_validate_json(row[0]) for row in
                         db.execute("SELECT body FROM api_runs ORDER BY run_id").fetchall())

    def read(self, run_id: str) -> RunAccess:
        check_id(run_id)
        config = self.configured()
        with closing(sqlite3.connect(config.catalog_path, timeout=5.0)) as db:
            row = db.execute("SELECT body FROM api_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise failure("run-not-found", 404)
        entry = RunEntry.model_validate_json(row[0])
        graph = config.graphs.get(entry.namespace)
        if graph is None:
            raise failure("run-not-found", 404)
        projection, snapshot = graph.read_status(run_id), graph.stores.evidence.snapshot(run_id)
        if snapshot.run.namespace != entry.namespace or projection.state != snapshot.state:
            raise failure("projection-inconsistent")
        public_content(snapshot.model_dump_json().encode())
        return RunAccess(entry, graph, snapshot, projection)

    def verify_terminal_result(self, run_id: str) -> bool:
        executor = self.executor
        if not isinstance(executor, _BenchmarkHost):
            return True
        runner = executor.runner
        allocation = runner.allocation_for(run_id)
        slot = runner.store.read(allocation)
        if slot.state not in (SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL):
            return True
        from genesis_med.eval.benchmark import BenchmarkRefusedError

        try:
            runner.execute(allocation, resume=True)
        except BenchmarkRefusedError as error:
            if error.code == "result-provenance-invalid":
                return False
            raise failure(error.code) from error
        return True

    def create(self, request: RunRequest) -> RunAccess:
        executor, config = self.execution(), self.configured()
        if config.policy.check_request(request.question):
            raise failure("policy-denied", 422)
        prepared = executor.prepare(request)
        spec = prepared.run
        check_id(spec.run_id)
        graph = config.graphs.get(spec.namespace)
        if (graph is None or prepared.cohort_id != request.cohort_id or
                prepared.arm != request.arm or prepared.provider_mode != request.provider_mode or
                spec.request != request.question or spec.plan.question != request.question):
            raise failure("executor-binding-mismatch")
        graph.create(spec)
        entry = RunEntry(run_id=spec.run_id, namespace=spec.namespace,
                         cohort_id=prepared.cohort_id, arm=prepared.arm,
                         provider_mode=prepared.provider_mode)
        with closing(sqlite3.connect(config.catalog_path, timeout=5.0)) as db, db:
            db.execute("INSERT INTO api_runs VALUES(?,?)", (entry.run_id, entry.model_dump_json()))
        return self.read(entry.run_id)

    def authorize(self, run_id: str, authorization: Authorization) -> RunAccess:
        executor, access = self.execution(), self.read(run_id)
        access.graph.resume(run_id, authorization.expected_version)
        try:
            completion = executor.execute(run_id)
        except (RuntimeError, OSError) as error:
            current = self.read(run_id)
            if current.snapshot.release is None and current.projection.state.status in (
                WorkflowStatus.ACTIVE, WorkflowStatus.WAITING, WorkflowStatus.HALTED,
            ):
                state = current.projection.state
                current.graph.transition(TransitionEvent(run_id=run_id,
                    expected_version=state.version, phase=state.phase,
                    status=WorkflowStatus.FAILED, reason="executor-failed"))
            raise failure("executor-failed", access=self.read(run_id)) from error
        current = self.read(run_id)
        if current.projection.state.status is WorkflowStatus.ACTIVE:
            state = current.projection.state
            current.graph.transition(TransitionEvent(run_id=run_id, expected_version=state.version,
                phase=state.phase, status=WorkflowStatus.FAILED, reason="executor-incomplete"))
            raise failure("executor-incomplete", access=self.read(run_id))
        state = current.projection.state
        fixed_completion = (
            isinstance(completion, ExecutionCompletion)
            and completion.run_id == run_id == state.run_id
            and completion.namespace == current.entry.namespace
            and completion.action == "executed" and completion.terminal_state == "terminal_ok"
            and completion.workflow_state == state and current.entry.arm == "A"
            and state.status is WorkflowStatus.HALTED and state.phase is Phase.AUTHORIZE
            and state.version == 5 and state.reason == "fixed-pipeline-completed"
            and state.registry is None and not current.projection.completed_phases
        )
        if state.status is not WorkflowStatus.COMPLETED and not fixed_completion:
            raise failure("execution-stopped", 409, current)
        return current


def create_app(config: APIConfig | None = None, *, executor: RunExecutor | None = None) -> FastAPI:
    from .routes import router

    if config is not None:
        with closing(sqlite3.connect(config.catalog_path, timeout=5.0)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS api_runs (run_id TEXT PRIMARY KEY, "
                       "body TEXT NOT NULL CHECK(json_valid(body)))")
            for operation in ("UPDATE", "DELETE"):
                db.execute(f"CREATE TRIGGER IF NOT EXISTS api_runs_{operation.lower()} "
                           f"BEFORE {operation} ON api_runs BEGIN "
                           "SELECT RAISE(ABORT,'append-only'); END")
    app = FastAPI(title="GENESIS MED research API")

    @app.exception_handler(ExecutionUnavailableError)
    async def unavailable(request: Request, error: ExecutionUnavailableError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": {"code": error.code}})

    @app.exception_handler(CASConflictError)
    @app.exception_handler(TransitionDeniedError)
    async def conflict(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": {"code": "transition-conflict"}})

    @app.exception_handler(EvidenceError)
    @app.exception_handler(OrchestrationError)
    @app.exception_handler(StoreError)
    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(ValidationError)
    async def store_failure(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": {"code": "evidence-unavailable"}})

    app.include_router(router(API(config, executor)))
    return app
