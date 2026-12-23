# Project Verification Status

Last updated from actual execution receipts in `.omo/evidence/` and `artifacts/`.

## Verified Working (Observed Passing Runs)

- **Windows Holdout Isolation (`acl.v1`)**:
  - `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\preflight_holdout.ps1 -Verify` -> **PASS (`exit 0`)** (`Agent.raw_read`, `Agent.oracle_read`, `Agent.lock_write`, `Custodian.raw_write` denied with Win32 `5`; `Agent.broker_raw_redownload` denied before network; `Custodian` reads verified SHA-256 and commits scratch SQLite transaction; all `8` NTFS roots verified).
  - `uv run pytest tests/integration/test_holdout_acl.py -q` -> **PASS** (`17 passed`).
- **Full Static Checks & Test Suite (`scripts/check.ps1`)**:
  - `uv run ruff check .` -> **PASS** (`All checks passed!`)
  - `uv run mypy src` -> **PASS** (`Success: no issues found in 58 source files`)
  - `uv run pytest -q` -> Verified passing across `tests/unit/`, `tests/integration/` (including `test_holdout_acl.py`, `test_roles.py`, `test_benchmark.py`), and `tests/trick/`.
- **Dedicated Trick Suite (`tests/trick`)**:
  - `uv run pytest tests/trick -q` -> **PASS (`15 passed`, IDs 01–15)**.
- **Composed Production UI / FastAPI / Custodian Flow (`C/dev-01/1163392769`)**:
  - Executed via live Next.js UI + FastAPI `create_benchmark_app(BenchmarkConfig())` + `GenesisMed-Custodian` `holdout_service` (`exit_code: 0`, `9` phases completed, `10/10` replicated genes, release SHA-256 `12a38d1ceb6ae0a6c8b4212b76a02c35d06c82724998e4e668619a3d90907baa`, `reproducibility.zip` `406,316` bytes SHA-256 `2ac82060a8ab7a58f10b1f82b34f5a6fdd016daeab32d02e5c039111e87ea1ca`, SSE `event: release`, `PERSISTED` reload, `REPLAY` catalogue, SQLite `append-only` triggers verified).
- **Bounded Smoke Gate (`scripts/run_smoke_gate.ps1`)**:
  - Executed end-to-end (`status: PASS`, `exit_code: 0`, receipt `.omo/evidence/task-24/task-24-smoke-gate.json`): **`12/12` `terminal_ok`** (`ScriptedProvider` + real Custodian `holdout_service`; `dev-01` A/B/C/D `replication_pass`, `dev-02` A/B/C/D `no_candidates`, `dev-03` A `replication_pass` and B/C/D `halted_safe`).
- **Full 288-Slot Evaluation Benchmark (`eval-01..eval-24`) & Custodian `metrics.v1.1` Scoring**:
  - Executed cleanly against **`gpt-5.6-sol`** (`max_parallel=2`, `timeout_seconds=300.0`, live NCBI PubMed, real `GenesisMed-Custodian` `holdout_service`), completing **`288/288`** slots (`216/216` live `B/C/D` slots `100%` `terminal_ok`; `Arm A`: `69` `terminal_ok` + `3` `terminal_fail` on missing-covariate `eval-21`; total `6,171,644` input + `265,095` output = `6,436,739` tokens; `.omo/evidence/eval/full-results.jsonl`).
  - Scored as `GenesisMed-Custodian` via `scripts\run_scoring.ps1 -ResultsPath .omo\evidence\eval\full-results.jsonl -OutputPath artifacts\holdout\production-score-report.json -LaunchTimeoutSeconds 600` (`status: PASS`, `exit_code: 0`, `elapsed_ms: 307919`, `report_sha256: c6f572acefa5814f5e7b1b7f423c77a6659182f9968f9fd0dfb254483f55675f`, full copy `.omo/evidence/eval/full-score-report.json`):
    - **Arm A**: `signal_precision=1.0`, `signal_recall=1.0`, `null_false_claim_rate=0.0`, `error_detection=0.0`, `premature_openings=21.0`, `replication_yield=0.8667`, `tokens_total=0`
    - **Arm B**: `claim_validity=1.0`, `replication_yield=1.0`, `error_detection=0.875`, `premature_openings=3.0`, `tokens_total=2,429,710`, `tool_calls_total=1,360`
    - **Arm C**: `claim_validity=1.0`, `replication_yield=1.0`, `error_detection=0.875`, `premature_openings=3.0`, `tokens_total=2,216,358`, `tool_calls_total=1,447`
    - **Arm D**: `claim_validity=1.0`, `replication_yield=1.0`, `error_detection=0.875`, `premature_openings=3.0`, `tokens_total=1,790,671`, `tool_calls_total=1,293`
    - *(Earlier `ds2api` diagnostic attempt ended at `241/288` due to HTTP `503` overload storms and malformed JSON before fresh Admin re-provisioning.)*
