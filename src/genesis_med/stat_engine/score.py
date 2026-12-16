"""Fixed score.v1 completeness, penalties, discovery gates and candidate ordering."""

from math import isclose
from pathlib import Path
from typing import Literal, Self

from pydantic import model_validator

from genesis_med.schemas import Candidate, DomainModel
from genesis_med.schemas.models import SHA256, Identifier, Probability

from .bootstrap import BootstrapResult
from .protocol import EFFECT_THRESHOLD, Q_THRESHOLD, DEResult, StatisticalInputError


class Completeness(DomainModel):
    discovery_statistics_complete: bool
    annotation_provenance: bool
    cohort_manifest_audit_hash: bool
    retrieved_literature_evidence: bool
    no_unresolved_duplicate_batch_flag: bool


class Risks(DomainModel):
    batch_fully_confounded: bool = False
    subject_independence_unverified: bool = False
    ambiguous_probe_mapping: bool = False
    gene_missingness: Probability = 0.


class ScoreRules(DomainModel):
    version: Literal["score.v1"]
    effect_weight: float
    bootstrap_weight: float
    completeness_weight: float
    completeness_component: float
    completeness_fields: tuple[str, ...]
    batch_fully_confounded_penalty: float
    subject_independence_unverified_penalty: float
    ambiguous_probe_mapping_penalty: float
    gene_missingness_penalty: float
    gene_missingness_threshold: float
    penalty_cap: float
    q_threshold: float
    effect_threshold: float
    candidate_limit: Literal[10]

    @model_validator(mode="after")
    def fixed_v1(self) -> Self:
        values = (self.effect_weight, self.bootstrap_weight, self.completeness_weight,
                  self.completeness_component, self.batch_fully_confounded_penalty,
                  self.subject_independence_unverified_penalty,
                  self.ambiguous_probe_mapping_penalty, self.gene_missingness_penalty,
                  self.gene_missingness_threshold, self.penalty_cap,
                  self.q_threshold, self.effect_threshold)
        if values != (.5, .3, .2, .2, .5, .3, .2, .2, .05, 1., Q_THRESHOLD, EFFECT_THRESHOLD):
            raise ValueError("unsupported-score-rules")
        if self.completeness_fields != tuple(Completeness.model_fields):
            raise ValueError("unsupported-completeness-fields")
        return self


class ScoreEvidence(DomainModel):
    """Caller attestations of the five D-07 fields and four D-08 risks, not literature strength."""

    gene_id: Identifier
    completeness: Completeness
    risks: Risks = Risks()


class ScoreExclusion(DomainModel):
    gene_id: Identifier
    reason: Literal["nonfinite-expression", "nonfinite-ols", "nonfinite-statistics",
                    "discovery-gate", "bootstrap-unavailable", "candidate-limit"]


class ScoreSelection(DomainModel):
    version: Literal["score.v1"] = "score.v1"
    plan_sha256: SHA256
    candidates: tuple[Candidate, ...]
    exclusions: tuple[ScoreExclusion, ...]
    outcome: Literal["candidates", "no_candidates"]


def load_score_rules(path: Path) -> ScoreRules:
    """Read the pinned JSON subset of YAML without an optional YAML runtime dependency."""
    return ScoreRules.model_validate_json(path.read_text(encoding="utf-8"))


def completeness_score(flags: Completeness, rules: ScoreRules) -> float:
    return rules.completeness_component * sum((
        flags.discovery_statistics_complete, flags.annotation_provenance,
        flags.cohort_manifest_audit_hash, flags.retrieved_literature_evidence,
        flags.no_unresolved_duplicate_batch_flag))


def risk_penalty(risks: Risks, rules: ScoreRules) -> float:
    return min(rules.penalty_cap,
               rules.batch_fully_confounded_penalty * risks.batch_fully_confounded
               + rules.subject_independence_unverified_penalty
               * risks.subject_independence_unverified
               + rules.ambiguous_probe_mapping_penalty * risks.ambiguous_probe_mapping
               + rules.gene_missingness_penalty
               * (risks.gene_missingness >= rules.gene_missingness_threshold))


def score_candidates(statistics: DEResult, bootstrap: BootstrapResult,
                     evidence: tuple[ScoreEvidence, ...], rules: ScoreRules) -> ScoreSelection:
    """Consume stat.v1 and actual bootstrap outputs; retain upstream nonfinite exclusions."""
    statistics = DEResult.model_validate(statistics)
    bootstrap = BootstrapResult.model_validate(bootstrap)
    rules = ScoreRules.model_validate(rules)
    evidence = tuple(ScoreEvidence.model_validate(row) for row in evidence)
    if statistics.plan_sha256 != bootstrap.plan_sha256:
        raise StatisticalInputError("bootstrap-plan-mismatch")
    if (statistics.design_columns != bootstrap.design_columns
            or statistics.dropped_covariates != bootstrap.dropped_covariates):
        raise StatisticalInputError("bootstrap-design-mismatch")
    records = {row.gene_id: row for row in evidence}
    if len(records) != len(evidence):
        raise StatisticalInputError("duplicate-score-evidence")
    if set(records) - {row.gene_id for row in statistics.genes}:
        raise StatisticalInputError("unknown-score-evidence")
    stability = {row.gene_id: row for row in bootstrap.genes}
    exclusions = {ScoreExclusion(gene_id=row.gene_id, reason=row.reason)
                  for row in (*statistics.exclusions, *bootstrap.exclusions)}
    candidates = []
    for row in statistics.genes:
        if not row.discovery:
            exclusions.add(ScoreExclusion(gene_id=row.gene_id, reason="discovery-gate"))
            continue
        if row.gene_id not in stability:
            exclusions.add(ScoreExclusion(gene_id=row.gene_id, reason="bootstrap-unavailable"))
            continue
        fitted = stability[row.gene_id]
        if not isclose(row.beta, fitted.beta, rel_tol=1e-10, abs_tol=1e-12):
            raise StatisticalInputError("bootstrap-effect-mismatch", row.gene_id)
        if row.gene_id not in records:
            raise StatisticalInputError("missing-score-evidence", row.gene_id)
        record = records[row.gene_id]
        effect = min(abs(row.beta), 1.)
        completeness = completeness_score(record.completeness, rules)
        penalty = risk_penalty(record.risks, rules)
        score = (rules.effect_weight * effect + rules.bootstrap_weight * fitted.b
                 + rules.completeness_weight * completeness - penalty)
        candidates.append(Candidate(
            gene_id=row.gene_id, s=score, e=effect, b=fitted.b, r=completeness, p=penalty,
            direction="up" if row.beta > 0. else "down", log2fc=row.beta,
            moderated_t=row.moderated_t, p_value=row.p_value, q_value=row.q_value,
            ci_low=row.ci_low, ci_high=row.ci_high))
    candidates.sort(key=lambda row: (-row.s, row.q_value, -abs(row.log2fc), row.gene_id))
    exclusions.update(ScoreExclusion(gene_id=row.gene_id, reason="candidate-limit")
                      for row in candidates[rules.candidate_limit:])
    selected = tuple(candidates[:rules.candidate_limit])
    return ScoreSelection(plan_sha256=statistics.plan_sha256, candidates=selected,
                          exclusions=tuple(sorted(exclusions, key=lambda row: (
                              row.gene_id, row.reason))),
                          outcome="candidates" if selected else "no_candidates")
