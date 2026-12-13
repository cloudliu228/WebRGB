use hidapi::{HidApi, HidDevice};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const LOGI_VID: u16 = 0x046D;
const LOGI_PID: u16 = 0xC543;
const DEV_INDEX: u8 = 0x01;
const SWID: u8 = 0x09;

pub struct LogitechMouseDevice {
    pub name: String,
    last_sent: Mutex<Option<([u8; 3], String, Instant)>>,
    pending: Arc<(Mutex<Option<[u8; 3]>>, Condvar)>,
}

impl LogitechMouseDevice {
    pub fn probe() -> Option<Arc<Self>> {
        if open_receiver_hid().is_none() {
            return None;
        }
        let initial_feat = resolve_8071_index();
        tracing::info!(
            "Detected Logitech PRO 2 LIGHTSPEED receiver via direct HID++ 0x8071 (feat={:?})",
            initial_feat
        );

        let pending = Arc::new((Mutex::new(None::<[u8; 3]>), Condvar::new()));
        let p_clone = Arc::clone(&pending);

        thread::Builder::new()
            .name("mouse-hidpp-tx".into())
            .spawn(move || tx_worker(p_clone, initial_feat))
            .ok();

        Some(Arc::new(Self {
            name: "Logitech PRO 2 LIGHTSPEED".to_string(),
            last_sent: Mutex::new(None),
            pending,
        }))
    }

    pub fn set_color(&self, rgb: [u8; 3], is_off: bool) {
        let target = if is_off { [0, 0, 0] } else { rgb };
        let now = Instant::now();
        if let Ok(mut g) = self.last_sent.lock() {
            if let Some((prev_rgb, _, prev_ts)) = *g {
                let dt = now.duration_since(prev_ts);
                if dt < Duration::from_millis(55) {
                    return;
                }
                if prev_rgb == target && dt < Duration::from_secs(2) {
                    return;
                }
            }
            let mode_label = if target == [0, 0, 0] {
                "Off".to_string()
            } else {
                "Direct".to_string()
            };
            *g = Some((target, mode_label, now));
        }

        let (lock, cv) = &*self.pending;
        if let Ok(mut guard) = lock.lock() {
            *guard = Some(target);
            cv.notify_one();
        }
    }

    pub fn status_snapshot(&self) -> (String, [u8; 3]) {
        self.last_sent
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|(c, m, _)| (m.clone(), *c)))
            .unwrap_or_else(|| ("Off".to_string(), [0, 0, 0]))
    }
}

fn tx_worker(pending: Arc<(Mutex<Option<[u8; 3]>>, Condvar)>, initial_feat: Option<u8>) {
    let (lock, cv) = &*pending;
    let mut cached_dev: Option<HidDevice> = None;
    let mut feat_idx = initial_feat;
    let mut ctrl_inited = false;

    loop {
        let next = {
            let mut guard = lock.lock().unwrap();
            while guard.is_none() {
                guard = cv.wait(guard).unwrap();
            }
            guard.take()
        };
        let Some(rgb) = next else { continue };

        if cached_dev.is_none() {
            cached_dev = open_receiver_hid();
            ctrl_inited = false;
        }
        let Some(ref dev) = cached_dev else {
            thread::sleep(Duration::from_millis(200));
            continue;
        };

        if feat_idx.is_none() {
            feat_idx = hidpp_query(dev, 0x00, 0x00, &[0x80, 0x71], 200)
                .and_then(|r| if r[2] == 0x00 && r[4] != 0 { Some(r[4]) } else { None });
        }
        let Some(fidx) = feat_idx else {
            cached_dev = None;
            continue;
        };

        if !ctrl_inited {
            let _ = hidpp_query(dev, fidx, 0x06, &[0x00], 100);
            ctrl_inited = true;
        }

        let args = [
            0x00, 0x01, rgb[0], rgb[1], rgb[2], 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        ];
        if !hidpp_send_only(dev, fidx, 0x03, &args) {
            cached_dev = None;
            ctrl_inited = false;
        } else {
            // Drain any pending HID++ acks without blocking
            let mut sink = [0u8; 64];
            while dev.read_timeout(&mut sink, 0).unwrap_or(0) > 0 {}
        }

        thread::sleep(Duration::from_millis(55));
    }
}

fn open_receiver_hid() -> Option<HidDevice> {
    let api = HidApi::new().ok()?;
    let target = api.device_list().find(|d| {
        d.vendor_id() == LOGI_VID
            && d.product_id() == LOGI_PID
            && d.usage_page() == 0xFF00
            && d.usage() == 0x0002
    })?;
    let dev = target.open_device(&api).ok()?;
    let _ = dev.set_blocking_mode(false);
    Some(dev)
}

fn hidpp_send_only(dev: &HidDevice, feat: u8, func: u8, args: &[u8]) -> bool {
    let mut pkt = [0u8; 20];
    pkt[0] = 0x11;
    pkt[1] = DEV_INDEX;
    pkt[2] = feat;
    pkt[3] = ((func & 0x0F) << 4) | (SWID & 0x0F);
    let n = args.len().min(16);
    pkt[4..4 + n].copy_from_slice(&args[..n]);
    dev.write(&pkt).is_ok()
}

fn hidpp_query(
    dev: &HidDevice,
    feat: u8,
    func: u8,
    args: &[u8],
    timeout_ms: u64,
) -> Option<[u8; 20]> {
    if !hidpp_send_only(dev, feat, func, args) {
        return None;
    }
    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let mut buf = [0u8; 64];
    while Instant::now() < deadline {
        if let Ok(r) = dev.read_timeout(&mut buf, 10) {
            if r >= 7 && buf[0] == 0x11 && buf[1] == DEV_INDEX && (buf[3] & 0x0F) == SWID {
                let mut out = [0u8; 20];
                let n = r.min(20);
                out[..n].copy_from_slice(&buf[..n]);
                return Some(out);
            }
        }
    }
    None
}

fn resolve_8071_index() -> Option<u8> {
    let dev = open_receiver_hid()?;
    let resp = hidpp_query(&dev, 0x00, 0x00, &[0x80, 0x71], 600)?;
    if resp[2] == 0x00 && resp[4] != 0 {
        Some(resp[4])
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_logi_8071_probe() {
        let dev = open_receiver_hid();
        println!("open_receiver_hid={}", dev.is_some());
        if let Some(d) = dev {
            let resp = hidpp_query(&d, 0x00, 0x00, &[0x80, 0x71], 600);
            println!("resp={:?}", resp);
        }
    }
}
