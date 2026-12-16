# SIZE_OK: The approved ownership boundary assigns the ledger's behavior suite to this file.
import hashlib
import json
import os
import socket
import sqlite3
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier, Event, Thread

import numpy as np
import pytest
import uvicorn
from pydantic import ValidationError

from genesis_med.data_audit.geo import quantile_normalize
from genesis_med.data_audit.synthetic import DEV_IDS, EVAL_IDS, load_discovery, load_snapshot
from genesis_med.eval.arm_a import DEFAULT_PLAN
from genesis_med.eval.entitlement import (
    Completion,
    EntitlementConfig,
    EntitlementConflictError,
    EntitlementManifest,
    EntitlementRefusedError,
    EntitlementRuntime,
    EntitlementStore,
    Interruption,
    ScientificOutcome,
    SlotState,
    UsageEntry,
    build_manifest,
    derive_seed,
    load_manifest,
    seed_path,
)
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutHTTPError,
    HoldoutTransportError,
    ScopeRecord,
    ScopeState,
    ServiceConfig,
    create_app,
)
from genesis_med.llm.provider import TokenUsage, UsageProvenance
from genesis_med.orchestrator.arms import _LedgerCallbacks
from genesis_med.orchestrator.prompts import PlanScope, ScientificRole, UsageAttempt
from genesis_med.schemas import (
    ArtifactRef,
    Candidate,
    CandidateRegistry,
    Contrast,
    Phase,
    ResearchPlan,
    RunBudget,
    scope_digest,
)
from genesis_med.stat_engine import DEConfig, Smyth2004Runner

ROOT = Path(__file__).resolve().parents[2]


def research(question: str = "Synthetic airway contrast") -> ResearchPlan:
    return ResearchPlan(question=question, contrast=Contrast(case="asthma", control="control"),
                        gene_set_version="synthetic.v1")


def limits(allocation: Allocation) -> RunBudget:
    return RunBudget(max_tokens=100, max_tool_calls=10, timeout_seconds=20.0, seed=allocation.seed)


@pytest.fixture
def store(tmp_path: Path) -> EntitlementStore:
    manifest = EntitlementManifest(namespace="task16-unit-fixture", purpose="fixture",
        allocations=tuple(a for a in build_manifest(ROOT).allocations if a.task_id in DEV_IDS))
    return EntitlementStore(EntitlementConfig(database_path=tmp_path / "ledger.sqlite",
        corpus_root=ROOT, artifact_root=tmp_path, manifest=manifest))


class ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@contextmanager
def serving(store: EntitlementStore) -> Iterator[HoldoutClient]:
    config = ServiceConfig(database_path=store.config.database_path.with_name("service.sqlite"),
        corpus_root=ROOT, namespace=store.config.manifest.namespace,
        allocations=store.config.manifest.allocations)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = ReadyServer(uvicorn.Config(create_app(config), log_level="error",
                                             timeout_graceful_shutdown=2))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert server.ready.wait(5) and server.started
            with HoldoutClient(f"http://127.0.0.1:{listener.getsockname()[1]}", 5.0) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture(scope="module")
def candidates() -> tuple[Candidate, ...]:
    cohort = load_discovery(ROOT, "dev-01")
    values = quantile_normalize(np.array(cohort.matrix.values))
    result = Smyth2004Runner().run_de(DEConfig(plan=research(), gene_ids=cohort.matrix.gene_ids,
        expression=tuple(tuple(float(x) for x in row) for row in values.T),
        disease=tuple(float(s.group == "asthma") for s in cohort.manifest.samples)))
    hit = next(row for row in result.genes if row.discovery)
    return (Candidate(gene_id=hit.gene_id, s=0.8, e=0.8, b=1.0, r=1.0, p=0.0,
        direction="up" if hit.beta > 0 else "down", log2fc=hit.beta, moderated_t=hit.moderated_t,
        p_value=hit.p_value, q_value=hit.q_value, ci_low=hit.ci_low, ci_high=hit.ci_high),)


