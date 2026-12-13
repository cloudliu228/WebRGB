use serde::Serialize;
use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const ORGB_HOST: &str = "127.0.0.1";
const ORGB_PORT: u16 = 6742;

const PKT_REQUEST_CONTROLLER_COUNT: u32 = 0;
const PKT_REQUEST_CONTROLLER_DATA: u32 = 1;
const PKT_REQUEST_PROTOCOL_VERSION: u32 = 40;
const PKT_SET_CLIENT_NAME: u32 = 50;
const PKT_DEVICE_LIST_UPDATED: u32 = 100;
const PKT_UPDATE_LEDS: u32 = 1050;
const PKT_UPDATE_ZONE_LEDS: u32 = 1051;
const PKT_UPDATE_MODE: u32 = 1101;

const FLAG_HAS_SPEED: u32 = 1 << 0;
const FLAG_HAS_DIRECTION_LR: u32 = 1 << 1;
const FLAG_HAS_DIRECTION_UD: u32 = 1 << 2;
const FLAG_HAS_DIRECTION_HV: u32 = 1 << 3;
const FLAG_HAS_BRIGHTNESS: u32 = 1 << 4;
const FLAG_HAS_MODE_SPECIFIC_COLOR: u32 = 1 << 6;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum DeviceType {
    Motherboard,
    Dram,
    Gpu,
    Cooler,
    LedStrip,
    Keyboard,
    Mouse,
    MouseMat,
    Headset,
    HeadsetStand,
    Gamepad,
    Light,
    Speaker,
    Virtual,
    Storage,
    Case,
    Microphone,
    Accessory,
    Keypad,
    Unknown,
}

impl DeviceType {
    pub fn from_i32(v: i32) -> Self {
        match v {
            0 => Self::Motherboard,
            1 => Self::Dram,
            2 => Self::Gpu,
            3 => Self::Cooler,
            4 => Self::LedStrip,
            5 => Self::Keyboard,
            6 => Self::Mouse,
            7 => Self::MouseMat,
            8 => Self::Headset,
            9 => Self::HeadsetStand,
            10 => Self::Gamepad,
            11 => Self::Light,
            12 => Self::Speaker,
            13 => Self::Virtual,
            14 => Self::Storage,
            15 => Self::Case,
            16 => Self::Microphone,
            17 => Self::Accessory,
            18 => Self::Keypad,
            _ => Self::Unknown,
        }
    }

