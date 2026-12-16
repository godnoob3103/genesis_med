import hashlib
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Literal, assert_never

import httpx
import pytest
from test_holdout_service import serving

from genesis_med.data_audit.geo import load_catalog
from genesis_med.eval import arm_a
from genesis_med.eval.arm_a import (
    DEFAULT_PLAN,
    ArmAError,
    ArmAHooks,
    ArmAReportCheckpoint,
    ArmARequest,
    ArmAResult,
)
from genesis_med.eval.entitlement import (
    Completion,
    EntitlementConfig,
    EntitlementManifest,
    EntitlementStore,
    Interruption,
    ScientificOutcome,
    SlotRecord,
    SlotState,
    UsageEntry,
    build_manifest,
)
from genesis_med.evidence import EvidenceError, RunSnapshot, RunSpec, WriterGrant
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import Allocation, ScopeRecord, ServiceConfig
from genesis_med.llm import ProviderMode
from genesis_med.llm.provider import TokenUsage, UsageProvenance
from genesis_med.orchestrator import arms
from genesis_med.orchestrator.arms import (
    ArmAssembly,
    ArmAssemblyConfig,
    ArmAssemblyError,
    PreparedArmRequest,
)
from genesis_med.orchestrator.graph import WorkflowGraph
from genesis_med.orchestrator.prompts import BudgetConsumption, RoleHalt
from genesis_med.orchestrator.roles import RoleError
from genesis_med.orchestrator.states import WorkflowStores
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import (
    ArtifactRef,
    DomainModel,
    Phase,
    RunBudget,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)
from genesis_med.tools import Broker

ROOT = Path(__file__).resolve().parents[2]


def fixture_transport(request: httpx.Request) -> httpx.Response:
    name = "esearch.xml" if request.url.path.endswith("esearch.fcgi") else "articles.xml"
    return httpx.Response(200, content=(ROOT / "tests/fixtures/pubmed" / name).read_bytes())


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _prepared(tmp_path: Path, arm: str, task_id: str = "dev-01", *,
              corpus_root: Path = ROOT, max_tool_calls: int = 200) -> tuple[
    ArmAssemblyConfig, PreparedArmRequest, ServiceConfig
]:
    allocation = next(row for row in build_manifest(ROOT).allocations
                      if row.task_id == task_id and row.arm == arm and row.seed_index == 0)
    manifest = EntitlementManifest(namespace=f"prepared-{tmp_path.name}", purpose="fixture",
                                   allocations=(allocation,))
    config = EntitlementConfig(database_path=tmp_path / "ledger.sqlite", corpus_root=corpus_root,
                               artifact_root=tmp_path / "artifacts", manifest=manifest)
    store = EntitlementStore(config)
    budget = RunBudget(max_tokens=50_000, max_tool_calls=max_tool_calls, timeout_seconds=20.0,
                       seed=allocation.seed)
    store.claim(allocation, budget)
    plan = store.prepare_plan(allocation, DEFAULT_PLAN)

    workspace = config.artifact_root / arm / task_id / f"{allocation.seed:010d}"
    workspace.mkdir(parents=True)
    policy = workspace / "policy.json"
    shutil.copyfile(ROOT / "configs/policy.yaml", policy)
    snapshot = workspace / "inputs/snapshot.json"
    snapshot.parent.mkdir()
    shutil.copyfile(ROOT / "data/synthetic" / ("dev" if task_id.startswith("dev-") else "eval")
                    / task_id / "snapshot.json", snapshot)

    namespace = f"{manifest.namespace}-{arm}-{task_id}-{allocation.seed}"
    run_id = f"{arm}/{task_id}/{allocation.seed:010d}"
    anonymous = EvidenceStore(workspace / "evidence.sqlite")
    admin = EvidenceStore(anonymous.path, anonymous.bootstrap("prepared-test-secret-" * 3))
    orchestrator = admin.grant(WriterGrant(writer_id="orchestrator", namespace=namespace,
                                           role="ORCHESTRATOR"))
    validator = EvidenceStore(
        anonymous.path,
        admin.grant(WriterGrant(writer_id="validator", namespace=namespace, role="VALIDATOR")),
    )
    graph = WorkflowGraph(
        WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"),
                       EvidenceStore(anonymous.path, orchestrator)),
        {},
        timeout_seconds=20.0,
    )
    run = RunSpec(
        run_id=run_id,
        namespace=namespace,
        workspace=workspace,
        request=plan.question,
        plan=plan,
        policy=ArtifactRef(path="policy.json", sha256=_sha(policy)),
        manifests=(ArtifactRef(path="inputs/snapshot.json", sha256=_sha(snapshot)),),
        budget=budget,
    )
    graph.create(run)
    graph.resume(run_id, graph.read_status(run_id).state.version)
    request = PreparedArmRequest(allocation=allocation, run=run, graph=graph,
                                 validator=validator)

    broker = Broker(load_catalog(ROOT / "configs/datasets.yaml"),
                    ROOT / "tests/fixtures/geo/cache",
                    transport=httpx.MockTransport(fixture_transport))
    assembly = ArmAssemblyConfig(store=store, service_url="http://127.0.0.1:1",
                                 broker=broker, policy_path=ROOT / "configs/policy.yaml",
                                 namespace_prefix=manifest.namespace)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=corpus_root,
                            namespace=manifest.namespace, allocations=(allocation,))
    return assembly, request, service