def registry(plan: ResearchPlan, candidates: tuple[Candidate, ...]) -> CandidateRegistry:
    assert plan.scope_id is not None
    return CandidateRegistry(scope_id=plan.scope_id, plan_sha256=plan.plan_sha256,
                             candidates=candidates).lock()


def report(store: EntitlementStore) -> tuple[ArtifactRef, ...]:
    path = store.config.artifact_root / "durable-report.json"
    path.write_bytes(b'{"verified":true}')
    os.utime(path, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    return (ArtifactRef(path=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest()),)


def test_shipped_manifest_has_exact_matrix_and_actual_snapshots() -> None:
    manifest = load_manifest(ROOT / "configs/entitlement.json", ROOT)
    assert manifest == build_manifest(ROOT)
    assert Counter("dev" if a.task_id in DEV_IDS else "eval" for a in manifest.allocations) == {
        "eval": 288, "dev": 12}
    expected = {(task, arm, index) for task in (*EVAL_IDS, *DEV_IDS) for arm in "ABCD"
                for index in range(1 if task in DEV_IDS else 3)}
    assert {(a.task_id, a.arm, a.seed_index) for a in manifest.allocations} == expected
    assert all(a.snapshot_sha == load_snapshot(ROOT, a.task_id).snapshot_sha
               for a in manifest.allocations)


def test_tuple_seed_uses_exact_bytes_and_integer_scope_type() -> None:
    raw = b"20261207|dev-01|C|0"
    expected = int.from_bytes(hashlib.sha256(raw).digest(), "big") % 2**32
    assert derive_seed("dev-01", "C", 0) == expected
    assert seed_path(7) == "0000000007"
    assert len(seed_path(expected)) == 10
    assert len({derive_seed("eval-01", "C", i) for i in range(3)}) == 3


@pytest.mark.parametrize("guard", ["seed", "seed_index"])
def test_manifest_and_sql_enforce_both_uniqueness_guards(
        store: EntitlementStore, guard: str) -> None:
    first = store.config.manifest.allocations[0]
    other = Allocation.model_validate(first.model_dump() | {
        "seed_index" if guard == "seed" else "seed": 1})
    with pytest.raises(ValidationError, match=f"duplicate_{guard}"):
        EntitlementManifest(namespace="duplicate-fixture", purpose="fixture",
                            allocations=(first, other))
    with (closing(sqlite3.connect(store.config.database_path)) as connection,
          pytest.raises(sqlite3.IntegrityError, match="UNIQUE")):
        connection.execute("INSERT INTO allocations VALUES (?,?,?,?,?,?)", (
            "f" * 64, other.task_id, other.snapshot_sha, other.arm, other.seed, other.seed_index))


def test_claim_persists_before_plan_and_cannot_issue_thirteenth_or_renew_budget(
        store: EntitlementStore) -> None:
    for allocation in store.config.manifest.allocations:
        slot = store.claim(allocation, limits(allocation))
        assert slot.state is SlotState.ALLOCATED and slot.plan is None and slot.binding is None
    before = store.records()
    unknown = Allocation.model_validate(before[0].allocation.model_dump() | {"task_id": "dev-04"})
    with pytest.raises(EntitlementRefusedError, match="unknown_allocation"):
        store.claim(unknown, limits(unknown))
    with pytest.raises(EntitlementConflictError, match="allocation_consumed"):
        store.claim(before[0].allocation, limits(before[0].allocation))
    assert EntitlementStore(store.config).records() == before
    assert len(before) == 12


def test_plan_scope_is_durable_acyclic_and_caller_scope_is_refused(store: EntitlementStore) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    original = research()
    prepared = store.prepare_plan(allocation, original)
    slot = EntitlementStore(store.config).read(allocation)
    assert slot.envelope is not None and slot.plan == prepared
    assert prepared.plan_sha256 == original.plan_sha256
    assert prepared.scope_id == scope_digest(slot.envelope.model_dump(mode="json"))
    assert type(json.loads(slot.envelope.model_dump_json())["seed"]) is int
    with pytest.raises(EntitlementRefusedError, match="caller_scope"):
        store.prepare_plan(allocation, prepared)
    with pytest.raises(EntitlementConflictError, match="plan_frozen"):
        store.prepare_plan(allocation, research("Recomputed scientific content"))
    with pytest.raises(EntitlementRefusedError, match="unknown_scope"):
        store.read_scope("f" * 64)
    assert store.read(allocation) == slot


def test_stale_snapshot_manifest_and_budget_seed_reject_without_consumption(
        store: EntitlementStore, tmp_path: Path) -> None:
    allocation = store.config.manifest.allocations[0]
    stale = Allocation.model_validate(allocation.model_dump() | {"snapshot_sha": "f" * 64})
    with pytest.raises(EntitlementRefusedError, match="unknown_allocation"):
        store.claim(stale, limits(stale))
    bad_budget = RunBudget.model_validate(limits(allocation).model_dump() | {"seed": 1})
    with pytest.raises(EntitlementRefusedError, match="budget_seed"):
        store.claim(allocation, bad_budget)
    manifest = EntitlementManifest(namespace="stale-fixture", purpose="fixture",
                                   allocations=(stale,))
    with pytest.raises(EntitlementRefusedError, match="stale_snapshot"):
        EntitlementStore(EntitlementConfig(database_path=tmp_path / "stale.sqlite",
            corpus_root=ROOT, artifact_root=tmp_path, manifest=manifest))
    path = tmp_path / "stale.json"
    path.write_text(store.config.manifest.model_dump_json().replace("unit-fixture", "edited"))
    with pytest.raises(ValidationError, match="digest-mismatch"):
        load_manifest(path, ROOT)
    assert store.records() == ()


def test_lock_requires_plan_and_acknowledgement_and_rejects_recomputed_rebind(
        store: EntitlementStore, candidates: tuple[Candidate, ...]) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    with serving(store) as client:
        runtime = EntitlementRuntime(store, allocation, client)
        plan = runtime.prepare_plan(research())
        frozen = registry(plan, candidates)
        slot = store.read(allocation)
        assert slot.envelope is not None
        request = BindingRequest(plan=plan, envelope=slot.envelope, registry=frozen)
        with pytest.raises(HoldoutHTTPError) as unbound:
            client.replicate(request)
        assert unbound.value.body.code == "unbound_scope"
        acknowledgement = runtime.lock(plan, frozen)
        assert acknowledgement is not None and acknowledgement.state is ScopeState.RESERVED
        bound = store.read(allocation)
        assert bound.state is SlotState.RESERVED and bound.acknowledgement == acknowledgement
        with pytest.raises(EntitlementConflictError):
            runtime.lock(plan, frozen)
        with pytest.raises(EntitlementConflictError, match="plan_frozen"):
            runtime.prepare_plan(research("New content, correctly rehashed"))
        assert store.read(allocation) == bound


class DropAcknowledgement(HoldoutClient):
    def bind(self, request: BindingRequest) -> ScopeRecord:
        super().bind(request)
        raise HoldoutTransportError("injected-lost-response-after-server-commit")


def test_lost_acknowledgement_is_retrieved_identically_without_new_allocation(
        store: EntitlementStore, candidates: tuple[Candidate, ...]) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    with serving(store) as client, DropAcknowledgement(client.base_url, 5.0) as dropping:
        runtime = EntitlementRuntime(store, allocation, dropping)
        plan = runtime.prepare_plan(research())
        acknowledgement = runtime.lock(plan, registry(plan, candidates))
        assert plan.scope_id is not None
        assert acknowledgement == client.read_scope(plan.scope_id)
        assert store.read(allocation).acknowledgement == acknowledgement
        assert len(store.records()) == 1
        assert store.budget(allocation).aggregate.total_tokens == 0


def test_concurrent_lock_has_one_winner_and_one_durable_binding(
        store: EntitlementStore, candidates: tuple[Candidate, ...]) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    barrier = Barrier(2)
    with serving(store) as client:
        runtime = EntitlementRuntime(store, allocation, client)
        plan = runtime.prepare_plan(research())
        frozen = registry(plan, candidates)

        def reserve() -> str:
            barrier.wait(timeout=3)
            try:
                runtime.lock(plan, frozen)
            except EntitlementConflictError:
                return "conflict"
            return "winner"

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve) for _ in range(2)]
            assert sorted(future.result(timeout=5) for future in futures) == ["conflict", "winner"]
        assert store.read(allocation).state is SlotState.RESERVED
        assert len(store.records()) == 1


