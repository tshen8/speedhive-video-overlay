#!/usr/bin/env python3
"""Render a synchronized race leaderboard overlay video from a Speedhive session CSV.

Output is a 4K30 chroma-keyed (.mov) starting at race_elapsed_s = 0, ready
for Premiere's Ultra Key on a magenta background.
"""

from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageDraw, ImageFont


# ============ Defaults ============

DEFAULT_CLASS_COLORS = {
    "FL":    "#F39200",
    "FC90":  "#3FB55C",
    "F1200": "#F2C30E",
}
FALLBACK_PALETTE = ["#F39200", "#3FB55C", "#F2C30E",
                    "#5A9DEF", "#E64A4A", "#B566F0"]
ANIM_DURATION_S = 0.4
DEFAULT_FONT_CANDIDATES = [
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]

# Layout (4K pixels)
CANVAS_W, CANVAS_H = 3840, 2160
PANEL_X = 80
PANEL_W = 1100
HEADER_H = 160
ROW_H = 130
CLASS_GAP = 50
NUM_COL_W = 120
BADGE_COL_W = 130
BADGE_W = 110
BADGE_H = 96
SURNAME_X_OFFSET = 30
GAP_RIGHT_PAD = 32

ROW_BG_TOP = "#1F1F1F"
ROW_BG_BOTTOM = "#141414"
ROW_ALPHA = 235  # ~92%


# ============ Color / image helpers ============

def hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


def lighter(rgb, amount=0.25):
    return tuple(min(255, int(c + (255 - c) * amount)) for c in rgb)


def darker(rgb, amount=0.25):
    return tuple(max(0, int(c * (1 - amount))) for c in rgb)


def vgradient(size, top_rgb, bot_rgb):
    w, h = size
    ramp = Image.new("RGB", (1, h))
    px = ramp.load()
    for y in range(h):
        a = y / max(1, h - 1)
        px[0, y] = tuple(int(top_rgb[i] * (1 - a) + bot_rgb[i] * a) for i in range(3))
    return ramp.resize((w, h), Image.BILINEAR)


def hgradient(size, left_rgb, right_rgb):
    w, h = size
    ramp = Image.new("RGB", (w, 1))
    px = ramp.load()
    for x in range(w):
        a = x / max(1, w - 1)
        px[x, 0] = tuple(int(left_rgb[i] * (1 - a) + right_rgb[i] * a) for i in range(3))
    return ramp.resize((w, h), Image.BILINEAR)


def rounded_mask(size, radius):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0], size[1]),
                                        radius=radius, fill=255)
    return m


def ease_in_out(t):
    if t < 0.5:
        return 4 * t * t * t
    return 1 - pow(-2 * t + 2, 3) / 2


# ============ Fonts ============

class Fonts:
    """Resolve bold / bold-italic / regular variants from a single font file
    (typically a macOS .ttc collection) by probing indices.
    """

    def __init__(self, font_path: str):
        self.path = font_path
        styles = self._list_styles()
        self.bold_index = (
            self._find(styles, ["bold"],
                       avoid=["italic", "oblique", "condensed", "light",
                              "thin", "ultralight", "black"])
            or self._find(styles, ["bold"], avoid=["italic", "oblique"])
            or 0
        )
        self.bold_italic_index = (
            self._find(styles, ["bold", "italic"])
            or self._find(styles, ["bold", "oblique"])
            or self.bold_index
        )
        self.regular_index = (
            self._find(styles, ["regular"],
                       avoid=["italic", "oblique", "condensed", "light", "thin"])
            or self._find(styles, ["roman"], avoid=["italic", "oblique"])
            or 0
        )

    def _list_styles(self):
        out = []
        for i in range(40):
            try:
                f = ImageFont.truetype(self.path, 40, index=i)
            except (OSError, ValueError):
                break
            try:
                fam, style = f.getname()
            except Exception:
                fam, style = ("", "")
            out.append((i, fam, style))
        return out

    @staticmethod
    def _find(styles, must_include, avoid=()):
        for i, fam, style in styles:
            full = (fam + " " + style).lower()
            if all(kw in full for kw in must_include) and not any(av in full for av in avoid):
                return i
        return None

    def font(self, size, italic=False, bold=True):
        if italic and bold:
            idx = self.bold_italic_index
        elif bold:
            idx = self.bold_index
        else:
            idx = self.regular_index
        return ImageFont.truetype(self.path, size, index=idx)


