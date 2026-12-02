# start_rgb.ps1 - Native PowerShell launcher for the WebRGB lighting bridge.
# Replaces start_rgb.bat (no cmd.exe &/line-ending/encoding pitfalls).
#
# Usage:
#   .\start_rgb.ps1                 # normal: OpenRGB (min) + bridge via pythonw (no window)
#   .\start_rgb.ps1 -DebugMode      # bridge via python.exe, visible console (see server.py errors)
#   .\start_rgb.ps1 -NoOpenRGB      # do not launch OpenRGB (already running / headless box)
#
# Must be run as Administrator (OpenRGB needs SMBus access). If not admin,
# the script will try to self-elevate via UAC.

[CmdletBinding()]
param(
    [switch]$DebugMode,    # run server.py with python.exe (visible console) for troubleshooting
    [switch]$NoOpenRGB     # skip launching OpenRGB (assume SDK already up on 6742)
)

$ErrorActionPreference = 'Stop'

# ---- self-elevate to Administrator if needed ----
$isAdmin = ([Security.Principal.WindowsPrincipal]::new(
    [Security.Principal.WindowsIdentity]::GetCurrent()
)).IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)

if (-not $isAdmin) {
    Write-Host 'Requesting Administrator privileges (OpenRGB needs SMBus access)...' -ForegroundColor Yellow
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`"" +
                     $(if ($DebugMode) { ' -DebugMode' } else { '' }) +
                     $(if ($NoOpenRGB) { ' -NoOpenRGB' } else { '' })
    $psi.Verb = 'runas'
    try {
        [System.Diagnostics.Process]::Start($psi) | Out-Null
    } catch {
        Write-Error "Failed to elevate. Please run PowerShell as Administrator manually."
    }
    exit 0
}

# ---- resolve paths relative to this script ----
$Base = Split-Path -Parent $MyInvocation.MyCommand.Path
$OpenRGB = Join-Path $Base 'OpenRGB Windows 64-bit\OpenRGB.exe'
$Pyw = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'
$Py  = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$Script = Join-Path $Base 'server.py'

# Prefer the interpreter pinned by install_webrgb.ps1. This prevents
# "deps installed with Python A, server started with Python B" when Python
# was auto-installed into a non-default location.
$PyPin = Join-Path $Base 'python_path.txt'
if (Test-Path -LiteralPath $PyPin) {
    $pinned = (Get-Content -LiteralPath $PyPin -TotalCount 1 -ErrorAction SilentlyContinue)
    if ($pinned) { $pinned = ([string]$pinned).Trim() }
    if ($pinned -and (Test-Path -LiteralPath $pinned)) {
        $Py = $pinned
        $candidatePyw = Join-Path (Split-Path -Parent $pinned) 'pythonw.exe'
        if (Test-Path -LiteralPath $candidatePyw) { $Pyw = $candidatePyw } else { $Pyw = $pinned }
        Write-Host "Using pinned Python: $Py" -ForegroundColor DarkGray
    } else {
        Write-Warning "python_path.txt points to a missing interpreter ($pinned); falling back."
    }
}

# fallback: find pythonw/python on PATH if the hardcoded path does not exist
if (-not (Test-Path $Pyw)) {
    $p = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
    if ($p) { $Pyw = $p }
}
if (-not (Test-Path $Py)) {
    $p = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($p) { $Py = $p }
}

$openrgbStatus = if (Test-Path $OpenRGB) { '' } else { ' (NOT FOUND)' }
$pywStatus = if (Test-Path $Pyw) { '' } else { ' (NOT FOUND)' }
$pyStatus = if (Test-Path $Py) { '' } else { ' (NOT FOUND)' }
$scriptStatus = if (Test-Path $Script) { '' } else { ' (NOT FOUND)' }
Write-Host "Base   : $Base"
Write-Host "OpenRGB: $OpenRGB$openrgbStatus"
Write-Host "Pyw    : $Pyw$pywStatus"
Write-Host "Py     : $Py$pyStatus"
Write-Host "Script : $Script$scriptStatus"

# ---- 1) kill old OpenRGB / bridge instances (avoid port conflicts) ----
Write-Host 'Killing old OpenRGB / bridge instances...' -ForegroundColor Gray
Stop-Process -Name 'OpenRGB' -Force -ErrorAction SilentlyContinue
Stop-Process -Name 'pythonw' -Force -ErrorAction SilentlyContinue

# ---- 1.5) stop conflicting motherboard vendor RGB services/processes ----
# Prevent ASUS / MSI / GIGABYTE / ASRock lighting software from locking SMBus/HID.
$vendorServices = @(
    'LightingService',       # ASUS Aura / Armoury Crate
    'AsusAuraService',       # ASUS Aura legacy
    'Mystic_Light_Service',  # MSI Mystic Light
    'AsrPolychromeRGB'       # ASRock Polychrome RGB
)
$vendorProcs = @(
    'LightingService', 'Aac*Hal*',                    # ASUS
    'LEDKeeper2', 'LEDKeeper', 'MysticLight',         # MSI
    'RGBFusion', 'SelLedV2',                          # GIGABYTE
    'AsrPolychromeRGB', 'ASRRGBLED'                   # ASRock
)
$stoppedAny = $false
foreach ($svcName in $vendorServices) {
    $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -ne 'Stopped') {
        try {
            Stop-Service -Name $svcName -Force -ErrorAction Stop
            Write-Host "Stopped conflicting RGB service: $svcName" -ForegroundColor DarkGray
            $stoppedAny = $true
        } catch {
            Write-Warning "Failed to stop service $svcName : $($_.Exception.Message)"
        }
    }
}
$procs = Get-Process -Name $vendorProcs -ErrorAction SilentlyContinue
if ($procs) {
    foreach ($p in $procs) {
        try {
            Stop-Process -Id $p.Id -Force -ErrorAction Stop
            Write-Host "Stopped conflicting RGB process: $($p.ProcessName) (PID $($p.Id))" -ForegroundColor DarkGray
            $stoppedAny = $true
        } catch {}
    }
}
if ($stoppedAny) { Start-Sleep -Milliseconds 500 }

Start-Sleep -Seconds 2   # let ports release

# ---- 2) launch OpenRGB headless server (SDK, port 6742) ----
$hideConsole = $true
$cfgFile = Join-Path $Base 'config.ini'
if (Test-Path -LiteralPath $cfgFile) {
    $inApp = $false
    foreach ($ln in (Get-Content -LiteralPath $cfgFile -ErrorAction SilentlyContinue)) {
        $t = $ln.Trim()
        if ($t -match '^\[(.+)\]$') { $inApp = ($Matches[1].Trim().ToLower() -eq 'app'); continue }
        if ($inApp -and $t -match '^hide_console\s*=\s*(.+)$') {
            $val = $Matches[1].Trim().ToLower()
            if ($val -in @('no', 'false', '0', 'off')) { $hideConsole = $false }
        }
    }
}
if (-not $NoOpenRGB) {
    if (Test-Path $OpenRGB) {
        Write-Host 'Starting OpenRGB (--server)...' -ForegroundColor Cyan
        $orgbWinStyle = if ($hideConsole -and -not $DebugMode) { 'Hidden' } else { 'Minimized' }
        Start-Process -FilePath $OpenRGB -ArgumentList '--server' -WindowStyle $orgbWinStyle
    } else {
        Write-Warning "OpenRGB.exe not found at $OpenRGB ; skipping OpenRGB launch. Start it manually with SDK Server enabled."
    }
}

# ---- 3) wait for SDK port 6742 (up to ~45s) ----
if (-not $NoOpenRGB) {
    $n = 0
    Write-Host 'Waiting for OpenRGB SDK on 127.0.0.1:6742 ...' -ForegroundColor Gray
    while ($n -lt 45) {
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $tcp.Connect('127.0.0.1', 6742)
            $tcp.Close()
            Write-Host 'SDK port 6742 ready.' -ForegroundColor Green
            break
        } catch {
            Start-Sleep -Seconds 1
            $n++
        }
    }
    if ($n -ge 45) {
        Write-Warning 'OpenRGB SDK did not come up in 45s. Bridge will still start; lighting may stay unconnected until you fix OpenRGB (run as Admin, enable SDK Server).'
    }
}

# ---- 3.5) allow LAN access on 8181 (firewall) ----
# 手机/局域网访问需要入站放行 8181。仅在管理员时生效; 非管理员静默跳过。
# 幂等: 规则已存在则 netsh 报 已存在, 不影响。
$isAdmin = ([Security.Principal.WindowsIdentity]::GetCurrent().Groups -contains 'S-1-5-32-544')
if ($isAdmin) {
    try {
        netsh advfirewall firewall add rule name="WebRGB_8181" dir=in action=allow protocol=TCP localport=8181 >$null 2>&1
        Write-Host 'Firewall: allowed inbound TCP 8181 (LAN/phone access).' -ForegroundColor DarkGray
    } catch {
        Write-Host 'Firewall: could not add rule, ignored.' -ForegroundColor DarkGray
    }
} else {
    Write-Host 'Firewall: not Admin, skipped inbound 8181 rule (phone/LAN may be blocked by Windows Firewall).' -ForegroundColor DarkGray
}

# ---- 4) start the Python bridge ----
if ($DebugMode) {
    if (-not (Test-Path $Py)) {
        Write-Error "python.exe not found at $Py and not on PATH. Cannot start debug console."
        exit 1
    }
    Write-Host 'Starting bridge in DEBUG mode (python.exe, visible console)...' -ForegroundColor Magenta
    Write-Host '  (set RGB_DEBUG=1 so server.py keeps its console window visible)' -ForegroundColor Gray
    $env:RGB_DEBUG = '1'
    # Visible console: run in current window so you can read server.py tracebacks live.
    & $Py $Script
} else {
    if (-not (Test-Path $Pyw)) {
        Write-Error "pythonw.exe not found at $Pyw and not on PATH. Cannot start silent bridge."
        exit 1
    }
    Write-Host 'Starting bridge silently (pythonw, no window)...' -ForegroundColor Cyan
    Start-Process -FilePath $Pyw -ArgumentList "`"$Script`"" -WindowStyle Hidden
}

