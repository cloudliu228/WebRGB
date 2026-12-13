use crate::config::{ConfigStore, MusicConfig};
use crate::engine::{EngineCmd, LightingEngine, MusicRuntimeParams};
use crate::hardware::gpu_rgb::ColorfulGpuDevice;
use crate::hardware::lhm_bridge::LhmBridge;
use crate::hardware::mijia_strip::MijiaStripDevice;
use crate::hardware::mouse_battery::MouseBatteryWorker;
use crate::hardware::mouse_rgb::LogitechMouseDevice;
use crate::hardware::nvml_oc::NvmlOc;
use crate::hardware::openrgb::OpenRgbManager;
use crate::hardware::steelseries_rgb::SteelSeriesDevice;
use crate::hardware::via_keyboard::ViaKeyboardActor;
use crate::util::color::hex_to_rgb;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex, RwLock};
use std::thread;
use std::time::Duration;

pub struct AppState {
    pub base_dir: PathBuf,
    pub exe_path: PathBuf,
    pub web_port: u16,
    pub config: Arc<ConfigStore>,
    pub lhm: Arc<LhmBridge>,
    pub nvml: Arc<NvmlOc>,
    pub openrgb: Arc<OpenRgbManager>,
    pub via: Arc<ViaKeyboardActor>,
    pub mouse_bat: Arc<MouseBatteryWorker>,
    pub mouse_rgb: Option<Arc<LogitechMouseDevice>>,
    pub gpu_rgb: Option<Arc<ColorfulGpuDevice>>,
    pub steelseries_rgb: Option<Arc<SteelSeriesDevice>>,
    pub mijia_strip: Option<Arc<MijiaStripDevice>>,
    pub steelseries_sync: Arc<AtomicBool>,
    pub mijia_sync: Arc<AtomicBool>,
    pub engine: Arc<LightingEngine>,
    pub apply_lock: Mutex<()>,
    pub mode_speeds: RwLock<BTreeMap<String, f64>>,
    pub music_cfg: RwLock<MusicConfig>,
}

impl AppState {
    pub fn new(base_dir: PathBuf, exe_path: PathBuf, web_port: u16) -> Arc<Self> {
        let config = Arc::new(ConfigStore::new(base_dir.clone()));
        let lhm = LhmBridge::start(base_dir.clone(), Arc::clone(&config));
        let nvml = Arc::new(NvmlOc::new());
        let openrgb = OpenRgbManager::new();
        let via = ViaKeyboardActor::new();
        let mouse_bat = MouseBatteryWorker::new();
        let mouse_rgb = LogitechMouseDevice::probe();
        let gpu_rgb = ColorfulGpuDevice::probe();
        let steelseries_rgb = SteelSeriesDevice::probe();
        let mijia_strip = MijiaStripDevice::probe();
        let steelseries_sync = Arc::new(AtomicBool::new(config.load_app_bool("steelseries_sync", true)));
        let mijia_sync = Arc::new(AtomicBool::new(config.load_app_bool("mijia_sync", true)));
        let music_cfg = config.load_music_config();
        let engine = LightingEngine::start(
            Arc::clone(&openrgb),
            Arc::clone(&via),
            gpu_rgb.clone(),
            mouse_rgb.clone(),
            steelseries_rgb.clone(),
            mijia_strip.clone(),
            Arc::clone(&steelseries_sync),
            Arc::clone(&mijia_sync),
            MusicRuntimeParams::from(&music_cfg),
        );
        let speeds = config.load_mode_speeds();

        let state = Arc::new(Self {
            base_dir,
            exe_path,
            web_port,
            config,
            lhm,
            nvml,
            openrgb,
            via,
            mouse_bat,
            mouse_rgb,
            gpu_rgb,
            steelseries_rgb,
            mijia_strip,
            steelseries_sync,
            mijia_sync,
            engine,
            apply_lock: Mutex::new(()),
            mode_speeds: RwLock::new(speeds),
            music_cfg: RwLock::new(music_cfg),
        });

        let boot_st = Arc::clone(&state);
        thread::Builder::new()
            .name("startup-lighting-restore".into())
            .spawn(move || boot_st.restore_lighting_on_boot())
            .ok();

        state
    }

    fn restore_lighting_on_boot(&self) {
        crate::hardware::win_sys::ensure_openrgb_running(&self.base_dir);
        for _ in 0..30 {
            if crate::hardware::win_sys::is_port_open(6742) {
                break;
            }
            thread::sleep(Duration::from_millis(500));
        }

        let Some(cfg) = self.config.load_lighting_config() else {
            return;
        };
        let mode = cfg.mode.clone();
        let targets: Vec<String> = cfg
            .targets
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        let targets = if targets.is_empty() {
            vec!["all".to_string()]
        } else {
            targets
        };

        let c1_hex = match mode.as_str() {
            "Static" => cfg.static_color.as_deref().unwrap_or(&cfg.color),
            "Breathing" => cfg.breath_color.as_deref().unwrap_or(&cfg.color),
            "Light Flow" => cfg.flow_color1.as_deref().unwrap_or(&cfg.color),
            _ => &cfg.color,
        };
        let c1 = hex_to_rgb(c1_hex).map(|(r, g, b)| [r, g, b]).unwrap_or([0, 255, 102]);
        let c2 = cfg
            .flow_color2
            .as_deref()
            .and_then(hex_to_rgb)
            .map(|(r, g, b)| [r, g, b])
            .unwrap_or([112, 48, 160]);
        let speed = self
            .mode_speeds
            .read()
            .ok()
            .and_then(|m| m.get(&mode).copied())
            .unwrap_or(1.0);

        // Retry keyboard/OpenRGB up to 3 times spaced 2s apart at boot
        for attempt in 0..3 {
            self.engine.send(EngineCmd::Apply {
                mode: mode.clone(),
                color1: c1,
                color2: c2,
                targets: targets.clone(),
                speed,
            });
            self.via.clear_circuit_breaker();
            if attempt < 2 {
                thread::sleep(Duration::from_secs(2));
            }
        }
    }
}
