"""NVAPI I2C direct RGB control for Colorful iGame GPUs (V2 122-byte protocol).

Used as a seamless fallback in WebRGB when OpenRGB does not yet recognize
newer Colorful PCI IDs (e.g. iGame GeForce RTX 5090 D v2, 10DE:2B8C / 7377:1200).
"""

import ctypes
import threading
import time
from openrgb import utils

COLORFUL_SUB_VEN = 0x7377
COLORFUL_I2C_ADDR = 0x61
COLORFUL_I2C_PORT = 1
COLORFUL_V2_LEDS = 38
COLORFUL_V2_VISIBLE_LEDS = 12  # Visible light-bar LEDs on iGame RTX 5090 D v2 (protocol still pads to 38)
COLORFUL_V2_LEN = 122  # 6-byte header + 38*3 RGB + 2-byte checksum

_NVAPI_LOCK = threading.Lock()
_CACHED_DEVICE = None
_PROBE_DONE = False


class _NV_I2C_INFO(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("displayMask", ctypes.c_uint32),
        ("bIsDDCPort", ctypes.c_uint8),
        ("i2cDevAddress", ctypes.c_uint8),
        ("pbI2cRegAddress", ctypes.POINTER(ctypes.c_uint8)),
        ("regAddrSize", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_uint8)),
        ("cbSize", ctypes.c_uint32),
        ("i2cSpeed", ctypes.c_uint32),
        ("i2cSpeedKhz", ctypes.c_uint32),
        ("portId", ctypes.c_uint8),
        ("bIsPortIdSet", ctypes.c_uint32),
    ]


