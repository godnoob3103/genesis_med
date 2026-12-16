import hashlib
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Barrier, Event

import pytest
from pydantic import ValidationError

from genesis_med.evidence import (
    ArtifactValue,
    RunSnapshot,
    RunSpec,
    ToolOutput,
    ToolRun,
    WriterGrant,
)
from genesis_med.evidence.store import EvidenceStore
from genesis_med.orchestrator import (
    OrchestrationError,
    PhaseAction,
    PhaseCompleted,
    PhaseStopped,
    WorkflowGraph,
    WorkflowStores,
)
from genesis_med.policy import (
    CASConflictError,
    SQLiteWorkflowStore,
    StoreError,
    TransitionDeniedError,
)
from genesis_med.schemas import (
    ArtifactRef,
    CandidateRegistry,
    Contrast,
    Phase,
    ResearchPlan,
    RunBudget,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)


def ref(path: Path, root: Path) -> ArtifactRef:
    return ArtifactRef(path=path.relative_to(root).as_posix(),
                       sha256=hashlib.sha256(path.read_bytes()).hexdigest())


@dataclass(frozen=True, slots=True)
class ScriptedHandler:
    stop_at: Phase | None = None
    stop_status: WorkflowStatus = WorkflowStatus.WAITING
    tool_exit: int = 0

    def __call__(self, snapshot: RunSnapshot) -> PhaseAction:
        state, root = snapshot.state, snapshot.run.workspace
        if state.phase is self.stop_at:
            return PhaseStopped.model_validate({"status": self.stop_status,
                                                "reason": "fixture-stop"})
        path = root / f"{state.phase.name}.json"
        value = (tuple(Phase).index(state.phase) + 1) / 10
        with path.open("x", encoding="utf-8") as output:
            output.write(ToolOutput(values=(ArtifactValue(field="fixture_value", value=value),
                                           )).model_dump_json())
        log = root / f"{state.phase.name}.log"
        log.write_text("SUCCESS fixture arithmetic\n", encoding="utf-8")
        tool = ToolRun(tool_run_id=state.phase.name, tool_name="scripted-arithmetic",
                       phase=state.phase, output=ref(path, root), code=ref(root / "code.py", root),
                       log=ref(log, root), elapsed_seconds=0.0, exit_code=self.tool_exit,
                       status="success" if self.tool_exit == 0 else "failed")
        registry = (CandidateRegistry(scope_id="b" * 64,
                                      plan_sha256=snapshot.run.plan.plan_sha256)
                    if state.phase is Phase.DISCOVER else None)
        return PhaseCompleted(tools=(tool,), registry=registry)


@dataclass(frozen=True, slots=True)
class HungHandler:
    def __call__(self, snapshot: RunSnapshot) -> PhaseAction:
        (snapshot.run.workspace / "handler-entered").touch()
        Event().wait()
        return PhaseStopped(status=WorkflowStatus.FAILED, reason="unreachable")


@pytest.fixture
def workflow(tmp_path: Path) -> WorkflowGraph:
    path = tmp_path / "evidence.db"
    anonymous = EvidenceStore(path)
    admin = EvidenceStore(path, anonymous.bootstrap("a" * 48))
    key = admin.grant(WriterGrant(writer_id="graph", namespace="fixture", role="ORCHESTRATOR"))
    stores = WorkflowStores(SQLiteWorkflowStore(tmp_path / "workflow.db"), EvidenceStore(path, key))
    (tmp_path / "policy.yaml").write_bytes(Path("configs/policy.yaml").read_bytes())
    (tmp_path / "code.py").write_text("value = (phase_index + 1) / 10\n", encoding="utf-8")
    plan = ResearchPlan(question="Offline workflow arithmetic fixture", scope_id="b" * 64,
                        contrast=Contrast(case="case", control="control"),
                        gene_set_version="fixture")
    graph = WorkflowGraph(stores, {phase: ScriptedHandler() for phase in Phase})
    graph.create(RunSpec(run_id="fixture", namespace="fixture", workspace=tmp_path,
                         request=plan.question, plan=plan,
                         policy=ref(tmp_path / "policy.yaml", tmp_path),
                         budget=RunBudget(max_tokens=0, max_tool_calls=20,
                                          timeout_seconds=10.0, seed=17)))
    return graph


def authorize(graph: WorkflowGraph) -> None:
    graph.resume("fixture", graph.read_status("fixture").state.version)


def test_compiled_graph_executes_every_phase_and_persists_completed_handlers(
    workflow: WorkflowGraph,
) -> None:
    authorize(workflow)
    workflow.graph.invoke({"run_id": "fixture"})
    status = workflow.read_status("fixture")
    assert (status.state.phase, status.state.status) == (Phase.REPORT, WorkflowStatus.COMPLETED)
    assert status.completed_phases == tuple(Phase)
    tools = workflow.stores.evidence.snapshot("fixture").tools
    assert tuple(t.phase for t in tools) == tuple(Phase)
    restarted = WorkflowGraph(workflow.stores, {})
    assert restarted.restart("fixture") == status


