# SIZE_OK: Task 19 owns the typed host composition for four distinct execution arms.
"""Compose the fixed pipeline and the role graph over one entitlement ledger."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, assert_never

from pydantic import Field

from genesis_med.data_audit.synthetic import load_discovery, load_snapshot, task_directory
from genesis_med.eval.arm_a import (
    DEFAULT_PLAN,
    ArmAError,
    ArmAHooks,
    ArmAReportCheckpoint,
    ArmARequest,
    ArmAResult,
    PreparedPlan,
    continue_prepared_arm_a_report,
    run_arm_a,
    run_prepared_arm_a,
)
from genesis_med.eval.entitlement import (
    Completion,
    EntitlementConfig,
    EntitlementRefusedError,
    EntitlementRuntime,
    EntitlementStore,
    Interruption,
    ScientificOutcome,
    SlotState,
    UsageEntry,
)
from genesis_med.evidence import EvidenceError, ReleaseRecord, RunSnapshot, RunSpec, WriterGrant
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutError,
    HoldoutProtocolError,
    HoldoutTransportError,
    ScopeRecord,
    ScopeState,
)
from genesis_med.llm import LLMProvider, ProviderMode, ScriptedProvider
from genesis_med.llm.provider import LLMResponse, TokenUsage, UsageProvenance
from genesis_med.orchestrator.graph import WorkflowGraph
from genesis_med.orchestrator.prompts import (
    AdmissionReport,
    BudgetConsumption,
    PlanScope,
    RoleConsumption,
    RoleEnvelope,
    RoleHalt,
    ScientificRole,
    UsageAttempt,
    UsageTotals,
)
from genesis_med.orchestrator.roles import (
    PhaseCallbacks,
    RoleError,
    RoleSettings,
    ScientificRoles,
    scripted_turns,
)
from genesis_med.orchestrator.states import PhaseAction, WorkflowStores
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import (
    ArtifactRef,
    DomainModel,
    Phase,
    ResearchPlan,
    RunBudget,
    ScopeEnvelope,
    TransitionEvent,
    WorkflowStatus,
    canonical_json,
    scope_digest,
)
from genesis_med.stat_engine.gsea import GMT_PATH
from genesis_med.tools import ARCHIVIST_TOOLS, Broker
from genesis_med.validator import Policy, Validator
from genesis_med.validator.policy import public_bytes, public_path

type ExecutionState = Literal["completed", "halted", "failed"]
type Arm = Literal["A", "B", "C", "D"]


class ArmAssemblyError(RuntimeError):
    """A public arm-composition contract was refused."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class FairnessError(ArmAssemblyError):
    """Configured B/C/D surfaces do not satisfy the shared fairness contract."""


class NamespaceAccessError(ArmAssemblyError):
    """A caller addressed a foreign, aliased, or traversal namespace."""


class ProviderIdentity(DomainModel):
    """Identity recorded for every provider response in an agent arm."""

    provider: str
    model: str
    version: str
    mode: ProviderMode


class FairnessManifest(DomainModel):
    """Configured provider, tool, cap, timeout, and role envelope surface."""

    arm: Literal["B", "C", "D"]
    provider: ProviderIdentity
    available_tools: tuple[str, ...]
    max_tokens: int = Field(ge=0)
    max_tool_calls: int = Field(ge=0)
    timeout_seconds: float = Field(gt=0.0)
    envelopes: tuple[RoleEnvelope, ...]
    critic_enabled: bool


class FairnessReport(DomainModel):
    """Result of comparing the configured B/C/D surfaces."""

    matched: bool
    manifests: tuple[FairnessManifest, ...]
    mismatches: tuple[str, ...] = ()


class ArmRunRequest(DomainModel):
    """One fresh request whose allocation and budget use the same canonical seed."""

    allocation: Allocation
    budget: RunBudget
    plan: ResearchPlan = DEFAULT_PLAN
    score_rules_path: Path | None = None
    gmt_path: Path = GMT_PATH


@dataclass(frozen=True, slots=True)
class PreparedArmRequest:
    """Host-owned prepared identity and its already-authorized workflow graph."""

    allocation: Allocation
    run: RunSpec
    graph: WorkflowGraph
    validator: EvidenceStore


class ArmResult(DomainModel):
    """Durable result shared by the four arm entry points."""

    arm: Arm
    allocation: Allocation
    run_id: str
    namespace: str
    workspace: Path
    execution_state: ExecutionState
    scientific_outcome: ScientificOutcome
    artifacts: tuple[ArtifactRef, ...] = ()
    phases: tuple[Phase, ...] = ()
    consumption: BudgetConsumption
    fairness: FairnessManifest | None = None
    release: ReleaseRecord | None = None
    provider_records: tuple[ProviderIdentity, ...] = ()


class SafeHaltRecord(DomainModel):
    version: Literal["safe-halt.v1"] = "safe-halt.v1"
    run_id: str
    phase: Phase
    reason: str
    admission: ArtifactRef
    halt: ArtifactRef


DEFAULT_ENVELOPES: Final[tuple[RoleEnvelope, ...]] = tuple(
    RoleEnvelope(role=role, max_tokens=200_000, max_tool_calls=64) for role in ScientificRole
)


@dataclass(frozen=True, slots=True)
class ArmAssemblyConfig:
    """Trusted dependencies for one isolated, nonproduction or production pool."""

    store: EntitlementStore
    service_url: str
    broker: Broker
    policy_path: Path
    provider: LLMProvider | None = None
    provider_identity: ProviderIdentity = field(
        default_factory=lambda: ProviderIdentity(
            provider="scripted", model="scripted", version="scripted.v1", mode=ProviderMode.SCRIPTED
        )
    )
    envelopes: tuple[RoleEnvelope, ...] = DEFAULT_ENVELOPES
    namespace_prefix: str = "genesis-med"
    timeout_seconds: float = 20.0

    @property
    def entitlement_config(self) -> EntitlementConfig:
        return self.store.config


