# WebRGB

> **语言**：[English](README.md) | 中文

[![Powered by OpenRGB](https://img.shields.io/badge/Powered%20by-OpenRGB-6558f5?style=flat-square)](https://openrgb.org/)
![Platform](https://img.shields.io/badge/Platform-Windows-0078d4?style=flat-square)
![Rust](https://img.shields.io/badge/Rust-原生二进制-dea584?style=flat-square)

> **WebRGB** 是一个基于 **[OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB)**（通过其 SDK Server）构建的原生 **Rust** 现代化 Web 控制面板，无需 Python 运行时即可秒级启动，提供多主题响应式界面、音频/屏幕同步、硬件监控以及扩展设备直控支持。

---

## 功能特性

### 1. 多主题 Web 界面
可从顶部栏的主题菜单实时切换，每个主题都有独立的自定义背景图，并支持中英双语（`English` / `中文`）：
- **Graphite Light（石墨浅色）** —— 磨砂玻璃质感的浅色界面，配合语义化的分区强调色
- **Graphite Dark（石墨深色）** —— 深邃黑曜石玻璃质感，带有柔和霓虹光晕与鼠标指针光效
- **Material 3** —— Material You 的色调层级与胶囊形控件
- **TE Hardware** —— 受 Teenage Engineering 启发的实体键帽手感与点阵状态胶囊
- **Fluent 2** —— 受 Windows 11 / Mica 启发的简洁中性表面
- **Endfield** —— 工业纸张与油墨风格的控制台，采用 `#FFFA00` 信号黄与 45° 切角控件

<img width="2345" height="2158" alt="QQ_1797168640358" src="https://github.com/user-attachments/assets/d40dccc7-6805-4ed9-9796-f66198c13644" />

### 2. 灯效控制与效果
- **模式**：`关闭`、`静态`、`呼吸`（平滑连续亮度渐变）、`闪烁`、`频谱循环`、`彩虹`、`流光`（双色渐变 + 预设 + 速度滑块）、`音乐同步`、`屏幕同步`。
- **按真实灯珠数等比例重采样**：彩虹、流光与音乐同步模式会根据各设备及分区（主板各 ARGB 分区、内存、38 颗灯珠显卡、10 段 ARGB 米家灯带）的实际灯珠数量等比例线性缩放前景/背景与渐变。
- **控制目标**：可控制整个系统（`全部`）或单个分区：`主板`、`DRAM`、`GPU`、`键盘`、`鼠标`。
- **音乐同步动态范围**：原生 WASAPI 回环捕获（自动回退核心音频会话计量），可配置对比度（`gamma`）、输入增益、静音阈值、采样窗口、实时音量翻色阈值（`kb_threshold`）及联动翻色设备。
- **屏幕同步**：基于 DXGI 桌面复制（GDI 回退）实时提取屏幕主色调，并对硬件进行平滑更新。

### 3. 扩展硬件集成
- **GPU RGB 直连回退（`gpu_rgb.rs`）**：针对 OpenRGB 尚未识别 PCI ID 的七彩虹 iGame 显卡，通过 NVAPI I2C V2（122 字节协议）直接控制（已在 **iGame GeForce RTX 5090 D v2** 上验证）。
- **VIA 键盘控制（`via_keyboard.rs`）**：通过 32 字节 HID 协议直连控制 VIA 兼容键盘（已在 **EVO80** 上验证），支持音乐同步前景翻色激活。
- **鼠标 RGB 直控与电量状态（`mouse_rgb.rs`、`mouse_battery.rs`）**：通过独立发送线程实现罗技 HID++ 2.0（`0x8071`）无线鼠标直控灯效与实时电量/充电状态显示（已在 **Logitech PRO 2 LIGHTSPEED** 上验证）。
- **SteelSeries PrismSync 同步（`steelseries_rgb.rs`）**：自动读取 `coreProps.json` 通过本地 GameSense HTTP API（`context-color` 模式）同步 **Arctis Pro + GameDAC** 等赛睿设备灯效（可在设置中开关，默认开启）。
- **米家追光氛围灯带同步（`mijia_strip.rs`）**：自动识别 CH340 USB 串口（`230400 8N1`）并查询物理长度（`get_length`），支持 10 段 **ARGB 可寻址**流光与音乐同步（可在设置中开关，默认开启）。
- **DRAM SPD 识别**：通过 WMI 读取内存厂商/型号信息，用于设备状态显示。

<img width="2266" height="2158" alt="QQ_1797168701145" src="https://github.com/user-attachments/assets/e1257bf0-3bc9-4b74-91c1-c9006e37f9a2" />

### 4. 硬件监控与 GPU 调校
- 实时迷你曲线图：**CPU**（频率、占用率、封装温度、封装功耗）、**内存**（逐槽 DIMM 温度与占用）、**主板风扇**、**GPU**（核心频率、显存频率、占用率、温度、风扇转速、TGP）。
- **传感器伴侣进程（`lhm_helper.exe`）**：轻量级 .NET 4.8 进程加载 `LibreHardwareMonitorLib.dll`，通过 NDJSON 向 Rust 后端实时推送传感器数据。
- **GPU 功耗与风扇控制（`nvml_oc.rs`）**：可直接在 `GPU` 标签页调整 GPU 功耗墙（`%`）、风扇转速（`%`）及风扇 `自动` 模式。

### 5. 桌面与局域网便利功能
- **免安装原生二进制与自动初始化**：直接双击 `WebRGB.exe` 即可运行（无需管理员权限，无需 Python）。再次启动会自动结束旧实例并接管端口；若缺少 `OpenRGB Windows 64-bit/` 或 `LibreHardwareMonitor/`，网页内会弹出模糊背景下载窗实时显示精确百分比与下载速度，下载完成后自动拉起并重连设备；点击顶部关闭按钮会同步结束 `OpenRGB.exe` 与 `lhm_helper.exe`。
- **局域网手机控制**：设置页内置二维码生成器，可通过局域网（`http://<主机IP>:8181`）用手机/平板即时访问。
- **Windows 集成**：支持在设置菜单切换 Windows 开机自动启动、启动时自动打开 WebRGB 管理页面，以及从 Web 界面重启或停止后台服务。

---

## 快速开始（Windows）

### 前置条件
- Windows 10 / 11（x64）
- 若需要 OpenRGB 通过 SMBus 控制内存/主板灯效，系统需已安装 **PawnIO 驱动**
- *（可选）* 首次启动若缺少 `OpenRGB Windows 64-bit/` 或 `LibreHardwareMonitor/`，`WebRGB.exe` 会在网页弹窗中自动下载并配置（也可手动运行 `download_deps.bat`）

### 直接运行
1. 双击 **`WebRGB.exe`**（无需管理员权限）。
2. 在浏览器打开 `http://127.0.0.1:8181/`（或在设置中开启「启动时打开 WebRGB 管理页面」）。

### 从源码编译（Rust）
需要 Rust 工具链（`cargo`）；如需重新编译传感器伴侣进程，还需 .NET Framework 4.8 `csc.exe`：
```powershell
cargo test
cargo build --release
Copy-Item target\release\WebRGB.exe .\WebRGB.exe -Force
```

---

## 项目结构

| 路径 | 说明 |
| --- | --- |
| `WebRGB.exe` | 编译后的原生 Rust 主程序（`8181` 端口 HTTP 服务、灯效引擎、OpenRGB 与 HID 控制器） |
| `index.html` | 单文件响应式 Web 前端（6 套主题、灯效/CPU/GPU 标签页、设置） |
| `lhm_helper.exe` | .NET Framework 4.8 传感器伴侣进程，通过 NDJSON 桥接 `LibreHardwareMonitorLib.dll` |
| `src/main.rs`、`config.rs`、`state.rs` | 程序入口、`config.ini` 持久化、全局运行时状态 |
| `src/engine/` | 灯效主循环（`effects.rs`）、WASAPI `music_sync.rs`、DXGI/GDI `screen_sync.rs` |
| `src/hardware/` | 原生 OpenRGB SDK 客户端（`openrgb.rs`）、`gpu_rgb.rs`、`via_keyboard.rs`、`mouse_rgb.rs`、`mouse_battery.rs`、`steelseries_rgb.rs`、`mijia_strip.rs`、`nvml_oc.rs`、`lhm_bridge.rs`、`win_sys.rs` |
| `download_deps.bat` / `.ps1` | 独立下载/更新精简版 OpenRGB 与 LibreHardwareMonitor 运行时脚本 |
| `src/web/` | Axum REST API（`lighting_api.rs`、`monitor_api.rs`、`music_api.rs`、`system_api.rs`） |
| `lhm_helper/` | `lhm_helper.exe` 的 C# 源码工程 |
| `config.ini` | 持久化的灯效、UI 主题/背景、音乐同步及应用偏好设置 |

---

## 致谢

- **[OpenRGB](https://openrgb.org/)**（[GitLab](https://gitlab.com/CalcProgrammer1/OpenRGB) / [GitHub 镜像](https://github.com/CalcProgrammer1/OpenRGB)）—— 核心 RGB 设备抽象层与 SDK Server
- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** —— 硬件传感器数据采集
- **Rust 生态** —— `tokio`、`axum`、`windows-rs`、`hidapi`、`nvml-wrapper`、`qrcode`、`serde`
