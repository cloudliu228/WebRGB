use nvml_wrapper::enum_wrappers::device::{Clock, ClockId, TemperatureSensor};
use nvml_wrapper::enums::device::GpuLockedClocksSetting;
use nvml_wrapper::Nvml;
use serde::Serialize;
use std::ffi::c_void;
use std::sync::Mutex;

#[derive(Debug, Clone, Serialize)]
pub struct OcPowerInfo {
    pub min: Option<u32>,
    pub max: Option<u32>,
    pub default: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cur: Option<u32>,
}

#[derive(Debug, Clone, Serialize)]
pub struct OcStatus {
    pub core_mhz: Option<u32>,
    pub mem_mhz: Option<u32>,
    pub base_core_mhz: Option<u32>,
    pub base_mem_mhz: Option<u32>,
    pub power_w: Option<u32>,
    pub power_pct: f64,
    pub fan_pct: Option<u32>,
    pub fan_auto: bool,
    pub power: OcPowerInfo,
    pub core_offset: i32,
    pub mem_offset: i32,
    pub power_pct_applied: f64,
    pub fan_pct_applied: u32,
}

#[derive(Debug, Clone)]
pub struct NvmlSample {
    pub name: Option<String>,
    pub core_mhz: Option<u32>,
    pub mem_mhz: Option<u32>,
    pub temp: Option<f64>,
    pub power: Option<f64>,
    pub util: Option<f64>,
    pub fan_pct: Option<u32>,
    pub driver_ver: Option<String>,
}

struct AppliedState {
    core_offset: i32,
    mem_offset: i32,
    power_pct: f64,
    fan_pct: u32,
    fan_auto: bool,
}

pub struct NvmlOc {
    nvml: Option<Nvml>,
    raw_lib: Option<libloading::Library>,
    lock: Mutex<AppliedState>,
}

impl NvmlOc {
    pub fn new() -> Self {
        let nvml = match Nvml::init() {
            Ok(n) => Some(n),
            Err(e) => {
                tracing::warn!("NVML init failed (GPU OC disabled): {e}");
                None
            }
        };
        let raw_lib = unsafe { libloading::Library::new("nvml.dll").ok() };
        Self {
            nvml,
            raw_lib,
            lock: Mutex::new(AppliedState {
                core_offset: 0,
                mem_offset: 0,
                power_pct: 100.0,
                fan_pct: 0,
                fan_auto: true,
            }),
        }
    }

    fn set_fan_policy_raw(&self, handle: *mut c_void, policy: u32) -> Result<(), String> {
        let Some(ref lib) = self.raw_lib else {
            return Err("nvml.dll not loaded".to_string());
        };
        unsafe {
            let func: libloading::Symbol<unsafe extern "C" fn(*mut c_void, u32, u32) -> i32> = lib
                .get(b"nvmlDeviceSetFanControlPolicy\0")
                .map_err(|e| format!("missing nvmlDeviceSetFanControlPolicy: {e}"))?;
            let rc = func(handle, 0, policy);
            if rc == 0 {
                Ok(())
            } else {
                Err(format!("NVML error code {rc}"))
            }
        }
    }

    fn set_fan_speed_raw(&self, handle: *mut c_void, pct: u32) -> Result<(), String> {
        let Some(ref lib) = self.raw_lib else {
            return Err("nvml.dll not loaded".to_string());
        };
        unsafe {
            let func: libloading::Symbol<unsafe extern "C" fn(*mut c_void, u32, u32) -> i32> = lib
                .get(b"nvmlDeviceSetFanSpeed_v2\0")
                .map_err(|e| format!("missing nvmlDeviceSetFanSpeed_v2: {e}"))?;
            let rc = func(handle, 0, pct);
            if rc == 0 {
                Ok(())
            } else {
                Err(format!("NVML error code {rc}"))
            }
        }
    }

