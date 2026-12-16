import base64
import json
import subprocess
from pathlib import Path
from typing import Final, Literal, assert_never

import pytest
from pydantic import ValidationError

from genesis_med.schemas import DomainModel

ROOT: Final = Path(__file__).resolve().parents[2]
type Status = Literal["PASS", "BLOCKED", "FAIL", "UNRUN"]
REQUIRED: Final = frozenset({
    "Agent.raw_read", "Agent.oracle_read", "Agent.lock_write", "Agent.broker_raw_redownload",
    "Custodian.raw_read", "Custodian.oracle_read", "Custodian.lock_write", "Custodian.raw_write",
})


class Check(DomainModel):
    id: str
    status: Status
    detail: str


class Principal(DomainModel):
    name: str
    expected_sid: str


class Effective(DomainModel):
    name: str
    sid: str
    pid: int
    probe_pid: int | None = None
    probe_sid: str | None = None


class Launch(DomainModel):
    pid: int
    exit_code: int
    timed_out: bool
    reaped: bool
    elapsed_ms: int


class Report(DomainModel):
    schema_version: Literal["acl.v1"]
    status: Literal["PASS", "BLOCKED", "FAIL"]
    message: str
    provisioned: bool
    checks: tuple[Check, ...]
    identities: dict[str, Principal | None]
    effective_identities: dict[str, Effective | None]
    launches: tuple[Launch, ...]
    provisioning_command: str
    verification_command: str
    fixture_evidence: Literal[False]


def parse_preflight(stdout: str, exit_code: int) -> Report:
    report = Report.model_validate_json(stdout)
    checks = {check.id: check for check in report.checks}
    assert len(checks) == len(report.checks), "duplicate checks"
    assert checks.keys() >= REQUIRED, "missing actual identity probes"
    assert report.provisioning_command and report.verification_command
    match report.status:
        case "PASS":
            assert exit_code == 0 and report.provisioned
            assert all(check.status == "PASS" for check in report.checks)
            caller = report.effective_identities["caller"]
            assert caller is not None
            observed = {caller.sid}
            for role in ("Agent", "Custodian"):
                effective, expected = report.effective_identities[role], report.identities[role]
                assert effective is not None and expected is not None
                assert effective.sid == effective.probe_sid == expected.expected_sid
                assert effective.pid != effective.probe_pid
                observed.add(effective.sid)
            assert len(observed) == 3 and len(report.launches) == 2
            assert all(row.exit_code == 0 and row.reaped and not row.timed_out
                       for row in report.launches)
        case "BLOCKED":
            assert exit_code == 2
            assert not any(check.status == "FAIL" for check in report.checks)
            assert any(check.status == "BLOCKED" for check in report.checks)
        case "FAIL":
            assert exit_code == 1 and any(check.status == "FAIL" for check in report.checks)
        case unreachable:
            assert_never(unreachable)
    return report


def powershell(script: str, directory: Path) -> subprocess.CompletedProcess[str]:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-EncodedCommand", encoded], cwd=directory, capture_output=True, text=True,
        encoding="utf-8-sig", timeout=35, check=False,
    )


@pytest.fixture(scope="module")
def blocked_fixture(tmp_path_factory: pytest.TempPathFactory) -> subprocess.CompletedProcess[str]:
    tmp_path = tmp_path_factory.mktemp("task15-missing-identity-fixture")
    script = f"""
$ErrorActionPreference='Stop'
. '{ROOT.as_posix()}/scripts/preflight_holdout.ps1'
function Get-LocalUser {{ return $null }}
function Get-LocalGroup {{ throw 'Missing identity must not enumerate groups' }}
function Get-HoldoutAclChecks {{ throw 'Missing identity must not probe ACLs' }}
$r = Invoke-HoldoutPreflight '{tmp_path.as_posix()}' $true
$r | ConvertTo-Json -Depth 14 -Compress
if ($r.status -eq 'BLOCKED') {{ exit 2 }} else {{ exit 1 }}
"""
    return powershell(script, tmp_path)


def test_missing_identity_blocks_with_every_actual_probe_unrun(
    blocked_fixture: subprocess.CompletedProcess[str],
) -> None:
    report = parse_preflight(blocked_fixture.stdout, blocked_fixture.returncode)
    assert report.status == "BLOCKED" and not report.provisioned
    assert report.message == "BLOCKED: holdout identity not provisioned"
    assert {row.id for row in report.checks if row.status == "UNRUN"} == REQUIRED
    assert report.effective_identities["Agent"] is report.effective_identities["Custodian"] is None


@pytest.mark.parametrize("corruption", [
    "empty", "broken", "null", "missing-field", "fake-pass", "masked-failure", "missing-probe",
    "wrong-exit", "duplicate-probe", "unproved-pass",
])
def test_preflight_consumer_rejects_malformed_or_misleading_success(
    blocked_fixture: subprocess.CompletedProcess[str], corruption: str,
) -> None:
    payload = json.loads(blocked_fixture.stdout)
    code = blocked_fixture.returncode
    match corruption:
        case "empty" | "broken" | "null":
            stdout = {"empty": "", "broken": "{", "null": "null"}[corruption]
        case "missing-field":
            del payload["provisioned"]
            stdout = json.dumps(payload)
        case "fake-pass":
            payload["status"] = "PASS"
            stdout = json.dumps(payload)
        case "unproved-pass":
            payload["status"], payload["provisioned"], code = "PASS", True, 0
            for row in payload["checks"]:
                row["status"] = "PASS"
            stdout = json.dumps(payload)
        case "masked-failure":
            payload["checks"][0]["status"] = "FAIL"
            stdout = json.dumps(payload)
        case "missing-probe":
            payload["checks"].pop(0)
            stdout = json.dumps(payload)
        case "duplicate-probe":
            payload["checks"].append(payload["checks"][0])
            stdout = json.dumps(payload)
        case "wrong-exit":
            stdout, code = blocked_fixture.stdout, 0
        case _:
            pytest.fail(f"unknown corruption: {corruption}")
    with pytest.raises((ValidationError, AssertionError)):
        parse_preflight(stdout, code)