# ---- 5) wait for web port 8181 then open browser ----
# 45s 容错: 自提升/冷启动下首次导入 comtypes/pycaw/openrgb 客户端较慢, 且 OpenRGB 刚被重启
# 做硬件枚举(如 Creative AE-5 初始化重试)会拖慢整体节奏, 20s 偶发误报"启动崩了"。
$m = 0
Write-Host 'Waiting for web console on 127.0.0.1:8181 ...' -ForegroundColor Gray
while ($m -lt 45) {
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $tcp.Connect('127.0.0.1', 8181)
        $tcp.Close()
        Write-Host 'Web console ready. Opening browser...' -ForegroundColor Green
        Start-Process 'http://127.0.0.1:8181/'
        break
    } catch {
        Start-Sleep -Seconds 1
        $m++
    }
}
if ($m -ge 45) {
    Write-Warning 'Web console did not come up in 45s. Check the bridge log / debug console (or run .\start_rgb.ps1 -DebugMode).'
}

# In debug mode the bridge runs in this window; keep it open until user presses a key.
if ($DebugMode) {
    Write-Host ''
    Write-Host 'Debug bridge running. Press any key to stop the bridge and exit...' -ForegroundColor Yellow
    $null = $Host.UI.RawUI.ReadKey('NoEcho,IncludeKeyDown')
    Stop-Process -Name 'python' -Force -ErrorAction SilentlyContinue
}
