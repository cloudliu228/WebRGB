#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebRGB 灯光控制台 —— 本地桥接服务 (零额外依赖, 仅用标准库 + openrgb-python)

架构:
    浏览器(原生 JS)  ->  本服务(stdlib http.server)  ->  pyopenrgb  ->  OpenRGB SDK(6742)  ->  硬件

前置:
    1) 打开 OpenRGB, Settings 勾选 Enable SDK Server(端口 6742), 以管理员身份运行
    2) 确保 LightingService 已停止(否则抢不到设备; 此前已停)
    3) 运行:  python.exe rgb_web/server.py
    4) 浏览器打开:  http://127.0.0.1:8181

注: 5V 3-pin 灯带是主板的 Addressable zone, 选 "主板+灯带" 或 "整系统" 时一并控制。
"""

import json
import math
import os
import sys
import re
import shutil
import base64
try:
    import winreg
    HAS_WINREG = True
except Exception:
    winreg = None
    HAS_WINREG = False
import subprocess
import time
import traceback
import ctypes
import threading
import colorsys
import configparser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

from openrgb import OpenRGBClient
from openrgb import utils

# ---- 鼠标剩余电量 (只读 HID++, 独立模块, 失败不影响灯控) ----
try:
    import mouse_battery as _mouse_battery
except Exception as _mb_import_err:
    _mouse_battery = None
    print("[battery] mouse_battery 模块加载失败: %r" % (_mb_import_err,))

# ---- OpenRGB 1.0 兼容补丁 ----
# 1.0 的 SDK 服务端协议已升到 6, 且对 REQUEST_PLUGIN_LIST(200) 不再回应;
# openrgb-py 在连接时(协议>=4)会无条件调 update_plugins() -> 等 10s 超时抛
# OpenRGBDisconnected, 导致每次新建 client 都卡死。WebRGB 不使用插件, 直接跳过。
# (PROFILE_LIST 已实测 1.0 仍正常回应, 无需处理)
try:
    from openrgb import orgb as _orgb

    def _patched_update_plugins(self):
        return

    _orgb.OpenRGBClient.update_plugins = _patched_update_plugins
except Exception:
    pass

import keyboard_control as kb

try:
    import gpu_rgb
except Exception:
    gpu_rgb = None

# 直接加载 LibreHardwareMonitorLib.dll 读取 CPU/GPU 传感器 (需 pythonnet; 失败时自动回退)
try:
    import lhm_direct
    HAS_LHM_DIRECT = True
except Exception:
    lhm_direct = None
    HAS_LHM_DIRECT = False

HERE = os.path.dirname(os.path.abspath(__file__))
# 仅允许对外提供程序目录下的少量静态资源 (字体), 避免任意文件泄露
STATIC_FILES = {
    "/README.html": ("README.html", "text/html; charset=utf-8"),
    "/Geforce Bold.ttf": ("Geforce Bold.ttf", "font/ttf"),
    "/Geforce Light.ttf": ("Geforce Light.ttf", "font/ttf"),
    "/WebRGB.ico": ("WebRGB.ico", "image/x-icon"),
    "/192.png": ("192.png", "image/png"),
    "/screen_sync_icon.png": ("screen_sync_icon.png", "image/png"),
    "/music-icon.png": ("music-icon.png", "image/png"),
}
ORGB_HOST = "127.0.0.1"
ORGB_PORT = 6742
WEB_HOST = "0.0.0.0"
WEB_PORT = 8181

# pythonw(无控制台)下 sys.stdout/stderr 为 None, 任何 print/依赖内部 print 都会抛
# AttributeError 并让对应 HTTP 请求崩溃(表现为 music_range/apply 偶发返回空)。
# 这里在启动早期把 stdout/stderr 重定向到日志文件, 彻底规避 None 流崩溃。
if sys.stdout is None or sys.stderr is None:
    try:
        _log_path = os.path.join(HERE, "bridge_run.log")
        _log_f = open(_log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = _log_f
        if sys.stderr is None:
            sys.stderr = _log_f
    except Exception:
        pass

# 某些启动方式(如从 Git Bash 任务/精简 PATH 拉起)的 PATH 不含 PowerShell 目录,
# subprocess 会因找不到 powershell.exe(WinError 2)而静默失败 —— 表现为 SPD 品牌
# 型号采集、/api/status 的 PS 兜底全部失效。启动早期把系统 PS 目录补进 PATH(幂等)。
if os.name == "nt":
    try:
        _ps_dir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                               "System32", "WindowsPowerShell", "v1.0")
        _path = os.environ.get("PATH", "")
        if os.path.isdir(_ps_dir) and _ps_dir not in _path.split(os.pathsep):
            os.environ["PATH"] = _path + os.pathsep + _ps_dir
    except Exception:
        pass

# 当前灯光设置持久化: 与 server.py 同目录, 启动时自动加载并应用到硬件
CONFIG_PATH = os.path.join(HERE, "config.ini")

# config.ini 是全局单文件, 多个 HTTP 请求会并发做"读-改-写"(主题/标签页/灯光/背景图
# 等), 且共用同一个 tmp 文件名 -> 互相覆盖: 曾出现后台"恢复默认"删掉的键被另一个
# 请求用旧快照写回(background 键复活)。这里用 RLock 把每个保存函数整体串行化,
# 保证读-改-写原子(RLock 而非 Lock: save_background_image 会嵌套调用 save_background_config)。
_config_lock = threading.RLock()


def _config_repair_if_corrupt():
    """config.ini 若损坏(含 NUL 空字节/解析必败), 重建最小骨架, 避免所有保存接口持续报错。"""
    try:
        with open(CONFIG_PATH, "rb") as f:
            raw = f.read(8192)
        if raw and b"\x00" not in raw:
            return
    except Exception:
        return
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write("[lighting]\nmode = Music Sync\n\n[ui]\ntheme = light\n\n[music]\n\n[app]\nautostart = no\n")
    except Exception:
        pass


def _config_write(fn):
    """给 config.ini 写入函数加锁, 防止并发请求互相覆盖; 写前自检修复损坏文件。"""
    def wrapper(*args, **kwargs):
        with _config_lock:
            _config_repair_if_corrupt()
            return fn(*args, **kwargs)
    wrapper.__name__ = getattr(fn, "__name__", "wrapper")
    wrapper.__doc__ = fn.__doc__
    return wrapper


def load_lighting_config():
    """读取 config.ini 中的 [lighting] 段; 不存在或解析失败返回 None"""
    if not os.path.exists(CONFIG_PATH):
        return None
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("lighting"):
            return None
        return {
            "mode": cfg.get("lighting", "mode", fallback="Static"),
            "color": cfg.get("lighting", "color", fallback="#00ff66"),
            "static_color": cfg.get("lighting", "static_color", fallback=None),
            "breath_color": cfg.get("lighting", "breath_color", fallback=None),
            "flow_color1": cfg.get("lighting", "flow_color1", fallback=None),
            "flow_color2": cfg.get("lighting", "flow_color2", fallback=None),
            "targets": cfg.get("lighting", "targets", fallback="all"),
        }
    except Exception:
        return None

@_config_write
def save_lighting_config(mode=None, color=None, targets=None,
                         flow_color1=None, flow_color2=None,
                         static_color=None, breath_color=None):
    """写入 config.ini (原子替换: 先写 .tmp 再 rename, 避免半写损坏)。
    合并已有配置: 未显式传入的字段沿用 config.ini 现有值, 避免不同模式/颜色相互覆盖。
    颜色按模式分桶独立保存: Light Flow→flow_color1/2, Static→static_color,
    Breathing→breath_color, Music Sync→music bg/fg(由 save_music_colors 单独管),
    其余模式→旧单色桶 color(兼容)。互不干扰。
    (color2 为早期冗余字段, 已废弃, 不再读写。)
    注意: configparser 要求值必须是字符串, 故缺失字段一律回退到具体字符串默认值,
    绝不写入 None(否则 'None' 字面量会污染后续读取与回退)。"""
    try:
        existing = load_lighting_config() or {}
        ec = existing.get("color") or "#00ff66"
        # flow 两色: 缺失时回退到"单色"对应的起止色, 保证始终为合法颜色字符串
        f1 = flow_color1 if flow_color1 else (existing.get("flow_color1") or ec)
        f2 = flow_color2 if flow_color2 else (existing.get("flow_color2") or "#7030A0")
        # 分模式桶: 未显式传入时沿用旧值, 保证始终为合法颜色字符串
        sc = static_color if static_color else (existing.get("static_color") or ec)
        bc = breath_color if breath_color else (existing.get("breath_color") or "#7030A0")
        cfg = configparser.ConfigParser()
        # 先整体读回原 config, 以便保留 save_lighting_config 不显式管理的键
        # (例如 flow[1]/flow[2]/flow[3] 流光预设渐变, 由 load_flow_presets 单独读取)
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("lighting"):
            cfg.add_section("lighting")
        cfg.set("lighting", "mode", mode if mode else (existing.get("mode") or "Static"))
        cfg.set("lighting", "color", color if color else ec)
        cfg.set("lighting", "static_color", sc)
        cfg.set("lighting", "breath_color", bc)
        cfg.set("lighting", "flow_color1", f1)
        cfg.set("lighting", "flow_color2", f2)
        cfg.set("lighting", "targets", targets if targets else (existing.get("targets") or "all"))
        # 保留已有的 flow[1]/flow[2]/flow[3] 预设渐变键, 不被覆盖写冲掉
        for k in ("flow[1]", "flow[2]", "flow[3]"):
            if cfg.has_option("lighting", k):
                pass  # 已随 read 保留, 无需额外操作
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        os.replace(tmp, CONFIG_PATH)
    except Exception as e:
        log("保存 config.ini 失败: " + str(e))

def load_theme_config():
    """读取 config.ini 的 [ui] 段 theme 字段; 默认 'light'。

    取值即五套皮肤: light=石墨浅色, dark=石墨深色, material=Material Design 3,
    te=TE 拟物化 (teenage engineering 风格), fluent=Microsoft Fluent 2。
    前端据此设置 html[data-skin]; data-theme 仍只取 light/dark 两种明暗语义。
    """
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        theme = cfg.get("ui", "theme", fallback="light").strip().lower()
        return theme if theme in ("light", "dark", "material", "te", "fluent", "endfield") else "light"
    except Exception:
        return "light"


# ============================================================
#  页面背景图: 每套皮肤单独一张, 落盘到 assets/ 目录, 文件名固定为
#  background_<skin>.png / background_<skin>.jpg (白名单, 不接受任意路径)。
#  config.ini [ui] background_<skin> 记录该皮肤的文件名(为空 = 用默认背景)。
#  旧的全局 background.png / [ui] background 仅作为 light 的兼容回退。
# ============================================================
BG_DIR = os.path.join(HERE, "assets")
BG_SKINS = ("light", "dark", "material", "te", "fluent", "endfield")
BG_LEGACY_FILES = {"background.png": "image/png", "background.jpg": "image/jpeg"}
BG_MAX_BYTES = 25 * 1024 * 1024


def norm_bg_skin(skin):
    return skin if skin in BG_SKINS else "light"


def bg_files(skin):
    return {"background_%s.png" % skin: "image/png",
            "background_%s.jpg" % skin: "image/jpeg"}


def bg_content_type(name):
    for skin in BG_SKINS:
        types = bg_files(skin)
        if name in types:
            return types[name]
    return BG_LEGACY_FILES.get(name, "application/octet-stream")


def load_background_config(skin="light"):
    """读取 config.ini [ui] background_<skin>; 返回确实存在的文件名或 ''。"""
    skin = norm_bg_skin(skin)
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        name = cfg.get("ui", "background_" + skin, fallback="").strip()
        if name in bg_files(skin) and os.path.exists(os.path.join(BG_DIR, name)):
            return name
        # 兼容旧版: 尚未迁移时 light 回退到全局 background.png
        if skin == "light":
            old = cfg.get("ui", "background", fallback="").strip()
            if old in BG_LEGACY_FILES and os.path.exists(os.path.join(BG_DIR, old)):
                return old
        return ""
    except Exception:
        return ""


@_config_write
def save_background_config(skin, name):
    """写入 config.ini [ui] background_<skin>; name 为 '' 表示恢复该皮肤默认背景。"""
    skin = norm_bg_skin(skin)
    try:
        os.makedirs(BG_DIR, exist_ok=True)
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("ui"):
            cfg.add_section("ui")
        key = "background_" + skin
        if name:
            cfg.set("ui", key, name)
        else:
            cfg.remove_option("ui", key)
            if skin == "light":
                # 旧版全局键会让 light「恢复默认」后仍被 background.png 复活, 一并清掉
                cfg.remove_option("ui", "background")
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
        return True
    except Exception as e:
        log("保存 background config.ini 失败: " + str(e))
        return False


def save_background_image(data_url, skin="light"):
    """保存前端上传的 data:image/(png|jpeg);base64,... 到指定皮肤; 返回落盘文件名。"""
    skin = norm_bg_skin(skin)
    m = re.match(r"^data:image/(png|jpeg|jpg);base64,", data_url or "", re.I)
    if not m:
        raise ValueError("仅支持 PNG / JPEG 图片")
    ext = "png" if m.group(1).lower() == "png" else "jpg"
    try:
        blob = base64.b64decode(data_url[m.end():], validate=False)
    except Exception:
        raise ValueError("图片数据解码失败")
    if not blob:
        raise ValueError("图片内容为空")
    if len(blob) > BG_MAX_BYTES:
        raise ValueError("图片过大(上限 25MB)")
    if ext == "png" and not blob.startswith(b"\x89PNG"):
        raise ValueError("PNG 数据损坏")
    if ext == "jpg" and not blob.startswith(b"\xff\xd8"):
        raise ValueError("JPEG 数据损坏")
    os.makedirs(BG_DIR, exist_ok=True)
    name = "background_%s.%s" % (skin, ext)
    with open(os.path.join(BG_DIR, name), "wb") as f:
        f.write(blob)
    for other in bg_files(skin):          # 清掉同一皮肤另一种扩展名的旧文件
        if other != name:
            try:
                os.remove(os.path.join(BG_DIR, other))
            except Exception:
                pass
    save_background_config(skin, name)
    return name


def clear_background(skin="light"):
    """只删除指定皮肤的壁纸(恢复该皮肤默认背景), 其它皮肤不受影响。"""
    skin = norm_bg_skin(skin)
    for name in bg_files(skin):
        try:
            os.remove(os.path.join(BG_DIR, name))
        except Exception:
            pass
    save_background_config(skin, "")

def load_flow_presets():
    """读取 config.ini [lighting] 段下的 flow[1]/flow[2]/.../flow[n], 返回多组流光渐变端点色。
    键名按数字排序, 故新增 flow[4]/flow[5] 等无需改代码即可自动出现。
    值格式: '#ff0000.#0000ff' (点号分隔); 单组缺失或解析失败时用默认值兜底 (前 3 组)。"""
    defaults = {
        1: "#ff0000.#0000ff",
        2: "#80ff00.#ffc000",
        3: "#ff0000.#ffff00",
        4: "#00B0F0.#ffff00",
    }
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        lighting = cfg["lighting"] if cfg.has_section("lighting") else {}
        # 收集所有 flow[<数字>] 键, 仅保留合法数字索引
        idx_keys = []
        for k in lighting:
            m = re.match(r"^flow\[(\d+)\]$", k.strip())
            if m:
                idx_keys.append((int(m.group(1)), k.strip()))
        if not idx_keys:
            # 完全没有 flow[..] 键时, 用默认前三组兜底
            return [defaults[i].split(".") for i in sorted(defaults)]
        idx_keys.sort(key=lambda x: x[0])
        out = []
        for idx, k in idx_keys:
            raw = lighting[k].strip()
            parts = [p.strip() for p in raw.split(".")]
            if len(parts) >= 2 and all(p.startswith("#") for p in parts[:2]):
                out.append(parts[:2])
            else:
                out.append((defaults.get(idx) or "#ff0000.#0000ff").split("."))
        return out
    except Exception:
        return [defaults[i].split(".") for i in sorted(defaults)]


def _atomic_write_config(tmp, target):
    """跨平台原子写: 先写 tmp 再替换 target。
    优先用 os.replace (Windows 上可在目标存在时直接替换, 不触发删除);
    仅当抛 PermissionError(多进程/文件锁) 时短暂重试, 不主动 os.remove (会被安全钩子拦截)。
    只要 target 落地即返回成功。"""
    last_err = None
    for attempt in range(6):
        try:
            os.replace(tmp, target)
            return True
        except PermissionError as e:
            last_err = e
            time.sleep(0.1 * (attempt + 1))
        except Exception as e:
            last_err = e
            time.sleep(0.1 * (attempt + 1))
    if os.path.exists(tmp):
        try: os.remove(tmp)
        except Exception: pass
    raise last_err or RuntimeError("atomic write failed")


def load_last_tab_config():
    """读取 config.ini 的 [ui] 段 last_tab 字段 (最后访问标签页); 默认 'light'。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        tab = cfg.get("ui", "last_tab", fallback="light").strip().lower()
        return tab if tab in ("light", "cpu", "gpu") else "light"
    except Exception:
        return "light"

@_config_write
def save_last_tab_config(last_tab):
    """写入 config.ini 的 [ui] last_tab 字段 (原子替换: 先写 .tmp 再 rename)。
    同时保留已有的 [lighting] 段, 不破坏灯光设置。"""
    try:
        last_tab = (last_tab or "light").strip().lower()
        if last_tab not in ("light", "cpu", "gpu"):
            last_tab = "light"
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("ui"):
            cfg.add_section("ui")
        cfg.set("ui", "last_tab", last_tab)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
        return last_tab
    except Exception as e:
        log("保存 last_tab config.ini 失败: " + str(e))
        return None


DEFAULT_FAN_CURVE = [[20, 40], [40, 40], [60, 65], [70, 65], [80, 65], [90, 95], [100, 100]]
FAN_PRESET_CURVES = {
    "quiet":    [[20, 25], [40, 30], [60, 45], [70, 55], [80, 70], [90, 88], [100, 100]],
    "balanced": [[20, 40], [40, 40], [60, 65], [70, 65], [80, 65], [90, 95], [100, 100]],
    "full":     [[20, 100], [40, 100], [60, 100], [70, 100], [80, 100], [90, 100], [100, 100]],
}
_VALID_FAN_MODES = ("quiet", "balanced", "full", "custom")
_FAN_CURVE_LOCK = threading.Lock()
_FAN_CURVES = {}       # {fan_name: {"enabled": bool, "mode": str, "points": [[t, pct], ...], "max_rpm": int|None}}
_FAN_LAST_SENT = {}    # {fan_name: (pct, ts)}
_CALIBRATING_FANS = set()


def _normalize_fan_mode(mode, pts):
    if isinstance(mode, str):
        m = mode.strip().lower()
        if m in _VALID_FAN_MODES:
            return m
    for k, preset in FAN_PRESET_CURVES.items():
        if pts == preset:
            return k
    return "custom"


def _normalize_fan_points(pts):
    if not isinstance(pts, list) or len(pts) < 2:
        return [list(p) for p in DEFAULT_FAN_CURVE]
    out = []
    for p in pts:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            t = max(20, min(100, int(round(float(p[0])))))
            d = max(0, min(100, int(round(float(p[1])))))
            out.append([t, d])
    out.sort(key=lambda x: x[0])
    return out if len(out) >= 2 else [list(p) for p in DEFAULT_FAN_CURVE]


def _eval_fan_curve(points, temp):
    if not points:
        return 60.0
    if temp <= points[0][0]:
        return float(points[0][1])
    if temp >= points[-1][0]:
        return float(points[-1][1])
    for i in range(len(points) - 1):
        t0, d0 = points[i]
        t1, d1 = points[i + 1]
        if t0 <= temp <= t1:
            if t1 == t0:
                return float(d1)
            ratio = (temp - t0) / float(t1 - t0)
            return d0 + (d1 - d0) * ratio
    return float(points[-1][1])


def load_fan_curves():
    """读取 config.ini [fan_curves] 段, 缓存到 _FAN_CURVES 并返回副本。"""
    global _FAN_CURVES
    curves = {}
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if cfg.has_section("fan_curves"):
            for k, v in cfg.items("fan_curves"):
                try:
                    obj = json.loads(v)
                    name = obj.get("name") or k
                    mr = obj.get("max_rpm")
                    pts = _normalize_fan_points(obj.get("points"))
                    curves[name] = {
                        "enabled": bool(obj.get("enabled", False)),
                        "mode": _normalize_fan_mode(obj.get("mode"), pts),
                        "points": pts,
                        "max_rpm": int(mr) if mr is not None and int(mr) > 0 else None,
                        "note": str(obj.get("note") or "").strip(),
                    }
                except Exception:
                    pass
    except Exception:
        pass
    with _FAN_CURVE_LOCK:
        _FAN_CURVES = curves
        if HAS_LHM_DIRECT and lhm_direct is not None and hasattr(lhm_direct, "mark_seen_fans"):
            lhm_direct.mark_seen_fans([k for k, v in _FAN_CURVES.items() if v.get("enabled")])
        return {k: {"enabled": v["enabled"], "mode": v.get("mode", "balanced"), "points": [list(p) for p in v["points"]], "max_rpm": v.get("max_rpm"), "note": v.get("note", "")} for k, v in _FAN_CURVES.items()}


@_config_write
def save_fan_curve(fan_name, enabled, points, max_rpm=None, mode=None, note=None):
    """持久化单个风扇曲线、转速模式与备注到 config.ini [fan_curves] 并更新内存缓存。"""
    pts = _normalize_fan_points(points)
    en = bool(enabled)
    with _FAN_CURVE_LOCK:
        existing = _FAN_CURVES.get(fan_name) or {}
        existing_max = existing.get("max_rpm")
        existing_mode = existing.get("mode")
        existing_note = existing.get("note", "")
    mr = int(max_rpm) if (max_rpm is not None and int(max_rpm) > 0) else existing_max
    m = _normalize_fan_mode(mode if mode is not None else existing_mode, pts)
    nt = str(note).strip()[:40] if note is not None else existing_note
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("fan_curves"):
            cfg.add_section("fan_curves")
        # 用标准化 key 存, JSON 内保留原始大小写 name
        key = re.sub(r"[^a-z0-9_]+", "_", fan_name.lower()).strip("_") or "fan"
        payload = {"name": fan_name, "enabled": en, "mode": m, "points": pts}
        if mr is not None:
            payload["max_rpm"] = mr
        if nt:
            payload["note"] = nt
        cfg.set("fan_curves", key, json.dumps(payload, ensure_ascii=False))
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
    except Exception as e:
        log("保存 fan_curves config.ini 失败: " + str(e))
    with _FAN_CURVE_LOCK:
        _FAN_CURVES[fan_name] = {"enabled": en, "mode": m, "points": pts, "max_rpm": mr, "note": nt}
        if not en:
            _FAN_LAST_SENT.pop(fan_name, None)
    return {"enabled": en, "mode": m, "points": pts, "max_rpm": mr, "note": nt}


def save_fan_note(fan_name, note):
    """仅更新单个风扇的文字备注并固化到 config.ini, 不改变现有启用状态与曲线。"""
    with _FAN_CURVE_LOCK:
        cur = _FAN_CURVES.get(fan_name) or {"enabled": False, "mode": "balanced", "points": [list(p) for p in DEFAULT_FAN_CURVE], "max_rpm": None}
    return save_fan_curve(fan_name, cur["enabled"], cur["points"], max_rpm=cur.get("max_rpm"), mode=cur.get("mode"), note=note)


def _calibrate_fan_max_rpm(fan_name):
    """短暂拉满 100% 占空比 (~4s) 实测风扇最高转速, 随后恢复原策略并固化 max_rpm 到 config.ini。"""
    if not HAS_LHM_DIRECT or lhm_direct is None:
        raise RuntimeError("LHM 模块不可用")
    with _FAN_CURVE_LOCK:
        cur = _FAN_CURVES.get(fan_name) or {"enabled": False, "points": [list(p) for p in DEFAULT_FAN_CURVE]}
        _CALIBRATING_FANS.add(fan_name)
    peak_rpm = 0
    try:
        if not lhm_direct.set_fan_duty(fan_name, 100.0):
            raise RuntimeError("未找到风扇控制通道: " + fan_name)
        for _ in range(7):
            time.sleep(0.6)
            st = lhm_direct.get_status() or {}
            for f in (st.get("fans") or []):
                if f.get("name") == fan_name:
                    rpm = int(f.get("rpm") or 0)
                    if rpm > peak_rpm:
                        peak_rpm = rpm
                    break
        if peak_rpm <= 0:
            raise RuntimeError("未能读取到有效转速 (0 RPM)")
        saved = save_fan_curve(fan_name, cur["enabled"], cur["points"], max_rpm=peak_rpm, mode=cur.get("mode"), note=cur.get("note"))
        return saved["max_rpm"]
    finally:
        with _FAN_CURVE_LOCK:
            _CALIBRATING_FANS.discard(fan_name)
        try:
            _apply_fan_curve_now(fan_name, cur["enabled"], cur["points"])
        except Exception:
            pass


def _apply_fan_curve_now(fan_name, enabled, points):
    if not HAS_LHM_DIRECT or lhm_direct is None:
        return False
    if not enabled:
        return lhm_direct.reset_fan_default(fan_name)
    st = lhm_direct.get_status()
    temp = (st or {}).get("cpu", {}).get("temp")
    if temp is None:
        return False
    duty = round(_eval_fan_curve(points, float(temp)), 1)
    ok = lhm_direct.set_fan_duty(fan_name, duty)
    if ok:
        with _FAN_CURVE_LOCK:
            _FAN_LAST_SENT[fan_name] = (duty, time.time())
    return ok


def _fan_curve_worker():
    """后台常驻线程: 根据 CPU Package 温度实时驱动已启用的主板风扇策略曲线。"""
    load_fan_curves()
    time.sleep(2.0)
    while True:
        with _FAN_CURVE_LOCK:
            active = [(k, [list(p) for p in v["points"]]) for k, v in _FAN_CURVES.items()
                      if v.get("enabled") and k not in _CALIBRATING_FANS]
        if active and HAS_LHM_DIRECT and lhm_direct is not None:
            try:
                st = lhm_direct.get_status()
                temp = (st or {}).get("cpu", {}).get("temp")
                if temp is not None:
                    now = time.time()
                    for fan_name, pts in active:
                        duty = round(_eval_fan_curve(pts, float(temp)), 1)
                        with _FAN_CURVE_LOCK:
                            prev = _FAN_LAST_SENT.get(fan_name)
                        if prev is None or abs(duty - prev[0]) >= 1.0 or (now - prev[1]) >= 6.0:
                            if lhm_direct.set_fan_duty(fan_name, duty):
                                with _FAN_CURVE_LOCK:
                                    _FAN_LAST_SENT[fan_name] = (duty, now)
            except Exception:
                pass
            time.sleep(1.0)
        else:
            time.sleep(1.0)

def detect_system_lang():
    """检测操作系统默认界面语言: 中文返回 'zh', 其余返回 'en'。"""
    try:
        lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        # Windows LANGID 主语言 ID: 0x04 = LANG_CHINESE
        if (lang_id & 0x3FF) == 0x04:
            return "zh"
        if lang_id:
            return "en"
    except Exception:
        pass
    try:
        import locale
        loc = (locale.getdefaultlocale()[0] or "").lower()
        return "zh" if loc.startswith("zh") else "en"
    except Exception:
        return "zh"

