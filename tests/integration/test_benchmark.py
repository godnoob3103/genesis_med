import hashlib
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Literal, Never

import httpx
import pytest
from fastapi.testclient import TestClient
from test_holdout_service import serving

import genesis_med.eval.benchmark as benchmark
from genesis_med.data_audit.geo import load_catalog
from genesis_med.data_audit.synthetic import DEV_IDS, EVAL_IDS, load_snapshot
from genesis_med.eval.arm_a import DEFAULT_PLAN
from genesis_med.eval.benchmark import (
    BenchmarkConfig,
    BenchmarkProviderRuntime,
    BenchmarkRefusedError,
    BenchmarkResult,
    BenchmarkRunner,
    create_benchmark_app,
    enumerate_matrix,
    reconcile,
)
from genesis_med.eval.entitlement import (
    Completion,
    EntitlementManifest,
    EntitlementStore,
    Interruption,
    ScientificOutcome,
    SlotRecord,
    SlotState,
    UsageEntry,
    build_manifest,
    derive_seed,
    load_manifest,
)
from genesis_med.evidence import RunSnapshot, RunSpec, WriterGrant, WriterKey
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutHTTPError,
    ScopeRecord,
    ScopeState,
    ServiceConfig,
)
from genesis_med.llm.openai_compat import OpenAICompatibleAdapter
from genesis_med.llm.provider import LLMTimeoutError, LLMTransportError, ProviderMode, TokenUsage
from genesis_med.orchestrator.arms import DEFAULT_ENVELOPES, ArmAssemblyError, ProviderIdentity
from genesis_med.orchestrator.graph import WorkflowGraph
from genesis_med.orchestrator.prompts import PlanScope, ScientificRole, UsageAttempt
from genesis_med.orchestrator.roles import PhaseCallbacks, RoleError, RoleSettings, ScientificRoles
from genesis_med.schemas import (
    ArtifactRef,
    Candidate,
    CandidateRegistry,
    Phase,
    ResearchPlan,
    RunBudget,
    TransitionEvent,
    WorkflowState,
    WorkflowStatus,
)
from genesis_med.tools import Broker
from genesis_med.validator.policy import public_bytes

ROOT = Path(__file__).resolve().parents[2]


def make_pool(directory: Path, tasks: tuple[str, ...] = DEV_IDS) -> BenchmarkConfig:
    corpus = directory / "corpus"
    for task in tasks:
        shutil.copytree(ROOT / "data/synthetic/dev" / task,
                        corpus / "data/synthetic/dev" / task)
        shutil.copytree(ROOT / "data/holdout_locked" / task,
                        corpus / "data/holdout_locked" / task)
    (corpus / "configs").mkdir()
    shutil.copyfile(ROOT / "configs/score.yaml", corpus / "configs/score.yaml")
    shutil.copytree(ROOT / "configs/genesets", corpus / "configs/genesets")
    allocations = tuple(a for a in build_manifest(ROOT).allocations if a.task_id in tasks)
    manifest = EntitlementManifest(namespace=f"task21-{directory.name}", purpose="fixture",
                                   allocations=allocations)
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
    return BenchmarkConfig(manifest_path=manifest_path, corpus_root=corpus,
        database_path=directory / "ledger.sqlite", artifact_root=directory / "artifacts/runs",
        policy_path=ROOT / "configs/policy.yaml", catalog_path=ROOT / "configs/datasets.yaml",
        cache_dir=ROOT / "tests/fixtures/geo/cache",
        fixture_pubmed_dir=ROOT / "tests/fixtures/pubmed", timeout_seconds=60)


