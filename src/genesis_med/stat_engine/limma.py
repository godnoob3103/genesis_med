"""Smyth-2004 nonrobust moments per D03: no Newton refinement, trend, or robust fit."""

import math
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from scipy.special import digamma, polygamma
from scipy.stats import norm, t

from .bh import bh_adjust
from .protocol import (
    DROP_ORDER,
    PRIOR_DF_CAP,
    PROTOCOL_VERSION,
    DEConfig,
    DEResult,
    GeneExclusion,
    GeneStatistics,
    StatisticalInputError,
    VariancePrior,
)


def fit_variance_prior(variances: tuple[float, ...], residual_df: int) -> VariancePrior:
    """Fit unbiased positive log-variance moments; zero genes cannot inform log moments."""
    if residual_df <= 0:
        raise StatisticalInputError("invalid-residual-df")
    if any(not math.isfinite(value) or value < 0. for value in variances):
        raise StatisticalInputError("invalid-residual-variance")
    positive = tuple(value for value in variances if value > 0.)
    if len(positive) < 2:
        raise StatisticalInputError("insufficient-positive-variances", "need at least two")
    correction = -float(digamma(residual_df / 2.)) + math.log(residual_df / 2.)
    moments = tuple(math.log(value) + correction for value in positive)
    mean = math.fsum(moments) / len(moments)
    sample_variance = math.fsum((value - mean) ** 2 for value in moments) / (len(moments) - 1)
    target = max(sample_variance - float(polygamma(1, residual_df / 2.)), 1e-8)
    infinite = target <= float(polygamma(1, PRIOR_DF_CAP / 2.))
    d0 = PRIOR_DF_CAP
    if not infinite:
        # Trigamma is strictly decreasing; bisection inverts it without a Newton step.
        lower, upper = 1. / math.sqrt(target), PRIOR_DF_CAP / 2.
        for _ in range(100):
            midpoint = (lower + upper) / 2.
            if float(polygamma(1, midpoint)) > target:
                lower = midpoint
            else:
                upper = midpoint
        d0 = lower + upper
    try:
        scale = math.exp(mean)
    except OverflowError as error:
        raise StatisticalInputError("nonfinite-prior-scale") from error
    if not math.isfinite(scale) or scale <= 0.:
        raise StatisticalInputError("nonfinite-prior-scale")
    return VariancePrior(d0=d0, s0_squared=scale, infinite=infinite,
                         positive_gene_count=len(positive),
                         zero_gene_count=len(variances) - len(positive))


@dataclass(frozen=True, slots=True)
class _Design:
    matrix: NDArray[np.float64]
    columns: tuple[str, ...]
    dropped: tuple[str, ...]


def _design(config: DEConfig) -> _Design:
    columns = [np.ones(len(config.disease)), np.array(config.disease)]
    names = ["intercept", "disease"]
    for column in config.covariates:
        values = np.array(column.values)
        # Center and scale only Z; this preserves the disease coefficient and improves rank tests.
        scale = float(np.max(np.abs(values)))
        if scale > 0.:
            values = values / scale
        values = values - np.mean(values)
        columns.append(values)
        names.append(column.name)
    matrix = np.column_stack(columns)
    dropped = []
    rank = int(np.linalg.matrix_rank(matrix))
    for name in DROP_ORDER:
        if rank == len(names):
            break
        if name in names:
            index = names.index(name)
            reduced = np.delete(matrix, index, axis=1)
            reduced_rank = int(np.linalg.matrix_rank(reduced))
            if reduced_rank == rank:
                matrix = reduced
                names.pop(index)
                dropped.append(name)
    if rank != len(names):
        raise StatisticalInputError("disease-not-estimable")
    if len(config.disease) <= len(names):
        raise StatisticalInputError("invalid-residual-df")
    return _Design(matrix, tuple(names), tuple(dropped))


@dataclass(frozen=True, slots=True)
class _OLS:
    gene_id: str
    beta: float
    variance: float


