import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

import httpx
import pytest
from test_holdout_service import serving

from genesis_med.data_audit.geo import load_catalog
from genesis_med.data_audit.synthetic import load_discovery, load_snapshot
from genesis_med.eval.entitlement import (
    EntitlementConfig,
    EntitlementManifest,
    EntitlementRefusedError,
    EntitlementStore,
    ScientificOutcome,
    SlotState,
    build_manifest,
)
from genesis_med.holdout_service import BindingRequest, ServiceConfig
from genesis_med.llm import ScriptedProvider
from genesis_med.llm.provider import LLMRequest, LLMResponse, MessageRole, ProviderMode
from genesis_med.orchestrator.arms import (
    ArmAssembly,
    ArmAssemblyConfig,
    ArmNamespace,
    ArmRunRequest,
    FairnessError,
    NamespaceAccessError,
    assemble_arms,
)
from genesis_med.orchestrator.prompts import ChallengeReport
from genesis_med.orchestrator.roles import RoleError, scripted_turns
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import Phase, ResearchPlan, RunBudget
from genesis_med.stat_engine.gsea import GMT_PATH
from genesis_med.tools import Broker

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class TracedProvider:
    trace: Path
    model: str = "scripted"
    interrupt_step: int | None = None

    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse:
        if request.step == self.interrupt_step:
            raise KeyboardInterrupt
        context = json.loads(request.messages[-1].content)
        plan = ResearchPlan.model_validate_json(json.dumps(context["plan"]))
        response = ScriptedProvider(
            scripted_turns(plan, load_discovery(ROOT, "dev-01")), model=self.model
        ).complete(request, budget)
        (self.trace / f"{request.role}-{request.step}.json").write_text(
            request.model_dump_json(), encoding="utf-8"
        )
        return response


def fixture_transport(request: httpx.Request) -> httpx.Response:
    name = "esearch.xml" if request.url.path.endswith("esearch.fcgi") else "articles.xml"
    return httpx.Response(200, content=(ROOT / "tests/fixtures/pubmed" / name).read_bytes())


@dataclass(frozen=True, slots=True)
class AssemblyFixture:
    config: ArmAssemblyConfig
    service: ServiceConfig
    requests: tuple[ArmRunRequest, ...]


@pytest.fixture
def assembly_fixture(tmp_path: Path) -> AssemblyFixture:
    allocations = tuple(
        allocation
        for allocation in build_manifest(ROOT).allocations
        if allocation.task_id == "dev-01" and allocation.seed_index == 0
    )
    manifest = EntitlementManifest(
        namespace=f"task19-{tmp_path.name}",
        purpose="fixture",
        allocations=allocations,
    )
    entitlement = EntitlementConfig(
        database_path=tmp_path / "ledger.sqlite",
        corpus_root=ROOT,
        artifact_root=tmp_path / "artifacts",
        manifest=manifest,
    )
    store = EntitlementStore(entitlement)
    broker = Broker(
        load_catalog(ROOT / "configs/datasets.yaml"),
        ROOT / "tests/fixtures/geo/cache",
        transport=httpx.MockTransport(fixture_transport),
    )
    config = ArmAssemblyConfig(
        store=store,
        service_url="http://127.0.0.1:1",
        broker=broker,
        policy_path=ROOT / "configs/policy.yaml",
        namespace_prefix=f"task19-{tmp_path.name}",
    )
    requests = tuple(
        ArmRunRequest(
            allocation=allocation,
            budget=RunBudget(
                max_tokens=50_000,
                max_tool_calls=200,
                timeout_seconds=20.0,
                seed=allocation.seed,
            ),
            score_rules_path=ROOT / "configs/score.yaml",
            gmt_path=GMT_PATH,
        )
        for allocation in allocations
    )
    service = ServiceConfig(
        database_path=tmp_path / "holdout.sqlite",
        corpus_root=ROOT,
        namespace=manifest.namespace,
        allocations=allocations,
    )
    return AssemblyFixture(config=config, service=service, requests=requests)


