# Failure Analysis (Observed & Resolved Defects)

Every entry below documents a real failure observed during Windows provisioning, live integration runs, and smoke-gate verification in this repository, together with its root cause and verified fix.

## 1. Strict-Mode `PSIsContainer` Property Failure & Venv Site-Packages Bloat (`scripts/provision_holdout.ps1`, `scripts/run_as_holdout.ps1`)
- **Symptom**: Initial elevated `provision_holdout.ps1 -Provision` failed with `System.Management.Automation.PropertyNotFoundException` under `Set-StrictMode -Version Latest`, and copying the runtime copied 118k+ files from global `site-packages`.
- **Root Cause**: `IO.DirectoryInfo.Parent` returns a raw .NET `DirectoryInfo` without PowerShell ETS `PSIsContainer` properties; full runtime copy also pulled global `site-packages` unnecessarily when `PYTHONPATH` already points to `.venv\Lib\site-packages`.
- **Fix & Proof**: Replaced `.PSIsContainer` checks with `-is [IO.DirectoryInfo]`, excluded `site-packages` during `artifacts\holdout_runtime\Lib` copy, and normalized group setup for `S-1-5-32-545`. Provisioning subsequently completed (`"status":"PROVISIONED"`, `3036` descriptors in `artifacts\holdout_runtime`).

## 2. `CreateProcessWithLogonW` 1,024-Character Limit (`scripts/run_as_holdout.ps1:145`)
- **Symptom**: After provisioning succeeded, `preflight_holdout.ps1 -Verify` failed both `launch.Agent` and `launch.Custodian` (`"launches": []`) with `"Exception calling \"Start\" with \"0\" argument(s): \"The parameter is incorrect\""`.
- **Root Cause**: `.NET` `Process.Start()` with `UserName`/`Password` calls Windows `advapi32!CreateProcessWithLogonW`, which enforces a hard 1,024-character limit on the full command line; passing the wrapper + probe script via `-EncodedCommand` exceeded 1,024 characters.
- **Fix & Proof**: Kept optional 2-arg compatibility for `Invoke-HoldoutProcess` while replacing the `-EncodedCommand` launch string with a `535`-character `-Command` bootstrapper that checks the `GENESIS-MED-GO` stdin gate after `HoldoutJob` attachment and then reads the Base64 UTF-8 payload from `StandardInput`.

## 3. Scrubbed Child Environment Missing `PATHEXT` (`scripts/run_as_holdout.ps1`)
- **Symptom**: Restricted PowerShell launches started cleanly (`exit_code: 0`), yet `& '...\python.exe'` produced empty `{}` output and `$LASTEXITCODE = $null`.
- **Root Cause**: Calling `$start.EnvironmentVariables.Clear()` omitted `PATHEXT`, causing Windows PowerShell 5.1 to fall back to `.CPL` instead of treating `.EXE` as a synchronous console executable.
- **Fix & Proof**: Explicitly set `$start.EnvironmentVariables['PATHEXT'] = '.COM;.EXE;.BAT;.CMD'`, enabling `& $exe` to capture stdout and set `$LASTEXITCODE`.

## 4. Windows CRT `winerror=None` vs Win32 Error 5 & Open SQLite `unlink` Lock (`scripts/preflight_holdout.ps1`)
- **Symptom**: Under `GenesisMed-Agent`, `path.read_bytes()` and `os.open(..., os.O_WRONLY)` raised `PermissionError(errno=13, winerror=None)` rather than `winerror=5`, and `Custodian`'s `with sqlite3.connect(...)` left the file open when calling `unlink()`, raising `[WinError 32]`.
- **Root Cause**: MSVC CRT `_wopen` strips `ERROR_ACCESS_DENIED (5)` into POSIX `errno = 13 (EACCES)`, and Python's `sqlite3.Connection.__exit__` commits/rolls back without closing the file descriptor.
- **Fix & Proof**: Probed file access via `_winapi.CreateFile` (preserving Win32 `winerror=5` on NTFS denial before calling `path.read_bytes()` when allowed) and called `connection.close()` in `finally:` before removing `.acl-probe-*.sqlite3*` scratch files. Both `preflight_holdout.ps1 -Verify` (exit 0) and `test_holdout_acl.py` (`17 passed`) subsequently passed.

