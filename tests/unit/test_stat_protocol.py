import math

import numpy as np
import pytest
from pydantic import ValidationError

from genesis_med.schemas import Contrast, ResearchPlan
from genesis_med.stat_engine import (
    CovariateColumn,
    DEConfig,
    GeneStatistics,
    Smyth2004Runner,
    StatisticalInputError,
    StatisticalRunner,
)


def config_with_covariates(columns: tuple[CovariateColumn, ...] = ()) -> DEConfig:
    plan = ResearchPlan(question="Protocol fixture", contrast=Contrast(case="case", control="ctrl"),
                        covariates=tuple(column.name for column in columns),
                        gene_set_version="test.v1")
    return DEConfig(plan=plan, gene_ids=("A", "B", "C"), disease=(0., 0., 0., 1., 1., 1.),
                    expression=((-0.1, 0., 0.1, 0.9, 1., 1.1),
                                (-1., 0., 1., -3., -2., -1.),
                                (-10., 0., 10., -9.75, 0.25, 10.25)), covariates=columns)


def test_stat_v1_is_callable_reproducible_and_json_roundtrips() -> None:
    runner: StatisticalRunner = Smyth2004Runner()
    config = config_with_covariates()

    result = runner.run_de(config)

    assert isinstance(runner, StatisticalRunner)
    assert (runner.protocol_version, result.protocol_version) == ("stat.v1", "stat.v1")
    assert result.method_version == "smyth2004-nonrobust-moment"
    assert result.plan_sha256 == config.plan.plan_sha256
    assert result == runner.run_de(config)
    assert result == type(result).model_validate_json(result.model_dump_json())


def test_rank_deficiency_drops_only_collinear_terms_in_predeclared_order() -> None:
    shared = (0., 1., -1., 0., 1., -1.)
    columns = tuple(CovariateColumn(name=name, values=shared)
                    for name in ("age", "sex", "smoking", "batch"))

    result = Smyth2004Runner().run_de(config_with_covariates(columns))

    assert result.dropped_covariates == ("batch", "smoking", "sex")
    assert result.design_columns == ("intercept", "disease", "age")
    assert result.residual_df == 3
    assert [row.beta for row in result.genes] == pytest.approx((1., -2., 0.25))


def test_independent_batch_is_preserved_when_age_is_collinear() -> None:
    columns = (CovariateColumn(name="batch", values=(0., 1., -1., 0., 1., -1.)),
               CovariateColumn(name="age", values=(1., 1., 1., 1., 1., 1.)))

    result = Smyth2004Runner().run_de(config_with_covariates(columns))

    assert result.dropped_covariates == ("age",)
    assert result.design_columns == ("intercept", "disease", "batch")


def test_disease_is_preserved_when_a_covariate_duplicates_it() -> None:
    column = CovariateColumn(name="batch", values=(0., 0., 0., 1., 1., 1.))

    result = Smyth2004Runner().run_de(config_with_covariates((column,)))

    assert result.dropped_covariates == ("batch",)
    assert [row.beta for row in result.genes] == pytest.approx((1., -2., 0.25))


def test_nonfinite_genes_have_reasons_and_do_not_enter_bh_family() -> None:
    config = config_with_covariates()
    config = DEConfig.model_validate(config.model_dump() | {
        "gene_ids": (*config.gene_ids, "ALL_NAN", "PART_INF"),
        "expression": (*config.expression, (math.nan,) * 6, (math.inf, 0., 0., 1., 1., 1.))})

    result = Smyth2004Runner().run_de(config)

    assert [(item.gene_id, item.reason) for item in result.exclusions] == [
        ("ALL_NAN", "nonfinite-expression"), ("PART_INF", "nonfinite-expression")]
    assert result.family_size == 3
    assert len(result.genes) + len(result.exclusions) == result.input_gene_count == 5


def test_all_nonfinite_genes_report_a_typed_failure_with_exclusions() -> None:
    config = DEConfig.model_validate(config_with_covariates().model_dump() | {
        "expression": ((math.nan,) * 6,) * 3})

    with pytest.raises(StatisticalInputError) as error:
        Smyth2004Runner().run_de(config)

    assert error.value.code == "no-testable-genes"
    assert tuple(item.gene_id for item in error.value.exclusions) == ("A", "B", "C")


@pytest.mark.parametrize("disease,code", [
    ((1.,) * 6, "disease-not-estimable"),
    ((0., 0., 0., 1., 1., 2.), "disease-must-be-binary"),
    ((0., 1.), "sample-count-mismatch"),
])
def test_invalid_disease_design_is_rejected(disease: tuple[float, ...], code: str) -> None:
    with pytest.raises(StatisticalInputError) as error:
        config = DEConfig.model_validate(
            config_with_covariates().model_dump() | {"disease": disease})
        Smyth2004Runner().run_de(config)

    assert error.value.code == code