def artifact_hashes(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


def make_completion_pool(directory: Path) -> BenchmarkConfig:
    corpus = directory / "corpus"
    shutil.copytree(ROOT / "data/synthetic/dev/dev-02", corpus / "data/synthetic/dev/dev-02")
    (corpus / "configs").mkdir()
    shutil.copyfile(ROOT / "configs/score.yaml", corpus / "configs/score.yaml")
    shutil.copytree(ROOT / "configs/genesets", corpus / "configs/genesets")
    allocation = Allocation(task_id="dev-02",
        snapshot_sha=load_snapshot(ROOT, "dev-02").snapshot_sha,
        arm="A", seed=derive_seed("dev-02", "A", 0), seed_index=0)
    manifest = EntitlementManifest(namespace=f"api-completion-{directory.name}", purpose="fixture",
                                   allocations=(allocation,))
    manifest_path = directory / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
    return BenchmarkConfig(manifest_path=manifest_path, corpus_root=corpus,
        database_path=directory / "ledger.sqlite", artifact_root=directory / "artifacts/runs",
        policy_path=ROOT / "configs/policy.yaml", catalog_path=ROOT / "configs/datasets.yaml",
        cache_dir=ROOT / "tests/fixtures/geo/cache",
        fixture_pubmed_dir=ROOT / "tests/fixtures/pubmed", service_url="http://127.0.0.1:1",
        timeout_seconds=60)


def test_http_fixed_pipeline_completion_preserves_halted_graph_and_resume(tmp_path: Path) -> None:
    config = make_completion_pool(tmp_path)
    runner = BenchmarkRunner(config)
    allocation = runner.manifest.allocations[0]
    with TestClient(create_benchmark_app(config)) as client:
        created = client.post("/api/runs", json={"question": "Synthetic airway completion proof",
            "cohort_id": "dev-02", "arm": "A", "provider_mode": "scripted"})
        assert created.status_code == 201, created.text
        run_id = created.json()["run_id"]
        prepared = runner.open_prepared(allocation)
        original = prepared.run
        assert prepared.graph.read_status(run_id).state.version == 1
        assert runner.store.usage(allocation) == ()
        assert prepared.validator.snapshot(run_id).tools == ()
        assert not (original.workspace / "scientific.json").exists()

        authorized = client.post(f"/api/runs/{run_id}/authorize", json={"expected_version": 1})
        assert authorized.status_code == 200, authorized.text
        state = authorized.json()["state"]
        assert (state["status"], state["phase"], state["version"], state["reason"]) == (
            "halted", Phase.AUTHORIZE.value, 5, "fixed-pipeline-completed")
        assert authorized.json()["completed_phases"] == []
        assert client.get(f"/api/runs/{run_id}/state").json()["state"] == state
        before_reads = (runner.store.read(allocation), runner.store.budget(allocation),
                        artifact_hashes(config.artifact_root))
        results = client.get(f"/api/runs/{run_id}/results")
        assert results.status_code == 200, results.text
        payload = results.json()
        assert payload["mode"] == "PERSISTED" and payload["state"] == state
        assert payload["release"] is None and payload["completed_phases"] == []
        persisted = BenchmarkResult.model_validate_json(json.dumps(payload["result"]))
        assert persisted.action == "skipped" and persisted.allocation == allocation
        assert persisted.state is SlotState.TERMINAL_OK
        assert persisted.scientific_outcome is ScientificOutcome.NO_CANDIDATES
        assert persisted.provenance.run_namespace == created.json()["namespace"]
        assert persisted.provenance.plan == original.plan
        assert persisted.provenance.workflow_status is WorkflowStatus.HALTED
        assert persisted.provenance.holdout is None
        replay = client.get("/api/replays")
        assert replay.status_code == 200, replay.text
        assert [(item["run_id"], item["mode"], item["state"], item["result"])
                for item in replay.json()["replays"]] == [
                    (run_id, "REPLAY", state, payload["result"])]
        assert (runner.store.read(allocation), runner.store.budget(allocation),
                artifact_hashes(config.artifact_root)) == before_reads

    assert runner.open_prepared(allocation).run == original
    slot = runner.store.read(allocation)
    assert slot.state is SlotState.TERMINAL_OK
    assert slot.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert slot.binding is not None and slot.binding.registry.candidates == ()
    assert slot.acknowledgement is None and slot.completion is not None
    assert slot.completion.holdout is None
    files, usage, budget = (artifact_hashes(config.artifact_root), runner.store.usage(allocation),
                            runner.store.budget(allocation))
    resumed = runner.execute(allocation, resume=True)
    assert resumed.action == "skipped"
    assert (artifact_hashes(config.artifact_root), runner.store.usage(allocation),
             runner.store.budget(allocation)) == (files, usage, budget)


@pytest.mark.parametrize("fault", ("interrupted", "missing", "forged", "terminal-fail"))
def test_http_fixed_pipeline_refuses_unverified_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    config = make_completion_pool(tmp_path)
    complete = benchmark._ResultStore.complete

    def publication_fault(
        store: benchmark._ResultStore, allocation: Allocation, completion: Completion,
    ) -> SlotRecord:
        if fault == "interrupted":
            return store.read(allocation)
        if fault == "terminal-fail":
            return complete(store, allocation, completion.model_copy(update={
                "state": SlotState.TERMINAL_FAIL,
                "scientific_outcome": ScientificOutcome.ANALYSIS_ERROR}))
        slot = complete(store, allocation, completion)
        path = config_workspace(config, allocation.arm, allocation.task_id,
                                 allocation.seed) / "benchmark-result.json"
        if fault == "missing":
            path.unlink()
        else:
            body = json.loads(path.read_bytes())
            body["run_namespace"] = "forged-foreign-namespace"
            path.write_text(json.dumps(body), encoding="utf-8")
        return slot

    monkeypatch.setattr(benchmark._ResultStore, "complete", publication_fault)
    with TestClient(create_benchmark_app(config)) as client:
        created = client.post("/api/runs", json={"question": "Synthetic interrupted publication",
            "cohort_id": "dev-02", "arm": "A", "provider_mode": "scripted"})
        assert created.status_code == 201
        run_id = created.json()["run_id"]
        response = client.post(f"/api/runs/{run_id}/authorize", json={"expected_version": 1})
        persisted = client.get(f"/api/runs/{run_id}/state").json()["state"]
    assert response.status_code == (409 if fault == "terminal-fail" else 503)
    assert response.json()["detail"]["code"] == (
        "execution-stopped" if fault == "terminal-fail" else "executor-failed")
    assert (persisted["status"], persisted["reason"]) == (
        ("halted", "fixed-pipeline-completed") if fault == "terminal-fail"
        else ("failed", "executor-failed"))
    runner = BenchmarkRunner(config)
    slot = runner.store.records()[0]
    if fault == "interrupted":
        assert slot.state is SlotState.INDETERMINATE and slot.completion is None
        assert slot.interruption_reason == "insufficient-durable-proof"
    elif fault == "terminal-fail":
        assert slot.state is SlotState.TERMINAL_FAIL and slot.completion is not None
    else:
        assert slot.state is SlotState.TERMINAL_OK and slot.completion is not None


def test_manifest_enumeration_preserves_exact_trusted_tuples_without_writes(tmp_path: Path) -> None:
    manifest = load_manifest(ROOT / "configs/entitlement.json", ROOT)
    config = BenchmarkConfig(database_path=tmp_path / "unopened.sqlite",
                             artifact_root=tmp_path / "absent")
    runner = BenchmarkRunner(config)
    full = runner.enumerate("full")
    smoke = runner.enumerate("smoke")
    for rows, tasks, indices, count in ((full, EVAL_IDS, range(3), 288),
                                      (smoke, DEV_IDS, range(1), 12)):
        expected = {a for a in manifest.allocations
                    if a.task_id in tasks and a.seed_index in indices}
        assert {row.allocation for row in rows} == expected
        assert len(rows) == count
        assert len({(r.allocation.task_id, r.allocation.snapshot_sha, r.allocation.arm,
                     r.allocation.seed_index) for r in rows}) == count
        assert all(row.workspace.name == f"{row.allocation.seed:010d}" for row in rows)
        assert all(type(row.allocation.seed) is int for row in rows)
    assert full == enumerate_matrix(manifest, "full", config.artifact_root)
    assert not config.database_path.exists() and not config.artifact_root.exists()


def test_twelve_real_executions_then_resume_preserves_artifacts_usage_and_holdout(
    tmp_path: Path,
) -> None:
    config = make_pool(tmp_path)
    manifest = load_manifest(config.manifest_path, config.corpus_root)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite",
        corpus_root=config.corpus_root, namespace=manifest.namespace,
        allocations=manifest.allocations)
    with serving(service) as client:
        runner = BenchmarkRunner(config.model_copy(update={"service_url": client.base_url}))
        results = runner.run("smoke", max_parallel=4)
        store = runner.store
        assert len(results) == 12
        assert all(result.action == "executed" and result.state is SlotState.TERMINAL_OK
                   for result in results)
        assert all(result.scientific_outcome is not None for result in results)
        assert {result.allocation.arm for result in results} == {"A", "B", "C", "D"}
        assert all(result.budget.aggregate.tool_calls > 0 for result in results)
        empty = [row for row in store.records()
                 if row.scientific_outcome is ScientificOutcome.NO_CANDIDATES]
        assert empty
        assert all(row.binding is not None and not row.binding.registry.candidates
                   and row.acknowledgement is None and row.completion is not None
                   and row.completion.holdout is None for row in empty)
        before_artifacts = artifact_hashes(config.artifact_root)
        before_ledger = store.records()
        before_usage = tuple(store.budget(row.allocation) for row in before_ledger)
        before_holdout = tuple(client.read_scope(row.binding.scope_id)
                               for row in before_ledger if row.acknowledgement is not None
                               and row.binding is not None)
        resumed = runner.run("smoke", resume=True, max_parallel=4)
        assert len(resumed) == 12 and all(row.action == "skipped" for row in resumed)
        assert store.records() == before_ledger
        assert tuple(store.budget(row.allocation) for row in before_ledger) == before_usage
        after_holdout = tuple(client.read_scope(row.binding.scope_id) for row in before_ledger
            if row.acknowledgement is not None and row.binding is not None)
        assert after_holdout == before_holdout
        assert artifact_hashes(config.artifact_root) == before_artifacts


def test_repeated_interrupted_resume_refuses_and_never_restores_allowance(tmp_path: Path) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-02",)))
    allocation = runner.manifest.allocations[0]
    budget = RunBudget(max_tokens=50_000, max_tool_calls=200, timeout_seconds=20,
                       seed=allocation.seed)
    slot = runner.store.claim(allocation, budget)
    runner.store.interrupt(allocation, Interruption(expected_version=slot.version,
                                                  reason="owned-process-interruption"))
    before = runner.store.read(allocation)
    for _ in range(2):
        with pytest.raises(BenchmarkRefusedError, match="indeterminate"):
            reconcile(runner.store, allocation, "http://127.0.0.1:1")
    assert runner.store.read(allocation) == before
    assert runner.store.budget(allocation).limits == budget


