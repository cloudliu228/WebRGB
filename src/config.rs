use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LightingConfig {
    pub mode: String,
    pub color: String,
    pub static_color: Option<String>,
    pub breath_color: Option<String>,
    pub flow_color1: Option<String>,
    pub flow_color2: Option<String>,
    pub targets: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MusicConfig {
    pub bg: String,
    pub fg: String,
    pub gain: f64,
    pub fill_floor: f64,
    pub gamma: f64,
    pub kb_threshold: f64,
    pub kb_window: f64,
    pub flip_scope: Vec<String>,
    pub audio_mode: String,
    pub audio_device: String,
}

impl Default for MusicConfig {
    fn default() -> Self {
        Self {
            bg: "#0040FF".to_string(),
            fg: "#FF0000".to_string(),
            gain: 4.1,
            fill_floor: 0.08,
            gamma: 5.0,
            kb_threshold: 0.75,
            kb_window: 2.0,
            flip_scope: vec!["mouse".to_string()],
            audio_mode: "auto".to_string(),
            audio_device: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FanCurveEntry {
    pub name: String,
    pub enabled: bool,
    pub mode: String,
    pub points: Vec<[f64; 2]>,
    pub max_rpm: Option<u32>,
    #[serde(default)]
    pub note: String,
}

#[derive(Debug, Clone, Default)]
struct IniDoc {
    sections: Vec<(String, Vec<(String, String)>)>,
}

impl IniDoc {
    fn parse(raw: &str) -> Self {
        let mut doc = IniDoc::default();
        let mut cur_sec: Option<String> = None;
        for line in raw.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with(';') {
                continue;
            }
            if trimmed.starts_with('[') && trimmed.ends_with(']') && trimmed.len() >= 2 {
                let sec = trimmed[1..trimmed.len() - 1].trim().to_string();
                cur_sec = Some(sec.clone());
                doc.ensure_section(&sec);
                continue;
            }
            if let Some(eq_idx) = line.find('=') {
                let key = line[..eq_idx].trim().to_string();
                let val = line[eq_idx + 1..].trim().to_string();
                if let Some(ref sec) = cur_sec {
                    doc.set(sec, &key, &val);
                }
            }
        }
        doc
    }

    fn ensure_section(&mut self, section: &str) -> usize {
        if let Some(pos) = self.sections.iter().position(|(s, _)| s == section) {
            pos
        } else {
            self.sections.push((section.to_string(), Vec::new()));
            self.sections.len() - 1
        }
    }

    fn get(&self, section: &str, key: &str) -> Option<&str> {
        let (_, kvs) = self.sections.iter().find(|(s, _)| s == section)?;
        kvs.iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(key))
            .map(|(_, v)| v.as_str())
    }

    fn set(&mut self, section: &str, key: &str, value: &str) {
        let idx = self.ensure_section(section);
        let kvs = &mut self.sections[idx].1;
        if let Some((_, v)) = kvs.iter_mut().find(|(k, _)| k.eq_ignore_ascii_case(key)) {
            *v = value.to_string();
        } else {
            kvs.push((key.to_string(), value.to_string()));
        }
    }

    fn remove(&mut self, section: &str, key: &str) {
        if let Some((_, kvs)) = self.sections.iter_mut().find(|(s, _)| s == section) {
            kvs.retain(|(k, _)| !k.eq_ignore_ascii_case(key));
        }
    }

    fn serialize(&self) -> String {
        let mut out = String::new();
        for (i, (sec, kvs)) in self.sections.iter().enumerate() {
            if i > 0 {
                out.push('\n');
            }
            out.push('[');
            out.push_str(sec);
            out.push_str("]\n");
            for (k, v) in kvs {
                out.push_str(k);
                out.push_str(" = ");
                out.push_str(v);
                out.push('\n');
            }
        }
        out
    }
}

pub struct ConfigStore {
    base_dir: PathBuf,
    config_path: PathBuf,
    write_lock: Mutex<()>,
}

impl ConfigStore {
    pub fn new(base_dir: PathBuf) -> Self {
        let config_path = base_dir.join("config.ini");
        Self {
            base_dir,
            config_path,
            write_lock: Mutex::new(()),
        }
    }

    pub fn base_dir(&self) -> &Path {
        &self.base_dir
    }

    pub fn assets_dir(&self) -> PathBuf {
        self.base_dir.join("assets")
    }

    fn read_doc(&self) -> IniDoc {
        match fs::read(&self.config_path) {
            Ok(bytes) => {
                if bytes.contains(&0) {
                    tracing::warn!("config.ini contains NUL bytes, rebuilding minimal skeleton");
                    return IniDoc::default();
                }
                let text = String::from_utf8_lossy(&bytes);
                IniDoc::parse(&text)
            }
            Err(_) => IniDoc::default(),
        }
    }

    fn write_doc_locked(&self, doc: &IniDoc) -> Result<(), String> {
        let content = doc.serialize();
        if content.as_bytes().contains(&0) {
            return Err("Refusing to write NUL bytes to config.ini".to_string());
        }
        let tmp = self.base_dir.join("config.ini.tmp");
        fs::write(&tmp, content.as_bytes()).map_err(|e| format!("write tmp failed: {e}"))?;
        let mut last_err = String::new();
        for attempt in 0..6 {
            match fs::rename(&tmp, &self.config_path) {
                Ok(_) => return Ok(()),
                Err(e) => {
                    last_err = e.to_string();
                    thread::sleep(Duration::from_millis(100 * (attempt + 1)));
                }
            }
        }
        Err(format!("atomic rename failed: {last_err}"))
    }

    fn mutate<F>(&self, f: F) -> Result<(), String>
    where
        F: FnOnce(&mut IniDoc),
    {
        let _guard = self.write_lock.lock().map_err(|e| e.to_string())?;
        let mut doc = self.read_doc();
        f(&mut doc);
        self.write_doc_locked(&doc)
    }

    pub fn load_lighting_config(&self) -> Option<LightingConfig> {
        if !self.config_path.exists() {
            return None;
        }
        let doc = self.read_doc();
        doc.sections.iter().find(|(s, _)| s == "lighting")?;
        Some(LightingConfig {
            mode: doc.get("lighting", "mode").unwrap_or("Static").to_string(),
            color: doc.get("lighting", "color").unwrap_or("#00ff66").to_string(),
            static_color: doc.get("lighting", "static_color").map(|s| s.to_string()),
            breath_color: doc.get("lighting", "breath_color").map(|s| s.to_string()),
            flow_color1: doc.get("lighting", "flow_color1").map(|s| s.to_string()),
            flow_color2: doc.get("lighting", "flow_color2").map(|s| s.to_string()),
            targets: doc.get("lighting", "targets").unwrap_or("all").to_string(),
        })
    }

    pub fn save_lighting_config(
        &self,
        mode: Option<&str>,
        color: Option<&str>,
        targets: Option<&str>,
        flow_color1: Option<&str>,
        flow_color2: Option<&str>,
        static_color: Option<&str>,
        breath_color: Option<&str>,
    ) -> Result<(), String> {
        self.mutate(|doc| {
            let ec = doc
                .get("lighting", "color")
                .unwrap_or("#00ff66")
                .to_string();
            let f1 = flow_color1
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| {
                    doc.get("lighting", "flow_color1")
                        .unwrap_or(&ec)
                        .to_string()
                });
            let f2 = flow_color2
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| {
                    doc.get("lighting", "flow_color2")
                        .unwrap_or("#7030A0")
                        .to_string()
                });
            let sc = static_color
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| {
                    doc.get("lighting", "static_color")
                        .unwrap_or(&ec)
                        .to_string()
                });
            let bc = breath_color
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| {
                    doc.get("lighting", "breath_color")
                        .unwrap_or("#7030A0")
                        .to_string()
                });
            let next_mode = mode
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| doc.get("lighting", "mode").unwrap_or("Static").to_string());
            let next_color = color
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or(ec);
            let next_targets = targets
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| doc.get("lighting", "targets").unwrap_or("all").to_string());

            doc.set("lighting", "mode", &next_mode);
            doc.set("lighting", "color", &next_color);
            doc.set("lighting", "static_color", &sc);
            doc.set("lighting", "breath_color", &bc);
            doc.set("lighting", "flow_color1", &f1);
            doc.set("lighting", "flow_color2", &f2);
            doc.set("lighting", "targets", &next_targets);
        })
    }

    pub fn load_ui_field(&self, key: &str, default: &str) -> String {
        let doc = self.read_doc();
        doc.get("ui", key).unwrap_or(default).to_string()
    }

    pub fn save_ui_field(&self, key: &str, val: &str) -> Result<(), String> {
        self.mutate(|doc| doc.set("ui", key, val))
    }

    pub fn norm_bg_skin(skin: &str) -> &'static str {
        match skin.trim().to_ascii_lowercase().as_str() {
            "dark" => "dark",
            "material" => "material",
            "te" => "te",
            "liquid" => "liquid",
            "endfield" => "endfield",
            _ => "light",
        }
    }

    pub fn load_background_config(&self, skin: &str) -> Option<String> {
        let s = Self::norm_bg_skin(skin);
        let doc = self.read_doc();
        let key = format!("background_{s}");
        let mut name = doc.get("ui", &key).unwrap_or("").trim().to_string();
        if name.is_empty() && s == "light" {
            name = doc.get("ui", "background").unwrap_or("").trim().to_string();
        }
        if name.is_empty() {
            return None;
        }
        let path = self.assets_dir().join(&name);
        if path.is_file() {
            Some(name)
        } else {
            None
        }
    }

    pub fn save_background_config(&self, skin: &str, filename: &str) -> Result<(), String> {
        let s = Self::norm_bg_skin(skin);
        let key = format!("background_{s}");
        self.mutate(|doc| {
            if filename.is_empty() {
                doc.remove("ui", &key);
                if s == "light" {
                    doc.remove("ui", "background");
                }
            } else {
                doc.set("ui", &key, filename);
                if s == "light" {
                    doc.set("ui", "background", filename);
                }
            }
        })
    }

    pub fn delete_background_files(&self, skin: &str) -> Result<(), String> {
        let s = Self::norm_bg_skin(skin);
        for ext in ["png", "jpg"] {
            let p = self.assets_dir().join(format!("background_{s}.{ext}"));
            if p.exists() {
                let _ = fs::remove_file(p);
            }
        }
        self.save_background_config(s, "")
    }

    pub fn load_flow_presets(&self) -> Vec<[String; 2]> {
        let defaults = [
            ("#ff0000", "#0000ff"),
            ("#80ff00", "#ffc000"),
            ("#ff0000", "#ffff00"),
            ("#00B0F0", "#ffff00"),
        ];
        let doc = self.read_doc();
        let Some((_, kvs)) = doc.sections.iter().find(|(s, _)| s == "lighting") else {
            return defaults
                .iter()
                .map(|(a, b)| [a.to_string(), b.to_string()])
                .collect();
        };

        let mut indexed: Vec<(usize, String)> = Vec::new();
        for (k, v) in kvs {
            let kt = k.trim();
            if let Some(inner) = kt.strip_prefix("flow[").and_then(|r| r.strip_suffix(']')) {
                if let Ok(idx) = inner.parse::<usize>() {
                    indexed.push((idx, v.trim().to_string()));
                }
            }
        }
        if indexed.is_empty() {
            return defaults
                .iter()
                .map(|(a, b)| [a.to_string(), b.to_string()])
                .collect();
        }
        indexed.sort_by_key(|(idx, _)| *idx);
        indexed
            .into_iter()
            .map(|(idx, raw)| {
                let parts: Vec<&str> = raw.split('.').map(|p| p.trim()).collect();
                if parts.len() >= 2 && parts[0].starts_with('#') && parts[1].starts_with('#') {
                    [parts[0].to_string(), parts[1].to_string()]
                } else {
                    let fb = defaults.get(idx.saturating_sub(1)).copied().unwrap_or(defaults[0]);
                    [fb.0.to_string(), fb.1.to_string()]
                }
            })
            .collect()
    }

    pub fn load_mode_speeds(&self) -> BTreeMap<String, f64> {
        let doc = self.read_doc();
        let pairs = [
            ("Static", "speed_static", 1.0),
            ("Breathing", "speed_breathing", 1.0),
            ("Flashing", "speed_flashing", 1.0),
            ("Spectrum Cycle", "speed_spectrum", 1.0),
            ("Rainbow", "speed_rainbow", 1.0),
        ];
        let mut map = BTreeMap::new();
        for (mode, key, def_val) in pairs {
            let v = doc
                .get("lighting", key)
                .and_then(|s| s.parse::<f64>().ok())
                .unwrap_or(def_val)
                .clamp(0.1, 2.0);
            map.insert(mode.to_string(), v);
        }
        map
    }

    pub fn save_mode_speed(&self, mode: &str, speed: f64) -> Result<(), String> {
        let key = match mode {
            "Static" => "speed_static",
            "Breathing" => "speed_breathing",
            "Flashing" => "speed_flashing",
            "Spectrum Cycle" => "speed_spectrum",
            "Rainbow" => "speed_rainbow",
            _ => return Ok(()),
        };
        let clamped = speed.clamp(0.1, 2.0);
        self.mutate(|doc| doc.set("lighting", key, &format!("{clamped:.2}")))
    }

    pub fn load_app_bool(&self, key: &str, default: bool) -> bool {
        let doc = self.read_doc();
        match doc.get("app", key).map(|s| s.trim().to_ascii_lowercase()) {
            Some(ref v) if v == "yes" || v == "true" || v == "1" || v == "on" => true,
            Some(ref v) if v == "no" || v == "false" || v == "0" || v == "off" => false,
            _ => default,
        }
    }

    pub fn save_app_bool(&self, key: &str, val: bool) -> Result<(), String> {
        self.mutate(|doc| doc.set("app", key, if val { "yes" } else { "no" }))
    }

    pub fn fan_curve_key(name: &str) -> String {
        let mut out = String::new();
        let mut prev_us = false;
        for ch in name.trim().to_ascii_lowercase().chars() {
            if ch.is_ascii_alphanumeric() {
                out.push(ch);
                prev_us = false;
            } else if !prev_us && !out.is_empty() {
                out.push('_');
                prev_us = true;
            }
        }
        out.trim_matches('_').to_string()
    }

    pub fn load_fan_curves(&self) -> BTreeMap<String, FanCurveEntry> {
        let doc = self.read_doc();
        let mut out = BTreeMap::new();
        let Some((_, kvs)) = doc.sections.iter().find(|(s, _)| s == "fan_curves") else {
            return out;
        };
        for (_k, v) in kvs {
            if let Ok(entry) = serde_json::from_str::<FanCurveEntry>(v) {
                if !entry.name.is_empty() {
                    out.insert(entry.name.clone(), entry);
                }
            }
        }
        out
    }

    pub fn save_fan_curve(&self, entry: &FanCurveEntry) -> Result<(), String> {
        let key = Self::fan_curve_key(&entry.name);
        if key.is_empty() {
            return Err("empty fan name".to_string());
        }
        let json_str = serde_json::to_string(entry).map_err(|e| e.to_string())?;
        self.mutate(|doc| doc.set("fan_curves", &key, &json_str))
    }

    pub fn load_music_config(&self) -> MusicConfig {
        let mut cfg = MusicConfig::default();
        let doc = self.read_doc();
        if let Some(v) = doc.get("music", "bg") {
            if v.starts_with('#') {
                cfg.bg = v.to_string();
            }
        }
        if let Some(v) = doc.get("music", "fg") {
            if v.starts_with('#') {
                cfg.fg = v.to_string();
            }
        }
        if let Some(v) = doc.get("music", "gain").and_then(|s| s.parse::<f64>().ok()) {
            cfg.gain = v.clamp(0.3, 6.0);
        }
        if let Some(v) = doc.get("music", "fill_floor").and_then(|s| s.parse::<f64>().ok()) {
            cfg.fill_floor = v.clamp(0.0, 0.5);
        }
        if let Some(v) = doc.get("music", "gamma").and_then(|s| s.parse::<f64>().ok()) {
            cfg.gamma = v.clamp(1.0, 5.0);
        }
        if let Some(v) = doc.get("music", "kb_threshold").and_then(|s| s.parse::<f64>().ok()) {
            cfg.kb_threshold = v.clamp(0.05, 0.95);
        }
        if let Some(v) = doc.get("music", "kb_window").and_then(|s| s.parse::<f64>().ok()) {
            cfg.kb_window = v.clamp(2.0, 30.0);
        }
        if let Some(v) = doc.get("music", "flip_scope") {
            let items: Vec<String> = v
                .split(',')
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .collect();
            if !items.is_empty() {
                cfg.flip_scope = items;
            }
        }
        if let Some(v) = doc.get("music", "audio_mode") {
            let m = v.trim().to_ascii_lowercase();
            if matches!(m.as_str(), "auto" | "loopback" | "session") {
                cfg.audio_mode = m;
            }
        }
        if let Some(v) = doc.get("music", "audio_device") {
            cfg.audio_device = v.trim().to_string();
        }
        cfg
    }

    pub fn save_music_config(&self, cfg: &MusicConfig) -> Result<(), String> {
        self.mutate(|doc| {
            doc.set("music", "bg", &cfg.bg);
            doc.set("music", "fg", &cfg.fg);
            doc.set("music", "gain", &format!("{:.4}", cfg.gain));
            doc.set("music", "fill_floor", &format!("{:.4}", cfg.fill_floor));
            doc.set("music", "gamma", &format!("{:.4}", cfg.gamma));
            doc.set("music", "kb_threshold", &format!("{:.4}", cfg.kb_threshold));
            doc.set("music", "kb_window", &format!("{:.4}", cfg.kb_window));
            doc.set("music", "flip_scope", &cfg.flip_scope.join(","));
            doc.set("music", "audio_mode", &cfg.audio_mode);
            doc.set("music", "audio_device", &cfg.audio_device);
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn preserves_unknown_keys_and_buckets() {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("webrgb_cfg_test_{nonce}"));
        fs::create_dir_all(&dir).unwrap();
        let cfg_path = dir.join("config.ini");
        fs::write(
            &cfg_path,
            "[lighting]\nmode = Static\nflow[1] = #ff0000.#0000ff\n[music]\ngain = 4.1000\n",
        )
        .unwrap();

        let store = ConfigStore::new(dir.clone());
        store
            .save_lighting_config(
                Some("Breathing"),
                Some("#112233"),
                Some("all"),
                None,
                None,
                None,
                Some("#445566"),
            )
            .unwrap();

        let raw = fs::read_to_string(&cfg_path).unwrap();
        assert!(raw.contains("flow[1] = #ff0000.#0000ff"));
        assert!(raw.contains("[music]"));
        assert!(raw.contains("gain = 4.1000"));
        assert!(raw.contains("breath_color = #445566"));

        let _ = fs::remove_dir_all(&dir);
    }
}
