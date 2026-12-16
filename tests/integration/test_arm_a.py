# SIZE_OK: Task 14 owns this single integration file, including isolated HTTP fixtures.
import json
import shutil
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread

import pytest
import uvicorn

from genesis_med.data_audit.synthetic import (
    CohortData,
    CohortRecipe,
    CorpusConfig,
    CorpusIntegrityError,
    ExpressionMatrix,
    GeneAnnotation,
    cohort_files,
    generate_cohort,
    load_snapshot,
    seal_cohort,
)
from genesis_med.eval.arm_a import (
    ArmAError,
    ArmAHooks,
    ArmAReport,
    ArmARequest,
    ArmAScientificArtifact,
    PreparedPlan,
    main,
    run_arm_a,
)
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutTransportError,
    ReplicationResult,
    ScopeRecord,
    ScopeState,
    ServiceConfig,
    create_app,
)
from genesis_med.schemas import (
    ArtifactRef,
    ResearchPlan,
    RunBudget,
    ScopeEnvelope,
    canonical_json,
    scope_digest,
)

ROOT = Path(__file__).resolve().parents[2]


class ContinuingTestBudget:
    def __init__(self, seed: int, used: int = 0, limit: int = 40) -> None:
        self.seed, self.used, self.limit = seed, used, limit

    def check(self) -> RunBudget:
        if self.used >= self.limit:
            raise ArmAError("budget-exhausted")
        return RunBudget(max_tokens=0, max_tool_calls=self.limit - self.used,
                         timeout_seconds=60., seed=self.seed)

    def charge(self, tool: str) -> None:
        self.check()
        self.used += 1


class ObservedClient(HoldoutClient):
    def __init__(self, url: str) -> None:
        super().__init__(url, timeout_seconds=3.)
        self.bind_calls = 0
        self.replicate_calls = 0

    def bind(self, request: BindingRequest) -> ScopeRecord:
        self.bind_calls += 1
        return super().bind(request)

    def replicate(self, request: BindingRequest) -> ScopeRecord:
        self.replicate_calls += 1
        return super().replicate(request)


class ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


def prepare(plan: ResearchPlan, allocation: Allocation) -> PreparedPlan:
    envelope = ScopeEnvelope(task_id=allocation.task_id, snapshot_sha=allocation.snapshot_sha,
                             arm=allocation.arm, seed=allocation.seed,
                             plan_sha256=plan.plan_sha256)
    scoped = ResearchPlan.model_validate(plan.model_dump() | {
        "scope_id": scope_digest(envelope.model_dump(mode="json"))})
    return PreparedPlan(plan=scoped, envelope=envelope)


def request(root: Path, task: str = "dev-01") -> ArmARequest:
    allocation = Allocation(task_id=task, snapshot_sha=load_snapshot(ROOT, task).snapshot_sha,
                            arm="A", seed=137, seed_index=0)
    return ArmARequest(allocation=allocation, corpus_root=ROOT, output_root=root,
                       run_id=f"{task}/0000000137")


def hooks(client: HoldoutClient, req: ArmARequest,
          budget: ContinuingTestBudget | None = None) -> ArmAHooks:
    return ArmAHooks(budget=budget or ContinuingTestBudget(req.allocation.seed),
                     prepare_plan=prepare, lock=client.bind, holdout=client)