class Smyth2004Runner:
    @property
    def protocol_version(self) -> Literal["stat.v1"]:
        return PROTOCOL_VERSION

    def run_de(self, config: DEConfig) -> DEResult:
        """Fit every finite gene, estimate one prior, then adjust the full finite p-value family."""
        config = DEConfig.model_validate(config)
        design = _design(config)
        df = len(config.disease) - len(design.columns)
        try:
            orthogonal, triangular = np.linalg.qr(design.matrix, mode="reduced")
            inverse = np.linalg.solve(triangular, np.eye(len(design.columns)))
        except np.linalg.LinAlgError as error:
            raise StatisticalInputError("disease-not-estimable") from error
        variance_factor = float(np.sum(inverse[1] ** 2))
        fits = []
        exclusions = []
        for gene_id, row in zip(config.gene_ids, config.expression, strict=True):
            expression = np.array(row)
            if not np.all(np.isfinite(expression)):
                exclusions.append(GeneExclusion(gene_id=gene_id, reason="nonfinite-expression"))
                continue
            with np.errstate(over="ignore", invalid="ignore", under="ignore"):
                coefficients = np.linalg.solve(triangular, orthogonal.T @ expression)
                residual = expression - design.matrix @ coefficients
                residual_norm = float(np.linalg.norm(residual))
                zero_tolerance = (np.finfo(float).eps * len(row)
                                  * float(np.max(np.abs(expression))))
                variance = float(np.square(np.float64(residual_norm) / math.sqrt(df)))
            if residual_norm <= zero_tolerance:
                variance = 0.
            beta = float(coefficients[1])
            if not math.isfinite(variance) or not math.isfinite(beta):
                exclusions.append(GeneExclusion(gene_id=gene_id, reason="nonfinite-ols"))
                continue
            fits.append(_OLS(gene_id, beta, variance))
        if not fits:
            raise StatisticalInputError("no-testable-genes", exclusions=tuple(exclusions))
        try:
            prior = fit_variance_prior(tuple(fit.variance for fit in fits), df)
        except StatisticalInputError as error:
            raise StatisticalInputError(error.code, error.detail, tuple(exclusions)) from error
        total_df = df + prior.d0
        critical = float(norm.ppf(0.975) if prior.infinite else t.ppf(0.975, total_df))
        statistics = []
        for fit in fits:
            posterior = (df / total_df * fit.variance + prior.d0 / total_df * prior.s0_squared
                         if fit.variance > 0. else prior.s0_squared)
            se = math.sqrt(posterior) * math.sqrt(variance_factor)
            if se <= 0. or not math.isfinite(se):
                exclusions.append(GeneExclusion(gene_id=fit.gene_id, reason="nonfinite-statistics"))
                continue
            moderated_t = fit.beta / se
            p_value = float(2. * t.sf(abs(moderated_t), total_df))
            ci_low, ci_high = fit.beta - critical * se, fit.beta + critical * se
            if not all(math.isfinite(value) for value in (moderated_t, p_value, ci_low, ci_high)):
                exclusions.append(GeneExclusion(gene_id=fit.gene_id, reason="nonfinite-statistics"))
                continue
            statistics.append(GeneStatistics(
                gene_id=fit.gene_id, beta=fit.beta, residual_variance=fit.variance,
                variance_factor=variance_factor, posterior_variance=posterior, standard_error=se,
                moderated_t=moderated_t, p_value=p_value, q_value=1.,
                ci_low=ci_low, ci_high=ci_high))
        adjusted = bh_adjust({row.gene_id: row.p_value for row in statistics})
        q_values = {row.gene_id: row.q_value for row in adjusted.adjusted}
        genes = tuple(GeneStatistics.model_validate(
            row.model_dump() | {"q_value": q_values[row.gene_id]}) for row in statistics)
        return DEResult(plan_sha256=config.plan.plan_sha256, genes=genes,
                        exclusions=tuple(exclusions),
                        input_gene_count=len(config.gene_ids), family_size=adjusted.family_size,
                        design_columns=design.columns, dropped_covariates=design.dropped,
                        residual_df=df, total_df=total_df, prior=prior)
