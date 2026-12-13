use crate::engine::EngineCmd;
use crate::hardware::openrgb::DeviceType;
use crate::hardware::win_sys;
use crate::state::AppState;
use crate::util::color::hex_to_rgb;
use axum::extract::State;
use axum::Json;
use serde::Deserialize;
use serde_json::{json, Value};
use std::sync::Arc;

fn normalize_targets(targets: &Option<Value>, target: &Option<String>) -> Vec<String> {
    if let Some(Value::Array(arr)) = targets {
        let items: Vec<String> = arr
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
            .filter(|s| !s.is_empty())
            .collect();
        if !items.is_empty() {
            return items;
        }
    } else if let Some(Value::String(s)) = targets {
        let items: Vec<String> = s
            .split(',')
            .map(|p| p.trim().to_string())
            .filter(|p| !p.is_empty())
            .collect();
        if !items.is_empty() {
            return items;
        }
    }
    if let Some(t) = target {
        let t = t.trim();
        if !t.is_empty() {
            return vec![t.to_string()];
        }
    }
    vec!["all".to_string()]
}

pub async fn get_devices(State(st): State<Arc<AppState>>) -> Json<Value> {
    let st_clone = Arc::clone(&st);
    let res = tokio::task::spawn_blocking(move || {
        let kb_status = st_clone.via.get_status();
        let tel = st_clone.engine.telemetry();
        let smbios = win_sys::get_smbios_info();
        let mut dram_idx = 0usize;

        let orgb_res = st_clone.openrgb.with_shared(|client| {
            let _ = client.refresh_devices();
            let mut out = Vec::new();
            let mut has_gpu = false;
            let mut has_mouse = false;
            for dev in &client.devices {
                if dev.dev_type == DeviceType::Gpu {
                    has_gpu = true;
                }
                if dev.dev_type == DeviceType::Mouse {
                    has_mouse = true;
                }
                let active_m = dev
                    .modes
                    .iter()
                    .find(|m| m.id == dev.active_mode)
                    .or_else(|| dev.modes.get(dev.active_mode.max(0) as usize));
                let mut mode_name = active_m.map(|m| m.name.clone());
                let mut col: Option<[u8; 3]> = active_m
                    .and_then(|m| m.colors.first().copied())
                    .or_else(|| dev.colors.first().copied());

                if dev.dev_type == DeviceType::Mouse {
                    if let Some((mc, mm)) = st_clone.openrgb.mouse_last_info(&dev.name) {
                        col = Some(mc);
                        mode_name = Some(mm);
                    } else {
                        col = Some([0, 0, 0]);
                        mode_name = Some("Off".to_string());
                    }
                }

                let applied_mode = tel.last_mode.as_ref().and_then(|lm| {
                    let matched = match dev.dev_type {
                        DeviceType::Motherboard | DeviceType::LedStrip => {
                            tel.last_targets.iter().any(|t| t == "mb" || t == "all")
                        }
                        DeviceType::Dram => {
                            tel.last_targets.iter().any(|t| t == "dram" || t == "all")
                        }
                        DeviceType::Gpu => {
                            tel.last_targets.iter().any(|t| t == "gpu" || t == "all")
                        }
                        DeviceType::Mouse => {
                            tel.last_targets.iter().any(|t| t == "mouse" || t == "all")
                        }
                        _ => false,
                    };
                    if matched {
                        Some(lm.clone())
                    } else {
                        None
                    }
                });

                let mut info = json!({
                    "id": dev.id,
                    "name": dev.name,
                    "type": dev.dev_type.api_name(),
                    "active_mode": mode_name,
                    "color": col,
                    "modes": dev.modes.iter().map(|m| m.name.as_str()).collect::<Vec<_>>(),
                    "zones": dev.zones.iter().map(|z| z.name.as_str()).collect::<Vec<_>>(),
                    "applied_mode": applied_mode,
                });

                if dev.dev_type == DeviceType::Dram && !smbios.dimms.is_empty() {
                    let meta = &smbios.dimms[dram_idx % smbios.dimms.len()];
                    dram_idx += 1;
                    let bm = format!("{} {}", meta.brand, meta.model).trim().to_string();
                    if !bm.is_empty() {
                        info["spd"] = json!(bm);
                    }
                }

                if dev.dev_type == DeviceType::Mouse {
                    if let Some(bat) = st_clone.mouse_bat.read_battery() {
                        info["battery"] = json!({ "level": bat.level, "charging": bat.charging });
                    }
                }

                out.push(info);
            }

            if !has_gpu {
                if let Some(ref g) = st_clone.gpu_rgb {
                    let (gmode, gcol) = g.status_snapshot();
                    let applied_mode = tel.last_mode.as_ref().and_then(|lm| {
                        if tel.last_targets.iter().any(|t| t == "gpu" || t == "all") {
                            Some(lm.clone())
                        } else {
                            None
                        }
                    });
                    out.push(json!({
                        "id": 9001,
                        "name": g.name,
                        "type": "GPU",
                        "active_mode": gmode,
                        "color": gcol,
                        "modes": ["Direct", "Static", "Breathing", "Spectrum Cycle", "Rainbow", "Off"],
                        "zones": ["GPU"],
                        "applied_mode": applied_mode,
                    }));
                }
            }
            if !has_mouse {
                if let Some(ref m) = st_clone.mouse_rgb {
                    let (mmode, mcol) = m.status_snapshot();
                    let applied_mode = tel.last_mode.as_ref().and_then(|lm| {
                        if tel.last_targets.iter().any(|t| t == "mouse" || t == "all") {
                            Some(lm.clone())
                        } else {
                            None
                        }
                    });
                    let mut minfo = json!({
                        "id": 9002,
                        "name": m.name,
                        "type": "MOUSE",
                        "active_mode": mmode,
                        "color": mcol,
                        "modes": ["Direct", "Off", "Static", "Breathing", "Spectrum Cycle"],
                        "zones": ["Logo"],
                        "applied_mode": applied_mode,
                    });
                    if let Some(bat) = st_clone.mouse_bat.read_battery() {
                        minfo["battery"] = json!({ "level": bat.level, "charging": bat.charging });
                    }
                    out.push(minfo);
                }
            }
            if let Some(ref ss) = st_clone.steelseries_rgb {
                let (smode, scol) = ss.status_snapshot();
                let sync_on = st_clone
                    .steelseries_sync
                    .load(std::sync::atomic::Ordering::Relaxed);
                out.push(json!({
                    "id": 9003,
                    "name": ss.name,
                    "type": "HEADSET",
                    "active_mode": if sync_on { smode } else { "Off".to_string() },
                    "color": scol,
                    "modes": ["Direct", "Off"],
                    "zones": ["Earcups"],
                    "applied_mode": if sync_on { tel.last_mode.clone() } else { None },
                }));
            }
            if let Some(ref mj) = st_clone.mijia_strip {
                let (jmode, jcol) = mj.status_snapshot();
                let sync_on = st_clone
                    .mijia_sync
                    .load(std::sync::atomic::Ordering::Relaxed);
                out.push(json!({
                    "id": 9004,
                    "name": mj.name,
                    "type": "LEDSTRIP",
                    "active_mode": if sync_on { jmode } else { "Off".to_string() },
                    "color": jcol,
                    "modes": ["Direct", "Off"],
                    "zones": [format!("ARGB ({} LEDs)", mj.led_count)],
                    "applied_mode": if sync_on { tel.last_mode.clone() } else { None },
                }));
            }
            Ok(out)
        });

        match orgb_res {
            Ok(devices) => json!({
                "connected": true,
                "devices": devices,
                "keyboard": kb_status,
                "peripherals": []
            }),
            Err(_) => json!({
                "connected": false,
                "error": "",
                "keyboard": kb_status,
                "peripherals": []
            }),
        }
    })
    .await
    .unwrap_or_else(|_| json!({ "connected": false, "error": "" }));

    Json(res)
}

