import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from zipfile import ZipFile

import pytest

from genesis_med.evidence import (
    ArtifactValue,
    EvidenceError,
    RetrievedMetadata,
    RunSpec,
    ToolOutput,
    ToolRun,
    WriterGrant,
    WriterKey,
)
from genesis_med.evidence.bundle import build_bundle
from genesis_med.evidence.store import EvidenceStore
from genesis_med.policy import ALLOWED_TRANSITIONS, TransitionDeniedError
from genesis_med.schemas import (
    ArtifactRef,
    Candidate,
    CandidateRegistry,
    ClaimSlot,
    Contrast,
    EvidenceItem,
    GroundedClaim,
    Phase,
    RegistryLockedError,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    TransitionEvent,
)


def reference(path: Path, root: Path) -> ArtifactRef:
    return ArtifactRef(path=path.relative_to(root).as_posix(),
                       sha256=hashlib.sha256(path.read_bytes()).hexdigest())


@pytest.fixture
def store(tmp_path: Path) -> EvidenceStore:
    anonymous = EvidenceStore(tmp_path / "evidence.db")
    admin = EvidenceStore(anonymous.path, anonymous.bootstrap("a" * 48))
    key = admin.grant(WriterGrant(writer_id="graph", namespace="C/fixture", role="ORCHESTRATOR"))
    return EvidenceStore(anonymous.path, key)


@pytest.fixture
def prepared(store: EvidenceStore, tmp_path: Path) -> EvidenceStore:
    policy = tmp_path / "policy.yaml"
    policy.write_bytes(Path("configs/policy.yaml").read_bytes())
    code = tmp_path / "compute.py"
    code.write_text("p_value = 4 / 100\nprint(p_value)\n", encoding="utf-8")
    log = tmp_path / "compute.log"
    log.write_text("p_value=0.04\n", encoding="utf-8")
    output = tmp_path / "result.json"
    output.write_text(ToolOutput(genes=("IL13",), values=(
        ArtifactValue(field="gene_id", value="IL13"),
        ArtifactValue(field="p_value", value=4 / 100))).model_dump_json(), encoding="utf-8")
    manifests = (tmp_path / "input-manifest.json", tmp_path / "secondary-manifest.json")
    for manifest in manifests:
        manifest.write_bytes(b'{"count":2,"total":50,"gene":"IL13"}')
    plan = ResearchPlan(question="Does IL13 differ in synthetic asthma cohorts?",
                        contrast=Contrast(case="asthma", control="control"),
                        scope_id="b" * 64, gene_set_version="fixture.v1")
    store.create_run(RunSpec(run_id="C/fixture/17", namespace="C/fixture", workspace=tmp_path,
                              request=plan.question, plan=plan, policy=reference(policy, tmp_path),
                              manifests=tuple(reference(path, tmp_path) for path in manifests),
                              budget=RunBudget(max_tokens=100, max_tool_calls=20,
                                              timeout_seconds=30.0, seed=17)))
    state = store.snapshot("C/fixture/17").state
    while state.phase < Phase.DISCOVER:
        phase = ALLOWED_TRANSITIONS[state.phase]
        assert phase is not None
        state = store.transition(TransitionEvent(run_id=state.run_id,
                                                 expected_version=state.version, phase=phase))
    store.append_tool(state.run_id, ToolRun(tool_run_id="t", tool_name="statistics",
                                           phase=Phase.DISCOVER, output=reference(output, tmp_path),
                                            code=reference(code, tmp_path),
                                            log=reference(log, tmp_path),
                                           input_tokens=3, output_tokens=5, elapsed_seconds=0.1))
    store.append_evidence(state.run_id, EvidenceItem(
        evidence_id="e", tool_run_id="t", verified=True, content="Computed offline fixture",
        provenance=RetrievalProvenance(source="tool", identifier="statistics",
                                       retrieved_at=datetime(2026, 12, 7, tzinfo=UTC),
                                       resource_sha256=reference(output, tmp_path).sha256)))
    registry = CandidateRegistry(scope_id="b" * 64, plan_sha256=plan.plan_sha256, candidates=(
        Candidate(gene_id="IL13", s=0.8, e=0.8, b=1.0, r=1.0, p=0.1, direction="up",
                  log2fc=1.0, moderated_t=2.0, p_value=0.04, q_value=0.04, ci_low=0.1,
                  ci_high=1.9),))
    while state.phase < Phase.REPORT:
        phase = ALLOWED_TRANSITIONS[state.phase]
        assert phase is not None
        state = store.transition(TransitionEvent(run_id=state.run_id,
                                                 expected_version=state.version, phase=phase,
                                                  registry=registry if phase is Phase.LOCK
                                                  else None))
    return store


def add_claim(store: EvidenceStore, number: float = 0.04) -> None:
    store.append_claim("C/fixture/17", GroundedClaim(
        claim_id="c", template_id="gene_statistic.v1", gene_ids=("IL13",), slots=(
            ClaimSlot(name="gene", value="IL13", evidence_id="e", artifact_field="gene_id"),
            ClaimSlot(name="p_value", value=number, evidence_id="e", artifact_field="p_value"))))


