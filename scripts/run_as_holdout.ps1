#Requires -Version 5.1
[CmdletBinding()]
param([string]$Role, [string]$ScriptBase64,
      [string]$RepoRoot, [int]$TimeoutSeconds = 20)

if ([string]::IsNullOrEmpty($RepoRoot)) { $RepoRoot = Split-Path $PSScriptRoot -Parent }

function Get-HoldoutLayout {
    param([string]$Root)
    $rootPath = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $vault = Join-Path $rootPath '.omo\secrets\holdout'
    [pscustomobject]@{
        root=$rootPath; raw=(Join-Path $rootPath 'data\holdout_locked')
        oracle=(Join-Path $rootPath 'oracle'); state=(Join-Path $rootPath 'artifacts\holdout')
        database=(Join-Path $rootPath 'artifacts\holdout\holdout.sqlite3')
        vault=$vault; manifest=(Join-Path $vault 'manifest.json')
        agentRuntime=(Join-Path $rootPath 'artifacts\runs')
        runtime=(Join-Path $rootPath 'artifacts\holdout_runtime')
        boundaries=@($rootPath, (Join-Path $rootPath 'data'), (Join-Path $rootPath 'artifacts'))
        provisionCommand=('powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
            $rootPath + '\scripts\provision_holdout.ps1" -Provision -RepoRoot "' + $rootPath + '"')
        verifyCommand=('powershell -NoProfile -ExecutionPolicy Bypass -File "' +
            $rootPath + '\scripts\preflight_holdout.ps1" -Verify')
    }
}

function Assert-HoldoutOrdinaryPath {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    while ($null -ne $item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse path refused.' }
        $item = if ($item -is [IO.DirectoryInfo]) { $item.Parent } else { $item.Directory }
    }
}

function Get-HoldoutRules {
    param([string]$Kind, [hashtable]$Identities)
    foreach ($sid in @('S-1-5-32-544', 'S-1-5-18')) {
        [pscustomobject]@{sid=$sid; rights=2032127; type='Allow'}
    }
    if ($Kind -eq 'Vault') { return }
    $agentRights = if ($Kind -eq 'AgentRuntime') { 1245631 } else { 1179817 }
    $custodianRights = if ($Kind -eq 'State') { 1245631 } else { 1179817 }
    $agentType = if ($Kind -in @('Raw', 'State')) { 'Deny' } else { 'Allow' }
    if ($agentType -eq 'Deny') { $agentRights = 2032127 }
    [pscustomobject]@{sid=$Identities.Agent; rights=$agentRights; type=$agentType}
    [pscustomobject]@{sid=$Identities.Custodian; rights=$custodianRights; type='Allow'}
}

function Test-HoldoutDescriptor {
    param([Security.AccessControl.FileSystemSecurity]$Descriptor, [string]$Kind,
          [hashtable]$Identities)
    if ($Descriptor.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin
        @('S-1-5-32-544', 'S-1-5-18')) { return $false }
    $expected = @(Get-HoldoutRules $Kind $Identities | ForEach-Object {
        "$($_.sid)|$($_.type)|$($_.rights)"
    } | Sort-Object)
    $observed = @($Descriptor.GetAccessRules($true, $true,
        [Security.Principal.SecurityIdentifier]) | ForEach-Object {
        if ($_.PropagationFlags -ne [Security.AccessControl.PropagationFlags]::None) { 'unsafe' }
        "$($_.IdentityReference.Value)|$($_.AccessControlType)|$([int]$_.FileSystemRights)"
    } | Sort-Object)
    return ($expected.Count -eq $observed.Count -and
            ($expected -join ';') -ceq ($observed -join ';'))
}