    pub fn sample_gpu(&self) -> NvmlSample {
        let mut s = NvmlSample {
            name: None,
            core_mhz: None,
            mem_mhz: None,
            temp: None,
            power: None,
            util: None,
            fan_pct: None,
            driver_ver: None,
        };
        let Some(ref nvml) = self.nvml else {
            return s;
        };
        let _guard = self.lock.lock();
        if let Ok(drv) = nvml.sys_driver_version() {
            s.driver_ver = Some(drv);
        }
        if let Ok(dev) = nvml.device_by_index(0) {
            s.name = dev.name().ok();
            s.core_mhz = dev.clock_info(Clock::Graphics).ok();
            s.mem_mhz = dev.clock_info(Clock::Memory).ok();
            s.temp = dev
                .temperature(TemperatureSensor::Gpu)
                .ok()
                .map(|t| t as f64);
            s.power = dev
                .power_usage()
                .ok()
                .map(|mw| (mw as f64 / 1000.0 * 10.0).round() / 10.0);
            s.util = dev.utilization_rates().ok().map(|u| u.gpu as f64);
            s.fan_pct = dev.fan_speed(0).ok();
        }
        s
    }

    pub fn get_status(&self) -> OcStatus {
        let Ok(applied) = self.lock.lock() else {
            return OcStatus {
                core_mhz: None,
                mem_mhz: None,
                base_core_mhz: None,
                base_mem_mhz: None,
                power_w: None,
                power_pct: 100.0,
                fan_pct: None,
                fan_auto: true,
                power: OcPowerInfo {
                    min: None,
                    max: None,
                    default: None,
                    cur: None,
                },
                core_offset: 0,
                mem_offset: 0,
                power_pct_applied: 100.0,
                fan_pct_applied: 0,
            };
        };

        let mut st = OcStatus {
            core_mhz: None,
            mem_mhz: None,
            base_core_mhz: None,
            base_mem_mhz: None,
            power_w: None,
            power_pct: 100.0,
            fan_pct: None,
            fan_auto: applied.fan_auto,
            power: OcPowerInfo {
                min: None,
                max: None,
                default: None,
                cur: None,
            },
            core_offset: applied.core_offset,
            mem_offset: applied.mem_offset,
            power_pct_applied: applied.power_pct,
            fan_pct_applied: applied.fan_pct,
        };

        let Some(ref nvml) = self.nvml else {
            return st;
        };
        let Ok(dev) = nvml.device_by_index(0) else {
            return st;
        };

        st.core_mhz = dev.clock_info(Clock::Graphics).ok();
        st.mem_mhz = dev.clock_info(Clock::Memory).ok();
        st.base_core_mhz = dev
            .clock(Clock::Graphics, ClockId::DefaultAppClock)
            .ok()
            .or_else(|| dev.max_clock_info(Clock::Graphics).ok());
        st.base_mem_mhz = dev
            .clock(Clock::Memory, ClockId::DefaultAppClock)
            .ok()
            .or_else(|| dev.max_clock_info(Clock::Memory).ok());
        st.fan_pct = dev.fan_speed(0).ok();

        if let Ok(c) = dev.power_management_limit_constraints() {
            st.power.min = Some(c.min_limit / 1000);
            st.power.max = Some(c.max_limit / 1000);
        }
        if let Ok(def_mw) = dev.power_management_limit_default() {
            st.power.default = Some(def_mw / 1000);
        }
        if let Ok(cur_mw) = dev.power_management_limit() {
            let cur_w = cur_mw / 1000;
            st.power_w = Some(cur_w);
            st.power.cur = Some(cur_w);
            if let Some(def_w) = st.power.default {
                if def_w > 0 {
                    st.power_pct = ((cur_w as f64 / def_w as f64) * 1000.0).round() / 10.0;
                }
            }
        }
        st
    }

