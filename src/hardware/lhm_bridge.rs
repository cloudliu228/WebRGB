use crate::config::{ConfigStore, FanCurveEntry};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::{BTreeMap, HashMap};
use std::io::{BufRead, BufReader, Write};
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{Arc, Mutex, RwLock};
use std::thread;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows::Win32::System::Threading::CREATE_NO_WINDOW;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CpuSnap {
    pub name: Option<String>,
    pub freq_mhz: Option<u32>,
    pub temp: Option<f64>,
    pub power: Option<f64>,
    pub util: Option<f64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GpuSnap {
    pub name: Option<String>,
    pub core_mhz: Option<u32>,
    pub mem_mhz: Option<u32>,
    pub temp: Option<f64>,
    pub power: Option<f64>,
    pub util: Option<f64>,
    pub fan_pct: Option<f64>,
    pub fan_rpm: Option<u32>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FanSnap {
    pub name: String,
    pub rpm: u32,
    pub pct: Option<f64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DimmSnap {
    pub slot: String,
    pub temp: f64,
    pub capacity_gb: Option<f64>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MemSnap {
    pub dimms: Vec<DimmSnap>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct LhmSnapshot {
    #[serde(default)]
    pub cpu: CpuSnap,
    #[serde(default)]
    pub gpu: GpuSnap,
    #[serde(default)]
    pub fans: Vec<FanSnap>,
    #[serde(default)]
    pub mem: MemSnap,
}

pub fn default_fan_points() -> Vec<[f64; 2]> {
    vec![
        [20.0, 40.0],
        [40.0, 40.0],
        [60.0, 65.0],
        [70.0, 65.0],
        [80.0, 65.0],
        [90.0, 95.0],
        [100.0, 100.0],
    ]
}

pub fn eval_fan_curve(points: &[[f64; 2]], temp: f64) -> f64 {
    if points.is_empty() {
        return 50.0;
    }
    let mut pts = points.to_vec();
    pts.sort_by(|a, b| a[0].partial_cmp(&b[0]).unwrap_or(std::cmp::Ordering::Equal));
    if temp <= pts[0][0] {
        return pts[0][1].clamp(0.0, 100.0);
    }
    if temp >= pts[pts.len() - 1][0] {
        return pts[pts.len() - 1][1].clamp(0.0, 100.0);
    }
    for w in pts.windows(2) {
        let (t0, d0) = (w[0][0], w[0][1]);
        let (t1, d1) = (w[1][0], w[1][1]);
        if temp >= t0 && temp <= t1 {
            if (t1 - t0).abs() < 1e-6 {
                return d1.clamp(0.0, 100.0);
            }
            let ratio = (temp - t0) / (t1 - t0);
            return (d0 + ratio * (d1 - d0)).clamp(0.0, 100.0);
        }
    }
    50.0
}

struct JobGuard(HANDLE);
unsafe impl Send for JobGuard {}
unsafe impl Sync for JobGuard {}

impl Drop for JobGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() && self.0 != HANDLE::default() {
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
}

fn create_kill_on_close_job() -> Option<JobGuard> {
    unsafe {
        let job = CreateJobObjectW(None, None).ok()?;
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        )
        .is_ok();
        if !ok {
            let _ = CloseHandle(job);
            return None;
        }
        Some(JobGuard(job))
    }
}

fn assign_child_to_job(job: &Option<JobGuard>, child: &Child) {
    if let Some(ref j) = job {
        unsafe {
            let h = HANDLE(child.as_raw_handle() as *mut _);
            let _ = AssignProcessToJobObject(j.0, h);
        }
    }
}

pub struct LhmBridge {
    helper_path: PathBuf,
    snapshot: Arc<RwLock<LhmSnapshot>>,
    stdin_tx: Arc<Mutex<Option<ChildStdin>>>,
    curves: Arc<RwLock<BTreeMap<String, FanCurveEntry>>>,
    calibrating: Arc<Mutex<Option<String>>>,
}

impl LhmBridge {
    pub fn start(base_dir: PathBuf, config: Arc<ConfigStore>) -> Arc<Self> {
        let helper_path = base_dir.join("lhm_helper.exe");
        let initial_curves = config.load_fan_curves();
        let bridge = Arc::new(Self {
            helper_path,
            snapshot: Arc::new(RwLock::new(LhmSnapshot::default())),
            stdin_tx: Arc::new(Mutex::new(None)),
            curves: Arc::new(RwLock::new(initial_curves)),
            calibrating: Arc::new(Mutex::new(None)),
        });

        let b_proc = Arc::clone(&bridge);
        thread::Builder::new()
            .name("lhm-supervisor".into())
            .spawn(move || b_proc.supervisor_loop())
            .ok();

        let b_fan = Arc::clone(&bridge);
        thread::Builder::new()
            .name("fan-curve-scheduler".into())
            .spawn(move || b_fan.fan_scheduler_loop())
            .ok();

        bridge
    }

    pub fn get_snapshot(&self) -> LhmSnapshot {
        self.snapshot
            .read()
            .map(|g| g.clone())
            .unwrap_or_default()
    }

    pub fn get_curves(&self) -> BTreeMap<String, FanCurveEntry> {
        self.curves.read().map(|g| g.clone()).unwrap_or_default()
    }

    pub fn upsert_curve(&self, entry: FanCurveEntry, config: &ConfigStore) -> Result<(), String> {
        let name = entry.name.clone();
        let enabled = entry.enabled;
        config.save_fan_curve(&entry)?;
        if let Ok(mut map) = self.curves.write() {
            map.insert(name.clone(), entry);
        }
        self.send_cmd(&json!({ "cmd": "mark_seen", "names": [name] }));
        if !enabled {
            self.send_cmd(&json!({ "cmd": "reset_fan", "name": name }));
        }
        Ok(())
    }

    pub fn update_note(&self, name: &str, note: &str, config: &ConfigStore) -> Result<FanCurveEntry, String> {
        let mut entry = self
            .curves
            .read()
            .ok()
            .and_then(|m| m.get(name).cloned())
            .unwrap_or_else(|| FanCurveEntry {
                name: name.to_string(),
                enabled: false,
                mode: "balanced".to_string(),
                points: default_fan_points(),
                max_rpm: None,
                note: String::new(),
            });
        entry.note = note.trim().to_string();
        config.save_fan_curve(&entry)?;
        if let Ok(mut map) = self.curves.write() {
            map.insert(name.to_string(), entry.clone());
        }
        Ok(entry)
    }

    pub fn calibrate_fan(&self, name: &str, config: &ConfigStore) -> Result<u32, String> {
        {
            let mut cal = self.calibrating.lock().map_err(|e| e.to_string())?;
            if cal.is_some() {
                return Err("正在校准其他风扇，请稍候".to_string());
            }
            *cal = Some(name.to_string());
        }

        self.send_cmd(&json!({ "cmd": "set_fan", "name": name, "pct": 100.0 }));
        let mut peak_rpm: u32 = 0;
        let deadline = Instant::now() + Duration::from_secs(4);
        while Instant::now() < deadline {
            thread::sleep(Duration::from_millis(350));
            let snap = self.get_snapshot();
            if let Some(f) = snap.fans.iter().find(|f| f.name == name) {
                if f.rpm > peak_rpm {
                    peak_rpm = f.rpm;
                }
            }
        }

        if let Ok(mut cal) = self.calibrating.lock() {
            *cal = None;
        }

        // Restore curve or default
        let cur_opt = self.curves.read().ok().and_then(|m| m.get(name).cloned());
        if let Some(mut entry) = cur_opt {
            if peak_rpm > 0 {
                entry.max_rpm = Some(peak_rpm);
                let _ = config.save_fan_curve(&entry);
                if let Ok(mut map) = self.curves.write() {
                    map.insert(name.to_string(), entry.clone());
                }
            }
            if !entry.enabled {
                self.send_cmd(&json!({ "cmd": "reset_fan", "name": name }));
            }
        } else {
            let entry = FanCurveEntry {
                name: name.to_string(),
                enabled: false,
                mode: "balanced".to_string(),
                points: default_fan_points(),
                max_rpm: if peak_rpm > 0 { Some(peak_rpm) } else { None },
                note: String::new(),
            };
            let _ = config.save_fan_curve(&entry);
            if let Ok(mut map) = self.curves.write() {
                map.insert(name.to_string(), entry);
            }
            self.send_cmd(&json!({ "cmd": "reset_fan", "name": name }));
        }

        Ok(peak_rpm)
    }

    pub fn send_cmd(&self, val: &serde_json::Value) {
        if let Ok(mut guard) = self.stdin_tx.lock() {
            if let Some(ref mut stdin) = *guard {
                let line = format!("{}\n", val);
                if stdin.write_all(line.as_bytes()).is_err() || stdin.flush().is_err() {
                    *guard = None;
                }
            }
        }
    }

    fn supervisor_loop(&self) {
        let job = create_kill_on_close_job();
        loop {
            if !self.helper_path.exists() {
                tracing::warn!("lhm_helper.exe not found at {:?}", self.helper_path);
                thread::sleep(Duration::from_secs(5));
                continue;
            }
            let lhm_ready = self
                .helper_path
                .parent()
                .map(|p| {
                    p.join("LibreHardwareMonitor")
                        .join("LibreHardwareMonitorLib.dll")
                        .exists()
                })
                .unwrap_or(false);
            if !lhm_ready {
                thread::sleep(Duration::from_secs(1));
                continue;
            }
            let child_res = Command::new(&self.helper_path)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .creation_flags(CREATE_NO_WINDOW.0)
                .spawn();

            match child_res {
                Ok(mut child) => {
                    assign_child_to_job(&job, &child);
                    let stdin = child.stdin.take();
                    let stdout = child.stdout.take();
                    if let Ok(mut g) = self.stdin_tx.lock() {
                        *g = stdin;
                    }

                    // Mark saved curve fans so 0 RPM fans remain visible
                    let names: Vec<String> = self
                        .curves
                        .read()
                        .map(|m| m.keys().cloned().collect())
                        .unwrap_or_default();
                    if !names.is_empty() {
                        self.send_cmd(&json!({ "cmd": "mark_seen", "names": names }));
                    }

                    if let Some(out) = stdout {
                        let reader = BufReader::new(out);
                        for line_res in reader.lines() {
                            let Ok(line) = line_res else { break };
                            let trimmed = line.trim();
                            if trimmed.is_empty() {
                                continue;
                            }
                            if let Ok(v) = serde_json::from_str::<serde_json::Value>(trimmed) {
                                if v.get("type").and_then(|t| t.as_str()) == Some("snapshot") {
                                    if let Ok(snap) = serde_json::from_value::<LhmSnapshot>(v) {
                                        if let Ok(mut g) = self.snapshot.write() {
                                            *g = snap;
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if let Ok(mut g) = self.stdin_tx.lock() {
                        *g = None;
                    }
                    let _ = child.kill();
                    let _ = child.wait();
                    tracing::warn!("lhm_helper.exe exited, restarting in 2s...");
                }
                Err(e) => {
                    tracing::warn!("failed to spawn lhm_helper.exe: {e}");
                }
            }
            thread::sleep(Duration::from_secs(2));
        }
    }

    fn fan_scheduler_loop(&self) {
        let mut last_sent: HashMap<String, (f64, Instant)> = HashMap::new();
        loop {
            thread::sleep(Duration::from_secs(1));
            let cal_name = self.calibrating.lock().ok().and_then(|g| g.clone());
            let snap = self.get_snapshot();
            let Some(cpu_temp) = snap.cpu.temp else {
                continue;
            };
            let curves = self.get_curves();
            let now = Instant::now();
            for (name, entry) in curves {
                if !entry.enabled {
                    continue;
                }
                if cal_name.as_deref() == Some(name.as_str()) {
                    continue;
                }
                let target_pct = eval_fan_curve(&entry.points, cpu_temp);
                let should_send = match last_sent.get(&name) {
                    Some((prev_pct, prev_ts)) => {
                        (target_pct - *prev_pct).abs() >= 1.0
                            || now.duration_since(*prev_ts) >= Duration::from_secs(6)
                    }
                    None => true,
                };
                if should_send {
                    self.send_cmd(&json!({
                        "cmd": "set_fan",
                        "name": name,
                        "pct": (target_pct * 10.0).round() / 10.0
                    }));
                    last_sent.insert(name, (target_pct, now));
                }
            }
        }
    }
}