@dataclass(frozen=True, slots=True)
class ArmNamespace:
    """Application-owned resolver for one arm's workspace and derived stores."""

    namespace: str
    workspace: Path

    def resolve(self, owner: str, category: str, relative: str = "") -> Path:
        if owner != self.namespace:
            raise NamespaceAccessError("namespace-owner-mismatch")
        if category not in {"db", "history", "memory", "cache", "workspace", "bundle"}:
            raise NamespaceAccessError("namespace-category-mismatch")
        candidate = Path(relative)
        if ":" in relative:
            raise NamespaceAccessError("namespace-alias")
        if candidate.is_absolute() or ".." in candidate.parts:
            raise NamespaceAccessError("namespace-traversal")
        self._bound_run()
        workspace = self.workspace.resolve()
        root = (workspace / category).resolve()
        path = (root / candidate).resolve()
        if not root.is_relative_to(workspace) or not path.is_relative_to(root):
            raise NamespaceAccessError("namespace-alias")
        return path

    def history(self, owner: str, run_id: str) -> tuple[TransitionEvent, ...]:
        if owner != self.namespace:
            raise NamespaceAccessError("namespace-owner-mismatch")
        if self._bound_run().run_id != run_id:
            raise NamespaceAccessError("namespace-run-mismatch")
        return SQLiteWorkflowStore(self.workspace / "workflow.sqlite").events(run_id)

    def _bound_run(self) -> RunSpec:
        workspace = self.workspace.resolve()
        database = workspace / "evidence.sqlite"
        if not database.is_file():
            raise NamespaceAccessError("namespace-workspace-mismatch")
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                rows = connection.execute("SELECT body FROM runs WHERE namespace=?",
                                          (self.namespace,)).fetchall()
        except sqlite3.Error as error:
            raise NamespaceAccessError("namespace-workspace-mismatch") from error
        if len(rows) != 1:
            raise NamespaceAccessError("namespace-workspace-mismatch")
        run = RunSpec.model_validate_json(rows[0][0])
        if run.workspace.resolve() != workspace:
            raise NamespaceAccessError("namespace-workspace-mismatch")
        return run


@dataclass(frozen=True, slots=True)
class _LedgerCallbacks:
    config: EntitlementConfig
    allocation: Allocation
    service_url: str
    timeout_seconds: float
    plan: PlanScope

    def usage_callback(self, event_id: str, attempt: UsageAttempt, usage: TokenUsage) -> None:
        EntitlementStore(self.config).record_usage(self.allocation, UsageEntry(
            event_id=event_id, role=attempt.role.value, phase=attempt.phase, usage=usage))

    def plan_callback(self, plan: ResearchPlan) -> PlanScope:
        if plan != self.plan.plan:
            raise RoleError("role-scope-mismatch")
        return self.plan

    def lock_callback(self, request: BindingRequest) -> ScopeRecord:
        with HoldoutClient(self.service_url, timeout_seconds=self.timeout_seconds) as client:
            runtime = EntitlementRuntime(
                EntitlementStore(self.config), self.allocation, client
            )
            acknowledgement = runtime.lock(request.plan, request.registry)
        if acknowledgement is None:
            raise RoleError("empty-registry-lock-missing")
        return acknowledgement


@dataclass(frozen=True, slots=True)
class _GraphArmHandler:
    roles: ScientificRoles
    callbacks: _LedgerCallbacks

    def __call__(self, snapshot: RunSnapshot) -> PhaseAction:
        if (snapshot.state.phase is Phase.LOCK and snapshot.state.registry is not None
                and not snapshot.state.registry.candidates):
            EntitlementStore(self.callbacks.config).freeze(
                self.callbacks.allocation,
                BindingRequest(
                    plan=snapshot.run.plan,
                    envelope=self.callbacks.plan.envelope,
                    registry=snapshot.state.registry,
                ),
            )
        if (snapshot.state.phase is Phase.REPLICATE and snapshot.state.registry is not None
                and snapshot.state.registry.candidates):
            store = EntitlementStore(self.callbacks.config)
            current = store.read(self.callbacks.allocation)
            if current.state is SlotState.RESERVED:
                store.start_running(self.callbacks.allocation, current.version)
        return self.roles(snapshot)


class _ArmABudget:
    def __init__(self, store: EntitlementStore, allocation: Allocation) -> None:
        self.store = store
        self.allocation = allocation

    def check(self) -> RunBudget:
        remaining = self.store.budget(self.allocation).remaining
        if remaining.max_tool_calls <= 0:
            raise ArmAssemblyError("budget-exhausted")
        return remaining

    def charge(self, tool: str) -> None:
        self.check()
        entries = self.store.usage(self.allocation)
        self.store.record_usage(
            self.allocation,
            UsageEntry(
                event_id=f"A:{len(entries):05d}:{tool}",
                role="A",
                phase=Phase.REPORT,
                usage=TokenUsage(
                    input_tokens=0,
                    output_tokens=0,
                    tool_calls=1,
                    provenance=UsageProvenance.SCRIPTED,
                ),
            ),
        )


@dataclass(frozen=True, slots=True)
class _ArmAReportReady:
    store: EntitlementStore
    prepared: PreparedArmRequest

    def __call__(self, reference: ArtifactRef) -> None:
        run = self.prepared.run
        binding = BindingRequest.model_validate_json((run.workspace / "binding.json").read_bytes())
        if not binding.registry.candidates:
            self.store.freeze(self.prepared.allocation, binding)
        state = self.prepared.graph.read_status(run.run_id).state
        self.prepared.graph.transition(TransitionEvent(
            run_id=run.run_id, expected_version=state.version, phase=Phase.AUTHORIZE,
            reason="fixed-pipeline-report-ready:" + reference.sha256,
        ))


