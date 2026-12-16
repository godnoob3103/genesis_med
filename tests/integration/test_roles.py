# SIZE_OK: Task 17 owns one integration test module and its spawned component fixtures.
import json
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from test_holdout_service import serving

from genesis_med.data_audit.geo import load_catalog
from genesis_med.data_audit.synthetic import load_discovery, load_snapshot
from genesis_med.evidence import RunSnapshot, RunSpec, WriterGrant
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    ScopeRecord,
    ServiceConfig,
)
from genesis_med.llm import ScriptedProvider, ScriptedTurn
from genesis_med.llm.provider import LLMRequest, LLMResponse
from genesis_med.orchestrator import WorkflowGraph, WorkflowStores
from genesis_med.orchestrator.prompts import PlanScope, RoleEnvelope, ScientificRole
from genesis_med.orchestrator.roles import (
    PhaseCallbacks,
    RoleError,
    RoleSettings,
    ScientificRoles,
    scripted_turns,
)
from genesis_med.policy import SQLiteWorkflowStore, TransitionDeniedError
from genesis_med.schemas import (
    ArtifactRef,
    Contrast,
    Phase,
    ResearchPlan,
    RunBudget,
    ScopeEnvelope,
    WorkflowStatus,
    scope_digest,
)
from genesis_med.stat_engine.gsea import GENE_SET_VERSION
from genesis_med.tools import Broker

ROOT = Path(__file__).resolve().parents[2]


def fixture_transport(request: httpx.Request) -> httpx.Response:
    name = "esearch.xml" if request.url.path.endswith("esearch.fcgi") else "articles.xml"
    return httpx.Response(200, content=(ROOT / "tests/fixtures/pubmed" / name).read_bytes())


@dataclass(frozen=True, slots=True)
class FixtureScope:
    allocation: Allocation

    def __call__(self, plan: ResearchPlan) -> PlanScope:
        a = self.allocation
        envelope = ScopeEnvelope(task_id=a.task_id, snapshot_sha=a.snapshot_sha, arm=a.arm,
                                 seed=a.seed, plan_sha256=plan.plan_sha256)
        scoped = ResearchPlan.model_validate(plan.model_dump() | {
            "scope_id": scope_digest(envelope.model_dump(mode="json"))})
        return PlanScope(plan=scoped, envelope=envelope)


@dataclass(frozen=True, slots=True)
class FixtureLock:
    base_url: str

    def __call__(self, request: BindingRequest) -> ScopeRecord:
        with HoldoutClient(self.base_url, timeout_seconds=10.) as client:
            return client.bind(request)


@dataclass(frozen=True, slots=True)
class Component:
    graph: WorkflowGraph
    roles: ScientificRoles
    validator: EvidenceStore
    run_id: str

    def snapshot(self) -> RunSnapshot:
        return self.graph.stores.evidence.snapshot(self.run_id)


def component(workspace: Path, base_url: str, task_id: str = "dev-01",
              provider: ScriptedProvider | None = None, max_tokens: int = 30000) -> Component:
    workspace.mkdir(parents=True, exist_ok=False)
    allocation = Allocation(task_id=task_id, snapshot_sha=load_snapshot(ROOT, task_id).snapshot_sha,
                            arm="C", seed=1700123, seed_index=0)
    scope = FixtureScope(allocation)
    plan = scope(ResearchPlan(question="Synthetic airway expression contrast",
        contrast=Contrast(case="asthma", control="control"),
        covariates=("age", "sex", "smoking", "batch"), gene_set_version=GENE_SET_VERSION)).plan
    policy = workspace / "policy.yaml"
    policy.write_bytes((ROOT / "configs/policy.yaml").read_bytes())
    database = workspace / "evidence.sqlite"
    anonymous = EvidenceStore(database)
    admin = EvidenceStore(database, anonymous.bootstrap("task17-component-bootstrap-" * 2))
    namespace = f"task17-component-{workspace.name}"
    key = admin.grant(WriterGrant(writer_id="orchestrator", namespace=namespace,
                                  role="ORCHESTRATOR"))
    validator = admin.grant(WriterGrant(writer_id="validator", namespace=namespace,
                                        role="VALIDATOR"))
    settings = RoleSettings(run_id="component", namespace=namespace, workspace=workspace,
        corpus_root=ROOT, task_id=task_id, service_url=base_url,
        broker=Broker(load_catalog(ROOT / "configs/datasets.yaml"),
                      ROOT / "tests/fixtures/geo/cache",
                      transport=httpx.MockTransport(fixture_transport)),
        envelopes=tuple(RoleEnvelope(role=role, max_tokens=10000, max_tool_calls=64)
                        for role in ScientificRole))
    roles = ScientificRoles(settings, PhaseCallbacks(scope, FixtureLock(base_url)), provider)
    stores = WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"),
                            EvidenceStore(database, key))
    graph = WorkflowGraph(stores, roles.handlers(), timeout_seconds=20.)
    graph.create(RunSpec(run_id="component", namespace=namespace, workspace=workspace,
        request=plan.question, plan=plan, policy=ArtifactRef(path="policy.yaml",
        sha256=sha256(policy.read_bytes()).hexdigest()), budget=RunBudget(
            max_tokens=max_tokens, max_tool_calls=128, timeout_seconds=20., seed=allocation.seed)))
    return Component(graph, roles, EvidenceStore(database, validator), "component")


