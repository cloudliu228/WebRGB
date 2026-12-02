#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VIA 键盘灯光控制 (usevia.app 同协议, 走 USB HID, 与 OpenRGB 完全无关)

机制:
    VIA 键盘固件通过 USB HID (usage_page=0xFF60) 接收灯光指令。本模块直接用
    pyhidapi(`hid`) 与键盘通信, 不再依赖 via-lighting-api —— 因为该库有两个致命问题:
      1) 每条指令都 重新 open / close HID 句柄, 而很多键盘在句柄关闭后会重新锁住
         自定义指令通道, 导致后续指令被静默忽略 (键盘"收得到但不亮");
      2) 从没发过 VIA 的 "OPEN 解锁" 握手。
    本模块改为: 用【单一 HID 句柄】打开设备 -> 发 OPEN 解锁 -> 在同一连接内连续
    下发 亮度/效果/速度/颜色 -> 最后关闭。这才是 VIA 灯光可控的稳定写法。

使用前:
    1) 确认键盘在 usevia.app 有 "Lighting" 标签页(说明固件暴露了 VIA 灯光子协议)
    2) 用本机 Python 装好 HID 库:  pip install hid  (hidapi 的 Python 包)
    3) 用 Python 控键盘时, 先关掉 usevia.app 网页或其它占用该 HID 的程序
       (VIA 键盘同一时刻只能被一个 HID 客户端占用, 否则 open_path 会报访问被拒绝)
