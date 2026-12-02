# -*- coding: utf-8 -*-
"""Logitech PRO 2 LIGHTSPEED 鼠标剩余电量 (只读 HID++ 2.0)。

经 LIGHTSPEED 接收器 VID_046D / PID_C543 的长报告接口 (usage 0x02, report 0x11)
向 device index 0x01 的 feature 0x07 发 func 1 查询, 返回帧 byte4 即电量百分比。
该读法已与 G HUB UI 交叉验证 (43% <-> 0x2B), 纯只读, 不写任何设备配置。

设计要点:
  - 缓存 600s: 电量变化慢, /api/devices 每 6s 轮询, 没必要每次都开 HID 句柄
    (G HUB / OpenRGB 共享同一接收器, 频繁开关会互相干扰)。
  - 独立线程 + 超时: hidapi 的 open/read 在驱动异常时可能无限阻塞, 用看门狗线程隔离,
    超时返回 None, 绝不拖死调用方 (与 server.py 的 _kb_call 同思路)。
  - 失败静默降级: 读不到返回 None, 前端显示 '—', 不影响设备状态卡其它部分。

外部接口:
    read_battery(force=False) -> dict | None
        {"level": 43, "charging": False, "raw": "11 01 07 18 2B 04 00 00", "ts": ...}
"""
import os
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
# pyhidapi (hid) 需要能找到 hidapi.dll —— 与 keyboard_control.py 同款处理
try:
    os.add_dll_directory(_HERE)
except Exception:
    pass
os.environ["PATH"] = _HERE + os.pathsep + os.environ.get("PATH", "")

VID, PID = 0x046D, 0xC543
SWID = 0x08
DEV_INDEX = 0x01
FEATURE = 0x07
FUNC = 0x01

_CACHE = {"ts": 0.0, "data": None}
_CACHE_TTL = 600.0
_LOCK = threading.Lock()
_HAS_HID = None


def _load_hid():
    global _HAS_HID
    if _HAS_HID is None:
        try:
            import hid  # noqa: F401
            _HAS_HID = True
        except Exception:
            _HAS_HID = False
    return _HAS_HID


def _read_once():
    """同步执行一次 HID++ 查询。返回 dict 或 None。仅供看门狗线程内部调用。"""
    if not _load_hid():
        return None
    import hid
    devs = hid.enumerate()
    paths = [d for d in devs if d.get("vendor_id") == VID and d.get("product_id") == PID
             and d.get("usage_page") == 0xFF00 and d.get("usage") == 0x0002]
    if not paths:
        return None
    h = None
    try:
        h = hid.Device(path=paths[0]["path"])
        h.nonblocking = True
        pkt = bytes([0x11, DEV_INDEX, FEATURE,
                     ((FUNC & 0x0F) << 4) | (SWID & 0x0F)] + [0] * 16)
        end = time.time() + 2.0
        reply = None
        while time.time() < end:
            h.write(pkt)
            wait_until = time.time() + 0.25
            while time.time() < wait_until:
                r = h.read(64, timeout=10)
                if r and len(r) >= 7 and r[0] == 0x11 and (r[3] & 0x0F) == SWID:
                    if r[1] == DEV_INDEX and r[2] == FEATURE and ((r[3] >> 4) & 0x0F) == FUNC:
                        reply = r
                        break
                time.sleep(0.004)
            if reply:
                break
            time.sleep(0.02)
        if not reply:
            return None
        level = reply[4]
        if not (0 <= level <= 100):
            return None
        # byte5 疑为下一档阈值; byte6 高位=充电状态 (0x01 放电, 具体语义未完全验证)
        charging = bool(reply[6] & 0x01) and level >= 100  # 保守: 仅满电且标志位置位才算充电
        return {"level": level, "charging": charging,
                "raw": " ".join("%02X" % b for b in reply[:8]), "ts": time.time()}
    except Exception:
        return None
    finally:
        if h is not None:
            try:
                h.close()
            except Exception:
                pass


def _read_with_timeout(timeout=3.0):
    """在守护线程里跑 _read_once, 超时返回 None, 不阻塞调用方。"""
    box = {}

    def worker():
        try:
            box["r"] = _read_once()
        except Exception:
            box["r"] = None

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("r")


def read_battery(force=False):
    """带缓存的电量读取。失败返回 None (前端降级)。"""
    with _LOCK:
        now = time.time()
        if not force and _CACHE["data"] is not None and (now - _CACHE["ts"]) < _CACHE_TTL:
            return _CACHE["data"]
        data = _read_with_timeout()
        if data is not None:
            _CACHE["data"] = data
            _CACHE["ts"] = now
        return data


if __name__ == "__main__":
    import json
    print(json.dumps(read_battery(force=True), ensure_ascii=False))
