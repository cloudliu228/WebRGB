use crate::engine::effects::hsv_to_rgb;
use std::mem::size_of;
use windows::core::Interface;
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D,
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE,
    D3D11_MAP_READ, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::Common::DXGI_FORMAT_B8G8R8A8_UNORM;
use windows::Win32::Graphics::Dxgi::{
    IDXGIDevice, IDXGIOutput1, IDXGIOutputDuplication, IDXGIResource, DXGI_ERROR_ACCESS_LOST,
    DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO,
};
use windows::Win32::Graphics::Gdi::{
    BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject, GetDC, GetDIBits,
    GetDeviceCaps, ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS,
    HORZRES, SRCCOPY, VERTRES,
};

pub struct ScreenCapturer {
    dxgi: Option<DxgiState>,
}

struct DxgiState {
    device: ID3D11Device,
    ctx: ID3D11DeviceContext,
    dupl: IDXGIOutputDuplication,
    staging: Option<(ID3D11Texture2D, u32, u32)>,
}

impl ScreenCapturer {
    pub fn new() -> Self {
        Self {
            dxgi: init_dxgi().ok(),
        }
    }

    pub fn capture_dominant_rgb(&mut self) -> Option<[u8; 3]> {
        let mut samples = Vec::with_capacity(160 * 90);
        if let Some(ref mut d) = self.dxgi {
            match capture_dxgi_samples(d, &mut samples) {
                Ok(true) => {
                    if !samples.is_empty() {
                        return dominant_color_from_samples(&samples);
                    }
                }
                Ok(false) => {
                    // Timeout (no screen change) -> return None so previous color stays
                    return None;
                }
                Err(lost) => {
                    if lost {
                        self.dxgi = init_dxgi().ok();
                    }
                    samples.clear();
                }
            }
        } else {
            self.dxgi = init_dxgi().ok();
        }

        if capture_gdi_samples(&mut samples) && !samples.is_empty() {
            return dominant_color_from_samples(&samples);
        }
        None
    }
}

fn init_dxgi() -> Result<DxgiState, ()> {
    unsafe {
        let mut device: Option<ID3D11Device> = None;
        let mut ctx: Option<ID3D11DeviceContext> = None;
        D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut ctx),
        )
        .map_err(|_| ())?;
        let device = device.ok_or(())?;
        let ctx = ctx.ok_or(())?;

        let dxgi_dev: IDXGIDevice = device.cast().map_err(|_| ())?;
        let adapter = dxgi_dev.GetAdapter().map_err(|_| ())?;
        let output = adapter.EnumOutputs(0).map_err(|_| ())?;
        let output1: IDXGIOutput1 = output.cast().map_err(|_| ())?;
        let dupl = output1.DuplicateOutput(&device).map_err(|_| ())?;

        Ok(DxgiState {
            device,
            ctx,
            dupl,
            staging: None,
        })
    }
}

