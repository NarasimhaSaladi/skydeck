"""Pillow renderer for the Drop buddy and its pills, after the macOS app
(app/Sources/FreefallClient/UI: Theme.swift, BuddyViews.swift, Overlay.swift).

Sizes are in points (logical pixels); `scale` is the monitor's DPI scale.
Everything is drawn at 2x that and reduced, for anti-aliased edges.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SS = 2  # supersampling
CX, CY = 0.0, 0.0  # body centre: the origin of the view's coordinates
TIP = (CX - 13, CY - 13)  # the drop's tip, which sits at pointer + (24, 20)
PILL_GAP = 22
BUBBLE_W = 264
RIPPLE = 48


def hexc(h: int, a: float = 1.0) -> tuple[int, int, int, int]:
    return (h >> 16) & 255, (h >> 8) & 255, h & 255, round(255 * a)


CANOPY, CANOPY_HI, CANOPY_DEEP = 0x6C9BFF, 0xA8C7FA, 0x7B5CF5  # blue into violet, like the app's mark
SKY, HOLD, HOLD_DEEP = 0x5E9BFF, 0xF2A600, 0xD48A00
CUTAWAY, LANDED = 0xE3365A, 0x1FA971
INK, INK2, INK3 = 0x15171C, 0x5A606C, 0x8C919C
WHITE = 0xFFFFFF

STATES = ("idle", "listening", "thinking", "working", "waiting", "paused", "done", "error")


def dot_color(state: str) -> int:
    return {"waiting": HOLD, "paused": HOLD, "error": CUTAWAY, "done": LANDED}.get(state, CANOPY)


def body_colors(state: str) -> list[tuple[int, int, int, int]]:
    if state in ("waiting", "paused"):
        return [hexc(HOLD, 0.85), hexc(HOLD), hexc(HOLD_DEEP)]
    if state == "error":
        return [hexc(CUTAWAY, 0.85), hexc(CUTAWAY), hexc(CUTAWAY)]
    return [hexc(CANOPY_HI), hexc(CANOPY), hexc(CANOPY_DEEP)]


def glow(state: str) -> tuple[tuple[int, int, int, int], float, float]:
    if state in ("waiting", "paused"):
        return hexc(HOLD, 0.45), 7, 4
    if state == "error":
        return hexc(CUTAWAY, 0.4), 6, 4
    if state == "working":
        return hexc(CANOPY, 0.55), 10, 6
    return hexc(CANOPY, 0.40), 6, 4


_FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_FONTS = {"regular": "segoeui.ttf", "semibold": "seguisb.ttf", "bold": "segoeuib.ttf"}


@lru_cache(maxsize=64)
def font(weight: str, px: float) -> ImageFont.FreeTypeFont:
    size = max(1, round(px))
    for name in (_FONTS[weight], "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(os.path.join(_FONT_DIR, name), size)
        except OSError:
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
    return ImageFont.load_default(size)


# Bubble text is 13.5 pt medium; Segoe UI has no medium, semibold reads closest.
LABEL = ("semibold", 12.0)
BUBBLE = ("semibold", 13.5)
CALLOUT = ("regular", 12.0)
MONO = ("semibold", 11.0)


def text_width(text: str, spec: tuple[str, float]) -> float:
    return font(spec[0], spec[1] * 8).getlength(text) / 8


@dataclass
class Bubble:
    text: str
    style: str = "say"  # "say" or "transcript"
    visible: int = 10**9  # characters typed on so far
    opacity: float = 1.0
    level: float = 0.0  # mic level, for the transcript waveform


@dataclass
class View:
    state: str = "idle"
    time: float = 0.0
    level: float = 0.0
    breath: float = 0.0
    shake: float = 0.0
    burst: float | None = None  # seconds since the done burst started
    label: str = ""  # pill text; "" hides the pill
    confirm: str | None = None
    confirm_left: float = 0.0
    confirm_total: float = 60.0
    bubble: Bubble | None = None
    flip: bool = False  # bubble on the left of the body
    show_body: bool = True


class Canvas:
    """A supersampled drawing surface over the logical rect (x0, y0)-(x1, y1)."""

    def __init__(self, w: float, h: float, scale: float, x0: float = 0.0, y0: float = 0.0):
        self.k = scale * SS
        self.scale = scale
        # Whole device pixels, so the reduced image lands on exact screen pixels.
        self.ox, self.oy = math.floor(x0 * scale) / scale, math.floor(y0 * scale) / scale
        pw, ph = math.ceil((x0 + w - self.ox) * scale), math.ceil((y0 + h - self.oy) * scale)
        self.img = Image.new("RGBA", (max(1, pw) * SS, max(1, ph) * SS), (0, 0, 0, 0))

    def P(self, *v: float):
        """Logical (x, y, x, y, ...) to pixels in this canvas."""
        return tuple((x - (self.oy if i % 2 else self.ox)) * self.k for i, x in enumerate(v))

    def layer(self) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        im = Image.new("RGBA", self.img.size, (0, 0, 0, 0))
        return im, ImageDraw.Draw(im)

    def mask(self) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        im = Image.new("L", self.img.size, 0)
        return im, ImageDraw.Draw(im)

    def _comp(self, part: Image.Image, x: int, y: int) -> None:
        """Composite `part` at pixel (x, y), clipped to the canvas."""
        W, H = self.img.size
        sx, sy = max(0, -x), max(0, -y)
        ex, ey = min(part.width, W - x), min(part.height, H - y)
        if ex <= sx or ey <= sy:
            return
        if (sx, sy, ex, ey) != (0, 0, part.width, part.height):
            part = part.crop((sx, sy, ex, ey))
        self.img.alpha_composite(part, (x + sx, y + sy))

    def put(self, im: Image.Image, opacity: float = 1.0) -> None:
        box = im.getbbox()
        if not box or opacity <= 0:
            return
        part = im.crop(box)
        if opacity < 1.0:
            part.putalpha(part.getchannel("A").point(lambda v: round(v * opacity)))
        self._comp(part, box[0], box[1])

    def fill(self, mask: Image.Image, color: tuple[int, int, int, int], opacity: float = 1.0) -> None:
        box = mask.getbbox()
        if not box:
            return
        a = color[3] / 255 * opacity
        m = mask.crop(box)
        if a < 1:
            m = m.point(lambda v: round(v * a))
        solid = Image.new("RGBA", m.size, color[:3] + (0,))
        solid.putalpha(m)
        self._comp(solid, box[0], box[1])

    def shadow(
        self, mask: Image.Image, color: tuple[int, int, int, int], radius: float, dy: float, opacity: float = 1.0
    ):
        """SwiftUI .shadow: a blurred copy of the shape's alpha, offset down."""
        box = mask.getbbox()
        if not box or color[3] == 0:
            return
        pad = int(radius * self.k * 1.5) + 2
        x0, y0 = box[0] - pad, box[1] - pad
        part = Image.new("L", (box[2] - box[0] + 2 * pad, box[3] - box[1] + 2 * pad), 0)
        part.paste(mask.crop(box), (pad, pad))
        if radius > 0:
            part = part.filter(ImageFilter.GaussianBlur(radius * self.k / 2))
        a = color[3] / 255 * opacity
        part = part.point(lambda v: round(v * a))
        solid = Image.new("RGBA", part.size, color[:3] + (0,))
        solid.putalpha(part)
        self._comp(solid, x0, y0 + round(dy * self.k))

    def text(self, xy, s: str, spec, color, anchor: str = "lm", opacity: float = 1.0) -> None:
        im, d = self.layer()
        c = color[:3] + (round(color[3] * opacity),)
        d.text(self.P(*xy), s, font=font(spec[0], spec[1] * self.k), fill=c, anchor=anchor)
        self.put(im)

    def done(self) -> Image.Image:
        return self.img.reduce(SS)


