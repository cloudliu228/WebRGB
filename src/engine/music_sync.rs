use crate::engine::effects::lerp_rgb;
use std::collections::VecDeque;
use std::time::{Duration, Instant};
use windows::core::Interface;
use windows::Win32::Media::Audio::Endpoints::IAudioMeterInformation;
use windows::Win32::Media::Audio::{
    eConsole, eRender, IAudioCaptureClient, IAudioClient, IAudioSessionEnumerator,
    IAudioSessionManager2, IMMDevice, IMMDeviceEnumerator, MMDeviceEnumerator,
    AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK,
    WAVEFORMATEX,
};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoTaskMemFree, CLSCTX_ALL, COINIT_MULTITHREADED,
};

pub struct AudioCapture {
    mode: String,
    device_filter: String,
    loopback: Option<LoopbackStream>,
    session_meters: Vec<IAudioMeterInformation>,
    last_session_scan: Instant,
    held_peak: f64,
}

struct LoopbackStream {
    _device: IMMDevice,
    client: IAudioClient,
    capture: IAudioCaptureClient,
    channels: u16,
    bits_per_sample: u16,
    is_float: bool,
    device_name: String,
}

impl AudioCapture {
    pub fn new(mode: &str, device_filter: &str) -> Self {
        unsafe {
            let _ = CoInitializeEx(None, COINIT_MULTITHREADED);
        }
        let mut me = Self {
            mode: mode.to_string(),
            device_filter: device_filter.to_string(),
            loopback: None,
            session_meters: Vec::new(),
            last_session_scan: Instant::now() - Duration::from_secs(10),
            held_peak: 0.0,
        };
        me.reopen();
        me
    }

    pub fn set_mode(&mut self, mode: &str, device_filter: &str) {
        if self.mode != mode || self.device_filter != device_filter {
            self.mode = mode.to_string();
            self.device_filter = device_filter.to_string();
            self.reopen();
        }
    }

    pub fn reopen(&mut self) {
        self.loopback = None;
        self.session_meters.clear();
        if self.mode == "auto" || self.mode == "loopback" {
            self.loopback = open_loopback().ok();
        }
        if self.mode == "session" || (self.mode == "auto" && self.loopback.is_none()) {
            self.refresh_sessions();
        }
    }

    pub fn is_loopback_active(&self) -> bool {
        self.loopback.is_some()
    }

    pub fn device_name(&self) -> String {
        self.loopback
            .as_ref()
            .map(|l| l.device_name.clone())
            .unwrap_or_default()
    }

    fn refresh_sessions(&mut self) {
        self.session_meters.clear();
        self.last_session_scan = Instant::now();
        unsafe {
            let Ok(enumerator): Result<IMMDeviceEnumerator, _> =
                CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)
            else {
                return;
            };
            let Ok(dev) = enumerator.GetDefaultAudioEndpoint(eRender, eConsole) else {
                return;
            };
            let Ok(mgr) = dev.Activate::<IAudioSessionManager2>(CLSCTX_ALL, None) else {
                return;
            };
            let Ok(enum_sess): Result<IAudioSessionEnumerator, _> = mgr.GetSessionEnumerator()
            else {
                return;
            };
            let Ok(cnt) = enum_sess.GetCount() else {
                return;
            };
            for i in 0..cnt {
                if let Ok(ctrl) = enum_sess.GetSession(i) {
                    if let Ok(meter) = ctrl.cast::<IAudioMeterInformation>() {
                        self.session_meters.push(meter);
                    }
                }
            }
        }
    }

    pub fn read_peak(&mut self) -> f64 {
        if let Some(ref mut lb) = self.loopback {
            match read_loopback_peak(lb) {
                Ok(Some(p)) => {
                    self.held_peak = p.max(self.held_peak * 0.7);
                    return self.held_peak;
                }
                Ok(None) => {
                    // Silent frame -> decay smoothly toward 0
                    self.held_peak *= 0.7;
                    if self.held_peak < 1e-4 {
                        self.held_peak = 0.0;
                    }
                    return self.held_peak;
                }
                Err(invalidated) => {
                    if invalidated {
                        self.reopen();
                    }
                }
            }
        }

        if self.mode == "session" || (self.mode == "auto" && self.loopback.is_none()) {
            if self.last_session_scan.elapsed() >= Duration::from_secs(1) {
                self.refresh_sessions();
            }
            let mut max_p = 0.0f64;
            for m in &self.session_meters {
                if let Ok(v) = unsafe { m.GetPeakValue() } {
                    max_p = max_p.max(v as f64);
                }
            }
            self.held_peak = max_p.max(self.held_peak * 0.7);
            return self.held_peak;
        }

        self.held_peak *= 0.7;
        self.held_peak
    }
}