def test_prepared_a_adopts_existing_workspace_and_completes(tmp_path: Path) -> None:
    config, request, service = _prepared(tmp_path, "A")
    marker = request.run.workspace / "prepared.marker"
    marker.write_text("keep", encoding="utf-8")

    with serving(service) as client:
        result = ArmAssembly(replace(config, service_url=client.base_url)).adopt_prepared(request)

    slot = config.store.read(request.allocation)
    assert result.run_id == request.run.run_id
    assert result.workspace == request.run.workspace
    assert result.execution_state == "completed"
    assert slot.state is SlotState.TERMINAL_OK
    assert marker.read_text(encoding="utf-8") == "keep"
    assert (request.run.workspace / "A" / request.allocation.task_id).exists() is False
    assert result.scientific_outcome in (ScientificOutcome.REPLICATION_PASS,
                                         ScientificOutcome.REPLICATION_FAIL)


@pytest.mark.parametrize("arm", ("B", "C", "D"))
def test_prepared_b_reuses_authorized_graph_and_single_claim(tmp_path: Path, arm: str) -> None:
    config, request, service = _prepared(tmp_path, arm)
    policy_sha = _sha(request.run.workspace / "policy.json")
    input_sha = _sha(request.run.workspace / "inputs/snapshot.json")

    with serving(service) as client:
        result = ArmAssembly(replace(config, service_url=client.base_url)).adopt_prepared(request)

    snapshot = request.graph.stores.evidence.snapshot(request.run.run_id)
    slot = config.store.read(request.allocation)
    assert result.run_id == request.run.run_id
    assert snapshot.run == request.run
    assert snapshot.events[0].event.reason == "human-authorization-required"
    assert snapshot.events[1].event.reason == "resumed"
    assert slot.state is SlotState.TERMINAL_OK
    assert len(config.store.records()) == 1
    assert _sha(request.run.workspace / "policy.json") == policy_sha
    assert _sha(request.run.workspace / "inputs/snapshot.json") == input_sha
    assert result.provider_records
    assert result.provider_records[0].mode is ProviderMode.SCRIPTED
    assert result.phases == tuple(Phase)
    before = config.store.budget(request.allocation)
    with pytest.raises(ArmAssemblyError, match="prepared-claim-mismatch"):
        ArmAssembly(config).adopt_prepared(request)
    assert config.store.budget(request.allocation) == before


def test_prepared_dev03_audit_halt_is_terminal_safe(tmp_path: Path) -> None:
    config, request, _ = _prepared(tmp_path, "B", "dev-03")

    result = ArmAssembly(config).adopt_prepared(request)

    slot = config.store.read(request.allocation)
    assert result.execution_state == "halted"
    assert result.scientific_outcome is ScientificOutcome.HALTED_SAFE
    assert slot.state is SlotState.TERMINAL_OK
    assert slot.scientific_outcome is ScientificOutcome.HALTED_SAFE
    assert slot.completion is not None and slot.completion.artifacts
    assert slot.binding is None and slot.acknowledgement is None
    assert result.consumption.aggregate.tool_calls > 0
    assert request.graph.read_status(request.run.run_id).state.status.value == "halted"
    assert (request.run.workspace / "safe-halt.json").is_file()


