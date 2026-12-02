# WebRGB

[![Powered by OpenRGB](https://img.shields.io/badge/Powered%20by-OpenRGB-6558f5?style=flat-square)](https://openrgb.org/)
![Platform](https://img.shields.io/badge/Platform-Windows-0078d4?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12-3776ab?style=flat-square)

> **WebRGB** is a modern web control panel built on top of **[OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB)** (via its SDK Server), designed to enhance usability with a multi-theme responsive UI, audio/screen sync, hardware telemetry, and extended device support.

---

## Features

### 1. Multi-Theme Web Interface
Switchable live from the top bar theme menu, with independent custom background images per theme and bilingual support (`English` / `中文`):
- **Graphite Light** — Frosted glass light surface with semantic zone accents
- **Graphite Dark** — Deep obsidian glass with subtle neon ambient blooms
- **Material 3** — Material You tonal elevation hierarchy and pill controls
- **TE Hardware** — Teenage Engineering-inspired tactile keycaps and dot-matrix status pill
- **Fluent 2** — Windows 11 / Mica-inspired clean neutral surfaces
- **Endfield** — Industrial paper-and-ink console with `#FFFA00` signal yellow & 45° chamfered controls

  <img width="1938" height="1996" alt="image" src="https://github.com/user-attachments/assets/fc49177b-a8ee-4aa9-9950-143e3fff542b" />

### 2. Lighting Control & Effects
- **Modes**: `Off`, `Static`, `Breathing`, `Spectrum Cycle`, `Rainbow`, `Light Flow` (dual-color gradient + presets + speed slider), `Music Sync`, and `Screen Sync`.
- **Targets**: Control the entire system (`All`) or individual zones: `Motherboard`, `DRAM`, `GPU`, `Keyboard`, and `Mouse`.
- **Music Sync Dynamic Range**: Configurable contrast (`gamma`), input gain, silence floor, sampling window, live volume flip-color threshold (`kb_threshold`), linked flip-color devices, and loopback/session audio mode selection.
- **Screen Sync**: Real-time dominant screen hue extraction and smoothed hardware updates.

### 3. Extended Hardware Integration
- **Direct GPU RGB Fallback (`gpu_rgb.py`)**: Direct NVAPI I2C V2 (122-byte protocol) control for Colorful iGame GPUs whose PCI IDs are not yet recognized by OpenRGB (tested on **iGame GeForce RTX 5090 D v2**).
- **VIA Keyboard Control (`keyboard_control.py`)**: Direct HID lighting control for VIA-compatible keyboards.
- **Mouse Battery Status (`mouse_battery.py`)**: Live battery percentage badge and charging indicator for supported wireless mice (e.g., Logitech HID++).
- **DRAM SPD Identification**: Reads memory manufacturer/part info via WMI for device status display.

<img width="1792" height="1828" alt="image" src="https://github.com/user-attachments/assets/25b059fd-d220-4c2d-bb93-f0fb56d05494" />

### 4. Hardware Monitoring & GPU Tuning
- Real-time sparkline charts for **CPU** (clock, utilization, package temp, package power), **Memory**, **Motherboard Fans**, and **GPU** (core clock, memory clock, utilization, temp, fan RPM, TGP).
- **GPU Power & Fan Control**: Adjust GPU Power Limit (`%`), Fan Speed (`%`), and `Auto` fan mode directly from the `GPU` tab.

### 5. Desktop & LAN Convenience
- **LAN Mobile Control**: Built-in QR code generator in Settings for instant phone/tablet access over your local network (`http://<host-ip>:8181`).
- **Windows Integration**: Toggle Windows autostart, hide/show the console log window, and restart or stop the background service from the web UI.

---

## Quick Start (Windows)

### Prerequisites
- Windows 10 / 11 (Administrator privileges recommended for SMBus/NVAPI hardware access)
- **OpenRGB** with **SDK Server** enabled (default port `6742`)
- **Python 3.12** with dependencies (`openrgb-python`, `pycaw`, `comtypes`, `soundcard`, `numpy`, `pillow`, `qrcode`)

### Installation & Launch
1. Run the setup script (installs offline/local Python dependencies if present):
   ```powershell
   .\install_webrgb.ps1
   ```
2. Launch OpenRGB SDK Server and the WebRGB bridge together:
   - Double-click **`start_rgb.bat`**, or run in an elevated PowerShell:
     ```powershell
     .\start_rgb.ps1
     ```
   - For console debugging:
     ```powershell
     .\start_rgb.ps1 -DebugMode
     ```
3. Open your browser at `http://127.0.0.1:8181/`.

---

## Project Structure

| File | Description |
| --- | --- |
| `server.py` | HTTP server (`8181`), OpenRGB SDK bridge, effect workers, monitoring & config APIs |
| `index.html` | Single-file responsive web frontend (6 themes, lighting/CPU/GPU tabs, settings) |
| `gpu_rgb.py` | Direct NVAPI I2C V2 RGB controller for Colorful iGame GPUs |
| `keyboard_control.py` | VIA HID keyboard lighting integration |
| `mouse_battery.py` | Logitech HID++ mouse battery reader |
| `lhm_direct.py` | Direct LibreHardwareMonitor sensor bridge |
| `start_rgb.ps1` / `start_rgb.bat` | Windows elevated launcher for OpenRGB + WebRGB |
| `install_webrgb.ps1` | Environment & dependency setup script |
| `config.ini` | Persisted lighting, UI theme/background, music sync, and app preferences |
| `UI_DESIGN.md` | Detailed UI design system & multi-theme specification |

---

## Acknowledgments

- **[OpenRGB](https://openrgb.org/)** ([GitLab](https://gitlab.com/CalcProgrammer1/OpenRGB) / [GitHub Mirror](https://github.com/CalcProgrammer1/OpenRGB)) — Core RGB device abstraction and SDK Server
- **[openrgb-python](https://github.com/jath03/openrgb-python)** — Python client for the OpenRGB SDK
- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** — Hardware sensor telemetry
