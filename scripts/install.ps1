<#
.SYNOPSIS
    Windows installer for raycast-zh (Raycast for Windows, zh-CN).

.DESCRIPTION
    Wraps scripts/cli.py for Windows users.

    The default action is `repack`: it builds a localized copy of Raycast as its
    own MSIX package under %LOCALAPPDATA%. That needs no administrator rights and
    leaves the Store build untouched, because the installed package cannot be
    written to at all (it carries an MSIX access filter that rejects every
    process without the package identity).

    -Patch runs the legacy in-place patcher, which needs an elevated shell and is
    expected to fail on current Raycast builds. It is kept for older versions.

.EXAMPLE
    .\scripts\install.ps1

.EXAMPLE
    .\scripts\install.ps1 -CheckOnly

.EXAMPLE
    .\scripts\install.ps1 -DryRun

.EXAMPLE
    .\scripts\install.ps1 -Force -DisableUpdater

.EXAMPLE
    .\scripts\install.ps1 -Unrepack -Purge

.EXAMPLE
    .\scripts\install.ps1 -Patch -Elevate -Force
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$DryRun,
    [switch]$Force,
    [switch]$Unrepack,
    [switch]$Purge,
    [switch]$Patch,
    [switch]$Restore,
    [switch]$Elevate,
    [switch]$TakeoverProtocols,
    [switch]$DisableUpdater,
    [switch]$NoRegister,
    [string]$App,
    [string]$TargetDir,
    [string]$BackupDir,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$CliPath = Join-Path $RepoRoot 'scripts\cli.py'

if (-not (Test-Path $CliPath)) {
    throw "cli.py not found at $CliPath. Run this script from a checkout of the repository."
}

function Test-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

$switches = @(
    'CheckOnly', 'DryRun', 'Force', 'Unrepack', 'Purge', 'Patch', 'Restore',
    'Elevate', 'TakeoverProtocols', 'DisableUpdater', 'NoRegister'
)

if ($Elevate -and -not (Test-Admin)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    foreach ($flag in $switches) {
        if ((Get-Variable -Name $flag -ValueOnly)) { $argList += "-$flag" }
    }
    if ($App) { $argList += @('-App', "`"$App`"") }
    if ($TargetDir) { $argList += @('-TargetDir', "`"$TargetDir`"") }
    if ($BackupDir) { $argList += @('-BackupDir', "`"$BackupDir`"") }
    if ($Rest) { $argList += $Rest }

    Write-Host 'Elevation required: relaunching with an Administrator token...' -ForegroundColor Yellow
    $proc = Start-Process -FilePath 'powershell.exe' -ArgumentList $argList -Verb RunAs -Wait -PassThru
    exit $proc.ExitCode
}

$python = $null
foreach ($candidate in @('py', 'python')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) { $python = $candidate; break }
}
if (-not $python) {
    throw 'Python 3.9+ is required on PATH (https://www.python.org/downloads/windows/).'
}
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    throw 'Node.js is required on PATH (https://nodejs.org/).'
}

$command =
    if ($CheckOnly) { 'check' }
    elseif ($Unrepack) { 'unrepack' }
    elseif ($Restore) { 'restore' }
    elseif ($Patch) { 'patch' }
    else { 'repack' }

$cliArgs = @($CliPath, $command)

switch ($command) {
    'check' {
        if ($App) { $cliArgs += @('--app', $App) }
    }
    'repack' {
        if ($DryRun) { $cliArgs += '--dry-run' }
        if ($Force) { $cliArgs += '--force' }
        if ($TakeoverProtocols) { $cliArgs += '--takeover-protocols' }
        if ($DisableUpdater) { $cliArgs += '--disable-updater' }
        if ($NoRegister) { $cliArgs += '--no-register' }
        if ($TargetDir) { $cliArgs += @('--target-dir', $TargetDir) }
        if ($App) { $cliArgs += @('--app', $App) }
    }
    'unrepack' {
        if ($Purge) { $cliArgs += '--purge' }
        if ($TargetDir) { $cliArgs += @('--target-dir', $TargetDir) }
    }
    'patch' {
        if ($DryRun) { $cliArgs += '--dry-run' }
        if ($Force) { $cliArgs += '--force' }
        if ($App) { $cliArgs += @('--app', $App) }
        if ($BackupDir) { $cliArgs += @('--backup-dir', $BackupDir) }
        if (-not (Test-Admin)) {
            Write-Host 'Note: in-place patching needs an elevated shell; use -Elevate. It is expected to fail on current Raycast builds - prefer repack.' -ForegroundColor DarkYellow
        }
    }
    'restore' {
        if ($DryRun) { $cliArgs += '--dry-run' }
        if ($App) { $cliArgs += @('--app', $App) }
        if ($BackupDir) { $cliArgs += @('--backup-dir', $BackupDir) }
    }
}

if ($Rest) { $cliArgs += $Rest }

Write-Host ("raycast-zh {0}" -f $command) -ForegroundColor Cyan
if ($python -eq 'py') {
    & py -3 @cliArgs
} else {
    & python @cliArgs
}
exit $LASTEXITCODE
