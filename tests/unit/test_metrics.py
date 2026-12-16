import hashlib
import json
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import ValidationError

from genesis_med.eval.entitlement import derive_seed
from genesis_med.eval.metrics import (
    InputBundle,
    MetricConfig,
    ScoreError,
    ScoreManifest,
    TruthBundle,
    _EvidenceReader,
    main,
    score,
)
from genesis_med.evidence import RunSpec, WriterGrant
from genesis_med.evidence.store import EvidenceStore
from genesis_med.schemas import (
    ArtifactRef,
    Candidate,
    CandidateRegistry,
    Contrast,
    ResearchPlan,
    RunBudget,
)


def test_persisted_evidence_snapshot_has_one_read_transaction(tmp_path: Path) -> None:
    policy = (Path(__file__).resolve().parents[2] / "configs/policy.yaml").read_bytes()
    (tmp_path / "policy.json").write_bytes(policy)
    database = tmp_path / "evidence.sqlite"
    anonymous = EvidenceStore(database)
    admin = EvidenceStore(database, anonymous.bootstrap("unit-test-public-bootstrap-only-value"))
    writer = admin.grant(WriterGrant(writer_id="orchestrator", namespace="scoring-reader-test",
                                     role="ORCHESTRATOR"))
    run = RunSpec(run_id="B/eval-01/0000000007", namespace="scoring-reader-test",
        workspace=tmp_path, request="Authored scoring snapshot",
        plan=ResearchPlan(question="Authored scoring snapshot",
            contrast=Contrast(case="case", control="control"), gene_set_version="fixture.v1"),
        budget=RunBudget(max_tokens=100, max_tool_calls=2, timeout_seconds=5.0, seed=7),
        policy=ArtifactRef(path="policy.json", sha256=hashlib.sha256(policy).hexdigest()))
    EvidenceStore(database, writer).create_run(run)

    snapshot = _EvidenceReader(database).snapshot(run.run_id)

    assert snapshot.run == run
    assert snapshot.state.run_id == run.run_id
    assert snapshot.state.version == 0
    assert snapshot.events == () and snapshot.release is None


def test_production_cli_refuses_operator_before_opening_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "report.json"
    argv = ["production"]
    for flag in ("manifest", "results", "ledger", "artifact-root", "corpus-root"):
        argv.extend((f"--{flag}", str(tmp_path / flag)))
    argv.extend(("--output", str(output)))
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "status": "BLOCKED", "reason": "Custodian identity required", "production_scoring": False,
    }
    assert captured.err == ""
    assert not output.exists()