impl Drop for LoopbackStream {
    fn drop(&mut self) {
        unsafe {
            let _ = self.client.Stop();
        }
    }
}

fn open_loopback() -> Result<LoopbackStream, ()> {
    unsafe {
        let enumerator: IMMDeviceEnumerator =
            CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL).map_err(|_| ())?;
        let device = enumerator
            .GetDefaultAudioEndpoint(eRender, eConsole)
            .map_err(|_| ())?;
        let client: IAudioClient = device.Activate(CLSCTX_ALL, None).map_err(|_| ())?;
        let fmt_ptr = client.GetMixFormat().map_err(|_| ())?;
        if fmt_ptr.is_null() {
            return Err(());
        }
        let fmt: WAVEFORMATEX = *fmt_ptr;
        let is_float = fmt.wFormatTag == 3 || fmt.wBitsPerSample == 32;
        let channels = fmt.nChannels.max(1);
        let bits = fmt.wBitsPerSample;

        // 100ms buffer in 100ns units = 1_000_000
        let init_res = client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK,
            1_000_000,
            0,
            fmt_ptr,
            None,
        );
        CoTaskMemFree(Some(fmt_ptr as *const _));
        init_res.map_err(|_| ())?;

        let capture: IAudioCaptureClient = client.GetService().map_err(|_| ())?;
        client.Start().map_err(|_| ())?;

        Ok(LoopbackStream {
            _device: device,
            client,
            capture,
            channels,
            bits_per_sample: bits,
            is_float,
            device_name: "Default Loopback".to_string(),
        })
    }
}

fn read_loopback_peak(lb: &LoopbackStream) -> Result<Option<f64>, bool> {
    unsafe {
        let mut max_peak = 0.0f64;
        let mut had_audio = false;
        loop {
            let pkt_frames = match lb.capture.GetNextPacketSize() {
                Ok(n) => n,
                Err(e) => return Err(e.code() == AUDCLNT_E_DEVICE_INVALIDATED),
            };
            if pkt_frames == 0 {
                break;
            }
            let mut data_ptr: *mut u8 = std::ptr::null_mut();
            let mut frames_read = 0u32;
            let mut flags = 0u32;
            if let Err(e) =
                lb.capture
                    .GetBuffer(&mut data_ptr, &mut frames_read, &mut flags, None, None)
            {
                return Err(e.code() == AUDCLNT_E_DEVICE_INVALIDATED);
            }
            let silent = (flags & 0x2) != 0; // AUDCLNT_BUFFERFLAGS_SILENT
            if !silent && !data_ptr.is_null() && frames_read > 0 {
                had_audio = true;
                let samples = (frames_read as usize) * (lb.channels as usize);
                if lb.is_float && lb.bits_per_sample == 32 {
                    let slice = std::slice::from_raw_parts(data_ptr as *const f32, samples);
                    for &v in slice {
                        let a = v.abs() as f64;
                        if a > max_peak && a.is_finite() {
                            max_peak = a;
                        }
                    }
                } else if lb.bits_per_sample == 16 {
                    let slice = std::slice::from_raw_parts(data_ptr as *const i16, samples);
                    for &v in slice {
                        let a = (v as f64).abs() / 32768.0;
                        if a > max_peak {
                            max_peak = a;
                        }
                    }
                }
            }
            let _ = lb.capture.ReleaseBuffer(frames_read);
        }
        if had_audio {
            Ok(Some(max_peak.clamp(0.0, 1.0)))
        } else {
            Ok(None)
        }
    }
}

