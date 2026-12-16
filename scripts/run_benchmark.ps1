[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$BenchmarkArguments
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $projectRoot
try {
    & uv run --offline --no-sync python -m genesis_med.eval.benchmark @BenchmarkArguments
    $benchmarkExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $benchmarkExitCode