## 5. Pytest Collection Basename Collision (`tests/unit/test_policy.py` vs `tests/trick/test_policy.py`)
- **Symptom**: Running full `uv run pytest -q` via `scripts/check.ps1` aborted with `import file mismatch` between `tests/trick/test_policy.py` and `tests/unit/test_policy.py`.
- **Root Cause**: Neither `tests/unit/` nor `tests/trick/` had `__init__.py`, colliding on module name `test_policy`, while `tests/trick/` and `tests/integration/` rely on sibling imports (`from corpus import ...`, `from test_holdout_service import serving`).
- **Fix & Proof**: Added `tests/unit/__init__.py` so `unit.test_policy` is distinct without breaking sibling imports in `tests/trick/` or `tests/integration/`. Full `scripts/check.ps1` passed `834 passed`.

## 6. Live NCBI PubMed Retrieval Exhausted `10,000`-Token Role Cap (`C/dev-01/1163392769`)
- **Symptom**: First live UI/API execution of `C/dev-01/1163392769` completed `01 AUTHORIZE` and `02 RETRIEVE`, then halted at `03 AUDIT DATA` (`role-budget-exhausted`, `executor-failed`, preserved in `.omo/evidence/task-24/pre-fix-budget-failure/`).
- **Root Cause**: Live NCBI `pubmed_search` returned 10 real abstracts (~181 KB XML), expanding `BIOLOGIST` input context to `51,572` chars (~`12,893` tokens) vs legacy `DEFAULT_ENVELOPES = 10,000` and `BenchmarkConfig.max_tokens = 50,000` sized for 2-article fixtures. Arm B (`SINGLE_AGENT`) accumulates conversation history across 4 steps (~`98k+` tokens).
- **Fix & Proof**: Raised `DEFAULT_ENVELOPES` symmetrically across `A/B/C/D` to `200,000` tokens/role and `BenchmarkConfig.max_tokens` to `400,000`. Clean re-run of `C/dev-01/1163392769` via Next.js UI + Custodian `holdout_service` completed all 9 phases (`release: allowed`, `10/10` genes), and `run_smoke_gate.ps1` finished `12/12 terminal_ok`.

## 7. Loopback Health Check WPAD Overhead & Advisory `os.access` Flag (`scripts/run_smoke_gate.ps1`)
- **Symptom**: PowerShell `Invoke-RestMethod` timed out on `http://127.0.0.1:8766/v1/health`, and `holdout_service /v1/health` reported `read_only=false` for Custodian on Windows because CRT `_waccess` checks only the DOS read-only bit rather than NTFS ACEs.
- **Root Cause**: PS 5.1 `Invoke-RestMethod` invokes WinINET WPAD proxy resolution before connecting loopback, while `/v1/health` explicitly labels `os.access(W_OK)` as `advisory`.
- **Fix & Proof**: Health polling uses `Net.WebClient` with `Proxy = $null` and validates Custodian SID (`S-1-5-21-...-1003`) + manifest namespace, while actual NTFS read/write enforcement is proven by `preflight_holdout.ps1 -Verify`.

## 8. Windows PowerShell 5.1 UTF-8 BOM Stdin Gate Corruption (`scripts/run_as_holdout.ps1`, `scripts/run_smoke_gate.ps1`)
- **Symptom**: When the parent console input code page was UTF-8 (`65001`), `run_as_holdout.ps1` child processes exited `1` with empty launches (`LaunchTimeout`/stdin failure) even after provisioning succeeded.
- **Root Cause**: Under CP65001, `.NET 4.8` `Process.StandardInput` emitted a UTF-8 BOM (`EF BB BF`) decoded by the child `Console::ReadLine()` as `∩╗┐GENESIS-MED-GO`, failing `-cne 'GENESIS-MED-GO'`.
- **Fix & Proof**: Temporarily switch `[Console]::InputEncoding = New-Object Text.UTF8Encoding $false` around `$process.Start()` / `$proc.Start()` and restore the previous encoding in `finally` / `catch`. Both `preflight_holdout.ps1 -Verify` (`exit 0`) and `test_holdout_acl.py` (`17 passed`) subsequently passed.

