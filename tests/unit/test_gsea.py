import math
from fractions import Fraction
from hashlib import sha256
from itertools import combinations
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from genesis_med.schemas import Contrast, ResearchPlan
from genesis_med.stat_engine import (
    DEConfig,
    DEResult,
    GeneStatistics,
    Smyth2004Runner,
    StatisticalInputError,
    VariancePrior,
)
from genesis_med.stat_engine.gsea import GENE_SET_VERSION, GSEAConfig, GSEAReport, run_gsea

RANKS = (("A", 4.), ("B", 3.), ("C", 2.), ("D", 1.), ("E", -1.), ("F", -2.))


def case(tmp_path: Path, text: str, ranks: tuple[tuple[str, float], ...] = RANKS
         ) -> tuple[DEResult, GSEAConfig]:
    path = tmp_path / "sets.gmt"
    path.write_text(text, encoding="utf-8")
    digest = sha256(path.read_bytes()).hexdigest()
    plan = ResearchPlan(question="Task10 rank controls",
                        contrast=Contrast(case="case", control="ctrl"),
                        gene_set_version=f"sha256:{digest}")
    result = DEResult(plan_sha256=plan.plan_sha256, genes=tuple(GeneStatistics(
        gene_id=gene, beta=-score, residual_variance=1., variance_factor=1.,
        posterior_variance=1., standard_error=1., moderated_t=score, p_value=0.9, q_value=1.,
        ci_low=-score - 2., ci_high=-score + 2.) for gene, score in ranks),
        exclusions=(), input_gene_count=len(ranks), family_size=len(ranks),
        design_columns=("intercept", "disease"), dropped_covariates=(), residual_df=4,
        total_df=5., prior=VariancePrior(d0=1., s0_squared=1., infinite=False,
                                       positive_gene_count=len(ranks), zero_gene_count=0))
    return result, GSEAConfig(plan=plan, task_id="task-10-control",
                              gmt_path=path, gmt_sha256=digest)


@pytest.mark.parametrize("direction,expected", [(1., 0.8), (-1., -0.8)])
def test_weighted_ks_and_signed_leading_edge_match_hand_sums(
    tmp_path: Path, direction: float, expected: float,
) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\tD\n",
                      tuple((gene, score * direction) for gene, score in RANKS))

    row = run_gsea(de, config).pathways[0]

    assert row.es == pytest.approx(expected, abs=1e-14)
    assert row.leading_edge == ("A",)
    assert row.matched_genes == (("A", "D") if direction > 0 else ("D", "A"))