def usage(event_id: str, role: str = "ARCHIVIST") -> UsageEntry:
    return UsageEntry(event_id=event_id, role=role, phase=Phase.RETRIEVE,
        usage=TokenUsage(input_tokens=11, output_tokens=7, tool_calls=2,
                         provenance=UsageProvenance.SCRIPTED))


def test_consumed_usage_is_monotone_idempotent_and_role_separated_after_restart(
        store: EntitlementStore) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    store.record_usage(allocation, usage("first"))
    store = EntitlementStore(store.config)
    store.record_usage(allocation, usage("first"))
    store.record_usage(allocation, usage("second", "HYPOTHESIS"))
    continuing = store.budget(allocation)
    assert (continuing.aggregate.total_tokens, continuing.aggregate.tool_calls) == (36, 4)
    assert continuing.remaining.max_tokens == 64 and continuing.remaining.max_tool_calls == 6
    assert {row.role: row.consumed.total_tokens for row in continuing.roles} == {
        "ARCHIVIST": 18, "HYPOTHESIS": 18}
    with pytest.raises(EntitlementConflictError, match="usage_event_conflict"):
        store.record_usage(allocation, usage("first", "NEMESIS"))
    assert EntitlementStore(store.config).budget(allocation) == continuing


def test_actual_overrun_is_retained_without_restoring_allowance(store: EntitlementStore) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    for index in range(6):
        store.record_usage(allocation, usage(f"actual-{index}"))
    continuing = EntitlementStore(store.config).budget(allocation)
    assert continuing.aggregate.total_tokens == 108
    assert continuing.remaining.max_tokens == 0 and continuing.remaining.max_tool_calls == 0
    assert continuing.exceeded


