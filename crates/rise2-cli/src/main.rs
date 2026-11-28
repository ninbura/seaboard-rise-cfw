use anyhow::{bail, Context, Result};
use clap::{Parser, Subcommand, ValueEnum};
use rise2_core::midi::{detect_device, flash_syx_bytes, query_identify, DeviceMode};
use rise2_core::patch::{build_patched_syx, Preset};
use rise2_core::syx::{decode_container, encode_container, sha256_hex};
use std::io::Write;
use std::path::PathBuf;

#[derive(Parser)]
#[command(name = "rise2-cli", about = "ROLI Seaboard RISE 2 CFW patcher and ACK-gated USB-MIDI flasher")]
struct Cli {
    #[command(subcommand)]
    cmd: Command,
}

#[derive(Clone, Copy, ValueEnum)]
enum CliPreset {
    Stock,
    V0Smoketest,
    V11,
}

impl From<CliPreset> for Preset {
    fn from(v: CliPreset) -> Self {
        match v {
            CliPreset::Stock => Preset::Stock,
            CliPreset::V0Smoketest => Preset::V0Smoketest,
            CliPreset::V11 => Preset::V1_1,
        }
    }
}

#[derive(Subcommand)]
enum Command {
    /// Decode and verify a RISE 2 .syx container (including byte-exact round-trip check)
    Decode { syx: PathBuf },
    /// Build a patched RISE 2 CFW .syx from stock RISE+2.0.2.syx
    Build {
        #[arg(long, default_value = "RISE+2.0.2.syx")]
        input: PathBuf,
        #[arg(long, value_enum, default_value = "v11")]
        preset: CliPreset,
        #[arg(short, long)]
        output: PathBuf,
    },
    /// Detect connected RISE 2 (App vs Bootloader) and query GRAB 0x78 3F identify
    Identify,
    /// Flash a validated RISE 2 .syx over USB-MIDI (dry-run unless --commit is passed)
    Flash {
        syx: PathBuf,
        #[arg(long)]
        commit: bool,
    },
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    match cli.cmd {
        Command::Decode { syx } => {
            let raw = std::fs::read(&syx).with_context(|| format!("Reading {}", syx.display()))?;
            let decoded = decode_container(&raw)?;
            decoded.validate_rise2_grab()?;
            let repacked = encode_container(&decoded.sections);
            let rt_ok = repacked == raw;
            println!("File      : {} ({} bytes)", syx.display(), raw.len());
            println!("SHA-256   : {} (stock 2.0.2: {})", decoded.sha256, decoded.is_stock_202());
            println!("Messages  : {} | Round-trip exact: {}", decoded.message_count, rt_ok);
            for (i, s) in decoded.sections.iter().enumerate() {
                println!(
                    "Section {i} : {} (aid={}, ver={}) | image={} B | sha256={}...",
                    s.sid(),
                    s.aid(),
                    s.ver(),
                    s.image.len(),
                    &s.image_sha256()[..16]
                );
            }
            if !rt_ok {
                bail!("Round-trip re-encode did not match input bytes");
            }
        }
        Command::Build { input, preset, output } => {
            let raw = std::fs::read(&input).with_context(|| format!("Reading {}", input.display()))?;
            let stock = decode_container(&raw)?;
            if !stock.is_stock_202() {
                bail!("Input {} is not stock RISE+2.0.2.syx (sha256={})", input.display(), stock.sha256);
            }
            let p: Preset = preset.into();
            let (out_syx, patches, changed) = build_patched_syx(&stock, &p.config())?;
            let verify = decode_container(&out_syx)?;
            verify.validate_rise2_grab()?;
            if let Some(parent) = output.parent() {
                if !parent.as_os_str().is_empty() {
                    std::fs::create_dir_all(parent)?;
                }
            }
            std::fs::write(&output, &out_syx)?;
            println!("Preset  : {} ({} patches, {} bytes changed in main, 0 in sub)", p.label(), patches.len(), changed);
            for bp in &patches {
                println!("  0x{:08x}: {}", bp.addr, bp.desc);
            }
            println!("Wrote   : {} ({} bytes, SHA-256={})", output.display(), out_syx.len(), sha256_hex(&out_syx));
        }
        Command::Identify => {
            let mode = detect_device()?;
            println!("Device  : {mode:?}");
            if let DeviceMode::AppMode { .. } = mode {
                let info = query_identify()?;
                println!(
                    "Identify: model={} main={} sub={} ble={} batt={}/7 mpe={} pb={} glide={} press={} strike={} legato={}",
                    info.model, info.main_fw, info.sub_fw, info.ble_fw, info.battery,
                    info.mpe, info.pb_range, info.glide, info.press, info.strike, info.semitone_legato
                );
            }
        }
        Command::Flash { syx, commit } => {
            let raw = std::fs::read(&syx).with_context(|| format!("Reading {}", syx.display()))?;
            let decoded = decode_container(&raw)?;
            decoded.validate_rise2_grab()?;
            let mode = detect_device()?;
            println!("Image   : {} ({} bytes, SHA-256={})", syx.display(), raw.len(), decoded.sha256);
            println!("Device  : {mode:?}");
            if !commit {
                println!("\n[DRY-RUN] Nothing transmitted. Put RISE 2 in bootloader mode (hold Octave - and + at power-on) and pass --commit.");
                return Ok(());
            }
            let acks = flash_syx_bytes(&raw, |p| {
                let pg = p.last_page.map(|v| format!("0x{v:02x}")).unwrap_or_else(|| "--".into());
                print!("\r[{:3}/{:3}] ACKs={} page={} | {}          ", p.sent, p.total, p.acks, pg, p.stage);
                let _ = std::io::stdout().flush();
            })?;
            println!("\nDone! ({acks} ACKs received)");
        }
    }
    Ok(())
}