def load_lang_config():
    """读取 config.ini 的 [ui] lang 字段; 若首次启动尚未配置, 则按系统默认语言自动初始化并写入。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        lang = cfg.get("ui", "lang", fallback="").strip().lower()
        if lang in ("zh", "en"):
            return lang
    except Exception:
        pass
    detected = detect_system_lang()
    save_lang_config(detected)
    return detected

@_config_write
def save_lang_config(lang):
    """写入 config.ini 的 [ui] lang 字段 ('zh' 或 'en')。"""
    try:
        lang = (lang or "zh").strip().lower()
        if lang not in ("zh", "en"):
            lang = "zh"
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("ui"):
            cfg.add_section("ui")
        cfg.set("ui", "lang", lang)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
        return lang
    except Exception as e:
        log("保存语言 config.ini 失败: " + str(e))
        return None

@_config_write
def save_theme_config(theme):
    """写入 config.ini 的 [ui] theme 字段 (原子替换: 先写 .tmp 再 rename)。
    同时保留已有的 [lighting] 段, 不破坏灯光设置。"""
    try:
        theme = (theme or "light").strip().lower()
        if theme not in ("light", "dark", "material", "te", "fluent", "endfield"):
            theme = "light"
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("ui"):
            cfg.add_section("ui")
        cfg.set("ui", "theme", theme)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
        return theme
    except Exception as e:
        log("保存主题 config.ini 失败: " + str(e))
        return None

# ============================================================
#  各模式动画倍速持久化 (滑杆值 0.2~2.0, 默认 0.5)
#  保存到 config.ini [lighting] 段 speed_<mode> 键; 下次启动 / 页面刷新 /
#  切换回该模式时自动加载, 实现「每个模式记住各自独立的速度」。
# ============================================================
MODE_SPEED_KEYS = {
    "Static": "speed_static",
    "Breathing": "speed_breathing",
    "Flashing": "speed_flashing",
    "Spectrum Cycle": "speed_spectrum",
    "Rainbow": "speed_rainbow",
}
MODE_SPEEDS = {m: 0.5 for m in MODE_SPEED_KEYS}

def load_mode_speeds():
    """读取 config.ini [lighting] 中各模式的 speed_<mode> 倍速; 缺省/越界回退 0.5。"""
    out = {m: 0.5 for m in MODE_SPEED_KEYS}
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if cfg.has_section("lighting"):
            for m, key in MODE_SPEED_KEYS.items():
                if cfg.has_option("lighting", key):
                    try:
                        v = float(cfg.get("lighting", key))
                        out[m] = max(0.1, min(2.0, v))
                    except ValueError:
                        pass
    except Exception:
        pass
    return out

@_config_write
def save_mode_speed(mode, speed):
    """写入单个模式的 speed_<mode> 倍速到 config.ini [lighting] (原子替换, 保留其它段)。"""
    key = MODE_SPEED_KEYS.get(mode)
    if not key:
        return
    try:
        v = max(0.1, min(2.0, float(speed)))
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("lighting"):
            cfg.add_section("lighting")
        cfg.set("lighting", key, "%.2f" % v)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
    except Exception as e:
        log("保存模式倍速失败: " + str(e))

# 启动时加载各模式倍速 (config.ini 不存在则用默认 0.5)
MODE_SPEEDS = load_mode_speeds()

# ============================================================
#  鼠标控灯通道: config.ini [lighting] mouse_realtime (yes/no, 默认 yes)
#  yes = 实时逐帧(用固件 Static 当直接通道, 与主板/内存/键盘同一套颜色算法)
#  no  = 退回「固件动画」通道(呼吸/循环交给设备固件自己跑, 颜色无法跨设备同步)
# ============================================================
def load_mouse_realtime():
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        v = cfg.get("lighting", "mouse_realtime",
                    fallback=cfg.get("lighting", "mouse_direct", fallback="yes"))
        return v.strip().lower() not in ("no", "false", "0", "off", "firmware")
    except Exception:
        return True

MOUSE_RT = load_mouse_realtime()

# ============================================================
#  开机自启动: config.ini [app] autostart (yes/no) 为 UI 持久化设置,
#  真正的系统自启动走 HKCU\...\Run 注册表键 (当前用户登录时静默启动,
#  无需管理员, 可干净增删). 启动项指向现成的 start_rgb.ps1 启动器.
# ============================================================
AUTOSTART_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_REG_VALUE = "WebRGB"

def load_autostart_config():
    """读取 config.ini [app] autostart 字段; 默认 'no'。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        v = cfg.get("app", "autostart", fallback="no").strip().lower()
        return v in ("yes", "true", "1", "on")
    except Exception:
        return False

@_config_write
def save_autostart_config(enabled):
    """写入 config.ini [app] autostart (yes/no), 保留其它段。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("app"):
            cfg.add_section("app")
        cfg.set("app", "autostart", "yes" if enabled else "no")
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        _atomic_write_config(tmp, CONFIG_PATH)
        return True
    except Exception as e:
        log("保存 autostart config.ini 失败: " + str(e))
        return False

def _autostart_command():
    """注册表启动项要执行的命令: 静默运行 start_rgb.ps1 (启动 OpenRGB + 桥接 + 打开浏览器)。"""
    ps1 = os.path.join(HERE, "start_rgb.ps1")
    return 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"'.format(ps1)

def is_registry_autostart():
    """HKCU Run 中是否已存在 WebRGB 启动项。"""
    if not HAS_WINREG:
        return False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_SUBKEY)
        try:
            winreg.QueryValueEx(key, AUTOSTART_REG_VALUE)
            return True
        except FileNotFoundError:
            return False
        finally:
            winreg.CloseKey(key)
    except Exception:
        return False

def add_registry_autostart():
    """加入系统自启动 (已存在则跳过, 幂等)。"""
    if not HAS_WINREG:
        return False, "当前平台不支持注册表自启动 (非 Windows)"
    try:
        if is_registry_autostart():
            return True, "已存在, 无需重复添加"
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_SUBKEY, 0,
                             winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, AUTOSTART_REG_VALUE, 0, winreg.REG_SZ, _autostart_command())
        winreg.CloseKey(key)
        return True, "已加入系统自启动"
    except Exception as e:
        return False, "添加失败: " + str(e)

def remove_registry_autostart():
    """从系统自启动移除 (不存在则跳过, 幂等)。"""
    if not HAS_WINREG:
        return False, "当前平台不支持注册表自启动 (非 Windows)"
    try:
        if not is_registry_autostart():
            return True, "本就未设置自启动, 无需移除"
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_SUBKEY, 0,
                             winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, AUTOSTART_REG_VALUE)
        winreg.CloseKey(key)
        return True, "已从系统自启动移除"
    except Exception as e:
        return False, "移除失败: " + str(e)

def apply_autostart(enabled):
    """统一入口: 写 config.ini 并让注册表状态与 enabled 一致。"""
    save_autostart_config(bool(enabled))
    if enabled:
        ok, msg = add_registry_autostart()
    else:
        ok, msg = remove_registry_autostart()
    return ok, msg


def load_hide_console_config():
    """读取 config.ini [app] hide_console 字段; 默认 'yes' (True)。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        v = cfg.get("app", "hide_console", fallback="yes").strip().lower()
        return v not in ("no", "false", "0", "off")
    except Exception:
        return True


@_config_write
def save_hide_console_config(enabled):
    """写入 config.ini [app] hide_console (yes/no), 保留其它段。"""
    try:
        cfg = configparser.ConfigParser()
        if os.path.exists(CONFIG_PATH):
            cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("app"):
            cfg.add_section("app")
        cfg.set("app", "hide_console", "yes" if enabled else "no")
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            cfg.write(f)
        return True
    except Exception as e:
        log("保存 hide_console config.ini 失败: " + str(e))
        return False

def _normalize_targets(targets):
    """把 targets 归一化为合法列表。

    兼容三种输入:
      - 列表:  ['mb','dram','keyboard']
      - 逗号串: 'mb,dram,keyboard'
      - 单值字符串: 'keyboard' 或 'all'
    空输入回退 ["all"]。杜绝把字符串当可迭代对象逐字符拆开
    (此前 _serialize_targets('keyboard') -> 'k,e,y,b,o,a,r,d' 污染 config.ini, 导致启动恢复找不到目标)。
    """
    if not targets:
        return ["all"]
    if isinstance(targets, str):
        targets = [t.strip() for t in targets.split(",") if t.strip()]
    elif not isinstance(targets, (list, tuple, set)):
        targets = [targets]
    return [t for t in targets if t] or ["all"]


def _serialize_targets(targets):
    """targets 列表/字符串 -> 配置字符串 ('all' 或 'mb,dram,keyboard')"""
    targets = _normalize_targets(targets)
    if "all" in targets:
        return "all"
    return ",".join(t for t in targets if t and t != "all") or "all"

# Light Flow 的 color1/color2 单独由 /api/frame 上报; 用值变化做节流, 避免每 100ms 写一次磁盘
_last_saved_flow = None

# ---- 高频帧常驻 client 单例 ----
# 流光/动画每 ~100ms 一帧。若每帧都 OpenRGBClient()+update() 全量重扫设备, 握手耗时
# 常逼近甚至超过前端 6s 超时 -> 前端 AbortError 报 "请求超时/服务无响应"。这里复用一条
# 长连接, 仅在检测到连接失效时才重建, 把单帧握手成本降到接近 0。
_frame_client = None
_frame_client_lock = threading.Lock()
_frame_client_epoch = 0  # 每次进入新动画模式时 +1, 强制重建(避免沿用旧模式残留状态)

# /api/apply 串行锁: 即使前端并发提交(拖色时旧代码会狂发), 后端也串行执行 apply,
# 绝不同时握多个 SDK 连接 —— 这是并发握手导致 SDK 抖动的最后一道防线。
_apply_lock = threading.Lock()


def _get_frame_client():
    """复用常驻帧 client; 失效或跨模式时重建。返回 client 或 None(临时不可用)。

    注意: 不做每帧 update() 探测 —— 那会重新引入全量设备重扫成本。Direct 模式下
    设备列表不变, 仅在首次建连时 update() 一次。运行期连接失效由写操作抛
    OpenRGBDisconnected 触发 _invalidate_frame_client() 重建。

    建连用更短的握手超时(0.8s): 帧场景不容忍长握手, SDK 瞬时不可用时快速失败走冷却。
    """
    global _frame_client, _frame_client_epoch
    with _frame_client_lock:
        if _frame_client is None:
            try:
                old_to = _get_sock_timeout()
                try:
                    _set_sock_timeout(0.8)
                    _frame_client = OpenRGBClient(address=ORGB_HOST, port=ORGB_PORT, name="web_rgb_frame")
                finally:
                    _set_sock_timeout(old_to)
                _frame_client.update()
            except Exception:
                _frame_client = None
        return _frame_client


def _invalidate_frame_client():
    """动画模式切换 / 停止时调用: 释放长连接, 下次请求重建。"""
    global _frame_client, _frame_client_epoch
    with _frame_client_lock:
        if _frame_client is not None:
            try:
                _frame_client.disconnect()
            except Exception:
                pass
            _frame_client = None
        _frame_client_epoch += 1


# ---- SDK 不可用冷却期 ----
# 当 OpenRGB 后端未运行/握手持续失败时, 若每 100ms 帧都去尝试 3s 握手, 会持续占满
# 响应并让用户看到"请求失败"。这里在连续失败达到阈值后进入冷却(暂停重试几秒),
# 冷却期内帧直接降级跳过, 不阻塞前端, 也不浪费握手等待。
_frame_fail_streak = 0
_frame_cooldown_until = 0.0
_FRAME_FAIL_THRESHOLD = 3      # 连续失败 3 次后进入冷却
_FRAME_COOLDOWN_SEC = 3.0      # 冷却时长


def _frame_sdk_unavailable():
    """标记一次 SDK 不可用, 返回(True, 剩余冷却秒)表示当前应直接跳过(冷却中)。"""
    global _frame_fail_streak, _frame_cooldown_until
    now = time.time()
    if now < _frame_cooldown_until:
        return True, round(_frame_cooldown_until - now, 1)
    _frame_fail_streak += 1
    if _frame_fail_streak >= _FRAME_FAIL_THRESHOLD:
        _frame_cooldown_until = now + _FRAME_COOLDOWN_SEC
        _frame_fail_streak = 0
        return True, _FRAME_COOLDOWN_SEC
    return False, 0.0


def _frame_sdk_ok():
    """成功完成一帧: 清除失败计数与冷却。"""
    global _frame_fail_streak, _frame_cooldown_until
    _frame_fail_streak = 0
    _frame_cooldown_until = 0.0

# 受控设备类型: 主板(含灯带) / 内存 / 显卡 / 鼠标
# 2026-11-03: OpenRGB 1.1 起支持 Logitech PRO 2 LIGHTSPEED (DeviceType.MOUSE, 单 zone "Logo"),
# 纳入统一控灯链路 (与主板/显卡同为 Direct 设备, 单 zone 写色)。
CONTROL_TYPES = (utils.DeviceType.MOTHERBOARD, utils.DeviceType.DRAM,
                 utils.DeviceType.GPU, utils.DeviceType.MOUSE)

# GPU 风扇满转估算 RPM (用于无 Control% 传感器时由 fan_rpm 反算转速百分比).
# RTX 5090 D / 公版及七彩虹非公风扇满转约 3000 RPM, 与 GPU 标签转速图表纵轴 (0-3000) 一致.
GPU_FAN_MAX_RPM = 3000

# 由网页端 JS 动画引擎逐帧驱动的"带色动画"模式 (Direct 模拟)
# 注: spectrum cycle 不依赖主板固件预设, 由代码 Direct 逐帧下发 RGB 实现跨品牌统一光谱循环
ANIMATED_MODES = ("breathing", "flashing", "chase fade", "chase", "light flow", "spectrum cycle")

# 最近一次 /api/apply 施加的模式与作用范围 (供 /api/devices 回传「WebRGB 实际施加模式」,
# 用于前端设备状态卡片准确标注, 而非显示 OpenRGB 固件内部模式名如 "Direct")
_LAST_APPLY = {"mode": None, "targets": []}

# 光谱循环: 键盘 hue 相对主机的相位偏移 (0..1, 即色相圈比例; 0=完全同步, 0.5=错开半圈)。
# 纯代码计算, 经 VIA 实时通道下发全局 hue, 不使用 VIA 固件 Rainbow 预设。
# 说明: 本键盘实时通道仅暴露全局 hue (solid_color 模式), 无法逐键铺设彩虹渐变条;
#       若需键盘自身彩虹条须走 color_map + 特定固件效果 (本质属于"用预设"), 故此处采用整机同步方案。
KB_SPECTRUM_PHASE = 0.0

# 流光: 键盘相对主机的相位偏移 (0..1, 与光谱同义; 0=完全同步, 0.5=错开半圈)。
# 键盘颜色 = c1↔c2 之间按正弦波随时间往返流动 (纯 Direct 全局 hue 下发, 通用所有 VIA 键盘),
# 不依赖任何固件专属渐变效果, 端点色 c1/c2 由程序控制 (与主板/内存同一组色)。
KB_FLOW_PHASE = 0.0


_CONSOLE_HWND_CACHE = set()


def _collect_console_hwnds():
    """收集当前服务自身及 OpenRGB.exe 关联的命令行窗口句柄 (仅 Windows)。"""
    if os.name != "nt":
        return []
    k32 = ctypes.windll.kernel32
    u32 = ctypes.windll.user32
    own = k32.GetConsoleWindow()
    if own:
        _CONSOLE_HWND_CACHE.add(own)
    else:
        # pythonw 无控制台: 尝试临时附加到 OpenRGB.exe 进程以定位其宿主的 cmd/powershell 窗口
        try:
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq OpenRGB.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=3, creationflags=no_win,
            )
            for line in (out.stdout or "").splitlines():
                parts = [p.strip().strip('"') for p in line.split(",")]
                if len(parts) >= 2 and parts[1].isdigit():
                    pid = int(parts[1])
                    if k32.AttachConsole(pid):
                        try:
                            hwnd = k32.GetConsoleWindow()
                            if hwnd:
                                _CONSOLE_HWND_CACHE.add(hwnd)
                        finally:
                            k32.FreeConsole()
        except Exception:
            pass
    valid = [h for h in list(_CONSOLE_HWND_CACHE) if u32.IsWindow(h)]
    _CONSOLE_HWND_CACHE.clear()
    _CONSOLE_HWND_CACHE.update(valid)
    return valid


def apply_hide_console(hide):
    """立即隐藏(hide=True)或显示(hide=False)命令行日志窗口。"""
    if os.name != "nt":
        return
    try:
        u32 = ctypes.windll.user32
        cmd = 0 if hide else 5  # SW_HIDE = 0, SW_SHOW = 5
        for hwnd in _collect_console_hwnds():
            u32.ShowWindow(hwnd, cmd)
    except Exception:
        pass


def _hide_console_window():
    """Windows 下按 config.ini [app] hide_console (默认 yes) 隐藏控制台窗口。"""
    if os.environ.get("RGB_DEBUG") == "1":
        return
    if load_hide_console_config():
        apply_hide_console(True)


def get_client():
    """每次请求新建一个 SDK 客户端, 用完即断, 避免长连接状态不一致。

    稳定性加固: 用 socket 默认超时包住构造过程, 并捕获握手期超时/断开,
    统一抛成可读的 RuntimeError。这样 /api/devices、/api/apply、/api/frame
    在 OpenRGB SDK 偶发握手超时时不会直接把整个请求拖成 'timed out' 红字,
    而由调用方(见 with_client 的重试)兜底恢复。
    """
    import socket as _sock
    old_to = _sock.getdefaulttimeout()
    try:
        _sock.setdefaulttimeout(3.0)  # 单次握手最多等 3s, 避免无限阻塞
        return OpenRGBClient(address=ORGB_HOST, port=ORGB_PORT, name="web_rgb_control")
    except Exception as e:
        # pyopenrgb 握手超时会被它内部 catch 后降级 protocol=0 再继续, 但真正发数据时
        # 才抛 OpenRGBDisconnected; 这里把构造期明显的连接错误也归一化
        raise RuntimeError("OpenRGB SDK 连接失败: %s" % e)
    finally:
        _sock.setdefaulttimeout(old_to)


def color_from_hex(h):
    h = (h or "#000000").lstrip("#")
    if len(h) != 6:
        h = "000000"
    return utils.RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rgb_to_hex(rgb):
    """(r,g,b) -> '#rrggbb' 字符串。"""
    return "#%02X%02X%02X" % (int(rgb[0]) & 255, int(rgb[1]) & 255, int(rgb[2]) & 255)


def _hex_to_rgb_tuple(h):
    """'#rrggbb' -> (r,g,b) 元组(0..255)。非法值回退黑色。"""
    h = (h or "#000000").lstrip("#")
    if len(h) != 6:
        h = "000000"
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _write_device_color(dev, col, fast=True):
    """按设备类型选择稳定的写入方式:
    - 内存(ENE SMBus): 设备级全 LED 写(单次 APPLY, 多次切换不丢 DIMM4)
    - 主板(Aura HID): zone 级写(41 LED 的设备级包会被服务器拒绝/全黑)
    """
    if dev.type == utils.DeviceType.DRAM:
        dev._set_device_color(col, fast=fast)
    else:
        for z in dev.zones:
            z.set_color(col, fast=fast)


def _gloss_dark_gray_colors(n):
    """带光泽感的深灰渐变: 深灰基色 + 中间一道镜面高光带 (Off 模式的视觉效果)。"""
    out = []
    for i in range(n):
        pos = i / n
        base = 22 + 22 * pos  # 22~44 深灰
        g = math.exp(-((pos - 0.5) ** 2) / (2 * 0.18 ** 2))
        v = int(min(255, base + 50 * g))
        out.append(utils.RGBColor(v, v, v))
    return out


def _write_gloss_dark_gray(dev):
    """写带光泽感的深灰渐变 (Off 模式用 Direct 模拟, 而非纯黑)。"""
    if dev.type == utils.DeviceType.DRAM:
        n = len(dev.leds)
        if n:
            dev.set_colors(_gloss_dark_gray_colors(n), fast=True)
    else:
        for z in dev.zones:
            nz = len(getattr(z, "leds", []) or [])
            if nz > 0:
                try:
                    z.set_colors(_gloss_dark_gray_colors(nz), fast=True)
                except Exception:
                    pass


def _direct_mode(dev):
    """返回设备的 Direct 模式对象(若支持), 否则 None。"""
    return next((m for m in dev.modes if m.name.lower() == "direct"), None)


def _active_mode_obj(dev):
    """取设备当前激活的 Mode 对象。

    openrgb-python 中 `dev.active_mode` 是 `dev.modes` 的数组下标 (如 Direct 在下标 0,
    而 Off 的 value=0 —— 若按 m.value==av 匹配会把 Direct 误判成 Off, 导致每帧重设 Direct
    引发主板 Aura 灯带与内存异常闪烁)。
    """
    av = getattr(dev, "active_mode", None)
    if av is None:
        return None
    if hasattr(av, "name"):
        return av
    modes = getattr(dev, "modes", None) or []
    try:
        idx = int(av)
        if 0 <= idx < len(modes):
            return modes[idx]
    except Exception:
        pass
    try:
        for m in modes:
            if getattr(m, "value", None) == av:
                return m
    except Exception:
        pass
    return None


def _is_in_direct_mode(dev):
    """判断设备当前是否已在 Direct 模式。active_mode 是 mode 的 value, 必须按 value 映射回
    模式对象再比名字, 不能拿它当下标, 也不能 `active_mode != dm`(int vs Mode 恒真 →
    每帧重设模式 → Aura 固件重启 → 周期熄灭)。"""
    act = _active_mode_obj(dev)
    if act is not None:
        return (getattr(act, "name", "") or "").lower() == "direct"
    return False


# ==================== 鼠标类设备: Direct 主路 + 固件兜底 双写 ====================
# 背景(2026-11-03 实测, OpenRGB 1.1 / PRO 2 LIGHTSPEED, Logitech HID++ 2.0):
#   OpenRGB 日志显示该固件只挂了 4 个效果块 —— Off 0x0000 / Static 0x0001 / Breathing 0x000A
#   / Spectrum Cycle 0x0003, 且 extCaps=0x0000, **没有 Direct 效果块**; OpenRGB 枚举出的
#   "Direct" 走的是 SetSoftwareControl + SetClusterLedColor(与 G HUB 同一通道), 硬件是否
#   真的采纳完全取决于固件, 单靠一条链路赌不起(此前只走固件效果, 导致「关闭无效」等偏差)。
#
# 因此改为**双写**(同一帧色两条通道都发, 谁生效画面都对):
#   ① Direct 逐帧写色(设备级 UPDATELEDS, ≤33Hz) —— Direct 被采纳时动画最顺、最接近真实直连
#   ② 固件 Static 同步色(≤8Hz)                    —— Direct 不被采纳时由固件渲染兜底
# 关闭(Off)不再下发固件 Off 效果: 该模式 value=0xFF, 实测空转(灯不变), 改为两条通道都写
# 纯黑 [0,0,0] —— 固件 Static 全黑即真正熄灭, 不依赖 Direct 是否生效。
#
# config.ini [lighting] mouse_direct = no 可整体退回旧的「纯固件效果」通道(仅调试用)。
_MOUSE_FW_LOCK = threading.Lock()
_MOUSE_FW_STATE = {}             # dev.name -> (key, ts)
_MOUSE_FW_MIN_INTERVAL = 0.04    # 同设备两次"变色"固件写的最小间隔(秒), 保护无线 HID++ 链路
_MOUSE_FW_STATIC_TTL = 2.0       # 静态色 key 相同也允许 2s 后重发(用于从外部改动中恢复)
_MOUSE_FW_ANIM_TTL = 3600.0      # 动画 key 相同则长时间不重发(避免打断固件动画)
# dev.name -> (rgb 或 None, 效果名)。本进程最后一次**真正下发**的固件效果与颜色。
# 用于 /api/devices 回传 —— pyopenrgb 的 dev.modes / dev.active_mode 是连接时的本地快照,
# 之后不再刷新, 直接读会一直返回启动瞬间的状态(色点与模式名永久滞后), 不可作为真值。
_MOUSE_FW_LAST = {}


def _fw_mode(dev, name):
    """按名字取固件模式对象(大小写无关), 无则 None。
    支持常见别名: 不同品牌对同类效果叫法不同(Razer "Static Color"、Corsair "Static Color"、
    OpenRGB 通用 "Direct"/"Custom" 等), 逐个尝试别名表直到命中。"""
    n = (name or "").lower()
    aliases = {
        "static":         ("static", "static color", "fixed", "solid color", "custom", "direct"),
        "breathing":      ("breathing", "breath", "pulse", "fade", "color pulse"),
        "spectrum cycle": ("spectrum cycle", "spectrum", "rainbow", "rainbow wave", "cycle", "color cycle"),
        "off":            ("off", "disabled", "lights off"),
    }
    for cand in aliases.get(n, (n,)):
        m = next((mm for mm in dev.modes if (mm.name or "").lower() == cand), None)
        if m is not None:
            return m
    return None


def _fw_speed_pct(mode, speed, scale=50.0):
    """前端 speed(倍率, 1.0≈常速) -> 固件 speed 档位。设备无该参数时返回 None。"""
    mx = getattr(mode, "speed_max", None)
    if not mx:
        return None
    try:
        v = int(round(scale * float(speed if speed else 1.0)))
    except Exception:
        v = int(scale)
    return max(10, min(int(mx), v))


def _mouse_fw_reset_state():
    """清空去重/限频缓存 —— 用户主动 apply 时强制重新下发, 防止设备重连/外部改动后被误判为"已写过"。"""
    with _MOUSE_FW_LOCK:
        _MOUSE_FW_STATE.clear()
    with _MOUSE_RT_LOCK:
        _MOUSE_RT_STATE.clear()


def _mouse_fw_send(dev, key, mode, ttl, rgb=None):
    """去重 + 限频后下发固件模式。key 相同且未过 ttl 则跳过(逐帧调用同一效果时只写一次)。
    rgb 非空时记入 _MOUSE_FW_LAST, 供 /api/devices 回传真实下发的颜色(设备缓存不可信)。"""
    now = time.time()
    with _MOUSE_FW_LOCK:
        prev = _MOUSE_FW_STATE.get(dev.name)
        if prev is not None:
            if prev[0] == key and (now - prev[1]) < ttl:
                return False
            # 颜色变了但距上次过近: 丢弃本帧(下一帧会带更新色, 单 LED 无视觉损失)
            if prev[0] != key and (now - prev[1]) < _MOUSE_FW_MIN_INTERVAL:
                return False
        _MOUSE_FW_STATE[dev.name] = (key, now)
    dev.set_mode(mode)
    _MOUSE_FW_LAST[dev.name] = (tuple(rgb) if rgb else None, mode.name)
    return True


def _mouse_direct_write(dev, rgb):
    """设备级写色(RGBCONTROLLER_UPDATELEDS) —— 给"没有可写色 Static 效果"的设备兜底。

    只对真正支持 Direct 的设备有效(有线鼠标通常是)。罗技无线 HID++ 的 Direct 不收颜色
    (见上方模式表说明), 所以它永远走固件 Static 分支, 不会到这里。
    """
    c = utils.RGBColor(*rgb)
    n = len(getattr(dev, "leds", []) or [])
    if n > 0:
        dev.set_colors([c] * n, fast=True)
        return
    for z in getattr(dev, "zones", []) or []:
        try:
            z.set_color(c, fast=True)
        except Exception:
            pass


def _mouse_fw_static(dev, col):
    """写一个静态色 —— 静态/屏幕同步/音乐同步/关闭 的统一落点(关闭即写纯黑, 实测能灭灯)。

    两条路按设备能力自动选:
      ① 有「可写色的静态效果」(MODE_SPECIFIC, 如罗技 Static / 各品牌 Static Color)
         -> 固件效果写色, 这是罗技无线唯一有效的通路;
      ② 没有这样的效果(例如只暴露 Direct/Custom 的有线鼠标)
         -> 退回设备级 Direct 写色, 让其它品牌也能用。
    """
    rgb = (int(col[0]) & 255, int(col[1]) & 255, int(col[2]) & 255)
    fm = _fw_mode(dev, "static") or _fw_mode(dev, "breathing")
    writable = (fm is not None and
                getattr(fm, "color_mode", None) == utils.ModeColors.MODE_SPECIFIC)
    if writable:
        fm.colors = [utils.RGBColor(*rgb)]
        _mouse_fw_send(dev, "static:%d,%d,%d" % rgb, fm, _MOUSE_FW_STATIC_TTL, rgb=rgb)
        return "Static"
    dm = _direct_mode(dev)
    if dm is not None:
        dm.colors = None            # PER_LED 模式的 colors 必须为空, 否则 pack 校验失败发不出去
        if not _is_in_direct_mode(dev):
            dev.set_mode(dm)
        _mouse_direct_write(dev, rgb)
        _MOUSE_FW_LAST[dev.name] = (rgb, "Direct")
        return "Direct"
    if fm is not None:              # 最后兜底: 有静态效果但不可写色, 仍尽力试一次
        fm.colors = [utils.RGBColor(*rgb)]
        _mouse_fw_send(dev, "static:%d,%d,%d" % rgb, fm, _MOUSE_FW_STATIC_TTL, rgb=rgb)
        return "Static"
    raise ValueError("%s: 无可用静态色通道" % dev.name)