@pytest.mark.parametrize("outcome", [ScientificOutcome.NO_CANDIDATES, ScientificOutcome.HALTED_SAFE,
                                     ScientificOutcome.ANALYSIS_ERROR])
def test_pre_holdout_completion_is_durable_consumed_and_outcome_immutable(
        store: EntitlementStore, outcome: ScientificOutcome) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    if outcome is ScientificOutcome.NO_CANDIDATES:
        with serving(store) as client:
            runtime = EntitlementRuntime(store, allocation, client)
            plan = runtime.prepare_plan(research())
            assert runtime.lock(plan, registry(plan, ())) is None
            assert plan.scope_id is not None
            with pytest.raises(HoldoutHTTPError) as absent:
                client.read_scope(plan.scope_id)
            assert absent.value.status_code == 404
    store.record_usage(allocation, usage("before-completion"))
    completion = Completion(expected_version=store.read(allocation).version,
        state=SlotState.TERMINAL_FAIL if outcome is ScientificOutcome.ANALYSIS_ERROR
            else SlotState.TERMINAL_OK, scientific_outcome=outcome, artifacts=report(store))
    finished = store.complete(allocation, completion)
    restarted = EntitlementStore(store.config)
    assert restarted.read(allocation) == finished
    assert finished.scientific_outcome is outcome
    assert restarted.budget(allocation).aggregate.total_tokens == 18
    with pytest.raises(EntitlementRefusedError, match="terminal_slot"):
        restarted.complete(allocation, completion)
    with pytest.raises(EntitlementConflictError, match="allocation_consumed"):
        restarted.claim(allocation, limits(allocation))


