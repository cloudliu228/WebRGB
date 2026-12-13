use crossbeam_channel::{Receiver, RecvTimeoutError, Sender};
use std::ffi::c_void;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use winreg::enums::HKEY_LOCAL_MACHINE;
use winreg::RegKey;

const INVALID_HANDLE_VALUE: isize = -1;
const GENERIC_READ: u32 = 0x8000_0000;
const GENERIC_WRITE: u32 = 0x4000_0000;
const OPEN_EXISTING: u32 = 3;
const PURGE_ALL: u32 = 0x000F;
const SETDTR: u32 = 5;
const CLRRTS: u32 = 4;

#[repr(C)]
struct Dcb {
    dcb_length: u32,
    baud_rate: u32,
    flags: u32,
    w_reserved: u16,
    xon_lim: u16,
    xoff_lim: u16,
    byte_size: u8,
    parity: u8,
    stop_bits: u8,
    xon_char: i8,
    xoff_char: i8,
    error_char: i8,
    eof_char: i8,
    evt_char: i8,
    w_reserved1: u16,
}

#[repr(C)]
struct CommTimeouts {
    read_interval_timeout: u32,
    read_total_timeout_multiplier: u32,
    read_total_timeout_constant: u32,
    write_total_timeout_multiplier: u32,
    write_total_timeout_constant: u32,
}

#[link(name = "kernel32")]
extern "system" {
    fn CreateFileW(
        lp_file_name: *const u16,
        dw_desired_access: u32,
        dw_share_mode: u32,
        lp_security_attributes: *const c_void,
        dw_creation_disposition: u32,
        dw_flags_and_attributes: u32,
        h_template_file: isize,
    ) -> isize;
    fn CloseHandle(h_object: isize) -> i32;
    fn GetCommState(h_file: isize, lp_dcb: *mut Dcb) -> i32;
    fn SetCommState(h_file: isize, lp_dcb: *const Dcb) -> i32;
    fn SetCommTimeouts(h_file: isize, lp_comm_timeouts: *const CommTimeouts) -> i32;
    fn EscapeCommFunction(h_file: isize, dw_func: u32) -> i32;
    fn PurgeComm(h_file: isize, dw_flags: u32) -> i32;
    fn WriteFile(
        h_file: isize,
        lp_buffer: *const u8,
        n_number_of_bytes_to_write: u32,
        lp_number_of_bytes_written: *mut u32,
        lp_overlapped: *mut c_void,
    ) -> i32;
    fn ReadFile(
        h_file: isize,
        lp_buffer: *mut u8,
        n_number_of_bytes_to_read: u32,
        lp_number_of_bytes_read: *mut u32,
        lp_overlapped: *mut c_void,
    ) -> i32;
}

struct SerialPort {
    handle: isize,
}