    pub fn apply(
        &self,
        core_offset: Option<i32>,
        mem_offset: Option<i32>,
        power_pct: Option<f64>,
        fan_pct: Option<u32>,
        fan_auto: Option<bool>,
        reset: bool,
    ) -> Result<Vec<(String, bool)>, String> {
        let Some(ref nvml) = self.nvml else {
            return Err("NVML 不可用".to_string());
        };
        let mut dev = nvml
            .device_by_index(0)
            .map_err(|e| format!("获取 GPU 失败: {e}"))?;
        let raw_handle = unsafe { dev.handle() as *mut c_void };
        let mut applied = self.lock.lock().map_err(|e| e.to_string())?;
        let mut msgs = Vec::new();

        if reset {
            let ok_core = dev.reset_gpu_locked_clocks().is_ok();
            let ok_mem = dev.reset_mem_locked_clocks().is_ok();
            if let Ok(def_mw) = dev.power_management_limit_default() {
                let _ = dev.set_power_management_limit(def_mw);
            }
            let _ = self.set_fan_policy_raw(raw_handle, 0);
            applied.core_offset = 0;
            applied.mem_offset = 0;
            applied.power_pct = 100.0;
            applied.fan_pct = 0;
            applied.fan_auto = true;
            msgs.push(("已恢复默认频率/功耗/风扇策略".to_string(), ok_core || ok_mem));
            return Ok(msgs);
        }

        if let Some(co) = core_offset {
            let base = dev
                .clock(Clock::Graphics, ClockId::DefaultAppClock)
                .ok()
                .or_else(|| dev.max_clock_info(Clock::Graphics).ok())
                .unwrap_or(0) as i32;
            if base > 0 {
                let target = (base + co).clamp(210, base + 500) as u32;
                let setting = GpuLockedClocksSetting::Numeric {
                    min_clock_mhz: target,
                    max_clock_mhz: target,
                };
                match dev.set_gpu_locked_clocks(setting) {
                    Ok(_) => {
                        applied.core_offset = co;
                        msgs.push((format!("GPU {co:+} MHz -> 锁定 {target} MHz"), true));
                    }
                    Err(e) => msgs.push((format!("GPU 锁频失败: {e}"), false)),
                }
            }
        }

        if let Some(mo) = mem_offset {
            let base = dev
                .clock(Clock::Memory, ClockId::DefaultAppClock)
                .ok()
                .or_else(|| dev.max_clock_info(Clock::Memory).ok())
                .unwrap_or(0) as i32;
            if base > 0 {
                let target = (base + mo).clamp(210, base + 2000) as u32;
                match dev.set_mem_locked_clocks(target, target) {
                    Ok(_) => {
                        applied.mem_offset = mo;
                        msgs.push((format!("显存 {mo:+} MHz -> 锁定 {target} MHz"), true));
                    }
                    Err(e) => msgs.push((format!("显存锁频失败: {e}"), false)),
                }
            }
        }

        if let Some(pp) = power_pct {
            if let (Ok(def_mw), Ok(c)) = (
                dev.power_management_limit_default(),
                dev.power_management_limit_constraints(),
            ) {
                let target_mw = ((def_mw as f64) * (pp / 100.0))
                    .round()
                    .clamp(c.min_limit as f64, c.max_limit as f64)
                    as u32;
                match dev.set_power_management_limit(target_mw) {
                    Ok(_) => {
                        applied.power_pct = pp;
                        msgs.push((format!("功耗墙 -> {} W", target_mw / 1000), true));
                    }
                    Err(e) => msgs.push((format!("功耗墙设置失败: {e}"), false)),
                }
            }
        }

        if let Some(auto) = fan_auto {
            if auto {
                match self.set_fan_policy_raw(raw_handle, 0) {
                    Ok(_) => {
                        applied.fan_auto = true;
                        msgs.push(("GPU 风扇 -> 自动温控".to_string(), true));
                    }
                    Err(e) => msgs.push((format!("GPU 风扇恢复自动失败: {e}"), false)),
                }
            } else if let Some(fp) = fan_pct {
                let pct = fp.clamp(0, 100);
                let _ = self.set_fan_policy_raw(raw_handle, 1);
                match self.set_fan_speed_raw(raw_handle, pct) {
                    Ok(_) => {
                        applied.fan_auto = false;
                        applied.fan_pct = pct;
                        msgs.push((format!("GPU 风扇 -> {pct}%"), true));
                    }
                    Err(e) => msgs.push((format!("GPU 风扇设置失败: {e}"), false)),
                }
            }
        } else if let Some(fp) = fan_pct {
            let pct = fp.clamp(0, 100);
            let _ = self.set_fan_policy_raw(raw_handle, 1);
            if self.set_fan_speed_raw(raw_handle, pct).is_ok() {
                applied.fan_auto = false;
                applied.fan_pct = pct;
                msgs.push((format!("GPU 风扇 -> {pct}%"), true));
            }
        }

        Ok(msgs)
    }
}