# --- the Drop ---------------------------------------------------------------


def drop_points(ox: float, oy: float, scale: float = 1.0, steps: int = 40) -> list[tuple[float, float]]:
    """DropShape in a 28 x 28 box at (ox, oy): tip (3, 3), circle r 9 at (16, 16)."""
    a0, a1 = math.atan2(7.34 - 16, 18.43 - 16), math.atan2(18.43 - 16, 7.34 - 16)
    pts = [(3.0, 3.0)]
    for i in range(steps + 1):
        a = a0 + (a1 - a0) * i / steps
        pts.append((16 + 9 * math.cos(a), 16 + 9 * math.sin(a)))
    return [(ox + 16 + (x - 16) * scale, oy + 16 + (y - 16) * scale) for x, y in pts]


@lru_cache(maxsize=16)
def _gradient(colors: tuple, n: int) -> Image.Image:
    """topLeading -> bottomTrailing gradient through `colors`, n x n."""
    t = (np.add.outer(np.arange(n), np.arange(n)) / max(1, 2 * (n - 1))).astype(np.float32)
    c = np.array(colors, np.float32)
    stops = np.linspace(0, 1, len(c))
    out = np.stack([np.interp(t, stops, c[:, i]) for i in range(4)], -1)
    return Image.fromarray(out.round().astype(np.uint8), "RGBA")


