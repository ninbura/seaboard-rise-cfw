#!/usr/bin/env python3
"""
Reproducible, ACK-gated Linux USB-MIDI firmware flasher for ROLI Seaboard RISE 2.

Protocol verified against GRAB's FIRMWARE.md (issue #42 Dashboard 4.7.2 capture):
  1. Put RISE 2 into physical bootloader mode:
       Connect USB directly, then hold BOTH Octave (-) and Octave (+) while switching ON.
       Device enumerates as USB VID:PID 2af4:0200 (normal running app is 2af4:0210).
  2. Stream the 727 .syx messages verbatim over USB-MIDI:
       - Every 0x47 message (syncs + 128B data blocks) expects ACK: F0 00 21 10 79 F7
       - The two 0x48 end-of-section markers expect NO 0x79 ACK
       - Progress markers arrive asynchronously as: F0 00 21 10 50 <page> 78 F7
       - MAIN -> SUB boundary may pause while MAIN commits (long timeout allowed on first SUB 0x47)
  3. Wait for final progress markers and automatic reboot back to PID 0210.

Dry-run by default: validates the .syx container and prints exact stats without
transmitting anything unless --commit is passed.
"""

from __future__ import annotations

import argparse
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path

from decode_rise2 import ROLI_MANUF, decode_container, split_sysex_messages

ACK_MSG = b"\xf0" + ROLI_MANUF + b"\x79\xf7"
ROLI_VID = "2af4"
BOOTLOADER_PID = "0200"
APP_PID = "0210"


def detect_usb_roli() -> list[tuple[str, str, str]]:
    """Return [(vid, pid, product), ...] for connected ROLI USB devices from sysfs."""
    found: list[tuple[str, str, str]] = []
    usb_root = Path("/sys/bus/usb/devices")
    if not usb_root.exists():
        return found
    for dev in usb_root.iterdir():
        vid_f = dev / "idVendor"
        pid_f = dev / "idProduct"
        if not (vid_f.exists() and pid_f.exists()):
            continue
        vid = vid_f.read_text().strip().lower()
        if vid != ROLI_VID:
            continue
        pid = pid_f.read_text().strip().lower()
        prod_f = dev / "product"
        prod = prod_f.read_text().strip() if prod_f.exists() else "(unknown)"
        found.append((vid, pid, prod))
    return found


def find_alsa_rawmidi_ports() -> list[tuple[str, str, str]]:
    """Parse `amidi -l` -> [(alsa_id, dev_path, name), ...]."""
    res = subprocess.run(["amidi", "-l"], capture_output=True, text=True, check=True)
    ports: list[tuple[str, str, str]] = []
    for line in res.stdout.splitlines():
        m = re.match(r"^\s*[IO]{1,2}\s+(hw:(\d+),(\d+),(\d+))\s+(.*)$", line)
        if m:
            hw = m.group(1)
            card, dev = int(m.group(2)), int(m.group(3))
            # ALSA rawmidi char device node
            dev_node = f"/dev/snd/midiC{card}D{dev}"
            ports.append((hw, dev_node, m.group(5).strip()))
    return ports


def parse_incoming_sysex(buf: bytearray) -> list[bytes]:
    """Extract all complete F0..F7 SysEx messages from buf, removing consumed bytes."""
    out: list[bytes] = []
    while True:
        try:
            start = buf.index(0xF0)
        except ValueError:
            buf.clear()
            break
        if start > 0:
            del buf[:start]
        try:
            end = buf.index(0xF7, 1)
        except ValueError:
            break
        out.append(bytes(buf[: end + 1]))
        del buf[: end + 1]
    return out


def validate_syx(syx_path: Path) -> tuple[dict, list[bytes]]:
    info = decode_container(syx_path)
    if len(info["sections"]) != 2:
        raise ValueError(f"Expected 2 sections (MAIN + SUB), found {len(info['sections'])}")
    s0, s1 = info["sections"]
    if s0["header"].get("sid") != "RISE STM32" or s0["header"].get("aid") != "1":
        raise ValueError(f"Unexpected section 0 header: {s0['header']}")
    if s1["header"].get("sid") != "RISE SUB" or s1["header"].get("aid") != "2":
        raise ValueError(f"Unexpected section 1 header: {s1['header']}")
    ver = s0["header"].get("ver", "")
    if not ver.startswith("2."):
        raise ValueError(f"Header ver={ver!r} does not start with '2.' (would break GRAB compatibility!)")
    msgs = split_sysex_messages(syx_path.read_bytes())
    return info, msgs


