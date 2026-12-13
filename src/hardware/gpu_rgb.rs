use libloading::Library;
use std::ffi::{c_char, c_int, c_void, CStr};
use std::mem::size_of;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::Duration;
use windows::Win32::System::Threading::{GetCurrentThread, SetThreadPriority, THREAD_PRIORITY_LOWEST};

const COLORFUL_SUB_VEN: u32 = 0x7377;
const COLORFUL_I2C_ADDR: u8 = 0x61;
const COLORFUL_I2C_PORT: u8 = 1;
const COLORFUL_V2_LEDS: usize = 38;
const COLORFUL_V2_LEN: usize = 122;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct NvI2cInfo {
    pub version: u32,
    pub display_mask: u32,
    pub b_is_ddc_port: u8,
    pub i2c_dev_address: u8,
    pub pb_i2c_reg_address: *mut u8,
    pub reg_addr_size: u32,
    pub pb_data: *mut u8,
    pub cb_size: u32,
    pub i2c_speed: u32,
    pub i2c_speed_khz: u32,
    pub port_id: u8,
    pub b_is_port_id_set: u32,
}

type FnQueryInterface = unsafe extern "C" fn(u32) -> *const c_void;
type FnInit = unsafe extern "C" fn() -> c_int;
type FnEnumGpus = unsafe extern "C" fn(*mut *mut c_void, *mut u32) -> c_int;
type FnGetPci = unsafe extern "C" fn(*mut c_void, *mut u32, *mut u32, *mut u32, *mut u32) -> c_int;
type FnGetName = unsafe extern "C" fn(*mut c_void, *mut c_char) -> c_int;
type FnI2c = unsafe extern "C" fn(*mut c_void, *mut NvI2cInfo, *mut u32) -> c_int;

struct NvapiBridge {
    _lib: Library,
    gpu_handle: *mut c_void,
    i2c_write: FnI2c,
    ver: u32,
    i2c_lock: Mutex<()>,
}

unsafe impl Send for NvapiBridge {}
unsafe impl Sync for NvapiBridge {}

impl NvapiBridge {
    fn make_info(&self, buf: *mut u8, size: u32) -> NvI2cInfo {
        NvI2cInfo {
            version: self.ver,
            display_mask: 0,
            b_is_ddc_port: 0,
            i2c_dev_address: (COLORFUL_I2C_ADDR & 0x7F) << 1,
            pb_i2c_reg_address: std::ptr::null_mut(),
            reg_addr_size: 0,
            pb_data: buf,
            cb_size: size,
            i2c_speed: 0xFFFF,
            i2c_speed_khz: 5,
            port_id: COLORFUL_I2C_PORT,
            b_is_port_id_set: 1,
        }
    }

