"""Bootstrap contract: the package and its D-01 subpackages must import cleanly."""

from __future__ import annotations

import hashlib
import importlib
import math
from collections import Counter

import numpy as np
import pytest
from pydantic import ValidationError

from genesis_med.schemas import Contrast, ResearchPlan
from genesis_med.stat_engine import CovariateColumn, DEConfig, StatisticalInputError
from genesis_med.stat_engine.bootstrap import BootstrapConfig, cluster_bootstrap

SUBPACKAGES = (
    "schemas",
    "policy",
    "stat_engine",
    "data_audit",
    "holdout_service",
    "evidence",
    "validator",
    "llm",
    "tools",
    "orchestrator",
    "eval",
    "api",
)


def test_package_imports() -> None:
    package = importlib.import_module("genesis_med")
    assert package.__name__ == "genesis_med"


@pytest.mark.parametrize("subpackage", SUBPACKAGES)
def test_subpackage_imports(subpackage: str) -> None:
    module = importlib.import_module(f"genesis_med.{subpackage}")
    assert module.__name__ == f"genesis_med.{subpackage}"


def bootstrap_config(expression: tuple[float, ...],
                     columns: tuple[CovariateColumn, ...] = ()) -> BootstrapConfig:
    size = len(expression) // 2
    plan = ResearchPlan(question="Bootstrap numerical fixture",
                        contrast=Contrast(case="case", control="ctrl"),
                        covariates=tuple(column.name for column in columns),
                        gene_set_version="test.v1")
    de = DEConfig(plan=plan, gene_ids=("G",), expression=(expression,),
                  disease=(0.,) * size + (1.,) * size, covariates=columns)
    return BootstrapConfig(de=de, task_id="bootstrap-fixture",
                           subject_ids=tuple(f"s{i:02}" for i in range(2 * size)))


def test_intact_unequal_clusters_are_resampled_within_their_group() -> None:
    config = bootstrap_config((0., 0.1, 0.2, 0.3, 2., 2.1, 2.2, 2.3))
    config = BootstrapConfig.model_validate(config.model_dump() | {
        "subject_ids": ("c0", "c0", "c0", "c1", "t0", "t0", "t1", "t1")})

    result = cluster_bootstrap(config)

    assert len(result.draws) == 200
    assert result.genes[0].b == 1.
    assert result.genes[0].matches == 200
    for draw in result.draws:
        counts = Counter(draw.sample_indices)
        assert counts[0] == counts[1] == counts[2]
        assert counts[4] == counts[5] and counts[6] == counts[7]
        assert counts[0] + counts[3] == counts[4] + counts[6] == 2
        expected = (sum(config.de.expression[0][i] for i in draw.sample_indices if i >= 4)
                    / sum(i >= 4 for i in draw.sample_indices)
                    - sum(config.de.expression[0][i] for i in draw.sample_indices if i < 4)
                    / sum(i < 4 for i in draw.sample_indices))
        assert draw.coefficients == pytest.approx((expected,))


def test_half_positive_and_half_negative_real_ols_draws_give_point_five() -> None:
    values = (0.13, 1.71, -2.31, 3.17, -0.43, 2.79, 4.11, -1.37,
              0.23, -3.41, 2.53, 1.19, -0.71, 3.83, -2.17, 4.67)
    config = bootstrap_config(values)
    digest = hashlib.sha256(
        (config.de.plan.plan_sha256 + config.task_id + "bootstrap").encode()).hexdigest()
    rng = np.random.default_rng(int(digest, 16))
    contrasts = []
    for _ in range(200):
        control = rng.integers(0, 8, size=8)
        case = rng.integers(0, 8, size=8) + 8
        contrasts.append(sum(values[int(i)] for i in case) / 8.
                         - sum(values[int(i)] for i in control) / 8.)
    ordered = sorted(contrasts)
    assert ordered[99] < ordered[100]
    midpoint = (ordered[99] + ordered[100]) / 2.
    shifted = tuple(value - midpoint * (i >= 8) for i, value in enumerate(values))

    result = cluster_bootstrap(bootstrap_config(shifted))

    assert (result.genes[0].matches, result.genes[0].failed_draws, result.genes[0].b) == (
        100, 0, 0.5)
    assert sum(draw.coefficients[0] > 0 for draw in result.draws
               if draw.coefficients[0] is not None) == 100


def test_singular_draws_are_nonmatches_with_denominator_two_hundred() -> None:
    age = (0., 0., 0., 1.) * 2
    config = bootstrap_config(tuple(2. * (i >= 4) + age[i] for i in range(8)),
                              (CovariateColumn(name="age", values=age),))

    result = cluster_bootstrap(config)

    failed = sum(len({age[i] for i in draw.sample_indices}) == 1 for draw in result.draws)
    assert 0 < failed < 200
    assert (result.genes[0].matches, result.genes[0].failed_draws) == (200 - failed, failed)
    assert result.genes[0].b == (200 - failed) / 200.
    assert all(draw.failure == "rank-deficient" for draw in result.draws
               if len({age[i] for i in draw.sample_indices}) == 1)


def test_sign_uses_covariate_adjusted_treatment_coefficient() -> None:
    age = (0., 1., 2., 3., 10., 11., 12., 13.)
    config = bootstrap_config(tuple(3. * age[i] - 2. * (i >= 4) for i in range(8)),
                              (CovariateColumn(name="age", values=age),))

    result = cluster_bootstrap(config)

    assert result.genes[0].beta == pytest.approx(-2.)
    assert result.genes[0].b == (200 - result.genes[0].failed_draws) / 200.
    assert all(value == pytest.approx(-2.) for draw in result.draws
               for value in draw.coefficients if value is not None)


def test_seed_is_full_sha256_and_scope_arm_does_not_change_draws() -> None:
    config = bootstrap_config((0., 1., 2., 3., 4., 5., 6., 7.))
    expected = hashlib.sha256(
        (config.de.plan.plan_sha256 + "bootstrap-fixturebootstrap").encode()).hexdigest()
    results = []
    for scope in ("a" * 64, "b" * 64):
        plan = ResearchPlan.model_validate(config.de.plan.model_dump() | {"scope_id": scope})
        de = DEConfig.model_validate(config.de.model_dump() | {"plan": plan})
        results.append(cluster_bootstrap(BootstrapConfig.model_validate(
            config.model_dump() | {"de": de})))

    assert results[0].seed_sha256 == expected
    assert results[0] == results[1]
    assert type(results[0]).model_validate_json(results[0].model_dump_json()) == results[0]


@pytest.mark.parametrize("subjects,code", [
    (("a",), "subject-count-mismatch"),
    (("same",) * 8, "subject-crosses-groups"),
])
def test_malformed_subject_clusters_reject(subjects: tuple[str, ...], code: str) -> None:
    config = bootstrap_config((0., 1., 2., 3., 4., 5., 6., 7.))
    with pytest.raises(StatisticalInputError, match=code):
        BootstrapConfig.model_validate(config.model_dump() | {"subject_ids": subjects})


def test_blank_subject_identifier_rejects() -> None:
    config = bootstrap_config((0., 1., 2., 3., 4., 5., 6., 7.))
    with pytest.raises(ValidationError):
        BootstrapConfig.model_validate(config.model_dump() | {"subject_ids": (" ",) * 8})


def test_nonfinite_expression_is_explicitly_excluded_even_when_all_genes_fail() -> None:
    result = cluster_bootstrap(bootstrap_config((math.nan,) * 8))

    assert result.genes == ()
    assert [(row.gene_id, row.reason) for row in result.exclusions] == [
        ("G", "nonfinite-expression")]
    assert len(result.draws) == 200