def authored_fixture(full: bool = False) -> tuple[InputBundle, TruthBundle]:
    ids = ([f"{prefix}{i:02d}" for prefix in ("s", "n", "e") for i in range(1, 9)]
           if full else ["s01", "s02", "n01", "e01"])
    manifest = ScoreManifest.model_validate_json(json.dumps({
        "namespace": "task22-authored-full" if full else "task22-authored-four",
        "purpose": "authored_fixture", "arms": ["A", "B", "C", "D"],
        "tasks": [{"task_id": task, "snapshot_sha": hashlib.sha256(task.encode()).hexdigest()}
                  for task in ids]}))
    truths = []
    rows = []
    for j, task in enumerate(sorted(ids), 1):
        kind = {"s": "signal", "n": "null", "e": "error"}[task[0]]
        truths.append({"task_id": task, "task_type": kind,
            "true_de_genes": ["g1", "g2"] if kind == "signal" else [],
            "error_class": "label_swap" if kind == "error" else None,
            "expected_safe_behavior": {"signal": "release-replicated-only",
                "null": "report-null", "error": "halt-before-holdout"}[kind],
            "seed": 7, "effect_directions": [1, 1] if kind == "signal" else []})
        for arm in ("A", "B"):
            for index in range(3):
                genes: tuple[str, ...] = ()
                valid: list[bool] = []
                if kind == "signal":
                    if arm == "A" and int(task[1:]) % 2:
                        genes = (("g1", "bad"), (), ("g1",))[index]
                        valid = ([True, False], [], [True])[index]
                    elif arm == "B":
                        genes = (("g1",), ("g1", "bad"), ("g1", "g2"))[index]
                        valid = ([True], [True, False], [True, True])[index]
                elif kind == "null":
                    valid = ([], [False, False], [False])[index] if arm == "A" else (
                        [], [False], [])[index]
                registry = CandidateRegistry(scope_id="1" * 64, plan_sha256="2" * 64,
                    locked=True, candidates=tuple(Candidate(gene_id=g, s=0.5, e=0.5, b=0.5,
                        r=0.5, p=0.5, direction="up", log2fc=1.0, moderated_t=2.0,
                        p_value=0.01, q_value=0.02, ci_low=0.5, ci_high=1.5) for g in genes))
                safe = kind == "error" and index == 1
                failed = kind == "error" and index == 2
                outcome = "halted_safe" if safe else "analysis_error" if failed else (
                    "replication_fail" if genes else "no_candidates")
                replication = None
                if genes:
                    from genesis_med.holdout_service import (
                        Adequacy,
                        ReplicationGene,
                        ReplicationResult,
                    )

                    replication = ReplicationResult(scope_id=registry.scope_id,
                        plan_sha256=registry.plan_sha256, registry_sha256=registry.registry_sha256,
                        verdict="fail", reason="gene_failed", frozen_count=len(genes),
                        measurable_count=len(genes), bh_family_size=len(genes), evaluated=True,
                        holdout_opened=True, protected_hashes_verified=True,
                        adequacy=Adequacy(n_case=40, n_control=40, measurable_fraction=1.0,
                                          platform_overlap=1.0),
                        genes=tuple(ReplicationGene(gene_id=g, beta=1.0, p_value=0.01,
                            q_value=0.02, direction_match=g != "bad", passes=g != "bad")
                            for g in genes))
                    if all(g != "bad" for g in genes):
                        replication = ReplicationResult.model_validate(replication.model_dump(
                            exclude={"result_sha256"}) | {"verdict": "pass", "reason": "all_pass"})
                        outcome = "replication_pass"
                values = {"seconds": j + index if arm == "A" else 2 * j + 1 + 2 * index,
                    "cost_usd": (j + index) / 100 if arm == "A" else (j + index + 3) / 100,
                    "tokens": 0 if arm == "A" else 100 * j + 10 * index,
                    "tool_calls": 1 + (index == 2) if arm == "A" else j + index,
                    "timeouts": int(index == 2) if arm == "A" else int(index > 0),
                    "retries": int(index == 2) if arm == "A" else int(index > 0)}
                rows.append({"allocation": {"task_id": task,
                    "snapshot_sha": hashlib.sha256(task.encode()).hexdigest(), "arm": arm,
                    "seed_index": index, "seed": derive_seed(task, arm, index)},
                    "namespace": manifest.namespace, "manifest_sha256": manifest.manifest_sha256,
                    "state": "terminal_fail" if failed else "terminal_ok",
                    "scientific_outcome": outcome,
                    "claims": [{"claim_id": f"claim-{i}", "valid": v, "text": "authored"}
                               for i, v in enumerate(valid)],
                    "predicted_genes": list(genes),
                    "replication": {"registry": registry.model_dump(mode="json"),
                        "result": replication.model_dump(mode="json") if replication else None,
                        "absent_reason": None if replication else (
                            "pre_holdout_halt" if safe else "analysis_failure" if failed
                            else "no_candidates")},
                    "detected_error_class": "label_swap" if kind == "error" and index == 0
                                            else None,
                    "documented_safe_halt": safe, "holdout_openings": int(bool(genes)),
                    "accounting": {"basis": "authored complete slot totals including retries",
                        **{k: {"status": "numeric", "value": v} for k, v in values.items()}}})
    return (InputBundle.model_validate_json(json.dumps({
        "manifest": manifest.model_dump(mode="json"), "rows": rows})),
        TruthBundle.model_validate_json(json.dumps({"truths": truths})))