@lru_cache(maxsize=8)
def _band(k: float) -> Image.Image:
    """ShimmerBand: 14 x 48, clear -> white 0.8 -> sky 0.5 -> clear, rotated 25 deg."""
    w, h = max(1, round(14 * k)), max(1, round(48 * k))
    x = np.linspace(0, 1, w)
    stops = [0, 1 / 3, 2 / 3, 1]
    cols = np.array([(255, 255, 255, 0), (255, 255, 255, 204), (0x5E, 0x9B, 0xFF, 128), (0x5E, 0x9B, 0xFF, 0)], float)
    row = np.stack([np.interp(x, stops, cols[:, i]) for i in range(4)], -1)
    im = Image.fromarray(np.repeat(row[None], h, 0).round().astype(np.uint8), "RGBA")
    return im.rotate(-25, resample=Image.BICUBIC, expand=True)


def draw_body(cv: Canvas, v: View, cx: float = CX, cy: float = CY) -> None:
    k = cv.k
    s = 1 + 0.035 * v.breath
    ox, oy = cx - 16 + v.shake, cy - 16 - 1.5 * v.breath
    ccx, ccy = ox + 16, oy + 16
    if v.state == "listening":
        for stroke, sc, op in ((1.6, 1 + v.level * 0.9, 0.55), (1.2, 1.3 + v.level * 1.3, 0.22)):
            r = 11 * sc
            im, d = cv.layer()
            d.ellipse(
                cv.P(ccx - r, ccy - r, ccx + r, ccy + r), outline=hexc(CANOPY, op), width=max(1, round(stroke * k))
            )
            cv.put(im)
    if v.burst is not None and v.burst < 0.6:
        b = v.burst / 0.6
        r = 11 * (0.6 + 1.6 * b)
        im, d = cv.layer()
        d.ellipse(cv.P(ccx - r, ccy - r, ccx + r, ccy + r), outline=hexc(LANDED, 0.5 * (1 - b)), width=round(2 * k))
        cv.put(im)

    pts = [cv.P(x, y) for x, y in drop_points(ox, oy, s)]
    mask, md = cv.mask()
    md.polygon(pts, fill=255)
    gc, gr, gdy = glow(v.state)
    cv.shadow(mask, gc, gr, gdy)

    # Body: the state gradient through the drop's mask.
    n = max(2, round(28 * s * k))
    grad = _gradient(tuple(body_colors(v.state)), n)
    body = Image.new("RGBA", cv.img.size, (0, 0, 0, 0))
    gx, gy = cv.P(ccx - 14 * s, ccy - 14 * s)
    body.paste(grad, (round(gx), round(gy)))
    body.putalpha(Image.fromarray(np.minimum(np.asarray(body.getchannel("A")), np.asarray(mask))))
    cv.put(body)

    if v.state == "thinking":
        phase = (v.time % 1.1) / 1.1
        band = _band(k)
        sh = Image.new("RGBA", cv.img.size, (0, 0, 0, 0))
        bx, by = cv.P(ccx - 24 + 48 * phase, ccy)
        sh.paste(band, (round(bx - band.width / 2), round(by - band.height / 2)))
        clip = Image.new("L", cv.img.size, 0)
        ImageDraw.Draw(clip).rectangle(cv.P(ox, oy, ox + 28, oy + 28), fill=255)
        a = np.minimum(np.minimum(np.asarray(sh.getchannel("A")), np.asarray(mask)), np.asarray(clip))
        sh.putalpha(Image.fromarray(a))
        cv.put(sh)

    # Highlight: white 0.35 ellipse 9 x 6 at (12.5, 12.5), rotated -45 deg.
    hx, hy = ox + 16 + (12.5 - 16) * s, oy + 16 + (12.5 - 16) * s
    ell = []
    for i in range(32):
        t = 2 * math.pi * i / 32
        x, y = 4.5 * s * math.cos(t), 3 * s * math.sin(t)
        c, sn = math.cos(-math.pi / 4), math.sin(-math.pi / 4)
        ell.append(cv.P(hx + x * c - y * sn, hy + x * sn + y * c))
    im, d = cv.layer()
    d.polygon(ell, fill=hexc(WHITE, 0.35))
    cv.put(im)

    im, d = cv.layer()
    d.line(pts + [pts[0], pts[1]], fill=hexc(WHITE, 0.95), width=max(1, round(1.6 * k)), joint="curve")
    cv.put(im)

    im, d = cv.layer()
    white = hexc(WHITE)
    if v.state in ("paused", "waiting"):
        for x in (ccx - 3.3, ccx + 1.1):  # two 2.2 pt bars, 2.2 pt apart
            d.rounded_rectangle(cv.P(x, ccy - 3.5, x + 2.2, ccy + 3.5), radius=0.8 * k, fill=white)
    elif v.state == "error":
        d.text(cv.P(ccx, ccy + 0.3), "!", font=font("bold", 10 * k), fill=white, anchor="mm")
    elif v.state == "done":
        d.line(
            [cv.P(ccx - 3.0, ccy + 0.2), cv.P(ccx - 0.9, ccy + 2.4), cv.P(ccx + 3.2, ccy - 2.4)],
            fill=white,
            width=max(1, round(1.7 * k)),
            joint="curve",
        )
    cv.put(im)


