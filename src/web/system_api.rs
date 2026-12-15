use crate::config::ConfigStore;
use crate::hardware::win_sys;
use crate::state::AppState;
use crate::util::net::{lan_ips, qr_png_base64};
use axum::body::Body;
use axum::extract::{FromRequest, Multipart, Query, Request, State};
use axum::http::{header, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use base64::Engine;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs;
use std::sync::Arc;
use std::time::Duration;

const MAX_BG_BYTES: usize = 25 * 1024 * 1024;

pub async fn get_config(State(st): State<Arc<AppState>>) -> Json<Value> {
    let cfg = st.config.load_lighting_config();
    Json(json!({ "ok": true, "config": cfg }))
}

pub async fn get_theme(State(st): State<Arc<AppState>>) -> Json<Value> {
    let theme = st.config.load_ui_field("theme", "light");
    let last_tab = st.config.load_ui_field("last_tab", "light");
    let lang = st.config.load_ui_field("lang", "zh");
    Json(json!({
        "ok": true,
        "theme": theme,
        "last_tab": last_tab,
        "lang": lang,
    }))
}

#[derive(Deserialize)]
pub struct ThemePost {
    pub theme: Option<String>,
    pub last_tab: Option<String>,
    pub lang: Option<String>,
}

pub async fn post_theme(
    State(st): State<Arc<AppState>>,
    Json(body): Json<ThemePost>,
) -> Json<Value> {
    if let Some(ref th) = body.theme {
        let _ = st.config.save_ui_field("theme", th);
    }
    if let Some(ref tab) = body.last_tab {
        let _ = st.config.save_ui_field("last_tab", tab);
    }
    if let Some(ref lang) = body.lang {
        let _ = st.config.save_ui_field("lang", lang);
    }
    Json(json!({ "ok": true }))
}

pub async fn get_background(
    State(st): State<Arc<AppState>>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let skin = ConfigStore::norm_bg_skin(q.get("skin").map(|s| s.as_str()).unwrap_or("light"));
    let Some(name) = st.config.load_background_config(skin) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "ok": false, "error": format!("no background for {skin}") })),
        )
            .into_response();
    };
    let path = st.config.assets_dir().join(&name);
    let Ok(bytes) = fs::read(&path) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "ok": false, "error": "file not found" })),
        )
            .into_response();
    };
    let ctype = if name.ends_with(".png") {
        "image/png"
    } else {
        "image/jpeg"
    };
    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, HeaderValue::from_static(ctype))
        .header(header::CACHE_CONTROL, HeaderValue::from_static("no-store"))
        .body(Body::from(bytes))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

pub async fn post_background(
    State(st): State<Arc<AppState>>,
    Query(q): Query<HashMap<String, String>>,
    req: Request,
) -> (StatusCode, Json<Value>) {
    let mut skin_raw = q.get("skin").cloned().unwrap_or_else(|| "light".to_string());
    let is_json = req
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_ascii_lowercase().contains("application/json"))
        .unwrap_or(false);

    if is_json {
        let Ok(body_bytes) = axum::body::to_bytes(req.into_body(), 40 * 1024 * 1024).await else {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "ok": false, "error": "failed to read json body" })),
            );
        };
        let Ok(payload) = serde_json::from_slice::<BgJsonPost>(&body_bytes) else {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "ok": false, "error": "invalid json payload" })),
            );
        };
        if let Some(s) = payload.skin {
            if !s.trim().is_empty() {
                skin_raw = s;
            }
        }
        let raw_url = payload.data.or(payload.dataurl).unwrap_or_default();
        let Some(bytes) = decode_dataurl(&raw_url) else {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "ok": false, "error": "invalid base64 image data" })),
            );
        };
        return save_bg_bytes(&st, &skin_raw, &bytes);
    }

    let Ok(mut multipart) = Multipart::from_request(req, &st).await else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "invalid multipart request" })),
        );
    };
    let mut img_bytes: Option<Vec<u8>> = None;

    while let Ok(Some(field)) = multipart.next_field().await {
        let name = field.name().unwrap_or("").to_string();
        if name == "skin" {
            if let Ok(txt) = field.text().await {
                if !txt.trim().is_empty() {
                    skin_raw = txt;
                }
            }
        } else if name == "file" || name == "image" {
            if let Ok(bytes) = field.bytes().await {
                img_bytes = Some(bytes.to_vec());
            }
        }
    }

    let Some(bytes) = img_bytes else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "missing image data" })),
        );
    };
    save_bg_bytes(&st, &skin_raw, &bytes)
}