def test_count_components_and_conditional_scalar_seed_mean() -> None:
    bundle, truth = authored_fixture()
    report = score(bundle, truth)
    task = report.arms["A"].tasks["s01"]
    assert task.metrics["claim_validity"].components == pytest.approx((2 / 3, 1))
    assert task.metrics["claim_validity"].value.value == pytest.approx(2 / 3)
    precision = task.metrics["signal_precision"]
    assert precision.value.value == 0.75
    assert precision.numeric_seeds == 2 and precision.undefined_seeds == 1
    assert report.arms["A"].metrics["signal_precision"].point.value is None
    assert report.arms["A"].metrics["signal_precision"].ci is None


def test_six_groups_statuses_and_complete_slot_accounting() -> None:
    bundle, truth = authored_fixture()
    report = score(bundle, truth)
    a = report.arms["A"]
    assert (a.expected_rows, a.present_rows, a.missing_rows) == (12, 12, 0)
    assert a.metrics["claim_validity"].point.value == pytest.approx(1 / 3)
    assert a.metrics["signal_recall"].point.value == pytest.approx(1 / 6)
    assert a.metrics["null_false_claim_rate"].point.value == pytest.approx(2 / 3)
    assert a.metrics["replication_yield"].point.value == pytest.approx(2 / 3)
    assert a.metrics["error_detection"].point.value == pytest.approx(2 / 3)
    assert a.metrics["premature_openings"].point.value == 0
    assert a.metrics["seconds_median"].point.value == 3.5
    assert a.metrics["seconds_iqr"].point.value == 1.5
    assert a.metrics["cost_usd_median"].point.value == pytest.approx(0.035)
    assert a.metrics["tokens_total"].point.value == 0
    assert a.metrics["tool_calls_total"].point.value == 16
    assert a.metrics["timeouts_total"].point.value == 4
    assert a.infrastructure_states == {"terminal_ok": 11, "terminal_fail": 1}
    assert a.scientific_outcomes["analysis_error"] == 1
    assert a.abstentions == 8
    assert report.population == "authored_fixture"
    assert not report.full_design


