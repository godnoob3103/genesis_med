# F3 Evidence: Real Manual & Composed QA

**Verdict: PASS (`exit_code = 0`).**
All checks executed against real Administrator-provisioned Windows accounts (`GenesisMed-Agent`, `GenesisMed-Custodian`), NTFS ACLs, real Custodian `holdout_service`, FastAPI backend, Next.js frontend, and real Windows CLI entry points.

## 1. Live Composed UI / API / Custodian Flow (`C/dev-01/1163392769`)

- Receipt file: [composed-receipt.json](file:///a:/genesis_med/.omo/evidence/task-24/composed-receipt.json)
- Screenshots captured in `.omo/evidence/F3/`:
  - [ui-host-verified-final.png](file:///a:/genesis_med/.omo/evidence/F3/ui-host-verified-final.png)
  - [ui-desktop-results-1440.png](file:///a:/genesis_med/.omo/evidence/F3/ui-desktop-results-1440.png)
  - [ui-mobile-dark-390.png](file:///a:/genesis_med/.omo/evidence/F3/ui-mobile-dark-390.png)
  - [ui-replay-catalogue-1440.png](file:///a:/genesis_med/.omo/evidence/F3/ui-replay-catalogue-1440.png)
- Observed runtime proof:
  - Custodian `holdout_service` PID `40984`, identity `desktop-gnn3fta\genesismed-custodian` (`S-1-5-21-1665476330-317680127-4188986771-1003`), `allocation_count: 300`, namespace `genesis-med-production-v1.1`.
  - Workflow completed through `09 REPORT` (`status: completed`, `version: 21`, `mode: PERSISTED` after reload).
  - Exact release SHA-256 matched across UI, `/state`, `/results`, `/release`, SSE `event: release`, and ZIP `X-Release-SHA256`: `12a38d1ceb6ae0a6c8b4212b76a02c35d06c82724998e4e668619a3d90907baa`.
  - Downloaded bundle ([reproducibility.zip](file:///a:/genesis_med/.omo/evidence/F3/reproducibility.zip), `406,316` bytes, `74` entries) SHA-256 matched byte-for-byte between browser download and API `/bundle`: `2ac82060a8ab7a58f10b1f82b34f5a6fdd016daeab32d02e5c039111e87ea1ca`.
  - SQLite append-only triggers refused `UPDATE` and `DELETE` on `release_decisions` (`append-only`).
  - Refusal/error boundaries verified: clinical diagnosis request -> `422` (`policy-denied`), blank prompt -> `422`, unknown run -> `404`, stopped FastAPI backend through Next.js proxy -> `503` (`backend-unreachable`).

## 2. Playwright UI Integration Suite

- `cd frontend && npm run lint`: `Found 0 warnings and 0 errors.`
- `cd frontend && npm run test`: **`12 passed (3.6m)`** (`exit 0`, covers `boundaries.spec.ts` & `integration.spec.ts`).

## 3. Scoring CLI (`metrics` & `run_scoring.ps1`) QA Under Custodian & Operator Identities

1. Operator calling production scoring directly (`uv run --offline --no-sync python -m genesis_med.eval.metrics production ...`):
   - Returned `exit 2` (`NON_CUSTODIAN_EXIT=2`) with `{"status": "BLOCKED", "reason": "Custodian identity required", "production_scoring": false}`.
2. Direct `metrics fixture` (`uv run --offline --no-sync python -B -m genesis_med.eval.metrics fixture ...`) on authored fixture:
   - Exited `0`, `report_sha256: 796543e4889271a384cc097a8a773b2ce29af639e37ad60a46f4476778580ea7`, output file SHA-256 `C1BBD85E375517982DEAE3D5084AE00F31932D099A3FBCA8FE80338AC6F3BC5A`.
3. Custodian `metrics fixture` via `scripts\run_as_holdout.ps1` (`DESKTOP-GNN3FTA\GenesisMed-Custodian`, `pid: 25504`, `elapsed_ms: 2304`):
   - Exited `0`, output file SHA-256 `C1BBD85E375517982DEAE3D5084AE00F31932D099A3FBCA8FE80338AC6F3BC5A` (`FIXTURE_FILE_SHA_EQUAL=True`).
4. `scripts\run_scoring.ps1` invoked with non-full smoke JSONL (`13` lines, `matrix: smoke`):
   - Launched Custodian child (`pid: 32392`, `elapsed_ms: 2786`) and exited `1` honestly refusing incomplete non-full input (`{"status":"FAIL","schema_version":"metrics.v1.1","message":"Custodian scorer did not complete.",...}`).
   - Temporary scratch outputs removed after verification; `artifacts/holdout/` retains only `holdout.sqlite3`.

## 4. Final Post-Edit Full Gate (`scripts/run_smoke_gate.ps1`)

- Authoritative post-all-edits receipt: [smoke-gate-final.json](file:///a:/genesis_med/.omo/evidence/F3/smoke-gate-final.json) (`recorded_at_utc: 2026-12-14T03:09:33.2859048Z`, `status: PASS`, `exit_code: 0`, total duration `21m6s`):
  1. `preflight_holdout.ps1 -Verify`: `PASS` (`exit_code: 0`, `9222ms`; all 8 probes, 2 identities, DPAPI vault, and 8 ACL roots `PASS`; `Agent` PID `28516`).
  2. `scripts\check.ps1`: `PASS` (`exit_code: 0`, `1102773ms`; `ruff` `All checks passed!`, `mypy` `58 source files` clean, `pytest -q` **`837 passed in 1099.71s (0:18:19)`**).
  3. `uv run --offline --no-sync pytest tests\trick -q`: `PASS` (`exit_code: 0`, `140639ms`; **`15 passed in 138.95s (0:02:18)`**).
  4. `benchmark run --matrix smoke --resume`: `PASS` (`exit_code: 0`, `7804ms`; `custodian_service` PID `43160`, `count: 12`, `failed: 0`, `executed: 0`, `skipped: 12` idempotently resuming the verified `12/12` `terminal_ok` matrix from [task-24-smoke-gate.json](file:///a:/genesis_med/.omo/evidence/task-24/task-24-smoke-gate.json) where `11` executed + `1` skipped cleanly).
- Negative-path smoke-gate QA bundles retained from Task 24: [failure-blocked-qa.json](file:///a:/genesis_med/.omo/evidence/task-24/failure-blocked-qa.json) (`exit 2`, `status: BLOCKED`) and [failure-slot-qa.json](file:///a:/genesis_med/.omo/evidence/task-24/failure-slot-qa.json) (`exit 1`, `status: FAIL`, `failed: 1`).
- Documentation & CLI help checks (`task-25-genesis-med.md`): `check.ps1 -Help`, `run_benchmark.ps1 --help`, `holdout_service --help` -> `exit 0`; `geo fetch --accession GSE67472 --cache tests\fixtures\geo\cache --offline` -> `exit 0`.

## 5. Explicitly UNRUN / NOT CREATED Items

- **Full 288-Slot Evaluation Benchmark (`eval-01..eval-24`):** **UNRUN** (`metrics.v1.1` production scoring across 288 slots is also **UNRUN**).
- **Real External Live LLM Runs:** **UNRUN** (smoke benchmark used `ScriptedProvider`).
- **Real Clinical Cross-Cohort GEO Runs (`GSE67472`, `GSE4302`, `GSE89809`):** **UNRUN** beyond offline fixture fetch tests.
- **Human User Study / Demo Video / Final Submission Report:** **NONE / NOT CREATED**.
- **Git Commit:** **NOT COMMITTED** (`Commit: No`).
