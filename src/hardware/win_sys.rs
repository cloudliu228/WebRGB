use serde::Serialize;
use std::path::Path;
use std::process::Command;
use std::sync::OnceLock;
use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::Console::{AllocConsole, GetConsoleWindow};
use windows::Win32::System::SystemInformation::{GetSystemFirmwareTable, FIRMWARE_TABLE_PROVIDER};
use windows::Win32::System::Threading::{
    OpenProcess, WaitForSingleObject, CREATE_NO_WINDOW, PROCESS_SYNCHRONIZE,
};
use windows::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_HIDE, SW_SHOW};
use winreg::enums::HKEY_CURRENT_USER;
use winreg::RegKey;

const RUN_KEY_PATH: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const RUN_VALUE_NAME: &str = "WebRGB";

#[derive(Debug, Clone, Default, Serialize)]
pub struct SmbiosDimm {
    pub slot: String,
    pub brand: String,
    pub model: String,
    pub capacity_gb: Option<f64>,
    pub speed_mhz: Option<u32>,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct SmbiosInfo {
    pub mb_model: Option<String>,
    pub bios_ver: Option<String>,
    pub dimms: Vec<SmbiosDimm>,
}

static SMBIOS_CACHE: OnceLock<SmbiosInfo> = OnceLock::new();

pub fn get_smbios_info() -> &'static SmbiosInfo {
    SMBIOS_CACHE.get_or_init(read_smbios_info)
}

fn read_smbios_info() -> SmbiosInfo {
    let mut info = SmbiosInfo::default();
    let provider = FIRMWARE_TABLE_PROVIDER(u32::from_be_bytes(*b"RSMB"));
    let buf: Vec<u8> = unsafe {
        let size = GetSystemFirmwareTable(provider, 0, None);
        if size <= 8 {
            return info;
        }
        let mut raw = vec![0u8; size as usize];
        let got = GetSystemFirmwareTable(provider, 0, Some(&mut raw));
        if got <= 8 {
            return info;
        }
        raw
    };

    // RawSMBIOSData header is 8 bytes: Used20CallingMethod(1), Major(1), Minor(1), DmiRev(1), Length(4)
    let data = &buf[8..];
    let mut pos = 0usize;
    while pos + 4 <= data.len() {
        let rec_type = data[pos];
        let rec_len = data[pos + 1] as usize;
        if rec_len < 4 || pos + rec_len > data.len() {
            break;
        }
        let formatted = &data[pos..pos + rec_len];
        let mut str_pos = pos + rec_len;
        let mut strings: Vec<String> = Vec::new();
        while str_pos < data.len() {
            if data[str_pos] == 0 {
                if str_pos + 1 < data.len() && data[str_pos + 1] == 0 {
                    str_pos += 2;
                    break;
                }
                str_pos += 1;
                continue;
            }
            let start = str_pos;
            while str_pos < data.len() && data[str_pos] != 0 {
                str_pos += 1;
            }
            let s = String::from_utf8_lossy(&data[start..str_pos]).trim().to_string();
            strings.push(s);
            if str_pos < data.len() {
                str_pos += 1;
            }
            if str_pos < data.len() && data[str_pos] == 0 {
                str_pos += 1;
                break;
            }
        }

        let get_str = |idx_byte: u8| -> String {
            if idx_byte == 0 {
                return String::new();
            }
            strings
                .get((idx_byte - 1) as usize)
                .cloned()
                .unwrap_or_default()
        };

        match rec_type {
            0 => {
                // BIOS Information: offset 0x05 is BIOS Version string index
                if formatted.len() > 5 {
                    let ver = get_str(formatted[5]);
                    if !ver.is_empty() {
                        info.bios_ver = Some(ver);
                    }
                }
            }
            2 => {
                // Baseboard Information: offset 0x04 Manufacturer, 0x05 Product
                if formatted.len() > 5 {
                    let mfr = get_str(formatted[4]);
                    let prod = get_str(formatted[5]);
                    let combined = match (mfr.is_empty(), prod.is_empty()) {
                        (false, false) if !prod.to_ascii_lowercase().contains(&mfr.to_ascii_lowercase()) => {
                            format!("{mfr} {prod}")
                        }
                        (_, false) => prod,
                        (false, true) => mfr,
                        (true, true) => String::new(),
                    };
                    if !combined.is_empty() {
                        info.mb_model = Some(combined);
                    }
                }
            }
            17 => {
                // Memory Device: offset 0x0C Size (u16), 0x10 Device Locator, 0x17 Manufacturer, 0x1A Part Number, 0x15 Speed
                if formatted.len() >= 0x1B {
                    let size_raw = u16::from_le_bytes([formatted[0x0C], formatted[0x0D]]);
                    if size_raw > 0 && size_raw != 0xFFFF {
                        let mb = if size_raw == 0x7FFF && formatted.len() >= 0x20 {
                            u32::from_le_bytes([
                                formatted[0x1C],
                                formatted[0x1D],
                                formatted[0x1E],
                                formatted[0x1F],
                            ]) & 0x7FFF_FFFF
                        } else if (size_raw & 0x8000) != 0 {
                            ((size_raw & 0x7FFF) as u32) / 1024
                        } else {
                            size_raw as u32
                        };
                        if mb > 0 {
                            let slot = get_str(formatted[0x10]);
                            let speed = u16::from_le_bytes([formatted[0x15], formatted[0x16]]);
                            let brand = get_str(formatted[0x17]);
                            let model = get_str(formatted[0x1A]);
                            info.dimms.push(SmbiosDimm {
                                slot,
                                brand,
                                model,
                                capacity_gb: Some((mb as f64 / 1024.0 * 10.0).round() / 10.0),
                                speed_mhz: if speed > 0 { Some(speed as u32) } else { None },
                            });
                        }
                    }
                }
            }
            127 => break, // End-of-table
            _ => {}
        }

        pos = str_pos;
    }
    info
}

