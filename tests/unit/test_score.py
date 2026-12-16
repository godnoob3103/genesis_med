import hashlib
import json
import math
from pathlib import Path

import pytest
from pydantic import ValidationError

from genesis_med.schemas import CandidateRegistry, Contrast, RegistryLockedError, ResearchPlan
from genesis_med.stat_engine import DEConfig, DEResult, Smyth2004Runner, StatisticalInputError
from genesis_med.stat_engine.bootstrap import BootstrapConfig, BootstrapResult, cluster_bootstrap
from genesis_med.stat_engine.registry import (
    build_registry,
    read_registry,
    update_candidate,
    write_registry,
)
from genesis_med.stat_engine.score import (
    Completeness,
    Risks,
    ScoreEvidence,
    ScoreRules,
    completeness_score,
    load_score_rules,
    risk_penalty,
    score_candidates,
)


@pytest.fixture
def rules() -> ScoreRules:
    return load_score_rules(Path(__file__).resolve().parents[2] / "configs/score.yaml")


def complete() -> Completeness:
    return Completeness(discovery_statistics_complete=True, annotation_provenance=True,
                        cohort_manifest_audit_hash=True, retrieved_literature_evidence=True,
                        no_unresolved_duplicate_batch_flag=True)


def inputs(betas: tuple[float, ...] = (0.75, 1.), names: tuple[str, ...] = ()
           ) -> tuple[ResearchPlan, DEResult, BootstrapResult]:
    plan = ResearchPlan(question="Score fixture", contrast=Contrast(case="case", control="ctrl"),
                        gene_set_version="test.v1", scope_id="a" * 64)
    de = DEConfig(plan=plan, gene_ids=names or tuple(f"G{i:02}" for i in range(len(betas))),
                  disease=(0.,) * 4 + (1.,) * 4,
                  expression=tuple(tuple(beta * (i >= 4) + noise
                                         for i, noise in enumerate((-.03, -.01, .01, .03) * 2))
                                   for beta in betas))
    bootstrap = cluster_bootstrap(BootstrapConfig(de=de, task_id="score-fixture",
                                                 subject_ids=tuple(f"s{i}" for i in range(8))))
    return plan, Smyth2004Runner().run_de(de), bootstrap


def evidence(stats: DEResult) -> tuple[ScoreEvidence, ...]:
    return tuple(ScoreEvidence(gene_id=row.gene_id, completeness=complete()) for row in stats.genes)


def test_actual_ols_bootstrap_and_declared_evidence_compute_score(rules: ScoreRules) -> None:
    _, stats, bootstrap = inputs()
    flags = Completeness.model_validate(complete().model_dump() | {
        "annotation_provenance": False, "retrieved_literature_evidence": False})
    records = (ScoreEvidence(gene_id="G00", completeness=flags,
                             risks=Risks(ambiguous_probe_mapping=True)), evidence(stats)[1])

    selected = score_candidates(stats, bootstrap, records, rules)

    assert [row.gene_id for row in selected.candidates] == ["G01", "G00"]
    row = selected.candidates[1]
    assert (row.e, row.b, row.r, row.p, row.s) == pytest.approx((.75, 1., .6, .2, .595))


@pytest.mark.parametrize("field", ["discovery_statistics_complete", "annotation_provenance",
    "cohort_manifest_audit_hash", "retrieved_literature_evidence",
    "no_unresolved_duplicate_batch_flag"])
def test_each_of_exactly_five_completeness_fields_contributes_point_two(
    field: str, rules: ScoreRules,
) -> None:
    assert completeness_score(Completeness.model_validate(
        complete().model_dump() | {field: False}), rules) == pytest.approx(.8)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        Completeness.model_validate(complete().model_dump() | {"sixth_field": True})


