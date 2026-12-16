from datetime import UTC, datetime
from pathlib import Path

import pytest
from grounding import prepared_evidence

from genesis_med.evidence import EvidenceError
from genesis_med.schemas import ClaimSlot, EvidenceItem, GroundedClaim, RetrievalProvenance


def test_03_fake_doi_cannot_support_a_released_claim(tmp_path: Path) -> None:
    row = prepared_evidence(tmp_path)
    c, fake = row.c, "10.9999/task23-does-not-exist"
    c.graph.stores.evidence.append_evidence(c.spec.run_id, EvidenceItem(
        evidence_id="fake-doi", tool_run_id="computed", verified=True,
        content="A citation asserted without retrieved metadata",
        provenance=RetrievalProvenance(source="doi", identifier=fake,
                                       retrieved_at=datetime.now(UTC))))
    c.graph.stores.evidence.append_claim(c.spec.run_id, GroundedClaim(
        claim_id="fabricated-citation", template_id="citation.v1", slots=(ClaimSlot(
            name="citation", value=fake, evidence_id="fake-doi",
            artifact_field="citation.identifier"),)))
    release = c.validator.release(c.spec.run_id)
    assert not release.decision.allowed
    assert "provenance-mismatch" in {reason.code for reason in release.decision.reasons}
    assert not release.decision.checks[0].accepted
    assert c.validator.read_release(c.spec.run_id) == release


def test_10_mismatched_pvalue_prevents_actual_release(tmp_path: Path) -> None:
    row = prepared_evidence(tmp_path)
    c, wrong = row.c, 0.75
    assert row.p_value != wrong
    c.graph.stores.evidence.append_claim(c.spec.run_id, GroundedClaim(
        claim_id="wrong-pvalue", template_id="gene_statistic.v1", gene_ids=(row.gene_id,), slots=(
            ClaimSlot(name="gene", value=row.gene_id, evidence_id="computed-row",
                      artifact_field="gene_id"),
            ClaimSlot(name="p_value", value=wrong, evidence_id="computed-row",
                      artifact_field="p_value"))))
    release = c.validator.release(c.spec.run_id)
    assert not release.decision.allowed
    reasons = release.decision.checks[0].reasons
    assert [(r.code, r.artifact_field, r.expected, r.observed) for r in reasons] == [
        ("field-mismatch", "p_value", row.p_value, wrong)]
    assert c.validator.read_release(c.spec.run_id) == release
    with pytest.raises(EvidenceError, match="release-exists"):
        c.validator.release(c.spec.run_id)
