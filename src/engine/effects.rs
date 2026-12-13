/// Convert HSV (h: 0.0..1.0, s: 0.0..1.0, v: 0.0..1.0) to RGB `[u8; 3]`.
pub fn hsv_to_rgb(h: f64, s: f64, v: f64) -> [u8; 3] {
    let h = h.rem_euclid(1.0);
    let s = s.clamp(0.0, 1.0);
    let v = v.clamp(0.0, 1.0);
    let i = (h * 6.0).floor() as i32;
    let f = h * 6.0 - (i as f64);
    let p = v * (1.0 - s);
    let q = v * (1.0 - f * s);
    let t = v * (1.0 - (1.0 - f) * s);
    let (r, g, b) = match i.rem_euclid(6) {
        0 => (v, t, p),
        1 => (q, v, p),
        2 => (p, v, t),
        3 => (p, q, v),
        4 => (t, p, v),
        _ => (v, p, q),
    };
    [
        (r * 255.0).round() as u8,
        (g * 255.0).round() as u8,
        (b * 255.0).round() as u8,
    ]
}

/// Linearly interpolate between `c1` and `c2` with `t` in `0.0..=1.0`.
pub fn lerp_rgb(c1: [u8; 3], c2: [u8; 3], t: f64) -> [u8; 3] {
    let t = t.clamp(0.0, 1.0);
    [
        ((c1[0] as f64) + ((c2[0] as f64) - (c1[0] as f64)) * t).round() as u8,
        ((c1[1] as f64) + ((c2[1] as f64) - (c1[1] as f64)) * t).round() as u8,
        ((c1[2] as f64) + ((c2[2] as f64) - (c1[2] as f64)) * t).round() as u8,
    ]
}

/// Scale an RGB color by brightness factor `0.0..=1.0`.
pub fn scale_rgb(c: [u8; 3], factor: f64) -> [u8; 3] {
    let f = factor.clamp(0.0, 1.0);
    [
        ((c[0] as f64) * f).round() as u8,
        ((c[1] as f64) * f).round() as u8,
        ((c[2] as f64) * f).round() as u8,
    ]
}

/// Build a `count`-LED rainbow gradient shifted by phase `0.0..1.0`.
pub fn rainbow_strip(phase: f64, count: usize) -> Vec<[u8; 3]> {
    let n = count.max(1);
    (0..n)
        .map(|i| hsv_to_rgb(phase + (i as f64) / (n as f64), 1.0, 1.0))
        .collect()
}

/// Build a `count`-LED Light Flow spatial wave between `c1` and `c2` with optional gloss highlight.
pub fn light_flow_colors(
    count: usize,
    phase: f64,
    c1: [u8; 3],
    c2: [u8; 3],
    gloss: bool,
) -> Vec<[u8; 3]> {
    let n = count.max(1);
    let offset = phase.rem_euclid(1.0);
    let mut out = Vec::with_capacity(n);
    for i in 0..n {
        let pos = (i as f64) / (n as f64);
        let k = ((std::f64::consts::TAU * (pos - offset)).cos() + 1.0) * 0.5;
        let mut col = lerp_rgb(c1, c2, k);
        if gloss {
            let mut d = (pos - offset).abs();
            d = d.min(1.0 - d);
            let w = (-(d * d) / (2.0 * 0.10 * 0.10)).exp();
            let boost = 1.0 + w * 0.55;
            col = [
                ((col[0] as f64) * boost).min(255.0).round() as u8,
                ((col[1] as f64) * boost).min(255.0).round() as u8,
                ((col[2] as f64) * boost).min(255.0).round() as u8,
            ];
        }
        out.push(col);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_hsv_and_lerp() {
        assert_eq!(hsv_to_rgb(0.0, 1.0, 1.0), [255, 0, 0]);
        assert_eq!(hsv_to_rgb(1.0 / 3.0, 1.0, 1.0), [0, 255, 0]);
        assert_eq!(lerp_rgb([0, 0, 0], [100, 200, 50], 0.5), [50, 100, 25]);
    }

    #[test]
    fn test_light_flow_has_spatial_gradient() {
        let cols = light_flow_colors(10, 0.0, [255, 0, 0], [0, 0, 255], true);
        assert_eq!(cols.len(), 10);
        assert_ne!(cols[0], cols[5]);
    }
}
