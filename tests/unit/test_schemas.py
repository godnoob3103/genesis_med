import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from genesis_med.schemas import (
    ArtifactRef,
    AuditVerdict,
    Candidate,
    CandidateRegistry,
    ClaimCheck,
    ClaimSlot,
    CohortManifest,
    Contrast,
    EvidenceItem,
    GroundedClaim,
    RegistryLockedError,
    ReleaseDecision,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    SampleRecord,
    ValidationReason,
)


def candidate(gene: str = "IL13") -> Candidate:
    return Candidate(gene_id=gene, s=0.8, e=0.8, b=1.0, r=0.5, p=0.0, direction="up",
                     log2fc=0.8, moderated_t=4.0, p_value=0.001, q_value=0.01,
                     ci_low=0.4, ci_high=1.2)


def manifest() -> CohortManifest:
    return CohortManifest(task_id="dev-example", tissue="airway", phenotype="asthma",
                          platform="synthetic.v1", samples=(
                              SampleRecord(sample_id="s1", subject_id="u1", group="asthma"),
                              SampleRecord(sample_id="s2", subject_id="u1", group="control")),
                          matrix=ArtifactRef(path="data/synthetic/example.json", sha256="a" * 64))


def test_manifest_roundtrip_allows_duplicate_subject_for_auditor() -> None:
    cohort = manifest()
    assert CohortManifest.model_validate_json(cohort.model_dump_json()) == cohort
    assert cohort.samples[0].subject_id == cohort.samples[1].subject_id
    assert cohort.samples[0].sample_id != cohort.samples[1].sample_id


@pytest.mark.parametrize("extra", ["oracle", "seed", "task_type", "true_de_genes"])
def test_agent_manifest_forbids_oracle_metadata(extra: str) -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        CohortManifest.model_validate_json(json.dumps(manifest().model_dump(mode="json") |
                                                     {extra: "must-not-leak"}))


@pytest.mark.parametrize(("field", "value"), [("tissue", " "), ("samples", []),
                                             ("matrix", {"path": "matrix", "sha256": "bad"})])