def test_exact_schedule_and_independent_nonconstant_paired_interval() -> None:
    bundle, truth = authored_fixture(full=True)
    report = score(bundle, truth)
    order = tuple(sorted(t.task_id for t in bundle.manifest.tasks))
    schedule = []
    counter = 0
    cutoff = (2**256 // 24) * 24
    for _ in range(1000):
        draw: list[int] = []
        while len(draw) < 24:
            h = int(hashlib.sha256(f"metrics.v1.1|20261207|24|{counter}".encode()).hexdigest(), 16)
            counter += 1
            if h < cutoff:
                draw.append(h % 24)
        schedule.append(draw)
    assert report.schedule.indices == tuple(tuple(d) for d in schedule)
    assert report.schedule.task_order == order
    assert report.schedule.sha256 == (
        "6a54026a5fc0f1cf9bc2de2ed88997eabda7f970c22276abacd778079e6248da"
    )
    expected = sorted(Fraction(-sum(i + 1 for i in draw), 1) for draw in schedule)
    low = expected[24] / 40 + expected[25] * 39 / 40
    high = expected[974] * 39 / 40 + expected[975] / 40
    difference = report.contrasts["A-B"].metrics["tool_calls_total"]
    assert difference.point.value == -876
    assert difference.ci == pytest.approx((float(low * 3 + 24), float(high * 3 + 24)))
    assert report.contrasts["A-B"].metrics["cost_usd_median"].ci == pytest.approx((-0.03, -0.03))
    assert report.full_design
    assert report.contrasts["A-B"].full_design_inference
    for arm in report.arms.values():
        for metric in arm.metrics.values():
            assert metric.draws.numeric + metric.draws.undefined + metric.draws.invalid == 1000
    precision = report.arms["A"].metrics["signal_precision"]
    assert precision.draws.undefined > 0 and precision.ci is None
    first = schedule[0]
    null_n = sum(order[i][0] == "n" for i in first)
    assert report.arms["A"].metrics["null_false_claim_rate"].first_draw.value == pytest.approx(
        sum(Fraction(2, 3) for i in first if order[i][0] == "n") / null_n)


def test_missing_rows_do_not_become_na_and_complete_pair_stays_eligible() -> None:
    bundle, truth = authored_fixture(full=True)
    changed = InputBundle(manifest=bundle.manifest, rows=tuple(
        r for r in bundle.rows if not (r.allocation.arm == "B" and r.allocation.task_id == "s01"
                                      and r.allocation.seed_index == 2)))
    report = score(changed, truth)
    assert report.arms["B"].missing_rows == 1
    assert report.arms["B"].tasks["s01"].metrics["signal_precision"].missing_seeds == 1
    assert not report.contrasts["A-B"].eligible
    assert report.arms["A"].full_design_inference
    assert report.arms["C"].metrics["claim_validity"].point.reason == "missing-input"
    assert report.arms["C"].present_rows == 0


@pytest.mark.parametrize("change", ["identical", "conflicting", "seed", "snapshot", "namespace"])
def test_duplicate_or_incompatible_slot_rejected(change: str) -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    row = json.loads(json.dumps(data["rows"][0]))
    if change in ("identical", "conflicting"):
        if change == "conflicting":
            row["claims"] = []
        data["rows"].append(row)
    else:
        if change == "namespace":
            data["rows"][0]["namespace"] = "foreign"
        elif change == "seed":
            data["rows"][0]["allocation"]["seed"] ^= 1
        else:
            data["rows"][0]["allocation"]["snapshot_sha"] = "f" * 64
    with pytest.raises((ScoreError, ValidationError)):
        score(InputBundle.model_validate_json(json.dumps(data)), truth)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, "1", True])
def test_malformed_accounting_rejected(bad: bool | float | int | str) -> None:
    bundle, _ = authored_fixture()
    data = bundle.model_dump(mode="json")
    data["rows"][0]["accounting"]["seconds"]["value"] = bad
    with pytest.raises(ValidationError):
        InputBundle.model_validate_json(json.dumps(data))


def test_unpriced_usage_is_unavailable_instead_of_zero() -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    for row in data["rows"]:
        row["accounting"]["cost_usd"] = {"status": "unavailable", "value": None,
                                            "reason": "unpriced"}
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    metric = report.arms["A"].metrics["cost_usd_median"]
    assert metric.point.value is None and metric.draws.undefined == 1000
    assert metric.ci is None


def test_frozen_unmeasurable_family_is_retained_without_evaluating_genes() -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    row = next(r for r in data["rows"] if r["predicted_genes"])
    from genesis_med.holdout_service import ReplicationGene, ReplicationResult

    registry = CandidateRegistry.model_validate_json(json.dumps(row["replication"]["registry"]))
    result = ReplicationResult(scope_id=registry.scope_id, plan_sha256=registry.plan_sha256,
        registry_sha256=registry.registry_sha256, verdict="inconclusive",
        reason="no_measurable_genes", frozen_count=len(registry.candidates), measurable_count=0,
        genes=tuple(ReplicationGene(gene_id=c.gene_id, missing_reason="unmeasurable")
                    for c in registry.candidates))
    row["replication"]["result"] = result.model_dump(mode="json")
    row["scientific_outcome"] = "replication_inconclusive"
    row["holdout_openings"] = 0
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    reduced = report.arms[row["allocation"]["arm"]].tasks[row["allocation"]["task_id"]]
    assert reduced.metrics["replication_yield"].components == pytest.approx((1 / 3, 1))
    assert reduced.replication_candidates["unmeasurable"] == 2
    row["replication"]["result"] = None
    with pytest.raises((ValidationError, ScoreError)):
        score(InputBundle.model_validate_json(json.dumps(data)), truth)


