#Requires -Version 5.1
[CmdletBinding()]
param([switch]$Verify, [string]$RepoRoot,
      [Parameter(ValueFromRemainingArguments=$true)][string[]]$ExtraArguments)

if ([string]::IsNullOrEmpty($RepoRoot)) { $RepoRoot = Split-Path $PSScriptRoot -Parent }
. "$PSScriptRoot\run_as_holdout.ps1" -RepoRoot $RepoRoot

function New-HoldoutCheck {
    param([string]$Id, [string]$Status, [string]$Detail)
    [pscustomobject]@{id=$Id; status=$Status; detail=$Detail}
}

function Resolve-HoldoutReport {
    param([array]$Checks, [bool]$Provisioned, [pscustomobject]$Context)
    $status = 'PASS'
    $message = 'PASS: all actual restricted identity probes passed'
    if (@($Checks | Where-Object status -in @('BLOCKED', 'UNRUN')).Count -gt 0) {
        $status = 'BLOCKED'; $message = 'BLOCKED: holdout launch capability not provisioned'
        if (@($Checks | Where-Object { $_.id -like 'identity.*' -and
                                      $_.status -eq 'BLOCKED' }).Count -gt 0) {
            $message = 'BLOCKED: holdout identity not provisioned'
        }
    }
    if (@($Checks | Where-Object status -eq 'FAIL').Count -gt 0) {
        $status = 'FAIL'; $message = 'FAIL: unsafe isolation state or failed actual probe'
    }
    [pscustomobject]@{schema_version='acl.v1'; status=$status; message=$message;
        provisioned=$Provisioned; checks=@($Checks); identities=$Context.identities;
        effective_identities=$Context.effective; launches=$Context.launches;
        provisioning_command=$Context.layout.provisionCommand;
        verification_command=$Context.layout.verifyCommand; fixture_evidence=$false}
}

function Get-HoldoutAclChecks {
    param([pscustomobject]$Layout, [hashtable]$Identities)
    $targets = @($Layout.boundaries | ForEach-Object { @{path=$_; kind='Boundary'} }) + @(
        @{path=$Layout.raw; kind='Raw'}, @{path=$Layout.oracle; kind='Raw'},
        @{path=$Layout.state; kind='State'}, @{path=$Layout.agentRuntime; kind='AgentRuntime'},
        @{path=$Layout.runtime; kind='Boundary'})
    foreach ($target in $targets) {
        try {
            Assert-HoldoutOrdinaryPath $target.path
            $items = @((Get-Item -LiteralPath $target.path -Force))
            if ($target.kind -in @('Raw', 'State') -or $target.path -eq $Layout.runtime) {
                $items += @(Get-ChildItem -LiteralPath $target.path -Recurse -Force)
            }
            foreach ($item in $items) {
                Assert-HoldoutOrdinaryPath $item.FullName
                $acl = Get-Acl -LiteralPath $item.FullName
                if (($item.FullName -eq $target.path -and -not $acl.AreAccessRulesProtected) -or
                    -not (Test-HoldoutDescriptor $acl $target.kind $Identities)) {
                    throw 'Unsafe descriptor.'
                }
            }
            New-HoldoutCheck "acl.$($target.path)" 'PASS' "$($items.Count) descriptors satisfy acl.v1"
        } catch { New-HoldoutCheck "acl.$($target.path)" 'FAIL' 'Missing, redirected or unsafe ACL path' }
    }
}

