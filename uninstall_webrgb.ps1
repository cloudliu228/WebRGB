# uninstall_webrgb.ps1 - WebRGB uninstaller.
#
# Removes: bridge processes, scheduled task RGBBridgeAutoStart, HKCU Run value
#          WebRGB, config.ini autostart flag, startup .lnk shortcuts, firewall
#          rule WebRGB_8181, python_path.txt and install_state.json.
#
# Python + pip packages are removed ONLY when install_state.json says this
# installer put Python on the machine (PythonPreexisting = false).
# If Python already existed before installation, Python and ALL libs are left
# completely untouched. Missing/old state file also means "do not touch Python".
#
# Usage:
#   .\uninstall_webrgb.ps1 -DryRun    # show the plan, change nothing
#   .\uninstall_webrgb.ps1            # ask for YES, then uninstall
#   .\uninstall_webrgb.ps1 -Yes       # skip confirmation (automation)
#   .\uninstall_webrgb.ps1 -RemovePawnIO             # also uninstall shared PawnIO driver
#   .\uninstall_webrgb.ps1 -AssumePythonInstalledByUs # override a missing state file
#
# Self-elevates to Administrator (scheduled task / firewall / machine-wide Python).
# Files are moved to a timestamped backup folder instead of being hard-deleted.

[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$RemovePawnIO,
    [switch]$AssumePythonInstalledByUs
)

$ErrorActionPreference = 'Continue'