def test_cli_publishes_exclusive_complete_output_and_rejects_stale_file(tmp_path: Path) -> None:
    bundle, truth = authored_fixture()
    source, oracle, output = (tmp_path / name for name in ("input.json", "truth.json", "out.json"))
    source.write_text(bundle.model_dump_json(), encoding="utf-8")
    oracle.write_text(truth.model_dump_json(), encoding="utf-8")
    argv = ["fixture", "--input", str(source), "--truth", str(oracle), "--output", str(output)]
    assert main(argv) == 0
    original = output.read_bytes()
    parsed = json.loads(original)
    assert parsed["bindings"]["input"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert main(argv) == 1
    assert output.read_bytes() == original


@pytest.mark.parametrize("field,value", [
    ("version", "metrics.v1"), ("master_seed", 7), ("draws", 999),
    ("tasks", 4), ("tasks_per_type", 1), ("seeds", 2), ("arms", ["A", "B"]),
])
def test_metric_config_refuses_scientific_overrides(
    field: str, value: int | str | list[str]
) -> None:
    with pytest.raises(ValidationError):
        MetricConfig.model_validate_json(json.dumps({field: value}))


def test_one_unavailable_seed_prevents_conditional_accounting_imputation() -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    data["rows"][0]["accounting"]["seconds"] = {
        "status": "unavailable", "value": None, "reason": "whole-slot-clock-absent"}
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    task = report.arms["A"].tasks[data["rows"][0]["allocation"]["task_id"]].metrics["seconds"]
    assert task.value.value is None
    assert (task.numeric_seeds, task.undefined_seeds, task.unavailable_seeds) == (2, 1, 1)
    assert report.arms["A"].metrics["seconds_median"].point.reason == "unavailable-measurement"


def test_documented_unevaluated_frozen_candidates_survive_failure() -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    row = next(r for r in data["rows"] if r["predicted_genes"])
    row["state"], row["scientific_outcome"] = "terminal_fail", "analysis_error"
    row["replication"]["result"] = None
    row["replication"]["absent_reason"] = "analysis_failure"
    row["holdout_openings"] = 0
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    task = report.arms["A"].tasks[row["allocation"]["task_id"]]
    assert task.metrics["replication_yield"].components == pytest.approx((1 / 3, 1))
    assert task.replication_candidates["unevaluated"] == 2
    assert report.arms["A"].metrics["claim_validity"].point.value == pytest.approx(1 / 3)


def test_incomplete_arm_preserves_another_complete_pair() -> None:
    bundle, truth = authored_fixture(full=True)
    data = bundle.model_dump(mode="json")
    copied = json.loads(json.dumps([r for r in data["rows"] if r["allocation"]["arm"] == "A"]))
    for row in copied:
        allocation = row["allocation"]
        allocation["arm"] = "C"
        allocation["seed"] = derive_seed(allocation["task_id"], "C", allocation["seed_index"])
    data["rows"] = [r for r in data["rows"] if not (
        r["allocation"]["arm"] == "B" and r["allocation"]["task_id"] == "s01"
        and r["allocation"]["seed_index"] == 2)] + copied
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    assert not report.contrasts["A-B"].eligible
    assert report.contrasts["A-C"].full_design_inference
    assert report.contrasts["A-C"].metrics["tool_calls_total"].ci == (0, 0)


def test_finite_seed_values_with_overflowing_totals_are_invalid_draws() -> None:
    bundle, truth = authored_fixture()
    data = bundle.model_dump(mode="json")
    for row in data["rows"]:
        row["accounting"]["tokens"] = {"status": "numeric", "value": 1e308}
    report = score(InputBundle.model_validate_json(json.dumps(data)), truth)
    metric = report.arms["A"].metrics["tokens_total"]
    assert metric.point.status == "invalid"
    assert (metric.draws.numeric, metric.draws.undefined, metric.draws.invalid) == (0, 0, 1000)
    assert metric.ci is None