def test_native_graph_interruption_with_insufficient_proof_is_persisted_before_cli_refusal(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    shutil.copytree(ROOT / "data/synthetic/dev/dev-02",
                    corpus / "data/synthetic/dev/dev-02")
    (corpus / "configs").mkdir()
    shutil.copytree(ROOT / "configs/genesets", corpus / "configs/genesets")
    for filename in ("policy.yaml", "score.yaml", "datasets.yaml"):
        shutil.copyfile(ROOT / "configs" / filename, corpus / "configs" / filename)
    for relative in ("tests/fixtures/geo/cache", "tests/fixtures/pubmed"):
        shutil.copytree(ROOT / relative, corpus / relative)
    allocation = Allocation(task_id="dev-02",
        snapshot_sha=load_snapshot(corpus, "dev-02").snapshot_sha, arm="B",
        seed=derive_seed("dev-02", "B", 0), seed_index=0)
    manifest = EntitlementManifest(namespace=f"task21-native-recovery-{tmp_path.name}",
        purpose="fixture", allocations=(allocation,))
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
    config = BenchmarkConfig(manifest_path=manifest_path, corpus_root=corpus,
        database_path=tmp_path / "ledger.sqlite", artifact_root=tmp_path / "artifacts/runs",
        policy_path=corpus / "configs/policy.yaml", catalog_path=corpus / "configs/datasets.yaml",
        cache_dir=corpus / "tests/fixtures/geo/cache",
        fixture_pubmed_dir=corpus / "tests/fixtures/pubmed", timeout_seconds=60)
    config_path = tmp_path / "config.json"
    config_path.write_text(config.model_dump_json(), encoding="utf-8")
    fault_script = (
        "import os, sys\n"
        "from genesis_med.eval import benchmark\n"
        "from genesis_med.orchestrator.graph import WorkflowGraph\n"
        "def exit_at_graph_entry(graph, run_id):\n"
        "    os._exit(37)\n"
        "WorkflowGraph.run = exit_at_graph_entry\n"
        "raise SystemExit(benchmark.main(['run', '--config', sys.argv[1], "
        "'--matrix', 'smoke', '--authorize']))\n"
    )
    fault_argv = [sys.executable, "-B", "-c", fault_script, str(config_path)]
    fault = subprocess.run(fault_argv, cwd=ROOT, capture_output=True, text=True,
                           timeout=90, check=False)
    runner = BenchmarkRunner(config)
    prepared = runner.open_prepared(allocation)
    snapshot_before = prepared.validator.snapshot(prepared.run.run_id)
    slot_before = runner.store.read(allocation)
    budget_before = runner.store.budget(allocation)
    usage_before = runner.store.usage(allocation)
    artifacts_before = artifact_hashes(config.artifact_root)
    authority_sha256 = hashlib.sha256(runner._authority_path(allocation).read_bytes()).hexdigest()
    run_sha256 = hashlib.sha256(prepared.run.model_dump_json().encode()).hexdigest()
    recovery_argv = [sys.executable, "-B", "-m", "genesis_med.eval.benchmark", "recover",
        "--config", str(config_path), "--run-id", f"B/dev-02/{allocation.seed:010d}"]
    recoveries = []
    for _ in range(2):
        completed = subprocess.run(recovery_argv, cwd=ROOT, capture_output=True, text=True,
                                   timeout=90, check=False)
        slot = runner.store.read(allocation)
        recoveries.append({
            "argv": recovery_argv, "exit": completed.returncode,
            "refusal": json.loads(completed.stderr),
            "slot": {"state": slot.state.value, "version": slot.version,
                     "interruption_reason": slot.interruption_reason,
                     "plan_sha256": slot.plan.plan_sha256 if slot.plan is not None else None,
                     "binding_present": slot.binding is not None,
                     "acknowledgement_present": slot.acknowledgement is not None,
                     "completion_present": slot.completion is not None},
            "budget": runner.store.budget(allocation).model_dump(mode="json"),
            "usage": [entry.model_dump(mode="json") for entry in runner.store.usage(allocation)],
            "artifacts": artifact_hashes(config.artifact_root),
        })
    snapshot_after = prepared.validator.snapshot(prepared.run.run_id)
    authority_after = hashlib.sha256(runner._authority_path(allocation).read_bytes()).hexdigest()
    print(json.dumps({
        "run_id": prepared.run.run_id, "manifest_sha256": manifest.manifest_sha256,
        "run_sha256": run_sha256, "authority_sha256_before": authority_sha256,
        "authority_sha256_after": authority_after,
        "fault": {"argv": fault_argv, "exit": fault.returncode,
                  "boundary": "original WorkflowGraph.run entry", "native": "os._exit(37)"},
        "before_recovery": {"slot": {"state": slot_before.state.value,
            "version": slot_before.version, "plan_sha256": slot_before.plan.plan_sha256
            if slot_before.plan is not None else None},
            "budget": budget_before.model_dump(mode="json"),
            "usage": [entry.model_dump(mode="json") for entry in usage_before],
            "workflow_state": snapshot_before.state.model_dump(mode="json"),
            "events": [row.event.model_dump(mode="json") for row in snapshot_before.events],
            "tool_count": len(snapshot_before.tools), "claim_count": len(snapshot_before.claims),
            "release_present": snapshot_before.release is not None,
            "artifacts": artifacts_before},
        "recoveries": recoveries,
        "workflow_unchanged": snapshot_after == snapshot_before,
        "claim_count_after": len(runner.store.records()),
    }, sort_keys=True), flush=True)
    assert fault.returncode == 37, fault.stderr
    assert slot_before.state is SlotState.ALLOCATED
    assert slot_before.plan == prepared.run.plan
    assert len(recoveries) == 2
    assert [row["exit"] for row in recoveries] == [1, 1]
    assert [row["refusal"]["detail"] for row in recoveries] == [
        "insufficient-durable-proof", "ledger-indeterminate"]
    assert [row["slot"]["state"] for row in recoveries] == ["indeterminate", "indeterminate"]
    assert recoveries[0]["slot"]["version"] == slot_before.version + 1
    assert recoveries[0]["slot"]["interruption_reason"] == "insufficient-durable-proof"
    assert recoveries[0]["slot"]["plan_sha256"] == slot_before.plan.plan_sha256
    assert not recoveries[0]["slot"]["binding_present"]
    assert not recoveries[0]["slot"]["acknowledgement_present"]
    assert not recoveries[0]["slot"]["completion_present"]
    assert recoveries[1]["slot"] == recoveries[0]["slot"]
    assert all(row["budget"] == budget_before.model_dump(mode="json") for row in recoveries)
    assert all(row["usage"] == [entry.model_dump(mode="json") for entry in usage_before]
               for row in recoveries)
    assert all(row["artifacts"] == artifacts_before for row in recoveries)
    assert authority_after == authority_sha256
    assert snapshot_after == snapshot_before
    assert len(runner.store.records()) == 1


def test_incomplete_claim_is_marked_indeterminate_without_discovery(tmp_path: Path) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-02",)))
    allocation = runner.manifest.allocations[0]
    runner.store.claim(allocation, RunBudget(max_tokens=1000, max_tool_calls=20,
        timeout_seconds=20, seed=allocation.seed))
    with pytest.raises(BenchmarkRefusedError, match="insufficient-durable-proof"):
        reconcile(runner.store, allocation, "http://127.0.0.1:1")
    assert runner.store.read(allocation).state is SlotState.INDETERMINATE
    assert not config_workspace(runner.config, allocation.arm, allocation.task_id,
                                 allocation.seed).exists()


def config_workspace(config: BenchmarkConfig, arm: str, task: str, seed: int) -> Path:
    return config.artifact_root / arm / task / f"{seed:010d}"


def test_two_independent_runners_have_one_winner_for_last_slot(tmp_path: Path) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    original = load_manifest(config.manifest_path, config.corpus_root)
    manifest = EntitlementManifest(namespace=original.namespace, purpose="fixture",
                                   allocations=(original.allocations[0],))
    config.manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")
    first, second = BenchmarkRunner(config), BenchmarkRunner(config)
    _ = first.store
    _ = second.store
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(runner.run, "smoke") for runner in (first, second)]
        outcomes: list[BenchmarkResult] = []
        failures = []
        for future in futures:
            try:
                outcomes.extend(future.result())
            except RuntimeError as error:
                failures.append(error)
    assert len(outcomes) == 1 and outcomes[0].action == "executed"
    assert len(failures) == 1
    assert len(first.store.records()) == 1
    assert first.store.records()[0].state is SlotState.TERMINAL_OK
    with pytest.raises(BenchmarkRefusedError, match="resume-required"):
        second.run("smoke")


