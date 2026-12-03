# install_webrgb_online.ps1 - Online installer for WebRGB
# Downloads Python 3.12 (if absent), PyPI dependencies (with mirror fallback),
# PawnIO driver (if absent), and LibreHardwareMonitor DLLs (if absent).
# Keeps the offline install_webrgb.ps1 / install_webrgb.bat untouched.

[CmdletBinding()]
param(
    [switch]$NoStart,     # install everything but do not launch OpenRGB / server.py
    [switch]$UseMirror    # prefer Tsinghua PyPI / Python mirror first
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11 -bor [Net.SecurityProtocolType]::Tls

# ---- self-elevate to Administrator ----
$isAdmin = ([Security.Principal.WindowsPrincipal]::new(
    [Security.Principal.WindowsIdentity]::GetCurrent()
)).IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)

if (-not $isAdmin) {
    Write-Host 'Requesting Administrator privileges...' -ForegroundColor Yellow
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`""
    if ($NoStart)   { $argList += ' -NoStart' }
    if ($UseMirror) { $argList += ' -UseMirror' }
    $psi.Arguments = $argList
    $psi.Verb = 'runas'
    try {
        [System.Diagnostics.Process]::Start($psi) | Out-Null
    } catch {
        Write-Error 'Failed to elevate. Please run PowerShell as Administrator.'
    }
    exit 0
}

# ---- resolve paths ----
$Base    = Split-Path -Parent $MyInvocation.MyCommand.Path
$Setup   = Join-Path $Base 'PawnIO_setup.exe'
$OpenRGB = Join-Path $Base 'OpenRGB Windows 64-bit\OpenRGB.exe'
$LhmDir  = Join-Path $Base 'LibreHardwareMonitor'
$LhmDll  = Join-Path $LhmDir 'LibreHardwareMonitorLib.dll'
$Script  = Join-Path $Base 'server.py'
$Starter = Join-Path $Base 'start_rgb.ps1'

Write-Host '=== WebRGB online install ===' -ForegroundColor Cyan
Write-Host "Dir: $Base"

# ---- shared helper functions ----
function Invoke-Native {
    param([switch]$Quiet, [switch]$SilentProbe)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $cmd = $args[0]
        $rest = @()
        if ($args.Count -gt 1) { $rest = @($args[1..($args.Count - 1)]) }
        if ($SilentProbe) { $null = & $cmd @rest 2>$null }
        elseif ($Quiet)   { $null = & $cmd @rest }
        else              { & $cmd @rest }
    } finally { $ErrorActionPreference = $old }
    return $LASTEXITCODE
}

function Invoke-NativeCapture {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'SilentlyContinue'
    try {
        $cmd = $args[0]
        $rest = @()
        if ($args.Count -gt 1) { $rest = @($args[1..($args.Count - 1)]) }
        $out = & $cmd @rest 2>$null
    } finally { $ErrorActionPreference = $old }
    return @($out | ForEach-Object { [string]$_ })
}

function Download-WithFallback {
    param([string[]]$Urls, [string]$OutFile, [string]$Label)
    foreach ($u in $Urls) {
        try {
            Write-Host "  Downloading $Label from $u ..." -ForegroundColor Gray
            Invoke-WebRequest -Uri $u -OutFile $OutFile -UseBasicParsing -TimeoutSec 60
            if ((Test-Path -LiteralPath $OutFile) -and (Get-Item -LiteralPath $OutFile).Length -gt 10240) {
                return $true
            }
        } catch {
            Write-Warning "  Download failed ($u): $($_.Exception.Message)"
        }
    }
    return $false
}

function Test-RealPython($py) {
    if (-not $py -or -not (Test-Path $py)) { return $false }
    $rc = Invoke-Native -SilentProbe $py -c "import sys, ensurepip; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    return ($rc -eq 0)
}

function Test-Imports($py) {
    $rc = Invoke-Native -SilentProbe $py -c "import openrgb, pycaw, comtypes, soundcard, numpy, PIL, qrcode, clr"
    return ($rc -eq 0)
}

function Test-PawnIO {
    $rc = Invoke-Native -SilentProbe sc.exe query PawnIO
    return ($rc -eq 0)
}

function Get-PyPath {
    $cands = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe'),
        (Join-Path $env:ProgramFiles 'Python312\python.exe'),
        (Join-Path $env:ProgramFiles 'Python313\python.exe'),
        (Join-Path $env:ProgramFiles 'Python311\python.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Python312\python.exe')
    )
    foreach ($p in $cands) {
        if ((Test-Path $p) -and (Test-RealPython $p)) { return $p }
    }
    foreach ($root in @('HKLM:\SOFTWARE\Python\PythonCore',
                        'HKCU:\SOFTWARE\Python\PythonCore',
                        'HKLM:\SOFTWARE\WOW6432Node\Python\PythonCore')) {
        if (-not (Test-Path $root)) { continue }
        foreach ($k in @(Get-ChildItem -LiteralPath $root -ErrorAction SilentlyContinue)) {
            $ip = Join-Path $k.PSPath 'InstallPath'
            if (-not (Test-Path $ip)) { continue }
            $dir = (Get-Item -LiteralPath $ip -ErrorAction SilentlyContinue).GetValue('')
            if (-not $dir) { continue }
            $p = Join-Path $dir 'python.exe'
            if ((Test-Path $p) -and (Test-RealPython $p)) { return $p }
        }
    }
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        foreach ($line in @(Invoke-NativeCapture py -0p)) {
            if ($line -match '([A-Za-z]:\\[^\r\n]*?python\.exe)') {
                $p = $Matches[1].Trim()
                if ((Test-Path $p) -and (Test-RealPython $p)) { return $p }
            }
        }
    }
    $c = Get-Command python -ErrorAction SilentlyContinue
    if ($c -and (Test-RealPython $c.Source)) { return $c.Source }
    return $null
}

function Update-PathFromRegistry {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user    = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

function Install-Python312Online {
    $script:PythonInstallMethod = 'none'
    $ver = '3.12.10'
    $file = "python-$ver-amd64.exe"
    $localExe = Join-Path $Base $file
    $tempExe  = Join-Path $env:TEMP $file
    $expectedSha = '67B5635E80EA51072B87941312D00EC8927C4DB9BA18938F7AD2D27B328B95FB'
    $exe = $null
    $isTemp = $false

    if (Test-Path -LiteralPath $localExe) {
        Write-Host "  Found local installer: $localExe" -ForegroundColor Gray
        $exe = $localExe
    } else {
        $urls = if ($UseMirror) {
            @(
                "https://mirrors.tuna.tsinghua.edu.cn/python/$ver/$file",
                "https://www.python.org/ftp/python/$ver/$file"
            )
        } else {
            @(
                "https://www.python.org/ftp/python/$ver/$file",
                "https://mirrors.tuna.tsinghua.edu.cn/python/$ver/$file"
            )
        }
        if (-not (Download-WithFallback -Urls $urls -OutFile $tempExe -Label "Python $ver")) {
            Write-Host '  Failed to download Python installer.' -ForegroundColor Red
            return $null
        }
        $exe = $tempExe
        $isTemp = $true
    }

    try {
        $fs = [System.IO.File]::OpenRead($exe)
        try { $head = New-Object byte[] 2; $null = $fs.Read($head, 0, 2) } finally { $fs.Dispose() }
        if ($head[0] -ne 0x4D -or $head[1] -ne 0x5A) {
            Write-Host "  Downloaded file is not a valid Windows executable: $exe" -ForegroundColor Red
            return $null
        }
        $actualSha = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToUpperInvariant()
        Write-Host "  SHA256: $actualSha" -ForegroundColor DarkGray
        if ($actualSha -ne $expectedSha) {
            Write-Warning '  SHA256 differs from recorded python-3.12.10-amd64.exe hash.'
        }

        Write-Host '  Installing Python silently (InstallAllUsers=1 PrependPath=1)...' -ForegroundColor Gray
        $p = Start-Process -FilePath $exe -ArgumentList '/quiet', 'InstallAllUsers=1', 'PrependPath=1',
             'Include_test=0', 'Include_doc=0' -Wait -PassThru
        if ($p.ExitCode -ne 0) { Write-Warning "  Python installer exit code $($p.ExitCode)" }
    } finally {
        if ($isTemp -and (Test-Path -LiteralPath $tempExe)) {
            Remove-Item -LiteralPath $tempExe -Force -ErrorAction SilentlyContinue
        }
    }

    Update-PathFromRegistry
    $py = Get-PyPath
    if ($py) { $script:PythonInstallMethod = if ($isTemp) { 'online-installer' } else { 'local-installer' } }
    return $py
}

# ---- 0) python ----
Write-Host "`n[0/5] Python (needs 3.11+; downloads 3.12.10 online if absent)..." -ForegroundColor Cyan
$script:PythonInstallMethod = 'none'
$PythonPreexisting = $false
$Py = Get-PyPath
if ($Py) {
    $PythonPreexisting = $true
    $pyVer = (@(Invoke-NativeCapture $Py -c "import sys; print('%d.%d.%d' % sys.version_info[:3])") -join '').Trim()
    Write-Host "Python : $Py  ($pyVer)" -ForegroundColor Green
} else {
    Write-Host '  No usable Python found -> downloading & installing Python 3.12.10...' -ForegroundColor Yellow
    $Py = Install-Python312Online
    if (-not $Py) {
        Read-Host 'Python installation failed. Press Enter to exit'
        exit 1
    }
    $pyVer = (@(Invoke-NativeCapture $Py -c "import sys; print('%d.%d.%d' % sys.version_info[:3])") -join '').Trim()
    Write-Host "Python installed: $Py ($pyVer)" -ForegroundColor Green
}

$PyPin = Join-Path $Base 'python_path.txt'
Set-Content -LiteralPath $PyPin -Value $Py -Encoding ASCII -Force

$pkgs = @('openrgb-python', 'pycaw', 'comtypes', 'soundcard', 'numpy', 'pillow', 'qrcode', 'pythonnet')
$StatePath = Join-Path $Base 'install_state.json'
$prevState = $null
if (Test-Path -LiteralPath $StatePath) {
    try { $prevState = Get-Content -LiteralPath $StatePath -Raw | ConvertFrom-Json } catch { }
}
if ($prevState -and $prevState.PythonPreexisting -eq $false -and $PythonPreexisting) {
    $PythonPreexisting = $false
    if ($prevState.InstallMethod) { $script:PythonInstallMethod = $prevState.InstallMethod }
}
$state = [ordered]@{
    Schema            = 1
    InstalledAt       = (Get-Date).ToString('s')
    PythonPreexisting = [bool]$PythonPreexisting
    PythonPath        = $Py
    PythonVersion     = $pyVer
    InstallMethod     = [string]$script:PythonInstallMethod
    Packages          = $pkgs
    DepsSource        = 'pypi-online'
}
$state | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $StatePath -Encoding UTF8

# ---- 1) preflight & online resources (LibreHardwareMonitor DLLs) ----
Write-Host "`n[1/5] Preflight & LibreHardwareMonitor..." -ForegroundColor Cyan
foreach ($f in @($Script, (Join-Path $Base 'index.html'), (Join-Path $Base 'gpu_rgb.py'),
                 (Join-Path $Base 'keyboard_control.py'), (Join-Path $Base 'mouse_battery.py'),
                 (Join-Path $Base 'lhm_direct.py'), (Join-Path $Base 'config.ini'))) {
    if (-not (Test-Path -LiteralPath $f)) {
        Write-Warning "Missing core file: $f"
    }
}
if (-not (Test-Path -LiteralPath $OpenRGB)) {
    Write-Host '  OpenRGB.exe missing -> downloading latest OpenRGB Windows 64-bit from Codeberg...' -ForegroundColor Yellow
    $orgbUrls = @()
    try {
        $rel = Invoke-RestMethod -Uri 'https://codeberg.org/api/v1/repos/OpenRGB/OpenRGB/releases/latest' -TimeoutSec 15
        foreach ($a in $rel.assets) {
            if ($a.name -match 'Windows_64.*\.zip$') {
                $orgbUrls += $a.browser_download_url
                break
            }
        }
    } catch { }
    $orgbUrls += 'https://codeberg.org/OpenRGB/OpenRGB/releases/download/release_1.1/OpenRGB_1.1_Windows_64_8e16de2.zip'
    $orgbZip = Join-Path $env:TEMP 'OpenRGB_Windows_64.zip'
    $orgbTmp = Join-Path $env:TEMP 'openrgb_extract'
    $orgbTargetDir = Split-Path -Parent $OpenRGB
    if (Download-WithFallback -Urls $orgbUrls -OutFile $orgbZip -Label 'OpenRGB Windows 64-bit') {
        try {
            if (Test-Path -LiteralPath $orgbTmp) { Remove-Item -LiteralPath $orgbTmp -Recurse -Force }
            Expand-Archive -LiteralPath $orgbZip -DestinationPath $orgbTmp -Force
            $exeItem = Get-ChildItem -LiteralPath $orgbTmp -Filter 'OpenRGB.exe' -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($exeItem) {
                $srcDir = $exeItem.DirectoryName
                New-Item -ItemType Directory -Path $orgbTargetDir -Force | Out-Null
                Copy-Item -Path (Join-Path $srcDir '*') -Destination $orgbTargetDir -Recurse -Force
                Write-Host "  Extracted OpenRGB into $orgbTargetDir" -ForegroundColor Green
            } else {
                Write-Warning '  OpenRGB.exe not found inside downloaded archive.'
            }
        } catch {
            Write-Warning "  Failed to extract OpenRGB: $($_.Exception.Message)"
        } finally {
            Remove-Item -LiteralPath $orgbZip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $orgbTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        Write-Warning "  Failed to download OpenRGB. Download manually and extract into: $orgbTargetDir"
    }
} else {
    Write-Host "  OpenRGB.exe present." -ForegroundColor Green
}
if (-not (Test-Path -LiteralPath $LhmDll)) {
    Write-Host '  LibreHardwareMonitorLib.dll missing -> downloading from GitHub...' -ForegroundColor Yellow
    $lhmZip = Join-Path $env:TEMP 'LibreHardwareMonitor.zip'
    $lhmTmp = Join-Path $env:TEMP 'lhm_extract'
    $lhmUrls = @()
    try {
        $lhmRel = Invoke-RestMethod -Uri 'https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest' -Headers @{ 'User-Agent' = 'WebRGB-Installer' } -TimeoutSec 15
        $matchedAsset = $lhmRel.assets | Where-Object { $_.name -match '^LibreHardwareMonitor(-net4\d+)?\.zip$' } | Select-Object -First 1
        if (-not $matchedAsset) {
            $matchedAsset = $lhmRel.assets | Where-Object { $_.name -match '\.zip$' -and $_.name -notmatch 'NET\.\d+' } | Select-Object -First 1
        }
        if ($matchedAsset -and $matchedAsset.browser_download_url) {
            $lhmUrls += $matchedAsset.browser_download_url
        }
    } catch { }
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor.zip'
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor-net472.zip'
    $lhmUrls = @($lhmUrls | Select-Object -Unique)
    if (Download-WithFallback -Urls $lhmUrls -OutFile $lhmZip -Label 'LibreHardwareMonitor') {
        try {
            if (Test-Path -LiteralPath $lhmTmp) { Remove-Item -LiteralPath $lhmTmp -Recurse -Force }
            Expand-Archive -LiteralPath $lhmZip -DestinationPath $lhmTmp -Force
            New-Item -ItemType Directory -Path $LhmDir -Force | Out-Null
            $needed = @(
                'LibreHardwareMonitorLib.dll', 'RAMSPDToolkit-NDD.dll', 'BlackSharp.Core.dll',
                'System.Memory.dll', 'System.Runtime.CompilerServices.Unsafe.dll',
                'System.Numerics.Vectors.dll', 'HidSharp.dll', 'System.Buffers.dll'
            )
            foreach ($dll in $needed) {
                $src = Get-ChildItem -LiteralPath $lhmTmp -Filter $dll -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($src) { Copy-Item -LiteralPath $src.FullName -Destination (Join-Path $LhmDir $dll) -Force }
            }
            Write-Host "  Extracted LibreHardwareMonitor DLLs into $LhmDir" -ForegroundColor Green
        } catch {
            Write-Warning "  Failed to extract LibreHardwareMonitor: $($_.Exception.Message)"
        } finally {
            Remove-Item -LiteralPath $lhmZip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $lhmTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        Write-Warning '  Could not download LibreHardwareMonitor; CPU/GPU sensor monitoring will fall back to basic mode.'
    }
} else {
    Write-Host "  LibreHardwareMonitorLib.dll present." -ForegroundColor Green
}

# ---- 2) python dependencies (online pip) ----
Write-Host "`n[2/5] Python deps (online pip): $($pkgs -join ' ') ..." -ForegroundColor Cyan
if (Test-Imports $Py) {
    Write-Host '  Already installed, skip.' -ForegroundColor Green
} else {
    $null = Invoke-NativeCapture $Py -m pip --version
    if ($LASTEXITCODE -ne 0) {
        $null = Invoke-NativeCapture $Py -m ensurepip --upgrade
    }
    $indexUrls = if ($UseMirror) {
        @('https://pypi.tuna.tsinghua.edu.cn/simple', 'https://pypi.org/simple')
    } else {
        @('https://pypi.org/simple', 'https://pypi.tuna.tsinghua.edu.cn/simple')
    }

    $installed = $false
    foreach ($idx in $indexUrls) {
        Write-Host "  Installing via pip ($idx) ..." -ForegroundColor Gray
        $pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-i', $idx) + $pkgs
        $oldEap = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $pipOut = & $Py @pipArgs 2>&1
            $rc = $LASTEXITCODE
        } finally { $ErrorActionPreference = $oldEap }
        $pipOut | ForEach-Object { Write-Host "    $_" }
        if ($rc -eq 0 -and (Test-Imports $Py)) {
            $installed = $true
            break
        }
        Write-Warning "  pip install attempt failed (exit $rc), trying fallback if available..."
    }
    if (-not $installed) {
        Write-Host "`n  Online pip install failed. Check network/proxy and retry." -ForegroundColor Red
        Read-Host 'Press Enter to exit'
        exit 1
    }
    Write-Host '  Deps installed and verified.' -ForegroundColor Green
}

# ---- 3) PawnIO driver ----
Write-Host "`n[3/5] PawnIO driver (needed by OpenRGB for DRAM/SMBus)..." -ForegroundColor Cyan
if (Test-PawnIO) {
    Write-Host '  PawnIO already registered, skip.' -ForegroundColor Green
} else {
    $pawnExe = $Setup
    $isTempPawn = $false
    if (-not (Test-Path -LiteralPath $pawnExe)) {
        $pawnExe = Join-Path $env:TEMP 'PawnIO_setup.exe'
        if (Download-WithFallback -Urls @('https://github.com/namazso/PawnIO.Setup/releases/latest/download/PawnIO_setup.exe') -OutFile $pawnExe -Label 'PawnIO_setup.exe') {
            $isTempPawn = $true
        } else {
            $pawnExe = $null
        }
    }
    if ($pawnExe -and (Test-Path -LiteralPath $pawnExe)) {
        try {
            Write-Host "  Silent-installing $pawnExe (-install -silent) ..." -ForegroundColor Gray
            $p = Start-Process -FilePath $pawnExe -ArgumentList '-install', '-silent' -PassThru
            $exited = $p.WaitForExit(90000)
            if (-not $exited) {
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
                Write-Warning '  PawnIO setup timed out after 90s.'
            }
            Start-Sleep -Seconds 2
            if (Test-PawnIO) {
                Write-Host '  PawnIO installed successfully.' -ForegroundColor Green
            } else {
                Write-Warning '  PawnIO service not detected after setup.'
            }
        } finally {
            if ($isTempPawn) { Remove-Item -LiteralPath $pawnExe -Force -ErrorAction SilentlyContinue }
        }
    } else {
        Write-Warning '  PawnIO_setup.exe unavailable; DRAM/SMBus control may require manual PawnIO installation.'
    }
}

# ---- 4) firewall: inbound 8181 ----
Write-Host "`n[4/5] Windows Firewall (inbound TCP 8181 for LAN/phone)..." -ForegroundColor Cyan
$null = Invoke-Native -Quiet netsh advfirewall firewall add rule name="WebRGB_8181" dir=in action=allow protocol=TCP localport=8181
Write-Host '  Firewall rule checked.' -ForegroundColor Green

# ---- 5) first launch ----
Write-Host "`n[5/5] Done!" -ForegroundColor Green
if ($NoStart) {
    Write-Host '  -NoStart passed; skipping launch.' -ForegroundColor DarkGray
} elseif (Test-Path -LiteralPath $Starter) {
    & $Starter
} else {
    Write-Warning '  start_rgb.ps1 not found - start OpenRGB (--server) and server.py manually.'
}
