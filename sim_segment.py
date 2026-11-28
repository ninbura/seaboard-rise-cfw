#!/usr/bin/env python3
"""
Offline Q16.16 simulator of ROLI Seaboard RISE 2 touch segmentation (Stages 1-6).

Mirrors the verified STM32F205 firmware logic (RISE+2.0.2.syx, 0x080152ac..0x08017798)
so candidate CFW patches can be evaluated on real captured raw sensor frames (or
synthetic stress tests) before flashing hardware.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

Q16 = 65536

# Verified recessed-key columns from is_recessed_key_col (0x080152ac)
RECESSED_COLS = {
    5, 6, 11, 12, 17, 18, 21, 22, 27, 28,
    33, 34, 39, 40, 45, 46, 49, 50, 55, 56,
}

E_EXCLUSION_COLS = {9, 10, 37, 38}
B_EXCLUSION_COLS = {26, 53, 54}
FF_EXCLUSION_COLS = {13, 14, 15, 30, 31, 42}


@dataclass
class SimConfig:
    name: str = "stock"
    baseline_margin: float = 40.0
    iir_alpha: float = 0x38A1 / Q16  # 0.221207
    recessed_sub: float = 640.0
    front_sub: float = 1000.0
    ghost_left_radius: int = 4
    allow_e_split: bool = False
    max_taxel_gate: float = 1500.0
    grad_thresh: float = 500.0
    force_split_p: float = 12800.0
    enable_width5_valley: bool = False
    width5_valley_ratio: float = 0.75
    width5_min_pressure: float = 3500.0


@dataclass
class Blob:
    x0: int
    y0: int
    w: int
    h: int
    active: bool = True
    already_split: bool = False
    total_pressure: float = 0.0
    subtracted_pressure: float = 0.0
    max_taxel: float = 0.0
    row_sums: list[float] = field(default_factory=list)
    col_sums: list[float] = field(default_factory=list)


def compute_profiles(b: Blob, pressure: list[list[float]], cfg: SimConfig) -> None:
    b.total_pressure = 0.0
    b.subtracted_pressure = 0.0
    b.max_taxel = 0.0
    b.row_sums = [0.0] * b.h
    b.col_sums = [0.0] * b.w
    for y in range(b.y0, b.y0 + b.h):
        for x in range(b.x0, b.x0 + b.w):
            p = pressure[y][x]
            if 2 <= y <= 8 and (x in RECESSED_COLS):
                if p > cfg.recessed_sub:
                    p -= cfg.recessed_sub
                    b.subtracted_pressure += cfg.recessed_sub
                else:
                    p = 0.0
            elif ((9 <= y <= 12) or (b.y0 + b.h == 14)) and (((x + 1) & 2) == 0):
                if p > cfg.front_sub:
                    p -= cfg.front_sub
                    b.subtracted_pressure += cfg.front_sub
                else:
                    p = 0.0
            b.total_pressure += p
            if p > b.max_taxel:
                b.max_taxel = p
            b.row_sums[y - b.y0] += p
            b.col_sums[x - b.x0] += p
    if b.total_pressure <= 0.0:
        b.active = False


def connected_components(pressure: list[list[float]], cols: int) -> list[Blob]:
    rows = len(pressure)
    labels = [[-1] * cols for _ in range(rows)]
    boxes: list[list[int]] = []  # [x0, y0, x1, y1]
    for y in range(rows):
        for x in range(cols):
            if pressure[y][x] <= 0.0:
                continue
            nbr = -1
            if x > 0 and labels[y][x - 1] >= 0:
                nbr = labels[y][x - 1]
            elif y > 0 and labels[y - 1][x] >= 0:
                nbr = labels[y - 1][x]
            elif y > 0 and x + 1 < cols and labels[y - 1][x + 1] >= 0:
                nbr = labels[y - 1][x + 1]
            if nbr >= 0:
                labels[y][x] = nbr
                box = boxes[nbr]
                box[0] = min(box[0], x)
                box[1] = min(box[1], y)
                box[2] = max(box[2], x)
                box[3] = max(box[3], y)
            elif len(boxes) < 24:
                lbl = len(boxes)
                labels[y][x] = lbl
                boxes.append([x, y, x, y])
    return [Blob(x0=b[0], y0=b[1], w=b[2] - b[0] + 1, h=b[3] - b[1] + 1) for b in boxes]


def stage3_merge_and_ghost_kill(blobs: list[Blob], pressure: list[list[float]], cfg: SimConfig) -> None:
    # 3a: Overlapping bounding-box merge
    merged = True
    while merged:
        merged = False
        for i in range(len(blobs)):
            if not blobs[i].active:
                continue
            for j in range(i + 1, len(blobs)):
                if not blobs[j].active:
                    continue
                a, b = blobs[i], blobs[j]
                if not (a.x0 + a.w <= b.x0 or b.x0 + b.w <= a.x0 or a.y0 + a.h <= b.y0 or b.y0 + b.h <= a.y0):
                    nx0, ny0 = min(a.x0, b.x0), min(a.y0, b.y0)
                    nx1, ny1 = max(a.x0 + a.w, b.x0 + b.w), max(a.y0 + a.h, b.y0 + b.h)
                    a.x0, a.y0, a.w, a.h = nx0, ny0, nx1 - nx0, ny1 - ny0
                    b.active = False
                    compute_profiles(a, pressure, cfg)
                    merged = True
                    break

    # 3b: Crosstalk / ghost blob suppression (0x080168c0..0x08016ab6)
    for i in range(len(blobs)):
        if not blobs[i].active:
            continue
        for j in range(len(blobs)):
            if i == j or not blobs[j].active:
                continue
            s, w = blobs[i], blobs[j]
            if s.total_pressure <= w.total_pressure:
                continue
            if w.w > 2:
                continue
            # Firmware recessed-key extended ghost-kill rule (0x08016a4a..0x08016ab6)
            if s.total_pressure > 4480.0 and w.total_pressure < 2048.0 and w.max_taxel < 1536.0:
                if (w.x0 in RECESSED_COLS) and w.y0 <= 8:
                    left_bound = (s.x0 & ~1) - cfg.ghost_left_radius
                    right_bound = s.x0 + s.w - (w.x0 & 1) + 5
                    if (w.x0 < s.x0 and w.x0 >= left_bound) or (w.x0 > s.x0 and w.x0 <= right_bound):
                        w.active = False


def split_wide_blobs(blobs: list[Blob], pressure: list[list[float]], cfg: SimConfig) -> None:
    i = 0
    while i < len(blobs):
        b = blobs[i]
        i += 1
        if not b.active or b.w <= 4:
            continue

        def do_split(left_w: int, right_off: int) -> None:
            if len(blobs) >= 24 or left_w <= 0 or right_off >= b.w:
                return
            right_b = Blob(x0=b.x0 + right_off, y0=b.y0, w=b.w - right_off, h=b.h, already_split=True)
            b.w = left_w
            b.already_split = True
            compute_profiles(b, pressure, cfg)
            compute_profiles(right_b, pressure, cfg)
            blobs.append(right_b)

        w = b.w
        has_valley = False

        if w == 5:
            has_valley = b.col_sums[2] < b.col_sums[1] and b.col_sums[2] < b.col_sums[3]
            if cfg.enable_width5_valley and has_valley and b.total_pressure >= cfg.width5_min_pressure:
                min_peak = min(b.col_sums[1], b.col_sums[3])
                if b.col_sums[2] <= min_peak * cfg.width5_valley_ratio:
                    do_split(2, 3)
            continue

        if w == 6:
            if b.col_sums[2] + b.col_sums[3] < b.col_sums[1] and b.col_sums[4] != 0.0:
                has_valley = True
        elif w == 7:
            if b.col_sums[3] < b.col_sums[2] and b.col_sums[3] < b.col_sums[4]:
                has_valley = True

        run_grad = True
        if w <= 6 and b.max_taxel <= cfg.max_taxel_gate:
            run_grad = False
        if (b.y0 + b.h) < 3 or (b.y0 + b.h) > 14:
            run_grad = False
        if 2 <= b.y0 <= 7:
            mid = b.x0 + (w >> 1)
            left3 = b.col_sums[0] + b.col_sums[1] + b.col_sums[2]
            right3 = b.col_sums[w - 1] + b.col_sums[w - 2] + b.col_sums[w - 3]
            excl_left = B_EXCLUSION_COLS if cfg.allow_e_split else (E_EXCLUSION_COLS | B_EXCLUSION_COLS)
            if (mid in excl_left) and left3 > right3:
                run_grad = False
            if (mid in FF_EXCLUSION_COLS) and left3 < right3:
                run_grad = False
        if b.already_split and w <= 6:
            run_grad = False

        split_col = 0
        if run_grad or w >= 8:
            grad = [0.0] * w
            for c in range(1, w):
                s = 0.0
                for y in range(b.y0, b.y0 + b.h):
                    s += pressure[y][b.x0 + c] - pressure[y][b.x0 + c - 1]
                grad[c] = s
            neg_idx = 0
            pos_idx = 0
            for c in range(2, w - 1):
                if abs(grad[c]) <= cfg.grad_thresh:
                    continue
                if neg_idx == 0 and grad[c] < 0 and grad[c] < grad[c - 1] and grad[c] < grad[c + 1]:
                    neg_idx = c
                elif neg_idx != 0 and pos_idx == 0 and grad[c] > 0 and grad[c] > grad[c - 1] and grad[c] > grad[c + 1]:
                    pos_idx = c
            if neg_idx != 0 and pos_idx != 0:
                split_col = (neg_idx + pos_idx) >> 1

        if split_col == 0:
            if b.total_pressure > cfg.force_split_p or w >= 8 or (w == 7 and has_valley):
                do_split(w >> 1, (w + 1) >> 1)
            elif w == 6 and has_valley:
                do_split(2, 3)
        else:
            do_split(split_col, split_col)


def centroid(origin: int, arr: list[float]) -> float:
    n = len(arr)
    if n <= 1:
        return float(origin)
    if n == 2:
        s = arr[0] + arr[1]
        return origin + (arr[1] / s if s > 0 else 0.0)
    if n == 3:
        s = arr[0] + arr[1] + arr[2]
        return (origin + 1) + ((arr[2] - arr[0]) / s if s > 0 else 0.0)
    if n == 4:
        s = sum(arr)
        return (origin + 1) + ((arr[2] + arr[3]) / s if s > 0 else 0.0)
    if n % 2 == 1:
        off = (n - 5) // 2
        w = arr[off : off + 5]
        s = sum(w)
        return (origin + off + 2) + (((w[3] + w[4]) - (w[0] + w[1])) / s if s > 0 else 0.0)
    off = (n - 6) // 2
    w = arr[off : off + 6]
    s = sum(w)
    return (origin + off + 2) + ((w[3] + w[4] + w[5]) / s if s > 0 else 0.0)


def run_frame(pressure: list[list[float]], cfg: SimConfig, cols: int = 56) -> list[dict]:
    blobs = connected_components(pressure, cols)
    for b in blobs:
        compute_profiles(b, pressure, cfg)
    stage3_merge_and_ghost_kill(blobs, pressure, cfg)
    split_wide_blobs(blobs, pressure, cfg)
    contacts = []
    for b in blobs:
        if not b.active or b.w > 11 or b.h > 11:
            continue
        contacts.append(
            {
                "x": round(centroid(b.x0, b.col_sums), 2),
                "y": round(centroid(b.y0, b.row_sums), 2),
                "z": round(b.total_pressure / 32.0, 1),
                "bbox": (b.x0, b.y0, b.w, b.h),
            }
        )
    return sorted(contacts, key=lambda c: c["x"])


def make_synthetic_tests() -> list[tuple[str, list[list[float]], int]]:
    """Synthetic sanity scenarios (expected contact count) before real hardware captures."""
    def empty():
        return [[0.0] * 56 for _ in range(16)]

    def add_gauss(g, cx, cy, amp, sx=0.95, sy=1.4):
        import math
        for y in range(16):
            for x in range(56):
                v = amp * math.exp(-0.5 * (((x - cx) / sx) ** 2 + ((y - cy) / sy) ** 2))
                if v > 40.0:
                    g[y][x] += v

    # 1. Held E (col 9.5) + emerging D (col 5.5, separate weak blob) -> should be 2 contacts
    g1 = empty()
    add_gauss(g1, 9.5, 5.5, 1600.0, sx=0.85, sy=1.3)
    add_gauss(g1, 5.5, 5.5, 950.0, sx=0.65, sy=1.1)

    # 2. Firm E (col 9.5) + firm D (col 6.0) bridged across D# (cols 6..11, mid=9, left>right) -> 2 contacts
    g2 = empty()
    add_gauss(g2, 9.8, 5.5, 1200.0, sx=1.0, sy=1.3)
    add_gauss(g2, 6.2, 5.5, 1650.0, sx=1.0, sy=1.3)

    # 3. Single wide heavy finger on E-F border (col 10.0) -> must remain 1 contact!
    g3 = empty()
    add_gauss(g3, 10.0, 5.5, 1700.0, sx=1.45, sy=1.6)

    # 4. Firm D# black key (col 7.5) with weak crosstalk tail on D (col 5) -> must remain 1 contact!
    g4 = empty()
    add_gauss(g4, 7.5, 5.0, 1800.0, sx=0.8, sy=1.2)
    g4[5][5] = 220.0

    return [
        ("E_held + emerging_D", g1, 2),
        ("E_firm + D_firm_bridged_mid9", g2, 2),
        ("Single_wide_finger_EF (no split)", g3, 1),
        ("Firm_Dsharp + weak_D_crosstalk (no ghost)", g4, 1),
    ]


def eval_recording(path: Path, configs: list[SimConfig]) -> None:
    frames = []
    with path.open() as fh:
        for ln in fh:
            rec = json.loads(ln)
            if rec.get("type") == "frame":
                frames.append(rec["grid"])
    if len(frames) < 35:
        raise SystemExit(f"Need >= 35 frames (30 for baseline calibration), got {len(frames)}")

    # 30-frame baseline calibration (matches 0x080179b0)
    cols = 56
    baseline = [[max(frames[k][y][x] for k in range(30)) + 16.0 + 40.0 for x in range(cols)] for y in range(16)]
    for cfg in configs:
        filt = [[float(frames[29][y][x]) for x in range(cols)] for y in range(16)]
        counts = {0: 0, 1: 0, 2: 0, 3: 0}
        for grid in frames[30:]:
            pressure = [[0.0] * cols for _ in range(16)]
            for y in range(16):
                for x in range(cols):
                    filt[y][x] += (grid[y][x] - filt[y][x]) * cfg.iir_alpha
                    d = filt[y][x] - baseline[y][x]
                    if d > 0.0:
                        pressure[y][x] = d
            c = run_frame(pressure, cfg, cols=cols)
            k = min(3, len(c))
            counts[k] += 1
        print(f"{cfg.name:18s} | frames={len(frames)-30} | contacts histogram (0/1/2/3+): {counts}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--recording", type=Path, help="Replay a .jsonl recording from capture_raw.py")
    args = ap.parse_args()

    configs = [
        SimConfig(name="stock"),
        SimConfig(name="v1-conservative", allow_e_split=True, ghost_left_radius=1, recessed_sub=320.0, grad_thresh=320.0, force_split_p=8192.0, max_taxel_gate=1000.0),
        SimConfig(name="v1-aggressive", allow_e_split=True, ghost_left_radius=1, recessed_sub=256.0, grad_thresh=200.0, force_split_p=7168.0, max_taxel_gate=800.0),
    ]

    if args.recording:
        eval_recording(args.recording, configs)
        return

    print("=== Synthetic Sanity Matrix (before real RISE 2 captures) ===")
    for name, grid, expected in make_synthetic_tests():
        print(f"\nScenario: {name} (expected={expected})")
        for cfg in configs:
            contacts = run_frame(grid, cfg)
            ok = "PASS" if len(contacts) == expected else "FAIL"
            xs = [c["x"] for c in contacts]
            print(f"  {cfg.name:18s}: [{ok}] n={len(contacts)} xs={xs}")


if __name__ == "__main__":
    main()