def test_all_zero_variance_is_rejected_instead_of_fabricating_a_prior() -> None:
    config = DEConfig.model_validate(config_with_covariates().model_dump() | {
        "expression": ((1.,) * 6,) * 3})

    with pytest.raises(StatisticalInputError) as error:
        Smyth2004Runner().run_de(config)

    assert error.value.code == "insufficient-positive-variances"


def test_adjusted_ols_matches_independent_projection_for_unbalanced_covariate() -> None:
    column = CovariateColumn(name="age", values=(20., 30., 25., 45., 32., 41.))
    config = config_with_covariates((column,))
    design = np.column_stack((np.ones(6), config.disease, column.values))
    expected = np.linalg.lstsq(design, np.array(config.expression).T, rcond=None)[0][1]

    result = Smyth2004Runner().run_de(config)

    assert [row.beta for row in result.genes] == pytest.approx(expected, rel=1e-12)
    expected_v = np.linalg.inv(design.T @ design)[1, 1]
    assert [row.variance_factor for row in result.genes] == pytest.approx([expected_v] * 3)


@pytest.mark.parametrize("beta,q,expected", [(0.5, 0.05, True), (-0.5, 0.05, True),
                                          (0.499, 0.01, False), (1., 0.05001, False)])
def test_discovery_thresholds_are_inclusive_and_fixed(
    beta: float, q: float, expected: bool,
) -> None:
    row = GeneStatistics(gene_id="G", beta=beta, residual_variance=1., variance_factor=1.,
                         posterior_variance=1., standard_error=1., moderated_t=beta,
                         p_value=0.01, q_value=q, ci_low=beta - 2., ci_high=beta + 2.)

    assert row.discovery is expected


def test_nonfinite_disease_fails_at_typed_config_boundary() -> None:
    with pytest.raises(ValidationError):
        DEConfig.model_validate(
            config_with_covariates().model_dump() | {"disease": (math.nan,) * 6})


def test_runner_rejects_plan_thresholds_that_change_fixed_stat_v1_policy() -> None:
    config = config_with_covariates()
    plan = ResearchPlan(question="Bad threshold", contrast=config.plan.contrast,
                        q_threshold=0.1, gene_set_version="test.v1")

    with pytest.raises(StatisticalInputError) as error:
        Smyth2004Runner().run_de(DEConfig.model_validate(config.model_dump() | {"plan": plan}))

    assert error.value.code == "unsupported-plan-options"


@pytest.mark.parametrize("field,value,code", [
    ("gene_ids", ("A", "A", "C"), "duplicate-gene-id"),
    ("gene_ids", ("A", "B"), "gene-count-mismatch"),
    ("expression", ((0., 1.),) * 3, "sample-count-mismatch"),
    ("gene_ids", ("A", " ", "C"), "gene-ids-required"),
])
def test_malformed_gene_matrix_is_rejected(
    field: str, value: tuple[str, ...] | tuple[tuple[float, ...], ...], code: str,
) -> None:
    with pytest.raises(StatisticalInputError) as error:
        DEConfig.model_validate(config_with_covariates().model_dump() | {field: value})

    assert error.value.code == code


def test_saturated_design_rejects_nonpositive_residual_degrees_of_freedom() -> None:
    config = DEConfig.model_validate(config_with_covariates().model_dump() | {
        "disease": (0., 1.), "expression": ((0., 1.),) * 3})

    with pytest.raises(StatisticalInputError) as error:
        Smyth2004Runner().run_de(config)

    assert error.value.code == "invalid-residual-df"


def test_runner_revalidates_an_unchecked_config_copy() -> None:
    config = config_with_covariates().model_copy(update={"disease": (1.,) * 6})

    with pytest.raises(StatisticalInputError) as error:
        Smyth2004Runner().run_de(config)

    assert error.value.code == "disease-not-estimable"


def test_numeric_overflow_gene_is_explicitly_excluded_from_finite_family() -> None:
    config = config_with_covariates()
    config = DEConfig.model_validate(config.model_dump() | {
        "gene_ids": (*config.gene_ids, "OVERFLOW"),
        "expression": (*config.expression, (1e308, -1e308, 1e308, -1e308, 1e308, -1e308))})

    result = Smyth2004Runner().run_de(config)

    assert [(item.gene_id, item.reason) for item in result.exclusions] == [
        ("OVERFLOW", "nonfinite-ols")]
    assert result.family_size == 3
    assert result.input_gene_count == len(result.genes) + len(result.exclusions) == 4


def test_covariate_sample_count_must_match_expression() -> None:
    column = CovariateColumn(name="age", values=(20., 30.))

    with pytest.raises(StatisticalInputError) as error:
        config_with_covariates((column,))

    assert error.value.code == "covariate-sample-count-mismatch"


def test_covariate_values_are_finite_at_the_public_boundary() -> None:
    with pytest.raises(ValidationError):
        CovariateColumn(name="age", values=(math.inf,) * 6)
