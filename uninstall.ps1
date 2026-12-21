<#
.SYNOPSIS
    Clean uninstaller for PrismDesk installed via install.ps1.

.EXAMPLE
    irm https://raw.githubusercontent.com/DFrostIce/PrismDesk/main/uninstall.ps1 | iex
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [switch]$PurgeData
)

$ErrorActionPreference = "Stop"

if (-not $InstallDir) {
    if ($env:PRISMDESK_INSTALL_DIR) {
        $InstallDir = $env:PRISMDESK_INSTALL_DIR
    } else {
        $localApp = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { $env:USERPROFILE }
        $InstallDir = Join-Path $localApp "PrismDesk\app"
    }
}

$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$BinDir = Join-Path $InstallDir "bin"
$VenvPython = Join-Path $InstallDir ".venv\Scripts\python.exe"

if (Test-Path $VenvPython) {
    Write-Host "[prismdesk] Removing Child Session autostart entry (if present)..." -ForegroundColor Cyan
    try { & $VenvPython -m prismdesk.cli uninstall-child-autostart | Out-Null } catch {}
}

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
    $parts = $userPath -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ine $BinDir.TrimEnd('\')) }
    [Environment]::SetEnvironmentVariable("Path", ($parts -join ';'), "User")
    Write-Host "[prismdesk] Cleaned $BinDir from User PATH." -ForegroundColor Cyan
}

if (Test-Path $InstallDir) {
    Remove-Item -Recurse -Force $InstallDir
    Write-Host "[prismdesk] Removed $InstallDir." -ForegroundColor Green
} else {
    Write-Host "[prismdesk] Install directory not found ($InstallDir)." -ForegroundColor Yellow
}

if ($PurgeData) {
    $dataDir = Split-Path -Parent $InstallDir
    if (Test-Path $dataDir) {
        Remove-Item -Recurse -Force $dataDir
        Write-Host "[prismdesk] Purged $dataDir (logs, tokens, caches)." -ForegroundColor Green
    }
} else {
    Write-Host "[prismdesk] User data/logs kept in $(Split-Path -Parent $InstallDir). Re-run with -PurgeData to delete them too." -ForegroundColor DarkGray
}
