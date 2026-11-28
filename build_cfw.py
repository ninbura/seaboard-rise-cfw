#!/usr/bin/env python3
"""
ROLI Seaboard RISE 2 Custom Firmware (CFW) patcher and byte-exact .syx repacker.

Reverses decode_rise2.py deterministically, applies verified Thumb-2 binary patches
to the RISE STM32 (`main`) image while keeping RISE SUB (`sub`) byte-identical,
and validates every generated .syx via round-trip decode and llvm-objdump diff.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from decode_rise2 import EXPECTED_SHA256, ROLI_MANUF, decode_container

MAIN_BASE = 0x08010000
PKT_7BIT_MAX = 128  # 16 * 8 = 128 7-bit bytes = 112 decoded bytes per full 0x47 packet


def pack_8to7_msb(data: bytes) -> tuple[bytes, int]:
    """
    Pack 8-bit bytes into MSB-first 7-bit MIDI SysEx bytes in 7-byte -> 8-byte blocks.
    Returns (packed_bytes, trailing_zero_pad_count).
    """
    rem = len(data) % 7
    pad = (7 - rem) % 7
    padded = data + (b"\x00" * pad)
    out = bytearray()
    for off in range(0, len(padded), 7):
        val = int.from_bytes(padded[off : off + 7], "big")
        block = [(val >> (7 * i)) & 0x7F for i in range(7, -1, -1)]
        out.extend(block)
    return bytes(out), pad


def encode_section(
    header_bytes: bytes,
    image_bytes: bytes,
    empty_0x47_count: int,
    end_marker: bytes,
) -> bytes:
    """Encode one firmware section (128B header + image) into ROLI 0x47/0x48 SysEx messages."""
    if len(header_bytes) != 128:
        raise ValueError(f"Header must be 128 bytes, got {len(header_bytes)}")
    raw_section = header_bytes + image_bytes
    packed, _ = pack_8to7_msb(raw_section)

    out = bytearray()
    # Leading empty 0x47 pings (3 in stock RISE+2.0.2.syx)
    for _ in range(empty_0x47_count):
        out.extend(b"\xf0" + ROLI_MANUF + b"\x47\xf7")

    # 128-byte 0x47 data packets (last packet is remainder, always multiple of 8)
    for off in range(0, len(packed), PKT_7BIT_MAX):
        chunk = packed[off : off + PKT_7BIT_MAX]
        out.extend(b"\xf0" + ROLI_MANUF + b"\x47" + chunk + b"\xf7")

    # 0x48 section end marker
    out.extend(b"\xf0" + ROLI_MANUF + b"\x48" + end_marker + b"\xf7")
    return bytes(out)


def encode_container(sections: list[dict]) -> bytes:
    """Repack decoded sections back into a complete .syx file."""
    out = bytearray()
    for sec in sections:
        out.extend(
            encode_section(
                header_bytes=sec["header_bytes"],
                image_bytes=sec["image"],
                empty_0x47_count=sec["empty_0x47_count"],
                end_marker=bytes.fromhex(sec["end_marker"]),
            )
        )
    return bytes(out)


@dataclass(frozen=True)
class BytePatch:
    addr: int
    expected: bytes
    replacement: bytes
    desc: str


# Verified Thumb-2 modified-immediate encodings (all checked with llvm-mc -triple=thumbv7m-none-eabi)
RECESSED_SUB_ENCODINGS = {
    # cmp.w r1, #imm ; sub.w r1, r1, #imm ; add.w r0, r0, #imm
    640: (bytes.fromhex("b1f1207f"), bytes.fromhex("a1f12071"), bytes.fromhex("00f12070")),
    320: (bytes.fromhex("b1f1a07f"), bytes.fromhex("a1f1a071"), bytes.fromhex("00f1a070")),
    256: (bytes.fromhex("b1f1807f"), bytes.fromhex("a1f18071"), bytes.fromhex("00f18070")),
}

GRAD_THRESH_ENCODINGS = {
    # cmp.w r1, #imm at 0x08015e1c
    500: bytes.fromhex("b1f1fa7f"),
    320: bytes.fromhex("b1f1a07f"),
    256: bytes.fromhex("b1f1807f"),
    200: bytes.fromhex("b1f5480f"),
}

FORCE_SPLIT_ENCODINGS = {
    # cmp.w r3, #imm at 0x08015e5e
    12800: bytes.fromhex("b3f1485f"),
    8192: bytes.fromhex("b3f1005f"),
    7168: bytes.fromhex("b3f1e05f"),
}

SPAWN_Z_MAX_ENCODINGS = {
    # cmp.w r2, #imm at 0x08018df6 (track_touches spawn gate)
    # cmp.w r6, #imm at 0x08019a44 (touch_update_z_filters z_offset subtraction gate — MUST match!)
    64: (bytes.fromhex("b2f5800f"), bytes.fromhex("b6f5800f")),
    192: (bytes.fromhex("b2f5400f"), bytes.fromhex("b6f5400f")),
    256: (bytes.fromhex("b2f1807f"), bytes.fromhex("b6f1807f")),
    320: (bytes.fromhex("b2f1a07f"), bytes.fromhex("b6f1a07f")),
}

LEGATO_ST_ENCODINGS = {
    # cmp.w r3, #imm at 0x080190dc (Semitone Legato merge radius in Q16.16 semitones)
    "1.5": bytes.fromhex("b3f5c03f"),    # 0x18000 = 1.500 st (stock)
    "1.125": bytes.fromhex("b3f5903f"),  # 0x12000 = 1.125 st
}


def build_patch_list(
    *,
    fix_8192_div0: bool = False,
    spawn_z_max: int | None = None,
    legato_max_st: str | None = None,
    allow_e_split: bool = False,
    ghost_left_radius: int | None = None,
    recessed_sub: int | None = None,
    grad_thresh: int | None = None,
    force_split_p: int | None = None,
    max_taxel_gate: int | None = None,
) -> list[BytePatch]:
    patches: list[BytePatch] = []

    if fix_8192_div0:
        # 0x0801831c: b 0x08018342 (e011) -> b 0x080182ba (e7cd)
        # Skips fix16_div(0, 0) when touch->dx_count == 0 on 49-key seam release.
        patches.append(
            BytePatch(
                addr=0x0801831C,
                expected=bytes.fromhex("11e0"),
                replacement=bytes.fromhex("cde7"),
                desc="Fix -8192 divide-by-zero: branch to 0x080182ba when dx_count == 0",
            )
        )

    if spawn_z_max is not None:
        if spawn_z_max not in SPAWN_Z_MAX_ENCODINGS:
            raise ValueError(f"Unsupported spawn_z_max {spawn_z_max}; choose from {sorted(SPAWN_Z_MAX_ENCODINGS)}")
        exp_spawn, exp_zoff = SPAWN_Z_MAX_ENCODINGS[64]
        rep_spawn, rep_zoff = SPAWN_Z_MAX_ENCODINGS[spawn_z_max]
        patches.extend(
            [
                BytePatch(
                    addr=0x08018DF6,
                    expected=exp_spawn,
                    replacement=rep_spawn,
                    desc=f"Raise track_touches new-touch contact.z ceiling 64.0 -> {spawn_z_max}.0",
                ),
                BytePatch(
                    addr=0x08019A44,
                    expected=exp_zoff,
                    replacement=rep_zoff,
                    desc=f"Sync touch_update_z_filters z_offset gate 64.0 -> {spawn_z_max}.0 (prevents low vel/pressure)",
                ),
            ]
        )

    if legato_max_st is not None:
        if legato_max_st not in LEGATO_ST_ENCODINGS:
            raise ValueError(f"Unsupported legato_max_st {legato_max_st}; choose from {sorted(LEGATO_ST_ENCODINGS)}")
        patches.append(
            BytePatch(
                addr=0x080190DC,
                expected=LEGATO_ST_ENCODINGS["1.5"],
                replacement=LEGATO_ST_ENCODINGS[legato_max_st],
                desc=f"Tighten Semitone Legato merge radius 1.50 st -> {legato_max_st} st",
            )
        )

    if allow_e_split:
        # 0x08015b4e: bls.w 0x08015cfe (for mid in {9,10} = E oct 1) -> nop; nop
        patches.append(
            BytePatch(
                addr=0x08015B4E,
                expected=bytes.fromhex("40f2d680"),
                replacement=bytes.fromhex("00bf00bf"),
                desc="Remove E oct-1 ({9,10}) from width-6 gradient-splitter exclusion",
            )
        )
        # 0x08015b58: bic r4, r3, #0x10; subs r4, #0x25 (matches {37,38,53,54})
        #          -> mov.w r4, r3;      subs r4, #0x35 (matches only {53,54} = B oct 2)
        patches.append(
            BytePatch(
                addr=0x08015B58,
                expected=bytes.fromhex("23f01004253c"),
                replacement=bytes.fromhex("4fea0304353c"),
                desc="Remove E oct-2 ({37,38}) from width-6 exclusion (keep B {53,54})",
            )
        )

    if ghost_left_radius is not None:
        if not (0 <= ghost_left_radius <= 4):
            raise ValueError(f"ghost_left_radius must be 0..4, got {ghost_left_radius}")
        # 0x08016aaa: subs r3, #4 (04 3b) -> subs r3, #N (0N 3b)
        patches.append(
            BytePatch(
                addr=0x08016AAA,
                expected=bytes.fromhex("043b"),
                replacement=bytes([ghost_left_radius, 0x3B]),
                desc=f"Shrink Stage 3 recessed-key left ghost-kill radius from 4 to {ghost_left_radius} col(s)",
            )
        )

    if recessed_sub is not None:
        if recessed_sub not in RECESSED_SUB_ENCODINGS:
            raise ValueError(f"Unsupported recessed_sub {recessed_sub}; choose from {sorted(RECESSED_SUB_ENCODINGS)}")
        exp_cmp, exp_sub, exp_add = RECESSED_SUB_ENCODINGS[640]
        rep_cmp, rep_sub, rep_add = RECESSED_SUB_ENCODINGS[recessed_sub]
        patches.extend(
            [
                BytePatch(0x0801561E, exp_cmp, rep_cmp, f"Recessed-key cmp threshold 640 -> {recessed_sub}"),
                BytePatch(0x08015628, exp_sub, rep_sub, f"Recessed-key sub amount 640 -> {recessed_sub}"),
                BytePatch(0x0801562C, exp_add, rep_add, f"Recessed-key subtracted_pressure add 640 -> {recessed_sub}"),
            ]
        )

    if grad_thresh is not None:
        if grad_thresh not in GRAD_THRESH_ENCODINGS:
            raise ValueError(f"Unsupported grad_thresh {grad_thresh}; choose from {sorted(GRAD_THRESH_ENCODINGS)}")
        patches.append(
            BytePatch(
                addr=0x08015E1C,
                expected=GRAD_THRESH_ENCODINGS[500],
                replacement=GRAD_THRESH_ENCODINGS[grad_thresh],
                desc=f"Gradient splitter slope threshold 500 -> {grad_thresh}",
            )
        )

    if force_split_p is not None:
        if force_split_p not in FORCE_SPLIT_ENCODINGS:
            raise ValueError(f"Unsupported force_split_p {force_split_p}; choose from {sorted(FORCE_SPLIT_ENCODINGS)}")
        patches.append(
            BytePatch(
                addr=0x08015E5E,
                expected=FORCE_SPLIT_ENCODINGS[12800],
                replacement=FORCE_SPLIT_ENCODINGS[force_split_p],
                desc=f"Width-6 fallback force-split total_pressure 12800 -> {force_split_p}",
            )
        )

    if max_taxel_gate is not None:
        # Literal pool Q16.16 word at 0x08015da0 (default 1500.0 = 0x05dc0000)
        patches.append(
            BytePatch(
                addr=0x08015DA0,
                expected=struct.pack("<I", 1500 << 16),
                replacement=struct.pack("<I", max_taxel_gate << 16),
                desc=f"Width-6 gradient max_taxel gate 1500 -> {max_taxel_gate}",
            )
        )

    return patches


PRESETS: dict[str, dict] = {
    "v0-smoketest": {
        "fix_8192_div0": True,
    },
    "v1.1": {
        "fix_8192_div0": True,
        "spawn_z_max": 256,
        "legato_max_st": "1.125",
        "allow_e_split": True,
        "ghost_left_radius": 1,
        "recessed_sub": 320,
        "grad_thresh": 320,
        "max_taxel_gate": 1000,
        # Note: force_split_p stays at stock 12800 so firm single-finger slides (~8500-10000) never split in half!
    },
    "v1-tuned": {
        "fix_8192_div0": True,
        "spawn_z_max": 256,
        "allow_e_split": True,
        "ghost_left_radius": 1,
        "recessed_sub": 320,
        "grad_thresh": 320,
        "force_split_p": 8192,
        "max_taxel_gate": 1000,
    },
    "v1-conservative": {
        "fix_8192_div0": True,
        "spawn_z_max": 192,
        "allow_e_split": True,
        "ghost_left_radius": 1,
        "recessed_sub": 320,
        "grad_thresh": 320,
        "force_split_p": 8192,
        "max_taxel_gate": 1000,
    },
    "v1-aggressive": {
        "fix_8192_div0": True,
        "spawn_z_max": 320,
        "allow_e_split": True,
        "ghost_left_radius": 1,
        "recessed_sub": 256,
        "grad_thresh": 200,
        "force_split_p": 7168,
        "max_taxel_gate": 800,
    },
}


def apply_patches(image: bytes, patches: list[BytePatch]) -> bytes:
    buf = bytearray(image)
    for p in patches:
        off = p.addr - MAIN_BASE
        if off < 0 or off + len(p.expected) > len(buf):
            raise ValueError(f"Patch address 0x{p.addr:08x} out of range")
        actual = bytes(buf[off : off + len(p.expected)])
        if actual != p.expected:
            raise ValueError(
                f"Byte mismatch at 0x{p.addr:08x} ({p.desc}): "
                f"expected {p.expected.hex()}, found {actual.hex()}"
            )
        buf[off : off + len(p.replacement)] = p.replacement
    return bytes(buf)


def wrap_arm_elf(image: bytes, base_addr: int) -> bytes:
    """Wrap raw ARM Thumb binary in a minimal 32-bit little-endian ELF for llvm-objdump."""
    shstrtab = b"\x00.text\x00.shstrtab\x00"
    ehdr_size = 52
    text_off = 0x100
    shstr_off = text_off + len(image)
    shoff = (shstr_off + len(shstrtab) + 3) & ~3
    pad1 = b"\x00" * (text_off - ehdr_size)
    pad2 = b"\x00" * (shoff - (shstr_off + len(shstrtab)))

    # ELF32 header: ET_EXEC=2, EM_ARM=40
    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        b"\x7fELF\x01\x01\x01" + b"\x00" * 9,
        2, 40, 1, base_addr | 1, 0, shoff, 0x05000000,
        ehdr_size, 0, 0, 40, 3, 2,
    )
    sh_null = struct.pack("<10I", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    # .text: SHT_PROGBITS=1, SHF_ALLOC|SHF_EXECINSTR=6
    sh_text = struct.pack("<10I", 1, 1, 6, base_addr, text_off, len(image), 0, 0, 4, 0)
    # .shstrtab: SHT_STRTAB=3
    sh_str = struct.pack("<10I", 7, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0)
    return ehdr + pad1 + image + shstrtab + pad2 + sh_null + sh_text + sh_str


def disassemble_window(image: bytes, start_addr: int, end_addr: int) -> str:
    objdump = shutil.which("llvm-objdump")
    if not objdump:
        return "(llvm-objdump not found)"
    with tempfile.NamedTemporaryFile(suffix=".elf", delete=True) as tf:
        tf.write(wrap_arm_elf(image, MAIN_BASE))
        tf.flush()
        cmd = [
            objdump,
            "-d",
            "--triple=thumbv7m-none-eabi",
            "--mcpu=cortex-m3",
            f"--start-address={start_addr:#x}",
            f"--stop-address={end_addr:#x}",
            tf.name,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        lines = [
            ln for ln in res.stdout.splitlines()
            if ln.strip() and not ln.startswith(tf.name) and not ln.startswith("Disassembly")
        ]
        return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", type=Path, default=Path("RISE+2.0.2.syx"), help="Stock RISE+2.0.2.syx")
    ap.add_argument("--verify-roundtrip", action="store_true", help="Verify byte-exact unmodified repack")
    ap.add_argument("--preset", choices=sorted(PRESETS.keys()), help="Named CFW patch preset")
    ap.add_argument("--output", type=Path, help="Output .syx path")
    ap.add_argument("--show-disasm", action="store_true", help="Print llvm-objdump before/after for each patch")
    # Individual overrides
    ap.add_argument("--fix-8192", action="store_true", default=None)
    ap.add_argument("--spawn-z-max", type=int, default=None)
    ap.add_argument("--legato-max-st", type=str, default=None)
    ap.add_argument("--allow-e-split", action="store_true", default=None)
    ap.add_argument("--ghost-left-radius", type=int, default=None)
    ap.add_argument("--recessed-sub", type=int, default=None)
    ap.add_argument("--grad-thresh", type=int, default=None)
    ap.add_argument("--force-split-p", type=int, default=None)
    ap.add_argument("--max-taxel-gate", type=int, default=None)
    args = ap.parse_args()

    stock_raw = args.input.read_bytes()
    stock_sha = hashlib.sha256(stock_raw).hexdigest()
    if stock_sha != EXPECTED_SHA256:
        raise SystemExit(f"Input SHA-256 mismatch: {stock_sha} != {EXPECTED_SHA256}")

    decoded = decode_container(args.input)
    sections = decoded["sections"]
    assert len(sections) == 2

    if args.verify_roundtrip:
        repacked = encode_container(sections)
        repacked_sha = hashlib.sha256(repacked).hexdigest()
        if repacked != stock_raw:
            raise SystemExit(f"Round-trip mismatch! len {len(repacked)} vs {len(stock_raw)}")
        print(f"[OK] Byte-exact round-trip verified: {len(repacked)} bytes, SHA-256={repacked_sha}")
        if not args.preset and not args.output:
            return

    cfg = dict(PRESETS[args.preset]) if args.preset else {}
    if args.fix_8192 is not None:
        cfg["fix_8192_div0"] = args.fix_8192
    if args.spawn_z_max is not None:
        cfg["spawn_z_max"] = args.spawn_z_max
    if args.legato_max_st is not None:
        cfg["legato_max_st"] = args.legato_max_st
    if args.allow_e_split is not None:
        cfg["allow_e_split"] = args.allow_e_split
    if args.ghost_left_radius is not None:
        cfg["ghost_left_radius"] = args.ghost_left_radius
    if args.recessed_sub is not None:
        cfg["recessed_sub"] = args.recessed_sub
    if args.grad_thresh is not None:
        cfg["grad_thresh"] = args.grad_thresh
    if args.force_split_p is not None:
        cfg["force_split_p"] = args.force_split_p
    if args.max_taxel_gate is not None:
        cfg["max_taxel_gate"] = args.max_taxel_gate

    patches = build_patch_list(**cfg)
    if not patches:
        raise SystemExit("No patches selected. Use --preset or individual patch flags.")

    orig_main = sections[0]["image"]
    orig_sub = sections[1]["image"]
    patched_main = apply_patches(orig_main, patches)

    # Report patches
    total_changed = sum(1 for a, b in zip(orig_main, patched_main) if a != b)
    print(f"Applied {len(patches)} patch(es) ({total_changed} bytes modified in main, 0 in sub):")
    for p in patches:
        print(f"  0x{p.addr:08x}: {p.expected.hex()} -> {p.replacement.hex()}  | {p.desc}")

    if args.show_disasm:
        seen_windows: set[tuple[int, int]] = set()
        for p in patches:
            if p.addr == 0x08015DA0:
                print(f"\n--- Literal word 0x{p.addr:08x}: {struct.unpack('<I', p.expected)[0] >> 16} -> {struct.unpack('<I', p.replacement)[0] >> 16} ---")
                continue
            w = (p.addr, min(MAIN_BASE + len(orig_main), p.addr + len(p.expected) + 6))
            if w in seen_windows:
                continue
            seen_windows.add(w)
            print(f"\n--- Disassembly diff 0x{w[0]:08x}..0x{w[1]:08x} ---")
            print("[BEFORE]")
            print(disassemble_window(orig_main, w[0], w[1]))
            print("[AFTER]")
            print(disassemble_window(patched_main, w[0], w[1]))

    if args.output:
        new_sections = [dict(sections[0], image=patched_main), dict(sections[1])]
        out_syx = encode_container(new_sections)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(out_syx)

        # Round-trip decode verification on output file
        verify = decode_container(args.output)
        assert verify["sections"][0]["image"] == patched_main, "Main image round-trip failed!"
        assert verify["sections"][1]["image"] == orig_sub, "Sub image was modified!"
        assert len(out_syx) == len(stock_raw), f"Size changed: {len(out_syx)} vs {len(stock_raw)}"
        out_sha = hashlib.sha256(out_syx).hexdigest()
        print(f"\n[OK] Wrote {args.output} ({len(out_syx)} bytes, SHA-256={out_sha})")
        print("     Verified: round-trip decode exact, sub image untouched, container size unchanged.")


if __name__ == "__main__":
    main()
