from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal, Never, Protocol

import httpx
from fastapi import FastAPI
from pydantic import Field, ValidationError

from genesis_med.api.app import (
    APIConfig,
    ExecutionCompletion,
    ExecutionUnavailableError,
    PreparedRun,
    RunRequest,
    create_app,
)
from genesis_med.data_audit.geo import load_catalog
from genesis_med.data_audit.synthetic import DEV_IDS, EVAL_IDS, task_directory
from genesis_med.eval.arm_a import DEFAULT_PLAN, ArmAError
from genesis_med.eval.entitlement import (
    Completion,
    ContinuingBudget,
    EntitlementConfig,
    EntitlementManifest,
    EntitlementRefusedError,
    EntitlementStore,
    Interruption,
    ScientificOutcome,
    SlotRecord,
    SlotState,
    UsageEntry,
    load_manifest,
)
from genesis_med.evidence import EvidenceError, RunSpec, WriterGrant, WriterKey
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutHTTPError,
    HoldoutProtocolError,
    HoldoutTransportError,
    ScopeRecord,
    ScopeState,
)
from genesis_med.llm.openai_compat import OpenAICompatibleAdapter
from genesis_med.llm.provider import (
    LLMBudgetError,
    LLMError,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    LLMResponseError,
    LLMTimeoutError,
    LLMTransportError,
    ProviderMode,
    TokenUsage,
    UsageProvenance,
)
from genesis_med.orchestrator.arms import (
    DEFAULT_ENVELOPES,
    ArmAssembly,
    ArmAssemblyConfig,
    PreparedArmRequest,
    ProviderIdentity,
)
from genesis_med.orchestrator.graph import WorkflowGraph
from genesis_med.orchestrator.prompts import BudgetBinding, UsageAttempt
from genesis_med.orchestrator.roles import PhaseCallbacks, RoleSettings, ScientificRoles
from genesis_med.orchestrator.states import WorkflowStores
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import (
    ArtifactRef,
    DomainModel,
    Phase,
    ResearchPlan,
    RunBudget,
    WorkflowStatus,
)
from genesis_med.tools import Broker
from genesis_med.validator import Validator
from genesis_med.validator.policy import Policy, load_output, public_bytes

ROOT = Path(__file__).resolve().parents[3]
type Matrix = Literal["full", "smoke"]
TERMINAL = (SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL)


class BenchmarkRefusedError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class RetryClock(Protocol):
    def monotonic(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True, slots=True)
class SystemRetryClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True, slots=True)
class BenchmarkProviderRuntime:
    provider: LLMProvider | None = None
    identity: ProviderIdentity = field(default_factory=lambda: ProviderIdentity(
        provider="scripted", model="scripted", version="scripted.v1", mode=ProviderMode.SCRIPTED))
    clock: RetryClock = field(default_factory=SystemRetryClock)


class _TransportAttempt(DomainModel):
    index: int
    budget: RunBudget
    elapsed_seconds: float
    error_type: str
    status_code: int | None


