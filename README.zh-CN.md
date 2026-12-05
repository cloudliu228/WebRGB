# WebRGB

> **语言**：[English](README.md) | 中文

[![Powered by OpenRGB](https://img.shields.io/badge/Powered%20by-OpenRGB-6558f5?style=flat-square)](https://openrgb.org/)
![Platform](https://img.shields.io/badge/Platform-Windows-0078d4?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12-3776ab?style=flat-square)

> **WebRGB** 是一个基于 **[OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB)**（通过其 SDK Server）构建的现代化 Web 控制面板，提供多主题响应式界面、音频/屏幕同步、硬件监控以及扩展设备支持，让灯效控制更加易用。

---

## 功能特性

### 1. 多主题 Web 界面
可从顶部栏的主题菜单实时切换，每个主题都有独立的自定义背景图，并支持中英双语（`English` / `中文`）：
- **Graphite Light（石墨浅色）** —— 磨砂玻璃质感的浅色界面，配合语义化的分区强调色
- **Graphite Dark（石墨深色）** —— 深邃黑曜石玻璃质感，带有柔和的霓虹光晕
- **Material 3** —— Material You 的色调层级与胶囊形控件
- **TE Hardware** —— 受 Teenage Engineering 启发的实体键帽手感与点阵状态胶囊
- **Fluent 2** —— 受 Windows 11 / Mica 启发的简洁中性表面
- **Endfield** —— 工业纸张与油墨风格的控制台，采用 `#FFFA00` 信号黄与 45° 切角控件

  <img width="1938" height="1996" alt="image" src="https://github.com/user-attachments/assets/fc49177b-a8ee-4aa9-9950-143e3fff542b" />

### 2. 灯效控制与效果
- **模式**：`关闭`、`静态`、`呼吸`、`频谱循环`、`彩虹`、`流光`（双色渐变 + 预设 + 速度滑块）、`音乐同步`、`屏幕同步`。
- **控制目标**：可控制整个系统（`全部`）或单个分区：`主板`、`DRAM`、`GPU`、`键盘`、`鼠标`。
- **音乐同步动态范围**：可配置对比度（`gamma`）、输入增益、静音阈值、采样窗口、实时音量翻色阈值（`kb_threshold`）、联动翻色设备，以及回环/会话音频模式选择。
- **屏幕同步**：实时提取屏幕主色调，并对硬件进行平滑更新。

### 3. 扩展硬件集成
- **GPU RGB 直连回退（`gpu_rgb.py`）**：针对 OpenRGB 尚未识别 PCI ID 的七彩虹 iGame 显卡，通过 NVAPI I2C V2（122 字节协议）直接控制（已在 **iGame GeForce RTX 5090 D v2** 上测试）。
- **VIA 键盘控制（`keyboard_control.py`）**：对兼容 VIA 的键盘进行直接 HID 灯效控制。
- **鼠标电量状态（`mouse_battery.py`）**：为支持的无线鼠标（如罗技 HID++）提供实时电量百分比角标与充电指示。
- **DRAM SPD 识别**：通过 WMI 读取内存厂商/型号信息，用于设备状态显示。

<img width="1792" height="1828" alt="image" src="https://github.com/user-attachments/assets/25b059fd-d220-4c2d-bb93-f0fb56d05494" />

### 4. 硬件监控与 GPU 调校
- 实时迷你曲线图：**CPU**（频率、占用率、封装温度、封装功耗）、**内存**、**主板风扇**、**GPU**（核心频率、显存频率、占用率、温度、风扇转速、TGP）。
- **GPU 功耗与风扇控制**：可直接在 `GPU` 标签页调整 GPU 功耗墙（`%`）、风扇转速（`%`）及风扇 `自动` 模式。

### 5. 桌面与局域网便利功能

<img width="1205" height="1125" alt="image" src="https://github.com/user-attachments/assets/981770da-6faa-4908-8a0e-d727bdba84a1" />

- **局域网手机控制**：设置页内置二维码生成器，可通过局域网（`http://<主机IP>:8181`）用手机/平板即时访问。
- **Windows 集成**：可切换 Windows 开机自启、隐藏/显示控制台日志窗口，并从 Web 界面重启或停止后台服务。

---

## 快速开始（Windows）

### 前置条件
- Windows 10 / 11（访问 SMBus/NVAPI 硬件建议以管理员权限运行）
- 首次在线安装需要联网（若未安装 Python 3.12 会自动下载，同时下载 PyPI 依赖包、OpenRGB、LibreHardwareMonitor DLL 以及 PawnIO 驱动）

### 在线安装与首次启动（推荐）
1. 双击 **`install_webrgb_online.bat`**（会自动请求管理员权限），或在 PowerShell 中运行：
   ```powershell
   .\install_webrgb_online.ps1
   ```
   在线安装程序会自动完成：
   - **Python 3.12.10**（若缺少 Python 3.11+，会从 `python.org` / 清华镜像下载）
   - **Python 依赖**（`openrgb-python`、`pycaw`、`comtypes`、`soundcard`、`numpy`、`pillow`、`qrcode`、`pythonnet`，通过 `pip` 安装并支持镜像回退）
   - **OpenRGB Windows 64 位**（下载最新版本到 `OpenRGB Windows 64-bit\` 目录）
   - **LibreHardwareMonitor DLL**（下载并解压所需运行库到 `LibreHardwareMonitor\` 目录）
   - **PawnIO 驱动**（下载并静默安装 `PawnIO_setup.exe`，用于访问 DRAM/SMBus）
   - **防火墙与启动**：开放入站 TCP `8181` 端口，并启动 OpenRGB + WebRGB

   可选参数：
   - `.\install_webrgb_online.ps1 -NoStart` —— 仅安装，不启动
   - `.\install_webrgb_online.ps1 -UseMirror` —— 优先使用清华镜像下载 Python 与 PyPI 包

### 日常启动
1. 双击 **`start_rgb.bat`**，或在管理员 PowerShell 中运行：
   ```powershell
   .\start_rgb.ps1
   ```
   - 控制台调试模式：`.\start_rgb.ps1 -DebugMode`
   - 跳过启动 OpenRGB：`.\start_rgb.ps1 -NoOpenRGB`
2. 在浏览器打开 `http://127.0.0.1:8181/`。

---

## 项目结构

| 文件 | 说明 |
| --- | --- |
| `server.py` | HTTP 服务（`8181`）、OpenRGB SDK 桥接、灯效工作线程、监控与配置 API |
| `index.html` | 单文件响应式 Web 前端（6 套主题、灯效/CPU/GPU 标签页、设置） |
| `gpu_rgb.py` | 面向七彩虹 iGame 显卡的 NVAPI I2C V2 RGB 直连控制器 |
| `keyboard_control.py` | VIA HID 键盘灯效集成 |
| `mouse_battery.py` | 罗技 HID++ 鼠标电量读取 |
| `lhm_direct.py` | LibreHardwareMonitor 传感器直连桥接 |
| `install_webrgb_online.bat` / `.ps1` | 在线一键安装脚本（Python、pip、OpenRGB、LHM、PawnIO） |
| `start_rgb.bat` / `.ps1` | Windows 管理员权限启动脚本（OpenRGB + WebRGB） |
| `uninstall_webrgb.bat` / `.ps1` | 卸载脚本 |
| `config.ini` | 持久化的灯效、UI 主题/背景、音乐同步及应用偏好设置 |

---

## 致谢

- **[OpenRGB](https://openrgb.org/)**（[GitLab](https://gitlab.com/CalcProgrammer1/OpenRGB) / [GitHub 镜像](https://github.com/CalcProgrammer1/OpenRGB)）—— 核心 RGB 设备抽象层与 SDK Server
- **[openrgb-python](https://github.com/jath03/openrgb-python)** —— OpenRGB SDK 的 Python 客户端
- **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** —— 硬件传感器数据采集