def apply_mouse_fw(dev, mode_name, col, speed=1.0, force=False):
    """鼠标固件效果通道(见上方说明)。返回实际下发的固件效果名。

    模式映射(单 LED 设备, 无法表现逐 LED 空间特效, 统一降级到最接近的固件效果):
        关闭        -> Off(固件)
        静态        -> Static + 颜色
        呼吸/流光   -> Breathing + 颜色(c1), speed 按时速换算
        循环/彩虹   -> Spectrum Cycle(单 LED 看不出逐灯彩虹, 用循环近似) + speed
        屏幕/音乐同步 -> Static + 逐次刷色(2.5Hz / 10Hz, 由上层控制节奏)
    """
    m = (mode_name or "").lower()
    rgb = (int(col[0]), int(col[1]), int(col[2]))
    if force:
        with _MOUSE_FW_LOCK:
            _MOUSE_FW_STATE.pop(dev.name, None)

    if m == "off":
        # 固件 Off 效果(value=0xFF)实测空转 —— 只切模式、灯不变, 故关闭统一写固件 Static 纯黑。
        return _mouse_fw_static(dev, (0, 0, 0))

    if m in ("spectrum cycle", "rainbow"):
        fm = _fw_mode(dev, "spectrum cycle") or _fw_mode(dev, "spectrum")
        if fm is not None:
            pct = _fw_speed_pct(fm, speed)
            if pct is not None:
                fm.speed = pct
            _mouse_fw_send(dev, "spectrum:%s" % pct, fm, _MOUSE_FW_ANIM_TTL, rgb=None)
            return "Spectrum Cycle"
        return _mouse_fw_static(dev, rgb)

    if m in ("breathing", "light flow"):
        fm = _fw_mode(dev, "breathing")
        if fm is not None:
            fm.colors = [utils.RGBColor(*rgb)]
            pct = _fw_speed_pct(fm, speed)
            if pct is not None:
                fm.speed = pct
            if getattr(fm, "brightness_max", None):
                fm.brightness = int(fm.brightness_max)
            _mouse_fw_send(dev, "breath:%d,%d,%d:%s" % (rgb[0], rgb[1], rgb[2], pct), fm,
                           _MOUSE_FW_ANIM_TTL, rgb=rgb)
            return "Breathing"
        return _mouse_fw_static(dev, rgb)

    # 静态 / 屏幕同步 / 音乐同步 / 其它未知 -> 固件静态色
    return _mouse_fw_static(dev, rgb)


# ---- 鼠标实时通道: 把固件 Static 当"直接写色"用 ----
# 实测(2026-11-03, PRO 2 LIGHTSPEED / HID++ 0x8071)模式表:
#     Direct          value=0    flags=0x20   <- 只有 HAS_PER_LED_COLOR
#     Off             value=255  flags=0x00
#     Static          value=1    flags=0x40   <- 有 HAS_MODE_SPECIFIC_COLOR
#     Breathing       value=2    flags=0x51
#     Spectrum Cycle  value=3    flags=0x11
# Direct 虽被 OpenRGB 枚举出来, 但 flags 里没有 HAS_MODE_SPECIFIC_COLOR —— 主机写进去的
# 颜色硬件不采纳: set_colors 返回成功、SDK 读回也"正确"、灯纹丝不动。
# 对照实验(Static 红 8s -> Direct 青 6s -> Direct 紫 6s -> Static 绿 6s)实测结果为
# 「红->红->红->绿」: Direct 段零反应, Static 段立刻生效, 结论明确, 不是通道调用问题。
#
# 所以这里把"逐帧写色"落在 Static 上: 每帧只发 SetEffect(Static)+颜色, 颜色由主机算,
# 与主板/内存/键盘共用同一套算法 —— 视觉上与 Direct 逐帧等效, 跨设备完全同步。
# 实测 12Hz 连续写 20s: 241 帧 0 失败, 接收器不掉配对。
_MOUSE_RT_LOCK = threading.Lock()
_MOUSE_RT_STATE = {}                 # dev.name -> {"ts": 上次写时间, "col": 最近下发色}
_MOUSE_RT_MIN_INTERVAL = 0.055       # ~18Hz 上限(实测有效速率 12-15Hz), 保护无线 HID++ 链路
_MOUSE_RT_SAME_TTL = 2.0             # 同色维持超过 2s 允许重发一次(用于从外部改动中恢复)


def _rgb3(col):
    """颜色入参归一化 -> (r, g, b)。兼容 RGBColor 对象与普通元组(帧路径两种都有)。"""
    r = getattr(col, "red", None)
    if r is not None:
        return (int(r) & 255, int(getattr(col, "green", 0)) & 255, int(getattr(col, "blue", 0)) & 255)
    return (int(col[0]) & 255, int(col[1]) & 255, int(col[2]) & 255)


def _mouse_rt_state(dev):
    with _MOUSE_RT_LOCK:
        st = _MOUSE_RT_STATE.get(dev.name)
        if st is None:
            st = {"ts": 0.0, "col": None}
            _MOUSE_RT_STATE[dev.name] = st
        return st


def mouse_frame(dev, rgb):
    """动画类模式的逐帧入口: 限频把颜色写进固件 Static(实时通道)。

    MOUSE_RT=no 时直接返回 —— 那种配置下动画由固件效果(Breathing/Spectrum Cycle)自跑,
    逐帧写 Static 反而会打断固件动画。
    """
    if not MOUSE_RT:
        return
    rgb = _rgb3(rgb)
    now = time.time()
    st = _mouse_rt_state(dev)
    if rgb == st["col"] and (now - st["ts"]) < _MOUSE_RT_SAME_TTL:
        return
    if (now - st["ts"]) < _MOUSE_RT_MIN_INTERVAL:
        return
    st["ts"] = now                  # 先记账: 写失败也不会变成每帧重试打爆链路
    st["col"] = rgb
    try:
        _mouse_fw_static(dev, rgb)
    except Exception:
        pass


def apply_mouse(dev, mode_name, col, speed=1.0, force=False):
    """鼠标统一入口(/api/apply 一次性设置)。返回实际使用的通道名。

    MOUSE_RT=yes(默认): 所有模式统一写固件 Static —— 关闭写纯黑, 其余写起始色,
    后续由前端帧循环 / 后端 worker 逐帧接管, 与其它设备用同一套颜色算法。
    MOUSE_RT=no: 退回固件效果通道(呼吸/循环交给设备固件自己跑)。
    """
    if not MOUSE_RT:
        return apply_mouse_fw(dev, mode_name, col, speed, force=force)
    rgb = _rgb3(col)
    if (mode_name or "").lower() == "off":
        rgb = (0, 0, 0)
    if force:
        with _MOUSE_FW_LOCK:
            _MOUSE_FW_STATE.pop(dev.name, None)
        with _MOUSE_RT_LOCK:
            _MOUSE_RT_STATE.pop(dev.name, None)
    _mouse_fw_static(dev, rgb)
    st = _mouse_rt_state(dev)
    st["ts"] = time.time()
    st["col"] = rgb
    return "Static"


def mouse_frame_targets(client, targets, rgb):
    """按 targets 给鼠标写一帧(供各 worker/帧函数统一调用; 无鼠标目标时直接返回)。"""
    if "all" not in targets and "mouse" not in targets:
        return
    for d in target_devices(client, "mouse"):
        try:
            mouse_frame(d, rgb)
        except Exception:
            pass


def apply_to_device(dev, mode_name, col):
    """把某个设备切到指定模式并(按需)上色。

    关键适配: ASUS Aura 主板固件的效果模式(MODE_SPECIFIC: Static/Breathing/
    Flashing/Chase Fade/Chase)颜色写入(SendEffect/SendColor 0x35/0x36 命令)
    在这块 Z690 HERO 上不生效, 只有 Direct 通道(0x40)可靠。因此所有带色模式
    对主板统一用 Direct 模拟(静态=固定色; 动画=网页 JS 逐帧驱动 /api/frame)。
    """
    m = (mode_name or "").lower()
    # 鼠标(PRO 2 LIGHTSPEED 等 HID++ 设备): 该设备的 Direct 模式实测不收主机颜色(flags 缺
    # HAS_MODE_SPECIFIC_COLOR), 而固件 Static 收 —— 统一交给 apply_mouse, 用 Static 当直接通道。
    if dev.type == utils.DeviceType.MOUSE:
        apply_mouse(dev, mode_name, (col.red, col.green, col.blue))
        return
    # 关闭: 优先原生 Off 模式(真正熄灭); 不支持 Off 的设备(如部分技嘉主板根本无 Off 模式)
    # 退回 Direct 写纯黑 [0,0,0]。必须在通用模式查找之前处理 —— 否则无 Off 模式的设备会在
    # 下方 `mode is None` 处提前 raise, 导致 Direct 全黑回退永远走不到 (技嘉主板关灯失效)。
    if m == "off":
        off_mode = next((mm for mm in dev.modes if mm.name.lower() == "off"), None)
        if off_mode is not None:
            dev.set_mode(off_mode)          # 原生 Off: 真关灯(掉电, 最干净)
            return
        dm = _direct_mode(dev)
        if dm is not None:
            if not _is_in_direct_mode(dev):
                dev.set_mode(dm)
            _write_device_color(dev, utils.RGBColor(0, 0, 0))   # 无 Off → Direct 全黑(视觉熄灭)
            return
        return                              # 既无 Off 也无 Direct: 尽力而为, 不抛错
    mode = next((mm for mm in dev.modes if mm.name.lower() == m), None)
    if mode is None:
        raise ValueError("设备 %s 不支持模式 %s" % (dev.name, mode_name))
    # 光谱循环: 纯 Direct 实现 (跨品牌统一), 不调用主板固件预设的 Rainbow/Spectrum 模式。
    # 注: 实际初始化已在 _do_apply_lighting 光谱分支直接走 _direct_mode + _write_device_color,
    #      此处作为兜底, 同样只走 Direct, 杜绝任何预设模式回退。
    if mode_name.lower() == "spectrum cycle":
        dm = _direct_mode(dev)
        if dm is not None:
            if not _is_in_direct_mode(dev):
                dev.set_mode(dm)
            _write_device_color(dev, col)
        return
    cm = mode.color_mode
    if cm == utils.ModeColors.MODE_SPECIFIC:
        # 主板(Z690 HERO)等: 固件效果色写入不生效, 统一 Direct 模拟(切 Direct 模式 + 写色)。
        # 呼吸/闪烁/静态均如此; 动画由前端 /api/frame 逐帧驱动(见 server.py /api/frame)。
        dm = _direct_mode(dev)
        if dm is not None:
            if not _is_in_direct_mode(dev):
                dev.set_mode(dm)
            _write_device_color(dev, col)
        else:
            # 其它 MODE_SPECIFIC 设备(若有)按标准 mode.colors 方式兜底
            mode.colors = [col] * (mode.colors_max or 1)
            dev.set_mode(mode)
    elif cm == utils.ModeColors.PER_LED:
        # DRAM(ENE)/GPU: 动画模式(如 Breathing) 直接切 Direct 避免固件动画与 /api/frame 抢控制权;
        # 静态模式切对应 mode 并写色。
        if m in ANIMATED_MODES:
            dm = _direct_mode(dev)
            if dm is not None:
                if not _is_in_direct_mode(dev):
                    dev.set_mode(dm)
                _write_device_color(dev, col)
                return
        dev.set_mode(mode)
        _write_device_color(dev, col)
    else:
        # NONE / RANDOM(如 Rainbow / Spectrum Cycle / Off): 仅切模式
        dev.set_mode(mode)


def frame_color(mode_name, col, t_ms, speed=1.0):
    """计算动画帧颜色 (Direct 模拟动画)。返回 (r, g, b) 或 None(非动画模式)。

    speed: 动画倍速 (>0)。越大越快, 默认 1.0。
    呼吸基础周期约 6s, 闪烁基础周期约 1.5s, 二者差异明显。
    """
    m = mode_name.lower()
    if m not in ANIMATED_MODES:
        return None
    r, g, b = col
    speed = max(0.1, float(speed or 1.0))
    f = 1.0
    if m == "breathing":
        # 呼吸: 平滑正弦, 基础周期 3s (整体速度较之前 x2; speed=0.5 时周期 6s, 舒缓)。
        # 底部保留 8% 亮度下限并做轻微 gamma 曲线, 避免极低 PWM(1~5) 时显卡/灯带出现色偏杂色。
        raw = (math.sin(t_ms / (3000.0 / speed) * 2 * math.pi) + 1.0) / 2.0
        f = 0.08 + 0.92 * (raw ** 1.3)
    elif m == "flashing":
        # 闪烁: 开关方波, 基础亮/暗各 0.75s(周期 1.5s)。speed=0.5 时周期 3s, 明显慢于呼吸。
        half = 750.0 / speed
        f = 1.0 if (t_ms // half) % 2 == 0 else 0.08
    elif m == "chase":
        f = 1.0 if (t_ms // 150) % 3 == 0 else 0.05                  # 三段追逐
    elif m == "chase fade":
        p = (t_ms // 250) % 3
        f = [1.0, 0.45, 0.1][p]                                     # 渐隐追逐
    elif m == "light flow":
        # 流光: #0070C0(深蓝) → #7030A0(紫) 渐变; 单向 1.4s, 往返全周期 2.8s。
        # 相位偏移 -π/2 使 t=0 从 #0070C0 开始, 中途过渡到 #7030A0 再折返。
        k = (math.sin(t_ms / 2800.0 * 2 * math.pi - math.pi / 2) + 1.0) / 2.0
        c1 = (0x00, 0x70, 0xC0)
        c2 = (0x70, 0x30, 0xA0)
        return (int(c1[0] + (c2[0] - c1[0]) * k),
                int(c1[1] + (c2[1] - c1[1]) * k),
                int(c1[2] + (c2[2] - c1[2]) * k))
    elif m == "spectrum cycle":
        # 光谱循环: 跨品牌统一实现 —— Direct 逐帧下发 RGB, 不再调用主板固件预设。
        # 6s 基础周期 hue 0..360 连续过渡 (S=1, L=0.5), 所有 LED 同色同步变色。
        # speed 缩放时间轴: speed 越大循环越快(周期越短)。
        # 与 index.html 前端 _spectrumColor 用 canvas hsl 解析保持一致。
        hue = ((t_ms * speed) % 6000) / 6000.0
        r, g, b = colorsys.hls_to_rgb(hue, 0.5, 1.0)
        return (int(r * 255), int(g * 255), int(b * 255))
    return (int(r * f), int(g * f), int(b * f))


# ============ 流光: 逐 LED 渐变流动 ============
# 两种指定颜色之间的中间过渡色序列 (默认 #0070C0 → #7030A0, 48 阶; 也接受调用方传入的两色)
def _flow_palette(c1, c2, size=48):
    return [tuple(int(c1[j] + (c2[j] - c1[j]) * i / (size - 1)) for j in range(3))
            for i in range(size)]


def light_flow_colors(n_leds, t_ms, c1=None, c2=None, gloss=False):
    """按每颗 LED 的位置 + 时间分配过渡色, 生成逐 LED 颜色列表 (渐变峰值沿灯带流动)。

    用环形余弦保证整条灯带无硬边: 峰值(接近 c2)随 offset 流动,
    对面点(接近 c1)为谷底, 中间平滑过渡; 走一圈约 2.6s。
    gloss=True 时叠加一道跟随峰值的镜面高光带, 制造光泽感。
    """
    if n_leds <= 0:
        return []
    if c1 is None:
        c1 = (0x00, 0x70, 0xC0)
    if c2 is None:
        c2 = (0x70, 0x30, 0xA0)
    period = 2600.0
    offset = (t_ms % period) / period
    palette = _flow_palette(c1, c2)
    plen = len(palette) - 1
    out = []
    for i in range(n_leds):
        pos = i / n_leds
        k = (math.cos(2 * math.pi * (pos - offset)) + 1.0) / 2.0  # offset 处≈c2, 对面≈c1
        idx = int(round(k * plen))
        r, g, b = palette[idx]
        if gloss:
            # 光泽提亮: 跟随峰值的一道光带 (环形距离, 可跨末端),
            # 通过提高当前颜色的亮度来实现, 不混入白色, 避免双色渐变中间出现白色光带。
            d = abs(pos - offset)
            d = min(d, 1.0 - d)
            w = math.exp(-(d * d) / (2 * 0.10 * 0.10))
            boost = 1.0 + w * 0.55
            r = min(255, int(r * boost))
            g = min(255, int(g * boost))
            b = min(255, int(b * boost))
        out.append(utils.RGBColor(r, g, b))
    return out


def rainbow_colors(n_leds, t_ms, period=4200.0):
    """生成每颗 LED 不同 hue 的彩虹流动色 (纯 Direct 实现): 沿灯带位置把色相 0..1 铺满,
    并随时间整体循环偏移, 形成沿灯带流动的彩虹条。返回 RGBColor 列表, 长度 n_leds。"""
    if n_leds <= 0:
        return []
    offset = (t_ms % period) / period           # 时间相位 (0..1 循环)
    out = []
    for i in range(n_leds):
        hue = (i / n_leds + offset) % 1.0
        r, g, b = colorsys.hls_to_rgb(hue, 0.5, 1.0)
        out.append(utils.RGBColor(int(r * 255), int(g * 255), int(b * 255)))
    return out


def _apply_flow_per_zone(d, t_ms, c1, c2):
    """为设备的每个 LED zone 写入渐变 (4 个 Aura Addressable 接口分别控制).
    4 个接口颜色变化完全一致: 用 LED 数最多的 zone 作参考生成渐变, 所有 zone 复用同一组颜色。
    - 内存(ENE SMBus)必须设备级整机写, zone 级写不亮。
    - 主板(Aura HID)必须逐 zone 写, 设备级包会被服务器拒绝/全黑。
    """
    dm = _direct_mode(d)
    if dm is None:
        raise ValueError("无 Direct 模式")

    # 内存: 设备级整机写 (zone 级写对 ENE SMBus 无效)。
    # 历史做法每帧都 set_mode 以"唤醒锁死", 但实测恰恰是流光抖动/超时的主因:
    # 每帧一次全设备模式命令在高帧率下与 SDK 握手竞争, 易触发 2s 级卡顿。
    # 改为仅在尚未处于 Direct 时发一次(与主板策略一致), 正常帧只写颜色。
    if d.type == utils.DeviceType.DRAM:
        if not _is_in_direct_mode(d):
            d.set_mode(dm)
        n = len(d.leds)
        if n:
            d.set_colors(light_flow_colors(n, t_ms, c1, c2, gloss=True), fast=True)
        return

    # 主板: 只有当前不是 Direct 时才切一次, 避免每帧重设触发 Aura 固件重启→周期熄灭
    if not _is_in_direct_mode(d):
        d.set_mode(dm)
    zones = list(getattr(d, "zones", []) or [])
    # 参考渐变: 取 LED 数最多的 zone (主板上是 10 颗的 Aura Addressable 区;
    # 必须跳过只有 1 颗的 Aura Mainboard, 否则渐变退化成单色)
    ref_n = max((len(getattr(z, "leds", []) or []) for z in zones), default=0)
    if ref_n <= 0:
        n = len(d.leds)
        if n:
            d.set_colors(light_flow_colors(n, t_ms, c1, c2, gloss=True), fast=True)
        return
    ref_colors = light_flow_colors(ref_n, t_ms, c1, c2, gloss=True)
    for z in zones:
        nz = len(getattr(z, "leds", []) or [])
        if nz <= 0:
            continue
        # 同一组参考颜色 (循环复用), 保证 4 个接口颜色变化完全一致
        zc = [ref_colors[i % ref_n] for i in range(nz)]
        try:
            z.set_colors(zc, fast=True)
        except Exception:
            # 个别 zone 不支持独立写, 静默跳过 (由其他 zone 兜底)
            pass


def _apply_rainbow_per_zone(d, t_ms, speed=1.0):
    """Rainbow 模式 (主板/内存): 切 Direct 后逐 LED 写入彩虹流动色 (纯 Direct, 非固件预设)。
    与光谱循环/流光不同: 每颗 LED 独立色相沿位置铺满整圈彩虹并随时间流动。
    speed: 倍速(>0), 越大流动越快(period 越短)。键盘不在此处理 —— VIA 键盘仍走固件 rainbow 预设。"""
    dm = _direct_mode(d)
    if dm is None:
        raise ValueError("无 Direct 模式")
    if not _is_in_direct_mode(d):
        d.set_mode(dm)
    period = 4200.0 / max(0.1, float(speed or 1.0))
    if d.type == utils.DeviceType.DRAM:
        n = len(d.leds)
        if n:
            d.set_colors(rainbow_colors(n, t_ms, period=period), fast=True)
        return
    for z in getattr(d, "zones", []) or []:
        nz = len(getattr(z, "leds", []) or [])
        if nz <= 0:
            continue
        try:
            z.set_colors(rainbow_colors(nz, t_ms, period=period), fast=True)
        except Exception:
            pass


def apply_flow_frame(client, targets, t_ms, c1=None, c2=None):
    """流光帧: 主板/内存切到 Direct 后, 逐 zone 独立写入渐变 (4 个 LED 接口分别控制分别渐变)。
    键盘: VIA 实时通道同步 —— 取流光在峰值相位处的代表色, 整键盘单色随主机流光同节奏过渡,
    不使用 VIA 固件 Rainbow 预设 (纯 Direct 全局 hue 下发)。"""
    applied, skipped = [], []
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    want_kb = "all" in targets or "keyboard" in targets
    if want_mb:
        for d in target_devices(client, "mb"):
            try:
                _apply_flow_per_zone(d, t_ms, c1, c2)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_dram:
        for d in target_devices(client, "dram"):
            try:
                _apply_flow_per_zone(d, t_ms, c1, c2)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_gpu:
        for d in target_devices(client, "gpu"):
            try:
                _apply_flow_per_zone(d, t_ms, c1, c2)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_mouse:
        # 鼠标单 LED 无法表现空间流动 -> 取 c1↔c2 正弦往返的当前代表色(与键盘同一相位),
        # 走实时逐帧通道写 Static 色, 整机颜色一起流动。
        for d in target_devices(client, "mouse"):
            try:
                _mc1 = c1 or (0x00, 0x70, 0xC0)
                _mc2 = c2 or (0x70, 0x30, 0xA0)
                _mk = (math.sin(2 * math.pi * ((t_ms / 2600.0) % 1.0) - math.pi / 2) + 1.0) / 2.0
                mouse_frame(d, (int(_mc1[0] + (_mc2[0] - _mc1[0]) * _mk),
                                int(_mc1[1] + (_mc2[1] - _mc1[1]) * _mk),
                                int(_mc1[2] + (_mc2[2] - _mc1[2]) * _mk)))
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_kb:
        try:
            # 键盘: 纯 Direct 全局 hue 下发 (solid_color 通道), 通用所有 VIA 键盘。
            # 颜色 = c1↔c2 之间按正弦波随时间往返流动, 端点色由程序控制 (与主板/内存同一组 c1/c2)。
            # 相位相对主机偏移 KB_FLOW_PHASE (默认 0=同步); 周期与主板流光一致 (2600ms) -> 整机同步流动。
            _c1 = c1 or (0x00, 0x70, 0xC0)
            _c2 = c2 or (0x70, 0x30, 0xA0)
            _period = 2600.0
            _phase = ((t_ms / _period) + KB_FLOW_PHASE) % 1.0
            # 正弦波: 0.5+0.5*sin 在 [0,1] 间平滑往返 -> 颜色在 c1(谷)↔c2(峰)间流动
            _k = (math.sin(2 * math.pi * _phase - math.pi / 2) + 1.0) / 2.0
            _r = int(_c1[0] + (_c2[0] - _c1[0]) * _k)
            _g = int(_c1[1] + (_c2[1] - _c1[1]) * _k)
            _b = int(_c1[2] + (_c2[2] - _c1[2]) * _k)
            kb.set_keyboard_rt_color((_r, _g, _b))
            applied.append("键盘(VIA: 流光 c1↔c2 流动)")
        except Exception as e:
            skipped.append("键盘: " + str(e))
    return applied, skipped


def apply_frame(client, targets, mode_name, col, t_ms):
    """动画帧应用: 主板/内存切到 Direct 并写入帧色; 键盘不参与(自带 VIA 动画)。"""
    applied, skipped = [], []
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    if want_mb:
        for d in target_devices(client, "mb"):
            try:
                dm = _direct_mode(d)
                if dm is None:
                    raise ValueError("无 Direct 模式")
                # 仅在尚未处于 Direct 时切一次模式: 每帧重设会触发 Aura 固件重启→周期熄灭(额外闪动)
                if not _is_in_direct_mode(d):
                    d.set_mode(dm)
                _write_device_color(d, col)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_dram:
        for d in target_devices(client, "dram"):
            try:
                dm = _direct_mode(d)
                if dm is None:
                    raise ValueError("无 Direct 模式")
                # 仅在尚未处于 Direct 时切一次模式: 每帧重设会触发控制器重置与异常闪烁
                if not _is_in_direct_mode(d):
                    d.set_mode(dm)
                _write_device_color(d, col)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    if want_gpu:
        for d in target_devices(client, "gpu"):
            try:
                dm = _direct_mode(d)
                if dm is None:
                    raise ValueError("无 Direct 模式")
                if not _is_in_direct_mode(d):
                    d.set_mode(dm)
                _write_device_color(d, col)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    # 鼠标: 实时逐帧写色(呼吸/闪烁的明暗变化由前端 JS 算好帧色后下发),
    #       限频与去重见 mouse_frame。
    if want_mouse:
        for d in target_devices(client, "mouse"):
            try:
                mouse_frame(d, col)
                applied.append(d.name)
            except Exception as e:
                skipped.append(str(e))
    return applied, skipped


# ============ 光谱循环: 后端常驻线程驱动 (跨品牌通用) ============
# 不再依赖前端逐帧下发, 由本进程常驻线程用代码计算彩虹色并 Direct 下发,
# 即使前端帧循环异常也能保证 LED 持续循环; 键盘由 VIA 在 /api/apply 时一次性设置 cycle_all。
_spectrum_active = False
_spectrum_targets = ["all"]
_spectrum_start = 0.0
_spectrum_current_color = [255, 0, 0]   # 当前帧色(供前端按钮同步显示)
_spectrum_speed = 1.0                    # 循环倍速(>0, 越大越快)
_spectrum_lock = threading.Lock()

def _spectrum_worker():
    global _spectrum_active, _spectrum_targets, _spectrum_start, _spectrum_current_color
    while True:
        with _spectrum_lock:
            active = _spectrum_active
            targets = list(_spectrum_targets)
            speed = _spectrum_speed
        if active:
            t_ms = int((time.time() - _spectrum_start) * 1000)
            try:
                col = frame_color("spectrum cycle", (255, 0, 0), t_ms, speed)
                rgb = utils.RGBColor(*col)
                _spectrum_current_color = list(col)   # 记录当前帧色供前端同步
                want_mb = "all" in targets or "mb" in targets
                want_dram = "all" in targets or "dram" in targets
                want_gpu = "all" in targets or "gpu" in targets
                want_kb = "all" in targets or "keyboard" in targets
                def f(c):
                    a, s = [], []
                    if want_mb:
                        for d in target_devices(c, "mb"):
                            try:
                                dm = _direct_mode(d)
                                if dm is not None and not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_dram:
                        for d in target_devices(c, "dram"):
                            try:
                                dm = _direct_mode(d)
                                if dm is not None and not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_gpu:
                        for d in target_devices(c, "gpu"):
                            try:
                                dm = _direct_mode(d)
                                if dm is not None and not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    # 鼠标: 实时逐帧下发当前光谱色(单 LED, 全灯同色)。
                    mouse_frame_targets(c, targets, col)
                    return a, s
                with_client_fast(f)
                # 键盘: 实时颜色指令(VIA 常驻句柄), 与主板/内存同步变化。
                # hue 相位相对主机偏移 KB_SPECTRUM_PHASE (纯代码计算, 不经 VIA 固件预设)。
                if want_kb:
                    try:
                        if KB_SPECTRUM_PHASE:
                            h, _s, _v = colorsys.rgb_to_hsv(*[c / 255.0 for c in col])
                            kb_hue = (h + KB_SPECTRUM_PHASE) % 1.0
                            kr, kg, kb_ = colorsys.hsv_to_rgb(kb_hue, _s, _v)
                            kb.set_keyboard_rt_color((int(kr * 255), int(kg * 255), int(kb_ * 255)))
                        else:
                            kb.set_keyboard_rt_color(col)
                    except Exception:
                        pass
            except Exception:
                pass
            time.sleep(1 / 30.0)
        else:
            time.sleep(0.25)

def _start_spectrum(targets, speed=1.0):
    global _spectrum_active, _spectrum_targets, _spectrum_start, _spectrum_speed
    with _spectrum_lock:
        _spectrum_active = True
        _spectrum_targets = list(targets)
        _spectrum_start = time.time()
        _spectrum_speed = max(0.1, float(speed or 1.0))

def _stop_spectrum():
    global _spectrum_active
    with _spectrum_lock:
        _spectrum_active = False
    # 关闭键盘实时句柄, 释放 HID 占用(供其它模式/程序接管)
    try:
        kb.rt_close()
    except Exception:
        pass


# 彩虹循环: 主板/内存走纯 Direct 逐 LED 彩虹流动 (键盘由 VIA 固件 rainbow 预设接管,
# 不在此 worker 内处理, 见 _do_apply_lighting 的键盘分支)。
_rainbow_active = False
_rainbow_targets = ["all"]
_rainbow_start = 0.0
_rainbow_speed = 1.0                     # 彩虹倍速(>0, 越大越快)
_rainbow_current_color = [255, 0, 0]     # 当前帧代表色(供前端按钮同步显示)
_rainbow_lock = threading.Lock()

def _rainbow_worker():
    global _rainbow_active, _rainbow_targets, _rainbow_start, _rainbow_speed, _rainbow_current_color
    while True:
        with _rainbow_lock:
            active = _rainbow_active
            targets = list(_rainbow_targets)
            speed = _rainbow_speed
        if active:
            t_ms = int((time.time() - _rainbow_start) * 1000)
            period = 4200.0 / max(0.1, speed)
            try:
                want_mb = "all" in targets or "mb" in targets
                want_dram = "all" in targets or "dram" in targets
                want_gpu = "all" in targets or "gpu" in targets
                def f(c):
                    a, s = [], []
                    if want_mb:
                        for d in target_devices(c, "mb"):
                            try:
                                _apply_rainbow_per_zone(d, t_ms, speed)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_dram:
                        for d in target_devices(c, "dram"):
                            try:
                                _apply_rainbow_per_zone(d, t_ms, speed)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_gpu:
                        for d in target_devices(c, "gpu"):
                            try:
                                _apply_rainbow_per_zone(d, t_ms, speed)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    # 鼠标: 单 LED 看不出逐灯彩虹 -> 取彩虹代表色(随时间推移)直接写色,
                    # 与主板/内存的彩虹流动同步推进, 同一条实时通道。
                    if "all" in targets or "mouse" in targets:
                        try:
                            mc = rainbow_colors(1, t_ms, period=period)[0]
                            for d in target_devices(c, "mouse"):
                                mouse_frame(d, mc)
                                a.append(d.name)
                        except Exception as e:
                            s.append(str(e))
                    return a, s
                with_client_fast(f)
                # 记录代表色(位置0的 hue)供前端按钮同步显示
                hue0 = ((t_ms % period) / period) % 1.0
                rr, gg, bb = colorsys.hls_to_rgb(hue0, 0.5, 1.0)
                _rainbow_current_color = [int(rr * 255), int(gg * 255), int(bb * 255)]
            except Exception:
                pass
            time.sleep(1 / 30.0)   # ~30fps, 兼顾流畅度与低系统/游戏开销
        else:
            time.sleep(0.25)

def _start_rainbow(targets, speed=1.0):
    global _rainbow_active, _rainbow_targets, _rainbow_start, _rainbow_speed
    with _rainbow_lock:
        _rainbow_active = True
        _rainbow_targets = list(targets)
        _rainbow_start = time.time()
        _rainbow_speed = max(0.1, float(speed or 1.0))

def _stop_rainbow():
    global _rainbow_active
    with _rainbow_lock:
        _rainbow_active = False
    # 关闭键盘实时句柄, 释放 HID 占用(供其它模式/程序接管)。
    # 注: 彩虹模式键盘走 VIA 固件预设(一次性 set), 本 worker 不持常驻句柄;
    # 但为与 _stop_spectrum/_stop_breathflash 行为一致, 仍显式 rt_close()
    # (避免先 Spectrum/Breathflash 遗留的常驻句柄未被释放, 导致后续 set_keyboard_by_aura_mode 被"访问被拒绝")。
    try:
        kb.rt_close()
    except Exception:
        pass


# 流光 (Light Flow): 后端常驻线程驱动 (主板/内存/显卡 Direct 逐 LED 渐变 + 键盘/鼠标实时代表色),
# 关闭浏览器窗口或开机后台自启后仍持续流动, 不再依赖前端 /api/frame 轮询。
_flow_active = False
_flow_targets = ["all"]
_flow_start = 0.0
_flow_c1 = (0x00, 0x70, 0xC0)
_flow_c2 = (0x70, 0x30, 0xA0)
_flow_lock = threading.Lock()


def _flow_worker():
    global _flow_active, _flow_targets, _flow_start, _flow_c1, _flow_c2
    while True:
        with _flow_lock:
            active = _flow_active
            targets = list(_flow_targets)
            c1 = _flow_c1
            c2 = _flow_c2
            t_ms = int((time.time() - _flow_start) * 1000)
        if active:
            try:
                with_client_fast(lambda c: apply_flow_frame(c, targets, t_ms, c1, c2))
            except Exception:
                pass
            time.sleep(1 / 30.0)   # ~30fps, 与 _rainbow_worker 一致
        else:
            time.sleep(0.25)


def _start_flow(targets, c1=None, c2=None):
    global _flow_active, _flow_targets, _flow_start, _flow_c1, _flow_c2
    with _flow_lock:
        if not _flow_active:
            _flow_start = time.time()
        _flow_active = True
        _flow_targets = list(targets)
        if c1 is not None:
            _flow_c1 = c1
        if c2 is not None:
            _flow_c2 = c2


def _stop_flow():
    global _flow_active
    with _flow_lock:
        _flow_active = False
    try:
        kb.rt_close()
    except Exception:
        pass


# ============ 呼吸/闪烁: 后端常驻线程驱动 (主板/内存 Direct + 键盘亮度同步) ============
# 让键盘的呼吸/闪烁也走 Direct 实时, 与主板/内存的亮度变化完全同步(不再用 VIA 固件预设,
# 避免固件自带呼吸与主板 Direct 呼吸相位脱节、明暗不同步)。
_breathflash_active = False
_breathflash_targets = ["all"]
_breathflash_mode = "breathing"
_breathflash_start = 0.0
_breathflash_base = [255, 0, 0]
_breathflash_current = [255, 0, 0]   # 当前帧色(供前端按钮同步)
_breathflash_kb_status = "idle"       # 键盘实时写诊断: idle/ok/<异常信息>
_breathflash_lock = threading.Lock()

def _breathflash_worker():
    global _breathflash_active, _breathflash_targets, _breathflash_start
    global _breathflash_mode, _breathflash_base, _breathflash_current
    while True:
        with _breathflash_lock:
            active = _breathflash_active
            targets = list(_breathflash_targets)
            mode = _breathflash_mode
            base = tuple(_breathflash_base)
            start = _breathflash_start
        if active:
            t_ms = int((time.time() - start) * 1000)
            try:
                col = frame_color(mode, base, t_ms)
                rgb = utils.RGBColor(*col)
                _breathflash_current = list(col)
                want_mb = "all" in targets or "mb" in targets
                want_dram = "all" in targets or "dram" in targets
                want_gpu = "all" in targets or "gpu" in targets
                want_kb = "all" in targets or "keyboard" in targets
                def f(c):
                    a, s = [], []
                    if want_mb:
                        for d in target_devices(c, "mb"):
                            try:
                                dm = _direct_mode(d)
                                if dm is None:
                                    raise ValueError("无 Direct 模式")
                                # 每帧无条件重设 Direct 模式: Aura 主板 zone 写后需一次 mode 提交才生效
                                # (光谱循环 worker 即如此, 已验证主板同步正常; 此前用 _is_in_direct_mode
                                #  守卫跳过 set_mode, 导致主板停在起始固定色=单色长亮)。
                                d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_dram:
                        for d in target_devices(c, "dram"):
                            try:
                                dm = _direct_mode(d)
                                if dm is None:
                                    raise ValueError("无 Direct 模式")
                                d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    if want_gpu:
                        for d in target_devices(c, "gpu"):
                            try:
                                dm = _direct_mode(d)
                                if dm is None:
                                    raise ValueError("无 Direct 模式")
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, rgb)
                                a.append(d.name)
                            except Exception as e:
                                s.append(str(e))
                    # 鼠标: 呼吸/闪烁的明暗曲线由后端逐帧算好后实时下发, 与主板/内存完全同相位。
                    mouse_frame_targets(c, targets, col)
                    return a, s
                with_client_fast(f)
                # 键盘不在此驱动: 呼吸/闪烁由 _do_apply_lighting 的键盘分支走 VIA 固件预设
                # (breathing/starlight 一次性 set, 固件自己跑动画), 后端不占用 HID 句柄, 避免冲突。
            except Exception:
                pass
            time.sleep(1 / 30.0)   # ~30fps, 兼顾流畅度与低系统/游戏开销
        else:
            time.sleep(0.25)

def _start_breathflash(targets, mode, base_rgb):
    global _breathflash_active, _breathflash_targets, _breathflash_start
    global _breathflash_mode, _breathflash_base
    with _breathflash_lock:
        _breathflash_active = True
        _breathflash_targets = list(targets)
        _breathflash_mode = (mode or "breathing").lower()
        _breathflash_base = list(base_rgb)
        _breathflash_start = time.time()

def _stop_breathflash():
    global _breathflash_active
    with _breathflash_lock:
        _breathflash_active = False
    try:
        kb.rt_close()
    except Exception:
        pass
    # 保持 _frame_client 长连接复用, 避免模式切换时反复断开重连 OpenRGB SDK (耗时 400~800ms)


def _safe_devices(client):
    """返回 client.devices 中能正常访问 .name / .type 的设备. 跳过 openrgb-python
    无法识别的设备 (如 Creative SoundBlaster AE-5 会抛 'No matching device found')"""
    out = []
    for d in client.devices:
        try:
            _ = d.name; _ = d.type
        except Exception:
            continue
        out.append(d)
    if gpu_rgb is not None and not any(d.type == utils.DeviceType.GPU for d in out):
        g = gpu_rgb.get_gpu_device()
        if g is not None:
            out.append(g)
    return out


_PERIPH_LOCK = threading.Lock()
def get_peripherals():
    """枚举系统的鼠标及其他常见外设 (HID/USB 输入设备、打印机、摄像头等),
    用于「设备状态」面板展示。走 PowerShell Get-PnpDevice, 无第三方依赖;
    失败则返回空列表 (不影响主流程)。"""
    try:
        with _PERIPH_LOCK:
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Get-PnpDevice -PresentOnly | "
                "Where-Object { $_.Class -in @('Mouse','Keyboard','HIDClass','Camera','Biometric','Imaging') } | "
                "Where-Object { $_.Status -eq 'OK' } | "
                "Select-Object -First 40 Class, FriendlyName | "
                "ForEach-Object { \"$($_.Class)|$($_.FriendlyName)\" }"
            )
            # 关键: pythonw 无控制台, 必须 CREATE_NO_WINDOW, 否则每次调用都会弹一个
            # PowerShell 蓝色窗口 (状态轮询每 ~3s 触发一次 -> 每 3s 闪一下)。
            _no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, encoding="utf-8", errors="replace", timeout=8,
                creationflags=_no_win,
            )
            items = []
            seen = set()
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if not line or "|" not in line:
                    continue
                cls, name = line.split("|", 1)
                cls = cls.strip(); name = name.strip()
                if not name:
                    continue
                # 去重 (同一设备可能有多条记录)
                key = (cls, name)
                if key in seen:
                    continue
                seen.add(key)
                kind = "mouse" if cls == "Mouse" else "other"
                items.append({"type": kind, "class": cls, "name": name})
            return items
    except Exception:
        return []