def test_corrupt_committed_artifact_prevents_successful_resume(tmp_path: Path) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-02",)))
    allocation = runner.manifest.allocations[0]
    result = runner.execute(allocation)
    path = runner.config.artifact_root / result.artifacts[0].path
    path.write_text("corrupted", encoding="utf-8")
    with pytest.raises(BenchmarkRefusedError, match="artifact"):
        reconcile(runner.store, allocation, runner.config.service_url)
    assert runner.store.read(allocation).state is SlotState.TERMINAL_OK


def test_invalid_parallelism_and_stale_manifest_fail_before_claim(tmp_path: Path) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    runner = BenchmarkRunner(config)
    with pytest.raises(BenchmarkRefusedError, match="invalid-parallelism"):
        runner.run("smoke", max_parallel=0)
    assert not config.database_path.exists()
    raw = json.loads(config.manifest_path.read_text(encoding="utf-8"))
    raw["allocations"][0]["snapshot_sha"] = "0" * 64
    raw.pop("manifest_sha256")
    stale = EntitlementManifest.model_validate_json(json.dumps(raw))
    config.manifest_path.write_text(stale.model_dump_json(), encoding="utf-8")
    with pytest.raises(RuntimeError, match="stale_snapshot"):
        BenchmarkRunner(config)
    assert not config.database_path.exists()


def bound_slot(runner: BenchmarkRunner) -> BindingRequest:
    allocation = runner.manifest.allocations[0]
    store = runner.store
    store.claim(allocation, RunBudget(max_tokens=50_000, max_tool_calls=200,
        timeout_seconds=60, seed=allocation.seed))
    plan = store.prepare_plan(allocation, DEFAULT_PLAN)
    envelope = store.read(allocation).envelope
    assert envelope is not None and plan.scope_id is not None
    registry = CandidateRegistry(scope_id=plan.scope_id, plan_sha256=plan.plan_sha256,
        candidates=(Candidate(gene_id="GENE0001", direction="down", log2fc=-1.0,
            moderated_t=-5.0, p_value=0.001, q_value=0.002, ci_low=-1.2, ci_high=-0.8,
            s=0.8, e=0.8, b=1.0, r=1.0, p=0.0),)).lock()
    binding = BindingRequest(plan=plan, envelope=envelope, registry=registry)
    store.freeze(allocation, binding)
    return binding


def test_committed_replication_without_execution_artifacts_is_not_success(tmp_path: Path) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-01",)))
    allocation = runner.manifest.allocations[0]
    binding = bound_slot(runner)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite",
        corpus_root=runner.config.corpus_root, namespace=runner.manifest.namespace,
        allocations=runner.manifest.allocations)
    with serving(service) as client:
        runner.store.acknowledge(allocation, client.bind(binding))
        current = runner.store.read(allocation)
        runner.store.start_running(allocation, current.version)
        committed = client.replicate(binding)
        assert committed.result is not None
        before = runner.store.budget(allocation)
        with pytest.raises(BenchmarkRefusedError, match="insufficient-durable-proof"):
            reconcile(runner.store, allocation, client.base_url)
        assert runner.store.read(allocation).state is SlotState.INDETERMINATE
        assert client.read_scope(binding.scope_id) == committed
        assert runner.store.budget(allocation) == before


def test_service_indeterminate_dominates_nonterminal_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-01",)))
    allocation = runner.manifest.allocations[0]
    binding = bound_slot(runner)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite",
        corpus_root=runner.config.corpus_root, namespace=runner.manifest.namespace,
        allocations=runner.manifest.allocations)
    with serving(service) as client:
        with monkeypatch.context() as fault:
            fault.setenv("HOLDOUT_FAULT_AFTER_RESERVE", "1")
            with pytest.raises(HoldoutHTTPError, match="fault_after_reserve"):
                client.bind(binding)
        before = runner.store.read(allocation)
        assert client.read_scope(binding.scope_id).state is ScopeState.INDETERMINATE
        for _ in range(2):
            with pytest.raises(BenchmarkRefusedError, match="holdout-indeterminate"):
                reconcile(runner.store, allocation, client.base_url)
        assert runner.store.read(allocation) == before
        assert client.read_scope(binding.scope_id).state is ScopeState.INDETERMINATE


def test_reporting_failure_can_follow_committed_replication_without_state_name_equality(
    tmp_path: Path,
) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-01",)))
    allocation = runner.manifest.allocations[0]
    binding = bound_slot(runner)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite",
        corpus_root=runner.config.corpus_root, namespace=runner.manifest.namespace,
        allocations=runner.manifest.allocations)
    with serving(service) as client:
        runner.store.acknowledge(allocation, client.bind(binding))
        committed = client.replicate(binding)
        assert committed.result is not None
        workspace = config_workspace(runner.config, allocation.arm, allocation.task_id,
                                     allocation.seed)
        workspace.mkdir(parents=True)
        failure = workspace / "reporting-failure.json"
        failure.write_text('{"error":"injected-reporting-failure"}', encoding="utf-8")
        ref = ArtifactRef(path=failure.relative_to(runner.config.artifact_root).as_posix(),
                          sha256=hashlib.sha256(failure.read_bytes()).hexdigest())
        slot = runner.store.read(allocation)
        runner.store.complete(allocation, Completion(expected_version=slot.version,
            state=SlotState.TERMINAL_FAIL, scientific_outcome=ScientificOutcome.ANALYSIS_ERROR,
            artifacts=(ref,), holdout=committed))
        reconciled = reconcile(runner.store, allocation, client.base_url)
        assert reconciled is not None and reconciled.state is SlotState.TERMINAL_FAIL
        assert reconciled.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
        assert client.read_scope(binding.scope_id) == committed