"""

import os
import colorsys

# 让 pyhidapi(hid) 能按名字 LoadLibrary('hidapi.dll') —— 把本模块所在目录加入 DLL 搜索路径,
# 否则 server 由 start_rgb.ps1 以非本目录为 cwd (如 C:\Windows\System32) 拉起时找不到 dll。
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
try:
    os.add_dll_directory(_THIS_DIR)
except Exception:
    pass

try:
    import hid
    HAS_VIA = True
except Exception:
    HAS_VIA = False

# 显式指定键盘 VID/PID(留空则自动扫描)。也可设环境变量 VIA_VID / VIA_PID。
VIA_VID = int(os.environ.get("VIA_VID", "0"), 0) if os.environ.get("VIA_VID") else None
VIA_PID = int(os.environ.get("VIA_PID", "0"), 0) if os.environ.get("VIA_PID") else None

# VIA HID 特征
VIA_USAGE_PAGE = 0xFF60
VIA_INTERFACE = 1

# VIA raw HID 命令头 (32 字节定长包, 见 QMK via.c 的 id_custom_set_value)
CUSTOM_SET_VALUE = 0x07
CHANNEL_RGB_MATRIX = 0x03   # per-key rgb (主键灯)
CHANNEL_RGBLIGHT = 0x02     # Logo RGB (灯条, rgblight)
VAL_BRIGHTNESS = 0x01
VAL_EFFECT = 0x02
VAL_EFFECT_SPEED = 0x03
VAL_COLOR = 0x04
OPEN_CMD = 0x01  # VIA OPEN 解锁(同一连接内首选一次即可)

# ---------------------------------------------------------------------------
# EVO80 固件真实效果枚举 (来自 VIA_Mapping_Evo80.json, 2026-08-19 抓取)
# ---------------------------------------------------------------------------
# per-key rgb (RGB Matrix 通道 3) —— 标准 QMK 枚举 + 固件自定义扩展, 0-49
EFFECTS = {
    "none": 0,
    "solid_color": 1,
    "alphas_mods": 2,
    "gradient_up_down": 3,
    "gradient_left_right": 4,
    "breathing": 5,
    "band_sat": 6,
    "band_val": 7,
    "band_pinwheel_sat": 8,
    "band_pinwheel_val": 9,
    "band_spiral_sat": 10,
    "band_spiral_val": 11,
    "cycle_all": 12,
    "cycle_left_right": 13,
    "cycle_up_down": 14,
    "cycle_out_in": 15,
    "cycle_out_in_dual": 16,
    "rainbow_moving_chevron": 17,
    "cycle_pinwheel": 18,
    "cycle_spiral": 19,
    "dual_beacon": 20,
    "rainbow_beacon": 21,
    "rainbow_pinwheels": 22,
    "flower_blooming": 23,
    "raindrops": 24,
    "jellybean_raindrops": 25,
    "hue_breathing": 26,
    "hue_pendulum": 27,
    "hue_wave": 28,
    "pixel_fractal": 29,
    "pixel_flow": 30,
    "pixel_rain": 31,
    "typing_heatmap": 32,
    "digital_rain": 33,
    "solid_reactive": 34,
    "solid_reactive_wide": 35,
    "solid_reactive_multiwide": 36,
    "solid_reactive_cross": 37,
    "solid_reactive_multicross": 38,
    "solid_reactive_nexus": 39,
    "solid_reactive_multinexus": 40,
    "splash": 41,
    "multisplash": 42,
    "solid_splash": 43,
    "solid_multisplash": 44,
    "starlight": 45,
    "starlight_smooth": 46,
    "starlight_dual_hue": 47,
    "starlight_dual_sat": 48,
    "riverflow": 49,
}

# Logo RGB (rgblight 通道 2) —— 即 usevia.app Lighting -> Logo RGB 的 Effect 下拉
LOGO_EFFECTS = {
    "none": 0,
    "wave": 1,
    "wave1": 2,
    "wave2": 3,
    "fixed wave": 4,
    "wave rgb": 5,
    "spectrum": 6,
    "breathe": 7,
    "breathe rgb": 8,
    "light": 9,
}

# 让键盘灯光效果与 Aura(主板/内存)控制的 9 种模式"一致"。
# 键: Aura 模式名(与网页 MODES 完全一致); 值: (per-key 效果名, per-key 是否用颜色,
#      Logo RGB 效果名, Logo RGB 是否用颜色)。
AURA_TO_VIA = {
    "Direct":         ("solid_color",      True,  "light",        True),   # 直显纯色
    "Off":            ("none",             False, "none",         False),  # 关闭
    "Static":         ("solid_color",      True,  "light",        True),   # 静态
    "Breathing":      ("breathing",        True,  "breathe",      True),   # 呼吸
    "Flashing":       ("starlight",          True,  "breathe",      False),  # 闪烁(星光自动闪烁 + 灯条呼吸)
    "Spectrum Cycle": ("cycle_all",        False, "spectrum",     False),  # 光谱循环
    "Rainbow":        ("rainbow_moving_chevron", False, "wave rgb", False),  # 彩虹
    "Chase Fade":     ("band_sat",         False, "wave",         False),  # 追逐渐隐 -> 移动光带
    "Chase":          ("cycle_left_right", False, "wave1",        False),  # 追逐 -> 左右循环
    "Light Flow":     ("solid_color",        True,  "light",        True),   # 流光: 切 solid_color, 由实时通道逐帧在 c1↔c2 单色流动(不用固件渐变, 因其不收双色)
}

# 最近一次应用到键盘的状态(供网页状态展示)
LAST_KB = {}


def _rgb_to_hsv(rgb):
    h, s, v = colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    return int(h * 255), int(s * 255), int(v * 255)


def list_via_devices():
    """扫描所有 VIA (usage_page=0xFF60) HID 设备, 返回 vid/pid/路径 候选。"""
    out = []
    if not HAS_VIA:
        return out
    for d in hid.enumerate():
        if d.get("usage_page") == VIA_USAGE_PAGE:
            p = d.get("path")
            out.append({
                "vid": d.get("vendor_id"),
                "pid": d.get("product_id"),
                "interface": d.get("interface_number"),
                "manufacturer": d.get("manufacturer_string"),
                "product": d.get("product_string"),
                "path": p.hex() if isinstance(p, (bytes, bytearray)) else str(p),
            })
    return out


def _find_path(vid, pid):
    """按 vid/pid 找到设备路径; 优先选 interface_number==1 的 VIA 接口。"""
    cands = [d for d in hid.enumerate()
             if d.get("usage_page") == VIA_USAGE_PAGE
             and d.get("vendor_id") == vid
             and (pid is None or d.get("product_id") == pid)]
    if not cands:
        return None
    for d in cands:
        if d.get("interface_number") == VIA_INTERFACE:
            return d.get("path")
    return cands[0].get("path")


def _resolve_target():
    if VIA_VID and VIA_PID:
        return VIA_VID, VIA_PID
    devs = list_via_devices()
    if not devs:
        raise RuntimeError(
            "未找到 VIA 设备(usage_page=0xFF60)。请确认: 键盘已连接; "
            "在 usevia.app 能识别; 且已关闭其它占用该 HID 的程序(如 usevia.app 网页)。"
        )
    return devs[0]["vid"], devs[0]["pid"]


def _send(h, packet):
    """发送 VIA 命令: 标准 QMK raw HID 帧 = [长度][命令][参数...], 填到 32 字节。

    关键: QMK raw_hid_receive 的 data[0] 是消息长度, 命令从 data[1] 开始。
    之前漏了长度前缀导致固件把命令字节误当长度, 全部错位。
    """
    frame = [len(packet)] + list(packet) + [0] * (32 - 1 - len(packet))
    # pyhidapi 的 Device.write 直接把 data 传给 C 的 hid_write(第2参 argtype=c_char_p),
    # 只接受 bytes; 传 list 会报 "argument 2: TypeError: wrong type"。这里转成 bytes。
    return h.write(bytes(frame))


def set_keyboard_by_aura_mode(mode_name="Static", color=(255, 0, 0),
                              brightness=255, speed=127):
    """按 Aura 模式名控制键盘, 使键盘效果与主板/内存保持一致。

    关键: 全程用【单一 HID 句柄】, 先 OPEN 解锁, 再连续下发指令, 最后关闭。
    这修复了 via-lighting-api 库"每条指令重开句柄导致键盘忽略指令"的问题。

    mode_name: 网页 MODES 里的 Aura 模式名(Direct/Off/Static/...)。
    color/brightness/speed: RGB 三元组 / 0-255 / 0-255。
    """
    if not HAS_VIA:
        raise RuntimeError("hid 库未安装 (pip install hid)")
    mapping = AURA_TO_VIA.get(mode_name)
    if mapping is None:
        eff_name, use_color = "solid_color", True
        logo_name, logo_color = "light", True
    else:
        eff_name, use_color, logo_name, logo_color = mapping
    eff_id = EFFECTS.get(eff_name, EFFECTS["solid_color"])
    logo_id = LOGO_EFFECTS.get(logo_name, LOGO_EFFECTS["none"])

    vid, pid = _resolve_target()
    path = _find_path(vid, pid)
    if path is None:
        raise RuntimeError("已找到 VIA 设备但未解析到 HID 路径(vid=%s pid=%s)" % (hex(vid), hex(pid)))

    hue, sat, _val = _rgb_to_hsv([int(c) for c in color])
    h = hid.Device(path=path)
    try:
        # 1) OPEN 解锁/协议版本查询 (Device 构造时即按 path 打开)
        _send(h, [OPEN_CMD])
        # 2) per-key rgb (主键灯, RGB Matrix 通道 3)
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT, int(eff_id)])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT_SPEED, int(speed)])
        if use_color and eff_id != 0:
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_COLOR, hue, sat])
        # 3) Logo RGB (灯条, rgblight 通道 2) —— 与 usevia.app 的 Lighting 菜单一致
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT, int(logo_id)])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT_SPEED, int(speed)])
        if logo_color and logo_id not in (0, 1, 2, 3, 5, 6, 8):
            # usevia 映射: none/wave/wave1/wave2/wave rgb/spectrum/breathe rgb 无颜色控件
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_COLOR, hue, sat])
        # 4) 亮度放最后, 确保最终可见 (两个通道都设)
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, int(brightness)])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, int(brightness)])
    finally:
        h.close()

    res = {
        "aura_mode": mode_name,
        "via_effect": eff_name,
        "effect_id": eff_id,
        "logo_effect": logo_name,
        "logo_id": logo_id,
        "color": [int(c) for c in color],
        "brightness": int(brightness),
        "speed": int(speed),
    }
    LAST_KB.clear()
    LAST_KB.update(res)
    return res


def set_keyboard(effect_name="solid_color", color=(255, 0, 0), brightness=255, speed=127):
    """直接指定 per-key 效果名控制键盘(供调试/扩展用)。"""
    if effect_name not in EFFECTS:
        raise RuntimeError("未知 VIA 效果: %s" % effect_name)
    return set_keyboard_by_aura_mode(
        AURA_TO_VIA_REVERSE.get(effect_name, "Static"), color, brightness, speed)


# 反向映射(per-key 效果名 -> Aura 模式名), 供 set_keyboard 使用
AURA_TO_VIA_REVERSE = {v[0]: k for k, v in AURA_TO_VIA.items()}


def keyboard_status():
    """返回本机 VIA 键盘的可用性与最近状态(供网页展示)。"""
    if not HAS_VIA:
        return {"has_via": False, "available": False, "count": 0,
                "last": dict(LAST_KB) if LAST_KB else None}
    try:
        devs = list_via_devices()
    except Exception:
        devs = []
    product = None
    if devs:
        product = devs[0].get("product") or None
    return {"has_via": HAS_VIA, "available": len(devs) > 0, "count": len(devs),
            "product": product, "vid": devs[0].get("vid") if devs else None,
            "pid": devs[0].get("pid") if devs else None,
            "last": dict(LAST_KB) if LAST_KB else None}


# ---------------------------------------------------------------------------
# 实时颜色通道 (Real-time color channel)
# 用于光谱循环等需要【高频下发颜色】的场景。与 set_keyboard_by_aura_mode 不同,
# 这里维持一个【常驻 HID 句柄】: 首次建立时切到 solid_color(+light), 之后每帧
# 只下发颜色, 不再 open/close 句柄 —— 避免逐帧开关句柄导致键盘锁死
# (见本模块头部说明: VIA 键盘同一时刻只能被一个 HID 客户端占用, 句柄关闭后
#  自定义指令通道可能被锁住, 后续指令被静默忽略)。
# 这样键盘的实时颜色就与主板/内存的 Direct 逐帧下发保持同色同步变化。
# ---------------------------------------------------------------------------
import threading as _kb_threading
_rt_lock = _kb_threading.Lock()
_rt_h = None
_rt_brightness = 255


def rt_open():
    """建立常驻 HID 句柄并切到 solid_color(+light)。已建立则直接返回 True。"""
    global _rt_h
    if _rt_h is not None:
        return True
    if not HAS_VIA:
        return False
    try:
        vid, pid = _resolve_target()
        path = _find_path(vid, pid)
        if path is None:
            return False
        h = hid.Device(path=path)
        _send(h, [OPEN_CMD])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT, EFFECTS["solid_color"]])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT, LOGO_EFFECTS["light"]])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, _rt_brightness])
        _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, _rt_brightness])
        _rt_h = h
        return True
    except Exception:
        _rt_h = None
        return False


def rt_close():
    """关闭常驻 HID 句柄, 释放键盘占用(供其它模式/程序接管)。"""
    global _rt_h
    with _rt_lock:
        if _rt_h is not None:
            try:
                _rt_h.close()
            except Exception:
                pass
            _rt_h = None


def set_keyboard_rt_color(color, brightness=None):
    """实时更新键盘颜色(常驻句柄)。失败自动重开。用于光谱循环与主板/内存同步。

    color: RGB 三元组; brightness: 可选 0-255。键盘以 HSV 接收颜色, 故只取色相/饱和,
    与主板/内存的彩虹同色相 -> 整机同步变色。
    """
    global _rt_brightness, _rt_h
    if not HAS_VIA:
        return
    if brightness is not None:
        _rt_brightness = int(brightness)
    with _rt_lock:
        if not rt_open():
            return
        h = _rt_h
        hue, sat, _v = _rgb_to_hsv([int(c) for c in color])
        try:
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_COLOR, hue, sat])
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_COLOR, hue, sat])
            if brightness is not None:
                _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, _rt_brightness])
                _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, _rt_brightness])
        except Exception:
            # 句柄失效, 关闭, 下次迭代自动重建
            try:
                h.close()
            except Exception:
                pass
            _rt_h = None


def set_keyboard_rt_brightness(brightness):
    """实时更新键盘亮度(常驻句柄)。用于呼吸/闪烁的明暗同步: 色相由 rt_open 固定,
    此处仅逐帧调亮度通道, 与主板/内存的亮度变化完全同步。

    brightness: 0-255。
    """
    global _rt_brightness, _rt_h
    if not HAS_VIA:
        return
    _rt_brightness = max(0, min(255, int(brightness)))
    with _rt_lock:
        if not rt_open():
            return
        h = _rt_h
        try:
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, _rt_brightness])
            _send(h, [CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, _rt_brightness])
        except Exception:
            try:
                h.close()
            except Exception:
                pass
            _rt_h = None