@dataclass(frozen=True, slots=True)
class _RetryProvider:
    runtime: BenchmarkProviderRuntime
    config: EntitlementConfig
    allocation: Allocation
    defer_completion: bool = False

    def deferred_failure_ref(self) -> ArtifactRef | None:
        if not self.defer_completion:
            return None
        candidates = sorted(self.workspace.glob("transport-failure-*.json"))
        if len(candidates) != 1:
            return None
        path = candidates[0]
        raw = path.read_bytes()
        try:
            body = json.loads(raw)
        except ValueError:
            return None
        if (not isinstance(body, dict) or body.get("role_block_absent") is not True
                or body.get("provider") != self.runtime.identity.model_dump(mode="json")
                or not isinstance(body.get("slot"), dict)
                or body["slot"].get("allocation") != self.allocation.model_dump(mode="json")):
            return None
        req_ref = ArtifactRef.model_validate(body["request"])
        public_bytes(self.config.artifact_root, req_ref)
        return ArtifactRef(
            path=path.relative_to(self.config.artifact_root).as_posix(),
            sha256=sha256(raw).hexdigest(),
        )

    @property
    def workspace(self) -> Path:
        return (self.config.artifact_root / self.allocation.arm / self.allocation.task_id /
                f"{self.allocation.seed:010d}")

    def _finish_failure(self, attempts: list[_TransportAttempt], backoffs: list[float]) -> None:
        store = _ResultStore(self.config)
        slot = store.read(self.allocation)
        root = self.workspace / "role-records"
        request_path = sorted(root.glob("request-*.json"))[-1]
        attempt = UsageAttempt.model_validate_json(request_path.with_name(
            "attempt-" + request_path.name.removeprefix("request-")).read_bytes())
        if (slot.state is not SlotState.ALLOCATED or slot.binding is not None
                or slot.acknowledgement is not None or attempt.phase >= Phase.LOCK
                or (root / "blocked.json").exists()):
            return
        path = self.workspace / f"transport-failure-{request_path.stem}.json"
        body = {"provider": self.runtime.identity.model_dump(mode="json"),
            "request": ArtifactRef(path=request_path.relative_to(
                self.config.artifact_root).as_posix(), sha256=sha256(
                    request_path.read_bytes()).hexdigest()).model_dump(mode="json"),
            "slot": slot.model_dump(mode="json"), "role_block_absent": True,
            "attempts": [a.model_dump(mode="json") for a in attempts],
            "backoff_seconds": backoffs,
            "budget": store.budget(self.allocation).model_dump(mode="json"),
            "usage": [entry.model_dump(mode="json") for entry in store.usage(self.allocation)]}
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(json.dumps(body, sort_keys=True) + "\n")
            output.flush()
            os.fsync(output.fileno())
        ref = ArtifactRef(path=path.relative_to(self.config.artifact_root).as_posix(),
                          sha256=sha256(path.read_bytes()).hexdigest())
        if self.defer_completion:
            return
        store.complete(self.allocation, Completion(expected_version=slot.version,
            state=SlotState.TERMINAL_FAIL, scientific_outcome=ScientificOutcome.ANALYSIS_ERROR,
            artifacts=(ref,)))

    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse:
        store = EntitlementStore(self.config)
        slot = store.read(self.allocation)
        if slot.state is SlotState.INDETERMINATE:
            raise BenchmarkRefusedError("ledger-indeterminate")
        if slot.state in TERMINAL:
            raise BenchmarkRefusedError("terminal-provider-call")
        root = self.workspace / "role-records"
        binding = BudgetBinding.model_validate_json((root / "budget.json").read_bytes())
        request_path = sorted(root.glob("request-*.json"))[-1]
        if LLMRequest.model_validate_json(request_path.read_bytes()) != request:
            raise BenchmarkRefusedError("provider-request-mismatch")
        initial_path = request_path.with_name(
            "attempt-" + request_path.name.removeprefix("request-"))
        initial = UsageAttempt.model_validate_json(initial_path.read_bytes())
        envelope = next(e for e in binding.envelopes if e.role is initial.role)
        clock = self.runtime.clock
        started = clock.monotonic()
        attempts: list[_TransportAttempt] = []
        backoffs: list[float] = []
        ambiguous = False
        last_error: LLMError | None = None

        def allowance() -> RunBudget | None:
            seconds = budget.timeout_seconds - (clock.monotonic() - started)
            if seconds <= 0:
                return None
            continuing = store.budget(self.allocation)
            consumed = next(r.consumed for r in continuing.roles if r.role == initial.role.value)
            return RunBudget(max_tokens=min(budget.max_tokens, continuing.remaining.max_tokens,
                binding.budget.max_tokens if binding.single_agent
                else max(0, envelope.max_tokens - consumed.total_tokens)),
                max_tool_calls=min(budget.max_tool_calls, continuing.remaining.max_tool_calls,
                    binding.budget.max_tool_calls if binding.single_agent
                    else max(0, envelope.max_tool_calls - consumed.tool_calls)),
                timeout_seconds=seconds, seed=budget.seed)

        for index in range(4):
            current = allowance()
            if (current is None or current.max_tokens == 0
                    or (index and current.max_tool_calls == 0)):
                if last_error is not None:
                    if not ambiguous:
                        self._finish_failure(attempts, backoffs)
                    raise last_error
                if current is None:
                    raise LLMTimeoutError(timeout_seconds=budget.timeout_seconds)
                raise LLMBudgetError(resource="tokens", used=0, limit=0)
            if index:
                path = root / f"attempt-{len(tuple(root.glob('attempt-*.json'))):05d}.json"
                retry = UsageAttempt(role=initial.role, phase=initial.phase,
                                     name=f"transport-retry:{initial_path.stem}:{index}")
                with path.open("x", encoding="utf-8", newline="\n") as output:
                    output.write(retry.model_dump_json())
                    output.flush()
                    os.fsync(output.fileno())
                store.record_usage(self.allocation, UsageEntry(event_id=path.stem,
                    role=retry.role.value, phase=retry.phase, usage=TokenUsage(
                        input_tokens=0, output_tokens=0, tool_calls=1,
                        provenance=UsageProvenance.SCRIPTED)))
                current = current.model_copy(update={"max_tool_calls": current.max_tool_calls - 1})
            provider = self.runtime.provider
            if provider is None:
                raise BenchmarkRefusedError("retry-provider-required")
            try:
                response = provider.complete(request, current)
            except LLMError as error:
                last_error = error
                status = error.status_code if isinstance(error, LLMTransportError) else None
                attempts.append(_TransportAttempt(index=index, budget=current,
                    elapsed_seconds=clock.monotonic() - started,
                    error_type=type(error).__name__, status_code=status))
                ambiguous = ambiguous or status is None
                retryable = isinstance(error, LLMTimeoutError) or (
                    isinstance(error, LLMTransportError) and status is not None
                    and (status == 429 or 500 <= status <= 599))
                remaining = allowance()
                delay = float(2**index)
                if (retryable and index < 3 and remaining is not None and remaining.max_tokens > 0
                        and remaining.max_tool_calls > 0 and remaining.timeout_seconds > delay):
                    clock.sleep(delay)
                    backoffs.append(delay)
                    continue
                if not ambiguous:
                    self._finish_failure(attempts, backoffs)
                raise
            observed = ProviderIdentity(provider=response.provider, model=response.model,
                                        version=response.version, mode=response.mode)
            if observed != self.runtime.identity:
                raise LLMResponseError("benchmark-provider-mismatch")
            if ambiguous:
                store.record_usage(self.allocation, UsageEntry(
                    event_id="response-" + initial_path.stem.removeprefix("attempt-"),
                    role=initial.role.value, phase=initial.phase,
                    usage=response.usage.model_copy(update={"tool_calls": 0})))
                slot = store.read(self.allocation)
                store.interrupt(self.allocation, Interruption(expected_version=slot.version,
                    reason="transport-retry-usage-indeterminate"))
            return response
        raise AssertionError("unreachable retry loop")


class BenchmarkConfig(DomainModel):
    manifest_path: Path = ROOT / "configs/entitlement.json"
    corpus_root: Path = ROOT
    database_path: Path = ROOT / "artifacts/entitlement.sqlite"
    artifact_root: Path = ROOT / "artifacts/runs"
    service_url: str = Field(default="http://127.0.0.1:8766", min_length=1)
    policy_path: Path = ROOT / "configs/policy.yaml"
    catalog_path: Path = ROOT / "configs/datasets.yaml"
    cache_dir: Path | None = None
    fixture_pubmed_dir: Path | None = None
    max_tokens: int = Field(default=400_000, ge=1)
    max_tool_calls: int = Field(default=200, ge=1)
    timeout_seconds: float = Field(default=20.0, gt=0, allow_inf_nan=False)


