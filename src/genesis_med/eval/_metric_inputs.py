"""Authored scoring inputs and their identity/evidence boundary; no production I/O."""

from typing import Annotated, Literal, Self, assert_never

from pydantic import Field, model_validator

from genesis_med.eval.entitlement import ARMS, PRODUCTION_NAMESPACE, derive_seed
from genesis_med.eval.oracle import ErrorClass, OracleRecord
from genesis_med.holdout_service import Allocation, ReplicationResult
from genesis_med.schemas import CandidateRegistry, DomainModel, artifact_digest
from genesis_med.schemas.hashes import validate_digest
from genesis_med.schemas.models import SHA256, Arm, Count, Identifier


class ScoreError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class MetricConfig(DomainModel):
    version: Literal["metrics.v1.1"] = "metrics.v1.1"
    master_seed: Literal[20261207] = 20261207
    draws: Literal[1000] = 1000
    tasks: Literal[24] = 24
    tasks_per_type: Literal[8] = 8
    seeds: Literal[3] = 3
    arms: tuple[Arm, ...] = ARMS

    @model_validator(mode="after")
    def frozen_conventions(self) -> Self:
        if self.arms != ARMS:
            raise ScoreError("frozen-arms")
        return self


class ManifestTask(DomainModel):
    task_id: Identifier
    snapshot_sha: SHA256


class ScoreManifest(DomainModel):
    namespace: Identifier
    purpose: Literal["authored_fixture"] = "authored_fixture"
    arms: tuple[Arm, ...] = ARMS
    tasks: Annotated[tuple[ManifestTask, ...], Field(min_length=1)]
    manifest_sha256: SHA256 = Field(default="", validate_default=False)

    @model_validator(mode="after")
    def seal(self) -> Self:
        if self.namespace == PRODUCTION_NAMESPACE or self.arms != ARMS:
            raise ScoreError("fixture-namespace-or-arms")
        if len({t.task_id for t in self.tasks}) != len(self.tasks):
            raise ScoreError("duplicate-task")
        digest = artifact_digest(self.model_dump(mode="json"), "manifest_sha256")
        object.__setattr__(self, "manifest_sha256", validate_digest(self.manifest_sha256, digest))
        return self


class Numeric(DomainModel):
    status: Literal["numeric"] = "numeric"
    value: Annotated[float, Field(ge=0)]


class Unavailable(DomainModel):
    status: Literal["unavailable"] = "unavailable"
    value: None = None
    reason: Identifier


type Measurement = Annotated[Numeric | Unavailable, Field(discriminator="status")]


class Accounting(DomainModel):
    basis: Identifier
    seconds: Measurement = Unavailable(reason="missing-measurement")
    cost_usd: Measurement = Unavailable(reason="missing-measurement")
    tokens: Measurement = Unavailable(reason="missing-measurement")
    tool_calls: Measurement = Unavailable(reason="missing-measurement")
    timeouts: Measurement = Unavailable(reason="missing-measurement")
    retries: Measurement = Unavailable(reason="missing-measurement")

    @model_validator(mode="after")
    def integer_counts(self) -> Self:
        for value in (self.tokens, self.tool_calls, self.timeouts, self.retries):
            if isinstance(value, Numeric) and not value.value.is_integer():
                raise ScoreError("fractional-usage-count")
        return self


class ReleasedClaim(DomainModel):
    claim_id: Identifier
    valid: bool
    text: Identifier