    fn probe() -> Option<(Self, String)> {
        unsafe {
            let lib = Library::new("nvapi64.dll").ok()?;
            let qi: FnQueryInterface = *lib.get(b"nvapi_QueryInterface\0").ok()?;
            macro_rules! resolve {
                ($id:expr, $t:ty) => {{
                    let p = qi($id);
                    if p.is_null() {
                        return None;
                    }
                    std::mem::transmute::<*const c_void, $t>(p)
                }};
            }

            let init = resolve!(0x0150E828, FnInit);
            let enum_gpus = resolve!(0xE5AC921F, FnEnumGpus);
            let get_pci = resolve!(0x2DDFB66E, FnGetPci);
            let get_name = resolve!(0xCEEE8E9F, FnGetName);
            let i2c_read = resolve!(0x4D7B0709, FnI2c);
            let i2c_write = resolve!(0x283AC65A, FnI2c);

            if init() != 0 {
                return None;
            }
            let mut gpus = [std::ptr::null_mut(); 64];
            let mut cnt: u32 = 0;
            if enum_gpus(gpus.as_mut_ptr(), &mut cnt) != 0 || cnt == 0 {
                return None;
            }

            let ver = (size_of::<NvI2cInfo>() as u32) | (3 << 16);
            for &gpu in &gpus[..cnt as usize] {
                let (mut dev_id, mut sub_id, mut rev_id, mut ext_id) = (0u32, 0u32, 0u32, 0u32);
                if get_pci(gpu, &mut dev_id, &mut sub_id, &mut rev_id, &mut ext_id) != 0 {
                    continue;
                }
                if (sub_id & 0xFFFF) != COLORFUL_SUB_VEN {
                    continue;
                }

                let mut pkt: [u8; 6] = [0xAA, 0xEF, 0x81, 0x02, 0x1C, 0x02];
                let mut rbuf = [0u8; 16];
                let mut unk: u32 = 0;

                let mut info_w = NvI2cInfo {
                    version: ver,
                    display_mask: 0,
                    b_is_ddc_port: 0,
                    i2c_dev_address: (COLORFUL_I2C_ADDR & 0x7F) << 1,
                    pb_i2c_reg_address: std::ptr::null_mut(),
                    reg_addr_size: 0,
                    pb_data: pkt.as_mut_ptr(),
                    cb_size: 6,
                    i2c_speed: 0xFFFF,
                    i2c_speed_khz: 5,
                    port_id: COLORFUL_I2C_PORT,
                    b_is_port_id_set: 1,
                };
                let mut info_r = NvI2cInfo {
                    pb_data: rbuf.as_mut_ptr(),
                    cb_size: 16,
                    ..info_w
                };

                let w = i2c_write(gpu, &mut info_w, &mut unk);
                let r = i2c_read(gpu, &mut info_r, &mut unk);
                if w == 0 && r == 0 && rbuf[0] == 0xAA && rbuf[1] == 0xEF && rbuf[2] == 0x81 {
                    let mut nbuf = [0i8; 64];
                    let mut raw_name = "GeForce RTX GPU".to_string();
                    if get_name(gpu, nbuf.as_mut_ptr()) == 0 {
                        let s = CStr::from_ptr(nbuf.as_ptr()).to_string_lossy().trim().to_string();
                        if !s.is_empty() {
                            raw_name = s;
                        }
                    }
                    let trimmed = raw_name
                        .strip_prefix("NVIDIA ")
                        .or_else(|| raw_name.strip_prefix("nvidia "))
                        .unwrap_or(&raw_name)
                        .trim();
                    let display = format!("iGame {trimmed}");
                    return Some((
                        Self {
                            _lib: lib,
                            gpu_handle: gpu,
                            i2c_write,
                            ver,
                            i2c_lock: Mutex::new(()),
                        },
                        display,
                    ));
                }
            }
            None
        }
    }

    fn write_v2_colors(&self, rgb_list: &[[u8; 3]]) {
        let mut pkt = Vec::with_capacity(COLORFUL_V2_LEN);
        pkt.extend_from_slice(&[0xAA, 0xEF, 0x01, 0x04, 0x88, 0x26]);
        let n = rgb_list.len();
        for i in 0..COLORFUL_V2_LEDS {
            let [r, g, b] = if n > 0 { rgb_list[i % n] } else { [0, 0, 0] };
            pkt.push(r);
            pkt.push(g);
            pkt.push(b);
        }
        let crc: u32 = pkt.iter().map(|&b| b as u32).sum();
        pkt.push((crc & 0xFF) as u8);
        pkt.push(((crc >> 8) & 0xFF) as u8);

        let mut unk: u32 = 0;
        if let Ok(_guard) = self.i2c_lock.lock() {
            unsafe {
                let mut info = self.make_info(pkt.as_mut_ptr(), COLORFUL_V2_LEN as u32);
                let _ = (self.i2c_write)(self.gpu_handle, &mut info, &mut unk);
            }
        }
    }
}