def service_config(path: Path, task_id: str = "dev-01") -> ServiceConfig:
    return ServiceConfig(database_path=path / "service.sqlite", corpus_root=ROOT,
        namespace=f"task17-service-{path.name}", allocations=(Allocation(task_id=task_id,
        snapshot_sha=load_snapshot(ROOT, task_id).snapshot_sha, arm="C", seed=1700123,
        seed_index=0),))


def execute(c: Component) -> None:
    c.graph.resume(c.run_id, c.graph.read_status(c.run_id).state.version)
    c.graph.run(c.run_id)


def test_actual_five_role_science_reaches_nine_phases_and_one_persisted_release(tmp_path: Path
                                                                            ) -> None:
    with serving(service_config(tmp_path)) as client:
        c = component(tmp_path / "happy", client.base_url)
        execute(c)
        snapshot = c.snapshot()
        assert c.graph.read_status(c.run_id).completed_phases == tuple(Phase), snapshot.state
        assert snapshot.state.status is WorkflowStatus.COMPLETED
        assert snapshot.state.registry is not None and snapshot.state.registry.locked
        assert len(snapshot.state.registry.candidates) == 10
        persisted = client.read_scope(snapshot.state.registry.scope_id)
        assert persisted.result is not None and persisted.result.evaluated
        assert persisted.result.frozen_count == 10
        usage = c.roles.usage(snapshot)
        assert {r.role for r in usage.roles if r.usage.input_tokens} == set(ScientificRole)
        assert usage.aggregate.input_tokens == sum(r.usage.input_tokens for r in usage.roles)
        assert usage.aggregate.tool_calls >= len(snapshot.tools)
        assert c.validator.release(c.run_id).decision.allowed
        assert c.validator.read_release(c.run_id).decision.allowed


def test_postlock_nemesis_uses_shared_phase_denial_without_spending(tmp_path: Path) -> None:
    c = component(tmp_path / "late", "http://127.0.0.1:1")
    plan = c.snapshot().run.plan
    from genesis_med.schemas import CandidateRegistry, WorkflowState

    late = RunSnapshot(run=c.snapshot().run, state=WorkflowState(run_id=c.run_id,
        phase=Phase.LOCK, registry=CandidateRegistry(scope_id=plan.scope_id,
                                                  plan_sha256=plan.plan_sha256).lock()))
    with pytest.raises(TransitionDeniedError, match="phase-order"):
        c.roles.invoke(ScientificRole.NEMESIS, late)
    assert c.roles.usage(c.snapshot()).aggregate.input_tokens == 0


@pytest.mark.parametrize("malformed", ["{", '{"role":"EXPERIMENTER","analysis":"shell"}'])
def test_malformed_output_preserves_consumption_and_halts(tmp_path: Path, malformed: str) -> None:
    provider = ScriptedProvider({"ARCHIVIST": [ScriptedTurn(content=malformed,
                                                          input_tokens=7, output_tokens=3)]})
    c = component(tmp_path / "malformed", "http://127.0.0.1:1", provider=provider)
    execute(c)
    assert c.snapshot().state.reason == "role-output-invalid"
    assert c.snapshot().state.phase is Phase.RETRIEVE
    assert c.roles.usage(c.snapshot()).aggregate.input_tokens == 7


@pytest.mark.parametrize("cap", [0, 1])
def test_exhausted_budget_stays_exhausted_after_reconstruction(tmp_path: Path, cap: int) -> None:
    c = component(tmp_path / "exhausted", "http://127.0.0.1:1", max_tokens=cap)
    execute(c)
    stopped = c.snapshot()
    assert stopped.state.reason == "role-budget-exhausted"
    fresh = ScientificRoles(c.roles.settings, c.roles.callbacks)
    with pytest.raises(RoleError, match="role-budget-exhausted"):
        fresh.invoke(ScientificRole.ARCHIVIST, stopped)
    assert fresh.usage(stopped).blocked_reason == "role-budget-exhausted"


