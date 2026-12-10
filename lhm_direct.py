# -*- coding: utf-8 -*-
"""直接加载 LibreHardwareMonitorLib.dll 读取 CPU/GPU 实时传感器。

不依赖 LibreHardwareMonitor 进程、不依赖 WMI 服务。
需要 pythonnet (pip install pythonnet) + 本目录下的 LibreHardwareMonitor\\LibreHardwareMonitorLib.dll
本机进程需管理员权限才能读到 CPU 温度/功耗 (MSR)。

线程安全: 所有访问用 _LOCK 保护 (pythonnet netfx 模式下避免跨线程访问 .NET 对象)。
"""
import os
import sys
import threading
import time

import clr  # pythonnet

_LOCK = threading.Lock()
_COMP = None
_INIT_FAILED = False  # 初始化失败过一次就不再重试 (避免每次请求都卡在重试上)
_LAST = {}          # 最近一次完整快照
_LAST_T = 0.0
_REFRESH_MS = 600   # LHM 轮询周期参考值
_SEEN_FANS = set()  # 曾经转过或配置过曲线的风扇名 (0 RPM 停转时仍保留卡片与曲线)

# DLL 目录: 相对本脚本所在目录, 不写死绝对路径 (便于整体迁移/部署)
_HERE = os.path.dirname(os.path.abspath(__file__))
_DLL_DIR = os.path.join(_HERE, "LibreHardwareMonitor")


def _ensure():
    """惰性初始化: 只做一次 Computer.Open()。失败后不再重试。"""
    global _COMP, _INIT_FAILED
    if _COMP is None and not _INIT_FAILED:
        try:
            sys.path.insert(0, _DLL_DIR)
            clr.AddReference("LibreHardwareMonitorLib")
            from LibreHardwareMonitor.Hardware import Computer
            comp = Computer()
            comp.IsCpuEnabled = True
            comp.IsGpuEnabled = True
            comp.IsMotherboardEnabled = True  # 主板风扇/水泵传感器
            comp.IsMemoryEnabled = True      # 每 DIMM 温度/容量 (SMBIOS/SPD)
            comp.Open()
            _COMP = comp
            time.sleep(1.0)  # 等首轮硬件轮询完成
        except Exception:
            _INIT_FAILED = True
            _COMP = None
    return _COMP


def _read():
    """读取一次硬件快照 (调用方需已持有 _LOCK)。"""
    comp = _ensure()
    for hw in comp.Hardware:
        hw.Update()

    cpu = {"name": None, "freq_mhz": None, "temp": None, "power": None, "util": None}
    gpu = {"name": None, "core_mhz": None, "mem_mhz": None, "temp": None, "power": None,
           "util": None, "fan_pct": None, "fan_rpm": None}
    fans = []  # 主板风扇/水泵: {"name": ..., "rpm": ...} (仅转速 > 0)
    dimms = []  # 每 DIMM: {"slot": "DIMM 1", "temp": 42.8, "capacity_gb": 16.0}

    for hw in comp.Hardware:
        ht = str(hw.HardwareType)
        sensors = list(hw.Sensors)
        for sub in hw.SubHardware:
            sub.Update()
            sensors += list(sub.Sensors)

        if ht == "Cpu":
            cpu["name"] = hw.Name  # 型号: Intel Core i9-14900K
            freq_max = 0.0
            # 性能优化: 先按类型/名称过滤, 只对命中的传感器取 Value (减少 .NET 编组开销)
            for s in sensors:
                st = str(s.SensorType)
                nm = s.Name or ""
                if st == "Clock" and (nm.startswith("P-Core") or nm.startswith("E-Core")):
                    v = s.Value
                    if v is not None:
                        freq_max = max(freq_max, float(v))
                elif st == "Temperature" and nm == "CPU Package":
                    v = s.Value
                    if v is not None:
                        cpu["temp"] = round(float(v), 1)
                elif st == "Power" and nm == "CPU Package":
                    v = s.Value
                    if v is not None:
                        cpu["power"] = round(float(v), 1)
                elif st == "Load" and nm == "CPU Total":
                    v = s.Value
                    if v is not None:
                        cpu["util"] = round(float(v), 1)
            if freq_max > 0:
                cpu["freq_mhz"] = int(round(freq_max))

        elif ht == "GpuNvidia" or ht == "GpuAmd" or ht == "GpuIntel":
            gpu["name"] = hw.Name  # 型号: NVIDIA GeForce RTX 5090 D v2
            for s in sensors:
                st = str(s.SensorType)
                nm = s.Name or ""
                if st == "Clock" and "Core" in nm:
                    v = s.Value
                    if v is not None:
                        gpu["core_mhz"] = int(round(float(v)))
                elif st == "Clock" and "Mem" in nm:
                    v = s.Value
                    if v is not None:
                        gpu["mem_mhz"] = int(round(float(v)))
                elif st == "Temperature" and "Core" in nm:
                    v = s.Value
                    if v is not None:
                        gpu["temp"] = round(float(v), 1)
                elif st == "Power" and "Package" in nm:
                    v = s.Value
                    if v is not None:
                        gpu["power"] = round(float(v), 1)
                elif st == "Load" and "Core" in nm:
                    v = s.Value
                    if v is not None:
                        gpu["util"] = round(float(v), 1)
                elif st == "Fan" and "GPU" in nm:
                    # GPU 风扇转速 (RPM), 多风扇取最高
                    v = s.Value
                    if v is not None:
                        rpm = int(round(float(v)))
                        if gpu["fan_rpm"] is None or rpm > gpu["fan_rpm"]:
                            gpu["fan_rpm"] = rpm
                elif st == "Control" and "GPU" in nm:
                    # GPU 风扇控制百分比 (%), 多风扇取最高
                    v = s.Value
                    if v is not None:
                        pct = round(float(v), 1)
                        if gpu["fan_pct"] is None or pct > gpu["fan_pct"]:
                            gpu["fan_pct"] = pct

        elif ht == "Motherboard":
            # 风扇/水泵转速 (含 sub 如 Nuvoton NCT6798D), 仅收集转速 > 0; 同时匹配 Control%
            ctrl_pcts = {}
            for s in sensors:
                if str(s.SensorType) == "Control":
                    nm = s.Name or ""
                    v = s.Value
                    if v is not None:
                        ctrl_pcts[nm] = round(float(v), 1)
            for s in sensors:
                st = str(s.SensorType)
                if st != "Fan":
                    continue
                nm = s.Name or ""
                v = s.Value
                if v is not None:
                    rpm_f = float(v)
                    if rpm_f > 0:
                        _SEEN_FANS.add(nm)
                    if rpm_f > 0 or nm in _SEEN_FANS:
                        fans.append({
                            "name": nm,
                            "rpm": int(round(rpm_f)),
                            "pct": ctrl_pcts.get(nm),
                        })

        elif ht == "Memory":
            # 物理 DIMM: LHM 硬件名 "Brand - Model (#N)"; 传感器 "DIMM #N"=温度, "Capacity"=容量(GB)
            # (Virtual/Total Memory 是系统级占用, 非物理条, 跳过)
            if (hw.Name or "").startswith(("Virtual", "Total")):
                continue
            slot, temp, cap = None, None, None
            for s in sensors:
                st = str(s.SensorType)
                nm = s.Name or ""
                v = s.Value
                if v is None:
                    continue
                if st == "Temperature" and nm.startswith("DIMM"):
                    # "DIMM #1" -> "DIMM 1"
                    slot = "DIMM " + (nm.split("#")[-1].strip() if "#" in nm
                                      else nm.replace("DIMM", "").strip())
                    temp = round(float(v), 1)
                elif st == "Data" and nm == "Capacity":
                    cap = round(float(v), 1)
            if temp is not None:
                dimms.append({"slot": slot or (hw.Name or "DIMM"),
                              "temp": temp, "capacity_gb": cap})

    # 散热排序: CPU Fan 类最前, 其余按名称字母序 (稳定顺序, 避免前端曲线 key 抖动)
    def fan_key(f):
        n = f["name"].lower()
        if "cpu" in n and "fan" in n:
            return (0, n)
        return (1, n)
    fans.sort(key=fan_key)

    # DIMM 按槽位号排序 (稳定顺序)
    def dimm_key(d):
        n = d["slot"].split()[-1]
        return int(n) if n.isdigit() else 99
    dimms.sort(key=dimm_key)

    return {"cpu": cpu, "gpu": gpu, "fans": fans, "mem": {"dimms": dimms}}