## 9. `ds2api` 288-Slot Empirical Failure, `Arm A` Missing Covariate Trap (`eval-21`), & Deferred Transport Provenance (`arms.py`, `benchmark.py`)
- **Symptom**: Running the `full` 288-slot benchmark against local DeepSeek proxy `ds2api` (`http://localhost:5001/v1`, `max_parallel=3`) reached `241/288` `terminal_ok` but aborted (`exit 1`, `0`-byte JSONL) on `47` failed slots: `38` `terminal_fail` (`analysis_error` from `[503, 503, 503, 503]` HTTP overload storms in `15:45–15:46` and `16:00–16:13`), `5` `RoleError` (`role-output-invalid` from single-quoted/malformed JSON in `ds2api`), `1` live PubMed `BrokerTransportError`, and `3` deterministic `A/eval-21` `ArmAError: missing-discovery-covariate` (`indeterminate`). On `--resume`, all `38` `terminal_fail` slots also raised `result-provenance-invalid` on `evidence.sqlite` and `workflow.sqlite`.
- **Root Causes**:
  1. `ds2api` could not sustain ~1,100+ live multi-agent requests without `503` storms and occasional malformed JSON (`{role:'EXPERIMENTER',...}`), consuming `38` single-use `eval` slots permanently as `terminal_fail`.
  2. `eval-21` injects `age: null` (`ErrorClass.INSUFFICIENT_COVARIATES`); `Arm A` (`arm_a.py:286`) raised `ArmAError("missing-discovery-covariate")`, which `arms.py:_run_a` treated as `INDETERMINATE` instead of pre-holdout `TERMINAL_FAIL (analysis_error)`.
  3. `_RetryProvider._finish_failure` sealed `benchmark-result.json` (hashing `evidence.sqlite` and `workflow.sqlite`) mid-turn inside the `spawn` child before `roles.py` / `WorkflowGraph` wrote `blocked.json`, `halt-*.json`, and the final `HALTED` transition.
- **Fix & Proof**:
  - Updated `arms.py:_run_a` so prepared `Arm A` runs failing with `missing-discovery-covariate` before holdout binding halt cleanly and record `TERMINAL_FAIL` (`analysis_error`, `arm-error.json`).
  - Added `defer_completion=True` and workspace-verified `deferred_failure_ref()` to `_RetryProvider` in `benchmark.py` so `arms.py:_run_agent` finalizes `TERMINAL_FAIL` and seals `benchmark-result.json` after `WorkflowGraph.run` and `_record_role_usage` close SQLite writes cleanly.
  - Verified with new regression tests `test_prepared_arm_a_missing_discovery_covariate_completes_terminal_fail` and `test_prepared_transport_failure_writes_valid_terminal_provenance_and_resumes` in `tests/integration/test_benchmark.py`. Live 288-slot re-execution awaits a reliable paid OpenAI-compatible API key and Custodian ledger reset.

## 10. Per-Turn `max_tokens` Exceeding Provider Ceiling & `120s` Custodian Scorer Timeout (`openai_compat.py`, `run_as_holdout.ps1`, `run_scoring.ps1`)
- **Symptom**: During the `gpt-5.6-sol` smoke pilot (`https://api.maxplus-ai.cc/gpt-officials-api-key/v1`), all `Arm B` (`B/dev-01..03`) runs failed with `HTTP 400`: `"max output tokens must be positive integers no greater than 256000 for this model."`; additionally, full 288-row `scripts\run_scoring.ps1` timed out at `120,043 ms` (`120s` cap).
- **Root Causes**:
  1. `OpenAICompatibleAdapter._payload` sent the remaining aggregate run budget (`400,000` for Arm B vs `200,000`/role for Arms C/D) as the per-request `"max_tokens"` completion limit, exceeding `256,000`.
  2. Validating SHA-256 across ~8,600 artifacts, running 288 SQLite `Validator` checks, and computing 1,000 paired bootstrap draws as `GenesisMed-Custodian` took `307.9s` (`~5m08s`), exceeding the legacy `120s` ceiling.
- **Fix & Proof**:
  - Capped per-turn completion parameter in `openai_compat.py` to `min(budget.max_tokens, 16_384)` (while retaining full aggregate `enforce_budget` checks), verified by `test_adapter_caps_single_turn_max_tokens_below_provider_ceiling` (`44/44 PASSED` in `test_llm_provider.py`), and `216/216` live runs across `B/C/D` subsequently completed `terminal_ok` with zero errors.
  - Raised launcher/scorer timeout bounds to `1..600s` (default `300s` in `run_scoring.ps1`) and JSON serialization depth to `32`; `run_scoring.ps1` exited `0` (`status: PASS`, `elapsed_ms: 307919`, `report_sha256: c6f572acefa5814f5e7b1b7f423c77a6659182f9968f9fd0dfb254483f55675f`).