pub struct MusicEnvelope {
    env: f64,
    kb_env: f64,
    kb_on: bool,
    window: VecDeque<f64>,
    avg_hist: VecDeque<f64>,
}

pub struct MusicFrameOut {
    pub frac: f64,
    pub norm: f64,
    pub peak: f64,
    pub level: f64,
    pub kb_on: bool,
    pub kb_ratio: f64,
    pub kb_off: f64,
    pub lo: f64,
    pub hi: f64,
    pub span: f64,
    pub strip: Vec<[u8; 3]>,
}

impl MusicEnvelope {
    pub fn new() -> Self {
        Self {
            env: 0.0,
            kb_env: 0.0,
            kb_on: false,
            window: VecDeque::with_capacity(600),
            avg_hist: VecDeque::with_capacity(120),
        }
    }

    pub fn step(
        &mut self,
        raw_peak: f64,
        bg: [u8; 3],
        fg: [u8; 3],
        gain: f64,
        fill_floor: f64,
        gamma: f64,
        kb_threshold: f64,
        kb_window_sec: f64,
        strip_len: usize,
    ) -> MusicFrameOut {
        let scaled = (raw_peak * gain).clamp(0.0, 1.0);
        if scaled >= self.env {
            self.env = self.env * 0.45 + scaled * 0.55;
        } else {
            self.env *= 0.85;
        }

        if scaled >= self.kb_env {
            self.kb_env = self.kb_env * 0.50 + scaled * 0.50;
        } else {
            self.kb_env *= 0.88;
        }

        // Rolling window (20Hz * kb_window_sec)
        let max_win = ((kb_window_sec * 20.0).round() as usize).clamp(40, 600);
        self.window.push_back(self.env);
        while self.window.len() > max_win {
            self.window.pop_front();
        }

        let mut lo = f64::MAX;
        let mut hi = f64::MIN;
        for &v in &self.window {
            if v < lo {
                lo = v;
            }
            if v > hi {
                hi = v;
            }
        }
        if !lo.is_finite() || !hi.is_finite() {
            lo = 0.0;
            hi = 0.2;
        }
        let span = (hi - lo).max(0.08);
        let win_norm = ((self.env - lo) / span).clamp(0.0, 1.0);

        // Moving average centered normalization (50% absolute + 50% centered)
        self.avg_hist.push_back(self.env);
        while self.avg_hist.len() > 60 {
            self.avg_hist.pop_front();
        }
        let mean = if self.avg_hist.is_empty() {
            0.0
        } else {
            self.avg_hist.iter().sum::<f64>() / (self.avg_hist.len() as f64)
        };
        let centered = (0.5 + (self.env - mean) / span).clamp(0.0, 1.0);
        let norm = (0.5 * self.env + 0.5 * centered).clamp(0.0, 1.0);

        let eff_gamma = 1.8 + (gamma - 1.0) * 0.45;
        let curved = norm.powf(eff_gamma);
        let frac = (fill_floor + (1.0 - fill_floor) * curved).clamp(0.0, 1.0);

        // Hysteresis flip decision
        let hyst = 0.08;
        let kb_off = (kb_threshold - hyst).max(0.01);
        if self.kb_on {
            if win_norm < kb_off {
                self.kb_on = false;
            }
        } else if win_norm >= kb_threshold {
            self.kb_on = true;
        }

        // Feathered transition strip
        let n = strip_len.max(1);
        let feather = (n as f64 * 0.38).max(3.0);
        let head = frac * (n as f64);
        let mut strip = Vec::with_capacity(n);
        for i in 0..n {
            let dist = head - (i as f64);
            let alpha = ((dist + feather * 0.5) / feather).clamp(0.0, 1.0);
            strip.push(lerp_rgb(bg, fg, alpha));
        }

        MusicFrameOut {
            frac,
            norm,
            peak: raw_peak,
            level: self.env,
            kb_on: self.kb_on,
            kb_ratio: win_norm,
            kb_off,
            lo,
            hi,
            span,
            strip,
        }
    }
}