pub async fn reset_background(
    State(st): State<Arc<AppState>>,
    Json(body): Json<BgJsonPost>,
) -> Json<Value> {
    let skin = body.skin.as_deref().unwrap_or("light");
    let _ = st.config.delete_background_files(skin);
    Json(json!({ "ok": true }))
}

pub async fn delete_background(
    State(st): State<Arc<AppState>>,
    Query(q): Query<HashMap<String, String>>,
) -> Json<Value> {
    let skin = q.get("skin").map(|s| s.as_str()).unwrap_or("light");
    let _ = st.config.delete_background_files(skin);
    Json(json!({ "ok": true }))
}

#[derive(Deserialize)]
pub struct BgJsonPost {
    pub skin: Option<String>,
    pub data: Option<String>,
    pub dataurl: Option<String>,
}

#[allow(dead_code)]
pub fn save_bg_bytes(st: &AppState, skin_raw: &str, bytes: &[u8]) -> (StatusCode, Json<Value>) {
    if bytes.len() > MAX_BG_BYTES {
        return (
            StatusCode::PAYLOAD_TOO_LARGE,
            Json(json!({ "ok": false, "error": "file exceeds 25MB limit" })),
        );
    }
    let ext = if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        "png"
    } else if bytes.starts_with(&[0xFF, 0xD8]) {
        "jpg"
    } else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "ok": false, "error": "only PNG/JPG images supported" })),
        );
    };
    let skin = ConfigStore::norm_bg_skin(skin_raw);
    let _ = st.config.delete_background_files(skin);
    let assets_dir = st.config.assets_dir();
    let _ = fs::create_dir_all(&assets_dir);
    let filename = format!("background_{skin}.{ext}");
    if let Err(e) = fs::write(assets_dir.join(&filename), bytes) {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "ok": false, "error": e.to_string() })),
        );
    }
    let _ = st.config.save_background_config(skin, &filename);
    (StatusCode::OK, Json(json!({ "ok": true, "filename": filename })))
}

#[allow(dead_code)]
pub fn decode_dataurl(dataurl: &str) -> Option<Vec<u8>> {
    let b64 = dataurl.split(',').nth(1)?;
    base64::engine::general_purpose::STANDARD.decode(b64.trim()).ok()
}

pub async fn get_flow_presets(State(st): State<Arc<AppState>>) -> Json<Value> {
    let presets = st.config.load_flow_presets();
    Json(json!({ "ok": true, "presets": presets }))
}

pub async fn get_autostart(State(st): State<Arc<AppState>>) -> Json<Value> {
    let enabled = st.config.load_app_bool("autostart", false);
    let registry = win_sys::is_registry_autostart_for(&st.exe_path);
    Json(json!({ "ok": true, "enabled": enabled, "registry": registry }))
}

#[derive(Deserialize)]
pub struct TogglePost {
    pub enabled: bool,
}

