use crossbeam_channel::{Receiver, RecvTimeoutError, Sender};
use serde_json::json;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

fn core_props_path() -> PathBuf {
    let pd = std::env::var("ProgramData").unwrap_or_else(|_| r"C:\ProgramData".into());
    PathBuf::from(pd)
        .join("SteelSeries")
        .join("SteelSeries Engine 3")
        .join("coreProps.json")
}

fn read_gamesense_address() -> Option<String> {
    let txt = std::fs::read_to_string(core_props_path()).ok()?;
    let val: serde_json::Value = serde_json::from_str(&txt).ok()?;
    let addr = val.get("address")?.as_str()?.trim();
    if addr.is_empty() {
        None
    } else {
        Some(addr.to_string())
    }
}

fn http_post_json(addr_str: &str, path: &str, body: &str) -> Result<u16, String> {
    let addr: SocketAddr = addr_str
        .parse()
        .map_err(|e| format!("bad GameSense addr {addr_str}: {e}"))?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(300))
        .map_err(|e| format!("GameSense connect failed: {e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(400)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(400)));
    let _ = stream.set_nodelay(true);

    let req = format!(
        "POST {path} HTTP/1.1\r\nHost: {addr_str}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("GameSense write failed: {e}"))?;

    let mut resp = [0u8; 64];
    let n = stream.read(&mut resp).unwrap_or(0);
    if n >= 12 {
        let head = String::from_utf8_lossy(&resp[..n]);
        if let Some(code_str) = head.split_whitespace().nth(1) {
            if let Ok(code) = code_str.parse::<u16>() {
                return Ok(code);
            }
        }
    }
    Err("GameSense empty HTTP response".into())
}

fn register_and_bind(addr: &str) -> Result<(), String> {
    let meta = json!({
        "game": "WEBRGB",
        "game_display_name": "WebRGB",
        "developer": "WebRGB",
        "deinitialize_timer_length_ms": 60000
    })
    .to_string();
    let code = http_post_json(addr, "/game_metadata", &meta)?;
    if code >= 400 {
        return Err(format!("game_metadata HTTP {code}"));
    }

    let mut handlers = Vec::new();
    let zoned_specs: &[(&str, &[&str])] = &[
        ("rgb-1-zone", &["one"]),
        ("rgb-2-zone", &["one", "two"]),
        ("rgb-3-zone", &["one", "two", "three"]),
        ("rgb-4-zone", &["one", "two", "three", "four"]),
        ("rgb-5-zone", &["one", "two", "three", "four", "five"]),
        ("rgb-8-zone", &["one", "two", "three", "four", "five", "six", "seven", "eight"]),
        (
            "rgb-12-zone",
            &[
                "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
                "eleven", "twelve",
            ],
        ),
        ("rgb-per-key-zones", &["all"]),
        ("headset", &["earcups"]),
        ("mouse", &["wheel", "logo", "base"]),
        ("mousepad", &["one", "two"]),
        ("keyboard", &["all"]),
        ("indicator", &["one"]),
        ("rgb-zoned-device", &["all"]),
    ];
    for (dev_type, zones) in zoned_specs {
        for zone in *zones {
            handlers.push(json!({
                "device-type": dev_type,
                "zone": zone,
                "mode": "context-color",
                "context-frame-key": "rgb"
            }));
        }
    }

    let bind = json!({
        "game": "WEBRGB",
        "event": "COLOR",
        "min_value": 0,
        "max_value": 100,
        "value_optional": true,
        "handlers": handlers
    })
    .to_string();
    let code = http_post_json(addr, "/bind_game_event", &bind)?;
    if code >= 400 {
        return Err(format!("bind_game_event HTTP {code}"));
    }
    Ok(())
}

fn send_color_event(addr: &str, rgb: [u8; 3]) -> Result<(), String> {
    let payload = json!({
        "game": "WEBRGB",
        "event": "COLOR",
        "data": {
            "value": 100,
            "frame": {
                "rgb": {
                    "red": rgb[0],
                    "green": rgb[1],
                    "blue": rgb[2]
                }
            }
        }
    })
    .to_string();
    let code = http_post_json(addr, "/game_event", &payload)?;
    if code >= 400 {
        return Err(format!("game_event HTTP {code}"));
    }
    Ok(())
}

pub struct SteelSeriesDevice {
    pub name: String,
    tx: Sender<[u8; 3]>,
    status: Mutex<(String, [u8; 3])>,
}

impl SteelSeriesDevice {
    pub fn probe() -> Option<Arc<Self>> {
        if !core_props_path().exists() {
            return None;
        }
        let (tx, rx) = crossbeam_channel::unbounded::<[u8; 3]>();
        let dev = Arc::new(Self {
            name: "SteelSeries PrismSync (GameDAC)".to_string(),
            tx,
            status: Mutex::new(("Off".to_string(), [0, 0, 0])),
        });
        thread::Builder::new()
            .name("steelseries-gs-tx".into())
            .spawn(move || sender_loop(rx))
            .ok();
        tracing::info!("Initialized SteelSeries PrismSync GameSense bridge");
        Some(dev)
    }

    pub fn set_color(&self, rgb: [u8; 3], is_off: bool) {
        let target = if is_off { [0, 0, 0] } else { rgb };
        if let Ok(mut st) = self.status.lock() {
            *st = (if is_off { "Off" } else { "Direct" }.to_string(), target);
        }
        let _ = self.tx.send(target);
    }

    pub fn status_snapshot(&self) -> (String, [u8; 3]) {
        self.status
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| ("Off".to_string(), [0, 0, 0]))
    }
}

fn sender_loop(rx: Receiver<[u8; 3]>) {
    let mut cached_addr: Option<String> = None;
    let mut registered = false;
    let mut last_rgb: Option<[u8; 3]> = None;
    let mut last_sent = Instant::now() - Duration::from_secs(60);

    loop {
        let next_rgb = match rx.recv_timeout(Duration::from_secs(15)) {
            Ok(mut c) => {
                while let Ok(newer) = rx.try_recv() {
                    c = newer;
                }
                c
            }
            Err(RecvTimeoutError::Timeout) => {
                if let Some(c) = last_rgb {
                    c
                } else {
                    continue;
                }
            }
            Err(RecvTimeoutError::Disconnected) => break,
        };

        // Coalesce identical color updates unless 15s keepalive elapsed
        if last_rgb == Some(next_rgb) && last_sent.elapsed() < Duration::from_secs(15) {
            continue;
        }

        // Pace HTTP calls to <= ~25fps so SteelSeriesEngine stays responsive
        let since = last_sent.elapsed();
        if since < Duration::from_millis(35) {
            thread::sleep(Duration::from_millis(35) - since);
        }

        if cached_addr.is_none() {
            cached_addr = read_gamesense_address();
            registered = false;
        }
        let Some(ref addr) = cached_addr else {
            last_rgb = Some(next_rgb);
            last_sent = Instant::now();
            continue;
        };

        if !registered {
            if register_and_bind(addr).is_ok() {
                registered = true;
            } else {
                cached_addr = None;
                last_rgb = Some(next_rgb);
                last_sent = Instant::now();
                continue;
            }
        }

        if send_color_event(addr, next_rgb).is_err() {
            // Port may have changed or Engine restarted; force re-read + re-register next time
            cached_addr = None;
            registered = false;
        } else {
            last_rgb = Some(next_rgb);
            last_sent = Instant::now();
        }
    }
}