class MatrixEntry(DomainModel):
    allocation: Allocation
    namespace: str
    purpose: Literal["production", "fixture"]
    manifest_sha256: str
    workspace: Path


class _RecoveryAuthority(DomainModel):
    allocation: Allocation
    manifest_sha256: str
    run: RunSpec
    provider: ProviderIdentity
    deadline_utc: datetime
    orchestrator: WriterKey = Field(repr=False)
    validator: WriterKey = Field(repr=False)

    def remaining_seconds(self) -> float:
        if self.deadline_utc.utcoffset() != timedelta(0):
            raise BenchmarkRefusedError("recovery-authority-invalid")
        seconds = (self.deadline_utc - datetime.now(UTC)).total_seconds()
        if seconds <= 0:
            raise BenchmarkRefusedError("recovery-budget-exhausted")
        return min(self.run.budget.timeout_seconds, seconds)


@dataclass(frozen=True, slots=True)
class _ReportCallbacks:
    config: EntitlementConfig
    allocation: Allocation

    def plan(self, plan: ResearchPlan) -> Never:
        raise BenchmarkRefusedError("recovery-science-forbidden")

    def lock(self, request: BindingRequest) -> Never:
        raise BenchmarkRefusedError("recovery-science-forbidden")

    def usage(self, event_id: str, attempt: UsageAttempt, usage: TokenUsage) -> None:
        EntitlementStore(self.config).record_usage(self.allocation, UsageEntry(
            event_id=event_id, role=attempt.role.value, phase=attempt.phase, usage=usage))


class ExecutionProvenance(DomainModel):
    allocation: Allocation
    namespace: str
    run_namespace: str
    purpose: Literal["production", "fixture"]
    manifest_sha256: str
    workspace: Path
    plan: ResearchPlan | None
    budget: RunBudget
    scientific_outcome: ScientificOutcome
    holdout: ScopeRecord | None
    artifacts: tuple[ArtifactRef, ...]
    provider_records: tuple[ProviderIdentity, ...]
    role_budget: BudgetBinding | None
    phases: tuple[Phase, ...]
    workflow_status: WorkflowStatus | None


