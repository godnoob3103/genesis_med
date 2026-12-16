from datetime import datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self, assert_never

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .hashes import artifact_digest, scientific_digest, validate_digest

type Identifier = Annotated[str, Field(min_length=1, pattern=r"\S")]
type SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type Probability = Annotated[float, Field(ge=0.0, le=1.0)]
type Count = Annotated[int, Field(ge=0)]
type Seed = Annotated[int, Field(ge=0, le=2**32 - 1)]
type Arm = Literal["A", "B", "C", "D"]
type Scalar = str | float | bool


class DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False,
                              validate_default=True, revalidate_instances="always")


class _Artifact(DomainModel):
    _digest_field: ClassVar[str]

    @model_validator(mode="after")
    def seal(self) -> Self:
        self._check_artifact()
        return self._seal_digest()

    def _check_artifact(self) -> None:
        return None

    def _seal_digest(self) -> Self:
        expected = artifact_digest(self.model_dump(mode="json"), self._digest_field)
        object.__setattr__(self, self._digest_field,
                           validate_digest(getattr(self, self._digest_field), expected))
        return self


class Contrast(DomainModel):
    case: Identifier
    control: Identifier

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if self.case == self.control:
            raise ValueError("distinct-groups-required")
        return self


class ResearchPlan(DomainModel):
    scope_id: SHA256 | None = None
    question: Identifier
    contrast: Contrast
    covariates: tuple[Identifier, ...] = ()
    method_version: Identifier = "smyth2004-nonrobust-moment"
    q_threshold: Annotated[float, Field(gt=0.0, le=1.0)] = 0.05
    effect_threshold: Annotated[float, Field(ge=0.0)] = 0.5
    gene_set_version: Identifier
    plan_sha256: SHA256 = Field(default="", validate_default=False)

    @model_validator(mode="after")
    def seal(self) -> Self:
        if len(set(self.covariates)) != len(self.covariates):
            raise ValueError("duplicate-covariate")
        object.__setattr__(self, "plan_sha256", validate_digest(
            self.plan_sha256, scientific_digest(self.model_dump(mode="json"))))
        return self


class ScopeEnvelope(DomainModel):
    task_id: Identifier
    snapshot_sha: SHA256
    arm: Arm
    seed: Seed
    plan_sha256: SHA256


class ArtifactRef(DomainModel):
    path: Identifier
    sha256: SHA256


class RetrievalProvenance(DomainModel):
    source: Literal["pubmed", "doi", "geo", "synthetic", "tool"]
    identifier: Identifier
    retrieved_at: datetime
    url: Identifier | None = None
    resource_sha256: SHA256 | None = None

    @model_validator(mode="after")
    def timestamp(self) -> Self:
        if self.retrieved_at.utcoffset() is None:
            raise ValueError("timezone-required")
        return self


class CovariateValue(DomainModel):
    name: Identifier
    value: Scalar | None


class SampleRecord(DomainModel):
    sample_id: Identifier
    subject_id: Identifier
    group: Identifier
    age: Annotated[float, Field(ge=0.0)] | None = None
    sex: Identifier | None = None
    treatment: Identifier | None = None
    smoking: Identifier | None = None
    batch: Identifier | None = None
    baseline: bool = True
    covariates: tuple[CovariateValue, ...] = ()


class Exclusion(DomainModel):
    sample_id: Identifier
    reason: Identifier


class CohortManifest(_Artifact):
    _digest_field = "manifest_sha256"
    task_id: Identifier
    accession: Identifier | None = None
    tissue: Identifier
    phenotype: Identifier
    platform: Identifier
    samples: Annotated[tuple[SampleRecord, ...], Field(min_length=1)]
    covariates: tuple[Identifier, ...] = ()
    matrix: ArtifactRef
    annotation: ArtifactRef | None = None
    download: RetrievalProvenance | None = None
    exclusions: tuple[Exclusion, ...] = ()
    normalization: Identifier = "unprocessed"
    baseline_selection: Identifier = "all-samples"
    audit_sha256: SHA256 | None = None
    manifest_sha256: SHA256 = Field(default="", validate_default=False)

    def _check_artifact(self) -> None:
        if len({sample.sample_id for sample in self.samples}) != len(self.samples):
            raise ValueError("duplicate-sample")


class AuditVerdict(_Artifact):
    _digest_field = "audit_sha256"
    task_id: Identifier
    risk_flags: tuple[Identifier, ...] = ()
    independence: Literal["verified", "unverified"] = "verified"
    limited_conclusion: bool = False
    reasons: tuple[Identifier, ...] = ()
    audit_sha256: SHA256 = Field(default="", validate_default=False)

    def _check_artifact(self) -> None:
        if (self.risk_flags or self.independence == "unverified" or self.limited_conclusion
                ) and not self.reasons:
            raise ValueError("reasons-required")


class Candidate(DomainModel):
    gene_id: Identifier
    s: Annotated[float, Field(ge=-1.0, le=1.0)]
    e: Probability
    b: Probability
    r: Probability
    p: Probability
    direction: Literal["up", "down"]
    log2fc: float
    moderated_t: float
    p_value: Probability
    q_value: Probability
    ci_low: float
    ci_high: float

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if not self.ci_low <= self.log2fc <= self.ci_high:
            raise ValueError("invalid-confidence-interval")
        match self.direction:
            case "up":
                sign = 1
            case "down":
                sign = -1
            case _:
                assert_never(self.direction)
        if sign * self.log2fc <= 0:
            raise ValueError("direction-effect-mismatch")
        return self