fn capture_dxgi_samples(d: &mut DxgiState, out: &mut Vec<[u8; 3]>) -> Result<bool, bool> {
    unsafe {
        let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
        let mut res: Option<IDXGIResource> = None;
        if let Err(e) = d.dupl.AcquireNextFrame(50, &mut frame_info, &mut res) {
            if e.code() == DXGI_ERROR_WAIT_TIMEOUT {
                return Ok(false);
            }
            return Err(e.code() == DXGI_ERROR_ACCESS_LOST);
        }

        let result = (|| -> Result<bool, bool> {
            let res = res.ok_or(false)?;
            let tex: ID3D11Texture2D = res.cast().map_err(|_| false)?;
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            tex.GetDesc(&mut desc);
            if desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM {
                // E.g. HDR R16G16B16A16_FLOAT -> let GDI fallback handle tone-mapped desktop
                return Err(false);
            }

            let need_new = match d.staging {
                Some((_, w, h)) => w != desc.Width || h != desc.Height,
                None => true,
            };
            if need_new {
                let mut sdesc = desc;
                sdesc.Usage = D3D11_USAGE_STAGING;
                sdesc.BindFlags = 0;
                sdesc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
                sdesc.MiscFlags = 0;
                let mut stg: Option<ID3D11Texture2D> = None;
                d.device
                    .CreateTexture2D(&sdesc, None, Some(&mut stg))
                    .map_err(|_| false)?;
                d.staging = stg.map(|t| (t, desc.Width, desc.Height));
            }

            let Some((ref stg, w, h)) = d.staging else {
                return Err(false);
            };
            d.ctx.CopyResource(stg, &tex);

            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            d.ctx
                .Map(stg, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(|_| false)?;

            let step_x = (w / 160).max(1) as usize;
            let step_y = (h / 90).max(1) as usize;
            let pitch = mapped.RowPitch as usize;
            let base = mapped.pData as *const u8;

            for y in (0..h as usize).step_by(step_y) {
                let row = base.add(y * pitch);
                for x in (0..w as usize).step_by(step_x) {
                    let px = row.add(x * 4);
                    let b = *px;
                    let g = *px.add(1);
                    let r = *px.add(2);
                    out.push([r, g, b]);
                }
            }

            d.ctx.Unmap(stg, 0);
            Ok(true)
        })();

        let _ = d.dupl.ReleaseFrame();
        result
    }
}

fn capture_gdi_samples(out: &mut Vec<[u8; 3]>) -> bool {
    unsafe {
        let hdc_screen = GetDC(None);
        if hdc_screen.0.is_null() {
            return false;
        }
        let w = GetDeviceCaps(hdc_screen, HORZRES);
        let h = GetDeviceCaps(hdc_screen, VERTRES);
        if w <= 0 || h <= 0 {
            let _ = ReleaseDC(None, hdc_screen);
            return false;
        }

        let hdc_mem = CreateCompatibleDC(hdc_screen);
        let hbm = CreateCompatibleBitmap(hdc_screen, w, h);
        let old = SelectObject(hdc_mem, hbm);
        let ok_blt = BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, 0, 0, SRCCOPY).is_ok();

        let mut ok_bits = false;
        if ok_blt {
            let mut bmi = BITMAPINFO::default();
            bmi.bmiHeader = BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // top-down
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            };
            let mut buf = vec![0u8; (w * h * 4) as usize];
            let rows = GetDIBits(
                hdc_mem,
                hbm,
                0,
                h as u32,
                Some(buf.as_mut_ptr() as *mut _),
                &mut bmi,
                DIB_RGB_COLORS,
            );
            if rows > 0 {
                ok_bits = true;
                let step_x = (w / 160).max(1) as usize;
                let step_y = (h / 90).max(1) as usize;
                let uw = w as usize;
                let uh = h as usize;
                for y in (0..uh).step_by(step_y) {
                    for x in (0..uw).step_by(step_x) {
                        let idx = (y * uw + x) * 4;
                        out.push([buf[idx + 2], buf[idx + 1], buf[idx]]);
                    }
                }
            }
        }

        let _ = SelectObject(hdc_mem, old);
        let _ = DeleteObject(hbm);
        let _ = DeleteDC(hdc_mem);
        let _ = ReleaseDC(None, hdc_screen);
        ok_bits
    }
}

pub fn dominant_color_from_samples(samples: &[[u8; 3]]) -> Option<[u8; 3]> {
    let mut bins = [0.0f64; 90];
    let mut valid_hsv: Vec<(f64, f64, f64)> = Vec::new();
    let mut sum_v = 0.0f64;

    for &[r, g, b] in samples {
        let rf = r as f64 / 255.0;
        let gf = g as f64 / 255.0;
        let bf = b as f64 / 255.0;
        let max = rf.max(gf).max(bf);
        let min = rf.min(gf).min(bf);
        let delta = max - min;
        let v = max;
        let s = if max < 1e-6 { 0.0 } else { delta / max };
        if s < 0.16 || v < 0.16 {
            continue;
        }
        let h_deg = if delta < 1e-6 {
            0.0
        } else if (max - rf).abs() < 1e-6 {
            60.0 * ((gf - bf) / delta).rem_euclid(6.0)
        } else if (max - gf).abs() < 1e-6 {
            60.0 * ((bf - rf) / delta + 2.0)
        } else {
            60.0 * ((rf - gf) / delta + 4.0)
        };
        let bin = ((h_deg / 4.0).floor() as usize).min(89);
        bins[bin] += s;
        valid_hsv.push((h_deg, s, v));
        sum_v += v;
    }

    if valid_hsv.is_empty() {
        return None;
    }

    let (best_bin, _) = bins
        .iter()
        .enumerate()
        .max_by(|a, b| a.1.partial_cmp(b.1).unwrap_or(std::cmp::Ordering::Equal))?;
    let center_deg = (best_bin as f64) * 4.0 + 2.0;

    let mut sin_sum = 0.0f64;
    let mut cos_sum = 0.0f64;
    let mut w_sum = 0.0f64;
    for &(h_deg, s, _v) in &valid_hsv {
        let diff = (h_deg - center_deg + 180.0).rem_euclid(360.0) - 180.0;
        if diff.abs() <= 6.0 {
            let rad = h_deg.to_radians();
            sin_sum += rad.sin() * s;
            cos_sum += rad.cos() * s;
            w_sum += s;
        }
    }

    let final_deg = if w_sum > 0.0 {
        sin_sum.atan2(cos_sum).to_degrees().rem_euclid(360.0)
    } else {
        center_deg
    };
    let avg_v = (sum_v / valid_hsv.len() as f64).max(0.50).min(1.0);
    Some(hsv_to_rgb(final_deg / 360.0, 1.0, avg_v))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_dominant_blue() {
        let mut samples = vec![[20, 20, 20]; 50];
        samples.extend(vec![[10, 40, 240]; 100]);
        let col = dominant_color_from_samples(&samples).unwrap();
        assert!(col[2] > 200 && col[0] < 80);
    }
}