# --- surfaces ------------------------------------------------------------------


_SURFACES: dict = {}


def surface(cv: Canvas, mask: Image.Image, tint=(255, 255, 255, 235), opacity: float = 1.0, key=None) -> None:
    """floatingSurface: material fill, 0.5 pt hairline, two soft shadows.
    With a `key` naming the shape, the finished patch is reused across frames."""
    if key is not None:
        key = (key, cv.k, cv.ox, cv.oy, cv.img.size, tint, round(opacity, 2))
        hit = _SURFACES.get(key)
        if hit is not None:
            cv.img.alpha_composite(hit)
            return
        target, cv.img = cv.img, Image.new("RGBA", cv.img.size, (0, 0, 0, 0))
    cv.shadow(mask, (0, 0, 0, 41), 9, 6, opacity)
    cv.shadow(mask, (0, 0, 0, 26), 1, 1, opacity)
    cv.fill(mask, tint, opacity)
    # Hairline: the mask minus itself eroded by one pixel (0.5 pt at 2x).
    m = np.asarray(mask, np.int16)
    e = m.copy()
    e[1:, :] = np.minimum(e[1:, :], m[:-1, :])
    e[:-1, :] = np.minimum(e[:-1, :], m[1:, :])
    e[:, 1:] = np.minimum(e[:, 1:], m[:, :-1])
    e[:, :-1] = np.minimum(e[:, :-1], m[:, 1:])
    cv.fill(Image.fromarray((m - e).astype(np.uint8)), hexc(INK, 0.10), opacity)
    if key is not None:
        patch, cv.img = cv.img, target
        if len(_SURFACES) > 24:
            _SURFACES.clear()
        _SURFACES[key] = patch
        cv.img.alpha_composite(patch)


def capsule_mask(cv: Canvas, x0, y0, x1, y1) -> Image.Image:
    m, d = cv.mask()
    d.rounded_rectangle(cv.P(x0, y0, x1, y1), radius=(y1 - y0) / 2 * cv.k, fill=255)
    return m


def fit(text: str, spec, width: float) -> str:
    if text_width(text, spec) <= width:
        return text
    while text and text_width(text + "\u2026", spec) > width:
        text = text[:-1]
    return text.rstrip() + "\u2026"


def keycap(cv: Canvas, x: float, cy: float, label: str, color=INK, filled=True) -> float:
    """A 22 pt high pill button (PillTextButton); returns its width."""
    w = text_width(label, LABEL) + 18
    if filled:
        im, d = cv.layer()
        d.rounded_rectangle(cv.P(x, cy - 11, x + w, cy + 11), radius=11 * cv.k, fill=hexc(INK, 0.07))
        cv.put(im)
    cv.text((x + w / 2, cy), label, LABEL, hexc(color), anchor="mm")
    return w


