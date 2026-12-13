use hidapi::HidApi;
use serde::Serialize;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

const LOGI_VID: u16 = 0x046D;
const LOGI_PID: u16 = 0xC543;
const SWID: u8 = 0x08;
const DEV_INDEX: u8 = 0x01;
const FEATURE: u8 = 0x07;
const FUNC: u8 = 0x01;
const CACHE_TTL: Duration = Duration::from_secs(600);

#[derive(Debug, Clone, Serialize)]
pub struct MouseBatteryInfo {
    pub level: u8,
    pub charging: bool,
}

pub struct MouseBatteryWorker {
    cache: Mutex<Option<(MouseBatteryInfo, Instant)>>,
}

impl MouseBatteryWorker {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            cache: Mutex::new(None),
        })
    }

    pub fn read_battery(&self) -> Option<MouseBatteryInfo> {
        if let Ok(g) = self.cache.lock() {
            if let Some((ref info, ts)) = *g {
                if ts.elapsed() < CACHE_TTL {
                    return Some(info.clone());
                }
            }
        }

        let (tx, rx) = crossbeam_channel::bounded(1);
        thread::spawn(move || {
            let _ = tx.send(read_once());
        });

        let fresh = rx.recv_timeout(Duration::from_secs(3)).ok().flatten();
        if let Some(ref info) = fresh {
            if let Ok(mut g) = self.cache.lock() {
                *g = Some((info.clone(), Instant::now()));
            }
        }
        fresh
    }
}

fn read_once() -> Option<MouseBatteryInfo> {
    let api = HidApi::new().ok()?;
    let target = api.device_list().find(|d| {
        d.vendor_id() == LOGI_VID
            && d.product_id() == LOGI_PID
            && d.usage_page() == 0xFF00
            && d.usage() == 0x0002
    })?;

    let dev = target.open_device(&api).ok()?;
    let _ = dev.set_blocking_mode(false);
    let mut pkt = [0u8; 20];
    pkt[0] = 0x11;
    pkt[1] = DEV_INDEX;
    pkt[2] = FEATURE;
    pkt[3] = ((FUNC & 0x0F) << 4) | (SWID & 0x0F);

    let deadline = Instant::now() + Duration::from_secs(2);
    let mut buf = [0u8; 64];
    while Instant::now() < deadline {
        if dev.write(&pkt).is_err() {
            return None;
        }
        let wait_until = Instant::now() + Duration::from_millis(250);
        while Instant::now() < wait_until {
            if let Ok(n) = dev.read_timeout(&mut buf, 10) {
                if n >= 7
                    && buf[0] == 0x11
                    && (buf[3] & 0x0F) == SWID
                    && buf[1] == DEV_INDEX
                    && buf[2] == FEATURE
                    && ((buf[3] >> 4) & 0x0F) == FUNC
                {
                    let level = buf[4];
                    if level <= 100 {
                        let charging = (buf[6] & 0x01) != 0 && level >= 100;
                        return Some(MouseBatteryInfo { level, charging });
                    }
                }
            }
            thread::sleep(Duration::from_millis(4));
        }
        thread::sleep(Duration::from_millis(20));
    }
    None
}
