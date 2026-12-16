#Requires -Version 5.1
[CmdletBinding()]
param([switch]$Provision, [string]$RepoRoot)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ([string]::IsNullOrEmpty($RepoRoot)) { $RepoRoot = Split-Path $PSScriptRoot -Parent }
. "$PSScriptRoot\run_as_holdout.ps1" -RepoRoot $RepoRoot

function Set-HoldoutProtection {
    param([string]$Path, [string]$Kind, [hashtable]$Identities)
    $item = Get-Item -LiteralPath $Path -Force
    $acl = if ($item -is [IO.DirectoryInfo]) { New-Object Security.AccessControl.DirectorySecurity }
           else { New-Object Security.AccessControl.FileSecurity }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]'S-1-5-32-544')
    $inherit = if ($item -is [IO.DirectoryInfo]) { 'ContainerInherit, ObjectInherit' } else { 'None' }
    foreach ($rule in @(Get-HoldoutRules $Kind $Identities)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]$rule.sid,
            [Security.AccessControl.FileSystemRights]$rule.rights,
            [Security.AccessControl.InheritanceFlags]$inherit,
            [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]$rule.type))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

try {
    if (-not $Provision) { throw 'Explicit -Provision is required; no prompt is supported.' }
    $operator = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not ([Security.Principal.WindowsPrincipal]::new($operator)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run the documented command from an existing elevated administrator session.'
    }
    $layout = Get-HoldoutLayout $RepoRoot
    foreach ($path in @($layout.root, $layout.raw, $layout.oracle)) {
        if (-not (Test-Path -LiteralPath $path -PathType Container)) {
            throw 'Install the existing protected corpus before provisioning.'
        }
        Assert-HoldoutOrdinaryPath $path
    }
    foreach ($path in @($layout.raw, $layout.oracle, $layout.state, $layout.vault, $layout.runtime)) {
        if (Test-Path -LiteralPath $path) {
            foreach ($entry in @(Get-ChildItem -LiteralPath $path -Recurse -Force)) {
                Assert-HoldoutOrdinaryPath $entry.FullName
            }
        }
    }
    $venvConfig = Get-Content -LiteralPath (Join-Path $layout.root '.venv\pyvenv.cfg')
    $homeLine = @($venvConfig | Where-Object { $_ -match '^home\s*=\s*(.+)$' })
    if ($homeLine.Count -ne 1) { throw 'Installed Python home is not defined.' }
    $pythonHome = ($homeLine[0] -split '=', 2)[1].Trim()
    Assert-HoldoutOrdinaryPath $pythonHome
    $identities = @{}
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        foreach ($role in @('Agent', 'Custodian')) {
            $name = "GenesisMed-$role"
            $user = Get-LocalUser -Name $name -ErrorAction SilentlyContinue
            if ($null -ne $user) {
                foreach ($group in @(Get-LocalGroup)) {
                    $member = @(Get-LocalGroupMember -Group $group -ErrorAction Stop |
                        Where-Object { $_.SID.Value -eq $user.SID.Value })
                    if ($member.Count -gt 0 -and $group.SID.Value -ne 'S-1-5-32-545') {
                        throw 'A holdout account has a non-Users group membership; remove it before setup.'
                    }
                }
            }
            $bytes = New-Object byte[] 48
            $rng.GetBytes($bytes)
            $secret = New-Object Security.SecureString
            try {
                foreach ($character in ('Gm!7' + [Convert]::ToBase64String($bytes)).ToCharArray()) {
                    $secret.AppendChar($character)
                }
                $secret.MakeReadOnly()
                if ($null -eq $user) {
                    $user = New-LocalUser -Name $name -Password $secret -AccountNeverExpires `
                        -PasswordNeverExpires -UserMayNotChangePassword -Confirm:$false
                } else {
                    Set-LocalUser -Name $name -Password $secret -PasswordNeverExpires $true `
                        -UserMayChangePassword $false -Confirm:$false
                    Enable-LocalUser -Name $name -Confirm:$false
                }
                if (@(Get-LocalGroupMember -SID 'S-1-5-32-545' -ErrorAction Stop |
                    Where-Object { $_.SID.Value -eq $user.SID.Value }).Count -eq 0) {
                    Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $user -Confirm:$false
                }
                $identities[$role] = $user.SID.Value
                foreach ($path in @($layout.boundaries + @($layout.state, $layout.vault,
                                                          $layout.agentRuntime, $layout.runtime))) {
                    if (-not (Test-Path -LiteralPath $path)) {
                        $null = New-Item -ItemType Directory -Path $path
                    }
                    Assert-HoldoutOrdinaryPath $path
                }
                Set-HoldoutProtection $layout.vault 'Vault' @{}
                foreach ($entry in @(Get-ChildItem -LiteralPath $layout.vault -Recurse -Force)) {
                    Set-HoldoutProtection $entry.FullName 'Vault' @{}
                }
                $credential = [Management.Automation.PSCredential]::new(
                    "$env:COMPUTERNAME\$name", $secret)
                $credential | Export-Clixml -LiteralPath (Join-Path $layout.vault "$role.xml") `
                    -Force -Confirm:$false
            } finally {
                $secret.Dispose()
                [Array]::Clear($bytes, 0, $bytes.Length)
            }
        }
    } finally { $rng.Dispose() }
    foreach ($path in $layout.boundaries) {
        Set-HoldoutProtection $path 'Boundary' $identities
    }
    foreach ($entry in @(Get-ChildItem -LiteralPath $pythonHome -File |
        Where-Object { $_.Name -eq 'python.exe' -or $_.Extension -eq '.dll' }) +
        @((Get-Item -LiteralPath (Join-Path $pythonHome 'DLLs')))) {
        Copy-Item -LiteralPath $entry.FullName -Destination $layout.runtime -Recurse -Force
    }
    $runtimeLib = Join-Path $layout.runtime 'Lib'
    if (Test-Path -LiteralPath (Join-Path $runtimeLib 'site-packages')) {
        Remove-Item -LiteralPath (Join-Path $runtimeLib 'site-packages') -Recurse -Force
    }
    $null = New-Item -ItemType Directory -Path $runtimeLib -Force
    foreach ($entry in @(Get-ChildItem -LiteralPath (Join-Path $pythonHome 'Lib') -Force |
        Where-Object { $_.Name -ne 'site-packages' })) {
        Copy-Item -LiteralPath $entry.FullName -Destination $runtimeLib -Recurse -Force
    }
    foreach ($entry in @((Get-Item -LiteralPath $layout.runtime)) +
        @(Get-ChildItem -LiteralPath $layout.runtime -Recurse -Force)) {
        Assert-HoldoutOrdinaryPath $entry.FullName
        Set-HoldoutProtection $entry.FullName 'Boundary' $identities
    }
    Set-HoldoutProtection $layout.agentRuntime 'AgentRuntime' $identities
    if (-not (Test-Path -LiteralPath $layout.database)) {
        [IO.File]::Open($layout.database, [IO.FileMode]::CreateNew).Dispose()
    }
    foreach ($target in @(
        @{path=$layout.raw; kind='Raw'}, @{path=$layout.oracle; kind='Raw'},
        @{path=$layout.state; kind='State'}, @{path=$layout.vault; kind='Vault'})) {
        Set-HoldoutProtection $target.path $target.kind $identities
        foreach ($item in @(Get-ChildItem -LiteralPath $target.path -Recurse -Force)) {
            Set-HoldoutProtection $item.FullName $target.kind $identities
        }
    }
    $manifest = [ordered]@{ version='acl.v1'; repo_root=$layout.root;
        operator_sid=$operator.User.Value; identities=$identities;
        created_at=[DateTime]::UtcNow.ToString('o') }
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $layout.manifest -Encoding UTF8
    Set-HoldoutProtection $layout.manifest 'Vault' $identities
    [pscustomobject]@{ status='PROVISIONED'; isolation_certified=$false;
        credential_vault=$layout.vault; verify_command=$layout.verifyCommand } |
        ConvertTo-Json -Depth 4 -Compress
    exit 0
} catch {
    [pscustomobject]@{ status='FAIL'; message='Administrator provisioning did not complete.';
        error_type=$_.Exception.GetType().FullName; isolation_certified=$false } |
        ConvertTo-Json -Compress
    exit 1
}