def test_nes_and_p_match_rational_hit_boundary_null_reference(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\tD\n")
    weights = (4, 3, 2, 1, 1, 2)
    exact = {}
    for i, j in combinations(range(6), 2):
        first = Fraction(weights[i], weights[i] + weights[j])
        bounds = (-Fraction(i, 4), first - Fraction(i, 4),
                  first - Fraction(j - 1, 4), 1 - Fraction(j - 1, 4))
        upper, lower = max(bounds), min(bounds)
        exact[i, j] = lower if abs(lower) > upper else upper
    digest = sha256((config.plan.plan_sha256 + config.task_id + "gsea").encode()).digest()
    seed = int.from_bytes(digest, "big", signed=False)
    rng = np.random.Generator(np.random.PCG64(seed))
    null = []
    for _ in range(1000):
        positions = [i for i, label in enumerate(rng.permutation(6)) if label in (0, 3)]
        null.append(exact[positions[0], positions[1]])
    expected_mean = float(sum(abs(value) for value in null) / 1000)
    expected_p = (1 + sum(abs(value) >= Fraction(4, 5) for value in null)) / 1001

    report = run_gsea(de, config)

    assert (report.seed, report.permutations) == (seed, 1000)
    assert report.pathways[0].null_mean_abs_es == pytest.approx(expected_mean, rel=1e-13)
    assert report.pathways[0].nes == pytest.approx(0.8 / expected_mean, rel=1e-13)
    assert report.pathways[0].p_value == expected_p


def test_bh_uses_full_pathway_family_and_leaves_gene_family_unchanged(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\tD\nQ\tcontrol\tB\tE\nR\tcontrol\tC\tF\n")
    before = de.model_dump_json()

    report = run_gsea(de, config)

    ordered = sorted(report.pathways, key=lambda row: (row.p_value, row.pathway_id))
    p1, p2, p3 = (row.p_value for row in ordered)
    assert [row.q_value for row in ordered] == pytest.approx(
        [min(3 * p1, 1.5 * p2, p3), min(1.5 * p2, p3), p3])
    assert report.family_size == 3
    assert de.model_dump_json() == before


def test_gene_id_ties_input_order_and_scope_do_not_change_phase_seed(tmp_path: Path) -> None:
    ranks = (("B", 4.), ("A", 4.), ("C", -1.), ("D", -2.))
    de, config = case(tmp_path, "P\tcontrol\tA\n", ranks)
    scoped = config.plan.model_copy(update={"scope_id": "a" * 64})

    first = run_gsea(de, config)
    second = run_gsea(de.model_copy(update={"genes": tuple(reversed(de.genes))}),
                      config.model_copy(update={"plan": scoped}))

    assert first.ranked_gene_ids == ("A", "B", "C", "D")
    assert first.pathways[0].es == 1.
    assert first.model_dump_json() == second.model_dump_json()
    assert GSEAReport.model_validate_json(first.model_dump_json()) == first


@pytest.mark.parametrize("text,reason", [
    ("P\tcontrol\n", "empty-set"), ("P\tcontrol\tMISSING\n", "no-overlap"),
    ("P\tcontrol\tA\tB\tC\tD\tE\tF\n", "no-misses"),
])
def test_untestable_sets_have_records_and_no_invented_statistics(
    tmp_path: Path, text: str, reason: str,
) -> None:
    de, config = case(tmp_path, text)

    report = run_gsea(de, config)

    assert (report.family_size, report.pathways) == (0, ())
    assert report.skipped[0].reason == reason
    assert "nes" not in report.skipped[0].model_dump()


@pytest.mark.parametrize("ranks,reason", [
    ((("A", 0.), ("B", 1.)), "zero-hit-weight"),
    ((("A", 1.), ("B", 0.)), "zero-null-hit-weight"),
])
def test_undefined_weighted_normalization_is_explicit(
    tmp_path: Path, ranks: tuple[tuple[str, float], ...], reason: str,
) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n", ranks)

    report = run_gsea(de, config)

    assert (report.family_size, report.pathways) == (0, ())
    assert report.skipped[0].reason == reason


def test_empty_gmt_is_an_explicit_zero_family(tmp_path: Path) -> None:
    de, config = case(tmp_path, "")

    report = run_gsea(de, config)

    assert (report.gene_set_count, report.family_size, report.pathways, report.skipped) == (
        0, 0, (), ())


def test_partial_overlap_reports_missing_members(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\tD\tMISSING\n")

    row = run_gsea(de, config).pathways[0]

    assert row.missing_genes == ("MISSING",)
    assert row.es == pytest.approx(0.8)


def test_extreme_finite_ranks_keep_local_hit_normalization(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n",
                      (("A", 1e-308), ("B", 1e308), ("C", -1e308)))

    row = run_gsea(de, config).pathways[0]

    assert row.es == 0.5
    assert row.leading_edge == ("A",)
    assert math.isfinite(row.nes)


@pytest.mark.parametrize("text,code", [
    ("P\tcontrol\tA\tA\n", "duplicate-gmt-gene"),
    ("P\tcontrol\tA\nP\tcontrol\tD\n", "duplicate-pathway-id"),
    ("P\n", "malformed-gmt"), ("P\tcontrol\t\n", "malformed-gmt"),
    ("\tcontrol\tA\n", "malformed-gmt"),
])
def test_malformed_gmt_is_rejected_at_public_boundary(tmp_path: Path, text: str, code: str) -> None:
    de, config = case(tmp_path, text)

    with pytest.raises(StatisticalInputError) as error:
        run_gsea(de, config)

    assert error.value.code == code


@pytest.mark.parametrize("score", [math.nan, math.inf, -math.inf])
def test_nonfinite_unchecked_de_rank_is_rejected(tmp_path: Path, score: float) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n")
    genes = (de.genes[0].model_copy(update={"moderated_t": score}), *de.genes[1:])

    with pytest.raises(ValidationError):
        run_gsea(de.model_copy(update={"genes": genes}), config)


def test_duplicate_de_gene_ids_are_rejected(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n")

    with pytest.raises(StatisticalInputError) as error:
        run_gsea(de.model_copy(update={"genes": (*de.genes, de.genes[0])}), config)

    assert error.value.code == "duplicate-gene-id"


def test_stale_gmt_bytes_are_rejected(tmp_path: Path) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n")
    config.gmt_path.write_text("P\tchanged\tD\n", encoding="utf-8")

    with pytest.raises(StatisticalInputError) as error:
        run_gsea(de, config)

    assert error.value.code == "gmt-digest-mismatch"


@pytest.mark.parametrize("field", ["plan", "gene_set_version"])
def test_gmt_and_de_must_bind_the_scientific_plan(tmp_path: Path, field: str) -> None:
    de, config = case(tmp_path, "P\tcontrol\tA\n")
    payload = config.plan.model_dump(exclude={"plan_sha256"})
    payload["question" if field == "plan" else field] = "changed"
    plan = ResearchPlan.model_validate(payload)
    if field == "gene_set_version":
        de = de.model_copy(update={"plan_sha256": plan.plan_sha256})

    with pytest.raises(StatisticalInputError) as error:
        run_gsea(de, config.model_copy(update={"plan": plan}))

    assert error.value.code == ("gsea-plan-mismatch" if field == "plan"
                                else "gsea-gene-set-version-mismatch")


def test_pinned_gmt_accepts_actual_de_and_planted_synthetic_module() -> None:
    plan = ResearchPlan(question="Planted synthetic pathway", contrast=Contrast(case="case",
                        control="ctrl"), gene_set_version=GENE_SET_VERSION)
    genes = tuple(f"GENE{i:04}" for i in range(1, 61))
    de = Smyth2004Runner().run_de(DEConfig(plan=plan, gene_ids=genes,
        disease=(0., 0., 0., 1., 1., 1.), expression=tuple(
            (-1., 0., 1., effect - 1., effect, effect + 1.)
            for effect in (4. if i < 20 else 0.1 for i in range(60)))))

    report = run_gsea(de, GSEAConfig(plan=plan, task_id="task-10-planted"))

    assert report.pathways[0].pathway_id == "SYNTHETIC_AIRWAY_MODULE_01"
    assert report.pathways[0].es == 1.
    assert report.pathways[0].leading_edge == genes[:20]
    assert report.family_size == 2
    assert [(row.pathway_id, row.reason) for row in report.skipped] == [
        ("CURATED_IL6_JAK_STAT3_CORE", "no-overlap")]