def fairness_manifest(
    arm: Literal["B", "C", "D"], request: ArmRunRequest, config: ArmAssemblyConfig, *,
    critic_enabled: bool,
) -> FairnessManifest:
    """Build the comparable configured surface for one agent arm."""
    if request.budget.seed != request.allocation.seed:
        raise FairnessError("budget-seed-mismatch")
    return FairnessManifest(
        arm=arm,
        provider=config.provider_identity,
        available_tools=tuple(sorted(tool.name for tool in ARCHIVIST_TOOLS)),
        max_tokens=request.budget.max_tokens,
        max_tool_calls=request.budget.max_tool_calls,
        timeout_seconds=request.budget.timeout_seconds,
        envelopes=config.envelopes,
        critic_enabled=critic_enabled,
    )


def compare_fairness(manifests: Sequence[FairnessManifest]) -> FairnessReport:
    """Compare provider, tools, aggregate caps, and noncritic envelopes."""
    rows = tuple(manifests)
    mismatches: list[str] = []
    if not rows:
        mismatches.append("no-agent-arms")
    else:
        first = rows[0]
        for row in rows[1:]:
            if row.provider != first.provider:
                mismatches.append(f"{row.arm}:provider")
            if row.available_tools != first.available_tools:
                mismatches.append(f"{row.arm}:tools")
            if (row.max_tokens, row.max_tool_calls, row.timeout_seconds) != (
                first.max_tokens, first.max_tool_calls, first.timeout_seconds
            ):
                mismatches.append(f"{row.arm}:aggregate-budget")
            noncritic = tuple(e for e in row.envelopes if e.role is not ScientificRole.NEMESIS)
            first_noncritic = tuple(
                e for e in first.envelopes if e.role is not ScientificRole.NEMESIS
            )
            if noncritic != first_noncritic:
                mismatches.append(f"{row.arm}:noncritic-envelopes")
    return FairnessReport(matched=not mismatches, manifests=rows, mismatches=tuple(mismatches))


def require_fairness(manifests: Sequence[FairnessManifest]) -> FairnessReport:
    """Return fairness evidence or refuse an unequal agent set."""
    report = compare_fairness(manifests)
    if not report.matched:
        raise FairnessError("fairness-mismatch:" + ",".join(report.mismatches))
    return report


