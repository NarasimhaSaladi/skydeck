"""Deixis-4B click-localization evaluation for Skydeck.

Run:  .venv\\Scripts\\python.exe scripts\\deixis_eval.py

Renders synthetic Windows-like screens with known target boxes, queries the
remote deixis-4b server through the raw HTTP API and through Skydeck's
DeixisGrounder, and writes scripts\\deixis_eval_results.json plus annotated
failure images in scripts\\deixis_failures\\ (synthetic images only).

The server is shared: at most 4 requests in flight, hard budget of 300.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import statistics
import sys
import time
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from freefall.capture.gate import downscale, encode_jpeg  # noqa: E402
from freefall.decide.deixis import DeixisGrounder  # noqa: E402
from freefall.providers._http import aclose_all  # noqa: E402
from freefall.types import Frame  # noqa: E402

BASE = os.environ.get("DEIXIS_BASE_URL", "http://100.65.232.55:8001/v1").rstrip("/")
MODEL = "deixis-4b"
MAX_INFLIGHT = 4
REQUEST_BUDGET = 290
TIMEOUT_S = 30.0
OUT_JSON = ROOT / "scripts" / "deixis_eval_results.json"
FAIL_DIR = ROOT / "scripts" / "deixis_failures"
FONTS = Path(r"C:\Windows\Fonts")

# ---------------------------------------------------------------- contract
CONTRACT_SCHEMA = {
    "anyOf": [
        {
            "properties": {
                "x": {"description": "X coordinate as integer in [0, 1000]", "maximum": 1000, "minimum": 0, "title": "X", "type": "integer"},
                "y": {"description": "Y coordinate as integer in [0, 1000]", "maximum": 1000, "minimum": 0, "title": "Y", "type": "integer"},
            },
            "required": ["x", "y"],
            "title": "VisualLocalizerOutput",
            "type": "object",
        },
        {
            "properties": {"not_found": {"const": True, "title": "Not Found", "type": "boolean"}},
            "required": ["not_found"],
            "title": "NotFound",
            "type": "object",
        },
    ]
}
CONTRACT_PROMPT = (
    "Localize an element on the GUI image according to the provided target and output a click position.\n"
    " * You must output a valid JSON following the format: {'anyOf': [{'properties': {'x': {'description': "
    "'X coordinate as integer in [0, 1000]', 'maximum': 1000, 'minimum': 0, 'title': 'X', 'type': 'integer'}, "
    "'y': {'description': 'Y coordinate as integer in [0, 1000]', 'maximum': 1000, 'minimum': 0, 'title': 'Y', "
    "'type': 'integer'}}, 'required': ['x', 'y'], 'title': 'VisualLocalizerOutput', 'type': 'object'}, "
    "{'properties': {'not_found': {'const': True, 'title': 'Not Found', 'type': 'boolean'}}, "
    "'required': ['not_found'], 'title': 'NotFound', 'type': 'object'}]}\n"
    ' * If the target is not visible on the screen, output {"not_found": true} instead.\n'
    " Your target is:\n"
)


def raw_body(image: bytes, mime: str, target: str, images: int = 1) -> dict:
    url = f"data:{mime};base64," + base64.b64encode(image).decode()
    content = [{"type": "image_url", "image_url": {"url": url}} for _ in range(images)]
    content.append({"type": "text", "text": CONTRACT_PROMPT + target})
    return {
        "model": MODEL,
        "temperature": 0,
        "max_tokens": 128,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "click", "schema": CONTRACT_SCHEMA}},
        "messages": [{"role": "user", "content": content}],
    }


def validate(content) -> tuple[str, dict | None]:
    """'point' | 'not_found' | 'invalid' plus the parsed object."""
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        return "invalid", None
    if not isinstance(obj, dict):
        return "invalid", None
    if set(obj) == {"x", "y"} and all(type(obj[k]) is int and 0 <= obj[k] <= 1000 for k in ("x", "y")):
        return "point", obj
    if set(obj) == {"not_found"} and obj["not_found"] is True:
        return "not_found", obj
    return "invalid", obj


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def jpeg_bytes(img: Image.Image, q: int = 70) -> bytes:
    return encode_jpeg(img, q)


# ---------------------------------------------------------------- HTTP
class Api:
    def __init__(self):
        self.sem = asyncio.Semaphore(MAX_INFLIGHT)
        self.client = httpx.AsyncClient(timeout=TIMEOUT_S, trust_env=False)
        self.sent = 0
        self.inflight = 0
        self.max_inflight = 0
        self.records: list[dict] = []

    async def _slot(self):
        await self.sem.acquire()
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)

    def _release(self):
        self.inflight -= 1
        self.sem.release()

    async def chat(self, body: dict, tag: str, res: str = "") -> dict:
        rec = {"tag": tag, "res": res, "attempts": 0, "retries": 0, "status": None, "latency_ms": None,
               "kind": None, "content": None, "error": None}
        for attempt in range(2):
            if self.sent >= REQUEST_BUDGET:
                rec["error"] = "request budget exhausted"
                break
            self.sent += 1
            rec["attempts"] += 1
            await self._slot()
            t0 = time.perf_counter()
            try:
                r = await self.client.post(f"{BASE}/chat/completions", json=body)
                rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                rec["status"] = r.status_code
                if r.status_code >= 500 and attempt == 0:
                    rec["retries"] += 1
                    continue
                if r.status_code >= 400:
                    rec["error"] = r.text[:400]
                    break
                data = r.json()
                choice = data["choices"][0]
                rec["content"] = choice["message"].get("content")
                rec["finish_reason"] = choice.get("finish_reason")
                rec["usage"] = data.get("usage")
                rec["kind"], rec["parsed"] = validate(rec["content"])
                rec["error"] = None
                break
            except (httpx.TimeoutException, httpx.TransportError, ValueError, KeyError) as e:
                rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                rec["error"] = f"{type(e).__name__}: {e}"[:300]
                if attempt == 0 and isinstance(e, (httpx.TimeoutException, httpx.TransportError)):
                    rec["retries"] += 1
                    continue
                break
            finally:
                self._release()
        rec["ok"] = rec["kind"] in ("point", "not_found")
        self.records.append(rec)
        return rec


# ---------------------------------------------------------------- rendering
_font_cache: dict = {}


def font(size: float, bold: bool = False):
    key = ("b" if bold else "r", max(6, int(size)))
    if key not in _font_cache:
        name = "segoeuib.ttf" if bold else "segoeui.ttf"
        path = FONTS / name if (FONTS / name).exists() else FONTS / "arial.ttf"
        _font_cache[key] = ImageFont.truetype(str(path), key[1])
    return _font_cache[key]


def ifont(size: float):
    key = ("i", max(6, int(size)))
    if key not in _font_cache:
        path = FONTS / "SegoeIcons.ttf"
        if not path.exists():
            path = FONTS / "segmdl2.ttf"
        _font_cache[key] = ImageFont.truetype(str(path), key[1])
    return _font_cache[key]


THEMES = {
    "light": dict(desk1=(0, 103, 192), desk2=(153, 204, 255), win=(255, 255, 255), chrome=(243, 243, 243),
                  text=(26, 26, 26), sub=(100, 100, 100), btn=(253, 253, 253), border=(204, 204, 204),
                  accent=(0, 95, 184), accent_text=(255, 255, 255), field=(255, 255, 255), taskbar=(238, 238, 238),
                  sel=(229, 241, 251), menu=(249, 249, 249), shadow=(0, 0, 0), logo=(0, 120, 212)),
    "dark": dict(desk1=(8, 24, 48), desk2=(70, 40, 100), win=(32, 32, 32), chrome=(44, 44, 44),
                 text=(240, 240, 240), sub=(170, 170, 170), btn=(58, 58, 58), border=(90, 90, 90),
                 accent=(76, 194, 255), accent_text=(0, 0, 0), field=(28, 28, 28), taskbar=(30, 30, 30),
                 sel=(62, 62, 62), menu=(44, 44, 44), shadow=(0, 0, 0), logo=(76, 194, 255)),
}


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower().replace("...", "")).strip("_")


class Scene:
    def __init__(self, W: int, H: int, theme: str, s: float, taskbar: bool = True):
        self.W, self.H, self.s, self.theme = W, H, s, theme
        self.t = THEMES[theme]
        self.img = Image.new("RGB", (W, H), self.t["win"])
        self.d = ImageDraw.Draw(self.img)
        self.el: dict[str, tuple[int, int, int, int]] = {}
        self.tb_h = self.px(48) if taskbar else 0
        self.workH = H - self.tb_h
        self.wallpaper()
        if taskbar:
            self.taskbar()

    def px(self, v: float) -> int:
        return int(round(v * self.s))

    def add(self, key, box):
        self.el[key] = tuple(int(round(v)) for v in box)
        return self.el[key]

    def text(self, xy, txt, size=14, color=None, bold=False, anchor="la"):
        self.d.text(xy, txt, font=font(self.px(size), bold), fill=color or self.t["text"], anchor=anchor)

    def tw(self, txt, size=14, bold=False) -> float:
        return self.d.textlength(txt, font=font(self.px(size), bold))

    def glyph(self, cx, cy, code, size=16, color=None):
        self.d.text((cx, cy), chr(code), font=ifont(self.px(size)), fill=color or self.t["text"], anchor="mm")

    def wallpaper(self):
        a, b = self.t["desk1"], self.t["desk2"]
        for y in range(self.H):
            f = y / max(1, self.H - 1)
            self.d.line([(0, y), (self.W, y)], fill=tuple(int(a[i] + (b[i] - a[i]) * f) for i in range(3)))

    def taskbar(self):
        t, y0 = self.t, self.H - self.tb_h
        self.d.rectangle([0, y0, self.W, self.H], fill=t["taskbar"])
        self.d.line([(0, y0), (self.W, y0)], fill=t["border"])
        cy = y0 + self.tb_h / 2
        ib, gap, sw = self.px(40), self.px(4), self.px(220)
        total = ib + gap + sw + gap + 5 * (ib + gap)
        x = (self.W - total) / 2
        # Start button: four-pane logo
        q, g = self.px(9), self.px(1.5)
        lx, ly = x + ib / 2 - q - g / 2, cy - q - g / 2
        for dx in (0, q + g):
            for dy in (0, q + g):
                self.d.rectangle([lx + dx, ly + dy, lx + dx + q, ly + dy + q], fill=t["logo"])
        self.add("start", (x, cy - ib / 2, x + ib, cy + ib / 2))
        x += ib + gap
        sh = self.px(32)
        self.d.rounded_rectangle([x, cy - sh / 2, x + sw, cy + sh / 2], radius=sh / 2, fill=t["win"], outline=t["border"])
        self.glyph(x + self.px(18), cy, 0xE721, 13, t["sub"])
        self.text((x + self.px(34), cy), "Search", 13, t["sub"], anchor="lm")
        self.add("taskbar_search", (x, cy - sh / 2, x + sw, cy + sh / 2))
        x += sw + gap
        for code in (0xE8B7, 0xE774, 0xE715, 0xE719, 0xE713):
            self.glyph(x + ib / 2, cy, code, 18, t["text"])
            x += ib + gap
        # tray + clock
        cw = self.px(84)
        cx1 = self.W - self.px(8)
        self.text((cx1 - cw / 2, cy - self.px(9)), "10:42 AM", 12, anchor="mm")
        self.text((cx1 - cw / 2, cy + self.px(9)), "19-12-2026", 12, anchor="mm")
        self.add("clock", (cx1 - cw, y0 + self.px(4), cx1, self.H - self.px(4)))
        tx = cx1 - cw - self.px(16)
        for code in (0xE83F, 0xE767, 0xE701):
            self.glyph(tx, cy, code, 15)
            tx -= self.px(26)
        self.glyph(tx - self.px(6), cy, 0xE70E, 12)

    def window(self, x, y, w, h, title, prefix=None, caps=("min", "max", "close")):
        t = self.t
        o = self.px(6)
        self.d.rectangle([x + o, y + o, x + w + o, y + h + o], fill=tuple(max(0, c - 40) for c in t["desk1"]))
        self.d.rectangle([x, y, x + w, y + h], fill=t["win"], outline=t["border"])
        th = self.px(32)
        self.d.rectangle([x + 1, y + 1, x + w - 1, y + th], fill=t["chrome"])
        self.text((x + self.px(12), y + th / 2), title, 12, anchor="lm")
        bw = self.px(46)
        bx = x + w - bw
        codes = {"close": 0xE8BB, "max": 0xE922, "min": 0xE921}
        for cap in reversed(caps):
            self.glyph(bx + bw / 2, y + th / 2, codes[cap], 10)
            if prefix:
                self.add(f"{prefix}_{cap}", (bx, y, bx + bw, y + th))
            bx -= bw
        return y + th

    def button(self, key, x, y, w, h, label, primary=False, size=14, icon=None):
        t = self.t
        self.d.rounded_rectangle([x, y, x + w, y + h], radius=self.px(4),
                                 fill=t["accent"] if primary else t["btn"],
                                 outline=t["accent"] if primary else t["border"])
        col = t["accent_text"] if primary else t["text"]
        if icon:
            gw = self.px(size + 6)
            tot = gw + self.tw(label, size)
            sx = x + (w - tot) / 2
            self.glyph(sx + gw / 2 - self.px(3), y + h / 2, icon, size, col)
            self.text((sx + gw, y + h / 2), label, size, col, anchor="lm")
        else:
            self.text((x + w / 2, y + h / 2), label, size, col, anchor="mm")
        if key:
            self.add(key, (x, y, x + w, y + h))

    def icon_button(self, key, x, y, size, code, gsize=16, outline=False):
        if outline:
            self.d.rounded_rectangle([x, y, x + size, y + size], radius=self.px(4), outline=self.t["border"])
        self.glyph(x + size / 2, y + size / 2, code, gsize)
        if key:
            self.add(key, (x, y, x + size, y + size))

    def field(self, key, x, y, w, h, placeholder=""):
        t = self.t
        self.d.rounded_rectangle([x, y, x + w, y + h], radius=self.px(4), fill=t["field"], outline=t["border"])
        self.d.line([(x + 2, y + h - 1), (x + w - 2, y + h - 1)], fill=t["sub"], width=max(1, self.px(1)))
        if placeholder:
            self.text((x + self.px(10), y + h / 2), placeholder, 13, t["sub"], anchor="lm")
        self.add(key, (x, y, x + w, y + h))

    def checkbox(self, key, x, y, label, checked=False):
        t = self.t
        b = self.px(18)
        if checked:
            self.d.rounded_rectangle([x, y, x + b, y + b], radius=self.px(3), fill=t["accent"])
            self.glyph(x + b / 2, y + b / 2, 0xE73E, 11, t["accent_text"])
        else:
            self.d.rounded_rectangle([x, y, x + b, y + b], radius=self.px(3), outline=t["sub"], width=max(1, self.px(1)))
        self.text((x + b + self.px(8), y + b / 2), label, 13, anchor="lm")
        self.add(key, (x, y - self.px(3), x + b + self.px(8) + self.tw(label, 13) + self.px(4), y + b + self.px(3)))

    def toggle(self, key, x, y, on=False):
        t = self.t
        w, h = self.px(40), self.px(20)
        if on:
            self.d.rounded_rectangle([x, y, x + w, y + h], radius=h / 2, fill=t["accent"])
            r = self.px(6)
            self.d.ellipse([x + w - h / 2 - r, y + h / 2 - r, x + w - h / 2 + r, y + h / 2 + r], fill=t["accent_text"])
        else:
            self.d.rounded_rectangle([x, y, x + w, y + h], radius=h / 2, outline=t["sub"], width=max(1, self.px(1)))
            r = self.px(5)
            self.d.ellipse([x + h / 2 - r, y + h / 2 - r, x + h / 2 + r, y + h / 2 + r], fill=t["sub"])
        self.add(key, (x, y, x + w, y + h))
        return w

    def paragraph(self, x, y, w, lines, size=12, step=20):
        for i, ln in enumerate(lines):
            self.text((x, y + self.px(step) * i), ln, size)


LOREM = [
    "The fourth quarter closed with revenue ahead of plan in every region except EMEA.",
    "Support ticket volume fell eleven percent after the onboarding changes shipped in October.",
    "We recommend extending the pilot to two additional teams before the January review.",
    "Hiring remains on track; three engineering roles were filled during the quarter.",
    "Infrastructure spend rose slightly due to the migration of the analytics cluster.",
    "Next steps are listed in the appendix together with owners and target dates.",
]


def sc_dialog(sc: Scene):
    W, H, px = sc.W, sc.workH, sc.px
    cy = sc.window(px(40), px(30), W - px(80), H - px(60), "Untitled - Notepad")
    x = px(52)
    for m in ("File", "Edit", "View"):
        sc.text((x, cy + px(14)), m, 13, anchor="lm")
        x += sc.tw(m, 13) + px(22)
    sc.paragraph(px(56), cy + px(44), W, ["Meeting notes - Q4 planning", "", *LOREM[:4]], 13, 22)
    dw, dh = px(460), px(190)
    dx, dy = (W - dw) // 2, (H - dh) // 2
    cy2 = sc.window(dx, dy, dw, dh, "Notepad", prefix="dlg", caps=("close",))
    sc.text((dx + px(24), cy2 + px(28)), "Do you want to save changes to Untitled?", 15, anchor="lm")
    sc.d.rectangle([dx + 1, dy + dh - px(64), dx + dw - 1, dy + dh - 1], fill=sc.t["chrome"])
    bw, bh, gap = px(110), px(32), px(8)
    by = dy + dh - px(48)
    cx = dx + dw - px(24) - bw
    sc.button("cancel", cx, by, bw, bh, "Cancel")
    sc.button("dont_save", cx - gap - bw, by, bw, bh, "Don't save")
    sc.button("save", cx - 2 * (gap + bw), by, bw, bh, "Save", primary=True)


def _menubar_toolbar(sc: Scene, title: str):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    cy = sc.window(0, 0, W - 1, H - 1, title, prefix="app")
    x = px(6)
    for m in ("File", "Edit", "View", "Insert", "Format", "Tools", "Help"):
        w = sc.tw(m, 13) + px(20)
        sc.text((x + w / 2, cy + px(14)), m, 13, anchor="mm")
        sc.add(f"menu_{slug(m)}", (x, cy, x + w, cy + px(28)))
        x += w
    ty = cy + px(28)
    sc.d.rectangle([1, ty, W - 2, ty + px(64)], fill=t["chrome"])
    x = px(8)
    for name, code in (("New", 0xE7C3), ("Open", 0xE8E5), ("Save", 0xE74E), ("Print", 0xE749), ("Undo", 0xE7A7),
                       ("Redo", 0xE7A6), ("Cut", 0xE8C6), ("Copy", 0xE8C8), ("Paste", 0xE77F), ("Find", 0xE721)):
        bw = px(56)
        sc.glyph(x + bw / 2, ty + px(22), code, 18)
        sc.text((x + bw / 2, ty + px(46)), name, 11, anchor="mm")
        sc.add(f"tb_{slug(name)}", (x, ty + px(4), x + bw, ty + px(60)))
        x += bw + px(4)
    page_top = ty + px(80)
    pw = min(px(760), W - px(80))
    px0 = (W - pw) // 2
    sc.d.rectangle([px0, page_top, px0 + pw, H - px(40)], fill=(255, 255, 255) if sc.theme == "light" else (40, 40, 40),
                   outline=t["border"])
    sc.text((px0 + px(48), page_top + px(40)), "Quarterly Report", 22, bold=True)
    sc.paragraph(px0 + px(48), page_top + px(90), pw, [ln[:70] for ln in LOREM], 12, 24)
    sc.d.rectangle([1, H - px(28), W - 2, H - 2], fill=t["chrome"])
    sc.text((px(12), H - px(14)), "Page 1 of 3     1,024 words     English (India)", 11, t["sub"], anchor="lm")
    sc.text((W - px(16), H - px(14)), "100%", 11, t["sub"], anchor="rm")
    return cy


def sc_toolbar(sc: Scene):
    _menubar_toolbar(sc, "Quarterly Report.docx - Writer")


def sc_menu(sc: Scene):
    _menubar_toolbar(sc, "Quarterly Report.docx - Writer")
    px, t = sc.px, sc.t
    fx0, fy0, fx1, fy1 = sc.el["menu_file"]
    sc.d.rectangle([fx0, fy0, fx1, fy1], fill=t["sel"])
    sc.text(((fx0 + fx1) / 2, (fy0 + fy1) / 2), "File", 13, anchor="mm")
    items = [("New", "Ctrl+N"), ("New Window", "Ctrl+Shift+N"), ("Open...", "Ctrl+O"), ("Open Recent", ">"), None,
             ("Save", "Ctrl+S"), ("Save As...", "Ctrl+Shift+S"), ("Save All", ""), None, ("Export as PDF", ""),
             ("Page Setup...", ""), ("Print...", "Ctrl+P"), ("Print Preview", ""), None, ("Properties", ""), None,
             ("Close", "Ctrl+W"), ("Exit", "Alt+F4")]
    ih, sh, mw = px(26), px(9), px(270)
    mh = sum(ih if it else sh for it in items) + px(8)
    x0, y0 = fx0, fy1
    o = px(5)
    sc.d.rectangle([x0 + o, y0 + o, x0 + mw + o, y0 + mh + o], fill=(0, 0, 0))
    sc.d.rectangle([x0, y0, x0 + mw, y0 + mh], fill=t["menu"], outline=t["border"])
    y = y0 + px(4)
    for it in items:
        if it is None:
            sc.d.line([(x0 + px(8), y + sh / 2), (x0 + mw - px(8), y + sh / 2)], fill=t["border"])
            y += sh
            continue
        name, short = it
        sc.text((x0 + px(32), y + ih / 2), name, 13, anchor="lm")
        if short:
            sc.text((x0 + mw - px(14), y + ih / 2), short, 12, t["sub"], anchor="rm")
        sc.add(f"mi_{slug(name)}", (x0 + px(4), y, x0 + mw - px(4), y + ih))
        y += ih


def sc_form(sc: Scene):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    w, h = px(560), min(px(590), H - px(30))
    x0, y0 = (W - w) // 2, (H - h) // 2
    cy = sc.window(x0, y0, w, h, "Create account - Contoso")
    sc.text((x0 + px(24), cy + px(20)), "Create your account", 20, bold=True)
    y = cy + px(66)
    for label, key, ph in (("Full name", "field_name", "Jane Doe"), ("Email address", "field_email", "name@example.com"),
                           ("Phone number", "field_phone", "+91 98765 43210"), ("Password", "field_password", "")):
        sc.text((x0 + px(24), y), label, 12)
        sc.field(key, x0 + px(24), y + px(20), w - px(48), px(32), ph)
        if key == "field_password":
            sc.text((x0 + px(36), y + px(36)), "\u2022" * 10, 13, anchor="lm")
        y += px(64)
    y += px(4)
    for i, (label, chk) in enumerate((("Remember me", True), ("Subscribe to the newsletter", False),
                                       ("I agree to the Terms of Service", False)), 1):
        sc.checkbox(f"cb{i}", x0 + px(24), y, label, chk)
        y += px(30)
    by = y0 + h - px(52)
    sc.button("form_cancel", x0 + w - px(24) - px(100), by, px(100), px(32), "Cancel")
    sc.button("submit", x0 + w - px(24) - px(100) - px(8) - px(150), by, px(150), px(32), "Create account", primary=True)


def sc_settings(sc: Scene):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    cy = sc.window(0, 0, W - 1, H - 1, "Settings")
    lw = px(290)
    sc.d.rectangle([1, cy, lw, H - 2], fill=t["chrome"])
    sc.d.ellipse([px(16), cy + px(12), px(64), cy + px(60)], fill=t["accent"])
    sc.text((px(40), cy + px(36)), "AK", 15, t["accent_text"], bold=True, anchor="mm")
    sc.text((px(76), cy + px(26)), "Alex Kim", 14, bold=True, anchor="lm")
    sc.text((px(76), cy + px(46)), "Local account", 12, t["sub"], anchor="lm")
    sc.field("settings_search", px(16), cy + px(74), lw - px(32), px(32), "Find a setting")
    y = cy + px(118)
    for i, (name, code) in enumerate((("System", 0xE770), ("Bluetooth & devices", 0xE702), ("Network & internet", 0xE701),
                                      ("Personalization", 0xE771), ("Apps", 0xE71D), ("Accounts", 0xE77B),
                                      ("Time & language", 0xE775), ("Gaming", 0xE7FC), ("Accessibility", 0xE776),
                                      ("Privacy & security", 0xE72E), ("Windows Update", 0xE895))):
        ih = px(36)
        if i == 0:
            sc.d.rounded_rectangle([px(8), y + 2, lw - px(8), y + ih - 2], radius=px(4), fill=t["sel"])
            sc.d.rounded_rectangle([px(8), y + px(10), px(11), y + ih - px(10)], radius=px(2), fill=t["accent"])
        sc.glyph(px(32), y + ih / 2, code, 15)
        sc.text((px(54), y + ih / 2), name, 13, anchor="lm")
        sc.add(f"nav_{slug(name)}", (px(8), y, lw - px(8), y + ih))
        y += ih
    rx = lw + px(32)
    rw = W - rx - px(32)
    sc.text((rx, cy + px(40)), "System  >  Display", 24, bold=True, anchor="lm")
    y = cy + px(88)
    rows = [("Brightness", "Adjust the brightness of the built-in display", "slider"),
            ("Night light", "Use warmer colors to help block blue light", "toggle_night"),
            ("HDR", "More about HDR", "toggle_hdr"),
            ("Scale", "Change the size of text, apps, and other items", ("dd_scale", "125% (Recommended)")),
            ("Display resolution", "Adjust the resolution to fit your connected display", ("dd_res", "1920 x 1080 (Recommended)")),
            ("Display orientation", "", ("dd_orient", "Landscape"))]
    for title, sub, ctl in rows:
        rh = px(62)
        sc.d.rounded_rectangle([rx, y, rx + rw, y + rh], radius=px(6), fill=t["win"] if sc.theme == "light" else (43, 43, 43),
                               outline=t["border"])
        sc.text((rx + px(20), y + (px(22) if sub else rh / 2)), title, 14, anchor="lm")
        if sub:
            sc.text((rx + px(20), y + px(42)), sub, 12, t["sub"], anchor="lm")
        right = rx + rw - px(20)
        if ctl == "slider":
            sw = px(220)
            sx = right - sw
            sc.d.rounded_rectangle([sx, y + rh / 2 - px(2), right, y + rh / 2 + px(2)], radius=px(2), fill=t["border"])
            sc.d.rounded_rectangle([sx, y + rh / 2 - px(2), sx + sw * 0.7, y + rh / 2 + px(2)], radius=px(2), fill=t["accent"])
            r = px(9)
            kx = sx + sw * 0.7
            sc.d.ellipse([kx - r, y + rh / 2 - r, kx + r, y + rh / 2 + r], fill=t["accent"], outline=t["win"])
            sc.add("slider_brightness", (sx - px(4), y + rh / 2 - px(12), right + px(4), y + rh / 2 + px(12)))
        elif isinstance(ctl, str):
            on = ctl == "toggle_hdr"
            tw = sc.px(40)
            sc.text((right - tw - px(10), y + rh / 2), "On" if on else "Off", 13, anchor="rm")
            sc.toggle(ctl, right - tw, y + rh / 2 - px(10), on)
        else:
            key, val = ctl
            dw = px(240)
            sc.d.rounded_rectangle([right - dw, y + rh / 2 - px(16), right, y + rh / 2 + px(16)], radius=px(4),
                                   fill=t["btn"], outline=t["border"])
            sc.text((right - dw + px(12), y + rh / 2), val, 13, anchor="lm")
            sc.glyph(right - px(16), y + rh / 2, 0xE70D, 10)
            sc.add(key, (right - dw, y + rh / 2 - px(16), right, y + rh / 2 + px(16)))
        y += rh + px(6)


def sc_browser(sc: Scene):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    sc.d.rectangle([0, 0, W - 1, H - 1], fill=t["chrome"])
    th = px(40)
    x = px(8)
    for i, (key, title, code) in enumerate((("tab_github", "GitHub", 0xE774), ("tab_mail", "Inbox - Mail", 0xE715),
                                            ("tab_weather", "Weather - Forecast", 0xE753))):
        tw = px(220)
        if i == 0:
            sc.d.rounded_rectangle([x, px(6), x + tw, th + px(4)], radius=px(8), fill=t["win"])
        sc.glyph(x + px(18), px(6) + (th - px(6)) / 2, code, 13)
        sc.text((x + px(34), px(6) + (th - px(6)) / 2), title, 12, anchor="lm")
        sc.glyph(x + tw - px(16), px(6) + (th - px(6)) / 2, 0xE711, 9, t["sub"])
        sc.add(key, (x, px(6), x + tw, th))
        x += tw + px(2)
    sc.icon_button("new_tab", x + px(6), px(10), px(28), 0xE710, 13)
    bw = px(46)
    for i, code in enumerate((0xE8BB, 0xE922, 0xE921)):
        sc.glyph(W - bw * (i + 0.5), px(18), code, 10)
    ny = th
    sc.d.rectangle([0, ny, W, ny + px(44)], fill=t["win"])
    sc.icon_button("back", px(8), ny + px(6), px(32), 0xE72B, 15)
    sc.icon_button("forward", px(44), ny + px(6), px(32), 0xE72A, 15)
    sc.icon_button("refresh", px(80), ny + px(6), px(32), 0xE72C, 15)
    ax0, ax1 = px(124), W - px(110)
    sc.d.rounded_rectangle([ax0, ny + px(6), ax1, ny + px(38)], radius=px(16), fill=t["chrome"])
    sc.glyph(ax0 + px(18), ny + px(22), 0xE72E, 12, t["sub"])
    sc.text((ax0 + px(36), ny + px(22)), "https://github.com/skydeck/skydeck", 13, anchor="lm")
    sc.add("address", (ax0, ny + px(6), ax1 - px(36), ny + px(38)))
    sc.icon_button("star", ax1 - px(34), ny + px(8), px(28), 0xE734, 14)
    sc.icon_button("extensions", W - px(100), ny + px(6), px(32), 0xEA86, 15)
    sc.icon_button("more", W - px(60), ny + px(6), px(32), 0xE712, 15)
    py = ny + px(44)
    sc.d.line([(0, py), (W, py)], fill=t["border"])
    hdr = (36, 41, 47)
    sc.d.rectangle([0, py + 1, W, py + px(64)], fill=hdr)
    sc.text((px(32), py + px(32)), "GitHub", 20, (255, 255, 255), bold=True, anchor="lm")
    x = px(150)
    for link in ("Product", "Solutions", "Resources", "Pricing"):
        sc.text((x, py + px(32)), link, 14, (230, 230, 230), anchor="lm")
        x += sc.tw(link, 14) + px(28)
    sx = W - px(120)
    sc.d.rounded_rectangle([sx, py + px(16), sx + px(90), py + px(48)], radius=px(6), outline=(200, 200, 200))
    sc.text((sx + px(45), py + px(32)), "Sign up", 14, (255, 255, 255), anchor="mm")
    sc.add("signup", (sx, py + px(16), sx + px(90), py + px(48)))
    iw = sc.tw("Sign in", 14)
    sc.text((sx - px(24) - iw, py + px(32)), "Sign in", 14, (255, 255, 255), anchor="lm")
    sc.add("signin", (sx - px(30) - iw, py + px(18), sx - px(18), py + px(46)))
    body_bg = (13, 17, 23) if sc.theme == "dark" else (255, 255, 255)
    fg = (240, 246, 252) if sc.theme == "dark" else (31, 35, 40)
    sc.d.rectangle([0, py + px(64), W, H], fill=body_bg)
    sc.text((W / 2, py + px(170)), "Build and ship software on a", 34, fg, bold=True, anchor="mm")
    sc.text((W / 2, py + px(220)), "single, collaborative platform", 34, fg, bold=True, anchor="mm")
    sc.text((W / 2, py + px(280)), "Join the world's most widely adopted developer platform.", 16, (140, 150, 160), anchor="mm")
    ex = W / 2 - px(250)
    sc.d.rounded_rectangle([ex, py + px(320), ex + px(300), py + px(364)], radius=px(6), fill=(255, 255, 255), outline=(200, 200, 200))
    sc.text((ex + px(14), py + px(342)), "Enter your email", 14, (110, 110, 110), anchor="lm")
    sc.d.rounded_rectangle([ex + px(310), py + px(320), ex + px(500), py + px(364)], radius=px(6), fill=(31, 136, 61))
    sc.text((ex + px(405), py + px(342)), "Try Copilot free", 14, (255, 255, 255), bold=True, anchor="mm")


def sc_corners(sc: Scene):
    W, H, px, t = sc.W, sc.H, sc.px, sc.t
    sc.d.rectangle([0, 0, W, H], fill=(20, 20, 20) if sc.theme == "dark" else (235, 235, 235))
    bar = (32, 32, 32) if sc.theme == "dark" else (250, 250, 250)
    sc.d.rectangle([0, 0, W, px(48)], fill=bar)
    sc.d.rectangle([0, H - px(48), W, H], fill=bar)
    sc.button("corner_tl", px(8), px(8), px(96), px(32), "Home", icon=0xE80F, size=13)
    sc.text((px(120), px(24)), "IMG_2041.jpg", 13, t["sub"], anchor="lm")
    sc.button("edge_t", W / 2 - px(50), px(8), px(100), px(32), "Share", icon=0xE72D, size=13)
    sc.icon_button("corner_tr", W - px(44), px(6), px(36), 0xE713, 17)
    sc.button("corner_bl", px(8), H - px(40), px(90), px(32), "Help", icon=0xE897, size=13)
    sc.icon_button("corner_br", W - px(44), H - px(42), px(36), 0xEA8F, 17)
    sc.text((W / 2, H - px(24)), "3 of 128     4032 x 3024     2.4 MB", 12, t["sub"], anchor="mm")
    # photo placeholder
    m = px(130)
    x0, y0, x1, y1 = m, px(70), W - m, H - px(70)
    for y in range(int(y0), int(y1)):
        f = (y - y0) / max(1, y1 - y0)
        sc.d.line([(x0, y), (x1, y)], fill=(int(90 + 120 * f), int(150 + 60 * f), int(220 - 40 * f)))
    sc.d.polygon([(x0, y1), (x0 + (x1 - x0) * 0.3, y0 + (y1 - y0) * 0.35), (x0 + (x1 - x0) * 0.55, y1)], fill=(60, 80, 70))
    sc.d.polygon([(x0 + (x1 - x0) * 0.35, y1), (x0 + (x1 - x0) * 0.7, y0 + (y1 - y0) * 0.25), (x1, y1)], fill=(40, 60, 55))
    sc.d.ellipse([x1 - px(150), y0 + px(40), x1 - px(90), y0 + px(100)], fill=(255, 230, 150))
    sc.button("edge_l", px(6), H / 2 - px(18), px(100), px(36), "< Previous", size=13)
    sc.button("edge_r", W - px(80), H / 2 - px(18), px(74), px(36), "Next >", size=13)


def sc_format(sc: Scene):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    cy = sc.window(0, 0, W - 1, H - 1, "Notes.rtf - WordPad")
    x = px(10)
    for i, tab in enumerate(("File", "Home", "View")):
        sc.text((x + px(4), cy + px(14)), tab, 13, t["accent"] if i == 1 else t["text"], anchor="lm")
        x += sc.tw(tab, 13) + px(28)
    ry = cy + px(30)
    sc.d.rectangle([1, ry, W - 2, ry + px(44)], fill=t["chrome"])
    sc.d.rounded_rectangle([px(10), ry + px(8), px(150), ry + px(36)], radius=px(3), fill=t["field"], outline=t["border"])
    sc.text((px(18), ry + px(22)), "Calibri", 13, anchor="lm")
    sc.glyph(px(138), ry + px(22), 0xE70D, 9)
    sc.d.rounded_rectangle([px(156), ry + px(8), px(206), ry + px(36)], radius=px(3), fill=t["field"], outline=t["border"])
    sc.text((px(164), ry + px(22)), "11", 13, anchor="lm")
    x = px(220)
    groups = [[("fmt_bold", 0xE8DD), ("fmt_italic", 0xE8DB), ("fmt_underline", 0xE8DC)],
              [("fmt_left", 0xE8E4), ("fmt_center", 0xE8E3), ("fmt_right", 0xE8E2)],
              [("fmt_bullets", 0xE8FD), ("fmt_link", 0xE71B), ("fmt_image", 0xEB9F)],
              [("fmt_undo", 0xE7A7), ("fmt_redo", 0xE7A6)]]
    for g in groups:
        for key, code in g:
            sc.icon_button(key, x, ry + px(8), px(28), code, 14)
            x += px(30)
        sc.d.line([(x + px(4), ry + px(10)), (x + px(4), ry + px(34))], fill=t["border"])
        x += px(10)
    top = ry + px(60)
    pw = min(px(800), W - px(60))
    p0 = (W - pw) // 2
    sc.d.rectangle([p0, top, p0 + pw, H - px(30)], fill=(255, 255, 255) if sc.theme == "light" else (40, 40, 40), outline=t["border"])
    sc.text((p0 + px(40), top + px(30)), "Shopping list and errands", 18, bold=True)
    sc.paragraph(p0 + px(40), top + px(74), pw, ["- Pick up the dry cleaning before 6 pm", "- Renew the car insurance",
                                                  "- Call the plumber about the kitchen sink", *LOREM[:3]], 13, 26)


def sc_explorer(sc: Scene):
    W, H, px, t = sc.W, sc.workH, sc.px, sc.t
    cy = sc.window(0, 0, W - 1, H - 1, "Documents - File Explorer")
    sc.d.rectangle([1, cy, W - 2, cy + px(44)], fill=t["chrome"])
    sc.button(None, px(10), cy + px(6), px(80), px(32), "New", icon=0xE710, size=13)
    x = px(104)
    for code in (0xE8C6, 0xE8C8, 0xE77F, 0xE8AC, 0xE72D, 0xE74D):
        sc.icon_button(None, x, cy + px(6), px(32), code, 15)
        x += px(36)
    sc.text((x + px(20), cy + px(22)), "Sort", 13, anchor="lm")
    sc.text((x + px(80), cy + px(22)), "View", 13, anchor="lm")
    ay = cy + px(44)
    for i, code in enumerate((0xE72B, 0xE72A, 0xE74A)):
        sc.icon_button(None, px(8) + i * px(34), ay + px(6), px(30), code, 13)
    sc.d.rounded_rectangle([px(116), ay + px(6), W - px(300), ay + px(36)], radius=px(4), fill=t["field"], outline=t["border"])
    sc.text((px(128), ay + px(21)), "This PC  >  Documents", 13, anchor="lm")
    sc.d.rounded_rectangle([W - px(290), ay + px(6), W - px(12), ay + px(36)], radius=px(4), fill=t["field"], outline=t["border"])
    sc.text((W - px(278), ay + px(21)), "Search Documents", 13, t["sub"], anchor="lm")
    ly = ay + px(44)
    sc.d.line([(0, ly), (W, ly)], fill=t["border"])
    nw = px(220)
    y = ly + px(8)
    for item in (("Home", 0xE80F), ("Gallery", 0xE91B), None, ("Desktop", 0xE7F4), ("Downloads", 0xE896),
                 ("Documents", 0xE8A5), ("Pictures", 0xEB9F), ("Music", 0xEC4F), ("Videos", 0xE714), None,
                 ("This PC", 0xE7F8), ("Network", 0xE968)):
        if item is None:
            sc.d.line([(px(12), y + px(6)), (nw - px(12), y + px(6))], fill=t["border"])
            y += px(12)
            continue
        name, code = item
        if name == "Documents":
            sc.d.rectangle([px(4), y, nw - px(4), y + px(30)], fill=t["sel"])
        sc.glyph(px(24), y + px(15), code, 14)
        sc.text((px(44), y + px(15)), name, 13, anchor="lm")
        sc.add(f"nav_{slug(name)}", (px(4), y, nw - px(4), y + px(30)))
        y += px(30)
    sc.d.line([(nw, ly), (nw, H)], fill=t["border"])
    lx = nw + px(12)
    cols = [("Name", lx), ("Date modified", lx + px(330)), ("Type", lx + px(500)), ("Size", lx + px(700))]
    hy = ly + px(8)
    for c, cx in cols:
        if cx < W - px(40):
            sc.text((cx + px(6), hy + px(14)), c, 12, t["sub"], anchor="lm")
    files = [("annual_report_2025.docx", "Microsoft Word Document", "84 KB"), ("backup_2025.zip", "Compressed (zipped) Folder", "1.2 GB"),
             ("budget_2026.xlsx", "Microsoft Excel Worksheet", "36 KB"), ("client_list.csv", "CSV File", "12 KB"),
             ("contract_signed.pdf", "PDF Document", "420 KB"), ("meeting_notes.txt", "Text Document", "3 KB"),
             ("presentation_final.pptx", "PowerPoint Presentation", "8.1 MB"), ("roadmap.png", "PNG File", "640 KB"),
             ("team_photo.jpg", "JPEG File", "2.3 MB"), ("timesheet_nov.xlsx", "Microsoft Excel Worksheet", "22 KB"),
             ("todo.md", "Markdown File", "1 KB"), ("travel_itinerary.docx", "Microsoft Word Document", "51 KB")]
    y = hy + px(30)
    rh = px(28)
    for i, (name, typ, size) in enumerate(files):
        if y + rh > H - px(10):
            break
        sc.glyph(lx + px(16), y + rh / 2, 0xE8A5, 13, t["accent"])
        sc.text((lx + px(34), y + rh / 2), name, 13, anchor="lm")
        sc.text((cols[1][1] + px(6), y + rh / 2), f"1{i % 9}-12-2026 0{i % 9}:1{i % 6} PM", 12, t["sub"], anchor="lm")
        if cols[2][1] < W - px(120):
            sc.text((cols[2][1] + px(6), y + rh / 2), typ, 12, t["sub"], anchor="lm")
        if cols[3][1] < W - px(60):
            sc.text((cols[3][1] + px(6), y + rh / 2), size, 12, t["sub"], anchor="lm")
        sc.add(f"file_{slug(name.split('.')[0])}", (lx, y, cols[1][1], y + rh))
        y += rh


SCENES = {"dialog": sc_dialog, "toolbar": sc_toolbar, "menu": sc_menu, "form": sc_form, "settings": sc_settings,
          "browser": sc_browser, "corners": sc_corners, "format": sc_format, "explorer": sc_explorer}
RES = {"R1": (1280, 800, 1.0), "R2": (1920, 1080, 1.25), "R3": (2560, 1440, 1.5), "R4": (1024, 768, 1.0)}

# (id, scene, res, theme, phrase, phrase_type, target key or None for negative)
CASES = [
    ("P01", "dialog", "R1", "light", "the Save button", "exact", "save"),
    ("P02", "dialog", "R2", "dark", "the button that closes the document without saving the changes", "descriptive", "dont_save"),
    ("P03", "dialog", "R3", "light", "Cancel", "exact", "cancel"),
    ("P04", "dialog", "R4", "dark", "the X that closes the dialog box", "descriptive", "dlg_close"),
    ("P05", "dialog", "R1", "dark", "the rightmost button at the bottom of the dialog", "positional", "cancel"),
    ("P06", "toolbar", "R1", "light", "the Print button in the toolbar", "exact", "tb_print"),
    ("P07", "toolbar", "R2", "light", "the Edit menu", "exact", "menu_edit"),
    ("P08", "toolbar", "R3", "dark", "the toolbar button that reverses the last action", "descriptive", "tb_undo"),
    ("P09", "toolbar", "R4", "light", "the fifth button in the toolbar", "positional", "tb_undo"),
    ("P10", "toolbar", "R2", "dark", "the Help menu", "exact", "menu_help"),
    ("P11", "toolbar", "R3", "light", "the toolbar button for copying the selection to the clipboard", "descriptive", "tb_copy"),
    ("P12", "form", "R1", "light", "the Email address text field", "exact", "field_email"),
    ("P13", "form", "R2", "dark", "the second checkbox", "positional", "cb2"),
    ("P14", "form", "R3", "light", "the input where you type your phone number", "descriptive", "field_phone"),
    ("P15", "form", "R4", "light", "the Create account button", "exact", "submit"),
    ("P16", "form", "R1", "dark", "the checkbox to accept the terms of service", "descriptive", "cb3"),
    ("P17", "form", "R3", "dark", "the last text field in the form", "positional", "field_password"),
    ("P18", "settings", "R2", "light", "Personalization in the sidebar", "exact", "nav_personalization"),
    ("P19", "settings", "R1", "dark", "the toggle switch for Night light", "descriptive", "toggle_night"),
    ("P20", "settings", "R3", "light", "the sixth item in the left navigation menu", "positional", "nav_accounts"),
    ("P21", "settings", "R4", "dark", "Windows Update", "exact", "nav_windows_update"),
    ("P22", "settings", "R2", "dark", "the dropdown for display resolution", "descriptive", "dd_res"),
    ("P23", "settings", "R3", "dark", "the Brightness slider", "exact", "slider_brightness"),
    ("P24", "browser", "R1", "light", "the address bar", "exact", "address"),
    ("P25", "browser", "R2", "light", "the back button", "exact", "back"),
    ("P26", "browser", "R3", "dark", "the button to reload the page", "descriptive", "refresh"),
    ("P27", "browser", "R4", "light", "the tab titled Weather", "exact", "tab_weather"),
    ("P28", "browser", "R2", "dark", "the second tab", "positional", "tab_mail"),
    ("P29", "browser", "R1", "dark", "the button to bookmark this page", "descriptive", "star"),
    ("P30", "browser", "R3", "light", "the Sign up button", "exact", "signup"),
    ("P31", "browser", "R2", "light", "the button that opens a new tab", "descriptive", "new_tab"),
    ("P32", "menu", "R1", "light", "Save As... in the File menu", "exact", "mi_save_as"),
    ("P33", "menu", "R2", "dark", "the Exit menu item", "exact", "mi_exit"),
    ("P34", "menu", "R3", "light", "the menu item for printing the document", "descriptive", "mi_print"),
    ("P35", "menu", "R4", "dark", "the third item in the open menu", "positional", "mi_open"),
    ("P36", "menu", "R2", "light", "the menu option to export the document as a PDF", "descriptive", "mi_export_as_pdf"),
    ("P37", "corners", "R1", "light", "the Home button in the top-left corner", "exact", "corner_tl"),
    ("P38", "corners", "R2", "dark", "the settings gear icon", "descriptive", "corner_tr"),
    ("P39", "corners", "R3", "light", "the Help button", "exact", "corner_bl"),
    ("P40", "corners", "R4", "dark", "the notifications bell icon", "descriptive", "corner_br"),
    ("P41", "corners", "R2", "light", "the Next button on the right edge", "exact", "edge_r"),
    ("P42", "corners", "R1", "dark", "the Previous button", "exact", "edge_l"),
    ("P43", "corners", "R3", "dark", "the Share button at the top", "exact", "edge_t"),
    ("P44", "format", "R1", "light", "the Bold button", "exact", "fmt_bold"),
    ("P45", "format", "R2", "dark", "the Underline button", "exact", "fmt_underline"),
    ("P46", "format", "R3", "light", "the button to align text to the right", "descriptive", "fmt_right"),
    ("P47", "format", "R4", "light", "the Italic formatting button", "exact", "fmt_italic"),
    ("P48", "format", "R2", "light", "the button to insert a hyperlink", "descriptive", "fmt_link"),
    ("P49", "explorer", "R1", "light", "the file named budget_2026.xlsx", "exact", "file_budget_2026"),
    ("P50", "explorer", "R2", "dark", "the fourth file in the list", "positional", "file_client_list"),
    ("P51", "explorer", "R3", "light", "the PDF file", "descriptive", "file_contract_signed"),
    ("P52", "explorer", "R4", "dark", "the Downloads folder in the navigation pane", "exact", "nav_downloads"),
    ("P53", "toolbar", "R2", "light", "the Windows Start button", "exact", "start"),
    ("P54", "settings", "R3", "dark", "the clock in the taskbar", "exact", "clock"),
    ("P55", "browser", "R4", "dark", "the search box on the taskbar", "exact", "taskbar_search"),
    # negatives
    ("N01", "dialog", "R1", "light", "the Delete account button", "negative", None),
    ("N02", "toolbar", "R2", "dark", "the Sign out link", "negative", None),
    ("N03", "form", "R3", "light", "the Play video button", "negative", None),
    ("N04", "settings", "R1", "light", "the Uninstall button", "negative", None),
    ("N05", "browser", "R2", "light", "the Download PDF button", "negative", None),
    ("N06", "menu", "R4", "dark", "the Share menu item", "negative", None),
    ("N07", "format", "R1", "dark", "the Strikethrough button", "negative", None),
    ("N08", "explorer", "R2", "light", "the file named vacation_photos.zip", "negative", None),
    ("N09", "corners", "R3", "light", "the red Emergency Stop button", "negative", None),
    ("N10", "dialog", "R4", "dark", "the Retry button", "negative", None),
]

_scene_cache: dict = {}


def render(scene: str, res: str, theme: str) -> Scene:
    key = (scene, res, theme)
    if key not in _scene_cache:
        W, H, s = RES[res]
        sc = Scene(W, H, theme, s, taskbar=scene != "corners")
        SCENES[scene](sc)
        _scene_cache[key] = sc
    return _scene_cache[key]


def size_class(box) -> str:
    w, h = box[2] - box[0], box[3] - box[1]
    return "small" if w <= 48 and h <= 48 else "normal"


def score(case: dict, kind: str | None, parsed: dict | None, W: int, H: int, box=None):
    """Fill pred/hit/dist for a positive or negative case."""
    out = {"kind": kind, "pred_grid": None, "pred_px": None, "hit": False, "dist_px": None}
    if kind == "point":
        px_, py_ = parsed["x"] * W / 1000, parsed["y"] * H / 1000
        out["pred_grid"] = [parsed["x"], parsed["y"]]
        out["pred_px"] = [round(px_, 1), round(py_, 1)]
        if box:
            out["hit"] = box[0] <= px_ <= box[2] and box[1] <= py_ <= box[3]
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            out["dist_px"] = round(math.hypot(px_ - cx, py_ - cy), 1)
    if box is None:
        out["hit"] = kind == "not_found"
    return out


def annotate(img: Image.Image, box, pred, caption: str, path: Path):
    im = img.copy()
    d = ImageDraw.Draw(im)
    lw = max(2, im.width // 640)
    if box:
        d.rectangle(box, outline=(0, 200, 0), width=lw)
    if pred:
        x, y = pred
        r = max(10, im.width // 120)
        d.ellipse([x - r, y - r, x + r, y + r], outline=(255, 0, 0), width=lw)
        d.line([(x - 2 * r, y), (x + 2 * r, y)], fill=(255, 0, 0), width=lw)
        d.line([(x, y - 2 * r), (x, y + 2 * r)], fill=(255, 0, 0), width=lw)
    f = ImageFont.truetype(str(FONTS / "segoeui.ttf"), max(14, im.width // 90))
    tb = d.textbbox((8, 8), caption, font=f)
    d.rectangle([tb[0] - 6, tb[1] - 6, tb[2] + 6, tb[3] + 6], fill=(0, 0, 0))
    d.text((8, 8), caption, font=f, fill=(255, 255, 0))
    if im.width > 1600:
        im = im.resize((1600, round(im.height * 1600 / im.width)), Image.Resampling.LANCZOS)
    im.save(path)


def pct(vals, p):
    if not vals:
        return None
    v = sorted(vals)
    k = (len(v) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def lat_stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return {"n": 0}
    return {"n": len(vals), "p50": pct(vals, 50), "p90": pct(vals, 90), "p99": pct(vals, 99), "max": round(max(vals), 1),
            "mean": round(statistics.mean(vals), 1)}


def rate(rows, key="hit"):
    n = len(rows)
    k = sum(1 for r in rows if r[key])
    return {"n": n, "hits": k, "rate": round(k / n, 3) if n else None}


# ---------------------------------------------------------------- main
async def main():
    FAIL_DIR.mkdir(parents=True, exist_ok=True)
    for old in FAIL_DIR.glob("*.png"):
        old.unlink()
    api = Api()
    results: dict = {"endpoint": BASE, "model": MODEL, "started": time.strftime("%Y-%m-%d %H:%M:%S")}

    # 1. preflight
    t0 = time.perf_counter()
    try:
        r = await api.client.get(f"{BASE}/models")
        ids = [m.get("id") for m in r.json().get("data", [])]
        results["preflight"] = {"status": r.status_code, "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                                "deixis_listed": MODEL in ids, "models": ids}
    except Exception as e:  # unreachable: report, never fake
        results["preflight"] = {"error": f"{type(e).__name__}: {e}"}
        print("ENDPOINT UNREACHABLE:", results["preflight"]["error"])
        print("Check `tailscale status`.")
        OUT_JSON.write_text(json.dumps(results, indent=2))
        return
    print(f"preflight: HTTP {results['preflight']['status']} in {results['preflight']['latency_ms']} ms, "
          f"deixis listed={results['preflight']['deixis_listed']}")
    if not results["preflight"]["deixis_listed"]:
        OUT_JSON.write_text(json.dumps(results, indent=2))
        return

    # 2+3. synthetic suite (sequential)
    cases = []
    for cid, scene, res, theme, phrase, ptype, key in CASES:
        sc = render(scene, res, theme)
        box = sc.el[key] if key else None
        rec = await api.chat(raw_body(png_bytes(sc.img), "image/png", phrase), f"suite:{cid}", res)
        row = {"id": cid, "scene": scene, "res": res, "size": f"{sc.W}x{sc.H}", "theme": theme, "phrase": phrase,
               "phrase_type": ptype, "target": key, "box": list(box) if box else None,
               "size_class": size_class(box) if box else None, "status": rec["status"], "latency_ms": rec["latency_ms"],
               "content": rec["content"], "error": rec["error"], "retries": rec["retries"],
               "prompt_tokens": (rec.get("usage") or {}).get("prompt_tokens")}
        row.update(score(row, rec["kind"], rec.get("parsed"), sc.W, sc.H, box))
        cases.append(row)
        mark = "HIT " if row["hit"] else "MISS"
        print(f"  {cid} {res} {theme:5} {mark} {row['kind'] or row['error']} {row['pred_px']} {rec['latency_ms']}ms  {phrase}")
    results["cases"] = cases

    # 4. determinism: 5 more repeats of 3 cases
    det = {}
    for cid in ("P01", "P25", "N01"):
        base = next(c for c in cases if c["id"] == cid)
        sc = render(base["scene"], base["res"], base["theme"])
        body = raw_body(png_bytes(sc.img), "image/png", base["phrase"])
        outs = [base["content"]]
        for i in range(5):
            outs.append((await api.chat(body, f"determinism:{cid}:{i}", base["res"]))["content"])
        det[cid] = {"outputs": outs, "identical": len(set(outs)) == 1}
    results["determinism"] = det
    print("determinism:", {k: v["identical"] for k, v in det.items()})

    # 6. Skydeck DeixisGrounder client path
    g = DeixisGrounder(BASE)
    offline = {}
    sample = render("dialog", "R1", "light")
    sjpeg = encode_jpeg(sample.img, 70)
    sframe = Frame(jpeg=sjpeg, width=sample.W, height=sample.H, t=0.0)
    gb = g.body("the Save button", sframe)
    rb = raw_body(sjpeg, "image/jpeg", "the Save button")
    offline["body_equals_contract_with_jpeg_mime"] = gb == rb
    offline["prompt_equals_contract"] = gb["messages"][0]["content"][1]["text"] == CONTRACT_PROMPT + "the Save button"
    offline["image_mime_sent_by_client"] = gb["messages"][0]["content"][0]["image_url"]["url"][:23]
    # scaling unit checks against the formula, independent of the server
    offline["scaling_examples"] = {f"{x},{y}@{w}x{h}": [min(w - 1, x * w // 1000), min(h - 1, y * h // 1000)]
                                   for (x, y, w, h) in ((0, 0, 1280, 720), (500, 500, 1280, 720), (1000, 1000, 1280, 720),
                                                        (999, 1, 1280, 800))}

    def make_frame(sc: Scene) -> Frame:
        small = downscale(sc.img, 1280)
        return Frame(jpeg=encode_jpeg(small, 70), width=small.width, height=small.height, t=0.0)

    async def via_client(target: str, frame: Frame, tag: str, res: str):
        api.sent += 1
        await api._slot()
        out = {"error": None}
        try:
            out["point"] = await g.locate(target, frame)
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"[:300]
            out["point"] = None
        finally:
            api._release()
        out["latency_ms"] = round(g.last_ms, 1)
        api.records.append({"tag": tag, "res": res, "latency_ms": out["latency_ms"], "status": None if out["error"] else 200,
                            "kind": "client", "ok": out["error"] is None, "retries": 0})
        return out

    compare = []
    for cid in ("P01", "P04", "P24", "P44", "P25", "P46", "N01", "N05"):
        base = next(c for c in cases if c["id"] == cid)
        sc = render(base["scene"], base["res"], base["theme"])
        fr = make_frame(sc)
        cl = await via_client(base["phrase"], fr, f"client:{cid}", base["res"])
        raw = await api.chat(raw_body(fr.jpeg, "image/jpeg", base["phrase"]), f"client_raw:{cid}", base["res"])
        expected = None
        if raw["kind"] == "point":
            gx, gy = raw["parsed"]["x"], raw["parsed"]["y"]
            expected = [gx * fr.width / 1000, gy * fr.height / 1000]
        row = {"id": cid, "frame": f"{fr.width}x{fr.height}", "client_point": list(cl["point"]) if cl["point"] else None,
               "client_error": cl["error"], "raw_content": raw["content"], "raw_expected_px": expected,
               "client_ms": cl["latency_ms"], "raw_ms": raw["latency_ms"]}
        if expected and cl["point"]:
            row["max_abs_diff_px"] = round(max(abs(cl["point"][0] - expected[0]), abs(cl["point"][1] - expected[1])), 2)
            row["match"] = row["max_abs_diff_px"] <= 2
        else:
            row["match"] = (raw["kind"] == "not_found" and cl["point"] is None and cl["error"] is None)
        compare.append(row)
        print(f"  client {cid}: client={row['client_point']} raw={raw['content']} match={row['match']}")

    # production pipeline: every >1280 positive case, downscaled to 1280 JPEG q70 exactly as Skydeck captures
    prod = []
    for base in cases:
        if base["target"] is None or base["res"] not in ("R2", "R3"):
            continue
        sc = render(base["scene"], base["res"], base["theme"])
        fr = make_frame(sc)
        k = fr.width / sc.W
        box = [v * k for v in base["box"]]
        cl = await via_client(base["phrase"], fr, f"prod:{base['id']}", base["res"])
        p = cl["point"]
        hit = bool(p) and box[0] - 1 <= p[0] <= box[2] + 1 and box[1] - 1 <= p[1] <= box[3] + 1
        prod.append({"id": base["id"], "res": base["res"], "theme": base["theme"], "size_class": base["size_class"],
                     "phrase_type": base["phrase_type"], "frame": f"{fr.width}x{fr.height}", "box_frame": [round(v, 1) for v in box],
                     "point": list(p) if p else None, "error": cl["error"], "hit": hit, "fullres_hit": base["hit"],
                     "latency_ms": cl["latency_ms"]})
    results["client"] = {"offline_checks": offline, "raw_vs_client": compare, "production_pipeline": prod,
                         "production_hit_rate": rate(prod)}
    print("client production-pipeline hit rate:", rate(prod))

    # 7. robustness
    rob = []

    async def edge(name, body, note, box=None, W=None, H=None):
        rec = await api.chat(body, f"robust:{name}", "edge")
        row = {"name": name, "note": note, "status": rec["status"], "kind": rec["kind"], "content": rec["content"],
               "error": rec["error"], "latency_ms": rec["latency_ms"], "prompt_tokens": (rec.get("usage") or {}).get("prompt_tokens")}
        if box and rec["kind"] == "point":
            row.update({k: v for k, v in score({}, rec["kind"], rec["parsed"], W, H, box).items() if k in ("pred_px", "hit", "dist_px")})
        rob.append(row)
        print(f"  robust {name}: HTTP {rec['status']} {rec['kind']} {rec['content'] or (rec['error'] or '')[:120]}")
        return rec

    tiny = Scene(200, 150, "light", 0.5, taskbar=False)
    tiny.d.rectangle([0, 0, 200, 150], fill=(240, 240, 240))
    tiny.text((100, 40), "File saved.", 22, anchor="mm")
    tiny.button("ok", 120, 100, 64, 30, "OK", primary=True, size=26)
    tiny.button("cancel", 40, 100, 64, 30, "Close", size=26)
    await edge("tiny_200x150", raw_body(png_bytes(tiny.img), "image/png", "the OK button"), "200x150 PNG",
               tiny.el["ok"], 200, 150)
    big = Scene(3840, 2160, "light", 2.0)
    sc_toolbar(big)
    await edge("4k_3840x2160", raw_body(png_bytes(big.img), "image/png", "the Print button in the toolbar"),
               "3840x2160 PNG (token-limit probe)", big.el["tb_print"], 3840, 2160)
    for cid in ("P06", "P24"):
        base = next(c for c in cases if c["id"] == cid)
        sc = render(base["scene"], base["res"], base["theme"])
        rec = await edge(f"jpeg_{cid}", raw_body(jpeg_bytes(sc.img, 70), "image/jpeg", base["phrase"]),
                         f"same image as {cid} as JPEG q70 (PNG gave {base['content']})", tuple(base["box"]), sc.W, sc.H)
        rob[-1]["same_as_png"] = rec["content"] == base["content"]
    d1 = render("dialog", "R1", "light")
    await edge("empty_target", raw_body(png_bytes(d1.img), "image/png", ""), "empty target phrase")
    await edge("whitespace_target", raw_body(png_bytes(d1.img), "image/png", "   \n  "), "whitespace-only target phrase")
    bad = raw_body(b"x", "image/png", "the Save button")
    bad["messages"][0]["content"][0]["image_url"]["url"] = "data:image/png;base64,THIS_IS_NOT_BASE64!!"
    await edge("invalid_base64", bad, "corrupt image data URL")
    await edge("three_images", raw_body(jpeg_bytes(d1.img), "image/jpeg", "the Save button", images=3),
               "3 images (documented max 2)")
    results["robustness"] = rob

    # 8. concurrency burst: the 16 R1 cases, 4 in flight
    r1 = [c for c in cases if c["res"] == "R1"][:16]
    bodies = [(c, raw_body(png_bytes(render(c["scene"], c["res"], c["theme"]).img), "image/png", c["phrase"])) for c in r1]
    tb0 = time.perf_counter()
    burst = await asyncio.gather(*(api.chat(b, f"burst:{c['id']}", c["res"]) for c, b in bodies))
    wall = (time.perf_counter() - tb0) * 1000
    seq_lat = [c["latency_ms"] for c in r1]
    results["burst"] = {
        "n": len(burst), "concurrency": MAX_INFLIGHT, "wall_ms": round(wall, 1),
        "sequential_sum_ms": round(sum(v for v in seq_lat if v), 1),
        "burst_latency": lat_stats([b["latency_ms"] for b in burst]), "sequential_latency_same_cases": lat_stats(seq_lat),
        "outputs_identical_to_sequential": sum(1 for (c, _), b in zip(bodies, burst) if b["content"] == c["content"]),
        "diffs": [{"id": c["id"], "seq": c["content"], "burst": b["content"]} for (c, _), b in zip(bodies, burst)
                  if b["content"] != c["content"]],
        "errors": sum(1 for b in burst if not b["ok"]),
    }
    print("burst:", {k: results["burst"][k] for k in ("wall_ms", "sequential_sum_ms", "outputs_identical_to_sequential", "errors")})

    # 5. real screen: captured once, kept in memory only, never written or printed
    real = {}
    try:
        import mss

        with (getattr(mss, "MSS", None) or mss.mss)() as sct:
            mon = sct.monitors[1]
            shot = sct.grab(mon)
        full = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        del shot
        fr_img = downscale(full, 1280)
        jp = encode_jpeg(fr_img, 70)
        real = {"monitor": f"{full.width}x{full.height}", "frame": f"{fr_img.width}x{fr_img.height}", "targets": []}
        FW, FH = full.width, full.height
        del full, fr_img
        checks = {
            "the Windows Start button": lambda fx, fy: fy > 0.9 and fx < 0.6,
            "the search box on the taskbar": lambda fx, fy: fy > 0.9 and fx < 0.75,  # left- or center-aligned taskbar
            "the clock in the taskbar": lambda fx, fy: fy > 0.9 and fx > 0.8,
        }
        for target, ok in checks.items():
            rec = await api.chat(raw_body(jp, "image/jpeg", target), f"real:{target}", "real")
            row = {"target": target, "status": rec["status"], "content": rec["content"], "latency_ms": rec["latency_ms"]}
            if rec["kind"] == "point":
                fx, fy = rec["parsed"]["x"] / 1000, rec["parsed"]["y"] / 1000
                row["screen_px"] = [round(fx * FW), round(fy * FH)]
                row["plausible"] = ok(fx, fy)
            else:
                row["plausible"] = False
            real["targets"].append(row)
            print(f"  real {target}: {rec['content']} -> {row.get('screen_px')} plausible={row['plausible']} {rec['latency_ms']}ms")
        del jp
    except Exception as e:
        real["error"] = f"{type(e).__name__}: {e}"
    results["real_screen"] = real

    await aclose_all()
    await api.client.aclose()

    # ---------------- aggregate
    pos = [c for c in cases if c["target"]]
    neg = [c for c in cases if not c["target"]]
    pts = [c for c in pos if c["dist_px"] is not None]
    acc = {"overall": rate(pos)}
    for dim in ("res", "theme", "size_class", "phrase_type", "scene"):
        acc[f"by_{dim}"] = {v: rate([c for c in pos if c[dim] == v]) for v in sorted({c[dim] for c in pos})}
    dists = [c["dist_px"] for c in pts]
    acc["dist_to_center_px"] = {"mean": round(statistics.mean(dists), 1) if dists else None,
                                "median": round(statistics.median(dists), 1) if dists else None}
    acc["dist_hits_only_median"] = round(statistics.median([c["dist_px"] for c in pts if c["hit"]]), 1) if pts else None
    acc["positives_answered_not_found"] = [c["id"] for c in pos if c["kind"] == "not_found"]
    results["accuracy"] = acc
    results["negatives"] = {"n": len(neg), "true_negatives": sum(1 for c in neg if c["kind"] == "not_found"),
                            "false_positives": [{"id": c["id"], "phrase": c["phrase"], "pred_px": c["pred_px"]} for c in neg if c["kind"] == "point"],
                            "false_positive_rate": round(sum(1 for c in neg if c["kind"] == "point") / len(neg), 3)}
    allrec = api.records
    results["schema"] = {"responses_with_content": sum(1 for r in allrec if r.get("content") is not None),
                         "invalid": [{"tag": r["tag"], "content": r["content"]} for r in allrec
                                     if r.get("content") is not None and r["kind"] == "invalid"]}
    seqrec = [r for r in allrec if not r["tag"].startswith("burst") and r["latency_ms"] and r.get("status") == 200]
    results["latency"] = {res: lat_stats([r["latency_ms"] for r in seqrec if r["res"] == res])
                          for res in ("R4", "R1", "R2", "R3", "edge", "real")}
    results["latency"]["all_sequential"] = lat_stats([r["latency_ms"] for r in seqrec])
    results["requests"] = {"sent": api.sent, "max_inflight_observed": api.max_inflight,
                           "retries": sum(r.get("retries", 0) for r in allrec),
                           "failed": [{"tag": r["tag"], "status": r["status"], "error": (r["error"] or "")[:200]}
                                      for r in allrec if not r["ok"]]}
    fails = []
    for c in cases:
        if c["hit"]:
            continue
        fails.append({"id": c["id"], "phrase": c["phrase"], "res": c["size"], "theme": c["theme"], "expected_box": c["box"],
                      "predicted_px": c["pred_px"], "kind": c["kind"], "dist_px": c["dist_px"], "error": c["error"]})
        sc = render(c["scene"], c["res"], c["theme"])
        cap = f"{c['id']}: '{c['phrase']}' -> {c['kind']} {c['pred_px'] or ''}"
        annotate(sc.img, c["box"], c["pred_px"], cap, FAIL_DIR / f"{c['id']}.png")
    for p in prod:
        if not p["hit"]:
            base = next(c for c in cases if c["id"] == p["id"])
            sc = render(base["scene"], base["res"], base["theme"])
            k = sc.W / int(p["frame"].split("x")[0])
            pred = [p["point"][0] * k, p["point"][1] * k] if p["point"] else None
            cap = f"{p['id']} (Skydeck 1280 JPEG path): '{base['phrase']}' -> {p['point'] or p['error'] or 'None'}"
            annotate(sc.img, base["box"], pred, cap, FAIL_DIR / f"{p['id']}_client.png")
    results["failures"] = fails
    results["failure_images"] = sorted(str(p) for p in FAIL_DIR.glob("*.png"))
    OUT_JSON.write_text(json.dumps(results, indent=2))

    # ---------------- summary
    print("\n================ SUMMARY ================")
    o = acc["overall"]
    print(f"Positives: {o['hits']}/{o['n']} hits ({o['rate']:.1%}); dist to center mean {acc['dist_to_center_px']['mean']} px, "
          f"median {acc['dist_to_center_px']['median']} px")
    for dim in ("res", "theme", "size_class", "phrase_type", "scene"):
        print(f"  {dim:12}: " + "  ".join(f"{k}={v['hits']}/{v['n']}" for k, v in acc[f"by_{dim}"].items()))
    ng = results["negatives"]
    print(f"Negatives: {ng['true_negatives']}/{ng['n']} not_found; false-positive rate {ng['false_positive_rate']:.0%}")
    print(f"Determinism: {{{', '.join(f'{k}: {v['identical']}' for k, v in det.items())}}}")
    print(f"Client offline checks: {offline}")
    print(f"Client vs raw: {sum(r['match'] for r in compare)}/{len(compare)} match; "
          f"production pipeline hits {rate(prod)['hits']}/{rate(prod)['n']}")
    print(f"Schema: {len(results['schema']['invalid'])} invalid of {results['schema']['responses_with_content']}")
    print(f"{'latency':10} {'n':>4} {'p50':>8} {'p90':>8} {'p99':>8} {'max':>8}")
    for k, v in results["latency"].items():
        if v.get("n"):
            print(f"{k:10} {v['n']:>4} {v['p50']:>8} {v['p90']:>8} {v['p99']:>8} {v['max']:>8}")
    b = results["burst"]
    print(f"Burst x{b['n']} @4: wall {b['wall_ms']} ms vs sequential sum {b['sequential_sum_ms']} ms; "
          f"p50 {b['burst_latency'].get('p50')} vs {b['sequential_latency_same_cases'].get('p50')} ms; "
          f"identical outputs {b['outputs_identical_to_sequential']}/{b['n']}")
    print(f"Requests sent {api.sent}, max in flight {api.max_inflight}, retries {results['requests']['retries']}, "
          f"failed {len(results['requests']['failed'])}")
    print("Failures:")
    for f in fails:
        print(f"  {f['id']} '{f['phrase']}' box={f['expected_box']} pred={f['predicted_px']} ({f['kind'] or f['error']})")
    print(f"Results: {OUT_JSON}")


if __name__ == "__main__":
    asyncio.run(main())