pub fn is_registry_autostart_for(exe_path: &Path) -> bool {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    let expected = format!("\"{}\"", exe_path.display());
    match hkcu.open_subkey(RUN_KEY_PATH) {
        Ok(key) => match key.get_value::<String, _>(RUN_VALUE_NAME) {
            Ok(val) => val.trim().eq_ignore_ascii_case(&expected),
            Err(_) => false,
        },
        Err(_) => false,
    }
}

pub fn is_registry_autostart() -> bool {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    match hkcu.open_subkey(RUN_KEY_PATH) {
        Ok(key) => key.get_value::<String, _>(RUN_VALUE_NAME).is_ok(),
        Err(_) => false,
    }
}

pub fn set_registry_autostart(enabled: bool, exe_path: &Path) -> Result<(), String> {
    let hkcu = RegKey::predef(HKEY_CURRENT_USER);
    if enabled {
        let (key, _) = hkcu
            .create_subkey(RUN_KEY_PATH)
            .map_err(|e| format!("open Run key failed: {e}"))?;
        let val = format!("\"{}\"", exe_path.display());
        key.set_value(RUN_VALUE_NAME, &val)
            .map_err(|e| format!("set Run value failed: {e}"))?;
    } else if let Ok(key) = hkcu.open_subkey_with_flags(RUN_KEY_PATH, winreg::enums::KEY_WRITE) {
        let _ = key.delete_value(RUN_VALUE_NAME);
    }
    Ok(())
}

pub fn set_console_visible(visible: bool) {
    unsafe {
        let mut hwnd = GetConsoleWindow();
        if hwnd.0.is_null() && visible {
            let _ = AllocConsole();
            hwnd = GetConsoleWindow();
        }
        if !hwnd.0.is_null() {
            let _ = ShowWindow(hwnd, if visible { SW_SHOW } else { SW_HIDE });
        }
    }
}

