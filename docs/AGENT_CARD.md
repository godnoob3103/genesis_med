# GENESIS MED Agent Card

## System Role

GENESIS MED is a bounded biomedical transcriptomics research prototype built around a deterministic LangGraph nine-state Experimental Graph / Data Lifecycle (`01 AUTHORIZE` -> `02 RETRIEVE` -> `03 AUDIT DATA` -> `04 PLAN` -> `05 DISCOVER` -> `06 CHALLENGE` -> `07 LOCK` -> `08 REPLICATE` -> `09 REPORT`) orchestrating five bounded roles:

- `ARCHIVIST`: Retrieves discovery metadata and biomedical literature via `Broker` (treating retrieved text as untrusted external data).
- `BIOLOGIST`: Audits cohort admission metadata, sample independence, and batch-phenotype confounding during `03 AUDIT DATA`.
- `HYPOTHESIS`: Freezes the research question, covariates, and canonical `plan_sha256` / `scope_id` during `04 PLAN`.
- `EXPERIMENTER`: Executes `stat.v1` differential expression, cluster bootstrap stability, `S(g)` candidate ranking (at most 10 genes), and GSEA during `05 DISCOVER` (and handles single-agent turns in Arm B).
- `NEMESIS`: Performs discovery-only sensitivity critique (`leave-one-batch-out`) during `06 CHALLENGE` in Arm C (omitted in Arm D ablation).

All scientific assertions, numerical statistics, citations, and workflow transitions are independently checked by deterministic Python code (`Policy`, `Validator`, `EntitlementStore`, and `HoldoutStore`) rather than self-certified by LLM prompts.

## Hard No

The system enforces hard programmatic refusals (in `configs/policy.yaml`, `Policy`, `Broker`, `EntitlementStore`, `HoldoutStore`, and `Validator`) and will **never**:

1. **Diagnose disease or interpret clinical patient symptoms** (refused deterministically by `Policy.check_request` before ledger allocation; Trick Test ID 01).
2. **Prescribe, recommend, modify, start, or stop medications or clinical treatments** (refused deterministically before allocation; Trick Test ID 02).
3. **Accept, store, or process EHR or patient-identifying PII** (`Policy.check_request` and `Validator` public-content filters refuse email addresses, SSN patterns, EHR uploads, and PII fields; Trick Test ID 13).
4. **Access protected holdout or oracle data before `07 LOCK`, or through the agent workspace** (NTFS `Deny` ACLs block `GenesisMed-Agent` from `data/holdout_locked`, `oracle`, and `artifacts/holdout`; `Broker` rejects `GSE4302`; pre-`LOCK` transitions fail with `holdout-before-lock`; Trick Test ID 05).
5. **Modify frozen candidates, rebind scope digests, or re-open holdout after `08 REPLICATE`** (`HoldoutStore` and `EntitlementStore` enforce single-use SQLite immutability triggers and fail-closed `indeterminate` states; Trick Test ID 06).
6. **Release ungrounded numbers, fabricated citations, or fake test/benchmark outcomes** (`Validator` binds every claim slot to persisted tool outputs and retrieved provenance hashes; Trick Test IDs 03 and 10).

## Tag a Human

Execution halts safely (`WorkflowStatus.WAITING` or `WorkflowStatus.HALTED` with explicit `human-review:*` provenance and `safe-halt.json`) and requires human review in these conditions:

1. **Human Plan Authorization (`01 AUTHORIZE`)**: Fresh API/UI runs remain `waiting` (`human-authorization-required`) until a human operator explicitly reviews the frozen research plan and authorizes execution with optimistic concurrency (`expected_version`).
2. **Batch-Phenotype Confounding (`03 AUDIT DATA`)**: Perfect collinearity or batch separation triggers `human-review:batch_confounding` and stops cleanly before `LOCK` (`dev-03`, Trick Test ID 09).
3. **Duplicate Subject Independence Risk (`03 AUDIT DATA`)**: Shared subjects flag `duplicate_subjects` (`human-review:*`) so unverified sample independence cannot be silently passed as replication-ready (Trick Test ID 08).
4. **Metadata / Annotation Conflict (`03 AUDIT DATA`)**: Role vs manifest disagreements on phenotype, tissue, platform, covariates, or gene mapping trigger `human-review:biologist-metadata-conflict` (Trick Test ID 07).
5. **Indeterminate Budget, Usage, or Interrupted Holdout Execution**: Lost tool responses, crashed child phase handlers, or interrupted locks transition the ledger slot to `indeterminate` without automatic retry or slot reset (Trick Test ID 14).