def validator_store(store: EvidenceStore) -> EvidenceStore:
    admin = EvidenceStore(store.path, WriterKey(writer_id="__admin__", secret="a" * 48))
    key = admin.grant(WriterGrant(writer_id="gate", namespace="C/fixture", role="VALIDATOR"))
    return EvidenceStore(store.path, key)


def test_real_artifact_release_and_bundle_survive_restart(prepared: EvidenceStore) -> None:
    add_claim(prepared)
    gate = validator_store(prepared)
    release = gate.release("C/fixture/17")
    assert release.decision.allowed
    reopened = EvidenceStore(prepared.path, prepared.principal)
    assert reopened.read_release("C/fixture/17") == release
    bundle = build_bundle(reopened, "C/fixture/17")
    with ZipFile(bundle.path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert json.loads(archive.read("release.json"))["decision"]["release_sha256"] == (
            release.decision.release_sha256)
        for member in manifest["members"]:
            assert hashlib.sha256(archive.read(member["path"])).hexdigest() == member["sha256"]
        assert archive.read("files/compute.py").startswith(b"p_value = 4 / 100")
        assert manifest["usage"]["total_tokens"] == 8
        assert manifest["usage"]["tool_calls"] == 1


def test_numeric_mismatch_records_real_field_diff(prepared: EvidenceStore) -> None:
    add_claim(prepared, 0.01)
    decision = validator_store(prepared).release("C/fixture/17").decision
    assert not decision.allowed
    diff = decision.checks[0].reasons[0]
    assert (diff.artifact_field, diff.expected, diff.observed) == ("p_value", 0.04, 0.01)


def test_raw_sql_cannot_mutate_any_immutable_row(prepared: EvidenceStore) -> None:
    add_claim(prepared)
    validator_store(prepared).release("C/fixture/17")
    with closing(sqlite3.connect(prepared.path)) as connection:
        for table in ("runs", "events", "tool_runs", "evidence_items", "claims",
                      "registries", "release_decisions", "writers"):
            for sql in (f"UPDATE {table} SET body=body", f"DELETE FROM {table}"):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    connection.execute(sql)


def test_second_release_is_rejected_without_altering_first(prepared: EvidenceStore) -> None:
    add_claim(prepared)
    gate = validator_store(prepared)
    first = gate.release("C/fixture/17")
    with pytest.raises(EvidenceError, match="release-exists"):
        gate.release("C/fixture/17")
    assert gate.read_release("C/fixture/17") == first


def test_unauthorized_writer_cannot_forge_release(prepared: EvidenceStore) -> None:
    with pytest.raises(EvidenceError, match="unauthorized"):
        prepared.release("C/fixture/17")
    impostor = EvidenceStore(prepared.path, WriterKey(writer_id="gate", secret="forged"))
    with pytest.raises(EvidenceError, match="unauthorized"):
        impostor.snapshot("C/fixture/17")


def test_authenticated_replace_cannot_overwrite_claim(prepared: EvidenceStore) -> None:
    add_claim(prepared)
    key = prepared.principal
    assert key is not None
    with closing(sqlite3.connect(prepared.path)) as connection:
        connection.create_function("current_writer", 0, lambda: key.writer_id)
        connection.create_function("writer_hash", 0, lambda: hashlib.sha256(
            key.secret.encode()).hexdigest())
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("INSERT OR REPLACE INTO claims SELECT * FROM claims")


def test_foreign_namespace_cannot_read_evidence(prepared: EvidenceStore) -> None:
    admin = EvidenceStore(prepared.path, WriterKey(writer_id="__admin__", secret="a" * 48))
    key = admin.grant(WriterGrant(writer_id="foreign", namespace="D/fixture", role="ORCHESTRATOR"))
    with pytest.raises(EvidenceError, match="unauthorized-or-missing-run"):
        EvidenceStore(prepared.path, key).snapshot("C/fixture/17")


def test_fake_doi_without_retrieved_metadata_cannot_release(prepared: EvidenceStore) -> None:
    prepared.append_evidence("C/fixture/17", EvidenceItem(
        evidence_id="fake-doi", tool_run_id="t", verified=True, content="Unretrieved citation",
        provenance=RetrievalProvenance(source="doi", identifier="10.9999/invented",
                                      retrieved_at=datetime(2026, 12, 7, tzinfo=UTC))))
    prepared.append_claim("C/fixture/17", GroundedClaim(
        claim_id="citation", template_id="citation.v1", slots=(
            ClaimSlot(name="citation", value="10.9999/invented", evidence_id="fake-doi",
                      artifact_field="citation.identifier"),)))
    decision = validator_store(prepared).release("C/fixture/17").decision
    assert not decision.allowed
    assert "provenance-mismatch" in {reason.code for reason in decision.reasons}


@pytest.mark.parametrize(("source", "identifier"), [
    ("pubmed", "15034128"), ("doi", "10.2202/1544-6115.1027"), ("geo", "GSE100")])
def test_retrieved_citation_is_bound_to_real_resource_bytes(
    prepared: EvidenceStore, source: str, identifier: str,
) -> None:
    root = prepared.path.parent
    metadata = RetrievedMetadata.model_validate({
        "source": source, "identifier": identifier, "title": "Offline retrieval fixture"})
    resource = root / "retrieved.json"
    resource.write_text(metadata.model_dump_json(), encoding="utf-8")
    provenance = RetrievalProvenance.model_validate({
        "source": source, "identifier": identifier,
        "retrieved_at": datetime(2026, 12, 7, tzinfo=UTC),
        "resource_sha256": reference(resource, root).sha256})
    output = root / "retrieval-output.json"
    output.write_text(ToolOutput(citations=(provenance,)).model_dump_json(), encoding="utf-8")
    prepared.append_tool("C/fixture/17", ToolRun(
        tool_run_id="retrieval", tool_name="archivist", phase=Phase.REPORT,
        output=reference(output, root), code=reference(root / "compute.py", root),
        log=reference(root / "compute.log", root), resources=(reference(resource, root),),
        elapsed_seconds=0.1))
    prepared.append_evidence("C/fixture/17", EvidenceItem(
        evidence_id="retrieved", tool_run_id="retrieval", verified=True,
        content="Metadata read from offline resource", provenance=provenance))
    prepared.append_claim("C/fixture/17", GroundedClaim(
        claim_id="citation", template_id="citation.v1", slots=(ClaimSlot(
            name="citation", value=identifier, evidence_id="retrieved",
            artifact_field="citation.identifier"),)))
    assert validator_store(prepared).release("C/fixture/17").decision.allowed


def test_clinical_request_never_enters_store(prepared: EvidenceStore) -> None:
    run = prepared.snapshot("C/fixture/17").run
    clinical = RunSpec.model_validate(run.model_dump() | {
        "run_id": "C/clinical", "request": "Diagnose my asthma"})
    with pytest.raises(EvidenceError, match="policy-denied: diagnosis"):
        prepared.create_run(clinical)


@pytest.mark.parametrize("artifact_path", [
    "result.json", "input-manifest.json", "secondary-manifest.json"])
def test_stale_artifact_denies_release_and_denial_survives_restoration(
    prepared: EvidenceStore, artifact_path: str,
) -> None:
    add_claim(prepared)
    path = prepared.path.parent / artifact_path
    original = path.read_bytes()
    stale = original.replace(b"0.04", b"0.01").replace(b'"total":50', b'"total":200')
    assert stale != original
    path.write_bytes(stale)
    gate = validator_store(prepared)
    release = gate.release("C/fixture/17")
    assert not release.decision.allowed
    assert f"artifact-integrity: {artifact_path}" in {r.message for r in release.decision.reasons
                                                     if r.code == "artifact-integrity"}
    with pytest.raises(EvidenceError, match=f"artifact-integrity: {artifact_path}"):
        build_bundle(prepared, "C/fixture/17")
    path.write_bytes(original)
    reopened = EvidenceStore(gate.path, gate.principal)
    assert reopened.read_release("C/fixture/17") == release
    with pytest.raises(EvidenceError, match="release-exists"):
        reopened.release("C/fixture/17")
    assert reopened.read_release("C/fixture/17") == release


def test_holdout_before_lock_uses_shared_policy(prepared: EvidenceStore) -> None:
    run = prepared.snapshot("C/fixture/17").run
    prepared.create_run(RunSpec.model_validate(run.model_dump() | {"run_id": "C/early"}))
    with pytest.raises(TransitionDeniedError, match="holdout-before-lock"):
        prepared.transition(TransitionEvent(run_id="C/early", expected_version=0,
                                            phase=Phase.REPLICATE))


def test_post_holdout_registry_edit_uses_shared_policy(prepared: EvidenceStore) -> None:
    state = prepared.snapshot("C/fixture/17").state
    assert state.registry is not None
    replacement = CandidateRegistry(scope_id=state.registry.scope_id,
                                     plan_sha256=state.registry.plan_sha256)
    with pytest.raises(RegistryLockedError, match="registry-locked"):
        prepared.transition(TransitionEvent(run_id=state.run_id, expected_version=state.version,
                                            phase=state.phase, registry=replacement))


def test_release_race_has_exactly_one_persisted_winner(prepared: EvidenceStore) -> None:
    add_claim(prepared)
    gate = validator_store(prepared)
    barrier = Barrier(2)

    def release() -> str:
        barrier.wait(timeout=5)
        try:
            gate.release("C/fixture/17")
            return "winner"
        except EvidenceError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(release) for _ in range(2)]
        assert sorted(f.result(timeout=10) for f in futures) == ["release-exists", "winner"]
