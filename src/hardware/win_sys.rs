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

const RUN_KEY_PATH: &str = r"Software\Microsoft\CurrentVersion\Run";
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