def flash_stream(
    dev_node: str,
    msgs: list[bytes],
    pace_ms: float,
    ack_timeout_s: float,
    boundary_timeout_s: float,
    log_path: Path,
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dev_node, os.O_RDWR | os.O_NONBLOCK)
    rx_buf = bytearray()
    t0 = time.monotonic()

    def elapsed() -> float:
        return time.monotonic() - t0

    def drain_rx(wait_s: float, log_fh, stop_on_disconnect: bool = False) -> list[bytes]:
        got: list[bytes] = []
        deadline = time.monotonic() + wait_s
        while True:
            rem = max(0.0, deadline - time.monotonic())
            try:
                rlist, _, _ = select.select([fd], [], [], min(0.5, rem))
            except OSError:
                if stop_on_disconnect:
                    print(f"[{elapsed():6.1f}s] USB device disconnected (rebooting into app!).")
                    break
                raise
            if rlist:
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    chunk = b""
                except OSError:
                    if stop_on_disconnect:
                        print(f"[{elapsed():6.1f}s] USB device disconnected (rebooting into app!).")
                        break
                    raise
                if not chunk and stop_on_disconnect:
                    print(f"[{elapsed():6.1f}s] USB device closed (rebooting into app!).")
                    break
                if chunk:
                    rx_buf.extend(chunk)
                    for m in parse_incoming_sysex(rx_buf):
                        got.append(m)
                        log_fh.write(f"{elapsed():8.3f} IN  {m.hex(' ')}\n")
                        log_fh.flush()
            if time.monotonic() >= deadline:
                break
        return got

    def write_all(data: bytes) -> None:
        view = memoryview(data)
        off = 0
        while off < len(view):
            _, wlist, _ = select.select([], [fd], [], 5.0)
            if not wlist:
                raise TimeoutError("Timed out writing to MIDI device")
            written = os.write(fd, view[off:])
            off += written

    acks = 0
    progress_pages: list[int] = []
    just_saw_48 = False

    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            log_fh.write(f"# RISE 2 flash log: dev={dev_node} msgs={len(msgs)}\n")
            # Drain any stale bytes before starting
            drain_rx(0.1, log_fh)

            for idx, msg in enumerate(msgs):
                cmd = msg[4]
                log_fh.write(f"{elapsed():8.3f} OUT [{idx:3d}/{len(msgs)}] cmd=0x{cmd:02x} len={len(msg)}\n")
                log_fh.flush()
                write_all(msg)

                if cmd == 0x48:
                    # 0x48 section-end marker gets NO 0x79 ACK
                    just_saw_48 = True
                    marker = msg[5:-1].hex() or "(empty)"
                    print(f"\n[{elapsed():6.1f}s] Sent 0x48 marker {marker} at msg {idx + 1}/{len(msgs)}")
                    # Collect any immediate progress markers
                    for m in drain_rx(0.25, log_fh):
                        if len(m) == 8 and m[1:5] == ROLI_MANUF + b"\x50" and m[6] == 0x78:
                            progress_pages.append(m[5])
                    continue

                if cmd != 0x47:
                    raise ValueError(f"Unexpected SysEx cmd 0x{cmd:02x} at msg {idx}")

                timeout = boundary_timeout_s if just_saw_48 else ack_timeout_s
                if just_saw_48:
                    print(f"[{elapsed():6.1f}s] Waiting for MAIN->SUB ACK (timeout {timeout:.0f}s)...")
                deadline = time.monotonic() + timeout
                got_ack = False

                while time.monotonic() < deadline:
                    rem = min(0.25, max(0.0, deadline - time.monotonic()))
                    rlist, _, _ = select.select([fd], [], [], rem)
                    if not rlist:
                        continue
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        continue
                    rx_buf.extend(chunk)
                    for m in parse_incoming_sysex(rx_buf):
                        log_fh.write(f"{elapsed():8.3f} IN  {m.hex(' ')}\n")
                        log_fh.flush()
                        if m == ACK_MSG:
                            got_ack = True
                            acks += 1
                            just_saw_48 = False
                        elif len(m) == 8 and m[1:5] == ROLI_MANUF + b"\x50" and m[6] == 0x78:
                            progress_pages.append(m[5])
                    if got_ack:
                        break

                if not got_ack:
                    raise TimeoutError(
                        f"Timed out after {timeout:.1f}s waiting for 0x79 ACK at msg {idx + 1}/{len(msgs)}"
                    )

                if (idx + 1) % 25 == 0 or idx + 1 == len(msgs) or idx < 5:
                    last_pg = f"0x{progress_pages[-1]:02x}" if progress_pages else "--"
                    sys.stdout.write(
                        f"\r[{elapsed():6.1f}s] Sent {idx + 1}/{len(msgs)} | ACKs: {acks} | Last page: {last_pg}   "
                    )
                    sys.stdout.flush()

                if pace_ms > 0:
                    time.sleep(pace_ms / 1000.0)

            print(f"\n[{elapsed():6.1f}s] All {len(msgs)} messages sent ({acks} ACKs). Waiting up to 35s for final commit/reboot...")
            for m in drain_rx(35.0, log_fh, stop_on_disconnect=True):
                if len(m) == 8 and m[1:5] == ROLI_MANUF + b"\x50" and m[6] == 0x78:
                    progress_pages.append(m[5])
                    print(f"[{elapsed():6.1f}s] Progress page 0x{m[5]:02x} ({m[5]})")
            print(f"Done. Total ACKs={acks}, progress markers={len(progress_pages)}. Wire log -> {log_path}")
    finally:
        os.close(fd)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("syx", type=Path, help="Path to RISE 2 firmware .syx")
    ap.add_argument("--port", help="ALSA raw MIDI device node (e.g. /dev/snd/midiC1D0); auto-detected if omitted")
    ap.add_argument("--pace-ms", type=float, default=15.0, help="Inter-packet delay after ACK (default: 15 ms)")
    ap.add_argument("--ack-timeout", type=float, default=15.0, help="Per-packet 0x79 ACK timeout in seconds")
    ap.add_argument("--boundary-timeout", type=float, default=150.0, help="MAIN->SUB boundary ACK timeout in seconds")
    ap.add_argument("--log", type=Path, default=None, help="Wire log output path")
    ap.add_argument("--commit", action="store_true", help="Actually transmit to the RISE 2 (dry-run if omitted)")
    ap.add_argument("--allow-non-bootloader", action="store_true", help="Override USB PID 2af4:0200 check (not recommended)")
    args = ap.parse_args()

    info, msgs = validate_syx(args.syx)
    s0, s1 = info["sections"]
    print(f"Image    : {args.syx} ({info['file_size']} bytes, SHA-256={info['sha256']})")
    print(f"Messages : {len(msgs)} ({s0['empty_0x47_count']+s0['data_0x47_count']+s1['empty_0x47_count']+s1['data_0x47_count']} x 0x47, 2 x 0x48)")
    print(f"Section 0: {s0['header']['sid']} ver={s0['header']['ver']} sz={s0['declared_sz']} img_sha256={s0['image_sha256'][:16]}...")
    print(f"Section 1: {s1['header']['sid']} ver={s1['header']['ver']} sz={s1['declared_sz']} img_sha256={s1['image_sha256'][:16]}...")
    print(f"First msg: {msgs[0].hex(' ')}")
    print(f"Last msg : {msgs[-1].hex(' ')}")

    usb_devs = detect_usb_roli()
    midi_ports = find_alsa_rawmidi_ports()
    print(f"\nUSB ROLI devices : {usb_devs or '(none detected)'}")
    print(f"ALSA MIDI ports  : {midi_ports or '(none detected)'}")

    if not args.commit:
        print("\n[DRY-RUN] Nothing transmitted. Connect RISE 2 in bootloader mode (hold Octave - and + at power-on)")
        print("          and re-run with --commit to flash.")
        return

    in_bootloader = any(pid == BOOTLOADER_PID for _, pid, _ in usb_devs)
    in_app = any(pid == APP_PID for _, pid, _ in usb_devs)
    if not in_bootloader and not args.allow_non_bootloader:
        if in_app:
            raise SystemExit(
                "REFUSED: RISE 2 is in normal app mode (2af4:0210), NOT bootloader mode (2af4:0200).\n"
                "Power it off, then hold BOTH Octave (-) and Octave (+) while switching it ON."
            )
        raise SystemExit(
            "REFUSED: No ROLI bootloader device (2af4:0200) found on USB.\n"
            "Connect USB directly and hold BOTH Octave (-) and Octave (+) while switching ON."
        )

    dev_node = args.port
    if not dev_node:
        rise_ports = [p for p in midi_ports if "rise" in p[2].lower() or "roli" in p[2].lower() or "seaboard" in p[2].lower()]
        if len(rise_ports) != 1:
            raise SystemExit(f"Could not uniquely pick RISE MIDI port from {midi_ports}; pass --port /dev/snd/midiC<c>D<d>")
        dev_node = rise_ports[0][1]
        print(f"Selected MIDI device: {rise_ports[0][0]} ({dev_node}) — {rise_ports[0][2]}")

    log_path = args.log or Path(f"captures/flash_{int(time.time())}.log")
    flash_stream(dev_node, msgs, args.pace_ms, args.ack_timeout, args.boundary_timeout, log_path)


if __name__ == "__main__":
    main()
