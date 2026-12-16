#Requires -Version 5.1
# Standard gate: lint, type-check, tests. Each stage's exit code is preserved.
param([switch]$Help)
$ErrorActionPreference = 'Stop'

if ($Help) {
    @'
Usage: check.ps1 [-Help]
Runs standard repository verification in sequence:
  1. uv run ruff check .
  2. uv run mypy src
  3. uv run pytest -q
'@
    exit 0
}

$stages = @(
    @{ Name = 'ruff'; Arguments = @('run', 'ruff', 'check', '.') },
    @{ Name = 'mypy'; Arguments = @('run', 'mypy', 'src') },
    @{ Name = 'pytest'; Arguments = @('run', 'pytest', '-q') }
)

$failure = 0
foreach ($stage in $stages) {
    Write-Host "==> $($stage.Name)"
    & uv @($stage.Arguments)
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        Write-Host "FAILED: $($stage.Name) exited $code"
        if ($failure -eq 0) {
            $failure = $code
        }
    }
}

exit $failure