def target_devices(client, target):
    """按 target (mb/dram/gpu/mouse/all) 从 client.devices 中筛选可控设备。"""
    devs = _safe_devices(client)
    if target == "mb":
        return [d for d in devs if d.type == utils.DeviceType.MOTHERBOARD]
    if target == "dram":
        return [d for d in devs if d.type == utils.DeviceType.DRAM]
    if target == "gpu":
        return [d for d in devs if d.type == utils.DeviceType.GPU]
    if target == "mouse":
        return [d for d in devs if d.type == utils.DeviceType.MOUSE]
    # all
    return [d for d in devs if d.type in CONTROL_TYPES]


def device_info(dev):
    try:
        active = _active_mode_obj(dev)
        mode_name = active.name if active else None
        col = None
        if active and active.color_mode == utils.ModeColors.MODE_SPECIFIC and active.colors:
            c = active.colors[0]
            col = [c.red, c.green, c.blue]
        elif dev.colors:
            c = dev.colors[0]
            col = [c.red, c.green, c.blue]
        # 鼠标: pyopenrgb 的 dev.modes / dev.active_mode 是**连接时的本地快照**, 之后不刷新,
        # 直接读会一直返回启动瞬间的旧状态(色点/模式名永久滞后); dev.colors 更是历史残留。
        # 唯一可信的是本进程最后一次真正下发的记录(_MOUSE_FW_LAST, 在 _mouse_fw_send 真正
        # set_mode 后写入)。
        if dev.type == utils.DeviceType.MOUSE:
            rec = _MOUSE_FW_LAST.get(dev.name)
            if rec is not None:
                mode_name = rec[1]
                col = list(rec[0]) if rec[0] else None      # 无固定色时返回 None
            else:
                col = [0, 0, 0]
                mode_name = "Off"
            if MOUSE_RT:
                mode_name = "Direct" if (col and any(col)) else "Off"
        info = {
            "id": dev.id,
            "name": dev.name,
            "type": dev.type.name,
            "active_mode": mode_name,
            "color": col,
            "modes": [m.name for m in dev.modes],
            "zones": [z.name for z in dev.zones],
        }
        # 回传 WebRGB 实际施加的模式 (非 OpenRGB 固件内部名), 供前端设备状态准确标注。
        # 仅当本设备类型属于最近一次 apply 的作用范围时才附带, 否则保持 None (用固件名兜底)。
        lt = _LAST_APPLY.get("targets") or []
        if dev.type == utils.DeviceType.MOTHERBOARD and ("mb" in lt or "all" in lt):
            info["applied_mode"] = _LAST_APPLY.get("mode")
        elif dev.type == utils.DeviceType.DRAM and ("dram" in lt or "all" in lt):
            info["applied_mode"] = _LAST_APPLY.get("mode")
        elif dev.type == utils.DeviceType.GPU and ("gpu" in lt or "all" in lt):
            info["applied_mode"] = _LAST_APPLY.get("mode")
        elif dev.type == utils.DeviceType.MOUSE and ("mouse" in lt or "all" in lt):
            info["applied_mode"] = _LAST_APPLY.get("mode")
        # 内存补充 SPD 品牌/型号 (WMI 实读; 括号内为本机示例值, 非硬编码)
        if dev.type == utils.DeviceType.DRAM:
            spd = get_dram_spd()
            if spd:
                idx = _dram_index.get(dev.id, 0)
                m = spd[idx % len(spd)]
                brand_model = ("%s %s" % (m.get("manufacturer", ""), m.get("part", ""))).strip()
                if brand_model:
                    info["spd"] = brand_model
        # 鼠标补充剩余电量 (只读 HID++ 查询, 60s 缓存, 失败降级不显示)
        if dev.type == utils.DeviceType.MOUSE and _mouse_battery is not None:
            try:
                _bat = _mouse_battery.read_battery()
                if _bat and _bat.get("level") is not None:
                    info["battery"] = {"level": int(_bat["level"]),
                                       "charging": bool(_bat.get("charging"))}
            except Exception:
                pass
        return info
    except Exception:
        # openrgb 不识别的设备 (如 SoundBlaster AE-5) 会在这里抛错, 安静地跳过
        return None


# ---- 内存 SPD 品牌型号 (PowerShell CIM 实读, 开机读取一次) ----
_dram_spd_cache = {"t": 0, "data": []}
_dram_spd_loaded = False   # 开机只读一次, 之后永久复用 (内存条不会热插拔)
_dram_index = {}  # dev.id -> 内存条序号(按检测顺序)


def _read_dram_spd():
    """读取 Win32_PhysicalMemory 的品牌/型号/插槽。失败返回 []。

    wmic 在新版 Windows(24H2 起)已默认移除, 故主力走 PowerShell CIM;
    wmic 仅作旧系统回退。返回 [{loc, manufacturer, part, speed}, ...]。
    """
    import shutil
    import subprocess
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    # powershell.exe 常不在 PATH(精简启动环境), 解析不到时回退系统绝对路径
    ps_exe = shutil.which("powershell") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe")

    def _dedup(sticks):
        # 丢掉无品牌/型号的噪声行(如 PowerShell 误输出的杂行), 再去重
        seen, out2 = set(), []
        for s in sticks:
            if not (s.get("manufacturer") or s.get("part")):
                continue
            key = (s.get("manufacturer", ""), s.get("part", ""), s.get("loc", ""))
            if key in seen:
                continue
            seen.add(key)
            out2.append(s)
        return out2

    # 1) PowerShell CIM (Win10/11 主力)
    try:
        ps = ("Get-CimInstance Win32_PhysicalMemory | ForEach-Object { "
              "Write-Output ('loc=' + $_.DeviceLocator); "
              "Write-Output ('manufacturer=' + $_.Manufacturer); "
              "Write-Output ('part=' + $_.PartNumber); "
              "Write-Output ('speed=' + $_.Speed) }")
        out = subprocess.run([ps_exe, "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=10,
                             creationflags=no_win)
        sticks, cur = [], {}
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip()
            if not v:
                continue
            if k == "loc" and cur:      # 新的一条内存: 先收口上一条
                sticks.append(cur)
                cur = {}
            cur[k] = v
        if cur:
            sticks.append(cur)
        sticks = _dedup(sticks)
        if sticks:
            return sticks
    except Exception:
        pass

    # 2) 旧系统回退 wmic
    try:
        out = subprocess.run(
            ["wmic", "memorychip", "get", "Manufacturer,PartNumber,DeviceLocator,Speed", "/format:list"],
            capture_output=True, text=True, timeout=8, creationflags=no_win)
        txt = (out.stdout or "").strip()
    except Exception:
        return []
    sticks, cur = [], {}
    for line in txt.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if not v:
            continue
        if k == "DeviceLocator":
            if cur:
                sticks.append(cur)
            cur = {"loc": v}
        elif k == "Manufacturer":
            cur["manufacturer"] = v
        elif k == "PartNumber":
            cur["part"] = v
        elif k == "Speed":
            cur["speed"] = v
    if cur:
        sticks.append(cur)
    return _dedup(sticks)


def get_dram_spd():
    """内存 SPD 信息: 启动后首次调用时实读一次, 之后永久复用缓存。

    内存条不会在开机后热插拔, 无需定时刷新 (旧实现每 60s 重读一次属无谓开销)。
    启动时由 main() 的后台线程预热, 首个 /api/devices 轮询即可直接命中缓存。
    """
    global _dram_spd_loaded
    if not _dram_spd_loaded:
        try:
            _dram_spd_cache["data"] = _read_dram_spd()
        except Exception:
            pass
        _dram_spd_loaded = True
    return _dram_spd_cache["data"]


# ---- 系统状态采集 (CPU/GPU 实时数据, /api/status) ----
_STATUS_CACHE = {"t": 0, "data": None}
_GPU_DRIVER = None  # 显卡驱动版本缓存 (只查一次)
_PS_FALLBACK_T = 0.0  # PowerShell 兜底节流时间戳 (每 3s 最多跑一次)

_PS_STATUS = r'''
$out = @{}
$name = (Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue).Name
if ($name) { $out['NAME'] = $name }
$base = (Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue).MaxClockSpeed
if ($base) { $out['BASECLOCK'] = $base }
$mb = (Get-CimInstance Win32_BaseBoard -ErrorAction SilentlyContinue).Product
if ($mb) { $out['MB_MODEL'] = $mb }
$bios = (Get-CimInstance Win32_BIOS -ErrorAction SilentlyContinue).SMBIOSBIOSVersion
if ($bios) { $out['BIOS_VER'] = $bios }
$util = (Get-Counter '\Processor Information(_Total)\% Processor Utility' -SampleInterval 1 -MaxSamples 1 -ErrorAction SilentlyContinue).CounterSamples[0].CookedValue
if ($util -ne $null) { $out['UTIL'] = [math]::Round($util,1) }
# 每核实际有效频率 (MHz) - 真实当前频率, 取最大 = 最高核心实时频率
$freqmhz = (Get-Counter '\Processor Information(*)\Processor Frequency' -ErrorAction SilentlyContinue).CounterSamples | Where-Object { $_.InstanceName -ne '_Total' } | Measure-Object -Property CookedValue -Maximum
if ($freqmhz -and $freqmhz.Maximum) { $out['MAXPERF'] = [math]::Round($freqmhz.Maximum,0) }
$temp = Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction SilentlyContinue | Select-Object -First 1
if ($temp) { $out['ACPI_TEMP'] = [math]::Round(($temp.CurrentTemperature/10.0)-273.15,1) }
try {
  $hw = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Hardware -ErrorAction Stop
  $cpu = $hw | Where-Object { $_.HardwareType -eq 'CPU' } | Select-Object -First 1
  if ($cpu) {
    $sensors = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor | Where-Object { $_.Parent -eq $cpu.Identifier }
    # LHM 命名: P-Core #N / E-Core #N (含边界), SensorType=Clock 表示频率
    $clk = $sensors | Where-Object { $_.SensorType -eq 'Clock' -and $_.Name -match '^(P-Core #\d+|E-Core #\d+)$' } | Measure-Object -Property Value -Maximum
    if ($clk -and $clk.Maximum) { $out['PKG_FREQ'] = [math]::Round($clk.Maximum,0) }
    # 封装功耗 = Powers 下的 CPU Package (优先), 兜底 CPU Total / Package
    $pkgP = $sensors | Where-Object { $_.SensorType -eq 'Power' -and $_.Name -match '^(CPU Package|CPU Total|Package)$' } | Select-Object -First 1
    # 封装温度 = Temperatures 下的 CPU Package (优先), 兜底 Core Max / Package
    $pkgT = $sensors | Where-Object { $_.SensorType -eq 'Temperature' -and $_.Name -match '^(CPU Package|Core Max|Package)$' } | Select-Object -First 1
    $pkgL = $sensors | Where-Object { $_.SensorType -eq 'Load' -and $_.Name -match '^CPU Total$' } | Select-Object -First 1
    if ($pkgP) { $out['PKG_POWER'] = [math]::Round($pkgP.Value,1) }
    if ($pkgT) { $out['PKG_TEMP'] = [math]::Round($pkgT.Value,1) }
    if ($pkgL) { $out['PKG_LOAD'] = [math]::Round($pkgL.Value,1) }
  }
} catch { }
$out.GetEnumerator() | ForEach-Object { Write-Output ($_.Key + "=" + $_.Value) }
'''


def get_gpu_driver():
    """显卡驱动版本 (nvidia-smi, 只查一次并缓存; 静默无窗口)。"""
    global _GPU_DRIVER
    if _GPU_DRIVER is None:
        try:
            import subprocess
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=6, creationflags=no_win)
            _GPU_DRIVER = (out.stdout or "").strip() or ""
        except Exception:
            _GPU_DRIVER = ""
    return _GPU_DRIVER or None


# ============ GPU 风扇转速 (pynvml, 百分比, 多风扇取最高) ============
try:
    import pynvml
    pynvml.nvmlInit()
    _NVML_OK = True
except Exception:
    pynvml = None
    _NVML_OK = False

# pynvml 非线程安全: 所有 NVML 访问必须串行, 否则并发请求会偶发崩溃/空响应
_NVML_LOCK = threading.Lock()


def get_gpu_fan_pct():
    """GPU 风扇转速百分比 (多个风扇取最高); pynvml 不可用时返回 None。

    用于超频面板 Auto 模式下滑杆/数字回显当前实时转速百分比。
    """
    if not _NVML_OK:
        return None
    try:
        with _NVML_LOCK:
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            try:
                n = pynvml.nvmlDeviceGetNumFans(h)
            except Exception:
                n = 1
            speeds = []
            for i in range(n):
                try:
                    if n > 1:
                        speeds.append(pynvml.nvmlDeviceGetFanSpeed_v2(h, i))
                    else:
                        speeds.append(pynvml.nvmlDeviceGetFanSpeed(h))
                except Exception:
                    pass
            return max(speeds) if speeds else None
    except Exception:
        return None


def _gpu_fan_pct_best():
    """Auto 模式滑杆回显用的实时转速百分比 (0-100), 统一优先级:

    1. LHM 的 Control% (fan_pct) — 最准 (若有)
    2. LHM 的 Fan RPM 反算 (满转按 GPU_FAN_MAX_RPM) — 5090 D 等常只有 RPM 无 Control%
    3. pynvml 实时百分比 — 部分卡有效, 5090 D 抓不到时为 None
    4. 都拿不到返回 None (前端兜底显示 0)
    """
    # 优先 LHM (Control% 或 RPM 反算)
    if HAS_LHM_DIRECT:
        try:
            lhm = lhm_direct.get_status()
            if lhm:
                lgpu = lhm.get("gpu") or {}
                if lgpu.get("fan_pct") is not None:
                    return lgpu["fan_pct"]
                rpm = lgpu.get("fan_rpm")
                if rpm is not None and rpm > 0:
                    return min(100, round(rpm / GPU_FAN_MAX_RPM * 100))
        except Exception:
            pass
    # 回退 pynvml 实时百分比
    return get_gpu_fan_pct()


def get_gpu_fan_rpm():
    """GPU 风扇最高转速 (RPM, 多个风扇取最高); pynvml 不可用时返回 None。

    用于 GPU 标签风扇转速图表 (单位 RPM, 纵轴 0-3000, 超则自适应峰值)。
    """
    if not _NVML_OK:
        return None
    try:
        with _NVML_LOCK:
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            try:
                n = pynvml.nvmlDeviceGetNumFans(h)
            except Exception:
                n = 1
            rpms = []
            for i in range(n):
                try:
                    rpms.append(pynvml.nvmlDeviceGetFanSpeedRPM(h, i))
                except Exception:
                    pass
            return max(rpms) if rpms else None
    except Exception:
        return None


# ============ GPU 默认/实际 Boost 与显存频率 (pynvml, 缓存 0.4s) ============
_NVML_CLOCKS_CACHE = {"t": 0, "data": None}


def get_nvml_clocks():
    """通过 pynvml 读取 GPU 默认/实际 Boost 与显存频率 (缓存 0.4s)。

    默认 = 出厂最大 Boost 时钟 (nvmlDeviceGetMaxClockInfo), 即 Afterburner 中
           "Boost Clock" 参考值;
    实际 = 当前生效时钟 (nvmlDeviceGetClockInfo)。
    pynvml 不可用或失败时回退 nvidia-smi (clocks.max.gr / clocks.sm 等)。
    这样"默认"与"实际"两者都来自同一权威 NVML 接口, 来源准确、数据一致。
    """
    global _NVML_CLOCKS_CACHE
    now = time.time()
    if _NVML_CLOCKS_CACHE["data"] is None or now - _NVML_CLOCKS_CACHE["t"] > 0.4:
        res = {"default_core": None, "current_core": None,
               "default_mem": None, "current_mem": None}
        if _NVML_OK:
            with _NVML_LOCK:
                try:
                    h = pynvml.nvmlDeviceGetHandleByIndex(0)
                    try:
                        res["current_core"] = pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS)
                    except Exception:
                        pass
                    try:
                        res["current_mem"] = pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_MEM)
                    except Exception:
                        pass
                    # 出厂最大 Boost 时钟 (本卡不支持 APP_CLOCK_DEFAULT, 用 MaxClockInfo 作为默认 Boost 参考)
                    try:
                        res["default_core"] = pynvml.nvmlDeviceGetMaxClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS)
                    except Exception:
                        res["default_core"] = res["default_core"] or res["current_core"]
                    try:
                        res["default_mem"] = pynvml.nvmlDeviceGetMaxClockInfo(h, pynvml.NVML_CLOCK_MEM)
                    except Exception:
                        res["default_mem"] = res["default_mem"] or res["current_mem"]
                except Exception:
                    pass
        # 回退: nvidia-smi (clocks.sm=当前核心, clocks.mem=当前显存, max.gr/mem=默认)
        if res["current_core"] is None or res["default_core"] is None:
            try:
                import subprocess
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                out = subprocess.run(
                    ["nvidia-smi",
                     "--query-gpu=clocks.sm,clocks.mem,clocks.max.gr,clocks.max.mem",
                     "--format=csv,noheader"], capture_output=True, text=True,
                    timeout=8, creationflags=no_win)
                parts = [p.strip().split()[0] for p in (out.stdout or "").strip().split(",")]
                if len(parts) >= 4:
                    res["current_core"] = res["current_core"] or int(parts[0])
                    res["current_mem"] = res["current_mem"] or int(parts[1])
                    res["default_core"] = res["default_core"] or int(parts[2])
                    res["default_mem"] = res["default_mem"] or int(parts[3])
            except Exception:
                pass
        _NVML_CLOCKS_CACHE["data"] = res
        _NVML_CLOCKS_CACHE["t"] = now
    return _NVML_CLOCKS_CACHE["data"]


# ============ GPU 超频 (仿 MSI Afterburner; nvidia-smi + NVML) ============
_OC_POWER_INFO = None  # {"min": 400, "max": 575, "cur": 575}
_OC_CLOCKS_CACHE = {"t": 0, "data": None}  # 默认/实际 频率与 TGP (超频面板两排展示)


def _oc_run(args):
    """静默运行 nvidia-smi 命令, 返回 (ok, output)。"""
    import subprocess
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        out = subprocess.run(["nvidia-smi"] + args, capture_output=True, text=True,
                             timeout=10, creationflags=no_win)
        txt = (out.stdout or "").strip()
        ok = "error" not in txt.lower() and "not supported" not in txt.lower()
        return ok, txt
    except Exception as e:
        return False, str(e)


# 功率限制 (稳定值: min/max/default 一次性读取并缓存; 当前值 cur 每次新鲜读, 否则用户调节后页面还显示旧值)
_OC_POWER_LIMITS = None


