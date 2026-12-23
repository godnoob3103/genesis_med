# GENESIS MED

Bounded biomedical transcriptomics research prototype combining a **Live AI + CSV/TSV Gene Upload Workbench (`REAL LAB`)** (`genesis_med.live` with real OpenAI-compatible LLMs, live NCBI PubMed search, empirical Bayes DE, BH FDR, 200x cluster bootstrap, GSEA, Nemesis critique, and optional holdout replication) with a deterministic verification pipeline (`stat.v1`, `holdout.v1.1`, `acl.v1`, `entitlement.v1.1`, `metrics.v1.1`) across four experimental arms (`A`, `B`, `C`, `D`).

> **Research & Demo Boundary:** Research prototype only — not medical advice, clinical decision support, diagnosis, or prescription software. Never upload or submit clinical or EHR PII.
>
> **Important Unrun Scope:** Only the human **User Study** (`2` external evaluators + YAI teacher confirmation; forms prepared in [docs/USER_STUDY_FORM.md](docs/USER_STUDY_FORM.md)) remains **UNRUN** (`0` human sessions); the `REAL LAB` live web workbench (`gemini-3.5-flash-lite` + real `LUAD` RNA-seq upload & `SRR->ERR` holdout check), full `288`-slot Custodian `metrics.v1.1` evaluation (`gpt-5.6-sol`), real NCBI GEO cross-cohort reproduction (`GSE67472`, `GSE4302`, `GSE89809`), interactive demo videos, and Thai formal report are completed and verified. See [docs/STATUS.md](docs/STATUS.md).

---

## 1. Windows Setup