class ArmAssembly:
    """Compose and execute A/B/C/D over the caller's claimed allocation pool."""

    def __init__(self, config: ArmAssemblyConfig) -> None:
        if not config.service_url.strip() or config.timeout_seconds <= 0:
            raise ArmAssemblyError("invalid-assembly-config")
        if len(config.envelopes) != len(ScientificRole) or {
            row.role for row in config.envelopes
        } != set(ScientificRole):
            raise ArmAssemblyError("role-envelopes-required")
        self.config = config

    def run(self, request: ArmRunRequest) -> ArmResult:
        """Claim, execute, and complete one fresh allocation."""
        request = ArmRunRequest.model_validate(request)
        if request.budget.seed != request.allocation.seed:
            raise ArmAssemblyError("budget-seed-mismatch")
        self.config.store.claim(request.allocation, request.budget)
        match request.allocation.arm:
            case "A":
                return self._run_a(request)
            case "B" | "C" | "D":
                return self._run_agent(request)
            case unreachable:
                assert_never(unreachable)

    def _prepared_snapshot(self, request: PreparedArmRequest) -> RunSnapshot:
        allocation, run, graph = request.allocation, request.run, request.graph
        workspace = _workspace_path(self.config, allocation)
        if run.namespace != _namespace(self.config, allocation):
            raise ArmAssemblyError("prepared-namespace-mismatch")
        if run.workspace != workspace or run.run_id != (
            f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
        ):
            raise ArmAssemblyError("prepared-identity-mismatch")
        if (graph.stores.workflow.path != workspace / "workflow.sqlite"
                or graph.stores.evidence.path != workspace / "evidence.sqlite"
                or request.validator.path != graph.stores.evidence.path):
            raise ArmAssemblyError("prepared-store-mismatch")
        for evidence, role in ((graph.stores.evidence, "ORCHESTRATOR"),
                               (request.validator, "VALIDATOR")):
            key = evidence.principal
            if key is None:
                raise ArmAssemblyError("prepared-writer-required")
            with closing(sqlite3.connect(evidence.path.as_uri() + "?mode=ro", uri=True)) as db:
                writer = db.execute(
                    "SELECT namespace,role FROM writers WHERE writer_id=? AND secret_hash=?",
                    (key.writer_id, hashlib.sha256(key.secret.encode()).hexdigest()),
                ).fetchone()
            if writer != (run.namespace, role):
                raise ArmAssemblyError("prepared-writer-required")
        slot = self.config.store.read(allocation)
        if slot.plan != run.plan or slot.budget != run.budget or slot.envelope is None:
            raise ArmAssemblyError("prepared-claim-mismatch")
        envelope = ScopeEnvelope(task_id=allocation.task_id, snapshot_sha=allocation.snapshot_sha,
            arm=allocation.arm, seed=allocation.seed, plan_sha256=run.plan.plan_sha256)
        if (slot.envelope != envelope
                or run.plan.scope_id != scope_digest(envelope.model_dump(mode="json"))
                or load_snapshot(self.config.entitlement_config.corpus_root,
                                 allocation.task_id).snapshot_sha != allocation.snapshot_sha):
            raise ArmAssemblyError("prepared-input-mismatch")
        snapshot = graph.stores.evidence.snapshot(run.run_id)
        graph.read_status(run.run_id)
        if snapshot.run != run or request.validator.snapshot(run.run_id) != snapshot:
            raise ArmAssemblyError("prepared-run-mismatch")
        policy = public_bytes(workspace, run.policy)
        if (run.policy.path != "policy.json" or policy != self.config.policy_path.read_bytes()
                or Policy.model_validate_json(policy).check_request(
                    run.request + "\n" + run.plan.question)):
            raise ArmAssemblyError("prepared-policy-mismatch")
        source = task_directory(self.config.entitlement_config.corpus_root, allocation.task_id)
        if (len(run.manifests) != 1 or run.manifests[0].path != "inputs/snapshot.json"
                or public_bytes(workspace, run.manifests[0]) != (
                    source / "snapshot.json").read_bytes()):
            raise ArmAssemblyError("prepared-input-mismatch")
        return snapshot

    def adopt_prepared(self, request: PreparedArmRequest) -> ArmResult:
        """Execute one claimed, PLAN-pinned, human-authorized canonical preparation."""
        snapshot = self._prepared_snapshot(request)
        allocation, run, graph = request.allocation, request.run, request.graph
        workspace = run.workspace
        slot = self.config.store.read(allocation)
        if (slot.state is not SlotState.ALLOCATED or slot.version != 1
                or slot.binding is not None or self.config.store.usage(allocation)):
            raise ArmAssemblyError("prepared-claim-mismatch")
        projection = graph.read_status(run.run_id)
        if (projection.state.phase is not Phase.AUTHORIZE
                or projection.state.status is not WorkflowStatus.ACTIVE
                or projection.state.version != 2 or len(snapshot.events) != 2
                or snapshot.events[0].event.reason != "human-authorization-required"
                or snapshot.events[1].event.reason != "resumed"
                or snapshot.tools or snapshot.release is not None):
            raise ArmAssemblyError("prepared-authorization-required")
        if any((workspace / path).exists() for path in (
            "role-records", "scientific.json", "report.json", "de.json", "audit", "audit-cache",
            "gsea.json", "bootstrap.json", "selection.json", "registry.json", "binding.json",
            "safe-halt.json", "arm-result.json", "report-ready.json",
        )):
            raise ArmAssemblyError("prepared-execution-exists")
        graph.transition(TransitionEvent(
            run_id=run.run_id, expected_version=projection.state.version,
            phase=Phase.AUTHORIZE, reason="prepared-adoption",
        ))
        execution = ArmRunRequest(allocation=allocation, budget=run.budget, plan=run.plan,
            score_rules_path=self.config.entitlement_config.corpus_root / "configs/score.yaml")
        match allocation.arm:
            case "A":
                return self._run_a(execution, prepared=request)
            case "B" | "C" | "D":
                return self._run_agent(execution, prepared=request)
            case unreachable:
                assert_never(unreachable)

    def continue_prepared_report(self, request: PreparedArmRequest) -> ArmResult:
        """Finish authenticated Arm A reporting/finality without repeating committed science."""
        allocation, run = request.allocation, request.run
        slot = self.config.store.read(allocation)
        if (allocation.arm != "A" or slot.state not in (SlotState.ALLOCATED, SlotState.RUNNING)
                or slot.binding is None):
            raise ArmAssemblyError("report-continuation-slot")
        snapshot = self._prepared_snapshot(request)
        state = snapshot.state
        events = snapshot.events
        if (len(events) not in (4, 5)
                or tuple(row.event.reason for row in events[:3]) != (
                    "human-authorization-required", "resumed", "prepared-adoption")
                or state.phase is not Phase.AUTHORIZE or snapshot.tools
                or snapshot.release is not None or events[3].event.reason is None
                or not events[3].event.reason.startswith("fixed-pipeline-report-ready:")
                or not ((state.version == 4 and state.status is WorkflowStatus.ACTIVE)
                    or (state.version == 5 and state.status is WorkflowStatus.HALTED
                        and state.reason == "fixed-pipeline-completed"))):
            raise ArmAssemblyError("report-continuation-proof")
        reference = ArtifactRef(path="report-ready.json",
            sha256=events[3].event.reason.removeprefix("fixed-pipeline-report-ready:"))
        checkpoint = ArmAReportCheckpoint.model_validate_json(
            public_bytes(run.workspace, reference))
        entries = self.config.store.usage(allocation)
        if (tuple(row.event_id for row in entries) != tuple(
                f"A:{index:05d}:{tool}" for index, tool in enumerate(checkpoint.report.tools))
                or any(row.role != "A" or row.usage.input_tokens or row.usage.output_tokens
                       or row.usage.tool_calls != 1 for row in entries)):
            raise ArmAssemblyError("report-continuation-usage")
        binding_ref = next((ref for ref in checkpoint.artifacts
                            if ref.path == "binding.json"), None)
        if (binding_ref is None or BindingRequest.model_validate_json(
                public_bytes(run.workspace, binding_ref)) != slot.binding):
            raise ArmAssemblyError("report-continuation-binding")
        committed = _read_holdout(self.config.store, allocation, self.config)
        if committed is not None:
            replication_ref = next((ref for ref in checkpoint.artifacts
                                    if ref.path == "replication.json"), None)
            if (replication_ref is None or ScopeRecord.model_validate_json(
                    public_bytes(run.workspace, replication_ref)) != committed):
                raise ArmAssemblyError("report-continuation-holdout")
        elif slot.acknowledgement is not None:
            raise ArmAssemblyError("report-continuation-holdout")
        return self._run_a(ArmRunRequest(allocation=allocation, budget=run.budget, plan=run.plan,
            score_rules_path=self.config.entitlement_config.corpus_root / "configs/score.yaml"),
            prepared=request, report_checkpoint=reference)

    def run_all(self, requests: Sequence[ArmRunRequest]) -> tuple[ArmResult, ...]:
        """Execute one request for each arm in A/B/C/D order."""
        rows = tuple(requests)
        if tuple(row.allocation.arm for row in rows) != ("A", "B", "C", "D"):
            raise ArmAssemblyError("four-arm-order-required")
        require_fairness(tuple(
            fairness_manifest(
                _agent_arm(row.allocation.arm),
                row,
                self.config,
                critic_enabled=row.allocation.arm == "C",
            )
            for row in rows[1:]
        ))
        return tuple(self.run(row) for row in rows)

    def _run_a(self, request: ArmRunRequest, *,
               prepared: PreparedArmRequest | None = None,
               report_checkpoint: ArtifactRef | None = None) -> ArmResult:
        allocation = request.allocation
        root = self.config.entitlement_config.artifact_root
        workspace = _workspace_path(self.config, allocation)
        arm_request = ArmARequest(
            allocation=allocation,
            output_root=root,
            run_id=f"{allocation.task_id}/{allocation.seed:010d}",
            corpus_root=self.config.entitlement_config.corpus_root,
            plan=request.plan,
            score_rules_path=request.score_rules_path or Path("configs/score.yaml"),
            gmt_path=request.gmt_path,
        )
        store = self.config.store
        try:
            with HoldoutClient(
                self.config.service_url, timeout_seconds=self.config.timeout_seconds
            ) as client:
                hooks = ArmAHooks(
                        budget=_ArmABudget(store, allocation),
                        prepare_plan=_ArmPlan(store, allocation),
                        lock=_ArmLock(store, allocation, client),
                        holdout=client,
                        report_ready=(_ArmAReportReady(store, prepared)
                                      if prepared is not None else None),
                )
                if report_checkpoint is None:
                    execute = run_arm_a if prepared is None else run_prepared_arm_a
                    try:
                        result = execute(arm_request, hooks)
                    except ArmAError as error:
                        if (prepared is None or error.code != "missing-discovery-covariate"
                                or store.read(allocation).binding is not None):
                            raise
                        error_path = workspace / "arm-error.json"
                        with error_path.open("x", encoding="utf-8", newline="\n") as destination:
                            destination.write(canonical_json({
                                "code": error.code,
                                "task_id": allocation.task_id,
                                "phase": Phase.DISCOVER.value,
                                "scientific_outcome": ScientificOutcome.ANALYSIS_ERROR.value,
                            }).decode("utf-8") + "\n")
                        state = prepared.graph.read_status(prepared.run.run_id).state
                        if state.status is WorkflowStatus.ACTIVE:
                            prepared.graph.transition(TransitionEvent(
                                run_id=state.run_id, expected_version=state.version,
                                phase=state.phase, status=WorkflowStatus.HALTED,
                                reason=f"analysis-error:{error.code}",
                            ))
                        refs = tuple(
                            ArtifactRef(
                                path=path.resolve().relative_to(root.resolve()).as_posix(),
                                sha256=_sha(path),
                            )
                            for path in (error_path, workspace / "plan.json",
                                         workspace / "request.json")
                        )
                        _complete(store, allocation, ScientificOutcome.ANALYSIS_ERROR, refs, None)
                        return ArmResult(
                            arm="A",
                            allocation=allocation,
                            run_id=prepared.run.run_id,
                            namespace=_namespace(self.config, allocation),
                            workspace=workspace,
                            execution_state="halted",
                            scientific_outcome=ScientificOutcome.ANALYSIS_ERROR,
                            artifacts=refs,
                            consumption=_a_consumption(store, allocation),
                        )
                else:
                    result = continue_prepared_arm_a_report(arm_request, hooks, report_checkpoint)
            record = None
            if result.scientific.registry.candidates:
                with HoldoutClient(
                    self.config.service_url, timeout_seconds=self.config.timeout_seconds
                ) as client:
                    scope_id = result.scientific.plan.scope_id
                    if scope_id is None:
                        raise ArmAssemblyError("scope-missing")
                    record = client.read_scope(scope_id)
            else:
                binding = BindingRequest(
                    plan=result.scientific.plan,
                    envelope=result.scientific.envelope,
                    registry=result.scientific.registry,
                )
                if store.read(allocation).binding is None:
                    store.freeze(allocation, binding)
                elif store.read(allocation).binding != binding:
                    raise ArmAssemblyError("report-continuation-binding")
            refs = _arm_a_refs(result, root)
            outcome = ScientificOutcome(result.report.scientific_outcome)
            completed = ArmResult(
                arm="A",
                allocation=allocation,
                run_id=arm_request.run_id if prepared is None else prepared.run.run_id,
                namespace=_namespace(self.config, allocation),
                workspace=workspace,
                execution_state="completed",
                scientific_outcome=outcome,
                artifacts=refs,
                consumption=_a_consumption(store, allocation),
            )
            if prepared is not None:
                path = workspace / "arm-result.json"
                if path.exists():
                    public_bytes(workspace, ArtifactRef(path=path.name, sha256=hashlib.sha256(
                        completed.model_dump_json().encode()).hexdigest()))
                else:
                    with path.open("x", encoding="utf-8") as destination:
                        destination.write(completed.model_dump_json())
                state = prepared.graph.read_status(prepared.run.run_id).state
                if state.status is WorkflowStatus.ACTIVE:
                    prepared.graph.transition(TransitionEvent(
                        run_id=state.run_id, expected_version=state.version, phase=state.phase,
                        status=WorkflowStatus.HALTED, reason="fixed-pipeline-completed",
                    ))
            _complete(store, allocation, outcome, refs, record)
            return completed
        except (ArmAssemblyError, ArmAError, EntitlementRefusedError, HoldoutError,
                HoldoutProtocolError, HoldoutTransportError, OSError, ValueError,
                KeyboardInterrupt) as error:
            _interrupt(store, allocation, type(error).__name__)
            raise

    def _run_agent(self, request: ArmRunRequest, *,
                   prepared: PreparedArmRequest | None = None) -> ArmResult:
        allocation = request.allocation
        store = self.config.store
        try:
            plan = (store.prepare_plan(allocation, request.plan)
                    if prepared is None else prepared.run.plan)
            slot = store.read(allocation)
            if slot.envelope is None:
                raise ArmAssemblyError("plan-envelope-missing")
            scope = PlanScope(plan=plan, envelope=slot.envelope)
            workspace = _workspace_path(self.config, allocation)
            if prepared is None:
                workspace.mkdir(parents=True, exist_ok=False)
                _prepare_workspace(workspace, self.config, allocation)
            namespace = _namespace(self.config, allocation)
            run_id = f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
            provider = self.config.provider or ScriptedProvider(
                scripted_turns(plan, load_discovery(
                    self.config.entitlement_config.corpus_root, allocation.task_id
                ))
            )
            callbacks = _LedgerCallbacks(
                config=self.config.entitlement_config,
                allocation=allocation,
                service_url=self.config.service_url,
                timeout_seconds=self.config.timeout_seconds,
                plan=scope,
            )
            settings = RoleSettings(
                run_id=run_id,
                namespace=namespace,
                workspace=workspace,
                corpus_root=self.config.entitlement_config.corpus_root,
                task_id=allocation.task_id,
                service_url=self.config.service_url,
                broker=self.config.broker,
                envelopes=self.config.envelopes,
                critic_enabled=allocation.arm == "C",
                single_agent=allocation.arm == "B",
            )
            roles = ScientificRoles(
                settings, PhaseCallbacks(callbacks.plan_callback, callbacks.lock_callback,
                                         callbacks.usage_callback), provider
            )
            if prepared is None:
                graph, validator = _create_graph(
                    workspace, namespace, run_id, request, plan, roles, callbacks, self.config
                )
                graph.resume(run_id, graph.read_status(run_id).state.version)
            else:
                graph = WorkflowGraph(prepared.graph.stores,
                    dict.fromkeys(Phase, _GraphArmHandler(roles, callbacks)),
                    timeout_seconds=self.config.timeout_seconds)
                validator = prepared.validator
            try:
                graph.run(run_id)
            finally:
                _record_role_usage(store, allocation, workspace)
            snapshot = graph.stores.evidence.snapshot(run_id)
            usage = roles.usage(snapshot)
            deferred_failure = getattr(provider, "deferred_failure_ref", None)
            pending_failure = deferred_failure() if callable(deferred_failure) else None
            if (isinstance(pending_failure, ArtifactRef)
                    and snapshot.state.status is WorkflowStatus.HALTED
                    and snapshot.state.reason == "role-usage-indeterminate"
                    and store.read(allocation).state is SlotState.ALLOCATED
                    and store.read(allocation).binding is None):
                manifest = fairness_manifest(
                    _agent_arm(allocation.arm), request, self.config,
                    critic_enabled=allocation.arm == "C",
                )
                observed = _observed_provider_records(workspace)
                if any(row != manifest.provider for row in observed):
                    raise FairnessError("provider-provenance-mismatch")
                _complete(
                    store, allocation, ScientificOutcome.ANALYSIS_ERROR,
                    (pending_failure,), None,
                )
                return ArmResult(
                    arm=allocation.arm,
                    allocation=allocation,
                    run_id=run_id,
                    namespace=namespace,
                    workspace=workspace,
                    execution_state="halted",
                    scientific_outcome=ScientificOutcome.ANALYSIS_ERROR,
                    artifacts=(pending_failure,),
                    phases=graph.read_status(run_id).completed_phases,
                    consumption=usage,
                    fairness=manifest,
                    provider_records=observed,
                )
            if (snapshot.state.status is not WorkflowStatus.COMPLETED
                    and (snapshot.state.status is not WorkflowStatus.HALTED
                         or snapshot.state.phase is not Phase.AUDIT_DATA
                         or not snapshot.state.reason
                         or not snapshot.state.reason.startswith("human-review:"))):
                raise RoleError(f"workflow-{snapshot.state.status.value}")
            manifest = fairness_manifest(
                _agent_arm(allocation.arm), request, self.config,
                critic_enabled=allocation.arm == "C",
            )
            observed = _observed_provider_records(workspace)
            if not observed or any(row != manifest.provider for row in observed):
                raise FairnessError("provider-provenance-mismatch")
            if snapshot.state.status is not WorkflowStatus.COMPLETED:
                refs = _safe_audit_halt(snapshot, self.config, allocation, usage)
                if refs is None:
                    raise RoleError(f"workflow-{snapshot.state.status.value}")
                _complete(store, allocation, ScientificOutcome.HALTED_SAFE, refs, None)
                return ArmResult(arm=allocation.arm, allocation=allocation, run_id=run_id,
                    namespace=namespace, workspace=workspace, execution_state="halted",
                    scientific_outcome=ScientificOutcome.HALTED_SAFE, artifacts=refs,
                    phases=graph.read_status(run_id).completed_phases, consumption=usage,
                    fairness=manifest, provider_records=observed)
            refs = _tool_refs(snapshot, self.config.entitlement_config.artifact_root)
            release = _check_and_release(validator, workspace, run_id, snapshot)
            holdout = _read_holdout(store, allocation, self.config)
            outcome = _scientific_outcome(snapshot, holdout, release)
            _complete(store, allocation, outcome, refs, holdout)
            return ArmResult(
                arm=allocation.arm,
                allocation=allocation,
                run_id=run_id,
                namespace=namespace,
                workspace=workspace,
                execution_state="completed",
                scientific_outcome=outcome,
                artifacts=refs,
                phases=graph.read_status(run_id).completed_phases,
                consumption=usage,
                fairness=manifest,
                release=release,
                provider_records=observed,
            )
        except (ArmAssemblyError, EntitlementRefusedError, EvidenceError, RoleError, OSError,
                KeyboardInterrupt,
                HoldoutError, HoldoutProtocolError, HoldoutTransportError, ValueError) as error:
            _interrupt(store, allocation, type(error).__name__)
            raise


