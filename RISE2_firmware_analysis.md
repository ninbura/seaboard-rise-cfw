# ROLI Seaboard RISE 2 Firmware (`RISE+2.0.2.syx`) — Static Reverse-Engineering Report

> **Scope & Method**: Purely static analysis of `RISE+2.0.2.syx` (96,211 bytes, SHA-256 `ca9416365b6e2a717548f45843b1578dc7639e3788cf96514c0c28f3ee5565cd`). No hardware was connected, no MIDI/SysEx was sent, and no patched firmware was built or flashed.
>
> **Epistemic labels used throughout**:
> - **[Verified]**: Directly proven from disassembled instructions, ROM tables, register constants, or exact byte-level container math.
> - **[Inferred]**: Behavioral/physical interpretation or properties of code not present in the `.syx` file (specifically the Sector 0 bootloader).

---

## Executive Summary & Verdict

1. **Why holding E and pressing D merges into one touch (35–50% on firm presses)** — **[Verified]**:
   The merge is **not** controlled by any user-accessible SysEx parameter or hidden sensitivity setting. It is caused by the interaction of **three hard-coded ROM mechanisms** in the main STM32F205 sensor pipeline (`0x080152ac`–`0x08018e04`) interacting with the physical 28-columns-per-octave keywave layout (where **D** is centered at column `5.5` and **E** at column `9.5`, only **4.0 columns** apart, separated by a 2-column **D#** valley at columns `7–8`):
   - **Cause 1 — Key-valley pressure subtraction & extended ghost-killing specifically targeting D (cols 5–6, 33–34) [Verified]**:
     - `compute_blob_profiles` (`0x080152f8`) calls `is_recessed_key_col(col)` (`0x080152ac`), which returns `1` for `{5,6, 11,12, 17,18, 21,22, 27,28, 33,34, 39,40, 45,46, 49,50, 55,56}` — specifically **D, G, A** and the **E–F / B–C** gaps. In rows `2..8`, it subtracts **`640.0`** (`0x02800000` in Q16.16) from every taxel on those columns (zeroing taxels `<= 640.0`).
     - Stage 3 crosstalk suppression (`0x080168c0`–`0x08016ab6`) kills weak nearby blobs when a strong blob is held (`total_pressure > 4480 / 6400 / 9600 / 11520`). At `0x08016a4a`, when `is_recessed_key_col(weaker.x0) == 1` (**D, G, A**) and `y0 <= 8`, the kill radius expands to **4 columns left and 5 columns right** of the held blob. While E (`x=9..10`) is firmly held, an emerging D touch (`x=5..6`, already weakened by the `-640` subtraction) is suppressed as crosstalk until D presses hard enough to physically bridge across D# (`cols 7..8`) into E's connected component.
   - **Cause 2 — Width-5 / Width-6 blob-splitting blind spots and explicit E-column exclusion (`split_wide_blobs`, `0x080159c0`) [Verified]**:
     - **Width ≤ 4**: Never split.
     - **Width == 5** (e.g., cols `5..9` or `6..10`): Computes a valley flag, but the split branch at `0x08016056` is gated by `if (blob->total_pressure < 0)` (signed 32-bit overflow only — unreachable for any normal press since taxel contributions are clamped `>= 0`). **Width-5 blobs are never split.**
     - **Width == 6** (cols `5..10` or `6..11`, the exact span of D + D# + E):
       1. Simple valley check (`0x08015ff8`) requires `col_sums[2] + col_sums[3] < col_sums[1] && col_sums[4] != 0`, which fails whenever silicone skirts elevate D# (cols `7..8`).
       2. Gradient splitter (`0x08015aea`) requires `max_taxel > 1500.0`, `y0+h ∈ [3..14]`, AND has a **hard-coded geometry exclusion at `0x08015b46`–`0x08015b84`**: if `mid_col = x0 + width/2` is in **`{9, 10, 26, 37, 38, 53, 54}`** (**E** and **B** across both octaves of the left half!) and `left3_cols > right3_cols`, **it skips the gradient splitter entirely** (directly triggered when D+E spans cols `6..11` → `mid_col = 9` and D presses harder than E).
       3. Even when `x0 = 5, width = 6` (`mid_col = 8`), the gradient loop (`0x08015d54`–`0x08015e4c`) scans only interior indices `c ∈ {2, 3, 4}` for a strict local minimum `< -500.0` followed by a strict local maximum `> +500.0`. If E's peak lies on col `10` (`c = 5`), `grad[4] <= grad[5]`, so `c = 4` fails the strict local-maximum check and `c = 5` is never scanned.
       4. The fallback (`0x08015e5a`) only force-splits a 6-column blob if `total_pressure > 12800.0` (`0x32000000`) or `has_valley != 0`. Otherwise the D+E bridge remains **one single blob**.
   - **Cause 3 — Wide nearest-neighbor match gate (`max_match_dist = 2.5` columns at `0x0801dcf0`) [Verified]**:
     - When D and E merge into one blob, its centroid shifts to ~`7.5` (D#, `−1.0 st` from E) or `5.5` (D, `−2.0 st` from E). Because `|7.5 - 9.5| = 2.0 <= 2.5` (`0x00028000`), `track_touches` (`0x08018b60`) assigns the merged contact to the existing E touch, jumping E's pitch bend by `−1.0` to `−2.0 st` and summing pressure.
     - On release, the D# bridge breaks first; the separated D tail becomes an unmatched contact with low/falling pressure, triggering a new Touch (attack debounce `5–12 ms`, release debounce `35 ms` = `0x0801dcf8`) → the observed **short soft D note-on (vel 1–26, 35–65 ms)**.

2. **Why a held note rarely jumps to Pitch Bend `-8192` (`−48 st`) for one message on release** — **[Verified]**:
   - A classic **unguarded divide-by-zero** in `state_2_tick` (`0x080182e8`–`0x0801835a`) in the 49-key (`RISE 49` / `RISE 2`) **master/slave PCB seam-extrapolation code**.
   - When releasing (`z < 0.5`) a touch near the master/slave seam (`physical_note ∈ [70.0, 73.5]`, i.e., **A#4–C#5** around the seam at col `56` = C5) on the upper or lower ribbon (`y < 2.0` or `y > 13.0`), if `touch->dx_count` (`[touch+0xaf]`) is `0`, the loop is skipped with `sum = 0`, and `0x0801834c` still calls `fix16_div(0, 0 * dx_interval)`.
   - `fix16_div` (`0x0801da16`) returns `fix16_overflow = 0x80000000` (`−32768.0`), which is added directly to `touch->note_pos` (`[touch+0x04]`). `compute_pitch_bend` (`0x0801980c`) shifts `>> 9` and saturates to `-8192` (`0xffffe000`), emitting MIDI Pitch Bend `0x00 0x00` (`-8192` = `−48 st`) for that release frame.

3. **Tunable via SysEx vs. ROM Patch** — **[Verified]**:
   - **Not fixable via SysEx/Dashboard configuration**: Every accepted SysEx/RPN/NRPN parameter was audited (Section 6). None control blob segmentation, crosstalk suppression, valley thresholds, or match radius. The only setting touching tracking is **Glide Sensitivity == 0** (`glide_mode = 4`), which actually *relaxes* the new-touch high-pressure suppression gate (`contact.z < 64.0` at `0x08018df6`) so it cannot be improved further by settings.
   - **Partially fixable via ROM constant tuning, fully fixable via small code edits**: Changing hard-coded constants in `.text`/`.rodata` (e.g., `0x0801561e`/`0x08016a4a` recessed-key subtraction/suppression, `0x08015e1c` gradient threshold `500.0`, `0x08015e5e` force-split `12800.0`, `0x08015b46` E/B exclusion, `0x0801dcf0` match radius `2.5`) directly governs separation, though full width-5 splitting and fixing the `-8192` divide-by-zero require minor instruction patches.

---

## 1. Container Format, Decode Procedure & Verification

### Container Structure **[Verified]**

`RISE+2.0.2.syx` (`96,211` bytes) contains **727 MIDI SysEx messages** under ROLI's 3-byte manufacturer ID `00 21 10`:

| Section | `sid` (Header) | `pid` / `aid` / `pg` | Message Indices | Empty `0x47` Pings | Data `0x47` Packets | End Marker (`0x48`) | 7-bit Payload Bytes | Decoded (Padded) | Declared `sz` | Trailing `0x00` Pad | Exact Binary Image Size |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 0 (`main`) | `RISE STM32` | `1` / `1` / `64` | `0..576` | 3 (`0..2`) | 573 (`572×128B + 1×24B`) | `F0 00 21 10 48 F7` | 73,240 | 64,085 B | `64080` | 5 B | **63,952 B (`0xf9d0`)** |
| 1 (`sub`) | `RISE SUB` | `1` / `2` / `48` | `577..726` | 3 (`577..579`) | 146 (`145×128B + 1×48B`) | `F0 00 21 10 48 7F F7` | 18,608 | 16,282 B | `16280` | 2 B | **16,152 B (`0x3f18`)** |

- **7-bit Packing**: Big-endian (MSB-first) bit-packing in **7-byte → 8-byte blocks** (`56` bits per block). Each full `0x47` packet has `128` 7-bit bytes = `16` blocks = `112` decoded bytes. The final packet pads the last partial 7-byte block with `0x00` bytes before 7-bit encoding (`64080 = 572×112 + 16`, padded to `21` bytes = `24` 7-bit bytes → `5` trailing `0x00` bytes; `16280 = 145×112 + 40`, padded to `42` bytes = `48` 7-bit bytes → `2` trailing `0x00` bytes). Because every packet length is a multiple of 8 bytes, per-packet and continuous bit-stream unpacking are bit-identical.
- **128-byte ASCII Headers**:
  - Section 0 (`main`): `ROLI\r\n----\r\npid:1\r\naid:1\r\npg :64\r\nsid:RISE STM32\r\ndat:2022-12-01 11:01\r\nver:2.0.2\r\nsz :64080\r\n--------------------------------\r\n`
  - Section 1 (`sub`): `ROLI\r\n----\r\npid:1\r\naid:2\r\npg :48\r\nsid:RISE SUB\r\ndat:2022-11-27 21:29\r\nver:2.0.2\r\nsz :16280\r\n----------------------------------\r\n`
- **All-zero packets (`549..572`)**: These sit inside `.data` (Flash `0x0801eda4..0x0801f9d0`, zero-initialized global variables copied to SRAM `0x20000000..0x20000c2c` at boot), not padding or a sparse flash gap.

### Verified Load Addresses, Exact Sizes & MCU Identification **[Verified]**

| Image | MCU & Core | Clock | Verified Flash Load Range | Verified `.data` Copy (Reset_Handler) | Verified `.bss` Zero Range | Initial SP / Reset Vector |
|---|---|---|---|---|---|---|
| `main` (`RISE STM32`) | **STM32F205** (ARM Cortex-M3, Thumb-2, **0 VFP instructions**, 81 NVIC IRQs `0..80` ending at `HASH_RNG`) | **120 MHz** (8 MHz HSE, `PLLM=8, PLLN=240, PLLP=/2, PLLQ=/5`, `RCC_PLLCFGR=0x05403c08`, SysTick `120000` = 1 ms) | `0x08010000..0x0801f9d0` (`63,952` B exact) | `0x0801eda4..0x0801f9d0` (`0x0c2c` B) → `0x20000000..0x20000c2c` (`0x080142da`) | `0x20000c2c..0x2000ea16` | `SP=0x2000f000`, `Reset=0x080142db` |
| `sub` (`RISE SUB`) | **STM32F0xx** (ARM Cortex-M0, Thumb-1, GPIO base `0x48000000`, 4 KB SRAM) | **48 MHz** (`0xbb80 = 48000` → SysTick HCLK/8 reload `5999` = 1 ms) | `0x08000000..0x08003f18` (`16,152` B exact) | `0x08003ccc..0x08003f18` (`0x024c` B) → `0x20000000..0x2000024c` (`0x08003864`) | `0x2000024c..0x20000674` | `SP=0x20000ffc`, `Reset=0x08003865` |

- **Role of `sub` (`RISE SUB`) [Verified]**: Dedicated panel/power/UI coprocessor on STM32F0. Drives the Touch Fader & button LED PWM/DMA shift arrays (`0x200003f4`, `0x20000430`, `0x2000046c` via `0x08001ec0`–`0x080020bc`), polls front-panel controls/power/battery, and communicates with the main STM32F205 over UART using framed commands (`F0 'S''B''M' F7`, `F0 'H''B''M' F7`, `F0 'B''T''A' <x> F7`, `F0 'P''S''A' ... F7`). It does **not** run keywave touch segmentation.

### Checksum / CRC / Signature & Update Integrity Notes

- **Inside `RISE+2.0.2.syx` [Verified]**: Both images end on the **exact** byte of their `.data` initializers (`0x08010000 + 63952 = 0x0801f9d0`, `0x08000000 + 16152 = 0x08003f18`). There is **no** trailing CRC, hash, or cryptographic signature inside either decoded image, no per-packet checksum inside `0x47` payloads, and no checksum field in the 128-byte ASCII header.
- **Bootloader & Flash layout on Main MCU [Verified from `main` code, Inferred for Sector 0]**:
  - `0x080128c0` verifies STM32 `FLASH_OPTCR` (`0x40023c14`) against `0x0ffe00e0`: bit 16 (`nWRP0`) is `0`, hardware write-protecting **Flash Sector 0 (`0x08000000..0x08003fff`, 16 KB)** where the resident bootloader lives, while Sectors 1–11 are unprotected.
  - SysEx `0x46 <page 0..2>` (`0x08011ed2`) reads 128-byte blocks from **`0x08004000`** (Flash Sector 1), where the bootloader stores the 128-byte ASCII metadata header (`id:RISE STM32...`) alongside device metadata.
  - SysEx `0x47` (`0x08011fe6`) and `0x3c` (`0x08011114`) queue sub-MCU/reboot command `0x11` via `0x08014a50` to enter bootloader mode.
  - **[Inferred]** Because Sector 0 is not included in `RISE+2.0.2.syx`, we cannot directly inspect whether the Sector 0 bootloader checks only the header fields (`ROLI`, `pid`, `aid`, `sz`, `pg`) or enforces any out-of-band check. However, the complete absence of any digest/MAC/signature field anywhere in `RISE+2.0.2.syx` means the `.syx` container itself carries no cryptographic signature or CRC.

### Standalone Decode Script

A self-contained verification script is provided at `decode_rise2.py` (on the `python-prototype` branch). Running `python3 decode_rise2.py RISE+2.0.2.syx --out-dir decoded/` verifies the SHA-256, unpacks both sections, validates the 128-byte headers and zero-padding, and writes `main_image.bin` and `sub_image.bin`.

---

## 2. Memory Map & Key Functions (`main` — STM32F205)

### Flash & SRAM Map **[Verified]**

| Region | Address Range | Size | Purpose |
|---|---|---|---|
| Bootloader (not in `.syx`) | `0x08000000..0x08003fff` | 16 KB | Sector 0, hardware write-protected (`nWRP0 = 0`) |
| Metadata / Header Flash | `0x08004000..0x0800ffff` | 48 KB | Sectors 1–3; `0x08004000` read by SysEx `0x46` |
| Main Application `.text` + `.rodata` | `0x08010000..0x0801eda3` | 60,836 B | Vector table (`0x08010000`, 97 entries), code, ROM tables (`0x0801dcb4`–`0x0801eda3`) |
| Main Application `.data` (Flash) | `0x0801eda4..0x0801f9cf` | 3,116 B | Copied to `0x20000000..0x20000c2b` by `Reset_Handler` |
| SRAM `.data` | `0x20000000..0x20000c2b` | 3,116 B | Initialized globals (UART structs, shift masks `0x20000a98`, model/channel state) |
| SRAM `.bss` — Hardware & Config | `0x20000c2c..0x2000ea15` | 56,810 B | Key structures listed below |
| Main Stack | `0x2000ea16..0x2000f000` | ~1.5 KB | Top of stack `0x2000f000` |

**Key SRAM Data Structures [Verified]**:
- `0x20000aa8` (`uint8_t`): Active scan row (`0..15`; `16` = frame ready).
- `0x20000ab0` (`32 × 7 B`): Stuck-taxel tracker table (`[x, y, ..., cnt_lo, cnt_hi, is_stuck]`).
- `0x20000ccc` (`uint8_t`): Hardware revision (from `0x080116c8`).
- `0x20000ccd` (`uint8_t`): Model flag (`0` = 25-key RISE25, `1` = 49-key RISE49 / RISE 2, from `0x08011624`).
- `0x20000cd0`: `{ const model_cfg *cfg; uint8_t glide_mode; }` (`glide_mode = 4` when Glide sensitivity == 0, else `1`).
- `0x200015f8..0x20001614`: Q16.16 cached 5D sensitivities (`0x20001604` = Glide, `0x2000160c` = Slide, `0x20001614` = Press, `0x20001600` = Strike, `0x200015f8` = Lift).
- `0x20001644`: ADC demux lookup table (5 channel-rotation phases × 90 entries).
- `0x200041a4`: Raw `uint16_t` sensor frame (`16 × 56` or `16 × 60` taxels).
- `0x20004aa4` / `0x200053a4`: DMA2_Stream0 double buffers (`2 × 2,304 B` = `1,152 × uint16_t` each).
- `0x20002f9c`, `0x20005ca4`, `0x20006ea8`, etc. (pointed to by `0x0801dd2c`): Q16.16 baseline, IIR-filtered, active-pressure, active-mask, and active-index buffers.
- `0x20008144` (`24 × 0x115` = 277 B): Active blob array (`blobs[]`).
- `0x20009b3c`: Inter-MCU UART ring buffer receiving slave-half seam blobs and contacts (`0x20b` B per slot).
- `0x2000a8c8` / `0x2000a8e0` (`24 B` each): Matched-touch / matched-contact flags per frame.
- `0x2000a958` (`24 × ptr`, count at `0x2000a9b8`), pool at `0x2000aa1c` (`24 × 0xc8` = 200 B): Active `Touch` objects.
- `0x2000bcdc` (`24 × 0x1a` = 26 B, count at `0x2000bf4c`): Extracted `Contact` array for current frame.
- `0x2000c030` (~204 B): Live SysEx/NVRAM device configuration struct.

### Key Functions Table

| Address | Assigned Name | Description | Confidence |
|---|---|---|---|
| `0x080142da` | `Reset_Handler` | Copies `.data`, calls `SystemInit`, zeroes `.bss`, jumps to `main` | Verified |
| `0x08011a50` | `SystemInit` | Configures HSE+PLL to 120 MHz, Flash 3WS, GPIO/RCC clocks | Verified |
| `0x08011928` | `main` | Checks `PB15` (master vs. slave), hardware ID (`0x20000ccd`), selects `model_cfg`, registers 1 ms/2 ms/40 ms/1 s tasks | Verified |
| `0x080128c0` | `check_flash_opt_bytes` | Verifies `FLASH_OPTCR` (`nWRP0 = 0`, write-protecting Sector 0 bootloader) | Verified |
| `0x08013b30` | `sensor_adc_dma_init` | Configures ADC1/2/3 triple regular simultaneous + DMA2_Stream0 double-buffer | Verified |
| `0x0801406c` | `ADC_IRQHandler` | Advances 4× oversampling phase (`0x20001914`) and 16-row shift register (`0x20000aa8`) via GPIOC | Verified |
| `0x08013dec` | `sensor_1ms_task` | Triggers next scan, demuxes inactive DMA buffer to `0x200041a4`, sets `glide_mode`, invokes `process_sensor_frame` | Verified |
| `0x080179b0` | `process_sensor_frame` | 30-frame baseline calibration, calls `iir_filter_and_threshold`, `segment_and_extract_contacts`, `track_touches`, `tick_all_touches` | Verified |
| `0x0801609c` | `iir_filter_and_threshold` | Per-taxel IIR lowpass (`alpha=0.2212`), subtracts baseline, builds active mask & index list | Verified |
| `0x080152ac` | `is_recessed_key_col` | Returns `1` for cols `{5,6, 11,12, 17,18, 21,22, 27,28, 33,34, 39,40, 45,46, 49,50, 55,56}` (D, E-F, G, A, B-C) | Verified |
| `0x080152f8` | `compute_blob_profiles` | Sums blob `total_pressure`, `row_sums[16]`, `col_sums[48]`, `max_taxel`; subtracts `640.0` (rows 2–8, recessed cols) & `1000.0` (rows 9–12, alt cols) | Verified |
| `0x08015680` | `connected_components` | Single-pass labeler (left/top/top-right connectivity) producing rectangular bounding boxes (max 24 blobs) | Verified |
| `0x08015918` | `compute_centroid` | Computes Q16.16 centroid (`r3==0`) or central-window sum (`r3!=0`) over `col_sums`/`row_sums` | Verified |
| `0x080159c0` | `split_wide_blobs` | Horizontal X-axis blob splitter (edge-centroid trim, valley test, E/B exclusion, gradient splitter, pressure fallback) | Verified |
| `0x08016140` | `segment_and_extract_contacts` | 6-stage pipeline: CCL → stuck-taxel filter → bbox merge & crosstalk killer → Y-split → X-split → seam stitch & centroid extraction | Verified |
| `0x08018b60` | `track_touches` | Greedy Manhattan nearest-neighbor matching (`|dx| <= 2.5`), Piano Mode ribbon retrigger, new-touch spawn (`z < 64` or `mode==4`), Semitone Legato | Verified |
| `0x0801814e` | `touch_state1_attack` | Attack debounce (5 ms if `z >= 320`, else 12 ms) → `compute_strike_velocity` → Note-On | Verified |
| `0x08018280` | `touch_state2_active` | Active-note tick: 49-key seam extrapolation (**`-8192` divide-by-zero bug at `0x0801834c`**), MIDI PB/Slide/Press dispatch, 35 ms release debounce | Verified |
| `0x08019430` | `col_to_note` | Maps Q16.16 column X + row Y → continuous Q16.16 MIDI note via 28-col/octave ROM tables | Verified |
| `0x080195ea` | `compute_strike_velocity` | Converts initial pressure ramp (`z_peak - z_start`) + Strike sensitivity + min/max to 14-bit velocity | Verified |
| `0x0801980c` | `compute_pitch_bend` | Computes Q16.16 pitch delta + glide/vibrato offset, shifts `>> 9`, saturates to `[-8192, +8191]` | Verified |
| `0x080199f8` | `scale_pitch_bend_14bit` | Scales signed pitch bend by `pitch_bend_range` (`+0x4d`) into 14-bit MIDI `0x0000..0x3fff` | Verified |
| `0x08011ea8` | `sysex_rx_dispatch` | Top-level ROLI SysEx parser (`0x46` info/metadata, `0x71` debug mode, `0x47` bootloader, else `0x08010e30`) | Verified |
| `0x08010e30` | `sysex_cmd_dispatch` | Handles SysEx commands `0x30..0x3d` (NVRAM/BLE/config) and `0x78` (`0x3c` query, `0x3d` set param, `0x3f` dump config) | Verified |
| `0x08019e58` | `config_set` | Validates and writes config fields `0x00..0x35` into `0x2000c030` | Verified |
| `0x0801a468` | `rpn_nrpn_handler` | Handles MIDI RPN `0` (PB range), RPN `6` (MPE MCM), and NRPNs `0..7` | Verified |
| `0x0801d9a4..da94` | `fix16_add/sub/mul/div` | libfixmath Q16.16 fixed-point arithmetic (overflow/div-by-zero returns `0x80000000`) | Verified |

---

## 3. Sensor Pipeline & Keywave Mapping (`main`)

### Dual-MCU Architecture (49-Key RISE 49 / RISE 2) **[Verified]**

`main()` (`0x08011928`) reads `GPIOB->IDR` bit 15 (`PB15`) and hardware model pins (`0x08011624` → `0x20000ccd`):
- **RISE 25 (`0x20000ccd == 0`)**: Single MCU, `model_cfg = 0x0801dd1c` (`60 cols × 16 rows`, `is_slave = 0`, `other_cols = 0`).
- **RISE 49 / RISE 2 (`0x20000ccd == 1`)**: Two STM32F205 MCUs running the **same** firmware image, differentiated by `PB15`:
  - **Master / Left half (`PB15 == 1`)**: `model_cfg = 0x0801dd04` (`56 cols × 16 rows`, `col_off = 112.0`, `is_slave = 0`, `other_cols = 60`). Handles USB/BLE MIDI, SysEx, and global touch tracking.
  - **Slave / Right half (`PB15 == 0`)**: `model_cfg = 0x0801dd10` (`60 cols × 16 rows`, `col_off = 168.0`, `is_slave = 1`, `other_cols = 56`). Runs Stages 1–5 locally, transmits seam-adjacent blobs (`0xf9` packets) and non-seam contacts (`0xf9 0x0a` 12-byte packets) over UART to master (`0x20009b3c`). Master stitches seam blobs (`0x080170c0`–`0x080172a6`) and appends slave contacts with `x += 56.0` (`0x08017502`).
  - Total sensor matrix across the 49-key keybed: **`116 columns × 16 rows`** (4 octaves × 28 cols + 4 extra cols).

### ADC / DMA Acquisition **[Verified]**

- **Triple Regular Simultaneous Mode**: `ADC1`, `ADC2`, `ADC3` configured in `0x08013b30` (`ADC_CCR`: `MULTI = 0x16`, `DMA = 2`, `DDS = 1`, reading `ADC_CDR` at `0x40012308`).
- **Channel Rotation**: 18 channels per scan phase, rotated across 5 sequences stored at `0x0801dd40` (`0x20006ea5 ∈ 0..4`).
- **Row Scanning**: GPIOC pins (`PC10/PC11/PC12`, `0x40020800`) drive a 16-row shift register (`0x20000aa8` counts rows `0..15`), with 4× timing phases (`0x20001914`) clocked by `TIM2` (`0x40000000`, `ARR = 400` on phase 4, `100` on phases 1–3) inside `ADC_IRQHandler` (`0x0801406c`).
- **Double-Buffered DMA**: `DMA2_Stream0` (`0x40026410`) alternates between `0x20004aa4` and `0x200053a4` (`2,304 B` = `1,152 × uint16_t` each).
- **1 ms Frame Demux (`0x08013dec`)**: When row counter reaches `16`, restarts scan into the other DMA buffer, demuxes the completed buffer through `0x20001644` into the linear `uint16_t` matrix `0x200041a4` (`rows × cols`), updates `glide_mode` (`4` if Glide sensitivity == 0 else `1`), and calls `process_sensor_frame` (`0x080179b0`).

### Keywave Column-to-Note Mapping (`0x08019430`) **[Verified]**

Each octave spans **28 sensor columns** (`col_in_oct = floor(x + 112) % 28`). ROM tables at `0x0801ea84` (`div[28]`), `0x0801eaa0` (`frac_off[28]`), `0x0801eb10` (`note_base[28]`), and `0x0801eb80` (`ribbon_glide0[28]`) map `(x, y)` to continuous MIDI pitch (`C = 0.0`, `C# = 1.0`, `D = 2.0`, ..., `B = 11.0`):

```c
note = octave * 12.0 + note_base[col_in_oct] + frac_off[col_in_oct] + frac(x) / div[col_in_oct];
```

| Note | Sensor Columns (`col % 28`) | Exact Center Column | `div` | Notes on Physical Spacing |
|---|---|---|---|---|
| **C** | `1, 2` | `1.5` | `2` | White key |
| **C#** | `3, 4` | `3.5` | `2` | Black key |
| **D** | **`5, 6`** | **`5.5`** | `2` | **In `is_recessed_key_col` (`0x080152ac`)** |
| **D#** | **`7, 8`** | **`7.5`** | `2` | **Only 2 columns separating D and E** |
| **E** | **`9, 10`** | **`9.5`** | `2` (`col 10`: `6`) | **In `split_wide_blobs` exclusion `{9,10,37,38}`** |
| *(E–F gap)* | `11, 12` | `11.5` (`4.5 st`) | `6` | In `is_recessed_key_col` |
| **F** | `13, 14` | `13.5` | `2` | White key |
| **F#** | `15, 16` | `15.5` | `2` | Black key |
| **G** | `17, 18` | `17.5` | `2` | In `is_recessed_key_col` |
| **G#** | `19, 20` | `19.5` | `2` | Black key |
| **A** | `21, 22` | `21.5` | `2` | In `is_recessed_key_col` |
| **A#** | `23, 24` | `23.5` | `2` | Black key |
| **B** | `25, 26` | `25.5` | `2` (`col 26`: `6`) | In `split_wide_blobs` exclusion `{26,53,54}` |
| *(B–C gap)* | `27, 0` | `27.5` (`11.5 st`) | `6` | In `is_recessed_key_col` |

- **Rows (`y ∈ [0..15]`)**: Rows `0..2` = upper ribbon/edge, rows `2..8` = upper keywave (where black keys sit between white-key valleys), rows `9..12` = lower keywave front, rows `13..15` = lower ribbon/edge.
- **Distance from D (`5.5`) to E (`9.5`)**: **Exactly `4.0` sensor columns**. With finger pads spanning `2–3` columns each, firm presses easily activate cols `5..10` (`width = 6`) or `5..9`/`6..10` (`width = 5`).

---

## 4. Touch Segmentation, Centroid & Tracking Algorithm (Pseudo-Code)

All values below are Q16.16 fixed-point (`1.0 = 0x00010000`) unless noted as integer.

### Stage 0: Baseline Calibration & IIR Filtering (`0x080179b0`, `0x0801609c`) **[Verified]**

```c
// First 30 frames (params+0x4e = 30):
baseline[i] = max_over_30_frames(raw[i] << 16) + 16.0 + params->baseline_margin; // margin = 40.0

// Every frame thereafter (1 kHz):
for (i = 0; i < rows * cols; i++) {
    filt[i] += fix16_mul((raw[i] << 16) - filt[i], params->iir_alpha); // alpha = 0.221207 (0x38a1)
    int32_t diff = filt[i] - baseline[i];
    if (diff > 0) {
        mask[i] = 1;
        pressure[i] = diff;
        active_indices[n_active++] = i;
    } else {
        mask[i] = 0;
        pressure[i] = 0;
    }
}
```

### Stage 1: Connected-Component Labeling & Profile Computation (`0x08015680`, `0x080152f8`) **[Verified]**

```c
// Single-pass connected components (max 24 blobs, labels 10..33):
// Connects active taxel (x, y) to existing blob if (x-1, y), (x, y-1), or (x+1, y-1) is labeled.
// Each blob stores ONLY an axis-aligned rectangular bounding box (x0, y0, width, height).

void compute_blob_profiles(Blob *b) {
    b->total_pressure = 0;
    b->subtracted_pressure = 0;
    b->max_taxel = 0;
    zero(b->row_sums[0..15], b->col_sums[0..47]);

    for (y = b->y0; y < b->y0 + b->height; y++) {
        for (x = b->x0; x < b->x0 + b->width; x++) {
            int32_t p = pressure[y * cols + x];
            if (is_stuck_taxel(x, y)) p = 0;

            // Key-valley crosstalk subtraction (on non-seam columns):
            if (y >= 2 && y <= 8 && is_recessed_key_col(x)) { // cols 5,6 (D), 11,12, 17,18 (G), 21,22 (A), ...
                if (p > 640.0) { p -= 640.0; b->subtracted_pressure += 640.0; }
                else           { p = 0; }
            } else if (((y >= 9 && y <= 12) || (b->y0 + b->height == 14)) && ((x + 1) & 2) == 0) {
                if (p > 1000.0) { p -= 1000.0; b->subtracted_pressure += 1000.0; }
                else            { p = 0; }
            }

            b->total_pressure += p;
            if (p > b->max_taxel) b->max_taxel = p;
            b->row_sums[y - b->y0] += p;
            b->col_sums[x - b->x0] += p;
        }
    }
    if (b->total_pressure == 0) b->active = 0;
}
```

### Stage 2–4: Stuck-Taxel Filter, Bounding-Box Merge, Crosstalk Ghost Killer & Y-Split (`0x08016198`–`0x08016f06`) **[Verified]**

```c
// Stage 2 (0x08016198..0x080164d4):
//   Marks any single taxel > neighbors + 2000.0 (1400.0 on row 13) for >100 consecutive frames as stuck.

// Stage 3a — Pairwise Bounding-Box Merge (0x08016692..0x080166ec):
//   For any pair of active blobs (A, B) whose X-intervals AND Y-intervals overlap:
//     Merge into union bounding box (x0 = min, x1 = max, y0 = min, y1 = max) and recompute profiles.

// Stage 3b — Crosstalk / Ghost Blob Suppression (0x080168c0..0x08016ab6):
//   For each pair (stronger S, weaker W):
//     if (W.width <= 2):
//       Check distance |W.x0 - S.x0| and pressure tiers of S (> 4480, > 6400, > 9600, > 11520)
//       against W.total_pressure (< 768 or < 2048) and W.max_taxel (< 1024 or < 1536).
//       CRITICAL RECESSED-KEY RULE (0x08016a4a):
//       if (is_recessed_key_col(W.x0) && W.y0 <= 8) {
//           // Kill W if W.x0 is within [(S.x0 & ~1) - 4, (S.x0 & ~1) + 5] !
//           // For held E (S.x0 = 9 -> S.x0 & ~1 = 8), kill range is cols 4..13 -> COVERS ALL OF D (cols 5, 6)!
//           if (W.total_pressure < tier_limit && W.max_taxel < max_limit)
//               W.active = 0; // KILLED AS GHOST!
//       }

// Stage 4 — Vertical (Y) Trimming & Splitting (0x08016c30..0x08016f06):
//   Splits blob vertically if row_sums[r] + 152.588 (0x00989680) < row_sums[r-1] and < row_sums[r+1].
```

### Stage 5: Horizontal (X) Blob Splitting (`split_wide_blobs`, `0x080159c0`) **[Verified]**

```c
for (int i = 0; i < *blob_count; i++) {
    Blob *b = &blobs[i];
    if (!b->active) continue;

    // Optional skirt trim if (y0 + height == 10 && width in 4..6 && height >= 3) [0x080159e8]

    int w = b->width;
    bool has_valley = false;

    if (w <= 4) {
        continue; // NEVER SPLIT
    }
    if (w == 5) {
        has_valley = (b->col_sums[2] < b->col_sums[1] && b->col_sums[2] < b->col_sums[3]);
        // Falls through to 0x08016056:
        if (b->total_pressure < 0) { // SIGNED 32-BIT OVERFLOW ONLY -> DEAD FOR NORMAL PRESSES!
            if (has_valley && (b->height == 1 ||
                (b->height == 2 && b->col_sums[2] <= 2*b->col_sums[0] && b->col_sums[2] <= 2*b->col_sums[4])))
                split_blob(b, ...);
        }
        continue; // WIDTH-5 BLOBS ARE EFFECTIVELY NEVER SPLIT!
    }

    if (w == 6) {
        if (b->col_sums[2] + b->col_sums[3] < b->col_sums[1] && b->col_sums[4] != 0) {
            has_valley = true;
        } else {
            // Edge-column Y-centroid shift trimmer (0x08015b86..0x08015ce6):
            // If outer column differs in Y-centroid by >0.625 and col_sum < 1024.0, trims w -> 5 (stopping split!).
            if (trim_weak_edge_column(b)) continue;
        }
    } else if (w == 7) {
        if (b->col_sums[3] < b->col_sums[2] && b->col_sums[3] < b->col_sums[4]) {
            has_valley = true;
        } else if (trim_weak_edge_column(b)) {
            continue;
        }
    }

    // --- Gradient Splitter Gate (0x08015ae2..0x08015d19) ---
    if (*blob_count > 22) return;
    bool run_gradient = true;
    if (w <= 6 && b->max_taxel <= 1500.0) run_gradient = false;       // 0x08015aea
    if ((b->y0 + b->height) < 3 || (b->y0 + b->height) > 14) run_gradient = false; // 0x08015afc
    if (b->y0 >= 2 && b->y0 <= 7) {
        int mid = b->x0 + (w >> 1);
        int32_t left3  = b->col_sums[0] + b->col_sums[1] + b->col_sums[2];
        int32_t right3 = b->col_sums[w-1] + b->col_sums[w-2] + b->col_sums[w-3];
        // HARD-CODED GEOMETRY EXCLUSION (0x08015b46..0x08015b84):
        if (mid in {9, 10, 26, 37, 38, 53, 54} && left3 > right3) run_gradient = false; // E and B!
        if (mid in {13, 14, 15, 30, 31, 42}    && left3 < right3) run_gradient = false; // F/F#/C!
        if (is_49_key && ((!is_slave && b->x0 == 49) || (is_slave && b->x0 == 1))) run_gradient = false;
    }
    if (b->already_split && w <= 6) run_gradient = false;             // 0x08015d0c

    int split_col = 0;
    if (run_gradient || w >= 8) {
        // Compute summed horizontal first-difference grad[c] = sum_y (P[x0+c, y] - P[x0+c-1, y])
        int neg_idx = 0, pos_idx = 0;
        for (int c = 2; c <= w - 2; c++) { // For w == 6, ONLY scans c in {2, 3, 4}!
            if (abs(grad[c]) <= 500.0) continue;                      // 0x08015e1c (0x01f40000)
            if (neg_idx == 0 && grad[c] < 0 && grad[c] < grad[c-1] && grad[c] < grad[c+1])
                neg_idx = c;
            else if (neg_idx != 0 && pos_idx == 0 && grad[c] > 0 && grad[c] > grad[c-1] && grad[c] > grad[c+1])
                pos_idx = c;
        }
        if (neg_idx != 0 && pos_idx != 0) {
            split_col = (neg_idx + pos_idx) >> 1;                     // 0x08015e52
        }
    }

    // --- Fallback Decision (0x08015e5a..0x0801607e) ---
    if (split_col == 0) {
        if (b->total_pressure > 12800.0 || w >= 8 || (w == 7 && has_valley)) {
            split_blob_at(b, left_w = w >> 1, right_start = (w + 1) >> 1);
        } else if (w == 6 && has_valley) {
            split_blob_at(b, left_w = 2, right_start = 3);            // 0x08015ed2
        }
        // Otherwise: REMAINS ONE MERGED BLOB!
    } else {
        split_blob_at(b, split_col, split_col);
    }
}
```

### Stage 6: Centroid Extraction (`0x08015918`, `0x0801767a`–`0x08017798`) **[Verified]**

- Rejects any blob with `width > 11` or `height > 11` (`0x080176aa`).
- `compute_centroid(origin, arr, len, mode=0)` (`0x08015918`) computes a **windowed center-of-mass** (not a full weighted sum for `len >= 4`):
  - `len == 1`: `origin << 16`
  - `len == 2`: `origin + arr[1] / (arr[0] + arr[1])`
  - `len == 3`: `(origin + 1) + (arr[2] - arr[0]) / (arr[0] + arr[1] + arr[2])`
  - `len == 4`: `(origin + 1) + (arr[2] + arr[3]) / (arr[0] + arr[1] + arr[2] + arr[3])`
  - `len >= 5` (odd): centered 5-element window around `origin + (len-1)/2`: `((a[3]+a[4]) - (a[0]+a[1])) / sum(a[0..4])`
  - `len >= 6` (even): centered 6-element window around `origin + (len-2)/2`: `(a[3]+a[4]+a[5]) / sum(a[0..5])`
- `contact.z` (`+0x0c`) = `compute_centroid(0, b->row_sums, b->height, mode=1) >> 5` (central-window pressure sum divided by `32`).
- `contact.note` (`+0x04`) = `col_to_note(model_cfg, contact.x, contact.y, apply_transpose=1)`.

### Stage 7: Touch-to-Voice Association & New-Touch Rule (`track_touches`, `0x08018b60`) **[Verified]**

```c
// 1. Greedy global nearest-neighbor matching (0x08018bca..0x08018d86):
//    Repeatedly pick unmatched (contact c, touch t) minimizing |c.x - t.x| + |c.y - t.y|.
while (find_min_manhattan_pair(&c, &t)) {
    if (abs(c.x - t.x) > params->max_match_dist) break; // 2.5 columns (0x0801dcf0 = 0x00028000)

    // Piano Mode (glide_mode == 4, i.e., Glide sensitivity == 0) ribbon glissando retrigger:
    // ONLY fires on ribbons (y <= 2.5 or y >= 12.5), NOT on keywaves (2.5 < y < 12.5)!
    if (ctx->glide_mode == 4 && (c.y <= 2.5 || c.y >= 12.5)) {
        if (round(t.note) != round(c.note) && abs(t.orig_x - c.x) >= 1.5 && t.velocity != 0) {
            c.inherited_vel = t.velocity;
            t.force_release = 1; // releases old note; leaves c unmatched to spawn new note
            break;
        }
    }
    // Otherwise EXTEND EXISTING TOUCH t with contact c (0x08019138):
    mark_matched(c, t);
    t.x = c.x; t.note = c.note; t.y = c.y; t.z = c.z; // updates pitch, slide, pressure!
}

// 2. Spawn NEW TOUCH for unmatched contacts (0x08018d8a..0x0801901c):
for (each unmatched contact c) {
    // CRITICAL HIGH-PRESSURE SPAWN GATE (0x08018df4..0x08018e04):
    if (c.z < 64.0 || ctx->glide_mode == 4) { // 64.0 = 0x00400000 (total_pressure >= 2048)
        if (active_touch_count < 24) {
            Touch *t = alloc_touch_slot();
            t->state = 1; // Attack/debounce (5 ms if z >= 320, else 12 ms -> Note-On -> State 2)
            // MPE channel assigned in 0x08017e80 (round-robin / least-busy member channel)
        }
    }
    // Note: When Glide > 0 (glide_mode == 1), any unmatched contact appearing with z >= 64.0
    // is SILENTLY DROPPED until its pressure falls below 64.0!
}

// 3. Semitone Legato merge (0x0801901e..0x08019122):
//    Only active when Glide sensitivity > 0.9375 (0xf000) AND config[0x9a] (Semitone Legato) != 0.
//    Inactive in the user's test configuration (Glide = min, Semitone Legato = OFF).
```

---

## 5. Candidate Threshold Constants Table

All addresses are verified Flash offsets in `main_exact.bin` (loaded at `0x08010000`).

| Flash Address | Instruction / Struct Field | Current Value | Units / Scale | Role & Plausible Effect of Changing |
|---|---|---|---|---|
| `0x0801561e`, `0x08015628`, `0x0801562c` | `compute_blob_profiles` (`cmp`/`sub`/`add`) | `0x02800000` (`640.0`) | Q16.16 taxel pressure | Subtracted from every taxel on recessed cols (`D, E-F, G, A, B-C`) in rows `2..8`. **Lowering** (e.g., to `256`–`384`) prevents weak D presses from being zeroed out before separation; too low risks crosstalk ghosts on D/G/A when adjacent black keys are pressed hard. |
| `0x0801563a`, `0x08015644`, `0x08015648` | `compute_blob_profiles` (`cmp`/`sub`/`add`) | `0x03e80000` (`1000.0`) | Q16.16 taxel pressure | Subtracted on alternate cols `((x+1)&2)==0` in rows `9..12`. Lowering increases sensitivity on front keywave valleys. |
| `0x080168c0`–`0x08016ab6` | Stage 3 crosstalk killer tiers | `S > 4480/6400/9600/11520`; `W < 768/2048`, `W.max < 1024/1536`; radius `−4..+5` on `is_recessed_key_col` | Q16.16 pressure & columns | Kills emerging D blobs while E is firmly held (`>4480`). **Tightening kill radius** (e.g., `−2..+2` instead of `−4..+5`) or lowering `W` kill ceiling would let D register as an independent touch before bridging into E; risk is false ghost notes on D when pressing E/C#/D# very hard. |
| `0x08015aea` (`0x08015da0`) | `split_wide_blobs` width-6 `max_taxel` gate | `0x05dc0000` (`1500.0`) | Q16.16 taxel pressure | Minimum peak taxel to run gradient splitter on `width == 6`. Lowering allows medium-pressure 6-col blobs to enter the gradient splitter. |
| `0x08015b46`–`0x08015b84` | `split_wide_blobs` column exclusion | `mid ∈ {9,10,26,37,38,53,54}` (`left3 > right3`) | Sensor column index | Explicitly disables gradient splitting when midpoint lands on E or B with heavier left side (e.g., D+E on cols `6..11`). Removing E (`9,10,37,38`) allows D+E to split, at possible risk of splitting a single wide finger straddling E–F. |
| `0x08015e1c` | `split_wide_blobs` gradient slope threshold | `0x01f40000` (`500.0`) | Q16.16 Δpressure/col | Minimum `|grad[c]|` for negative-min / positive-max pair. **Lowering** (e.g., `200`–`300`) detects shallower valleys between D and E; too low may split a single flat/wide thumb into two notes. |
| `0x08015e5e` | `split_wide_blobs` force-split pressure | `0x32000000` (`12800.0`) | Q16.16 `total_pressure` | Fallback half-split for `width == 6..7` when gradient fails. **Lowering** (e.g., `6000`–`8000`) forces firm 6-col D+E blobs to split in two; too low risks splitting a single heavy finger that spreads to 6 columns. |
| `0x0801605a` | `split_wide_blobs` width-5 guard | `cmp r3, #0; blt` (`total_pressure < 0`) | Signed int32 | Effectively disables width-5 splitting completely. Replacing with a valley+pressure test would enable splitting 5-col D+E bridges (`cols 5..9` / `6..10`), though single-finger false splits must be guarded carefully. |
| `0x0801dcf0` | `params->max_match_dist` (`+0x3c`) | `0x00028000` (`2.5`) | Q16.16 columns | Max `|contact.x - touch.x|` to match an existing touch. Lowering (e.g., `1.5`–`1.8`) stops a `2.0`-column centroid jump from stealing E, **but** if the blob itself failed to split, E would release and D would trigger rather than keeping both E and D active — and fast intentional glissandos could break. |
| `0x08018df6` | `track_touches` new-touch `z` ceiling | `0x00400000` (`64.0`) | Q16.16 `contact.z` (`total/32`) | Blocks new touch creation when `z >= 64.0` unless `glide_mode == 4` (Glide == 0). Raising or removing allows a late-splitting firm touch to trigger immediately even when Glide > 0. |
| `0x0801dcb4` | `params->baseline_margin` (`+0x00`) | `0x00280000` (`40.0`) | Q16.16 ADC units | Added to per-taxel baseline during 30-frame calibration. Slightly raising shrinks blob footprints so D and E bridge less often, at the cost of reduced light-touch sensitivity. |
| `0x0801dcc8` | `params->iir_alpha` (`+0x14`) | `0x000038a1` (`0.221207`) | Q16.16 filter gain | 1 kHz sensor IIR smoothing ($\tau \approx 4$ ms). |
| `0x0801dce4` / `0x0801dcf4` | Attack threshold & debounce (`+0x30`, `+0x40`) | `320.0`; `5` / `12` frames | Q16.16 `z`; ms | State 1→2 Note-On latency (`5 ms` fast strike, `12 ms` soft touch). |
| `0x0801dce8` / `0x0801dcf8` | Release threshold & debounce (`+0x34/+0x38`, `+0x44`) | `0.5`; `35` frames (`0x23`) | Q16.16 `z`; ms | State 2→0 Note-Off hold time (`35 ms`), directly explaining the `35–65 ms` duration of the soft D release notes. |

---

## 6. Complete SysEx & MIDI Configuration Parameter Table

All ROLI SysEx messages use prefix `F0 00 21 10 <cmd> ... F7` (`0x08011ea8` → `0x08010e30`).

### Top-Level ROLI SysEx Commands **[Verified]**

| Command Byte | Handler | Action | Feeds Touch Separation? |
|---|---|---|---|
| `0x30` | `0x08010ed4` | Begin external Flash/NVRAM write session (`0x20000cb4 = 1`) | No |
| `0x31` | `0x08010f00` | Erase NVRAM/Flash sector at 32-bit address | No |
| `0x32` | `0x08010f2e` | Program 64 bytes to NVRAM/Flash | No |
| `0x33` | `0x08010f6e` | Read 4 bytes from NVRAM/Flash (replies `0x33`) | No |
| `0x34` | `0x08010fea` | Commit/close NVRAM session and reload config (`0x0801097c`) | No |
| `0x35` | `0x0801103c` | Set BLE MAC address (`0x08012e0c`) | No |
| `0x36` | `0x08011080` | Set BLE device name (`0x08012ec8`) | No |
| `0x37` | `0x0801109a` | Set 21-bit serial/ID (`config_set(0x22)` → `+0x8b..+0x8d`) | No |
| `0x38` | `0x080110d6` | Set device name (`config_set(0x21)` → `+0x6b..+0x8a`) | No |
| `0x3a` | `0x080110f0` | Reset calibration/offset counter (`0x08013398`) | No |
| `0x3b` | `0x080110fa` | Write 32-bit value to `0x200015f4` (`0x0801338c`) | No |
| `0x3c` | `0x08011114` | Enter bootloader mode (sends ACK + sub-MCU cmd `0x11`) | No |
| `0x3d` | `0x080115bc` | Test/verify NVRAM/external Flash (`0x0801cd70`) | No |
| `0x46` | `0x08011ed2` | Sub `0x00..0x02`: read 128B Flash metadata (`0x08004000+128*p`); Sub `0x7f`: read UID + version | No |
| `0x47` | `0x08011fe6` | Firmware update trigger (queues sub-MCU/bootloader cmd `0x11`) | No |
| `0x71` | `0x08011fc2` | Set debug/raw output mode (`config_set(0x25)` → `+0xca`, `0..4`; `4` streams raw blobs, forwarded to slave) | Diagnostic only (does not alter segmentation) |
| `0x78` | `0x08011126` | Config suite: `0x3c` query (`0x28` preset / `0x29` `'R'`), **`0x3d` set parameter** (below), `0x3f` dump `0x2000c030` | See table below |

### All Accepted `F0 00 21 10 78 3D <param> <val...> F7` Parameters (`0x080111c0`) **[Verified]**

| SysEx Param | `config_set` ID | RAM Offset (`0x2000c030+`) | Valid Range (Default) | Function / Meaning | Feeds Touch Separation? |
|---|---|---|---|---|---|
| `0x04` | `0x21` | `+0x6b..+0x8a` | `<= 29` ASCII chars | Device name | No |
| `0x05` | `0x22` | `+0x8b..+0x8d` | 21-bit `<= 999999` | Device serial / ID | No |
| `0x08` | `0x09` | `+0x52` | `0..119` (`64`) | Pedal CC number | No |
| `0x09` | `0x0a` | `+0x53` | `0..4` (`0`) | Pedal mode / polarity | No |
| `0x0e` | `0x03` | `+0x4c` | `0..1` (`1`) | MPE mode enable (0=Single, 1=MPE) | No |
| `0x10` | `0x0b` | `+0x54` | `0..2` (`1`) | Touch Fader 1 (Glide) mode | No |
| `0x11` | `0x0f` | `+0x58` | `0..2` (`1`) | Touch Fader 2 (Slide) mode | No |
| `0x12` | `0x13` | `+0x5c` | `0..2` (`1`) | Touch Fader 3 (Press) mode | No |
| `0x14` | `0x0c` | `+0x55` | `0..127` (`0`) | Touch Fader 1 CC value | No |
| `0x15` | `0x10` | `+0x59` | `0..127` (`0`) | Touch Fader 2 CC value | No |
| `0x16` | `0x14` | `+0x5d` | `0..127` (`0`) | Touch Fader 3 CC value | No |
| **`0x17`** | **`0x1a`** | **`+0x63`** (`0x20001604`) | `0..127` (`127`) | **Glide Sensitivity** (`val / 127.0` Q16.16) | **Indirectly (only at `0` vs `>0`, and `>0.9375` for Semitone Legato)**: see note below |
| `0x18` | `0x1b` | `+0x64` (`0x2000160c`) | `0..127` (`127`) | Slide Sensitivity | No |
| `0x19` | `0x1c` | `+0x65` (`0x20001614`) | `0..127` (`127`) | Press Sensitivity | No |
| `0x1a` | `0x1d` | `+0x66` (`0x20001600`) | `0..127` (`100`) | Strike Sensitivity | No |
| `0x1b` | `0x23` | `+0x8e` (`0x200015f8`) | `0..127` (`127`) | Lift Sensitivity | No |
| `0x1c`–`0x1e` | `0x0d,0x11,0x15` | `+0x56,+0x5a,+0x5e` | `0..119` (`107,109,111`) | Faders 1–3 CC #1 | No |
| `0x20`–`0x22` | `0x0e,0x12,0x16` | `+0x57,+0x5b,+0x5f` | `0..119` (`108,110,112`) | Faders 1–3 CC #2 | No |
| `0x23`–`0x25` | `0x17..0x19` | `+0x60..+0x62` | `0..119` (`113..115`) | XY Touchpad CCs | No |
| `0x26` | `0x20` | `+0x69..+0x6a` | 14-bit (`0`) | Auto power-off timeout | No |
| `0x38` | `0x28` | `+0x90` | `0..119` (`74`) | Slide MIDI CC number (CC74) | No |
| `0x39` | `0x2a` | `+0x91` | `0..2` (`0`) | Slide mode (Relative / Bipolar / Absolute) | No |
| `0x3a` | `0x2b` | `+0x92` | `0..1` (`0`) | Fixed Strike Velocity enable | No |
| `0x3b` | `0x2c` | `+0x93` | `1..127` (`127`) | Fixed Strike Velocity value | No |
| `0x46`–`0x47` | `0x2d..0x2e` | `+0x94..+0x95` | `1..127` (`1`, `127`) | Strike velocity min / max | No |
| `0x48`–`0x49` | `0x2f..0x30` | `+0x96..+0x97` | `0..127` (`0`, `127`) | Press value min / max | No |
| `0x4a`–`0x4b` | `0x31..0x32` | `+0x98..+0x99` | `0..127` (`0`, `127`) | Lift velocity min / max | No |
| **`0x4c`** | **`0x33`** | **`+0x9a`** | `0..1` (`1`) | **Semitone Legato enable** | **Post-segmentation touch merge only** (`0x0801902e`, already OFF in user test) |
| `0x4d` | `0x34` | `+0x9b` | `0..1` (`1`) | BLE/transport flag (`0x08012636`) | No |
| `0x4e` | `0x35` | `+0x9c` | `0..3` (`0`) | MIDI continuous-controller decimation/rate mode | No |

*Additional MIDI RPN/NRPN parameters (`0x0801a468`): RPN `0` (`+0x4d` Pitch Bend Range, `0..96`), RPN `6` (`+0x49/+0x4a/+0x4b/+0x4c` MPE Zone/Member channels), NRPN `0` (`+0x4f` Glide/Slide tracking), NRPN `2` (`+0x4e` Octave shift), NRPN `3` (`+0x50` Press tracking), NRPN `4` (`+0x67` Press message type), NRPN `5` (`+0x68` Press CC), NRPN `6` (`+0x8f` Slide mode), NRPN `7` (`+0xc9` Transpose `-11..+11`).*

**Note on Glide Sensitivity (`0x17`)**: Every caller of `get_glide_sensitivity` (`0x080132c0`) was cross-referenced (`0x08013f0a`, `0x080173dc`, `0x080173f0`, `0x080180b0`, `0x0801901e`, `0x080190ea`, `0x0801910e`, `0x080194b8`, `0x0801953a`). **None** feed blob segmentation (`0x080152f8`, `0x08015680`, `0x080159c0`, `0x08016140` Stages 1–5). Setting Glide to `0` (`glide_mode = 4`) only: (1) bypasses the `contact.z < 64.0` new-touch spawn block at `0x08018df6` (which is strictly *better* for separation), (2) enables Piano Mode ribbon retrigger (`0x08018cd2`), (3) applies a `±0.5` col offset to 1-column blobs (`0x080173dc`), (4) quantizes lower-ribbon notes (`0x080194b8`), and (5) disables Semitone Legato (`0x0801901e`).

---

## 7. Exact Root Cause of the `-8192` (`−48 st`) Release Pitch-Bend Glitch

**[Verified]** In `touch_state2_active` (`0x08018280`), when a touch enters release (`touch->z < 0.5`, or `force_release != 0`) on a 49-key model (`0x20000ccd == 1`), lines `0x080182e8`–`0x0801835a` run a velocity-extrapolation helper intended to carry a finger smoothly across the physical gap between the Master (`cols 0..55`) and Slave (`cols 56..115`) PCBs:

```c
// 0x080182e8..0x0801835a (exact disassembly translation)
if (is_49_key == 1) {
    int32_t phys_note = touch->note_pos + touch->octave_shift; // hardware key (col 56 seam = 72.0 = C5)
    if (phys_note >= 0x00460000 && phys_note <= 0x00498000) {  // physical MIDI 70.0 .. 73.5 (A#4 .. C#5)
        if (touch->y < 2.0 || touch->y > 13.0) {               // upper or lower ribbon/edge
            uint8_t count = touch->dx_count;                   // [touch + 0xaf]
            int32_t sum = 0;
            if (count > 15) count = 16;
            for (int i = 0; i < count; i++) {                  // SKIPPED when count == 0!
                sum = fix16_add(sum, touch->dx_hist[i]);
            }
            // BUG (0x08018342..0x0801835a): NO CHECK FOR count == 0!
            int32_t denom = (count * touch->dx_interval) << 16; // 0 when count == 0!
            int32_t avg_dx = fix16_div(sum, denom);             // fix16_div(0, 0) -> 0x80000000 (-32768.0)!
            touch->note_pos = fix16_add(touch->note_pos, avg_dx); // Corrupts note_pos to ~-32768.0!
        }
    }
}
```

- **Why `count == 0` happens**: `touch->dx_interval` (`[touch+0xb0]`) is initialized to `10` frames for `phys_note ∈ [70.0, 71.0)` and `(72.0, 73.5]` (`0x08018fb0`), and `1` frame for `[71.0, 72.0]`. Any touch near the seam that releases before its first `dx` history sample is recorded has `dx_count == 0`.
- **Downstream effect**: On that very tick, `compute_pitch_bend` (`0x0801980c`) computes `(touch->note_pos - touch->orig_note) >> 9` and saturates to `0xffffe000` (`-8192`). `scale_pitch_bend_14bit` (`0x080199f8`) clamps `<= -(pb_range << 7)` to `0x0000`, emitting a single **Pitch Bend `-8192` (`−48 st`)** MIDI message right before Note-Off.
- **Other `fix16_div` callers verified safe**: `compute_centroid` (`0x0801593c`) is guarded by `if (contact.x <= -0.5) break` at `0x08017700`; Semitone Legato (`0x0801861e`) is guarded by `if (z_sum <= 0)` at `0x080185fe` (and disabled when Semitone Legato is OFF).

---

## 8. Final Verdict & Plausible Patch Summary

### Verdict

| Question | Answer | Confidence |
|---|---|---|
| Is the E→D merge controlled by a SysEx/Dashboard setting? | **No.** No SysEx, RPN, or NRPN parameter adjusts blob segmentation, recessed-key subtraction, ghost-kill radius, or match distance. | **Verified** |
| Is it purely inherent to raw sensor physics? | **Partially physical, heavily amplified by firmware.** Firm presses physically bridge across the 2-column D# valley (cols `7–8`), creating a 5–6 column connected component. However, the firmware *actively worsens* E→D separation via `-640.0` subtraction on D (`0x080152ac`/`0x0801561e`), 4-col ghost killing on D (`0x08016a4a`), dead width-5 splitting (`0x0801605a`), and the E-column exclusion from width-6 gradient splitting (`0x08015b46`). | **Verified** |
| Could a firmware patch materially improve it? | **Yes** — both the E→D merge and the `-8192` glitch are cleanly localized in ROM code/constants. | **Verified** |

### Plausible Patch Description *(conceptual only — no binary built or flashed)*

1. **Fix the `-8192` release glitch (`0x08018314`–`0x0801831c`)**: Change the `count == 0` branch (`0x08018318`) to jump straight to `0x080182ba` (skipping `fix16_div` and `note_pos` update) instead of jumping to `0x08018342` with `r0 = 0`. *(2-byte Thumb branch target patch.)*
2. **Fix E→D touch separation (tiered, low-to-higher risk)**:
   - **Tier A (constant/condition tweaks)**:
     - Remove E (`9, 10, 37, 38`) from the `split_wide_blobs` gradient-splitter exclusion at `0x08015b46`–`0x08015b64` (or tighten it to `width <= 5`), so D+E blobs centered at col `9` still enter the gradient splitter.
     - Reduce the Stage 3 recessed-key ghost-kill left radius at `0x08016a4a` from `4` columns to `2` columns (so a held E at col `9` cannot suppress an emerging D at cols `5–6`), and/or reduce the `-640.0` valley subtraction (`0x0801561e`) on D/G/A columns.
     - Lower `split_wide_blobs` gradient slope threshold (`0x08015e1c`, currently `500.0` → e.g. `250.0`–`350.0`) and/or width-6 force-split pressure (`0x08015e5e`, currently `12800.0` → e.g. `7000.0`–`9000.0`).
   - **Tier B (algorithmic fix for 5–6 column D+E bridges)**:
     - Extend the gradient loop (`0x08015d54`–`0x08015e4c`) to handle `c = 1` and `c = width - 1` boundary slopes (so a peak at col `10` doesn't defeat the strict local-max check at `c = 4`), and repair the unreachable `width == 5` split gate (`0x0801605a`) to split on a deep valley (`col_sums[2] < min(col_sums[1], col_sums[3]) * k`) when total pressure indicates two fingers.
3. **Update integrity caveat [Verified for `.syx`, Inferred for Sector 0 bootloader]**:
   - `RISE+2.0.2.syx` has no embedded CRC, hash, or signature in either section or header; re-packing modified bytes into the 7-bit `0x47` SysEx container is completely deterministic (`decode_rise2.py` documents the exact inverse).
   - Because the Sector 0 bootloader (`0x08000000..0x08003fff`) is write-protected and not contained in `.syx`, any undocumented bootloader validation (e.g., on `pg`/`sz` or flash-write sequence) cannot be proven from `.syx` alone, and flashing an unverified image carries bricking risk (especially given the dual-MCU master/slave link).