class _ResultStore(EntitlementStore):
    def complete(self, allocation: Allocation, completion: Completion) -> SlotRecord:
        slot = self.read(allocation)
        if slot.state in (*TERMINAL, SlotState.INDETERMINATE):
            return super().complete(allocation, completion)
        root = self.config.artifact_root.resolve()
        workspace = root / allocation.arm / allocation.task_id / f"{allocation.seed:010d}"
        receipt = workspace / "benchmark-result.json"
        receipt_path = receipt.relative_to(root).as_posix()
        completion_refs = tuple(ref for ref in completion.artifacts if ref.path != receipt_path)
        role_root = workspace / "role-records"
        role_path = role_root / "budget.json"
        role_budget = (BudgetBinding.model_validate_json(role_path.read_bytes())
                       if role_path.exists() else None)
        provider_records = tuple(ProviderIdentity(provider=r.provider, model=r.model,
            version=r.version, mode=r.mode) for r in (
                LLMResponse.model_validate_json(p.read_bytes())
                for p in sorted(role_root.glob("response-*.json"))))
        phases: tuple[Phase, ...] = ()
        workflow_status = None
        workflow_path = workspace / "workflow.sqlite"
        if workflow_path.exists():
            workflow = SQLiteWorkflowStore(workflow_path)
            run_id = f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
            phases = tuple(dict.fromkeys(event.phase for event in workflow.events(run_id)))
            workflow_status = workflow.read(run_id).status
        refs = set(completion_refs)
        for directory in (workspace, role_root, workspace / "inputs"):
            if not directory.exists():
                continue
            for path in sorted(directory.iterdir()):
                if (not path.is_file() or path.name in (
                        "benchmark-result.json", "recovery-authority.json")
                        or path.suffix not in (".json", ".log", ".txt", ".sqlite")):
                    continue
                refs.add(ArtifactRef(path=path.relative_to(root).as_posix(),
                                     sha256=sha256(path.read_bytes()).hexdigest()))
        manifest = self.config.manifest
        proof = ExecutionProvenance(allocation=allocation, namespace=manifest.namespace,
            run_namespace=f"{manifest.namespace}-{allocation.arm}-"
                          f"{allocation.task_id}-{allocation.seed}",
            purpose=manifest.purpose, manifest_sha256=manifest.manifest_sha256,
            workspace=workspace, plan=slot.plan, budget=slot.budget,
            scientific_outcome=completion.scientific_outcome, holdout=completion.holdout,
            artifacts=tuple(sorted(refs, key=lambda ref: ref.path)),
            provider_records=provider_records, role_budget=role_budget,
            phases=phases, workflow_status=workflow_status)
        payload = (proof.model_dump_json() + "\n").encode("utf-8")
        ref = ArtifactRef(path=receipt_path, sha256=sha256(payload).hexdigest())
        if any(item.path == receipt_path and item != ref for item in completion.artifacts):
            raise BenchmarkRefusedError("result-provenance-inconsistent")
        try:
            with receipt.open("xb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
        except FileExistsError:
            try:
                public_bytes(root, ref)
            except EvidenceError as error:
                raise BenchmarkRefusedError("result-provenance-invalid") from error
        return super().complete(allocation, completion.model_copy(
            update={"artifacts": (*completion_refs, ref)}))


class BenchmarkResult(DomainModel):
    allocation: Allocation
    namespace: str
    manifest_sha256: str
    action: Literal["executed", "skipped", "finalized"]
    state: Literal[SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL]
    scientific_outcome: ScientificOutcome
    workspace: Path
    artifacts: tuple[ArtifactRef, ...]
    budget: ContinuingBudget
    provenance: ExecutionProvenance


def enumerate_matrix(manifest: EntitlementManifest, matrix: Matrix,
                     artifact_root: Path) -> tuple[MatrixEntry, ...]:
    tasks = EVAL_IDS if matrix == "full" else DEV_IDS
    return tuple(MatrixEntry(allocation=a, namespace=manifest.namespace, purpose=manifest.purpose,
        manifest_sha256=manifest.manifest_sha256,
        workspace=artifact_root / a.arm / a.task_id / f"{a.seed:010d}")
        for a in manifest.allocations if a.task_id in tasks)


def _holdout(store: EntitlementStore, slot: SlotRecord, service_url: str) -> ScopeRecord | None:
    binding = slot.binding
    if binding is None or not binding.registry.candidates:
        return None
    with HoldoutClient(service_url, timeout_seconds=slot.budget.timeout_seconds) as client:
        try:
            record = client.read_scope(binding.scope_id)
        except HoldoutHTTPError as error:
            if error.status_code == 404:
                raise BenchmarkRefusedError("missing-required-holdout") from error
            raise
    if record.state is ScopeState.INDETERMINATE:
        raise BenchmarkRefusedError("holdout-indeterminate")
    if record.allocation != slot.allocation or record.binding != binding:
        raise BenchmarkRefusedError("holdout-binding-inconsistent")
    if record.result is not None and (
        record.result.scope_id != binding.scope_id
        or record.result.plan_sha256 != binding.plan.plan_sha256
        or record.result.registry_sha256 != binding.registry.registry_sha256
    ):
        raise BenchmarkRefusedError("holdout-result-inconsistent")
    return record


def _verified_terminal(store: EntitlementStore, slot: SlotRecord,
                       holdout: ScopeRecord | None) -> SlotRecord:
    completion = slot.completion
    if completion is None or slot.scientific_outcome != completion.scientific_outcome:
        raise BenchmarkRefusedError("completion-inconsistent")
    root = store.config.artifact_root.resolve()
    workspace = (root / slot.allocation.arm / slot.allocation.task_id /
                 f"{slot.allocation.seed:010d}")
    try:
        for ref in completion.artifacts:
            path = (root / ref.path).resolve()
            if not path.is_relative_to(workspace):
                raise BenchmarkRefusedError("artifact-namespace-inconsistent")
            public_bytes(root, ref)
    except EvidenceError as error:
        if ref.path.endswith("/benchmark-result.json"):
            raise BenchmarkRefusedError("result-provenance-invalid") from error
        raise BenchmarkRefusedError(f"artifact-inconsistent:{error.code}") from error
    if holdout is not None:
        if (holdout.state not in (ScopeState.TERMINAL_OK, ScopeState.TERMINAL_FAIL)
                or holdout.result is None or completion.holdout != holdout):
            raise BenchmarkRefusedError("completion-holdout-inconsistent")
        if completion.scientific_outcome not in (
            ScientificOutcome(holdout.result.scientific_outcome), ScientificOutcome.ANALYSIS_ERROR
        ):
            raise BenchmarkRefusedError("scientific-outcome-inconsistent")
    elif completion.holdout is not None:
        raise BenchmarkRefusedError("unexpected-recorded-holdout")
    return slot


def reconcile(store: EntitlementStore, allocation: Allocation, service_url: str, *,
              evidence: EvidenceStore | None = None) -> SlotRecord | None:
    try:
        slot = store.read(allocation)
    except EntitlementRefusedError as error:
        if error.code == "unclaimed_allocation":
            return None
        raise
    if slot.state is SlotState.INDETERMINATE:
        raise BenchmarkRefusedError("ledger-indeterminate")
    holdout = _holdout(store, slot, service_url)
    if slot.state in TERMINAL:
        return _verified_terminal(store, slot, holdout)
    if evidence is not None:
        run_id = f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
        snapshot = evidence.snapshot(run_id)
        workspace = (store.config.artifact_root / allocation.arm / allocation.task_id /
                     f"{allocation.seed:010d}").resolve()
        if (snapshot.state.status is WorkflowStatus.COMPLETED
                and snapshot.run.workspace.resolve() == workspace
                and snapshot.run.plan == slot.plan and snapshot.run.budget == slot.budget
                and slot.binding is not None and snapshot.state.registry == slot.binding.registry):
            root = store.config.artifact_root.resolve()
            refs = []
            for tool in snapshot.tools:
                load_output(workspace, tool)
                path = (workspace / tool.output.path).relative_to(root).as_posix()
                refs.append(ArtifactRef(path=path, sha256=tool.output.sha256))
            policy = Policy.model_validate_json(public_bytes(workspace, snapshot.run.policy))
            decision = Validator(policy).evaluate(snapshot)
            release = snapshot.release or evidence.release(run_id)
            if release.decision != decision:
                raise BenchmarkRefusedError("release-inconsistent")
            if not slot.binding.registry.candidates:
                outcome = ScientificOutcome.NO_CANDIDATES
            elif holdout is not None and holdout.result is not None and release.decision.allowed:
                outcome = ScientificOutcome(holdout.result.scientific_outcome)
            else:
                outcome = ScientificOutcome.ANALYSIS_ERROR
            state: Literal[SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL] = (
                SlotState.TERMINAL_FAIL if outcome is ScientificOutcome.ANALYSIS_ERROR
                else SlotState.TERMINAL_OK)
            completed = store.complete(allocation, Completion(expected_version=slot.version,
                state=state, scientific_outcome=outcome, artifacts=tuple(refs), holdout=holdout))
            return _verified_terminal(store, completed, holdout)
    store.interrupt(allocation, Interruption(expected_version=slot.version,
                                            reason="insufficient-durable-proof"))
    raise BenchmarkRefusedError("insufficient-durable-proof")


@dataclass(frozen=True, slots=True)
class _FixturePubMed:
    directory: Path

    def __call__(self, request: httpx.Request) -> httpx.Response:
        name = "esearch.xml" if request.url.path.endswith("esearch.fcgi") else "articles.xml"
        return httpx.Response(200, content=(self.directory / name).read_bytes())


class BenchmarkRunner:
    def __init__(self, config: BenchmarkConfig,
                 provider_runtime: BenchmarkProviderRuntime | None = None) -> None:
        self.config = BenchmarkConfig.model_validate(config)
        self.provider_runtime = provider_runtime or BenchmarkProviderRuntime()
        self.manifest = load_manifest(config.manifest_path, config.corpus_root)
        if config.fixture_pubmed_dir is not None and self.manifest.purpose != "fixture":
            raise BenchmarkRefusedError("fixture-transport-requires-fixture-manifest")
        if config.database_path.with_name(config.database_path.name + ".host").resolve(
        ).is_relative_to(config.artifact_root.resolve()):
            raise BenchmarkRefusedError("recovery-authority-in-public-artifacts")
        self._store: EntitlementStore | None = None
        self._initialization = Lock()

    @property
    def store(self) -> EntitlementStore:
        with self._initialization:
            if self._store is None:
                config = self.config
                entitlement = EntitlementConfig(database_path=config.database_path,
                    corpus_root=config.corpus_root, artifact_root=config.artifact_root,
                    manifest=self.manifest)
                config.database_path.parent.mkdir(parents=True, exist_ok=True)
                self._store = _ResultStore(entitlement)
            return self._store

    def enumerate(self, matrix: Matrix) -> tuple[MatrixEntry, ...]:
        return enumerate_matrix(self.manifest, matrix, self.config.artifact_root)

    def provider_for(
        self, allocation: Allocation, *, defer_completion: bool = False,
    ) -> LLMProvider | None:
        if self.provider_runtime.provider is None:
            return None
        return _RetryProvider(
            self.provider_runtime, self.store.config, allocation,
            defer_completion=defer_completion,
        )

    def _assembly(self, allocation: Allocation) -> ArmAssembly:
        config = self.config
        seconds = self._recovery_authority(allocation).remaining_seconds()
        transport = (httpx.MockTransport(_FixturePubMed(config.fixture_pubmed_dir))
                     if config.fixture_pubmed_dir is not None else None)
        return ArmAssembly(ArmAssemblyConfig(store=self.store, service_url=config.service_url,
            broker=Broker(load_catalog(config.catalog_path), config.cache_dir, transport=transport),
            policy_path=config.policy_path, namespace_prefix=self.manifest.namespace,
            provider=self.provider_for(allocation, defer_completion=True),
            provider_identity=self.provider_runtime.identity,
            timeout_seconds=min(config.timeout_seconds, seconds)))

    def _authority_path(self, allocation: Allocation) -> Path:
        identity = (f"{self.manifest.namespace}/{allocation.arm}/"
                    f"{allocation.task_id}/{allocation.seed}")
        return self.config.database_path.with_name(self.config.database_path.name + ".host") / (
            sha256(identity.encode()).hexdigest() + ".json")

    def _recovery_authority(self, allocation: Allocation) -> _RecoveryAuthority:
        try:
            return _RecoveryAuthority.model_validate_json(
                self._authority_path(allocation).read_bytes())
        except (OSError, ValidationError):
            raise BenchmarkRefusedError("recovery-authority-invalid") from None

    def allocation_for(self, run_id: str) -> Allocation:
        allocation = next((a for a in self.manifest.allocations if
            f"{a.arm}/{a.task_id}/{a.seed:010d}" == run_id), None)
        if allocation is None:
            raise BenchmarkRefusedError("unknown-allocation")
        return allocation

    def prepare(self, allocation: Allocation, question: str = DEFAULT_PLAN.question
                ) -> PreparedArmRequest:
        if allocation not in self.manifest.allocations:
            raise BenchmarkRefusedError("unknown-allocation")
        config = self.config
        policy = config.policy_path.read_bytes()
        if Policy.model_validate_json(policy).check_request(question):
            raise BenchmarkRefusedError("policy-denied")
        budget = RunBudget(max_tokens=config.max_tokens, max_tool_calls=config.max_tool_calls,
                          timeout_seconds=config.timeout_seconds, seed=allocation.seed)
        deadline = datetime.now(UTC) + timedelta(seconds=budget.timeout_seconds)
        self.store.claim(allocation, budget)
        unscoped = ResearchPlan.model_validate(DEFAULT_PLAN.model_dump(
            exclude={"plan_sha256"}) | {"question": question})
        plan = self.store.prepare_plan(allocation, unscoped)
        workspace = (config.artifact_root / allocation.arm / allocation.task_id /
                     f"{allocation.seed:010d}").resolve()
        workspace.mkdir(parents=True, exist_ok=False)
        (workspace / "policy.json").write_bytes(policy)
        inputs = workspace / "inputs"
        inputs.mkdir()
        snapshot = (task_directory(config.corpus_root, allocation.task_id) /
                    "snapshot.json").read_bytes()
        (inputs / "snapshot.json").write_bytes(snapshot)
        namespace = (f"{self.manifest.namespace}-{allocation.arm}-"
                     f"{allocation.task_id}-{allocation.seed}")
        run = RunSpec(run_id=f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}",
            namespace=namespace, workspace=workspace, request=question, plan=plan, budget=budget,
            policy=ArtifactRef(path="policy.json", sha256=sha256(policy).hexdigest()),
            manifests=(ArtifactRef(path="inputs/snapshot.json",
                                   sha256=sha256(snapshot).hexdigest()),))
        database = workspace / "evidence.sqlite"
        anonymous = EvidenceStore(database)
        admin = EvidenceStore(database, anonymous.bootstrap(secrets.token_urlsafe(48)))
        writer = admin.grant(WriterGrant(writer_id="orchestrator", namespace=namespace,
                                         role="ORCHESTRATOR"))
        validator = admin.grant(WriterGrant(writer_id="validator", namespace=namespace,
                                            role="VALIDATOR"))
        authority = _RecoveryAuthority(allocation=allocation,
            manifest_sha256=self.manifest.manifest_sha256, run=run,
            provider=self.provider_runtime.identity,
            deadline_utc=deadline,
            orchestrator=writer, validator=validator)
        path = self._authority_path(allocation)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as destination:
            destination.write(authority.model_dump_json())
            destination.flush()
            os.fsync(destination.fileno())
        graph = WorkflowGraph(WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"),
            EvidenceStore(database, writer)), {}, timeout_seconds=config.timeout_seconds)
        return PreparedArmRequest(allocation, run, graph, EvidenceStore(database, validator))

    def open_prepared(self, allocation: Allocation) -> PreparedArmRequest:
        slot = self.store.read(allocation)
        if slot.state is SlotState.INDETERMINATE:
            raise BenchmarkRefusedError("ledger-indeterminate")
        workspace = (self.config.artifact_root / allocation.arm / allocation.task_id /
                     f"{allocation.seed:010d}").resolve()
        if not all((workspace / name).is_file() for name in ("evidence.sqlite", "workflow.sqlite")):
            raise BenchmarkRefusedError("recovery-preparation-missing")
        authority = self._recovery_authority(allocation)
        run = authority.run
        if (authority.allocation != allocation
                or authority.manifest_sha256 != self.manifest.manifest_sha256
                or authority.provider != self.provider_runtime.identity
                or run.workspace != workspace
                or run.run_id != f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
                or run.namespace != f"{self.manifest.namespace}-{allocation.arm}-"
                                    f"{allocation.task_id}-{allocation.seed}"
                or run.plan != slot.plan or run.budget != slot.budget
                or authority.deadline_utc.utcoffset() != timedelta(0)
                or authority.orchestrator.writer_id != "orchestrator"
                or authority.validator.writer_id != "validator"):
            raise BenchmarkRefusedError("recovery-preparation-mismatch")
        source = task_directory(self.config.corpus_root, allocation.task_id) / "snapshot.json"
        try:
            evidence = EvidenceStore(workspace / "evidence.sqlite", authority.orchestrator)
            validator = EvidenceStore(workspace / "evidence.sqlite", authority.validator)
            snapshot = evidence.snapshot(run.run_id)
            if snapshot.run != run or validator.snapshot(run.run_id) != snapshot:
                raise BenchmarkRefusedError("recovery-preparation-mismatch")
            if (run.policy.path != "policy.json"
                    or public_bytes(workspace, run.policy) != self.config.policy_path.read_bytes()
                    or len(run.manifests) != 1
                    or run.manifests[0].path != "inputs/snapshot.json"
                    or public_bytes(workspace, run.manifests[0]) != source.read_bytes()):
                raise BenchmarkRefusedError("recovery-pins-mismatch")
        except (EvidenceError, ValidationError, OSError):
            raise BenchmarkRefusedError("recovery-authority-invalid") from None
        graph = WorkflowGraph(WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"),
            evidence), {}, timeout_seconds=self.config.timeout_seconds)
        graph.read_status(run.run_id)
        return PreparedArmRequest(allocation, run, graph, validator)

    def _finish_report(self, prepared: PreparedArmRequest) -> None:
        snapshot = prepared.validator.snapshot(prepared.run.run_id)
        if snapshot.state.status is WorkflowStatus.COMPLETED:
            return
        if prepared.allocation.arm == "A":
            self._recovery_authority(prepared.allocation).remaining_seconds()
            self._assembly(prepared.allocation).continue_prepared_report(prepared)
            return
        if snapshot.state.phase is not Phase.REPORT:
            reconcile(self.store, prepared.allocation, self.config.service_url,
                      evidence=prepared.validator)
            return
        seconds = self._recovery_authority(prepared.allocation).remaining_seconds()
        slot = self.store.read(prepared.allocation)
        if (snapshot.state.phase is not Phase.REPORT
                or snapshot.state.status is not WorkflowStatus.ACTIVE
                or snapshot.state.reason != "handler-completed" or snapshot.release is not None
                or len(snapshot.events) < 3
                or snapshot.events[2].event.reason != "prepared-adoption"
                or slot.binding is None or snapshot.state.registry != slot.binding.registry
                or any(tool.phase is Phase.REPORT for tool in snapshot.tools)
                or not (prepared.run.workspace / "role-records/budget.json").is_file()):
            raise BenchmarkRefusedError("recovery-report-not-ready")
        holdout = _holdout(self.store, slot, self.config.service_url)
        if slot.binding.registry.candidates and (holdout is None or holdout.result is None
                or holdout.state not in (ScopeState.TERMINAL_OK, ScopeState.TERMINAL_FAIL)):
            raise BenchmarkRefusedError("recovery-report-not-ready")
        for tool in snapshot.tools:
            load_output(prepared.run.workspace, tool)
        remaining = self.store.budget(prepared.allocation).remaining
        seconds = min(seconds, self._recovery_authority(prepared.allocation).remaining_seconds())
        if remaining.max_tool_calls == 0:
            raise BenchmarkRefusedError("recovery-budget-exhausted")
        callbacks = _ReportCallbacks(self.store.config, prepared.allocation)
        config = self.config
        transport = (httpx.MockTransport(_FixturePubMed(config.fixture_pubmed_dir))
                     if config.fixture_pubmed_dir is not None else None)
        roles = ScientificRoles(RoleSettings(run_id=prepared.run.run_id,
            namespace=prepared.run.namespace, workspace=prepared.run.workspace,
            corpus_root=config.corpus_root, task_id=prepared.allocation.task_id,
            service_url=config.service_url, broker=Broker(load_catalog(config.catalog_path),
                config.cache_dir, transport=transport), envelopes=DEFAULT_ENVELOPES,
            critic_enabled=prepared.allocation.arm == "C",
            single_agent=prepared.allocation.arm == "B"),
            PhaseCallbacks(callbacks.plan, callbacks.lock, callbacks.usage))
        usage = roles.usage(snapshot)
        if usage.blocked_reason is not None:
            raise BenchmarkRefusedError("recovery-usage-indeterminate")
        graph = WorkflowGraph(prepared.graph.stores, {Phase.REPORT: roles},
                              timeout_seconds=min(config.timeout_seconds, seconds))
        if graph.run(prepared.run.run_id).state.status is not WorkflowStatus.COMPLETED:
            raise BenchmarkRefusedError("report-recovery-failed")

    def execute_prepared(self, run_id: str) -> BenchmarkResult:
        allocation = self.allocation_for(run_id)
        request = self.open_prepared(allocation)
        self._assembly(allocation).adopt_prepared(request)
        slot = reconcile(self.store, allocation, self.config.service_url)
        if slot is None:
            raise BenchmarkRefusedError("execution-missing-ledger")
        return self._result(slot, "executed")

    def _result(self, slot: SlotRecord, action: Literal["executed", "skipped", "finalized"]
                ) -> BenchmarkResult:
        if slot.state not in TERMINAL or slot.completion is None or slot.scientific_outcome is None:
            raise BenchmarkRefusedError("nonterminal-result")
        root = self.config.artifact_root.resolve()
        workspace = (root / slot.allocation.arm / slot.allocation.task_id /
                     f"{slot.allocation.seed:010d}")
        receipt_path = (workspace / "benchmark-result.json").relative_to(root).as_posix()
        ref = next((ref for ref in slot.completion.artifacts if ref.path == receipt_path), None)
        if ref is None:
            raise BenchmarkRefusedError("result-provenance-unbound")
        try:
            proof = ExecutionProvenance.model_validate_json(public_bytes(root, ref))
            for artifact in proof.artifacts:
                if not (root / artifact.path).resolve().is_relative_to(workspace):
                    raise BenchmarkRefusedError("result-provenance-namespace")
                public_bytes(root, artifact)
        except (EvidenceError, ValidationError) as error:
            raise BenchmarkRefusedError("result-provenance-invalid") from error
        if (proof.allocation != slot.allocation or proof.namespace != self.manifest.namespace
                or proof.run_namespace != f"{self.manifest.namespace}-{slot.allocation.arm}-"
                   f"{slot.allocation.task_id}-{slot.allocation.seed}"
                or proof.purpose != self.manifest.purpose
                or proof.manifest_sha256 != self.manifest.manifest_sha256
                or proof.workspace != workspace or proof.plan != slot.plan
                or proof.budget != slot.budget or proof.holdout != slot.completion.holdout
                or proof.scientific_outcome != slot.scientific_outcome):
            raise BenchmarkRefusedError("result-provenance-inconsistent")
        return BenchmarkResult.model_validate({
            "allocation": slot.allocation, "namespace": self.manifest.namespace,
            "manifest_sha256": self.manifest.manifest_sha256, "action": action,
            "state": slot.state, "scientific_outcome": slot.scientific_outcome,
            "workspace": (self.config.artifact_root / slot.allocation.arm /
                          slot.allocation.task_id / f"{slot.allocation.seed:010d}"),
            "artifacts": slot.completion.artifacts, "budget": self.store.budget(slot.allocation),
            "provenance": proof})

    def execute(self, allocation: Allocation, *, resume: bool = False) -> BenchmarkResult:
        if allocation not in self.manifest.allocations:
            raise BenchmarkRefusedError("unknown-allocation")
        store = self.store
        try:
            prior = store.read(allocation)
        except EntitlementRefusedError as error:
            if error.code != "unclaimed_allocation":
                raise
        else:
            if not resume:
                raise BenchmarkRefusedError("resume-required")
            if prior.state is SlotState.INDETERMINATE:
                raise BenchmarkRefusedError("ledger-indeterminate")
            if prior.state in TERMINAL:
                reconciled = reconcile(store, allocation, self.config.service_url)
            else:
                _holdout(store, prior, self.config.service_url)
                prepared = self.open_prepared(allocation)
                self._finish_report(prepared)
                reconciled = reconcile(store, allocation, self.config.service_url,
                                       evidence=prepared.validator)
            if reconciled is None:
                raise BenchmarkRefusedError("allocation-disappeared")
            return self._result(reconciled, "skipped" if prior.state in TERMINAL else "finalized")
        prepared = self.prepare(allocation)
        prepared.graph.create(prepared.run)
        prepared.graph.resume(prepared.run.run_id, 1)
        return self.execute_prepared(prepared.run.run_id)

    def run(self, matrix: Matrix, *, resume: bool = False,
            max_parallel: int = 1) -> tuple[BenchmarkResult, ...]:
        if isinstance(max_parallel, bool) or not 1 <= max_parallel <= 32:
            raise BenchmarkRefusedError("invalid-parallelism")
        entries = self.enumerate(matrix)
        if not entries:
            raise BenchmarkRefusedError("empty-matrix")
        _ = self.store
        results = []
        errors = []
        with ThreadPoolExecutor(max_workers=max_parallel) as workers:
            futures = [workers.submit(self.execute, row.allocation, resume=resume)
                       for row in entries]
            for row, future in zip(entries, futures, strict=True):
                try:
                    results.append(future.result())
                except (RuntimeError, ValueError, OSError, ArmAError, HoldoutHTTPError,
                        HoldoutTransportError, HoldoutProtocolError) as error:
                    errors.append(f"{row.allocation.arm}/{row.allocation.task_id}/"
                                  f"{row.allocation.seed:010d}:{type(error).__name__}:{error}")
        if errors:
            raise BenchmarkRefusedError("batch-failed:" + ";".join(errors))
        return tuple(results)