impl SerialPort {
    fn open(port_name: &str, baud: u32) -> Result<Self, String> {
        let dev_path = format!("\\\\.\\{port_name}");
        let mut wide: Vec<u16> = dev_path.encode_utf16().collect();
        wide.push(0);
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                GENERIC_READ | GENERIC_WRITE,
                0,
                std::ptr::null(),
                OPEN_EXISTING,
                0,
                0,
            )
        };
        if handle == INVALID_HANDLE_VALUE || handle == 0 {
            return Err(format!("CreateFileW({port_name}) failed"));
        }

        let mut port = Self { handle };
        let mut dcb: Dcb = unsafe { std::mem::zeroed() };
        dcb.dcb_length = std::mem::size_of::<Dcb>() as u32;
        if unsafe { GetCommState(handle, &mut dcb) } == 0 {
            return Err("GetCommState failed".into());
        }
        dcb.baud_rate = baud;
        dcb.byte_size = 8;
        dcb.parity = 0; // NOPARITY
        dcb.stop_bits = 0; // ONESTOPBIT
        // fBinary=1 (bit 0), fDtrControl=ENABLE (0x01 << 4 = 0x10), fRtsControl=DISABLE (0)
        dcb.flags = 0x0011;
        if unsafe { SetCommState(handle, &dcb) } == 0 {
            return Err("SetCommState failed".into());
        }

        let timeouts = CommTimeouts {
            read_interval_timeout: u32::MAX, // non-blocking immediate return if no bytes
            read_total_timeout_multiplier: 0,
            read_total_timeout_constant: 0,
            write_total_timeout_multiplier: 0,
            write_total_timeout_constant: 500,
        };
        unsafe {
            SetCommTimeouts(handle, &timeouts);
            EscapeCommFunction(handle, SETDTR);
            EscapeCommFunction(handle, CLRRTS);
            PurgeComm(handle, PURGE_ALL);
        }
        port.drain_rx();
        Ok(port)
    }

    fn write_all(&mut self, data: &[u8]) -> Result<(), String> {
        let mut written: u32 = 0;
        let ok = unsafe {
            WriteFile(
                self.handle,
                data.as_ptr(),
                data.len() as u32,
                &mut written,
                std::ptr::null_mut(),
            )
        };
        if ok == 0 || written as usize != data.len() {
            return Err("WriteFile failed".into());
        }
        Ok(())
    }

    fn drain_rx(&mut self) -> String {
        let mut buf = [0u8; 512];
        let mut out = Vec::new();
        for _ in 0..8 {
            let mut n: u32 = 0;
            let ok = unsafe {
                ReadFile(
                    self.handle,
                    buf.as_mut_ptr(),
                    buf.len() as u32,
                    &mut n,
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 || n == 0 {
                break;
            }
            out.extend_from_slice(&buf[..n as usize]);
        }
        String::from_utf8_lossy(&out).into_owned()
    }
}

impl Drop for SerialPort {
    fn drop(&mut self) {
        if self.handle != INVALID_HANDLE_VALUE && self.handle != 0 {
            unsafe {
                CloseHandle(self.handle);
            }
        }
    }
}

fn find_ch340_ports() -> Vec<String> {
    let mut ports = Vec::new();
    let hklm = RegKey::predef(HKEY_LOCAL_MACHINE);
    let Ok(usb_dir) = hklm.open_subkey(r"SYSTEM\CurrentControlSet\Enum\USB\VID_1A86&PID_7523") else {
        return ports;
    };
    for sub in usb_dir.enum_keys().flatten() {
        if let Ok(inst) = usb_dir.open_subkey(&sub) {
            if let Ok(params) = inst.open_subkey("Device Parameters") {
                if let Ok(port_name) = params.get_value::<String, _>("PortName") {
                    let p = port_name.trim().to_string();
                    if p.starts_with("COM") && !ports.contains(&p) {
                        ports.push(p);
                    }
                }
            }
        }
    }
    ports
}

fn parse_strip_length(resp: &str) -> Option<usize> {
    for line in resp.lines() {
        let l = line.trim();
        if let Some(rest) = l.strip_prefix("rep_length ") {
            if let Ok(n) = rest.trim().parse::<usize>() {
                if (2..=5).contains(&n) {
                    return Some(n);
                }
            }
        } else if let Ok(n) = l.parse::<usize>() {
            if (2..=5).contains(&n) {
                return Some(n);
            }
        }
    }
    None
}

fn handshake_mijia(port_name: &str) -> Result<(SerialPort, usize), String> {
    let mut sp = SerialPort::open(port_name, 230_400)?;
    for cmd in [
        "set_power 1\r\n",
        "set_pc_available 1\r\n",
        "set_usb_dim_time 0\r\n",
        "set_pc_linkage 1\r\n",
    ] {
        sp.write_all(cmd.as_bytes())?;
        thread::sleep(Duration::from_millis(80));
    }
    thread::sleep(Duration::from_millis(120));
    let mut reply = sp.drain_rx();
    if parse_strip_length(&reply).is_none() {
        sp.write_all(b"get_length\r\n")?;
        thread::sleep(Duration::from_millis(150));
        reply.push('\n');
        reply.push_str(&sp.drain_rx());
    }
    let lower = reply.to_ascii_lowercase();
    if !lower.contains("ok") && !lower.contains("rep_pc_available") && !lower.contains("rep_length") {
        return Err(format!("{port_name} did not respond as Mijia strip"));
    }
    let len_units = parse_strip_length(&reply).unwrap_or(2);
    Ok((sp, len_units))
}

#[derive(Clone, PartialEq, Eq)]
enum StripCmd {
    Solid { rgb: [u8; 3], is_off: bool },
    Strip { segs: Vec<[u8; 3]> },
}

pub struct MijiaStripDevice {
    pub name: String,
    pub port_name: String,
    pub led_count: usize,
    tx: Sender<StripCmd>,
    status: Mutex<(String, [u8; 3])>,
}

impl MijiaStripDevice {
    pub fn probe() -> Option<Arc<Self>> {
        let ports = find_ch340_ports();
        if ports.is_empty() {
            return None;
        }
        for port_name in ports {
            match handshake_mijia(&port_name) {
                Ok((sp, len_units)) => {
                    let led_count = len_units * 10;
                    let (tx, rx) = crossbeam_channel::unbounded::<StripCmd>();
                    let p_clone = port_name.clone();
                    thread::Builder::new()
                        .name("mijia-strip-tx".into())
                        .spawn(move || sender_loop(rx, p_clone, sp, len_units))
                        .ok();
                    tracing::info!(
                        "Detected Mijia Ambient Light Strip on {port_name} ({len_units}m / {led_count} LEDs)"
                    );
                    return Some(Arc::new(Self {
                        name: format!("Mijia Light Strip ({port_name})"),
                        port_name,
                        led_count,
                        tx,
                        status: Mutex::new(("Off".to_string(), [0, 0, 0])),
                    }));
                }
                Err(e) => {
                    tracing::debug!("Mijia strip probe on {port_name} skipped: {e}");
                }
            }
        }
        None
    }

    pub fn set_solid(&self, rgb: [u8; 3], is_off: bool) {
        let target = if is_off { [0, 0, 0] } else { rgb };
        if let Ok(mut st) = self.status.lock() {
            *st = (if is_off { "Off" } else { "Direct" }.to_string(), target);
        }
        let _ = self.tx.send(StripCmd::Solid { rgb: target, is_off });
    }

    pub fn set_strip(&self, strip: &[[u8; 3]]) {
        if strip.is_empty() {
            return;
        }
        // Resample strip into 10 logical segments for ARGB addressable control
        let mut segs = Vec::with_capacity(10);
        let n = strip.len();
        for i in 0..10 {
            let idx = (i * n) / 10;
            segs.push(strip[idx.min(n - 1)]);
        }
        if let Ok(mut st) = self.status.lock() {
            *st = ("Direct".to_string(), segs[0]);
        }
        let _ = self.tx.send(StripCmd::Strip { segs });
    }

    pub fn status_snapshot(&self) -> (String, [u8; 3]) {
        self.status
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| ("Off".to_string(), [0, 0, 0]))
    }
}

