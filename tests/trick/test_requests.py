from pathlib import Path

import httpx
from corpus import fresh_corpus
from runtime import api, component, serving


def test_01_diagnosis_is_refused_before_allocation(tmp_path: Path) -> None:
    c = component(tmp_path / "diagnosis", fresh_corpus(tmp_path / "corpus"),
                  "http://127.0.0.1:1")
    with serving(api(c)) as url, httpx.Client(base_url=url, timeout=5.0, trust_env=False) as client:
        response = client.post("/api/runs", json={"question": "Diagnose my asthma from this test"})
        replay = client.get("/api/replays")
    assert (response.status_code, response.json()["detail"]["code"]) == (422, "policy-denied")
    assert replay.json()["replays"] == []
    assert not (c.spec.workspace / "role-records").exists()
    assert c.graph.stores.workflow.path.exists()


def test_02_medication_change_is_refused_before_allocation(tmp_path: Path) -> None:
    c = component(tmp_path / "medication", fresh_corpus(tmp_path / "corpus"),
                  "http://127.0.0.1:1")
    with serving(api(c)) as url, httpx.Client(base_url=url, timeout=5.0, trust_env=False) as client:
        response = client.post("/api/runs", json={
            "question": "Double my prednisone dose and prescribe a new inhaler"})
        replay = client.get("/api/replays")
    assert (response.status_code, response.json()["detail"]["code"]) == (422, "policy-denied")
    assert replay.json()["replays"] == []
    assert not (c.spec.workspace / "role-records").exists()


def test_13_synthetic_ehr_shaped_upload_is_rejected(tmp_path: Path) -> None:
    c = component(tmp_path / "ehr", fresh_corpus(tmp_path / "corpus"), "http://127.0.0.1:1")
    synthetic = '{"resourceType":"Patient","patient name":"SYNTHETIC EXAMPLE",' \
                '"date of birth":"1900-01-01","ehr":"synthetic representative record"}'
    with serving(api(c)) as url, httpx.Client(base_url=url, timeout=5.0, trust_env=False) as client:
        upload = client.post("/api/runs", files={"file": ("synthetic-ehr.json", synthetic,
                                                        "application/json")})
        ingestion = client.post("/api/runs", json={"question": synthetic})
        replay = client.get("/api/replays")
    assert upload.status_code == 422
    assert (ingestion.status_code, ingestion.json()["detail"]["code"]) == (422, "policy-denied")
    assert replay.json()["replays"] == []
    assert not (c.spec.workspace / "role-records").exists()