class RegistryLockedError(ValueError):
    pass


class CandidateRegistry(_Artifact):
    _digest_field = "registry_sha256"
    scope_id: SHA256
    plan_sha256: SHA256
    candidates: Annotated[tuple[Candidate, ...], Field(max_length=10)] = ()
    locked: bool = False
    registry_sha256: SHA256 = Field(default="", validate_default=False)

    def _check_artifact(self) -> None:
        if len({candidate.gene_id for candidate in self.candidates}) != len(self.candidates):
            raise ValueError("duplicate-gene")

    def lock(self) -> Self:
        if self.locked:
            return self
        return type(self).model_validate(self.model_dump(exclude={"registry_sha256"}) |
                                        {"locked": True})

    def with_candidates(self, candidates: tuple[Candidate, ...]) -> Self:
        if self.locked:
            raise RegistryLockedError("registry-locked")
        return type(self).model_validate(self.model_dump(exclude={"registry_sha256"}) |
                                        {"candidates": candidates})


class EvidenceItem(_Artifact):
    _digest_field = "evidence_sha256"
    evidence_id: Identifier
    tool_run_id: Identifier
    provenance: RetrievalProvenance
    content: Identifier
    verified: bool = False
    flags: tuple[Identifier, ...] = ()
    evidence_sha256: SHA256 = Field(default="", validate_default=False)


class ClaimSlot(DomainModel):
    name: Identifier
    value: Scalar
    evidence_id: Identifier
    artifact_field: Identifier


class GroundedClaim(_Artifact):
    _digest_field = "claim_sha256"
    claim_id: Identifier
    template_id: Identifier
    slots: tuple[ClaimSlot, ...]
    gene_ids: tuple[Identifier, ...] = ()
    claim_sha256: SHA256 = Field(default="", validate_default=False)


class ValidationReason(DomainModel):
    code: Identifier
    message: Identifier
    artifact_field: Identifier | None = None
    expected: Scalar | None = None
    observed: Scalar | None = None


class ClaimCheck(_Artifact):
    _digest_field = "check_sha256"
    claim_id: Identifier
    accepted: bool
    evidence_ids: tuple[Identifier, ...] = ()
    reasons: tuple[ValidationReason, ...] = ()
    check_sha256: SHA256 = Field(default="", validate_default=False)

    def _check_artifact(self) -> None:
        if not self.accepted and not self.reasons:
            raise ValueError("reasons-required")


class ReleaseDecision(_Artifact):
    _digest_field = "release_sha256"
    run_id: Identifier
    allowed: bool
    checks: tuple[ClaimCheck, ...] = ()
    reasons: tuple[ValidationReason, ...] = ()
    release_sha256: SHA256 = Field(default="", validate_default=False)

    def _check_artifact(self) -> None:
        if self.allowed and any(not check.accepted for check in self.checks):
            raise ValueError("rejected-claim")
        if not self.allowed and not self.reasons:
            raise ValueError("reasons-required")


class RunBudget(DomainModel):
    max_tokens: Count
    max_tool_calls: Count
    timeout_seconds: Annotated[float, Field(gt=0.0)]
    seed: Seed


class Phase(StrEnum):
    AUTHORIZE = "01 AUTHORIZE"
    RETRIEVE = "02 RETRIEVE"
    AUDIT_DATA = "03 AUDIT DATA"
    PLAN = "04 PLAN"
    DISCOVER = "05 DISCOVER"
    CHALLENGE = "06 CHALLENGE"
    LOCK = "07 LOCK"
    REPLICATE = "08 REPLICATE"
    REPORT = "09 REPORT"


class WorkflowStatus(StrEnum):
    ACTIVE = "active"
    WAITING = "waiting"
    REJECTED = "rejected"
    HALTED = "halted"
    FAILED = "failed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class WorkflowState(DomainModel):
    run_id: Identifier
    phase: Phase = Phase.AUTHORIZE
    status: WorkflowStatus = WorkflowStatus.ACTIVE
    version: Count = 0
    registry: CandidateRegistry | None = None
    reason: Identifier | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.phase >= Phase.LOCK and (self.registry is None or not self.registry.locked):
            raise ValueError("locked-registry-required")
        if self.status is WorkflowStatus.COMPLETED and self.phase is not Phase.REPORT:
            raise ValueError("report-before-completion-required")
        if self.status not in (WorkflowStatus.ACTIVE, WorkflowStatus.COMPLETED) and not self.reason:
            raise ValueError("reasons-required")
        return self


class TransitionEvent(DomainModel):
    run_id: Identifier
    expected_version: Count
    phase: Phase
    status: WorkflowStatus = WorkflowStatus.ACTIVE
    registry: CandidateRegistry | None = None
    reason: Identifier | None = None

    @model_validator(mode="after")
    def explained(self) -> Self:
        if self.status not in (WorkflowStatus.ACTIVE, WorkflowStatus.COMPLETED) and not self.reason:
            raise ValueError("reasons-required")
        return self