pub struct ColorfulGpuDevice {
    pub name: String,
    last_rgb: Mutex<Option<Vec<[u8; 3]>>>,
    last_mode: Mutex<String>,
    pending: Arc<(Mutex<Option<Vec<[u8; 3]>>>, Condvar)>,
}

impl ColorfulGpuDevice {
    pub fn probe() -> Option<Arc<Self>> {
        let (bridge, name) = NvapiBridge::probe()?;
        tracing::info!("Detected Colorful NVAPI I2C GPU: {name}");
        let pending = Arc::new((Mutex::new(None::<Vec<[u8; 3]>>), Condvar::new()));
        let p_clone = Arc::clone(&pending);

        thread::Builder::new()
            .name("gpu-nvapi-i2c".into())
            .spawn(move || {
                unsafe {
                    let _ = SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_LOWEST);
                }
                let (lock, cv) = &*p_clone;
                loop {
                    let next = {
                        let mut guard = lock.lock().unwrap();
                        while guard.is_none() {
                            guard = cv.wait(guard).unwrap();
                        }
                        guard.take()
                    };
                    if let Some(cols) = next {
                        bridge.write_v2_colors(&cols);
                        thread::sleep(Duration::from_millis(33));
                    }
                }
            })
            .ok();

        Some(Arc::new(Self {
            name,
            last_rgb: Mutex::new(None),
            last_mode: Mutex::new("Direct".to_string()),
            pending,
        }))
    }

    pub fn set_mode_and_color(&self, mode: &str, rgb_list: &[[u8; 3]], force: bool) {
        if let Ok(mut m) = self.last_mode.lock() {
            *m = mode.to_string();
        }
        if mode.eq_ignore_ascii_case("Off") {
            self.push_colors(&[[0, 0, 0]], true);
        } else {
            self.push_colors(rgb_list, force);
        }
    }

    pub fn push_colors(&self, rgb_list: &[[u8; 3]], force: bool) {
        if rgb_list.is_empty() {
            return;
        }
        let mut norm = Vec::with_capacity(COLORFUL_V2_LEDS);
        if rgb_list.len() >= COLORFUL_V2_LEDS {
            norm.extend_from_slice(&rgb_list[..COLORFUL_V2_LEDS]);
        } else if rgb_list.len() == 1 {
            norm.resize(COLORFUL_V2_LEDS, rgb_list[0]);
        } else {
            norm.extend_from_slice(rgb_list);
            let tail = *rgb_list.last().unwrap();
            norm.resize(COLORFUL_V2_LEDS, tail);
        }

        if let Ok(mut last) = self.last_rgb.lock() {
            if !force {
                if let Some(ref prev) = *last {
                    if *prev == norm {
                        return;
                    }
                    let all_zero = norm.iter().all(|c| *c == [0, 0, 0]);
                    if !all_zero
                        && norm.iter().zip(prev.iter()).all(|(a, b)| {
                            a[0].abs_diff(b[0]) <= 2
                                && a[1].abs_diff(b[1]) <= 2
                                && a[2].abs_diff(b[2]) <= 2
                        })
                    {
                        return;
                    }
                }
            }
            *last = Some(norm.clone());
        }

        let (lock, cv) = &*self.pending;
        if let Ok(mut guard) = lock.lock() {
            *guard = Some(norm);
            cv.notify_one();
        }
    }

    pub fn status_snapshot(&self) -> (String, [u8; 3]) {
        let mode = self
            .last_mode
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| "Direct".to_string());
        let col = self
            .last_rgb
            .lock()
            .ok()
            .and_then(|g| g.as_ref().and_then(|v| v.first().copied()))
            .unwrap_or([0, 0, 0]);
        (mode, col)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nv_i2c_info_size_matches_win64_abi() {
        // Matches Python ctypes.sizeof(_NV_I2C_INFO) on 64-bit Windows (64 bytes)
        assert_eq!(size_of::<NvI2cInfo>(), 64);
    }
}