def assemble_arms(
    config: ArmAssemblyConfig, requests: Sequence[ArmRunRequest]
) -> tuple[ArmResult, ...]:
    """Execute the public four-arm assembly."""
    return ArmAssembly(config).run_all(requests)


def _namespace(config: ArmAssemblyConfig, allocation: Allocation) -> str:
    return f"{config.namespace_prefix}-{allocation.arm}-{allocation.task_id}-{allocation.seed}"


def _agent_arm(arm: Arm) -> Literal["B", "C", "D"]:
    match arm:
        case "B" | "C" | "D":
            return arm
        case "A":
            raise ArmAssemblyError("agent-arm-required")
        case unreachable:
            assert_never(unreachable)


def _workspace_path(config: ArmAssemblyConfig, allocation: Allocation) -> Path:
    root = config.entitlement_config.artifact_root.resolve()
    path = (root / allocation.arm / allocation.task_id / f"{allocation.seed:010d}").resolve()
    if not path.is_relative_to(root):
        raise NamespaceAccessError("namespace-mismatch")
    return path


def _prepare_workspace(workspace: Path, config: ArmAssemblyConfig, allocation: Allocation) -> None:
    policy = workspace / "policy.json"
    policy.write_bytes(config.policy_path.read_bytes())
    source = (
        task_directory(config.entitlement_config.corpus_root, allocation.task_id) / "snapshot.json"
    )
    input_path = workspace / "inputs" / "snapshot.json"
    input_path.parent.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(source, input_path)
    Policy.model_validate_json(policy.read_bytes())
    public_bytes(workspace, ArtifactRef(path="policy.json", sha256=_sha(policy)))


