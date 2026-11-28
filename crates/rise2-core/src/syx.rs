use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use thiserror::Error;

pub const EXPECTED_STOCK_SHA256: &str =
    "ca9416365b6e2a717548f45843b1578dc7639e3788cf96514c0c28f3ee5565cd";
pub const ROLI_MANUF: [u8; 3] = [0x00, 0x21, 0x10];
pub const HEADER_LEN: usize = 128;
pub const PKT_7BIT_MAX: usize = 128;
pub const MAIN_BASE_ADDR: u32 = 0x0801_0000;

#[derive(Debug, Error)]
pub enum SyxError {
    #[error("Expected 0xF0 at byte {offset}, got 0x{byte:02x}")]
    ExpectedF0 { offset: usize, byte: u8 },
    #[error("Unterminated SysEx message starting at byte {offset}")]
    Unterminated { offset: usize },
    #[error("Message {index}: unexpected ROLI header")]
    UnexpectedHeader { index: usize },
    #[error("Message {index}: unexpected command byte 0x{cmd:02x}")]
    UnexpectedCmd { index: usize, cmd: u8 },
    #[error("7-bit payload length {len} is not a multiple of 8")]
    BadPackedLen { len: usize },
    #[error("Non-7-bit byte 0x{byte:02x} in SysEx payload")]
    Non7Bit { byte: u8 },
    #[error("Missing or invalid header field '{field}'")]
    BadHeaderField { field: &'static str },
    #[error("Non-zero trailing zero-padding bytes")]
    NonZeroPadding,
    #[error("Trailing unterminated section without 0x48 marker")]
    TrailingSection,
    #[error("Expected 2 sections (RISE STM32 + RISE SUB), found {0}")]
    BadSectionCount(usize),
    #[error("GRAB compatibility check failed: header ver='{0}' must start with '2.'")]
    IncompatibleVersion(String),
}

#[derive(Debug, Clone)]
pub struct Section {
    pub empty_0x47_count: usize,
    pub end_marker: Vec<u8>,
    pub header_bytes: [u8; HEADER_LEN],
    pub header_fields: BTreeMap<String, String>,
    pub image: Vec<u8>,
}

impl Section {
    pub fn sid(&self) -> &str {
        self.header_fields.get("sid").map(String::as_str).unwrap_or("")
    }

    pub fn aid(&self) -> &str {
        self.header_fields.get("aid").map(String::as_str).unwrap_or("")
    }

    pub fn ver(&self) -> &str {
        self.header_fields.get("ver").map(String::as_str).unwrap_or("")
    }

    pub fn image_sha256(&self) -> String {
        sha256_hex(&self.image)
    }
}

#[derive(Debug, Clone)]
pub struct RiseContainer {
    pub sha256: String,
    pub message_count: usize,
    pub sections: Vec<Section>,
}

impl RiseContainer {
    pub fn is_stock_202(&self) -> bool {
        self.sha256 == EXPECTED_STOCK_SHA256
    }

    pub fn main_section(&self) -> &Section {
        &self.sections[0]
    }

    pub fn sub_section(&self) -> &Section {
        &self.sections[1]
    }