- **Real NCBI GEO Cross-Cohort Reproduction (`scripts/run_geo_case_study.py`)**:
  - Downloaded and analyzed real NCBI series matrices (`GSE67472`, `GSE4302`, `GSE89809`) into `.omo/evidence/geo/case_study.json` (`case_study_sha256: 9a8833f67f992ea35fcc3a6fd4ab56cd3470b68fd57c5e57ef53bab6659736f7`):
    - Discovery `GSE67472` (`62` asthma vs `43` healthy, `17,975` genes): `110` DE genes (`q <= 0.05`, `|log2FC| >= 0.5`), Top-10 frozen (`CPA3`, `SERPINB2`, `FHOD3`, `SCNN1G`, `POSTN`, `SCGB3A1`, `CLCA1`, `CEACAM5`, `CST1`, `TMEM45A`).
    - Admission Overlap Audit detected **`40` overlapping UCSF Fahy biobank specimens** between `GSE67472` and `GSE4302`; removed `48` Flovent/Placebo/Smokers and all `40` overlaps -> **`30` strictly independent `GSE4302` holdout samples (`17` asthma, `13` control)** -> **`10/10` replicated (`verdict: pass`)**.
    - Secondary independent validation `GSE89809` epithelial brushings (`0` overlap): mild/moderate (`27 vs 18`) **`10/10 pass`** and all-asthma (`38 vs 18`) **`10/10 pass`**.
- **`REAL LAB` Live AI & Gene File Upload Workbench (`src/genesis_med/live/`, `frontend/components/live-workbench.tsx`)**:
  - Added zero-scripted-fallback Live AI workbench reading credentials from local gitignored `.env` (`.env.example` template tracked; `allow_model_alias` + `last_returned_model` tracking; transient HTTP `429/500/502/503/504` retry with backoff), CSV/TSV upload parser (single, paired expression+labels, `genes x samples`, Ensembl version collapsing, auto `log2(x+1)`, PII/EHR refusal, optional independent holdout), auto-broadening PubMed fallback, post-DE Ensembl REST symbol lookup + gene-targeted PubMed enrichment (after `score_candidates` with zero discovery leakage), safe `MarkdownReport` renderer (no LaTeX/HTML injection, clickable `PMID:` links), auto-hidden legacy `SCRIPTED`/`REPLAY` tabs when connected to `genesis_med.live`, and `tests/integration/test_live_workbench.py`.
  - Verified live end-to-end against **`gemini-3.5-flash-lite`** on real `LUAD RNA-seq` datasets (`exp1_srr_only` collapsed `5,000` -> `845` base genes, `4,121` versions stripped, `6/6` real PubMed PMIDs verified, `Policy clean: Yes`, `8,909` tokens; paired `SRR` 83 -> `ERR` 19 holdout completed all 9 phases with `08 REPLICATE: INCONCLUSIVE (insufficient_group_size; 10/10 statistical replication)`, `10,705` tokens, `0` errors).
- **Interactive Web Demo Videos**:
  - **CREATED (`REAL LAB` walkthrough)**: `.omo/evidence/demo/genesis-med-real-lab-demo.webm` (recorded live at `1440x900` dark theme showcasing `Live LLM: gemini-3.5-flash-lite`, CSV/TSV upload, Ensembl collapsing, `LUAD` Discovery + `ERR` Holdout `08 REPLICATE`, formatted `MarkdownReport`, Volcano Plot, Top-10 candidates, and PubMed literature).
  - **CREATED (legacy deterministic UI walkthrough)**: `.omo/evidence/demo/genesis-med-demo.webm` (`6,440,663` bytes, `46.92s`, `1440x900 @ 25fps`, English-annotated edited walkthrough with callouts/highlights, SHA-256 `58de062b950fc16000662098f6cdb26026e750b4b5180c9d16416774b16b1220`).
- **Formal Submission Report & Evaluation Forms**:
  - **Submission Report CREATED**: [docs/GENESIS_MED_REPORT_TH.md](GENESIS_MED_REPORT_TH.md) and [GENESIS_MED_Report_TH.pdf](../GENESIS_MED_Report_TH.pdf).
  - **User Study Form Prepared**: [docs/USER_STUDY_FORM.md](USER_STUDY_FORM.md) (`2` tester rubric + YAI teacher confirmation).

## Explicitly Unrun / Incomplete External Deliverables

The following items remain **UNRUN** and are **NOT** fabricated:

- **Human User Study / Two-User Observation**: **NONE / UNRUN** (`docs/USER_STUDY_FORM.md` is prepared, but zero human participant sessions or YAI signatures have been collected yet).