class BenchmarkHost:
    def __init__(self, runner: BenchmarkRunner) -> None:
        self.runner = runner
        self.graphs: dict[str, WorkflowGraph] = {}
        for allocation in runner.manifest.allocations:
            if runner._authority_path(allocation).is_file():
                prepared = runner.open_prepared(allocation)
                self.graphs[prepared.run.namespace] = prepared.graph

    def prepare(self, request: RunRequest) -> PreparedRun:
        if request.provider_mode != self.runner.provider_runtime.identity.mode.value:
            raise ExecutionUnavailableError("provider-mode-mismatch")
        allocation = next((a for a in self.runner.manifest.allocations
            if a.task_id == request.cohort_id and a.arm == request.arm), None)
        if allocation is None:
            raise ExecutionUnavailableError("unknown-allocation")
        try:
            prepared = self.runner.prepare(allocation, request.question)
        except (BenchmarkRefusedError, EntitlementRefusedError) as error:
            raise ExecutionUnavailableError(error.code) from None
        self.graphs[prepared.run.namespace] = prepared.graph
        return PreparedRun(run=prepared.run, cohort_id=request.cohort_id, arm=request.arm,
                           provider_mode=request.provider_mode)

    def execute(self, run_id: str) -> ExecutionCompletion | None:
        result = self.runner.execute_prepared(run_id)
        if (result.allocation.arm != "A" or result.action != "executed"
                or result.state is not SlotState.TERMINAL_OK):
            return None
        namespace = result.provenance.run_namespace
        return ExecutionCompletion(
            run_id=f"{result.allocation.arm}/{result.allocation.task_id}/{result.allocation.seed:010d}",
            namespace=namespace, action="executed", terminal_state="terminal_ok",
            workflow_state=self.graphs[namespace].read_status(run_id).state)