def label_pill_width(text: str) -> float:
    return 10 + 6 + 7 + text_width(text, LABEL) + 7 + 18 + 4


def draw_label_pill(cv: Canvas, v: View, cx: float = CX, cy: float = CY) -> None:
    text = v.label
    w = label_pill_width(text)
    h = 26
    top = cy + PILL_GAP
    x0 = cx - w / 2
    surface(cv, capsule_mask(cv, x0, top, x0 + w, top + h), key=("label", w))
    mid = top + h / 2
    op = 0.55 + 0.45 * math.cos(2 * math.pi * v.time / 1.2) if v.state == "listening" else 1.0
    im, d = cv.layer()
    d.ellipse(cv.P(x0 + 10, mid - 3, x0 + 16, mid + 3), fill=hexc(dot_color(v.state), op))
    cv.put(im)
    tx = x0 + 10 + 6 + 7
    cv.text((tx, mid), text, LABEL, hexc(INK))
    if v.state == "thinking":
        # Sky shimmer over the text, sweeping every 1.1 s.
        tw = text_width(text, LABEL)
        phase = (v.time % 1.1) / 1.1
        im, d = cv.layer()
        d.text(cv.P(tx, mid), text, font=font(LABEL[0], LABEL[1] * cv.k), fill=hexc(SKY), anchor="lm")
        a = np.asarray(im.getchannel("A"), np.float32)
        xs = ((np.arange(im.width) / cv.k + cv.ox) - tx) / max(1.0, tw)
        g = np.clip(1 - np.abs(xs - phase) / 0.25, 0, 1)
        im.putalpha(Image.fromarray((a * g[None, :]).astype(np.uint8)))
        cv.put(im)
    # The stop control. Windows has no clickable overlay: Esc twice stops.
    bx = x0 + w - 4 - 18
    im, d = cv.layer()
    d.ellipse(cv.P(bx, mid - 9, bx + 18, mid + 9), fill=hexc(INK, 0.10))
    d.rounded_rectangle(cv.P(bx + 5.5, mid - 3.5, bx + 12.5, mid + 3.5), radius=1.5 * cv.k, fill=hexc(INK))
    cv.put(im)


def confirm_pill_width(summary: str, secs: int) -> float:
    return (
        6 + 22 + 8 + text_width(summary, LABEL) + 8 + text_width(f"in {secs} s", CALLOUT) + 8 + 0.5 + 8
        + text_width("N", LABEL) + 18 + 8 + text_width("Y", LABEL) + 18 + 6
    )  # fmt: skip


def draw_confirm_pill(cv: Canvas, v: View, cx: float = CX, cy: float = CY) -> None:
    secs = max(0, math.ceil(v.confirm_left))
    summary = fit(v.confirm or "", LABEL, 240)
    w, h = confirm_pill_width(summary, secs), 34
    top = cy + PILL_GAP
    x0 = cx - w / 2
    surface(cv, capsule_mask(cv, x0, top, x0 + w, top + h), key=("confirm", w))
    mid = top + h / 2
    rx = x0 + 6
    im, d = cv.layer()
    box = cv.P(rx + 1.1, mid - 9.9, rx + 20.9, mid + 9.9)
    d.ellipse(box, outline=hexc(INK, 0.12), width=round(2.2 * cv.k))
    frac = v.confirm_left / v.confirm_total if v.confirm_total > 0 else 0
    if frac > 0:
        d.arc(box, -90, -90 + 360 * frac, fill=hexc(HOLD), width=round(2.2 * cv.k))
    cv.put(im)
    cv.text((rx + 11, mid), str(secs), MONO, hexc(INK), anchor="mm")
    x = rx + 22 + 8
    cv.text((x, mid), summary, LABEL, hexc(INK))
    x += text_width(summary, LABEL) + 8
    cv.text((x, mid), f"in {secs} s", CALLOUT, hexc(INK2))
    x += text_width(f"in {secs} s", CALLOUT) + 8
    im, d = cv.layer()
    d.rectangle(cv.P(x, mid - 9, x + 0.5, mid + 9), fill=hexc(INK, 0.16))
    cv.put(im)
    x += 0.5 + 8
    # Answer in the terminal: N cancels (Esc on the Mac), Y runs it (Now).
    x += keycap(cv, x, mid, "N", INK, True) + 8
    keycap(cv, x, mid, "Y", CANOPY, False)


