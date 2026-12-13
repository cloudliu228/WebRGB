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

  <img width="1938" height="1996" alt="image" src="https://github.com/user-attachments/assets/fc49177b-a8ee-4aa9-9950-143e3fff542b" />

### 2. 灯效控制与效果
- **模式**：`关闭`、`静态`、`呼吸`（平滑连续亮度渐变）、`闪烁`、`频谱循环`、`彩虹`、`流光`（双色渐变 + 预设 + 速度滑块）、`音乐同步`、`屏幕同步`。
- **控制目标**：可控制整个系统（`全部`）或单个分区：`主板`、`DRAM`、`GPU`、`键盘`、`鼠标`。
- **音乐同步动态范围**：原生 WASAPI 回环捕获（自动回退核心音频会话计量），可配置对比度（`gamma`）、输入增益、静音阈值、采样窗口、实时音量翻色阈值（`kb_threshold`）及联动翻色设备。
- **屏幕同步**：基于 DXGI 桌面复制（GDI 回退）实时提取屏幕主色调，并对硬件进行平滑更新。

### 3. 扩展硬件集成
- **GPU RGB 直连回退（`gpu_rgb.rs`）**：针对 OpenRGB 尚未识别 PCI ID 的七彩虹 iGame 显卡，通过 NVAPI I2C V2（122 字节协议）直接控制（已在 **iGame GeForce RTX 5090 D v2** 上验证）。
- **VIA 键盘控制（`via_keyboard.rs`）**：通过 32 字节 HID 协议直连控制 VIA 兼容键盘（已在 **EVO80** 上验证），支持音乐同步前景翻色激活。
- **鼠标 RGB 直控与电量状态（`mouse_rgb.rs`、`mouse_battery.rs`）**：通过独立发送线程实现罗技 HID++ 2.0（`0x8071`）无线鼠标直控灯效与实时电量/充电状态显示（已在 **Logitech PRO 2 LIGHTSPEED** 上验证）。
- **DRAM SPD 识别**：通过 WMI 读取内存厂商/型号信息，用于设备状态显示。

<img width="1792" height="1828" alt="image" src="https://github.com/user-attachments/assets/25b059fd-d220-4c2d-bb93-f0fb56d05494" />

### 4. 硬件监控与 GPU 调校
- 实时迷你曲线图：**CPU**（频率、占用率、封装温度、封装功耗）、**内存**（逐槽 DIMM 温度与占用）、**主板风扇**、**GPU**（核心频率、显存频率、占用率、温度、风扇转速、TGP）。
- **传感器伴侣进程（`lhm_helper.exe`）**：轻量级 .NET 4.8 进程加载 `LibreHardwareMonitorLib.dll`，通过 NDJSON 向 Rust 后端实时推送传感器数据。
- **GPU 功耗与风扇控制（`nvml_oc.rs`）**：可直接在 `GPU` 标签页调整 GPU 功耗墙（`%`）、风扇转速（`%`）及风扇 `自动` 模式。

### 5. 桌面与局域网便利功能
- **免安装原生二进制**：直接双击 `webrgb.exe` 即可运行（无需管理员权限，无需安装 Python）；子进程（`OpenRGB.exe`、`lhm_helper.exe`）托管在 Windows Job Object 中，主程序退出时自动清理。
- **局域网手机控制**：设置页内置二维码生成器，可通过局域网（`http://<主机IP>:8181`）用手机/平板即时访问。
- **Windows 集成**：支持在设置菜单切换 Windows 开机自动启动、启动时自动打开 WebRGB 管理页面，以及从 Web 界面重启或停止后台服务。

---

## 快速开始（Windows）

### 前置条件
- Windows 10 / 11（x64）
- 程序目录下具备 **OpenRGB**（`OpenRGB Windows 64-bit/`）与 **LibreHardwareMonitor**（`LibreHardwareMonitor/`）运行时文件
- 若需要 OpenRGB 通过 SMBus 控制内存/主板灯效，系统需已安装 **PawnIO 驱动**

### 直接运行
1. 双击 **`webrgb.exe`**（无需管理员权限）。
2. 在浏览器打开 `http://127.0.0.1:8181/`（或在设置中开启「启动时打开 WebRGB 管理页面」）。

### 从源码编译（Rust）
需要 Rust 工具链（`cargo`）；如需重新编译传感器伴侣进程，还需 .NET Framework 4.8 `csc.exe`：
```powershell
cargo test
cargo build --release
Copy-Item target\release\webrgb.exe .\webrgb.exe -Force
```

---

## 项目结构

| 路径 | 说明 |
| --- | --- |
| `webrgb.exe` | 编译后的原生 Rust 主程序（`8181` 端口 HTTP 服务、灯效引擎、OpenRGB 与 HID 控制器） |
| `index.html` | 单文件响应式 Web 前端（6 套主题、灯效/CPU/GPU 标签页、设置） |
| `lhm_helper.exe` | .NET Framework 4.8 传感器伴侣进程，通过 NDJSON 桥接 `LibreHardwareMonitorLib.dll` |
| `src/main.rs`、`config.rs`、`state.rs` | 程序入口、`config.ini` 持久化、全局运行时状态 |
| `src/engine/` | 灯效主循环（`effects.rs`）、WASAPI `music_sync.rs`、DXGI/GDI `screen_sync.rs` |
| `src/hardware/` | 原生 OpenRGB SDK 客户端（`openrgb.rs`）、`gpu_rgb.rs`、`via_keyboard.rs`、`mouse_rgb.rs`、`mouse_battery.rs`、`nvml_oc.rs`、`lhm_bridge.rs`、`win_sys.rs` |
| `src/web/` | Axum REST API（`lighting_api.rs`、`monitor_api.rs`、`music_api.rs`、`system_api.rs`） |
| `lhm_helper/` | `lhm_helper.exe` 的 C# 源码工程 |
| `config.ini` | 持久化的灯效、UI 主题/背景、音乐同步及应用偏好设置 |

---

## 致谢

- **[OpenRGB](https://openrgb.org/)**（[GitLab](https://gitlab.com/CalcProgrammer1/OpenRGB) / [GitHub 镜像](https://github.com/CalcProgrammer1/OpenRGB)）—— 核心 RGB 设备抽象层与 SDK Server
- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** —— 硬件传感器数据采集
- **Rust 生态** —— `tokio`、`axum`、`windows-rs`、`hidapi`、`nvml-wrapper`、`qrcode`、`serde`