    pub fn api_name(self) -> &'static str {
        match self {
            Self::Motherboard => "MOTHERBOARD",
            Self::Dram => "DRAM",
            Self::Gpu => "GPU",
            Self::Cooler => "COOLER",
            Self::LedStrip => "LEDSTRIP",
            Self::Keyboard => "KEYBOARD",
            Self::Mouse => "MOUSE",
            Self::MouseMat => "MOUSEMAT",
            Self::Headset => "HEADSET",
            Self::HeadsetStand => "HEADSET_STAND",
            Self::Gamepad => "GAMEPAD",
            Self::Light => "LIGHT",
            Self::Speaker => "SPEAKER",
            Self::Virtual => "VIRTUAL",
            Self::Storage => "STORAGE",
            Self::Case => "CASE",
            Self::Microphone => "MICROPHONE",
            Self::Accessory => "ACCESSORY",
            Self::Keypad => "KEYPAD",
            Self::Unknown => "UNKNOWN",
        }
    }

    pub fn target_key(self) -> Option<&'static str> {
        match self {
            Self::Motherboard | Self::LedStrip => Some("mb"),
            Self::Dram => Some("dram"),
            Self::Gpu => Some("gpu"),
            Self::Mouse => Some("mouse"),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct ModeInfo {
    pub id: i32,
    pub name: String,
    pub value: i32,
    pub flags: u32,
    pub speed_min: u32,
    pub speed_max: u32,
    pub brightness_min: u32,
    pub brightness_max: u32,
    pub colors_min: u32,
    pub colors_max: u32,
    pub speed: u32,
    pub brightness: u32,
    pub direction: u32,
    pub color_mode: u32,
    pub colors: Vec<[u8; 3]>,
}

#[derive(Debug, Clone)]
pub struct ZoneInfo {
    pub name: String,
    pub start_idx: usize,
    pub num_leds: usize,
}

#[derive(Debug, Clone)]
pub struct OrgbDevice {
    pub id: usize,
    pub name: String,
    pub dev_type: DeviceType,
    pub active_mode: i32,
    pub modes: Vec<ModeInfo>,
    pub zones: Vec<ZoneInfo>,
    pub num_leds: usize,
    pub colors: Vec<[u8; 3]>,
}

struct ByteReader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> ByteReader<'a> {
    fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }

    fn read_u8(&mut self) -> Result<u8, String> {
        if self.pos >= self.buf.len() {
            return Err("unexpected EOF".into());
        }
        let v = self.buf[self.pos];
        self.pos += 1;
        Ok(v)
    }

    fn read_u16(&mut self) -> Result<u16, String> {
        if self.pos + 2 > self.buf.len() {
            return Err("unexpected EOF".into());
        }
        let v = u16::from_le_bytes([self.buf[self.pos], self.buf[self.pos + 1]]);
        self.pos += 2;
        Ok(v)
    }

    fn read_u32(&mut self) -> Result<u32, String> {
        if self.pos + 4 > self.buf.len() {
            return Err("unexpected EOF".into());
        }
        let v = u32::from_le_bytes([
            self.buf[self.pos],
            self.buf[self.pos + 1],
            self.buf[self.pos + 2],
            self.buf[self.pos + 3],
        ]);
        self.pos += 4;
        Ok(v)
    }

    fn read_i32(&mut self) -> Result<i32, String> {
        Ok(self.read_u32()? as i32)
    }

    fn read_string(&mut self) -> Result<String, String> {
        let len = self.read_u16()? as usize;
        if len == 0 {
            return Ok(String::new());
        }
        if self.pos + len > self.buf.len() {
            return Err("unexpected EOF in string".into());
        }
        let slice = &self.buf[self.pos..self.pos + len];
        self.pos += len;
        let trimmed = slice.strip_suffix(&[0]).unwrap_or(slice);
        Ok(String::from_utf8_lossy(trimmed).to_string())
    }

    fn read_rgb(&mut self) -> Result<[u8; 3], String> {
        let r = self.read_u8()?;
        let g = self.read_u8()?;
        let b = self.read_u8()?;
        let _x = self.read_u8()?;
        Ok([r, g, b])
    }
}

fn push_string(out: &mut Vec<u8>, s: &str) {
    let bytes = s.as_bytes();
    let len = (bytes.len() + 1) as u16;
    out.extend_from_slice(&len.to_le_bytes());
    out.extend_from_slice(bytes);
    out.push(0);
}

pub struct OpenRgbClient {
    stream: TcpStream,
    proto_ver: u32,
    pub devices: Vec<OrgbDevice>,
    pub devices_dirty: bool,
}

impl OpenRgbClient {
    pub fn connect(name: &str, timeout: Duration) -> Result<Self, String> {
        let addr: SocketAddr = format!("{ORGB_HOST}:{ORGB_PORT}")
            .parse()
            .map_err(|e| format!("bad addr: {e}"))?;
        let stream = TcpStream::connect_timeout(&addr, timeout)
            .map_err(|e| format!("OpenRGB connect failed: {e}"))?;
        let _ = stream.set_read_timeout(Some(timeout));
        let _ = stream.set_write_timeout(Some(timeout));
        let _ = stream.set_nodelay(true);

        let mut client = Self {
            stream,
            proto_ver: 4,
            devices: Vec::new(),
            devices_dirty: false,
        };
        // 1) SET_CLIENT_NAME (no reply)
        let mut cname = name.as_bytes().to_vec();
        cname.push(0);
        client.send_packet(0, PKT_SET_CLIENT_NAME, &cname)?;

        // 2) REQUEST_PROTOCOL_VERSION (request 4 for OpenRGB 0.9 & 1.0/1.1 compatibility)
        client.send_packet(0, PKT_REQUEST_PROTOCOL_VERSION, &4u32.to_le_bytes())?;
        let (_, _, pv_data) = client.recv_expected_packet(PKT_REQUEST_PROTOCOL_VERSION)?;
        if pv_data.len() >= 4 {
            let srv = u32::from_le_bytes([pv_data[0], pv_data[1], pv_data[2], pv_data[3]]);
            client.proto_ver = srv.min(4);
        }

        // 3) Enumerate controllers (NEVER send REQUEST_PLUGIN_LIST=200!)
        client.refresh_devices()?;
        Ok(client)
    }

