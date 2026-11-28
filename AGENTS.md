# AGENTS.md — Seaboard RISE 2 CFW

Guidance for coding agents working in this repository.

## Repository & Branch Layout

- **`main`**: Cross-platform Rust workspace (`rise2-core`, `rise2-cli`, `rise2-gui` with GPUI `0.2.2`), reverse-engineering documentation (`RISE2_firmware_analysis.md`, `CFW_PLAN.md`), and GitHub Actions release CI (`.github/workflows/release.yml`).
- **`python-prototype`**: Archival backup of the original Python toolchain (`decode_rise2.py`, `build_cfw.py`, `flash_rise2.py`, `capture_raw.py`, `sim_segment.py`).
- **Ignored local artifacts** (`.gitignore`): `*.syx`, `*.bin`, `*.elf`, `*.asm`, `/out/`, `/captures/`, `/work/`, `/target/`.

## Hard Safety & Legal Rules

1. **Never commit copyrighted ROLI firmware or captures**: Do not commit stock `RISE+2.0.2.syx`, patched `*.syx` images, decoded `*.bin`/`*.elf`/`*.asm` files, or `captures/`. Only commit open-source patcher code, byte-patch definitions, and documentation.
2. **Never flash hardware without explicit user confirmation**: Flashing must remain dry-run by default in `rise2-cli` (`--commit` required) and gated on Bootloader mode (`2af4:0200`) in both CLI and GUI.
3. **Never modify `RISE SUB` (Section 1) or the 128-byte ASCII headers**: Keep Section 1 byte-identical and preserve `ver:2.0.2` in Section 0's header.
4. **Always assert exact expected original bytes** before applying any binary patch, and verify round-trip decode + exact container length (`96,211` bytes) on every generated `.syx`.

## Verified Firmware & Patch Invariants

All addresses are in `RISE STM32` (`main`, STM32F205 Cortex-M3, loaded at `0x08010000`, `63,952` bytes):

- **Expected stock `RISE+2.0.2.syx` SHA-256**: `ca9416365b6e2a717548f45843b1578dc7639e3788cf96514c0c28f3ee5565cd`
- **Verified `v1.1` output SHA-256**: `617f53ff5b16826550765c6853bd9ea1260b535a8609bf789da7a1c9b810581e` (12 patches, 22 bytes modified in `main`, 0 in `sub`)
- **Critical coupled thresholds (`0x08018df6` & `0x08019a44`)**:
  - `0x08018df6` (`track_touches` new-touch `contact.z` spawn gate) and `0x08019a44` (`touch_update_z_filters` `z_offset` baseline subtraction gate) **must stay synchronized**. Raising `0x08018df6` above `64.0` without raising `0x08019a44` causes `touch_update_z_filters` to permanently subtract `floor(z/32)*32` from newly spawned firm notes, causing artificially low Strike velocity and Channel Pressure.
- **Keep `force_split_p` (`0x08015e5e`) at stock `12800`**:
  - A firm single sliding finger sits at `z = 260..320` (`total_pressure = 8,320..10,240`). Lowering `force_split_p` to `8192` splits single sliding fingers in half and causes ~50% pressure drops.
- **GRAB compatibility contract**:
  - Preserve USB descriptors (`Seaboard RISE 2`, `2af4:0210`), `ver:2.*` (`Rise2Component.cpp` gates RISE 2 features on `firmware.startsWith("2.")`), the 224-byte `0x78 3A` state dump (`0x2000c030`), and all `0x78 3D` / `3C` / RPN / NRPN handlers.

## Hardware Protocols (Verified on RISE 2)

- **Bootloader entry**: Power OFF → direct USB → hold both **Octave `-` + `+`** while switching ON → enumerates as `2af4:0200` (`Seaboard RISE`). Sector 0 (`0x08000000..0x08003fff`) is hardware write-protected (`nWRP0 = 0`).
- **USB-MIDI flash protocol**: Stream all 727 `.syx` messages verbatim. Every `0x47` message (725 total) replies `F0 00 21 10 79 F7` ACK; the two `0x48` end markers receive no ACK; progress markers arrive as `F0 00 21 10 50 <page> 78 F7` up to `0x78` (120). Healthy RISE 2 completes and auto-reboots in ~34 s.
- **Live raw sensor diagnostic mode (read-only)**: Send `F0 00 21 10 71 04 F7` to stream 16×116 raw ADC rows (`71 4r <col_off> <hi7 lo7>...`) and firmware contacts (`71 60 <x y z>...`); always restore normal mode with `F0 00 21 10 71 00 F7` on exit.

## Build & Dependency Notes

- **`Cargo.lock` pin (`libc 0.2.189` + `mio 1.2.4`)**: `gpui 0.2.2` transitively pulls `zed-async-tar` → `xattr 0.2.3`, which fails to compile on Linux with `libc >= 0.2.190` (`ENOATTR` removed). Keep `--locked` in CI and do not blindly run `cargo update` without verifying `gpui` still builds on Linux.
- **Verification**:
  ```bash
  cargo test --workspace
  cargo build --workspace
  ```
  If `RISE+2.0.2.syx` is present in the repo root, `rise2-core` unit tests automatically verify byte-exact stock round-trip encoding and exact `v1.1` SHA-256 parity.