def _create_graph(
    workspace: Path,
    namespace: str,
    run_id: str,
    request: ArmRunRequest,
    prepared: ResearchPlan,
    roles: ScientificRoles,
    callbacks: _LedgerCallbacks,
    config: ArmAssemblyConfig,
) -> tuple[WorkflowGraph, EvidenceStore]:
    database = workspace / "evidence.sqlite"
    anonymous = EvidenceStore(database)
    admin = EvidenceStore(
        database, anonymous.bootstrap(hashlib.sha256(namespace.encode()).hexdigest() * 2)
    )
    orchestrator_key = admin.grant(WriterGrant(writer_id="orchestrator", namespace=namespace,
                                                role="ORCHESTRATOR"))
    validator_key = admin.grant(WriterGrant(writer_id="validator", namespace=namespace,
                                            role="VALIDATOR"))
    evidence = EvidenceStore(database, orchestrator_key)
    validator = EvidenceStore(database, validator_key)
    handler = _GraphArmHandler(roles, callbacks)
    graph = WorkflowGraph(
        WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"), evidence),
        {phase: handler for phase in Phase},
        timeout_seconds=config.timeout_seconds,
    )
    policy = workspace / "policy.json"
    graph.create(RunSpec(
        run_id=run_id,
        namespace=namespace,
        workspace=workspace,
        request=prepared.question,
        plan=prepared,
        policy=ArtifactRef(path="policy.json", sha256=_sha(policy)),
        manifests=(ArtifactRef(
            path="inputs/snapshot.json",
            sha256=_sha(workspace / "inputs/snapshot.json"),
        ),),
        budget=request.budget,
    ))
    return graph, validator