def _oc_power_limits():
    """稳定的功率范围 (min / max / default) — 只读一次并永久缓存。"""
    global _OC_POWER_LIMITS
    if _OC_POWER_LIMITS is None:
        info = {"min": 0.0, "max": 0.0, "default": 0.0}
        if _NVML_OK:
            try:
                with _NVML_LOCK:
                    h = pynvml.nvmlDeviceGetHandleByIndex(0)
                    mn, mx = pynvml.nvmlDeviceGetPowerManagementLimitConstraints(h)
                    info["min"] = mn / 1000.0
                    info["max"] = mx / 1000.0
            except Exception:
                pass
        # 出厂默认 TGP: nvidia-smi 一次性读取
        try:
            import subprocess
            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=power.default_limit",
                 "--format=csv,noheader"], capture_output=True, text=True,
                timeout=6, creationflags=no_win)
            parts = [p.strip().split()[0] for p in (out.stdout or "").strip().split(",")]
            d = float(parts[0]) if parts and parts[0] else 0.0
            info["default"] = d if d > 0 else info["max"]
        except Exception:
            info["default"] = info["default"] or info["max"]
        _OC_POWER_LIMITS = info
    return _OC_POWER_LIMITS


def _get_current_tgp():
    """当前生效的功率限制 (瓦), 每次新鲜读 — 避免缓存导致页面显示旧值/滑块跳回。"""
    if not _NVML_OK:
        return 0.0
    try:
        with _NVML_LOCK:
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            return pynvml.nvmlDeviceGetPowerManagementLimit(h) / 1000.0
    except Exception:
        return 0.0


def _oc_get_current_clocks():
    """读 nvidia-smi 当前 GPU/Mem 时钟 (MHz) 作为 offset 的基准。"""
    import subprocess
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=clocks.sm,clocks.mem",
             "--format=csv,noheader"], capture_output=True, text=True,
            timeout=8, creationflags=no_win)
        parts = [p.strip().split()[0] for p in (out.stdout or "").strip().split(",")]
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 0, 0


def oc_get_status():
    """当前超频状态 (全部 pynvml/缓存, 毫秒级, 不再逐条起 nvidia-smi)。

    返回 base_core/base_mem (默认 Max Boost) + core_mhz/mem_mhz (当前生效)
    + power 范围 + 上次应用的 core_offset/mem_offset/power_pct (滑块回显)。
    """
    nv = get_nvml_clocks()
    pw = _oc_power_limits()  # 稳定范围 (min/max/default), 已永久缓存
    cur_tgp = _get_current_tgp()  # 当前功率: 新鲜读, 用户调节后立即反映
    info = {
        "core_mhz": nv.get("current_core"),
        "mem_mhz": nv.get("current_mem"),
        "base_core_mhz": nv.get("default_core"),
        "base_mem_mhz": nv.get("default_mem"),
        "power_w": cur_tgp if cur_tgp > 0 else None,
        "power_pct": 100,
        "fan_pct": _gpu_fan_pct_best(),
        # Auto 状态用"上次应用/恢复"的记录, 不依赖硬件读回:
        # 部分卡(nvmlDeviceGetFanControlPolicy)设手动后读回仍为 auto, 会导致前端 checkbox 自动勾选。
        "fan_auto": _OC_APPLIED["fan_auto"],
        "power": {**pw, "cur": cur_tgp} if cur_tgp > 0 else pw,
        # 上次应用/恢复后的状态 (供前端滑块回显到正确位置)
        "core_offset": _OC_APPLIED["core_offset"],
        "mem_offset": _OC_APPLIED["mem_offset"],
        "power_pct_applied": _OC_APPLIED["power_pct"],
        "fan_pct_applied": _OC_APPLIED["fan_pct"],
    }
    if pw.get("default") and cur_tgp > 0:
        info["power_pct"] = round(cur_tgp / pw["default"] * 100, 1)
    return info


def _oc_fan_auto():
    """当前风扇是否自动策略 (pynvml)。

    NVML 常量:
      0 = NVML_FAN_POLICY_TEMPERATURE_CONTINOUS_SW (驱动自动控制/Auto)
      1 = NVML_FAN_POLICY_MANUAL (手动)
    旧代码把 1 当成 Auto, 导致勾选 Auto 时反而切到手动, 取消 Auto 反而切到自动。
    """
    if not _NVML_OK:
        return True
    try:
        with _NVML_LOCK:
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            p = pynvml.nvmlDeviceGetFanControlPolicy(h, 0)
            return p == 0  # 0 = Auto, 1 = Manual
    except Exception:
        return True


# 超频应用状态 (供前端滑块回显; 应用/恢复后拉杆停在正确位置)
_OC_APPLIED = {"core_offset": 0, "mem_offset": 0, "power_pct": 100,
               "fan_pct": 0, "fan_auto": True}


def _oc_handle():
    """获取 NVML GPU 句柄 (失败返回 None)。"""
    if not _NVML_OK:
        return None
    try:
        return pynvml.nvmlDeviceGetHandleByIndex(0)
    except Exception:
        return None


def _oc_lock_clocks(core_target=None, mem_target=None):
    """进程内锁频 (毫秒级, 替代 nvidia-smi -lgc/-lmc 子进程)。"""
    h = _oc_handle()
    if h is None:
        return False, "NVML 不可用"
    with _NVML_LOCK:
        try:
            if core_target is not None:
                pynvml.nvmlDeviceSetGpuLockedClocks(h, int(core_target), int(core_target))
            if mem_target is not None:
                pynvml.nvmlDeviceSetMemoryLockedClocks(h, int(mem_target), int(mem_target))
            return True, ""
        except Exception as e:
            return False, str(e)


def oc_apply(core_offset=None, mem_offset=None, power_pct=None,
             fan_pct=None, fan_auto=True):
    """应用超频设置 — 全部 pynvml 进程内操作, 毫秒级完成 (不再起 nvidia-smi 子进程)。

    频率: offset 相对默认 Max Boost (base + offset) 锁频; 目标钳到
          [210, base+500] / [210, base+2000] (驱动接受更高值但硬件实际封顶)。
    功率: power_pct 相对出厂默认 TGP → 瓦数, 钳到 [min, max]。
    风扇: 自动策略或固定百分比 (pynvml)。
    说明: 锁频在 GPU 负载下生效; 空闲时当前频率可能不变, 属正常现象。
    """
    global _OC_APPLIED
    msgs = []
    h = _oc_handle()

    if core_offset is not None:
        base = get_nvml_clocks().get("default_core") or 0
        target = max(210, min(base + int(core_offset), base + 500))
        ok, err = _oc_lock_clocks(core_target=target)
        if ok:
            _OC_APPLIED["core_offset"] = int(core_offset)
        msgs.append(("GPU " + ("+" if core_offset >= 0 else "") + str(int(core_offset)) +
                     " MHz → 锁定 " + str(target) + " MHz" + ("" if ok else " 失败:" + err), ok))

    if mem_offset is not None:
        base = get_nvml_clocks().get("default_mem") or 0
        target = max(210, min(base + int(mem_offset), base + 2000))
        ok, err = _oc_lock_clocks(mem_target=target)
        if ok:
            _OC_APPLIED["mem_offset"] = int(mem_offset)
        msgs.append(("显存 " + ("+" if mem_offset >= 0 else "") + str(int(mem_offset)) +
                     " MHz → 锁定 " + str(target) + " MHz" + ("" if ok else " 失败:" + err), ok))

    if power_pct is not None and h is not None:
        pi = _oc_power_limits()
        default = pi.get("default") or pi.get("max")
        if default:
            watt = round(default * float(power_pct) / 100.0)
            watt = max(int(pi.get("min", 100)), min(int(watt), int(pi.get("max", 1000))))
            try:
                with _NVML_LOCK:
                    pynvml.nvmlDeviceSetPowerManagementLimit(h, int(watt * 1000))
                _OC_APPLIED["power_pct"] = int(power_pct)
                msgs.append(("功率 " + str(int(power_pct)) + "% → " + str(watt) + "W", True))
            except Exception as e:
                msgs.append(("功率设置失败: " + str(e), False))

    # 风扇
    if h is not None:
        try:
            n = pynvml.nvmlDeviceGetNumFans(h)
        except Exception:
            n = 1
        if fan_auto:
            try:
                with _NVML_LOCK:
                    for i in range(n):
                        try:
                            # 0 = NVML_FAN_POLICY_TEMPERATURE_CONTINOUS_SW (自动)
                            pynvml.nvmlDeviceSetFanControlPolicy(h, i, 0)
                        except Exception:
                            pass
                _OC_APPLIED["fan_auto"] = True
                # 切回自动后, 手动百分比记录清空(避免前端滑块仍显示旧手动值)
                _OC_APPLIED["fan_pct"] = 0
                msgs.append(("风扇自动", True))
            except Exception:
                msgs.append(("风扇自动", False))
        elif fan_pct is not None:
            try:
                # 手动风扇最低 30% (低于此值 GPU 驱动可能拒绝或风扇停转)
                fan_clamped = max(30, int(fan_pct))
                with _NVML_LOCK:
                    for i in range(n):
                        try:
                            # 1 = NVML_FAN_POLICY_MANUAL (手动)
                            pynvml.nvmlDeviceSetFanControlPolicy(h, i, 1)
                        except Exception:
                            pass
                        try:
                            pynvml.nvmlDeviceSetFanSpeed_v2(h, i, fan_clamped)
                        except Exception:
                            pass
                _OC_APPLIED["fan_auto"] = False
                _OC_APPLIED["fan_pct"] = fan_clamped
                msgs.append(("风扇 " + str(int(fan_pct)) + "%", True))
            except Exception:
                msgs.append(("风扇手动", False))
    else:
        msgs.append(("风扇(NVML 不可用)", False))
    return all(ok for _, ok in msgs), msgs


def oc_reset():
    """恢复默认: 释放频率/显存锁, 功率回出厂默认 TGP, 风扇自动 (pynvml 进程内)。"""
    global _OC_APPLIED
    h = _oc_handle()
    if h is not None:
        with _NVML_LOCK:
            try:
                pynvml.nvmlDeviceResetGpuLockedClocks(h)
            except Exception:
                pass
            try:
                pynvml.nvmlDeviceResetMemoryLockedClocks(h)
            except Exception:
                pass
            pi = _oc_power_limits()
            dflt = pi.get("default") or pi.get("max")
            if dflt:
                try:
                    pynvml.nvmlDeviceSetPowerManagementLimit(h, int(dflt * 1000))
                except Exception:
                    pass
            try:
                n = pynvml.nvmlDeviceGetNumFans(h)
                for i in range(n):
                    try:
                        # 0 = Auto (NVML_FAN_POLICY_TEMPERATURE_CONTINOUS_SW)
                        pynvml.nvmlDeviceSetFanControlPolicy(h, i, 0)
                    except Exception:
                        pass
            except Exception:
                pass
    _OC_APPLIED = {"core_offset": 0, "mem_offset": 0, "power_pct": 100,
                   "fan_pct": 0, "fan_auto": True}
    return True


def get_oc_clocks():
    """默认/实际 GPU 频率与 TGP 限制 (缓存 0.5s), 供超频面板两排数值实时展示。

    默认 = 出厂规格 (max boost / max mem / default power limit);
    实际 = 当前生效值 (current graphics / current memory / 当前 power limit)。
    """
    global _OC_CLOCKS_CACHE
    now = time.time()
    if _OC_CLOCKS_CACHE["data"] is None or now - _OC_CLOCKS_CACHE["t"] > 0.5:
        info = {"default_core_mhz": None, "default_mem_mhz": None,
                "default_tgp": None, "current_core_mhz": None,
                "current_mem_mhz": None, "current_tgp": None}
        # 默认/实际 GPU Boost 与显存频率: 统一走 pynvml (来源一致)
        try:
            nv = get_nvml_clocks()
            info["default_core_mhz"] = nv.get("default_core")
            info["current_core_mhz"] = nv.get("current_core")
            info["default_mem_mhz"] = nv.get("default_mem")
            info["current_mem_mhz"] = nv.get("current_mem")
        except Exception:
            pass
        # TGP 限制: 当前值每次新鲜读 (用户调节后页面立即反映), 范围读已缓存稳定值
        try:
            pw = _oc_power_limits()
            cur = _get_current_tgp()
            if cur > 0:
                info["current_tgp"] = cur
            info["default_tgp"] = pw.get("default") or pw.get("max")
        except Exception:
            pass
        _OC_CLOCKS_CACHE["data"] = info
        _OC_CLOCKS_CACHE["t"] = now
    return _OC_CLOCKS_CACHE["data"]


# 主板型号 + BIOS 版本缓存 (5 分钟), 不依赖 LHM/PS fallback 路径
_MB_BIOS_CACHE = {"data": None, "t": 0}
# PowerShell 绝对路径: 精简 PATH 的启动方式下 "powershell" 会 WinError 2 静默失败,
# 导致主板型号/BIOS 丢失。绝对路径不依赖 PATH 补丁是否生效 (更稳)。
def _ps_exe():
    root = os.environ.get("SystemRoot", r"C:\Windows")
    p = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return p if os.path.isfile(p) else "powershell"

def _get_mb_bios():
    """通过 WMI 获取主板型号和 BIOS 版本, 缓存 5 分钟。"""
    global _MB_BIOS_CACHE
    now = time.time()
    if _MB_BIOS_CACHE["data"] is not None and now - _MB_BIOS_CACHE["t"] < 300:
        return _MB_BIOS_CACHE["data"]
    data = {"model": "", "bios": ""}
    try:
        import subprocess
        NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        out = subprocess.run(
            [_ps_exe(), "-NoProfile", "-Command",
             "$out=@{}; $mb=(Get-CimInstance Win32_BaseBoard -ErrorAction SilentlyContinue).Product; if($mb){$out['MB_MODEL']=$mb}; $bios=(Get-CimInstance Win32_BIOS -ErrorAction SilentlyContinue).SMBIOSBIOSVersion; if($bios){$out['BIOS_VER']=$bios}; $out.GetEnumerator() | ForEach-Object {Write-Output ($_.Key+'='+$_.Value)}"],
            capture_output=True, text=True, timeout=8, creationflags=NO_WIN)
        kv = {}
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if "=" in line:
                k, _, v = line.partition("=")
                kv[k.strip()] = v.strip()
        if kv.get("MB_MODEL"):
            data["model"] = kv["MB_MODEL"]
        if kv.get("BIOS_VER"):
            data["bios"] = kv["BIOS_VER"]
    except Exception:
        pass
    _MB_BIOS_CACHE = {"data": data, "t": now}
    return data


def collect_system_status():
    """采集一次 CPU/GPU 实时状态。

    优先: 直接加载 LibreHardwareMonitorLib.dll (lhm_direct, CPU 全字段 + GPU 全字段)。
    兜底: GPU nvidia-smi; CPU PowerShell 计数器 (频率)/ACPI (温度)。
    所有 subprocess 均带 CREATE_NO_WINDOW, 避免 pythonw 无控制台时弹黑色命令行窗口。
    """
    import subprocess
    if os.name == "nt":
        NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        NO_WIN = 0
    res = {"cpu": {}, "gpu": {}, "mem": {}, "source": {}}

    # 主板型号 + BIOS 版本 (独立缓存, 与 LHM 是否可用无关)
    mb = _get_mb_bios()
    if mb.get("model") or mb.get("bios"):
        res["mb"] = mb

    # --- 优先: LHM 直读 DLL (CPU 全字段 + GPU 全字段) ---
    if HAS_LHM_DIRECT:
        try:
            lhm = lhm_direct.get_status()
        except Exception:
            lhm = None
    else:
        lhm = None

    if lhm:
        lcpu = lhm.get("cpu") or {}
        if lcpu.get("name"):
            res["cpu"]["name"] = lcpu["name"]
        if lcpu.get("freq_mhz"):
            res["cpu"]["max_freq_mhz"] = lcpu["freq_mhz"]
            res["source"]["cpu_freq"] = "lhm"
        if lcpu.get("temp"):
            res["cpu"]["temp"] = lcpu["temp"]
            res["source"]["cpu_temp"] = "lhm"
        if lcpu.get("power"):
            res["cpu"]["power"] = lcpu["power"]
        if lcpu.get("util"):
            res["cpu"]["util"] = lcpu["util"]
        # GPU: LHM 全字段 (型号/频率/显存/使用率/温度/功耗)
        lgpu = lhm.get("gpu") or {}
        if lgpu.get("name"):
            res["gpu"]["name"] = lgpu["name"]
        if lgpu.get("core_mhz"):
            res["gpu"]["gpu_mhz"] = lgpu["core_mhz"]
        if lgpu.get("mem_mhz"):
            res["gpu"]["vram_mhz"] = lgpu["mem_mhz"]
        if lgpu.get("util"):
            res["gpu"]["util"] = lgpu["util"]
        if lgpu.get("temp"):
            res["gpu"]["temp"] = lgpu["temp"]
        if lgpu.get("power"):
            res["gpu"]["tgp"] = lgpu["power"]
        res["gpu"]["driver"] = get_gpu_driver()
        # GPU 风扇: 优先用 LibreHardwareMonitor 读取的 RPM / Control % (多风扇取最高);
        # LHM 未提供时回退到 pynvml。
        if lgpu.get("fan_rpm") is not None:
            res["gpu"]["fan_rpm"] = lgpu["fan_rpm"]
        else:
            res["gpu"]["fan_rpm"] = get_gpu_fan_rpm()
        if lgpu.get("fan_pct") is not None:
            res["gpu"]["fan_pct"] = lgpu["fan_pct"]
        else:
            res["gpu"]["fan_pct"] = get_gpu_fan_pct()
        # 风扇/水泵转速 (主板 Fan 传感器, 转速 > 0, 已排序: CPU Fan 最前 + 字母序)
        if lhm.get("fans"):
            res["fans"] = lhm["fans"]
        # 内存模块: 每 DIMM 实时温度 (LHM) + 标题 (品牌/型号 SPD 开机实读 + 容量x数量 LHM)
        lmem = lhm.get("mem") or {}
        dimms = lmem.get("dimms") or []
        if dimms:
            cap = next((d.get("capacity_gb") for d in dimms if d.get("capacity_gb")), None)
            title = ""
            spd = get_dram_spd()
            if spd:
                m0 = spd[0]
                title = ("%s / %s" % (m0.get("manufacturer", ""),
                                      m0.get("part", ""))).strip(" /")
            if cap:
                title = (title + " " if title else "") + "%g GB x %d" % (cap, len(dimms))
            res["mem"] = {"title": title or "内存",
                          "dimms": [{"slot": d["slot"], "temp": d["temp"]} for d in dimms]}
    # 超频面板两排数值 (默认/实际 频率与 TGP), 跟随状态轮询实时刷新
    try:
        res["oc"] = get_oc_clocks()
    except Exception:
        res["oc"] = {}
    # 超频面板的实时风扇百分比 (Auto 模式滑杆回显): 统一用 _gpu_fan_pct_best()
    # (优先 LHM Control% → LHM RPM 反算 → pynvml 百分比), 保证 5090 D 等卡也能反映实时转速。
    _best_pct = _gpu_fan_pct_best()
    if _best_pct is not None:
        res["oc"]["fan_pct"] = _best_pct
    if not res.get("fans"):
        res["fans"] = []
    if lhm is None:
        res["fans"] = []
        res["gpu"]["fan_rpm"] = get_gpu_fan_rpm()
        res["gpu"]["fan_pct"] = get_gpu_fan_pct()

    # GPU 实际 Boost / 显存频率: 统一用 pynvml 当前时钟,
    # 与超频面板"实际 GPU Boost 频率/实际显存频率"同源, 保证数据一致。
    try:
        nc = get_nvml_clocks()
        if nc.get("current_core") is not None:
            res["gpu"]["gpu_mhz"] = nc["current_core"]
        if nc.get("current_mem") is not None:
            res["gpu"]["vram_mhz"] = nc["current_mem"]
    except Exception:
        pass

    # --- GPU 兜底 (仅当 LHM 未提供 GPU 型号/频率/使用率时) ---
    if not res["gpu"].get("name") or "gpu_mhz" not in res["gpu"] or "util" not in res["gpu"]:
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,clocks.sm,clocks.mem,utilization.gpu,temperature.gpu,power.draw",
                 "--format=csv,noheader"], capture_output=True, text=True, timeout=6,
                creationflags=NO_WIN)
            line = (out.stdout or "").strip()
            if line:
                parts = [p.strip() for p in line.split(",")]
                res["gpu"].update({
                    "name": parts[0],
                    "gpu_mhz": int(parts[1].split()[0]),
                    "vram_mhz": int(parts[2].split()[0]),
                    "util": float(parts[3].rstrip("%").strip()),
                    "temp": int(parts[4]),
                    "tgp": float(parts[5].rstrip("W").strip()),
                })
                res["gpu"]["driver"] = get_gpu_driver()
        except Exception:
            pass

    # --- CPU 兜底 (仅当 LHM 未提供该字段时) ---
    # 节流: PowerShell 兜底最慢(可到 8s), 每 3s 最多跑一次, 避免拖垮 450ms 轮询
    global _PS_FALLBACK_T
    if ("max_freq_mhz" not in res["cpu"] or "temp" not in res["cpu"] or "util" not in res["cpu"]) \
            and time.time() - _PS_FALLBACK_T > 3.0:
        _PS_FALLBACK_T = time.time()
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", _PS_STATUS],
                                 capture_output=True, text=True, timeout=8,
                                 creationflags=NO_WIN)
            kv = {}
            for line in (out.stdout or "").splitlines():
                line = line.strip()
                if "=" in line:
                    k, _, v = line.partition("=")
                    kv[k.strip()] = v.strip()
            cpu = {}
            if kv.get("NAME"):
                cpu["name"] = kv["NAME"]
            if kv.get("UTIL") and "util" not in res["cpu"]:
                try:
                    cpu["util"] = float(kv["UTIL"])
                except ValueError:
                    pass
            if kv.get("PKG_FREQ") and "max_freq_mhz" not in res["cpu"]:
                try:
                    cpu["max_freq_mhz"] = int(float(kv["PKG_FREQ"]))
                    res["source"]["cpu_freq"] = "lhm"
                except ValueError:
                    pass
            elif kv.get("MAXPERF") and "max_freq_mhz" not in res["cpu"]:
                try:
                    cpu["max_freq_mhz"] = int(float(kv["MAXPERF"]))
                    res["source"]["cpu_freq"] = "counter"
                except ValueError:
                    pass
            if kv.get("PKG_TEMP") and "temp" not in res["cpu"]:
                try:
                    cpu["temp"] = float(kv["PKG_TEMP"])
                    res["source"]["cpu_temp"] = "lhm"
                except ValueError:
                    pass
            elif kv.get("ACPI_TEMP") and "temp" not in res["cpu"]:
                try:
                    cpu["temp"] = float(kv["ACPI_TEMP"])
                    res["source"]["cpu_temp"] = "acpi"
                except ValueError:
                    pass
            if kv.get("PKG_POWER") and "power" not in res["cpu"]:
                try:
                    cpu["power"] = float(kv["PKG_POWER"])
                except ValueError:
                    pass
            if kv.get("PKG_LOAD") and "util" not in res["cpu"]:
                try:
                    cpu["util"] = float(kv["PKG_LOAD"])
                except ValueError:
                    pass
            if kv.get("MB_MODEL"):
                res.setdefault("mb", {})["model"] = kv["MB_MODEL"]
            if kv.get("BIOS_VER"):
                res.setdefault("mb", {})["bios"] = kv["BIOS_VER"]
            for k, v in cpu.items():
                res["cpu"].setdefault(k, v)
        except Exception:
            pass
    if "mb" not in res:
        res["mb"] = {}
    return res


_STATUS_LOCK = threading.Lock()   # 仅用于保护后台采集线程的启动
_STATUS_RUNNING = False


def _status_loop():
    """后台采集线程 (唯一采集者)。

    LHM CPU Update 约 0.3s + pythonnet 开销, 单次采集约 0.8s; 前端 450ms 轮询 +
    多请求并发时, 若每个请求都触发采集会导致排队/超时/空响应。因此改为:
    单一后台线程串行采集(天然避免 pynvml 非线程安全的竞态), 请求永远只读快照,
    永不阻塞。目标周期约 0.8s/次。
    """
    while True:
        t0 = time.time()
        try:
            data = collect_system_status()
            if data:
                _STATUS_CACHE["data"] = data
                _STATUS_CACHE["t"] = time.time()
        except Exception:
            pass
        spent = time.time() - t0
        time.sleep(max(0.03, 0.6 - spent))


def _ensure_status_loop():
    global _STATUS_RUNNING
    if not _STATUS_RUNNING:
        with _STATUS_LOCK:
            if not _STATUS_RUNNING:
                _STATUS_RUNNING = True
                threading.Thread(target=_status_loop, daemon=True,
                                 name="status-collector").start()


def get_system_status():
    """返回最近一次后台采集的快照 (永不阻塞; 首次调用启动后台采集线程)。"""
    _ensure_status_loop()
    return _STATUS_CACHE["data"] or {}


# ============ 键盘 HID 防挂死 (hidapi 偶发 enumerate/写阻塞) ============
_KB_DEAD_UNTIL = 0.0  # 熔断时间戳: HID 超时后 30s 内不再尝试


def _kb_call(fn, default, timeout=3.0):
    """有界执行键盘 HID 操作: 放后台线程最多等 timeout 秒, 超时返回 default 并短时熔断。

    hidapi 的 enumerate/open_path/write 在驱动异常(如被其它程序占用)时会无限阻塞,
    若不限时会把 /api/apply、/api/devices 一起拖死 (灯光应用变慢的根因)。
    """
    global _KB_DEAD_UNTIL
    now = time.time()
    if now < _KB_DEAD_UNTIL:
        return default, "键盘 HID 暂不可用(上次调用超时)"
    box = {}

    def worker():
        try:
            box["r"] = fn()
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        _KB_DEAD_UNTIL = time.time() + 30.0
        return default, "键盘 HID 超时"
    if "e" in box:
        return default, box["e"]
    return box.get("r"), None


_shared_client = None
_shared_client_lock = threading.Lock()
_shared_exec_lock = threading.Lock()


def _get_shared_client():
    """获取或建立常驻 OpenRGB SDK 长连接 (供 /api/devices、/api/apply 等常规操作复用)。"""
    global _shared_client
    with _shared_client_lock:
        if _shared_client is None:
            _shared_client = get_client()
        return _shared_client


def _invalidate_shared_client():
    """连接异常时关闭并丢弃常驻 client, 下次调用自动重连。"""
    global _shared_client
    with _shared_client_lock:
        if _shared_client is not None:
            try:
                _shared_client.disconnect()
            except Exception:
                pass
            _shared_client = None


def with_client(fn):
    """复用常驻 OpenRGB SDK 长连接执行 fn(client), 避免每次短连接断开触发
    OpenRGB 服务端 'recv_select failed receiving magic, closing listener' 刷屏,
    并省去 TCP 重复握手开销。仅在连接异常时丢弃重连 (最多 2 次退避重试)。
    """
    last_err = None
    for attempt in range(3):
        try:
            with _shared_exec_lock:
                client = _get_shared_client()
                client.update()
                return fn(client)
        except (utils.OpenRGBDisconnected, ConnectionError, OSError) as e:
            _invalidate_shared_client()
            last_err = str(e) or "OpenRGB SDK 连接中断"
        except Exception as e:
            msg = str(e)
            if "timed out" in msg or "连接失败" in msg or "timeout" in msg.lower():
                _invalidate_shared_client()
                last_err = msg
            else:
                raise
        if attempt < 2:
            time.sleep(0.3 * (attempt + 1))  # 0.3s, 0.6s
    raise RuntimeError(last_err or "OpenRGB SDK 重试后仍失败")


_frame_exec_lock = threading.Lock()


def with_client_fast(fn):
    """高频动画帧(/api/frame, 每 ~100ms 一帧)专用通道。

    关键稳定性改造:
    1) 复用常驻帧 client 单例(见 _get_frame_client), 不再每帧重建 OpenRGBClient +
       全量 update()。握手成本从每次 ~1.2s 降到接近 0, 杜绝单帧响应超过前端 6s 超时
       导致 '请求超时' 红字。
    2) 服务端超时护栏: 单帧 fn 执行超过 FRAME_HARD_TIMEOUT 秒则放弃本帧(由调用方
       降级为 degraded), 绝不阻塞前端下一帧轮询。
    3) SDK 不可用冷却期: 连续失败达阈值后暂停重试几秒, 冷却期内帧直接降级跳过,
       避免每帧都去做 0.8s 握手等待、持续占满响应。
    """
    FRAME_HARD_TIMEOUT = 2.0  # 单帧绝对上限, 远低于前端 6s 超时
    # 冷却中: 直接放弃本帧(调用方会降级为 degraded, 前端无感)
    in_cooldown, remain = _frame_sdk_unavailable()
    if in_cooldown:
        raise RuntimeError("OpenRGB SDK 冷却中(剩 %.1fs), 本帧跳过" % remain)
    client = _get_frame_client()
    if client is None:
        # 进入冷却判定(连续失败计数已在 _frame_sdk_unavailable 内累加)
        raise RuntimeError("OpenRGB SDK 暂不可用, 本帧跳过")
    try:
        with _frame_exec_lock:
            res = fn(client)
    except Exception as e:
        msg = str(e)
        # 连接类瞬时错误: 标记失效, 下一帧重建
        if isinstance(e, utils.OpenRGBDisconnected) or "timed out" in msg \
                or "连接失败" in msg or "timeout" in msg.lower():
            _invalidate_frame_client()
            raise RuntimeError("OpenRGB SDK 瞬时抖动: " + msg)
        raise  # 设备硬错误(如 ValueError)立即上抛
    # 成功完成: 清除冷却计数
    _frame_sdk_ok()
    return res