function Get-HoldoutVault {
    param([string]$Root, [hashtable]$Identities)
    $layout = Get-HoldoutLayout $Root
    if (-not (Test-Path -LiteralPath $layout.vault)) { return $null }
    Assert-HoldoutOrdinaryPath $layout.vault
    foreach ($path in @($layout.vault) + @(Get-ChildItem -LiteralPath $layout.vault -Recurse -Force |
                                          ForEach-Object { $_.FullName })) {
        Assert-HoldoutOrdinaryPath $path
        $acl = Get-Acl -LiteralPath $path
        if (-not $acl.AreAccessRulesProtected -or
            -not (Test-HoldoutDescriptor $acl 'Vault' $Identities)) { throw 'Unsafe credential vault.' }
    }
    if (-not (Test-Path -LiteralPath $layout.manifest -PathType Leaf)) { return $null }
    $manifest = Get-Content -LiteralPath $layout.manifest -Raw | ConvertFrom-Json
    $operatorSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    if ($manifest.version -cne 'acl.v1' -or $manifest.repo_root -cne $layout.root -or
        $manifest.operator_sid -cne $operatorSid -or
        $manifest.identities.Agent -cne $Identities.Agent -or
        $manifest.identities.Custodian -cne $Identities.Custodian) { throw 'Stale vault binding.' }
    foreach ($roleName in @('Agent', 'Custodian')) {
        if (-not (Test-Path -LiteralPath (Join-Path $layout.vault "$roleName.xml") -PathType Leaf)) {
            return $null
        }
    }
    return $layout.vault
}