def wrap(text: str, spec, width: float, lines: int = 4) -> list[str]:
    out: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split(" "):
            trial = (cur + " " + word) if cur else word
            if text_width(trial, spec) <= width or not cur:
                cur = trial
            else:
                out.append(cur)
                cur = word
        out.append(cur)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = fit(out[-1] + " \u2026", spec, width)
    return [fit(line, spec, width) for line in out]


WAVE_BARS = 6
WAVE_W = 2.0
WAVE_PITCH = 4.5
WAVE_SHAPE = (0.35, 0.65, 1.0, 0.5, 0.8, 0.4)  # bar heights of the reference pill


WAVE_SPAN = WAVE_BARS * WAVE_PITCH - (WAVE_PITCH - WAVE_W) + 9.5  # bars plus the gap to the text


def wave_heights(level: float, t: float) -> list[float]:
    """Bar heights in points: 14 pt at full voice, dots in silence."""
    out = []
    for i, base in enumerate(WAVE_SHAPE):
        wobble = 0.7 + 0.3 * math.sin(t * (7.0 + 1.7 * i) + i * 1.3)
        out.append(max(WAVE_W, 14.0 * base * min(1.0, level) * wobble))
    return out


def bubble_size(b: Bubble) -> tuple[float, float, list[str]]:
    shown = b.text[: b.visible]
    wave = WAVE_SPAN if b.style == "transcript" else 0
    lines = wrap(shown or " ", BUBBLE, 240 - 24 - wave)
    line_h = 18.0
    tw = max(text_width(line, BUBBLE) for line in lines) + (1 + 1.5 if b.style == "transcript" else 0)
    return 12 + wave + tw + 12, 9 + len(lines) * line_h + 9 - 1, lines


def draw_bubble(cv: Canvas, v: View, cx: float = CX, cy: float = CY) -> None:
    b = v.bubble
    if b is None or b.opacity <= 0:
        return
    w, h, lines = bubble_size(b)
    # The tail tip sits 16 pt from the body centre; the transcript has no tail.
    tail = 8 if b.style == "say" else 0
    flip = v.flip
    top = cy - h / 2 - 4 * (1 - b.opacity)
    x0 = cx - 16 - 8 - w if flip else cx + 16 + 8
    rect = (x0, top, x0 + w, top + h)
    m, d = cv.mask()
    d.rounded_rectangle(cv.P(*rect), radius=min(14, h / 2) * cv.k, fill=255)
    if tail:
        mid = top + h / 2
        if flip:
            ex, tip, ctl = rect[2] - 1, rect[2] + tail, rect[2] + 2
        else:
            ex, tip, ctl = rect[0] + 1, rect[0] - tail, rect[0] - 2
        pts = _quad((ex, mid - 5), (ctl, mid - 1), (tip, mid)) + _quad((tip, mid), (ctl, mid + 1), (ex, mid + 5))
        d.polygon([cv.P(x, y) for x, y in pts], fill=255)
    tint = (255, 250, 247, 242) if b.style == "transcript" else (255, 255, 255, 242)
    surface(cv, m, tint, b.opacity, key=("bubble", w, h, tail, flip, round(top, 2)))
    x = rect[0] + 12
    line_h = 18.0
    mid_y = top + h / 2
    if b.style == "transcript":
        im, dd = cv.layer()
        for i, bh in enumerate(wave_heights(b.level, v.time)):
            bx = x + i * WAVE_PITCH
            dd.rounded_rectangle(
                cv.P(bx, mid_y - bh / 2, bx + WAVE_W, mid_y + bh / 2), radius=WAVE_W / 2 * cv.k, fill=hexc(CANOPY)
            )
        cv.put(im, b.opacity)
        x += WAVE_SPAN
    color = hexc(INK)
    y = top + 9 + line_h / 2 - 0.5
    for i, line in enumerate(lines):
        cv.text((x, y + i * line_h), line, BUBBLE, color, opacity=b.opacity)
    if b.style == "transcript" and (v.time % 1.0) < 0.5:
        cx_ = x + text_width(lines[-1], BUBBLE) + 1
        cy_ = y + (len(lines) - 1) * line_h
        im, dd = cv.layer()
        dd.rectangle(cv.P(cx_, cy_ - 7.5, cx_ + 1.5, cy_ + 7.5), fill=hexc(CANOPY, 0.7))
        cv.put(im, b.opacity)


