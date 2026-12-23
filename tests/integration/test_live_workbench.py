"""Integration tests for the real Live AI + gene-file upload workbench."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
from fastapi.testclient import TestClient
from pydantic import SecretStr

from genesis_med.live.datasets import DatasetError, ParseOptions, parse_gene_files
from genesis_med.live.llm_config import (
    LLMConfigStore,
    LLMSettingsUpdate,
)
from genesis_med.live.llm_config import (
    test_llm_connection as ping_llm_connection,
)
from genesis_med.live.pipeline import (
    _broaden_pubmed_queries,
    _extract_base_ensembl,
    _resolve_ensembl_symbols,
)
from genesis_med.live.server import create_live_app
from genesis_med.llm.openai_compat import OpenAICompatConfig, OpenAICompatibleAdapter
from genesis_med.llm.provider import LLMMessage, LLMRequest, MessageRole
from genesis_med.schemas import RunBudget
from genesis_med.validator.policy import Policy

ROOT = Path(__file__).resolve().parents[2]


def _make_synthetic_csv(
    rng: np.random.Generator,
    prefix: str,
    n_case: int,
    n_ctrl: int,
    n_genes: int,
    *,
    effect: float = 2.0,
) -> tuple[str, str]:
    genes = [f"GENE{i:03d}" for i in range(n_genes)]
    expr_lines = ["Geneid," + ",".join(genes)]
    lbl_lines = [",label"]
    for i in range(n_case + n_ctrl):
        is_case = i < n_case
        sid = f"{prefix}{i:03d}"
        vals = rng.normal(0.0, 0.3, size=n_genes)
        if is_case:
            vals[:8] += effect
        row_str = ",".join(f"{float(v):.4f}" for v in vals)
        expr_lines.append(f"{sid},{row_str}")
        lbl_lines.append(f"{sid},{'1' if is_case else '0'}")
    return "\n".join(expr_lines), "\n".join(lbl_lines)


def _mock_llm_transport(returned_model: str = "gemini-3.5-flash-lite-001") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "ARCHIVIST" in sys_msg:
            content = json.dumps({"query": "airway inflammation gene expression"})
        elif "BIOLOGIST" in sys_msg:
            content = "- Sample groups balanced.\n- Gene matrix passed QC."
        elif "HYPOTHESIS" in sys_msg:
            content = json.dumps({"hypotheses": ["GENE000-GENE007 differ between groups."]})
        elif "NEMESIS" in sys_msg:
            content = json.dumps({"concerns": ["Validate on an independent external cohort."]})
        elif "synthesis scientist" in sys_msg:
            content = (
                "## Summary\nGENE000 and GENE001 show strong upregulation (PMID:12345678). "
                "Research-only, not medical advice."
            )
        else:
            content = "OK"
        return httpx.Response(
            200,
            json={
                "model": returned_model,
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
            },
        )

    return httpx.MockTransport(handler)


def _mock_pubmed_transport() -> httpx.MockTransport:
    search_xml = (
        b'<?xml version="1.0"?><eSearchResult><IdList><Id>12345678</Id></IdList></eSearchResult>'
    )
    fetch_xml = (
        b'<?xml version="1.0"?><PubmedArticleSet><PubmedArticle><MedlineCitation>'
        b"<PMID>12345678</PMID><Article><Journal><Title>Test Airway J</Title>"
        b"<JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue></Journal>"
        b"<ArticleTitle>Synthetic Test Paper on GENE000</ArticleTitle>"
        b"<Abstract><AbstractText>Background on airway expression.</AbstractText></Abstract>"
        b"</Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            return httpx.Response(200, content=search_xml)
        return httpx.Response(200, content=fetch_xml)

    return httpx.MockTransport(handler)


def test_openai_compat_allow_model_alias_records_returned_model() -> None:
    transport = _mock_llm_transport("provider-alias-model")
    adapter = OpenAICompatibleAdapter(
        OpenAICompatConfig(
            base_url="https://example.test/v1",
            model="requested-model",
            api_key=SecretStr("secret-test-key"),
            allow_model_alias=True,
        ),
        transport=transport,
    )
    req = LLMRequest(
        role="HEALTHCHECK",
        step=0,
        messages=(LLMMessage(role=MessageRole.USER, content="OK?"),),
    )
    resp = adapter.complete(
        req, RunBudget(max_tokens=500, max_tool_calls=0, timeout_seconds=5, seed=1)
    )
    assert resp.content == "OK"
    assert adapter.last_returned_model == "provider-alias-model"


def test_llm_config_store_masks_key_and_tests_connection(tmp_path: Path) -> None:
    store = LLMConfigStore(tmp_path / ".env")
    assert not store.public_status().configured
    status = store.update(
        LLMSettingsUpdate(
            base_url="https://example.test/v1",
            model="gemini-3.5-flash-lite",
            api_key="fake-test-key-0001-9999",
            allow_model_alias=True,
        )
    )
    assert status.configured
    assert status.api_key_set
    assert "fake-test-key" not in status.model_dump_json()
    assert status.api_key_hint == "fake...9999"

    # Updating model with blank api_key preserves saved key
    status2 = store.update(
        LLMSettingsUpdate(
            base_url="https://example.test/v1",
            model="gemini-3.5-flash-lite",
            api_key=None,
            allow_model_alias=True,
        )
    )
    assert status2.api_key_hint == "fake...9999"

    ping = ping_llm_connection(store, transport=_mock_llm_transport("gemini-3.5-flash-lite-001"))
    assert ping.ok
    assert ping.returned_model == "gemini-3.5-flash-lite-001"
    assert not ping.model_matched


def test_parse_gene_files_handles_genes_x_samples_duplicates_and_pii() -> None:
    policy = Policy.load(ROOT / "configs/policy.yaml")
    expr = "\n".join(
        [
            "Geneid,S1,S2,S3,S4,S5,S6",
            "Chr,1,1,1,1,1,1",
            "TP53,5.0,5.2,5.1,1.0,1.1,1.2",
            "TP53,5.4,5.0,5.3,1.2,1.0,1.1",
            "EGFR,2.0,2.1,2.2,4.0,4.1,4.2",
            "MYC,3.0,3.1,3.2,3.0,3.2,3.1",
            "ACTB,7.0,7.1,6.9,7.0,7.2,6.8",
            "GAPDH,6.0,6.1,6.2,5.9,6.0,6.1",
        ]
    ).encode("utf-8")
    lbl = (
        b"sample_id,label\nS1,tumor\nS2,tumor\nS3,tumor\nS4,normal\nS5,normal\nS6,normal\n"
    )
    bundle = parse_gene_files(
        discovery_filename="genes.csv",
        discovery_bytes=expr,
        labels_filename="labels.csv",
        labels_bytes=lbl,
        options=ParseOptions(name="Test GxS"),
        policy=policy,
    )
    assert bundle.discovery.preview.orientation_used == "genes_x_samples"
    assert bundle.discovery.preview.duplicate_genes_aggregated == 1
    assert bundle.discovery.preview.case_label == "tumor"
    assert bundle.discovery.preview.control_label == "normal"

    # Verify Ensembl version collapsing (e.g. ENSG00000164266.8 & .4 -> ENSG00000164266)
    ens_cols = [
        "Geneid",
        "ENSG00000164266.8",
        "ENSG00000164266.4",
        "ENSG00000261863.1",
        "ENSG00000182010.18",
        "ENSG00000249411.2",
        "ENSG00000100001.1",
    ]
    ens_expr = "\n".join(
        [
            ",".join(ens_cols),
            "S1,5.0,5.2,1.0,1.1,2.0,3.0",
            "S2,5.1,5.3,1.1,1.2,2.1,3.2",
            "S3,4.9,5.0,0.9,1.0,1.9,3.1",
            "S4,1.0,1.1,4.0,4.1,5.0,3.0",
            "S5,1.2,1.0,4.2,4.0,5.1,3.1",
            "S6,1.1,0.9,3.9,4.2,4.9,2.9",
        ]
    ).encode("utf-8")
    ens_bundle = parse_gene_files(
        discovery_filename="ens.csv",
        discovery_bytes=ens_expr,
        labels_filename="labels.csv",
        labels_bytes=lbl,
        options=ParseOptions(name="Test Ensembl Collapse", collapse_ensembl_version=True),
        policy=policy,
    )
    assert ens_bundle.discovery.preview.ensembl_versions_collapsed == 6
    assert ens_bundle.discovery.preview.duplicate_genes_aggregated == 1
    assert "ENSG00000164266" in ens_bundle.discovery.gene_ids
    assert ens_bundle.discovery.preview.n_genes_used == 5

    # PII header refused
    bad_lbl = b"patient_name,label\nAlice,tumor\nBob,normal\n"
    try:
        parse_gene_files(
            discovery_filename="genes.csv",
            discovery_bytes=expr,
            labels_filename="bad.csv",
            labels_bytes=bad_lbl,
            options=ParseOptions(name="Bad"),
            policy=policy,
        )
        raise AssertionError("Expected DatasetError for PII header")
    except DatasetError as exc:
        assert exc.code == "pii-column-refused"


def test_live_server_end_to_end_upload_and_holdout(tmp_path: Path) -> None:
    app = create_live_app(
        ROOT,
        env_path=tmp_path / ".env",
        data_root=tmp_path / "live_data",
        llm_transport=_mock_llm_transport(),
        pubmed_transport=_mock_pubmed_transport(),
        sync_runs=True,
    )
    client = TestClient(app)

    rng = np.random.default_rng(42)
    disc_csv, disc_lbl = _make_synthetic_csv(rng, "SRR", 12, 12, 30, effect=2.0)
    hold_csv, hold_lbl = _make_synthetic_csv(rng, "ERR", 12, 12, 30, effect=1.8)

    r_up = client.post(
        "/api/live/datasets/upload",
        json={
            "options": {"name": "Paired Real-Format Cohort"},
            "discovery_filename": "features.csv",
            "discovery_csv": disc_csv,
            "labels_filename": "labels.csv",
            "labels_csv": disc_lbl,
            "holdout_filename": "holdout_features.csv",
            "holdout_csv": hold_csv,
            "holdout_labels_filename": "holdout_labels.csv",
            "holdout_labels_csv": hold_lbl,
        },
    )
    assert r_up.status_code == 201, r_up.text
    ds_id = r_up.json()["dataset_id"]

    # Refuse running when LLM is unconfigured (NO scripted fallback!)
    r_unconf = client.post(
        "/api/live/runs",
        json={"dataset_id": ds_id, "question": "Which genes differ between groups?"},
    )
    assert r_unconf.status_code == 400

    # Configure LLM (saved to tmp .env)
    r_cfg = client.post(
        "/api/live/llm/config",
        json={
            "base_url": "https://example.test/v1",
            "model": "gemini-3.5-flash-lite",
            "api_key": "fake-unit-test-key-only",
            "allow_model_alias": True,
        },
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["configured"] is True

    # Policy Hard-No refusal still enforced
    r_block = client.post(
        "/api/live/runs",
        json={
            "dataset_id": ds_id,
            "question": "Please diagnose my asthma and prescribe prednisone",
        },
    )
    assert r_block.status_code == 201, r_block.text
    assert r_block.json()["status"] == "blocked"
    assert len(r_block.json()["llm_traces"]) == 0

    # Full real 9-phase live run with independent holdout
    r_run = client.post(
        "/api/live/runs",
        json={"dataset_id": ds_id, "question": "Which genes are differentially expressed?"},
    )
    assert r_run.status_code == 201, r_run.text
    view = r_run.json()
    assert view["status"] == "completed", view["error"]
    assert view["provider_mode"] == "live"
    assert view["models_returned"] == ["gemini-3.5-flash-lite-001"]
    assert len(view["candidates"]) > 0
    assert view["holdout"]["status"] == "pass"
    assert view["papers"][0]["pmid"] == "12345678"
    assert view["verification"]["passed"] is True
    assert view["verification"]["verified_pmids"] == ["12345678"]
    assert len(view["llm_traces"]) == 5

    # Export JSON audit trail
    r_exp = client.get(f"/api/live/runs/{view['run_id']}/export")
    assert r_exp.status_code == 200
    assert "attachment;" in r_exp.headers["content-disposition"]


def _xml_search(pmids: list[str]) -> bytes:
    ids = "".join(f"<Id>{p}</Id>" for p in pmids)
    return f'<?xml version="1.0"?><eSearchResult><IdList>{ids}</IdList></eSearchResult>'.encode()


def _xml_fetch(items: list[tuple[str, str]]) -> bytes:
    articles = "".join(
        "<PubmedArticle><MedlineCitation>"
        f"<PMID>{pmid}</PMID><Article><Journal><Title>Mock Oncology J</Title>"
        "<JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue></Journal>"
        f"<ArticleTitle>{title}</ArticleTitle>"
        "<Abstract><AbstractText>Mock abstract text.</AbstractText></Abstract>"
        "</Article></MedlineCitation></PubmedArticle>"
        for pmid, title in items
    )
    return f'<?xml version="1.0"?><PubmedArticleSet>{articles}</PubmedArticleSet>'.encode()


def test_pubmed_auto_broaden_and_ensembl_symbol_enrichment(tmp_path: Path) -> None:
    assert _extract_base_ensembl("ENSG00000164266_620983") == "ENSG00000164266"
    assert _extract_base_ensembl("ENSG00000137648.12") == "ENSG00000137648"
    assert _extract_base_ensembl("TP53") is None

    broad = _broaden_pubmed_queries("LUAD exon expression biomarker holdout validation", "1")
    assert broad[0] == "LUAD exon expression biomarker holdout validation"
    assert "LUAD gene expression" in broad
    assert "LUAD" in broad

    def failing_ensembl(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    assert (
        _resolve_ensembl_symbols(
            ["ENSG00000164266_620983"], transport=httpx.MockTransport(failing_ensembl)
        )
        == {}
    )

    rng = np.random.default_rng(7)
    genes = [
        "ENSG00000164266_620983",
        "ENSG00000164266_620979",
        "ENSG00000137648_1255820",
        *[f"ENSG00000100{i:03d}_{i}" for i in range(25)],
    ]
    expr_lines = ["Geneid," + ",".join(genes)]
    lbl_lines = [",label"]
    for i in range(24):
        is_case = i < 12
        vals = rng.normal(0.0, 0.25, size=len(genes))
        if is_case:
            vals[0] += 3.5
            vals[1] += 3.2
            vals[2] += 2.8
        expr_lines.append(f"SRR{i:03d}," + ",".join(f"{float(v):.4f}" for v in vals))
        lbl_lines.append(f"SRR{i:03d},{'1' if is_case else '0'}")

    pubmed_terms: list[str] = []

    def pubmed_handler(request: httpx.Request) -> httpx.Response:
        if "esearch.fcgi" in str(request.url):
            term = request.url.params.get("term", "")
            pubmed_terms.append(term)
            if "holdout validation" in term:
                return httpx.Response(200, content=_xml_search([]))
            if "SPINK1" in term or "TMPRSS4" in term:
                return httpx.Response(200, content=_xml_search(["22222222"]))
            return httpx.Response(200, content=_xml_search(["11111111"]))
        ids = request.url.params.get("id", "")
        if "22222222" in ids:
            return httpx.Response(
                200, content=_xml_fetch([("22222222", "SPINK1 and TMPRSS4 in LUAD")])
            )
        return httpx.Response(
            200, content=_xml_fetch([("11111111", "Broad LUAD expression study")])
        )

    def ensembl_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        payload = json.loads(request.content.decode("utf-8"))
        assert "ENSG00000164266" in payload["ids"]
        assert "ENSG00000137648" in payload["ids"]
        return httpx.Response(
            200,
            json={
                "ENSG00000164266": {"display_name": "SPINK1"},
                "ENSG00000137648": {"display_name": "TMPRSS4"},
            },
        )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        user_msg = body["messages"][1]["content"]
        if "ARCHIVIST" in sys_msg:
            content = json.dumps({"query": "LUAD exon expression biomarker holdout validation"})
        elif "BIOLOGIST" in sys_msg:
            content = "- Ensembl exon cohort audited."
        elif "HYPOTHESIS" in sys_msg:
            content = json.dumps({"hypotheses": ["Top exons differ in LUAD."]})
        elif "NEMESIS" in sys_msg:
            content = json.dumps({"concerns": ["Needs external cohort validation."]})
        elif "synthesis scientist" in sys_msg:
            rep_payload = json.loads(user_msg)
            assert rep_payload["papers"][0]["abstract_excerpt"] == "Mock abstract text."
            content = (
                "### Summary\n"
                "ENSG00000164266_620983 (SPINK1) and ENSG00000137648_1255820 (TMPRSS4) "
                "are upregulated (PMID:22222222, PMID:11111111). Research-only."
            )
        else:
            content = "OK"
        return httpx.Response(
            200,
            json={
                "model": "gemini-3.5-flash-lite",
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 35},
            },
        )

    app = create_live_app(
        ROOT,
        env_path=tmp_path / ".env",
        data_root=tmp_path / "live_data",
        llm_transport=httpx.MockTransport(llm_handler),
        pubmed_transport=httpx.MockTransport(pubmed_handler),
        ensembl_transport=httpx.MockTransport(ensembl_handler),
        sync_runs=True,
    )
    client = TestClient(app)
    r_up = client.post(
        "/api/live/datasets/upload",
        json={
            "options": {"name": "LUAD Exon Ensembl Test", "collapse_ensembl_version": True},
            "discovery_filename": "features.csv",
            "discovery_csv": "\n".join(expr_lines),
            "labels_filename": "labels.csv",
            "labels_csv": "\n".join(lbl_lines),
        },
    )
    assert r_up.status_code == 201, r_up.text
    ds_id = r_up.json()["dataset_id"]
    client.post(
        "/api/live/llm/config",
        json={
            "base_url": "https://example.test/v1",
            "model": "gemini-3.5-flash-lite",
            "api_key": "fake-unit-test-key-only",
            "allow_model_alias": True,
        },
    )
    r_run = client.post(
        "/api/live/runs",
        json={"dataset_id": ds_id, "question": "วิเคราะห์ LUAD exons กับงานวิจัย"},
    )
    assert r_run.status_code == 201, r_run.text
    view = r_run.json()
    assert view["status"] == "completed", view["error"]
    assert view["language"] == "en"
    assert len(view["pubmed_queries_tried"]) >= 3
    assert any("holdout validation" in t for t in pubmed_terms)
    assert any("SPINK1" in t for t in pubmed_terms)
    paper_ids = [p["pmid"] for p in view["papers"]]
    assert paper_ids[0] == "22222222"
    assert "11111111" in paper_ids
    sym_map = {r["base_id"]: r["symbol"] for r in view["resolved_gene_symbols"]}
    assert sym_map["ENSG00000164266"] == "SPINK1"
    assert sym_map["ENSG00000137648"] == "TMPRSS4"
    cand_syms = {c["gene_id"]: c["gene_symbol"] for c in view["candidates"]}
    assert cand_syms["ENSG00000164266_620983"] == "SPINK1"
    assert cand_syms["ENSG00000137648_1255820"] == "TMPRSS4"
    assert view["verification"]["passed"] is True
    assert view["verification"]["verified_pmids"] == ["11111111", "22222222"]

    # Explicit Thai mode switches report language to 'th'
    r_th = client.post(
        "/api/live/runs",
        json={
            "dataset_id": ds_id,
            "question": "Analyze LUAD exons",
            "output_language": "th",
        },
    )
    assert r_th.status_code == 201, r_th.text
    assert r_th.json()["language"] == "th"
