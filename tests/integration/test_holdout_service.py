# SIZE_OK: Task11 owns one integration test file and its HTTP fixtures; no lint suppression.
import os
import socket
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal

import httpx
import numpy as np
import pytest
import uvicorn
from pydantic import ValidationError

from genesis_med.data_audit.geo import quantile_normalize
from genesis_med.data_audit.synthetic import load_discovery, load_snapshot
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutHTTPError,
    ScopeState,
    ServiceConfig,
    create_app,
)
from genesis_med.schemas import (
    Candidate,
    CandidateRegistry,
    Contrast,
    ResearchPlan,
    ScopeEnvelope,
    scope_digest,
)
from genesis_med.stat_engine import DEConfig, DEResult, Smyth2004Runner, StatisticalRunner

ROOT = Path(__file__).resolve().parents[2]


class ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@contextmanager
def serving(config: ServiceConfig,
            runner: StatisticalRunner | None = None) -> Iterator[HoldoutClient]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = ReadyServer(uvicorn.Config(create_app(config, runner), log_level="error",
                                            timeout_graceful_shutdown=3))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert server.ready.wait(5), "uvicorn startup did not complete"
            assert server.started, "uvicorn rejected startup"
            with HoldoutClient(f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "owned uvicorn thread was not reaped"


@pytest.fixture
def config(tmp_path: Path) -> ServiceConfig:
    return ServiceConfig(database_path=tmp_path / "producer-test.sqlite", corpus_root=ROOT,
                         namespace="task11-producer-tests", allocations=(Allocation(
                             task_id="dev-01",
                             snapshot_sha=load_snapshot(ROOT, "dev-01").snapshot_sha,
                             arm="C", seed=3816724927, seed_index=0),))


@pytest.fixture(scope="module")
def discovered() -> tuple[Candidate, ...]:
    cohort = load_discovery(ROOT, "dev-01")
    plan = ResearchPlan(question="Synthetic airway contrast",
                        contrast=Contrast(case="asthma", control="control"),
                        gene_set_version="synthetic.v1")
    values = quantile_normalize(np.array(cohort.matrix.values))
    result = Smyth2004Runner().run_de(DEConfig(plan=plan, gene_ids=cohort.matrix.gene_ids,
        expression=tuple(tuple(float(x) for x in row) for row in values.T),
        disease=tuple(float(s.group == "asthma") for s in cohort.manifest.samples)))
    hits = sorted((row for row in result.genes if row.discovery),
                  key=lambda row: (-abs(row.beta), row.gene_id))[:10]
    assert len(hits) == 10
    return tuple(Candidate(gene_id=row.gene_id, direction="up" if row.beta > 0 else "down",
        log2fc=row.beta, moderated_t=row.moderated_t, p_value=row.p_value, q_value=row.q_value,
        ci_low=row.ci_low, ci_high=row.ci_high, s=0.8, e=0.8, b=1.0, r=1.0, p=0.0) for row in hits)


def binding(config: ServiceConfig, candidates: tuple[Candidate, ...],
            question: str = "Synthetic airway contrast") -> BindingRequest:
    allocation = config.allocations[0]
    plan = ResearchPlan(question=question, contrast=Contrast(case="asthma", control="control"),
                        gene_set_version="synthetic.v1")
    envelope = ScopeEnvelope(task_id=allocation.task_id, snapshot_sha=allocation.snapshot_sha,
                             arm=allocation.arm, seed=allocation.seed, plan_sha256=plan.plan_sha256)
    scope = scope_digest(envelope.model_dump(mode="json"))
    plan = ResearchPlan.model_validate(plan.model_dump() | {"scope_id": scope})
    registry = CandidateRegistry(scope_id=scope, plan_sha256=plan.plan_sha256,
                                 candidates=candidates).lock()
    return BindingRequest(plan=plan, envelope=envelope, registry=registry)


def test_committed_result_survives_restart_without_recomputation(
        config: ServiceConfig, discovered: tuple[Candidate, ...]) -> None:
    request = binding(config, discovered)
    with serving(config) as client:
        assert client.bind(request).state is ScopeState.RESERVED
        committed = client.replicate(request)
        assert committed.result is not None and committed.result.verdict == "pass"
        with pytest.raises(HoldoutHTTPError) as second:
            client.replicate(request)
        assert second.value.status_code == 409
        assert second.value.body.record == committed
    with serving(config) as client:
        assert client.read_scope(request.registry.scope_id) == committed


def test_lost_binding_response_can_only_acknowledge_identical_content(
        config: ServiceConfig, discovered: tuple[Candidate, ...]) -> None:
    request = binding(config, discovered)
    with serving(config) as client:
        first = client.bind(request)
        assert client.bind(request) == first
        changed = binding(config, discovered, "Changed and freshly hashed question")
        with pytest.raises(HoldoutHTTPError) as rebind:
            client.bind(changed)
        assert rebind.value.status_code == 403
        assert client.read_scope(request.registry.scope_id) == first


@pytest.mark.parametrize("tamper", ["unbound", "plan", "registry", "envelope", "unknown", "path"])
def test_unbound_and_tampered_payloads_are_forbidden(
        config: ServiceConfig, discovered: tuple[Candidate, ...], tamper: str) -> None:
    request = binding(config, discovered)
    with serving(config) as client:
        if tamper == "unbound":
            with pytest.raises(HoldoutHTTPError) as error:
                client.replicate(request)
            assert error.value.status_code == 403
            return
        client.bind(request)
        payload = request.model_dump(mode="json")
        match tamper:
            case "plan":
                payload["plan"]["question"] = "Stale hash"
            case "registry":
                payload["registry"]["candidates"][0]["s"] = 0.1
            case "envelope":
                payload["envelope"]["arm"] = "B"
            case "unknown":
                payload["envelope"]["seed"] += 1
            case "path":
                payload["envelope"]["path"] = "../../oracle"
            case _:
                pytest.fail("unknown test case")
        with httpx.Client(timeout=5.0, trust_env=False) as raw:
            response = raw.post(f"{client.base_url}/v1/replicate", json=payload)
        assert response.status_code == 403
        assert client.read_scope(request.registry.scope_id).state is ScopeState.RESERVED


class GateRunner:
    def __init__(self) -> None:
        self.entered, self.release = Event(), Event()
        self.lock = Lock()
        self.calls = 0

    @property
    def protocol_version(self) -> Literal["stat.v1"]:
        return "stat.v1"

    def run_de(self, config: DEConfig) -> DEResult:
        with self.lock:
            self.calls += 1
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("test did not release the actual statistical runner")
        return Smyth2004Runner().run_de(config)


def test_concurrent_requests_compute_once_and_report_busy(
        config: ServiceConfig, discovered: tuple[Candidate, ...]) -> None:
    runner = GateRunner()
    request = binding(config, discovered)
    with serving(config, runner) as client, ThreadPoolExecutor(max_workers=2) as pool:
        client.bind(request)
        winner = pool.submit(client.replicate, request)
        try:
            assert runner.entered.wait(3)
            with pytest.raises(HoldoutHTTPError) as busy:
                client.replicate(request)
            assert busy.value.status_code == 409 and busy.value.body.code == "busy"
        finally:
            runner.release.set()
        assert winner.result(timeout=5).result.verdict == "pass"
        assert runner.calls == 1


@pytest.mark.parametrize(("measurable", "reverse", "verdict", "reason", "calls"), [
    (9, False, "inconclusive", "incomplete_frozen_family", 1),
    (9, True, "fail", "replication_failure", 1),
    (7, True, "inconclusive", "inadequate_holdout", 0),
    (0, False, "inconclusive", "no_measurable_genes", 0),
    (10, False, "pass", "all_frozen_genes_replicated", 1),
])
def test_adequacy_precedes_outcomes_and_full_family_is_required(
        config: ServiceConfig, discovered: tuple[Candidate, ...], measurable: int,
        reverse: bool, verdict: str, reason: str, calls: int) -> None:
    candidates = list(discovered[:measurable])
    if reverse:
        row = candidates[0]
        candidates[0] = Candidate.model_validate(row.model_dump() | {
            "direction": "down" if row.direction == "up" else "up", "log2fc": -row.log2fc,
            "ci_low": -row.ci_high, "ci_high": -row.ci_low})
    candidates += [Candidate.model_validate(discovered[0].model_dump() | {
        "gene_id": f"ABSENT{i}"}) for i in range(10 - measurable)]
    runner = GateRunner()
    runner.release.set()
    with serving(config, runner) as client:
        request = binding(config, tuple(candidates))
        client.bind(request)
        result = client.replicate(request).result
        assert result is not None
        assert (result.verdict, result.reason) == (verdict, reason)
        assert (result.frozen_count, result.measurable_count) == (10, measurable)
        assert len([row for row in result.genes if row.missing_reason]) == 10 - measurable
        assert runner.calls == calls
        if calls == 0:
            assert not result.evaluated and all(row.p_value is None for row in result.genes)


def test_empty_registry_binding_is_rejected_without_reserving_or_opening_holdout(
        config: ServiceConfig) -> None:
    runner = GateRunner()
    with serving(config, runner) as client:
        request = binding(config, ())
        with pytest.raises(HoldoutHTTPError) as rejected:
            client.bind(request)
        assert rejected.value.status_code == 422
        assert rejected.value.body.code == "no_candidates"
        with closing(sqlite3.connect(config.database_path)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM scopes").fetchone()[0] == 0
        assert runner.calls == 0


@pytest.mark.parametrize("flag", ["HOLDOUT_FAULT_AFTER_RESERVE", "HOLDOUT_FAULT_AFTER_RUNNING"])
def test_faults_are_durable_indeterminate_and_refused_after_restart(
        config: ServiceConfig, discovered: tuple[Candidate, ...], flag: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    request = binding(config, discovered)
    with serving(config) as client:
        if flag.endswith("RUNNING"):
            client.bind(request)
        monkeypatch.setenv(flag, "1")
        with pytest.raises(HoldoutHTTPError) as fault:
            (client.bind if flag.endswith("RESERVE") else client.replicate)(request)
        assert fault.value.status_code == 503
        assert client.read_scope(request.registry.scope_id).state is ScopeState.INDETERMINATE
    monkeypatch.delenv(flag)
    with serving(config) as client:
        with pytest.raises(HoldoutHTTPError) as refused:
            client.replicate(request)
        assert refused.value.status_code == 409
        assert refused.value.body.record.state is ScopeState.INDETERMINATE


def test_abandoned_reservation_is_never_promoted_on_restart(
        config: ServiceConfig, discovered: tuple[Candidate, ...]) -> None:
    request = binding(config, discovered)
    with serving(config) as client:
        client.bind(request)
    with serving(config) as client:
        assert client.read_scope(request.registry.scope_id).state is ScopeState.INDETERMINATE


@pytest.mark.parametrize("field", ["seed", "seed_index"])
def test_allocation_uniqueness_is_enforced(config: ServiceConfig, field: str) -> None:
    original = config.allocations[0]
    duplicate = Allocation.model_validate(original.model_dump() | {
        "seed_index" if field == "seed" else "seed": 1})
    with pytest.raises(ValidationError, match="duplicate-allocation"):
        ServiceConfig.model_validate(config.model_dump() | {"allocations": (original, duplicate)})


def test_persisted_binding_and_terminal_result_cannot_be_updated(
        config: ServiceConfig, discovered: tuple[Candidate, ...]) -> None:
    with serving(config) as client:
        request = binding(config, discovered)
        client.bind(request)
        client.replicate(request)
        with closing(sqlite3.connect(config.database_path)) as connection:
            for statement in ("UPDATE scopes SET binding_json=binding_json", "DELETE FROM scopes",
                              "UPDATE scopes SET state='reserved'", "DELETE FROM allocations"):
                with pytest.raises(sqlite3.IntegrityError):
                    connection.execute(statement)


def test_health_reports_actual_identity_and_advisory_access(config: ServiceConfig) -> None:
    with serving(config) as client:
        health = client.health()
        assert health.pid == os.getpid()
        assert health.identity and health.identity_id
        assert health.allocations == config.allocations
        assert health.isolation_certified is False
        assert health.read_only == (not health.writable_paths)