    fn send_packet(&mut self, device_idx: u32, pkt_id: u32, payload: &[u8]) -> Result<(), String> {
        let mut pkt = Vec::with_capacity(16 + payload.len());
        pkt.extend_from_slice(b"ORGB");
        pkt.extend_from_slice(&device_idx.to_le_bytes());
        pkt.extend_from_slice(&pkt_id.to_le_bytes());
        pkt.extend_from_slice(&(payload.len() as u32).to_le_bytes());
        pkt.extend_from_slice(payload);
        self.stream
            .write_all(&pkt)
            .map_err(|e| format!("OpenRGB write failed: {e}"))
    }

    fn recv_packet(&mut self) -> Result<(u32, u32, Vec<u8>), String> {
        let mut hdr = [0u8; 16];
        self.stream
            .read_exact(&mut hdr)
            .map_err(|e| format!("OpenRGB read header failed: {e}"))?;
        if &hdr[0..4] != b"ORGB" {
            return Err("invalid ORGB magic".into());
        }
        let dev_idx = u32::from_le_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]);
        let pkt_id = u32::from_le_bytes([hdr[8], hdr[9], hdr[10], hdr[11]]);
        let size = u32::from_le_bytes([hdr[12], hdr[13], hdr[14], hdr[15]]) as usize;
        if size > 16 * 1024 * 1024 {
            return Err("OpenRGB packet too large".into());
        }
        let mut data = vec![0u8; size];
        if size > 0 {
            self.stream
                .read_exact(&mut data)
                .map_err(|e| format!("OpenRGB read body failed: {e}"))?;
        }
        Ok((dev_idx, pkt_id, data))
    }

    fn recv_expected_packet(&mut self, expected_pkt_id: u32) -> Result<(u32, u32, Vec<u8>), String> {
        for _ in 0..16 {
            let (dev_idx, pkt_id, data) = self.recv_packet()?;
            if pkt_id == PKT_DEVICE_LIST_UPDATED {
                self.devices_dirty = true;
                continue;
            }
            if pkt_id != expected_pkt_id {
                tracing::debug!("skipping OpenRGB packet id={pkt_id} (expected {expected_pkt_id})");
                continue;
            }
            return Ok((dev_idx, pkt_id, data));
        }
        Err(format!("OpenRGB did not return expected packet {expected_pkt_id}"))
    }

    pub fn controller_count(&mut self) -> Result<usize, String> {
        self.send_packet(0, PKT_REQUEST_CONTROLLER_COUNT, &[])?;
        let (_, _, cnt_data) = self.recv_expected_packet(PKT_REQUEST_CONTROLLER_COUNT)?;
        if cnt_data.len() < 4 {
            return Err("bad controller count".into());
        }
        Ok(u32::from_le_bytes([cnt_data[0], cnt_data[1], cnt_data[2], cnt_data[3]]) as usize)
    }

    pub fn refresh_devices(&mut self) -> Result<(), String> {
        self.send_packet(0, PKT_REQUEST_CONTROLLER_COUNT, &[])?;
        let (_, _, cnt_data) = self.recv_expected_packet(PKT_REQUEST_CONTROLLER_COUNT)?;
        if cnt_data.len() < 4 {
            return Err("bad controller count".into());
        }
        let count = u32::from_le_bytes([cnt_data[0], cnt_data[1], cnt_data[2], cnt_data[3]]) as usize;
        let mut devs = Vec::with_capacity(count);
        for idx in 0..count {
            self.send_packet(
                idx as u32,
                PKT_REQUEST_CONTROLLER_DATA,
                &self.proto_ver.to_le_bytes(),
            )?;
            let (_, _, raw) = self.recv_expected_packet(PKT_REQUEST_CONTROLLER_DATA)?;
            match unpack_controller(idx, &raw, self.proto_ver) {
                Ok(dev) => devs.push(dev),
                Err(e) => tracing::warn!("unpack_controller({idx}) failed: {e}"),
            }
        }
        self.devices = devs;
        self.devices_dirty = self.devices.len() != count;
        Ok(())
    }

    pub fn update_leds(&mut self, dev_idx: usize, colors: &[[u8; 3]]) -> Result<(), String> {
        let orgb_id = self.devices.get(dev_idx).map(|d| d.id).unwrap_or(dev_idx) as u32;
        let num = colors.len().min(u16::MAX as usize) as u16;
        let inner_len = 2 + (num as usize) * 4;
        let total_size = (4 + inner_len) as u32;
        let mut buf = Vec::with_capacity(4 + inner_len);
        buf.extend_from_slice(&total_size.to_le_bytes());
        buf.extend_from_slice(&num.to_le_bytes());
        for c in colors.iter().take(num as usize) {
            buf.extend_from_slice(&[c[0], c[1], c[2], 0]);
        }
        self.send_packet(orgb_id, PKT_UPDATE_LEDS, &buf)
    }

    pub fn update_zone_leds(
        &mut self,
        dev_idx: usize,
        zone_idx: usize,
        colors: &[[u8; 3]],
    ) -> Result<(), String> {
        let orgb_id = self.devices.get(dev_idx).map(|d| d.id).unwrap_or(dev_idx) as u32;
        let num = colors.len().min(u16::MAX as usize) as u16;
        let inner_len = 4 + 2 + (num as usize) * 4;
        let total_size = (4 + inner_len) as u32;
        let mut buf = Vec::with_capacity(4 + inner_len);
        buf.extend_from_slice(&total_size.to_le_bytes());
        buf.extend_from_slice(&(zone_idx as u32).to_le_bytes());
        buf.extend_from_slice(&num.to_le_bytes());
        for c in colors.iter().take(num as usize) {
            buf.extend_from_slice(&[c[0], c[1], c[2], 0]);
        }
        self.send_packet(orgb_id, PKT_UPDATE_ZONE_LEDS, &buf)
    }

    pub fn update_mode(&mut self, dev_idx: usize, mode: &ModeInfo) -> Result<(), String> {
        let mut inner = Vec::with_capacity(128);
        inner.extend_from_slice(&mode.id.to_le_bytes());
        push_string(&mut inner, &mode.name);
        inner.extend_from_slice(&mode.value.to_le_bytes());
        inner.extend_from_slice(&mode.flags.to_le_bytes());
        inner.extend_from_slice(&mode.speed_min.to_le_bytes());
        inner.extend_from_slice(&mode.speed_max.to_le_bytes());
        if self.proto_ver >= 3 {
            inner.extend_from_slice(&mode.brightness_min.to_le_bytes());
            inner.extend_from_slice(&mode.brightness_max.to_le_bytes());
        }
        inner.extend_from_slice(&mode.colors_min.to_le_bytes());
        inner.extend_from_slice(&mode.colors_max.to_le_bytes());
        inner.extend_from_slice(&mode.speed.to_le_bytes());
        if self.proto_ver >= 3 {
            inner.extend_from_slice(&mode.brightness.to_le_bytes());
        }
        inner.extend_from_slice(&mode.direction.to_le_bytes());
        inner.extend_from_slice(&mode.color_mode.to_le_bytes());
        let num_colors = mode.colors.len() as u16;
        inner.extend_from_slice(&num_colors.to_le_bytes());
        for c in &mode.colors {
            inner.extend_from_slice(&[c[0], c[1], c[2], 0]);
        }

        let total_size = (4 + inner.len()) as u32;
        let mut buf = Vec::with_capacity(4 + inner.len());
        buf.extend_from_slice(&total_size.to_le_bytes());
        buf.extend_from_slice(&inner);
        let orgb_id = self.devices.get(dev_idx).map(|d| d.id).unwrap_or(dev_idx) as u32;
        self.send_packet(orgb_id, PKT_UPDATE_MODE, &buf)?;
        if let Some(dev) = self.devices.get_mut(dev_idx) {
            dev.active_mode = mode.id;
        }
        Ok(())
    }
}