def test_human_authorization_wait_survives_fresh_graph_without_invoking_handlers(
    workflow: WorkflowGraph,
) -> None:
    restarted = WorkflowGraph(workflow.stores, {})
    status = restarted.run("fixture")
    assert (status.state.phase, status.state.status, status.state.reason) == (
        Phase.AUTHORIZE, WorkflowStatus.WAITING, "human-authorization-required")
    assert workflow.stores.evidence.snapshot("fixture").tools == ()


def test_missing_research_handler_is_durably_unavailable(workflow: WorkflowGraph) -> None:
    graph = WorkflowGraph(workflow.stores, {Phase.AUTHORIZE: ScriptedHandler()})
    authorize(graph)
    with pytest.raises(OrchestrationError, match="handler-unavailable"):
        graph.run("fixture")
    status = WorkflowGraph(workflow.stores, {}).read_status("fixture")
    assert (status.state.phase, status.state.status, status.completed_phases) == (
        Phase.RETRIEVE, WorkflowStatus.WAITING, (Phase.AUTHORIZE,))
    assert status.state.reason == "handler-unavailable:RETRIEVE"


@pytest.mark.parametrize("stopped", [WorkflowStatus.WAITING, WorkflowStatus.REJECTED,
                                    WorkflowStatus.HALTED, WorkflowStatus.FAILED,
                                    WorkflowStatus.CANCELLED])
def test_stop_status_and_reason_remain_identical_after_restart(
    workflow: WorkflowGraph, stopped: WorkflowStatus,
) -> None:
    graph = WorkflowGraph(workflow.stores,
                          {p: ScriptedHandler(Phase.RETRIEVE, stopped) for p in Phase})
    authorize(graph)
    before = graph.run("fixture")
    after = WorkflowGraph(workflow.stores, {}).restart("fixture")
    assert after == before
    assert (after.state.phase, after.state.status, after.state.reason) == (
        Phase.RETRIEVE, stopped, "fixture-stop")


def test_resume_runs_only_unfinished_handlers(workflow: WorkflowGraph) -> None:
    paused = WorkflowGraph(workflow.stores, {p: ScriptedHandler(Phase.PLAN) for p in Phase})
    authorize(paused)
    checkpoint = paused.run("fixture")
    reopened = WorkflowGraph(workflow.stores, {p: ScriptedHandler() for p in Phase})
    reopened.resume("fixture", checkpoint.state.version)
    assert reopened.restart("fixture").completed_phases == tuple(Phase)


def test_shared_prelock_denial_and_stale_cas_leave_logs_unchanged(workflow: WorkflowGraph) -> None:
    graph = WorkflowGraph(workflow.stores, {p: ScriptedHandler(Phase.CHALLENGE) for p in Phase})
    authorize(graph)
    stopped = graph.run("fixture")
    state = graph.resume("fixture", stopped.state.version).state
    before = workflow.stores.workflow.events("fixture")
    with pytest.raises(TransitionDeniedError, match="holdout-before-lock") as error:
        graph.transition(TransitionEvent(run_id="fixture", expected_version=state.version,
                                         phase=Phase.REPLICATE))
    assert error.value.reason == "holdout-before-lock"
    with pytest.raises(CASConflictError):
        graph.transition(TransitionEvent(run_id="fixture", expected_version=state.version - 1,
                                         phase=state.phase, status=WorkflowStatus.CANCELLED,
                                         reason="stale cancellation"))
    assert workflow.stores.workflow.events("fixture") == before


def test_unchecked_malformed_event_cannot_change_persisted_status(workflow: WorkflowGraph) -> None:
    before = workflow.read_status("fixture")
    event = TransitionEvent(run_id="fixture", expected_version=1, phase=Phase.AUTHORIZE)
    with pytest.raises(ValidationError):
        workflow.transition(event.model_copy(update={"expected_version": -1}))
    assert workflow.read_status("fixture") == before


def test_duplicate_persisted_events_fail_closed_without_private_sql(
    workflow: WorkflowGraph,
) -> None:
    class DuplicateLog(SQLiteWorkflowStore):
        def events(self, run_id: str) -> tuple[TransitionEvent, ...]:
            events = super().events(run_id)
            return events + events

    stores = WorkflowStores(DuplicateLog(workflow.stores.workflow.path), workflow.stores.evidence)
    with pytest.raises(OrchestrationError, match="invalid-event-log"):
        WorkflowGraph(stores, {}).read_status("fixture")


