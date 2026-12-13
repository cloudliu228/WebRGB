use base64::Engine;
use image::{ImageBuffer, Luma};
use qrcode::QrCode;
use std::io::Cursor;
use std::net::Ipv4Addr;
use windows::Win32::Foundation::ERROR_BUFFER_OVERFLOW;
use windows::Win32::NetworkManagement::IpHelper::{
    GetAdaptersAddresses, GAA_FLAG_INCLUDE_PREFIX, IP_ADAPTER_ADDRESSES_LH,
};
use windows::Win32::Networking::WinSock::{AF_INET, SOCKADDR_IN};

fn score_ip(ip: Ipv4Addr) -> i32 {
    let o = ip.octets();
    if o[0] == 127 || (o[0] == 169 && o[1] == 254) {
        return -1;
    }
    // Exclude proxy fake-ip range 198.18.0.0/15
    if o[0] == 198 && (o[1] == 18 || o[1] == 19) {
        return -1;
    }
    if o[0] == 192 && o[1] == 168 {
        return 300;
    }
    if o[0] == 10 {
        return 200;
    }
    if o[0] == 172 && (16..=31).contains(&o[1]) {
        return 100;
    }
    10
}

pub fn lan_ips() -> (Vec<String>, Option<String>) {
    let mut scored: Vec<(i32, String)> = Vec::new();
    unsafe {
        let mut size: u32 = 16384;
        let mut buf = vec![0u8; size as usize];
        let mut ret = GetAdaptersAddresses(
            AF_INET.0 as u32,
            GAA_FLAG_INCLUDE_PREFIX,
            None,
            Some(buf.as_mut_ptr() as *mut IP_ADAPTER_ADDRESSES_LH),
            &mut size,
        );
        if ret == ERROR_BUFFER_OVERFLOW.0 {
            buf.resize(size as usize, 0);
            ret = GetAdaptersAddresses(
                AF_INET.0 as u32,
                GAA_FLAG_INCLUDE_PREFIX,
                None,
                Some(buf.as_mut_ptr() as *mut IP_ADAPTER_ADDRESSES_LH),
                &mut size,
            );
        }
        if ret == 0 && !buf.is_empty() {
            let mut cur = buf.as_ptr() as *const IP_ADAPTER_ADDRESSES_LH;
            while !cur.is_null() {
                let adapter = &*cur;
                let mut ua = adapter.FirstUnicastAddress;
                while !ua.is_null() {
                    let addr = &*ua;
                    let sa = addr.Address.lpSockaddr;
                    if !sa.is_null() && (*sa).sa_family == AF_INET {
                        let sin = &*(sa as *const SOCKADDR_IN);
                        let raw = u32::from_be(sin.sin_addr.S_un.S_addr);
                        let ip = Ipv4Addr::from(raw);
                        let sc = score_ip(ip);
                        if sc >= 0 {
                            let s = ip.to_string();
                            if !scored.iter().any(|(_, existing)| existing == &s) {
                                scored.push((sc, s));
                            }
                        }
                    }
                    ua = addr.Next;
                }
                cur = adapter.Next;
            }
        }
    }

    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    let ips: Vec<String> = scored.into_iter().map(|(_, ip)| ip).collect();
    let primary = ips.first().cloned();
    (ips, primary)
}

pub fn qr_png_base64(url: &str) -> Result<String, String> {
    let code = QrCode::new(url.as_bytes()).map_err(|e| format!("QR encode error: {e}"))?;
    let matrix = code.to_colors();
    let width = code.width();
    let border = 4usize;
    let scale = 6usize;
    let img_dim = ((width + border * 2) * scale) as u32;

    let mut img: ImageBuffer<Luma<u8>, Vec<u8>> = ImageBuffer::from_pixel(img_dim, img_dim, Luma([255u8]));
    for y in 0..width {
        for x in 0..width {
            if matches!(matrix[y * width + x], qrcode::Color::Dark) {
                let px0 = (x + border) * scale;
                let py0 = (y + border) * scale;
                for dy in 0..scale {
                    for dx in 0..scale {
                        img.put_pixel((px0 + dx) as u32, (py0 + dy) as u32, Luma([0u8]));
                    }
                }
            }
        }
    }

    let mut png_bytes = Cursor::new(Vec::new());
    image::DynamicImage::ImageLuma8(img)
        .write_to(&mut png_bytes, image::ImageFormat::Png)
        .map_err(|e| format!("PNG encode error: {e}"))?;
    Ok(base64::engine::general_purpose::STANDARD.encode(png_bytes.into_inner()))
}