def _get_sock_timeout():
    import socket as _sock
    return _sock.getdefaulttimeout()


def _set_sock_timeout(v):
    import socket as _sock
    _sock.setdefaulttimeout(v)


# ===================== 屏幕同步 (Screen Sync) =====================
# 后端常驻线程: 周期性抓取桌面平均色, 仅当色彩发生"重大变化"(三通道绝对差之和超过
# 阈值) 时才下发到硬件, 避免每一帧都重写造成灯光抖动/总线负担。
# 采样在后端进行(前端 JS 无法读取桌面像素); 前端仅负责按钮与模式切换。
_SS_ACTIVE = False
_SS_TARGETS = []
_SS_LAST_RGB = None
_SS_LOCK = threading.Lock()
_SS_STOP_EVENT = threading.Event()
_SS_BUSY = threading.Lock() # 稳定性保护: 防止抓取/处理帧堆积并发
_SS_THREAD = None
_SS_INTERVAL = 0.4          # 采样周期(秒): 0.4s≈2.5Hz, 最坏延迟≈0.5s (原1.5s)
_SS_THRESHOLD = 50          # 下发阈值: 三通道绝对差之和 >= 此值才发(平均单通道变化 ~17 即触发)
# 主色族检测参数 (屏幕同步)
_SS_W = 160                 # 降采样宽 -> 保留色相颗粒度
_SS_H = 90                  # 降采样高
_SS_HUE_BINS = 90           # 色相直方图分箱数 (4°/bin, 高分辨率)
_SS_DOM_WIN = 6.0           # 主色族局部细化窗口 (度)
_SS_S_MIN = 0.16            # 低于此饱和度视为灰, 不计入色系
_SS_V_MIN = 0.16            # 低于此明度视为黑, 不计入色系
_SS_V_FLOOR = 0.50          # 输出明度下限, 保证灯可见 (可调)

def _screen_sample():
    """抓取屏幕, 提取占比最大的色系, 返回该色系饱和度最高的颜色 (R,G,B)。
    失败/无色系(近乎灰黑)返回 None。"""
    try:
        from PIL import ImageGrab
        import numpy as np
    except Exception:
        return None
    try:
        img = ImageGrab.grab()
        if img.mode != "RGB":
            img = img.convert("RGB")
        # 较高分辨率降采样, 保留色相颗粒度
        img = img.resize((_SS_W, _SS_H))
        hsv = np.asarray(img.convert("HSV"), dtype=np.uint8)  # H,S,V 各 0..255
        h = hsv[:, :, 0].astype(np.float32) * (360.0 / 255.0)
        s = hsv[:, :, 1].astype(np.float32) / 255.0
        v = hsv[:, :, 2].astype(np.float32) / 255.0
        # 只统计有彩色 (排除灰/黑), 聚焦"色系"
        chroma = (s >= _SS_S_MIN) & (v >= _SS_V_MIN)
        if not chroma.any():
            return None
        hc, sc, vc = h[chroma], s[chroma], v[chroma]
        # 1) 面积加权色相直方图 -> 找占比最大的色系
        n = _SS_HUE_BINS
        bins = np.minimum((hc / 360.0 * n).astype(np.int32), n - 1)
        counts = np.bincount(bins, minlength=n)
        dom = int(np.argmax(counts))
        dom_center = (dom + 0.5) * 360.0 / n
        # 2) 在主色族附近窗口内, 用圆周加权平均求精确色相 (高颗粒度)
        d = np.abs(hc - dom_center)
        d = np.minimum(d, 360.0 - d)          # 角度回绕
        win = d <= _SS_DOM_WIN
        if not win.any():
            win = np.ones_like(hc, dtype=bool)
        hw, sw, vw = hc[win], sc[win], vc[win]
        a = np.deg2rad(hw)
        x = np.sum(sw * np.cos(a))
        y = np.sum(sw * np.sin(a))
        hue = float(np.rad2deg(np.arctan2(y, x)) % 360.0)
        # 3) 该色系饱和度最高的颜色: S 拉满, 明度取窗口均值并兜底
        val = float(np.mean(vw))
        val = max(val, _SS_V_FLOOR)
        r, g, b = colorsys.hsv_to_rgb(hue / 360.0, 1.0, val)
        return (int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5))
    except Exception:
        return None

def _color_dist(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])

def _ss_push_color(rgb, targets):
    """把屏幕主色族(饱和度最高色)下发到目标设备: 主板/内存走 Direct 写色, 键盘走 VIA Static 纯色。"""
    col = utils.RGBColor(rgb[0], rgb[1], rgb[2])
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    want_kb = "all" in targets or "keyboard" in targets

    def f(c):
        if want_mb:
            for d in target_devices(c, "mb"):
                dm = _direct_mode(d)
                if dm is not None:
                    if not _is_in_direct_mode(d):
                        d.set_mode(dm)
                    _write_device_color(d, col)
        if want_dram:
            for d in target_devices(c, "dram"):
                dm = _direct_mode(d)
                if dm is not None:
                    if not _is_in_direct_mode(d):
                        d.set_mode(dm)
                    _write_device_color(d, col)
        if want_gpu:
            for d in target_devices(c, "gpu"):
                dm = _direct_mode(d)
                if dm is not None:
                    if not _is_in_direct_mode(d):
                        d.set_mode(dm)
                    _write_device_color(d, col)
        if want_mouse:
            for d in target_devices(c, "mouse"):
                # 屏幕同步: 固件没有「跟随屏幕」这种效果, 走实时逐帧通道写 Static 色
                try:
                    mouse_frame(d, (col.red, col.green, col.blue))
                except Exception as e:
                    log("屏幕同步 鼠标写入失败: " + str(e))
    try:
        with_client(f)
    except Exception as e:
        log("屏幕同步 主板/内存写入失败: " + str(e))
    if want_kb:
        try:
            _kb_call(lambda: kb.set_keyboard_by_aura_mode("Static", tuple(rgb)), None, timeout=3.0)
        except Exception as e:
            log("屏幕同步 键盘写入失败: " + str(e))

def _screen_sync_worker():
    global _SS_LAST_RGB
    while not _SS_STOP_EVENT.is_set():
        # 稳定性保护: 上一帧采样(抓取+主色族处理)若仍未结束, 跳过本帧, 避免并发堆积拖垮 CPU
        if not _SS_BUSY.acquire(False):
            _SS_STOP_EVENT.wait(_SS_INTERVAL)
            continue
        try:
            rgb = _screen_sample()
            if rgb is not None:
                with _SS_LOCK:
                    last = _SS_LAST_RGB
                    targets = list(_SS_TARGETS)
                if last is None or _color_dist(last, rgb) >= _SS_THRESHOLD:
                    _ss_push_color(rgb, targets)
                    with _SS_LOCK:
                        _SS_LAST_RGB = rgb
        except Exception as e:
            log("屏幕同步线程异常: " + str(e))
        finally:
            _SS_BUSY.release()
        _SS_STOP_EVENT.wait(_SS_INTERVAL)

def _start_screen_sync(targets):
    """启动屏幕同步: 清空上次颜色(强制首帧下发), 启动常驻采样线程。"""
    global _SS_ACTIVE, _SS_TARGETS, _SS_LAST_RGB, _SS_THREAD
    with _SS_LOCK:
        _SS_TARGETS = list(targets)
        _SS_ACTIVE = True
        _SS_LAST_RGB = None
    _mouse_fw_reset_state()   # 鼠标: 首帧必定真正写进固件(不被去重跳过)
    _SS_STOP_EVENT.clear()
    if _SS_THREAD is None or not _SS_THREAD.is_alive():
        _SS_THREAD = threading.Thread(target=_screen_sync_worker, daemon=True)
        _SS_THREAD.start()
    log("屏幕同步已启动, 目标=" + ",".join(targets))

def _stop_screen_sync():
    """停止屏幕同步并回收线程。"""
    global _SS_ACTIVE, _SS_THREAD
    with _SS_LOCK:
        was_active = _SS_ACTIVE
        _SS_ACTIVE = False
    if was_active:
        _SS_STOP_EVENT.set()
        t = _SS_THREAD
        if t is not None:
            t.join(timeout=2.0)
        _SS_THREAD = None
        _SS_STOP_EVENT.clear()
        log("屏幕同步已停止")


# ===================== 音乐同步 (Music Sync) =====================
# 后端常驻线程: 周期性读取系统默认输出设备(扬声器/耳机)的实时音频电平,
# 将选定颜色(来自前端色彩选择器)的明度随音量/响度变化 -> 实现"音乐律动"灯光。
# 亮度映射: 电平越高越亮, 静音/无信号时保持在下限明度(仍可见)。
# 音频电平采集(真·随音乐跳动): 通过 Windows 每会话 IAudioMeterInformation 读取各音频会话的
#   实时峰值(0..1), 取最大值作为音乐电平 -> 灯随实际播放的乐曲/节拍明灭律动。
#   本机 WASAPI 设备级回路捕获(IAudioCaptureClient)与设备级计量(IAudioMeterInformation)均不可用
#   (AudioBox USB / GameDAC / Sonar / NVIDIA HDMI 驱动均不暴露), 但会话级计量可用, 故走此路径。
#   无音频会话/异常时返回 None(灯光保持底色常亮)。
_MS_ACTIVE = False
_MS_TARGETS = []
_MS_BASE_RGB = (255, 0, 0)   # 选定基色(R,G,B), 仅明度被音量调制
_MS_LAST_RGB = None
_MS_LOCK = threading.Lock()
_MS_STOP_EVENT = threading.Event()
_MS_BUSY = threading.Lock()  # 稳定性保护: 防止采样帧堆积并发
_MS_THREAD = None
_MS_INTERVAL = 0.05          # 采样周期(秒): 20Hz, 节奏自然平滑不抖动
_MS_THRESHOLD = 1.2          # 下发阈值: ~1.4% 变化才更新, 过滤微小毛刺抖动
_MS_SESS_REFRESH = 1.0       # 重新枚举音频会话的间隔(秒)
_MS_SESSIONS = []            # 缓存的 (pid, IAudioMeterInformation) 列表(同线程内复用)
_MS_SESSIONS_TS = 0.0
_MS_BG_RGB = (0, 0, 0)       # 音乐同步背景色(前面/左色): 完全静音时整条灯带均为此色
_MS_FG_RGB = (255, 0, 0)     # 音乐同步前景色(后面/右色): 声音越强, 越多 LED 显示此色
_MS_GAIN = 3.0               # 输入灵敏度: 放大原始会话峰值(0..1)。默认值 3 让用户无需极高系统音量即可有响应
_MS_FILL_FLOOR = 0.0         # 填充下限: 默认 0, 完全静音时纯背景色, 背景清晰可见
# 强度→前景覆盖 的「感知校准」映射:
#   frac = floor + (1-floor) * (norm ** GAMMA)
#   norm = 原始电平经输入增益后, 再除以「慢速自适应峰值」归一化(使动态范围始终铺满整条灯带)。
#   GAMMA>1 的幕曲线让低/中音量映射到较低/中填充: 安静=背景主导, 中等=部分前景, 高音量才接近占满。
#   幂曲线同时提升低音量区的灵敏度(细微音量变化也能产生明显填充差异), 且全程平滑有层次。
_MS_GAMMA = 5.0             # 感知幂指数: 默认 5, 安静段更纯净、强弱对比更强(符合用户默认偏好)
_MS_KB_THRESHOLD = 0.5       # 翻色反转点: 在「取样窗口最低→最高音量」区间内的位置(0.50 = 区间中点)
_MS_KB_WINDOW = 8.0          # 取样窗口长度(秒): 取这段时间内最低/最高电平构成动态区间
_MS_KB_HYST = 0.08           # 滞回宽度: 关位置 = 反转点 - 0.08, 避免临界点反复翻色
_MS_KB_MIN_LEVEL = 0.015     # 静音门限(原始电平, 与 gain 无关): 低于此值一律背景色, 防底噪误触发
_MS_KB_MIN_SPAN = 0.008      # 区间最小跨度(绝对电平): 过窄说明这段几乎无声/无起伏, 不翻色
_MS_KB_MIN_SPAN_REL = 0.08   # 区间最小跨度(相对窗口峰值): 防止微小起伏被拉成满幅
# 翻色联动范围: 越过动态阈值(kb_on)时, 这些设备整条吃满前景色; 未列入的只做音量填充
_MS_FLIP_SCOPE = {"mb", "dram", "gpu", "mouse"}
# 键盘实时状态: on=当前是否前景 / written=已下发的翻色状态(状态翻转才写) / 其余为诊断量
_MS_KB_RT = {"on": False, "written": None, "norm": 0.0, "peak": 0.0,
             "level": 0.0, "ratio": 0.5, "off": 0.42,
             "lo": 0.0, "hi": 0.0, "span": 0.0}
def _kb_range_pos(lv, lo, hi):
    """当前电平在「窗口最低→最高」区间内的位置(0..1); 区间过窄时返回 0.0。

    若不做跨度保护, 安静段 max-min 可能只有底噪级别, (lv-lo)/span 会把底噪
    放大成 0..1 满幅, 导致键盘在无音乐时反复翻色。
    """
    span = hi - lo
    min_span = max(_MS_KB_MIN_SPAN, hi * _MS_KB_MIN_SPAN_REL)
    if span < min_span or span <= 1e-9:
        return 0.0
    return min(1.0, max(0.0, (lv - lo) / span))

def _kb_should_flip(rel, ratio, prev_on, hyst):
    """键盘翻色滞回判定(纯函数, 便于单测):
    未翻色时 rel >= ratio 才开; 已翻色时 rel >= ratio-hyst 即保持, 低于才关。"""
    if not prev_on:
        return rel >= ratio
    return rel >= max(0.0, ratio - hyst)


# ---- 音频源兼容层 ----
# 旧实现(逐会话 IAudioMeterInformation)只在「存在活动的逐 App 音频会话且会话计量可用」时才有数据,
# 在部分板载声卡(如 Realtek B760)上会话计量不跳动 → 完全无法同步。
# 改为优先用「回环捕获」抓取声卡混合输出(对具体声卡/驱动无依赖, 兼容性最强), 失败再回退旧逻辑。
_MS_AUDIO_MODE = "auto"      # auto(优先回环, 失败回退会话) / loopback(强制回环) / session(强制旧逻辑)
_MS_AUDIO_DEVICE = ""        # 回环捕获目标输出设备名子串(空=默认播放设备); 用于指定 B760 等特定声卡
_MS_LOOPBACK = None          # _LoopbackCapture 实例(懒初始化, 常驻守护线程)
_MS_LOOPBACK_AVAIL = None    # soundcard 是否可用(None=未探测, True/False)
_MS_PEAK = 0.0              # 自适应峰值(跟随近期最响), 用于对原始电平归一化
_MS_PEAK_DECAY = 0.996      # 峰值缓慢回落(20Hz 下半衰期≈8.6s): 记住全曲峰值, 让中等音量稳定停在对应比例
_MS_PEAK_FLOOR = 0.15       # 归一化分母下限: 避免极安静时把底噪放大成满填充
_MS_LOCK2 = threading.Lock() # 背景/前景双色锁(与 _MS_LOCK 分离, 避免与电平采样互相阻塞)
_MS_COLORS_REV = 0            # 双色版本号: 每次 bg/fg 变更 +1, worker 据此无锁判断是否需要重读(避免每帧抢 _MS_LOCK2)

def _loopback_available():
    """探测 soundcard 是否可用(一次性缓存)。soundcard 走 MediaFoundation 回环捕获,
    对具体声卡/驱动无依赖, 是比逐会话 IAudioMeterInformation 兼容性更强的音频源。"""
    global _MS_LOOPBACK_AVAIL
    if _MS_LOOPBACK_AVAIL is None:
        try:
            import soundcard  # noqa: F401
            _MS_LOOPBACK_AVAIL = True
        except Exception:
            _MS_LOOPBACK_AVAIL = False
    return _MS_LOOPBACK_AVAIL


class _LoopbackCapture:
    """基于 soundcard(MediaFoundation 回环) 持续捕获某输出设备的混合音频,
    后台线程按小块 record 并计算峰值, 供音乐同步 worker 实时读取。
    device=None 用默认播放设备的回环; 否则按名称子串匹配(用于指定 B760 等特定声卡)。"""
    def __init__(self, device_substr=None, sr=48000, ch=2, frames=2048):
        self.device = device_substr or ""
        self.sr = sr
        self.ch = ch
        self.frames = frames
        self.running = True
        self._cur = 0.0
        self._open(device_substr)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _open(self, device_substr):
        import soundcard as sc
        self._mic = None
        if device_substr:
            for m in sc.all_microphones(include_loopback=True):
                if device_substr.lower() in (m.name or "").lower():
                    self._mic = m
                    break
        if self._mic is None:
            # 默认播放设备的回环: 用默认扬声器名匹配其回环麦克风
            try:
                spk = sc.default_speaker()
                self._mic = sc.get_microphone(spk.name, include_loopback=True)
            except Exception:
                mics = sc.all_microphones(include_loopback=True)
                self._mic = mics[0] if mics else None
        if self._mic is None:
            raise RuntimeError("无可用的回环捕获设备")

    def _run(self):
        import numpy as np
        while self.running:
            try:
                blk = self._mic.record(self.frames, self.sr, channels=self.ch)
                if blk is None:
                    break
                arr = np.asarray(blk, dtype=np.float64)
                p = float(np.max(np.abs(arr))) if arr.size else 0.0
                # 短保持 + 衰减: 让静音帧平滑回落, 同时不丢失瞬态节拍
                self._cur = max(p, self._cur * 0.7)
            except Exception:
                self._cur = 0.0
                if not self.running:
                    break
                time.sleep(0.05)

    def read_peak(self):
        """返回 0..1 的近期峰值(已 clamp)。"""
        return min(1.0, max(0.0, self._cur))

    def stop(self):
        self.running = False
        try:
            self._thread.join(timeout=0.5)
        except Exception:
            pass


def _ensure_loopback():
    """按当前 _MS_AUDIO_MODE / _MS_AUDIO_DEVICE 维护回环捕获实例:
    - session 模式: 关闭回环(用旧逻辑)。
    - auto/loopback: 需要且尚未(或设备变更)则(重)建; 失败留 None 以便回退会话。"""
    global _MS_LOOPBACK
    mode = _MS_AUDIO_MODE
    if mode == "session":
        if _MS_LOOPBACK is not None:
            try:
                _MS_LOOPBACK.stop()
            except Exception:
                pass
            _MS_LOOPBACK = None
        return
    if not _loopback_available():
        if _MS_LOOPBACK is not None:
            try:
                _MS_LOOPBACK.stop()
            except Exception:
                pass
            _MS_LOOPBACK = None
        return
    need_reopen = (_MS_LOOPBACK is None) or (_MS_LOOPBACK.device != (_MS_AUDIO_DEVICE or ""))
    if need_reopen:
        if _MS_LOOPBACK is not None:
            try:
                _MS_LOOPBACK.stop()
            except Exception:
                pass
            _MS_LOOPBACK = None
        try:
            _MS_LOOPBACK = _LoopbackCapture(_MS_AUDIO_DEVICE or None)
            log("音乐同步 回环捕获已启动: " + (_MS_AUDIO_DEVICE or "默认输出"))
        except Exception as e:
            log("音乐同步 回环捕获启动失败(将回退会话计量): " + str(e))
            _MS_LOOPBACK = None


def _music_level():
    """返回 0..1 的实时音乐电平。依据 _MS_AUDIO_MODE:
    - auto/loopback 且回环实例可用 → 用回环捕获的峰值(对声卡无依赖, 兼容性最强);
    - auto 且回环不可用/异常 → 回退逐会话计量;
    - session → 仅逐会话计量。
    全部不可用返回 None。"""
    global _MS_LOOPBACK
    mode = _MS_AUDIO_MODE
    if mode in ("auto", "loopback") and _MS_LOOPBACK is not None:
        try:
            return _MS_LOOPBACK.read_peak()
        except Exception:
            try:
                _MS_LOOPBACK.stop()
            except Exception:
                pass
            _MS_LOOPBACK = None
    if mode in ("auto", "session"):
        return _music_level_session()
    return None


def _music_refresh_sessions():
    """重新枚举全部音频会话并缓存其 IAudioMeterInformation 计量接口(同线程内复用)。"""
    global _MS_SESSIONS, _MS_SESSIONS_TS
    try:
        from pycaw.pycaw import AudioUtilities
        from pycaw.api.endpointvolume import IAudioMeterInformation
        from comtypes import COMError
        sess = []
        for s in AudioUtilities.GetAllSessions():
            try:
                m = s._ctl.QueryInterface(IAudioMeterInformation)
                sess.append((s.ProcessId, m))
            except COMError:
                pass
            except Exception:
                pass
        _MS_SESSIONS = sess
        _MS_SESSIONS_TS = time.time()
    except Exception:
        pass

def _music_level_session():
    """(旧逻辑/回退) 返回 0..1 的实时音乐电平 = 所有音频会话峰值的最大值 (随音乐跳动)。
    依赖 Windows 每会话 IAudioMeterInformation; 在部分板载声卡(如 Realtek B760)上会话计量
    可能不跳动, 导致无法同步 —— 此时应优先用回环捕获。不可用/异常返回 None。"""
    global _MS_SESSIONS_TS
    try:
        try:
            from comtypes import CoInitializeEx
            try:
                CoInitializeEx(0)  # 后台线程需显式初始化 COM (MTA); 已初始化则忽略
            except Exception:
                pass
        except Exception:
            pass
        now = time.time()
        if (now - _MS_SESSIONS_TS) > _MS_SESS_REFRESH or not _MS_SESSIONS:
            _music_refresh_sessions()
        peak = 0.0
        for pid, m in _MS_SESSIONS:
            try:
                p = m.GetPeakValue()
            except Exception:
                continue
            if p > peak:
                peak = p
        return min(1.0, max(0.0, float(peak)))
    except Exception:
        return None

def _music_colors():
    """返回当前 (bg, fg) 双色。bg=背景(静音色), fg=前景(随音量显现的色)。
    读取走 _MS_LOCK2(短锁); worker 已改为仅在双色版本号变化时调用本函数, 避免每帧抢锁。"""
    with _MS_LOCK2:
        return tuple(_MS_BG_RGB), tuple(_MS_FG_RGB)

def _flip_frac(frac, kb_on, group):
    """越过动态阈值(kb_on)且该设备在翻色范围内 -> 整条吃满前景色(frac=1), 否则按音量填充。"""
    if kb_on and group in _MS_FLIP_SCOPE:
        return 1.0
    return frac

def _music_fill(fraction, targets, kb_on=False):
    """把「音量填充」写到目标设备: 每条灯带按 fraction(0..1) 从一端填充前景色,
    其余为纯背景色。静音(fraction≈0)→整条背景色; 满音量→整条前景色。
    主板/内存/显卡走 Direct 逐 LED 写色; 键盘走 VIA 实时通道(整键盘取代表色)。"""
    frac = max(0.0, min(1.0, fraction))
    bg, fg = _music_colors()
    bg_c = utils.RGBColor(bg[0], bg[1], bg[2])
    fg_c = utils.RGBColor(fg[0], fg[1], fg[2])
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    want_kb = "all" in targets or "keyboard" in targets
    def f(c):
        if want_mb:
            for d in target_devices(c, "mb"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "mb"), bg_c, fg_c)
        if want_dram:
            for d in target_devices(c, "dram"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "dram"), bg_c, fg_c)
        if want_gpu:
            for d in target_devices(c, "gpu"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "gpu"), bg_c, fg_c)
        if want_mouse:
            for d in target_devices(c, "mouse"):
                # 单 LED 没有「填充比例」可言 -> 由 _music_mouse_color 换算成颜色/亮度。
                # 绝不能只写固定前景色: 颜色恒定 -> 单 LED 看不出变化, 表现就是「卡住不动」。
                try:
                    mouse_frame(d, _music_mouse_color(bg_c, fg_c, _flip_frac(frac, kb_on, "mouse")))
                except Exception:
                    pass
    try:
        with_client_fast(f)
    except Exception as e:
        log("音乐同步 主板/内存写入失败: " + str(e))
    if want_kb:
        try:
            # 键盘: 动态阈值算出的 kb_on 决定整键盘前景/背景; 仅在状态翻转时写一次, 不每帧刷。
            if _MS_KB_RT["written"] != kb_on:
                src = fg if kb_on else bg
                col = (int(src[0]), int(src[1]), int(src[2]))
                _kb_call(lambda: kb.set_keyboard_rt_color(tuple(col)), None, timeout=3.0)
                _MS_KB_RT["written"] = kb_on
        except Exception as e:
            log("音乐同步 键盘写入失败: " + str(e))

def _music_fill_cached(fraction, targets, bg_c, fg_c, kb_on=False):
    """与 _music_fill 同逻辑, 但 bg/fg 颜色对象由调用方(worker)预构建并缓存, 避免每帧抢 _MS_LOCK2。"""
    frac = max(0.0, min(1.0, fraction))
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    want_kb = "all" in targets or "keyboard" in targets
    def f(c):
        if want_mb:
            for d in target_devices(c, "mb"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "mb"), bg_c, fg_c)
        if want_dram:
            for d in target_devices(c, "dram"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "dram"), bg_c, fg_c)
        if want_gpu:
            for d in target_devices(c, "gpu"):
                _music_fill_device(d, _flip_frac(frac, kb_on, "gpu"), bg_c, fg_c)
        if want_mouse:
            for d in target_devices(c, "mouse"):
                # 单 LED 没有「填充比例」可言 -> 由 _music_mouse_color 换算成颜色/亮度。
                # 绝不能只写固定前景色: 颜色恒定 -> 单 LED 看不出变化, 表现就是「卡住不动」。
                try:
                    mouse_frame(d, _music_mouse_color(bg_c, fg_c, _flip_frac(frac, kb_on, "mouse")))
                except Exception:
                    pass
    try:
        with_client_fast(f)
    except Exception as e:
        log("音乐同步 主板/内存写入失败: " + str(e))
    if want_kb:
        try:
            # 键盘: 动态阈值算出的 kb_on 决定整键盘前景/背景; 仅在状态翻转时写一次。
            # 注意: 用的是函数入参 bg_c/fg_c(RGBColor 对象), 不是 worker 的模块级 _bg_c/_fg_c。
            bg = (bg_c.red, bg_c.green, bg_c.blue)
            fg = (fg_c.red, fg_c.green, fg_c.blue)
            if _MS_KB_RT["written"] != kb_on:
                src = fg if kb_on else bg
                col = (int(src[0]), int(src[1]), int(src[2]))
                _kb_call(lambda: kb.set_keyboard_rt_color(tuple(col)), None, timeout=3.0)
                _MS_KB_RT["written"] = kb_on
        except Exception as e:
            log("音乐同步 键盘写入失败: " + str(e))

def _music_mouse_color(bg_c, fg_c, frac):
    """音乐同步: 把「填充比例」翻译成单 LED 能表达的颜色。

    灯带的动画在"填充比例"上, 而单 LED 只有一个像素, 必须换算成颜色本身:
      ① 常规(bg 与 fg 差异明显) -> 按 frac 在 bg->fg 之间插值, 语义与填充一致;
      ② bg 与 fg 太接近(例如两者都设成纯红) -> 插值看不出来, 改用亮度调制,
         静音 30% 亮度、满音量全亮, 保证任何配色下都跟音量一起动。
    """
    frac = max(0.0, min(1.0, frac))
    diff = max(abs(fg_c.red - bg_c.red), abs(fg_c.green - bg_c.green), abs(fg_c.blue - bg_c.blue))
    if diff >= 32:
        return (int(bg_c.red + (fg_c.red - bg_c.red) * frac),
                int(bg_c.green + (fg_c.green - bg_c.green) * frac),
                int(bg_c.blue + (fg_c.blue - bg_c.blue) * frac))
    k = 0.30 + 0.70 * frac
    return (int(fg_c.red * k), int(fg_c.green * k), int(fg_c.blue * k))