fn unpack_controller(id: usize, raw: &[u8], ver: u32) -> Result<OrgbDevice, String> {
    let mut r = ByteReader::new(raw);
    let _size = r.read_u32()?;
    let dev_type = DeviceType::from_i32(r.read_i32()?);
    let name = r.read_string()?;
    // MetaData
    if ver >= 1 {
        let _vendor = r.read_string()?;
    }
    let _desc = r.read_string()?;
    let _fw = r.read_string()?;
    let _serial = r.read_string()?;
    let _loc = r.read_string()?;

    let num_modes = r.read_u16()? as usize;
    let active_mode = r.read_i32()?;
    let mut modes = Vec::with_capacity(num_modes);
    for m_idx in 0..num_modes {
        let m_name = r.read_string()?;
        let value = r.read_i32()?;
        let flags = r.read_u32()?;
        let speed_min = r.read_u32()?;
        let speed_max = r.read_u32()?;
        let (b_min, b_max) = if ver >= 3 {
            (r.read_u32()?, r.read_u32()?)
        } else {
            (0, 0)
        };
        let c_min = r.read_u32()?;
        let c_max = r.read_u32()?;
        let speed = r.read_u32()?;
        let brightness = if ver >= 3 { r.read_u32()? } else { 0 };
        let direction = r.read_u32()?;
        let color_mode = r.read_u32()?;
        let n_cols = r.read_u16()? as usize;
        let mut m_cols = Vec::with_capacity(n_cols);
        for _ in 0..n_cols {
            m_cols.push(r.read_rgb()?);
        }
        let has_dir = (flags & (FLAG_HAS_DIRECTION_HV | FLAG_HAS_DIRECTION_UD | FLAG_HAS_DIRECTION_LR)) != 0;
        modes.push(ModeInfo {
            id: m_idx as i32,
            name: m_name,
            value,
            flags,
            speed_min,
            speed_max,
            brightness_min: b_min,
            brightness_max: b_max,
            colors_min: c_min,
            colors_max: c_max,
            speed: if (flags & FLAG_HAS_SPEED) != 0 { speed } else { 0 },
            brightness: if (flags & FLAG_HAS_BRIGHTNESS) != 0 && ver >= 3 { brightness } else { 0 },
            direction: if has_dir { direction } else { 0 },
            color_mode,
            colors: if (flags & FLAG_HAS_MODE_SPECIFIC_COLOR) != 0 { m_cols } else { Vec::new() },
        });
    }

    let num_zones = r.read_u16()? as usize;
    let mut zones = Vec::with_capacity(num_zones);
    let mut led_cursor = 0usize;
    for _ in 0..num_zones {
        let z_name = r.read_string()?;
        let _z_type = r.read_i32()?;
        let _lmin = r.read_u32()?;
        let _lmax = r.read_u32()?;
        let num_leds = r.read_u32()? as usize;
        let mat_size = r.read_u16()? as usize;
        if mat_size > 0 {
            let h = r.read_u32()? as usize;
            let w = r.read_u32()? as usize;
            for _ in 0..(h * w) {
                let _ = r.read_u32()?;
            }
        }
        if ver >= 4 {
            let segs = r.read_u16()? as usize;
            for _ in 0..segs {
                let _sn = r.read_string()?;
                let _st = r.read_i32()?;
                let _si = r.read_u32()?;
                let _sl = r.read_u32()?;
            }
        }
        zones.push(ZoneInfo {
            name: z_name,
            start_idx: led_cursor,
            num_leds,
        });
        led_cursor += num_leds;
    }

    let num_leds = r.read_u16()? as usize;
    for _ in 0..num_leds {
        let _ln = r.read_string()?;
        let _lv = r.read_u32()?;
    }

    let num_colors = r.read_u16()? as usize;
    let mut colors = Vec::with_capacity(num_colors);
    for _ in 0..num_colors {
        colors.push(r.read_rgb()?);
    }

    Ok(OrgbDevice {
        id,
        name,
        dev_type,
        active_mode,
        modes,
        zones,
        num_leds,
        colors,
    })
}

