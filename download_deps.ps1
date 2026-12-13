# download_deps.ps1 - Download & update latest OpenRGB Windows 64-bit and LibreHardwareMonitor
# Based on WebRGB install_webrgb_online.ps1; no Administrator privileges required.

[CmdletBinding()]
param(
    [switch]$OnlyOpenRGB,
    [switch]$OnlyLHM,
    [switch]$Full
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11 -bor [Net.SecurityProtocolType]::Tls

$Base      = Split-Path -Parent $MyInvocation.MyCommand.Path
$OrgbDir   = Join-Path $Base 'OpenRGB Windows 64-bit'
$LhmDir    = Join-Path $Base 'LibreHardwareMonitor'

Write-Host '=== WebRGB Dependency Downloader ===' -ForegroundColor Cyan
Write-Host "Target Dir: $Base"

function Download-WithFallback {
    param([string[]]$Urls, [string]$OutFile, [string]$Label)
    foreach ($u in $Urls) {
        try {
            Write-Host "  Downloading $Label from $u ..." -ForegroundColor Gray
            Invoke-WebRequest -Uri $u -OutFile $OutFile -UseBasicParsing -TimeoutSec 90
            if ((Test-Path -LiteralPath $OutFile) -and (Get-Item -LiteralPath $OutFile).Length -gt 10240) {
                return $true
            }
        } catch {
            Write-Warning "  Download failed ($u): $($_.Exception.Message)"
        }
    }
    return $false
}

# ---- 1) OpenRGB Windows 64-bit ----
if (-not $OnlyLHM) {
    Write-Host "`n[1/2] Updating OpenRGB Windows 64-bit..." -ForegroundColor Cyan
    $runningOrgb = Get-Process -Name 'OpenRGB' -ErrorAction SilentlyContinue
    if ($runningOrgb) {
        Write-Host '  Stopping running OpenRGB.exe before updating...' -ForegroundColor Yellow
        $runningOrgb | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }

    $orgbUrls = @()
    $orgbTag = 'latest'
    try {
        $rel = Invoke-RestMethod -Uri 'https://codeberg.org/api/v1/repos/OpenRGB/OpenRGB/releases/latest' -TimeoutSec 15
        if ($rel.tag_name) { $orgbTag = $rel.tag_name }
        foreach ($a in $rel.assets) {
            if ($a.name -match 'Windows_64.*\.zip$') {
                $orgbUrls += $a.browser_download_url
                break
            }
        }
    } catch {
        Write-Warning "  Could not query Codeberg latest release API: $($_.Exception.Message)"
    }
    $orgbUrls += 'https://codeberg.org/OpenRGB/OpenRGB/releases/download/release_1.1/OpenRGB_1.1_Windows_64_8e16de2.zip'

    $orgbZip = Join-Path $env:TEMP 'OpenRGB_Windows_64_latest.zip'
    $orgbTmp = Join-Path $env:TEMP 'openrgb_extract_latest'

    if (Download-WithFallback -Urls $orgbUrls -OutFile $orgbZip -Label "OpenRGB ($orgbTag)") {
        try {
            if (Test-Path -LiteralPath $orgbTmp) { Remove-Item -LiteralPath $orgbTmp -Recurse -Force }
            Expand-Archive -LiteralPath $orgbZip -DestinationPath $orgbTmp -Force
            $exeItem = Get-ChildItem -LiteralPath $orgbTmp -Filter 'OpenRGB.exe' -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($exeItem) {
                $srcDir = $exeItem.DirectoryName
                if (Test-Path -LiteralPath $OrgbDir) {
                    Remove-Item -LiteralPath $OrgbDir -Recurse -Force
                }
                New-Item -ItemType Directory -Path $OrgbDir -Force | Out-Null
                Copy-Item -Path (Join-Path $srcDir '*') -Destination $OrgbDir -Recurse -Force

                if (-not $Full) {
                    foreach ($trimName in @('dxcompiler.dll', 'dxil.dll', 'imageformats', 'styles')) {
                        $trimPath = Join-Path $OrgbDir $trimName
                        if (Test-Path -LiteralPath $trimPath) {
                            Remove-Item -LiteralPath $trimPath -Recurse -Force -ErrorAction SilentlyContinue
                        }
                    }
                }
                Write-Host "  Updated OpenRGB ($orgbTag) in $OrgbDir" -ForegroundColor Green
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
        Write-Warning "  Failed to download OpenRGB Windows 64-bit."
    }
}

# ---- 2) LibreHardwareMonitor ----
if (-not $OnlyOpenRGB) {
    Write-Host "`n[2/2] Updating LibreHardwareMonitor..." -ForegroundColor Cyan
    $runningLhm = Get-Process -Name 'lhm_helper' -ErrorAction SilentlyContinue
    if ($runningLhm) {
        Write-Host '  Stopping running lhm_helper.exe before updating...' -ForegroundColor Yellow
        $runningLhm | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 500
    }

    $lhmUrls = @()
    $lhmTag = 'latest'
    try {
        $ghRel = Invoke-RestMethod -Uri 'https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest' -TimeoutSec 15
        if ($ghRel.tag_name) { $lhmTag = $ghRel.tag_name }
        foreach ($a in $ghRel.assets) {
            if ($a.name -match 'LibreHardwareMonitor-net472.*\.zip$' -or $a.name -eq 'LibreHardwareMonitor.zip') {
                $lhmUrls += $a.browser_download_url
            }
        }
    } catch {
        Write-Warning "  Could not query GitHub latest release API: $($_.Exception.Message)"
    }
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor.zip'
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor-net472.zip'

    $lhmZip = Join-Path $env:TEMP 'LibreHardwareMonitor-net472_latest.zip'
    $lhmTmp = Join-Path $env:TEMP 'lhm_extract_latest'

    if (Download-WithFallback -Urls $lhmUrls -OutFile $lhmZip -Label "LibreHardwareMonitor ($lhmTag)") {
        try {
            if (Test-Path -LiteralPath $lhmTmp) { Remove-Item -LiteralPath $lhmTmp -Recurse -Force }
            Expand-Archive -LiteralPath $lhmZip -DestinationPath $lhmTmp -Force

            if (Test-Path -LiteralPath $LhmDir) {
                Remove-Item -LiteralPath $LhmDir -Recurse -Force
            }
            New-Item -ItemType Directory -Path $LhmDir -Force | Out-Null

            if ($Full) {
                Copy-Item -Path (Join-Path $lhmTmp '*') -Destination $LhmDir -Recurse -Force
            } else {
                # Copy only runtime DLLs needed by lhm_helper.exe (exclude GUI/plotting/PDB/locale bloat)
                $skipPatterns = @('^OxyPlot', '^ScottPlot', '^Microsoft\.Win32\.TaskScheduler')
                $dlls = Get-ChildItem -LiteralPath $lhmTmp -Filter '*.dll' -File -ErrorAction SilentlyContinue
                foreach ($d in $dlls) {
                    $skip = $false
                    foreach ($pat in $skipPatterns) {
                        if ($d.Name -match $pat) { $skip = $true; break }
                    }
                    if (-not $skip) {
                        Copy-Item -LiteralPath $d.FullName -Destination (Join-Path $LhmDir $d.Name) -Force
                    }
                }
            }
            Write-Host "  Updated LibreHardwareMonitor ($lhmTag) in $LhmDir" -ForegroundColor Green
        } catch {
            Write-Warning "  Failed to extract LibreHardwareMonitor: $($_.Exception.Message)"
        } finally {
            Remove-Item -LiteralPath $lhmZip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $lhmTmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        Write-Warning '  Failed to download LibreHardwareMonitor.'
    }
}

Write-Host "`nDone!" -ForegroundColor Green
