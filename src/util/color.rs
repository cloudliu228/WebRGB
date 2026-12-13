/// Parse `#RRGGBB` or `RRGGBB` into `(r, g, b)`.
pub fn hex_to_rgb(hex: &str) -> Option<(u8, u8, u8)> {
    let s = hex.trim().trim_start_matches('#');
    if s.len() != 6 {
        return None;
    }
    let r = u8::from_str_radix(&s[0..2], 16).ok()?;
    let g = u8::from_str_radix(&s[2..4], 16).ok()?;
    let b = u8::from_str_radix(&s[4..6], 16).ok()?;
    Some((r, g, b))
}

pub fn rgb_to_hex(r: u8, g: u8, b: u8) -> String {
    format!("#{:02x}{:02x}{:02x}", r, g, b)
}

/// Proportionally resample `src` LED strip to `target_len` LEDs via linear interpolation.
pub fn resample_strip(src: &[[u8; 3]], target_len: usize) -> Vec<[u8; 3]> {
    if target_len == 0 {
        return Vec::new();
    }
    if src.is_empty() {
        return vec![[0, 0, 0]; target_len];
    }
    if src.len() == 1 {
        return vec![src[0]; target_len];
    }
    if target_len == 1 {
        return vec![src[0]];
    }
    if src.len() == target_len {
        return src.to_vec();
    }
    let last_src = src.len() - 1;
    let last_dst = target_len - 1;
    let mut out = Vec::with_capacity(target_len);
    for i in 0..target_len {
        let pos = (i as f64) * (last_src as f64) / (last_dst as f64);
        let lo = pos.floor() as usize;
        let hi = (lo + 1).min(last_src);
        let t = pos - (lo as f64);
        let a = src[lo];
        let b = src[hi];
        let r = ((a[0] as f64) + ((b[0] as f64) - (a[0] as f64)) * t).round().clamp(0.0, 255.0) as u8;
        let g = ((a[1] as f64) + ((b[1] as f64) - (a[1] as f64)) * t).round().clamp(0.0, 255.0) as u8;
        let bl = ((a[2] as f64) + ((b[2] as f64) - (a[2] as f64)) * t).round().clamp(0.0, 255.0) as u8;
        out.push([r, g, bl]);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_hex() {
        assert_eq!(hex_to_rgb("#ff0066"), Some((255, 0, 102)));
        assert_eq!(rgb_to_hex(255, 0, 102), "#ff0066");
        assert_eq!(hex_to_rgb("bad"), None);
    }

    #[test]
    fn resample_preserves_endpoints_and_ratio() {
        let mut src = vec![[255, 0, 0]; 15];
        src.extend(vec![[0, 0, 255]; 15]);
        let dst8 = resample_strip(&src, 8);
        assert_eq!(dst8.len(), 8);
        assert_eq!(dst8[0], [255, 0, 0]);
        assert_eq!(dst8[7], [0, 0, 255]);
        // First half stays red-dominant, second half stays blue-dominant
        assert!(dst8[3][0] > dst8[3][2]);
        assert!(dst8[4][2] > dst8[4][0]);

        let dst38 = resample_strip(&src, 38);
        assert_eq!(dst38.len(), 38);
        assert_eq!(dst38[0], [255, 0, 0]);
        assert_eq!(dst38[37], [0, 0, 255]);
    }
}
