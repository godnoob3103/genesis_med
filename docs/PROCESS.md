# Engineering & Verification Process

## 1. Repository Conventions

- **Uncommitted Delivery (`Commit: No`)**: All source modules, tests, configs, documentation, and `.omo/` evidence artifacts remain uncommitted in the working tree for operator inspection. Protected inputs (`data/holdout_locked/`, `oracle/`), DPAPI vault XML files (`.omo/secrets/`), and generated `artifacts/` are excluded via `.gitignore`.
- **No Fabricated Claims**: Prototype verification separates fixture tests (`tests/fixtures/`), real Windows restricted-identity probes (`preflight_holdout.ps1 -Verify`), bounded 12-slot `smoke` execution (`ScriptedProvider`), and explicitly unrun future evaluations (288-slot `full` matrix, live LLMs, real GEO cohorts, user study).

## 2. Gate Execution Order

1. **Administrator Provisioning**: Run `scripts\provision_holdout.ps1 -Provision -RepoRoot "A:\genesis_med"` once from an elevated prompt to create/bind `GenesisMed-Agent`, `GenesisMed-Custodian`, NTFS ACLs (`Boundary`, `Raw`, `State`, `AgentRuntime`, `Vault`), CPython stdlib copy (`artifacts\holdout_runtime`), and initial empty `artifacts\holdout\holdout.sqlite3`.
2. **Isolation Preflight (`acl.v1`)**: Run `scripts\preflight_holdout.ps1 -Verify`. Requires exit `0`, `provisioned: true`, and `PASS` across all 8 actual child probes (`Agent.raw_read`, `Agent.oracle_read`, `Agent.lock_write`, `Agent.broker_raw_redownload`, `Custodian.raw_read`, `Custodian.oracle_read`, `Custodian.lock_write`, `Custodian.raw_write`).
3. **Static & Test Suite (`scripts\check.ps1`)**: Runs `uv run ruff check .`, `uv run mypy src`, and `uv run pytest -q` (collecting `tests/unit/`, `tests/integration/` including `test_holdout_acl.py`, and `tests/trick/`).
4. **Composed UI/API Proof Before Smoke Saturation**: With an unconsumed `smoke` slot (`C/dev-01/1163392769`), launch Custodian `holdout_service`, FastAPI `create_benchmark_app(BenchmarkConfig())`, and Next.js frontend; authorize via the UI, inspect computed candidates, evidence graph, SSE release stream, `reproducibility.zip` hash, `PERSISTED` reload, and `REPLAY` catalogue.
5. **Bounded Smoke Gate (`scripts\run_smoke_gate.ps1`)**: Executes stages 1–3 followed by `uv run python -m genesis_med.eval.benchmark run --matrix smoke --resume` with `GenesisMed-Custodian` serving `holdout_service`, reusing completed UI slots (`skipped`) and running remaining smoke slots cleanly to `12/12 terminal_ok`.
6. **Final Audit (F1–F4)**: Verify plan compliance (F1), full `scripts\check.ps1` + quality inspection after all edits (F2), manual UI/API/CLI/Playwright/scoring QA (F3), and ideal-state mapping (F4).