def test_authenticated_completed_graph_can_finalize_after_lost_ledger_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    manifest = load_manifest(config.manifest_path, config.corpus_root)
    allocation = next(a for a in manifest.allocations if a.arm == "B")
    keys: list[WriterKey] = []
    original_grant = EvidenceStore.grant

    def retain_validator(store: EvidenceStore, grant: WriterGrant) -> WriterKey:
        key = original_grant(store, grant)
        if grant.role == "VALIDATOR":
            keys.append(key)
        return key

    def crash_before_commit(allocation: object, completion: object) -> None:
        raise SystemExit("injected-process-exit-before-ledger-commit")

    runner = BenchmarkRunner(config)
    store = runner.store
    with monkeypatch.context() as fault:
        fault.setattr(EvidenceStore, "grant", retain_validator)
        fault.setattr(store, "complete", crash_before_commit)
        with pytest.raises(SystemExit, match="injected-process-exit"):
            runner.execute(allocation)
    assert len(keys) == 1
    workspace = config_workspace(config, allocation.arm, allocation.task_id, allocation.seed)
    evidence = EvidenceStore(workspace / "evidence.sqlite", keys[0])
    run_id = f"B/{allocation.task_id}/{allocation.seed:010d}"
    snapshot = evidence.snapshot(run_id)
    assert snapshot.release is not None
    before_artifacts = artifact_hashes(config.artifact_root)
    before_budget = store.budget(allocation)
    completed = reconcile(store, allocation, config.service_url, evidence=evidence)
    assert completed is not None and completed.state is SlotState.TERMINAL_OK
    assert completed.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert store.budget(allocation) == before_budget
    assert evidence.snapshot(run_id) == snapshot
    assert completed.completion is not None
    receipt = next(ref for ref in completed.completion.artifacts
                   if ref.path.endswith("/benchmark-result.json"))
    public_bytes(config.artifact_root, receipt)
    assert artifact_hashes(config.artifact_root) == {
        **before_artifacts, receipt.path: receipt.sha256}


def test_fresh_runner_recovers_completed_graph_without_supplied_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    runner = BenchmarkRunner(config)
    allocation = next(a for a in runner.manifest.allocations if a.arm == "B")

    def crash_before_commit(allocation: object, completion: object) -> None:
        raise SystemExit("restart-before-ledger-commit")

    with monkeypatch.context() as fault:
        fault.setattr(runner.store, "complete", crash_before_commit)
        with pytest.raises(SystemExit, match="restart-before-ledger-commit"):
            runner.execute(allocation)
    before = artifact_hashes(config.artifact_root)
    budget = runner.store.budget(allocation)
    recovered = BenchmarkRunner(config).execute(allocation, resume=True)
    assert recovered.action == "finalized"
    assert recovered.state is SlotState.TERMINAL_OK
    assert recovered.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert recovered.budget == budget
    assert all(artifact_hashes(config.artifact_root).get(path) == digest
               for path, digest in before.items())
    assert BenchmarkRunner(config).execute(allocation, resume=True).action == "skipped"


def test_prepared_host_refuses_science_until_original_human_authorization(tmp_path: Path) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-02",)))
    allocation = next(a for a in runner.manifest.allocations if a.arm == "B")
    prepared = runner.prepare(allocation)
    projection = prepared.graph.create(prepared.run)
    before = runner.store.read(allocation), runner.store.budget(allocation)
    assert projection.state.status is WorkflowStatus.WAITING
    assert projection.state.reason == "human-authorization-required"
    assert before[0].version == 1 and before[0].plan == prepared.run.plan
    with pytest.raises(ArmAssemblyError, match="prepared-authorization-required"):
        BenchmarkRunner(runner.config).execute_prepared(prepared.run.run_id)
    assert (runner.store.read(allocation), runner.store.budget(allocation)) == before
    assert runner.store.usage(allocation) == ()
    assert prepared.graph.read_status(prepared.run.run_id) == projection
    assert not (prepared.run.workspace / "role-records").exists()


@pytest.mark.parametrize("fault", ("missing", "altered", "foreign", "swapped"))
def test_recovery_authority_fault_refuses_without_changing_original_preparation(
    tmp_path: Path, fault: str,
) -> None:
    original = tmp_path / "original"
    original.mkdir()
    runner = BenchmarkRunner(make_pool(original, ("dev-02",)))
    allocation = next(a for a in runner.manifest.allocations if a.arm == "B")
    prepared = runner.prepare(allocation)
    prepared.graph.create(prepared.run)
    path = runner._authority_path(allocation)
    authority = json.loads(path.read_bytes())
    if fault == "missing":
        path.unlink()
    else:
        if fault == "altered":
            authority["validator"]["secret"] = "altered-credential"
        elif fault == "foreign":
            foreign = tmp_path / "foreign"
            foreign.mkdir()
            other = BenchmarkRunner(make_pool(foreign, ("dev-02",)))
            other_allocation = next(a for a in other.manifest.allocations if a.arm == "B")
            other.prepare(other_allocation)
            keys = json.loads(other._authority_path(other_allocation).read_bytes())
            authority["orchestrator"] = keys["orchestrator"]
            authority["validator"] = keys["validator"]
        else:
            authority["orchestrator"], authority["validator"] = (
                authority["validator"], authority["orchestrator"])
        path.write_text(json.dumps(authority), encoding="utf-8")
    before = (runner.store.read(allocation), runner.store.budget(allocation),
              artifact_hashes(runner.config.artifact_root))
    with pytest.raises(BenchmarkRefusedError, match="recovery-"):
        BenchmarkRunner(runner.config).open_prepared(allocation)
    assert (runner.store.read(allocation), runner.store.budget(allocation),
            artifact_hashes(runner.config.artifact_root)) == before


def test_http_host_prepares_original_plan_and_refuses_an_exhausted_tuple(tmp_path: Path) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    question = "Asthma evidence for the authorized development cohort"
    with TestClient(create_benchmark_app(config)) as client:
        response = client.post("/api/runs", json={"question": question,
            "cohort_id": "dev-02", "arm": "B", "provider_mode": "scripted"})
        assert response.status_code == 201, response.text
        view = response.json()
        assert view["state"]["status"] == "waiting"
        assert view["state"]["reason"] == "human-authorization-required"
        assert view["plan"]["question"] == question
        runner = BenchmarkRunner(config)
        allocation = runner.allocation_for(view["run_id"])
        assert runner.store.read(allocation).plan == ResearchPlan.model_validate_json(
            json.dumps(view["plan"]))
        assert runner.store.usage(allocation) == ()
        before = runner.store.records(), artifact_hashes(config.artifact_root)
        exhausted = client.post("/api/runs", json={"question": question,
            "cohort_id": "dev-02", "arm": "B", "provider_mode": "scripted"})
        assert exhausted.status_code == 503
        assert (runner.store.records(), artifact_hashes(config.artifact_root)) == before
    with TestClient(create_benchmark_app(config)) as restarted:
        persisted = restarted.get(f"/api/runs/{view['run_id']}/state")
        assert persisted.status_code == 200 and persisted.json()["mode"] == "PERSISTED"
        assert persisted.json()["state"] == view["state"]


