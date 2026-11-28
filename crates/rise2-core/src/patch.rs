use crate::syx::{encode_container, RiseContainer, MAIN_BASE_ADDR};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum PatchError {
    #[error("Patch address 0x{addr:08x} out of range")]
    OutOfRange { addr: u32 },
    #[error("Byte mismatch at 0x{addr:08x} ({desc}): expected {expected}, found {found}")]
    ByteMismatch {
        addr: u32,
        desc: String,
        expected: String,
        found: String,
    },
    #[error("Unsupported parameter value: {0}")]
    UnsupportedValue(String),
}

#[derive(Debug, Clone)]
pub struct BytePatch {
    pub addr: u32,
    pub expected: Vec<u8>,
    pub replacement: Vec<u8>,
    pub desc: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Preset {
    Stock,
    V0Smoketest,
    V1_1,
}

impl Preset {
    pub const ALL: [Preset; 3] = [Preset::V1_1, Preset::V0Smoketest, Preset::Stock];

    pub fn id(self) -> &'static str {
        match self {
            Preset::Stock => "stock",
            Preset::V0Smoketest => "v0-smoketest",
            Preset::V1_1 => "v1.1",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Preset::Stock => "Stock 2.0.2 (Unmodified)",
            Preset::V0Smoketest => "v0 Smoketest (2-byte -8192 fix only)",
            Preset::V1_1 => "v1.1 Recommended (E->D + -8192 + Vel/Press sync)",
        }
    }