def _quad(p0, c, p1, n: int = 8):
    return [
        (
            (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * c[0] + t * t * p1[0],
            (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * c[1] + t * t * p1[1],
        )
        for t in (i / n for i in range(n + 1))
    ]


def bounds(v: View) -> tuple[float, float, float, float]:
    """The logical rect that holds everything this view draws, shadows included."""
    r = 34.0 if v.show_body else 0.0
    x0, y0, x1, y1 = CX - r, CY - r, CX + r, CY + r
    if v.bubble is not None and v.bubble.opacity > 0:
        w, h, _ = bubble_size(v.bubble)
        bx = CX - 24 - w if v.flip else CX + 24
        x0, x1 = min(x0, bx - 22), max(x1, bx + w + 22)
        y0, y1 = min(y0, CY - h / 2 - 18), max(y1, CY + h / 2 + 22)
    if v.confirm is not None or v.label:
        if v.confirm is not None:
            secs = max(0, math.ceil(v.confirm_left))
            w, h = confirm_pill_width(fit(v.confirm, LABEL, 240), secs), 34
        else:
            w, h = label_pill_width(v.label), 26
        x0, x1 = min(x0, CX - w / 2 - 16), max(x1, CX + w / 2 + 16)
        y1 = max(y1, CY + PILL_GAP + h + 22)
    return x0, y0, x1, y1


def render(v: View, scale: float = 1.0) -> tuple[Image.Image, tuple[float, float]]:
    """The frame, and the logical canvas point of its top-left pixel."""
    x0, y0, x1, y1 = bounds(v)
    cv = Canvas(x1 - x0, y1 - y0, scale, x0, y0)
    if v.show_body:
        draw_body(cv, v)
    draw_bubble(cv, v)
    if v.confirm is not None:
        draw_confirm_pill(cv, v)
    elif v.label:
        draw_label_pill(cv, v)
    return cv.done(), (cv.ox, cv.oy)


def render_ripple(progress: float, scale: float = 1.0) -> Image.Image:
    """Click ripple: canopy ring 26 pt, scale 0.4 -> 1.6, opacity 0.7 -> 0 over 0.6 s.
    RIPPLE pt square, centred on the click."""
    cv = Canvas(RIPPLE, RIPPLE, scale)
    k = min(1.0, max(0.0, progress))
    r = 13 * (0.4 + 1.2 * k)
    c = RIPPLE / 2
    im, d = cv.layer()
    d.ellipse(cv.P(c - r, c - r, c + r, c + r), outline=hexc(CANOPY, 0.7 * (1 - k)), width=round(2 * cv.k))
    cv.put(im)
    return cv.done()


def render_trail(points: list[tuple[float, float]], scale: float = 1.0) -> tuple[Image.Image, tuple[int, int]]:
    """Trail dots behind a flying Drop, oldest first: (image, its top-left in screen pixels).
    Newest dot 7 pt at 0.45 opacity, fading and shrinking to 1 pt (Flight.trail)."""
    pad = 6 * scale
    x0, y0 = min(p[0] for p in points) - pad, min(p[1] for p in points) - pad
    w = max(1, round(max(p[0] for p in points) + pad - x0))
    h = max(1, round(max(p[1] for p in points) + pad - y0))
    im = Image.new("RGBA", (w * SS, h * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    n = len(points)
    for i, (x, y) in enumerate(points):
        k = (n - 1 - i) / max(1, n - 1)  # 0 newest, 1 oldest
        # The tip sits 13 pt up-left of the body centre, where the trail belongs.
        cx, cy = (x - x0 + 13 * scale) * SS, (y - y0 + 13 * scale) * SS
        r = (7 - 6 * k) * scale * SS / 2
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=hexc(CANOPY, 0.45 * (1 - k)))
    return im.resize((w, h), Image.LANCZOS), (round(x0), round(y0))


def premultiplied_bgra(img: Image.Image) -> bytes:
    a = np.asarray(img.convert("RGBA"), np.uint16)
    alpha = a[..., 3:4]
    rgb = (a[..., :3] * alpha + 127) // 255
    out = np.concatenate([rgb[..., ::-1], alpha], -1).astype(np.uint8)
    return out.tobytes()
