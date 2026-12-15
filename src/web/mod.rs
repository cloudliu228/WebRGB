pub mod lighting_api;
pub mod monitor_api;
pub mod music_api;
pub mod system_api;

use crate::state::AppState;
use axum::body::Body;
use axum::extract::{DefaultBodyLimit, State};
use axum::http::{header, HeaderValue, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use std::fs;
use std::sync::Arc;
use tower_http::cors::CorsLayer;

const STATIC_WHITELIST: &[(&str, &str, &str)] = &[
    ("/README.html", "README.html", "text/html; charset=utf-8"),
    ("/README.cn.html", "README.cn.html", "text/html; charset=utf-8"),
    ("/README.en.html", "README.en.html", "text/html; charset=utf-8"),
    ("/Geforce Bold.ttf", "Geforce Bold.ttf", "font/ttf"),
    ("/Geforce%20Bold.ttf", "Geforce Bold.ttf", "font/ttf"),
    ("/Geforce Light.ttf", "Geforce Light.ttf", "font/ttf"),
    ("/Geforce%20Light.ttf", "Geforce Light.ttf", "font/ttf"),
    ("/WebRGB.ico", "WebRGB.ico", "image/x-icon"),
    ("/favicon.ico", "WebRGB.ico", "image/x-icon"),
    ("/192.png", "192.png", "image/png"),
    ("/screen_sync_icon.png", "screen_sync_icon.png", "image/png"),
    ("/music-icon.png", "music-icon.png", "image/png"),
];

pub fn build_router(state: Arc<AppState>) -> Router {
    let bg_upload_route = Router::new()
        .route(
            "/api/background",
            get(system_api::get_background)
                .post(system_api::post_background)
                .delete(system_api::delete_background),
        )
        .route("/api/background/reset", post(system_api::reset_background))
        .layer(DefaultBodyLimit::max(40 * 1024 * 1024));

    Router::new()
        .route("/", get(serve_index))
        .route("/index.html", get(serve_index))
        .route("/api/config", get(system_api::get_config))
        .route("/api/theme", get(system_api::get_theme).post(system_api::post_theme))
        .route("/api/flow_presets", get(system_api::get_flow_presets))
        .route(
            "/api/autostart",
            get(system_api::get_autostart).post(system_api::post_autostart),
        )
        .route(
            "/api/open_browser",
            get(system_api::get_open_browser).post(system_api::post_open_browser),
        )
        .route(
            "/api/hide_console",
            get(system_api::get_open_browser).post(system_api::post_open_browser),
        )
        .route(
            "/api/steelseries_sync",
            get(system_api::get_steelseries_sync).post(system_api::post_steelseries_sync),
        )
        .route(
            "/api/mijia_sync",
            get(system_api::get_mijia_sync).post(system_api::post_mijia_sync),
        )
        .route("/api/deps_status", get(system_api::get_deps_status))
        .route("/api/deps_download", post(system_api::post_deps_download))
        .route("/api/lan", get(system_api::get_lan))
        .route("/api/qr", get(system_api::get_qr))
        .route("/api/service", post(system_api::post_service))
        .route("/api/status", get(monitor_api::get_status))
        .route("/api/oc", get(monitor_api::get_oc).post(monitor_api::post_oc))
        .route(
            "/api/fan_curve",
            get(monitor_api::get_fan_curve).post(monitor_api::post_fan_curve),
        )
        .route("/api/fan_note", post(monitor_api::post_fan_note))
        .route("/api/fan_calibrate", post(monitor_api::post_fan_calibrate))
        .route("/api/devices", get(lighting_api::get_devices))
        .route("/api/apply", post(lighting_api::post_apply))
        .route("/api/frame", post(lighting_api::post_frame))
        .route("/api/spectrum_color", get(lighting_api::get_spectrum_color))
        .route("/api/rainbow_color", get(lighting_api::get_rainbow_color))
        .route("/api/breathflash_color", get(lighting_api::get_breathflash_color))
        .route("/api/screen_sync_color", get(lighting_api::get_screen_sync_color))
        .route("/api/mode_speeds", get(lighting_api::get_mode_speeds))
        .route("/api/mode_speed", post(lighting_api::post_mode_speed))
        .route("/api/anim_speed", post(lighting_api::post_anim_speed))
        .route("/api/music_color", get(music_api::get_music_color))
        .route(
            "/api/music_range",
            get(music_api::get_music_range).post(music_api::post_music_range),
        )
        .route(
            "/api/music_audio",
            get(music_api::get_music_audio).post(music_api::post_music_audio),
        )
        .merge(bg_upload_route)
        .fallback(serve_static_whitelist)
        .layer(CorsLayer::permissive())
        .with_state(state)
}

async fn serve_index(State(st): State<Arc<AppState>>) -> Response {
    let path = st.base_dir.join("index.html");
    match fs::read(&path) {
        Ok(bytes) => Response::builder()
            .status(StatusCode::OK)
            .header(
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/html; charset=utf-8"),
            )
            .header(header::CACHE_CONTROL, HeaderValue::from_static("no-store"))
            .body(Body::from(bytes))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response()),
        Err(_) => (StatusCode::NOT_FOUND, "index.html not found").into_response(),
    }
}

async fn serve_static_whitelist(State(st): State<Arc<AppState>>, uri: Uri) -> Response {
    let req_path = uri.path();
    for (route, fname, ctype) in STATIC_WHITELIST {
        if req_path == *route {
            let p = st.base_dir.join(fname);
            if let Ok(bytes) = fs::read(&p) {
                return Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, HeaderValue::from_static(ctype))
                    .body(Body::from(bytes))
                    .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
            }
        }
    }
    (StatusCode::NOT_FOUND, "not found").into_response()
}
