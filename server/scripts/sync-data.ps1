<#
.SYNOPSIS
  Move android-sim-gateway data between the three run modes.

.DESCRIPTION
  The gateway stores everything (SMS history, eSIM profile cache, keep-alive
  tasks, notification channels, egress SOCKS5 proxies) in ONE SQLite file
  `gateway.db` plus `config.json` (secrets) and `egress/sing-box.json`.

  Three places it can live:

    1. WSL2 repo copy      <repo>\server\data
    2. Native Windows      %LOCALAPPDATA%\android-sim-gateway\data
       (Windows SQLite cannot use WAL on the \\wsl.localhost 9P share:
        it fails with "database is locked", so native runs use NTFS.)
    3. PVE / Linux Docker  <repo>\server\data  (bind-mounted to /data)

  This helper copies one -> the other, always timestamp-backing-up the
  destination `gateway.db` first and refusing to touch a DB that looks live
  (a non-empty `-wal` sidecar means a server currently has it open).

.PARAMETER Direction
  toRepo    : native-Windows data  ->  <repo>\server\data   (for PVE/Docker migration)
  fromRepo  : <repo>\server\data   ->  native-Windows data  (restore a backup)
  toPath    : native-Windows data  ->  -Target <dir>        (arbitrary backup)
  fromPath  : -Target <dir>        ->  native-Windows data  (restore a backup)

.PARAMETER Target
  Directory used by -Direction toPath / fromPath.

.EXAMPLE
  .\sync-data.ps1 -Direction toRepo
  .\sync-data.ps1 -Direction toPath -Target 'D:\backup\sim-gateway'
  .\sync-data.ps1 -Direction fromPath -Target 'D:\backup\sim-gateway'

.NOTES
  Stop the gateway server before importing (otherwise the DB is locked).
  WAL/SHM sidecars are never copied: they are transient.
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("toRepo", "fromRepo", "toPath", "fromPath")]
    [string]$Direction,

    [string]$Target,

    # Discard stale WAL/SHM sidecars in the destination instead of refusing.
    [switch]$Force,

    # Live native-Windows data directory (override if you used run-windows.ps1 -DataDir).
    [string]$LocalData = (Join-Path $env:LOCALAPPDATA "android-sim-gateway\data")
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8

# <repo> = parent of this script's directory (server\scripts -> server -> repo)
$serverDir = Split-Path $PSScriptRoot -Parent
$repoDir = Split-Path $serverDir -Parent
$repoData = Join-Path $serverDir "data"

function New-Stamp { (Get-Date).ToString("yyyyMMdd-HHmmss") }

function Show-DataDir {
    param([string]$Path, [string]$Label)
    Write-Host "  $Label : $Path" -ForegroundColor Cyan
    if (-not (Test-Path $Path)) { Write-Host "    (missing)" -ForegroundColor DarkGray; return }
    foreach ($name in @("gateway.db", "config.json")) {
        $f = Join-Path $Path $name
        if (Test-Path $f) {
            $i = Get-Item $f
            Write-Host ("    {0,-12} {1,8:N1} MB  {2}" -f $name, ($i.Length / 1MB), $i.LastWriteTime)
        }
    }
}

function Assert-NotLive {
    param([string]$Path)
    $wal = Join-Path $Path "gateway.db-wal"
    if ((Test-Path $wal) -and (Get-Item $wal).Length -gt 0) {
        if ($Force) {
            Write-Host "    -Force: removing stale WAL/SHM sidecars in target" -ForegroundColor DarkYellow
            foreach ($suffix in @("-wal", "-shm")) {
                $f = Join-Path $Path "gateway.db$suffix"
                if (Test-Path $f) { Remove-Item $f -Force -ErrorAction SilentlyContinue }
            }
            return
        }
        throw "The destination DB appears to be open ($wal is non-empty). Stop the gateway server first, then re-run (or pass -Force to discard stale sidecars)."
    }
}

