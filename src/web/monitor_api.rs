use crate::config::FanCurveEntry;
use crate::hardware::lhm_bridge::default_fan_points;
use crate::hardware::win_sys;
use crate::state::AppState;
use axum::extract::{Query, State};
use axum::Json;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::Arc;

pub async fn get_status(State(st): State<Arc<AppState>>) -> Json<Value> {
    let snap = st.lhm.get_snapshot();
    let nv = st.nvml.sample_gpu();
    let smbios = win_sys::get_smbios_info();

    let gpu_mhz = nv.core_mhz.or(snap.gpu.core_mhz);
    let vram_mhz = nv.mem_mhz.or(snap.gpu.mem_mhz);
    let tgp = nv.power.or(snap.gpu.power);
    let fan_pct = nv.fan_pct.map(|v| v as f64).or(snap.gpu.fan_pct);
    let fan_rpm = snap.gpu.fan_rpm.or_else(|| {
        fan_pct.map(|p| if p <= 0.0 { 0 } else { (p * 30.0).round() as u32 })
    });

    let mut gpu = json!({
        "name": snap.gpu.name.clone().or(nv.name.clone()),
        "gpu_mhz": gpu_mhz,
        "vram_mhz": vram_mhz,
        "tgp": tgp,
        "core_mhz": gpu_mhz,
        "mem_mhz": vram_mhz,
        "power": tgp,
        "temp": nv.temp.or(snap.gpu.temp),
        "util": nv.util.or(snap.gpu.util),
        "fan_pct": fan_pct,
        "fan_rpm": fan_rpm,
        "driver": nv.driver_ver,
    });
    if gpu.get("name").and_then(|v| v.as_str()).is_none() {
        gpu["name"] = Value::Null;
    }

    let dimms: Vec<Value> = if !snap.mem.dimms.is_empty() {
        snap.mem
            .dimms
            .iter()
            .enumerate()
            .map(|(idx, d)| {
                let meta = smbios.dimms.get(idx);
                json!({
                    "slot": d.slot,
                    "temp": d.temp,
                    "capacity_gb": d.capacity_gb.or_else(|| meta.and_then(|m| m.capacity_gb)),
                    "brand": meta.map(|m| m.brand.as_str()).unwrap_or(""),
                    "model": meta.map(|m| m.model.as_str()).unwrap_or(""),
                    "speed_mhz": meta.and_then(|m| m.speed_mhz),
                })
            })
            .collect()
    } else {
        smbios
            .dimms
            .iter()
            .map(|m| {
                json!({
                    "slot": m.slot,
                    "temp": Value::Null,
                    "capacity_gb": m.capacity_gb,
                    "brand": m.brand,
                    "model": m.model,
                    "speed_mhz": m.speed_mhz,
                })
            })
            .collect()
    };

    let cpu = json!({
        "name": snap.cpu.name,
        "freq_mhz": snap.cpu.freq_mhz,
        "max_freq_mhz": snap.cpu.freq_mhz,
        "temp": snap.cpu.temp,
        "power": snap.cpu.power,
        "util": snap.cpu.util,
    });

    Json(json!({
        "cpu": cpu,
        "gpu": gpu,
        "fans": snap.fans,
        "mem": { "dimms": dimms },
        "mb": {
            "model": smbios.mb_model,
            "bios": smbios.bios_ver,
        }
    }))
}

pub async fn get_oc(State(st): State<Arc<AppState>>) -> Json<Value> {
    let oc = st.nvml.get_status();
    Json(json!({ "ok": true, "oc": oc }))
}

#[derive(Deserialize)]
pub struct OcPost {
    pub core_offset: Option<i32>,
    pub mem_offset: Option<i32>,
    pub power_pct: Option<f64>,
    pub fan_pct: Option<u32>,
    pub fan_auto: Option<bool>,
    pub reset: Option<bool>,
}