function Initialize-HoldoutJob {
    if ('HoldoutJob' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public sealed class HoldoutJob : IDisposable {
    [StructLayout(LayoutKind.Sequential)] struct Basic {
        public long ProcessTime, JobTime; public uint Flags;
        public UIntPtr Min, Max; public uint Processes; public UIntPtr Affinity;
        public uint Priority, Scheduling;
    }
    [StructLayout(LayoutKind.Sequential)] struct Limits {
        public Basic Basic; public ulong A, B, C, D, E, F;
        public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool SetInformationJobObject(IntPtr job, int kind, ref Limits limits, uint size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    IntPtr handle;
    public HoldoutJob() {
        handle = CreateJobObject(IntPtr.Zero, null);
        var limits = new Limits(); limits.Basic.Flags = 0x2000;
        if (handle == IntPtr.Zero || !SetInformationJobObject(handle, 9, ref limits,
                (uint)Marshal.SizeOf(typeof(Limits)))) {
            int error = Marshal.GetLastWin32Error(); Dispose(); throw new Win32Exception(error);
        }
    }
    public void Attach(IntPtr process) {
        if (!AssignProcessToJobObject(handle, process)) throw new Win32Exception();
    }
    public void Dispose() { if (handle != IntPtr.Zero) { CloseHandle(handle); handle = IntPtr.Zero; } }
}
'@
}

function Invoke-HoldoutProcess {
    param([Diagnostics.ProcessStartInfo]$StartInfo, [int]$Seconds, [string]$PayloadBase64 = '')
    if ($Seconds -lt 1 -or $Seconds -gt 600) { throw 'Deadline must be 1..600 seconds.' }
    Initialize-HoldoutJob
    $job = New-Object HoldoutJob
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $StartInfo
    $started = $false
    $timedOut = $false
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $prevInputEncoding = [Console]::InputEncoding
    try {
        [Console]::InputEncoding = New-Object Text.UTF8Encoding $false
        $started = $process.Start()
        [Console]::InputEncoding = $prevInputEncoding
        if (-not $started) { throw 'Process creation failed.' }
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $job.Attach($process.Handle)
        # The child cannot execute the payload until it belongs to the kill-on-close job.
        $stdinText = if ([string]::IsNullOrEmpty($PayloadBase64)) { "GENESIS-MED-GO`r`n" } else { "GENESIS-MED-GO`r`n$PayloadBase64`r`n" }
        $gateBytes = [Text.Encoding]::ASCII.GetBytes($stdinText)
        $process.StandardInput.BaseStream.Write($gateBytes, 0, $gateBytes.Length)
        $process.StandardInput.BaseStream.Flush()
        $process.StandardInput.Close()
        if (-not $process.WaitForExit([Math]::Max(1, $Seconds * 1000 - $clock.ElapsedMilliseconds))) {
            $timedOut = $true
            # Job close can report exit zero; terminate the timed-out root explicitly first.
            if (-not $process.HasExited) { $process.Kill() }
        }
        $job.Dispose()
        if (-not $process.WaitForExit(5000)) { throw 'Child could not be reaped.' }
        if (-not [Threading.Tasks.Task]::WaitAll(@($stdout, $stderr), 5000)) {
            throw 'Child streams did not close.'
        }
        [pscustomobject]@{exit_code=$process.ExitCode; timed_out=$timedOut; pid=$process.Id;
            reaped=$process.HasExited; elapsed_ms=$clock.ElapsedMilliseconds;
            stdout=$stdout.Result; stderr=$stderr.Result}
    } finally {
        [Console]::InputEncoding = $prevInputEncoding
        $job.Dispose()
        if ($started -and -not $process.HasExited) {
            $process.Kill()
            if (-not $process.WaitForExit(5000)) { throw 'Launch cleanup failed.' }
        }
        $process.Dispose()
    }
}

function Invoke-HoldoutLaunch {
    param([pscustomobject]$Launch)
    if ($Launch.Role -notin @('Agent', 'Custodian')) { throw 'Unknown holdout role.' }
    if ($Launch.TimeoutSeconds -lt 1 -or $Launch.TimeoutSeconds -gt 600) { throw 'Invalid launch deadline.' }
    $script = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Launch.ScriptBase64))
    $layout = Get-HoldoutLayout $Launch.RepoRoot
    $identities = @{}
    foreach ($roleName in @('Agent', 'Custodian')) {
        $user = Get-LocalUser -Name "GenesisMed-$roleName" -ErrorAction SilentlyContinue
        if ($null -eq $user -or -not $user.Enabled) { throw 'Holdout identity not provisioned.' }
        $identities[$roleName] = $user.SID.Value
    }
    $vault = Get-HoldoutVault $layout.root $identities
    if ($null -eq $vault) { throw 'Launch credentials not provisioned.' }
    $credential = Import-Clixml -LiteralPath (Join-Path $vault "$($Launch.Role).xml")
    if ($credential -isnot [Management.Automation.PSCredential] -or
        $credential.UserName -cne "$env:COMPUTERNAME\GenesisMed-$($Launch.Role)") {
        throw 'Stale launch credential.'
    }
    $payloadB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($script))
    if ($payloadB64.Length -gt 28000) { throw 'Child payload exceeds command-line limit.' }
    $bootCmd = 'if([Console]::ReadLine()-cne''GENESIS-MED-GO''){exit 1};try{$ErrorActionPreference=''Stop'';$ProgressPreference=''SilentlyContinue'';$i=[Security.Principal.WindowsIdentity]::GetCurrent();$r=&([scriptblock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))));[pscustomobject]@{identity=$i.Name;sid=$i.User.Value;pid=$PID;result=$r}|ConvertTo-Json -Depth 32 -Compress}catch{exit 1}'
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
    $start.UserName = "GenesisMed-$($Launch.Role)"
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
    $temp = if ($Launch.Role -eq 'Agent') { $layout.agentRuntime } else { $layout.state }
    $start.EnvironmentVariables['TEMP'] = $temp
    $start.EnvironmentVariables['TMP'] = $temp
    Invoke-HoldoutProcess $start $Launch.TimeoutSeconds $payloadB64
}

if ($MyInvocation.InvocationName -ne '.') {
    $ErrorActionPreference = 'Stop'
    try {
        $result = Invoke-HoldoutLaunch ([pscustomobject]@{Role=$Role; RepoRoot=$RepoRoot;
            ScriptBase64=$ScriptBase64; TimeoutSeconds=$TimeoutSeconds})
        $result | ConvertTo-Json -Depth 6 -Compress
        if ($result.exit_code -ne 0 -or $result.timed_out) { exit 1 }
        exit 0
    } catch {
        [pscustomobject]@{status='FAIL'; message='Restricted launch failed.';
            error_type=$_.Exception.GetType().FullName} | ConvertTo-Json -Compress
        exit 1
    }
}
