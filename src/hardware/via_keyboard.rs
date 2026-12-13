use hidapi::{HidApi, HidDevice};
use serde::Serialize;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const VIA_USAGE_PAGE: u16 = 0xFF60;
const VIA_INTERFACE: i32 = 1;

const CUSTOM_SET_VALUE: u8 = 0x07;
const CHANNEL_RGB_MATRIX: u8 = 0x03;
const CHANNEL_RGBLIGHT: u8 = 0x02;
const VAL_BRIGHTNESS: u8 = 0x01;
const VAL_EFFECT: u8 = 0x02;
const VAL_EFFECT_SPEED: u8 = 0x03;
const VAL_COLOR: u8 = 0x04;
const OPEN_CMD: u8 = 0x01;

#[derive(Debug, Clone, Serialize)]
pub struct ViaLastState {
    pub aura_mode: String,
    pub via_effect: String,
    pub color: [u8; 3],
    pub brightness: u8,
    pub speed: u8,
}

#[derive(Debug, Clone, Serialize)]
pub struct ViaKeyboardStatus {
    pub has_via: bool,
    pub available: bool,
    pub count: usize,
    pub product: Option<String>,
    pub vid: Option<u16>,
    pub pid: Option<u16>,
    pub last: Option<ViaLastState>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

fn rgb_to_hsv_u8(rgb: [u8; 3]) -> (u8, u8, u8) {
    let r = rgb[0] as f64 / 255.0;
    let g = rgb[1] as f64 / 255.0;
    let b = rgb[2] as f64 / 255.0;
    let max = r.max(g).max(b);
    let min = r.min(g).min(b);
    let delta = max - min;
    let h = if delta < 1e-6 {
        0.0
    } else if (max - r).abs() < 1e-6 {
        ((g - b) / delta).rem_euclid(6.0) / 6.0
    } else if (max - g).abs() < 1e-6 {
        ((b - r) / delta + 2.0) / 6.0
    } else {
        ((r - g) / delta + 4.0) / 6.0
    };
    let s = if max < 1e-6 { 0.0 } else { delta / max };
    (
        (h * 255.0).round() as u8,
        (s * 255.0).round() as u8,
        (max * 255.0).round() as u8,
    )
}

fn aura_to_via(mode: &str) -> (&'static str, u8, bool, u8, bool) {
    // (effect_name, rgb_matrix_id, matrix_uses_color, logo_id, logo_uses_color)
    match mode {
        "Direct" => ("solid_color", 1, true, 9, true),
        "Off" => ("none", 0, false, 0, false),
        "Static" => ("solid_color", 1, true, 9, true),
        "Breathing" => ("breathing", 5, true, 7, true),
        "Flashing" => ("starlight", 45, true, 7, false),
        "Spectrum Cycle" => ("cycle_all", 12, false, 6, false),
        "Rainbow" => ("rainbow_moving_chevron", 17, false, 5, false),
        "Chase Fade" => ("band_sat", 6, false, 1, false),
        "Chase" => ("cycle_left_right", 13, false, 2, false),
        "Light Flow" => ("solid_color", 1, true, 9, true),
        _ => ("solid_color", 1, true, 9, true),
    }
}

fn send_via_packet(dev: &HidDevice, packet: &[u8]) -> Result<(), String> {
    // Match keyboard_control.py: 32-byte frame [len, cmd, args..., 0...]
    let mut frame = [0u8; 32];
    frame[0] = packet.len() as u8;
    let copy_len = packet.len().min(31);
    frame[1..1 + copy_len].copy_from_slice(&packet[..copy_len]);
    dev.write(&frame)
        .map(|_| ())
        .map_err(|e| format!("VIA write failed: {e}"))
}

fn open_via_device() -> Result<(HidDevice, String, u16, u16), String> {
    let api = HidApi::new().map_err(|e| format!("HidApi init failed: {e}"))?;
    let env_vid = std::env::var("VIA_VID")
        .ok()
        .and_then(|s| u16::from_str_radix(s.trim_start_matches("0x"), 16).ok());
    let env_pid = std::env::var("VIA_PID")
        .ok()
        .and_then(|s| u16::from_str_radix(s.trim_start_matches("0x"), 16).ok());

    let mut fallback = None;
    for info in api.device_list() {
        if info.usage_page() != VIA_USAGE_PAGE {
            continue;
        }
        if let Some(v) = env_vid {
            if info.vendor_id() != v {
                continue;
            }
        }
        if let Some(p) = env_pid {
            if info.product_id() != p {
                continue;
            }
        }
        if info.interface_number() == VIA_INTERFACE {
            let dev = info
                .open_device(&api)
                .map_err(|e| format!("VIA open failed: {e}"))?;
            return Ok((
                dev,
                info.product_string().unwrap_or("VIA Keyboard").to_string(),
                info.vendor_id(),
                info.product_id(),
            ));
        }
        if fallback.is_none() {
            fallback = Some(info);
        }
    }

    if let Some(info) = fallback {
        let dev = info
            .open_device(&api)
            .map_err(|e| format!("VIA open failed: {e}"))?;
        return Ok((
            dev,
            info.product_string().unwrap_or("VIA Keyboard").to_string(),
            info.vendor_id(),
            info.product_id(),
        ));
    }

    Err("未找到 VIA 键盘 (usage_page=0xFF60)".to_string())
}

pub struct ViaKeyboardActor {
    rt_handle: Mutex<Option<HidDevice>>,
    rt_brightness: Mutex<u8>,
    rt_last: Mutex<Option<(u8, u8, Instant)>>,
    last_state: Mutex<Option<ViaLastState>>,
    dead_until: Mutex<Option<Instant>>,
}

impl ViaKeyboardActor {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            rt_handle: Mutex::new(None),
            rt_brightness: Mutex::new(255),
            rt_last: Mutex::new(None),
            last_state: Mutex::new(None),
            dead_until: Mutex::new(None),
        })
    }

    fn is_circuit_open(&self) -> bool {
        if let Ok(g) = self.dead_until.lock() {
            if let Some(until) = *g {
                if Instant::now() < until {
                    return true;
                }
            }
        }
        false
    }

    pub fn clear_circuit_breaker(&self) {
        if let Ok(mut g) = self.dead_until.lock() {
            *g = None;
        }
    }

    fn run_bounded<F, T>(self: &Arc<Self>, timeout: Duration, f: F) -> Result<T, String>
    where
        F: FnOnce(&Arc<Self>) -> Result<T, String> + Send + 'static,
        T: Send + 'static,
    {
        if self.is_circuit_open() {
            return Err("键盘 HID 暂不可用(熔断中)".to_string());
        }
        let me = Arc::clone(self);
        let (tx, rx) = crossbeam_channel::bounded(1);
        thread::spawn(move || {
            let res = f(&me);
            let _ = tx.send(res);
        });
        match rx.recv_timeout(timeout) {
            Ok(res) => res,
            Err(_) => {
                if let Ok(mut g) = self.dead_until.lock() {
                    *g = Some(Instant::now() + Duration::from_secs(30));
                }
                Err("键盘 HID 超时".to_string())
            }
        }
    }

    pub fn get_status(self: &Arc<Self>) -> ViaKeyboardStatus {
        let last = self.last_state.lock().ok().and_then(|g| g.clone());
        let res = self.run_bounded(Duration::from_secs(3), move |_| {
            let api = HidApi::new().map_err(|e| e.to_string())?;
            let devs: Vec<_> = api
                .device_list()
                .filter(|d| d.usage_page() == VIA_USAGE_PAGE)
                .collect();
            let count = devs.len();
            let first = devs.first();
            Ok((
                count,
                first.and_then(|d| d.product_string().map(|s| s.to_string())),
                first.map(|d| d.vendor_id()),
                first.map(|d| d.product_id()),
            ))
        });
        match res {
            Ok((count, product, vid, pid)) => ViaKeyboardStatus {
                has_via: true,
                available: count > 0,
                count,
                product,
                vid,
                pid,
                last,
                error: None,
            },
            Err(e) => ViaKeyboardStatus {
                has_via: true,
                available: false,
                count: 0,
                product: None,
                vid: None,
                pid: None,
                last,
                error: Some(e),
            },
        }
    }

    pub fn set_mode(
        self: &Arc<Self>,
        mode_name: &str,
        color: [u8; 3],
        brightness: u8,
        speed: u8,
    ) -> Result<ViaLastState, String> {
        self.rt_close();
        let mode_owned = mode_name.to_string();
        self.run_bounded(Duration::from_secs(3), move |me| {
            let (eff_name, eff_id, use_col, logo_id, logo_col) = aura_to_via(&mode_owned);
            let (hue, sat, _) = rgb_to_hsv_u8(color);
            let (dev, _, _, _) = open_via_device()?;
            send_via_packet(&dev, &[OPEN_CMD])?;
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT, eff_id])?;
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT_SPEED, speed])?;
            if use_col && eff_id != 0 {
                send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_COLOR, hue, sat])?;
            }
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT, logo_id])?;
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT_SPEED, speed])?;
            if logo_col && !matches!(logo_id, 0 | 1 | 2 | 3 | 5 | 6 | 8) {
                send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_COLOR, hue, sat])?;
            }
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, brightness])?;
            send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, brightness])?;

            let st = ViaLastState {
                aura_mode: mode_owned,
                via_effect: eff_name.to_string(),
                color,
                brightness,
                speed,
            };
            if let Ok(mut g) = me.last_state.lock() {
                *g = Some(st.clone());
            }
            Ok(st)
        })
    }

    pub fn rt_close(&self) {
        if let Ok(mut g) = self.rt_handle.lock() {
            *g = None;
        }
    }

    fn ensure_rt_locked(&self, guard: &mut Option<HidDevice>) -> bool {
        if guard.is_some() {
            return true;
        }
        let Ok((dev, _, _, _)) = open_via_device() else {
            return false;
        };
        let br = self.rt_brightness.lock().map(|g| *g).unwrap_or(255);
        if send_via_packet(&dev, &[OPEN_CMD]).is_err()
            || send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_EFFECT, 1]).is_err()
            || send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_EFFECT, 9]).is_err()
            || send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, br]).is_err()
            || send_via_packet(&dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, br]).is_err()
        {
            return false;
        }
        *guard = Some(dev);
        true
    }

    pub fn rt_set_color(&self, color: [u8; 3], brightness: Option<u8>) {
        self.rt_set_color_inner(color, brightness, false);
    }

    pub fn rt_set_color_force(&self, color: [u8; 3], brightness: Option<u8>) {
        self.rt_set_color_inner(color, brightness, true);
    }

    fn rt_set_color_inner(&self, color: [u8; 3], brightness: Option<u8>, force: bool) {
        if self.is_circuit_open() {
            return;
        }
        if let Some(b) = brightness {
            if let Ok(mut bg) = self.rt_brightness.lock() {
                *bg = b;
            }
        }
        let (hue, sat, _) = rgb_to_hsv_u8(color);
        let now = Instant::now();
        if !force && brightness.is_none() {
            if let Ok(last) = self.rt_last.lock() {
                if let Some((ph, ps, pts)) = *last {
                    if now.duration_since(pts) < Duration::from_millis(50) {
                        return;
                    }
                    if ph == hue && ps == sat && now.duration_since(pts) < Duration::from_secs(2) {
                        return;
                    }
                }
            }
        }

        let Ok(mut guard) = self.rt_handle.lock() else {
            return;
        };
        if !self.ensure_rt_locked(&mut guard) {
            return;
        }
        let Some(ref dev) = *guard else { return };
        if send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_COLOR, hue, sat]).is_err()
            || send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_COLOR, hue, sat]).is_err()
        {
            *guard = None;
            return;
        }
        if let Some(b) = brightness {
            let _ = send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, b]);
            let _ = send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, b]);
        }
        if let Ok(mut last) = self.rt_last.lock() {
            *last = Some((hue, sat, now));
        }
    }

    pub fn rt_set_brightness(&self, brightness: u8) {
        if self.is_circuit_open() {
            return;
        }
        if let Ok(mut bg) = self.rt_brightness.lock() {
            *bg = brightness;
        }
        let Ok(mut guard) = self.rt_handle.lock() else {
            return;
        };
        if !self.ensure_rt_locked(&mut guard) {
            return;
        }
        let Some(ref dev) = *guard else { return };
        if send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGB_MATRIX, VAL_BRIGHTNESS, brightness]).is_err()
            || send_via_packet(dev, &[CUSTOM_SET_VALUE, CHANNEL_RGBLIGHT, VAL_BRIGHTNESS, brightness]).is_err()
        {
            *guard = None;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_via_open_cmd() {
        if let Ok((dev, name, vid, pid)) = open_via_device() {
            let mut f33 = [0u8; 33];
            f33[0] = 0x00;
            f33[1] = 1;
            f33[2] = OPEN_CMD;
            let r33 = dev.write(&f33);

            let mut f32 = [0u8; 32];
            f32[0] = 1;
            f32[1] = OPEN_CMD;
            let r32 = dev.write(&f32);
            println!("VIA {name} ({vid:#06x}:{pid:#06x}) r33={r33:?} r32={r32:?}");
            assert!(r33.is_ok() || r32.is_ok());
        }
    }
}