# ---- self-elevate to Administrator ----
$isAdmin = ([Security.Principal.WindowsPrincipal]::new(
    [Security.Principal.WindowsIdentity]::GetCurrent()
)).IsInRole([Security.Principal.WindowsBuiltinRole]::Administrator)
if (-not $isAdmin) {
    Write-Host 'Requesting Administrator privileges (scheduled task / firewall / Python)...' -ForegroundColor Yellow
    $sw = ''
    if ($DryRun) { $sw += ' -DryRun' }
    if ($Yes) { $sw += ' -Yes' }
    if ($RemovePawnIO) { $sw += ' -RemovePawnIO' }
    if ($AssumePythonInstalledByUs) { $sw += ' -AssumePythonInstalledByUs' }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`"$sw"
    $psi.Verb = 'runas'
    try {
        [System.Diagnostics.Process]::Start($psi) | Out-Null
    } catch {
        Write-Error 'Failed to elevate. Right-click PowerShell -> Run as Administrator, then re-run.'
    }
    exit 0
}

# ---- resolve paths ----
$Base       = Split-Path -Parent $MyInvocation.MyCommand.Path
$StatePath  = Join-Path $Base 'install_state.json'
$PinPath    = Join-Path $Base 'python_path.txt'
$ConfigPath = Join-Path $Base 'config.ini'
$Setup      = Join-Path $Base 'PawnIO_setup.exe'
$TaskName   = 'RGBBridgeAutoStart'
$RunKey     = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunValue   = 'WebRGB'
$RuleName   = 'WebRGB_8181'

# ---- read install state. SAFE DEFAULT: no state => Python was preexisting ----
Write-Host '=== WebRGB uninstall ===' -ForegroundColor Cyan
Write-Host "Dir   : $Base"
if ($DryRun) { Write-Host 'MODE  : DRY RUN - nothing will be changed' -ForegroundColor Magenta }
$state = $null
if (Test-Path -LiteralPath $StatePath) {
    try { $state = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { Write-Warning "install_state.json could not be parsed: $($_.Exception.Message)" }
}
$pythonOurs = $false
$pyPath     = $null
$method     = 'none'
$version    = '3.12.10'
if ($state) {
    $pythonOurs = (-not [bool]$state.PythonPreexisting)
    $pyPath     = [string]$state.PythonPath
    $method     = [string]$state.InstallMethod
    if ($state.PythonVersion) { $version = [string]$state.PythonVersion }
} else {
    Write-Warning 'install_state.json not found (older installer did not record state).'
    Write-Host  '  SAFE DEFAULT: Python treated as PREEXISTING -> Python and all libs stay untouched.'
    if (Test-Path -LiteralPath $PinPath) {
        $pyPath = ([string](Get-Content -LiteralPath $PinPath -TotalCount 1)).Trim()
    }
}
if ($AssumePythonInstalledByUs) {
    $pythonOurs = $true
    Write-Host '  -AssumePythonInstalledByUs: forcing "Python was installed by WebRGB".' -ForegroundColor Yellow
}
$packages = @('openrgb-python', 'pycaw', 'comtypes', 'soundcard', 'numpy', 'pillow', 'qrcode')
if ($state -and $state.Packages) { $packages = @($state.Packages) }

# ---- read-only inventory ----
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$runVal = $null
if (Test-Path -LiteralPath $RunKey) {
    $runVal = (Get-ItemProperty -LiteralPath $RunKey -Name $RunValue -ErrorAction SilentlyContinue).$RunValue
}
$lnks = @()
foreach ($d in @([Environment]::GetFolderPath('Startup'), [Environment]::GetFolderPath('CommonStartup'))) {
    if (Test-Path -LiteralPath $d) {
        $lnks += @(Get-ChildItem -LiteralPath $d -Filter '*.lnk' -ErrorAction SilentlyContinue |
                   Where-Object { $_.Name -match 'WebRGB|OpenRGB|RGBBridge' })
    }
}
$fwRule  = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
$cfgAuto = $false
if (Test-Path -LiteralPath $ConfigPath) {
    $cfgAuto = [bool](Select-String -LiteralPath $ConfigPath -Pattern '^\s*autostart\s*=\s*(yes|true|1|on)\s*$' -Quiet)
}

function Mark([bool]$cond) { if ($cond) { 'x' } else { '-' } }

# ---- plan ----
if ($pythonOurs) {
    Write-Host 'Python: INSTALLED BY WEBRGB -> will remove Python and its libs' -ForegroundColor Yellow
    Write-Host "        $pyPath  (method=$method, version=$version)"
} else {
    Write-Host 'Python: PREEXISTING -> Python and ALL pip libs will NOT be touched' -ForegroundColor Green
}
Write-Host 'Plan:'
Write-Host '  [x] Stop WebRGB bridge (python/pythonw running server.py) and OpenRGB'
Write-Host ("  [{0}] Remove scheduled task {1}" -f (Mark ([bool]$task)), $TaskName)
Write-Host ("  [{0}] Remove HKCU Run value {1}" -f (Mark ([bool]$runVal)), $RunValue)
Write-Host ("  [{0}] Set config.ini [app] autostart = no" -f (Mark $cfgAuto))
Write-Host ("  [{0}] Move startup shortcuts to backup ({1} found)" -f (Mark ([bool]$lnks.Count)), $lnks.Count)
Write-Host ("  [{0}] Remove firewall rule {1}" -f (Mark ([bool]$fwRule)), $RuleName)
Write-Host ("  [{0}] pip uninstall: {1}" -f (Mark $pythonOurs), ($packages -join ' '))
Write-Host ("  [{0}] Uninstall Python {1}" -f (Mark $pythonOurs), $version)
Write-Host ("  [{0}] Uninstall PawnIO driver (-RemovePawnIO)" -f (Mark $RemovePawnIO))
Write-Host '  [x] Move python_path.txt / install_state.json to backup (reversible)'
Write-Host '  [-] Keep the project folder (delete D:\WebRGB manually for a full cleanup)'
Write-Host ''
Write-Host '  NOTE: HKCU Run is read from the elevated account. If UAC used a different'
Write-Host '        admin account, check the normal user registry hive manually.'

# ---- confirmation ----
if (-not $DryRun -and -not $Yes) {
    Write-Host 'Type YES to proceed (anything else cancels):' -ForegroundColor Yellow
    if ((Read-Host) -ne 'YES') {
        Write-Host 'Cancelled, nothing changed.' -ForegroundColor Yellow
        exit 0
    }
}

# ---- helpers ----
$backup = Join-Path $Base ("_uninstall_backup_" + (Get-Date -Format 'yyyyMMdd_HHmmss'))
function Ensure-Backup {
    if (-not (Test-Path -LiteralPath $backup)) {
        New-Item -ItemType Directory -Path $backup -Force | Out-Null
    }
}
function Move-ToBackup([string]$path) {
    if (-not (Test-Path -LiteralPath $path)) { return }
    Ensure-Backup
    $dest = Join-Path $backup (Split-Path -Leaf $path)
    try { Move-Item -LiteralPath $path -Destination $dest -Force -ErrorAction Stop }
    catch { Write-Warning "  Could not move $path : $($_.Exception.Message)" }
}
function Get-PythonUninstallString([string]$ver) {
    $roots = @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'
    )
    $exact = "Python $ver (64-bit)"
    foreach ($r in $roots) {
        if (-not (Test-Path -LiteralPath $r)) { continue }
        foreach ($k in @(Get-ChildItem -LiteralPath $r -ErrorAction SilentlyContinue)) {
            $p = Get-ItemProperty -LiteralPath $k.PSPath -ErrorAction SilentlyContinue
            if ($p.DisplayName -eq $exact) {
                if ($p.QuietUninstallString) { return [string]$p.QuietUninstallString }
                if ($p.UninstallString)     { return [string]$p.UninstallString }
            }
        }
    }
    return $null
}

# ---- execute ----
$go = -not $DryRun
if (-not $go) {
    Write-Host 'DRY RUN: no changes made.' -ForegroundColor Magenta
} else {
    # 1) stop the bridge + OpenRGB (only python processes running WebRGB server.py)
    try {
        Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'server\.py' -and $_.CommandLine -match 'WebRGB' } |
            ForEach-Object {
                Write-Host "  Stopping bridge PID $($_.ProcessId)"
                Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            }
    } catch { Write-Warning "  Bridge process scan failed: $($_.Exception.Message)" }
    Get-Process -Name 'OpenRGB' -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    Write-Host '  [ok] processes' -ForegroundColor Green

    # 2) scheduled task (install_autostart.ps1)
    if ($task) {
        try {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
            Write-Host '  [ok] scheduled task' -ForegroundColor Green
        } catch { Write-Warning "  Scheduled task removal failed: $($_.Exception.Message)" }
    }

    # 3) registry autostart (server.py WebRGB value)
    if ($runVal) {
        try {
            Remove-ItemProperty -LiteralPath $RunKey -Name $RunValue -ErrorAction Stop
            Write-Host '  [ok] HKCU Run' -ForegroundColor Green
        } catch { Write-Warning "  Run value removal failed: $($_.Exception.Message)" }
    }

    # 4) config.ini [app] autostart = no (UTF-8 without BOM, other keys preserved)
    if ($cfgAuto) {
        try {
            Ensure-Backup
            Copy-Item -LiteralPath $ConfigPath -Destination (Join-Path $backup 'config.ini') -Force
            $enc   = New-Object System.Text.UTF8Encoding($false)
            $text  = [IO.File]::ReadAllText($ConfigPath, $enc)
            $lines = @($text -split "`r?`n" | ForEach-Object {
                if ($_ -match '^\s*autostart\s*=') { 'autostart = no' } else { $_ }
            })
            [IO.File]::WriteAllText($ConfigPath, ($lines -join "`r`n"), $enc)
            Write-Host '  [ok] config.ini autostart = no' -ForegroundColor Green
        } catch { Write-Warning "  config.ini edit failed: $($_.Exception.Message)" }
    }

    # 5) startup shortcuts
    foreach ($l in $lnks) {
        Write-Host "  Moving startup shortcut: $($l.FullName)"
        Move-ToBackup $l.FullName
    }

    # 6) firewall rule
    if ($fwRule) {
        & netsh advfirewall firewall delete rule name=$RuleName 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Host '  [ok] firewall rule' -ForegroundColor Green }
        else { Write-Warning "  Firewall rule removal failed (exit $LASTEXITCODE)" }
    }

    # 7) Python + libs - ONLY when this installer put Python here
    if ($pythonOurs) {
        if ($pyPath -and (Test-Path -LiteralPath $pyPath)) {
            Write-Host "  pip uninstall: $($packages -join ' ')"
            & $pyPath -m pip uninstall -y --disable-pip-version-check @packages 2>&1 |
                ForEach-Object { Write-Host "    $_" }
            if ($LASTEXITCODE -ne 0) { Write-Warning "  pip uninstall exit $LASTEXITCODE (continuing)" }
        } else {
            Write-Warning "  Recorded Python not found ($pyPath); skipping pip uninstall."
        }

        $removed = $false
        if ($method -eq 'winget' -and (Get-Command winget -ErrorAction SilentlyContinue)) {
            & winget uninstall -e --id Python.Python.3.12 --silent --accept-source-agreements 2>&1 |
                ForEach-Object { Write-Host "    $_" }
            $removed = ($LASTEXITCODE -eq 0)
        }
        if (-not $removed) {
            $us = Get-PythonUninstallString $version
            if ($us) {
                if ($us -match '^\s*"?([^"]+\.exe)"?\s*(.*)$') {
                    $exe        = $Matches[1]
                    $uninstArgs = @('/quiet', '/norestart')
                    if ($Matches[2] -match '/uninstall') { $uninstArgs = @('/uninstall') + $uninstArgs }
                    Write-Host "  Uninstalling Python via: $exe $($uninstArgs -join ' ')"
                    try {
                        $p = Start-Process -FilePath $exe -ArgumentList $uninstArgs -Wait -PassThru -ErrorAction Stop
                        $removed = ($p.ExitCode -eq 0)
                    } catch { Write-Warning "  Uninstaller launch failed: $($_.Exception.Message)" }
                } elseif ($us -match 'MsiExec\.exe\s+/[Ii](\{[^\}]+\})') {
                    $guid = $Matches[1]
                    $p = Start-Process -FilePath 'msiexec.exe' -ArgumentList @('/x', $guid, '/quiet', '/norestart') -Wait -PassThru
                    $removed = ($p.ExitCode -eq 0)
                }
            } else {
                Write-Warning "  No uninstall entry for Python $version; leaving the interpreter alone (never delete Python folders by hand)."
            }
        }
        if ($pyPath -and (Test-Path -LiteralPath $pyPath)) {
            Write-Warning "  Python still present at $pyPath - check Apps & Features manually."
        } else {
            Write-Host '  [ok] Python removed' -ForegroundColor Green
        }
    } else {
        Write-Host '  [skip] preexisting Python and all libs left untouched' -ForegroundColor Green
    }

    # 8) PawnIO is a shared kernel driver - opt-in only
    if ($RemovePawnIO) {
        if (Test-Path -LiteralPath $Setup) {
            $p = Start-Process -FilePath $Setup -ArgumentList '-uninstall', '-silent' -PassThru
            $exited = $p.WaitForExit(90000)
            if (-not $exited) {
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
                Write-Warning '  PawnIO uninstall timed out; terminated.'
            } else {
                Write-Host '  [ok] PawnIO uninstall requested' -ForegroundColor Green
            }
        } else {
            Write-Warning '  PawnIO_setup.exe not found; skipped.'
        }
    }

    # 9) generated files -> backup (reversible, not hard delete)
    foreach ($f in @($PinPath, $StatePath)) {
        if (Test-Path -LiteralPath $f) {
            Write-Host "  Moving $(Split-Path -Leaf $f) -> backup"
            Move-ToBackup $f
        }
    }
}

Write-Host "`n=== Uninstall finished ===" -ForegroundColor Cyan
if (Test-Path -LiteralPath $backup) { Write-Host "Backup folder: $backup" -ForegroundColor Gray }
Write-Host 'Project files (index.html / server.py / OpenRGB / config.ini) were kept.'
Write-Host 'Delete the whole D:\WebRGB folder manually if you want a complete cleanup.'
if (-not $DryRun) { Read-Host 'Press Enter to close this window' }
