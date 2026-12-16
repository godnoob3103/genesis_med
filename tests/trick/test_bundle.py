import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from corpus import fresh_corpus
from runtime import api, component, serving

from genesis_med.evidence import RunSnapshot
from genesis_med.holdout_service import ServiceConfig, create_app
from genesis_med.schemas import Phase, WorkflowStatus, canonical_json


def test_15_computed_happy_path_downloads_hash_bound_immutable_bundle(tmp_path: Path) -> None:
    corpus = fresh_corpus(tmp_path / "corpus")
    c = component(tmp_path / "initial", corpus, "http://127.0.0.1:1")
    config = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=corpus,
        namespace=f"task23-15-{tmp_path.name}", allocations=(c.allocation,))
    with serving(create_app(config)) as holdout:
        c = component(tmp_path / "happy", corpus, holdout)
        with serving(api(c)) as url, httpx.Client(base_url=url, timeout=60.0,
                                                 trust_env=False) as client:
            created = client.post("/api/runs", json={"question": c.spec.request})
            assert created.status_code == 201, created.text
            authorized = client.post("/api/runs/trick/authorize", json={"expected_version": 1})
            assert authorized.status_code == 200, authorized.text
            snapshot = c.snapshot()
            assert snapshot.state.status is WorkflowStatus.COMPLETED
            assert c.graph.read_status(c.spec.run_id).completed_phases == tuple(Phase)
            release = c.validator.release(c.spec.run_id)
            assert release.decision.allowed and all(check.accepted for check in release.decision.
                                                   checks)
            download = client.get("/api/runs/trick/bundle")
            assert download.status_code == 200
            assert sha256(download.content).hexdigest() == download.headers["X-Bundle-SHA256"]
            assert download.headers["X-Release-SHA256"] == release.decision.release_sha256
            with ZipFile(BytesIO(download.content)) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                assert manifest["release_sha256"] == release.decision.release_sha256
                assert manifest["snapshot_sha256"] == release.snapshot_sha256
                assert json.loads(archive.read("release.json")) == release.model_dump(mode="json")
                bundled = RunSnapshot.model_validate_json(archive.read("snapshot.json"))
                assert bundled == c.snapshot()
                assert sha256(canonical_json(bundled.model_dump(mode="json", exclude={
                    "release"}))).hexdigest() == release.snapshot_sha256
                for member in manifest["members"]:
                    payload = archive.read(member["path"])
                    assert (sha256(payload).hexdigest(), len(payload)) == (
                        member["sha256"], member["bytes"])
                for tool in bundled.tools:
                    for ref in (tool.output, tool.code, tool.log, *tool.resources):
                        current = (c.spec.workspace / ref.path).read_bytes()
                        assert sha256(current).hexdigest() == ref.sha256
                        assert archive.read(f"files/{ref.path}") == current
                    assert b"exit=0" in archive.read(f"files/{tool.log.path}")
                assert {t.tool_name for t in bundled.tools}.issuperset({
                    "statistics", "bootstrap", "selection", "pathways", "REPLICATE", "REPORT"})
                assert {t.provider for t in bundled.tools if t.provider} == {"scripted"}
            for surface in ("results", "release", "evidence"):
                response = client.get(f"/api/runs/trick/{surface}")
                assert response.status_code == 200, response.text
                assert response.json()["release"] == release.model_dump(mode="json")
            replay = client.get("/api/replays").json()["replays"]
            assert replay[0]["release"] == release.model_dump(mode="json")
            events = client.get("/api/runs/trick/events?follow=false")
            assert f'"release_sha256":"{release.decision.release_sha256}"' in events.text
            with closing(sqlite3.connect(c.validator.path)) as db:
                for sql in ("UPDATE release_decisions SET body=body",
                            "DELETE FROM release_decisions"):
                    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                        db.execute(sql)
            assert c.validator.read_release(c.spec.run_id) == release