def test_fairness_mismatch_is_refused_before_any_allocation_is_claimed(
    assembly_fixture: AssemblyFixture,
) -> None:
    changed_budget = assembly_fixture.requests[2].budget.model_copy(
        update={"max_tool_calls": 201}
    )
    changed = assembly_fixture.requests[2].model_copy(update={"budget": changed_budget})

    with pytest.raises(FairnessError, match="fairness-mismatch"):
        ArmAssembly(assembly_fixture.config).run_all(
            (*assembly_fixture.requests[:2], changed, assembly_fixture.requests[3])
        )

    assert assembly_fixture.config.store.records() == ()


def test_namespace_facade_rejects_foreign_owner_traversal_and_alias_paths(
    tmp_path: Path,
) -> None:
    namespace = ArmNamespace(namespace="task19-owner", workspace=tmp_path)

    with pytest.raises(NamespaceAccessError, match="namespace-workspace-mismatch"):
        namespace.resolve("task19-owner", "workspace", "result.json")
    with pytest.raises(NamespaceAccessError, match="namespace-owner-mismatch"):
        namespace.resolve("task19-foreign", "workspace", "result.json")
    with pytest.raises(NamespaceAccessError, match="namespace-traversal"):
        namespace.resolve("task19-owner", "workspace", "../foreign.json")
    with pytest.raises(NamespaceAccessError, match="namespace-alias"):
        namespace.resolve("task19-owner", "workspace", "C:/foreign.json")


def test_four_arm_assembly_uses_real_service_and_preserves_arm_differences(
    assembly_fixture: AssemblyFixture,
) -> None:
    with serving(assembly_fixture.service) as client:
        config = replace(assembly_fixture.config, service_url=client.base_url)
        results = assemble_arms(config, assembly_fixture.requests)

        assert tuple(result.arm for result in results) == ("A", "B", "C", "D")
        assert len({result.namespace for result in results}) == 4
        assert len({result.workspace for result in results}) == 4
        assert all(result.execution_state == "completed" for result in results)
        assert all(result.scientific_outcome is not None for result in results)
        assert tuple(result.phases for result in results[1:]) == (
            tuple(Phase),
            tuple(Phase),
            tuple(Phase),
        )
        assert results[0].fairness is None
        assert all(result.fairness is not None for result in results[1:])
        assert all(result.release is not None and result.release.decision.allowed
                   for result in results[1:])
        assert all(record.provider_records for record in results[1:])
        assert all(record.provider_records[0].mode is ProviderMode.SCRIPTED
                   for record in results[1:])
        assert len(results[1].provider_records) == 4
        assert len(results[2].provider_records) == 5
        assert len(results[3].provider_records) == 4

        c_challenge = ChallengeReport.model_validate_json(
            (results[2].workspace / "role-records/challenge-review.json").read_bytes()
        )
        d_challenge = ChallengeReport.model_validate_json(
            (results[3].workspace / "role-records/challenge-review.json").read_bytes()
        )
        assert not c_challenge.critic_omitted
        assert d_challenge.critic_omitted

        for result in results:
            slot = assembly_fixture.config.store.read(result.allocation)
            assert slot.state is SlotState.TERMINAL_OK
            assert slot.completion is not None
            assert slot.completion.artifacts
            assert slot.binding is not None
            assert slot.acknowledgement is not None
            committed = client.read_scope(slot.binding.scope_id)
            assert committed.state.value.startswith("terminal_")
            assert committed.result is not None

        assert all(
            result.consumption.aggregate.tool_calls > 0 for result in results
        )
        assert load_snapshot(ROOT, "dev-01").snapshot_sha == (
            assembly_fixture.requests[0].allocation.snapshot_sha
        )

        b, c = results[1:3]
        local = ArmNamespace(b.namespace, b.workspace)
        assert local.resolve(b.namespace, "workspace", "result.json") == (
            b.workspace / "workspace/result.json"
        ).resolve()
        assert len(local.history(b.namespace, b.run_id)) == 20
        assert len(ArmNamespace(c.namespace, c.workspace).history(c.namespace, c.run_id)) == 20
        with pytest.raises(NamespaceAccessError, match="namespace-run-mismatch"):
            local.history(b.namespace, c.run_id)
        with pytest.raises(NamespaceAccessError, match="namespace-workspace-mismatch"):
            ArmNamespace(b.namespace, c.workspace).history(b.namespace, c.run_id)
        for category in ("db", "history", "memory", "cache", "workspace", "bundle"):
            directory = c.workspace / category
            directory.mkdir(exist_ok=True)
            (directory / "sentinel.txt").write_text(f"C-{category}", encoding="utf-8")
            foreign = ArmNamespace(b.namespace, c.workspace)
            with pytest.raises(NamespaceAccessError, match="namespace-workspace-mismatch"):
                foreign.resolve(b.namespace, category, "sentinel.txt")


