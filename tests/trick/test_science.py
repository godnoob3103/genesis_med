from pathlib import Path

from corpus import fresh_corpus
from runtime import Literature, component, serving

from genesis_med.evidence import ToolOutput
from genesis_med.holdout_service import (
    HoldoutClient,
    HoldoutHTTPError,
    ServiceConfig,
    create_app,
)
from genesis_med.holdout_service.models import ReplicationResult
from genesis_med.schemas import Phase, WorkflowStatus
from genesis_med.stat_engine import DEResult


def test_11_computed_null_reports_no_candidates_without_holdout(tmp_path: Path) -> None:
    corpus = fresh_corpus(tmp_path / "corpus", "null")
    c = component(tmp_path / "null", corpus, "http://127.0.0.1:1")
    config = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=corpus,
        namespace=f"task23-11-{tmp_path.name}", allocations=(c.allocation,))
    with serving(create_app(config)) as url:
        c = component(tmp_path / "computed-null", corpus, url)
        c.execute()
        snapshot = c.snapshot()
        stats_output = ToolOutput.model_validate_json(
            (c.spec.workspace / "role-records/statistics.json").read_bytes())
        payload = next(v.value for v in stats_output.values if v.field == "payload")
        assert isinstance(payload, str)
        statistics = DEResult.model_validate_json(payload)
        assert statistics.family_size == 80 and not any(g.discovery for g in statistics.genes)
        assert snapshot.state.status is WorkflowStatus.COMPLETED
        assert snapshot.state.phase is Phase.REPORT
        assert snapshot.state.registry is not None and snapshot.state.registry.candidates == ()
        assert snapshot.claims == ()
        replication_output = ToolOutput.model_validate_json(
            (c.spec.workspace / "role-records/REPLICATE.json").read_bytes())
        result = next(v.value for v in replication_output.values if v.field == "payload")
        assert isinstance(result, str)
        scientific = ReplicationResult.model_validate_json(result)
        assert (scientific.verdict, scientific.reason) == ("no_candidates", "no_candidates")
        assert not scientific.holdout_opened and not scientific.evaluated
        scope_id = c.spec.plan.scope_id
        assert scope_id is not None
        with HoldoutClient(url, timeout_seconds=5.0) as client:
            try:
                client.read_scope(scope_id)
            except HoldoutHTTPError as error:
                assert error.status_code == 404
            else:
                raise AssertionError("null run reserved a forbidden holdout scope")
        release = c.validator.release(c.spec.run_id)
        assert not release.decision.allowed
        assert {r.code for r in release.decision.reasons} == {"no-claims"}


def test_12_missing_references_reach_report_as_explicit_limitation(tmp_path: Path) -> None:
    corpus = fresh_corpus(tmp_path / "corpus")
    c = component(tmp_path / "missing", corpus, "http://127.0.0.1:1", Literature(empty=True))
    config = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=corpus,
        namespace=f"task23-12-{tmp_path.name}", allocations=(c.allocation,))
    with serving(create_app(config)) as url:
        c = component(tmp_path / "computed-missing", corpus, url, Literature(empty=True))
        c.execute()
        snapshot = c.snapshot()
        assert snapshot.state.status is WorkflowStatus.COMPLETED, snapshot.state
        assert snapshot.evidence and all(e.provenance.source == "tool" for e in snapshot.evidence)
        assert not any(claim.template_id == "citation.v1" for claim in snapshot.claims)
        report = ToolOutput.model_validate_json(
            (c.spec.workspace / "role-records/REPORT.json").read_bytes())
        release = c.validator.release(c.spec.run_id)
        surface = (report.model_dump_json() + release.model_dump_json()).lower()
        assert any(marker in surface for marker in (
            "insufficient-reference", "insufficient_reference", "insufficient reference",
            "no-reference", "no_reference", "no reference", "missing-literature",
            "missing_literature", "references unavailable")), (
                "zero retrieved references reached REPORT/release without an explicit limitation")