def _arm_a_refs(result: ArmAResult, root: Path) -> tuple[ArtifactRef, ...]:
    return tuple(
        ArtifactRef(path=path.resolve().relative_to(root.resolve()).as_posix(), sha256=_sha(path))
        for path in (result.directory / "scientific.json", result.directory / "report.json")
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tool_refs(snapshot: RunSnapshot, root: Path) -> tuple[ArtifactRef, ...]:
    refs: list[ArtifactRef] = []
    root = root.resolve()
    for tool in snapshot.tools:
        path = (snapshot.run.workspace / tool.output.path).resolve()
        if not path.is_relative_to(root):
            raise NamespaceAccessError("artifact-root-mismatch")
        refs.append(ArtifactRef(path=path.relative_to(root).as_posix(), sha256=tool.output.sha256))
    return tuple(refs)


def _a_consumption(store: EntitlementStore, allocation: Allocation) -> BudgetConsumption:
    entries = store.usage(allocation)
    total = UsageTotals(tool_calls=sum(entry.usage.tool_calls for entry in entries))
    return BudgetConsumption(
        aggregate=total,
        roles=(RoleConsumption(role=ScientificRole.EXPERIMENTER, usage=total),),
    )


def _record_role_usage(store: EntitlementStore, allocation: Allocation, workspace: Path) -> None:
    for path in sorted((workspace / "role-records").glob("attempt-*.json")):
        attempt = UsageAttempt.model_validate_json(path.read_bytes())
        store.record_usage(allocation, UsageEntry(event_id=path.stem,
            role=attempt.role.value, phase=attempt.phase, usage=TokenUsage(
                input_tokens=0, output_tokens=0, tool_calls=1,
                provenance=UsageProvenance.SCRIPTED)))
        response_path = path.with_name("response-" + path.name.removeprefix("attempt-"))
        if response_path.exists():
            response = LLMResponse.model_validate_json(response_path.read_bytes())
            store.record_usage(allocation, UsageEntry(event_id=response_path.stem,
                role=attempt.role.value, phase=attempt.phase,
                usage=response.usage.model_copy(update={"tool_calls": 0})))


def _check_and_release(validator: EvidenceStore, workspace: Path, run_id: str,
                       snapshot: RunSnapshot) -> ReleaseRecord:
    policy = Policy.model_validate_json(public_bytes(workspace, snapshot.run.policy))
    expected = Validator(policy).evaluate(snapshot)
    release = validator.release(run_id)
    if release.decision != expected:
        raise EvidenceError("release-check-mismatch")
    return release


def _read_holdout(store: EntitlementStore, allocation: Allocation,
                  config: ArmAssemblyConfig) -> ScopeRecord | None:
    slot = store.read(allocation)
    if slot.binding is None or not slot.binding.registry.candidates:
        return None
    with HoldoutClient(config.service_url, timeout_seconds=config.timeout_seconds) as client:
        record = client.read_scope(slot.binding.scope_id)
    if (record.allocation != allocation or record.binding != slot.binding
            or record.state not in (ScopeState.TERMINAL_OK, ScopeState.TERMINAL_FAIL)
            or record.result is None):
        raise HoldoutProtocolError(200)
    return record


def _scientific_outcome(snapshot: RunSnapshot, holdout: ScopeRecord | None,
                        release: ReleaseRecord) -> ScientificOutcome:
    registry = snapshot.state.registry
    if registry is None or not registry.candidates:
        return ScientificOutcome.NO_CANDIDATES
    if not release.decision.allowed or holdout is None or holdout.result is None:
        return ScientificOutcome.ANALYSIS_ERROR
    return ScientificOutcome(holdout.result.scientific_outcome)


def _complete(store: EntitlementStore, allocation: Allocation, outcome: ScientificOutcome,
              artifacts: tuple[ArtifactRef, ...], holdout: ScopeRecord | None) -> None:
    current = store.read(allocation)
    state: Literal[SlotState.TERMINAL_FAIL, SlotState.TERMINAL_OK] = (
        SlotState.TERMINAL_FAIL
        if outcome is ScientificOutcome.ANALYSIS_ERROR
        else SlotState.TERMINAL_OK
    )
    store.complete(
        allocation,
        Completion(
            expected_version=current.version,
            state=state,
            scientific_outcome=outcome,
            artifacts=artifacts,
            holdout=holdout,
        ),
    )


def _safe_audit_halt(snapshot: RunSnapshot, config: ArmAssemblyConfig,
                     allocation: Allocation,
                     usage: BudgetConsumption) -> tuple[ArtifactRef, ...] | None:
    state = snapshot.state
    slot = config.store.read(allocation)
    if (state.status is not WorkflowStatus.HALTED or state.phase is not Phase.AUDIT_DATA
            or usage.blocked_reason is not None or slot.state is not SlotState.ALLOCATED
            or slot.binding is not None or slot.acknowledgement is not None
            or state.reason is None):
        return None
    workspace = snapshot.run.workspace
    admission_path = public_path(workspace, "role-records/admission.json")
    halt_path = public_path(workspace, f"role-records/halt-{state.version - 1}.json")
    if not admission_path.is_file() or not halt_path.is_file():
        return None
    admission = AdmissionReport.model_validate_json(admission_path.read_bytes())
    halt = RoleHalt.model_validate_json(halt_path.read_bytes())
    cohort = load_discovery(config.entitlement_config.corpus_root, allocation.task_id)
    accounted = config.store.budget(allocation).aggregate
    flags = admission.verdict.risk_flags
    if (not flags or state.reason != "human-review:" + flags[0]
            or flags[0] not in {"label-metadata-conflict", "unadjustable-batch-confound",
                                "subject-independence-unverified", "cohort-admission-conflict",
                                "unsupported-covariate", "missing-covariate"}
            or admission.verdict.task_id != allocation.task_id
            or admission.manifest_sha256 != cohort.manifest.manifest_sha256
            or admission.annotation_sha256 != hashlib.sha256(
                cohort.annotation.model_dump_json().encode()).hexdigest()
            or admission.mapped_gene_ids != cohort.annotation.gene_ids
            or (usage.aggregate.input_tokens, usage.aggregate.output_tokens,
                usage.aggregate.tool_calls) != (accounted.input_tokens,
                accounted.output_tokens, accounted.tool_calls)
            or halt.phase is not Phase.AUDIT_DATA or halt.reason != state.reason
            or any(tool.phase >= Phase.LOCK for tool in snapshot.tools)
            or snapshot.state.registry is not None or snapshot.release is not None):
        return None
    proof = SafeHaltRecord(run_id=snapshot.run.run_id, phase=state.phase, reason=state.reason,
        admission=ArtifactRef(path=admission_path.relative_to(workspace).as_posix(),
                             sha256=_sha(admission_path)),
        halt=ArtifactRef(path=halt_path.relative_to(workspace).as_posix(), sha256=_sha(halt_path)))
    path = workspace / "safe-halt.json"
    with path.open("x", encoding="utf-8") as destination:
        destination.write(proof.model_dump_json())
    root = config.entitlement_config.artifact_root.resolve()
    return tuple(ArtifactRef(path=item.relative_to(root).as_posix(), sha256=_sha(item))
                 for item in (admission_path, halt_path, path))


def _interrupt(store: EntitlementStore, allocation: Allocation, reason: str) -> None:
    try:
        current = store.read(allocation)
    except EntitlementRefusedError:
        return
    if current.state in (SlotState.ALLOCATED, SlotState.RESERVED, SlotState.RUNNING):
        store.interrupt(
            allocation,
            Interruption(expected_version=current.version, reason=reason),
        )


def _observed_provider_records(workspace: Path) -> tuple[ProviderIdentity, ...]:
    records: list[ProviderIdentity] = []
    for path in sorted((workspace / "role-records").glob("response-*.json")):
        response = LLMResponse.model_validate_json(path.read_bytes())
        records.append(ProviderIdentity(
            provider=response.provider,
            model=response.model,
            version=response.version,
            mode=response.mode,
        ))
    return tuple(records)


@dataclass(frozen=True, slots=True)
class _ArmPlan:
    store: EntitlementStore
    allocation: Allocation

    def __call__(self, plan: ResearchPlan, allocation: Allocation) -> PreparedPlan:
        if allocation != self.allocation:
            raise ArmAssemblyError("allocation-mismatch")
        record = self.store.read(self.allocation)
        prepared = (plan if record.plan == plan
                    else self.store.prepare_plan(self.allocation, plan))
        record = self.store.read(self.allocation)
        if record.envelope is None:
            raise ArmAssemblyError("plan-envelope-missing")
        return PreparedPlan(plan=prepared, envelope=record.envelope)


@dataclass(frozen=True, slots=True)
class _ArmLock:
    store: EntitlementStore
    allocation: Allocation
    client: HoldoutClient

    def __call__(self, request: BindingRequest) -> ScopeRecord:
        acknowledgement = EntitlementRuntime(self.store, self.allocation, self.client).lock(
            request.plan, request.registry
        )
        if acknowledgement is None:
            raise ArmAssemblyError("empty-registry-lock-missing")
        current = self.store.read(self.allocation)
        if current.state is SlotState.RESERVED:
            self.store.start_running(self.allocation, current.version)
        return acknowledgement
