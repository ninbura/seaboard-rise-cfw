#!/usr/bin/env python3
"""
Capture raw 16x116 ADC taxel frames, firmware-extracted contacts (0x71 0x60),
and normal MIDI performance events (Note On/Off, Pitch Bend) directly from a
ROLI Seaboard RISE 2 via Linux ALSA RawMIDI (/dev/snd/midiC*D*).

Verified firmware protocol (RISE+2.0.2.syx):
  - Enable raw rows + contacts: F0 00 21 10 71 04 F7
  - Disable (normal mode):      F0 00 21 10 71 00 F7
  - Raw row packet (0x08012744):
      F0 00 21 10 71 (0x40 | row) <col_offset> <hi7 lo7> * num_cols F7
      (Master: col_offset=0, 56 cols; Slave: col_offset=56, 60 cols)
  - Contact packet (0x08012824, mode 4 only):
      F0 00 21 10 71 60 [<x:4x7b> <y:4x7b> <z:4x7b>]*N F7
      Each 4x7b value is a 28-bit Q16.16 fixed-point number (divide by 65536.0).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

SYSEX_ENABLE_MODE4 = bytes.fromhex("F0 00 21 10 71 04 F7")
SYSEX_ENABLE_MODE1 = bytes.fromhex("F0 00 21 10 71 01 F7")
SYSEX_DISABLE = bytes.fromhex("F0 00 21 10 71 00 F7")


def find_rise_port() -> list[tuple[str, str, str]]:
    res = subprocess.run(["amidi", "-l"], capture_output=True, text=True, check=True)
    ports = []
    for line in res.stdout.splitlines():
        m = re.match(r"^\s*[IO]{1,2}\s+(hw:(\d+),(\d+),(\d+))\s+(.*)$", line)
        if m:
            hw, card, dev, name = m.group(1), int(m.group(2)), int(m.group(3)), m.group(5).strip()
            ports.append((hw, f"/dev/snd/midiC{card}D{dev}", name))
    return ports


def decode_q16_4x7(b: bytes | list[int]) -> float:
    raw = (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]
    if raw & (1 << 27):
        raw -= 1 << 28
    return raw / 65536.0


def parse_sysex(msg: bytes) -> dict | None:
    if len(msg) < 7 or msg[0] != 0xF0 or msg[-1] != 0xF7:
        return None
    if msg[1:5] != b"\x00\x21\x10\x71":
        return None
    sub = msg[5]
    if 0x40 <= sub <= 0x4F:
        row = sub & 0x0F
        col_off = msg[6]
        payload = msg[7:-1]
        if len(payload) % 2 != 0:
            return None
        vals = [(payload[i] << 7) | payload[i + 1] for i in range(0, len(payload), 2)]
        return {"type": "row", "row": row, "col_off": col_off, "vals": vals}
    if sub == 0x60:
        payload = msg[6:-1]
        contacts = []
        for i in range(0, len(payload) - 11, 12):
            contacts.append(
                {
                    "x": round(decode_q16_4x7(payload[i : i + 4]), 4),
                    "y": round(decode_q16_4x7(payload[i + 4 : i + 8]), 4),
                    "z": round(decode_q16_4x7(payload[i + 8 : i + 12]), 4),
                }
            )
        return {"type": "contacts", "contacts": contacts}
    return None


def capture(dev_node: str, out_path: Path, mode: int, duration: float, label: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dev_node, os.O_RDWR | os.O_NONBLOCK)
    stop = False

    def handle_sig(_s, _f):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    # Flush stale bytes
    while select.select([fd], [], [], 0.05)[0]:
        try:
            os.read(fd, 8192)
        except BlockingIOError:
            break

    enable_msg = SYSEX_ENABLE_MODE4 if mode == 4 else SYSEX_ENABLE_MODE1
    os.write(fd, enable_msg)

    t0 = time.monotonic()
    frame_rows: dict[tuple[int, int], list[int]] = {}
    frames = 0
    contact_pkts = 0
    note_ons = 0
    pb_events = 0

    in_sysex = False
    sysex_buf = bytearray()
    running_status = 0
    chan_buf = bytearray()
    chan_expected = 0

    print(f"Recording {label!r} on {dev_node} for {duration:.1f}s -> {out_path}")

    try:
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "meta", "label": label, "mode": mode, "dev": dev_node, "t_epoch": time.time()}) + "\n")
            while not stop:
                rem = duration - (time.monotonic() - t0)
                if rem <= 0:
                    break
                r, _, _ = select.select([fd], [], [], min(0.1, rem))
                if not r:
                    continue
                try:
                    chunk = os.read(fd, 16384)
                except BlockingIOError:
                    continue
                ts = round(time.monotonic() - t0, 4)
                for b in chunk:
                    if b == 0xF0:
                        in_sysex = True
                        sysex_buf = bytearray([0xF0])
                        continue
                    if b == 0xF7:
                        if in_sysex:
                            sysex_buf.append(0xF7)
                            in_sysex = False
                            parsed = parse_sysex(bytes(sysex_buf))
                            if parsed:
                                parsed["t"] = ts
                                if parsed["type"] == "row":
                                    frame_rows[(parsed["row"], parsed["col_off"])] = parsed["vals"]
                                    if parsed["row"] == 15 and parsed["col_off"] == 0:
                                        grid = [[0] * 116 for _ in range(16)]
                                        for (rr, coff), vals in frame_rows.items():
                                            for ci, v in enumerate(vals):
                                                if coff + ci < 116:
                                                    grid[rr][coff + ci] = v
                                        fh.write(json.dumps({"type": "frame", "t": ts, "grid": grid}) + "\n")
                                        frames += 1
                                elif parsed["type"] == "contacts":
                                    fh.write(json.dumps(parsed) + "\n")
                                    contact_pkts += 1
                        continue
                    if in_sysex:
                        if b < 0x80:
                            sysex_buf.append(b)
                        elif b >= 0xF8:
                            pass  # realtime
                        else:
                            in_sysex = False  # aborted sysex by new status
                    if not in_sysex:
                        if b >= 0xF8:
                            continue
                        if b >= 0x80:
                            running_status = b
                            chan_buf = bytearray([b])
                            hi = b & 0xF0
                            chan_expected = 2 if hi in (0xC0, 0xD0) else (3 if hi in (0x80, 0x90, 0xA0, 0xB0, 0xE0) else 0)
                        elif chan_expected > 0:
                            if not chan_buf:
                                chan_buf.append(running_status)
                            chan_buf.append(b)
                            if len(chan_buf) == chan_expected:
                                st = chan_buf[0]
                                hi = st & 0xF0
                                ch = (st & 0x0F) + 1
                                if hi == 0x90 and chan_buf[2] > 0:
                                    note_ons += 1
                                    fh.write(json.dumps({"type": "note_on", "t": ts, "ch": ch, "note": chan_buf[1], "vel": chan_buf[2]}) + "\n")
                                elif hi == 0x80 or (hi == 0x90 and chan_buf[2] == 0):
                                    fh.write(json.dumps({"type": "note_off", "t": ts, "ch": ch, "note": chan_buf[1], "vel": chan_buf[2]}) + "\n")
                                elif hi == 0xE0:
                                    pb_events += 1
                                    val = ((chan_buf[2] << 7) | chan_buf[1]) - 8192
                                    fh.write(json.dumps({"type": "pb", "t": ts, "ch": ch, "val": val}) + "\n")
                                chan_buf = bytearray()
    finally:
        try:
            os.write(fd, SYSEX_DISABLE)
        except Exception as e:
            print(f"Warning: failed to send disable SysEx: {e}", file=sys.stderr)
        os.close(fd)
        print(f"Done ({label}): {frames} raw frames, {contact_pkts} contact pkts, {note_ons} note-ons, {pb_events} pitch-bends -> {out_path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="List ALSA raw MIDI ports")
    ap.add_argument("-d", "--dev", help="ALSA raw MIDI device (e.g., /dev/snd/midiC4D0); auto-detected if omitted")
    ap.add_argument("-o", "--out", type=Path, default=Path("captures/session.jsonl"))
    ap.add_argument("--mode", type=int, choices=(1, 4), default=4, help="Debug mode: 4=raw+contacts, 1=raw only")
    ap.add_argument("--duration", type=float, default=20.0, help="Capture duration in seconds (default: 20s)")
    ap.add_argument("--label", default="capture", help="Scenario label")
    args = ap.parse_args()

    ports = find_rise_port()
    if args.list:
        for hw, dev, name in ports:
            print(f"{hw}  {dev}  {name}")
        return

    dev = args.dev
    if not dev:
        matches = [p for p in ports if "rise" in p[2].lower() or "seaboard" in p[2].lower()]
        if len(matches) != 1:
            raise SystemExit(f"Could not uniquely pick RISE port from {ports}; pass -d /dev/snd/midiC<c>D<d>")
        dev = matches[0][1]

    capture(dev, args.out, args.mode, args.duration, args.label)


if __name__ == "__main__":
    main()
