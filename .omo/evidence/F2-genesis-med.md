# F2 Evidence: Code Quality Review & Static/Test Sign-off

**Verdict: PASS (`Commit: No` — working tree intentionally left uncommitted for user inspection).**

## 1. Post-Final-Edit Verification Gates (All Run After Last Edit)

| Gate | Command | Result |
|---|---|---|
| Python lint | `uv run ruff check .` (inside `scripts\check.ps1`) | `All checks passed!` (`exit 0`) |
| Python static types | `uv run mypy src` (inside `scripts\check.ps1`) | `Success: no issues found in 58 source files` (`exit 0`) |
| Full Python test suite | `uv run pytest -q` (inside `scripts\check.ps1`) | `837 passed in 1099.71s (0:18:19)` (`exit 0`, includes `tests/integration/test_holdout_acl.py` & `tests/unit/test_docs.py`) |
| Dedicated trick suite | `uv run --offline --no-sync pytest tests\trick -q` | `15 passed in 138.95s (0:02:18)` (`exit 0`) |
| Frontend lint/format/types | `cd frontend && npm run lint` (`oxlint`, `oxfmt`, `tsc --noEmit`) | `Found 0 warnings and 0 errors.` (`exit 0`) |
| Frontend Playwright suite | `cd frontend && npm run test` | `12 passed (3.6m)` (`exit 0`) |
| Frontend production build | `cd frontend && npm run build` | `BUILD_EXIT=0` (Next.js 16.5.1) |

## 2. Working Tree & Diff Scope Audit

- Tracked modified file: `.gitignore` (`+5` lines ignoring `data/holdout_locked/`, `oracle/`, `artifacts/`).
- Untracked workspace additions since initial commit `202a030` (`chore: initial research proposal and OpenCode plan/prompts`): `README.md`, `pyproject.toml`, `uv.lock`, `configs/`, `data/`, `docs/`, `frontend/`, `scripts/`, `src/`, `tests/` (plus `.omo/` task/evidence records and `artifacts/`/`oracle/` ignored directories).
- Leftover test-temp directories observed in `git status -s` from earlier tasks (`genesis_med.omoevidencetask-12-verifyruntimepytest-tmp/`, `genesis_med.omoevidencetask-19-verifyruntimepytest-tmp/`, `.playwright-mcp/`) — left untouched as outside final QA scope.

## 3. Code Quality & Risk Checklist Audit

1. **Restricted-Identity Isolation (No Same-User Substitutes):**
   - `scripts/run_as_holdout.ps1` spawns `GenesisMed-Agent` (`S-1-5-21-1665476330-317680127-4188986771-1002`) and `GenesisMed-Custodian` (`S-1-5-21-1665476330-317680127-4188986771-1003`) via DPAPI-sealed credentials (`CreateProcessWithLogonW`, compact `-Command` under the 1,024-char limit, explicit `PATHEXT`).
   - `scripts/preflight_holdout.ps1` verifies Win32 `winerror: 5` access denials via `_winapi.CreateFile` for `Agent` on raw holdout data, oracle ground truth, holdout lock, and broker raw re-download, plus `Custodian.raw_write` denial and Custodian read/SQLite lock probes with clean `connection.close()` in `finally`.
2. **Custodian Scoring & Holdout Service Integrity:**
   - `holdout_service` rejects non-Custodian starts; `scripts/run_smoke_gate.ps1` verifies `identity_id` against Custodian SID rather than advisory `os.access`, and tears down the `HoldoutJob` cleanly removing `artifacts/holdout/holdout.sqlite3.lease`.
   - `genesis_med.eval.metrics` enforces Custodian identity (`exit 2`, `"Custodian identity required"`) for `production` scoring and refuses non-full inputs honestly (`run_scoring.ps1` exits `1` on smoke JSONL instead of extrapolating or fabricating 288-row results).
   - Overflowing metric totals are classified as `invalid` rather than coerced to finite numbers (`test_metrics.py::test_finite_seed_values_with_overflowing_totals_are_invalid_draws`).
3. **Symmetric Budget Fairness & Workflow Immutability:**
   - Raising `DEFAULT_ENVELOPES` to `200,000` tokens (`src/genesis_med/orchestrator/arms.py`) and `BenchmarkConfig.max_tokens` to `400,000` (`src/genesis_med/eval/benchmark.py`) was applied symmetrically across role configurations so Arms B/C/D keep identical budgets after real NCBI PubMed XML context sizing (`51,572` chars) was measured.
   - SQLite `release_decisions` append-only triggers refuse `UPDATE`/`DELETE` mutations; replay endpoints remain read-only (`mode: PERSISTED`, `/replays` `REPLAY`).
4. **No Orphaned Background Daemons or Lock Files:**
   - Verified no leftover `genesis_med` Python/Next.js/Custodian servers running (`Get-CimInstance Win32_Process`), and `artifacts/holdout/` contains only `holdout.sqlite3` (`200,704` bytes).