def test_holdout_terminal_does_not_automatically_complete_ledger_and_specific_outcome_wins(
        store: EntitlementStore, candidates: tuple[Candidate, ...]) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    with serving(store) as client:
        runtime = EntitlementRuntime(store, allocation, client)
        plan = runtime.prepare_plan(research())
        runtime.lock(plan, registry(plan, candidates))
        slot = store.read(allocation)
        assert slot.binding is not None
        store.start_running(allocation, slot.version)
        holdout = client.replicate(slot.binding)
        assert holdout.result is not None
        assert store.read(allocation).scientific_outcome is None
        completion = Completion(expected_version=store.read(allocation).version,
            state=SlotState.TERMINAL_OK, scientific_outcome=ScientificOutcome.COMPLETED_NO_CLAIM,
            artifacts=report(store), holdout=holdout)
        with pytest.raises(EntitlementRefusedError, match="specific_outcome_required"):
            store.complete(allocation, completion)
        specific = Completion.model_validate(completion.model_dump() | {
            "scientific_outcome": ScientificOutcome(holdout.result.scientific_outcome)})
        finished = store.complete(allocation, specific)
        assert finished.scientific_outcome is specific.scientific_outcome


def test_missing_or_tampered_durable_artifacts_cannot_finalize(store: EntitlementStore) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    references = report(store)
    (store.config.artifact_root / references[0].path).write_bytes(b"changed")
    completion = Completion(expected_version=store.read(allocation).version,
        state=SlotState.TERMINAL_OK, scientific_outcome=ScientificOutcome.HALTED_SAFE,
        artifacts=references)
    with pytest.raises(EntitlementRefusedError, match="artifact_mismatch"):
        store.complete(allocation, completion)
    assert store.read(allocation).state is SlotState.ALLOCATED


def test_completion_artifact_preflight_allows_other_allocation_usage_callback(
        store: EntitlementStore, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = store.config.manifest.allocations[:2]
    store.claim(first, limits(first))
    store.claim(second, limits(second))
    plan = store.prepare_plan(second, DEFAULT_PLAN)
    slot = store.read(second)
    assert slot.envelope is not None
    callback = _LedgerCallbacks(store.config, second, "http://127.0.0.1:1", 20.0,
                                PlanScope(plan=plan, envelope=slot.envelope))
    completion = Completion(expected_version=store.read(first).version,
        state=SlotState.TERMINAL_OK, scientific_outcome=ScientificOutcome.HALTED_SAFE,
        artifacts=report(store))
    entered, release = Event(), Event()

    def gate() -> None:
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError("completion artifact verification gate was not released")

    verify_artifacts = EntitlementStore._verify_artifacts

    def gated_verify_artifacts(ledger: EntitlementStore, value: Completion
                               ) -> tuple[tuple[Path, tuple[int, int, int, int, int]], ...]:
        artifacts = verify_artifacts(ledger, value)
        gate()
        return artifacts

    monkeypatch.setattr(EntitlementStore, "_verify_artifacts", gated_verify_artifacts)

    attempt = UsageAttempt(role=ScientificRole.EXPERIMENTER, phase=Phase.DISCOVER,
                           name="phase:DISCOVER")
    charge = TokenUsage(input_tokens=0, output_tokens=0, tool_calls=1,
                        provenance=UsageProvenance.SCRIPTED)
    callback_error: EntitlementRefusedError | None = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.complete, first, completion)
        try:
            assert entered.wait(timeout=5), "completion did not enter artifact verification"
            try:
                callback.usage_callback("attempt-00000", attempt, charge)
            except EntitlementRefusedError as error:
                callback_error = error
        finally:
            release.set()
        finished = future.result(timeout=12)

    assert callback_error is None, (
        f"other allocation usage callback refused: {callback_error}; "
        f"cause={callback_error.__cause__ if callback_error else None}"
    )
    assert finished.state is SlotState.TERMINAL_OK
    persisted = store.usage(second)
    assert len(persisted) == 1 and persisted[0].event_id == "attempt-00000"
    assert persisted[0].usage == charge
    assert store.budget(second).aggregate.tool_calls == 1


