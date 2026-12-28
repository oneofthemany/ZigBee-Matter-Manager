//! The box's colour messages ("HueStream", version 2) as x, y and brightness.

const HEADER: usize = 52;
const CHANNEL: usize = 7;

/// (channel, brightness 0-1, x, y)
pub type Zone = (u8, f64, f64, f64);

/// The strip's own primaries (gamut C) as columns to XYZ, white at D65: full blue
/// in is the bluest the strip can show.
const RED: (f64, f64) = (0.6915, 0.3083);
const GREEN: (f64, f64) = (0.17, 0.7);
const BLUE: (f64, f64) = (0.1532, 0.0475);
const WHITE: (f64, f64) = (0.3127, 0.329);

/// The colour space byte and each channel's colour; None when it isn't a colour message.
pub fn parse(d: &[u8]) -> Option<(u8, Vec<Zone>)> {
    if d.len() < HEADER || (d.len() - HEADER) % CHANNEL != 0 || &d[..9] != b"HueStream" || d[9] != 2 {
        return None;
    }
    let space = d[14];
    let zones = d[HEADER..].chunks_exact(CHANNEL).map(|c| {
        let v = |i: usize| f64::from(u16::from_be_bytes([c[i], c[i + 1]])) / 65535.0;
        let (a, b, e) = (v(1), v(3), v(5));
        let (level, x, y) = if space == 1 { (e, a, b) } else { from_rgb(a, b, e) };
        (c[0], level, x, y)
    });
    Some((space, zones.collect()))
}

fn xyz((x, y): (f64, f64)) -> [f64; 3] {
    [x / y, 1.0, (1.0 - x - y) / y]
}

fn det(a: [f64; 3], b: [f64; 3], c: [f64; 3]) -> f64 {
    a[0] * (b[1] * c[2] - b[2] * c[1]) - b[0] * (a[1] * c[2] - a[2] * c[1]) + c[0] * (a[1] * b[2] - a[2] * b[1])
}

fn from_rgb(r: f64, g: f64, b: f64) -> (f64, f64, f64) {
    let linear = |v: f64| if v <= 0.04045 { v / 12.92 } else { ((v + 0.055) / 1.055).powf(2.4) };
    let (r, g, b) = (linear(r), linear(g), linear(b));
    let level = r.max(g).max(b);
    if level <= 0.0 {
        return (0.0, WHITE.0, WHITE.1);
    }
    // How much of each primary makes white, by Cramer's rule.
    let (pr, pg, pb, w) = (xyz(RED), xyz(GREEN), xyz(BLUE), xyz(WHITE));
    let all = det(pr, pg, pb);
    let (r, g, b) = (r * det(w, pg, pb) / all, g * det(pr, w, pb) / all, b * det(pr, pg, w) / all);
    let sum = |i: usize| r * pr[i] + g * pg[i] + b * pb[i];
    let (x, y, z) = (sum(0), sum(1), sum(2));
    (level, x / (x + y + z), y / (x + y + z))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn message(space: u8, channels: &[(u8, [u16; 3])]) -> Vec<u8> {
        let mut d = b"HueStream".to_vec();
        d.extend([2, 0, 7, 0, 0, space, 0]);
        d.extend([b'a'; 36]);
        for (id, v) in channels {
            d.push(*id);
            v.iter().for_each(|x| d.extend(x.to_be_bytes()));
        }
        d
    }

    fn near(got: Zone, want: Zone) {
        assert!(got.0 == want.0 && [(got.1, want.1), (got.2, want.2), (got.3, want.3)].iter().all(|(a, b)| (a - b).abs() < 0.002), "{got:?} {want:?}");
    }

    #[test]
    fn full_colours_are_the_strips_own_corners() {
        let (space, z) = parse(&message(0, &[(0, [65535, 0, 0]), (3, [0, 65535, 0]), (6, [0, 0, 65535]), (1, [65535; 3]), (2, [0; 3])])).unwrap();
        assert_eq!(space, 0);
        near(z[0], (0, 1.0, RED.0, RED.1));
        near(z[1], (3, 1.0, GREEN.0, GREEN.1));
        near(z[2], (6, 1.0, BLUE.0, BLUE.1));
        near(z[3], (1, 1.0, WHITE.0, WHITE.1));
        near(z[4], (2, 0.0, WHITE.0, WHITE.1));
    }

    #[test]
    fn xy_passes_through() {
        let (_, z) = parse(&message(1, &[(4, [32768, 16384, 65535])])).unwrap();
        near(z[0], (4, 1.0, 0.5, 0.25));
    }

    #[test]
    fn anything_else_is_refused() {
        let good = message(0, &[(0, [1, 2, 3])]);
        assert!(parse(&good[..good.len() - 1]).is_none());
        assert!(parse(b"HueStream").is_none());
        let mut old = good;
        old[9] = 1;
        assert!(parse(&old).is_none());
    }
}