@pytest.mark.parametrize("changes,expected", [
    ({"batch_fully_confounded": True}, .5),
    ({"subject_independence_unverified": True}, .3),
    ({"ambiguous_probe_mapping": True}, .2),
    ({"gene_missingness": .049999}, 0.), ({"gene_missingness": .05}, .2),
    ({"batch_fully_confounded": True, "subject_independence_unverified": True,
      "ambiguous_probe_mapping": True, "gene_missingness": .05}, 1.),
])
def test_predeclared_penalties_threshold_and_cap(
    changes: dict[str, object], expected: float, rules: ScoreRules,
) -> None:
    assert risk_penalty(Risks.model_validate(changes), rules) == expected


@pytest.mark.parametrize("beta,q,eligible", [(.5, .05, True), (-.5, .05, True),
                                          (.499, .01, False), (1., .050001, False)])
def test_fixed_inclusive_discovery_gates(
    beta: float, q: float, eligible: bool, rules: ScoreRules,
) -> None:
    _, stats, bootstrap = inputs((beta, 1.))
    row = type(stats.genes[0]).model_validate(stats.genes[0].model_dump() | {
        "beta": beta, "q_value": q})
    stats = DEResult.model_validate(stats.model_dump() | {"genes": (row, stats.genes[1])})

    selected = score_candidates(stats, bootstrap, evidence(stats), rules)

    assert ("G00" in {row.gene_id for row in selected.candidates}) is eligible
    if not eligible:
        assert ("G00", "discovery-gate") in [(r.gene_id, r.reason) for r in selected.exclusions]


def test_all_sort_keys_and_ten_gene_cap_are_independent_of_input_order(rules: ScoreRules) -> None:
    names = ("D", "B", "A", "C", *(f"Z{i:02}" for i in range(9)))
    _, stats, bootstrap = inputs((1.5, 2., -2., 1.5, *(1.5 for _ in range(9))), names)
    rows = tuple(type(row).model_validate(row.model_dump() | {
        "q_value": .01 if row.gene_id == "C" else .02}) for row in stats.genes)
    stats = DEResult.model_validate(stats.model_dump() | {"genes": rows})
    forward = score_candidates(stats, bootstrap, evidence(stats), rules)
    reverse = score_candidates(DEResult.model_validate(stats.model_dump() | {
        "genes": tuple(reversed(rows))}), bootstrap, tuple(reversed(evidence(stats))), rules)

    assert forward.candidates == reverse.candidates
    assert [row.gene_id for row in forward.candidates] == [
        "C", "A", "B", "D", "Z00", "Z01", "Z02", "Z03", "Z04", "Z05"]
    assert {row.gene_id for row in forward.exclusions if row.reason == "candidate-limit"} == {
        "Z06", "Z07", "Z08"}


def test_nonfinite_ols_exclusion_is_retained_in_selection(rules: ScoreRules) -> None:
    plan, _, _ = inputs()
    de = DEConfig(plan=plan, gene_ids=("A", "B", "BAD"), disease=(0.,) * 4 + (1.,) * 4,
                  expression=((-0.03, -.01, .01, .03, .97, .99, 1.01, 1.03),
                              (-.3, -.1, .1, .3, 1.7, 1.9, 2.1, 2.3),
                              (-1e308,) * 4 + (1e308,) * 4))
    stats = Smyth2004Runner().run_de(de)
    bootstrap = cluster_bootstrap(BootstrapConfig(de=de, task_id="score-fixture",
                                                 subject_ids=tuple(f"s{i}" for i in range(8))))

    selected = score_candidates(stats, bootstrap, evidence(stats), rules)

    assert ("BAD", "nonfinite-ols") in [(row.gene_id, row.reason) for row in selected.exclusions]
    assert "BAD" not in {row.gene_id for row in selected.candidates}


def test_empty_registry_is_locked_persisted_and_read_without_holdout(
    tmp_path: Path, rules: ScoreRules,
) -> None:
    plan, stats, bootstrap = inputs((.1, -.1))
    selected = score_candidates(stats, bootstrap, evidence(stats), rules)
    registry = build_registry(plan, selected).lock()
    destination = tmp_path / "empty.json"

    write_registry(destination, registry)

    assert read_registry(destination) == registry
    assert registry.candidates == () and selected.outcome == "no_candidates"
    with pytest.raises(FileExistsError):
        write_registry(destination, registry)