pub async fn post_autostart(
    State(st): State<Arc<AppState>>,
    Json(body): Json<TogglePost>,
) -> Json<Value> {
    let _ = st.config.save_app_bool("autostart", body.enabled);
    let reg_res = win_sys::set_registry_autostart(body.enabled, &st.exe_path);
    match reg_res {
        Ok(_) => Json(json!({
            "ok": true,
            "enabled": body.enabled,
            "registry": win_sys::is_registry_autostart_for(&st.exe_path),
        })),
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}

pub async fn get_open_browser(State(st): State<Arc<AppState>>) -> Json<Value> {
    let enabled = st.config.load_app_bool("open_browser_on_start", true);
    Json(json!({ "ok": true, "enabled": enabled }))
}

pub async fn post_open_browser(
    State(st): State<Arc<AppState>>,
    Json(body): Json<TogglePost>,
) -> Json<Value> {
    let _ = st.config.save_app_bool("open_browser_on_start", body.enabled);
    Json(json!({ "ok": true, "enabled": body.enabled }))
}

pub async fn get_steelseries_sync(State(st): State<Arc<AppState>>) -> Json<Value> {
    let enabled = st.steelseries_sync.load(std::sync::atomic::Ordering::Relaxed);
    Json(json!({ "ok": true, "enabled": enabled }))
}

pub async fn post_steelseries_sync(
    State(st): State<Arc<AppState>>,
    Json(body): Json<TogglePost>,
) -> Json<Value> {
    st.steelseries_sync
        .store(body.enabled, std::sync::atomic::Ordering::Relaxed);
    let _ = st.config.save_app_bool("steelseries_sync", body.enabled);
    if !body.enabled {
        if let Some(ref ss) = st.steelseries_rgb {
            ss.set_color([0, 0, 0], true);
        }
    }
    Json(json!({ "ok": true, "enabled": body.enabled }))
}

pub async fn get_mijia_sync(State(st): State<Arc<AppState>>) -> Json<Value> {
    let enabled = st.mijia_sync.load(std::sync::atomic::Ordering::Relaxed);
    Json(json!({ "ok": true, "enabled": enabled }))
}

pub async fn post_mijia_sync(
    State(st): State<Arc<AppState>>,
    Json(body): Json<TogglePost>,
) -> Json<Value> {
    st.mijia_sync
        .store(body.enabled, std::sync::atomic::Ordering::Relaxed);
    let _ = st.config.save_app_bool("mijia_sync", body.enabled);
    if !body.enabled {
        if let Some(ref mj) = st.mijia_strip {
            mj.set_solid([0, 0, 0], true);
        }
    }
    Json(json!({ "ok": true, "enabled": body.enabled }))
}

pub async fn get_deps_status(State(st): State<Arc<AppState>>) -> Json<Value> {
    let s = st
        .deps_status
        .read()
        .map(|g| g.clone())
        .unwrap_or_else(|_| crate::hardware::win_sys::DepsStatus {
            missing_openrgb: false,
            missing_lhm: false,
            downloading: false,
            done: true,
            error: None,
            stage: String::new(),
            percent: 100.0,
            downloaded_mb: 0.0,
            total_mb: 0.0,
            speed: String::new(),
        });
    Json(json!({
        "ok": true,
        "missing_openrgb": s.missing_openrgb,
        "missing_lhm": s.missing_lhm,
        "downloading": s.downloading,
        "done": s.done,
        "error": s.error,
        "stage": s.stage,
        "percent": s.percent,
        "downloaded_mb": s.downloaded_mb,
        "total_mb": s.total_mb,
        "speed": s.speed,
    }))
}

pub async fn post_deps_download(State(st): State<Arc<AppState>>) -> Json<Value> {
    st.start_deps_download_if_needed();
    Json(json!({ "ok": true }))
}

pub async fn get_lan(State(st): State<Arc<AppState>>) -> Json<Value> {
    let (ips, primary) = lan_ips();
    let urls: Vec<String> = ips
        .iter()
        .map(|ip| format!("http://{ip}:{}/", st.web_port))
        .collect();
    Json(json!({
        "ok": true,
        "port": st.web_port,
        "ips": ips,
        "primary": primary,
        "urls": urls,
    }))
}

pub async fn get_qr(State(st): State<Arc<AppState>>) -> Json<Value> {
    let (ips, primary) = lan_ips();
    let Some(ip) = primary.or_else(|| ips.first().cloned()) else {
        return Json(json!({ "ok": false, "error": "no LAN ip found" }));
    };
    let url = format!("http://{ip}:{}/", st.web_port);
    match qr_png_base64(&url) {
        Ok(b64) => Json(json!({
            "ok": true,
            "url": url,
            "ips": ips,
            "dataurl": format!("data:image/png;base64,{b64}"),
        })),
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}

#[derive(Deserialize)]
pub struct ServicePost {
    pub action: String,
}

pub async fn post_service(
    State(st): State<Arc<AppState>>,
    Json(body): Json<ServicePost>,
) -> Json<Value> {
    let action = body.action.trim().to_ascii_lowercase();
    if action != "restart" && action != "stop" {
        return Json(json!({ "ok": false, "error": "unsupported action" }));
    }
    let exe = st.exe_path.clone();
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(400)).await;
        if action == "restart" {
            let _ = win_sys::spawn_self_restart(&exe);
        } else if action == "stop" {
            win_sys::kill_openrgb();
        }
        std::process::exit(0);
    });
    Json(json!({ "ok": true }))
}
