use crate::syx::{decode_container, split_sysex_messages, ROLI_MANUF};
use midir::{Ignore, MidiInput, MidiOutput};
use std::sync::mpsc;
use std::time::{Duration, Instant};
use thiserror::Error;

pub const ACK_MSG: [u8; 6] = [0xF0, 0x00, 0x21, 0x10, 0x79, 0xF7];
pub const IDENTIFY_REQ: [u8; 7] = [0xF0, 0x00, 0x21, 0x10, 0x78, 0x3F, 0xF7];

#[derive(Debug, Error)]
pub enum MidiError {
    #[error("MIDI init failed: {0}")]
    Init(String),
    #[error("No matching Seaboard RISE MIDI port found")]
    NoDevice,
    #[error("Device is in App mode ({0}), not Bootloader mode. Power off, hold Octave (-) and (+), and power ON.")]
    NotInBootloader(String),
    #[error("Timed out waiting for 0x79 ACK at message {msg}/{total}")]
    AckTimeout { msg: usize, total: usize },
    #[error("MIDI send error: {0}")]
    Send(String),
    #[error("Invalid firmware image: {0}")]
    InvalidSyx(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DeviceMode {
    Disconnected,
    AppMode { port_name: String },
    BootloaderMode { port_name: String },
}

#[derive(Debug, Clone)]
pub struct IdentifyInfo {
    pub model: String,
    pub main_fw: String,
    pub sub_fw: String,
    pub ble_fw: String,
    pub battery: u8,
    pub mpe: bool,
    pub pb_range: u8,
    pub glide: u8,
    pub slide: u8,
    pub press: u8,
    pub strike: u8,
    pub semitone_legato: bool,
}

#[derive(Debug, Clone)]
pub struct FlashProgress {
    pub sent: usize,
    pub total: usize,
    pub acks: usize,
    pub last_page: Option<u8>,
    pub stage: String,
}

fn is_rise_port_name(name: &str) -> bool {
    let l = name.to_ascii_lowercase();
    l.contains("rise") || (l.contains("seaboard") && !l.contains("block"))
}

/// On Linux, checks sysfs for exact ROLI USB PID (0200 = bootloader, 0210 = app).
fn linux_usb_bootloader_hint() -> Option<bool> {
    #[cfg(target_os = "linux")]
    {
        let root = std::path::Path::new("/sys/bus/usb/devices");
        let entries = std::fs::read_dir(root).ok()?;
        let mut saw_app = false;
        for ent in entries.flatten() {
            let p = ent.path();
            let vid = std::fs::read_to_string(p.join("idVendor")).ok();
            let pid = std::fs::read_to_string(p.join("idProduct")).ok();
            if let (Some(v), Some(pd)) = (vid, pid) {
                if v.trim().eq_ignore_ascii_case("2af4") {
                    if pd.trim().eq_ignore_ascii_case("0200") {
                        return Some(true);
                    }
                    if pd.trim().eq_ignore_ascii_case("0210") {
                        saw_app = true;
                    }
                }
            }
        }
        if saw_app {
            return Some(false);
        }
    }
    None
}

pub fn detect_device() -> Result<DeviceMode, MidiError> {
    let midi_out = MidiOutput::new("rise2-detect").map_err(|e| MidiError::Init(e.to_string()))?;
    let mut found: Option<String> = None;
    for port in midi_out.ports() {
        if let Ok(name) = midi_out.port_name(&port) {
            if is_rise_port_name(&name) {
                found = Some(name);
                break;
            }
        }
    }
    let Some(name) = found else {
        return Ok(DeviceMode::Disconnected);
    };

    if let Some(is_bl) = linux_usb_bootloader_hint() {
        return Ok(if is_bl {
            DeviceMode::BootloaderMode { port_name: name }
        } else {
            DeviceMode::AppMode { port_name: name }
        });
    }

    // Cross-platform heuristic (macOS/Windows):
    // Running RISE 2 enumerates as "Seaboard RISE 2"; bootloader enumerates as "Seaboard RISE".
    let lower = name.to_ascii_lowercase();
    if lower.contains("rise 2") || lower.contains("rise2") {
        Ok(DeviceMode::AppMode { port_name: name })
    } else {
        Ok(DeviceMode::BootloaderMode { port_name: name })
    }
}

fn ascii_field(buf: &[u8], off: usize, len: usize) -> String {
    let slice = &buf[off..(off + len).min(buf.len())];
    let end = slice.iter().position(|&b| b == 0).unwrap_or(slice.len());
    String::from_utf8_lossy(&slice[..end]).to_string()
}

pub fn query_identify() -> Result<IdentifyInfo, MidiError> {
    let mut midi_in = MidiInput::new("rise2-id-in").map_err(|e| MidiError::Init(e.to_string()))?;
    midi_in.ignore(Ignore::None);
    let midi_out = MidiOutput::new("rise2-id-out").map_err(|e| MidiError::Init(e.to_string()))?;

    let in_port = midi_in
        .ports()
        .into_iter()
        .find(|p| midi_in.port_name(p).map(|n| is_rise_port_name(&n)).unwrap_or(false))
        .ok_or(MidiError::NoDevice)?;
    let out_port = midi_out
        .ports()
        .into_iter()
        .find(|p| midi_out.port_name(p).map(|n| is_rise_port_name(&n)).unwrap_or(false))
        .ok_or(MidiError::NoDevice)?;

    let (tx, rx) = mpsc::channel::<Vec<u8>>();
    let _in_conn = midi_in
        .connect(
            &in_port,
            "rise2-id",
            move |_ts, msg, _| {
                let _ = tx.send(msg.to_vec());
            },
            (),
        )
        .map_err(|e| MidiError::Init(e.to_string()))?;
    let mut out_conn = midi_out
        .connect(&out_port, "rise2-id")
        .map_err(|e| MidiError::Init(e.to_string()))?;

    for _attempt in 0..2 {
        out_conn
            .send(&IDENTIFY_REQ)
            .map_err(|e| MidiError::Send(e.to_string()))?;
        let deadline = Instant::now() + Duration::from_millis(900);
        while Instant::now() < deadline {
            let rem = deadline.saturating_duration_since(Instant::now());
            match rx.recv_timeout(rem) {
                Ok(msg) if msg.len() >= 220 && msg[0] == 0xF0 && msg[4] == 0x78 && msg[5] == 0x3A => {
                    return Ok(IdentifyInfo {
                        model: ascii_field(&msg, 6, 8),
                        main_fw: ascii_field(&msg, 22, 8),
                        sub_fw: ascii_field(&msg, 30, 8),
                        ble_fw: ascii_field(&msg, 38, 8),
                        battery: msg[209],
                        mpe: msg[82] != 0,
                        pb_range: msg[83],
                        glide: msg[105],
                        slide: msg[106],
                        press: msg[107],
                        strike: msg[108],
                        semitone_legato: msg[160] != 0,
                    });
                }
                Ok(_) => continue,
                Err(_) => break,
            }
        }
    }
    Err(MidiError::Send("No 0x78 0x3A identify reply received (is the device in bootloader mode?)".into()))
}

pub fn flash_syx_bytes<F>(syx_bytes: &[u8], mut on_progress: F) -> Result<usize, MidiError>
where
    F: FnMut(FlashProgress),
{
    let decoded = decode_container(syx_bytes).map_err(|e| MidiError::InvalidSyx(e.to_string()))?;
    decoded
        .validate_rise2_grab()
        .map_err(|e| MidiError::InvalidSyx(e.to_string()))?;
    let msgs = split_sysex_messages(syx_bytes).map_err(|e| MidiError::InvalidSyx(e.to_string()))?;

    match detect_device()? {
        DeviceMode::Disconnected => return Err(MidiError::NoDevice),
        DeviceMode::AppMode { port_name } => return Err(MidiError::NotInBootloader(port_name)),
        DeviceMode::BootloaderMode { .. } => {}
    }

    let mut midi_in = MidiInput::new("rise2-flash-in").map_err(|e| MidiError::Init(e.to_string()))?;
    midi_in.ignore(Ignore::None);
    let midi_out = MidiOutput::new("rise2-flash-out").map_err(|e| MidiError::Init(e.to_string()))?;

    let in_port = midi_in
        .ports()
        .into_iter()
        .find(|p| midi_in.port_name(p).map(|n| is_rise_port_name(&n)).unwrap_or(false))
        .ok_or(MidiError::NoDevice)?;
    let out_port = midi_out
        .ports()
        .into_iter()
        .find(|p| midi_out.port_name(p).map(|n| is_rise_port_name(&n)).unwrap_or(false))
        .ok_or(MidiError::NoDevice)?;

    let (tx, rx) = mpsc::channel::<Vec<u8>>();
    let _in_conn = midi_in
        .connect(
            &in_port,
            "rise2-flash",
            move |_ts, msg, _| {
                let _ = tx.send(msg.to_vec());
            },
            (),
        )
        .map_err(|e| MidiError::Init(e.to_string()))?;
    let mut out_conn = midi_out
        .connect(&out_port, "rise2-flash")
        .map_err(|e| MidiError::Init(e.to_string()))?;

    // Drain stale messages
    while rx.try_recv().is_ok() {}

    let total = msgs.len();
    let mut acks = 0usize;
    let mut last_page: Option<u8> = None;
    let mut just_saw_48 = false;

    for (idx, msg) in msgs.iter().enumerate() {
        let cmd = msg[4];
        out_conn.send(msg).map_err(|e| MidiError::Send(e.to_string()))?;

        if cmd == 0x48 {
            just_saw_48 = true;
            let stage = if msg.len() == 6 {
                "MAIN image complete — switching to SUB...".to_string()
            } else {
                "All packets sent — committing & rebooting (~18s)...".to_string()
            };
            on_progress(FlashProgress {
                sent: idx + 1,
                total,
                acks,
                last_page,
                stage,
            });
            std::thread::sleep(Duration::from_millis(200));
            continue;
        }

        let timeout = if just_saw_48 {
            Duration::from_secs(150)
        } else {
            Duration::from_secs(15)
        };
        let deadline = Instant::now() + timeout;
        let mut got_ack = false;

        while Instant::now() < deadline {
            let rem = deadline.saturating_duration_since(Instant::now());
            match rx.recv_timeout(rem.min(Duration::from_millis(250))) {
                Ok(in_msg) => {
                    if in_msg.as_slice() == ACK_MSG {
                        got_ack = true;
                        acks += 1;
                        just_saw_48 = false;
                        break;
                    } else if in_msg.len() == 8
                        && in_msg[1..4] == ROLI_MANUF
                        && in_msg[4] == 0x50
                        && in_msg[6] == 0x78
                    {
                        last_page = Some(in_msg[5]);
                    }
                }
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            }
        }

        if !got_ack {
            return Err(MidiError::AckTimeout { msg: idx + 1, total });
        }

        if (idx + 1) % 10 == 0 || idx + 1 == total || idx < 5 {
            on_progress(FlashProgress {
                sent: idx + 1,
                total,
                acks,
                last_page,
                stage: format!("Flashing... ({}/{total} packets)", idx + 1),
            });
        }
        std::thread::sleep(Duration::from_millis(12));
    }

    // Wait up to 25s for final progress pages (0x4a..0x78) and auto-reboot
    let wait_end = Instant::now() + Duration::from_secs(25);
    while Instant::now() < wait_end {
        match rx.recv_timeout(Duration::from_millis(250)) {
            Ok(in_msg) => {
                if in_msg.len() == 8
                    && in_msg[1..4] == ROLI_MANUF
                    && in_msg[4] == 0x50
                    && in_msg[6] == 0x78
                {
                    last_page = Some(in_msg[5]);
                    on_progress(FlashProgress {
                        sent: total,
                        total,
                        acks,
                        last_page,
                        stage: format!("Committing flash (page {}/120)...", in_msg[5]),
                    });
                    if in_msg[5] >= 0x78 {
                        break;
                    }
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                // If bootloader vanished from MIDI ports, device already rebooted!
                if let Ok(DeviceMode::AppMode { .. }) = detect_device() {
                    break;
                }
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }

    on_progress(FlashProgress {
        sent: total,
        total,
        acks,
        last_page,
        stage: "Flash complete! Device rebooted.".into(),
    });
    Ok(acks)
}
