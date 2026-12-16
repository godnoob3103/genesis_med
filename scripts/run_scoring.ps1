#Requires -Version 5.1
<#
.SYNOPSIS
Run the production metrics scorer through the existing Custodian identity launcher.
.DESCRIPTION
Missing provisioning returns BLOCKED JSON and exit 2 before any restricted launch.
This command does not provision identities or run the holdout preflight probes.
Use the separate fixture CLI for authored arithmetic inputs.
.PARAMETER ResultsPath
Required path to benchmark CLI JSONL, including its final summary.
.PARAMETER OutputPath
Required path for a new scoring report. The scorer refuses an existing report.
.PARAMETER RepoRoot
Repository root; defaults to the parent of this script's directory.
.PARAMETER ManifestPath
Trusted entitlement manifest; defaults to configs\entitlement.json under RepoRoot.
.PARAMETER LedgerPath
Read-only entitlement ledger; defaults to artifacts\entitlement.sqlite under RepoRoot.
.PARAMETER ArtifactRoot
Benchmark artifact root; defaults to artifacts\runs under RepoRoot.
.PARAMETER CorpusRoot
Protected corpus root; defaults to RepoRoot. Truth is opened only in the Custodian child.
.PARAMETER LaunchTimeoutSeconds
Existing identity-launcher deadline, from 1 through 600 seconds; defaults to 300.
.PARAMETER Help
Print this interface without checking provisioning or opening scorer inputs.
.EXAMPLE
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File scripts\run_scoring.ps1 -Help
#>
[CmdletBinding()]
param(
    [switch]$Help,
    [string]$ResultsPath,
    [string]$OutputPath,
    [string]$RepoRoot,
    [string]$ManifestPath,
    [string]$LedgerPath,
    [string]$ArtifactRoot,
    [string]$CorpusRoot,
    [int]$LaunchTimeoutSeconds = 300
)

$ErrorActionPreference = 'Stop'
if ($Help) {
    @'
Usage: run_scoring.ps1 -ResultsPath PATH -OutputPath PATH [options]
ResultsPath is benchmark CLI JSONL, including its final summary.
Options:
  -RepoRoot PATH                 Default: repository containing this script
  -ManifestPath PATH             Default: <RepoRoot>\configs\entitlement.json
  -LedgerPath PATH               Default: <RepoRoot>\artifacts\entitlement.sqlite
  -ArtifactRoot PATH             Default: <RepoRoot>\artifacts\runs
  -CorpusRoot PATH               Default: <RepoRoot>
  -LaunchTimeoutSeconds INTEGER  Default: 300; permitted range: 1..600
  -Help                         Print help without provisioning/input access

Production child command (existing Custodian launcher only):
  python -B -m genesis_med.eval.metrics production --manifest PATH --results PATH --ledger PATH --artifact-root PATH --corpus-root PATH --output PATH
Fixture arithmetic command (explicit authored truth):
  python -m genesis_med.eval.metrics fixture --input PATH --truth PATH --output PATH
Frozen conventions: configs\metrics.yaml (metrics.v1.1); no scoring override flags.
Relative input/output paths are resolved against RepoRoot.
Exit codes: 0 = scorer completed; 2 = provisioning absent; 1 = invalid input/launch/scorer failure.
No account setup, elevation, identity/ACL probe, or benchmark execution is performed.
'@
    exit 0
}