def get_status():
    """返回最近快照, 带轻量缓存 (避免每次请求都同步读硬件)。失败返回 None。"""
    global _LAST, _LAST_T
    try:
        with _LOCK:
            now = time.time()
            if _COMP is None or now - _LAST_T > 0.4:
                _LAST = _read()
                _LAST_T = now
            return dict(_LAST)
    except Exception:
        return None


def _find_fan_control(comp, fan_name):
    """在 Motherboard 及其 SubHardware 中查找指定名称的风扇 Control 对象 (需已持有 _LOCK)。"""
    for hw in comp.Hardware:
        if str(hw.HardwareType) != "Motherboard":
            continue
        for s in hw.Sensors:
            if str(s.SensorType) == "Control" and (s.Name or "") == fan_name:
                return getattr(s, "Control", None)
        for sub in hw.SubHardware:
            for s in sub.Sensors:
                if str(s.SensorType) == "Control" and (s.Name or "") == fan_name:
                    return getattr(s, "Control", None)
    return None


def mark_seen_fans(names):
    """把已保存过曲线的风扇名加入 _SEEN_FANS, 即使重启时停转也能保留显示。"""
    for n in (names or []):
        if n:
            _SEEN_FANS.add(str(n))


def set_fan_duty(fan_name, pct):
    """设置主板指定风扇占空比 (0..100%)。成功返回 True。"""
    try:
        if fan_name:
            _SEEN_FANS.add(str(fan_name))
        val = float(max(0.0, min(100.0, float(pct))))
        with _LOCK:
            comp = _ensure()
            if comp is None:
                return False
            ctrl = _find_fan_control(comp, fan_name)
            if ctrl is None:
                return False
            ctrl.SetSoftware(val)
            return True
    except Exception:
        return False


def reset_fan_default(fan_name):
    """恢复主板指定风扇为 BIOS/默认温控模式。成功返回 True。"""
    try:
        with _LOCK:
            comp = _ensure()
            if comp is None:
                return False
            ctrl = _find_fan_control(comp, fan_name)
            if ctrl is None:
                return False
            ctrl.SetDefault()
            return True
    except Exception:
        return False


def close():
    """关闭硬件访问 (进程退出时)。"""
    global _COMP
    with _LOCK:
        if _COMP is not None:
            try:
                _COMP.Close()
            except Exception:
                pass
            _COMP = None


if __name__ == "__main__":
    s = get_status()
    print("CPU:", s["cpu"])
    print("GPU:", s["gpu"])