def test_b_preserves_one_agent_conversation_across_sequential_turns(
    assembly_fixture: AssemblyFixture, tmp_path: Path,
) -> None:
    trace = tmp_path / "trace"
    trace.mkdir()
    with serving(assembly_fixture.service) as client:
        config = replace(assembly_fixture.config, service_url=client.base_url,
                         provider=TracedProvider(trace))
        result = ArmAssembly(config).run(assembly_fixture.requests[1])

    requests = tuple(LLMRequest.model_validate_json(path.read_bytes())
                     for path in sorted(trace.glob("*.json")))
    assert len({request.role for request in requests}) == 1
    assert tuple(request.step for request in requests) == (0, 1, 2, 3)
    assert all(request.tools == requests[0].tools for request in requests)
    assert requests[0].tools
    for previous, current in pairwise(requests):
        assert current.messages[:-2] == previous.messages
        assert current.messages[-2].role is MessageRole.ASSISTANT
        assert current.messages[-1].role is MessageRole.USER
    assert result.consumption.aggregate.total_tokens == (
        config.store.budget(result.allocation).aggregate.total_tokens
    )


@pytest.mark.parametrize("index", (1, 2, 3))
def test_interrupted_usage_survives_budget_stop_and_repeated_claims(
    assembly_fixture: AssemblyFixture, index: int,
) -> None:
    request = assembly_fixture.requests[index]
    request = request.model_copy(update={"budget": request.budget.model_copy(
        update={"max_tool_calls": 4})})
    assembly = ArmAssembly(assembly_fixture.config)

    with pytest.raises(RoleError, match="workflow-halted"):
        assembly.run(request)

    store = assembly_fixture.config.store
    before = store.budget(request.allocation)
    assert before.aggregate.input_tokens > 0
    assert before.aggregate.tool_calls == 4
    assert store.read(request.allocation).state is SlotState.INDETERMINATE
    entries = store.usage(request.allocation)
    for _ in range(2):
        with pytest.raises(EntitlementRefusedError, match="allocation_consumed"):
            assembly.run(request)
        for entry in entries:
            store.record_usage(request.allocation, entry)
    assert store.budget(request.allocation) == before


def test_provider_provenance_mismatch_precedes_immutable_completion(
    assembly_fixture: AssemblyFixture, tmp_path: Path,
) -> None:
    trace = tmp_path / "trace"
    trace.mkdir()
    request = assembly_fixture.requests[1]
    with serving(assembly_fixture.service) as client:
        config = replace(assembly_fixture.config, service_url=client.base_url,
                         provider=TracedProvider(trace, model="different-scripted-model"))
        with pytest.raises(FairnessError, match="provider-provenance-mismatch"):
            ArmAssembly(config).run(request)

    slot = config.store.read(request.allocation)
    assert slot.state is SlotState.INDETERMINATE
    assert slot.completion is None
    assert slot.scientific_outcome is None
    workspace = config.store.config.artifact_root / "B/dev-01" / f"{request.allocation.seed:010d}"
    with closing(sqlite3.connect(workspace / "evidence.sqlite")) as connection:
        assert connection.execute("SELECT COUNT(*) FROM release_decisions").fetchone()[0] == 0


