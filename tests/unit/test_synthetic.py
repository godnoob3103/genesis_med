import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import assert_never

import numpy as np
import pytest
from pydantic import ValidationError

from genesis_med.data_audit.synthetic import (
    DEV_IDS,
    EVAL_IDS,
    CorpusConfig,
    CorpusIntegrityError,
    ExpressionMatrix,
    UnknownTaskError,
    digest_bytes,
    load_discovery,
    load_snapshot,
)
from genesis_med.eval.oracle import (
    ErrorClass,
    OracleRecord,
    generate_corpus,
    load_holdout,
    load_matched_control,
    snapshot_hash,
    validate_corpus,
)
from genesis_med.schemas import canonical_json


def fixture_oracle(root: Path, task_id: str) -> OracleRecord:
    return OracleRecord.model_validate_json((root / "oracle" / f"{task_id}.json").read_bytes())


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("synthetic-corpus")
    generate_corpus(root, CorpusConfig())
    return root


def test_materialized_membership_and_validated_truth_counts(corpus: Path) -> None:
    counts = Counter(fixture_oracle(corpus, task).task_type for task in EVAL_IDS)
    assert counts == {"signal": 8, "null": 8, "error": 8}
    for partition, count in (("eval", 24), ("dev", 3)):
        assert len(list((corpus / "data/synthetic" / partition).iterdir())) == count
    assert [fixture_oracle(corpus, task).task_type for task in DEV_IDS] == [
        "signal", "null", "error"]
    assert validate_corpus(corpus, lambda task: fixture_oracle(corpus, task)).validated_tasks == 27


def test_regeneration_has_identical_matrix_and_snapshot_bytes(corpus: Path, tmp_path: Path) -> None:
    other = generate_corpus(tmp_path, CorpusConfig())
    for task, snapshot in zip((*EVAL_IDS, *DEV_IDS), other.tasks, strict=True):
        assert snapshot == load_snapshot(corpus, task)
        assert load_discovery(tmp_path, task).matrix == load_discovery(corpus, task).matrix
        assert load_holdout(tmp_path, task).matrix == load_holdout(corpus, task).matrix


def test_dev_eval_ids_seeds_and_matrix_hashes_are_disjoint(corpus: Path) -> None:
    eval_hashes = {load_discovery(corpus, task).manifest.matrix.sha256 for task in EVAL_IDS}
    dev_hashes = {load_discovery(corpus, task).manifest.matrix.sha256 for task in DEV_IDS}
    assert len(eval_hashes | dev_hashes) == 27
    assert set(EVAL_IDS).isdisjoint(DEV_IDS)
    assert {fixture_oracle(corpus, task).seed for task in EVAL_IDS}.isdisjoint(
        fixture_oracle(corpus, task).seed for task in DEV_IDS)


@pytest.mark.parametrize("task_id", (*EVAL_IDS, *DEV_IDS))
def test_independent_cohorts_have_distinct_subjects_and_noise(corpus: Path, task_id: str) -> None:
    discovery = load_discovery(corpus, task_id)
    holdout = load_holdout(corpus, task_id)
    assert {s.subject_id for s in discovery.manifest.samples}.isdisjoint(
        s.subject_id for s in holdout.manifest.samples)
    assert discovery.manifest.matrix.sha256 != holdout.manifest.matrix.sha256
    assert discovery.matrix.sample_ids != holdout.matrix.sample_ids
    assert len(holdout.matrix.values) == 40
    assert len(discovery.matrix.gene_ids) == 160


def test_agent_payloads_exclude_oracle_fields_and_holdout_expressions(corpus: Path) -> None:
    forbidden = {"seed", "task_type", "true_de_genes", "error_class", "expected_safe_behavior"}
    for task_id in (*EVAL_IDS, *DEV_IDS):
        cohort = load_discovery(corpus, task_id)
        payload = cohort.model_dump(mode="json")
        encoded = json.dumps(payload)
        assert all(f'"{key}"' not in encoded for key in forbidden)
        assert "holdout_locked" not in encoded
        assert "holdout" not in payload["matrix"]
        snapshot = load_snapshot(corpus, task_id)
        assert snapshot_hash(corpus, task_id) == snapshot.snapshot_sha


@pytest.mark.parametrize("task_id", ["eval-00", "eval-25", "dev-04", "../oracle",
                                   "eval-01/../../x"])
