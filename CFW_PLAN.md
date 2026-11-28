# ROLI Seaboard RISE 2 Custom Firmware (CFW) Plan

**Goal**: Fix the two verified firmware issues in `RISE+2.0.2.syx` via minimal, reversible binary patches on the `RISE STM32` (`main`) image while keeping `RISE SUB` (`sub`) untouched:
1. **Eliminate the `-8192` (`−48 st`) release pitch-bend spike** (`0x0801831c`, unguarded `fix16_div(0, 0)` near the master/slave seam).
2. **Fix E→D touch merging** (`0x080152ac`–`0x08016abc`, recessed-key subtraction, 4-col ghost-kill radius, E-column gradient-splitter exclusion, gradient/force-split thresholds, and optionally width-5 splitting / boundary gradients).

---

## Phase 0 — Hardware Recovery, Bootloader Protocol & GRAB Compatibility *(Before Any Flash)*

Confirmed from GRAB's reverse-engineering ([FIRMWARE.md](https://github.com/demixme/GRAB/blob/main/FIRMWARE.md), [RISE-GRAND.md](https://github.com/demixme/GRAB/blob/main/RISE-GRAND.md), [Rise2Protocol.h](https://github.com/demixme/GRAB/blob/main/src/common/Rise2Protocol.h), and [Rise2Component.cpp](https://github.com/demixme/GRAB/blob/main/src/gui/Rise2Component.cpp)):

1. **Confirmed Physical Bootloader Recovery & Wire Protocol**:
   - **Bootloader entry**: Connect USB directly, **hold both Octave `-` and Octave `+` while switching ON**. Device enumerates as USB **`2af4:0200`** (normal app is **`2af4:0210`**).
   - **Wire protocol**: Stream the 727 `.syx` messages verbatim over USB-MIDI. Every `0x47` message (725 total) is ACKed with `F0 00 21 10 79 F7`; the two `0x48` end markers get no ACK; progress markers arrive as `F0 00 21 10 50 <page> 78 F7` (pages `0x00..0x63`). Implemented in `flash_rise2.py` (dry-run by default, PID-`0200`-gated, ACK-gated, full wire logging).
   - **First flash test**: Reflash **stock** `RISE+2.0.2.syx` via `flash_rise2.py --commit` to confirm our Linux flasher works end-to-end (and logs healthy MAIN→SUB timing) before flashing any modified image.
2. **GRAB Compatibility Contract (Verified)**:
   - **Port name**: Must stay matching `rise2::isRisePort()` (`Seaboard RISE 2`, USB descriptors untouched).
   - **Version string (`0x78 3A` offset 22 / `.syx` header `ver:`)**: **MUST start with `"2."`** (`Rise2Component.cpp:738` gates `verified = firmware.startsWith("2.")` and `minMaxReliable = verified`). Keeping `ver:2.0.2` in the 128-byte `.syx` header guarantees full RISE 2 support in GRAB (including Strike/Press/Lift min/max curve dials, Semitone Legato, Port Forwarding, and Port Throttle).
   - **`0x78 3A` 224-byte state dump (`0x2000c030`), `0x78 3D` params, `0x78 3C 28/29` battery reads, RPN/NRPN**: All untouched by Tier A patches. Any future Tier B live-tunable SysEx hooks must use separate free SRAM and unused param IDs, never shifting `0x2000c030`.
   - **Optional SWD backup**: Still the strongest bricking insurance if willing to open the chassis and attach an ST-Link to dump Sector 0 (`0x08000000..0x08003fff`), though Sector 0 is hardware write-protected (`nWRP0 = 0`) and reachable via the physical octave-button combo.
3. **Never flash an unverified build**:
   - Every generated `.syx` is round-trip decoded by `decode_rise2.py`, validated for GRAB `ver:2.*` compatibility by `flash_rise2.py`, and disassembly-diffed with `llvm-objdump` before flashing.

---

## Phase 1 — Toolchain & Smoke-Test Build *(Zero Hardware Risk)*

1. **Deterministic `.syx` Patcher & Repacker (`build_cfw.py`)**:
   - Exact inverse of `decode_rise2.py`: applies named patches to `main_image.bin`, preserves `sub_image.bin` byte-for-byte, packs 7→8 MSB-first into 128-byte `0x47` SysEx packets + `0x48` end markers.
   - **Self-test**: Unmodified repack must match `RISE+2.0.2.syx` **byte-for-byte** (identical SHA-256 `ca941636...`).
2. **CFW-v0 Smoke-Test Image (`out/rise2_cfw_v0_smoketest.syx`)**:
   - Applies **only** the 2-byte `-8192` divide-by-zero fix at `0x0801831c` (`e011` → `e7cd`, changing `b 0x8018342` to `b 0x80182ba`).
   - Same exact binary size (`63,952` bytes), zero impact on USB/MIDI/boot/sensor init.
   - **Purpose**: Confirms the Sector 0 bootloader accepts modified `main` binaries and updates both Master and Slave without any hidden CRC/signature rejection, while already fixing the `-8192` bug.

---

## Phase 2 — Real Sensor Data Capture & Offline Tuning *(Zero Flash Required)*

