# Windows holdout isolation (acl.v1)

Task 15 tooling implements two Windows local identities: `GenesisMed-Agent` and
`GenesisMed-Custodian`. A completed script implementation does not certify this host.
Only a real preflight PASS and a zero exit from the actual ACL integration test establish
the required isolation. Missing provisioning is BLOCKED, exit 2. An unsafe descriptor,
stale credential binding, failed child, wrong effective SID or wrong access result is
FAIL, exit 1. FAIL takes precedence over a missing launch credential.

The administrator and SYSTEM are trusted. The launch operator must use the same Windows
account and DPAPI profile that performed provisioning, from an administrator session.
Accounts must be distinct from that operator and have no explicit local group membership
except the standard Users group. These checks reject administrator or other extra-group
membership for either restricted account.

## Supported noninteractive administrator setup

From an existing elevated administrator session in `A:\genesis_med`, run this exact command:

```powershell
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "A:\genesis_med\scripts\provision_holdout.ps1" -Provision -RepoRoot "A:\genesis_med"
```

This command is provided for administrator handoff. Task 15's unattended implementation
run does not invoke it, elevate, open UAC, create accounts or change live ACLs. The script
requires `-Provision` and never requests a password. It generates cryptographically random
passwords in process, creates or enables the two accounts, rotates their passwords, and
persists PSCredential objects using Windows DPAPI through `Export-Clixml`. Stop existing
holdout processes before explicitly reprovisioning because password rotation invalidates
old launch capability. Extra local group membership causes setup to fail before rotation
of that account; the administrator must remove that membership.

Credentials live only at `A:\genesis_med\.omo\secrets\holdout\Agent.xml` and
`A:\genesis_med\.omo\secrets\holdout\Custodian.xml`. The adjacent `manifest.json` binds
the operator SID, current account SIDs, acl.v1 and absolute repository root. The vault and
every vault file have protected ACLs allowing only Administrators and SYSTEM. `.omo/` is
ignored by the existing `.gitignore`; never include the vault in evidence or bundles,
including encrypted XML. Evidence may record these paths, never their contents. Another
operator or machine must explicitly reprovision; copying XML does not transfer capability.
Scripts do not emit credential objects, passwords or detailed credential exceptions.

## ACL and runtime layout

| Path | Agent | Custodian | Administrators / SYSTEM |
| --- | --- | --- | --- |
| Repository, `data`, `artifacts` boundary directories | Read and execute | Read and execute | Full control |
| `data\holdout_locked` and all descendants | Deny full control | Read and execute | Full control |
| `oracle` and all descendants | Deny full control | Read and execute | Full control |
| `artifacts\holdout` and all descendants | Deny full control | Modify | Full control |
| `artifacts\runs` | Modify | Read and execute | Full control |
| `artifacts\holdout_runtime` and all descendants | Read and execute | Read and execute | Full control |
| `.omo\secrets\holdout` and descendants | No grant | No grant | Full control |

Provisioning replaces descriptors on these paths and existing protected descendants,
disables inherited broad permissions there, and sets Administrators as owner. Boundary
directories exclude Agent/Custodian delete-child rights that could otherwise replace a
protected root. Reparse points and redirected ancestors are refused. All ACL comparisons
use SIDs, including built-in Administrators and SYSTEM, without localized group names.
Existing ordinary source/runtime files retain their explicit descriptors; deploy trusted
code and a Python installation whose ordinary runtime is executable by both identities.
The operator and code deployment are trusted inputs to this mechanism.

Setup copies the installed venv's CPython executable, DLLs and standard library into
`artifacts\holdout_runtime` and protects that copy for both accounts. It uses existing
`.venv\Lib\site-packages` and `src` through an explicit child PYTHONPATH. This avoids a
dependency on access to the operator's private Python-installation directory, without
changing that directory or installing packages. The child environment excludes the
operator's environment variables and supplies only Windows runtime variables, executable
paths, Python paths, bytecode/user-site controls and writable role-local temp paths.

The conventional service database is
`A:\genesis_med\artifacts\holdout\holdout.sqlite3`. Setup creates an empty file if absent,
preserves an existing database, and never inserts allocations, reservations or scopes.
Configure Task 11's `ServiceConfig.database_path` to this path and `corpus_root` to
`A:\genesis_med`; configure trusted allocations separately. Custodian Modify on its
directory supports SQLite journals and the service's `.lease` file. Discovery writes
belong under `artifacts\runs`. No broad Users permission is needed on protected roots.

## Verification and result contract

