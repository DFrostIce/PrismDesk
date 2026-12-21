<#
.SYNOPSIS
    One-line Windows installer for PrismDesk MCP Server.

.DESCRIPTION
    Installs PrismDesk into %LOCALAPPDATA%\PrismDesk\app without requiring Administrator
    privileges or triggering unsigned-EXE SmartScreen blocks:
      1. Uses existing Python 3.10+ (or automatically provisions standalone Python 3.12 via uv).
      2. Creates an isolated virtual environment and installs PrismDesk from GitHub.
      3. Creates a relocatable `prismdesk.cmd` shim and adds it to your User PATH.
      4. Runs `prismdesk doctor` to verify your setup and print a ready-to-paste MCP config.

.EXAMPLE
    irm https://raw.githubusercontent.com/DFrostIce/PrismDesk/main/install.ps1 | iex

.EXAMPLE
    & ([scriptblock]::Create((irm https://raw.githubusercontent.com/DFrostIce/PrismDesk/main/install.ps1))) -Ref v0.4.1
#>
[CmdletBinding()]
param(
    [string]$Ref = "main",
    [string]$InstallDir = "",
    [switch]$NoPath,
    [switch]$SkipDoctor,
    [switch]$InstallBrowser
)

$ErrorActionPreference = "Stop"

function Write-Step($msg) {
    Write-Host "[prismdesk] $msg" -ForegroundColor Cyan
}

function Write-Ok($msg) {
    Write-Host "[prismdesk] $msg" -ForegroundColor Green
}

function Write-Warn($msg) {
    Write-Host "[prismdesk] $msg" -ForegroundColor Yellow
}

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
$VenvDir = Join-Path $InstallDir ".venv"
$RepoUrl = "https://github.com/DFrostIce/PrismDesk.git"
$ArchiveUrl = if ($Ref -match '^v\d+\.\d+') {
    "https://github.com/DFrostIce/PrismDesk/archive/refs/tags/$Ref.zip"
} else {
    "https://github.com/DFrostIce/PrismDesk/archive/refs/heads/$Ref.zip"
}

Write-Step "Installing PrismDesk ($Ref) into $InstallDir ..."
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

function Find-Python310Plus {
    $candidates = @()
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($ver in @("-3.12", "-3.13", "-3.11", "-3.10")) {
            try {
                $exe = & py $ver -c "import sys; print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe.Trim())) {
                    return $exe.Trim()
                }
            } catch {}
        }
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    foreach ($exe in $candidates) {
        try {
            $ok = & $exe -c "import sys; print('OK' if sys.version_info >= (3, 10) else 'NO')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ok -and $ok.Trim() -eq "OK") {
                return $exe
            }
        } catch {}
    }
    return $null
}

function Find-WorkingUv {
    $candidates = @()
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($uvCmd -and $uvCmd.Source) { $candidates += $uvCmd.Source }
    foreach ($p in @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    )) {
        if (Test-Path $p) { $candidates += $p }
    }
    foreach ($exe in $candidates) {
        try {
            & $exe --version 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return $exe }
        } catch {}
    }
    return $null
}

function Ensure-Uv {
    $found = Find-WorkingUv
    if ($found) { return $found }

    Write-Step "Python 3.10+ not found. Installing uv (fast standalone Python manager)..."
    $uvScript = Invoke-RestMethod "https://astral.sh/uv/install.ps1"
    & ([scriptblock]::Create($uvScript))
    $found = Find-WorkingUv
    if ($found) { return $found }
    throw "Could not locate uv after installation. Please install Python 3.10+ from https://www.python.org/downloads/ and re-run."
}

$uvExe = Find-WorkingUv
$pythonExe = Find-Python310Plus

if (-not $pythonExe -and -not $uvExe) {
    $uvExe = Ensure-Uv
}

$useUv = [bool]$uvExe

if ($useUv) {
    Write-Step "Creating Python 3.12 environment with uv..."
    & $uvExe venv --python 3.12 --clear $VenvDir
    if ($LASTEXITCODE -ne 0) {
        Write-Step "Installing standalone Python 3.12 via uv..."
        & $uvExe python install 3.12
        if ($LASTEXITCODE -ne 0) { throw "Failed to install Python 3.12 via uv." }
        & $uvExe venv --python 3.12 --clear $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
    }
} else {
    Write-Step "Creating virtual environment using $pythonExe ..."
    & $pythonExe -m venv --clear $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
}