# ============ CSV / data ============

@dataclass
class Driver:
    start_number: int
    name: str
    surname: str
    klass: str
    grid_position: int


@dataclass
class Event:
    t: float
    start_number: int
    lap_number: int
    in_pit: bool
    position: int  # overall position_after_lap recorded by the CSV


@dataclass
class DriverState:
    driver: Driver
    last_event: Optional[Event] = None
    in_pit: bool = False


def parse_csv(path):
    drivers = {}
    events = []
    crossings = defaultdict(dict)  # sn -> lap -> t
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            sn = int(row["start_number"])
            klass = row["result_class"].strip()
            name = row["driver_name"].strip()
            surname = name.split()[-1].upper()
            grid = int(row["grid_position"])
            if sn not in drivers:
                drivers[sn] = Driver(sn, name, surname, klass, grid)
            t = float(row["race_elapsed_s"])
            lap = int(row["lap_number"])
            in_pit = row["in_pit"].strip().lower() == "true"
            pos = int(row["position_after_lap"])
            events.append(Event(t, sn, lap, in_pit, pos))
            crossings[sn][lap] = t
    events.sort(key=lambda e: e.t)
    return drivers, events, crossings


def order_classes(drivers):
    """Order classes by lowest grid_position member (so faster class first)."""
    rank = {}
    for d in drivers.values():
        if d.klass not in rank or d.grid_position < rank[d.klass]:
            rank[d.klass] = d.grid_position
    return sorted(rank.keys(), key=lambda k: rank[k])


def resolve_class_colors(classes, override_arg):
    overrides = dict(DEFAULT_CLASS_COLORS)
    if override_arg:
        for pair in override_arg.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                v = v.strip()
                if not v.startswith("#"):
                    v = "#" + v
                overrides[k.strip()] = v
    out = {}
    pi = 0
    for cls in classes:
        if cls in overrides:
            out[cls] = overrides[cls]
        else:
            out[cls] = FALLBACK_PALETTE[pi % len(FALLBACK_PALETTE)]
            pi += 1
    return out


# ============ State reconstruction ============

def initial_states(drivers):
    return {sn: DriverState(d) for sn, d in drivers.items()}


def advance_state(per_state, events, idx, t):
    """idx is a 1-element list acting as a mutable cursor."""
    while idx[0] < len(events) and events[idx[0]].t <= t:
        ev = events[idx[0]]
        ds = per_state[ev.start_number]
        ds.last_event = ev
        ds.in_pit = ev.in_pit
        idx[0] += 1


def class_order(per_state, klass):
    """Order drivers within a class by overall race position.

    Crossed drivers: position_after_lap from their most recent crossing.
    Uncrossed drivers: their first-completed-lap position (a lookahead that
    captures rolling-lap passes already on track at race_elapsed_s = 0).
    """
    members = [ds for ds in per_state.values() if ds.driver.klass == klass]

    def key(ds):
        if ds.last_event is not None:
            # Crossed: official overall position, with higher-lap /
            # earlier-crossing breaking ties between stale crossings.
            return (ds.last_event.position, 0, -ds.last_event.lap_number,
                    ds.last_event.t)
        # Uncrossed: hold at grid position until this driver crosses.
        # crossed flag = 1 lets a crossed driver claim a contested slot.
        return (ds.driver.grid_position, 1, 0, 0.0)

    members.sort(key=key)
    return members


def interval_str(ds, ahead, crossings):
    if ahead is None or ds.last_event is None or ahead.last_event is None:
        return ""
    my_lap = ds.last_event.lap_number
    if ahead.last_event.lap_number > my_lap:
        return f"+{ahead.last_event.lap_number - my_lap}L"
    a_t = crossings[ahead.driver.start_number].get(my_lap)
    if a_t is None:
        return ""
    return f"-{ds.last_event.t - a_t:.3f}"


# ============ Renderer ============