def create_benchmark_app(config: BenchmarkConfig) -> FastAPI:
    host = BenchmarkHost(BenchmarkRunner(config))
    return create_app(APIConfig(config.database_path.with_name(
        config.database_path.name + ".api.sqlite"), host.graphs,
        Policy.model_validate_json(config.policy_path.read_bytes())), executor=host)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute finite benchmark allocations once.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="enumerate or execute the trusted matrix")
    run.add_argument("--matrix", choices=("full", "smoke"), default="smoke")
    run.add_argument("--resume", action="store_true")
    run.add_argument("--max-parallel", type=int, default=1)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--authorize", action="store_true",
                     help="explicitly authorize execution of the selected trusted matrix")
    prepare = commands.add_parser("prepare", help="claim and pin one run without science")
    prepare.add_argument("--arm", choices=("A", "B", "C", "D"), required=True)
    prepare.add_argument("--task-id", choices=(*DEV_IDS, *EVAL_IDS), required=True)
    prepare.add_argument("--seed-index", type=int, choices=(0, 1, 2), default=0)
    prepare.add_argument("--question", default=DEFAULT_PLAN.question)
    authorize = commands.add_parser("authorize",
                                    help="authorize and execute an original preparation")
    authorize.add_argument("--run-id", required=True)
    authorize.add_argument("--expected-version", type=int, required=True)
    recover = commands.add_parser("recover", help="recover permitted finality without science")
    recover.add_argument("--run-id", required=True)
    for command in (run, prepare, authorize, recover):
        command.add_argument("--config", type=Path,
                             help="trusted BenchmarkConfig JSON; paths use the cwd")
        command.add_argument("--provider", choices=("scripted", "openai-compat"),
                             default="scripted",
                             help="LLM provider mode (openai-compat reads GENESIS_MED_LLM_*)")
    args = parser.parse_args(argv)
    if args.command == "run" and not 1 <= args.max_parallel <= 32:
        parser.error("--max-parallel must be between 1 and 32")
    try:
        config = (BenchmarkConfig.model_validate_json(args.config.read_bytes())
                  if args.config is not None else BenchmarkConfig())
        provider_runtime: BenchmarkProviderRuntime | None = None
        if args.provider == "openai-compat" and not (args.command == "run" and args.dry_run):
            adapter = OpenAICompatibleAdapter.from_env()
            provider_runtime = BenchmarkProviderRuntime(adapter, ProviderIdentity(
                provider=adapter.provider, model=adapter.model,
                version=adapter.version, mode=ProviderMode.LIVE))
        runner = BenchmarkRunner(config, provider_runtime)
        if args.command == "prepare":
            allocation = next((a for a in runner.manifest.allocations
                if a.arm == args.arm and a.task_id == args.task_id
                and a.seed_index == args.seed_index), None)
            if allocation is None:
                raise BenchmarkRefusedError("unknown-allocation")
            prepared = runner.prepare(allocation, args.question)
            state = prepared.graph.create(prepared.run)
            print(json.dumps({"run": prepared.run.model_dump(mode="json"),
                              "state": state.state.model_dump(mode="json")}))
            return 0
        if args.command == "authorize":
            allocation = runner.allocation_for(args.run_id)
            prepared = runner.open_prepared(allocation)
            prepared.graph.resume(args.run_id, args.expected_version)
            result = runner.execute_prepared(args.run_id)
            print(result.model_dump_json())
            return int(result.state is SlotState.TERMINAL_FAIL)
        if args.command == "recover":
            result = runner.execute(runner.allocation_for(args.run_id), resume=True)
            print(result.model_dump_json())
            return int(result.state is SlotState.TERMINAL_FAIL)
        if args.dry_run:
            rows = runner.enumerate(args.matrix)
            for row in rows:
                print(row.model_dump_json())
            print(json.dumps({"matrix": args.matrix, "count": len(rows), "dry_run": True}))
            return 0
        if not args.resume and not args.authorize:
            raise BenchmarkRefusedError("human-authorization-required")
        results = runner.run(args.matrix, resume=args.resume, max_parallel=args.max_parallel)
        for result in results:
            print(result.model_dump_json())
        failed = sum(result.state is SlotState.TERMINAL_FAIL for result in results)
        print(json.dumps({"matrix": args.matrix, "count": len(results), "failed": failed,
                          "executed": sum(row.action == "executed" for row in results),
                          "skipped": sum(row.action == "skipped" for row in results)}))
        return 1 if failed else 0
    except (RuntimeError, ValueError, OSError, ArmAError, HoldoutHTTPError,
            HoldoutTransportError, HoldoutProtocolError) as error:
        print(json.dumps({"error": type(error).__name__, "detail": str(error)}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted", "resume": "requires durable reconciliation"}),
              file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