def test_evidence_ahead_of_state_is_not_replayed_as_completion(workflow: WorkflowGraph) -> None:
    class InterruptedStore(SQLiteWorkflowStore):
        def transition(self, event: TransitionEvent) -> WorkflowState:
            if event.reason == "handler-completed":
                raise StoreError("injected-persistence-interruption")
            return super().transition(event)

    stores = WorkflowStores(InterruptedStore(workflow.stores.workflow.path),
                            workflow.stores.evidence)
    graph = WorkflowGraph(stores, {p: ScriptedHandler() for p in Phase})
    authorize(graph)
    with pytest.raises(StoreError, match="injected-persistence-interruption"):
        graph.run("fixture")
    with pytest.raises(OrchestrationError, match="evidence-state-gap"):
        WorkflowGraph(workflow.stores, {}).restart("fixture")
    assert len(workflow.stores.evidence.snapshot("fixture").tools) == 1


def test_concurrent_execution_claim_has_one_winner_before_handler_effects(
    workflow: WorkflowGraph,
) -> None:
    barrier = Barrier(2, timeout=10)

    class RacingEvidence(EvidenceStore):
        def transition(self, event: TransitionEvent) -> WorkflowState:
            if event.reason is not None and event.reason.startswith("handler-running:"):
                barrier.wait()
            return super().transition(event)

    authorize(workflow)
    store = workflow.stores.evidence
    stores = WorkflowStores(workflow.stores.workflow, RacingEvidence(store.path, store.principal))
    graph = WorkflowGraph(stores, {Phase.AUTHORIZE: ScriptedHandler(Phase.AUTHORIZE,
                                                                 WorkflowStatus.HALTED)})

    def attempt() -> str:
        try:
            graph.run("fixture")
            return "winner"
        except CASConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=20) for f in futures) == ["conflict", "winner"]
    assert graph.read_status("fixture").state.status is WorkflowStatus.HALTED


def test_hung_handler_is_terminated_reaped_and_failed(workflow: WorkflowGraph) -> None:
    graph = WorkflowGraph(workflow.stores, {Phase.AUTHORIZE: HungHandler()}, 8.0)
    authorize(graph)
    state = graph.run("fixture").state
    assert (state.status, state.reason) == (WorkflowStatus.FAILED, "handler-timeout")
    assert (workflow.stores.evidence.snapshot("fixture").run.workspace / "handler-entered").exists()
    assert multiprocessing.active_children() == []


def test_success_text_and_failed_tool_exit_cannot_advance(workflow: WorkflowGraph) -> None:
    graph = WorkflowGraph(workflow.stores, {Phase.AUTHORIZE: ScriptedHandler(tool_exit=7)})
    authorize(graph)
    state = graph.run("fixture").state
    assert (state.phase, state.status, state.reason) == (
        Phase.AUTHORIZE, WorkflowStatus.FAILED, "handler-tool-failed")
    assert workflow.stores.evidence.snapshot("fixture").tools[0].exit_code == 7


def test_empty_success_is_rejected_instead_of_noop_computation() -> None:
    with pytest.raises(ValidationError):
        PhaseCompleted(tools=())


def test_direct_advance_requires_completed_handler_evidence(workflow: WorkflowGraph) -> None:
    authorize(workflow)
    before = workflow.read_status("fixture")
    with pytest.raises(OrchestrationError, match="handler-completion-required"):
        workflow.transition(TransitionEvent(run_id="fixture", expected_version=before.state.version,
                                            phase=Phase.RETRIEVE))
    assert workflow.read_status("fixture") == before


def test_committed_inflight_claim_never_reexecutes_after_restart(workflow: WorkflowGraph) -> None:
    class InterruptedClaim(SQLiteWorkflowStore):
        def transition(self, event: TransitionEvent) -> WorkflowState:
            state = super().transition(event)
            if event.reason is not None and event.reason.startswith("handler-running:"):
                raise StoreError("injected-after-claim")
            return state

    stores = WorkflowStores(InterruptedClaim(workflow.stores.workflow.path),
                            workflow.stores.evidence)
    graph = WorkflowGraph(stores, {phase: ScriptedHandler() for phase in Phase})
    authorize(graph)
    with pytest.raises(StoreError, match="injected-after-claim"):
        graph.run("fixture")
    reopened = WorkflowGraph(workflow.stores, {phase: ScriptedHandler() for phase in Phase})
    stopped = reopened.restart("fixture")
    assert (stopped.state.status, stopped.state.reason) == (
        WorkflowStatus.HALTED, "handler-interrupted")
    assert reopened.restart("fixture") == stopped
    assert workflow.stores.evidence.snapshot("fixture").tools == ()
    with pytest.raises(OrchestrationError, match="handler-in-flight"):
        reopened.resume("fixture", stopped.state.version)