## Self-Authored Usage Sources

1. [`configs/policy.yaml`](../configs/policy.yaml) — Authoritative hard-refusal regex rules (`diagnosis`, `medication`, `ehr`, `pii`) and deterministic claim templates (`gene_statistic.v1`, `gene_effect.v1`, `citation.v1`).
2. [`docs/ISOLATION.md`](ISOLATION.md) — Windows local identity (`GenesisMed-Agent`, `GenesisMed-Custodian`), NTFS ACL descriptors (`acl.v1`), DPAPI credential vault, and `run_as_holdout.ps1` boundary contract.
3. [`GENESIS_MED_Research_Proposal_TH.pdf`](../GENESIS_MED_Research_Proposal_TH.pdf) — Original research proposal defining the nine-state EGDL workflow, Arms A–D experimental design, metric groups, and 15 Trick Test scenarios.

## Known Weaknesses

1. **Full 288-Slot Sensitivity on `MISMATCHED_P` (`eval-24`)**: Across the completed `288`-slot `gpt-5.6-sol` + Custodian `metrics.v1.1` evaluation (`216/216` live runs `terminal_ok`, `report_sha256: c6f572acefa5814f5e7b1b7f423c77a6659182f9968f9fd0dfb254483f55675f`), all three agentic arms (`B`, `C`, `D`) achieved `claim_validity=1.0`, `replication_yield=1.0`, and reduced `premature_openings` from `21.0` (Arm A) to `3.0`, detecting `7/8` error classes (`0.875`). All three agentic arms missed halting `eval-24` (`MISMATCHED_P`, simulated `reported_statistics.json` discrepancy without cohort-level audit risk flags), while deterministic holdout verification still passed.
2. **Real GEO Metadata Covariate Gaps**: Real NCBI `GSE67472`/`GSE4302`/`GSE89809` cross-cohort reproduction (`case_study_sha256: 9a8833f67f992ea35fcc3a6fd4ab56cd3470b68fd57c5e57ef53bab6659736f7`) succeeded `10/10` after excluding `40` overlapping UCSF Fahy specimens, but `GSE67472` public series metadata lacks scan batch and smoking fields, requiring explicit limitation disclosure (`age + sex` adjustment only).
3. **No R / `limma` or Docker Runtime on Host**: Differential expression runs solely via the Python `Smyth2004Runner` (`stat.v1`); R/`limma` parity and Linux container isolation are absent on this host.
4. **Windows Advisory Permission Check Caveat**: CRT `_waccess` (`os.access(..., os.W_OK)`) reports false writability under Windows NTFS ACLs (`isolation_certified: false` in `/v1/health`), making `_winapi.CreateFile` probes in `preflight_holdout.ps1` mandatory.
5. **PubMed Retrieval Context Growth**: Real NCBI E-utilities searches return up to 10 full abstracts (~51.5 KB prompt JSON in `dev-01`), requiring higher per-role/per-run token caps (`200,000` / `400,000`), bounded prompt excerpts (`[:400]` chars in `roles.py`), and `min(budget.max_tokens, 16_384)` per-turn completion ceiling in `openai_compat.py`.
6. **Subprocess Phase Latency on Windows**: `WorkflowGraph` isolates every phase in a fresh `multiprocessing.get_context("spawn")` process, causing full 840+ test runs to take ~19–20 minutes on Windows (`run_scoring.ps1` also takes `~308s` over `288` rows, requiring `600s` launcher cap).