class _NvapiBridge:
    """Thin ctypes wrapper over nvapi64.dll for GPU I2C reads/writes."""

    def __init__(self):
        nvapi = ctypes.WinDLL("nvapi64.dll")
        qi = nvapi.nvapi_QueryInterface
        qi.restype = ctypes.c_void_p
        qi.argtypes = [ctypes.c_uint32]

        def fn(fid, restype, argtypes):
            addr = qi(fid)
            if not addr:
                raise RuntimeError(f"Missing NVAPI function 0x{fid:08X}")
            return ctypes.CFUNCTYPE(restype, *argtypes)(addr)

        self._init = fn(0x0150E828, ctypes.c_int, [])
        self._enum_gpus = fn(
            0xE5AC921F, ctypes.c_int,
            [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)],
        )
        self._get_pci = fn(
            0x2DDFB66E, ctypes.c_int,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
             ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)],
        )
        self._get_name = fn(
            0xCEEE8E9F, ctypes.c_int,
            [ctypes.c_void_p, ctypes.c_char_p],
        )
        self._i2c_read = fn(
            0x4D7B0709, ctypes.c_int,
            [ctypes.c_void_p, ctypes.POINTER(_NV_I2C_INFO), ctypes.POINTER(ctypes.c_uint32)],
        )
        self._i2c_write = fn(
            0x283AC65A, ctypes.c_int,
            [ctypes.c_void_p, ctypes.POINTER(_NV_I2C_INFO), ctypes.POINTER(ctypes.c_uint32)],
        )

        if self._init() != 0:
            raise RuntimeError("NvAPI_Initialize failed")

        gpus = (ctypes.c_void_p * 64)()
        cnt = ctypes.c_uint32()
        if self._enum_gpus(gpus, ctypes.byref(cnt)) != 0 or cnt.value == 0:
            raise RuntimeError("No NVIDIA physical GPU found")
        self._gpus = [gpus[i] for i in range(cnt.value)]
        self._ver = ctypes.sizeof(_NV_I2C_INFO) | (3 << 16)

    def _make_info(self, addr, buf, size, port=COLORFUL_I2C_PORT):
        info = _NV_I2C_INFO()
        info.version = self._ver
        info.displayMask = 0
        info.bIsDDCPort = 0
        info.i2cDevAddress = (addr & 0x7F) << 1
        info.pbI2cRegAddress = None
        info.regAddrSize = 0
        info.pbData = buf
        info.cbSize = size
        info.i2cSpeed = 0xFFFF
        info.i2cSpeedKhz = 5  # NVAPI_I2C_SPEED_200KHZ (~5.5ms/pkt vs 160-236ms at 33/10kHz)
        info.portId = port
        info.bIsPortIdSet = 1
        return info

    def find_colorful_gpu(self):
        """Return (gpu_handle, display_name) if a Colorful V2 I2C GPU responds."""
        for gpu in self._gpus:
            dev_id = ctypes.c_uint32()
            sub_id = ctypes.c_uint32()
            rev_id = ctypes.c_uint32()
            ext_id = ctypes.c_uint32()
            if self._get_pci(gpu, ctypes.byref(dev_id), ctypes.byref(sub_id),
                             ctypes.byref(rev_id), ctypes.byref(ext_id)) != 0:
                continue
            sub_ven = sub_id.value & 0xFFFF
            if sub_ven != COLORFUL_SUB_VEN:
                continue

            # Handshake from OpenRGB ColorfulGPUControllerDetect
            pkt = (ctypes.c_uint8 * 6)(0xAA, 0xEF, 0x81, 0x02, 0x1C, 0x02)
            rbuf = (ctypes.c_uint8 * 16)()
            unk = ctypes.c_uint32()
            with _NVAPI_LOCK:
                w = self._i2c_write(gpu, ctypes.byref(self._make_info(COLORFUL_I2C_ADDR, pkt, 6)), ctypes.byref(unk))
                r = self._i2c_read(gpu, ctypes.byref(self._make_info(COLORFUL_I2C_ADDR, rbuf, 16)), ctypes.byref(unk))
            if w == 0 and r == 0 and rbuf[0] == 0xAA and rbuf[1] == 0xEF and rbuf[2] == 0x81:
                name_buf = ctypes.create_string_buffer(64)
                raw_name = "GeForce RTX GPU"
                if self._get_name(gpu, name_buf) == 0:
                    raw_name = name_buf.value.decode("utf-8", errors="replace").strip() or raw_name
                if raw_name.upper().startswith("NVIDIA "):
                    raw_name = raw_name[7:].strip()
                return gpu, f"iGame {raw_name}"
        return None, None

    def write_v2_colors(self, gpu, rgb_list):
        """Write 38-LED Colorful V2 122-byte packet over NVAPI I2C."""
        pkt = [0xAA, 0xEF, 0x01, 0x04, 0x88, 0x26]
        n = len(rgb_list)
        for i in range(COLORFUL_V2_LEDS):
            r, g, b = rgb_list[i % n] if n > 0 else (0, 0, 0)
            pkt.append(r & 0xFF)
            pkt.append(g & 0xFF)
            pkt.append(b & 0xFF)
        crc = sum(pkt)
        pkt.append(crc & 0xFF)
        pkt.append((crc >> 8) & 0xFF)

        arr = (ctypes.c_uint8 * COLORFUL_V2_LEN)(*pkt)
        unk = ctypes.c_uint32()
        with _NVAPI_LOCK:
            return self._i2c_write(
                gpu,
                ctypes.byref(self._make_info(COLORFUL_I2C_ADDR, arr, COLORFUL_V2_LEN)),
                ctypes.byref(unk),
            )


class _NvapiMode:
    def __init__(self, name, value, color_mode):
        self.name = name
        self.value = value
        self.color_mode = color_mode
        self.colors_max = 1
        self.colors = []


class _NvapiLED:
    def __init__(self, idx):
        self.name = f"GPU LED {idx + 1}"
        self.value = idx


class _NvapiZone:
    def __init__(self, dev):
        self._dev = dev
        self.name = "GPU"
        self.leds = [_NvapiLED(i) for i in range(COLORFUL_V2_VISIBLE_LEDS)]

    def set_color(self, col, fast=False):
        rgb = (int(col.red), int(col.green), int(col.blue))
        self._dev._apply_rgb_list([rgb] * COLORFUL_V2_LEDS, force=not fast)

    def set_colors(self, cols, fast=False):
        rgb_list = [(int(c.red), int(c.green), int(c.blue)) for c in cols]
        if not rgb_list:
            return
        self._dev._apply_rgb_list(rgb_list, force=not fast)