# Consistent copy of a WAL-mode SQLite database: Python's sqlite3 backup API
# snapshots committed data *including* frames still sitting in the -wal file.
# A plain file copy of gateway.db alone silently loses the newest transactions.
function Copy-SqliteDb {
    param([string]$From, [string]$To)
    $py = $null
    foreach ($cand in @("py", "python")) {
        if (Get-Command $cand -ErrorAction SilentlyContinue) { $py = $cand; break }
    }
    if (-not $py) {
        $venvPy = Join-Path $env:LOCALAPPDATA "android-sim-gateway\venv-win\Scripts\python.exe"
        if (Test-Path $venvPy) { $py = $venvPy }
    }
    if (-not $py) {
        Write-Warning "No Python found: falling back to a raw file copy (recent WAL frames may be lost). Stop the server first for a clean copy."
        Copy-Item $From $To -Force
        return
    }
    $code = 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()'
    if ($py -eq "py") {
        & py -3 -c $code $From $To
    } else {
        & $py -c $code $From $To
    }
    if ($LASTEXITCODE -ne 0) { throw "sqlite backup failed (exit $LASTEXITCODE)" }
}

function Copy-Data {
    param([string]$From, [string]$To)
    $srcDb = Join-Path $From "gateway.db"
    if (-not (Test-Path $srcDb)) { throw "source gateway.db not found: $srcDb" }
    New-Item -ItemType Directory -Force -Path $To | Out-Null
    Assert-NotLive -Path $To
    $dstDb = Join-Path $To "gateway.db"

    # Stage on local NTFS first. Two reasons:
    #  * SQLite cannot create/lock a database on the \\wsl.localhost 9P share
    #    ("database is locked" / silent 0-byte files), so we never open SQLite
    #    against a UNC path in either direction.
    #  * A source that was left in WAL mode needs its -wal/-shm sidecars staged
    #    together with the main file to be consistent.
    $stage = Join-Path $env:TEMP ("asgw-stage-" + (New-Stamp))
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    try {
        Copy-Item $srcDb (Join-Path $stage "gateway.db") -Force
        foreach ($suffix in @("-wal", "-shm")) {
            $side = "$srcDb$suffix"
            if (Test-Path $side) { Copy-Item $side (Join-Path $stage "gateway.db$suffix") -Force }
        }
        $snapshot = Join-Path $stage "snapshot.db"
        Copy-SqliteDb -From (Join-Path $stage "gateway.db") -To $snapshot

        if (Test-Path $dstDb) {
            $bak = "$dstDb.bak-$(New-Stamp)"
            Copy-Item $dstDb $bak -Force
            Write-Host "    backup of previous DB -> $bak" -ForegroundColor DarkGray
        }
        # Plain file copy: no SQLite involved, so a UNC destination is fine.
        Copy-Item $snapshot $dstDb -Force
    } finally {
        Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
    }

    $srcCfg = Join-Path $From "config.json"
    if (Test-Path $srcCfg) { Copy-Item $srcCfg (Join-Path $To "config.json") -Force }
    $srcEgress = Join-Path $From "egress"
    if (Test-Path $srcEgress) {
        Copy-Item $srcEgress (Join-Path $To "egress") -Recurse -Force
    }
    # never carry WAL/SHM across (transient; a stale -wal corrupts a copy)
    foreach ($suffix in @("-wal", "-shm")) {
        $stale = Join-Path $To "gateway.db$suffix"
        if (Test-Path $stale) { Remove-Item $stale -Force -ErrorAction SilentlyContinue }
    }
}

Write-Host ""
Write-Host "android-sim-gateway :: data sync" -ForegroundColor Green
Show-DataDir -Path $LocalData -Label "Windows local"
Show-DataDir -Path $repoData  -Label "Repo/server "
Write-Host ""

switch ($Direction) {
    "toRepo" {
        Write-Host "==> Windows local  ->  repo\server\data" -ForegroundColor Yellow
        Copy-Data -From $LocalData -To $repoData
    }
    "fromRepo" {
        Write-Host "==> repo\server\data  ->  Windows local" -ForegroundColor Yellow
        Copy-Data -From $repoData -To $LocalData
    }
    "toPath" {
        if (-not $Target) { throw "-Direction toPath requires -Target <directory>" }
        Write-Host "==> Windows local  ->  $Target" -ForegroundColor Yellow
        Copy-Data -From $LocalData -To $Target
    }
    "fromPath" {
        if (-not $Target) { throw "-Direction fromPath requires -Target <directory>" }
        Write-Host "==> $Target  ->  Windows local" -ForegroundColor Yellow
        Copy-Data -From $Target -To $LocalData
    }
}

Write-Host ""
Write-Host "Done. After copying, verify with:" -ForegroundColor Green
Write-Host "  python -c ""import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);print(c.execute('select count(*) from sms_messages').fetchone())"" <path>\gateway.db"
Write-Host ""