Run both commands from `A:\genesis_med` after administrator setup:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\preflight_holdout.ps1 -Verify
uv run pytest tests/integration/test_holdout_acl.py -q
```

Use `UV_NO_SYNC=1`, `UV_OFFLINE=1` and `PYTHONDONTWRITEBYTECODE=1` for an offline verification
against the installed environment. Task evidence uses lane-local uv/Ruff/mypy/pytest/temp
directories. No dependencies are installed or synchronized by these scripts.

Preflight stdout is one JSON document with `schema_version`, `status`, `message`,
`provisioned`, `checks`, configured `identities`, actual `effective_identities`, `launches`,
`provisioning_command`, `verification_command`, and `fixture_evidence:false`. Per-check
status is PASS, FAIL, BLOCKED or UNRUN. `provisioned` means both enabled identities and the
bound launch vault are present; it does not imply safe ACLs. A missing required identity
produces exactly `BLOCKED: holdout identity not provisioned`, exit 2. Its eight actual
access probes stay UNRUN, and restricted effective identities stay null. Neither missing
identities nor a missing vault cause password prompts or an automatic setup attempt.

For provisioned accounts preflight checks every existing protected descriptor, boundary
descriptor, account membership, vault protection and binding before launching children.
The launcher uses the stored credential for the requested account. A stdin gate releases
the payload only after attaching the child to a Windows job with kill-on-close. Children
and descendants have a 20-second execution deadline, followed by bounded 5-second reaping
and stream-drain waits. Closing or killing the launcher closes its job handle and kills
attached descendants. Failed job attachment aborts before payload release. Launch stdout
and stderr are consumed internally; preflight reports process IDs, exits, deadlines and
sanitized failure checks. Launcher exceptions produce a generic JSON FAIL without secrets.

The real child wrapper reports its Windows SID and PID. Its separate Python child reports
its own SID and PID. Preflight requires both SIDs to equal the configured local-account
SID, requires separate caller/Agent/Custodian SIDs and verifies returned data:

| Real child probe | Required result |
| --- | --- |
| Agent raw holdout read | Win32 access denied (5) |
| Agent oracle read | Win32 access denied (5) |
| Agent existing lock database write-open | Win32 access denied (5) |
| Agent broker raw redownload of GSE4302 | Delivered broker's AccessDeniedError before network |
| Custodian raw holdout read | Nonempty bytes and SHA-256 equal to trusted observation |
| Custodian oracle read | Nonempty bytes and SHA-256 equal to trusted observation |
| Custodian raw holdout write-open | Win32 access denied (5) |
| Custodian existing lock write-open and SQLite transaction | Allowed open, real committed/read-back row in an owned sibling scratch DB |

File access probes use existing `dev-01` paths without returning raw contents. Write-open
checks write no bytes to existing files. The SQLite transaction uses a fresh nonce-named
`.acl-probe-*.sqlite3` in the lock directory, inherits its ACL, and deletes only that
probe's database/journal/WAL/SHM files. It does not open production tables or consume a
slot. Missing files and non-permission errors fail instead of masquerading as denial.

The broker probe calls the existing `Broker` and catalog. A socket tripwire makes any
unexpected network attempt fail locally. D-15 is broker-level defense in depth: this
does not install or certify a host firewall or general OS network-egress prohibition.
Task 11's health `isolation_certified:false` and advisory access listing remain advisory.

The ACL test stays in normal full-suite collection. Its fixture tests use in-memory ACLs
and task-owned temporary paths; their passing result cannot establish OS isolation.
The real test executes preflight and independently parses its schema, statuses, exits,
complete probe set and effective identities. BLOCKED invokes `pytest.exit` with code 2;
there is no skip marker or same-user substitute for real identity checks. Do not publish
a green full-suite or final isolation claim while this test is blocked.

## Restricted launcher interface

`run_as_holdout.ps1` accepts `-Role Agent|Custodian`, UTF-8 `-ScriptBase64`, `-RepoRoot`, and
`-TimeoutSeconds` (1 through 120). It is a trusted operator tool, never an exposed model
tool. For a non-secret identity query after setup:

```powershell
$payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('[Security.Principal.WindowsIdentity]::GetCurrent().User.Value'))
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File scripts\run_as_holdout.ps1 -Role Custodian -ScriptBase64 $payload -RepoRoot "A:\genesis_med" -TimeoutSeconds 20
```

The launcher returns an envelope containing actual child exit, timeout, PID, reaping,
elapsed time and streams. Its own exit is nonzero for a failed or timed-out child. A
caller must check the child result and SID, not just process creation or success text.
There is no generic HTTP, filesystem or shell tool exposed to the model by this tooling.