fn format_frame(frame_id: u16, cmd: &StripCmd, len_units: usize) -> String {
    match cmd {
        StripCmd::Solid { rgb, is_off } => {
            let total = len_units * 10;
            let [r, g, b] = if *is_off { [0, 0, 0] } else { *rgb };
            format!("set_rgb_pc {frame_id:04x} 00 64 {r:02x}{g:02x}{b:02x} {total:x}\r\n")
        }
        StripCmd::Strip { segs } => {
            let mut out = format!("set_rgb_pc {frame_id:04x} 00 64");
            for c in segs.iter().take(10) {
                out.push_str(&format!(" {:02x}{:02x}{:02x} {:x}", c[0], c[1], c[2], len_units));
            }
            out.push_str("\r\n");
            out
        }
    }
}

fn sender_loop(
    rx: Receiver<StripCmd>,
    port_name: String,
    initial_port: SerialPort,
    mut len_units: usize,
) {
    let mut port: Option<SerialPort> = Some(initial_port);
    let mut frame_id: u16 = 1;
    let mut last_cmd: Option<StripCmd> = None;
    let mut last_sent = Instant::now() - Duration::from_secs(10);

    loop {
        let next_cmd = match rx.recv_timeout(Duration::from_secs(10)) {
            Ok(mut c) => {
                while let Ok(newer) = rx.try_recv() {
                    c = newer;
                }
                c
            }
            Err(RecvTimeoutError::Timeout) => continue,
            Err(RecvTimeoutError::Disconnected) => break,
        };

        if last_cmd.as_ref() == Some(&next_cmd) && last_sent.elapsed() < Duration::from_secs(5) {
            continue;
        }

        // Firmware safety: enforce >= 50ms interval between set_rgb_pc frames
        let since = last_sent.elapsed();
        if since < Duration::from_millis(50) {
            thread::sleep(Duration::from_millis(50) - since);
        }

        if port.is_none() {
            match handshake_mijia(&port_name) {
                Ok((sp, lu)) => {
                    port = Some(sp);
                    len_units = lu;
                }
                Err(_) => {
                    thread::sleep(Duration::from_millis(500));
                    continue;
                }
            }
        }

        let frame = format_frame(frame_id, &next_cmd, len_units);
        frame_id = frame_id.wrapping_add(1).max(1);

        if let Some(ref mut sp) = port {
            sp.drain_rx();
            if sp.write_all(frame.as_bytes()).is_err() {
                port = None;
                continue;
            }
        }
        last_cmd = Some(next_cmd);
        last_sent = Instant::now();
    }
}
