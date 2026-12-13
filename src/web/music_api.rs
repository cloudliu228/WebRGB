use crate::engine::{EngineCmd, MusicRuntimeParams};
use crate::state::AppState;
use crate::util::color::hex_to_rgb;
use axum::extract::State;
use axum::Json;
use serde::Deserialize;
use serde_json::{json, Value};
use std::sync::Arc;

pub async fn get_music_color(State(st): State<Arc<AppState>>) -> Json<Value> {
    let t = st.engine.telemetry();
    Json(json!({
        "active": t.music_active,
        "frac": t.music_frac,
        "bg": t.music_bg,
        "fg": t.music_fg,
        "norm": (t.music_norm * 10000.0).round() / 10000.0,
        "peak": (t.music_peak * 10000.0).round() / 10000.0,
        "level": (t.music_level * 10000.0).round() / 10000.0,
        "kb_on": t.music_kb_on,
        "kb_ratio": t.music_kb_ratio,
        "kb_off": (t.music_kb_off * 10000.0).round() / 10000.0,
        "lo": (t.music_lo * 10000.0).round() / 10000.0,
        "hi": (t.music_hi * 10000.0).round() / 10000.0,
        "span": (t.music_span * 10000.0).round() / 10000.0
    }))
}

pub async fn get_music_range(State(st): State<Arc<AppState>>) -> Json<Value> {
    let cfg = st.music_cfg.read().map(|g| g.clone()).unwrap_or_default();
    let bg = hex_to_rgb(&cfg.bg).map(|(r, g, b)| [r, g, b]).unwrap_or([0, 64, 255]);
    let fg = hex_to_rgb(&cfg.fg).map(|(r, g, b)| [r, g, b]).unwrap_or([255, 0, 0]);
    Json(json!({
        "ok": true,
        "bg": bg,
        "fg": fg,
        "gain": cfg.gain,
        "fill_floor": cfg.fill_floor,
        "gamma": cfg.gamma,
        "kb_threshold": cfg.kb_threshold,
        "kb_window": cfg.kb_window,
        "flip_scope": cfg.flip_scope
    }))
}

#[derive(Deserialize)]
pub struct MusicRangePost {
    pub bg: Option<String>,
    pub fg: Option<String>,
    pub gain: Option<f64>,
    pub fill_floor: Option<f64>,
    pub gamma: Option<f64>,
    pub kb_threshold: Option<f64>,
    pub kb_window: Option<f64>,
    pub flip_scope: Option<Value>,
}

pub async fn post_music_range(
    State(st): State<Arc<AppState>>,
    Json(body): Json<MusicRangePost>,
) -> Json<Value> {
    let updated = {
        let Ok(mut cfg) = st.music_cfg.write() else {
            return Json(json!({ "ok": false, "error": "lock error" }));
        };
        if let Some(ref b) = body.bg {
            if hex_to_rgb(b).is_some() {
                cfg.bg = b.trim().to_string();
            }
        }
        if let Some(ref f) = body.fg {
            if hex_to_rgb(f).is_some() {
                cfg.fg = f.trim().to_string();
            }
        }
        if let Some(v) = body.gain {
            cfg.gain = v.clamp(0.3, 6.0);
        }
        if let Some(v) = body.fill_floor {
            cfg.fill_floor = v.clamp(0.0, 0.5);
        }
        if let Some(v) = body.gamma {
            cfg.gamma = v.clamp(1.0, 5.0);
        }
        if let Some(v) = body.kb_threshold {
            cfg.kb_threshold = v.clamp(0.05, 0.95);
        }
        if let Some(v) = body.kb_window {
            cfg.kb_window = v.clamp(2.0, 30.0);
        }
        if let Some(ref fs_val) = body.flip_scope {
            if let Some(arr) = fs_val.as_array() {
                cfg.flip_scope = arr
                    .iter()
                    .filter_map(|v| v.as_str().map(|s| s.trim().to_ascii_lowercase()))
                    .filter(|s| !s.is_empty())
                    .collect();
            } else if let Some(s) = fs_val.as_str() {
                cfg.flip_scope = s
                    .split(',')
                    .map(|p| p.trim().to_ascii_lowercase())
                    .filter(|p| !p.is_empty())
                    .collect();
            }
        }
        cfg.clone()
    };

    let _ = st.config.save_music_config(&updated);
    st.engine
        .send(EngineCmd::UpdateMusicParams(MusicRuntimeParams::from(&updated)));

    let bg = hex_to_rgb(&updated.bg).map(|(r, g, b)| [r, g, b]).unwrap_or([0, 64, 255]);
    let fg = hex_to_rgb(&updated.fg).map(|(r, g, b)| [r, g, b]).unwrap_or([255, 0, 0]);
    Json(json!({
        "ok": true,
        "bg": bg,
        "fg": fg,
        "gain": updated.gain,
        "fill_floor": updated.fill_floor,
        "gamma": updated.gamma,
        "kb_threshold": updated.kb_threshold,
        "kb_window": updated.kb_window,
        "flip_scope": updated.flip_scope
    }))
}

pub async fn get_music_audio(State(st): State<Arc<AppState>>) -> Json<Value> {
    let cfg = st.music_cfg.read().map(|g| g.clone()).unwrap_or_default();
    let t = st.engine.telemetry();
    Json(json!({
        "ok": true,
        "audio_mode": cfg.audio_mode,
        "audio_device": cfg.audio_device,
        "loopback_available": true,
        "loopback_active": t.loopback_active,
        "loopback_device": t.loopback_device,
        "loopback_peak": t.loopback_peak
    }))
}

#[derive(Deserialize)]
pub struct MusicAudioPost {
    pub audio_mode: Option<String>,
    pub audio_device: Option<String>,
}

pub async fn post_music_audio(
    State(st): State<Arc<AppState>>,
    Json(body): Json<MusicAudioPost>,
) -> Json<Value> {
    let updated = {
        let Ok(mut cfg) = st.music_cfg.write() else {
            return Json(json!({ "ok": false, "error": "lock error" }));
        };
        if let Some(ref am) = body.audio_mode {
            let norm = am.trim().to_ascii_lowercase();
            if !matches!(norm.as_str(), "auto" | "loopback" | "session") {
                return Json(json!({ "ok": false, "error": "audio_mode 必须是 auto/loopback/session" }));
            }
            cfg.audio_mode = norm;
        }
        if let Some(ref adv) = body.audio_device {
            cfg.audio_device = adv.trim().to_string();
        }
        cfg.clone()
    };

    let _ = st.config.save_music_config(&updated);
    st.engine
        .send(EngineCmd::UpdateMusicParams(MusicRuntimeParams::from(&updated)));

    let t = st.engine.telemetry();
    Json(json!({
        "ok": true,
        "audio_mode": updated.audio_mode,
        "audio_device": updated.audio_device,
        "loopback_active": t.loopback_active
    }))
}