@pytest.mark.parametrize("fault", ("unchanged", "forged"))
def test_precommit_provenance_is_reused_only_when_exactly_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    runner = BenchmarkRunner(make_pool(tmp_path, ("dev-02",)))
    allocation = next(a for a in runner.manifest.allocations if a.arm == "A")
    pending: list[Completion] = []

    def interrupt_commit(
        _store: EntitlementStore, _allocation: Allocation, completion: Completion,
    ) -> Never:
        pending.append(completion)
        raise SystemExit("restart-after-provenance-before-commit")

    with monkeypatch.context() as interruption:
        interruption.setattr(EntitlementStore, "complete", interrupt_commit)
        with pytest.raises(SystemExit, match="restart-after-provenance"):
            runner.execute(allocation)
    assert len(pending) == 1
    workspace = config_workspace(runner.config, allocation.arm, allocation.task_id, allocation.seed)
    receipt = workspace / "benchmark-result.json"
    if fault == "forged":
        body = json.loads(receipt.read_bytes())
        body["namespace"] = "forged-precommit-namespace"
        receipt.write_text(json.dumps(body), encoding="utf-8")
    before_files = artifact_hashes(runner.config.artifact_root)
    before_budget = runner.store.budget(allocation)
    before_slot = runner.store.read(allocation)
    if fault == "forged":
        with pytest.raises(BenchmarkRefusedError, match="result-provenance"):
            runner.store.complete(allocation, pending[0])
        assert runner.store.read(allocation) == before_slot
    else:
        completed = runner.store.complete(allocation, pending[0])
        assert completed.state is SlotState.TERMINAL_OK
        resumed = runner.execute(allocation, resume=True)
        assert resumed.action == "skipped"
        assert resumed.scientific_outcome is ScientificOutcome.NO_CANDIDATES
    assert runner.store.budget(allocation) == before_budget
    assert artifact_hashes(runner.config.artifact_root) == before_files


@pytest.mark.parametrize("arm", ("A", "B"))
@pytest.mark.parametrize("expired", (False, True))
def test_fresh_runner_finishes_report_without_repeating_committed_science(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm: str, expired: bool,
) -> None:
    config = make_pool(tmp_path, ("dev-01",))
    manifest = load_manifest(config.manifest_path, config.corpus_root)
    service = ServiceConfig(database_path=tmp_path / "holdout.sqlite",
        corpus_root=config.corpus_root, namespace=manifest.namespace,
        allocations=manifest.allocations)
    transition = WorkflowGraph.transition

    def interrupt_before_report(graph: WorkflowGraph, event: TransitionEvent) -> WorkflowState:
        state = transition(graph, event)
        if ((event.phase is Phase.REPORT and event.status is WorkflowStatus.ACTIVE
                and event.reason == "handler-completed")
                or (arm == "A" and event.reason is not None
                    and event.reason.startswith("fixed-pipeline-report-ready:"))):
            raise SystemExit("restart-before-report")
        return state

    with serving(service) as client:
        config = config.model_copy(update={"service_url": client.base_url})
        runner = BenchmarkRunner(config)
        allocation = next(a for a in runner.manifest.allocations if a.arm == arm)
        with monkeypatch.context() as fault:
            fault.setattr(WorkflowGraph, "transition", interrupt_before_report)
            with pytest.raises(SystemExit, match="restart-before-report"):
                runner.execute(allocation)
        slot = runner.store.read(allocation)
        assert slot.binding is not None
        committed = client.read_scope(slot.binding.scope_id)
        assert committed.result is not None
        before_files = {p: digest for p, digest in artifact_hashes(config.artifact_root).items()
                        if not p.endswith(".sqlite")}
        before_budget = runner.store.budget(allocation)
        if expired:
            class ExpiredClock:
                @staticmethod
                def now(tz: tzinfo | None = None) -> datetime:
                    return datetime.now(tz) + timedelta(days=1)

            before_slot = runner.store.read(allocation)
            all_files = artifact_hashes(config.artifact_root)
            monkeypatch.setattr(benchmark, "datetime", ExpiredClock, raising=False)
            with pytest.raises(BenchmarkRefusedError, match="recovery-budget-exhausted"):
                BenchmarkRunner(config).execute(allocation, resume=True)
            assert runner.store.read(allocation) == before_slot
            assert runner.store.budget(allocation) == before_budget
            assert artifact_hashes(config.artifact_root) == all_files
            assert client.read_scope(slot.binding.scope_id) == committed
            return
        recovered = BenchmarkRunner(config).execute(allocation, resume=True)
        assert recovered.action == "finalized" and recovered.state is SlotState.TERMINAL_OK
        assert recovered.scientific_outcome.value == committed.result.scientific_outcome
        assert client.read_scope(slot.binding.scope_id) == committed
        assert recovered.budget.limits == before_budget.limits
        assert recovered.budget.aggregate.input_tokens == before_budget.aggregate.input_tokens
        assert recovered.budget.aggregate.output_tokens == before_budget.aggregate.output_tokens
        assert recovered.budget.aggregate.tool_calls == (
            before_budget.aggregate.tool_calls + (0 if arm == "A" else 1))
        after_files = artifact_hashes(config.artifact_root)
        assert all(after_files.get(path) == digest for path, digest in before_files.items())


@pytest.mark.parametrize("fault", ("missing", "corrupt", "forged"))
def test_result_receipt_fault_refuses_resume_without_new_work(tmp_path: Path, fault: str) -> None:
    config = make_pool(tmp_path, ("dev-02",))
    runner = BenchmarkRunner(config)
    allocation = next(a for a in runner.manifest.allocations if a.arm == "A")
    result = runner.execute(allocation)
    receipt = result.workspace / "benchmark-result.json"
    if fault == "missing":
        receipt.unlink()
    elif fault == "corrupt":
        receipt.write_text("{corrupt receipt", encoding="utf-8")
    else:
        raw = json.loads(receipt.read_text(encoding="utf-8"))
        raw["namespace"] = "forged-result-namespace"
        receipt.write_text(json.dumps(raw), encoding="utf-8")
    before_files = artifact_hashes(config.artifact_root)
    before_slot = runner.store.read(allocation)
    before_budget = runner.store.budget(allocation)
    with pytest.raises(BenchmarkRefusedError, match="result-provenance"):
        BenchmarkRunner(config).execute(allocation, resume=True)
    assert runner.store.read(allocation) == before_slot
    assert runner.store.budget(allocation) == before_budget
    assert artifact_hashes(config.artifact_root) == before_files


@dataclass(slots=True)
class FaultClock:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)
    sleep_overrun: float = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds + self.sleep_overrun