pub async fn get_spectrum_color(State(st): State<Arc<AppState>>) -> Json<Value> {
    let t = st.engine.telemetry();
    Json(json!({ "active": t.spectrum_active, "color": t.spectrum_color }))
}

pub async fn get_rainbow_color(State(st): State<Arc<AppState>>) -> Json<Value> {
    let t = st.engine.telemetry();
    Json(json!({ "active": t.rainbow_active, "color": t.rainbow_color }))
}

pub async fn get_breathflash_color(State(st): State<Arc<AppState>>) -> Json<Value> {
    let t = st.engine.telemetry();
    Json(json!({
        "active": t.breathflash_active,
        "color": t.breathflash_color,
        "kb_status": Value::Null
    }))
}

pub async fn get_screen_sync_color(State(st): State<Arc<AppState>>) -> Json<Value> {
    let t = st.engine.telemetry();
    Json(json!({ "active": t.screen_sync_active, "color": t.screen_sync_color }))
}

pub async fn get_mode_speeds(State(st): State<Arc<AppState>>) -> Json<Value> {
    let speeds = st.mode_speeds.read().map(|g| g.clone()).unwrap_or_default();
    Json(json!({ "ok": true, "speeds": speeds }))
}

#[derive(Deserialize)]
pub struct ModeSpeedPost {
    pub mode: String,
    pub speed: f64,
}

pub async fn post_mode_speed(
    State(st): State<Arc<AppState>>,
    Json(body): Json<ModeSpeedPost>,
) -> Json<Value> {
    let sp = body.speed.clamp(0.1, 2.0);
    if let Ok(mut g) = st.mode_speeds.write() {
        g.insert(body.mode.clone(), sp);
    }
    let _ = st.config.save_mode_speed(&body.mode, sp);
    st.engine.send(EngineCmd::UpdateSpeed {
        mode: body.mode.clone(),
        speed: sp,
    });
    Json(json!({ "ok": true, "mode": body.mode, "speed": sp }))
}

