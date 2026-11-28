#!/usr/bin/env python3
"""
Decode and verify ROLI Seaboard RISE 2 firmware SysEx container (RISE+2.0.2.syx).

Static analysis helper only — performs no MIDI/USB I/O and writes only decoded
binary images and verification diagnostics locally.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
from pathlib import Path

EXPECTED_SHA256 = "ca9416365b6e2a717548f45843b1578dc7639e3788cf96514c0c28f3ee5565cd"
ROLI_MANUF = bytes([0x00, 0x21, 0x10])
HEADER_LEN = 128


def split_sysex_messages(data: bytes) -> list[bytes]:
    """Split raw .syx bytes into individual F0 ... F7 messages."""
    msgs: list[bytes] = []
    i = 0
    n = len(data)
    while i < n:
        if data[i] != 0xF0:
            raise ValueError(f"Expected 0xF0 at byte {i}, got 0x{data[i]:02x}")
        end = data.index(0xF7, i + 1)
        msgs.append(data[i : end + 1])
        i = end + 1
    return msgs


def unpack_7to8_msb(payload: bytes) -> bytes:
    """
    Unpack MSB-first 7-bit-packed MIDI SysEx bytes into 8-bit bytes.

    Each 8-byte block of 7-bit values (56 bits) unpacks to 7 bytes (56 bits).
    Because every data packet payload in RISE+2.0.2.syx is a multiple of 8 bytes
    (128B full packets, 24B/48B final packets), per-packet and continuous
    bit-stream unpacking produce identical results.
    """
    if len(payload) % 8 != 0:
        raise ValueError(f"7-bit payload length {len(payload)} is not a multiple of 8")
    out = bytearray()
    for off in range(0, len(payload), 8):
        val = 0
        for b in payload[off : off + 8]:
            if b & 0x80:
                raise ValueError(f"Non-7-bit byte 0x{b:02x} in SysEx payload")
            val = (val << 7) | b
        out.extend(val.to_bytes(7, "big"))
    return bytes(out)


def parse_header(hdr: bytes) -> dict[str, str]:
    """Parse the 128-byte ASCII key:value header at the start of each section."""
    text = hdr.decode("ascii")
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([a-zA-Z0-9_ ]{2,4}):(.*)$", line)
        if m:
            fields[m.group(1).strip()] = m.group(2).strip()
    return fields


def decode_container(syx_path: Path) -> list[dict]:
    raw = syx_path.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    msgs = split_sysex_messages(raw)

    sections: list[dict] = []
    cur_payload = bytearray()
    cur_start = 0
    empty_0x47 = 0
    data_0x47 = 0
    pkt_sizes: list[int] = []

    for idx, msg in enumerate(msgs):
        if msg[1:4] != ROLI_MANUF:
            raise ValueError(f"Message {idx}: unexpected manufacturer ID {msg[1:4].hex()}")
        cmd = msg[4]
        body = msg[5:-1]

        if cmd == 0x47:
            if len(body) == 0:
                empty_0x47 += 1
            else:
                data_0x47 += 1
                pkt_sizes.append(len(body))
                cur_payload.extend(body)
        elif cmd == 0x48:
            decoded_padded = unpack_7to8_msb(bytes(cur_payload))
            hdr_bytes = decoded_padded[:HEADER_LEN]
            hdr = parse_header(hdr_bytes)
            declared_sz = int(hdr["sz"])
            padding = decoded_padded[declared_sz:]
            if any(b != 0 for b in padding):
                raise ValueError(f"Non-zero trailing padding bytes: {padding.hex()}")
            section_bytes = decoded_padded[:declared_sz]
            image = section_bytes[HEADER_LEN:]
            initial_sp, reset_vec = struct.unpack_from("<II", image, 0)

            sections.append(
                {
                    "index": len(sections),
                    "msg_range": (cur_start, idx),
                    "end_marker": body.hex(),
                    "empty_0x47_count": empty_0x47,
                    "data_0x47_count": data_0x47,
                    "packet_7bit_sizes": sorted(set(pkt_sizes)),
                    "total_7bit_bytes": len(cur_payload),
                    "decoded_padded_len": len(decoded_padded),
                    "declared_sz": declared_sz,
                    "trailing_zero_pad": len(padding),
                    "header": hdr,
                    "header_bytes": hdr_bytes,
                    "image": image,
                    "initial_sp": initial_sp,
                    "reset_vector": reset_vec,
                    "image_sha256": hashlib.sha256(image).hexdigest(),
                }
            )
            cur_payload = bytearray()
            cur_start = idx + 1
            empty_0x47 = 0
            data_0x47 = 0
            pkt_sizes = []
        else:
            raise ValueError(f"Message {idx}: unexpected command 0x{cmd:02x}")

    if cur_payload:
        raise ValueError("Trailing unterminated section without 0x48 marker")

    return {
        "file_size": len(raw),
        "sha256": sha256,
        "sha256_matches_expected": sha256 == EXPECTED_SHA256,
        "message_count": len(msgs),
        "sections": sections,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("syx", type=Path, default=Path("RISE+2.0.2.syx"), nargs="?")
    ap.add_argument("--out-dir", type=Path, help="Optional directory to write decoded .bin files")
    args = ap.parse_args()

    res = decode_container(args.syx)
    print(f"File       : {args.syx} ({res['file_size']} bytes)")
    print(f"SHA-256    : {res['sha256']} (matches expected: {res['sha256_matches_expected']})")
    print(f"SysEx msgs : {res['message_count']}")

    for sec in res["sections"]:
        hdr = sec["header"]
        img = sec["image"]
        base_guess = sec["reset_vector"] & 0xFFFF0000
        print(f"\n--- Section {sec['index']}: {hdr.get('sid', '?')} ---")
        print(f"  Messages     : {sec['msg_range'][0]}..{sec['msg_range'][1]} "
              f"(empty 0x47: {sec['empty_0x47_count']}, data 0x47: {sec['data_0x47_count']}, "
              f"0x48 tail: '{sec['end_marker']}')")
        print(f"  7-bit bytes  : {sec['total_7bit_bytes']} -> {sec['decoded_padded_len']} decoded bytes "
              f"(declared sz={sec['declared_sz']}, trailing 0x00 pad={sec['trailing_zero_pad']})")
        print(f"  Header       : {hdr}")
        print(f"  Image size   : {len(img)} bytes (0x{len(img):x}), SHA-256={sec['image_sha256']}")
        print(f"  Vector table : SP=0x{sec['initial_sp']:08x}, Reset=0x{sec['reset_vector']:08x} "
              f"(aligned base 0x{base_guess:08x}, end 0x{base_guess + len(img):08x})")

        if args.out_dir:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            tag = "main" if hdr.get("aid") == "1" else "sub"
            out_img = args.out_dir / f"{tag}_image.bin"
            out_img.write_bytes(img)
            print(f"  Wrote        : {out_img}")


if __name__ == "__main__":
    main()
