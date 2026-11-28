# Seaboard RISE 2 Custom Firmware (Patcher & Flasher)

A clean, cross-platform Rust + GPUI patcher and ACK-gated USB-MIDI flasher for the **ROLI Seaboard RISE 2** (based on stock firmware `2.0.2`), built to be **100% compatible with [GRAB](https://github.com/demixme/GRAB)**.

> **No copyrighted ROLI firmware binaries are included in this repository.** This tool ships only our open-source patcher, encoder, and flasher; it applies 22 bytes of verified Thumb-2 binary patches locally to your own copy of stock `RISE+2.0.2.syx`.

---

## What `v1.1` Fixes (22 Bytes in `RISE STM32`, `RISE SUB` Untouched)

1. **Eliminates the `-8192` (`−48 st`) release pitch-bend glitch** (`0x0801831c`)
   - Fixes an unguarded `fix16_div(0, 0)` when releasing a note near the A#4–C#5 master/slave PCB seam on the upper/lower ribbons.
2. **Fixes dropped firm notes & soft `35 ms` release ghosts** (`0x08018df6` + `0x08019a44`)
   - Raises the new-touch `contact.z` spawn gate from `64.0 → 256.0` **and** raises the matching `z_offset` subtraction gate at `0x08019a44` (`64.0 → 256.0`) so firm notes trigger immediately with full, accurate velocity and Channel Pressure.
3. **Improves adjacent key separation (especially E→D) without breaking single-finger slides** (`0x08015b4e`, `0x08015b58`, `0x08016aaa`, `0x0801561e..2c`, `0x08015e1c`, `0x08015da0`)
   - Removes E (`cols 9–10`, `37–38`) from the width-6 gradient-splitter exclusion (keeping B intact), shrinks D's left crosstalk-kill radius (`4 → 1` col), halves recessed-key taxel subtraction (`640 → 320`), and tunes width-6 gradient thresholds (`500 → 320`, `max_taxel 1500 → 1000`) while keeping `force_split_p` at stock `12800`.
4. **Stops Semitone Legato from swallowing whole tones (E→D)** (`0x080190dc`)
   - Tightens Semitone Legato's merge window from `1.50 st → 1.125 st` so real semitone glides (`1.0 st`) still work while whole tones (`2.0 st`) remain distinct notes.

Full static reverse-engineering details live in [RISE2_firmware_analysis.md](RISE2_firmware_analysis.md).

---

## Getting Stock `RISE+2.0.2.syx`

You need your own local copy of stock **ROLI RISE 2 firmware `2.0.2`** (`96,211` bytes):

- **Expected SHA-256**: `ca9416365b6e2a717548f45843b1578dc7639e3788cf96514c0c28f3ee5565cd`
- You can obtain it from your local ROLI Dashboard installation or from community recovery resources such as [Stagecraft Software's Seaboard RISE firmware recovery video](https://www.youtube.com/watch?v=-dC3oKJyYCM).
- Both `rise2-gui` and `rise2-cli` verify the exact SHA-256 before patching or flashing a single byte (protecting against corrupted downloads or wrong-model images like original RISE `1.1.8`).

---

## Quick Start

### Run the GPUI Desktop App
```bash
cargo run --release -p rise2-gui
```
1. Click **Choose `.syx...`** and select your stock `RISE+2.0.2.syx` (auto-detected if placed in the working directory).
2. Select **`v1.1 Recommended`** (or **`Stock 2.0.2`** anytime to revert).
3. Put your RISE 2 into **bootloader mode**:
   - Power the RISE 2 **OFF**.
   - Connect USB directly to your computer.
   - **Hold both Octave `-` and Octave `+`** while switching it **ON**, then release.
4. Click **Refresh** (status changes to `Bootloader Ready`), then click **Flash to RISE 2** (~34 seconds; do not unplug until it automatically reboots).

### Run the Headless CLI
```bash
# Verify stock .syx and round-trip integrity
cargo run --release -p rise2-cli -- decode RISE+2.0.2.syx

# Build patched v1.1 .syx locally
cargo run --release -p rise2-cli -- build --preset v11 -o out/rise2_cfw_v1_1.syx

# Check connected RISE 2 mode + GRAB 0x78 3F identify
cargo run --release -p rise2-cli -- identify

# Dry-run flash check, then commit in bootloader mode
cargo run --release -p rise2-cli -- flash out/rise2_cfw_v1_1.syx
cargo run --release -p rise2-cli -- flash out/rise2_cfw_v1_1.syx --commit
```

---

## GRAB Compatibility & Safety

- **GRAB**: Preserves USB descriptors (`Seaboard RISE 2`), `ver:2.0.2` in the 128-byte header (`firmware.startsWith("2.")`), the full 224-byte `0x78 3A` state dump, and all `0x78 3D` / RPN / NRPN handlers.
- **Recovery**: The Sector 0 bootloader (`0x08000000..0x08003fff`) is hardware write-protected (`nWRP0 = 0`) and untouched by flashing. Holding **Octave `-` + `+`** on power-on enters bootloader mode so you can reflash stock `RISE+2.0.2.syx` at any time.
- **Disclaimer**: Flashing unofficial firmware carries inherent hardware risk. Use at your own risk, ensure adequate battery/USB power, and never disconnect mid-flash.