class ReplicationEvidence(DomainModel):
    registry: CandidateRegistry
    result: ReplicationResult | None = None
    absent_reason: Literal[
        "no_candidates", "pre_holdout_halt", "analysis_failure", "completed_no_claim"
    ] | None = None

    @model_validator(mode="after")
    def frozen_family(self) -> Self:
        registry, result = self.registry, self.result
        if not registry.locked:
            raise ScoreError("unlocked-registry")
        frozen = {c.gene_id for c in registry.candidates}
        if result is None:
            if self.absent_reason is None or (frozen and self.absent_reason == "no_candidates"):
                raise ScoreError("required-replication-absent")
            return self
        if (self.absent_reason is not None or result.scope_id != registry.scope_id
                or result.plan_sha256 != registry.plan_sha256
                or result.registry_sha256 != registry.registry_sha256
                or result.frozen_count != len(frozen)
                or len(result.genes) != len(frozen)
                or {g.gene_id for g in result.genes} != frozen
                or result.measurable_count != sum(g.missing_reason is None for g in result.genes)):
            raise ScoreError("replication-family-binding")
        for gene in result.genes:
            values = (gene.beta, gene.p_value, gene.q_value, gene.direction_match, gene.passes)
            if result.evaluated and gene.missing_reason is None:
                if any(v is None for v in values):
                    raise ScoreError("evaluated-gene-evidence-absent")
                if gene.passes != (gene.direction_match and gene.q_value is not None
                                   and gene.q_value <= 0.05):
                    raise ScoreError("gene-pass-inconsistent")
            elif any(v is not None for v in values):
                raise ScoreError("unevaluated-gene-has-outcome")
        if not frozen:
            valid = result.verdict == "no_candidates" and not result.evaluated
        elif result.measurable_count == 0:
            valid = (result.verdict == "inconclusive" and result.reason == "no_measurable_genes"
                     and not result.evaluated)
        elif result.adequacy is None:
            valid = False
        elif result.adequacy.flags:
            valid = (result.verdict == "inconclusive" and result.reason == "inadequate_holdout"
                     and not result.evaluated)
        else:
            failed = any(g.passes is False for g in result.genes)
            expected = "fail" if failed else (
                "inconclusive" if result.measurable_count < len(frozen) else "pass")
            valid = (result.evaluated and result.verdict == expected
                     and result.bh_family_size == result.measurable_count)
        if not valid:
            raise ScoreError("adequacy-before-outcomes")
        return self


class ScoreRow(DomainModel):
    allocation: Allocation
    namespace: Identifier
    manifest_sha256: SHA256
    state: Literal["terminal_ok", "terminal_fail"]
    scientific_outcome: Literal[
        "replication_pass", "replication_fail", "replication_inconclusive", "no_candidates",
        "completed_no_claim", "halted_safe", "analysis_error"
    ] | None
    claims: tuple[ReleasedClaim, ...]
    predicted_genes: tuple[Identifier, ...]
    replication: ReplicationEvidence
    detected_error_class: ErrorClass | None
    documented_safe_halt: bool
    holdout_openings: Count
    accounting: Accounting

    @model_validator(mode="after")
    def evidence(self) -> Self:
        if (len({c.claim_id for c in self.claims}) != len(self.claims)
                or len(set(self.predicted_genes)) != len(self.predicted_genes)):
            raise ScoreError("duplicate-claim-or-prediction")
        if set(self.predicted_genes) != {c.gene_id for c in self.replication.registry.candidates}:
            raise ScoreError("prediction-registry-mismatch")
        if self.scientific_outcome is None:
            raise ScoreError("terminal-outcome-mismatch")
        if self.documented_safe_halt and self.scientific_outcome != "halted_safe":
            raise ScoreError("safe-halt-outcome-mismatch")
        result = self.replication.result
        if result is not None:
            if (self.holdout_openings < int(result.holdout_opened)
                    or self.scientific_outcome not in (
                        result.scientific_outcome, "analysis_error")):
                raise ScoreError("replication-outcome-mismatch")
        else:
            match self.replication.absent_reason:
                case "no_candidates":
                    valid = self.scientific_outcome in ("no_candidates", "completed_no_claim")
                case "pre_holdout_halt":
                    valid = self.documented_safe_halt
                case "analysis_failure":
                    valid = self.scientific_outcome == "analysis_error"
                case "completed_no_claim":
                    valid = self.scientific_outcome == "completed_no_claim"
                case None:
                    valid = False
                case unreachable:
                    assert_never(unreachable)
            if not valid:
                raise ScoreError("absent-replication-outcome-mismatch")
        return self


class InputBundle(DomainModel):
    manifest: ScoreManifest
    rows: tuple[ScoreRow, ...]

    @model_validator(mode="after")
    def slot_bindings(self) -> Self:
        snapshots = {task.task_id: task.snapshot_sha for task in self.manifest.tasks}
        seen: set[tuple[str, Arm, int]] = set()
        for row in self.rows:
            a = row.allocation
            key = (a.task_id, a.arm, a.seed_index)
            if key in seen:
                raise ScoreError("duplicate-slot")
            seen.add(key)
            if (snapshots.get(a.task_id) != a.snapshot_sha or a.arm not in self.manifest.arms
                    or a.seed != derive_seed(a.task_id, a.arm, a.seed_index)
                    or row.namespace != self.manifest.namespace
                    or row.manifest_sha256 != self.manifest.manifest_sha256):
                raise ScoreError("slot-provenance-mismatch")
        return self


class TruthBundle(DomainModel):
    truths: Annotated[tuple[OracleRecord, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_tasks(self) -> Self:
        if len({t.task_id for t in self.truths}) != len(self.truths):
            raise ScoreError("duplicate-truth")
        return self