$venvPython = Join-Path $VenvDir "Scripts\python.exe"
$venvPip = Join-Path $VenvDir "Scripts\pip.exe"
if (-not (Test-Path $venvPython)) {
    throw "Virtual environment Python not found at $venvPython"
}

Write-Step "Installing PrismDesk ($ArchiveUrl)..."
if ($useUv) {
    & $uvExe pip install --python $venvPython --upgrade $ArchiveUrl
    if ($LASTEXITCODE -ne 0) { throw "uv pip install failed." }
} else {
    & $venvPython -m pip install --upgrade pip
    & $venvPip install --upgrade $ArchiveUrl
    if ($LASTEXITCODE -ne 0) { throw "pip install failed." }
}

# Create relocatable command shims in $BinDir
$shimPath = Join-Path $BinDir "prismdesk.cmd"
$shimContent = "@echo off`r`n`"%~dp0..\.venv\Scripts\python.exe`" -m prismdesk.cli %*`r`n"
Set-Content -Path $shimPath -Value $shimContent -Encoding ASCII

$psShimPath = Join-Path $BinDir "prismdesk.ps1"
$psShimContent = "& (Join-Path `$PSScriptRoot '..\.venv\Scripts\python.exe') -m prismdesk.cli @args`r`nexit `$LASTEXITCODE`r`n"
Set-Content -Path $psShimPath -Value $psShimContent -Encoding UTF8

# Save an uninstall script right inside the install folder for easy cleanup
$uninstallLocal = Join-Path $InstallDir "uninstall.ps1"
$uninstallBody = @'
param([switch]$PurgeData)
$ErrorActionPreference = "Stop"
$InstallDir = $PSScriptRoot
$BinDir = Join-Path $InstallDir "bin"
$VenvPython = Join-Path $InstallDir ".venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    try { & $VenvPython -m prismdesk.cli uninstall-child-autostart | Out-Null } catch {}
}
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
    $parts = $userPath -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ine $BinDir.TrimEnd('\')) }
    [Environment]::SetEnvironmentVariable("Path", ($parts -join ';'), "User")
}
if ($PurgeData) {
    $dataDir = Split-Path -Parent $InstallDir
    Write-Host "[prismdesk] Removing $dataDir ..." -ForegroundColor Cyan
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $dataDir
} else {
    Write-Host "[prismdesk] Removing $InstallDir (keeping user data/logs)..." -ForegroundColor Cyan
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $InstallDir
}
Write-Host "[prismdesk] Uninstalled." -ForegroundColor Green
'@
Set-Content -Path $uninstallLocal -Value $uninstallBody -Encoding UTF8

if (-not $NoPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $existing = @()
    if ($userPath) {
        $existing = $userPath -split ';' | Where-Object { $_ }
    }
    $alreadyInPath = $false
    foreach ($p in $existing) {
        if ($p.TrimEnd('\') -ieq $BinDir.TrimEnd('\')) {
            $alreadyInPath = $true
            break
        }
    }
    if (-not $alreadyInPath) {
        $newPath = (($existing + $BinDir) -join ';')
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        $env:Path = "$BinDir;$env:Path"
        Write-Ok "Added $BinDir to your User PATH."
    } else {
        Write-Step "$BinDir is already on your User PATH."
    }
}

if ($InstallBrowser) {
    Write-Step "Installing optional lightweight chrome-headless-shell fallback..."
    & $venvPython -m prismdesk.cli install-browser
}

Write-Ok "PrismDesk installed successfully!"
Write-Host ""
Write-Host "  Command:   prismdesk (open a new terminal if PATH did not refresh yet)"
Write-Host "  Binary:    $venvPython"
Write-Host "  Uninstall: powershell -ExecutionPolicy Bypass -File `"$uninstallLocal`""
Write-Host ""

if (-not $SkipDoctor) {
    Write-Step "Running prismdesk doctor..."
    & $venvPython -m prismdesk.cli doctor --no-speech
}