pub async fn post_oc(
    State(st): State<Arc<AppState>>,
    Json(body): Json<OcPost>,
) -> Json<Value> {
    match st.nvml.apply(
        body.core_offset,
        body.mem_offset,
        body.power_pct,
        body.fan_pct,
        body.fan_auto,
        body.reset.unwrap_or(false),
    ) {
        Ok(msgs) => {
            let results: Vec<Value> = msgs
                .into_iter()
                .map(|(msg, ok)| json!({ "msg": msg, "ok": ok }))
                .collect();
            let oc = st.nvml.get_status();
            Json(json!({ "ok": true, "results": results, "oc": oc }))
        }
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}

pub async fn get_fan_curve(
    State(st): State<Arc<AppState>>,
    Query(q): Query<HashMap<String, String>>,
) -> Json<Value> {
    let name = q.get("name").map(|s| s.trim()).unwrap_or("");
    let curves = st.lhm.get_curves();
    let snap = st.lhm.get_snapshot();
    let cpu_temp = snap.cpu.temp;

    if !name.is_empty() {
        let cur = curves.get(name).cloned().unwrap_or_else(|| FanCurveEntry {
            name: name.to_string(),
            enabled: false,
            mode: "balanced".to_string(),
            points: default_fan_points(),
            max_rpm: None,
            note: String::new(),
        });
        let finfo = snap.fans.iter().find(|f| f.name == name);
        Json(json!({
            "ok": true,
            "name": name,
            "enabled": cur.enabled,
            "mode": cur.mode,
            "points": cur.points,
            "max_rpm": cur.max_rpm,
            "note": cur.note,
            "temp": cpu_temp,
            "rpm": finfo.map(|f| f.rpm),
            "pct": finfo.and_then(|f| f.pct),
        }))
    } else {
        Json(json!({ "ok": true, "curves": curves, "temp": cpu_temp }))
    }
}

#[derive(Deserialize)]
pub struct FanCurvePost {
    pub name: String,
    pub enabled: Option<bool>,
    pub mode: Option<String>,
    pub points: Option<Vec<[f64; 2]>>,
    pub max_rpm: Option<u32>,
    pub note: Option<String>,
}

pub async fn post_fan_curve(
    State(st): State<Arc<AppState>>,
    Json(body): Json<FanCurvePost>,
) -> Json<Value> {
    let existing = st.lhm.get_curves().get(&body.name).cloned();
    let entry = FanCurveEntry {
        name: body.name.clone(),
        enabled: body.enabled.unwrap_or(true),
        mode: body
            .mode
            .unwrap_or_else(|| existing.as_ref().map(|e| e.mode.clone()).unwrap_or_else(|| "custom".to_string())),
        points: body
            .points
            .filter(|p| p.len() >= 2)
            .unwrap_or_else(|| existing.as_ref().map(|e| e.points.clone()).unwrap_or_else(default_fan_points)),
        max_rpm: body.max_rpm.or_else(|| existing.as_ref().and_then(|e| e.max_rpm)),
        note: body.note.unwrap_or_else(|| existing.map(|e| e.note).unwrap_or_default()),
    };
    match st.lhm.upsert_curve(entry.clone(), &st.config) {
        Ok(_) => Json(json!({ "ok": true, "curve": entry })),
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}

#[derive(Deserialize)]
pub struct FanNotePost {
    pub name: String,
    pub note: Option<String>,
}

pub async fn post_fan_note(
    State(st): State<Arc<AppState>>,
    Json(body): Json<FanNotePost>,
) -> Json<Value> {
    match st
        .lhm
        .update_note(&body.name, body.note.as_deref().unwrap_or(""), &st.config)
    {
        Ok(entry) => Json(json!({ "ok": true, "note": entry.note })),
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}

#[derive(Deserialize)]
pub struct FanCalPost {
    pub name: String,
}

pub async fn post_fan_calibrate(
    State(st): State<Arc<AppState>>,
    Json(body): Json<FanCalPost>,
) -> Json<Value> {
    let st_clone = Arc::clone(&st);
    let name = body.name;
    let res = tokio::task::spawn_blocking(move || st_clone.lhm.calibrate_fan(&name, &st_clone.config))
        .await
        .unwrap_or_else(|e| Err(e.to_string()));
    match res {
        Ok(max_rpm) => Json(json!({ "ok": true, "max_rpm": max_rpm })),
        Err(e) => Json(json!({ "ok": false, "error": e })),
    }
}
