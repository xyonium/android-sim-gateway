<#
.SYNOPSIS
  Native Windows launcher for android-sim-gateway (no WSL2 / no Docker required).

.DESCRIPTION
  Two Windows-specific problems this script solves:

  1. **SQLite cannot use WAL on the \\wsl.localhost 9P share** (`database is locked`,
     and sometimes silent 0-byte databases). The live database therefore lives on
     local NTFS at %LOCALAPPDATA%\android-sim-gateway\data.

  2. **The WSL share disappears whenever WSL shuts down.** Running Python from
     `\\wsl.localhost\...` means the gateway dies (or refuses to start) the moment
     WSL is restarted. When launched from the WSL repo path this script therefore
     mirrors the *code* (app/, static/, requirements.txt, egress/, Dockerfile,
     docker-compose.yml, scripts/) into %LOCALAPPDATA%\android-sim-gateway\app and
     runs that copy — completely independent of WSL. Re-run this script after
     editing the source to re-deploy.

.PARAMETER DataDir
  Override the live data directory (gateway.db + config.json).

.PARAMETER ImportData
  Copy another data directory INTO the live one (timestamped backup kept).

.PARAMETER ExportData
  Copy the live data directory OUT to this path (timestamped backup kept).

.PARAMETER ExportOnly
  With -ExportData: copy and exit without starting the server.

.PARAMETER Redeploy
  Force re-copying the code (default: always re-copies when launched from WSL).

.EXAMPLE
  .\run-windows.ps1
  .\run-windows.ps1 -OpenFirewall
  .\run-windows.ps1 -DataDir 'D:\sim-gateway-data'
  .\run-windows.ps1 -ExportData 'D:\backup\sim-gateway' -ExportOnly