def test_registry_reuses_authoritative_lock_and_nested_immutability(
    tmp_path: Path, rules: ScoreRules,
) -> None:
    plan, stats, bootstrap = inputs()
    original = build_registry(plan, score_candidates(stats, bootstrap, evidence(stats), rules))
    locked = original.lock()
    assert locked is not original and not original.locked
    with pytest.raises(RegistryLockedError, match="registry-locked"):
        update_candidate(locked, "G00", {"s": .123})
    with pytest.raises(ValidationError, match="frozen_instance"):
        locked.candidates[0].s = .123
    with pytest.raises(ValueError, match="locked-registry-required"):
        write_registry(tmp_path / "unlocked.json", original)
    assert not (tmp_path / "unlocked.json").exists()


@pytest.mark.parametrize("field", ["gene_id", "s", "e", "b", "r", "p", "direction", "log2fc",
                                  "moderated_t", "p_value", "q_value", "ci_low", "ci_high"])
def test_registry_digest_binds_every_candidate_field(field: str, rules: ScoreRules) -> None:
    plan, stats, bootstrap = inputs()
    registry = build_registry(plan, score_candidates(stats, bootstrap, evidence(stats), rules))
    payload = registry.model_dump(mode="json", exclude={"registry_sha256"})
    original = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False,
        allow_nan=False, separators=(",", ":")).encode()).hexdigest()
    assert registry.registry_sha256 == original
    value = payload["candidates"][0][field]
    payload["candidates"][0][field] = value + "-changed" if isinstance(value, str) else value + .001
    changed = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                       allow_nan=False, separators=(",", ":")).encode()).hexdigest()
    assert changed != original
    with pytest.raises(ValidationError):
        CandidateRegistry.model_validate_json(json.dumps(payload | {
            "registry_sha256": registry.registry_sha256}))


def test_stale_registry_hash_rejects_valid_nested_edit(tmp_path: Path, rules: ScoreRules) -> None:
    plan, stats, bootstrap = inputs()
    locked = build_registry(plan, score_candidates(stats, bootstrap, evidence(stats), rules)).lock()
    payload = locked.model_dump(mode="json")
    payload["candidates"][0]["s"] = .123
    destination = tmp_path / "stale.json"
    destination.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match="digest-mismatch"):
        read_registry(destination)


def test_mismatched_bootstrap_and_duplicate_or_missing_evidence_reject(rules: ScoreRules) -> None:
    _, stats, bootstrap = inputs()
    with pytest.raises(StatisticalInputError, match="bootstrap-plan-mismatch"):
        score_candidates(stats, BootstrapResult.model_validate(bootstrap.model_dump() | {
            "plan_sha256": "f" * 64}), evidence(stats), rules)
    with pytest.raises(StatisticalInputError, match="duplicate-score-evidence"):
        score_candidates(stats, bootstrap, (evidence(stats)[0],) * 2, rules)
    with pytest.raises(StatisticalInputError, match="missing-score-evidence"):
        score_candidates(stats, bootstrap, (), rules)


@pytest.mark.parametrize("changes", [{"effect_weight": .6}, {"candidate_limit": 11},
                                     {"q_threshold": .1}, {"gene_missingness_threshold": .1}])
def test_score_v1_cannot_silently_retune_predeclared_rules(
    changes: dict[str, object], rules: ScoreRules,
) -> None:
    with pytest.raises(ValidationError):
        ScoreRules.model_validate(rules.model_dump() | changes)


@pytest.mark.parametrize("value", [-.1, 1.1, math.nan])
def test_invalid_missingness_is_rejected(value: float) -> None:
    with pytest.raises(ValidationError):
        Risks(gene_missingness=value)
