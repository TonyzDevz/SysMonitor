<#
  SysMonitor — one-shot setup.

  Usage:
    powershell -ExecutionPolicy Bypass -File setup.ps1

  What it does:
    1. verifies Python 3.8+ is on PATH (3.12 recommended)
    2. installs the three dependencies (psutil, mss, pillow), user-site first
    3. creates the Startup-folder shortcut that runs the VBS watchdog at login
    4. health-checks the API and prints where the dashboard lives
  Nothing else is required: the wallpaper and Tahoma fonts ship inside the
  project, and the app is a single Python file with no build step.
#>
param()
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "== SysMonitor setup =="

# 1. python
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
  Write-Host "Python not found. Install from https://python.org and tick 'Add to PATH'." -ForegroundColor Red
  exit 1
}
$ver = & python -c "import sys; print('%d.%d' % sys.version_info[:2])"
Write-Host "python $ver  ($($py.Source))"
if ([version]$ver -lt [version]"3.8") {
  Write-Host "Python 3.8+ required (3.12 recommended)." -ForegroundColor Yellow
}

# 2. dependencies (user-site first: some locked-down installs block global writes)
& python -m pip install --user --quiet psutil mss pillow 2>$null
if ($LASTEXITCODE -ne 0) { & python -m pip install --quiet psutil mss pillow }
& python -c "import psutil, mss, PIL"
if ($LASTEXITCODE -ne 0) { Write-Host "dependency check failed." -ForegroundColor Red; exit 1 }
Write-Host "dependencies ok: psutil, mss, pillow"

# 3. startup shortcut -> watchdog
$startup = [Environment]::GetFolderPath('Startup')
$lnkPath = Join-Path $startup 'SystemWeb.lnk'
$wsh = Join-Path $root 'SystemWeb_watch.vbs'
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut($lnkPath)
$sc.TargetPath = 'wscript.exe'
$sc.Arguments = "`"$wsh`""
$sc.WorkingDirectory = $root
$sc.Description = 'SysMonitor watchdog'
$sc.Save()
Write-Host "startup shortcut created: $lnkPath"

# 4. start the server if it is not running, then health-check
$listening = Get-NetTCPConnection -LocalPort 5072 -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
  Start-Process pythonw -ArgumentList "$root\SystemWeb.py" -WindowStyle Hidden
  Start-Sleep -Seconds 4
}
$ok = $false
for ($i = 0; $i -lt 6 -and -not $ok; $i++) {
  try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:5072/api" -UseBasicParsing -TimeoutSec 4
    $ok = $true
    Write-Host "dashboard live at http://127.0.0.1:5072  (api returned $($r.StatusCode))" -ForegroundColor Green
  } catch { Start-Sleep -Seconds 2 }
}
if (-not $ok) {
  Write-Host "server not answering yet - start it manually:  pythonw SystemWeb.py" -ForegroundColor Yellow
}
