pub mod effects;
pub mod music_sync;
pub mod screen_sync;

use crate::config::MusicConfig;
use crate::hardware::gpu_rgb::ColorfulGpuDevice;
use crate::hardware::mijia_strip::MijiaStripDevice;
use crate::hardware::mouse_rgb::LogitechMouseDevice;
use crate::hardware::openrgb::{DeviceType, OpenRgbManager};
use crate::hardware::steelseries_rgb::SteelSeriesDevice;
use crate::hardware::via_keyboard::ViaKeyboardActor;
use crate::util::color::hex_to_rgb;
use crossbeam_channel::{Receiver, Sender};
use music_sync::{AudioCapture, MusicEnvelope};
use screen_sync::ScreenCapturer;
use serde::Serialize;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::thread;
use std::time::{Duration, Instant};

#[derive(Debug, Clone)]
pub struct MusicRuntimeParams {
    pub bg: [u8; 3],
    pub fg: [u8; 3],
    pub gain: f64,
    pub fill_floor: f64,
    pub gamma: f64,
    pub kb_threshold: f64,
    pub kb_window: f64,
    pub flip_scope: Vec<String>,
    pub audio_mode: String,
    pub audio_device: String,
}

impl From<&MusicConfig> for MusicRuntimeParams {
    fn from(c: &MusicConfig) -> Self {
        Self {
            bg: hex_to_rgb(&c.bg).map(|(r, g, b)| [r, g, b]).unwrap_or([0, 64, 255]),
            fg: hex_to_rgb(&c.fg).map(|(r, g, b)| [r, g, b]).unwrap_or([255, 0, 0]),
            gain: c.gain,
            fill_floor: c.fill_floor,
            gamma: c.gamma,
            kb_threshold: c.kb_threshold,
            kb_window: c.kb_window,
            flip_scope: c.flip_scope.clone(),
            audio_mode: c.audio_mode.clone(),
            audio_device: c.audio_device.clone(),
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct LiveTelemetry {
    pub spectrum_active: bool,
    pub spectrum_color: [u8; 3],
    pub rainbow_active: bool,
    pub rainbow_color: [u8; 3],
    pub breathflash_active: bool,
    pub breathflash_color: [u8; 3],
    pub screen_sync_active: bool,
    pub screen_sync_color: Option<[u8; 3]>,
    pub music_active: bool,
    pub music_frac: f64,
    pub music_bg: [u8; 3],
    pub music_fg: [u8; 3],
    pub music_norm: f64,
    pub music_peak: f64,
    pub music_level: f64,
    pub music_kb_on: bool,
    pub music_kb_ratio: f64,
    pub music_kb_off: f64,
    pub music_lo: f64,
    pub music_hi: f64,
    pub music_span: f64,
    pub loopback_active: bool,
    pub loopback_device: String,
    pub loopback_peak: Option<f64>,
    pub last_mode: Option<String>,
    pub last_targets: Vec<String>,
}

impl Default for LiveTelemetry {
    fn default() -> Self {
        Self {
            spectrum_active: false,
            spectrum_color: [0, 255, 102],
            rainbow_active: false,
            rainbow_color: [0, 255, 102],
            breathflash_active: false,
            breathflash_color: [0, 255, 102],
            screen_sync_active: false,
            screen_sync_color: None,
            music_active: false,
            music_frac: 0.0,
            music_bg: [0, 64, 255],
            music_fg: [255, 0, 0],
            music_norm: 0.0,
            music_peak: 0.0,
            music_level: 0.0,
            music_kb_on: false,
            music_kb_ratio: 0.0,
            music_kb_off: 0.0,
            music_lo: 0.0,
            music_hi: 0.0,
            music_span: 0.0,
            loopback_active: false,
            loopback_device: String::new(),
            loopback_peak: None,
            last_mode: None,
            last_targets: Vec::new(),
        }
    }
}

#[derive(Debug, Clone)]
pub enum EngineCmd {
    Apply {
        mode: String,
        color1: [u8; 3],
        color2: [u8; 3],
        targets: Vec<String>,
        speed: f64,
    },
    UpdateSpeed {
        mode: String,
        speed: f64,
    },
    UpdateMusicParams(MusicRuntimeParams),
    ExternalFrame {
        mode: String,
        color1: [u8; 3],
        color2: [u8; 3],
        targets: Vec<String>,
    },
    #[allow(dead_code)]
    Stop,
}

#[derive(Debug, Clone)]
struct ActiveState {
    mode: String,
    color1: [u8; 3],
    color2: [u8; 3],
    targets: Vec<String>,
    speed: f64,
    phase: f64,
}

pub fn targets_include(targets: &[String], key: &str) -> bool {
    targets.iter().any(|t| t == "all" || t == key)
}

pub struct LightingEngine {
    tx: Sender<EngineCmd>,
    telemetry: Arc<RwLock<LiveTelemetry>>,
}

struct SyncExtras {
    steelseries: Option<Arc<SteelSeriesDevice>>,
    mijia: Option<Arc<MijiaStripDevice>>,
    steelseries_sync: Arc<AtomicBool>,
    mijia_sync: Arc<AtomicBool>,
}

impl LightingEngine {
    pub fn start(
        openrgb: Arc<OpenRgbManager>,
        via: Arc<ViaKeyboardActor>,
        gpu: Option<Arc<ColorfulGpuDevice>>,
        mouse: Option<Arc<LogitechMouseDevice>>,
        steelseries: Option<Arc<SteelSeriesDevice>>,
        mijia: Option<Arc<MijiaStripDevice>>,
        steelseries_sync: Arc<AtomicBool>,
        mijia_sync: Arc<AtomicBool>,
        initial_music: MusicRuntimeParams,
    ) -> Arc<Self> {
        let (tx, rx) = crossbeam_channel::unbounded();
        let mut init_tel = LiveTelemetry::default();
        init_tel.music_bg = initial_music.bg;
        init_tel.music_fg = initial_music.fg;
        let telemetry = Arc::new(RwLock::new(init_tel));
        let tel_clone = Arc::clone(&telemetry);
        let extras = SyncExtras {
            steelseries,
            mijia,
            steelseries_sync,
            mijia_sync,
        };

        thread::Builder::new()
            .name("lighting-engine".into())
            .spawn(move || engine_loop(rx, tel_clone, openrgb, via, gpu, mouse, extras, initial_music))
            .ok();

        Arc::new(Self { tx, telemetry })
    }

    pub fn send(&self, cmd: EngineCmd) {
        let _ = self.tx.send(cmd);
    }

    pub fn telemetry(&self) -> LiveTelemetry {
        self.telemetry
            .read()
            .map(|g| g.clone())
            .unwrap_or_default()
    }
}

fn device_matches(dev_type: DeviceType, targets: &[String]) -> bool {
    if targets.iter().any(|t| t == "all") {
        return true;
    }
    dev_type
        .target_key()
        .map(|k| targets.iter().any(|t| t == k))
        .unwrap_or(false)
}

fn push_solid_all(
    openrgb: &OpenRgbManager,
    gpu: &Option<Arc<ColorfulGpuDevice>>,
    mouse: &Option<Arc<LogitechMouseDevice>>,
    extras: &SyncExtras,
    targets: &[String],
    rgb: [u8; 3],
    is_off: bool,
    use_frame_conn: bool,
) {
    let mut has_orgb_gpu = false;
    let mut has_orgb_mouse = false;
    let runner = |client: &mut crate::hardware::openrgb::OpenRgbClient| {
        for i in 0..client.devices.len() {
            let dt = client.devices[i].dev_type;
            if dt == DeviceType::Gpu {
                has_orgb_gpu = true;
            }
            if dt == DeviceType::Mouse {
                has_orgb_mouse = true;
            }
            if device_matches(dt, targets) {
                let _ = openrgb.set_device_solid(client, i, rgb, is_off);
            }
        }
        Ok(())
    };
    let _ = if use_frame_conn {
        openrgb.with_frame(runner)
    } else {
        openrgb.with_shared(runner)
    };

    if !has_orgb_gpu && targets_include(targets, "gpu") {
        if let Some(ref g) = gpu {
            let mode = if is_off { "Off" } else { "Direct" };
            g.set_mode_and_color(mode, &[rgb], !use_frame_conn);
        }
    }
    if !has_orgb_mouse && targets_include(targets, "mouse") {
        if let Some(ref m) = mouse {
            m.set_color(rgb, is_off);
        }
    }
    if !targets.is_empty() {
        if extras.steelseries_sync.load(Ordering::Relaxed) {
            if let Some(ref ss) = extras.steelseries {
                ss.set_color(rgb, is_off);
            }
        }
        if extras.mijia_sync.load(Ordering::Relaxed) {
            if let Some(ref mj) = extras.mijia {
                mj.set_solid(rgb, is_off);
            }
        }
    }
}

fn push_strip_all(
    openrgb: &OpenRgbManager,
    gpu: &Option<Arc<ColorfulGpuDevice>>,
    mouse: &Option<Arc<LogitechMouseDevice>>,
    extras: &SyncExtras,
    targets: &[String],
    strip: &[[u8; 3]],
    mouse_rgb_override: Option<[u8; 3]>,
) {
    let mut has_orgb_gpu = false;
    let mut has_orgb_mouse = false;
    let _ = openrgb.with_frame(|client| {
        for i in 0..client.devices.len() {
            let dt = client.devices[i].dev_type;
            if dt == DeviceType::Gpu {
                has_orgb_gpu = true;
            }
            if dt == DeviceType::Mouse {
                has_orgb_mouse = true;
            }
            if device_matches(dt, targets) {
                if dt == DeviceType::Mouse {
                    if let Some(mc) = mouse_rgb_override {
                        let _ = openrgb.set_device_solid(client, i, mc, false);
                        continue;
                    }
                }
                let _ = openrgb.write_direct_leds_per_zone(client, i, strip);
            }
        }
        Ok(())
    });
    if !has_orgb_gpu && targets_include(targets, "gpu") {
        if let Some(ref g) = gpu {
            g.push_colors(strip, false);
        }
    }
    if !has_orgb_mouse && targets_include(targets, "mouse") {
        if let Some(ref m) = mouse {
            let mc = mouse_rgb_override
                .or_else(|| strip.first().copied())
                .unwrap_or([0, 0, 0]);
            m.set_color(mc, false);
        }
    }
    if !targets.is_empty() {
        if extras.steelseries_sync.load(Ordering::Relaxed) {
            if let Some(ref ss) = extras.steelseries {
                let sc = mouse_rgb_override
                    .or_else(|| strip.first().copied())
                    .unwrap_or([0, 0, 0]);
                ss.set_color(sc, false);
            }
        }
        if extras.mijia_sync.load(Ordering::Relaxed) {
            if let Some(ref mj) = extras.mijia {
                mj.set_strip(strip);
            }
        }
    }
}

fn manhattan_dist(a: [u8; 3], b: [u8; 3]) -> u32 {
    (a[0].abs_diff(b[0]) as u32)
        + (a[1].abs_diff(b[1]) as u32)
        + (a[2].abs_diff(b[2]) as u32)
}

fn engine_loop(
    rx: Receiver<EngineCmd>,
    telemetry: Arc<RwLock<LiveTelemetry>>,
    openrgb: Arc<OpenRgbManager>,
    via: Arc<ViaKeyboardActor>,
    gpu: Option<Arc<ColorfulGpuDevice>>,
    mouse: Option<Arc<LogitechMouseDevice>>,
    extras: SyncExtras,
    initial_music: MusicRuntimeParams,
) {
    let mut active: Option<ActiveState> = None;
    let mut last_tick = Instant::now();
    let mut music_params = initial_music;
    let mut screen_cap: Option<ScreenCapturer> = None;
    let mut last_screen_rgb: Option<[u8; 3]> = None;
    let mut audio_cap: Option<AudioCapture> = None;
    let mut music_env = MusicEnvelope::new();
    let mut prev_kb_on: Option<bool> = None;

    loop {
        let timeout_ms = match active.as_ref().map(|a| a.mode.as_str()) {
            Some("Screen Sync") => Some(400),
            Some("Music Sync") => Some(50),
            Some("Breathing") => Some(20),
            Some("Flashing" | "Spectrum Cycle" | "Rainbow" | "Light Flow") => {
                Some(33)
            }
            _ => None,
        };

        let cmd_opt = if let Some(ms) = timeout_ms {
            rx.recv_timeout(Duration::from_millis(ms)).ok()
        } else {
            match rx.recv() {
                Ok(c) => Some(c),
                Err(_) => break,
            }
        };

        if let Some(cmd) = cmd_opt {
            match cmd {
                EngineCmd::Stop => {
                    active = None;
                    screen_cap = None;
                    audio_cap = None;
                    via.rt_close();
                    if let Ok(mut t) = telemetry.write() {
                        t.spectrum_active = false;
                        t.rainbow_active = false;
                        t.breathflash_active = false;
                        t.screen_sync_active = false;
                        t.music_active = false;
                        t.loopback_active = false;
                    }
                    continue;
                }
                EngineCmd::UpdateSpeed { mode, speed } => {
                    if let Some(ref mut a) = active {
                        if a.mode == mode {
                            a.speed = speed.clamp(0.1, 2.0);
                        }
                    }
                }
                EngineCmd::UpdateMusicParams(np) => {
                    if let Some(ref mut cap) = audio_cap {
                        cap.set_mode(&np.audio_mode, &np.audio_device);
                    }
                    music_params = np;
                    prev_kb_on = None;
                    if let Ok(mut t) = telemetry.write() {
                        t.music_bg = music_params.bg;
                        t.music_fg = music_params.fg;
                    }
                }
                EngineCmd::ExternalFrame {
                    mode,
                    color1,
                    color2,
                    targets,
                } => {
                    if let Some(ref mut a) = active {
                        if mode == "Light Flow" && a.mode == "Light Flow" {
                            a.color1 = color1;
                            a.color2 = color2;
                            a.targets = targets;
                            continue;
                        }
                        if matches!(
                            a.mode.as_str(),
                            "Breathing"
                                | "Flashing"
                                | "Spectrum Cycle"
                                | "Rainbow"
                                | "Light Flow"
                                | "Screen Sync"
                                | "Music Sync"
                        ) {
                            // Backend owns the animation loop; ignore competing frontend /api/frame
                            continue;
                        }
                    }
                    push_solid_all(&openrgb, &gpu, &mouse, &extras, &targets, color1, false, true);
                    if targets_include(&targets, "keyboard") {
                        via.rt_set_color(color1, None);
                    }
                }
                EngineCmd::Apply {
                    mode,
                    color1,
                    color2,
                    targets,
                    speed,
                } => {
                    via.rt_close();
                    openrgb.mark_mode_dirty();
                    if mode != "Screen Sync" {
                        screen_cap = None;
                        last_screen_rgb = None;
                    }
                    if mode != "Music Sync" {
                        audio_cap = None;
                        prev_kb_on = None;
                    }

                    let sp = speed.clamp(0.1, 2.0);
                    if let Ok(mut t) = telemetry.write() {
                        t.last_mode = Some(mode.clone());
                        t.last_targets = targets.clone();
                        t.spectrum_active = mode == "Spectrum Cycle";
                        t.rainbow_active = mode == "Rainbow";
                        t.breathflash_active = mode == "Breathing" || mode == "Flashing";
                        t.screen_sync_active = mode == "Screen Sync";
                        t.music_active = mode == "Music Sync";
                        if mode != "Music Sync" {
                            t.loopback_active = false;
                        }
                    }

                    match mode.as_str() {
                        "Static" => {
                            push_solid_all(&openrgb, &gpu, &mouse, &extras, &targets, color1, false, false);
                            if targets_include(&targets, "keyboard") {
                                let _ = via.set_mode("Static", color1, 255, 127);
                            }
                            active = None;
                        }
                        "Off" => {
                            push_solid_all(&openrgb, &gpu, &mouse, &extras, &targets, [0, 0, 0], true, false);
                            if targets_include(&targets, "keyboard") {
                                let _ = via.set_mode("Off", [0, 0, 0], 0, 127);
                            }
                            active = None;
                        }
                        "Rainbow" => {
                            if targets_include(&targets, "keyboard") {
                                let via_sp =
                                    ((sp / 2.0) * 255.0).round().clamp(10.0, 255.0) as u8;
                                if let Err(e) = via.set_mode("Rainbow", color1, 255, via_sp) {
                                    tracing::warn!("VIA set_mode(Rainbow) failed: {e}");
                                }
                            }
                            let strip = effects::rainbow_strip(0.0, 30);
                            push_strip_all(&openrgb, &gpu, &mouse, &extras, &targets, &strip, None);
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        "Breathing" | "Flashing" => {
                            if targets_include(&targets, "keyboard") {
                                let via_sp =
                                    ((sp / 2.0) * 255.0).round().clamp(10.0, 255.0) as u8;
                                if let Err(e) = via.set_mode(&mode, color1, 255, via_sp) {
                                    tracing::warn!("VIA set_mode({mode}) failed: {e}");
                                }
                            }
                            push_solid_all(&openrgb, &gpu, &mouse, &extras, &targets, color1, false, false);
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        "Spectrum Cycle" => {
                            if targets_include(&targets, "keyboard") {
                                via.rt_set_color_force(color1, Some(255));
                            }
                            push_solid_all(&openrgb, &gpu, &mouse, &extras, &targets, color1, false, false);
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        "Light Flow" => {
                            if targets_include(&targets, "keyboard") {
                                via.rt_set_color_force(color1, Some(255));
                            }
                            let strip = effects::light_flow_colors(30, 0.0, color1, color2, true);
                            push_strip_all(&openrgb, &gpu, &mouse, &extras, &targets, &strip, Some(color1));
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        "Screen Sync" => {
                            screen_cap = Some(ScreenCapturer::new());
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        "Music Sync" => {
                            let cap = AudioCapture::new(
                                &music_params.audio_mode,
                                &music_params.audio_device,
                            );
                            if let Ok(mut t) = telemetry.write() {
                                t.loopback_active = cap.is_loopback_active();
                                t.loopback_device = cap.device_name();
                            }
                            audio_cap = Some(cap);
                            music_env = MusicEnvelope::new();
                            prev_kb_on = None;
                            if targets_include(&targets, "keyboard") {
                                via.rt_set_color(music_params.bg, Some(255));
                            }
                            active = Some(ActiveState {
                                mode,
                                color1,
                                color2,
                                targets,
                                speed: sp,
                                phase: 0.0,
                            });
                            last_tick = Instant::now();
                        }
                        _ => {
                            active = None;
                        }
                    }
                    continue;
                }
            }
        }

        // Advance active animation frame
        let Some(ref mut st) = active else { continue };
        let now = Instant::now();
        let dt = now.duration_since(last_tick).as_secs_f64().min(0.5);
        last_tick = now;

        match st.mode.as_str() {
            "Spectrum Cycle" => {
                st.phase = (st.phase + dt * 0.12 * st.speed).rem_euclid(1.0);
                let col = effects::hsv_to_rgb(st.phase, 1.0, 1.0);
                if let Ok(mut t) = telemetry.write() {
                    t.spectrum_color = col;
                }
                push_solid_all(&openrgb, &gpu, &mouse, &extras, &st.targets, col, false, true);
                if targets_include(&st.targets, "keyboard") {
                    via.rt_set_color(col, None);
                }
            }
            "Rainbow" => {
                st.phase = (st.phase + dt * 0.22 * st.speed).rem_euclid(1.0);
                let strip = effects::rainbow_strip(st.phase, 30);
                let rep = strip[0];
                if let Ok(mut t) = telemetry.write() {
                    t.rainbow_color = rep;
                }
                push_strip_all(&openrgb, &gpu, &mouse, &extras, &st.targets, &strip, None);
            }
            "Breathing" => {
                st.phase = (st.phase + dt * (st.speed / 3.0)).rem_euclid(1.0);
                let raw = ((st.phase * std::f64::consts::TAU).sin() + 1.0) * 0.5;
                let factor = 0.015 + 0.985 * raw.powf(1.8);
                let col = effects::scale_rgb(st.color1, factor);
                if let Ok(mut t) = telemetry.write() {
                    t.breathflash_color = col;
                }
                push_solid_all(&openrgb, &gpu, &mouse, &extras, &st.targets, col, false, true);
            }
            "Flashing" => {
                st.phase = (st.phase + dt * 1.1 * st.speed).rem_euclid(1.0);
                let on = st.phase < 0.5;
                let col = if on { st.color1 } else { [0, 0, 0] };
                if let Ok(mut t) = telemetry.write() {
                    t.breathflash_color = col;
                }
                push_solid_all(&openrgb, &gpu, &mouse, &extras, &st.targets, col, false, true);
            }
            "Light Flow" => {
                st.phase = (st.phase + dt * (1.0 / 2.6) * st.speed).rem_euclid(1.0);
                let strip = effects::light_flow_colors(30, st.phase, st.color1, st.color2, true);
                let ping = 0.5 + 0.5 * (std::f64::consts::TAU * st.phase).cos();
                let single_col = effects::lerp_rgb(st.color1, st.color2, ping);
                push_strip_all(&openrgb, &gpu, &mouse, &extras, &st.targets, &strip, Some(single_col));
                if targets_include(&st.targets, "keyboard") {
                    via.rt_set_color(single_col, None);
                }
            }
            "Screen Sync" => {
                if let Some(ref mut cap) = screen_cap {
                    if let Some(rgb) = cap.capture_dominant_rgb() {
                        let should_push = match last_screen_rgb {
                            Some(prev) => manhattan_dist(rgb, prev) >= 50,
                            None => true,
                        };
                        if should_push {
                            last_screen_rgb = Some(rgb);
                            if let Ok(mut t) = telemetry.write() {
                                t.screen_sync_color = Some(rgb);
                            }
                            push_solid_all(&openrgb, &gpu, &mouse, &extras, &st.targets, rgb, false, true);
                            if targets_include(&st.targets, "keyboard") {
                                via.rt_set_color(rgb, None);
                            }
                        }
                    }
                }
            }
            "Music Sync" => {
                if let Some(ref mut cap) = audio_cap {
                    let peak = cap.read_peak();
                    let mf = music_env.step(
                        peak,
                        music_params.bg,
                        music_params.fg,
                        music_params.gain,
                        music_params.fill_floor,
                        music_params.gamma,
                        music_params.kb_threshold,
                        music_params.kb_window,
                        30,
                    );
                    let flip_mouse = music_params.flip_scope.iter().any(|s| s == "mouse");
                    let flip_col = if mf.kb_on {
                        music_params.fg
                    } else {
                        music_params.bg
                    };
                    let mouse_override = if flip_mouse { Some(flip_col) } else { None };

                    push_strip_all(&openrgb, &gpu, &mouse, &extras, &st.targets, &mf.strip, mouse_override);

                    if targets_include(&st.targets, "keyboard") {
                        if prev_kb_on != Some(mf.kb_on) {
                            prev_kb_on = Some(mf.kb_on);
                            via.rt_set_color_force(flip_col, None);
                        }
                    }

                    if let Ok(mut t) = telemetry.write() {
                        t.music_frac = mf.frac;
                        t.music_bg = music_params.bg;
                        t.music_fg = music_params.fg;
                        t.music_norm = mf.norm;
                        t.music_peak = mf.peak;
                        t.music_level = mf.level;
                        t.music_kb_on = mf.kb_on;
                        t.music_kb_ratio = mf.kb_ratio;
                        t.music_kb_off = mf.kb_off;
                        t.music_lo = mf.lo;
                        t.music_hi = mf.hi;
                        t.music_span = mf.span;
                        t.loopback_active = cap.is_loopback_active();
                        t.loopback_device = cap.device_name();
                        t.loopback_peak = Some(mf.peak);
                    }
                }
            }
            _ => {}
        }
    }
}
