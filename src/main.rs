#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod config;
mod engine;
mod hardware;
mod state;
mod util;
mod web;

use hardware::win_sys;
use state::AppState;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use tracing_subscriber::EnvFilter;
use windows::core::PCWSTR;
use windows::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, MB_OK};

const WEB_PORT: u16 = 8181;

fn resolve_base_dir(exe_path: &Path) -> PathBuf {
    let mut cur = exe_path.parent();
    for _ in 0..4 {
        if let Some(dir) = cur {
            if dir.join("index.html").exists() {
                return dir.to_path_buf();
            }
            cur = dir.parent();
        } else {
            break;
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn show_error_box(msg: &str) {
    let title: Vec<u16> = "WebRGB 启动失败\0".encode_utf16().collect();
    let body: Vec<u16> = format!("{msg}\0").encode_utf16().collect();
    unsafe {
        MessageBoxW(
            None,
            PCWSTR(body.as_ptr()),
            PCWSTR(title.as_ptr()),
            MB_OK | MB_ICONERROR,
        );
    }
}

#[tokio::main]
async fn main() {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    // Handle --wait-old <pid> during service restart
    let args: Vec<String> = std::env::args().collect();
    let is_restart = args.iter().any(|a| a == "--wait-old");
    if let Some(pos) = args.iter().position(|a| a == "--wait-old") {
        if let Some(pid_str) = args.get(pos + 1) {
            if let Ok(pid) = pid_str.parse::<u32>() {
                tracing::info!("Waiting for previous process {pid} to exit...");
                win_sys::wait_for_old_pid(pid, 10_000);
            }
        }
    }

    let exe_path = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("WebRGB.exe"));
    let base_dir = resolve_base_dir(&exe_path);
    tracing::info!("WebRGB Rust starting in {:?}", base_dir);

    win_sys::kill_other_self_instances();

    let addr = SocketAddr::from(([0, 0, 0, 0], WEB_PORT));
    let listener = match tokio::net::TcpListener::bind(addr).await {
        Ok(l) => l,
        Err(e) => {
            let msg = format!("无法监听端口 {WEB_PORT}（可能已有 WebRGB 实例正在运行）：\n{e}");
            tracing::error!("{msg}");
            show_error_box(&msg);
            std::process::exit(1);
        }
    };

    let state = AppState::new(base_dir, exe_path, WEB_PORT);
    win_sys::set_console_visible(false);
    let open_browser = state.config.load_app_bool("open_browser_on_start", true);
    if open_browser && !is_restart {
        let url = format!("http://127.0.0.1:{WEB_PORT}");
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(150)).await;
            win_sys::open_url_in_browser(&url);
        });
    }

    let app = web::build_router(state);
    tracing::info!("WebRGB listening on http://127.0.0.1:{WEB_PORT}");

    if let Err(e) = axum::serve(listener, app).await {
        tracing::error!("Server error: {e}");
    }
}