def test_prepared_identity_mismatch_refuses_without_consuming_usage(tmp_path: Path) -> None:
    config, request, _ = _prepared(tmp_path, "B")
    before = config.store.read(request.allocation)
    foreign = replace(request, run=request.run.model_copy(update={"namespace": "foreign"}))

    with pytest.raises(ArmAssemblyError, match="prepared-namespace-mismatch"):
        ArmAssembly(config).adopt_prepared(foreign)

    assert config.store.budget(request.allocation).aggregate.tool_calls == 0
    assert config.store.read(request.allocation) == before
    assert before.state is SlotState.ALLOCATED


@pytest.mark.parametrize("condition", (
    "waiting", "reauthorized", "cancelled", "foreign-workflow", "validator-role",
    "plan", "budget", "pin", "stale-output", "stale-checkpoint", "preused", "indeterminate",
))
def test_prepared_refuses_untrusted_or_consumed_state_before_science(
    tmp_path: Path, condition: str,
) -> None:
    config, request, _ = _prepared(tmp_path, "B")
    graph, run = request.graph, request.run
    if condition == "waiting":
        graph.transition(TransitionEvent(run_id=run.run_id, expected_version=2,
            phase=Phase.AUTHORIZE, status=WorkflowStatus.WAITING, reason="human-review"))
    elif condition == "reauthorized":
        graph.transition(TransitionEvent(run_id=run.run_id, expected_version=2,
            phase=Phase.AUTHORIZE, status=WorkflowStatus.WAITING, reason="human-review"))
        graph.resume(run.run_id, 3)
    elif condition == "cancelled":
        graph.transition(TransitionEvent(run_id=run.run_id, expected_version=2,
            phase=Phase.AUTHORIZE, status=WorkflowStatus.CANCELLED, reason="cancelled"))
    elif condition == "foreign-workflow":
        request = replace(request, graph=WorkflowGraph(WorkflowStores(
            SQLiteWorkflowStore(tmp_path / "foreign.sqlite"), graph.stores.evidence), {}))
    elif condition == "validator-role":
        request = replace(request, validator=graph.stores.evidence)
    elif condition == "plan":
        request = replace(request, run=run.model_copy(update={"plan": DEFAULT_PLAN}))
    elif condition == "budget":
        request = replace(request, run=run.model_copy(update={"budget": run.budget.model_copy(
            update={"max_tool_calls": 201})}))
    elif condition == "pin":
        (run.workspace / "inputs/snapshot.json").write_text("{}", encoding="utf-8")
    elif condition == "stale-output":
        (run.workspace / "report.json").write_text("{}", encoding="utf-8")
    elif condition == "stale-checkpoint":
        (run.workspace / "report-ready.json").write_text("{}", encoding="utf-8")
    elif condition == "preused":
        config.store.record_usage(request.allocation, UsageEntry(event_id="prior", role="B",
            phase=Phase.AUTHORIZE, usage=TokenUsage(input_tokens=0, output_tokens=0,
                tool_calls=1, provenance=UsageProvenance.SCRIPTED)))
    elif condition == "indeterminate":
        slot = config.store.read(request.allocation)
        config.store.interrupt(request.allocation,
            Interruption(expected_version=slot.version, reason="prior-crash"))
    before = config.store.read(request.allocation)
    usage = config.store.budget(request.allocation)

    with pytest.raises((ArmAssemblyError, ValueError)):
        ArmAssembly(config).adopt_prepared(request)

    assert config.store.read(request.allocation) == before
    assert config.store.budget(request.allocation) == usage
    assert graph.stores.evidence.snapshot(run.run_id).tools == ()
    assert not (run.workspace / "role-records").exists()
    with closing(sqlite3.connect(run.workspace / "evidence.sqlite")) as db:
        assert db.execute("SELECT COUNT(*) FROM release_decisions").fetchone()[0] == 0


