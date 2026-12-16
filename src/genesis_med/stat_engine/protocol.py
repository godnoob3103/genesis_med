"""stat.v1's in-memory input and finite, serializable numerical result contract."""

from typing import Annotated, Final, Literal, Protocol, Self, runtime_checkable

from pydantic import Field, model_validator

from genesis_med.schemas import DomainModel, ResearchPlan

PROTOCOL_VERSION: Final[Literal["stat.v1"]] = "stat.v1"
METHOD_VERSION: Final[Literal["smyth2004-nonrobust-moment"]] = "smyth2004-nonrobust-moment"
DROP_ORDER: Final = ("batch", "smoking", "sex", "age")
PRIOR_DF_CAP: Final = 1e7
Q_THRESHOLD: Final = 0.05
EFFECT_THRESHOLD: Final = 0.5

type ExpressionValue = Annotated[float, Field(allow_inf_nan=True)]


class GeneExclusion(DomainModel):
    gene_id: str
    reason: Literal["nonfinite-expression", "nonfinite-ols", "nonfinite-statistics"]


class StatisticalInputError(Exception):
    def __init__(self, code: str, detail: str = "",
                 exclusions: tuple[GeneExclusion, ...] = ()) -> None:
        self.code = code
        self.detail = detail
        self.exclusions = exclusions
        super().__init__(f"{code}: {detail}" if detail else code)


class CovariateColumn(DomainModel):
    """One pre-encoded numeric covariate in sample order; no implicit categorical encoding."""

    name: str
    values: tuple[float, ...]


class DEConfig(DomainModel):
    """Log2 expression is gene by sample; D=1 is plan.case and D=0 is plan.control."""

    plan: ResearchPlan
    gene_ids: tuple[str, ...]
    expression: tuple[tuple[ExpressionValue, ...], ...]
    disease: tuple[float, ...]
    covariates: tuple[CovariateColumn, ...] = ()

    @model_validator(mode="after")
    def check_design(self) -> Self:
        if not self.gene_ids or any(not gene.strip() for gene in self.gene_ids):
            raise StatisticalInputError("gene-ids-required")
        if len(set(self.gene_ids)) != len(self.gene_ids):
            raise StatisticalInputError("duplicate-gene-id")
        if len(self.expression) != len(self.gene_ids):
            raise StatisticalInputError("gene-count-mismatch")
        if not self.disease or any(len(row) != len(self.disease) for row in self.expression):
            raise StatisticalInputError("sample-count-mismatch")
        if any(value not in (0., 1.) for value in self.disease):
            raise StatisticalInputError("disease-must-be-binary")
        if len(set(self.disease)) != 2:
            raise StatisticalInputError("disease-not-estimable")
        names = tuple(column.name for column in self.covariates)
        if names != self.plan.covariates or len(set(names)) != len(names):
            raise StatisticalInputError("covariate-plan-mismatch")
        if any(name not in DROP_ORDER for name in names):
            raise StatisticalInputError("unsupported-covariate", ",".join(names))
        if any(len(column.values) != len(self.disease) for column in self.covariates):
            raise StatisticalInputError("covariate-sample-count-mismatch")
        if (self.plan.method_version != METHOD_VERSION or self.plan.q_threshold != Q_THRESHOLD
                or self.plan.effect_threshold != EFFECT_THRESHOLD):
            raise StatisticalInputError("unsupported-plan-options")
        return self


class VariancePrior(DomainModel):
    d0: float
    s0_squared: float
    infinite: bool
    positive_gene_count: int
    zero_gene_count: int


class GeneStatistics(DomainModel):
    gene_id: str
    beta: float
    residual_variance: float
    variance_factor: float
    posterior_variance: float
    standard_error: float
    moderated_t: float
    p_value: float
    q_value: float
    ci_low: float
    ci_high: float

    @property
    def discovery(self) -> bool:
        return self.q_value <= Q_THRESHOLD and abs(self.beta) >= EFFECT_THRESHOLD


class DEResult(DomainModel):
    protocol_version: Literal["stat.v1"] = PROTOCOL_VERSION
    method_version: Literal["smyth2004-nonrobust-moment"] = METHOD_VERSION
    plan_sha256: str
    genes: tuple[GeneStatistics, ...]
    exclusions: tuple[GeneExclusion, ...]
    input_gene_count: int
    family_size: int
    design_columns: tuple[str, ...]
    dropped_covariates: tuple[str, ...]
    residual_df: int
    total_df: float
    prior: VariancePrior


@runtime_checkable
class StatisticalRunner(Protocol):
    @property
    def protocol_version(self) -> Literal["stat.v1"]: ...

    def run_de(self, config: DEConfig) -> DEResult: ...