#>
param(
    [int]$Port = 8787,
    [switch]$OpenFirewall,
    [switch]$AllowPrivateNotify,
    [string]$DataDir,
    [string]$ImportData,
    [string]$ExportData,
    [switch]$ExportOnly,
    [switch]$Redeploy,
    # Deploy the code to local NTFS and exit (used by install-autostart.ps1).
    [switch]$DeployOnly
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"

$scriptRoot = $PSScriptRoot
$localBase = Join-Path $env:LOCALAPPDATA "android-sim-gateway"

function New-Stamp { (Get-Date).ToString("yyyyMMdd-HHmmss") }

function Copy-DataFiles {
    param([string]$From, [string]$To, [switch]$BackupExisting)
    if (-not (Test-Path $From)) { throw "source data directory not found: $From" }
    $srcDb = Join-Path $From "gateway.db"
    if (-not (Test-Path $srcDb)) { throw "source gateway.db not found: $srcDb" }
    New-Item -ItemType Directory -Force -Path $To | Out-Null
    $dstDb = Join-Path $To "gateway.db"
    if ((Test-Path "$dstDb-wal") -and (Get-Item "$dstDb-wal").Length -gt 0) {
        throw "target DB looks in use ($dstDb-wal is non-empty). Stop the gateway server first."
    }
    if ($BackupExisting -and (Test-Path $dstDb)) {
        $bak = "$dstDb.bak-$(New-Stamp)"
        Copy-Item $dstDb $bak -Force
        Write-Host "==> backed up existing DB -> $bak" -ForegroundColor DarkGray
    }
    Copy-Item $srcDb $dstDb -Force
    $srcCfg = Join-Path $From "config.json"
    if (Test-Path $srcCfg) { Copy-Item $srcCfg (Join-Path $To "config.json") -Force }
    $srcEg = Join-Path $From "egress"
    if (Test-Path $srcEg) { Copy-Item $srcEg (Join-Path $To "egress") -Recurse -Force }
    Get-ChildItem $To -Filter "gateway.db*" | ForEach-Object {
        Write-Host ("    {0,-28} {1,8:N1} MB  {2}" -f $_.Name, ($_.Length / 1MB), $_.LastWriteTime)
    }
}

# --------------------------------------------------------------- code location
# Running straight out of \\wsl.localhost breaks as soon as WSL stops, so mirror
# the code to local NTFS and run that copy.
$appRoot = $scriptRoot
$fromWsl = $scriptRoot -like "\\wsl*"
if ($fromWsl) {
    $appRoot = Join-Path $localBase "app"
    $needDeploy = $Redeploy -or -not (Test-Path (Join-Path $appRoot "app\main.py"))
    if ($needDeploy) {
        Write-Host "==> Deploying code to local NTFS ($appRoot) so WSL can be stopped ..." -ForegroundColor Cyan
        New-Item -ItemType Directory -Force -Path $appRoot | Out-Null
        foreach ($item in @("app", "static", "egress", "scripts")) {
            $src = Join-Path $scriptRoot $item
            if (-not (Test-Path $src)) { continue }
            $dst = Join-Path $appRoot $item
            if (Test-Path $dst) { Remove-Item $dst -Recurse -Force -ErrorAction SilentlyContinue }
            Copy-Item $src $dst -Recurse -Force
            Get-ChildItem $dst -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
                Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        }
        foreach ($file in @("requirements.txt", "Dockerfile", "docker-compose.yml", "README.md")) {
            $src = Join-Path $scriptRoot $file
            if (Test-Path $src) { Copy-Item $src (Join-Path $appRoot $file) -Force }
        }
        # Ship the latest agent APK next to the code so the WebUI can serve it at
        # /api/v1/agent/apk and (optionally) install it over wireless adb.
        $apkSrc = Join-Path (Split-Path $scriptRoot -Parent) "android\app\build\outputs\apk\release\app-release.apk"
        if (Test-Path $apkSrc) {
            Copy-Item $apkSrc (Join-Path $appRoot "agent.apk") -Force
            $apkInfo = Get-Item (Join-Path $appRoot "agent.apk")
            Write-Host ("    agent.apk deployed ({0:N1} MB, {1})" -f ($apkInfo.Length / 1MB), $apkInfo.LastWriteTime) -ForegroundColor DarkGray
        } else {
            Write-Host "    (no agent APK found — build it with android/build-release.sh to enable remote upgrade)" -ForegroundColor DarkYellow
        }
        Write-Host "    code deployed ($((Get-ChildItem $appRoot -Recurse -File | Measure-Object).Count) files)" -ForegroundColor DarkGray
    } else {
        Write-Host "==> Using previously deployed code at $appRoot (pass -Redeploy to refresh)" -ForegroundColor DarkGray
    }
}
Set-Location $appRoot

if ($DeployOnly) {
    Write-Host "==> code deployed to $appRoot" -ForegroundColor Green
    exit 0
}

# ------------------------------------------------------------------- data dir
if ($fromWsl) {
    $venvDir = Join-Path $localBase "venv-win"
    $defaultData = Join-Path $localBase "data"
} else {
    $venvDir = Join-Path $scriptRoot ".venv-win"
    $defaultData = Join-Path $scriptRoot "data"
}

if ($DataDir) {
    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    $env:DATA_DIR = (Resolve-Path -LiteralPath $DataDir).Path
} elseif (-not $env:DATA_DIR) {
    $env:DATA_DIR = $defaultData
}
New-Item -ItemType Directory -Force -Path $env:DATA_DIR | Out-Null

if (-not $ImportData) {
    $seed = Join-Path $scriptRoot "data"
    if (-not (Test-Path (Join-Path $env:DATA_DIR "gateway.db")) -and (Test-Path (Join-Path $seed "gateway.db"))) {
        Write-Host "==> Seeding $env:DATA_DIR from $seed ..." -ForegroundColor Cyan
        Copy-DataFiles -From $seed -To $env:DATA_DIR
    }
}
if ($ImportData) {
    Write-Host "==> Importing data from $ImportData" -ForegroundColor Cyan
    Copy-DataFiles -From $ImportData -To $env:DATA_DIR -BackupExisting
}
if ($ExportData) {
    Write-Host "==> Exporting data to $ExportData" -ForegroundColor Cyan
    Copy-DataFiles -From $env:DATA_DIR -To $ExportData -BackupExisting
    if ($ExportOnly) { Write-Host "==> -ExportOnly: not starting the server." -ForegroundColor Green; exit 0 }
}

# ------------------------------------------------------------------ venv / port
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$python = $null
foreach ($cand in @("py", "python")) {
    if (Get-Command $cand -ErrorAction SilentlyContinue) { $python = $cand; break }
}

$proxyCheck = netsh interface portproxy show v4tov4 2>$null | Select-String "\b$Port\b"
if ($proxyCheck) {
    Write-Warning "Detected a Windows portproxy rule on port $Port (from earlier WSL2 testing):"
    Write-Warning ($proxyCheck -join "`n")
    Write-Warning "Free it in an Administrator PowerShell: netsh interface portproxy delete v4tov4 listenaddress=0.0.0.0 listenport=$Port"
}

$listening = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($listening.Count -gt 0) {
    $ownerPid = $listening[0].OwningProcess
    $owner = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
    throw "Port $Port is already in use by PID $ownerPid ($($owner.ProcessName)). Stop it first (a stale gateway instance can also hold the SQLite write lock)."
}

if (-not (Test-Path $venvPy)) {
    if (-not $python) {
        Write-Error "Python 3.10+ not found. Install from https://www.python.org/downloads/ (check 'Add python.exe to PATH')."
        exit 1
    }
    Write-Host "==> Creating Windows virtualenv at $venvDir ..." -ForegroundColor Cyan
    if ($python -eq "py") { & py -3 -m venv $venvDir } else { & python -m venv $venvDir }
    Write-Host "==> Installing dependencies ..." -ForegroundColor Cyan
    & $venvPy -m pip install --upgrade pip
    & $venvPy -m pip install -r (Join-Path $appRoot "requirements.txt")
}

if ($OpenFirewall) {
    $ruleName = "Android SIM Gateway $Port"
    if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
        Write-Host "==> Adding Windows Firewall inbound rule for TCP $Port (needs Administrator) ..." -ForegroundColor Cyan
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
    }
}

$env:HOST = "0.0.0.0"
$env:PORT = "$Port"
if ($AllowPrivateNotify) { $env:GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS = "1" }

$lanIps = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {
        $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and
        $_.InterfaceAlias -notlike "*WSL*"
    } | Select-Object -ExpandProperty IPAddress

Write-Host ""
Write-Host "================ Android SIM Gateway (Windows Native) ================" -ForegroundColor Green
Write-Host "WebUI  : http://127.0.0.1:$Port"
foreach ($ip in $lanIps) { Write-Host "Agent  : ws://${ip}:${Port}/ws/agent" }
Write-Host "CODE   : $appRoot"
Write-Host "DATA   : $env:DATA_DIR"
$liveDb = Join-Path $env:DATA_DIR "gateway.db"
if (Test-Path $liveDb) {
    $dbItem = Get-Item $liveDb
    Write-Host ("DB     : {0}  ({1:N1} MB, last write {2})" -f $dbItem.FullName, ($dbItem.Length / 1MB), $dbItem.LastWriteTime)
} else {
    Write-Host "DB     : (new — created on first request)"
}
Write-Host "======================================================================" -ForegroundColor Green
Write-Host ""

& $venvPy -m app