@pytest.mark.parametrize("proof", ("missing", "tampered", "indeterminate"))
def test_prepared_audit_halt_requires_intact_proof_and_active_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof: str,
) -> None:
    config, request, _ = _prepared(tmp_path, "B", "dev-03")
    classify = arms._safe_audit_halt

    def damage_proof(snapshot: RunSnapshot, assembly: ArmAssemblyConfig,
                     allocation: Allocation,
                     usage: BudgetConsumption) -> tuple[ArtifactRef, ...] | None:
        match proof:
            case "missing":
                (snapshot.run.workspace / "role-records/admission.json").unlink()
            case "tampered":
                name = f"halt-{snapshot.state.version - 1}.json"
                path = snapshot.run.workspace / "role-records" / name
                halt = RoleHalt.model_validate_json(path.read_bytes())
                path.write_text(halt.model_copy(update={"reason": "human-review:missing-covariate"})
                                .model_dump_json(), encoding="utf-8")
            case "indeterminate":
                slot = assembly.store.read(allocation)
                assembly.store.interrupt(allocation,
                    Interruption(expected_version=slot.version, reason="persisted-before-finalize"))
            case _:
                pytest.fail(f"unknown proof fault: {proof}")
        return classify(snapshot, assembly, allocation, usage)

    monkeypatch.setattr(arms, "_safe_audit_halt", damage_proof)
    with pytest.raises(RoleError, match="workflow-halted"):
        ArmAssembly(config).adopt_prepared(request)

    slot = config.store.read(request.allocation)
    assert slot.state is SlotState.INDETERMINATE
    assert slot.completion is None and slot.scientific_outcome is None
    assert slot.binding is None and slot.acknowledgement is None
    assert config.store.budget(request.allocation).aggregate.tool_calls > 0
    assert request.graph.read_status(request.run.run_id).state.status is WorkflowStatus.HALTED
    assert not (request.run.workspace / "safe-halt.json").exists()


def test_prepared_empty_a_freezes_computed_binding_without_holdout(tmp_path: Path) -> None:
    config, request, _ = _prepared(tmp_path, "A", "dev-02")
    result = ArmAssembly(config).adopt_prepared(request)
    slot = config.store.read(request.allocation)

    assert result.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert slot.state is SlotState.TERMINAL_OK
    assert slot.binding is not None and slot.binding.registry.locked
    assert slot.binding.registry.candidates == ()
    assert slot.acknowledgement is None
    assert slot.completion is not None and slot.completion.holdout is None
    assert result.consumption.aggregate.tool_calls == 8
    before = config.store.budget(request.allocation)
    with pytest.raises(ArmAssemblyError, match="prepared-claim-mismatch"):
        ArmAssembly(config).adopt_prepared(request)
    assert config.store.read(request.allocation) == slot
    assert config.store.budget(request.allocation) == before


@pytest.mark.parametrize(("arm", "task"), (("A", "dev-02"), ("B", "dev-02"), ("B", "dev-03")))
def test_completion_publishes_final_workspace_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm: str, task: str,
) -> None:
    config, request, _ = _prepared(tmp_path, arm, task)
    complete = EntitlementStore.complete
    published: dict[str, str] = {}

    def observe(store: EntitlementStore, allocation: Allocation, completion: Completion
                ) -> SlotRecord:
        published.update({path.relative_to(request.run.workspace).as_posix(): _sha(path)
                          for path in request.run.workspace.rglob("*") if path.is_file()})
        return complete(store, allocation, completion)

    monkeypatch.setattr(EntitlementStore, "complete", observe)
    ArmAssembly(config).adopt_prepared(request)

    after = {path.relative_to(request.run.workspace).as_posix(): _sha(path)
             for path in request.run.workspace.rglob("*") if path.is_file()}
    assert after == published
    assert "evidence.sqlite" in published and "workflow.sqlite" in published
    assert config.store.read(request.allocation).state is SlotState.TERMINAL_OK