    pub fn summary(self) -> &'static str {
        match self {
            Preset::Stock => "Restores unmodified ROLI RISE 2.0.2 firmware.",
            Preset::V0Smoketest => "Only fixes the -8192 pitch-bend divide-by-zero on seam release.",
            Preset::V1_1 => {
                "Fixes -8192 release spike, raises spawn_z & z_offset (64->256), tightens Semitone Legato (1.5->1.125 st), unlocks E splitter, shrinks D ghost radius (4->1), lowers recessed sub (640->320) & gradient slope (500->320)."
            }
        }
    }

    pub fn config(self) -> PatchConfig {
        match self {
            Preset::Stock => PatchConfig::default(),
            Preset::V0Smoketest => PatchConfig {
                fix_8192_div0: true,
                ..PatchConfig::default()
            },
            Preset::V1_1 => PatchConfig {
                fix_8192_div0: true,
                spawn_z_max: Some(256),
                legato_1125: true,
                allow_e_split: true,
                ghost_left_radius: Some(1),
                recessed_sub: Some(320),
                grad_thresh: Some(320),
                max_taxel_gate: Some(1000),
            },
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PatchConfig {
    pub fix_8192_div0: bool,
    pub spawn_z_max: Option<u16>,
    pub legato_1125: bool,
    pub allow_e_split: bool,
    pub ghost_left_radius: Option<u8>,
    pub recessed_sub: Option<u16>,
    pub grad_thresh: Option<u16>,
    pub max_taxel_gate: Option<u16>,
}

fn hex(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

pub fn build_patches(cfg: &PatchConfig) -> Result<Vec<BytePatch>, PatchError> {
    let mut patches = Vec::new();

    if cfg.fix_8192_div0 {
        patches.push(BytePatch {
            addr: 0x0801_831C,
            expected: vec![0x11, 0xE0],
            replacement: vec![0xCD, 0xE7],
            desc: "Fix -8192 divide-by-zero (b 0x080182ba when dx_count == 0)".into(),
        });
    }

    if let Some(z) = cfg.spawn_z_max {
        let (rep_spawn, rep_zoff) = match z {
            192 => (vec![0xB2, 0xF5, 0x40, 0x0F], vec![0xB6, 0xF5, 0x40, 0x0F]),
            256 => (vec![0xB2, 0xF1, 0x80, 0x7F], vec![0xB6, 0xF1, 0x80, 0x7F]),
            320 => (vec![0xB2, 0xF1, 0xA0, 0x7F], vec![0xB6, 0xF1, 0xA0, 0x7F]),
            _ => return Err(PatchError::UnsupportedValue(format!("spawn_z_max={z} (use 192/256/320)"))),
        };
        patches.push(BytePatch {
            addr: 0x0801_8DF6,
            expected: vec![0xB2, 0xF5, 0x80, 0x0F],
            replacement: rep_spawn,
            desc: format!("Raise new-touch contact.z ceiling 64.0 -> {z}.0"),
        });
        patches.push(BytePatch {
            addr: 0x0801_9A44,
            expected: vec![0xB6, 0xF5, 0x80, 0x0F],
            replacement: rep_zoff,
            desc: format!("Sync z_offset subtraction gate 64.0 -> {z}.0"),
        });
    }

    if cfg.legato_1125 {
        patches.push(BytePatch {
            addr: 0x0801_90DC,
            expected: vec![0xB3, 0xF5, 0xC0, 0x3F],
            replacement: vec![0xB3, 0xF5, 0x90, 0x3F],
            desc: "Tighten Semitone Legato merge radius 1.50 st -> 1.125 st".into(),
        });
    }

    if cfg.allow_e_split {
        patches.push(BytePatch {
            addr: 0x0801_5B4E,
            expected: vec![0x40, 0xF2, 0xD6, 0x80],
            replacement: vec![0x00, 0xBF, 0x00, 0xBF],
            desc: "Remove E oct-1 ({9,10}) from width-6 splitter exclusion".into(),
        });
        patches.push(BytePatch {
            addr: 0x0801_5B58,
            expected: vec![0x23, 0xF0, 0x10, 0x04, 0x25, 0x3C],
            replacement: vec![0x4F, 0xEA, 0x03, 0x04, 0x35, 0x3C],
            desc: "Remove E oct-2 ({37,38}) from width-6 exclusion (keep B {53,54})".into(),
        });
    }

    if let Some(r) = cfg.ghost_left_radius {
        if r > 4 {
            return Err(PatchError::UnsupportedValue(format!("ghost_left_radius={r} (use 0..=4)")));
        }
        patches.push(BytePatch {
            addr: 0x0801_6AAA,
            expected: vec![0x04, 0x3B],
            replacement: vec![r, 0x3B],
            desc: format!("Shrink recessed-key left ghost-kill radius 4 -> {r} col(s)"),
        });
    }

    if let Some(sub) = cfg.recessed_sub {
        let (rc, rs, ra) = match sub {
            320 => (vec![0xB1, 0xF1, 0xA0, 0x7F], vec![0xA1, 0xF1, 0xA0, 0x71], vec![0x00, 0xF1, 0xA0, 0x70]),
            256 => (vec![0xB1, 0xF1, 0x80, 0x7F], vec![0xA1, 0xF1, 0x80, 0x71], vec![0x00, 0xF1, 0x80, 0x70]),
            _ => return Err(PatchError::UnsupportedValue(format!("recessed_sub={sub} (use 256/320)"))),
        };
        patches.push(BytePatch {
            addr: 0x0801_561E,
            expected: vec![0xB1, 0xF1, 0x20, 0x7F],
            replacement: rc,
            desc: format!("Recessed-key cmp threshold 640 -> {sub}"),
        });
        patches.push(BytePatch {
            addr: 0x0801_5628,
            expected: vec![0xA1, 0xF1, 0x20, 0x71],
            replacement: rs,
            desc: format!("Recessed-key subtraction 640 -> {sub}"),
        });
        patches.push(BytePatch {
            addr: 0x0801_562C,
            expected: vec![0x00, 0xF1, 0x20, 0x70],
            replacement: ra,
            desc: format!("Recessed-key subtracted_pressure add 640 -> {sub}"),
        });
    }

    if let Some(g) = cfg.grad_thresh {
        let rep = match g {
            320 => vec![0xB1, 0xF1, 0xA0, 0x7F],
            256 => vec![0xB1, 0xF1, 0x80, 0x7F],
            200 => vec![0xB1, 0xF5, 0x48, 0x0F],
            _ => return Err(PatchError::UnsupportedValue(format!("grad_thresh={g} (use 200/256/320)"))),
        };
        patches.push(BytePatch {
            addr: 0x0801_5E1C,
            expected: vec![0xB1, 0xF1, 0xFA, 0x7F],
            replacement: rep,
            desc: format!("Gradient splitter slope threshold 500 -> {g}"),
        });
    }

    if let Some(mt) = cfg.max_taxel_gate {
        let exp = (1500u32 << 16).to_le_bytes().to_vec();
        let rep = (u32::from(mt) << 16).to_le_bytes().to_vec();
        patches.push(BytePatch {
            addr: 0x0801_5DA0,
            expected: exp,
            replacement: rep,
            desc: format!("Width-6 gradient max_taxel gate 1500 -> {mt}"),
        });
    }

    Ok(patches)
}

pub fn apply_patches(main_image: &[u8], patches: &[BytePatch]) -> Result<(Vec<u8>, usize), PatchError> {
    let mut out = main_image.to_vec();
    for p in patches {
        if p.addr < MAIN_BASE_ADDR {
            return Err(PatchError::OutOfRange { addr: p.addr });
        }
        let off = (p.addr - MAIN_BASE_ADDR) as usize;
        if off + p.expected.len() > out.len() {
            return Err(PatchError::OutOfRange { addr: p.addr });
        }
        let actual = &out[off..off + p.expected.len()];
        if actual != p.expected.as_slice() {
            return Err(PatchError::ByteMismatch {
                addr: p.addr,
                desc: p.desc.clone(),
                expected: hex(&p.expected),
                found: hex(actual),
            });
        }
        out[off..off + p.replacement.len()].copy_from_slice(&p.replacement);
    }
    let changed = main_image.iter().zip(&out).filter(|(a, b)| a != b).count();
    Ok((out, changed))
}

/// Build a complete patched .syx byte vector from a decoded stock container.
pub fn build_patched_syx(
    stock: &RiseContainer,
    cfg: &PatchConfig,
) -> Result<(Vec<u8>, Vec<BytePatch>, usize), PatchError> {
    let patches = build_patches(cfg)?;
    let (patched_main, changed_bytes) = apply_patches(&stock.main_section().image, &patches)?;
    let mut sections = stock.sections.clone();
    sections[0].image = patched_main;
    let syx = encode_container(&sections);
    Ok((syx, patches, changed_bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::syx::{decode_container, sha256_hex};
    use std::path::Path;

    #[test]
    fn v1_1_matches_verified_python_sha256() {
        let p = Path::new("../../RISE+2.0.2.syx");
        if !p.exists() {
            return;
        }
        let raw = std::fs::read(p).unwrap();
        let stock = decode_container(&raw).unwrap();
        let (syx, patches, changed) = build_patched_syx(&stock, &Preset::V1_1.config()).unwrap();
        assert_eq!(patches.len(), 12);
        assert_eq!(changed, 22);
        assert_eq!(syx.len(), 96_211);
        assert_eq!(
            sha256_hex(&syx),
            "617f53ff5b16826550765c6853bd9ea1260b535a8609bf789da7a1c9b810581e"
        );
        // Verify round-trip decode & sub untouched
        let rt = decode_container(&syx).unwrap();
        rt.validate_rise2_grab().unwrap();
        assert_eq!(rt.sub_section().image, stock.sub_section().image);
    }
}