pub fn find_mode<'a>(dev: &'a OrgbDevice, aliases: &[&str]) -> Option<&'a ModeInfo> {
    for alias in aliases {
        if let Some(m) = dev.modes.iter().find(|m| m.name.eq_ignore_ascii_case(alias)) {
            return Some(m);
        }
    }
    None
}

pub struct OpenRgbManager {
    shared: Mutex<Option<OpenRgbClient>>,
    frame: Mutex<Option<OpenRgbClient>>,
    cooldown_until: Mutex<Option<Instant>>,
    fail_count: Mutex<u32>,
    shared_dev_count: AtomicUsize,
    frame_mode_dirty: AtomicBool,
    shared_mode_dirty: AtomicBool,
    mouse_last: Mutex<HashMap<String, ([u8; 3], String, Instant)>>,
}

impl OpenRgbManager {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            shared: Mutex::new(None),
            frame: Mutex::new(None),
            cooldown_until: Mutex::new(None),
            fail_count: Mutex::new(0),
            shared_dev_count: AtomicUsize::new(0),
            frame_mode_dirty: AtomicBool::new(true),
            shared_mode_dirty: AtomicBool::new(true),
            mouse_last: Mutex::new(HashMap::new()),
        })
    }

    pub fn mark_mode_dirty(&self) {
        self.frame_mode_dirty.store(true, Ordering::Release);
        self.shared_mode_dirty.store(true, Ordering::Release);
    }

    fn in_cooldown(&self) -> bool {
        if let Ok(g) = self.cooldown_until.lock() {
            if let Some(until) = *g {
                if Instant::now() < until {
                    return true;
                }
            }
        }
        false
    }

    fn note_failure(&self) {
        if let Ok(mut fc) = self.fail_count.lock() {
            *fc += 1;
            if *fc >= 3 {
                if let Ok(mut cd) = self.cooldown_until.lock() {
                    *cd = Some(Instant::now() + Duration::from_secs(3));
                }
                *fc = 0;
            }
        }
    }

    fn note_success(&self) {
        if let Ok(mut fc) = self.fail_count.lock() {
            *fc = 0;
        }
        if let Ok(mut cd) = self.cooldown_until.lock() {
            *cd = None;
        }
    }

    pub fn with_shared<F, R>(&self, f: F) -> Result<R, String>
    where
        F: FnOnce(&mut OpenRgbClient) -> Result<R, String>,
    {
        let mut guard = self.shared.lock().map_err(|e| e.to_string())?;
        if guard.is_none() {
            if self.in_cooldown() {
                return Err("OpenRGB cooling down".into());
            }
            match OpenRgbClient::connect("web_rgb_control", Duration::from_secs(3)) {
                Ok(c) => {
                    self.note_success();
                    *guard = Some(c);
                }
                Err(e) => {
                    self.note_failure();
                    return Err(e);
                }
            }
        }
        let client = guard.as_mut().unwrap();
        let mode_dirty = self.shared_mode_dirty.swap(false, Ordering::AcqRel);
        let expected = self.shared_dev_count.load(Ordering::Relaxed);
        let need_refresh = client.devices_dirty
            || client.devices.is_empty()
            || (expected > 0 && client.devices.len() < expected)
            || (mode_dirty && client.controller_count().map(|c| c != client.devices.len()).unwrap_or(false));
        if need_refresh {
            let _ = client.refresh_devices();
        }
        if client.devices.len() > expected {
            self.shared_dev_count.store(client.devices.len(), Ordering::Relaxed);
        }
        if mode_dirty {
            for d in &mut client.devices {
                d.active_mode = -1;
            }
        }
        match f(client) {
            Ok(r) => {
                self.note_success();
                Ok(r)
            }
            Err(e) => {
                *guard = None;
                self.note_failure();
                Err(e)
            }
        }
    }

    pub fn with_frame<F, R>(&self, f: F) -> Result<R, String>
    where
        F: FnOnce(&mut OpenRgbClient) -> Result<R, String>,
    {
        if self.in_cooldown() {
            return Err("OpenRGB frame cooling down".into());
        }
        let mut guard = self.frame.lock().map_err(|e| e.to_string())?;
        if guard.is_none() {
            match OpenRgbClient::connect("web_rgb_frame", Duration::from_millis(800)) {
                Ok(c) => {
                    self.note_success();
                    *guard = Some(c);
                }
                Err(e) => {
                    self.note_failure();
                    return Err(e);
                }
            }
        }
        let client = guard.as_mut().unwrap();
        let mode_dirty = self.frame_mode_dirty.swap(false, Ordering::AcqRel);
        let expected = self.shared_dev_count.load(Ordering::Relaxed);
        let need_refresh = client.devices_dirty
            || client.devices.is_empty()
            || (expected > 0 && client.devices.len() < expected)
            || (mode_dirty && client.controller_count().map(|c| c != client.devices.len()).unwrap_or(false));
        if need_refresh {
            let _ = client.refresh_devices();
        }
        if client.devices.len() > expected {
            self.shared_dev_count.store(client.devices.len(), Ordering::Relaxed);
        }
        if mode_dirty {
            for d in &mut client.devices {
                d.active_mode = -1;
            }
        }
        match f(client) {
            Ok(r) => {
                self.note_success();
                Ok(r)
            }
            Err(e) => {
                *guard = None;
                self.note_failure();
                Err(e)
            }
        }
    }

    pub fn set_device_solid(
        &self,
        client: &mut OpenRgbClient,
        dev_idx: usize,
        rgb: [u8; 3],
        is_off: bool,
    ) -> Result<(), String> {
        let dev = client.devices[dev_idx].clone();
        if dev.dev_type == DeviceType::Mouse {
            return self.set_mouse_realtime(client, dev_idx, &dev, rgb, is_off);
        }

        if is_off {
            if let Some(off_m) = find_mode(&dev, &["Off", "off", "Static Off"]) {
                if dev.active_mode != off_m.id {
                    let mut m = off_m.clone();
                    if (m.flags & FLAG_HAS_MODE_SPECIFIC_COLOR) != 0 && m.colors_min > 0 {
                        m.colors = vec![[0, 0, 0]; m.colors_min as usize];
                    }
                    client.update_mode(dev_idx, &m)?;
                }
                return Ok(());
            }
            // Fallback: Direct [0, 0, 0]
            return self.write_direct_solid(client, dev_idx, &dev, [0, 0, 0]);
        }

        self.write_direct_solid(client, dev_idx, &dev, rgb)
    }

    fn write_direct_solid(
        &self,
        client: &mut OpenRgbClient,
        dev_idx: usize,
        dev: &OrgbDevice,
        rgb: [u8; 3],
    ) -> Result<(), String> {
        if let Some(direct_m) = find_mode(dev, &["Direct", "direct", "Custom", "Static"]) {
            if dev.active_mode != direct_m.id {
                let mut m = direct_m.clone();
                if (m.flags & FLAG_HAS_MODE_SPECIFIC_COLOR) != 0 {
                    let cnt = (m.colors_min.max(1) as usize).min(m.colors_max.max(1) as usize);
                    m.colors = vec![rgb; cnt];
                }
                client.update_mode(dev_idx, &m)?;
            }
        }

        // ASUS Aura Motherboard: Zone-level write; DRAM (ENE): Device-level write
        if dev.dev_type == DeviceType::Motherboard && !dev.zones.is_empty() {
            for (z_idx, z) in dev.zones.iter().enumerate() {
                if z.num_leds > 0 {
                    let cols = vec![rgb; z.num_leds];
                    let _ = client.update_zone_leds(dev_idx, z_idx, &cols);
                }
            }
        } else if dev.num_leds > 0 {
            let cols = vec![rgb; dev.num_leds];
            client.update_leds(dev_idx, &cols)?;
        }
        Ok(())
    }

    pub fn write_direct_leds_per_zone(
        &self,
        client: &mut OpenRgbClient,
        dev_idx: usize,
        rgb_list: &[[u8; 3]],
    ) -> Result<(), String> {
        let dev = client.devices[dev_idx].clone();
        if dev.dev_type == DeviceType::Mouse {
            let avg = rgb_list.first().copied().unwrap_or([0, 0, 0]);
            return self.set_mouse_realtime(client, dev_idx, &dev, avg, avg == [0, 0, 0]);
        }
        if let Some(direct_m) = find_mode(&dev, &["Direct", "direct", "Custom"]) {
            if dev.active_mode != direct_m.id {
                let m = direct_m.clone();
                client.update_mode(dev_idx, &m)?;
            }
        }
        if dev.dev_type == DeviceType::Motherboard && !dev.zones.is_empty() {
            let ref_n = dev.zones.iter().map(|z| z.num_leds).max().unwrap_or(0);
            let ref_slice = if ref_n > 0 && rgb_list.len() >= ref_n {
                &rgb_list[..ref_n]
            } else {
                rgb_list
            };
            for (z_idx, z) in dev.zones.iter().enumerate() {
                if z.num_leds == 0 {
                    continue;
                }
                let cols: Vec<[u8; 3]> = (0..z.num_leds)
                    .map(|i| ref_slice[i % ref_slice.len()])
                    .collect();
                let _ = client.update_zone_leds(dev_idx, z_idx, &cols);
            }
        } else if dev.num_leds > 0 {
            let cols: Vec<[u8; 3]> = (0..dev.num_leds)
                .map(|i| rgb_list[i % rgb_list.len()])
                .collect();
            client.update_leds(dev_idx, &cols)?;
        }
        Ok(())
    }

    fn set_mouse_realtime(
        &self,
        client: &mut OpenRgbClient,
        dev_idx: usize,
        dev: &OrgbDevice,
        rgb: [u8; 3],
        is_off: bool,
    ) -> Result<(), String> {
        let target_rgb = if is_off { [0, 0, 0] } else { rgb };
        let now = Instant::now();
        if let Ok(map) = self.mouse_last.lock() {
            if let Some((prev_rgb, _, prev_ts)) = map.get(&dev.name) {
                let dt = now.duration_since(*prev_ts);
                if dt < Duration::from_millis(55) {
                    return Ok(());
                }
                if *prev_rgb == target_rgb && dt < Duration::from_secs(2) {
                    return Ok(());
                }
            }
        }

        if let Some(static_m) = find_mode(dev, &["Static", "static", "Direct"]) {
            let mut m = static_m.clone();
            if (m.flags & FLAG_HAS_MODE_SPECIFIC_COLOR) != 0 {
                let cnt = (m.colors_min.max(1) as usize).min(m.colors_max.max(1) as usize);
                m.colors = vec![target_rgb; cnt];
            }
            client.update_mode(dev_idx, &m)?;
            if m.color_mode != 2 && dev.num_leds > 0 {
                let cols = vec![target_rgb; dev.num_leds];
                let _ = client.update_leds(dev_idx, &cols);
            }
        }

        if let Ok(mut map) = self.mouse_last.lock() {
            let mode_label = if target_rgb == [0, 0, 0] {
                "Off".to_string()
            } else {
                "Direct".to_string()
            };
            map.insert(dev.name.clone(), (target_rgb, mode_label, now));
        }
        Ok(())
    }

    pub fn mouse_last_info(&self, name: &str) -> Option<([u8; 3], String)> {
        self.mouse_last
            .lock()
            .ok()
            .and_then(|m| m.get(name).map(|(c, mode, _)| (*c, mode.clone())))
    }
}
