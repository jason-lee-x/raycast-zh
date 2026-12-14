<#
.SYNOPSIS
    Windows installer / one-shot patcher for raycast-zh (Raycast for Windows, zh-CN).

.DESCRIPTION
    Wraps scripts/cli.py for Windows users. In-place patching writes into
    C:\Program Files\WindowsApps, which requires an elevated shell, so this
    script can relaunch itself with -Elevate.

.EXAMPLE
    .\scripts\install.ps1 -CheckOnly

.EXAMPLE
    .\scripts\install.ps1 -DryRun

.EXAMPLE
    .\scripts\install.ps1 -Elevate -Force

.EXAMPLE
    .\scripts\install.ps1 -Elevate -BackupDir D:\raycast-zh-backups
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$DryRun,
    [switch]$Force,
    [switch]$Restore,
    [switch]$Elevate,
    [string]$App,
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

if ($Elevate -and -not (Test-Admin)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    foreach ($flag in @('CheckOnly', 'DryRun', 'Force', 'Restore', 'Elevate')) {
        if ((Get-Variable -Name $flag -ValueOnly)) { $argList += "-$flag" }
    }
    if ($App) { $argList += @('-App', "`"$App`"") }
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

$command = if ($CheckOnly) { 'check' } elseif ($Restore) { 'restore' } else { 'patch' }
$cliArgs = @($CliPath, $command)

if ($command -ne 'check' -and -not $Restore) {
    if ($DryRun) { $cliArgs += '--dry-run' }
    if ($Force) { $cliArgs += '--force' }
    if (-not (Test-Admin)) {
        Write-Host 'Note: writing into the package needs an elevated shell; use -Elevate if this fails.' -ForegroundColor DarkYellow
    }
}
if ($Restore -and $DryRun) { $cliArgs += '--dry-run' }
if ($App) { $cliArgs += @('--app', $App) }
if ($BackupDir) { $cliArgs += @('--backup-dir', $BackupDir) }
if ($Rest) { $cliArgs += $Rest }

Write-Host ("raycast-zh {0}" -f $command) -ForegroundColor Cyan
if ($python -eq 'py') {
    & py -3 @cliArgs
} else {
    & python @cliArgs
}
exit $LASTEXITCODE