class Renderer:
    def __init__(self, classes, drivers, class_colors, fonts, bg_rgb):
        self.classes = classes
        self.drivers = drivers
        self.class_colors = class_colors
        self.fonts = fonts
        self.bg_rgb = bg_rgb

        self.row_mask = rounded_mask((PANEL_W, ROW_H), 16)
        self.header_mask = rounded_mask((PANEL_W, HEADER_H), 24)
        self.badge_mask = rounded_mask((BADGE_W, BADGE_H), 14)

        self.font_class = fonts.font(96, italic=True, bold=True)
        self.font_pos = fonts.font(64, bold=True)
        self.font_badge = fonts.font(60, bold=True)
        self.font_surname = fonts.font(64, bold=True)
        self.font_gap = fonts.font(56, bold=False)
        self.font_pit = fonts.font(36, bold=True)

        self.row_bg = self._build_row_bg()
        self.header_pills = {cls: self._build_header_pill(cls) for cls in classes}
        self.badges = {cls: self._build_badge(cls) for cls in classes}

        self.class_count = {cls: sum(1 for d in drivers.values() if d.klass == cls)
                            for cls in classes}
        total_h = 0
        for i, cls in enumerate(classes):
            total_h += HEADER_H + self.class_count[cls] * ROW_H
            if i < len(classes) - 1:
                total_h += CLASS_GAP
        self.panel_top = max(0, (CANVAS_H - total_h) // 2)

        self.class_y = {}
        y = self.panel_top
        for cls in classes:
            self.class_y[cls] = y
            y += HEADER_H + self.class_count[cls] * ROW_H + CLASS_GAP
        self.row_top_y = {cls: self.class_y[cls] + HEADER_H for cls in classes}

        self.static_bg = self._build_static_bg()

    def _build_row_bg(self):
        bg = vgradient((PANEL_W, ROW_H),
                       hex_to_rgb(ROW_BG_TOP), hex_to_rgb(ROW_BG_BOTTOM))
        rgba = bg.convert("RGBA")
        alpha = self.row_mask.point(lambda v: int(v * (ROW_ALPHA / 255)))
        rgba.putalpha(alpha)
        return rgba

    def _build_header_pill(self, cls):
        c = hex_to_rgb(self.class_colors[cls])
        grad = hgradient((PANEL_W, HEADER_H),
                         lighter(c, 0.18), darker(c, 0.18))
        rgba = grad.convert("RGBA")
        rgba.putalpha(self.header_mask)
        d = ImageDraw.Draw(rgba)
        text = cls
        bbox = d.textbbox((0, 0), text, font=self.font_class)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        cx = (PANEL_W - tw) // 2 - bbox[0]
        cy = (HEADER_H - th) // 2 - bbox[1]
        d.text((cx + 4, cy + 4), text, font=self.font_class, fill=(0, 0, 0, 140))
        d.text((cx, cy), text, font=self.font_class, fill=(255, 255, 255, 255))
        return rgba

    def _build_badge(self, cls):
        c = hex_to_rgb(self.class_colors[cls])
        grad = vgradient((BADGE_W, BADGE_H), lighter(c, 0.22), c)
        rgba = grad.convert("RGBA")
        rgba.putalpha(self.badge_mask)
        return rgba

    def _build_static_bg(self):
        canvas = Image.new("RGBA", (CANVAS_W, CANVAS_H), self.bg_rgb + (255,))
        for cls in self.classes:
            canvas.alpha_composite(self.header_pills[cls],
                                   (PANEL_X, self.class_y[cls]))
        return canvas

    @staticmethod
    def _scale_alpha(img, factor):
        if factor >= 1.0:
            return img
        out = img.copy()
        a = out.split()[3].point(lambda v: int(v * factor))
        out.putalpha(a)
        return out

    def _draw_row(self, canvas, ds, y, gap_text, pos_in_class):
        opacity = 0.6 if ds.in_pit else 1.0
        text_alpha = int(255 * opacity)
        y = int(round(y))

        canvas.alpha_composite(self._scale_alpha(self.row_bg, opacity),
                               (PANEL_X, y))

        d = ImageDraw.Draw(canvas)

        # Position number
        pos_text = str(pos_in_class)
        bbox = d.textbbox((0, 0), pos_text, font=self.font_pos)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        px = PANEL_X + (NUM_COL_W - tw) // 2 - bbox[0]
        py = y + (ROW_H - th) // 2 - bbox[1]
        d.text((px, py), pos_text, font=self.font_pos,
               fill=(255, 255, 255, text_alpha))

        # Pit indicator (small "P" tucked under the position number)
        if ds.in_pit:
            pbbox = d.textbbox((0, 0), "P", font=self.font_pit)
            pw = pbbox[2] - pbbox[0]
            ph = pbbox[3] - pbbox[1]
            ppx = PANEL_X + NUM_COL_W - pw - 8 - pbbox[0]
            ppy = y + ROW_H - ph - 12 - pbbox[1]
            d.text((ppx, ppy), "P", font=self.font_pit,
                   fill=(255, 90, 90, 255))

        # Number badge
        badge = self._scale_alpha(self.badges[ds.driver.klass], opacity)
        bx = PANEL_X + NUM_COL_W + (BADGE_COL_W - BADGE_W) // 2
        by = y + (ROW_H - BADGE_H) // 2
        canvas.alpha_composite(badge, (bx, by))

        num_text = str(ds.driver.start_number)
        bbox = d.textbbox((0, 0), num_text, font=self.font_badge)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        nx = bx + (BADGE_W - tw) // 2 - bbox[0]
        ny = by + (BADGE_H - th) // 2 - bbox[1]
        d.text((nx + 2, ny + 2), num_text, font=self.font_badge,
               fill=(0, 0, 0, int(140 * opacity)))
        d.text((nx, ny), num_text, font=self.font_badge,
               fill=(255, 255, 255, text_alpha))

        # Surname
        sx = PANEL_X + NUM_COL_W + BADGE_COL_W + SURNAME_X_OFFSET
        bbox = d.textbbox((0, 0), ds.driver.surname, font=self.font_surname)
        sy = y + (ROW_H - (bbox[3] - bbox[1])) // 2 - bbox[1]
        d.text((sx, sy), ds.driver.surname, font=self.font_surname,
               fill=(255, 255, 255, text_alpha))

        # Gap (right-aligned)
        if gap_text:
            bbox = d.textbbox((0, 0), gap_text, font=self.font_gap)
            tw = bbox[2] - bbox[0]
            gx = PANEL_X + PANEL_W - GAP_RIGHT_PAD - tw - bbox[0]
            gy = y + (ROW_H - (bbox[3] - bbox[1])) // 2 - bbox[1]
            d.text((gx, gy), gap_text, font=self.font_gap,
                   fill=(255, 255, 255, text_alpha))

    def render(self, per_state, crossings, anim):
        canvas = self.static_bg.copy()
        for cls in self.classes:
            order = class_order(per_state, cls)
            leader = order[0] if order else None
            for pos, ds in enumerate(order, 1):
                target_y = self.row_top_y[cls] + (pos - 1) * ROW_H
                anim_y = anim.get(ds.driver.start_number, target_y)
                gap = interval_str(ds, leader, crossings) if pos > 1 else ""
                self._draw_row(canvas, ds, anim_y, gap, pos)
        return canvas


# ============ Animation ============

def update_anim(anim_state, per_state, classes, renderer, t):
    """Advance animation state. Returns (per-driver animated_y dict, any_active)."""
    targets = {}
    for cls in classes:
        for pos, ds in enumerate(class_order(per_state, cls), 1):
            targets[ds.driver.start_number] = renderer.row_top_y[cls] + (pos - 1) * ROW_H

    for sn, target_y in targets.items():
        st = anim_state.get(sn)
        if st is None:
            anim_state[sn] = {"target": target_y, "prev": target_y,
                              "start_t": -1.0}
        elif target_y != st["target"]:
            if st["start_t"] < 0:
                cur = st["target"]
            else:
                p = min(1.0, (t - st["start_t"]) / ANIM_DURATION_S)
                cur = st["prev"] + (st["target"] - st["prev"]) * ease_in_out(p)
            st["prev"] = cur
            st["target"] = target_y
            st["start_t"] = t

    out = {}
    active = False
    for sn, st in anim_state.items():
        if st["start_t"] < 0:
            out[sn] = st["target"]
        else:
            p = (t - st["start_t"]) / ANIM_DURATION_S
            if p >= 1.0:
                st["start_t"] = -1.0
                st["prev"] = st["target"]
                out[sn] = st["target"]
            else:
                out[sn] = st["prev"] + (st["target"] - st["prev"]) * ease_in_out(p)
                active = True
    return out, active


# ============ CLI / main ============

def parse_args():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input_csv")
    ap.add_argument("output", nargs="?")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--resolution", default="3840x2160")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--class-colors", default=None,
                    help="Comma-separated CLASS=#HEX overrides, e.g. FL=#F39200,FC90=#3FB55C")
    ap.add_argument("--bg-color", default="FF00FF")
    ap.add_argument("--font", default=None)
    ap.add_argument("--still", type=float, default=None,
                    help="Render a single PNG at this race_elapsed_s and exit")
    return ap.parse_args()


