"""Real 9-phase Live AI + scientific stat_engine pipeline (zero scripted fallback)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

import httpx
from pydantic import Field

from genesis_med.holdout_service.corpus import adequacy_flags
from genesis_med.llm.openai_compat import OpenAICompatibleAdapter
from genesis_med.llm.provider import (
    LLMMessage,
    LLMRequest,
    LLMTimeoutError,
    LLMTransportError,
    MessageRole,
)
from genesis_med.orchestrator.prompts import ScientificRole, system_prompt
from genesis_med.schemas import Contrast, DomainModel, ResearchPlan, RunBudget, scope_digest
from genesis_med.stat_engine import CovariateColumn, DEConfig, Smyth2004Runner
from genesis_med.stat_engine.bh import bh_adjust
from genesis_med.stat_engine.bootstrap import BootstrapConfig, cluster_bootstrap
from genesis_med.stat_engine.gsea import GENE_SET_VERSION, GSEAConfig, run_gsea
from genesis_med.stat_engine.protocol import EFFECT_THRESHOLD, METHOD_VERSION, Q_THRESHOLD
from genesis_med.stat_engine.registry import build_registry
from genesis_med.stat_engine.score import (
    Completeness,
    Risks,
    ScoreEvidence,
    load_score_rules,
    score_candidates,
)
from genesis_med.tools.broker import EUTILS, parse_xml
from genesis_med.validator.policy import Policy

from .datasets import DatasetAudit, DatasetRegistry, LoadedBundle, LoadedCohort
from .llm_config import LLMConfigStore

_THAI_RE: Final = re.compile(r"[\u0E00-\u0E7F]")
_PMID_RE: Final = re.compile(r"\bPMID[:\s#]*([1-9][0-9]{5,8})\b", re.IGNORECASE)
_FENCE_RE: Final = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_ENSEMBL_BASE_RE: Final = re.compile(r"^(ENS[A-Z]*G\d+)(?:[._]\d+)?$", re.IGNORECASE)
_HGNC_SYMBOL_RE: Final = re.compile(r"^[A-Z][A-Z0-9-]{1,12}$")
_SYNTHETIC_GENE_RE: Final = re.compile(r"^GENE\d+$", re.IGNORECASE)
_WORD_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_ENSEMBL_LOOKUP_URL: Final = "https://rest.ensembl.org/lookup/id"
_PUBMED_NOISE_WORDS: Final[frozenset[str]] = frozenset(
    {
        "holdout",
        "validation",
        "validate",
        "replication",
        "replicate",
        "discovery",
        "cohort",
        "cohorts",
        "dataset",
        "datasets",
        "analysis",
        "analyze",
        "compare",
        "comparison",
        "test",
        "testing",
        "check",
        "benchmark",
        "biomarker",
        "biomarkers",
        "exon",
        "exons",
        "expression",
        "differential",
        "differentially",
        "expressed",
        "genes",
        "gene",
        "top",
        "top-10",
        "candidate",
        "candidates",
        "group",
        "groups",
        "vs",
        "versus",
        "and",
        "or",
        "not",
        "the",
        "of",
        "in",
        "for",
        "with",
        "from",
        "on",
        "to",
        "using",
        "between",
        "study",
        "profile",
        "profiling",
        "data",
        "srr",
        "err",
        "rna-seq",
        "rnaseq",
        "bulk",
        "transcriptomics",
        "transcriptome",
        "level",
        "levels",
        "status",
    }
)
_GENERIC_CASE_LABELS: Final[frozenset[str]] = frozenset(
    {
        "case",
        "control",
        "normal",
        "tumor",
        "disease",
        "healthy",
        "treated",
        "untreated",
        "group1",
        "group0",
        "positive",
        "negative",
    }
)

LIVE_PHASES: Final[tuple[str, ...]] = (
    "01 AUTHORIZE",
    "02 RETRIEVE",
    "03 AUDIT DATA",
    "04 PLAN",
    "05 DISCOVER",
    "06 CHALLENGE",
    "07 LOCK",
    "08 REPLICATE",
    "09 REPORT",
)


class LiveRunRequest(DomainModel):
    dataset_id: str = Field(min_length=4, max_length=64)
    question: str = Field(min_length=3, max_length=2000)
    pubmed_query: str | None = Field(default=None, max_length=300)
    output_language: Literal["en", "th", "auto"] = "en"
    use_covariates: bool = True
    max_pubmed_results: int = Field(default=6, ge=0, le=10)


class PhaseEntry(DomainModel):
    phase: str
    status: Literal["pending", "running", "completed", "skipped", "failed"]
    detail: str = ""
    elapsed_ms: int = 0


class LLMTraceEntry(DomainModel):
    role: str
    phase: str
    requested_model: str
    returned_model: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: int
    prompt_preview: str
    response_text: str


class PubMedPaper(DomainModel):
    pmid: str
    title: str
    journal: str
    year: str
    url: str
    abstract_snippet: str
    abstract_excerpt: str = ""
    sha256: str


class GenePlotPoint(DomainModel):
    gene_id: str
    log2fc: float
    moderated_t: float
    p_value: float
    q_value: float
    significant: bool


class ResolvedGeneSymbol(DomainModel):
    base_id: str
    symbol: str


class LiveCandidateRow(DomainModel):
    gene_id: str
    gene_symbol: str | None = None
    direction: Literal["up", "down"]
    log2fc: float
    moderated_t: float
    p_value: float
    q_value: float
    ci_low: float
    ci_high: float
    bootstrap_b: float | None
    effect_e: float
    completeness_r: float
    penalty_p: float
    score_s: float


class HoldoutGeneRow(DomainModel):
    gene_id: str
    discovery_direction: Literal["up", "down"]
    measurable: bool
    log2fc: float | None = None
    moderated_t: float | None = None
    p_value: float | None = None
    q_value_bh: float | None = None
    direction_match: bool | None = None
    passes_stat_only: bool = False
    passes_with_flags: bool = False


class HoldoutSummary(DomainModel):
    status: Literal["unrun_no_holdout", "pass", "fail", "inconclusive", "no_candidates"]
    detail: str
    n_case: int = 0
    n_control: int = 0
    frozen_count: int = 0
    measurable_count: int = 0
    replicated_stat_only: int = 0
    replicated_with_flags: int = 0
    adequacy_flags: tuple[str, ...] = ()
    genes: tuple[HoldoutGeneRow, ...] = ()


class GSEAPathwayRow(DomainModel):
    pathway_id: str
    description: str
    es: float
    nes: float
    p_value: float
    q_value: float
    overlap_count: int


class VerificationSummary(DomainModel):
    passed: bool
    cited_pmids: tuple[str, ...]
    verified_pmids: tuple[str, ...]
    unverified_pmids: tuple[str, ...]
    referenced_top_genes: tuple[str, ...]
    policy_clean: bool
    notes: tuple[str, ...]


class LiveRunView(DomainModel):
    run_id: str
    created_at: str
    updated_at: str
    status: Literal["running", "completed", "blocked", "failed"]
    language: Literal["th", "en"]
    question: str
    dataset_audit: DatasetAudit
    model_requested: str
    models_returned: tuple[str, ...]
    provider_mode: Literal["live"] = "live"
    error: str | None = None
    phases: tuple[PhaseEntry, ...]
    pubmed_query_used: str | None = None
    pubmed_queries_tried: tuple[str, ...] = ()
    pubmed_error: str | None = None
    papers: tuple[PubMedPaper, ...] = ()
    resolved_gene_symbols: tuple[ResolvedGeneSymbol, ...] = ()
    biologist_notes: str = ""
    hypotheses: tuple[str, ...] = ()
    covariates_used: tuple[str, ...] = ()
    dropped_covariates: tuple[str, ...] = ()
    n_genes_tested: int = 0
    n_significant_genes: int = 0
    bootstrap_gene_count: int = 0
    registry_sha256: str | None = None
    volcano: tuple[GenePlotPoint, ...] = ()
    candidates: tuple[LiveCandidateRow, ...] = ()
    gsea_status: str = ""
    gsea_pathways: tuple[GSEAPathwayRow, ...] = ()
    nemesis_concerns: tuple[str, ...] = ()
    holdout: HoldoutSummary | None = None
    report_markdown: str = ""
    verification: VerificationSummary | None = None
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    llm_traces: tuple[LLMTraceEntry, ...] = ()


class LiveRunSummary(DomainModel):
    run_id: str
    created_at: str
    status: Literal["running", "completed", "blocked", "failed"]
    question: str
    dataset_name: str
    source_kind: Literal["upload", "synthetic_demo"]
    model_requested: str
    n_significant_genes: int
    n_candidates: int
    holdout_status: str
    total_tokens: int


def _extract_json_obj(raw: str) -> dict[str, object]:
    text = raw.strip()
    match = _FENCE_RE.match(text)
    if match is not None:
        text = match.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _extract_base_ensembl(gene_id: str) -> str | None:
    match = _ENSEMBL_BASE_RE.match(gene_id.strip())
    return match.group(1).upper() if match is not None else None


def _core_pubmed_terms(query: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for token in _WORD_RE.findall(query):
        low = token.lower()
        if len(low) < 2 or low in _PUBMED_NOISE_WORDS or low in seen:
            continue
        terms.append(token)
        seen.add(low)
    return terms


def _broaden_pubmed_queries(query: str, case_label: str) -> list[str]:
    cleaned = query.strip()
    out: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        c = " ".join(candidate.split()).strip()
        key = c.lower()
        if c and key not in seen and len(out) < 4:
            out.append(c)
            seen.add(key)

    if cleaned:
        add(cleaned)
    core = _core_pubmed_terms(cleaned)
    if core:
        joined = " ".join(core)
        if len(core) <= 2:
            add(f"{joined} gene expression")
            add(joined)
        else:
            add(joined)
            add(" ".join(core[:2]))
            acronyms = [t for t in core if t.isupper() and len(t) >= 3]
            add(acronyms[0] if acronyms else core[0])
    label = case_label.strip()
    if (
        len(label) >= 2
        and _WORD_RE.fullmatch(label) is not None
        and label.lower() not in _GENERIC_CASE_LABELS
    ):
        add(f"{label} gene expression")
        add(label)
    return out


def _resolve_ensembl_symbols(
    gene_ids: Sequence[str],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, str]:
    bases: list[str] = []
    seen: set[str] = set()
    for gid in gene_ids:
        base = _extract_base_ensembl(gid)
        if base is not None and base not in seen:
            bases.append(base)
            seen.add(base)
        if len(bases) >= 50:
            break
    if not bases:
        return {}
    try:
        with httpx.Client(transport=transport, timeout=10.0) as client:
            resp = client.post(
                _ENSEMBL_LOOKUP_URL,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                json={"ids": bases},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    out: dict[str, str] = {}
    for base in bases:
        entry = payload.get(base)
        if not isinstance(entry, dict):
            continue
        disp = entry.get("display_name")
        if isinstance(disp, str) and disp.strip():
            out[base] = disp.strip()
    return out


def _build_gene_targeted_queries(symbols: Sequence[str], base_query: str) -> list[str]:
    top_syms: list[str] = []
    seen: set[str] = set()
    for sym in symbols:
        s = sym.strip()
        if not s or s.upper() in seen or len(s) > 20:
            continue
        top_syms.append(s)
        seen.add(s.upper())
        if len(top_syms) >= 3:
            break
    if not top_syms:
        return []
    sym_clause = " OR ".join(top_syms)
    core = _core_pubmed_terms(base_query)
    acronyms = [t for t in core if t.isupper() and len(t) >= 3]
    disease = acronyms[0] if acronyms else " ".join(core[:2])
    queries: list[str] = []
    if disease:
        disease_clause = disease if len(disease.split()) == 1 else f"({disease})"
        queries.append(f"({sym_clause}) AND {disease_clause}")
    queries.append(" OR ".join(top_syms[:2]))
    return list(dict.fromkeys(queries))


def _merge_papers(
    primary: Sequence[PubMedPaper],
    secondary: Sequence[PubMedPaper],
    limit: int,
) -> tuple[PubMedPaper, ...]:
    if limit <= 0:
        return ()
    merged: list[PubMedPaper] = []
    seen: set[str] = set()
    for paper in (*primary, *secondary):
        if paper.pmid in seen:
            continue
        merged.append(paper)
        seen.add(paper.pmid)
        if len(merged) >= limit:
            break
    return tuple(merged)


def _fetch_pubmed_live(
    query: str,
    max_results: int,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[tuple[PubMedPaper, ...], str | None]:
    if max_results <= 0 or not query.strip():
        return (), None
    try:
        with httpx.Client(transport=transport, timeout=15.0) as client:
            r_search = client.get(
                f"{EUTILS}esearch.fcgi",
                params={
                    "db": "pubmed",
                    "term": query,
                    "retmax": str(max_results),
                    "retmode": "xml",
                },
            )
            r_search.raise_for_status()
            root = parse_xml(r_search.content)
            pmids = [
                el.text.strip()
                for el in root.findall("./IdList/Id")
                if el.text and el.text.strip()
            ]
            if not pmids:
                return (), None
            r_fetch = client.get(
                f"{EUTILS}efetch.fcgi",
                params={"db": "pubmed", "id": ",".join(pmids), "retmode": "xml"},
            )
            r_fetch.raise_for_status()
            art_root = parse_xml(r_fetch.content)
    except Exception as exc:
        return (), f"PubMed lookup failed: {type(exc).__name__}: {exc}"

    papers: list[PubMedPaper] = []
    for article in art_root.findall(".//PubmedArticle"):
        pmid_el = article.find(".//MedlineCitation/PMID")
        if pmid_el is None or not pmid_el.text:
            continue
        pmid = pmid_el.text.strip()
        title_el = article.find(".//ArticleTitle")
        title = "".join(title_el.itertext()).strip() if title_el is not None else f"PMID {pmid}"
        journal_el = article.find(".//Journal/Title")
        journal = journal_el.text.strip() if journal_el is not None and journal_el.text else ""
        year_el = article.find(".//JournalIssue/PubDate/Year")
        year = year_el.text.strip() if year_el is not None and year_el.text else ""
        abs_parts = [
            "".join(a.itertext()).strip() for a in article.findall(".//Abstract/AbstractText")
        ]
        full_abs = " ".join(p for p in abs_parts if p)
        snippet = full_abs[:360]
        excerpt = full_abs[:2000]
        body_hash = sha256(f"{pmid}|{title}|{snippet}".encode()).hexdigest()
        papers.append(
            PubMedPaper(
                pmid=pmid,
                title=title,
                journal=journal,
                year=year,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                abstract_snippet=snippet,
                abstract_excerpt=excerpt,
                sha256=body_hash,
            )
        )
    return tuple(papers), None


class LiveRunStore:
    """Durable SQLite storage for real live runs (never mixes with scripted benchmark ledger)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS live_runs ("
                "run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL)"
            )

    def save(self, view: LiveRunView) -> None:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO live_runs(run_id, created_at, body) VALUES (?, ?, ?)",
                (view.run_id, view.created_at, view.model_dump_json()),
            )

    def get(self, run_id: str) -> LiveRunView | None:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db:
            row = db.execute("SELECT body FROM live_runs WHERE run_id=?", (run_id,)).fetchone()
        return LiveRunView.model_validate_json(row[0]) if row is not None else None

    def list(self) -> tuple[LiveRunSummary, ...]:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db:
            rows = db.execute(
                "SELECT body FROM live_runs ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        out: list[LiveRunSummary] = []
        for (raw,) in rows:
            v = LiveRunView.model_validate_json(raw)
            out.append(
                LiveRunSummary(
                    run_id=v.run_id,
                    created_at=v.created_at,
                    status=v.status,
                    question=v.question,
                    dataset_name=v.dataset_audit.name,
                    source_kind=v.dataset_audit.source_kind,
                    model_requested=v.model_requested,
                    n_significant_genes=v.n_significant_genes,
                    n_candidates=len(v.candidates),
                    holdout_status=(
                        v.holdout.status if v.holdout is not None else "unrun_no_holdout"
                    ),
                    total_tokens=v.total_input_tokens + v.total_output_tokens,
                )
            )
        return tuple(out)


def _covariate_columns(cohort: LoadedCohort, names: Sequence[str]) -> tuple[CovariateColumn, ...]:
    return tuple(
        CovariateColumn(name=n, values=cohort.covariates[n])
        for n in names
        if n in cohort.covariates
    )


def _evaluate_holdout(
    frozen: Sequence[LiveCandidateRow],
    plan: ResearchPlan,
    holdout: LoadedCohort,
) -> HoldoutSummary:
    if not frozen:
        return HoldoutSummary(
            status="no_candidates",
            detail=(
                "No significant discovery candidates were locked, "
                "so holdout replication was skipped."
            ),
            n_case=holdout.preview.n_case,
            n_control=holdout.preview.n_control,
        )
    shared_covs = tuple(n for n in plan.covariates if n in holdout.covariates)
    h_plan = ResearchPlan(
        scope_id=plan.scope_id,
        question=plan.question,
        contrast=plan.contrast,
        covariates=shared_covs,
        method_version=METHOD_VERSION,
        q_threshold=Q_THRESHOLD,
        effect_threshold=EFFECT_THRESHOLD,
        gene_set_version=GENE_SET_VERSION,
    )
    de_cfg = DEConfig(
        plan=h_plan,
        gene_ids=holdout.gene_ids,
        expression=tuple(tuple(float(v) for v in row) for row in holdout.expression),
        disease=holdout.disease,
        covariates=_covariate_columns(holdout, shared_covs),
    )
    de_res = Smyth2004Runner().run_de(de_cfg)
    fitted = {g.gene_id: g for g in de_res.genes}
    measurable = [c for c in frozen if c.gene_id in fitted]
    p_map = {c.gene_id: fitted[c.gene_id].p_value for c in measurable}
    adj = bh_adjust(p_map) if p_map else None
    q_map = {r.gene_id: r.q_value for r in adj.adjusted} if adj is not None else {}
    meas_frac = len(measurable) / len(frozen)
    flags = adequacy_flags(
        holdout.preview.n_case, holdout.preview.n_control, (meas_frac, meas_frac)
    )
    rows: list[HoldoutGeneRow] = []
    for c in frozen:
        st = fitted.get(c.gene_id)
        if st is None:
            rows.append(
                HoldoutGeneRow(
                    gene_id=c.gene_id,
                    discovery_direction=c.direction,
                    measurable=False,
                )
            )
            continue
        rep_dir: Literal["up", "down"] = "up" if st.beta > 0 else "down"
        dir_match = rep_dir == c.direction
        q_val = q_map[c.gene_id]
        stat_ok = dir_match and (q_val <= Q_THRESHOLD)
        rows.append(
            HoldoutGeneRow(
                gene_id=c.gene_id,
                discovery_direction=c.direction,
                measurable=True,
                log2fc=round(st.beta, 6),
                moderated_t=round(st.moderated_t, 6),
                p_value=st.p_value,
                q_value_bh=q_val,
                direction_match=dir_match,
                passes_stat_only=stat_ok,
                passes_with_flags=(not flags) and stat_ok,
            )
        )
    stat_count = sum(1 for r in rows if r.passes_stat_only)
    strict_count = sum(1 for r in rows if r.passes_with_flags)
    if flags:
        status: Literal["pass", "fail", "inconclusive"] = "inconclusive"
        detail = (
            f"Adequacy flags triggered ({', '.join(flags)}); "
            f"statistical replication {stat_count}/{len(frozen)}."
        )
    elif strict_count == len(frozen):
        status = "pass"
        detail = (
            f"All {strict_count}/{len(frozen)} locked candidates replicated "
            "(BH q <= 0.05 & direction match)."
        )
    else:
        status = "fail"
        detail = (
            f"{strict_count}/{len(frozen)} locked candidates replicated in independent holdout."
        )
    return HoldoutSummary(
        status=status,
        detail=detail,
        n_case=holdout.preview.n_case,
        n_control=holdout.preview.n_control,
        frozen_count=len(frozen),
        measurable_count=len(measurable),
        replicated_stat_only=stat_count,
        replicated_with_flags=strict_count,
        adequacy_flags=flags,
        genes=tuple(rows),
    )


def _resolve_language(request: LiveRunRequest) -> Literal["en", "th"]:
    if request.output_language == "th":
        return "th"
    if request.output_language == "auto":
        return "th" if _THAI_RE.search(request.question) else "en"
    return "en"


class LivePipeline:
    """Executes real multi-agent scientific analysis with real LLM + stat_engine + PubMed."""

    def __init__(
        self,
        *,
        repo_root: Path,
        llm_store: LLMConfigStore,
        datasets: DatasetRegistry,
        runs: LiveRunStore,
        llm_transport: httpx.BaseTransport | None = None,
        pubmed_transport: httpx.BaseTransport | None = None,
        ensembl_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.llm_store = llm_store
        self.datasets = datasets
        self.runs = runs
        self.llm_transport = llm_transport
        self.pubmed_transport = pubmed_transport
        self.ensembl_transport = ensembl_transport
        self.policy = Policy.load(repo_root / "configs/policy.yaml")
        self.score_rules = load_score_rules(repo_root / "configs/score.yaml")

    def start_background(self, request: LiveRunRequest) -> LiveRunView:
        bundle = self.datasets.load(request.dataset_id)
        status = self.llm_store.public_status()
        if not status.configured:
            raise ValueError(
                "LLM is not configured yet. Open LLM Settings and add your API key/model."
            )
        lang = _resolve_language(request)
        now = datetime.now(UTC).isoformat()
        run_id = f"live-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
        phases = tuple(PhaseEntry(phase=p, status="pending") for p in LIVE_PHASES)
        initial = LiveRunView(
            run_id=run_id,
            created_at=now,
            updated_at=now,
            status="running",
            language=lang,
            question=request.question.strip(),
            dataset_audit=bundle.audit,
            model_requested=status.model,
            models_returned=(),
            phases=phases,
        )
        self.runs.save(initial)
        thread = threading.Thread(
            target=self._run_safe,
            args=(run_id, request, bundle),
            daemon=True,
        )
        thread.start()
        return initial

    def execute_sync(self, request: LiveRunRequest) -> LiveRunView:
        bundle = self.datasets.load(request.dataset_id)
        status = self.llm_store.public_status()
        if not status.configured:
            raise ValueError(
                "LLM is not configured yet. Open LLM Settings and add your API key/model."
            )
        lang = _resolve_language(request)
        now = datetime.now(UTC).isoformat()
        run_id = f"live-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
        view = LiveRunView(
            run_id=run_id,
            created_at=now,
            updated_at=now,
            status="running",
            language=lang,
            question=request.question.strip(),
            dataset_audit=bundle.audit,
            model_requested=status.model,
            models_returned=(),
            phases=tuple(PhaseEntry(phase=p, status="pending") for p in LIVE_PHASES),
        )
        self.runs.save(view)
        return self._run_safe(run_id, request, bundle)

    def _update_phase(
        self,
        view: LiveRunView,
        phase_name: str,
        status: Literal["pending", "running", "completed", "skipped", "failed"],
        detail: str = "",
        elapsed_ms: int = 0,
    ) -> LiveRunView:
        updated = tuple(
            PhaseEntry(phase=p.phase, status=status, detail=detail, elapsed_ms=elapsed_ms)
            if p.phase == phase_name
            else p
            for p in view.phases
        )
        out = view.model_copy(
            update={"phases": updated, "updated_at": datetime.now(UTC).isoformat()}
        )
        self.runs.save(out)
        return out

    def _call_llm(
        self,
        adapter: OpenAICompatibleAdapter,
        timeout: float,
        view: LiveRunView,
        *,
        role: str,
        phase: str,
        sys_prompt: str,
        user_payload: str,
        max_tokens: int = 16_384,
    ) -> tuple[str, LiveRunView]:
        req = LLMRequest(
            role=role,
            step=0,
            messages=(
                LLMMessage(role=MessageRole.SYSTEM, content=sys_prompt),
                LLMMessage(role=MessageRole.USER, content=user_payload),
            ),
        )
        budget = RunBudget(
            max_tokens=max_tokens,
            max_tool_calls=0,
            timeout_seconds=timeout,
            seed=20261222,
        )
        t0 = time.monotonic()
        resp = None
        last_err: Exception | None = None
        retry_delays = (2.0, 5.0, 10.0)
        for attempt in range(len(retry_delays) + 1):
            try:
                resp = adapter.complete(req, budget)
                break
            except LLMTransportError as exc:
                last_err = exc
                if exc.status_code in {429, 500, 502, 503, 504} and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                raise
            except LLMTimeoutError as exc:
                last_err = exc
                if attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                raise
        if resp is None:
            raise RuntimeError(f"LLM request failed: {last_err}")
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        returned = adapter.last_returned_model
        trace = LLMTraceEntry(
            role=role,
            phase=phase,
            requested_model=adapter.model,
            returned_model=returned,
            input_tokens=resp.usage.input_tokens,
            output_tokens=resp.usage.output_tokens,
            latency_ms=elapsed_ms,
            prompt_preview=user_payload[:600],
            response_text=resp.content,
        )
        models = tuple(sorted({*view.models_returned, *([returned] if returned else [])}))
        updated = view.model_copy(
            update={
                "models_returned": models,
                "total_input_tokens": view.total_input_tokens + resp.usage.input_tokens,
                "total_output_tokens": view.total_output_tokens + resp.usage.output_tokens,
                "llm_traces": (*view.llm_traces, trace),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        self.runs.save(updated)
        return resp.content, updated

    def _run_safe(self, run_id: str, request: LiveRunRequest, bundle: LoadedBundle) -> LiveRunView:
        view = self.runs.get(run_id)
        if view is None:
            raise RuntimeError(f"Missing initialized live run: {run_id}")
        current_phase = LIVE_PHASES[0]
        try:
            # 01 AUTHORIZE (Hard-No deterministic policy check)
            t0 = time.monotonic()
            view = self._update_phase(view, "01 AUTHORIZE", "running", "Checking safety policy...")
            violations = self.policy.check_request(request.question)
            if violations:
                codes = ", ".join(v.code for v in violations)
                view = self._update_phase(
                    view,
                    "01 AUTHORIZE",
                    "failed",
                    f"Blocked by research policy: {codes}",
                    int((time.monotonic() - t0) * 1000),
                )
                blocked = view.model_copy(
                    update={
                        "status": "blocked",
                        "error": f"Request refused by research boundary policy ({codes}). "
                        "GENESIS MED does not diagnose, prescribe, or process EHR/PII.",
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                )
                self.runs.save(blocked)
                return blocked
            adapter, timeout = self.llm_store.build_adapter(transport=self.llm_transport)
            view = self._update_phase(
                view,
                "01 AUTHORIZE",
                "completed",
                f"Policy passed. Live LLM ready ({adapter.model}).",
                int((time.monotonic() - t0) * 1000),
            )

            # 02 RETRIEVE (Real ARCHIVIST LLM -> Real NCBI PubMed E-utilities)
            current_phase = "02 RETRIEVE"
            t0 = time.monotonic()
            view = self._update_phase(
                view, current_phase, "running", "Asking ARCHIVIST LLM for PubMed query..."
            )
            if request.pubmed_query and request.pubmed_query.strip():
                query_used = request.pubmed_query.strip()
            else:
                arch_raw, view = self._call_llm(
                    adapter,
                    timeout,
                    view,
                    role=ScientificRole.ARCHIVIST.value,
                    phase=current_phase,
                    sys_prompt=system_prompt(ScientificRole.ARCHIVIST)
                    + "\nWrite a short 2-4 word PubMed topic query (disease + assay/omics only). "
                    "Do NOT include words like holdout, validation, biomarker, exon, or dataset. "
                    'Return ONLY JSON: {"query": "concise English PubMed search query"}.',
                    user_payload=json.dumps(
                        {
                            "question": request.question,
                            "dataset": bundle.audit.name,
                            "case_label": bundle.discovery.preview.case_label,
                            "control_label": bundle.discovery.preview.control_label,
                            "gene_style": bundle.discovery.preview.gene_id_style,
                            "sample_genes": list(bundle.discovery.preview.sample_genes[:5]),
                        },
                        ensure_ascii=False,
                    ),
                    max_tokens=4096,
                )
                arch_obj = _extract_json_obj(arch_raw)
                raw_q = arch_obj.get("query")
                query_used = (
                    raw_q.strip()[:200]
                    if isinstance(raw_q, str) and raw_q.strip()
                    else f"{bundle.discovery.preview.case_label} gene expression transcriptomics"
                )
            initial_query = query_used
            attempt_queries = (
                _broaden_pubmed_queries(initial_query, bundle.discovery.preview.case_label)
                if request.max_pubmed_results > 0
                else [initial_query]
            )
            queries_tried: list[str] = []
            papers: tuple[PubMedPaper, ...] = ()
            pm_err: str | None = None
            winning_query = initial_query
            for q_try in attempt_queries:
                queries_tried.append(q_try)
                winning_query = q_try
                papers, pm_err = _fetch_pubmed_live(
                    q_try, request.max_pubmed_results, transport=self.pubmed_transport
                )
                if papers or pm_err is not None:
                    break
            query_used = winning_query
            view = view.model_copy(
                update={
                    "pubmed_query_used": query_used,
                    "pubmed_queries_tried": tuple(queries_tried),
                    "pubmed_error": pm_err,
                    "papers": papers,
                }
            )
            if pm_err is not None:
                detail_ret = f"Query '{query_used}' ({pm_err})"
            elif len(queries_tried) > 1 and papers:
                detail_ret = (
                    f"Initial query '{initial_query}' returned 0; "
                    f"auto-broadened to '{query_used}' -> {len(papers)} PubMed paper(s)."
                )
            else:
                detail_ret = f"Query '{query_used}' -> {len(papers)} PubMed paper(s)."
            view = self._update_phase(
                view, current_phase, "completed", detail_ret, int((time.monotonic() - t0) * 1000)
            )

            # 03 AUDIT DATA (Deterministic audit + real BIOLOGIST LLM)
            current_phase = "03 AUDIT DATA"
            t0 = time.monotonic()
            view = self._update_phase(
                view, current_phase, "running", "Auditing matrix and calling BIOLOGIST LLM..."
            )
            disc = bundle.discovery
            bio_raw, view = self._call_llm(
                adapter,
                timeout,
                view,
                role=ScientificRole.BIOLOGIST.value,
                phase=current_phase,
                sys_prompt=(
                    "You are BIOLOGIST in GENESIS MED. Review the uploaded dataset metadata "
                    "strictly from facts provided. Be concise (2-4 bullet points). "
                    "Never invent facts or sample counts."
                ),
                user_payload=json.dumps(
                    {
                        "question": request.question,
                        "discovery_audit": disc.preview.model_dump(mode="json"),
                        "has_holdout": bundle.holdout is not None,
                        "holdout_audit": bundle.holdout.preview.model_dump(mode="json")
                        if bundle.holdout is not None
                        else None,
                    },
                    ensure_ascii=False,
                ),
                max_tokens=8192,
            )
            view = view.model_copy(update={"biologist_notes": bio_raw.strip()})
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                f"{disc.preview.n_samples} samples "
                f"({disc.preview.n_case} vs {disc.preview.n_control}), "
                f"{disc.preview.n_genes_used} genes.",
                int((time.monotonic() - t0) * 1000),
            )

            # 04 PLAN (Real HYPOTHESIS LLM -> locked ResearchPlan)
            current_phase = "04 PLAN"
            t0 = time.monotonic()
            view = self._update_phase(
                view, current_phase, "running", "Formulating hypotheses with HYPOTHESIS LLM..."
            )
            hyp_raw, view = self._call_llm(
                adapter,
                timeout,
                view,
                role=ScientificRole.HYPOTHESIS.value,
                phase=current_phase,
                sys_prompt=(
                    "You are HYPOTHESIS in GENESIS MED. Return ONLY JSON: "
                    '{"hypotheses": ["...", "..."]} with 2-3 concise, testable hypotheses '
                    "grounded strictly in the user's question and dataset metadata. "
                    "Do NOT copy unmeasured specific gene/cell-state names from paper titles."
                ),
                user_payload=json.dumps(
                    {
                        "question": request.question,
                        "contrast": f"{disc.preview.case_label} vs {disc.preview.control_label}",
                        "covariates_available": list(disc.preview.detected_covariates),
                        "pubmed_titles": [p.title for p in papers[:5]],
                    },
                    ensure_ascii=False,
                ),
                max_tokens=8192,
            )
            hyp_obj = _extract_json_obj(hyp_raw)
            hyps_raw = hyp_obj.get("hypotheses")
            hypotheses = (
                tuple(str(h).strip() for h in hyps_raw if str(h).strip())[:5]
                if isinstance(hyps_raw, list) and hyps_raw
                else (request.question.strip(),)
            )
            covs_used = disc.preview.detected_covariates if request.use_covariates else ()
            plan_base = ResearchPlan(
                scope_id=None,
                question=request.question.strip(),
                contrast=Contrast(
                    case=disc.preview.case_label,
                    control=disc.preview.control_label,
                ),
                covariates=covs_used,
                method_version=METHOD_VERSION,
                q_threshold=Q_THRESHOLD,
                effect_threshold=EFFECT_THRESHOLD,
                gene_set_version=GENE_SET_VERSION,
            )
            view = view.model_copy(
                update={"hypotheses": hypotheses, "covariates_used": covs_used}
            )
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                f"{len(hypotheses)} hypothesis(es), covariates={list(covs_used) or ['none']}.",
                int((time.monotonic() - t0) * 1000),
            )

            # 05 DISCOVER (Smyth2004Runner + BH + 200x cluster_bootstrap + score + GSEA)
            current_phase = "05 DISCOVER"
            t0 = time.monotonic()
            view = self._update_phase(
                view,
                current_phase,
                "running",
                "Running empirical Bayes DE, BH FDR, bootstrap & GSEA...",
            )
            de_cfg = DEConfig(
                plan=plan_base,
                gene_ids=disc.gene_ids,
                expression=tuple(tuple(float(v) for v in row) for row in disc.expression),
                disease=disc.disease,
                covariates=_covariate_columns(disc, covs_used),
            )
            de_res = Smyth2004Runner().run_de(de_cfg)
            sig_genes = [g for g in de_res.genes if g.discovery]
            sorted_genes = sorted(de_res.genes, key=lambda g: (g.p_value, -abs(g.beta)))

            # Bootstrap on top candidate pool (all genes if <= 250, else top 160 by p-value).
            if len(de_res.genes) <= 250:
                boot_pool = list(disc.gene_ids)
                boot_expr = disc.expression
            else:
                keep_names = {g.gene_id for g in sorted_genes[:160]}
                keep_idx = [i for i, g in enumerate(disc.gene_ids) if g in keep_names]
                boot_pool = [disc.gene_ids[i] for i in keep_idx]
                boot_expr = disc.expression[keep_idx]

            boot_de_cfg = DEConfig(
                plan=plan_base,
                gene_ids=tuple(boot_pool),
                expression=tuple(tuple(float(v) for v in row) for row in boot_expr),
                disease=disc.disease,
                covariates=_covariate_columns(disc, covs_used),
            )
            boot_res = cluster_bootstrap(
                BootstrapConfig(
                    de=boot_de_cfg,
                    task_id=bundle.audit.dataset_id,
                    subject_ids=disc.subject_ids,
                )
            )
            boot_map = {g.gene_id: g.b for g in boot_res.genes}

            risks = Risks(
                batch_fully_confounded=bool(disc.preview.batch_confounded),
                subject_independence_unverified=(disc.preview.donor_duplicate_count > 0),
                ambiguous_probe_mapping=False,
                gene_missingness=0.0,
            )
            evidence_flags = tuple(
                ScoreEvidence(
                    gene_id=g.gene_id,
                    completeness=Completeness(
                        discovery_statistics_complete=True,
                        annotation_provenance=True,
                        cohort_manifest_audit_hash=True,
                        retrieved_literature_evidence=bool(papers),
                        no_unresolved_duplicate_batch_flag=not (
                            bool(disc.preview.batch_confounded)
                            or disc.preview.donor_duplicate_count > 0
                        ),
                    ),
                    risks=risks,
                )
                for g in de_res.genes
                if g.gene_id in boot_map
            )
            subset_de = de_res.model_copy(
                update={"genes": tuple(g for g in de_res.genes if g.gene_id in boot_map)}
            )
            selection = score_candidates(subset_de, boot_res, evidence_flags, self.score_rules)
            candidate_rows = tuple(
                LiveCandidateRow(
                    gene_id=c.gene_id,
                    direction=c.direction,
                    log2fc=round(c.log2fc, 6),
                    moderated_t=round(c.moderated_t, 6),
                    p_value=c.p_value,
                    q_value=c.q_value,
                    ci_low=round(c.ci_low, 6),
                    ci_high=round(c.ci_high, 6),
                    bootstrap_b=boot_map.get(c.gene_id),
                    effect_e=round(c.e, 4),
                    completeness_r=round(c.r, 4),
                    penalty_p=round(c.p, 4),
                    score_s=round(c.s, 4),
                )
                for c in selection.candidates
            )

            # Volcano points (cap 1200: significant + top p-value + evenly sampled tail).
            sig_ids = {g.gene_id for g in sig_genes}
            volcano_src = list(sorted_genes[:600])
            if len(sorted_genes) > 600:
                extra = [g for g in sorted_genes[600:] if g.gene_id in sig_ids]
                tail = sorted_genes[600:]
                step = max(1, len(tail) // 400)
                seen_v = {g.gene_id for g in volcano_src}
                for g in extra + tail[::step]:
                    if g.gene_id not in seen_v:
                        volcano_src.append(g)
                        seen_v.add(g.gene_id)
            volcano = tuple(
                GenePlotPoint(
                    gene_id=g.gene_id,
                    log2fc=round(g.beta, 6),
                    moderated_t=round(g.moderated_t, 6),
                    p_value=g.p_value,
                    q_value=g.q_value,
                    significant=g.discovery,
                )
                for g in volcano_src[:1200]
            )

            # GSEA against pinned GMT (honestly skipped if no symbol overlap).
            gsea_rows: tuple[GSEAPathwayRow, ...] = ()
            try:
                gsea_rep = run_gsea(
                    de_res, GSEAConfig(plan=plan_base, task_id=bundle.audit.dataset_id)
                )
                gsea_rows = tuple(
                    GSEAPathwayRow(
                        pathway_id=p.pathway_id,
                        description=p.description,
                        es=round(p.es, 4),
                        nes=round(p.nes, 4),
                        p_value=p.p_value,
                        q_value=p.q_value,
                        overlap_count=len(p.matched_genes),
                    )
                    for p in gsea_rep.pathways
                )
                gsea_status = (
                    f"{len(gsea_rows)} estimable pathway(s) from hallmark_core.gmt "
                    f"({len(gsea_rep.skipped)} skipped)."
                )
            except Exception as exc:
                gsea_status = f"Skipped GSEA ({exc})."

            # Post-DE annotation & targeted literature enrichment (after score_candidates:
            # zero leakage into candidate discovery ranking).
            base_symbols = _resolve_ensembl_symbols(
                [c.gene_id for c in candidate_rows], transport=self.ensembl_transport
            )
            resolved_symbol_rows = tuple(
                ResolvedGeneSymbol(base_id=k, symbol=v) for k, v in base_symbols.items()
            )
            if base_symbols:
                candidate_rows = tuple(
                    c.model_copy(
                        update={
                            "gene_symbol": base_symbols.get(_extract_base_ensembl(c.gene_id) or "")
                        }
                    )
                    for c in candidate_rows
                )
            target_syms: list[str] = []
            if base_symbols:
                seen_sym: set[str] = set()
                for c in candidate_rows:
                    if c.gene_symbol and c.gene_symbol not in seen_sym:
                        target_syms.append(c.gene_symbol)
                        seen_sym.add(c.gene_symbol)
            elif disc.preview.gene_id_style == "hgnc_symbol":
                for c in candidate_rows:
                    if (
                        _HGNC_SYMBOL_RE.match(c.gene_id) is not None
                        and _SYNTHETIC_GENE_RE.match(c.gene_id) is None
                    ):
                        target_syms.append(c.gene_id)
            targeted_added = 0
            if request.max_pubmed_results > 0 and target_syms:
                prev_pmids = {p.pmid for p in papers}
                targeted_queries = _build_gene_targeted_queries(target_syms, query_used)
                targeted_papers: tuple[PubMedPaper, ...] = ()
                targeted_winning = ""
                targeted_err: str | None = None
                for tq in targeted_queries:
                    queries_tried.append(tq)
                    targeted_winning = tq
                    targeted_papers, targeted_err = _fetch_pubmed_live(
                        tq, request.max_pubmed_results, transport=self.pubmed_transport
                    )
                    if targeted_papers or targeted_err is not None:
                        break
                if targeted_papers:
                    papers = _merge_papers(targeted_papers, papers, request.max_pubmed_results)
                    targeted_added = sum(1 for p in papers if p.pmid not in prev_pmids)
                    query_used = (
                        f"{query_used} | {targeted_winning}"
                        if len(papers) > len(targeted_papers)
                        else targeted_winning
                    )
                    pm_err = None

            discover_parts = [
                f"{len(sig_genes)} DE genes (q<=0.05, |log2FC|>=0.5), "
                f"Top-{len(candidate_rows)} scored."
            ]
            if resolved_symbol_rows:
                sym_preview = ", ".join(
                    f"{r.base_id}->{r.symbol}" for r in resolved_symbol_rows[:4]
                )
                discover_parts.append(
                    f"Mapped {len(resolved_symbol_rows)} symbol(s) ({sym_preview})."
                )
            if targeted_added > 0:
                discover_parts.append(
                    f"Targeted PubMed added {targeted_added} paper(s) ({len(papers)} total)."
                )
            view = view.model_copy(
                update={
                    "dropped_covariates": de_res.dropped_covariates,
                    "n_genes_tested": len(de_res.genes),
                    "n_significant_genes": len(sig_genes),
                    "bootstrap_gene_count": len(boot_pool),
                    "volcano": volcano,
                    "candidates": candidate_rows,
                    "resolved_gene_symbols": resolved_symbol_rows,
                    "papers": papers,
                    "pubmed_query_used": query_used,
                    "pubmed_queries_tried": tuple(queries_tried),
                    "pubmed_error": pm_err,
                    "gsea_status": gsea_status,
                    "gsea_pathways": gsea_rows,
                }
            )
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                " ".join(discover_parts),
                int((time.monotonic() - t0) * 1000),
            )

            # 06 CHALLENGE (Real NEMESIS Critic LLM)
            current_phase = "06 CHALLENGE"
            t0 = time.monotonic()
            view = self._update_phase(
                view, current_phase, "running", "Running NEMESIS Critic LLM..."
            )
            nem_raw, view = self._call_llm(
                adapter,
                timeout,
                view,
                role=ScientificRole.NEMESIS.value,
                phase=current_phase,
                sys_prompt=(
                    "You are NEMESIS, the skeptical peer-review critic in GENESIS MED. "
                    "Identify concrete methodological flaws, confounding/leakage risks, "
                    "feature/exon redundancy, small-N issues, or multiple-testing caveats. "
                    "NOTE: If `has_holdout` is true, Phase 08 REPLICATE runs AFTER this step, "
                    "so do NOT claim holdout results are missing. "
                    "Do NOT use LaTeX math syntax (no $...$); write plain text like N=83. "
                    'Return ONLY JSON: {"concerns": ["...", "..."]} (2-5 concise items).'
                ),
                user_payload=json.dumps(
                    {
                        "question": request.question,
                        "dataset_audit": disc.preview.model_dump(mode="json"),
                        "n_genes_tested": len(de_res.genes),
                        "n_significant_genes": len(sig_genes),
                        "dropped_covariates": list(de_res.dropped_covariates),
                        "top_candidates": [c.model_dump(mode="json") for c in candidate_rows],
                        "resolved_gene_symbols": [
                            r.model_dump(mode="json") for r in resolved_symbol_rows
                        ],
                        "has_holdout": bundle.holdout is not None,
                        "pubmed_count": len(papers),
                        "pubmed_titles": [p.title for p in papers[:5]],
                    },
                    ensure_ascii=False,
                ),
                max_tokens=16_384,
            )
            nem_obj = _extract_json_obj(nem_raw)
            concerns_raw = nem_obj.get("concerns")
            concerns = (
                tuple(str(c).strip() for c in concerns_raw if str(c).strip())[:8]
                if isinstance(concerns_raw, list) and concerns_raw
                else (nem_raw.strip()[:400],)
            )
            view = view.model_copy(update={"nemesis_concerns": concerns})
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                f"{len(concerns)} critique item(s) recorded.",
                int((time.monotonic() - t0) * 1000),
            )

            # 07 LOCK (Immutable digest before holdout evaluation)
            current_phase = "07 LOCK"
            t0 = time.monotonic()
            scope_id = scope_digest(
                {
                    "task_id": bundle.audit.dataset_id,
                    "snapshot_sha": bundle.audit.discovery_sha256,
                    "arm": "C",
                    "seed": 20261222,
                    "plan_sha256": plan_base.plan_sha256,
                }
            )
            locked_plan = ResearchPlan(
                scope_id=scope_id,
                question=plan_base.question,
                contrast=plan_base.contrast,
                covariates=plan_base.covariates,
                method_version=plan_base.method_version,
                q_threshold=plan_base.q_threshold,
                effect_threshold=plan_base.effect_threshold,
                gene_set_version=plan_base.gene_set_version,
            )
            locked_selection = selection.model_copy(update={"plan_sha256": locked_plan.plan_sha256})
            reg = build_registry(locked_plan, locked_selection).lock()
            view = view.model_copy(update={"registry_sha256": reg.registry_sha256})
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                f"Locked {len(candidate_rows)} candidates (SHA-256 {reg.registry_sha256[:12]}...).",
                int((time.monotonic() - t0) * 1000),
            )

            # 08 REPLICATE (Real holdout DE if uploaded; honest unrun_no_holdout otherwise)
            current_phase = "08 REPLICATE"
            t0 = time.monotonic()
            if bundle.holdout is not None:
                view = self._update_phase(
                    view,
                    current_phase,
                    "running",
                    "Evaluating locked candidates on holdout file...",
                )
                holdout_sum = _evaluate_holdout(candidate_rows, locked_plan, bundle.holdout)
                view = view.model_copy(update={"holdout": holdout_sum})
                view = self._update_phase(
                    view,
                    current_phase,
                    "completed",
                    f"{holdout_sum.status}: {holdout_sum.detail}",
                    int((time.monotonic() - t0) * 1000),
                )
            else:
                holdout_sum = HoldoutSummary(
                    status="unrun_no_holdout",
                    detail="No independent holdout file was uploaded; discovery-only analysis.",
                    frozen_count=len(candidate_rows),
                )
                view = view.model_copy(update={"holdout": holdout_sum})
                view = self._update_phase(
                    view,
                    current_phase,
                    "skipped",
                    "No holdout file uploaded (honestly marked unrun).",
                    int((time.monotonic() - t0) * 1000),
                )

            # 09 REPORT (Real synthesis LLM + deterministic PMID/gene verifier)
            current_phase = "09 REPORT"
            t0 = time.monotonic()
            view = self._update_phase(
                view,
                current_phase,
                "running",
                "Synthesizing grounded report & verifying citations...",
            )
            lang_label = "Thai (ภาษาไทย)" if view.language == "th" else "English"
            report_text, view = self._call_llm(
                adapter,
                timeout,
                view,
                role=ScientificRole.EXPERIMENTER.value,
                phase=current_phase,
                sys_prompt=(
                    f"You are the synthesis scientist in GENESIS MED. Write a clear, concise "
                    f"research report in {lang_label} using plain Markdown sections "
                    "(### Summary, ### Top Candidates, ### Literature Context, "
                    "### Critic & Caveats, ### Holdout). "
                    "FORMATTING RULES: Do NOT use LaTeX math syntax (NEVER wrap N=83 or any "
                    "variable in $ signs; no $...$, no \\log_2, no \\text{}, no \\times); "
                    "write plain readable numbers like "
                    "log2FC = 4.60, p = 4.70e-19, BH q = 6.27e-16. "
                    "STRICT GROUNDING RULES: Only cite PMIDs listed in `papers` formatted as "
                    "`PMID:<id>`. Read each paper's `abstract_excerpt` carefully: accurately "
                    "describe what each paper actually studied (do NOT lump unrelated papers "
                    "into one generic claim), and EXPLICITLY flag any directional contradiction "
                    "(e.g., if a paper reports a Top candidate gene as down-regulated while our "
                    "dataset shows it up-regulated). Only report gene numbers copied verbatim "
                    "from `top_candidates` / `holdout`; include `gsea_status`, holdout "
                    "`q_value_bh`, and `holdout_dropped_unmatched_samples` (if > 0). "
                    "Do NOT mention unmeasured "
                    "genes from preliminary hypotheses unless present in `top_candidates`. "
                    "If a candidate has a non-null `gene_symbol` (resolved via Ensembl REST), "
                    "cite the feature ID together with its symbol "
                    "(e.g. ENSG00000164266_620983 (SPINK1)). Never invent missing holdout results, "
                    "and explicitly state this is research-only (not medical advice). "
                    f"OUTPUT LANGUAGE: You MUST write ALL prose in {lang_label} "
                    "(keep gene IDs, PMID:<id>, and numbers in standard ASCII)."
                ),
                user_payload=json.dumps(
                    {
                        "question": request.question,
                        "dataset": disc.preview.model_dump(mode="json"),
                        "holdout_dropped_unmatched_samples": (
                            bundle.holdout.preview.dropped_unmatched_samples
                            if bundle.holdout is not None
                            else 0
                        ),
                        "hypotheses": list(hypotheses),
                        "n_genes_tested": len(de_res.genes),
                        "n_significant_genes": len(sig_genes),
                        "top_candidates": [c.model_dump(mode="json") for c in candidate_rows],
                        "resolved_gene_symbols": [
                            r.model_dump(mode="json") for r in resolved_symbol_rows
                        ],
                        "gsea_status": gsea_status,
                        "gsea_pathways": [p.model_dump(mode="json") for p in gsea_rows[:6]],
                        "nemesis_concerns": list(concerns),
                        "holdout": holdout_sum.model_dump(mode="json"),
                        "papers": [
                            {
                                "pmid": p.pmid,
                                "title": p.title,
                                "year": p.year,
                                "journal": p.journal,
                                "abstract_excerpt": p.abstract_excerpt or p.abstract_snippet,
                            }
                            for p in papers
                        ],
                    },
                    ensure_ascii=False,
                ),
                max_tokens=16_384,
            )

            valid_pmids = {p.pmid for p in papers}
            cited = tuple(sorted(set(_PMID_RE.findall(report_text))))
            verified_pmids = tuple(p for p in cited if p in valid_pmids)
            unverified_pmids = tuple(p for p in cited if p not in valid_pmids)
            ref_genes = tuple(c.gene_id for c in candidate_rows if c.gene_id in report_text)
            rep_violations = self.policy.check_request(report_text)
            policy_clean = not any(
                v.code in {"diagnosis", "medication", "ehr", "pii"} for v in rep_violations
            )
            notes: list[str] = []
            if unverified_pmids:
                notes.append(
                    f"Unverified PMID(s) detected in draft: {', '.join(unverified_pmids)}."
                )
            if not papers:
                notes.append("No PubMed papers were retrieved for citation cross-check.")
            if not policy_clean:
                notes.append(
                    "Policy warning triggered on draft report: "
                    + ", ".join(v.code for v in rep_violations)
                )
            verification = VerificationSummary(
                passed=(not unverified_pmids and policy_clean),
                cited_pmids=cited,
                verified_pmids=verified_pmids,
                unverified_pmids=unverified_pmids,
                referenced_top_genes=ref_genes,
                policy_clean=policy_clean,
                notes=tuple(notes),
            )
            view = view.model_copy(
                update={
                    "report_markdown": report_text.strip(),
                    "verification": verification,
                    "status": "completed",
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            view = self._update_phase(
                view,
                current_phase,
                "completed",
                f"Report ready ({len(verified_pmids)}/{len(cited)} PMIDs verified).",
                int((time.monotonic() - t0) * 1000),
            )
            return view
        except LLMTransportError as exc:
            code_part = f" (HTTP {exc.status_code})" if exc.status_code is not None else ""
            err_msg = f"LLMTransportError{code_part}: {exc}"
            view = self._update_phase(view, current_phase, "failed", err_msg[:300], 0)
            failed = view.model_copy(
                update={
                    "status": "failed",
                    "error": err_msg[:600],
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            self.runs.save(failed)
            return failed
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            view = self._update_phase(view, current_phase, "failed", err_msg[:300], 0)
            failed = view.model_copy(
                update={
                    "status": "failed",
                    "error": err_msg[:600],
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            )
            self.runs.save(failed)
            return failed