def test_same_slot_usage_during_artifact_preflight_invalidates_completion_version(
        store: EntitlementStore, monkeypatch: pytest.MonkeyPatch) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    completion = Completion(expected_version=store.read(allocation).version,
        state=SlotState.TERMINAL_OK, scientific_outcome=ScientificOutcome.HALTED_SAFE,
        artifacts=report(store))
    entered, release = Event(), Event()
    verify = EntitlementStore._verify_artifacts

    def gated_verify(ledger: EntitlementStore, value: Completion
                     ) -> tuple[tuple[Path, tuple[int, int, int, int, int]], ...]:
        identities = verify(ledger, value)
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError("completion artifact verification gate was not released")
        return identities

    monkeypatch.setattr(EntitlementStore, "_verify_artifacts", gated_verify)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.complete, allocation, completion)
        try:
            assert entered.wait(timeout=5), "completion did not finish artifact preflight"
            store.record_usage(allocation, usage("during-artifact-preflight"))
        finally:
            release.set()
        with pytest.raises(EntitlementConflictError, match="stale_version"):
            future.result(timeout=12)

    current = store.read(allocation)
    assert current.state is SlotState.ALLOCATED
    assert current.version == completion.expected_version + 1
    assert tuple(entry.event_id for entry in store.usage(allocation)) == (
        "during-artifact-preflight",)


@pytest.mark.parametrize("replacement", [False, True])
def test_artifact_change_after_preflight_refuses_completion(
        store: EntitlementStore, monkeypatch: pytest.MonkeyPatch,
        replacement: bool) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    references = report(store)
    completion = Completion(expected_version=store.read(allocation).version,
        state=SlotState.TERMINAL_OK, scientific_outcome=ScientificOutcome.HALTED_SAFE,
        artifacts=references)
    artifact = store.config.artifact_root / references[0].path
    entered, release = Event(), Event()
    verify = EntitlementStore._verify_artifacts

    def gated_verify(ledger: EntitlementStore, value: Completion
                     ) -> tuple[tuple[Path, tuple[int, int, int, int, int]], ...]:
        identities = verify(ledger, value)
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError("completion artifact verification gate was not released")
        return identities

    monkeypatch.setattr(EntitlementStore, "_verify_artifacts", gated_verify)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(store.complete, allocation, completion)
        try:
            assert entered.wait(timeout=5), "completion did not finish artifact preflight"
            if replacement:
                substitute = artifact.with_suffix(".replacement")
                substitute.write_bytes(b"replacement")
                substitute.replace(artifact)
            else:
                artifact.write_bytes(b"tampered")
        finally:
            release.set()
        with pytest.raises(EntitlementRefusedError, match="artifact_mismatch"):
            future.result(timeout=12)

    assert store.read(allocation).state is SlotState.ALLOCATED


def test_indeterminate_and_all_reset_paths_stay_refused_across_repeated_restarts(
        store: EntitlementStore) -> None:
    allocation = store.config.manifest.allocations[0]
    store.claim(allocation, limits(allocation))
    store.record_usage(allocation, usage("before-interruption"))
    store.interrupt(allocation, Interruption(expected_version=store.read(allocation).version,
                                             reason="insufficient_durable_proof"))
    for _ in range(3):
        store = EntitlementStore(store.config)
        before = store.read(allocation)
        assert before.state is SlotState.INDETERMINATE
        with pytest.raises(EntitlementRefusedError, match="indeterminate"):
            store.start_running(allocation, before.version)
        with pytest.raises(EntitlementConflictError, match="allocation_consumed"):
            store.claim(allocation, limits(allocation))
        assert store.budget(allocation).aggregate.total_tokens == 18
        assert store.read(allocation) == before
    with closing(sqlite3.connect(store.config.database_path)) as connection:
        for statement in ("UPDATE slots SET state='allocated'", "DELETE FROM slots",
                          "UPDATE slots SET budget_json=budget_json", "DELETE FROM usage_events"):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)