#[derive(Deserialize)]
pub struct AnimSpeedPost {
    pub mode: Option<String>,
    pub speed: Option<f64>,
}

pub async fn post_anim_speed(
    State(st): State<Arc<AppState>>,
    Json(body): Json<AnimSpeedPost>,
) -> Json<Value> {
    if let (Some(mode), Some(speed)) = (body.mode, body.speed) {
        let sp = speed.clamp(0.1, 2.0);
        if let Ok(mut g) = st.mode_speeds.write() {
            g.insert(mode.clone(), sp);
        }
        let _ = st.config.save_mode_speed(&mode, sp);
        st.engine.send(EngineCmd::UpdateSpeed { mode, speed: sp });
    }
    Json(json!({ "ok": true }))
}

#[derive(Deserialize)]
pub struct ApplyPost {
    pub mode: Option<String>,
    pub color: Option<String>,
    pub color1: Option<String>,
    pub color2: Option<String>,
    pub targets: Option<Value>,
    pub target: Option<String>,
    pub speed: Option<f64>,
}

pub async fn post_apply(
    State(st): State<Arc<AppState>>,
    Json(body): Json<ApplyPost>,
) -> Json<Value> {
    let Some(ref mode) = body.mode else {
        return Json(json!({ "ok": false, "error": "缺少 mode 参数" }));
    };
    let color_hex = body
        .color
        .as_deref()
        .or(body.color1.as_deref())
        .unwrap_or("#000000");
    let targets = normalize_targets(&body.targets, &body.target);
    let targets_str = targets.join(",");
    let c1 = hex_to_rgb(color_hex)
        .map(|(r, g, b)| [r, g, b])
        .unwrap_or([0, 0, 0]);
    let c2 = body
        .color2
        .as_deref()
        .and_then(hex_to_rgb)
        .map(|(r, g, b)| [r, g, b])
        .unwrap_or([112, 48, 160]);
    let speed = body.speed.unwrap_or(1.0).clamp(0.1, 2.0);

    {
        let _guard = st.apply_lock.lock();
        st.engine.send(EngineCmd::Apply {
            mode: mode.clone(),
            color1: c1,
            color2: c2,
            targets: targets.clone(),
            speed,
        });

        match mode.as_str() {
            "Static" => {
                let _ = st.config.save_lighting_config(
                    Some(mode),
                    Some(color_hex),
                    Some(&targets_str),
                    None,
                    None,
                    Some(color_hex),
                    None,
                );
            }
            "Breathing" => {
                let _ = st.config.save_lighting_config(
                    Some(mode),
                    Some(color_hex),
                    Some(&targets_str),
                    None,
                    None,
                    None,
                    Some(color_hex),
                );
            }
            "Light Flow" => {
                let _ = st.config.save_lighting_config(
                    Some(mode),
                    None,
                    Some(&targets_str),
                    Some(color_hex),
                    body.color2.as_deref(),
                    None,
                    None,
                );
            }
            _ => {
                let _ = st.config.save_lighting_config(
                    Some(mode),
                    Some(color_hex),
                    Some(&targets_str),
                    None,
                    None,
                    None,
                    None,
                );
            }
        }
        if body.speed.is_some() {
            if let Ok(mut g) = st.mode_speeds.write() {
                g.insert(mode.clone(), speed);
            }
            let _ = st.config.save_mode_speed(mode, speed);
        }
    }

    Json(json!({ "ok": true, "applied": targets, "skipped": [] }))
}

#[derive(Deserialize)]
pub struct FramePost {
    pub mode: Option<String>,
    pub color: Option<String>,
    pub color1: Option<String>,
    pub color2: Option<String>,
    pub targets: Option<Value>,
    pub target: Option<String>,
}

pub async fn post_frame(
    State(st): State<Arc<AppState>>,
    Json(body): Json<FramePost>,
) -> Json<Value> {
    let mode = body.mode.unwrap_or_else(|| "Direct".to_string());
    let c1_hex = body
        .color1
        .as_deref()
        .or(body.color.as_deref())
        .unwrap_or("#000000");
    let c1 = hex_to_rgb(c1_hex)
        .map(|(r, g, b)| [r, g, b])
        .unwrap_or([0, 0, 0]);
    let c2 = body
        .color2
        .as_deref()
        .and_then(hex_to_rgb)
        .map(|(r, g, b)| [r, g, b])
        .unwrap_or([112, 48, 160]);
    let targets = normalize_targets(&body.targets, &body.target);

    st.engine.send(EngineCmd::ExternalFrame {
        mode,
        color1: c1,
        color2: c2,
        targets,
    });
    Json(json!({ "ok": true }))
}