def resolve_font_path(arg):
    if arg:
        if not os.path.exists(arg):
            sys.exit(f"Font not found: {arg}")
        return arg
    for p in DEFAULT_FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    sys.exit("No suitable font found. Pass --font PATH.")


def main():
    args = parse_args()
    global CANVAS_W, CANVAS_H
    CANVAS_W, CANVAS_H = (int(x) for x in args.resolution.lower().split("x"))

    drivers, events, crossings = parse_csv(args.input_csv)
    if not drivers:
        sys.exit(f"No drivers found in {args.input_csv}")

    classes = order_classes(drivers)
    class_colors = resolve_class_colors(classes, getattr(args, "class_colors"))
    bg_rgb = hex_to_rgb("#" + args.bg_color.lstrip("#"))
    font_path = resolve_font_path(args.font)
    fonts = Fonts(font_path)

    print(f"Font: {font_path} (bold={fonts.bold_index}, "
          f"bold_italic={fonts.bold_italic_index}, regular={fonts.regular_index})")
    print(f"Classes: {', '.join(f'{c}={class_colors[c]}' for c in classes)}")
    print(f"Drivers: {len(drivers)}  Events: {len(events)}")

    renderer = Renderer(classes, drivers, class_colors, fonts, bg_rgb)

    if args.still is not None:
        per_state = initial_states(drivers)
        idx = [0]
        advance_state(per_state, events, idx, args.still)
        anim, _ = update_anim({}, per_state, classes, renderer, args.still)
        out_path = args.output or f"still_{int(args.still)}.png"
        renderer.render(per_state, crossings, anim).convert("RGB").save(out_path)
        print(f"Wrote {out_path}")
        return

    if not args.output:
        sys.exit("OUTPUT path required (e.g. overlay.mov)")

    duration_s = args.end if args.end is not None else max(e.t for e in events) + 5.0
    start_s = args.start
    fps = args.fps
    total_frames = int((duration_s - start_s) * fps)
    print(f"Rendering {total_frames} frames "
          f"({start_s:.1f}s → {duration_s:.1f}s @ {fps}fps, {CANVAS_W}x{CANVAS_H})")

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-stats",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{CANVAS_W}x{CANVAS_H}", "-r", str(fps),
        "-i", "-",
        "-c:v", "libx264", "-preset", "medium", "-crf", "16",
        "-pix_fmt", "yuv420p",
        args.output,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

    per_state = initial_states(drivers)
    idx = [0]
    anim_state = {}
    last_bytes = None
    last_event_idx = -1
    last_active = True
    t0 = time.time()
    try:
        for f in range(total_frames):
            t = start_s + f / fps
            advance_state(per_state, events, idx, t)
            anim, active = update_anim(anim_state, per_state, classes, renderer, t)
            need_render = (
                last_bytes is None
                or idx[0] != last_event_idx
                or active
                or last_active
            )
            if need_render:
                img = renderer.render(per_state, crossings, anim)
                last_bytes = img.convert("RGB").tobytes()
                last_event_idx = idx[0]
                last_active = active
            proc.stdin.write(last_bytes)
            if f and f % (fps * 10) == 0:
                el = time.time() - t0
                rate = f / el
                eta = (total_frames - f) / max(rate, 0.001)
                print(f"  frame {f}/{total_frames}  ({rate:.1f} fps render)  "
                      f"ETA {eta:.0f}s", flush=True)
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait()
    print(f"Done in {time.time() - t0:.1f}s → {args.output}")


if __name__ == "__main__":
    main()