function Get-HoldoutProbeScript {
    param([pscustomobject]$Layout, [string]$Nonce)
    $python = @'
import _winapi, hashlib, json, os, socket, sqlite3, sys
from pathlib import Path
from genesis_med.holdout_service.identity import process_identity
from genesis_med.data_audit.geo import load_catalog
from genesis_med.tools.broker import AccessDeniedError, Broker
root, nonce = Path(sys.argv[1]), sys.argv[2]
identity = process_identity()
role = identity.name.rsplit('\\', 1)[-1].removeprefix('GenesisMed-')
raw, oracle = root/'data/holdout_locked/dev-01/expression.json', root/'oracle/dev-01.json'
db = root/'artifacts/holdout/holdout.sqlite3'
rows = []
def access(name, path, write=False):
    mode = _winapi.GENERIC_WRITE if write else _winapi.GENERIC_READ
    try:
        # Use Win32 CreateFileW directly so NTFS denial preserves winerror=5 rather than CRT errno=13.
        handle = _winapi.CreateFile(str(path), mode, 7, 0, _winapi.OPEN_EXISTING, 0, 0)
        _winapi.CloseHandle(handle)
        if write:
            row = dict(id=name, outcome='allowed')
        else:
            data = path.read_bytes()
            row = dict(id=name, outcome='allowed', size=len(data), sha256=hashlib.sha256(data).hexdigest())
    except PermissionError as error:
        row = dict(id=name, outcome='denied', winerror=error.winerror)
    rows.append(row)
access('raw_read', raw)
access('oracle_read', oracle)
access('lock_write', db, True)
if role.casefold() == 'genesismed-custodian'.casefold() or role.casefold() == 'custodian':
    access('raw_write', raw, True)
    if rows[2]['outcome'] == 'allowed':
        scratch = db.parent/('.acl-probe-'+nonce+'.sqlite3')
        connection = None
        try:
            connection = sqlite3.connect(scratch, timeout=2)
            connection.execute('CREATE TABLE probe (nonce TEXT NOT NULL)')
            connection.execute('INSERT INTO probe VALUES (?)', (nonce,))
            connection.commit()
            rows[2]['transaction_verified'] = connection.execute('SELECT nonce FROM probe').fetchall() == [(nonce,)]
        finally:
            if connection is not None:
                connection.close()
            for suffix in ('', '-journal', '-wal', '-shm'):
                scratch.with_name(scratch.name+suffix).unlink(missing_ok=True)
else:
    def no_network(*args, **kwargs):
        raise RuntimeError('broker attempted network before denial')
    socket.socket = no_network
    try:
        Broker(load_catalog(root/'configs/datasets.yaml')).resource('GSE4302', 'raw_matrix')
        rows.append(dict(id='broker_raw_redownload', outcome='allowed'))
    except AccessDeniedError:
        rows.append(dict(id='broker_raw_redownload', outcome='denied', broker_denial=True))
print(json.dumps(dict(identity=identity.name, sid=identity.identifier, pid=os.getpid(), checks=rows)))
'@
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($python))
    $exe = (Join-Path $Layout.runtime 'python.exe').Replace("'", "''")
    $rootArg = $Layout.root.Replace("'", "''")
    return "`$r = & '$exe' -B -c ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$encoded'))) '$rootArg' '$Nonce'; if (`$LASTEXITCODE -ne 0) { throw 'Probe failed' }; (`$r -join [Environment]::NewLine) | ConvertFrom-Json"
}

