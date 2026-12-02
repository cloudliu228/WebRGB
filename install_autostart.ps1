# ============================================================
#  install_autostart.ps1  -  Run as Administrator
#  1) Ensure WebRGB required Python libs are installed
#     (openrgb-python, pythonnet)
#  2) Create (or update) scheduled task RGBBridgeAutoStart so the
#     RGB web bridge + OpenRGB start silently at every user logon.
#
#  NOTE: this now launches the native PowerShell launcher
#        start_rgb.ps1 (which replaced the old start_rgb.bat).
#
#  Task properties:
#    - Trigger : At user logon
#    - Account : current user, Interactive, RunLevel Highest
#                (Highest is REQUIRED so OpenRGB can access SMBus /
#                 motherboard RGB controllers)
#    - Window  : Hidden
#    - Action  : powershell.exe -NoProfile -ExecutionPolicy Bypass
#                -File "<dir>\start_rgb.ps1"
# ============================================================
$ErrorActionPreference = "Stop"

# ------------------------------------------------------------
# 0) Locate python / pip (same resolution as start_rgb.ps1)
# ------------------------------------------------------------
$Py  = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$Pyw = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'
if (-not (Test-Path $Py)) {
    $p = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($p) { $Py = $p } else { Write-Error "python.exe not found. Install Python 3.12 first."; exit 1 }
}

# ------------------------------------------------------------
# 1) Ensure required libraries
# ------------------------------------------------------------
# WebRGB deps:
#   openrgb-python  -> server.py  (import openrgb)
#   pythonnet       -> lhm_direct.py (import clr, loads LibreHardwareMonitorLib.dll)
$Required = @(
    @{Name="openrgb-python"; Import="openrgb"},
    @{Name="pythonnet";      Import="clr"}
)

Write-Host "Checking WebRGB Python dependencies..." -ForegroundColor Cyan
$NeedInstall = @()
foreach ($pkg in $Required) {
    $ok = & $Py -c "import $($pkg.Import)" 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Host ("  [OK]   {0} (import '{1}')" -f $pkg.Name, $pkg.Import) -ForegroundColor Green
    } else {
        Write-Host ("  [MISS] {0} (import '{1}') -> will install" -f $pkg.Name, $pkg.Import) -ForegroundColor Yellow
        $NeedInstall += $pkg.Name
    }
}

if ($NeedInstall.Count -gt 0) {
    Write-Host "Installing missing packages via pip..." -ForegroundColor Magenta
    # upgrade pip quietly first (best-effort)
    & $Py -m pip install --upgrade pip 2>$null | Out-Null
    foreach ($pkg in $NeedInstall) {
        Write-Host ("  pip install {0}" -f $pkg) -ForegroundColor Cyan
        & $Py -m pip install $pkg
        if ($LASTEXITCODE -ne 0) {
            Write-Error ("Failed to install {0}. Check network and retry." -f $pkg)
            exit 1
        }
    }
    # verify
    foreach ($pkg in $NeedInstall) {
        $ok = & $Py -c "import $($pkg.Import)" 2>$devnull
        if ($LASTEXITCODE -ne 0) {
            Write-Error ("Verification failed for {0} after install." -f $pkg)
            exit 1
        }
    }
    Write-Host "All dependencies installed." -ForegroundColor Green
} else {
    Write-Host "All dependencies already present. Nothing to install." -ForegroundColor Green
}

# ------------------------------------------------------------
# 2) Register / update scheduled task
# ------------------------------------------------------------
$ps1 = Join-Path $PSScriptRoot "start_rgb.ps1"
if (-not (Test-Path $ps1)) {
    Write-Error "start_rgb.ps1 not found next to this script at: $ps1"
    exit 1
}

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ps1`""

$trigger = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

# -Force recreates the task, replacing the old one that pointed at start_rgb.bat
Register-ScheduledTask -TaskName "RGBBridgeAutoStart" `
    -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force

Write-Host ""
Write-Host "Created/updated scheduled task: RGBBridgeAutoStart"
Write-Host "  Action   : powershell.exe -File start_rgb.ps1"
Write-Host "  Trigger  : At logon"
Write-Host "  Privilege: Highest (needed for OpenRGB SMBus access)"
Write-Host "  Window   : Hidden"
Write-Host ""
Write-Host "Test it immediately with:"
Write-Host "  Start-ScheduledTask -TaskName RGBBridgeAutoStart"
Write-Host "Or open Task Scheduler and run 'RGBBridgeAutoStart' manually."
