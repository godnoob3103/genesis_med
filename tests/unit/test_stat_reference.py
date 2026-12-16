import math
import subprocess
import sys
from pathlib import Path
from typing import Final, Literal

import pytest

from genesis_med.schemas import Contrast, DomainModel, ResearchPlan
from genesis_med.stat_engine import (
    DEConfig,
    GeneStatistics,
    Smyth2004Runner,
    StatisticalRunner,
    VariancePrior,
)

ROOT: Final = Path(__file__).resolve().parents[2]
FIXTURE: Final = ROOT / "tests/fixtures/stat/reference_vectors.json"


class Tolerance(DomainModel):
    rtol: float
    atol: float
    population_d0_rtol: float | None


class Provenance(DomainModel):
    derivation: str
    script: str
    date: str
    design_sha256: str
    tolerance: Tolerance
    references: tuple[str, ...]


class ClosedForm(DomainModel):
    provenance: Provenance
    gene_ids: tuple[str, ...]
    disease: tuple[float, ...]
    expression: tuple[tuple[float, ...], ...]
    residual_df: int
    total_df: float
    prior: VariancePrior
    genes: tuple[GeneStatistics, ...]


class Simulation(DomainModel):
    provenance: Provenance
    count: int
    prior_seed: int
    residual_seed: int
    known_d0: float
    inverse_gamma_shape: float
    inverse_gamma_scale: float
    population_d03_scale: float
    population_log_variance: float
    samples_per_group: int
    beta_cycle: tuple[float, ...]
    selected_indices: tuple[int, ...]
    residual_variances: tuple[float, ...]
    residual_df: int
    total_df: float
    prior: VariancePrior
    genes: tuple[GeneStatistics, ...]


class ReferencePack(DomainModel):
    schema_version: Literal["stat-reference.v1"]
    generator_sha256: str
    scipy_version: str
    numpy_version: str
    closed_form: ClosedForm
    simulation: Simulation


@pytest.fixture(scope="module")
def references() -> ReferencePack:
    return ReferencePack.model_validate_json(FIXTURE.read_bytes())


def numeric_values(row: GeneStatistics) -> tuple[float, ...]:
    return (row.beta, row.residual_variance, row.variance_factor, row.posterior_variance,
            row.standard_error, row.moderated_t, row.p_value, row.q_value,
            row.ci_low, row.ci_high)


def test_closed_form_stat_v1_matches_independent_reference(references: ReferencePack) -> None:
    fixture = references.closed_form
    plan = ResearchPlan(question="Independent Task 8 closed form",
                        contrast=Contrast(case="case", control="control"),
                        gene_set_version="task8-reference.v1")
    config = DEConfig(plan=plan, gene_ids=fixture.gene_ids, disease=fixture.disease,
                      expression=fixture.expression)
    runner: StatisticalRunner = Smyth2004Runner()

    result = runner.run_de(config)

    assert (result.prior.d0, result.prior.s0_squared, result.total_df) == pytest.approx(
        (fixture.prior.d0, fixture.prior.s0_squared, fixture.total_df), rel=1e-6, abs=1e-12)
    assert result.residual_df == fixture.residual_df == 6
    assert result.family_size == 3 and result.exclusions == ()
    assert (result.prior.positive_gene_count, result.prior.zero_gene_count,
            result.prior.infinite) == (3, 0, False)
    for actual, expected in zip(result.genes, fixture.genes, strict=True):
        assert actual.gene_id == expected.gene_id
        assert numeric_values(actual) == pytest.approx(numeric_values(expected),
                                                       rel=1e-6, abs=1e-12)


def test_iid_prior_recovery_and_stat_v1_downstream_match_reference(
    references: ReferencePack,
) -> None:
    fixture = references.simulation
    n = fixture.samples_per_group
    expression = []
    for index, variance in enumerate(fixture.residual_variances):
        amplitude = math.sqrt(fixture.residual_df * variance / 2.)
        beta = fixture.beta_cycle[index % len(fixture.beta_cycle)]
        expression.append((amplitude, -amplitude, *((0.,) * (n - 2)), *((beta,) * n)))
    plan = ResearchPlan(question="Independent Task 8 iid variance panel",
                        contrast=Contrast(case="case", control="control"),
                        gene_set_version="task8-reference.v1")
    config = DEConfig(plan=plan, gene_ids=tuple(f"SIM{index:05d}" for index in
                                              range(fixture.count)),
                      disease=(0.,) * n + (1.,) * n, expression=tuple(expression))
    runner: StatisticalRunner = Smyth2004Runner()

    result = runner.run_de(config)

    assert result.prior.d0 == pytest.approx(fixture.known_d0, rel=0.05)
    assert (result.prior.d0, result.prior.s0_squared, result.total_df) == pytest.approx(
        (fixture.prior.d0, fixture.prior.s0_squared, fixture.total_df), rel=1e-6, abs=1e-12)
    assert result.family_size == fixture.count == 32768
    assert result.residual_df == fixture.residual_df == 20
    assert result.exclusions == () and not result.prior.infinite
    assert (result.prior.positive_gene_count, result.prior.zero_gene_count) == (32768, 0)
    for index, expected in zip(fixture.selected_indices, fixture.genes, strict=True):
        actual = result.genes[index]
        assert actual.gene_id == expected.gene_id
        assert numeric_values(actual) == pytest.approx(numeric_values(expected),
                                                       rel=1e-6, abs=1e-12)


def test_generated_reference_fixture_is_current_byte_for_byte() -> None:
    completed = subprocess.run(
        [sys.executable, "scripts/generate_reference_fixtures.py", "--check"],
        cwd=ROOT, capture_output=True, text=True, timeout=45, check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