try {
    if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
        $RepoRoot = Split-Path -Parent $PSScriptRoot
    }
    . (Join-Path $PSScriptRoot 'run_as_holdout.ps1') -RepoRoot $RepoRoot
    $layout = Get-HoldoutLayout $RepoRoot
    $pythonPath = Join-Path $layout.runtime 'python.exe'
    $requiredProvisioning = @($layout.manifest, (Join-Path $layout.vault 'Agent.xml'),
        (Join-Path $layout.vault 'Custodian.xml'), $pythonPath)
    $missingProvisioning = @($requiredProvisioning | Where-Object {
        -not (Test-Path -LiteralPath $_ -PathType Leaf)
    })
    if ($missingProvisioning.Count -gt 0) {
        [pscustomobject]@{status='BLOCKED'; schema_version='metrics.v1.1';
            message='Custodian scoring provisioning is absent; no scorer was launched.';
            provisioned=$false; production_scoring=$false; launches=@();
            provisioning_command=$layout.provisionCommand} | ConvertTo-Json -Depth 4 -Compress
        exit 2
    }

    if ([string]::IsNullOrWhiteSpace($ResultsPath) -or
        [string]::IsNullOrWhiteSpace($OutputPath)) {
        throw 'Both -ResultsPath and -OutputPath are required.'
    }
    if ($LaunchTimeoutSeconds -lt 1 -or $LaunchTimeoutSeconds -gt 600) {
        throw '-LaunchTimeoutSeconds must be 1..600.'
    }
    if ([string]::IsNullOrWhiteSpace($ManifestPath)) {
        $ManifestPath = Join-Path $layout.root 'configs\entitlement.json'
    }
    if ([string]::IsNullOrWhiteSpace($LedgerPath)) {
        $LedgerPath = Join-Path $layout.root 'artifacts\entitlement.sqlite'
    }
    if ([string]::IsNullOrWhiteSpace($ArtifactRoot)) {
        $ArtifactRoot = Join-Path $layout.root 'artifacts\runs'
    }
    if ([string]::IsNullOrWhiteSpace($CorpusRoot)) { $CorpusRoot = $layout.root }
    $arguments = @('-B', '-m', 'genesis_med.eval.metrics', 'production')
    foreach ($entry in @(
        @{flag='--manifest'; path=$ManifestPath}, @{flag='--results'; path=$ResultsPath},
        @{flag='--ledger'; path=$LedgerPath}, @{flag='--artifact-root'; path=$ArtifactRoot},
        @{flag='--corpus-root'; path=$CorpusRoot}, @{flag='--output'; path=$OutputPath})) {
        $path = $entry.path
        if (-not [IO.Path]::IsPathRooted($path)) { $path = Join-Path $layout.root $path }
        $arguments += @($entry.flag, [IO.Path]::GetFullPath($path))
    }
    $quotedArguments = @($arguments | ForEach-Object { "'" + $_.Replace("'", "''") + "'" })
    $quotedPython = "'" + $pythonPath.Replace("'", "''") + "'"
    $payload = "`$lines = & $quotedPython $($quotedArguments -join ' '); " +
        "if (`$LASTEXITCODE -ne 0) { throw 'Production scorer failed.' }; " +
        "(`$lines -join [Environment]::NewLine) | ConvertFrom-Json"
    $launch = Invoke-HoldoutLaunch ([pscustomobject]@{Role='Custodian'; RepoRoot=$layout.root;
        ScriptBase64=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($payload));
        TimeoutSeconds=$LaunchTimeoutSeconds})
    if ($launch.exit_code -ne 0 -or $launch.timed_out -or -not $launch.reaped) {
        [pscustomobject]@{status='FAIL'; schema_version='metrics.v1.1';
            message='Custodian scorer did not complete.'; launch=($launch |
                Select-Object pid, exit_code, timed_out, reaped, elapsed_ms)} |
            ConvertTo-Json -Depth 4 -Compress
        exit 1
    }
    $child = $launch.stdout | ConvertFrom-Json
    if ($child.identity -cne "$env:COMPUTERNAME\GenesisMed-Custodian" -or
        $child.pid -ne $launch.pid -or [string]::IsNullOrWhiteSpace($child.sid) -or
        $null -eq $child.result) {
        throw 'Custodian launcher returned an inconsistent child receipt.'
    }
    [pscustomobject]@{status='PASS'; schema_version='metrics.v1.1';
        identity=$child.identity; sid=$child.sid; result=$child.result;
        launch=($launch | Select-Object pid, exit_code, timed_out, reaped, elapsed_ms)} |
        ConvertTo-Json -Depth 32 -Compress
    exit 0
} catch {
    [pscustomobject]@{status='FAIL'; schema_version='metrics.v1.1';
        message='Custodian scoring refused or failed.';
        error_type=$_.Exception.GetType().FullName} | ConvertTo-Json -Compress
    exit 1
}
