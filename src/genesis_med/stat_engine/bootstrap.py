"""D-06 subject-cluster sign stability; this B is not limma's log-odds statistic."""

from hashlib import sha256
from math import isfinite
from typing import Annotated, Final, Literal, Self

import numpy as np
from numpy.typing import NDArray
from pydantic import Field, model_validator

from genesis_med.schemas import DomainModel
from genesis_med.schemas.models import SHA256, Identifier, Probability

from .limma import _design
from .protocol import DEConfig, GeneExclusion, StatisticalInputError

BOOTSTRAP_DRAWS: Final = 200


class BootstrapConfig(DomainModel):
    """Subject IDs align with DE sample order; one subject cannot cross contrast groups."""

    de: DEConfig
    task_id: Identifier
    subject_ids: tuple[Identifier, ...]

    @model_validator(mode="after")
    def check_clusters(self) -> Self:
        if len(self.subject_ids) != len(self.de.disease):
            raise StatisticalInputError("subject-count-mismatch")
        groups: dict[str, float] = {}
        for subject, group in zip(self.subject_ids, self.de.disease, strict=True):
            if subject in groups and groups[subject] != group:
                raise StatisticalInputError("subject-crosses-groups", subject)
            groups[subject] = group
        return self


class BootstrapDraw(DomainModel):
    sample_indices: tuple[int, ...]
    coefficients: tuple[float | None, ...]
    failure: Literal["rank-deficient", "ols-failed"] | None = None


class BootstrapGene(DomainModel):
    gene_id: Identifier
    beta: float
    matches: Annotated[int, Field(ge=0, le=200)]
    failed_draws: Annotated[int, Field(ge=0, le=200)]
    b: Probability


class BootstrapResult(DomainModel):
    plan_sha256: SHA256
    task_id: Identifier
    seed_sha256: SHA256
    denominator: Literal[200] = BOOTSTRAP_DRAWS
    design_columns: tuple[str, ...]
    dropped_covariates: tuple[str, ...]
    genes: tuple[BootstrapGene, ...]
    exclusions: tuple[GeneExclusion, ...]
    draws: Annotated[tuple[BootstrapDraw, ...], Field(min_length=200, max_length=200)]


def _ols(matrix: NDArray[np.float64], expression: NDArray[np.float64]
         ) -> tuple[float | None, ...]:
    try:
        with np.errstate(over="ignore", invalid="ignore"):
            coefficients, _, rank, _ = np.linalg.lstsq(matrix, expression, rcond=None)
    except np.linalg.LinAlgError as error:
        raise StatisticalInputError("ols-failed") from error
    if rank != matrix.shape[1] or matrix.shape[0] <= matrix.shape[1]:
        raise StatisticalInputError("rank-deficient")
    return tuple(float(value) if isfinite(float(value)) else None for value in coefficients[1])


def cluster_bootstrap(config: BootstrapConfig) -> BootstrapResult:
    """Fit 200 actual OLS resamples, keeping the original stat.v1 estimable design fixed.

    Seed bytes are UTF-8(plan_sha256 + task_id + "bootstrap"), without separators;
    the entire SHA-256 digest is a big-endian RNG integer. Groups are 0 then 1,
    subjects sorted lexically, and every selected subject contributes all its rows.
    """
    config = BootstrapConfig.model_validate(config)
    de = config.de
    design = _design(de)
    clusters = []
    for group in (0., 1.):
        subjects = sorted({subject for subject, disease in zip(
            config.subject_ids, de.disease, strict=True) if disease == group})
        clusters.append(tuple(tuple(i for i, subject in enumerate(config.subject_ids)
                                    if subject == selected) for selected in subjects))
    seed = sha256((de.plan.plan_sha256 + config.task_id + "bootstrap").encode("utf-8")).hexdigest()
    rng = np.random.default_rng(int(seed, 16))
    exclusions = []
    finite = []
    for gene, row in zip(de.gene_ids, de.expression, strict=True):
        if all(isfinite(value) for value in row):
            finite.append((gene, row))
        else:
            exclusions.append(GeneExclusion(gene_id=gene, reason="nonfinite-expression"))
    expression = np.array([row for _, row in finite], dtype=np.float64).reshape(
        len(finite), len(de.disease)).T
    original = _ols(design.matrix, expression)
    retained = [i for i, beta in enumerate(original) if beta is not None]
    for i, beta in enumerate(original):
        if beta is None:
            exclusions.append(GeneExclusion(gene_id=finite[i][0], reason="nonfinite-ols"))
    expression = expression[:, retained]
    references = tuple(beta for beta in original if beta is not None)
    draws = []
    for _ in range(BOOTSTRAP_DRAWS):
        indices = tuple(i for group in clusters
                        for selected in rng.integers(0, len(group), size=len(group))
                        for i in group[int(selected)])
        try:
            coefficients = _ols(design.matrix[list(indices)], expression[list(indices)])
        except StatisticalInputError as error:
            match error.code:
                case "rank-deficient":
                    failure: Literal["rank-deficient", "ols-failed"] = "rank-deficient"
                case "ols-failed":
                    failure = "ols-failed"
                case _:
                    raise
            draws.append(BootstrapDraw(sample_indices=indices,
                                       coefficients=(None,) * len(references), failure=failure))
        else:
            draws.append(BootstrapDraw(sample_indices=indices, coefficients=coefficients))
    genes = []
    for column, (index, beta) in enumerate(zip(retained, references, strict=True)):
        values = tuple(draw.coefficients[column] for draw in draws)
        matches = sum(value is not None and ((value > 0.) - (value < 0.))
                      == ((beta > 0.) - (beta < 0.)) for value in values)
        genes.append(BootstrapGene(gene_id=finite[index][0], beta=beta, matches=matches,
                                   failed_draws=sum(value is None for value in values),
                                   b=matches / BOOTSTRAP_DRAWS))
    return BootstrapResult(plan_sha256=de.plan.plan_sha256, task_id=config.task_id,
                           seed_sha256=seed, design_columns=design.columns,
                           dropped_covariates=design.dropped, genes=tuple(genes),
                           exclusions=tuple(exclusions), draws=tuple(draws))