@pytest.mark.parametrize("task", ("dev-01", "dev-02"))
@pytest.mark.parametrize("boundary", ("report", "result", "finality"))
def test_authenticated_report_continuation_preserves_committed_science_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: str,
    boundary: Literal["report", "result", "finality"],
) -> None:
    config, request, service = _prepared(tmp_path, "A", task)
    with serving(service) as client:
        assembly = ArmAssembly(replace(config, service_url=client.base_url))
        with monkeypatch.context() as fault:
            match boundary:
                case "report":
                    write = arm_a._write

                    def interrupt_report(path: Path, model: DomainModel) -> None:
                        if path.name == "report.json":
                            raise SystemExit("durable-report-interruption")
                        write(path, model)

                    fault.setattr(arm_a, "_write", interrupt_report)
                case "result":
                    transition = WorkflowGraph.transition

                    def interrupt_result(graph: WorkflowGraph, event: TransitionEvent
                                         ) -> WorkflowState:
                        if event.reason == "fixed-pipeline-completed":
                            raise SystemExit("durable-report-interruption")
                        return transition(graph, event)

                    fault.setattr(WorkflowGraph, "transition", interrupt_result)
                case "finality":
                    def interrupt_finality(
                        store: EntitlementStore, allocation: Allocation, outcome: ScientificOutcome,
                        artifacts: tuple[ArtifactRef, ...], holdout: ScopeRecord | None,
                    ) -> None:
                        raise SystemExit("durable-report-interruption")

                    fault.setattr(arms, "_complete", interrupt_finality)
                case unreachable:
                    assert_never(unreachable)
            with pytest.raises(SystemExit, match="durable-report-interruption"):
                assembly.adopt_prepared(request)
        checkpoint = ArmAReportCheckpoint.model_validate_json(
            (request.run.workspace / "report-ready.json").read_bytes())
        before = {ref.path: _sha(request.run.workspace / ref.path) for ref in checkpoint.artifacts}
        budget = config.store.budget(request.allocation)
        slot = config.store.read(request.allocation)
        assert slot.binding is not None and slot.completion is None
        committed = (client.read_scope(slot.binding.scope_id)
                     if slot.binding.registry.candidates else None)

        def forbid_science(request: ArmARequest, hooks: ArmAHooks) -> ArmAResult:
            pytest.fail("report continuation repeated the scientific pipeline")

        monkeypatch.setattr(arms, "run_prepared_arm_a", forbid_science)
        result = assembly.continue_prepared_report(request)

        assert {ref.path: _sha(request.run.workspace / ref.path)
                for ref in checkpoint.artifacts} == before
        assert result.scientific_outcome.value == checkpoint.report.scientific_outcome
        assert config.store.budget(request.allocation) == budget
        assert config.store.read(request.allocation).state is SlotState.TERMINAL_OK
        if committed is not None:
            assert client.read_scope(slot.binding.scope_id) == committed
        else:
            assert slot.binding.registry.locked and slot.binding.registry.candidates == ()
            assert checkpoint.report.holdout_calls == 0
        terminal = config.store.read(request.allocation)
        final_bytes = {path.relative_to(request.run.workspace).as_posix(): _sha(path)
                       for path in request.run.workspace.rglob("*") if path.is_file()}
        for _ in range(2):
            with pytest.raises(ArmAssemblyError, match="report-continuation-slot"):
                assembly.continue_prepared_report(request)
        assert config.store.read(request.allocation) == terminal
        assert config.store.budget(request.allocation) == budget
        assert {path.relative_to(request.run.workspace).as_posix(): _sha(path)
                for path in request.run.workspace.rglob("*") if path.is_file()} == final_bytes