pub fn wait_for_old_pid(pid: u32, timeout_ms: u32) {
    if pid == 0 {
        return;
    }
    unsafe {
        if let Ok(handle) = OpenProcess(PROCESS_SYNCHRONIZE, false, pid) {
            if !handle.is_invalid() && handle != HANDLE::default() {
                let _ = WaitForSingleObject(handle, timeout_ms);
                let _ = CloseHandle(handle);
            }
        }
    }
}

pub fn spawn_self_restart(exe_path: &Path) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    let pid = std::process::id();
    Command::new(exe_path)
        .arg("--wait-old")
        .arg(pid.to_string())
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
        .map_err(|e| format!("spawn restart failed: {e}"))?;
    Ok(())
}

pub fn is_port_open(port: u16) -> bool {
    use std::net::{SocketAddr, TcpStream};
    use std::time::Duration;
    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    TcpStream::connect_timeout(&addr, Duration::from_millis(250)).is_ok()
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct DepsStatus {
    pub missing_openrgb: bool,
    pub missing_lhm: bool,
    pub downloading: bool,
    pub done: bool,
    pub error: Option<String>,
    pub stage: String,
    pub percent: f64,
    pub downloaded_mb: f64,
    pub total_mb: f64,
    pub speed: String,
}

pub fn kill_openrgb() {
    use std::os::windows::process::CommandExt;
    for img in ["OpenRGB.exe", "lhm_helper.exe"] {
        let _ = Command::new("taskkill")
            .args(["/F", "/T", "/IM", img])
            .creation_flags(CREATE_NO_WINDOW.0)
            .output();
    }
}

pub fn kill_other_self_instances() {
    use std::os::windows::process::CommandExt;
    let my_pid = std::process::id();
    let pid_filter = format!("PID ne {my_pid}");
    let mut killed = false;
    for img in ["WebRGB.exe", "webrgb.exe"] {
        if let Ok(out) = Command::new("taskkill")
            .args(["/F", "/T", "/FI", &pid_filter, "/IM", img])
            .creation_flags(CREATE_NO_WINDOW.0)
            .output()
        {
            let stdout = String::from_utf8_lossy(&out.stdout);
            if out.status.success() && !stdout.trim().is_empty() {
                killed = true;
            }
        }
    }
    if killed {
        std::thread::sleep(std::time::Duration::from_millis(250));
    }
}

pub fn check_missing_deps(base_dir: &Path) -> (bool, bool) {
    let need_orgb = !base_dir
        .join("OpenRGB Windows 64-bit")
        .join("OpenRGB.exe")
        .exists();
    let need_lhm = !base_dir
        .join("LibreHardwareMonitor")
        .join("LibreHardwareMonitorLib.dll")
        .exists();
    (need_orgb, need_lhm)
}

pub fn run_deps_download(base_dir: &Path, status: &std::sync::Arc<std::sync::RwLock<DepsStatus>>) -> bool {
    use std::io::{BufRead, BufReader};
    use std::os::windows::process::CommandExt;
    use std::process::Stdio;

    let (need_orgb, need_lhm) = check_missing_deps(base_dir);
    if !need_orgb && !need_lhm {
        if let Ok(mut g) = status.write() {
            g.missing_openrgb = false;
            g.missing_lhm = false;
            g.downloading = false;
            g.done = true;
            g.percent = 100.0;
            g.speed = String::new();
            g.stage = "依赖已就绪".into();
        }
        return true;
    }

    if let Ok(mut g) = status.write() {
        g.missing_openrgb = need_orgb;
        g.missing_lhm = need_lhm;
        g.downloading = true;
        g.done = false;
        g.error = None;
        g.percent = 0.0;
        g.downloaded_mb = 0.0;
        g.total_mb = 0.0;
        g.speed = String::new();
        g.stage = "正在准备下载最新运行依赖...".into();
    }

    let ps_script = r#"param(
    [string]$BaseDir,
    [int]$NeedOrgb = 0,
    [int]$NeedLhm = 0
)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11 -bor [Net.SecurityProtocolType]::Tls

function Emit-Stage([string]$stage, [double]$pct, [double]$dlMb, [double]$totMb, [string]$spd) {
    [Console]::WriteLine(("STAGE|{0}|{1:N1}|{2:N2}|{3:N2}|{4}" -f $stage, $pct, $dlMb, $totMb, $spd))
    [Console]::Out.Flush()
}

function Format-Speed([double]$bps) {
    if ($bps -ge 1048576) { return ("{0:N2} MB/s" -f ($bps / 1048576.0)) }
    elseif ($bps -ge 1024) { return ("{0:N0} KB/s" -f ($bps / 1024.0)) }
    elseif ($bps -gt 0) { return ("{0:N0} B/s" -f $bps) }
    return ""
}

function Download-WithProgress {
    param([string[]]$Urls, [string]$OutFile, [string]$Label)
    foreach ($u in $Urls) {
        try {
            Emit-Stage "正在连接 $Label 下载源..." 0 0 0 ""
            $req = [System.Net.HttpWebRequest]::Create($u)
            $req.UserAgent = 'WebRGB-Updater/2.0'
            $req.AllowAutoRedirect = $true
            $req.Timeout = 30000
            $req.ReadWriteTimeout = 30000
            $resp = $req.GetResponse()
            $total = $resp.ContentLength
            $stream = $resp.GetResponseStream()
            $fs = [System.IO.File]::Create($OutFile)
            $buf = New-Object byte[] 32768
            $downloaded = 0L
            $winBytes = 0L
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $lastMs = 0L
            $emaBps = 0.0
            try {
                while ($true) {
                    $read = $stream.Read($buf, 0, $buf.Length)
                    if ($read -le 0) { break }
                    $fs.Write($buf, 0, $read)
                    $downloaded += $read
                    $winBytes += $read
                    $nowMs = $sw.ElapsedMilliseconds
                    $dtMs = $nowMs - $lastMs
                    if ($dtMs -ge 120 -or ($total -gt 0 -and $downloaded -ge $total)) {
                        if ($dtMs -gt 0) {
                            $instBps = ($winBytes * 1000.0) / $dtMs
                            $emaBps = if ($emaBps -le 0) { $instBps } else { $emaBps * 0.65 + $instBps * 0.35 }
                        }
                        $lastMs = $nowMs
                        $winBytes = 0L
                        $mb = [Math]::Round($downloaded / 1MB, 2)
                        $spdStr = Format-Speed $emaBps
                        if ($total -gt 0) {
                            $pct = [Math]::Min(100.0, [Math]::Round(($downloaded * 100.0) / $total, 1))
                            $totMb = [Math]::Round($total / 1MB, 2)
                            Emit-Stage "正在下载 $Label..." $pct $mb $totMb $spdStr
                        } else {
                            Emit-Stage "正在下载 $Label..." 50.0 $mb 0 $spdStr
                        }
                    }
                }
            } finally {
                $fs.Dispose()
                $stream.Dispose()
                $resp.Dispose()
            }
            if ((Test-Path -LiteralPath $OutFile) -and (Get-Item -LiteralPath $OutFile).Length -gt 10240) {
                return $true
            }
        } catch { }
    }
    return $false
}

$allOk = $true

if ($NeedOrgb -eq 1) {
    Emit-Stage '正在查询 OpenRGB Windows 64-bit 最新版本...' 0 0 0 ""
    $orgbDir = Join-Path $BaseDir 'OpenRGB Windows 64-bit'
    $orgbUrls = @()
    $orgbVer = 'latest'
    try {
        $rel = Invoke-RestMethod -Uri 'https://codeberg.org/api/v1/repos/OpenRGB/OpenRGB/releases/latest' -UseBasicParsing -TimeoutSec 10
        if ($rel.tag_name) { $orgbVer = $rel.tag_name }
        foreach ($a in $rel.assets) {
            if ($a.name -match 'Windows_64.*\.zip$') {
                $orgbUrls += $a.browser_download_url
                break
            }
        }
    } catch { }
    $orgbUrls += 'https://codeberg.org/OpenRGB/OpenRGB/releases/download/release_1.1/OpenRGB_1.1_Windows_64_8e16de2.zip'
    $zip = Join-Path $env:TEMP 'webrgb_orgb_auto.zip'
    $tmp = Join-Path $env:TEMP 'webrgb_orgb_extract'
    if (Download-WithProgress -Urls $orgbUrls -OutFile $zip -Label "OpenRGB ($orgbVer)") {
        Emit-Stage "正在解压并精简 OpenRGB ($orgbVer)..." 100 0 0 ""
        try {
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
            Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
            $exeItem = Get-ChildItem -LiteralPath $tmp -Filter 'OpenRGB.exe' -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($exeItem) {
                if (Test-Path -LiteralPath $orgbDir) { Remove-Item -LiteralPath $orgbDir -Recurse -Force }
                New-Item -ItemType Directory -Path $orgbDir -Force | Out-Null
                Copy-Item -Path (Join-Path $exeItem.DirectoryName '*') -Destination $orgbDir -Recurse -Force
                foreach ($trimName in @('dxcompiler.dll', 'dxil.dll', 'imageformats', 'styles')) {
                    $tp = Join-Path $orgbDir $trimName
                    if (Test-Path -LiteralPath $tp) { Remove-Item -LiteralPath $tp -Recurse -Force -ErrorAction SilentlyContinue }
                }
            } else { $allOk = $false }
        } catch { $allOk = $false } finally {
            Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        $allOk = $false
    }
}

if ($NeedLhm -eq 1) {
    Emit-Stage '正在查询 LibreHardwareMonitor 最新版本...' 0 0 0 ""
    $lhmDir = Join-Path $BaseDir 'LibreHardwareMonitor'
    $lhmUrls = @()
    $lhmVer = 'latest'
    try {
        $ghRel = Invoke-RestMethod -Uri 'https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest' -UseBasicParsing -TimeoutSec 10
        if ($ghRel.tag_name) { $lhmVer = $ghRel.tag_name }
        foreach ($a in $ghRel.assets) {
            if ($a.name -match 'LibreHardwareMonitor-net472.*\.zip$' -or $a.name -eq 'LibreHardwareMonitor.zip') {
                $lhmUrls += $a.browser_download_url
            }
        }
    } catch { }
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor.zip'
    $lhmUrls += 'https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor-net472.zip'
    $zip = Join-Path $env:TEMP 'webrgb_lhm_auto.zip'
    $tmp = Join-Path $env:TEMP 'webrgb_lhm_extract'
    if (Download-WithProgress -Urls $lhmUrls -OutFile $zip -Label "LibreHardwareMonitor ($lhmVer)") {
        Emit-Stage "正在解压并提取 LibreHardwareMonitor ($lhmVer)..." 100 0 0 ""
        try {
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
            Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force
            if (Test-Path -LiteralPath $lhmDir) { Remove-Item -LiteralPath $lhmDir -Recurse -Force }
            New-Item -ItemType Directory -Path $lhmDir -Force | Out-Null
            $skipPatterns = @('^OxyPlot', '^ScottPlot', '^Microsoft\.Win32\.TaskScheduler')
            Get-ChildItem -LiteralPath $tmp -Filter '*.dll' -File -ErrorAction SilentlyContinue | ForEach-Object {
                $skip = $false
                foreach ($pat in $skipPatterns) {
                    if ($_.Name -match $pat) { $skip = $true; break }
                }
                if (-not $skip) {
                    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $lhmDir $_.Name) -Force
                }
            }
        } catch { $allOk = $false } finally {
            Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    } else {
        $allOk = $false
    }
}

if ($allOk) { exit 0 } else { exit 2 }
"#;

    let tmp_ps1 = std::env::temp_dir().join(format!("webrgb_deps_{}.ps1", std::process::id()));
    // Prepend UTF-8 BOM so Windows PowerShell 5.1 parses Chinese literals as UTF-8 instead of GBK
    let ps_with_bom = format!("\u{FEFF}{ps_script}");
    if std::fs::write(&tmp_ps1, ps_with_bom.as_bytes()).is_err() {
        if let Ok(mut g) = status.write() {
            g.downloading = false;
            g.error = Some("无法创建临时下载脚本".into());
        }
        return false;
    }

    let base_str = base_dir.to_string_lossy().to_string();
    let mut child = match Command::new("powershell.exe")
        .args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            &tmp_ps1.to_string_lossy(),
            "-BaseDir",
            &base_str,
            "-NeedOrgb",
            if need_orgb { "1" } else { "0" },
            "-NeedLhm",
            if need_lhm { "1" } else { "0" },
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
    {
        Ok(c) => c,
        Err(e) => {
            let _ = std::fs::remove_file(&tmp_ps1);
            if let Ok(mut g) = status.write() {
                g.downloading = false;
                g.error = Some(format!("启动下载进程失败: {e}"));
            }
            return false;
        }
    };

    if let Some(out) = child.stdout.take() {
        let reader = BufReader::new(out);
        for line_res in reader.lines() {
            let Ok(line) = line_res else { break };
            if let Some(rest) = line.strip_prefix("STAGE|") {
                let parts: Vec<&str> = rest.split('|').collect();
                if parts.len() >= 4 {
                    if let Ok(mut g) = status.write() {
                        g.stage = parts[0].to_string();
                        g.percent = parts[1].parse::<f64>().unwrap_or(0.0).clamp(0.0, 100.0);
                        g.downloaded_mb = parts[2].parse::<f64>().unwrap_or(0.0);
                        g.total_mb = parts[3].parse::<f64>().unwrap_or(0.0);
                        g.speed = parts.get(4).map(|s| s.trim().to_string()).unwrap_or_default();
                    }
                }
            }
        }
    }

    let exit_ok = child.wait().map(|s| s.success()).unwrap_or(false);
    let _ = std::fs::remove_file(&tmp_ps1);

    let (still_orgb, still_lhm) = check_missing_deps(base_dir);
    let ok = exit_ok && !still_orgb && !still_lhm;
    if let Ok(mut g) = status.write() {
        g.missing_openrgb = still_orgb;
        g.missing_lhm = still_lhm;
        if !ok {
            g.downloading = false;
            g.error = Some("部分依赖下载失败，请检查网络连接后重试。".into());
        }
    }
    ok
}

pub fn ensure_openrgb_running(base_dir: &Path) {
    use std::os::windows::process::CommandExt;
    if is_port_open(6742) {
        return;
    }
    let orgb = base_dir.join("OpenRGB Windows 64-bit").join("OpenRGB.exe");
    if !orgb.exists() {
        tracing::warn!("OpenRGB.exe not found at {:?}", orgb);
        return;
    }
    tracing::info!("Starting OpenRGB.exe --server ...");
    match Command::new(&orgb)
        .arg("--server")
        .current_dir(orgb.parent().unwrap_or(base_dir))
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
    {
        Ok(_) => tracing::info!("OpenRGB.exe --server launched"),
        Err(e) => tracing::warn!("Failed to launch OpenRGB.exe: {e}"),
    }
}

pub fn open_url_in_browser(url: &str) {
    use std::os::windows::process::CommandExt;
    let _ = Command::new("rundll32.exe")
        .args(["url.dll,FileProtocolHandler", url])
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn();
}