@dataclass(slots=True)
class FaultTransport:
    statuses: tuple[int | Literal["timeout", "malformed"], ...]
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        self.requests.append(request)
        status = self.statuses[min(index, len(self.statuses) - 1)]
        if status == "timeout":
            raise httpx.ReadTimeout("injected-only", request=request)
        if status == "malformed":
            return httpx.Response(200, json={"model": "retry-fixture-model-v1"})
        if status != 200:
            return httpx.Response(status, json={"error": "injected-only"})
        return httpx.Response(200, json={"model": "retry-fixture-model-v1",
            "choices": [{"message": {"content": '{"role":"ARCHIVIST","query":"airway"}'}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7}})


@dataclass(frozen=True, slots=True)
class RetryComponent:
    runner: BenchmarkRunner
    allocation: Allocation
    roles: ScientificRoles
    snapshot: RunSnapshot
    transport: FaultTransport
    clock: FaultClock

    def invoke(self) -> None:
        self.roles.invoke(ScientificRole.ARCHIVIST, self.snapshot)


def retry_component(directory: Path, transport: FaultTransport,
                    budget: RunBudget | None = None) -> RetryComponent:
    config = make_pool(directory, ("dev-01",))
    clock = FaultClock()
    adapter = OpenAICompatibleAdapter.from_env({
        "GENESIS_MED_LLM_BASE_URL": "http://127.0.0.1:1/injected-only",
        "GENESIS_MED_LLM_MODEL": "retry-fixture-model-v1",
        "GENESIS_MED_LLM_API_KEY": "inert-fixture"}, transport=httpx.MockTransport(transport))
    runner = BenchmarkRunner(config, BenchmarkProviderRuntime(adapter, ProviderIdentity(
        provider=adapter.provider, model=adapter.model, version=adapter.version,
        mode=ProviderMode.LIVE), clock))
    allocation = next(a for a in runner.manifest.allocations if a.arm == "C")
    store = runner.store
    budget = (budget or RunBudget(max_tokens=1000, max_tool_calls=40,
                                 timeout_seconds=20, seed=allocation.seed)).model_copy(
                                     update={"seed": allocation.seed})
    store.claim(allocation, budget)
    plan = store.prepare_plan(allocation, DEFAULT_PLAN)
    envelope = store.read(allocation).envelope
    assert envelope is not None
    workspace = config_workspace(config, allocation.arm, allocation.task_id, allocation.seed)
    workspace.mkdir(parents=True)
    policy = workspace / "policy.json"
    policy.write_bytes(config.policy_path.read_bytes())
    run_id = f"{allocation.arm}/{allocation.task_id}/{allocation.seed:010d}"
    namespace = (f"{runner.manifest.namespace}-{allocation.arm}-"
                 f"{allocation.task_id}-{allocation.seed}")

    def pin(plan: ResearchPlan) -> PlanScope:
        return PlanScope(plan=plan, envelope=envelope)

    def lock(request: BindingRequest) -> ScopeRecord:
        raise AssertionError("provider test reached LOCK")

    def usage(event_id: str, attempt: UsageAttempt, usage: TokenUsage) -> None:
        store.record_usage(allocation, UsageEntry(event_id=event_id, role=attempt.role.value,
                                                 phase=attempt.phase, usage=usage))

    roles = ScientificRoles(RoleSettings(run_id=run_id, namespace=namespace, workspace=workspace,
        corpus_root=config.corpus_root, task_id=allocation.task_id, service_url=config.service_url,
        broker=Broker(load_catalog(config.catalog_path)), envelopes=DEFAULT_ENVELOPES),
        PhaseCallbacks(pin, lock, usage), runner.provider_for(allocation))
    snapshot = RunSnapshot(run=RunSpec(run_id=run_id, namespace=namespace, workspace=workspace,
        request=plan.question, plan=plan, budget=budget, policy=ArtifactRef(path="policy.json",
        sha256=hashlib.sha256(policy.read_bytes()).hexdigest())), state=WorkflowState(
            run_id=run_id, phase=Phase.RETRIEVE))
    return RetryComponent(runner, allocation, roles, snapshot, transport, clock)


@pytest.mark.parametrize("statuses", [(429, 200), (503, 200), ("timeout", 200),
                                       (429, 500, "timeout", 200)])
def test_transport_retry_recovers_with_fixed_provenance_and_continuing_usage(
    tmp_path: Path, statuses: tuple[int | Literal["timeout", "malformed"], ...],
) -> None:
    c = retry_component(tmp_path, FaultTransport(statuses))
    c.invoke()
    store, allocation = c.runner.store, c.allocation
    assert len(c.transport.requests) == len(statuses)
    assert c.clock.sleeps == [2**i for i in range(len(statuses) - 1)]
    assert store.budget(allocation).aggregate.total_tokens == 18
    assert store.budget(allocation).aggregate.tool_calls == len(statuses)
    assert c.roles.usage(c.snapshot).aggregate.tool_calls == len(statuses)
    assert len(store.records()) == 1
    assert store.budget(allocation).limits == c.snapshot.run.budget
    assert len({r.content for r in c.transport.requests}) == 1
    slot = store.read(allocation)
    assert slot.state is (SlotState.INDETERMINATE if "timeout" in statuses
                          else SlotState.ALLOCATED)
    assert slot.completion is None
    responses = list((c.snapshot.run.workspace / "role-records").glob("response-*.json"))
    response = json.loads(responses[0].read_bytes())
    assert (response["provider"], response["model"], response["version"]) == (
        "openai-compatible", "retry-fixture-model-v1", "openai-compat.v1")
    assert [r.extensions["timeout"]["read"] for r in c.transport.requests] == [
        20 - sum(2**j for j in range(i)) for i in range(len(statuses))]
    before = store.read(allocation), store.budget(allocation), store.usage(allocation)
    for entry in store.usage(allocation):
        store.record_usage(allocation, entry)
    assert (store.read(allocation), store.budget(allocation), store.usage(allocation)) == before


@pytest.mark.parametrize("status", [429, 503, 400, 403])
def test_transport_failure_completes_before_role_error_and_retains_prior_usage(
    tmp_path: Path, status: int,
) -> None:
    c = retry_component(tmp_path, FaultTransport((200, status)))
    c.invoke()
    with pytest.raises(RoleError, match="role-usage-indeterminate") as caught:
        c.invoke()
    attempts = 4 if status in (429, 503) else 1
    store = EntitlementStore(c.runner.store.config)
    slot = store.read(c.allocation)
    assert slot.state is SlotState.TERMINAL_FAIL
    assert slot.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
    assert slot.binding is None and slot.acknowledgement is None
    assert slot.completion is not None and slot.completion.expected_version == slot.version - 1
    assert store.budget(c.allocation).aggregate.total_tokens == 18
    assert store.budget(c.allocation).aggregate.tool_calls == attempts + 1
    assert len(c.transport.requests) == attempts + 1
    assert c.clock.sleeps == ([1, 2, 4] if attempts == 4 else [])
    error = caught.value.__cause__
    assert isinstance(error, LLMTransportError) and error.status_code == status
    artifact = json.loads(public_bytes(c.runner.config.artifact_root, slot.completion.artifacts[0]))
    assert artifact["slot"]["state"] == "allocated"
    assert artifact["slot"]["version"] == slot.completion.expected_version
    assert artifact["role_block_absent"] is True
    assert len(artifact["attempts"]) == attempts
    assert artifact["budget"]["aggregate"]["input_tokens"] == 11
    assert not list(c.snapshot.run.workspace.glob("**/release*.json"))
    result = c.runner.execute(c.allocation, resume=True)
    assert result.action == "skipped" and result.state is SlotState.TERMINAL_FAIL
    assert result.provenance.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR


@pytest.mark.parametrize("status,attempts", [("timeout", 4), ("malformed", 1)])
def test_transport_ambiguous_usage_is_never_completed(
    tmp_path: Path, status: Literal["timeout", "malformed"], attempts: int,
) -> None:
    c = retry_component(tmp_path, FaultTransport((status,)))
    with pytest.raises(RoleError, match="role-usage-indeterminate") as caught:
        c.invoke()
    assert len(c.transport.requests) == attempts
    slot = c.runner.store.read(c.allocation)
    assert slot.state is SlotState.ALLOCATED and slot.completion is None
    if status == "timeout":
        assert isinstance(caught.value.__cause__, LLMTimeoutError)


@pytest.mark.parametrize("resource", ["aggregate", "role", "time"])
def test_transport_retry_refuses_exhausted_allowance_without_another_attempt(
    tmp_path: Path, resource: str,
) -> None:
    budget = RunBudget(max_tokens=1000, max_tool_calls=2 if resource == "aggregate" else 40,
                      timeout_seconds=1.0 if resource == "time" else 20.0, seed=0)
    c = retry_component(tmp_path, FaultTransport((503,)), budget)
    if resource == "role":
        c.roles.settings = replace(c.roles.settings, envelopes=tuple(
            e.model_copy(update={"max_tool_calls": 2}) for e in DEFAULT_ENVELOPES))
    with pytest.raises(RoleError, match="role-usage-indeterminate"):
        c.invoke()
    assert len(c.transport.requests) == (1 if resource == "time" else 2)
    assert c.clock.sleeps == ([] if resource == "time" else [1])
    assert c.runner.store.budget(c.allocation).aggregate.tool_calls == len(c.transport.requests)


def test_transport_boundary_does_not_promote_an_indeterminate_slot(tmp_path: Path) -> None:
    c = retry_component(tmp_path, FaultTransport((503,)))
    slot = c.runner.store.read(c.allocation)
    c.runner.store.interrupt(c.allocation, Interruption(expected_version=slot.version,
                                                       reason="prior-ambiguous-attempt"))
    with pytest.raises(RuntimeError, match="indeterminate"):
        c.invoke()
    assert c.runner.store.read(c.allocation).state is SlotState.INDETERMINATE
    assert not c.transport.requests


def test_transport_boundary_does_not_complete_a_frozen_binding(tmp_path: Path) -> None:
    c = retry_component(tmp_path, FaultTransport((503,)))
    slot = c.runner.store.read(c.allocation)
    assert slot.plan is not None and slot.envelope is not None and slot.plan.scope_id is not None
    binding = BindingRequest(plan=slot.plan, envelope=slot.envelope, registry=CandidateRegistry(
        scope_id=slot.plan.scope_id, plan_sha256=slot.plan.plan_sha256).lock())
    c.runner.store.freeze(c.allocation, binding)
    with pytest.raises(RoleError, match="role-usage-indeterminate"):
        c.invoke()
    after = c.runner.store.read(c.allocation)
    assert after.binding == binding and after.completion is None
    assert after.state is SlotState.ALLOCATED
    assert len(c.transport.requests) == 4
    assert not list(c.snapshot.run.workspace.glob("transport-failure-*.json"))


def test_transport_retry_rechecks_time_after_backoff_before_charging(tmp_path: Path) -> None:
    c = retry_component(tmp_path, FaultTransport((503,)))
    c.clock.sleep_overrun = 20.0
    with pytest.raises(RoleError, match="role-usage-indeterminate") as caught:
        c.invoke()
    assert len(c.transport.requests) == 1
    assert c.clock.sleeps == [1]
    assert c.runner.store.budget(c.allocation).aggregate.tool_calls == 1
    assert isinstance(caught.value.__cause__, LLMTransportError)
    assert caught.value.__cause__.status_code == 503
    assert c.runner.store.read(c.allocation).state is SlotState.TERMINAL_FAIL


def test_prepared_arm_a_missing_discovery_covariate_completes_terminal_fail(tmp_path: Path) -> None:
    from genesis_med.data_audit.synthetic import TaskSnapshot, seal_cohort
    from genesis_med.schemas import CohortManifest, SampleRecord, canonical_json

    config = make_completion_pool(tmp_path)
    corpus = config.corpus_root
    dev_dir = corpus / "data/synthetic/dev/dev-02"
    old_manifest = CohortManifest.model_validate_json((dev_dir / "manifest.json").read_bytes())
    samples = tuple(SampleRecord.model_validate(s.model_dump() | {"age": None})
                    for s in old_manifest.samples)
    cohort = seal_cohort(
        __import__("genesis_med.data_audit.synthetic", fromlist=["read_cohort"]).read_cohort(
            dev_dir
        ).model_copy(update={"manifest": CohortManifest.model_validate(
            old_manifest.model_dump(exclude={"manifest_sha256"}) | {"samples": samples})})
    )
    (dev_dir / "manifest.json").write_bytes(canonical_json(cohort.manifest.model_dump(mode="json")))
    snap = TaskSnapshot.model_validate_json((dev_dir / "snapshot.json").read_bytes())
    updated_files = tuple(
        ArtifactRef(
            path=ref.path,
            sha256=hashlib.sha256((dev_dir / "manifest.json").read_bytes()).hexdigest(),
        ) if ref.path == "data/synthetic/dev/dev-02/manifest.json" else ref
        for ref in snap.files
    )
    snap_sha = hashlib.sha256(canonical_json({
        "version": "synthetic.v1",
        "task_id": "dev-02",
        "files": [ref.model_dump(mode="json") for ref in updated_files],
    })).hexdigest()
    (dev_dir / "snapshot.json").write_bytes(canonical_json({
        "task_id": "dev-02",
        "files": [ref.model_dump(mode="json") for ref in updated_files],
        "snapshot_sha": snap_sha,
    }))
    manifest = EntitlementManifest.model_validate_json(config.manifest_path.read_bytes())
    allocation = manifest.allocations[0].model_copy(update={"snapshot_sha": snap_sha})
    rebuilt_manifest = EntitlementManifest.model_validate(
        manifest.model_dump(exclude={"manifest_sha256"}) | {"allocations": (allocation,)}
    )
    config.manifest_path.write_text(rebuilt_manifest.model_dump_json(), encoding="utf-8")
    runner = BenchmarkRunner(config)
    executed = runner.execute(allocation)
    assert executed.action == "executed"
    assert executed.state is SlotState.TERMINAL_FAIL
    assert executed.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
    assert runner.store.read(allocation).binding is None
    assert (executed.workspace / "arm-error.json").is_file()
    resumed = runner.execute(allocation, resume=True)
    assert resumed.action == "skipped"
    assert resumed.state is SlotState.TERMINAL_FAIL
    assert resumed.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR


def test_prepared_transport_failure_writes_valid_terminal_provenance_and_resumes(
    tmp_path: Path,
) -> None:
    config = make_pool(tmp_path, ("dev-01",))
    manifest = load_manifest(config.manifest_path, config.corpus_root)
    service = ServiceConfig(
        database_path=tmp_path / "holdout.sqlite",
        corpus_root=config.corpus_root,
        namespace=manifest.namespace,
        allocations=manifest.allocations,
    )
    transport = FaultTransport((503,))
    clock = FaultClock()
    adapter = OpenAICompatibleAdapter.from_env({
        "GENESIS_MED_LLM_BASE_URL": "https://api.example.test/v1",
        "GENESIS_MED_LLM_MODEL": "retry-fixture-model-v1",
        "GENESIS_MED_LLM_API_KEY": "inert-fixture",
    }, transport=httpx.MockTransport(transport))
    runtime = BenchmarkProviderRuntime(
        provider=adapter,
        identity=ProviderIdentity(
            provider="openai-compatible",
            model="retry-fixture-model-v1",
            version="openai-compat.v1",
            mode=ProviderMode.LIVE,
        ),
        clock=clock,
    )
    with serving(service) as client:
        cfg = config.model_copy(update={"service_url": client.base_url})
        runner = BenchmarkRunner(cfg, provider_runtime=runtime)
        allocation = next(a for a in runner.manifest.allocations if a.arm == "C")
        executed = runner.execute(allocation)
        assert executed.action == "executed"
        assert executed.state is SlotState.TERMINAL_FAIL
        assert executed.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
        failures = list(executed.workspace.glob("transport-failure-*.json"))
        assert len(failures) == 1
        assert [a["status_code"] for a in json.loads(failures[0].read_text())["attempts"]] == [
            503, 503, 503, 503,
        ]
        resumed = runner.execute(allocation, resume=True)
        assert resumed.action == "skipped"
        assert resumed.state is SlotState.TERMINAL_FAIL
        assert resumed.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