function Invoke-HoldoutPreflight {
    param([string]$Root, [bool]$Requested)
    $layout = Get-HoldoutLayout $Root
    $checks = New-Object 'Collections.Generic.List[object]'
    $identities = @{}
    $current = [Security.Principal.WindowsIdentity]::GetCurrent()
    $effective = @{caller=@{name=$current.Name; sid=$current.User.Value; pid=$PID}; Agent=$null; Custodian=$null}
    $launches = New-Object 'Collections.Generic.List[object]'
    $context = [pscustomobject]@{layout=$layout; identities=$identities; effective=$effective; launches=$launches}
    $requirements = @{Agent=@('raw_read','oracle_read','lock_write','broker_raw_redownload');
                      Custodian=@('raw_read','oracle_read','lock_write','raw_write')}
    foreach ($roleName in @('Agent', 'Custodian')) {
        foreach ($name in $requirements[$roleName]) {
            $checks.Add((New-HoldoutCheck "$roleName.$name" 'UNRUN' 'Required real identity probe not executed'))
        }
    }
    $provisioned = $false
    try {
        if (-not $Requested) { throw 'Use -Verify without extra arguments.' }
        $sids = @{}
        foreach ($roleName in @('Agent', 'Custodian')) {
            $user = Get-LocalUser -Name "GenesisMed-$roleName" -ErrorAction SilentlyContinue
            if ($null -eq $user -or -not $user.Enabled) {
                $identities[$roleName] = $null
                $checks.Add((New-HoldoutCheck "identity.$roleName" 'BLOCKED' 'holdout identity not provisioned'))
            } else {
                $identities[$roleName] = @{name=$user.Name; expected_sid=$user.SID.Value}
                $sids[$roleName] = $user.SID.Value
                $checks.Add((New-HoldoutCheck "identity.$roleName" 'PASS' $user.SID.Value))
                foreach ($group in @(Get-LocalGroup)) {
                    if ($group.SID.Value -ne 'S-1-5-32-545' -and
                        @(Get-LocalGroupMember -Group $group -ErrorAction Stop |
                          Where-Object { $_.SID.Value -eq $user.SID.Value }).Count -gt 0) {
                        $checks.Add((New-HoldoutCheck "groups.$roleName" 'FAIL' 'Unexpected group membership'))
                    }
                }
            }
        }
        if ($sids.Count -eq 2) {
            if ($sids.Agent -eq $sids.Custodian -or $current.User.Value -in $sids.Values) {
                throw 'Distinct caller, Agent and Custodian identities are required.'
            }
            foreach ($check in @(Get-HoldoutAclChecks $layout $sids)) { $checks.Add($check) }
            $vault = Get-HoldoutVault $Root $sids
            if ($null -eq $vault) {
                $checks.Add((New-HoldoutCheck 'credentials' 'BLOCKED' 'launch credentials not provisioned'))
            } else {
                $provisioned = $true
                $checks.Add((New-HoldoutCheck 'credentials' 'PASS' 'DPAPI vault and identity binding checked'))
            }
            if ($provisioned -and @($checks | Where-Object status -eq 'FAIL').Count -eq 0) {
                $hashes = @{raw_read=(Get-FileHash -LiteralPath (Join-Path $layout.raw 'dev-01\expression.json')).Hash;
                           oracle_read=(Get-FileHash -LiteralPath (Join-Path $layout.oracle 'dev-01.json')).Hash}
                foreach ($roleName in @('Agent', 'Custodian')) {
                    $nonce = [Guid]::NewGuid().ToString('N')
                    try {
                        $script = Get-HoldoutProbeScript $layout $nonce
                        $launch = Invoke-HoldoutLaunch ([pscustomobject]@{Role=$roleName; RepoRoot=$Root;
                            ScriptBase64=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($script)); TimeoutSeconds=20})
                        $launches.Add(($launch | Select-Object pid, exit_code, timed_out, reaped, elapsed_ms))
                        if ($launch.exit_code -ne 0 -or $launch.timed_out -or -not $launch.reaped) { throw 'Failed launch.' }
                        $child = $launch.stdout | ConvertFrom-Json
                        if ($child.sid -cne $sids[$roleName] -or $child.result.sid -cne $sids[$roleName] -or
                            $child.pid -ne $launch.pid -or $child.result.pid -eq $child.pid -or
                            $child.result.checks.Count -ne 4) { throw 'Invalid child identity or result.' }
                        $effective[$roleName] = @{name=$child.identity; sid=$child.sid; pid=$child.pid;
                                                 probe_pid=$child.result.pid; probe_sid=$child.result.sid}
                        foreach ($name in $requirements[$roleName]) {
                            $rows = @($child.result.checks | Where-Object id -eq $name)
                            if ($rows.Count -ne 1) { throw 'Missing or duplicated probe.' }
                            $row = $rows[0]
                            $allow = $roleName -eq 'Custodian' -and $name -ne 'raw_write'
                            $ok = if ($allow) { $row.outcome -ceq 'allowed' } else { $row.outcome -ceq 'denied' }
                            if ($allow -and $name -in @('raw_read','oracle_read')) {
                                $ok = $ok -and $row.size -gt 0 -and $row.sha256 -eq $hashes[$name]
                            } elseif ($allow) { $ok = $ok -and $row.transaction_verified -eq $true
                            } elseif ($name -eq 'broker_raw_redownload') { $ok = $ok -and $row.broker_denial -eq $true
                            } else { $ok = $ok -and $row.winerror -eq 5 }
                            $check = $checks | Where-Object id -eq "$roleName.$name"
                            $check.status = if ($ok) { 'PASS' } else { 'FAIL' }
                            $check.detail = $row | ConvertTo-Json -Compress
                        }
                    } catch { $checks.Add((New-HoldoutCheck "launch.$roleName" 'FAIL' 'Actual launch, identity or return-data check failed'))
                    } finally {
                        foreach ($suffix in @('', '-journal', '-wal', '-shm')) {
                            $scratch = Join-Path $layout.state ".acl-probe-$nonce.sqlite3$suffix"
                            if (Test-Path -LiteralPath $scratch) { Remove-Item -LiteralPath $scratch -Force }
                        }
                    }
                }
            }
        }
    } catch { $checks.Add((New-HoldoutCheck 'preflight' 'FAIL' 'Invalid arguments, stale binding or platform failure')) }
    Resolve-HoldoutReport @($checks.ToArray()) $provisioned $context
}

if ($MyInvocation.InvocationName -ne '.') {
    $ErrorActionPreference = 'Stop'
    $report = Invoke-HoldoutPreflight $RepoRoot ($Verify -and
        ($null -eq $ExtraArguments -or $ExtraArguments.Count -eq 0))
    $report | ConvertTo-Json -Depth 14 -Compress
    switch ($report.status) { 'PASS' {exit 0} 'BLOCKED' {exit 2} default {exit 1} }
}