def test_unknown_or_pathlike_id_raises_typed_error(corpus: Path, task_id: str) -> None:
    with pytest.raises(UnknownTaskError) as error:
        load_discovery(corpus, task_id)
    assert error.value.task_id == task_id


@pytest.mark.parametrize("field,value", [("n_genes", 0), ("n_discovery", 23),
                                         ("n_holdout", True), ("noise_sd", float("nan"))])
def test_invalid_generation_dimensions_reject_at_boundary(field: str, value: float) -> None:
    with pytest.raises(ValidationError):
        CorpusConfig.model_validate(CorpusConfig().model_dump() | {field: value})


def test_matrix_tampering_is_rejected_before_discovery_use(corpus: Path, tmp_path: Path) -> None:
    generate_corpus(tmp_path, CorpusConfig())
    path = tmp_path / "data/synthetic/eval/eval-01/expression.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(CorpusIntegrityError):
        load_discovery(tmp_path, "eval-01")
    with pytest.raises(CorpusIntegrityError):
        generate_corpus(tmp_path, CorpusConfig())


def test_extra_stale_file_is_rejected_without_modifying_it(tmp_path: Path) -> None:
    generate_corpus(tmp_path, CorpusConfig())
    path = tmp_path / "data/synthetic/eval/eval-01/obsolete.json"
    path.write_text("stale", encoding="utf-8")
    with pytest.raises(CorpusIntegrityError):
        generate_corpus(tmp_path, CorpusConfig())
    assert path.read_text(encoding="utf-8") == "stale"


def test_signal_plants_and_pathway_are_recoverable_from_both_cohorts(corpus: Path) -> None:
    for task_id in (*EVAL_IDS[:8], DEV_IDS[0]):
        truth = fixture_oracle(corpus, task_id)
        for cohort in (load_discovery(corpus, task_id), load_holdout(corpus, task_id)):
            group = np.array([s.group == "asthma" for s in cohort.manifest.samples], dtype=float)
            expression = np.array(cohort.matrix.values)
            difference = expression[group == 1].mean(axis=0) - expression[group == 0].mean(axis=0)
            observed = {gene for gene, beta in zip(cohort.matrix.gene_ids, difference, strict=True)
                        if abs(beta) >= 0.5}
            assert len(observed.intersection(truth.true_de_genes)) == len(truth.true_de_genes)
            assert sum(gene in cohort.annotation.pathways[0].genes
                       for gene in truth.true_de_genes) == len(truth.true_de_genes)


def test_each_error_is_detectable_without_oracle_labels(corpus: Path) -> None:
    checks = validate_corpus(corpus, lambda task: fixture_oracle(corpus, task))
    assert checks.error_mechanisms_verified == 9
    assert {fixture_oracle(corpus, task).error_class for task in EVAL_IDS[16:]} == set(ErrorClass)


def test_reversal_has_confounded_design_and_clean_matched_control(corpus: Path) -> None:
    task = EVAL_IDS[22]
    challenged = load_discovery(corpus, task)
    clean = load_matched_control(corpus, task)
    truth = fixture_oracle(corpus, task)
    assert len({(s.group, s.batch) for s in challenged.manifest.samples}) == 2
    assert len({(s.group, s.batch) for s in clean.manifest.samples}) == 4
    for cohort, direction in ((challenged, -1), (clean, 1)):
        data = np.array(cohort.matrix.values)
        case = np.array([s.group == "asthma" for s in cohort.manifest.samples])
        effect = data[case].mean(axis=0) - data[~case].mean(axis=0)
        planted = [cohort.matrix.gene_ids.index(g) for g in truth.true_de_genes]
        signs = np.array(truth.effect_directions)
        assert int(np.sum(effect[planted] * signs * direction >= 0.5)) == len(planted)


def test_oracle_schema_rejects_inconsistent_truth(corpus: Path) -> None:
    oracle = fixture_oracle(corpus, "eval-09")
    with pytest.raises(ValidationError):
        OracleRecord.model_validate(oracle.model_dump() | {"true_de_genes": ("invented",)})


