from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self, assert_never

from pydantic import Field, model_validator

from genesis_med.schemas import (
    CandidateRegistry,
    DomainModel,
    ResearchPlan,
    ScopeEnvelope,
    artifact_digest,
)
from genesis_med.schemas.hashes import validate_digest
from genesis_med.schemas.models import SHA256, Arm, Count, Identifier, Probability, Seed


class Allocation(DomainModel):
    task_id: Identifier
    snapshot_sha: SHA256
    arm: Arm
    seed: Seed
    seed_index: Annotated[int, Field(ge=0, le=2)]


class ServiceConfig(DomainModel):
    database_path: Path
    corpus_root: Path
    namespace: Identifier
    allocations: Annotated[tuple[Allocation, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_allocations(self) -> Self:
        for field in ("seed", "seed_index"):
            keys = [(a.task_id, a.snapshot_sha, a.arm, getattr(a, field)) for a in self.allocations]
            if len(keys) != len(set(keys)):
                raise ConfigurationError("duplicate-allocation")
        for protected in ("data/holdout_locked", "data/synthetic", "oracle"):
            protected_path = (self.corpus_root / protected).resolve()
            if self.database_path.resolve().is_relative_to(protected_path):
                raise ConfigurationError("database-in-protected-input")
        return self


class ConfigurationError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class BindingRequest(DomainModel):
    plan: ResearchPlan
    envelope: ScopeEnvelope
    registry: CandidateRegistry

    @property
    def scope_id(self) -> str:
        return self.registry.scope_id


class ScopeState(StrEnum):
    RESERVED = "reserved"
    RUNNING = "running"
    TERMINAL_OK = "terminal_ok"
    TERMINAL_FAIL = "terminal_fail"
    INDETERMINATE = "indeterminate"


class Adequacy(DomainModel):
    n_case: Count
    n_control: Count
    measurable_fraction: Probability
    platform_overlap: Probability
    flags: tuple[Identifier, ...] = ()


class ReplicationGene(DomainModel):
    gene_id: Identifier
    missing_reason: Identifier | None = None
    beta: float | None = None
    p_value: Probability | None = None
    q_value: Probability | None = None
    direction_match: bool | None = None
    passes: bool | None = None


class SampleExclusion(DomainModel):
    sample_id: Identifier
    reason: Identifier


class ReplicationResult(DomainModel):
    protocol_version: Literal["holdout.v1.1"] = "holdout.v1.1"
    method_version: Literal["smyth2004-nonrobust-moment"] = "smyth2004-nonrobust-moment"
    scope_id: SHA256
    plan_sha256: SHA256
    registry_sha256: SHA256
    verdict: Literal["pass", "fail", "inconclusive", "no_candidates"]
    reason: Identifier
    frozen_count: Count
    measurable_count: Count
    bh_family_size: Count = 0
    evaluated: bool = False
    holdout_opened: bool = False
    adequacy: Adequacy | None = None
    genes: tuple[ReplicationGene, ...] = ()
    sample_exclusions: tuple[SampleExclusion, ...] = ()
    dropped_covariates: tuple[Identifier, ...] = ()
    protected_hashes_verified: bool = False
    result_sha256: SHA256 = Field(default="", validate_default=False)

    @model_validator(mode="after")
    def seal(self) -> Self:
        expected = artifact_digest(self.model_dump(mode="json"), "result_sha256")
        object.__setattr__(self, "result_sha256", validate_digest(self.result_sha256, expected))
        return self

    @property
    def scientific_outcome(self) -> Literal[
        "replication_pass", "replication_fail", "replication_inconclusive", "no_candidates"
    ]:
        match self.verdict:
            case "pass":
                return "replication_pass"
            case "fail":
                return "replication_fail"
            case "inconclusive":
                return "replication_inconclusive"
            case "no_candidates":
                return "no_candidates"
            case unreachable:
                assert_never(unreachable)


class ScopeRecord(DomainModel):
    allocation: Allocation
    binding: BindingRequest
    state: ScopeState
    result: ReplicationResult | None = None
    interruption_reason: Identifier | None = None


class ErrorBody(DomainModel):
    code: Identifier
    record: ScopeRecord | None = None


class HoldoutError(Exception):
    def __init__(self, status_code: int, body: ErrorBody) -> None:
        self.status_code, self.body = status_code, body
        super().__init__(body.code)


class HealthReport(DomainModel):
    status: Literal["ok"] = "ok"
    pid: int
    identity: Identifier
    identity_id: Identifier
    namespace: Identifier
    allocations: tuple[Allocation, ...]
    read_only: bool
    writable_paths: tuple[str, ...]
    access_check: Literal["os.access(W_OK); advisory; no write attempted"] = (
        "os.access(W_OK); advisory; no write attempted")
    isolation_certified: Literal[False] = False


def empty_result(binding: BindingRequest) -> ReplicationResult:
    return ReplicationResult(scope_id=binding.scope_id, plan_sha256=binding.plan.plan_sha256,
                             registry_sha256=binding.registry.registry_sha256,
                             verdict="no_candidates", reason="no_candidates", frozen_count=0,
                             measurable_count=0)