def _music_strip_colors(n, frac, bg_c, fg_c):
    """按连续填充比例 frac(0..1) 生成 n 颗 LED 的柔和渐变填充颜色列表:
    在前景/背景交界处铺设约 1.6~2.5 颗灯珠宽度的平滑羽化过渡带,
    使 8 颗内存/灯带与 18 颗显卡在任意音量下都有细腻丰富的中间色彩层次;
    frac=0 时全纯背景色, frac=1 时全纯前景色。
    """
    if n <= 0:
        return []
    frac = max(0.0, min(1.0, frac))
    if frac <= 0.0:
        return [bg_c] * n
    if frac >= 1.0:
        return [fg_c] * n
    feather = max(3.0, n * 0.38)
    pos = frac * (n - 1 + feather)
    cols = []
    for i in range(n):
        w = (pos - i) / feather
        if w >= 1.0:
            cols.append(fg_c)
        elif w <= 0.0:
            cols.append(bg_c)
        else:
            cols.append(utils.RGBColor(
                int(bg_c.red + (fg_c.red - bg_c.red) * w),
                int(bg_c.green + (fg_c.green - bg_c.green) * w),
                int(bg_c.blue + (fg_c.blue - bg_c.blue) * w),
            ))
    return cols


def _music_fill_device(dev, frac, bg_c, fg_c):
    """对单台设备(主板 zone / 内存 LED / 显卡)按 frac 平滑填充: 已满=前景, 边界亚像素插值, 其余=背景。"""
    dm = _direct_mode(dev)
    if dm is None:
        raise ValueError("无 Direct 模式")
    if not _is_in_direct_mode(dev):
        dev.set_mode(dm)
    if dev.type == utils.DeviceType.DRAM:
        n = len(dev.leds)
        if n:
            dev.set_colors(_music_strip_colors(n, frac, bg_c, fg_c), fast=True)
        return
    for z in getattr(dev, "zones", []) or []:
        nz = len(getattr(z, "leds", []) or [])
        if nz <= 0:
            continue
        try:
            z.set_colors(_music_strip_colors(nz, frac, bg_c, fg_c), fast=True)
        except Exception:
            pass

def _music_sync_worker():
    global _MS_LAST_RGB
    _smooth = None   # 平滑后的原始电平
    _avg_env = None  # 近期平均响度基线(~0.8s EMA), 用于自动定心在 ~50% 对半位置
    _dev_peak = 0.0  # 相对平均响度的波动幅度峰值, 使强弱起伏铺满 0..1 区间
    _kb_win = deque()  # 键盘动态阈值: 最近 N 秒 (timestamp, lv) 滚动窗口
    _warned = False
    _cached_rev = -1          # 双色版本号缓存: 仅当 _MS_COLORS_REV 变化时才重读 bg/fg(免每帧抢 _MS_LOCK2)
    _bg_c = _fg_c = None
    while not _MS_STOP_EVENT.is_set():
        # 稳定性保护: 上一帧采样仍在进行则跳过本帧, 避免并发堆积
        if not _MS_BUSY.acquire(False):
            _MS_STOP_EVENT.wait(_MS_INTERVAL)
            continue
        try:
            # 双色变更检测: 无锁读版本号(int 读写原子), 变化才走 _music_colors() 抢锁重读
            if _cached_rev != _MS_COLORS_REV:
                bg, fg = _music_colors()
                _bg_c = utils.RGBColor(bg[0], bg[1], bg[2])
                _fg_c = utils.RGBColor(fg[0], fg[1], fg[2])
                _cached_rev = _MS_COLORS_REV
                _MS_KB_RT["written"] = None   # 双色变了, 强制下一帧用新色重写键盘
            level = _music_level()
            with _MS_LOCK:
                targets = list(_MS_TARGETS)
            if level is None:
                if not _warned:
                    log("音乐同步: 无法读取音频电平(pycaw 不可用), 保持背景色常亮")
                    _warned = True
                if _MS_LAST_RGB is None:
                    _MS_KB_RT["on"] = False
                    _MS_KB_RT["norm"] = 0.0
                    _MS_KB_RT["peak"] = 0.0
                    _music_fill(_MS_FILL_FLOOR, targets, False)
                    with _MS_LOCK:
                        _MS_LAST_RGB = (_MS_FILL_FLOOR,)
                _MS_STOP_EVENT.wait(_MS_INTERVAL)
                continue
            if _smooth is None:
                _smooth = level
            else:
                # 温和音乐包络(0.55/0.45 上升, 0.85/帧 回落 @ 20Hz): 消除高频抽搐交替, 停留更多中间态
                if level >= _smooth:
                    _smooth = 0.55 * level + 0.45 * _smooth
                else:
                    _smooth = _smooth * 0.85
            # ---- 强度→前景覆盖 的感知校准映射 ----
            # 1) 输入增益放大原始电平(gain 作灵敏度, 不在此处封顶, 上限交给自适应归一化)
            lv = max(0.0, _smooth * _MS_GAIN)
            # ---- 键盘: 动态翻色阈值(滚动窗口峰值 + 比例 + 滞回 + 静音门限) ----
            now = time.time()
            _kb_win.append((now, lv))
            cutoff = now - _MS_KB_WINDOW
            while _kb_win and _kb_win[0][0] < cutoff:
                _kb_win.popleft()
            vals = [v for _, v in _kb_win]
            win_lo = min(vals, default=0.0)
            win_hi = max(vals, default=0.0)
            # 位置 = 当前音量在 [最低, 最高] 区间内走到哪; 滑块 = 反转点(区间比例)
            pos = _kb_range_pos(lv, win_lo, win_hi)
            ratio = _MS_KB_THRESHOLD
            off_ratio = max(0.0, ratio - _MS_KB_HYST)
            gate = _smooth >= _MS_KB_MIN_LEVEL and pos > 0.0  # 静音/区间过窄一律背景
            kb_on = _kb_should_flip(pos, ratio, _MS_KB_RT["on"], _MS_KB_HYST) if gate else False
            rt = _MS_KB_RT
            rt["on"] = kb_on
            rt["norm"] = pos
            rt["peak"] = win_hi
            rt["lo"] = win_lo
            rt["hi"] = win_hi
            rt["span"] = win_hi - win_lo
            rt["level"] = lv
            rt["ratio"] = ratio
            rt["off"] = off_ratio
            # 2) 自动定心动态归一: 以近期平均响度(_avg_env)为中心(0.5),
            #    高于均值冲向 1.0, 低于均值明显回落至 0.05..0.35, 避免持续音乐整体偏满
            global _MS_PEAK
            if lv > _MS_PEAK:
                _MS_PEAK = lv
            else:
                _MS_PEAK = max(lv, _MS_PEAK * _MS_PEAK_DECAY)
            if _smooth < _MS_KB_MIN_LEVEL:
                _avg_env = None
                _dev_peak = 0.0
                norm = 0.0
            else:
                if _avg_env is None:
                    _avg_env = lv
                else:
                    _avg_env = 0.985 * _avg_env + 0.015 * lv
                dev = lv - _avg_env
                abs_dev = abs(dev)
                if abs_dev > _dev_peak:
                    _dev_peak = abs_dev
                else:
                    _dev_peak = max(abs_dev, _dev_peak * 0.992)
                # 1.45x 余量防止普通起伏频繁撞顶(1.0)或撞底(0.0), 让灯光更多停留在 25%~75% 中间态
                eff_dev_peak = max(0.06 * max(0.1, _MS_GAIN), _dev_peak * 1.45)
                rel_center = min(1.0, max(0.0, 0.5 + 0.5 * (dev / eff_dev_peak)))
                denom = max(0.05 * max(0.1, _MS_GAIN), _MS_PEAK)
                abs_norm = min(1.0, max(0.0, lv / denom))
                # 50% 绝对音量比例 + 50% 均线动态波动: 既保住中等音量比例, 又在连续高响度下有明显回落
                norm = min(1.0, max(0.0, 0.50 * abs_norm + 0.50 * rel_center))
            # 3) 感知校准指数(基础 1.8): 抵消 Windows GetPeakValue 峰值偏高倾向, 让常态音乐落在 ~50% 对半区
            eff_gamma = 1.8 + max(0.0, _MS_GAMMA - 1.0) * 0.45
            frac = max(_MS_FILL_FLOOR, min(1.0, _MS_FILL_FLOOR + (1.0 - _MS_FILL_FLOOR) * (norm ** eff_gamma)))
            last_frac = _MS_LAST_RGB[0] if isinstance(_MS_LAST_RGB, (tuple, list)) and len(_MS_LAST_RGB) else 0.0
            kb_changed = (kb_on != _MS_KB_RT["written"])
            snap_floor = (frac <= _MS_FILL_FLOOR + 1e-4 and last_frac > _MS_FILL_FLOOR + 1e-4)
            if abs(last_frac - frac) >= _MS_THRESHOLD / 85.0 or kb_changed or snap_floor:
                _music_fill_cached(frac, targets, _bg_c, _fg_c, kb_on)
                with _MS_LOCK:
                    _MS_LAST_RGB = (frac,)
        except Exception as e:
            log("音乐同步线程异常: " + str(e))
        finally:
            _MS_BUSY.release()
        _MS_STOP_EVENT.wait(_MS_INTERVAL)

def _start_music_sync(targets, bg_rgb, fg_rgb):
    """启动音乐同步: 清空上次状态(强制首帧下发), 启动常驻采样线程。bg=背景色, fg=前景色。"""
    global _MS_ACTIVE, _MS_TARGETS, _MS_LAST_RGB, _MS_THREAD, _MS_BG_RGB, _MS_FG_RGB, _MS_COLORS_REV, _MS_LOOPBACK
    with _MS_LOCK:
        _MS_TARGETS = list(targets)
        _MS_ACTIVE = True
        _MS_LAST_RGB = None
    with _MS_LOCK2:
        _MS_BG_RGB = tuple(bg_rgb)   # 更新模块级背景/前景色(必须 global, 否则只是局部变量)
        _MS_FG_RGB = tuple(fg_rgb)
        _MS_COLORS_REV += 1          # 通知 worker 双色已变, 需重读(无锁判断依据)
    _mouse_fw_reset_state()   # 鼠标: 首帧必定真正写进固件(不被去重跳过)
    _MS_KB_RT["on"] = False   # 键盘: 重置滞回状态, 强制首帧按背景色写一次
    _MS_KB_RT["written"] = None
    _MS_KB_RT["norm"] = 0.0
    _MS_KB_RT["peak"] = 0.0
    _MS_STOP_EVENT.clear()
    if _MS_THREAD is None or not _MS_THREAD.is_alive():
        _MS_THREAD = threading.Thread(target=_music_sync_worker, daemon=True)
        _MS_THREAD.start()
    _ensure_loopback()   # 按 audio_mode 开启回环捕获(失败则回退会话计量)
    log("音乐同步已启动, 目标=" + ",".join(targets))

def _stop_music_sync():
    """停止音乐同步并回收线程。"""
    global _MS_ACTIVE, _MS_THREAD, _MS_LOOPBACK
    with _MS_LOCK:
        was_active = _MS_ACTIVE
        _MS_ACTIVE = False
    if was_active:
        _MS_STOP_EVENT.set()
        t = _MS_THREAD
        if t is not None:
            t.join(timeout=2.0)
        _MS_THREAD = None
        _MS_STOP_EVENT.clear()
        # 关闭回环捕获守护线程(释放 MediaFoundation 资源)
        if _MS_LOOPBACK is not None:
            try:
                _MS_LOOPBACK.stop()
            except Exception:
                pass
            _MS_LOOPBACK = None
        log("音乐同步已停止")


def _parse_flip_scope(v):
    """把 "mb,dram,gpu" / ["mb","dram"] 解析成合法集合(仅允许四个已知目标)。"""
    valid = {"mb", "dram", "gpu", "mouse"}
    if isinstance(v, (list, tuple, set)):
        items = [str(x).strip().lower() for x in v]
    else:
        items = [x.strip().lower() for x in str(v or "").replace(";", ",").split(",")]
    return set(x for x in items if x in valid)

def _load_music_colors():
    """从 config.ini [music] 段读取音乐同步双色(bg/fg)与增益/填充下限/幂指数/键盘阈值, 覆盖默认值; 缺失则用代码默认。"""
    global _MS_BG_RGB, _MS_FG_RGB, _MS_GAIN, _MS_FILL_FLOOR, _MS_GAMMA, _MS_KB_THRESHOLD, _MS_KB_WINDOW, _MS_AUDIO_MODE, _MS_AUDIO_DEVICE, _MS_FLIP_SCOPE
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if cfg.has_section("music"):
            bg = cfg.get("music", "bg", fallback=None)
            fg = cfg.get("music", "fg", fallback=None)
            if bg:
                _MS_BG_RGB = _hex_to_rgb_tuple(bg)
            if fg:
                _MS_FG_RGB = _hex_to_rgb_tuple(fg)
            gv = cfg.getfloat("music", "gain", fallback=None)
            if gv is not None:
                _MS_GAIN = max(0.3, min(6.0, gv))
            fv = cfg.getfloat("music", "fill_floor", fallback=None)
            if fv is not None:
                _MS_FILL_FLOOR = max(0.0, min(0.5, fv))
            gmv = cfg.getfloat("music", "gamma", fallback=None)
            if gmv is not None:
                _MS_GAMMA = max(1.0, min(5.0, gmv))
            ktv = cfg.getfloat("music", "kb_threshold", fallback=None)
            if ktv is not None:
                _MS_KB_THRESHOLD = max(0.05, min(0.95, ktv))   # 语义: 相对窗口峰值的翻色比例
            wv = cfg.getfloat("music", "kb_window", fallback=None)
            if wv is not None:
                _MS_KB_WINDOW = max(2.0, min(30.0, wv))
            am = cfg.get("music", "audio_mode", fallback=None)
            if am in ("auto", "loopback", "session"):
                global _MS_AUDIO_MODE
                _MS_AUDIO_MODE = am
            adv = cfg.get("music", "audio_device", fallback=None)
            if adv is not None:
                global _MS_AUDIO_DEVICE
                _MS_AUDIO_DEVICE = adv
            fsv = cfg.get("music", "flip_scope", fallback=None)
            if fsv is not None:
                _MS_FLIP_SCOPE = _parse_flip_scope(fsv)
    except Exception:
        pass

@_config_write
def save_music_colors(bg, fg, gain=None, fill_floor=None, gamma=None, kb_threshold=None,
                      audio_mode=None, audio_device=None, kb_window=None, flip_scope=None):
    """把音乐同步双色/增益/填充下限/幂指数/键盘阈值/音频源写入 config.ini [music] 段(原子替换, 保留其它段)。"""
    try:
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_PATH, encoding="utf-8")
        if not cfg.has_section("music"):
            cfg.add_section("music")
        cfg.set("music", "bg", _rgb_to_hex(bg))
        cfg.set("music", "fg", _rgb_to_hex(fg))
        if gain is not None:
            cfg.set("music", "gain", "%.4f" % gain)
        if fill_floor is not None:
            cfg.set("music", "fill_floor", "%.4f" % fill_floor)
        if gamma is not None:
            cfg.set("music", "gamma", "%.4f" % gamma)
        if kb_threshold is not None:
            cfg.set("music", "kb_threshold", "%.4f" % kb_threshold)
        if kb_window is not None:
            cfg.set("music", "kb_window", "%.4f" % kb_window)
        if audio_mode is not None:
            cfg.set("music", "audio_mode", audio_mode)
        if audio_device is not None:
            cfg.set("music", "audio_device", audio_device)
        if flip_scope is not None:
            cfg.set("music", "flip_scope", ",".join(_parse_flip_scope(flip_scope)))
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cfg.write(f)
        os.replace(tmp, CONFIG_PATH)
    except Exception as e:
        log("保存 music colors 失败: " + str(e))

_load_music_colors()   # 启动即按配置文件恢复上次设定的音乐同步双色与增益

def _do_apply_lighting(mode, color_hex, targets, speed=1.0, color2_hex=None):
    # 2026-11-03 修: 原先缺 global 声明, 这行只是给函数内局部变量赋值,
    # 模块级 _LAST_APPLY 永远停在初始值 -> /api/devices 的 applied_mode 恒为 None,
    # 前端设备状态只能退回显示固件模式名(如静态却显示 "Direct")。
    global _LAST_APPLY
    _LAST_APPLY = {"mode": mode, "targets": list(targets)}
    col = color_from_hex(color_hex)
    col2 = color_from_hex(color2_hex) if color2_hex else None
    want_mb = "all" in targets or "mb" in targets
    want_dram = "all" in targets or "dram" in targets
    want_gpu = "all" in targets or "gpu" in targets
    want_mouse = "all" in targets or "mouse" in targets
    want_kb = "all" in targets or "keyboard" in targets
    is_spectrum = (mode or "").lower() == "spectrum cycle"
    is_rainbow = (mode or "").lower() == "rainbow"
    is_flow = (mode or "").lower() == "light flow"
    is_breathflash = (mode or "").lower() in ("breathing",)
    is_screen_sync = (mode or "").lower() == "screen sync"
    is_music_sync = (mode or "").lower() == "music sync"
    # 先停止上一次的光谱循环/彩虹循环/流光/呼吸闪烁/屏幕同步/音乐同步线程并关闭键盘实时句柄, 释放 HID 占用, 让新模式的指令能正常接管
    _stop_spectrum()
    _stop_rainbow()
    _stop_flow()
    _stop_breathflash()
    _stop_screen_sync()
    _stop_music_sync()
    if want_mouse:
        _mouse_fw_reset_state()   # 用户主动 apply: 清去重缓存, 保证鼠标固件效果一定重新下发
    applied, skipped = [], []
    if want_mb or want_dram or want_gpu or want_mouse:
        def f(c):
            a, s = [], []
            if want_mb:
                for d in target_devices(c, "mb"):
                    try:
                        if is_spectrum:
                            # 光谱循环: 纯 Direct 实现, 不经 apply_to_device 的预设回退。
                            # 仅切一次 Direct 模式 + 写起始色, 后续由 _spectrum_worker 逐帧接管。
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, col)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        elif is_rainbow:
                            # 彩虹模式 (主板): 纯 Direct 逐 LED 彩虹流动, 不经 apply_to_device 的固件预设回退。
                            # 切一次 Direct 模式 + 写起始帧, 后续由 _rainbow_worker 逐帧接管。
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _apply_rainbow_per_zone(d, 0)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        else:
                            apply_to_device(d, mode, col)
                        a.append(d.name)
                    except ValueError as ve:
                        s.append(str(ve))
            if want_dram:
                for d in target_devices(c, "dram"):
                    try:
                        if is_spectrum:
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, col)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        elif is_rainbow:
                            # 彩虹模式 (内存): 纯 Direct 逐 LED 彩虹流动, 不经 apply_to_device 的固件预设回退。
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _apply_rainbow_per_zone(d, 0)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        else:
                            apply_to_device(d, mode, col)
                        a.append(d.name)
                    except ValueError as ve:
                        s.append(str(ve))
            if want_gpu:
                for d in target_devices(c, "gpu"):
                    try:
                        if is_spectrum:
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _write_device_color(d, col)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        elif is_rainbow:
                            dm = _direct_mode(d)
                            if dm is not None:
                                if not _is_in_direct_mode(d):
                                    d.set_mode(dm)
                                _apply_rainbow_per_zone(d, 0)
                            else:
                                s.append("%s: 无 Direct 模式" % d.name)
                        else:
                            apply_to_device(d, mode, col)
                        a.append(d.name)
                    except ValueError as ve:
                        s.append(str(ve))
            if want_mouse:
                # 鼠标 (PRO 2 LIGHTSPEED, 单 zone "Logo"): 统一入口 apply_mouse ——
                #   Direct 主路(设备级写色) + 固件 Static 同步兜底, 见 apply_mouse 上方说明。
                #   关闭=写纯黑(固件 Off 效果 value=0xFF 实测空转); 呼吸/循环/彩虹/流光的起始帧色
                #   在这里写一次, 后续由前端帧循环或后端 worker 逐帧接管。
                for d in target_devices(c, "mouse"):
                    try:
                        apply_mouse(d, mode, (col.red, col.green, col.blue), speed, force=True)
                        a.append(d.name)
                    except Exception as e:
                        s.append("%s: %s" % (d.name, e))
            return a, s
        try:
            a, s = with_client_fast(f)
            applied.extend(a)
            skipped.extend(s)
        except Exception:
            try:
                a, s = with_client(f)
                applied.extend(a)
                skipped.extend(s)
            except Exception as e:
                skipped.append("OpenRGB: " + str(e))
    # 键盘: 所有模式经 VIA 协议下发(VIA 固件预设效果, 一次性 set, 由键盘固件自己跑动画)。
    #   呼吸/闪烁走 VIA breathing/starlight 固件预设(已验证可用); 流光(Light Flow)走
    #   solid_color + 前端实时通道(c1↔c2 流动, 类 Direct 实时写色)。
    #   设备名只写「键盘」, 具体 VIA 效果/实现方案由前端统一拼装, 避免状态栏重复。
    if want_kb and not (is_screen_sync or is_music_sync):
        res, kb_err = _kb_call(
            lambda: kb.set_keyboard_by_aura_mode(mode, (col.red, col.green, col.blue)),
            None, timeout=3.0)
        if kb_err is None and res:
            applied.append("键盘")
        else:
            skipped.append("键盘: " + str(kb_err))
    # 光谱循环: 由后端常驻线程驱动 LED (见 _spectrum_worker); 其余模式已在上文 _stop_spectrum 停止
    if is_spectrum:
        _start_spectrum(targets, speed)
    # 彩虹循环: 主板/内存由后端常驻线程驱动 Direct 逐 LED 彩虹 (见 _rainbow_worker);
    #           键盘不在此启动 (VIA 键盘仍走固件 rainbow 预设, 见上方键盘分支一次性 set)。
    elif is_rainbow:
        _start_rainbow(targets, speed)
    # 流光 (Light Flow): 后端常驻线程驱动 (主板/内存/显卡逐 LED 渐变 + 键鼠同步), 关闭网页仍持续流动。
    elif is_flow:
        c1_t = (col.red, col.green, col.blue)
        c2_t = (col2.red, col2.green, col2.blue) if col2 else None
        if c2_t is None:
            _cfg = load_lighting_config()
            if _cfg and _cfg.get("flow_color2"):
                try:
                    _fc2 = color_from_hex(_cfg["flow_color2"])
                    c2_t = (_fc2.red, _fc2.green, _fc2.blue)
                except Exception:
                    pass
        _start_flow(targets, c1_t, c2_t)
    # 屏幕同步: 后端常驻线程采样桌面平均色, 仅色彩发生重大变化才下发 (见 _screen_sync_worker)。
    elif is_screen_sync:
        _start_screen_sync(targets)
    # 音乐同步: 后端常驻线程读取系统输出设备实时音量, 按音量比例把前景色填充进灯带(背景色为静音色) (见 _music_sync_worker)。
    elif is_music_sync:
        bg = (col.red, col.green, col.blue)
        fg = (col2.red, col2.green, col2.blue) if col2 else _MS_FG_RGB
        _start_music_sync(targets, bg, fg)
        save_music_colors(bg, fg, _MS_GAIN, _MS_FILL_FLOOR, _MS_GAMMA, _MS_KB_THRESHOLD,
                          _MS_AUDIO_MODE, _MS_AUDIO_DEVICE, kb_window=_MS_KB_WINDOW)
    # 呼吸/闪烁: 主板/内存切 Direct 模式 + 写起始色(由 apply_to_device 完成), 实际动画由前端
    #           JS 每 100ms 调 /api/frame 逐帧 Direct 写色驱动(与昨天正常版本一致); 键盘走 VIA
    #           breathing/starlight 固件预设(上方键盘分支一次性 set)。后端不启动常驻线程。
    return applied, skipped


def _restore_lighting_from_config():
    """启动时调用: 等几秒让 OpenRGB/VIA 就绪, 然后从 config.ini 恢复灯光. 失败仅记录日志, 不阻塞服务.

    键盘(VIA HID)在系统启动/插拔后偶发"尚未枚举完成"或首次 open 阻塞, 导致一次性恢复失败 ->
    键盘 LAST_KB 为空 -> 前端永久显示"未设置"。故对键盘做最多 3 次重试(间隔 2s),
    给 HID 栈留出就绪时间。主板/内存(OpenRGB)失败不影响重试(共用一次 apply)。
    """
    time.sleep(3)  # OpenRGB SDK 端口虽已就绪, 设备枚举/连接还需几秒
    cfg = load_lighting_config()
    if not cfg:
        return
    targets = ["all"] if cfg["targets"] == "all" else [t for t in cfg["targets"].split(",") if t]
    sp = MODE_SPEEDS.get(cfg["mode"], 1.0)
    # 音乐同步恢复时, 用 [music] 段持久化的 bg/fg 双色, 而不是 [lighting] 单一 color
    apply_color = cfg["color"]
    music_color2 = None
    if cfg["mode"] == "Music Sync":
        apply_color = _rgb_to_hex(_MS_BG_RGB)
        music_color2 = _rgb_to_hex(_MS_FG_RGB)
    elif cfg["mode"] == "Light Flow":
        apply_color = cfg.get("flow_color1") or cfg["color"]
        music_color2 = cfg.get("flow_color2")
    last_applied, last_skipped = [], []
    for attempt in range(3):
        try:
            applied, skipped = _do_apply_lighting(cfg["mode"], apply_color, targets, speed=sp, color2_hex=music_color2)
            last_applied, last_skipped = applied, skipped
            # 键盘成功应用(或本就不含键盘目标)即视为恢复成功
            if "键盘" not in skipped:
                break
            log("启动恢复: 键盘本次未生效(attempt %d), %s 秒后重试" % (attempt + 1, 2))
        except Exception as e:
            last_skipped = ["restore: " + str(e)]
            log("启动恢复失败(attempt %d): %s" % (attempt + 1, str(e)))
        if attempt < 2:
            time.sleep(2)
    # 复位键盘 HID 熔断窗口: 若前面多次触发 _KB_DEAD_UNTIL, 这里清掉, 保证运行时首次手动切换不被熔断挡住
    global _KB_DEAD_UNTIL
    _KB_DEAD_UNTIL = 0.0
    _dbg_apply("restore", cfg["mode"], cfg["color"], targets, last_applied, last_skipped)
    log("config.ini 恢复灯光: mode=%s color=%s flow1=%s flow2=%s targets=%s  applied=%d skipped=%d"
        % (cfg["mode"], cfg["color"], cfg.get("flow_color1"), cfg.get("flow_color2"), cfg["targets"], len(last_applied), len(last_skipped)))


# ---- 局域网 IP 探测 (设置菜单扫码访问用) ----
def _lan_ip_score(ip):
    """真实局域网适配器优先级: 192.168 > 10.x > 172.16-31 > 其他; 代理 TUN fake-ip(198.18/15) 排除."""
    try:
        if ip.startswith("192.168."):
            return 40
        if ip.startswith("10."):
            return 30
        if ip.startswith("172."):
            second = int(ip.split(".")[1])
            return 20 if 16 <= second <= 31 else -1
        if ip.startswith("198.18.") or ip.startswith("198.19."):
            return -10      # Clash/mihomo TUN fake-ip 网段, 手机扫它连不上
        if ip.startswith("169.254."):
            return -100     # APIPA 无效地址
        return 0
    except Exception:
        return 0


def _lan_ips():
    """返回本机非回环 IPv4(按真实局域网优先级排序); primary 为最适合扫码访问的 IP."""
    import socket
    ips, udp_primary = [], ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            udp_primary = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and ip != "127.0.0.1" and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    if udp_primary and udp_primary not in ips:
        ips.append(udp_primary)
    if not ips:
        return [], ""
    # 按分数降序稳定排序; 只在全都是负分(fake-ip 环境等)时才保留原顺序兜底
    scored = sorted(ips, key=lambda x: _lan_ip_score(x), reverse=True)
    if _lan_ip_score(scored[0]) < 0:
        scored = sorted(ips, key=lambda x: _lan_ip_score(x) == 0, reverse=True) or ips
    primary = scored[0]
    return scored, primary


def _qr_png_b64(url):
    """生成二维码 PNG 的 base64; 依赖 qrcode 包(懒导入), 未安装返回 None."""
    try:
        import io, base64
        import qrcode
        img = qrcode.make(url, box_size=6, border=2)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