class NvapiColorfulGPUDevice:
    """Duck-typed openrgb.orgb.Device backed by NVAPI I2C Colorful V2."""

    def __init__(self, bridge, gpu, name):
        self._bridge = bridge
        self._gpu = gpu
        self.id = 9001
        self.name = name
        self.type = utils.DeviceType.GPU
        self.modes = [
            _NvapiMode("Direct", 0, utils.ModeColors.PER_LED),
            _NvapiMode("Static", 1, utils.ModeColors.PER_LED),
            _NvapiMode("Breathing", 2, utils.ModeColors.PER_LED),
            _NvapiMode("Spectrum Cycle", 3, utils.ModeColors.PER_LED),
            _NvapiMode("Rainbow", 4, utils.ModeColors.PER_LED),
            _NvapiMode("Off", 5, utils.ModeColors.NONE),
        ]
        self.active_mode = 0
        self.zones = [_NvapiZone(self)]
        self.leds = self.zones[0].leds
        self._last_rgb = None
        self.colors = [utils.RGBColor(0, 0, 0)] * COLORFUL_V2_VISIBLE_LEDS
        self._tx_lock = threading.Lock()
        self._tx_event = threading.Event()
        self._pending_rgb = None
        self._tx_thread = threading.Thread(target=self._tx_worker, daemon=True)
        self._tx_thread.start()

    def _tx_worker(self):
        """Async latest-frame-wins I2C writer with low thread priority so games are unaffected."""
        try:
            ctypes.windll.kernel32.SetThreadPriority(
                ctypes.windll.kernel32.GetCurrentThread(), -2  # THREAD_PRIORITY_LOWEST
            )
        except Exception:
            pass
        while True:
            self._tx_event.wait()
            while True:
                with self._tx_lock:
                    norm = self._pending_rgb
                    self._pending_rgb = None
                    if norm is None:
                        self._tx_event.clear()
                        break
                try:
                    self._bridge.write_v2_colors(self._gpu, norm)
                except Exception:
                    pass
                time.sleep(0.033)  # Cap GPU I2C at ~30Hz (~5.5ms work / 33ms rest = ~14% NVAPI duty)

    def _apply_rgb_list(self, rgb_list, force=False):
        if not rgb_list:
            return
        if len(rgb_list) >= COLORFUL_V2_LEDS:
            norm = list(rgb_list[:COLORFUL_V2_LEDS])
        elif len(rgb_list) == 1:
            norm = [rgb_list[0]] * COLORFUL_V2_LEDS
        else:
            tail = rgb_list[-1]
            norm = list(rgb_list) + [tail] * (COLORFUL_V2_LEDS - len(rgb_list))
        if not force and self._last_rgb is not None:
            if norm == self._last_rgb:
                return
            # Perceptual deadband: skip invisible <=2 RGB step changes unless going full-off
            if any(norm) and all(
                abs(a[0] - b[0]) <= 2 and abs(a[1] - b[1]) <= 2 and abs(a[2] - b[2]) <= 2
                for a, b in zip(norm, self._last_rgb)
            ):
                return
        self._last_rgb = norm
        self.colors = [utils.RGBColor(r, g, b) for r, g, b in norm[:COLORFUL_V2_VISIBLE_LEDS]]
        with self._tx_lock:
            self._pending_rgb = norm
            self._tx_event.set()

    def set_mode(self, mode):
        val = getattr(mode, "value", mode)
        self.active_mode = val
        name = getattr(mode, "name", "")
        if str(name).lower() == "off":
            self._apply_rgb_list([(0, 0, 0)], force=True)

    def set_color(self, col, fast=False):
        self.zones[0].set_color(col, fast=fast)

    def set_colors(self, cols, fast=False):
        self.zones[0].set_colors(cols, fast=fast)

    def show(self):
        pass


def get_gpu_device():
    """Probe once and return cached NvapiColorfulGPUDevice if present."""
    global _CACHED_DEVICE, _PROBE_DONE
    if _PROBE_DONE:
        return _CACHED_DEVICE
    _PROBE_DONE = True
    try:
        bridge = _NvapiBridge()
        gpu, name = bridge.find_colorful_gpu()
        if gpu is not None:
            _CACHED_DEVICE = NvapiColorfulGPUDevice(bridge, gpu, name)
            print(f"[gpu_rgb] Detected {name} via NVAPI I2C (port {COLORFUL_I2C_PORT}, 0x{COLORFUL_I2C_ADDR:02X})")
    except Exception as e:
        print(f"[gpu_rgb] NVAPI GPU probe skipped: {e}")
        _CACHED_DEVICE = None
    return _CACHED_DEVICE