Prerequisites (verified on Windows x64):
- Python `>=3.12` (verified on Python `3.12.4`) and [`uv`](https://docs.astral.sh/uv/)
- Node.js / `npm` (verified on Node `v24.16.0`, npm `11.18.0`)

Install dependencies from the repository root (`A:\genesis_med`):

```powershell
Set-Location "A:\genesis_med"
uv sync
Push-Location frontend
npm ci
Pop-Location
```

Verify core CLI entry points (`--help` / `-Help`):

```powershell
uv run --offline --no-sync python -m genesis_med.live --help
uv run --offline --no-sync python -m genesis_med.eval.benchmark --help
uv run --offline --no-sync python -m genesis_med.eval.metrics --help
uv run --offline --no-sync python -m genesis_med.eval.arm_a --help
uv run --offline --no-sync python -m genesis_med.data_audit.geo --help
uv run --offline --no-sync python -m genesis_med.holdout_service --help
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\check.ps1 -Help
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_smoke_gate.ps1 -Help
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_scoring.ps1 -Help
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_benchmark.ps1 --help
```

---

## 2. Windows Holdout Isolation Provisioning (Administrator)

Windows NTFS isolation uses two unprivileged local principals (`GenesisMed-Agent` and `GenesisMed-Custodian`), DPAPI-encrypted launch credentials in `.omo\secrets\holdout\`, and SID-pinned ACLs documented in [docs/ISOLATION.md](docs/ISOLATION.md).

Run once from an **elevated Administrator** PowerShell session:

```powershell
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "A:\genesis_med\scripts\provision_holdout.ps1" -Provision -RepoRoot "A:\genesis_med"
powershell -NoProfile -ExecutionPolicy Bypass -File "A:\genesis_med\scripts\preflight_holdout.ps1" -Verify
```

Restricted one-shot launch wrapper (operator-only; see [docs/ISOLATION.md](docs/ISOLATION.md)):

```powershell
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "A:\genesis_med\scripts\run_as_holdout.ps1" -Role Custodian -ScriptBase64 "<UTF8_BASE64>" -RepoRoot "A:\genesis_med" -TimeoutSeconds 20
```

---

## 3. Ordinary Tests & Code Checks

Run the full lint, strict type check, and test suite (requires Administrator session when `A:\genesis_med` uses `Boundary` NTFS ACLs):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\check.ps1
```

Targeted Python and frontend checks:

```powershell
uv run --offline --no-sync ruff check .
uv run --offline --no-sync mypy src
uv run --offline --no-sync pytest tests\unit -q
uv run --offline --no-sync pytest tests\trick -q
uv run --offline --no-sync pytest tests\integration\test_holdout_acl.py -q
Push-Location frontend
npm run lint
npm run build
npm run test
Pop-Location
```

---

## 4. Local Web Demo (`REAL LAB` Live AI + Layer 1 UI)

### 4.1 `REAL LAB` — Real Live AI & CSV/TSV Gene File Upload (Recommended)

Zero scripted fallback. Uses any OpenAI-compatible endpoint (`Google Gemini`, `NVIDIA NIM`, `OpenAI API`, `Ollama Local`) with credentials stored strictly in local gitignored `.env` (see [.env.example](.env.example); never commit `.env`).

1. Copy `.env.example` to `.env` (or configure directly via the **LLM Settings** panel in the Web UI after starting):

```powershell
Copy-Item .env.example .env
# Edit .env locally with GENESIS_MED_LLM_BASE_URL, GENESIS_MED_LLM_MODEL, GENESIS_MED_LLM_API_KEY
```

2. Start the `REAL LAB` FastAPI backend (`18810`) and Next.js frontend (`18820`):

```powershell
uv run --offline --no-sync python -m genesis_med.live --host 127.0.0.1 --port 18810
```

In a second terminal:

```powershell
Push-Location frontend
$env:GENESIS_MED_API_URL = "http://127.0.0.1:18810"
npm run build
npm run start -- --port 18820
Pop-Location
```

Open `http://127.0.0.1:18820`:
- **LLM Settings:** Paste your API key (saved to local `.env` only, never sent back to the browser) and click **Save & Test Live Connection**. Supports `allow_model_alias` while recording both requested and returned model IDs.
- **Upload Gene CSV/TSV:** Supports single `samples x genes` tables (with `label`/`group`/`phenotype`), paired expression + `labels.csv`, `genes x samples` matrices (skips `Chr`/`Start`/`End` rows), optional Ensembl version collapsing (`.8`/`.4` → base ID), automatic `log2(x+1)` for large non-negative counts, PII/EHR column refusal, and optional **Holdout CSV/TSV** for independent `08 REPLICATE` validation.
- **Real 9-Phase Execution:** Runs `ARCHIVIST` → real NCBI PubMed E-utilities (with automatic query broadening when an initial query returns `0` papers), `BIOLOGIST`, `HYPOTHESIS`, `Smyth2004Runner` + BH FDR + 200x `cluster_bootstrap` + `score_candidates` + GSEA, post-DE Ensembl REST symbol resolution + gene-targeted PubMed enrichment (after locking discovery ranking), `NEMESIS` critic, immutable SHA-256 `LOCK`, optional holdout `REPLICATE` (`unrun_no_holdout` if omitted), and grounded Thai/English `REPORT` with PMID verification and JSON audit export. Legacy `SCRIPTED`/`REPLAY` tabs are hidden automatically when running against `genesis_med.live`.

### 4.2 Legacy `SCRIPTED` / `REPLAY` Deterministic Benchmark Demo

The `SCRIPTED` and `REPLAY` tabs remain available for deterministic CI/smoke verification against `BenchmarkHost` and `GenesisMed-Custodian` `holdout_service` (see `python -m genesis_med.holdout_service --help`):

```powershell
uv run --offline --no-sync python -m genesis_med.holdout_service --help
uv run --offline --no-sync python -c "import uvicorn; from genesis_med.eval.benchmark import BenchmarkConfig, create_benchmark_app; uvicorn.run(create_benchmark_app(BenchmarkConfig()), host='127.0.0.1', port=18810)"
```

*(Note: `SCRIPTED` mode replays disclosed fixture turns for deterministic testing without external LLM calls; always use **`REAL LAB`** for live AI analysis and user-uploaded gene files.)*

---

## 5. Bounded Smoke Gate (`dev-01..dev-03`, Scripted Provider)

Executes `preflight_holdout.ps1 -Verify`, `scripts\check.ps1`, `tests\trick` (15 binary safety/leakage tests), and the 12-slot `smoke` matrix (`--matrix smoke --resume`, scripted provider) with automated Custodian `holdout_service` management:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_smoke_gate.ps1
```

To enumerate or resume smoke slots directly via CLI wrapper:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_benchmark.ps1 run --matrix smoke --dry-run
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_benchmark.ps1 run --matrix smoke --resume
```

Fixed Arm A single-run entry point (requires caller hooks factory):

```powershell
uv run --offline --no-sync python -m genesis_med.eval.arm_a --help
```

---

## 6. Full Benchmark & Custodian Scoring

> **Verified Working (`report_sha256: c6f572acefa5814f5e7b1b7f423c77a6659182f9968f9fd0dfb254483f55675f`):** Executed full `288`-slot matrix (`eval-01..eval-24` x `A/B/C/D` x `3` seeds) against live **`gpt-5.6-sol`** (`216/216` live runs `terminal_ok`, `6,436,739` total tokens) and scored via `GenesisMed-Custodian` (`scripts\run_scoring.ps1`, `status: PASS`, `elapsed_ms: 307919`), saved in `.omo/evidence/eval/full-score-report.json`.

Reproduction / operator commands (`--provider openai-compat` reads `GENESIS_MED_LLM_*`):

```powershell
# Inspect dry-run matrix (non-mutating):
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_benchmark.ps1 run --matrix full --dry-run

# Execute full 288-slot matrix:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_benchmark.ps1 run --matrix full --authorize --provider openai-compat

# Production scoring as GenesisMed-Custodian:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_scoring.ps1 -ResultsPath .omo\evidence\eval\full-results.jsonl -OutputPath artifacts\holdout\production-score-report.json -LaunchTimeoutSeconds 600
```

Fixture arithmetic check for `metrics.v1.1` (non-production authored demonstrations only):

```powershell
uv run --offline --no-sync python -m genesis_med.eval.metrics fixture --help
```

---

## 7. Real GEO Cross-Cohort Reproduction

> **Verified Working (`case_study_sha256: 9a8833f67f992ea35fcc3a6fd4ab56cd3470b68fd57c5e57ef53bab6659736f7`):** Executed cleanly on real downloaded NCBI series matrices and annotations (`GSE67472` discovery `62` asthma / `43` control -> `40` UCSF Fahy overlapping specimens caught & excluded from `GSE4302` -> strictly independent `17` asthma / `13` control holdout **`10/10` pass**, plus independent `GSE89809` epithelial brushings **`10/10` pass** across both mild/moderate and all-asthma cohorts).

```powershell
# Verify or fetch discovery metadata (GSE4302 holdout accession is refused by Broker):
uv run --offline --no-sync python -m genesis_med.data_audit.geo fetch --accession GSE67472 --cache tests\fixtures\geo\cache --offline
uv run --offline --no-sync python -m genesis_med.data_audit.geo audit --accession GSE67472 --cache tests\fixtures\geo\cache --config configs\datasets.yaml

# Run real NCBI GEO cross-cohort reproduction script (writes .omo/evidence/geo/case_study.json):
uv run --offline --no-sync python scripts\run_geo_case_study.py
```

---

## 8. Additional Documentation & Submission Deliverables

- [GENESIS_MED_Report_TH.pdf](GENESIS_MED_Report_TH.pdf) / [docs/GENESIS_MED_REPORT_TH.md](docs/GENESIS_MED_REPORT_TH.md) — Formal Thai Technical & Evaluation Project Report
- [docs/USER_STUDY_FORM.md](docs/USER_STUDY_FORM.md) — Human User Study Evaluation & YAI Confirmation Form (**UNRUN**; ready for human testers)
- [docs/AGENT_CARD.md](docs/AGENT_CARD.md) — Agent roles, Hard No boundaries, Tag a Human triggers, sources, and weaknesses
- [docs/ISOLATION.md](docs/ISOLATION.md) — Windows local identity & NTFS ACL architecture (`acl.v1`)
- [docs/STAT_METHOD.md](docs/STAT_METHOD.md) — Empirical Bayes (`smyth2004-nonrobust-moment`), BH, bootstrap, and reference fixtures
- [docs/V1_V2.md](docs/V1_V2.md) — V1 delivered scope vs V2 deferred scope
- [docs/PROCESS.md](docs/PROCESS.md) — Development, verification, and release workflow
- [docs/FAILURE_ANALYSIS.md](docs/FAILURE_ANALYSIS.md) — Real failures observed, root causes, and verified fixes
- [docs/STATUS.md](docs/STATUS.md) — Current prototype verification status and explicit unrun items