def test_manifest_rejects_malformed_inputs(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        CohortManifest.model_validate_json(json.dumps(manifest().model_dump(mode="json") |
                                                     {field: value}))


def test_manifest_rejects_duplicate_sample_ids_and_stale_content_hash() -> None:
    payload = manifest().model_dump(mode="json")
    with pytest.raises(ValidationError, match="duplicate-sample"):
        CohortManifest.model_validate_json(json.dumps(payload | {"samples": [payload["samples"][0]]
                                                                                       * 2}))
    with pytest.raises(ValidationError, match="digest-mismatch"):
        CohortManifest.model_validate_json(json.dumps(payload | {"tissue": "blood"}))


def test_registry_cap_uniqueness_deep_immutability_and_lock() -> None:
    registry = CandidateRegistry(scope_id="a" * 64, plan_sha256="b" * 64,
                                 candidates=(candidate(),))
    assert CandidateRegistry.model_validate_json(registry.model_dump_json()) == registry
    with pytest.raises(ValidationError, match="duplicate-gene"):
        CandidateRegistry(scope_id="a" * 64, plan_sha256="b" * 64,
                          candidates=(candidate(), candidate()))
    with pytest.raises(ValidationError):
        CandidateRegistry(scope_id="a" * 64, plan_sha256="b" * 64,
                          candidates=tuple(candidate(f"gene-{i}") for i in range(11)))
    with pytest.raises(ValidationError, match="frozen_instance"):
        registry.candidates[0].log2fc = 9.0
    locked = registry.lock()
    assert locked.locked and locked.lock() == locked
    assert locked.registry_sha256 != registry.registry_sha256
    with pytest.raises(RegistryLockedError):
        locked.with_candidates(())
    assert registry.with_candidates(()).candidates == ()


@pytest.mark.parametrize(("field", "value"), [("s", float("nan")), ("e", 1.1), ("b", -0.1),
                                             ("q_value", 2.0), ("ci_low", 1.5),
                                             ("direction", "down"), ("log2fc", 0.0)])
def test_candidate_rejects_invalid_score_statistics_or_direction(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Candidate.model_validate_json(json.dumps(
            candidate().model_dump(mode="json") | {field: value}))


def test_stale_registry_digest_rejects_even_valid_candidate_edit() -> None:
    registry = CandidateRegistry(scope_id="a" * 64, plan_sha256="b" * 64,
                                 candidates=(candidate(),))
    with pytest.raises(ValidationError, match="digest-mismatch"):
        CandidateRegistry.model_validate_json(json.dumps(registry.model_dump(mode="json") |
                                                         {"candidates": []}))


def test_audit_requires_reasons_for_limited_or_unverified_verdict() -> None:
    audit = AuditVerdict(task_id="example", risk_flags=("duplicate-subject",),
                         independence="unverified", limited_conclusion=True,
                         reasons=("Subject IDs overlap",))
    assert AuditVerdict.model_validate_json(audit.model_dump_json()) == audit
    with pytest.raises(ValidationError, match="reasons-required"):
        AuditVerdict(task_id="example", independence="unverified")


def test_evidence_grounded_claim_check_and_release_metadata_roundtrip() -> None:
    provenance = RetrievalProvenance(source="pubmed", identifier="12345",
                                     retrieved_at=datetime(2026, 12, 7, tzinfo=UTC))
    evidence = EvidenceItem(evidence_id="e1", tool_run_id="tool1", provenance=provenance,
                            content="Retrieved IL13 abstract", verified=True)
    claim = GroundedClaim(claim_id="c1", template_id="gene-effect.v1", slots=(
        ClaimSlot(name="log2fc", value=0.8, evidence_id="e1", artifact_field="genes.IL13.log2fc"),),
        gene_ids=("IL13",))
    check = ClaimCheck(claim_id="c1", accepted=True, evidence_ids=("e1",))
    release = ReleaseDecision(run_id="r1", allowed=True, checks=(check,))
    for model in (evidence, claim, check, release):
        assert type(model).model_validate_json(model.model_dump_json()) == model
    reason = ValidationReason(code="numeric-mismatch", message="Value differs",
                               artifact_field="genes.IL13.log2fc", expected=0.8, observed=9.0)
    rejected = ClaimCheck(claim_id="c1", accepted=False, reasons=(reason,))
    with pytest.raises(ValidationError, match="rejected-claim"):
        ReleaseDecision(run_id="r1", allowed=True, checks=(rejected,))
    with pytest.raises(ValidationError, match="reasons-required"):
        ClaimCheck(claim_id="c1", accepted=False)
    with pytest.raises(ValidationError, match="timezone-required"):
        RetrievalProvenance(source="pubmed", identifier="12345", retrieved_at=datetime(2026, 12, 7))


@pytest.mark.parametrize(("model", "field", "value"), [
    (AuditVerdict(task_id="original"), "task_id", "changed"),
    (EvidenceItem(evidence_id="e1", tool_run_id="t1", content="Original",
                  provenance=RetrievalProvenance(source="tool", identifier="t1",
                      retrieved_at=datetime(2026, 12, 7, tzinfo=UTC))), "content", "Changed"),
    (GroundedClaim(claim_id="c1", template_id="v1", slots=()), "template_id", "v2"),
    (ClaimCheck(claim_id="c1", accepted=True), "claim_id", "c2"),
    (ReleaseDecision(run_id="r1", allowed=True), "run_id", "r2"),
])
def test_all_supporting_artifacts_reject_stale_supplied_digest(
    model: AuditVerdict | EvidenceItem | GroundedClaim | ClaimCheck | ReleaseDecision,
    field: str,
    value: str,
) -> None:
    with pytest.raises(ValidationError, match="digest-mismatch"):
        type(model).model_validate_json(json.dumps(model.model_dump(mode="json") | {field: value}))


@pytest.mark.parametrize(("field", "value"), [("max_tokens", -1), ("max_tool_calls", "10"),
                                             ("timeout_seconds", float("inf")),
                                             ("seed", True), ("seed", 2**32)])
def test_budget_has_strict_finite_nonnegative_limits(field: str, value: object) -> None:
    payload = {"max_tokens": 100, "max_tool_calls": 5, "timeout_seconds": 30.0, "seed": 17}
    with pytest.raises(ValidationError):
        RunBudget.model_validate_json(json.dumps(payload | {field: value}))


def test_plan_rejects_nan_and_duplicate_or_ambiguous_design() -> None:
    with pytest.raises(ValidationError):
        ResearchPlan(question="Question", contrast=Contrast(case="case", control="control"),
                     gene_set_version="v1", q_threshold=float("nan"))
    with pytest.raises(ValidationError, match="distinct-groups"):
        Contrast(case="same", control="same")
    with pytest.raises(ValidationError, match="duplicate-covariate"):
        ResearchPlan(question="Question", contrast=Contrast(case="case", control="control"),
                     gene_set_version="v1", covariates=("age", "age"))
