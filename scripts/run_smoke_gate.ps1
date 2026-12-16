#Requires -Version 5.1
<#
.SYNOPSIS
Run the bounded Task 24 smoke verification gate in strict order.
.DESCRIPTION
Executes:
  1. scripts\preflight_holdout.ps1 -Verify
  2. scripts\check.ps1
  3. uv run pytest tests\trick -q
  4. uv run python -m genesis_med.eval.benchmark run --matrix smoke --resume
Stops immediately on any non-zero stage, propagates preflight BLOCKED exit 2 with
later stages marked unrun, and writes the structured gate bundle JSON.
#>
[CmdletBinding()]
param(
    [switch]$Help,
    [string]$RepoRoot,
    [string]$PreflightScript,
    [string]$CheckScript,
    [string]$TrickPath = 'tests\trick',
    [string]$BenchmarkConfigPath = '',
    [string]$EvidencePath = '.omo\evidence\task-24\task-24-smoke-gate.json',
    [int]$MaxParallel = 1
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($Help) {
    @'
Usage: run_smoke_gate.ps1 [options]
Runs the bounded Task 24 verification gate in strict order:
  1. preflight_holdout.ps1 -Verify
  2. check.ps1 (ruff + mypy + full pytest including test_holdout_acl.py)
  3. uv run pytest tests\trick -q
  4. uv run python -m genesis_med.eval.benchmark run --matrix smoke --resume (scripted provider)

Options:
  -RepoRoot PATH             Repository root (default: parent of scripts/)
  -PreflightScript PATH      Override preflight script path
  -CheckScript PATH          Override check script path
  -TrickPath PATH            Override trick tests path (default: tests\trick)
  -BenchmarkConfigPath PATH  Optional BenchmarkConfig JSON path
  -EvidencePath PATH         Output JSON bundle path (default: .omo\evidence\task-24\task-24-smoke-gate.json)
  -MaxParallel INT           1..32 worker concurrency for smoke benchmark (default: 1)
  -Help                      Show help and exit 0
'@
    exit 0
}

function Resolve-GatePath {
    param([string]$Root, [string]$Candidate)
    if ([IO.Path]::IsPathRooted($Candidate)) { return [IO.Path]::GetFullPath($Candidate) }
    return [IO.Path]::GetFullPath((Join-Path $Root $Candidate))
}

function Invoke-CapturedProcess {
    param(
        [string]$FileName,
        [string[]]$Arguments,
        [string]$WorkingDirectory,
        [hashtable]$ExtraEnv = @{}
    )
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = $FileName
    $escaped = @($Arguments | ForEach-Object {
        if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    })
    $start.Arguments = $escaped -join ' '
    $start.WorkingDirectory = $WorkingDirectory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($key in $ExtraEnv.Keys) {
        $start.EnvironmentVariables[$key] = [string]$ExtraEnv[$key]
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $proc = New-Object Diagnostics.Process
    $proc.StartInfo = $start
    try {
        [void]$proc.Start()
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $proc.WaitForExit()
        [void][Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 5000)
        [pscustomobject]@{
            exit_code = $proc.ExitCode
            elapsed_ms = $clock.ElapsedMilliseconds
            stdout = $outTask.Result
            stderr = $errTask.Result
        }
    } finally {
        $proc.Dispose()
    }
}

function Start-HoldoutCustodianService {
    param(
        [string]$Root,
        [string]$ServiceUrl,
        [string]$ManifestPath,
        [string]$CorpusRoot
    )
    . (Join-Path $PSScriptRoot 'run_as_holdout.ps1') -RepoRoot $Root
    $layout = Get-HoldoutLayout $Root
    $uri = [Uri]$ServiceUrl
    if ($uri.Host -notin @('127.0.0.1', 'localhost')) {
        throw "Refusing to launch local Custodian service for non-loopback host: $($uri.Host)"
    }
    $identities = @{}
    foreach ($roleName in @('Agent', 'Custodian')) {
        $user = Get-LocalUser -Name "GenesisMed-$roleName" -ErrorAction SilentlyContinue
        if ($null -eq $user -or -not $user.Enabled) {
            throw "Required local account GenesisMed-$roleName is not provisioned."
        }
        $identities[$roleName] = $user.SID.Value
    }
    $vault = Get-HoldoutVault $layout.root $identities
    if ($null -eq $vault) {
        throw 'Custodian launch vault is missing or invalid.'
    }
    $credential = Import-Clixml -LiteralPath (Join-Path $vault 'Custodian.xml')
    if ($credential -isnot [Management.Automation.PSCredential] -or
        $credential.UserName -cne "$env:COMPUTERNAME\GenesisMed-Custodian") {
        throw 'Stale Custodian launch credential.'
    }

    $pyExe = (Join-Path $layout.runtime 'python.exe')
    $pyCode = @"
from pathlib import Path
import uvicorn
from genesis_med.eval.entitlement import load_manifest
from genesis_med.holdout_service import ServiceConfig, create_app
manifest = load_manifest(Path(r'$ManifestPath'), Path(r'$CorpusRoot'))
cfg = ServiceConfig(
    database_path=Path(r'$($layout.database)'),
    corpus_root=Path(r'$CorpusRoot'),
    namespace=manifest.namespace,
    allocations=manifest.allocations,
)
uvicorn.run(create_app(cfg), host='$($uri.Host)', port=$($uri.Port), log_level='warning', access_log=False, timeout_graceful_shutdown=3)
"@
    $pyB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pyCode))
    $childPs = "& '$($pyExe.Replace("'","''"))' -B -c ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$pyB64')))"
    $payloadB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($childPs))
    $bootCmd = 'if([Console]::ReadLine()-cne''GENESIS-MED-GO''){exit 1};try{$ErrorActionPreference=''Stop'';&([scriptblock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))))}catch{exit 1}'

    Initialize-HoldoutJob
    $job = New-Object HoldoutJob
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = "$PSHOME\powershell.exe"
    $start.Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command `"$bootCmd`""
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.WorkingDirectory = $layout.root
    $start.Domain = $env:COMPUTERNAME
    $start.UserName = 'GenesisMed-Custodian'
    $start.Password = $credential.Password
    $start.LoadUserProfile = $true
    $start.EnvironmentVariables.Clear()
    foreach ($name in @('SystemRoot', 'WINDIR', 'COMSPEC')) {
        $start.EnvironmentVariables[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    $start.EnvironmentVariables['PATH'] = "$env:SystemRoot\System32;$PSHOME"
    $start.EnvironmentVariables['PATHEXT'] = '.COM;.EXE;.BAT;.CMD'
    $start.EnvironmentVariables['PYTHONPATH'] = "$($layout.root)\src;$($layout.root)\.venv\Lib\site-packages"
    $start.EnvironmentVariables['PYTHONNOUSERSITE'] = '1'
    $start.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
    $start.EnvironmentVariables['TEMP'] = $layout.state
    $start.EnvironmentVariables['TMP'] = $layout.state

    $proc = New-Object Diagnostics.Process
    $proc.StartInfo = $start
    $started = $false
    $prevInputEncoding = [Console]::InputEncoding
    try {
        [Console]::InputEncoding = New-Object Text.UTF8Encoding $false
        $started = $proc.Start()
        [Console]::InputEncoding = $prevInputEncoding
        if (-not $started) { throw 'Custodian service process failed to start.' }
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $job.Attach($proc.Handle)
        $bytes = [Text.Encoding]::ASCII.GetBytes("GENESIS-MED-GO`r`n$payloadB64`r`n")
        $proc.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        $proc.StandardInput.BaseStream.Flush()
        $proc.StandardInput.Close()

        $healthUrl = "$($ServiceUrl.TrimEnd('/'))/v1/health"
        $health = $null
        $wc = New-Object Net.WebClient
        $wc.Proxy = $null
        for ($i = 0; $i -lt 50; $i++) {
            if ($proc.HasExited) {
                [void][Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 2000)
                throw "Custodian holdout_service exited prematurely ($($proc.ExitCode)): $($errTask.Result)"
            }
            try {
                $raw = $wc.DownloadString($healthUrl)
                $resp = $raw | ConvertFrom-Json
                if ($null -ne $resp -and $resp.identity_id -ceq $identities.Custodian) {
                    $health = $resp
                    break
                }
            } catch {}
            Start-Sleep -Milliseconds 300
        }
        $wc.Dispose()
        if ($null -eq $health) {
            throw "Custodian holdout_service did not become healthy at $healthUrl."
        }
        return [pscustomobject]@{
            process = $proc
            job = $job
            stdout_task = $outTask
            stderr_task = $errTask
            health = $health
            lease_path = ($layout.database + '.lease')
        }
    } catch {
        [Console]::InputEncoding = $prevInputEncoding
        if ($started -and -not $proc.HasExited) { try { $proc.Kill() } catch {} }
        $job.Dispose()
        $proc.Dispose()
        throw
    }
}

function Stop-HoldoutCustodianService {
    param([pscustomobject]$Handle)
    if ($null -eq $Handle) { return }
    try {
        if ($null -ne $Handle.process -and -not $Handle.process.HasExited) {
            try { $Handle.process.Kill() } catch {}
            [void]$Handle.process.WaitForExit(5000)
        }
    } finally {
        if ($null -ne $Handle.job) { $Handle.job.Dispose() }
        if ($null -ne $Handle.process) { $Handle.process.Dispose() }
        if ($Handle.lease_path -and (Test-Path -LiteralPath $Handle.lease_path)) {
            for ($attempt = 0; $attempt -lt 15; $attempt++) {
                try {
                    Remove-Item -LiteralPath $Handle.lease_path -Force -ErrorAction Stop
                    break
                } catch {
                    Start-Sleep -Milliseconds 150
                }
            }
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    if ([string]::IsNullOrWhiteSpace($RepoRoot)) { $RepoRoot = Split-Path -Parent $PSScriptRoot }
    $RepoRoot = [IO.Path]::GetFullPath($RepoRoot)
    if ([string]::IsNullOrWhiteSpace($PreflightScript)) { $PreflightScript = Join-Path $PSScriptRoot 'preflight_holdout.ps1' }
    if ([string]::IsNullOrWhiteSpace($CheckScript)) { $CheckScript = Join-Path $PSScriptRoot 'check.ps1' }
    $PreflightScript = Resolve-GatePath $RepoRoot $PreflightScript
    $CheckScript = Resolve-GatePath $RepoRoot $CheckScript
    $TrickResolved = Resolve-GatePath $RepoRoot $TrickPath
    $EvidenceResolved = Resolve-GatePath $RepoRoot $EvidencePath
    if ($MaxParallel -lt 1 -or $MaxParallel -gt 32) { throw 'MaxParallel must be 1..32.' }

    $stages = [ordered]@{
        preflight = [ordered]@{ command = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$PreflightScript`" -Verify"; status = 'unrun'; exit_code = $null; elapsed_ms = $null }
        check = [ordered]@{ command = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$CheckScript`""; status = 'unrun'; exit_code = $null; elapsed_ms = $null }
        trick_tests = [ordered]@{ command = "uv run --offline --no-sync pytest `"$TrickResolved`" -q"; status = 'unrun'; exit_code = $null; elapsed_ms = $null }
        smoke_benchmark = [ordered]@{ command = 'uv run --offline --no-sync python -m genesis_med.eval.benchmark run --matrix smoke --resume'; status = 'unrun'; exit_code = $null; elapsed_ms = $null }
    }

    $gateStatus = 'FAIL'
    $gateExit = 1
    $preflightData = $null
    $probeResults = @()
    $slotStates = @()
    $provenanceRefs = @()
    $smokeSummary = $null
    $custodianServiceInfo = $null
    $failureDetail = $null

    function Save-GateEvidence {
        $dir = Split-Path -Parent $EvidenceResolved
        if (-not (Test-Path -LiteralPath $dir)) { $null = New-Item -ItemType Directory -Path $dir -Force }
        $doc = [ordered]@{
            schema_version = 'task-24-smoke-gate.v1'
            recorded_at_utc = [DateTime]::UtcNow.ToString('o')
            repo_root = $RepoRoot
            status = $gateStatus
            exit_code = $gateExit
            failure_detail = $failureDetail
            stages = $stages
            preflight = $preflightData
            actual_probe_results = @($probeResults)
            custodian_service = $custodianServiceInfo
            smoke_summary = $smokeSummary
            slot_states = @($slotStates)
            provenance = @($provenanceRefs)
        }
        $json = $doc | ConvertTo-Json -Depth 16
        [IO.File]::WriteAllText($EvidenceResolved, ($json + "`n"), (New-Object Text.UTF8Encoding($false)))
        return $doc
    }

    try {
        # Stage 1: Restricted-identity preflight
        $s1 = Invoke-CapturedProcess "$PSHOME\powershell.exe" @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PreflightScript, '-Verify') $RepoRoot
        $stages.preflight.exit_code = $s1.exit_code
        $stages.preflight.elapsed_ms = $s1.elapsed_ms
        try {
            if (-not [string]::IsNullOrWhiteSpace($s1.stdout)) {
                $preflightData = $s1.stdout | ConvertFrom-Json
            }
        } catch {
            $preflightData = $null
        }
        $requiredProbes = @('Agent.raw_read','Agent.oracle_read','Agent.lock_write','Agent.broker_raw_redownload','Custodian.raw_read','Custodian.oracle_read','Custodian.lock_write','Custodian.raw_write')
        if ($null -ne $preflightData -and $null -ne $preflightData.checks) {
            $probeResults = @($preflightData.checks | Where-Object { $_.id -in $requiredProbes })
        }
        if ($s1.exit_code -eq 2 -or ($null -ne $preflightData -and $preflightData.status -ceq 'BLOCKED')) {
            $stages.preflight.status = 'BLOCKED'
            $gateStatus = 'BLOCKED'
            $gateExit = 2
            $failureDetail = 'Preflight returned BLOCKED; remaining stages unrun.'
            throw 'PREFLIGHT_BLOCKED'
        }
        $passingProbes = @($probeResults | Where-Object { $_.status -ceq 'PASS' })
        if ($s1.exit_code -ne 0 -or $null -eq $preflightData -or $preflightData.status -cne 'PASS' -or -not $preflightData.provisioned -or $passingProbes.Count -ne 8) {
            $stages.preflight.status = 'FAIL'
            $gateStatus = 'FAIL'
            $gateExit = if ($s1.exit_code -ne 0) { $s1.exit_code } else { 1 }
            $failureDetail = 'Preflight failed or required restricted-identity probes did not all PASS.'
            throw 'PREFLIGHT_FAILED'
        }
        $stages.preflight.status = 'PASS'

        # Stage 2: Full static + test check (ruff + mypy + pytest)
        $s2 = Invoke-CapturedProcess "$PSHOME\powershell.exe" @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $CheckScript) $RepoRoot
        $stages.check.exit_code = $s2.exit_code
        $stages.check.elapsed_ms = $s2.elapsed_ms
        $stages.check['output_tail'] = (($s2.stdout -split "`r?`n") | Select-Object -Last 20) -join "`n"
        if ($s2.exit_code -ne 0) {
            $stages.check.status = 'FAIL'
            $gateStatus = 'FAIL'
            $gateExit = $s2.exit_code
            $failureDetail = "check.ps1 exited $($s2.exit_code)."
            throw 'CHECK_FAILED'
        }
        $stages.check.status = 'PASS'

        # Stage 3: Dedicated 15 Trick Tests suite
        $s3 = Invoke-CapturedProcess 'uv' @('run', '--offline', '--no-sync', 'pytest', $TrickResolved, '-q') $RepoRoot @{ UV_OFFLINE='1'; UV_NO_SYNC='1' }
        $stages.trick_tests.exit_code = $s3.exit_code
        $stages.trick_tests.elapsed_ms = $s3.elapsed_ms
        $stages.trick_tests['output'] = $s3.stdout.Trim()
        if ($s3.exit_code -ne 0 -or $s3.stdout -notmatch '\b15 passed\b') {
            $stages.trick_tests.status = 'FAIL'
            $gateStatus = 'FAIL'
            $gateExit = if ($s3.exit_code -ne 0) { $s3.exit_code } else { 1 }
            $failureDetail = 'Trick suite did not report 15 passed with exit 0.'
            throw 'TRICK_FAILED'
        }
        $stages.trick_tests.status = 'PASS'

        # Stage 4: Bounded 12-slot smoke benchmark with scripted provider & Custodian holdout service
        $benchArgs = @('run', '--offline', '--no-sync', 'python', '-B', '-m', 'genesis_med.eval.benchmark', 'run')
        $serviceUrl = 'http://127.0.0.1:8766'
        $manifestPath = Join-Path $RepoRoot 'configs\entitlement.json'
        $corpusRoot = $RepoRoot
        if (-not [string]::IsNullOrWhiteSpace($BenchmarkConfigPath)) {
            $resolvedCfg = Resolve-GatePath $RepoRoot $BenchmarkConfigPath
            $cfgObj = Get-Content -LiteralPath $resolvedCfg -Raw | ConvertFrom-Json
            if ($cfgObj.PSObject.Properties['service_url'] -and $cfgObj.service_url) { $serviceUrl = [string]$cfgObj.service_url }
            if ($cfgObj.PSObject.Properties['manifest_path'] -and $cfgObj.manifest_path) { $manifestPath = Resolve-GatePath $RepoRoot ([string]$cfgObj.manifest_path) }
            if ($cfgObj.PSObject.Properties['corpus_root'] -and $cfgObj.corpus_root) { $corpusRoot = Resolve-GatePath $RepoRoot ([string]$cfgObj.corpus_root) }
            $benchArgs += @('--config', $resolvedCfg)
        }
        $benchArgs += @('--matrix', 'smoke', '--resume', '--max-parallel', [string]$MaxParallel)
        $stages.smoke_benchmark.command = 'uv ' + ($benchArgs -join ' ')

        $managedService = $null
        try {
            $existingHealth = $null
            $hc = New-Object Net.WebClient
            $hc.Proxy = $null
            try {
                $existingHealth = ($hc.DownloadString("$($serviceUrl.TrimEnd('/'))/v1/health")) | ConvertFrom-Json
            } catch {} finally {
                $hc.Dispose()
            }
            if ($null -eq $existingHealth) {
                $managedService = Start-HoldoutCustodianService $RepoRoot $serviceUrl $manifestPath $corpusRoot
                $custodianServiceInfo = [ordered]@{
                    managed = $true
                    pid = $managedService.health.pid
                    identity = $managedService.health.identity
                    identity_id = $managedService.health.identity_id
                    read_only = $managedService.health.read_only
                    namespace = $managedService.health.namespace
                    allocation_count = @($managedService.health.allocations).Count
                }
            } else {
                $custodianServiceInfo = [ordered]@{
                    managed = $false
                    pid = $existingHealth.pid
                    identity = $existingHealth.identity
                    identity_id = $existingHealth.identity_id
                    read_only = $existingHealth.read_only
                    namespace = $existingHealth.namespace
                    allocation_count = @($existingHealth.allocations).Count
                }
            }

            $s4 = Invoke-CapturedProcess 'uv' $benchArgs $RepoRoot @{ UV_OFFLINE='1'; UV_NO_SYNC='1'; PYTHONDONTWRITEBYTECODE='1' }
            $stages.smoke_benchmark.exit_code = $s4.exit_code
            $stages.smoke_benchmark.elapsed_ms = $s4.elapsed_ms
            if (-not [string]::IsNullOrWhiteSpace($s4.stderr)) {
                $stages.smoke_benchmark['stderr'] = $s4.stderr.Trim()
            }

            $lines = @($s4.stdout -split "`r?`n" | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
            $parsedRows = @()
            foreach ($line in $lines) {
                try {
                    $obj = $line | ConvertFrom-Json
                    if ($null -ne $obj.PSObject.Properties['allocation']) {
                        $parsedRows += $obj
                    } elseif ($null -ne $obj.PSObject.Properties['matrix']) {
                        $smokeSummary = $obj
                    }
                } catch {}
            }
            $slotStates = @($parsedRows | ForEach-Object {
                [ordered]@{
                    arm = $_.allocation.arm
                    task_id = $_.allocation.task_id
                    seed = $_.allocation.seed
                    seed_index = $_.allocation.seed_index
                    action = $_.action
                    state = $_.state
                    scientific_outcome = $_.scientific_outcome
                    workspace = $_.workspace
                }
            })
            $provenanceRefs = @($parsedRows | ForEach-Object {
                [ordered]@{
                    arm = $_.allocation.arm
                    task_id = $_.allocation.task_id
                    seed = $_.allocation.seed
                    namespace = $_.namespace
                    manifest_sha256 = $_.manifest_sha256
                    run_namespace = $_.provenance.run_namespace
                    provider_modes = @($_.provenance.provider_records | ForEach-Object { $_.mode })
                    artifacts = $_.artifacts
                }
            })

            $nonScripted = @($parsedRows | ForEach-Object { $_.provenance.provider_records } | Where-Object { $_.mode -cne 'scripted' })
            $nonOk = @($parsedRows | Where-Object { $_.state -cne 'terminal_ok' })
            if ($s4.exit_code -ne 0 -or $null -eq $smokeSummary -or $smokeSummary.matrix -cne 'smoke' -or
                $smokeSummary.count -ne 12 -or $smokeSummary.failed -ne 0 -or $parsedRows.Count -ne 12 -or
                $nonOk.Count -ne 0 -or $nonScripted.Count -ne 0) {
                $stages.smoke_benchmark.status = 'FAIL'
                $gateStatus = 'FAIL'
                $gateExit = if ($s4.exit_code -ne 0) { $s4.exit_code } else { 1 }
                $failureDetail = 'Smoke benchmark did not complete 12/12 terminal_ok with scripted provider.'
                throw 'SMOKE_FAILED'
            }
            $stages.smoke_benchmark.status = 'PASS'
            $gateStatus = 'PASS'
            $gateExit = 0
        } finally {
            if ($null -ne $managedService) {
                Stop-HoldoutCustodianService $managedService
            }
        }
    } catch {
        if ($_.Exception.Message -notin @('PREFLIGHT_BLOCKED', 'PREFLIGHT_FAILED', 'CHECK_FAILED', 'TRICK_FAILED', 'SMOKE_FAILED')) {
            $gateStatus = 'FAIL'
            $gateExit = 1
            $failureDetail = $_.Exception.Message
        }
    }

    $saved = Save-GateEvidence
    $saved | ConvertTo-Json -Depth 8 -Compress
    exit $gateExit
}