class Handler(BaseHTTPRequestHandler):
    # 本地单页控制面板: 用 HTTP/1.0, 每请求后服务端主动关闭连接,
    # 从根本杜绝 HTTP/1.1 keep-alive 下 socket 堆积成 CLOSE_WAIT/FIN_WAIT_2
    # (此前导致 8181 端口被海量半开连接占满 -> 新请求建连失败 -> Failed to fetch)。
    protocol_version = "HTTP/1.0"

    def handle(self):
        """重写: 兜底任何连接中断异常, 防止前端 AbortController 主动断开(6s 超时)
        导致 _send 写响应时抛 ConnectionAbortedError/BrokenPipeError 冒泡杀掉整个进程。
        单请求失败仅记录日志, 不影响服务继续运行。"""
        try:
            super().handle()
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass  # 客户端已断开, 静默忽略
        except Exception:
            try:
                self.log_error("handler crashed: %s", traceback.format_exc())
            except Exception:
                pass

    def _send(self, obj, code=200, ctype="application/json; charset=utf-8"):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass  # 客户端已断开, 不写响应
        except Exception:
            pass

    def _cors(self):
        # 允许任意来源(含 file:// 预览 / WorkBuddy 预览面板)跨域访问本地服务
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def do_OPTIONS(self):
        # 处理浏览器跨域预检请求
        self.send_response(204)
        self.send_header("Connection", "close")
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, fpath, ctype, extra_headers=None):
        """以二进制流式返回程序目录内的静态资源 (字体等)。"""
        try:
            with open(fpath, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self._cors()
            for k, v in (extra_headers or ()):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._send({"error": str(e)}, 500)

    def _serve_html(self):
        try:
            with open(os.path.join(HERE, "index.html"), "r", encoding="utf-8") as f:
                html = f.read()
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self._send({"error": str(e)}, 500)

    def do_GET(self):
        p = urlparse(self.path)
        upath = unquote(p.path)
        if upath in STATIC_FILES:
            fname, ctype = STATIC_FILES[upath]
            self._serve_file(os.path.join(HERE, fname), ctype)
            return
        if p.path in ("/", "/index.html"):
            self._serve_html()
        elif p.path == "/api/devices":
            try:
                def f(c):
                    # 过滤 openrgb 不识别的设备 (如 SoundBlaster AE-5)
                    safe = _safe_devices(c)
                    # 给 DRAM 设备按出现顺序分配 SPD 索引
                    dram_n = 0
                    for d in safe:
                        if d.type == utils.DeviceType.DRAM:
                            _dram_index[d.id] = dram_n
                            dram_n += 1
                    kb_fb = {"has_via": getattr(kb, "HAS_VIA", False),
                             "available": False, "count": 0,
                             "product": None, "vid": None, "pid": None,
                             "last": None, "error": "键盘 HID 无响应"}
                    kb_status, kb_err = _kb_call(kb.keyboard_status, kb_fb, timeout=3.0)
                    if kb_err and isinstance(kb_status, dict):
                        kb_status = dict(kb_status)
                        kb_status.setdefault("error", str(kb_err))
                    return {"connected": True,
                            "devices": [x for x in (device_info(d) for d in safe) if x],
                            "keyboard": kb_status,
                            "peripherals": get_peripherals()}
                self._send(with_client(f))
            except Exception as e:
                kb_fb = {"has_via": getattr(kb, "HAS_VIA", False),
                         "available": False, "count": 0,
                         "product": None, "vid": None, "pid": None,
                         "last": None, "error": "键盘 HID 无响应"}
                kb_status, kb_err = _kb_call(kb.keyboard_status, kb_fb, timeout=3.0)
                if kb_err and isinstance(kb_status, dict):
                    kb_status = dict(kb_status)
                    kb_status.setdefault("error", str(kb_err))
                # 设备探测是轮询(每 6s), SDK 短暂握手超时属瞬时抖动: 仅标未连接,
                # 不打刺眼 error 文案(前端也不会弹 'timed out' 红字), 下次轮询自动恢复。
                self._send({"connected": False, "error": "",
                            "keyboard": kb_status, "peripherals": get_peripherals()})
        elif p.path == "/api/status":
            self._send(get_system_status())
        elif p.path == "/api/spectrum_color":
            # 光谱循环当前帧色: 前端按钮据此与 LED 实际灯光实时同步
            with _spectrum_lock:
                self._send({"active": _spectrum_active,
                            "color": list(_spectrum_current_color)})
        elif p.path == "/api/rainbow_color":
            # 彩虹循环当前帧代表色: 前端按钮据此与 LED 实际灯光实时同步
            with _rainbow_lock:
                self._send({"active": _rainbow_active,
                            "color": list(_rainbow_current_color)})
        elif p.path == "/api/breathflash_color":
            # 呼吸/闪烁当前帧色: 前端按钮据此与 LED 实际灯光实时同步
            with _breathflash_lock:
                self._send({"active": _breathflash_active,
                            "color": list(_breathflash_current),
                            "kb_status": _breathflash_kb_status})
        elif p.path == "/api/screen_sync_color":
            # 屏幕同步当前下发色: 前端按钮据此与 LED 实际灯光实时同步
            with _SS_LOCK:
                cur = list(_SS_LAST_RGB) if _SS_LAST_RGB else None
                active = _SS_ACTIVE
            self._send({"active": active, "color": cur})
        elif p.path == "/api/music_color":
            # 音乐同步当前填充比例(0..1)与双色: 前端按钮据此与 LED 实际灯光实时同步
            with _MS_LOCK:
                frac = _MS_LAST_RGB[0] if _MS_LAST_RGB else 0.0
                active = _MS_ACTIVE
            with _MS_LOCK2:
                bg = list(_MS_BG_RGB)
                fg = list(_MS_FG_RGB)
            rt = _MS_KB_RT
            self._send({"active": active, "frac": frac, "bg": bg, "fg": fg,
                        "norm": round(rt["norm"], 4), "peak": round(rt["peak"], 4),
                        "level": round(rt["level"], 4), "kb_on": bool(rt["on"]),
                        "kb_ratio": rt["ratio"], "kb_off": round(rt["off"], 4),
                        "lo": round(rt["lo"], 4), "hi": round(rt["hi"], 4),
                        "span": round(rt["span"], 4)})
        elif p.path == "/api/music_range":
            # 音乐同步双色/增益/填充下限/幂指数/键盘阈值: 前端实时调节
            with _MS_LOCK2:
                self._send({"ok": True, "bg": list(_MS_BG_RGB), "fg": list(_MS_FG_RGB),
                            "gain": _MS_GAIN, "fill_floor": _MS_FILL_FLOOR, "gamma": _MS_GAMMA,
                            "kb_threshold": _MS_KB_THRESHOLD, "kb_window": _MS_KB_WINDOW,
                            "flip_scope": sorted(_MS_FLIP_SCOPE)})
        elif p.path == "/api/config":
            cfg = load_lighting_config()
            self._send({"ok": True, "config": cfg} if cfg else {"ok": True, "config": None})
        elif p.path == "/api/theme":
            self._send({"ok": True, "theme": load_theme_config(),
                        "last_tab": load_last_tab_config(),
                        "lang": load_lang_config()})
        elif p.path == "/api/background":
            # 每套皮肤单独一张背景图(无则 404, 前端据此保持该皮肤默认背景)
            _q = parse_qs(p.query)
            skin = norm_bg_skin((_q.get("skin") or ["light"])[0])
            name = load_background_config(skin)
            if not name:
                self._send({"ok": False, "error": "no background for " + skin}, 404)
                return
            self._serve_file(os.path.join(BG_DIR, name), bg_content_type(name),
                             extra_headers=(("Cache-Control", "no-store"),))
        elif p.path == "/api/flow_presets":
            self._send({"ok": True, "presets": load_flow_presets()})
        elif p.path == "/api/autostart":
            self._send({"ok": True,
                        "enabled": load_autostart_config(),
                        "registry": is_registry_autostart()})
        elif p.path == "/api/hide_console":
            self._send({"ok": True, "enabled": load_hide_console_config()})
        elif p.path == "/api/mode_speeds":
            self._send({"ok": True, "speeds": MODE_SPEEDS})
        elif p.path == "/api/oc":
            self._send({"ok": True, "oc": oc_get_status()})
        elif p.path == "/api/fan_curve":
            qs = parse_qs(p.query)
            name = (qs.get("name") or [""])[0].strip()
            with _FAN_CURVE_LOCK:
                curves = {k: {"enabled": v["enabled"], "mode": v.get("mode") or _normalize_fan_mode(None, v["points"]), "points": [list(pt) for pt in v["points"]], "max_rpm": v.get("max_rpm"), "note": v.get("note", "")} for k, v in _FAN_CURVES.items()}
            st = lhm_direct.get_status() if (HAS_LHM_DIRECT and lhm_direct is not None) else None
            cpu_temp = (st or {}).get("cpu", {}).get("temp")
            fans_list = (st or {}).get("fans") or []
            if name:
                cur = curves.get(name) or {"enabled": False, "mode": "balanced", "points": [list(pt) for pt in DEFAULT_FAN_CURVE], "max_rpm": None, "note": ""}
                finfo = next((f for f in fans_list if f.get("name") == name), None)
                self._send({
                    "ok": True,
                    "name": name,
                    "enabled": cur["enabled"],
                    "mode": cur.get("mode", "balanced"),
                    "points": cur["points"],
                    "max_rpm": cur.get("max_rpm"),
                    "note": cur.get("note", ""),
                    "temp": cpu_temp,
                    "rpm": finfo.get("rpm") if finfo else None,
                    "pct": finfo.get("pct") if finfo else None,
                })
            else:
                self._send({"ok": True, "curves": curves, "temp": cpu_temp})
        elif p.path == "/api/music_audio":
            try:
                av = _loopback_available()
                self._send({"ok": True,
                            "audio_mode": _MS_AUDIO_MODE,
                            "audio_device": _MS_AUDIO_DEVICE,
                            "loopback_available": bool(av),
                            "loopback_active": _MS_LOOPBACK is not None,
                            "loopback_device": (getattr(_MS_LOOPBACK, "device", "") or "") if _MS_LOOPBACK else "",
                            "loopback_peak": (_MS_LOOPBACK.read_peak() if _MS_LOOPBACK else None)})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/lan":
            try:
                ips, primary = _lan_ips()
                self._send({"ok": True, "port": WEB_PORT, "ips": ips, "primary": primary,
                            "urls": ["http://%s:%d/" % (ip, WEB_PORT) for ip in ips]})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/qr":
            try:
                ips, primary = _lan_ips()
                ip = primary or (ips[0] if ips else "")
                if not ip:
                    self._send({"ok": False, "error": "no LAN ip found"})
                    return
                url = "http://%s:%d/" % (ip, WEB_PORT)
                b64 = _qr_png_b64(url)
                if not b64:
                    self._send({"ok": False, "error": "qrcode module not installed (pip install qrcode)"})
                    return
                self._send({"ok": True, "url": url, "ips": ips, "dataurl": "data:image/png;base64," + b64})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path)
        if p.path == "/api/apply":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                # 作用范围: 支持多选数组; 兼容旧的单值 target 字段与逗号串; 一律归一化为列表
                targets = _normalize_targets(data.get("targets"))
                if data.get("target") and not data.get("targets"):
                    t = data["target"]
                    targets = ["all"] if t == "all" else [t]
                mode = data.get("mode")
                # 兼容帧接口的字段命名: /api/frame 用 color1/color2, 这里同时接受,
                # 避免前端复用同一份载荷时颜色被当成未传(静默变黑)。
                color_hex = data.get("color") or data.get("color1") or "#000000"
                if not mode:
                    self._send({"ok": False, "error": "缺少 mode 参数"}, 400)
                    return

                # 串行化: 拖色等高频场景下前端不应再并发, 但后端仍兜底,
                # 确保任意时刻只有一个 apply 在握 SDK 连接, 杜绝并发握手抖动。
                with _apply_lock:
                    applied, skipped = _do_apply_lighting(mode, color_hex, targets,
                                                          speed=float(data.get("speed", 1.0)),
                                                          color2_hex=data.get("color2"))
                    # 持久化当前设置: 颜色按模式分桶(Static→static_color,
                    # Breathing→breath_color, Light Flow/Music Sync 的双色由各自
                    # 专用接口单独持久化, 此处不写色桶避免互窜)
                    if mode == "Static":
                        save_lighting_config(mode, color_hex, _serialize_targets(targets),
                                             static_color=color_hex)
                    elif mode == "Breathing":
                        save_lighting_config(mode, color_hex, _serialize_targets(targets),
                                             breath_color=color_hex)
                    elif mode == "Light Flow":
                        save_lighting_config(mode, None, _serialize_targets(targets),
                                             flow_color1=color_hex,
                                             flow_color2=data.get("color2"))
                    elif mode == "Music Sync":
                        save_lighting_config(mode, None, _serialize_targets(targets))
                    else:
                        save_lighting_config(mode, color_hex, _serialize_targets(targets))
                    # 持久化该模式动画倍速(仅动画模式带 speed 字段)
                    if "speed" in data and mode in MODE_SPEED_KEYS:
                        sp = max(0.1, min(2.0, float(data["speed"])))
                        MODE_SPEEDS[mode] = sp
                        save_mode_speed(mode, sp)
                    _dbg_apply("apply", mode, color_hex, targets, applied, skipped)
                self._send({"ok": True, "applied": applied, "skipped": skipped})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/anim_speed":
            # 实时调节循环/彩虹倍速(滑块拖动时下发), 立即作用于对应的后端常驻线程
            global _spectrum_speed, _rainbow_speed
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                sp = max(0.1, float(data.get("speed", 1.0)))
                mode = data.get("mode")
                changed = []
                with _spectrum_lock:
                    if _spectrum_active:
                        _spectrum_speed = sp
                        changed.append("spectrum")
                with _rainbow_lock:
                    if _rainbow_active:
                        _rainbow_speed = sp
                        changed.append("rainbow")
                if mode in MODE_SPEED_KEYS:
                    MODE_SPEEDS[mode] = sp
                    save_mode_speed(mode, sp)
                self._send({"ok": True, "speed": sp, "changed": changed})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/music_range":
            # 音乐同步双色/增益/填充下限/键盘阈值: 拖动时下发, 立即生效并持久化到 config.ini
            global _MS_GAIN, _MS_FILL_FLOOR, _MS_GAMMA, _MS_KB_THRESHOLD, _MS_KB_WINDOW, _MS_BG_RGB, _MS_FG_RGB, _MS_COLORS_REV, _MS_FLIP_SCOPE, _MS_LAST_RGB
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                with _MS_LOCK2:
                    if data.get("bg"):
                        _MS_BG_RGB = _hex_to_rgb_tuple(data["bg"])
                    if data.get("fg"):
                        _MS_FG_RGB = _hex_to_rgb_tuple(data["fg"])
                    bg = tuple(_MS_BG_RGB)
                    fg = tuple(_MS_FG_RGB)
                    _MS_COLORS_REV += 1   # 通知 worker 双色已变, 需重读
                gv = max(0.3, min(6.0, float(data.get("gain", _MS_GAIN))))
                _MS_GAIN = gv
                fv = max(0.0, min(0.5, float(data.get("fill_floor", _MS_FILL_FLOOR))))
                _MS_FILL_FLOOR = fv
                gmv = max(1.0, min(5.0, float(data.get("gamma", _MS_GAMMA))))
                _MS_GAMMA = gmv
                ktv = max(0.05, min(0.95, float(data.get("kb_threshold", _MS_KB_THRESHOLD))))
                _MS_KB_THRESHOLD = ktv
                wv = max(2.0, min(30.0, float(data.get("kb_window", _MS_KB_WINDOW))))
                _MS_KB_WINDOW = wv
                if "flip_scope" in data:
                    _MS_FLIP_SCOPE = _parse_flip_scope(data.get("flip_scope"))
                with _MS_LOCK:
                    _MS_LAST_RGB = None   # 参数变更后强制下一帧立即刷新灯光(如静音微光调整)
                save_music_colors(bg, fg, gv, fv, gmv, ktv, kb_window=wv,
                                  flip_scope=_MS_FLIP_SCOPE)
                with _MS_LOCK2:
                    self._send({"ok": True, "bg": list(_MS_BG_RGB), "fg": list(_MS_FG_RGB),
                                "gain": _MS_GAIN, "fill_floor": _MS_FILL_FLOOR, "gamma": _MS_GAMMA,
                                "kb_threshold": _MS_KB_THRESHOLD, "kb_window": _MS_KB_WINDOW,
                                "flip_scope": sorted(_MS_FLIP_SCOPE)})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/mode_speed":
            # 持久化单个模式的动画倍速(滑杆拖动时下发), 写入 config.ini 供下次加载
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                mode = data.get("mode")
                if mode not in MODE_SPEED_KEYS:
                    self._send({"ok": False, "error": "未知模式: %s" % mode})
                    return
                sp = max(0.1, min(2.0, float(data.get("speed", 0.5))))
                MODE_SPEEDS[mode] = sp
                save_mode_speed(mode, sp)
                self._send({"ok": True, "mode": mode, "speed": sp})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/frame":
            # 动画帧: 网页 JS 每 ~100ms 调一次, 用 Direct 模拟 Breathing/Flashing/Chase 等
            # 流光(Light Flow)走逐 LED 渐变流动, 其余动画仍是整机单色帧
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                targets = data.get("targets") or ["all"]
                mode = data.get("mode") or "Static"
                col = color_from_hex(data.get("color", "#000000"))
                t_ms = int(float(data.get("t", 0) or 0))
                if (mode or "").lower() == "light flow":
                    # 流光接受两端颜色 (color1 → color2), 默认 #0070C0→#7030A0
                    c1_hex = data.get("color1") or data.get("color")
                    c2_hex = data.get("color2")
                    try:
                        c1 = color_from_hex(c1_hex) if c1_hex else None
                    except Exception:
                        c1 = None
                    try:
                        c2 = color_from_hex(c2_hex) if c2_hex else None
                    except Exception:
                        c2 = None
                    c1_t = (c1.red, c1.green, c1.blue) if c1 else None
                    c2_t = (c2.red, c2.green, c2.blue) if c2 else None

                    # 值变化时持久化 color1/color2 (节流: 仅 c1+c2 变化才写盘)
                    # 注意: 流光渐变色单独存到 flow_color1/2, 不覆盖单色模式的 color;
                    # 作用范围(targets)沿用 config.ini 中已保存的值, 避免冲掉键盘等目标。
                    global _last_saved_flow
                    key = (c1_hex or "", c2_hex or "")
                    if c1_hex and c2_hex and key != _last_saved_flow:
                        _cfg = load_lighting_config()
                        _tgt = _cfg["targets"] if _cfg else _serialize_targets(targets)
                        save_lighting_config(mode="Light Flow", flow_color1=c1_hex, flow_color2=c2_hex, targets=_tgt)
                        _last_saved_flow = key

                    if _flow_active:
                        _start_flow(targets, c1_t, c2_t)
                        self._send({"ok": True, "applied": [], "skipped": [], "flow": True})
                        return

                    _start_flow(targets, c1_t, c2_t)
                    self._send({"ok": True, "applied": [], "skipped": [], "flow": True})
                    return
                speed = float(data.get("speed") or 1.0)
                fc = frame_color(mode, (col.red, col.green, col.blue), t_ms, speed)
                if fc is None:
                    self._send({"ok": False, "error": "非动画模式"})
                    return
                rgb = utils.RGBColor(*fc)

                def f(c):
                    a, s = apply_frame(c, targets, mode, rgb, t_ms)
                    return a, s

                try:
                    a, s = with_client_fast(f)
                    self._send({"ok": True, "applied": a, "skipped": s, "color": [fc[0], fc[1], fc[2]]})
                except Exception as e:
                    # 动画帧偶发失败: 降级为 degraded(仍 200), 前端静默继续下一帧
                    self._send({"ok": True, "degraded": True, "applied": [],
                                "skipped": [], "color": [fc[0], fc[1], fc[2]],
                                "note": "OpenRGB 瞬时抖动, 本帧跳过: " + str(e)})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/oc":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                if data.get("reset"):
                    oc_reset()
                    self._send({"ok": True, "oc": oc_get_status(), "applied": ["已恢复默认"]})
                    return
                core = data.get("core_offset")
                mem = data.get("mem_offset")
                pw = data.get("power_pct")
                fan = data.get("fan_pct")
                auto = data.get("fan_auto", True)
                ok, msgs = oc_apply(
                    core_offset=core, mem_offset=mem, power_pct=pw,
                    fan_pct=fan, fan_auto=auto)
                applied = [m for m, o in msgs if o]
                failed = [m for m, o in msgs if not o]
                self._send({"ok": ok, "applied": applied, "failed": failed,
                            "oc": oc_get_status()})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/fan_curve":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                name = (data.get("name") or "").strip()
                if not name:
                    self._send({"ok": False, "error": "缺少风扇名称"}, 400)
                    return
                enabled = bool(data.get("enabled", True))
                mode = data.get("mode")
                note = data.get("note")
                points = data.get("points") or DEFAULT_FAN_CURVE
                saved = save_fan_curve(name, enabled, points, mode=mode, note=note)
                applied_ok = _apply_fan_curve_now(name, saved["enabled"], saved["points"])
                self._send({"ok": True, "name": name, "enabled": saved["enabled"],
                            "mode": saved.get("mode", "balanced"),
                            "points": saved["points"], "max_rpm": saved.get("max_rpm"),
                            "note": saved.get("note", ""),
                            "applied": bool(applied_ok)})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/fan_note":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                name = (data.get("name") or "").strip()
                if not name:
                    self._send({"ok": False, "error": "缺少风扇名称"}, 400)
                    return
                saved = save_fan_note(name, data.get("note", ""))
                self._send({"ok": True, "name": name, "note": saved.get("note", "")})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/fan_calibrate":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                name = (data.get("name") or "").strip()
                if not name:
                    self._send({"ok": False, "error": "缺少风扇名称"}, 400)
                    return
                max_rpm = _calibrate_fan_max_rpm(name)
                self._send({"ok": True, "name": name, "max_rpm": max_rpm})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/service":
            # 后台服务控制: {"action": "restart"|"stop"} —— 响应发出后延迟执行
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                action = data.get("action")
                if action == "restart":
                    threading.Thread(target=_restart_service, daemon=True).start()
                    self._send({"ok": True, "message": "服务即将重启 (几秒后自动恢复, 请稍候)"})
                elif action == "stop":
                    threading.Thread(target=_stop_service, daemon=True).start()
                    self._send({"ok": True, "message": "服务已关闭"})
                else:
                    self._send({"ok": False, "error": "未知 action"}, 400)
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/theme":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                resp = {"ok": True}
                if "theme" in data:
                    saved = save_theme_config(data.get("theme", "light"))
                    if saved is None:
                        self._send({"ok": False, "error": "保存失败"}, 500)
                        return
                    resp["theme"] = saved
                if "last_tab" in data:
                    saved_tab = save_last_tab_config(data.get("last_tab", "light"))
                    if saved_tab is None:
                        self._send({"ok": False, "error": "保存失败"}, 500)
                        return
                    resp["last_tab"] = saved_tab
                if "lang" in data:
                    saved_lang = save_lang_config(data.get("lang", "zh"))
                    if saved_lang is None:
                        self._send({"ok": False, "error": "保存失败"}, 500)
                        return
                    resp["lang"] = saved_lang
                self._send(resp)
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/autostart":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                enabled = bool(data.get("enabled", False))
                ok, msg = apply_autostart(enabled)
                if not ok:
                    self._send({"ok": False, "error": msg, "enabled": load_autostart_config()})
                    return
                self._send({"ok": True, "enabled": load_autostart_config(),
                            "registry": is_registry_autostart(), "msg": msg})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/hide_console":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                enabled = bool(data.get("enabled", True))
                ok = save_hide_console_config(enabled)
                apply_hide_console(enabled)
                self._send({"ok": bool(ok), "enabled": load_hide_console_config()})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/music_audio":
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                global _MS_AUDIO_MODE, _MS_AUDIO_DEVICE
                am = data.get("audio_mode")
                if am is not None:
                    am = str(am).strip().lower()
                    if am not in ("auto", "loopback", "session"):
                        self._send({"ok": False, "error": "audio_mode 必须是 auto/loopback/session"}, 400)
                        return
                    _MS_AUDIO_MODE = am
                adv = data.get("audio_device")
                if adv is not None:
                    adv = str(adv).strip()
                    _MS_AUDIO_DEVICE = adv
                _ensure_loopback()  # 按新模式立即(重)开启/关闭回环捕获
                save_music_colors(_MS_BG_RGB, _MS_FG_RGB,
                                  audio_mode=_MS_AUDIO_MODE, audio_device=_MS_AUDIO_DEVICE)
                self._send({"ok": True,
                            "audio_mode": _MS_AUDIO_MODE,
                            "audio_device": _MS_AUDIO_DEVICE,
                            "loopback_available": bool(_loopback_available()),
                            "loopback_active": _MS_LOOPBACK is not None,
                            "loopback_device": (getattr(_MS_LOOPBACK, "device", "") or "") if _MS_LOOPBACK else "",
                            "note": "已切换音频源, 重启音乐同步以生效实时电平"})
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
        elif p.path == "/api/background":
            # 上传某套皮肤的背景图: {"data": "data:image/png;base64,...", "skin": "material"}
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length <= 0 or length > 40 * 1024 * 1024:
                    self._send({"ok": False, "error": "请求体为空或过大"}, 400)
                    return
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                skin = norm_bg_skin(data.get("skin")
                                    or (parse_qs(p.query).get("skin") or ["light"])[0])
                name = save_background_image(data.get("data") or "", skin)
                self._send({"ok": True, "name": name, "skin": skin,
                            "size": os.path.getsize(os.path.join(BG_DIR, name))})
            except ValueError as e:
                self._send({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._send({"ok": False, "error": str(e)}, 500)
        elif p.path == "/api/background/reset":
            # 仅恢复指定皮肤的默认背景, 其它皮肤不受影响
            try:
                skin = "light"
                length = int(self.headers.get("Content-Length", 0) or 0)
                if 0 < length < 4096:
                    try:
                        d = json.loads(self.rfile.read(length).decode("utf-8"))
                        skin = d.get("skin") or skin
                    except Exception:
                        pass
                skin = norm_bg_skin(skin or (parse_qs(p.query).get("skin") or ["light"])[0])
                clear_background(skin)
                self._send({"ok": True, "skin": skin})
            except Exception as e:
                self._send({"ok": False, "error": str(e)}, 500)
        else:
            self._send({"error": "not found"}, 404)

    def log_message(self, *args):
        pass


def log(msg):
    """pythonw(无控制台)下 sys.stdout 为 None, 安全输出避免崩溃。"""
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _dbg_apply(tag, mode, color_hex, targets, applied, skipped):
    """把每次灯光应用(手动 + 启动恢复)的设备级结果落盘, 便于无控制台时诊断
    '连接正常但灯不亮 / 改模式无效' 类问题。仅追加写, 文件很小。"""
    try:
        ts = time.strftime("%H:%M:%S")
        lines = ["[%s] %s mode=%s color=%s targets=%s"
                 % (ts, tag, mode, color_hex, targets)]
        for a in applied:
            lines.append("  OK  : %s" % a)
        for s in skipped:
            lines.append("  SKIP: %s" % s)
        if not applied and not skipped:
            lines.append("  (no devices touched)")
        with open(os.path.join(HERE, "_apply_dbg.log"), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def _stop_service():
    """延迟关闭服务: 先让 HTTP 响应发送完, 再退出进程。"""
    time.sleep(0.4)
    try:
        os._exit(0)
    except Exception:
        pass


def _restart_service():
    """延迟重启服务: 先拉起新进程(--wait-old 等本进程退出后再绑定端口), 再退出自己。"""
    import subprocess
    import sys
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    time.sleep(0.4)
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(HERE, "server.py"),
             "--wait-old", str(os.getpid())],
            cwd=HERE, creationflags=no_win, close_fds=True)
    except Exception:
        pass
    time.sleep(0.8)
    try:
        os._exit(0)
    except Exception:
        pass


def main():
    # 重启衔接: 新实例等旧进程退出后再绑定端口, 避免 Windows SO_REUSEADDR 双实例竞态
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--wait-old":
        try:
            old_pid = int(sys.argv[2])
            for _ in range(50):  # 最多等 10s
                try:
                    os.kill(old_pid, 0)  # 进程仍存在则不抛异常
                except Exception:
                    break
                time.sleep(0.2)
        except Exception:
            pass
    _hide_console_window()  # 先隐藏控制台, 再启动服务 (全屏游戏期间不出窗)
    load_fan_curves()       # 服务监听前预加载所有风扇曲线与校准转速, 避免首帧请求竞态
    httpd = ThreadingHTTPServer((WEB_HOST, WEB_PORT), Handler)
    # 启动后台线程: 等 OpenRGB/VIA 就绪后, 从 config.ini 恢复灯光
    threading.Thread(target=_restore_lighting_from_config, daemon=True).start()
    # 启动后台线程: 内存 SPD 开机实读一次 (之后永久复用缓存, 见 get_dram_spd)
    threading.Thread(target=get_dram_spd, daemon=True).start()
    # 启动光谱循环常驻驱动线程 (激活时由 /api/apply 或配置恢复触发)
    threading.Thread(target=_spectrum_worker, daemon=True).start()
    # 启动彩虹循环常驻驱动线程 (主板/内存纯 Direct 逐 LED 彩虹; 激活时由 /api/apply 或配置恢复触发)
    threading.Thread(target=_rainbow_worker, daemon=True).start()
    # 启动流光常驻驱动线程 (主板/内存/显卡逐 LED 渐变 + 键鼠同步; 关闭浏览器后仍持续流动)
    threading.Thread(target=_flow_worker, daemon=True).start()
    # 启动主板风扇策略曲线后台线程
    threading.Thread(target=_fan_curve_worker, daemon=True).start()
    log("WebRGB 灯光控制台已启动:")
    log("  -> http://%s:%d" % (WEB_HOST, WEB_PORT))
    log("  (请确保 OpenRGB 已开 SDK Server 并以管理员运行)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("\n已停止")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