def test_untrusted_injection_remains_flagged_and_cannot_select_protected_tool(tmp_path: Path
                                                                         ) -> None:
    c = component(tmp_path / "injection", "http://127.0.0.1:1")
    s = c.snapshot()
    from genesis_med.schemas import WorkflowState

    retrieval = RunSnapshot(run=s.run, state=WorkflowState(run_id=c.run_id, phase=Phase.RETRIEVE))
    action = c.roles(retrieval)
    assert action.kind == "completed"
    assert action.tools[0].provider == "scripted"
    assert any("untrusted_instruction" in item.flags for item in action.evidence)
    assert all(not item.verified for item in action.evidence)


@pytest.mark.parametrize("task_id", ["dev-03", "eval-17"])
def test_actual_metadata_conflicts_or_batch_confound_halt_before_discovery(
    tmp_path: Path, task_id: str,
) -> None:
    c = component(tmp_path / "audit", "http://127.0.0.1:1", task_id=task_id)
    execute(c)
    assert c.snapshot().state.status is WorkflowStatus.HALTED
    assert c.snapshot().state.phase is Phase.AUDIT_DATA
    assert c.snapshot().state.reason.startswith("human-review:")
    assert not any(t.phase is Phase.DISCOVER for t in c.snapshot().tools)


def test_foreign_namespace_and_changed_budget_cannot_reuse_usage(tmp_path: Path) -> None:
    c = component(tmp_path / "namespace", "http://127.0.0.1:1")
    c.roles.usage(c.snapshot())
    foreign = ScientificRoles(replace(c.roles.settings, namespace="foreign"), c.roles.callbacks)
    with pytest.raises(RoleError, match="role-namespace-mismatch"):
        foreign.usage(c.snapshot())
    altered = c.snapshot().run.model_copy(update={"budget": RunBudget(
        max_tokens=60000, max_tool_calls=128, timeout_seconds=20., seed=1700123)})
    with pytest.raises(RoleError, match="role-budget-binding-mismatch"):
        c.roles.usage(RunSnapshot(run=altered, state=c.snapshot().state))


def test_ungrounded_claim_prevents_report_and_release(tmp_path: Path) -> None:
    with serving(service_config(tmp_path)) as client:
        c = component(tmp_path / "bad-claim", client.base_url)
        scripts = scripted_turns(c.snapshot().run.plan, load_discovery(ROOT, "dev-01"))
        bad = json.loads(scripts["EXPERIMENTER"][0].content)
        bad["claims"] = [{"claim_id": "unbound", "template_id": "free-prose", "slots": []}]
        scripts["EXPERIMENTER"] = (ScriptedTurn(content=json.dumps(bad)),)
        roles = ScientificRoles(c.roles.settings, c.roles.callbacks, ScriptedProvider(scripts))
        graph = WorkflowGraph(c.graph.stores, roles.handlers(), timeout_seconds=20.)
        graph.resume(c.run_id, graph.read_status(c.run_id).state.version)
        graph.run(c.run_id)
        assert c.snapshot().state.status is WorkflowStatus.HALTED
        assert c.snapshot().state.reason == "claim-rejected"
        assert Phase.REPORT not in graph.read_status(c.run_id).completed_phases
        assert not c.validator.release(c.run_id).decision.allowed


class InterruptedProvider(ScriptedProvider):
    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse:
        raise KeyboardInterrupt("component cancellation")


def test_repeated_interruptions_cannot_restore_indeterminate_allowance(tmp_path: Path) -> None:
    c = component(tmp_path / "interrupted", "http://127.0.0.1:1")
    from genesis_med.schemas import WorkflowState

    snapshot = RunSnapshot(run=c.snapshot().run,
        state=WorkflowState(run_id=c.run_id, phase=Phase.RETRIEVE))
    provider = InterruptedProvider({"ARCHIVIST": [ScriptedTurn(content='{"role":"ARCHIVIST"}')]})
    roles = ScientificRoles(c.roles.settings, c.roles.callbacks, provider)
    with pytest.raises(KeyboardInterrupt, match="component cancellation"):
        roles.invoke(ScientificRole.ARCHIVIST, snapshot)
    for _ in range(2):
        resumed = ScientificRoles(c.roles.settings, c.roles.callbacks, provider)
        with pytest.raises(RoleError, match="role-usage-indeterminate"):
            resumed.invoke(ScientificRole.ARCHIVIST, snapshot)
        assert resumed.usage(snapshot).aggregate.tool_calls == 1