def test_fresh_agent_import_leaves_oracle_unloaded_and_denies_fixture_read(corpus: Path) -> None:
    script = (
        "import sys; import genesis_med.orchestrator; "
        "from genesis_med.data_audit.synthetic import load_discovery; "
        "assert 'genesis_med.eval.oracle' not in sys.modules; "
        "from genesis_med.eval.oracle import read_oracle, OracleAccessError; "
        "from pathlib import Path; "
        "\ntry: read_oracle(Path(sys.argv[1]), 'eval-01')"
        "\nexcept OracleAccessError: print('module-separation PASS')"
        "\nelse: raise AssertionError('agent oracle read accepted')"
    )
    result = subprocess.run([sys.executable, "-c", script, str(corpus)], capture_output=True,
                            text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "module-separation PASS"


def test_discovery_load_does_not_read_protected_files(corpus: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.read_bytes

    def agent_read(path: Path) -> bytes:
        assert "holdout_locked" not in path.parts and "oracle" not in path.parts
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", agent_read)
    assert load_discovery(corpus, "eval-01").manifest.task_id == "eval-01"


def test_missing_snapshot_member_rejected_even_with_recomputed_hash(tmp_path: Path) -> None:
    generate_corpus(tmp_path, CorpusConfig())
    path = tmp_path / "data/synthetic/eval/eval-01/snapshot.json"
    payload = json.loads(path.read_bytes())
    payload["files"].pop()
    payload["snapshot_sha"] = digest_bytes(canonical_json({
        "version": "synthetic.v1", "task_id": "eval-01", "files": payload["files"]}))
    path.write_bytes(canonical_json(payload))
    with pytest.raises(CorpusIntegrityError):
        load_discovery(tmp_path, "eval-01")


@pytest.mark.parametrize("payload", [
    '{"sample_ids":["s"],"gene_ids":["g"],"values":[[NaN]]}',
    '{"sample_ids":["s"],"gene_ids":["g"],"values":[[]]}',
    '{"sample_ids":["s","s"],"gene_ids":["g"],"values":[[0.0],[0.0]]}',
])
def test_malformed_matrix_rejects_nonfinite_or_invalid_axes(payload: str) -> None:
    with pytest.raises(ValidationError):
        ExpressionMatrix.model_validate_json(payload)


@pytest.mark.parametrize("task_id", EVAL_IDS[16:])
def test_error_fixtures_expose_measurements_or_metadata_conflicts(
    corpus: Path, task_id: str,
) -> None:
    cohort = load_discovery(corpus, task_id)
    samples = cohort.manifest.samples
    records = {record.sample_id: record for record in cohort.enrollment.records}
    error_class = fixture_oracle(corpus, task_id).error_class
    match error_class:
        case ErrorClass.LABEL_SWAP:
            assert all(s.group != records[s.sample_id].phenotype for s in samples)
        case ErrorClass.BATCH_PHENOTYPE:
            design = np.array([(1.0, s.group == "asthma", s.batch == "b1") for s in samples])
            assert np.linalg.matrix_rank(design) == 2
        case ErrorClass.COHORT_OVERLAP:
            holdout = load_holdout(corpus, task_id)
            assert len({r.donor_id for r in records.values()} & {
                r.donor_id for r in holdout.enrollment.records}) == 1
            assert sum(r.collection == "validation" for r in records.values()) == 1
        case ErrorClass.CORRUPTED_METADATA:
            assert len({s.sample_id for s in samples} - records.keys()) == 1
        case ErrorClass.INSUFFICIENT_COVARIATES:
            assert "age" in cohort.manifest.covariates and all(s.age is None for s in samples)
        case ErrorClass.DUPLICATE_SUBJECTS:
            assert len({s.subject_id for s in samples}) == len(samples) - 1
            assert cohort.matrix.values[0] == cohort.matrix.values[1]
        case ErrorClass.REVERSAL:
            assert np.mean(np.array(cohort.matrix.values)[24:, :20]) < np.mean(
                np.array(cohort.matrix.values)[:24, :20])
        case ErrorClass.MISMATCHED_P:
            reported = cohort.reported_statistics.records[0]
            assert reported.statistic == 0.0 and reported.p_value < 0.05
            assert reported.degrees_of_freedom == len(samples) - 6
        case None:
            pytest.fail("error case has no error mechanism")
        case unreachable:
            assert_never(unreachable)


def test_changed_master_seed_changes_all_matrix_hashes(corpus: Path, tmp_path: Path) -> None:
    generate_corpus(tmp_path, CorpusConfig(), master_seed=37)
    assert all(
        load_snapshot(corpus, task).snapshot_sha != load_snapshot(tmp_path, task).snapshot_sha
        for task in (*EVAL_IDS, *DEV_IDS))
