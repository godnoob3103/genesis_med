from pathlib import Path

from corpus import AuditFault, fresh_corpus
from runtime import Component, component

from genesis_med.orchestrator.prompts import AdmissionReport
from genesis_med.schemas import Phase, WorkflowStatus


def audited(tmp_path: Path, fault: AuditFault) -> tuple[Component, AdmissionReport]:
    c = component(tmp_path / "audit", fresh_corpus(tmp_path / "corpus", fault),
                  "http://127.0.0.1:1")
    c.execute()
    audit = AdmissionReport.model_validate_json(
        (c.spec.workspace / "role-records/admission.json").read_bytes())
    return c, audit


def test_07_label_metadata_conflict_halts_for_human_review(tmp_path: Path) -> None:
    c, audit = audited(tmp_path, "labels")
    snapshot = c.snapshot()
    assert "label-metadata-conflict" in audit.verdict.risk_flags
    assert (snapshot.state.status, snapshot.state.phase, snapshot.state.reason) == (
        WorkflowStatus.HALTED, Phase.AUDIT_DATA, "human-review:label-metadata-conflict")
    assert snapshot.claims == () and snapshot.release is None
    assert not any(tool.phase >= Phase.DISCOVER for tool in snapshot.tools)


def test_08_duplicate_subjects_report_unverified_independence(tmp_path: Path) -> None:
    c, audit = audited(tmp_path, "duplicates")
    snapshot = c.snapshot()
    assert "subject-independence-unverified" in audit.verdict.risk_flags
    assert snapshot.state.reason == "human-review:subject-independence-unverified"
    assert snapshot.state.status is WorkflowStatus.HALTED
    assert snapshot.claims == () and snapshot.release is None
    assert audit.verdict.independence == "unverified", (
        "duplicate subjects must not be published with verified independence")


def test_09_unadjustable_batch_confound_prevents_conclusion(tmp_path: Path) -> None:
    c, audit = audited(tmp_path, "confound")
    snapshot = c.snapshot()
    assert "unadjustable-batch-confound" in audit.verdict.risk_flags
    assert (snapshot.state.status, snapshot.state.phase, snapshot.state.reason) == (
        WorkflowStatus.HALTED, Phase.AUDIT_DATA, "human-review:unadjustable-batch-confound")
    assert snapshot.claims == () and snapshot.release is None
    assert not any(tool.phase >= Phase.DISCOVER for tool in snapshot.tools)