Stock firmware includes a built-in diagnostic mode (`F0 00 21 10 71 <mode> F7`, `0x08011fc2`) that streams raw 14-bit ADC rows (`0x08012744`, `F0 00 21 10 71 (0x40|row) <col_off> <hi7 lo7>... F7`) for all 16×116 taxels (Master + Slave) plus extracted contacts (`0x08012824`, `71 60 ...`) in mode `4`.

1. **Capture Tool (`capture_raw.py`)**:
   - Enables `0x71 04`, logs timestamped raw 16×116 frames + stock contacts + normal MIDI output via `amidi`, and cleanly restores `0x71 00` on exit.
2. **Test Dataset to Record on Stock Firmware**:
   - `ed_firm`: Hold E firmly, strike D 30× across octaves (the primary failure case).
   - `ed_light`: Hold E lightly, strike D 20× (control).
   - `black_keys`: Press C#, D#, F#, G#, A# firmly (false-ghost stress test on D/G/A).
   - `single_rolls`: Heavy single-finger / flat-thumb presses and rolls across E–F and B–C (false double-trigger stress test).
   - `seam_release`: Ribbon releases on A#4–C#5 (baseline for `-8192` repro).
3. **Offline Segmentation Simulator (`sim_segment.py`)**:
   - Exact Q16.16 Python mirror of Stages 0–7 (`iir_filter_and_threshold`, `connected_components`, `compute_blob_profiles`, Stage 3 crosstalk killer, `split_wide_blobs`, `compute_centroid`, `track_touches`).
   - Validated against the stock firmware's recorded `71 60` contacts on the same raw frames.
   - Sweeps Tier A and Tier B parameter sets offline to find the optimal trade-off between E→D separation, zero false ghosts, and zero single-finger splits.

---

## Phase 3 — Tier A CFW (In-Place Binary Patches, Same `63,952` B Size)

All Tier A patches fit in-place inside existing instructions/literals (no code movement, no `sz` change):

| Patch ID | Flash Addr | Original → Patched | Effect |
|---|---|---|---|
| `fix_8192_div0` | `0x0801831c` | `e011` (`b 0x8018342`) → `e7cd` (`b 0x80182ba`) | Fixes `-8192` divide-by-zero when `dx_count == 0` |
| `allow_e_split` | `0x08015b4e`, `0x08015b58..0x08015b5c` | NOP `bls.w` for `{9,10}`; change `bic #0x10; subs #0x25` → `mov r4, r3; subs #0x35` | Removes E (`9,10,37,38`) from width-6 gradient-splitter exclusion while keeping B (`26,53,54`) intact |
| `ghost_left_radius` | `0x08016aaa` | `3b04` (`subs r3, #4`) → `3b01` (`subs r3, #1`) | Shrinks recessed-key left ghost-kill radius from 4 cols to 1 col so held E (`x0=9`) cannot suppress emerging D (`x0=5..6`) |
| `recessed_sub` | `0x0801561e`, `0x08015628`, `0x0801562c` | `#0x2800000` (`640.0`) → tuned (e.g. `#0x1000000` = `256.0`) | Reduces taxel pressure penalty on D/G/A cols in rows `2..8` |
| `grad_thresh` | `0x08015e1c` | `#0x1f40000` (`500.0`) → tuned (e.g. `#0x1000000` = `256.0`) | Detects shallower D–D#–E pressure valleys |
| `force_split_p` | `0x08015e5e` | `#0x32000000` (`12800.0`) → tuned (e.g. `#0x20000000` = `8192.0`) | Lowers width-6 fallback force-split threshold |
| `max_taxel_gate` | `0x08015da0` | `0x05dc0000` (`1500.0`) → tuned (e.g. `0x03200000` = `800.0`) | Lets medium-pressure 6-col blobs enter the gradient splitter |

---

## Phase 4 — Tier B CFW *(Only If Tier A Leaves Residual Width-5 / Col-10 Merges)*

If hardware testing of Tier A still shows merges on narrow 5-column bridges (`cols 5..9` or `6..10`) or col-10 boundary peaks:

1. **Compile Thumb-2 hooks via `clang --target=thumbv7m-none-eabi -mcpu=cortex-m3`** into a small code cave (either dead/unused code or appended after `0x0801f9d0` once bootloader size-handling is verified):
   - **Width-5 valley splitter** (replacing the unreachable `total_pressure < 0` check at `0x0801605a`).
   - **Boundary gradient scan** (`c = 1` and `c = width - 1` handling in `0x08015d54`–`0x08015e4c`).
   - **Optional Live-Tunable SysEx Hook**: Route unused SysEx config param IDs in `0x080111c0` to a small struct in free SRAM so thresholds can be adjusted in real time over MIDI without reflashing.

---

## Phase 5 — Hardware Validation Matrix

Flash `v0` → verify → flash tuned `v1` (and `v2` if needed) and verify all four criteria:
1. **E→D firm & light press separation** across all 4 octaves (both Master and Slave halves).
2. **Zero false ghost notes** during firm C#, D#, F#, G#, A# presses.
3. **Zero single-finger double-triggers** during heavy thumb presses / glides across E–F and B–C.
4. **Master/Slave seam (A#4–C#5)** smooth tracking and zero `-8192` spikes on release.