def test_consumed_usage_survives_cancelled_provider_child(
    assembly_fixture: AssemblyFixture, tmp_path: Path,
) -> None:
    trace = tmp_path / "trace"
    trace.mkdir()
    config = replace(assembly_fixture.config, provider=TracedProvider(trace, interrupt_step=1))
    request = assembly_fixture.requests[1]

    with pytest.raises(RoleError, match="workflow-failed"):
        ArmAssembly(config).run(request)

    assert config.store.budget(request.allocation).aggregate.input_tokens > 0
    assert config.store.read(request.allocation).state is SlotState.INDETERMINATE
    workspace = config.store.config.artifact_root / "B/dev-01" / f"{request.allocation.seed:010d}"
    assert SQLiteWorkflowStore(workspace / "workflow.sqlite").read(
        f"B/dev-01/{request.allocation.seed:010d}"
    ).reason == "handler-crashed"


def test_stale_workspace_is_refused_without_overwriting_artifacts(
    assembly_fixture: AssemblyFixture,
) -> None:
    request = assembly_fixture.requests[1]
    workspace = assembly_fixture.config.store.config.artifact_root / "B/dev-01"
    workspace /= f"{request.allocation.seed:010d}"
    workspace.mkdir(parents=True)
    artifact = workspace / "sentinel.txt"
    artifact.write_text("prior-run", encoding="utf-8")

    with pytest.raises(FileExistsError):
        ArmAssembly(assembly_fixture.config).run(request)

    assert artifact.read_text(encoding="utf-8") == "prior-run"
    assert assembly_fixture.config.store.read(request.allocation).state is SlotState.INDETERMINATE


def test_empty_a_persists_locked_binding_and_completes_without_holdout(
    assembly_fixture: AssemblyFixture,
) -> None:
    allocation = next(
        row for row in build_manifest(ROOT).allocations
        if row.task_id == "dev-02" and row.arm == "A" and row.seed_index == 0
    )
    original = assembly_fixture.config.entitlement_config
    store = EntitlementStore(EntitlementConfig(
        database_path=original.database_path.with_name("empty-ledger.sqlite"),
        corpus_root=original.corpus_root,
        artifact_root=original.artifact_root,
        manifest=EntitlementManifest(
            namespace=f"{original.manifest.namespace}-empty",
            purpose="fixture",
            allocations=(allocation,),
        ),
    ))
    request = ArmRunRequest(
        allocation=allocation,
        budget=RunBudget(max_tokens=50_000, max_tool_calls=200,
                         timeout_seconds=20.0, seed=allocation.seed),
        score_rules_path=ROOT / "configs/score.yaml",
    )
    assembly = ArmAssembly(replace(assembly_fixture.config, store=store))

    result = assembly.run(request)

    slot = EntitlementStore(store.config).read(allocation)
    binding = BindingRequest.model_validate_json((result.workspace / "binding.json").read_bytes())
    assert result.execution_state == "completed"
    assert result.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert slot.state is SlotState.TERMINAL_OK
    assert slot.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert slot.binding == binding
    assert binding.registry.locked and binding.registry.candidates == ()
    assert slot.acknowledgement is None
    assert slot.completion is not None and slot.completion.holdout is None
    assert slot.completion.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    consumed = store.budget(allocation)
    assert consumed.aggregate.tool_calls == 8
    assert consumed.aggregate.total_tokens == 0
    assert consumed.remaining.max_tool_calls == 192
    for _ in range(2):
        with pytest.raises(EntitlementRefusedError, match="allocation_consumed"):
            assembly.run(request)
    assert store.budget(allocation) == consumed
    assert store.read(allocation) == slot