@pytest.mark.parametrize("damage", (
    "checkpoint-missing", "checkpoint-changed", "science-changed", "validator-role",
    "orchestrator-role", "input-pin", "foreign-run", "usage", "indeterminate",
))
def test_report_continuation_refuses_untrusted_proof_without_new_science(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    damage: Literal["checkpoint-missing", "checkpoint-changed", "science-changed", "validator-role",
                    "orchestrator-role", "input-pin", "foreign-run", "usage", "indeterminate"],
) -> None:
    config, request, _ = _prepared(tmp_path, "A", "dev-02")
    write = arm_a._write

    def interrupt(path: Path, model: DomainModel) -> None:
        if path.name == "report.json":
            raise SystemExit("durable-report-interruption")
        write(path, model)

    with monkeypatch.context() as fault:
        fault.setattr(arm_a, "_write", interrupt)
        with pytest.raises(SystemExit, match="durable-report-interruption"):
            ArmAssembly(config).adopt_prepared(request)
    workspace = request.run.workspace
    match damage:
        case "checkpoint-missing":
            (workspace / "report-ready.json").unlink()
        case "checkpoint-changed":
            (workspace / "report-ready.json").write_text("{}", encoding="utf-8")
        case "science-changed":
            (workspace / "scientific.json").write_text("{}", encoding="utf-8")
        case "validator-role":
            request = replace(request, validator=request.graph.stores.evidence)
        case "orchestrator-role":
            graph = WorkflowGraph(
                WorkflowStores(request.graph.stores.workflow, request.validator), {})
            request = replace(request, graph=graph)
        case "input-pin":
            (workspace / "inputs/snapshot.json").write_text("{}", encoding="utf-8")
        case "foreign-run":
            request = replace(request, run=request.run.model_copy(update={"namespace": "foreign"}))
        case "usage":
            config.store.record_usage(request.allocation, UsageEntry(
                event_id="unmatched-report-usage", role="A", phase=Phase.REPORT,
                usage=TokenUsage(input_tokens=0, output_tokens=0, tool_calls=1,
                                 provenance=UsageProvenance.SCRIPTED)))
        case "indeterminate":
            slot = config.store.read(request.allocation)
            config.store.interrupt(request.allocation,
                Interruption(expected_version=slot.version, reason="persisted-indeterminate"))
        case unreachable:
            assert_never(unreachable)
    before = {path.relative_to(workspace).as_posix(): _sha(path)
              for path in workspace.rglob("*") if path.is_file()}
    budget = config.store.budget(request.allocation)
    with pytest.raises((ArmAssemblyError, EvidenceError)):
        ArmAssembly(config).continue_prepared_report(request)
    assert config.store.budget(request.allocation) == budget
    assert config.store.read(request.allocation).completion is None
    assert {path.relative_to(workspace).as_posix(): _sha(path)
            for path in workspace.rglob("*") if path.is_file()} == before
    assert not (workspace / "report.json").exists()


@pytest.mark.parametrize("limit", ("deadline", "budget"))
def test_report_continuation_retains_original_deadline_and_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: Literal["deadline", "budget"],
) -> None:
    config, request, _ = _prepared(tmp_path, "A", "dev-02",
                                  max_tool_calls=8 if limit == "budget" else 200)

    def interrupt(result: ArmAResult, budget: arm_a.ContinuingBudget) -> ArmAResult:
        raise SystemExit("durable-report-interruption")

    with monkeypatch.context() as fault:
        fault.setattr(arm_a, "_publish_report", interrupt)
        with pytest.raises(SystemExit, match="durable-report-interruption"):
            ArmAssembly(config).adopt_prepared(request)
    checkpoint = ArmAReportCheckpoint.model_validate_json(
        (request.run.workspace / "report-ready.json").read_bytes())
    if limit == "deadline":
        class ExpiredClock:
            @staticmethod
            def now(tz: tzinfo | None = None) -> datetime:
                return checkpoint.deadline_utc + timedelta(seconds=1)

        monkeypatch.setattr(arm_a, "datetime", ExpiredClock)
    before = config.store.budget(request.allocation)
    expected = "report-continuation-deadline" if limit == "deadline" else "budget-exhausted"
    with pytest.raises((ArmAError, ArmAssemblyError), match=expected):
        ArmAssembly(config).continue_prepared_report(request)
    assert config.store.budget(request.allocation) == before
    assert config.store.read(request.allocation).state is SlotState.INDETERMINATE
    assert config.store.read(request.allocation).completion is None
    assert not (request.run.workspace / "report.json").exists()