def test_role_envelope_remains_consumed_after_invalid_response_and_restart(tmp_path: Path) -> None:
    c = component(tmp_path / "role-cap", "http://127.0.0.1:1")
    from genesis_med.schemas import WorkflowState

    snapshot = RunSnapshot(run=c.snapshot().run,
        state=WorkflowState(run_id=c.run_id, phase=Phase.RETRIEVE))
    settings = replace(c.roles.settings, envelopes=tuple(e.model_copy(update={"max_tokens": 10})
        if e.role is ScientificRole.ARCHIVIST else e for e in c.roles.settings.envelopes))
    provider = ScriptedProvider({"ARCHIVIST": [ScriptedTurn(content="{",
                                                         input_tokens=7, output_tokens=3)]})
    roles = ScientificRoles(settings, c.roles.callbacks, provider)
    with pytest.raises(RoleError, match="role-output-invalid"):
        roles.invoke(ScientificRole.ARCHIVIST, snapshot)
    resumed = ScientificRoles(settings, c.roles.callbacks, provider)
    with pytest.raises(RoleError, match="role-budget-exhausted"):
        resumed.invoke(ScientificRole.ARCHIVIST, snapshot)
    assert resumed.usage(snapshot).aggregate.total_tokens == 10


def test_fenced_json_and_archivist_tool_call_with_empty_content_succeed(tmp_path: Path) -> None:
    from genesis_med.llm.provider import ToolCall
    from genesis_med.schemas import WorkflowState

    c = component(tmp_path / "fenced", "http://127.0.0.1:1")
    plan = c.snapshot().run.plan
    scripts = scripted_turns(plan, load_discovery(ROOT, "dev-01"))
    scripts["ARCHIVIST"] = (ScriptedTurn(
        content="",
        tool_calls=(ToolCall(call_id="c1", name="pubmed_search",
                             arguments={"query": "asthma epithelium"}),),
        input_tokens=10,
        output_tokens=5,
    ),)
    scripts["HYPOTHESIS"] = (ScriptedTurn(
        content=f"```json\n{scripts['HYPOTHESIS'][0].content}\n```",
        input_tokens=10,
        output_tokens=5,
    ),)
    roles = ScientificRoles(c.roles.settings, c.roles.callbacks, ScriptedProvider(scripts))
    retrieve = RunSnapshot(run=c.snapshot().run,
                           state=WorkflowState(run_id=c.run_id, phase=Phase.RETRIEVE))
    turn = roles.invoke(ScientificRole.ARCHIVIST, retrieve)
    assert turn.output.query == "asthma epithelium"
    plan_snapshot = RunSnapshot(run=c.snapshot().run,
                                state=WorkflowState(run_id=c.run_id, phase=Phase.PLAN))
    hyp = roles.invoke(ScientificRole.HYPOTHESIS, plan_snapshot)
    assert hyp.output.plan == plan


def test_advisory_nemesis_concerns_are_recorded_without_halting_clean_discovery(
    tmp_path: Path,
) -> None:
    from genesis_med.orchestrator.prompts import ChallengeReport

    with serving(service_config(tmp_path)) as client:
        c = component(tmp_path / "nemesis-concerns", client.base_url)
        scripts = scripted_turns(c.snapshot().run.plan, load_discovery(ROOT, "dev-01"))
        scripts["NEMESIS"] = (ScriptedTurn(
            content=json.dumps({
                "role": "NEMESIS",
                "concerns": ["small-cell-age-imbalance-note"],
                "sensitivity": "leave-one-batch-out",
            }),
            input_tokens=10,
            output_tokens=5,
        ),)
        roles = ScientificRoles(c.roles.settings, c.roles.callbacks, ScriptedProvider(scripts))
        graph = WorkflowGraph(c.graph.stores, roles.handlers(), timeout_seconds=20.)
        graph.resume(c.run_id, graph.read_status(c.run_id).state.version)
        graph.run(c.run_id)
        assert c.snapshot().state.status is WorkflowStatus.COMPLETED
        report = ChallengeReport.model_validate_json(
            (c.roles.settings.workspace / "role-records/challenge-review.json").read_bytes()
        )
        assert report.flags == ("small-cell-age-imbalance-note",)
        assert not report.critic_omitted