    /// Validate that this container is a valid RISE 2 (MAIN + SUB) image compatible with GRAB.
    pub fn validate_rise2_grab(&self) -> Result<(), SyxError> {
        if self.sections.len() != 2 {
            return Err(SyxError::BadSectionCount(self.sections.len()));
        }
        let s0 = &self.sections[0];
        let s1 = &self.sections[1];
        if s0.sid() != "RISE STM32" || s0.aid() != "1" {
            return Err(SyxError::BadHeaderField { field: "sid/aid (main)" });
        }
        if s1.sid() != "RISE SUB" || s1.aid() != "2" {
            return Err(SyxError::BadHeaderField { field: "sid/aid (sub)" });
        }
        if !s0.ver().starts_with("2.") {
            return Err(SyxError::IncompatibleVersion(s0.ver().to_string()));
        }
        Ok(())
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    let digest = Sha256::digest(data);
    let mut s = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

pub fn split_sysex_messages(data: &[u8]) -> Result<Vec<Vec<u8>>, SyxError> {
    let mut msgs = Vec::new();
    let mut i = 0;
    while i < data.len() {
        if data[i] != 0xF0 {
            return Err(SyxError::ExpectedF0 { offset: i, byte: data[i] });
        }
        let rel_end = data[i + 1..]
            .iter()
            .position(|&b| b == 0xF7)
            .ok_or(SyxError::Unterminated { offset: i })?;
        let end = i + 1 + rel_end;
        msgs.push(data[i..=end].to_vec());
        i = end + 1;
    }
    Ok(msgs)
}

pub fn unpack_7to8_msb(payload: &[u8]) -> Result<Vec<u8>, SyxError> {
    if !payload.len().is_multiple_of(8) {
        return Err(SyxError::BadPackedLen { len: payload.len() });
    }
    let mut out = Vec::with_capacity((payload.len() / 8) * 7);
    for block in payload.chunks_exact(8) {
        let mut val: u64 = 0;
        for &b in block {
            if b & 0x80 != 0 {
                return Err(SyxError::Non7Bit { byte: b });
            }
            val = (val << 7) | u64::from(b);
        }
        let bytes = val.to_be_bytes();
        out.extend_from_slice(&bytes[1..8]);
    }
    Ok(out)
}

pub fn pack_8to7_msb(data: &[u8]) -> Vec<u8> {
    let rem = data.len() % 7;
    let pad = (7 - rem) % 7;
    let mut padded = Vec::with_capacity(data.len() + pad);
    padded.extend_from_slice(data);
    padded.resize(data.len() + pad, 0);

    let mut out = Vec::with_capacity((padded.len() / 7) * 8);
    for chunk in padded.chunks_exact(7) {
        let mut be = [0u8; 8];
        be[1..8].copy_from_slice(chunk);
        let val = u64::from_be_bytes(be);
        for shift in (0..8).rev() {
            out.push(((val >> (shift * 7)) & 0x7F) as u8);
        }
    }
    out
}

fn parse_header(hdr: &[u8; HEADER_LEN]) -> BTreeMap<String, String> {
    let text = String::from_utf8_lossy(hdr);
    let mut map = BTreeMap::new();
    for line in text.lines() {
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim();
            if (2..=4).contains(&key.len()) && key.chars().all(|c| c.is_ascii_alphanumeric()) {
                map.insert(key.to_string(), v.trim().to_string());
            }
        }
    }
    map
}

pub fn decode_container(raw: &[u8]) -> Result<RiseContainer, SyxError> {
    let sha256 = sha256_hex(raw);
    let msgs = split_sysex_messages(raw)?;
    let mut sections = Vec::new();
    let mut cur_payload = Vec::new();
    let mut empty_0x47_count = 0usize;

    for (idx, msg) in msgs.iter().enumerate() {
        if msg.len() < 6 || msg[1..4] != ROLI_MANUF {
            return Err(SyxError::UnexpectedHeader { index: idx });
        }
        let cmd = msg[4];
        let body = &msg[5..msg.len() - 1];
        match cmd {
            0x47 => {
                if body.is_empty() {
                    empty_0x47_count += 1;
                } else {
                    cur_payload.extend_from_slice(body);
                }
            }
            0x48 => {
                let decoded_padded = unpack_7to8_msb(&cur_payload)?;
                if decoded_padded.len() < HEADER_LEN {
                    return Err(SyxError::BadHeaderField { field: "header_len" });
                }
                let mut header_bytes = [0u8; HEADER_LEN];
                header_bytes.copy_from_slice(&decoded_padded[..HEADER_LEN]);
                let header_fields = parse_header(&header_bytes);
                let declared_sz: usize = header_fields
                    .get("sz")
                    .and_then(|s| s.parse().ok())
                    .ok_or(SyxError::BadHeaderField { field: "sz" })?;
                if declared_sz < HEADER_LEN || declared_sz > decoded_padded.len() {
                    return Err(SyxError::BadHeaderField { field: "sz_bounds" });
                }
                if decoded_padded[declared_sz..].iter().any(|&b| b != 0) {
                    return Err(SyxError::NonZeroPadding);
                }
                let image = decoded_padded[HEADER_LEN..declared_sz].to_vec();
                sections.push(Section {
                    empty_0x47_count,
                    end_marker: body.to_vec(),
                    header_bytes,
                    header_fields,
                    image,
                });
                cur_payload.clear();
                empty_0x47_count = 0;
            }
            other => return Err(SyxError::UnexpectedCmd { index: idx, cmd: other }),
        }
    }

    if !cur_payload.is_empty() {
        return Err(SyxError::TrailingSection);
    }

    Ok(RiseContainer {
        sha256,
        message_count: msgs.len(),
        sections,
    })
}

pub fn encode_section(sec: &Section) -> Vec<u8> {
    let mut raw_section = Vec::with_capacity(HEADER_LEN + sec.image.len());
    raw_section.extend_from_slice(&sec.header_bytes);
    raw_section.extend_from_slice(&sec.image);
    let packed = pack_8to7_msb(&raw_section);

    let mut out = Vec::with_capacity(packed.len() + 4096);
    for _ in 0..sec.empty_0x47_count {
        out.push(0xF0);
        out.extend_from_slice(&ROLI_MANUF);
        out.push(0x47);
        out.push(0xF7);
    }
    for chunk in packed.chunks(PKT_7BIT_MAX) {
        out.push(0xF0);
        out.extend_from_slice(&ROLI_MANUF);
        out.push(0x47);
        out.extend_from_slice(chunk);
        out.push(0xF7);
    }
    out.push(0xF0);
    out.extend_from_slice(&ROLI_MANUF);
    out.push(0x48);
    out.extend_from_slice(&sec.end_marker);
    out.push(0xF7);
    out
}

pub fn encode_container(sections: &[Section]) -> Vec<u8> {
    let mut out = Vec::new();
    for sec in sections {
        out.extend_from_slice(&encode_section(sec));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    #[test]
    fn roundtrip_stock_syx_if_present() {
        let p = Path::new("../../RISE+2.0.2.syx");
        if !p.exists() {
            return;
        }
        let raw = std::fs::read(p).unwrap();
        let decoded = decode_container(&raw).unwrap();
        assert!(decoded.is_stock_202());
        decoded.validate_rise2_grab().unwrap();
        assert_eq!(decoded.message_count, 727);
        assert_eq!(decoded.main_section().image.len(), 63_952);
        assert_eq!(decoded.sub_section().image.len(), 16_152);

        let repacked = encode_container(&decoded.sections);
        assert_eq!(repacked, raw);
        assert_eq!(sha256_hex(&repacked), EXPECTED_STOCK_SHA256);
    }
}