@contextmanager
def serving(root: Path, allocation: Allocation, *,
            corpus_root: Path = ROOT) -> Iterator[ObservedClient]:
    config = ServiceConfig(database_path=root / "fixture.sqlite", corpus_root=corpus_root,
                           namespace="task14-isolated-integration", allocations=(allocation,))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = ReadyServer(uvicorn.Config(create_app(config), log_level="error",
                                             timeout_graceful_shutdown=2))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert server.ready.wait(5), "local fixture did not become ready"
            assert server.started, "service rejected its isolated configuration"
            with ObservedClient(f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "owned server thread was not reaped"


@pytest.fixture
def scientific_fail_request(tmp_path: Path) -> ArmARequest:
    root = tmp_path / "corpus"
    config = CorpusConfig(effect_size=2., noise_sd=.1)
    effects = tuple(2. if index < 10 else 0. for index in range(config.n_genes))
    discovery = generate_cohort(CohortRecipe(task_id="dev-01", cohort="discovery", seed=202617,
                                            gene_effects=effects), config)
    validation = generate_cohort(CohortRecipe(task_id="dev-01", cohort="validation", seed=202618,
        gene_effects=tuple(-value if index == 1 else value
                           for index, value in enumerate(effects))), config)
    genes = validation.matrix.gene_ids[1:]
    validation = seal_cohort(CohortData.model_validate(validation.model_dump() | {
        "matrix": ExpressionMatrix(sample_ids=validation.matrix.sample_ids, gene_ids=genes,
                                   values=tuple(row[1:] for row in validation.matrix.values)),
        "annotation": GeneAnnotation(gene_ids=genes, pathways=())}))
    refs = []
    for relative, cohort in (("data/synthetic/dev/dev-01", discovery),
                             ("data/holdout_locked/dev-01", validation)):
        directory = root / relative
        directory.mkdir(parents=True)
        for name, payload in cohort_files(cohort):
            (directory / name).write_bytes(payload)
            refs.append(ArtifactRef(path=f"{relative}/{name}", sha256=sha256(payload).hexdigest()))
    refs.sort(key=lambda ref: ref.path)
    payload = {"version": "synthetic.v1", "task_id": "dev-01",
               "files": [ref.model_dump(mode="json") for ref in refs]}
    snapshot_sha = sha256(canonical_json(payload)).hexdigest()
    (root / "data/synthetic/dev/dev-01/snapshot.json").write_bytes(canonical_json({
        "task_id": "dev-01", "files": payload["files"], "snapshot_sha": snapshot_sha}))
    allocation = Allocation(task_id="dev-01", snapshot_sha=snapshot_sha, arm="A", seed=137,
                            seed_index=0)
    return ArmARequest(allocation=allocation, corpus_root=root,
                       output_root=tmp_path / "artifacts/runs", run_id="dev-01/0000000137")


def test_scientific_failure_is_reported_from_committed_service_result(
        tmp_path: Path, scientific_fail_request: ArmARequest,
        capsys: pytest.CaptureFixture[str]) -> None:
    req = scientific_fail_request
    config = tmp_path / "request.json"
    config.write_text(req.model_dump_json(), encoding="utf-8")
    budget = ContinuingTestBudget(req.allocation.seed, used=4)
    with serving(tmp_path, req.allocation, corpus_root=req.corpus_root) as client:
        assert main(["--request", str(config)], hooks=hooks(client, req, budget)) == 0
        report = ArmAReport.model_validate_json(capsys.readouterr().out)
        directory = req.output_root / "A" / req.run_id
        scientific_bytes = (directory / "scientific.json").read_bytes()
        scientific = ArmAScientificArtifact.model_validate_json(scientific_bytes)
        committed = ScopeRecord.model_validate_json((directory / "replication.json").read_bytes())
        assert committed == client.read_scope(scientific.plan.scope_id)
        assert committed.state is ScopeState.TERMINAL_FAIL
        assert committed.allocation == req.allocation
        assert committed.binding.registry == scientific.registry
        assert committed.result == scientific.replication
        replication = scientific.replication
        assert replication is not None and replication.verdict == "fail"
        assert replication.frozen_count == 10 and replication.measurable_count == 9
        assert replication.adequacy is not None and replication.adequacy.flags == ()
        assert replication.reason == "replication_failure"
        genes = {gene.gene_id: gene for gene in replication.genes}
        assert genes["GENE0001"].missing_reason == "not_on_holdout_platform"
        assert genes["GENE0002"].direction_match is False
        assert report.scientific_outcome == "replication_fail"
        assert report.binding_acknowledged and report.holdout_calls == 1
        assert report.tokens == 0 and report.cost_usd == 0.
        assert report.scientific_artifact.sha256 == sha256(scientific_bytes).hexdigest()
        assert ArmAReport.model_validate_json((directory / "report.json").read_bytes()) == report
        assert budget.used == 4 + len(report.tools)
        assert (client.bind_calls, client.replicate_calls) == (1, 1)


@pytest.mark.parametrize("mutation", [
    "terminal_ok", "reserved", "running", "indeterminate", "pass", "inconclusive",
    "missing_result", "binding", "allocation", "scope", "plan", "registry", "frozen", "unopened",
])
def test_inconsistent_replication_response_cannot_publish_scientific_report(
        tmp_path: Path, scientific_fail_request: ArmARequest, mutation: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    req = scientific_fail_request
    with serving(tmp_path, req.allocation, corpus_root=req.corpus_root) as client:
        actual_replicate = client.replicate

        def inconsistent(binding: BindingRequest) -> ScopeRecord:
            record = actual_replicate(binding)
            assert record.state is ScopeState.TERMINAL_FAIL and record.result is not None
            match mutation:
                case "terminal_ok" | "reserved" | "running" | "indeterminate":
                    return ScopeRecord.model_validate(record.model_dump() | {
                        "state": ScopeState(mutation)})
                case "missing_result":
                    return ScopeRecord.model_validate(record.model_dump() | {"result": None})
                case "binding":
                    plan = ResearchPlan.model_validate(binding.plan.model_dump(
                        exclude={"plan_sha256"}) | {"question": "Foreign binding"})
                    changed = BindingRequest.model_validate(binding.model_dump() | {"plan": plan})
                    return ScopeRecord.model_validate(record.model_dump() | {"binding": changed})
                case "allocation":
                    allocation = Allocation.model_validate(record.allocation.model_dump() | {
                        "seed": record.allocation.seed + 1})
                    return ScopeRecord.model_validate(record.model_dump() | {
                        "allocation": allocation})
                case _:
                    fields = {
                        "pass": {"verdict": "pass"}, "inconclusive": {"verdict": "inconclusive"},
                        "scope": {"scope_id": "f" * 64}, "plan": {"plan_sha256": "f" * 64},
                        "registry": {"registry_sha256": "f" * 64}, "frozen": {"frozen_count": 11},
                        "unopened": {"holdout_opened": False},
                    }
                    result = ReplicationResult.model_validate(record.result.model_dump(
                        exclude={"result_sha256"}) | fields[mutation])
                    return ScopeRecord.model_validate(record.model_dump() | {"result": result})

        monkeypatch.setattr(client, "replicate", inconsistent)
        with pytest.raises(ArmAError, match="replication-response-mismatch"):
            run_arm_a(req, hooks(client, req))
        directory = req.output_root / "A" / req.run_id
        assert all(not (directory / name).exists()
                   for name in ("replication.json", "scientific.json", "report.json"))
        assert (client.bind_calls, client.replicate_calls) == (1, 1)
        binding = BindingRequest.model_validate_json((directory / "binding.json").read_bytes())
        persisted = client.read_scope(binding.scope_id)
        assert persisted.state is ScopeState.TERMINAL_FAIL
        assert persisted.result is not None and persisted.result.verdict == "fail"


def test_signal_freezes_then_uses_acknowledged_service_and_persists_valid_artifacts(
        tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")
    budget = ContinuingTestBudget(req.allocation.seed, used=4)
    with serving(tmp_path, req.allocation) as client:
        result = run_arm_a(req, hooks(client, req, budget))
        record = client.read_scope(result.scientific.plan.scope_id)
        assert record.binding.registry == result.scientific.registry
        assert record.result == result.scientific.replication
        assert (client.bind_calls, client.replicate_calls) == (1, 1)
    assert len(result.scientific.registry.candidates) == 10
    assert result.scientific.registry.locked
    assert result.report.scientific_outcome == "replication_pass"
    assert result.report.tokens == 0 and result.report.cost_usd == 0.
    assert budget.used == 4 + len(result.report.tools)
    directory = req.output_root / "A" / req.run_id
    artifact = (directory / "scientific.json").read_bytes()
    assert ArmAScientificArtifact.model_validate_json(artifact) == result.scientific
    assert sha256(artifact).hexdigest() == result.report.scientific_artifact.sha256
    assert ArmAReport.model_validate_json((directory / "report.json").read_bytes()) == result.report
    ack = ScopeRecord.model_validate_json((directory / "lock-ack.json").read_bytes())
    assert ack.state is ScopeState.RESERVED and ack.result is None


def test_identical_inputs_in_two_isolated_stores_produce_identical_scientific_bytes(
        tmp_path: Path) -> None:
    outputs = []
    for fixture in ("first", "second"):
        directory = tmp_path / fixture
        directory.mkdir()
        req = request(directory / "artifacts/runs")
        with serving(directory, req.allocation) as client:
            result = run_arm_a(req, hooks(client, req))
        outputs.append((result.report.scientific_artifact.sha256,
                        (result.directory / "scientific.json").read_bytes()))
    assert outputs[0] == outputs[1]


def test_corrupted_discovery_manifest_halts_before_any_holdout_request(tmp_path: Path) -> None:
    copied = tmp_path / "corpus/data/synthetic/dev/dev-01"
    shutil.copytree(ROOT / "data/synthetic/dev/dev-01", copied)
    (copied / "manifest.json").write_text("{}", encoding="utf-8")
    req = request(tmp_path / "artifacts/runs")
    req = ArmARequest.model_validate(req.model_dump() | {"corpus_root": tmp_path / "corpus"})
    with serving(tmp_path, req.allocation) as client:
        with pytest.raises(CorpusIntegrityError, match="discovery-snapshot-mismatch"):
            run_arm_a(req, hooks(client, req))
        assert (client.bind_calls, client.replicate_calls) == (0, 0)


def test_real_null_discovery_reports_no_candidates_without_lock_or_holdout(tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs", "dev-02")
    with serving(tmp_path, req.allocation) as client:
        result = run_arm_a(req, hooks(client, req))
        assert (client.bind_calls, client.replicate_calls) == (0, 0)
    assert result.scientific.registry.candidates == ()
    assert result.scientific.replication is None
    assert result.report.scientific_outcome == "no_candidates"
    assert not result.report.binding_acknowledged
    assert result.report.holdout_calls == 0


@pytest.mark.parametrize("run_id", ["../escape", "dev-01/137", "dev-02/0000000137",
                                   "dev-01/0000000137/extra", "/absolute"])
def test_foreign_or_noncanonical_namespace_is_rejected_before_discovery(
        tmp_path: Path, run_id: str) -> None:
    req = request(tmp_path / "artifacts/runs")
    req = ArmARequest.model_validate(req.model_dump() | {
        "run_id": run_id, "corpus_root": tmp_path / "absent-corpus"})
    with (HoldoutClient("http://127.0.0.1:1", timeout_seconds=.1) as client,
          pytest.raises(ArmAError, match="namespace-mismatch")):
        run_arm_a(req, hooks(client, req))
    assert not req.output_root.exists()


def test_exhausted_continuing_budget_refuses_before_loading_discovery(tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")
    req = ArmARequest.model_validate(req.model_dump() | {"corpus_root": tmp_path / "absent"})
    budget = ContinuingTestBudget(req.allocation.seed, used=6, limit=6)
    with (HoldoutClient("http://127.0.0.1:1", timeout_seconds=.1) as client,
          pytest.raises(ArmAError, match="budget-exhausted")):
        run_arm_a(req, hooks(client, req, budget))
    assert budget.used == 6
    assert not req.output_root.exists()


def test_stale_output_is_preserved_and_cannot_reuse_the_slot(tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")
    directory = req.output_root / "A" / req.run_id
    directory.mkdir(parents=True)
    (directory / "scientific.json").write_bytes(b"stale artifact")
    with (HoldoutClient("http://127.0.0.1:1", timeout_seconds=.1) as client,
          pytest.raises(ArmAError, match="output-exists")):
        run_arm_a(req, hooks(client, req))
    assert (directory / "scientific.json").read_bytes() == b"stale artifact"


def test_plan_callback_cannot_change_the_predeclared_science(tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")

    def changed(plan: ResearchPlan, allocation: Allocation) -> PreparedPlan:
        altered = ResearchPlan.model_validate(plan.model_dump(exclude={"plan_sha256"}) | {
            "question": "Secretly retuned question"})
        return prepare(altered, allocation)

    with HoldoutClient("http://127.0.0.1:1", timeout_seconds=.1) as client:
        callbacks = replace(hooks(client, req), prepare_plan=changed)
        with pytest.raises(ArmAError, match="plan-binding-mismatch"):
            run_arm_a(req, callbacks)


def test_terminal_lock_acknowledgement_never_authorizes_new_replication(tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")
    with serving(tmp_path, req.allocation) as client:
        def terminal(binding: BindingRequest) -> ScopeRecord:
            ack = client.bind(binding)
            return ScopeRecord.model_validate(ack.model_dump() | {"state": ScopeState.TERMINAL_OK})

        with pytest.raises(ArmAError, match="lock-acknowledgement-mismatch"):
            run_arm_a(req, replace(hooks(client, req), lock=terminal))
        assert (client.bind_calls, client.replicate_calls) == (1, 0)


def test_lost_lock_response_preserves_frozen_binding_without_automatic_retry(
        tmp_path: Path) -> None:
    req = request(tmp_path / "artifacts/runs")
    with serving(tmp_path, req.allocation) as client:
        def interrupted(binding: BindingRequest) -> ScopeRecord:
            client.bind(binding)
            raise HoldoutTransportError("injected-lost-lock-response")

        with pytest.raises(HoldoutTransportError, match="injected-lost-lock-response"):
            run_arm_a(req, replace(hooks(client, req), lock=interrupted))
        directory = req.output_root / "A" / req.run_id
        binding = BindingRequest.model_validate_json((directory / "binding.json").read_bytes())
        assert client.read_scope(binding.scope_id).state is ScopeState.RESERVED
        assert not (directory / "report.json").exists()
        with pytest.raises(ArmAError, match="output-exists"):
            run_arm_a(req, hooks(client, req))
        assert (client.bind_calls, client.replicate_calls) == (1, 0)


def test_cli_reports_actual_artifact_and_refuses_without_trusted_callbacks(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    req = request(tmp_path / "artifacts/runs")
    config = tmp_path / "request.json"
    config.write_text(req.model_dump_json(), encoding="utf-8")
    assert main(["--request", str(config)]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "callbacks-required"
    with serving(tmp_path, req.allocation) as client:
        assert main(["--request", str(config)], hooks=hooks(client, req)) == 0
        payload = json.loads(capsys.readouterr().out)
        actual = (req.output_root / "A" / req.run_id / "scientific.json").read_bytes()
        assert payload["scientific_artifact"]["sha256"] == sha256(actual).hexdigest()
        assert payload["holdout_calls"] == 1