def test_injected_role_is_rejected_before_identity_or_credential_access(tmp_path: Path) -> None:
    script = f"""
$ErrorActionPreference='Stop'
. '{ROOT.as_posix()}/scripts/run_as_holdout.ps1'
$script:accessed=$false
function Get-LocalUser {{ $script:accessed=$true; throw 'unexpected identity lookup' }}
$rejected=$false
try {{
    $null = Invoke-HoldoutLaunch ([pscustomobject]@{{Role='Agent; create unauthorized account';
        RepoRoot='{tmp_path.as_posix()}'; ScriptBase64='invalid'; TimeoutSeconds=20}})
}} catch {{ $rejected=$true }}
[pscustomobject]@{{rejected=$rejected; accessed=$script:accessed}} | ConvertTo-Json -Compress
"""
    result = powershell(script, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"rejected": True, "accessed": False}


def test_unsafe_users_acl_is_fail_even_when_credentials_are_missing(tmp_path: Path) -> None:
    script = f"""
$ErrorActionPreference='Stop'
. '{ROOT.as_posix()}/scripts/preflight_holdout.ps1'
$ids = @{{Agent='S-1-5-21-1-2-3-1001'; Custodian='S-1-5-21-1-2-3-1002'}}
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetOwner([Security.Principal.SecurityIdentifier]'S-1-5-32-544')
foreach ($r in @(Get-HoldoutRules 'Raw' $ids)) {{
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        [Security.Principal.SecurityIdentifier]$r.sid,
        [Security.AccessControl.FileSystemRights]$r.rights,
        [Security.AccessControl.AccessControlType]$r.type))
}}
$safe = Test-HoldoutDescriptor $acl 'Raw' $ids
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]'S-1-5-32-545', 'Read', 'Allow'))
$unsafe = Test-HoldoutDescriptor $acl 'Raw' $ids
$status = if ($unsafe) {{'PASS'}} else {{'FAIL'}}
$context = [pscustomobject]@{{layout=(Get-HoldoutLayout '{tmp_path.as_posix()}');
    identities=@{{}}; effective=@{{}}; launches=@()}}
$result = Resolve-HoldoutReport @((New-HoldoutCheck 'acl.raw' $status 'descriptor'),
    (New-HoldoutCheck 'credentials' 'BLOCKED' 'absent')) $false $context
[pscustomobject]@{{safe=$safe; unsafe=$unsafe; status=$result.status}} | ConvertTo-Json -Compress
"""
    result = powershell(script, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"safe": True, "unsafe": False, "status": "FAIL"}


@pytest.mark.parametrize("case", [
    ("[Console]::WriteLine('ok'); exit 0", 0, False),
    ("[Console]::WriteLine('PASS'); exit 7", 7, False),
    ("$child=Start-Process powershell -ArgumentList "
     "'-NoProfile -NonInteractive -Command Wait-Event' -PassThru; "
     "[Console]::WriteLine($child.Id); Wait-Event", 1, True),
])
def test_process_deadline_preserves_exits_and_reaps_descendants(
    tmp_path: Path, case: tuple[str, int, bool],
) -> None:
    payload, expected_code, timed_out = case
    gate = "if ([Console]::ReadLine() -cne 'GENESIS-MED-GO') {exit 1}; "
    encoded = base64.b64encode((gate + payload).encode("utf-16-le")).decode("ascii")
    script = f"""
$ErrorActionPreference='Stop'
. '{ROOT.as_posix()}/scripts/run_as_holdout.ps1'
$start = New-Object Diagnostics.ProcessStartInfo
$start.FileName = "$PSHOME\\powershell.exe"
$start.Arguments = '-NoProfile -NonInteractive -EncodedCommand {encoded}'
$start.UseShellExecute=$false; $start.CreateNoWindow=$true
$start.RedirectStandardInput=$true; $start.RedirectStandardOutput=$true
$start.RedirectStandardError=$true
$result = Invoke-HoldoutProcess $start 3
$descendantGone=$true
if ($result.timed_out -and $result.stdout.Trim() -match '^\\d+$') {{
    $descendant = Get-Process -Id ([int]$result.stdout.Trim()) -ErrorAction SilentlyContinue
    $descendantGone = $null -eq $descendant
}}
[pscustomobject]@{{process=$result; descendant_gone=$descendantGone}} | ConvertTo-Json -Compress
"""
    result = powershell(script, tmp_path)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["process"]["timed_out"] is timed_out
    assert data["process"]["reaped"] and data["descendant_gone"]
    if timed_out:
        assert data["process"]["exit_code"] != 0
    else:
        assert data["process"]["exit_code"] == expected_code


def test_actual_restricted_identities_and_effective_access() -> None:
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         "scripts\\preflight_holdout.ps1", "-Verify"], cwd=ROOT, capture_output=True,
        text=True, encoding="utf-8-sig", timeout=90, check=False,
    )
    print(completed.stdout, end="")
    print(completed.stderr, end="")
    report = parse_preflight(completed.stdout, completed.returncode)
    if report.status == "BLOCKED":
        pytest.exit(completed.stdout, returncode=2)
    assert report.status == "PASS", completed.stdout
