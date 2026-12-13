# WebRGB

> **Language**: English | [中文](README.zh-CN.md)

[![Powered by OpenRGB](https://img.shields.io/badge/Powered%20by-OpenRGB-6558f5?style=flat-square)](https://openrgb.org/)
![Platform](https://img.shields.io/badge/Platform-Windows-0078d4?style=flat-square)
![Rust](https://img.shields.io/badge/Rust-Native%20Binary-dea584?style=flat-square)

> **WebRGB** is a modern, native Rust web control panel built on top of **[OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB)** (via its SDK Server), designed for low-overhead, instant startup without a Python runtime — featuring a multi-theme responsive UI, audio/screen sync, hardware telemetry, and extended direct device support.

---

## Features

### 1. Multi-Theme Web Interface
Switchable live from the top bar theme menu, with independent custom background images per theme and bilingual support (`English` / `中文`):
- **Graphite Light** — Frosted glass light surface with semantic zone accents
- **Graphite Dark** — Deep obsidian glass with subtle neon ambient blooms and pointer glow
- **Material 3** — Material You tonal elevation hierarchy and pill controls
- **TE Hardware** — Teenage Engineering-inspired tactile keycaps and dot-matrix status pill
- **Fluent 2** — Windows 11 / Mica-inspired clean neutral surfaces
- **Endfield** — Industrial paper-and-ink console with `#FFFA00` signal yellow & 45° chamfered controls

<img width="2345" height="2158" alt="QQ_1797168640358" src="https://github.com/user-attachments/assets/d40dccc7-6805-4ed9-9796-f66198c13644" />

### 2. Lighting Control & Effects
- **Modes**: `Off`, `Static`, `Breathing` (smooth continuous brightness curve), `Flashing`, `Spectrum Cycle`, `Rainbow`, `Light Flow` (dual-color gradient + presets + speed slider), `Music Sync`, and `Screen Sync`.
- **Proportional ARGB Resampling**: Dynamically resamples strip effects (Rainbow, Light Flow, Music Sync) to match each device and zone's actual LED count (motherboard per-zone, DRAM, 38-LED GPU, and 10-segment ARGB Mijia strip).
- **Targets**: Control the entire system (`All`) or individual zones: `Motherboard`, `DRAM`, `GPU`, `Keyboard`, and `Mouse`.
- **Music Sync Dynamic Range**: Native WASAPI loopback capture (with Core Audio session meter fallback), configurable contrast (`gamma`), input gain, silence floor, sampling window, live volume flip-color threshold (`kb_threshold`), and linked flip-color devices.
- **Screen Sync**: Real-time DXGI Desktop Duplication (with GDI fallback) dominant hue extraction and smoothed hardware updates.

### 3. Extended Hardware Integration
- **Direct GPU RGB Fallback (`gpu_rgb.rs`)**: Direct NVAPI I2C V2 (122-byte protocol) control for Colorful iGame GPUs whose PCI IDs are not yet recognized by OpenRGB (tested on **iGame GeForce RTX 5090 D v2**).
- **VIA Keyboard Control (`via_keyboard.rs`)**: Direct 32-byte HID lighting control for VIA-compatible keyboards (tested on **EVO80**), including Music Sync foreground flip-color activation.
- **Direct Mouse RGB & Battery (`mouse_rgb.rs`, `mouse_battery.rs`)**: Direct Logitech HID++ 2.0 (`0x8071`) RGB control on a dedicated sender thread plus live battery percentage and charging indicator (tested on **Logitech PRO 2 LIGHTSPEED**).
- **SteelSeries PrismSync (`steelseries_rgb.rs`)**: Connects via local SteelSeries GG GameSense HTTP API (`context-color` mode) to sync headsets such as **Arctis Pro + GameDAC** (toggleable in Settings, enabled by default).
- **Mijia Ambient Light Strip (`mijia_strip.rs`)**: Auto-detects CH340 USB serial (`230400 8N1`), queries physical strip length (`get_length`), and drives 10-segment **ARGB addressable** effects (toggleable in Settings, enabled by default).
- **DRAM SPD Identification**: Reads memory manufacturer/part info via WMI for device status display.

<img width="2266" height="2158" alt="QQ_1797168701145" src="https://github.com/user-attachments/assets/e1257bf0-3bc9-4b74-91c1-c9006e37f9a2" />

### 4. Hardware Monitoring & GPU Tuning
- Real-time sparkline charts for **CPU** (clock, utilization, package temp, package power), **Memory** (per-DIMM temperature & usage), **Motherboard Fans**, and **GPU** (core clock, memory clock, utilization, temp, fan RPM, TGP).
- **Sensor Sidecar (`lhm_helper.exe`)**: Lightweight .NET 4.8 helper streaming `LibreHardwareMonitorLib.dll` telemetry over NDJSON.
- **GPU Power & Fan Control (`nvml_oc.rs`)**: Adjust GPU Power Limit (`%`), Fan Speed (`%`), and `Auto` fan mode directly from the `GPU` tab.

### 5. Desktop & LAN Convenience
- **Zero-Runtime Native Binary & Auto-Bootstrap**: Run `WebRGB.exe` directly without Administrator privileges or Python installed. Launching `WebRGB.exe` automatically replaces any previous instance; if `OpenRGB Windows 64-bit/` or `LibreHardwareMonitor/` is missing, `index.html` displays a blurred-backdrop download modal with live percentage, MB progress, and download speed (`MB/s`), then auto-connects once ready. Clicking Close stops `OpenRGB.exe` and `lhm_helper.exe` cleanly before exiting.
- **LAN Mobile Control**: Built-in QR code generator in Settings for instant phone/tablet access over your local network (`http://<host-ip>:8181`).
- **Windows Integration**: Toggle Windows autostart, open the WebRGB management page automatically on startup, and restart or stop the service from the web UI.

---

## Quick Start (Windows)

### Prerequisites
- Windows 10 / 11 (x64)
- **PawnIO driver** installed on the system if OpenRGB needs SMBus access for DRAM/motherboard lighting
- *(Optional)* `OpenRGB Windows 64-bit/` and `LibreHardwareMonitor/` are downloaded automatically by `WebRGB.exe` on first launch if missing (or manually via `download_deps.bat`)

### Running Prebuilt Binary
1. Double-click **`WebRGB.exe`** (no Administrator elevation required).
2. Open your browser at `http://127.0.0.1:8181/` (or enable **Open WebRGB on startup** in Settings).

### Building from Source (Rust)
Requires the Rust toolchain (`cargo`) and, if rebuilding the sensor helper, .NET Framework 4.8 `csc.exe`:
```powershell
cargo test
cargo build --release
Copy-Item target\release\WebRGB.exe .\WebRGB.exe -Force
```

---

## Project Structure

| Path | Description |
| --- | --- |
| `WebRGB.exe` | Compiled native Rust executable (HTTP server on `8181`, effect engine, OpenRGB & HID controllers) |
| `index.html` | Single-file responsive web frontend (6 themes, lighting/CPU/GPU tabs, settings) |
| `lhm_helper.exe` | .NET Framework 4.8 sidecar bridging `LibreHardwareMonitorLib.dll` over NDJSON |
| `src/main.rs`, `config.rs`, `state.rs` | Application entry, `config.ini` persistence, shared runtime state |
| `src/engine/` | Effect loop (`effects.rs`), WASAPI `music_sync.rs`, DXGI/GDI `screen_sync.rs` |
| `src/hardware/` | Native OpenRGB SDK client (`openrgb.rs`), `gpu_rgb.rs`, `via_keyboard.rs`, `mouse_rgb.rs`, `mouse_battery.rs`, `steelseries_rgb.rs`, `mijia_strip.rs`, `nvml_oc.rs`, `lhm_bridge.rs`, `win_sys.rs` |
| `download_deps.bat` / `.ps1` | Standalone script to manually download/update trimmed OpenRGB & LibreHardwareMonitor runtimes |
| `src/web/` | Axum REST APIs (`lighting_api.rs`, `monitor_api.rs`, `music_api.rs`, `system_api.rs`) |
| `lhm_helper/` | C# source for `lhm_helper.exe` |
| `config.ini` | Persisted lighting, UI theme/background, music sync, and app preferences |

---

## Acknowledgments

- **[OpenRGB](https://openrgb.org/)** ([GitLab](https://gitlab.com/CalcProgrammer1/OpenRGB) / [GitHub Mirror](https://github.com/CalcProgrammer1/OpenRGB)) — Core RGB device abstraction and SDK Server
- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** — Hardware sensor telemetry
- **Rust Ecosystem** — `tokio`, `axum`, `windows-rs`, `hidapi`, `nvml-wrapper`, `qrcode`, `serde`
