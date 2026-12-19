"""Windows command bar. Tk owns the UI; one long-lived asyncio loop runs every request."""

import asyncio
import math
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox

from PIL import Image, ImageDraw, ImageGrab, ImageOps, ImageTk

from freefall._win32 import ensure_dpi_aware
from freefall.providers._http import aclose_all
from freefall.safety import KillSwitch
from freefall.ui import render as R
from freefall.ui.overlay import Overlay

from . import engine, gemini, launcher, secret, windows
from . import settings as prefs
from .journal import Journal
from .settings import BACKENDS, PACE, POINTER, THINKING

# Night sky: near-black with a deep blue glow behind the composer, pills for everything
# that can be pressed, and a soft blue accent.
BG, CARD, FIELD, EDGE, RAISED = "#0c0e14", "#1a1c23", "#1c1e25", "#2b2f3a", "#32363f"
GLOW = "#20379a"
INK, INK2, INK3 = "#e9ebf0", "#b3b8c4", "#7a808d"
CANOPY, HOLD, CUTAWAY, LANDED = "#a8c7fa", "#f6c768", "#f28b82", "#81c995"
FONT, DISPLAY = "Segoe UI", "Segoe UI Light"
WIDTH = 560
PAD = 18
STAGE_H = 262  # the part with the glow: header, greeting, composer, modes, hint, footer
RUN = (72, 36)  # the Run button
HINTS = {
    "Practice": "Shows the first step on screen. Nothing is clicked or typed.",
    "Guide": "Explains and points. You stay in control.",
    "Find": "Name something on screen. Skydeck flies to it without clicking.",
    "Live": "Uses your real mouse and keyboard. Press Esc twice to stop.",
}
APPROVE_SETTLE_S = 0.5  # an approval sooner than this after the pill appears is ignored
QUIET = {"say", "done", "answer", "note", "ask", "wait"}
VERBS = {"click": "Click", "double": "Double-click", "move": "Move the pointer", "scroll": "Scroll", "drag": "Drag"}


def describe(action):
    """A planner line as a short step: 'click 511 696' -> 'Click', 'open "Chrome"' -> 'Open Chrome'.
    Typed text is never shown."""
    verb, _, rest = action.strip().partition(" ")
    quoted = re.search(r'"(.*)"', rest, re.S)
    name = quoted.group(1).strip() if quoted else ""
    if verb in QUIET:
        return ""
    if verb == "open":
        text = "Open " + name
    elif verb == "type":
        text = "Type text"
    elif verb == "press":
        text = "Press " + rest.strip()
    elif verb == "point":
        text = name[:1].upper() + name[1:] if name else "Find the target"
    else:
        text = VERBS.get(verb, verb.replace("_", " ").capitalize())
    return text if len(text) <= 48 else text[:47].rstrip() + "\u2026"


class Runner:
    """One event loop for the app's lifetime, so connections to the Spark stay open between requests."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.running = set()  # asyncio holds tasks weakly; a mic listener is a garbage cycle without this
        threading.Thread(target=self.loop.run_forever, name="skydeck-loop", daemon=True).start()

    def submit(self, coro):
        async def held():
            task = asyncio.current_task()
            self.running.add(task)
            try:
                return await coro
            finally:
                self.running.discard(task)

        return asyncio.run_coroutine_threadsafe(held(), self.loop)

    def close(self):
        async def shutdown():
            # Cancel what is still running (the microphone listener) so streams close cleanly.
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await aclose_all()
            # Whisper runs in worker threads; CUDA work still running at interpreter exit crashes it.
            await asyncio.get_running_loop().shutdown_default_executor()

        try:
            self.submit(shutdown()).result(4)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


def greeting():
    hour = time.localtime().tm_hour
    part = "Good morning" if 5 <= hour < 12 else "Good afternoon" if 12 <= hour < 17 else "Good evening"
    name = windows.first_name()
    return f"{part}, {name}" if name else part


class Tabs:
    """The mode chips, drawn on the glow: the chosen one is a filled pill, the others plain words."""

    def __init__(self, deck, canvas, options, pick, cx, y, cell=86, height=32):
        self.deck, self.canvas, self.size = deck, canvas, (cell - 8, height)
        self.items = {}
        left = cx - cell * len(options) / 2
        for i, name in enumerate(options):
            x, tag = deck.px(left + cell * (i + 0.5)), f"tab-{name}"
            pill = canvas.create_image(x, deck.px(y), tags=tag)
            label = canvas.create_text(x, deck.px(y), text=name, tags=tag)
            deck.clickable(tag, lambda n=name: pick(n))
            self.items[name] = (pill, label)

    def show(self, value, accent=None):
        w, h = self.size
        for name, (pill, label) in self.items.items():
            on = name == value
            # An unchosen chip keeps a see-through pill, so the whole chip takes the click.
            self.canvas.itemconfig(pill, image=self.deck.shape(w, h, h // 2, (accent or RAISED) if on else (0, 0, 0, 0)))
            self.canvas.itemconfig(
                label, fill=(BG if accent else INK) if on else INK2, font=(FONT, 10, "bold" if on else "normal")
            )


class Segment:
    """A pill-shaped segmented control."""

    def __init__(self, deck, parent, options, pick, width, height=32, bg=BG):
        self.deck, self.pick = deck, pick
        cell = (width - 6) / len(options)
        self.size = (round(cell), height - 6)
        self.box = tk.Label(parent, image=deck.shape(width, height, height // 2, FIELD), bd=0, bg=bg)
        windows.clip_children(self.box)
        self.cells = {}
        for i, name in enumerate(options):
            c = tk.Label(self.box, text=name, compound="center", bd=0, bg=FIELD, cursor="hand2")
            c.place(x=deck.px(3 + i * cell), y=deck.px(3), width=deck.px(cell), height=deck.px(height - 6))
            c.bind("<Button-1>", lambda _, n=name: self.pick(n))
            self.cells[name] = c

    def show(self, value, accent=None):
        for name, c in self.cells.items():
            on = name == value
            c.config(
                image=self.deck.shape(*self.size, self.size[1] // 2, accent or RAISED) if on else "",
                fg=(BG if accent else INK) if on else INK2,
                font=(FONT, 10, "bold" if on else "normal"),
            )


class Deck:
    def __init__(self, root, hotkey=True, file=None):
        self.root = root
        self.file = file
        self.settings = prefs.load(file)
        self.k = root.winfo_fpixels("1i") / 96
        self.art = {}
        root.title("Skydeck")
        root.configure(bg=BG)
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        self.events = queue.SimpleQueue()
        self.runner = Runner()
        # Load Whisper now (a few seconds, once) so the first mic press starts transcribing at once.
        threading.Thread(target=self.preload_speech, name="whisper-load", daemon=True).start()
        self.busy = self.closing = self.live_ok = self.partial = False
        self.hotkey = hotkey
        self.job = self.snip = self.pill = self.kill = None
        self.ears = self.brain = self.pending = self.listening = None  # hands-free: the listener's stop flag, the running Brain, early final words, the listener job
        self.queue = []  # spoken requests waiting for the running task, oldest first
        self.forming = None  # a request heard mid-sentence while a task runs; its final words follow
        self.recall = []  # (when, mode, request, result) of finished tasks, for follow-ups
        self.log = Journal((file or prefs.path()).parent / "logs")
        self.asking = self.confirm = None  # a risky step waiting for yes or no: (future, step), and its window
        self.unasked = False  # a request heard during that wait was an answer; its final words are too
        self.overlay = None
        self.history = []
        self.steps = []
        self.mode = self.settings.mode
        self.text = tk.StringVar()
        self.status = tk.StringVar(value="Ready")
        self.hint = tk.StringVar()
        self.build()
        self.select(self.mode)
        self.buddy()
        root.update_idletasks()
        root.geometry(f"+{max(0, (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2)}+{self.px(64)}")
        windows.round_corners(windows.hwnd_of(root))
        self.entry.focus_force()
        launcher.preload()
        if hotkey:
            threading.Thread(target=windows.shortcut, args=(self.send,), daemon=True).start()
        root.after(30, self.poll)

    # --- drawing helpers ---------------------------------------------------------

    def px(self, n):
        return round(n * self.k)

    def shape(self, w, h, r, fill, outline=None):
        key = (w, h, r, fill, outline)
        if key not in self.art:
            s = 3
            im = Image.new("RGBA", (self.px(w) * s, self.px(h) * s), (0, 0, 0, 0))
            ImageDraw.Draw(im).rounded_rectangle(
                (0, 0, im.width - 1, im.height - 1),
                self.px(r) * s,
                fill=fill,
                outline=outline,
                width=round(self.k * s) if outline else 0,
            )
            self.art[key] = ImageTk.PhotoImage(im.resize((self.px(w), self.px(h)), Image.LANCZOS))
        return self.art[key]

    def icon(self, name, color=CANOPY, size=28):
        key = (name, color, size)
        if key not in self.art:
            s = 4
            n = self.px(size) * s
            im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            u = n / 28
            if name == "drop":
                # The mark: blue running into violet, top to bottom.
                d.polygon([(x * u, y * u) for x, y in R.drop_points(0, 0, 1.15)], fill="white")
                tint = ImageOps.colorize(Image.linear_gradient("L").resize((n, n)), "#7fb0ff", "#b78cff")
                tint.putalpha(im.getchannel("A"))
                im, d = tint, ImageDraw.Draw(tint)
                d.ellipse((11 * u, 11 * u, 16 * u, 16 * u), fill=(255, 255, 255, 150))
            elif name == "mic":
                d.ellipse((1.5 * u, 1.5 * u, 26.5 * u, 26.5 * u), outline=color, width=round(1.6 * u))
                d.rounded_rectangle((11 * u, 6.5 * u, 17 * u, 16 * u), 3 * u, fill=color)
                d.arc((8 * u, 8 * u, 20 * u, 19.5 * u), 0, 180, fill=color, width=round(1.5 * u))
                d.line((14 * u, 19.5 * u, 14 * u, 22.5 * u), fill=color, width=round(1.5 * u))
            elif name == "gear":
                for a in range(0, 360, 45):
                    d.pieslice((3 * u, 3 * u, 25 * u, 25 * u), a - 11, a + 11, fill=color)
                d.ellipse((6.5 * u, 6.5 * u, 21.5 * u, 21.5 * u), fill=color)
                d.ellipse((10.5 * u, 10.5 * u, 17.5 * u, 17.5 * u), fill=(0, 0, 0, 0))
            self.art[key] = ImageTk.PhotoImage(im.resize((self.px(size), self.px(size)), Image.LANCZOS))
        return self.art[key]

    def glow(self, w, h):
        """The backdrop: a deep blue glow that fades into the window colour at every edge."""
        key = ("glow", w, h)
        if key not in self.art:
            size = (self.px(w), self.px(h))
            mask = ImageOps.invert(Image.radial_gradient("L")).resize(size, Image.BICUBIC)
            mask = mask.point(lambda v: round(255 * (v / 255) ** 1.2))
            art = Image.composite(Image.new("RGB", size, GLOW), Image.new("RGB", size, BG), mask)
            self.art[key] = ImageTk.PhotoImage(art)
        return self.art[key]

    def clickable(self, tag, action):
        """Make the canvas items with this tag act like a button."""
        c = self.stage
        c.tag_bind(tag, "<Button-1>", lambda _: action())
        c.tag_bind(tag, "<Enter>", lambda _: c.config(cursor="hand2"))
        c.tag_bind(tag, "<Leave>", lambda _: c.config(cursor=""))

    def chip(self, parent, text, action, w, h=30, fill=CARD, fg=INK2, bg=BG, bold=False, outline=None):
        c = tk.Label(
            parent,
            image=self.shape(w, h, h // 2, fill, outline),
            text=text,
            compound="center",
            fg=fg,
            bg=bg,
            bd=0,
            font=(FONT, 10, "bold" if bold else "normal"),
            cursor="hand2",
        )
        c.bind("<Button-1>", lambda _: action())
        return c

    # --- layout ------------------------------------------------------------------

    def build(self):
        root, px = self.root, self.px
        inner = WIDTH - 2 * PAD

        # Everything above the timeline is drawn on one canvas, so it can sit on the glow.
        W = WIDTH
        self.stage = c = tk.Canvas(root, width=px(W), height=px(STAGE_H), bg=BG, highlightthickness=0, bd=0)
        c.pack()
        windows.clip_children(c)
        c.create_image(0, 0, anchor="nw", image=self.glow(W, STAGE_H))
        c.bind("<ButtonPress-1>", self.grab)
        c.bind("<B1-Motion>", self.drag)

        def words(x, y, text, color=INK2, size=10, anchor="w", weight="normal", family=FONT, tags=()):
            return c.create_text(px(x), px(y), text=text, fill=color, anchor=anchor, font=(family, size, weight), tags=tags)

        def pill(x, y, w, h, text, action, fill=CARD, fg=INK2, outline=None):
            """A pill button centred at (x, y). Returns its label, so the words can change."""
            tag = f"pill-{text}"
            c.create_image(px(x), px(y), image=self.shape(w, h, h // 2, fill, outline), tags=tag)
            label = words(x, y, text, fg, anchor="center", tags=tag)
            self.clickable(tag, action)
            return label

        # Header: the mark and name, then status, whose models, Snip and Settings.
        top, right = 30, W - PAD
        c.create_image(px(PAD + 13), px(top), image=self.icon("drop"))
        words(PAD + 32, top, "Skydeck", INK, 13, weight="bold")
        c.create_image(px(right - 10), px(top), image=self.icon("gear", INK2, 20), tags="gear")
        self.clickable("gear", self.toggle_settings)
        pill(right - 58, top, 52, 26, "Snip", self.capture)
        # Whose models are in use, always in view. A click opens the settings that change it.
        self.where = pill(right - 127, top, 66, 26, "Local", self.toggle_settings, outline=EDGE)
        self.badge()
        self.status_item = words(right - 172, top, "Ready", anchor="e")
        self.dot, self.lamp = c, c.create_oval(0, 0, 0, 0, fill=LANDED, outline="")
        self.lit("Ready")

        words(W / 2, 76, greeting(), INK, 19, "center", family=DISPLAY)

        # The composer: one pill holding the microphone, the request and Run.
        fy = 104
        c.create_image(px(PAD), px(fy), anchor="nw", image=self.shape(inner, 56, 28, FIELD))
        self.mic = tk.Label(c, image=self.icon("mic", CANOPY, 34), bg=FIELD, bd=0, cursor="hand2")
        c.create_window(px(PAD + 12), px(fy + 11), anchor="nw", window=self.mic)
        self.mic.bind("<Button-1>", lambda _: self.speak())
        self.entry = tk.Entry(
            c,
            textvariable=self.text,
            bg=FIELD,
            fg=INK,
            insertbackground=CANOPY,
            font=(FONT, 13),
            relief="flat",
            bd=0,
            highlightthickness=0,
            disabledbackground=FIELD,
            disabledforeground=INK2,
        )
        c.create_window(px(PAD + 58), px(fy + 13), anchor="nw", window=self.entry, width=px(inner - 58 - 92), height=px(30))
        self.entry.bind("<Return>", lambda _: self.submit())
        self.ghost = tk.Label(c, text="Ask Skydeck to do something", bg=FIELD, fg=INK3, font=(FONT, 13), anchor="w")
        self.ghost.bind("<Button-1>", lambda _: self.entry.focus_set())
        self.ghost_item = c.create_window(px(PAD + 60), px(fy + 13), anchor="nw", window=self.ghost, height=px(30))
        self.text.trace_add("write", lambda *_: self.placeholder())
        self.go = self.chip(c, "Run", self.submit, *RUN, CANOPY, BG, FIELD, bold=True)
        c.create_window(px(PAD + inner - RUN[0] - 10), px(fy + 10), anchor="nw", window=self.go)
        self.placeholder()

        self.modes = Tabs(self, c, engine.MODES, self.select, W / 2, 190)
        hint = words(W / 2, 222, "", anchor="center")
        self.help = tk.StringVar(value="Ctrl + Shift + Space shows or stops")
        tip = words(PAD + 2, 246, self.help.get(), INK3, 9)
        self.hint.trace_add("write", lambda *_: c.itemconfig(hint, text=self.hint.get()))
        self.help.trace_add("write", lambda *_: c.itemconfig(tip, text=self.help.get()))
        for x, label, action in ((right - 16, "Quit", self.close), (right - 62, "Hide", self.hide)):
            words(x, 246, label, INK3, 9, "center", tags=f"link-{label}")
            self.clickable(f"link-{label}", action)

        self.rule = tk.Frame(root, bg=EDGE, height=1)
        self.feed = tk.Text(
            root,
            height=1,
            width=1,
            wrap="word",
            state="disabled",
            relief="flat",
            bd=0,
            highlightthickness=0,
            bg=CARD,
            fg=INK,
            font=(FONT, 10),
            padx=px(14),
            pady=px(10),
            spacing1=px(2),
            spacing3=px(3),
            cursor="arrow",
            tabs=(px(inner - 30), "right"),
        )
        self.feed.tag_configure("title", foreground=INK, font=(FONT, 11, "bold"))
        self.feed.tag_configure("meta", foreground=INK3, font=("Consolas", 9))
        self.feed.tag_configure("ok", foreground=LANDED)
        self.feed.tag_configure("bad", foreground=CUTAWAY)
        self.feed.tag_configure("dim", foreground=INK2)
        self.feed.tag_configure("gap", font=(FONT, 4))
        # The settings scroll when the bar would not fit the screen.
        self.panel = tk.Frame(root, bg=BG)
        self.sheet = tk.Canvas(self.panel, bg=BG, highlightthickness=0, bd=0)
        self.sheet.pack(fill="both", expand=True)
        self.sheet_in = tk.Frame(self.sheet, bg=BG)
        self.sheet.create_window(0, 0, anchor="nw", window=self.sheet_in, width=px(inner))
        self.build_settings(self.sheet_in)
        self.sheet_in.bind("<Configure>", lambda _: self.fit_settings())
        root.bind_all("<MouseWheel>", self.wheel_settings)

        self.foot = tk.Frame(root, bg=BG, height=px(8))  # the timeline and settings open above this
        self.foot.pack(fill="x")
        root.bind("<Escape>", lambda _: self.hide())

    def build_settings(self, panel):
        px = self.px
        self.controls = {}

        def row(label, note=""):
            f = tk.Frame(panel, bg=BG)
            f.pack(fill="x", pady=px(3))
            left = tk.Frame(f, bg=BG)
            left.pack(side="left")
            tk.Label(left, text=label, bg=BG, fg=INK, font=(FONT, 10), anchor="w").pack(anchor="w")
            if note:
                tk.Label(left, text=note, bg=BG, fg=INK3, font=(FONT, 8), anchor="w").pack(anchor="w")
            return f

        def choice(name, options, label, note=""):
            seg = Segment(self, row(label, note), options, lambda v: self.change(name, v), 66 * len(options), 28)
            seg.box.pack(side="right")
            self.controls[name] = lambda: seg.show(getattr(self.settings, name))

        def switch(name, label, note=""):
            seg = Segment(self, row(label, note), ("Off", "On"), lambda v: self.change(name, v == "On"), 104, 28)
            seg.box.pack(side="right")
            self.controls[name] = lambda: seg.show("On" if getattr(self.settings, name) else "Off")

        def number(name, label, step, unit="", note=""):
            f = row(label, note)
            self.chip(f, "+", lambda: self.change(name, getattr(self.settings, name) + step), 28, 28).pack(side="right")
            value = tk.Label(f, bg=BG, fg=INK, font=("Consolas", 10), width=7)
            value.pack(side="right")
            self.chip(f, "\u2212", lambda: self.change(name, getattr(self.settings, name) - step), 28, 28).pack(
                side="right"
            )
            self.controls[name] = lambda: value.config(text=f"{getattr(self.settings, name)}{unit}")

        tk.Label(panel, text="Settings", bg=BG, fg=INK3, font=(FONT, 9, "bold"), anchor="w").pack(fill="x")
        choice("backend", BACKENDS, "Models", "Local: your Spark over Tailscale.  Gemini: Google's API")
        self.models_row = panel.winfo_children()[-1]
        self.build_gemini(row)
        self.build_instructions(panel)
        number("max_turns", "Turns per task", 1, note="How many times the planner may look and act in Live")
        number("max_seconds", "Time limit", 30, " s")
        choice("pace", tuple(PACE), "Pace", "Careful waits longer for the screen to settle after each step")
        choice("pointer_speed", tuple(POINTER), "Pointer speed")
        switch("instant", "Instant commands", '"open chrome", "scroll down" run without the planner')
        switch("elements", "Read app controls", "Press buttons by name instead of guessing where to click")
        choice("thinking", tuple(THINKING), "Planner thinking", "On is slower and better at long tasks")
        switch("confirm_risky", "Ask before risky actions", "Sending, deleting, paying, passwords")
        number("countdown", "Confirmation wait", 5, " s", "No answer in this time counts as no")
        switch("verify_done", "Check the result", "Sage confirms the task is done before Skydeck says so")
        switch("show_buddy", "Show the companion", "The pointer companion that flies to each target")
        for refresh in self.controls.values():
            refresh()

    def build_gemini(self, row):
        """The Gemini key and model. The key goes to Windows Credential Manager, never to a file."""
        px = self.px
        self.gem_note = tk.StringVar()
        f = row("Gemini API key")
        tk.Label(f.winfo_children()[0], textvariable=self.gem_note, bg=BG, fg=INK3, font=(FONT, 8), anchor="w").pack(
            anchor="w"
        )
        self.chip(f, "Test", self.test_gemini, 48, 28, CARD, INK2, BG, outline=EDGE).pack(side="right")
        self.chip(f, "Save", self.save_gemini, 56, 28, CANOPY, BG, BG, bold=True).pack(side="right", padx=px(6))
        self.gem_key = tk.Entry(
            f, show="\u2022", width=18, bg=FIELD, fg=INK, insertbackground=INK, bd=0, font=("Consolas", 10),
            highlightthickness=1, highlightbackground=EDGE, highlightcolor=CANOPY,
        )  # fmt: skip
        self.gem_key.pack(side="right", ipady=px(4))
        self.gem_key.bind("<Return>", lambda _: self.save_gemini())
        g = row("Gemini model", "Plans, judges and points  \u00b7  press Save to apply")
        self.gem_model = tk.Entry(
            g, width=24, bg=FIELD, fg=INK, insertbackground=INK, bd=0, font=("Consolas", 10),
            highlightthickness=1, highlightbackground=EDGE, highlightcolor=CANOPY,
        )  # fmt: skip
        self.gem_model.insert(0, self.settings.gemini_model)
        self.gem_model.pack(side="right", ipady=px(4))
        self.gem_model.bind("<Return>", lambda _: self.save_gemini())
        self.gem_note.set("Saved in Windows Credential Manager" if secret.read() else "Not set  \u00b7  paste it and press Save")
        self.gem_rows = (f, g)
        self.show_gemini()

    def build_instructions(self, panel):
        """The user's standing instructions: the planner reads them on every task, and the
        launcher reads them for which browser profile "open chrome" means."""
        px = self.px
        box = tk.Frame(panel, bg=BG)
        box.pack(fill="x", pady=px(3))
        head = tk.Frame(box, bg=BG)
        head.pack(fill="x")
        left = tk.Frame(head, bg=BG)
        left.pack(side="left")
        tk.Label(left, text="Custom instructions", bg=BG, fg=INK, font=(FONT, 10), anchor="w").pack(anchor="w")
        self.rules_note = tk.StringVar(value="Followed on every task, in your own words")
        tk.Label(left, textvariable=self.rules_note, bg=BG, fg=INK3, font=(FONT, 8), anchor="w").pack(anchor="w")
        self.chip(head, "Save", self.save_instructions, 56, 28, CANOPY, BG, BG, bold=True).pack(side="right")
        self.rules = tk.Text(
            box, height=3, wrap="word", bg=FIELD, fg=INK, insertbackground=INK, bd=0, font=(FONT, 10),
            padx=px(8), pady=px(6), highlightthickness=1, highlightbackground=EDGE, highlightcolor=CANOPY,
        )  # fmt: skip
        self.rules.insert("1.0", self.settings.instructions)
        self.rules.pack(fill="x", pady=(px(5), 0))

    def save_instructions(self):
        self.settings.instructions = self.rules.get("1.0", "end")
        prefs.save(self.settings, self.file)
        # Say what the launcher understood, so a profile name that fits none or several is noticed now.
        understood = [
            f"{launcher.BROWSERS[app][2].title()} opens the {hit[1]} profile"
            for app in launcher.BROWSERS
            if (hit := launcher.wanted_profile(app, self.settings.instructions))
        ]
        self.rules_note.set("Saved  \u00b7  " + ("; ".join(understood) if understood else "the planner reads this on every task"))

    def badge(self):
        """Show whose models run the next task: in the bar's header and on the pill."""
        gem = engine.hosted(self.settings)
        self.stage.itemconfig(self.where, text="Gemini" if gem else "Local", fill=HOLD if gem else INK2)
        if self.pill:
            self.pill.refresh()

    def named(self, mode):
        """A mode with the models behind it, for the pill: "Live", or "Live · Gemini"."""
        return f"{mode}  \u00b7  Gemini" if engine.hosted(self.settings) else mode

    def show_gemini(self):
        """The key and model rows belong to Gemini: they show only while it is chosen."""
        for r in self.gem_rows:
            r.pack_forget()
        if engine.hosted(self.settings):
            after = self.models_row
            for r in self.gem_rows:
                r.pack(fill="x", pady=self.px(3), after=after)
                after = r

    def fit_settings(self):
        """Give the settings the height they need, or what the screen has left, and scroll the rest."""
        need = self.sheet_in.winfo_reqheight()
        room = self.root.winfo_screenheight() - self.root.winfo_rooty() - self.px(300)
        self.sheet.config(height=min(need, max(self.px(220), room)), scrollregion=(0, 0, 0, need))

    def wheel_settings(self, event):
        if self.panel.winfo_manager() and self.sheet_in.winfo_reqheight() > self.sheet.winfo_height():
            self.sheet.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def save_gemini(self):
        """Store a pasted key (an empty box keeps the saved one) and the model name."""
        key = self.gem_key.get().strip()
        ok = secret.write(key) if key else True
        self.gem_key.delete(0, "end")
        self.settings.gemini_model = self.gem_model.get()
        prefs.save(self.settings, self.file)
        self.gem_model.delete(0, "end")
        self.gem_model.insert(0, self.settings.gemini_model)
        saved = bool(secret.read())
        self.gem_note.set(
            "Windows could not store the key" if not ok
            else "Saved in Windows Credential Manager" if saved
            else "Not set  \u00b7  paste it and press Save"
        )  # fmt: skip
        if ok and saved:
            self.test_gemini()

    def test_gemini(self):
        self.gem_note.set("Testing\u2026")
        job = self.runner.submit(gemini.check(secret.read(), self.settings.gemini_model))
        job.add_done_callback(
            lambda f: self.send("gemini", "Test failed" if f.cancelled() or f.exception() else f.result())
        )

    def change(self, name, value):
        if self.busy:
            return
        setattr(self.settings, name, value)
        self.settings.clean()
        prefs.save(self.settings, self.file)
        self.controls[name]()
        if name == "show_buddy":
            self.buddy()
        if name == "thinking":
            self.warm()
        if name == "backend":
            self.show_gemini()
            self.badge()
            if self.ears:
                self.deafen()  # the listener was judging with the other models
                self.help.set("Models changed  \u00b7  press the microphone to listen again")

    def placeholder(self):
        self.stage.itemconfigure(self.ghost_item, state="hidden" if self.text.get() else "normal")

    def grab(self, event):
        self.anchor = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def drag(self, event):
        self.root.geometry(f"+{event.x_root - self.anchor[0]}+{event.y_root - self.anchor[1]}")

    def body(self, which):
        """Show the timeline, the settings, or neither under the composer."""
        self.rule.pack_forget()
        self.feed.pack_forget()
        self.panel.pack_forget()
        if which:
            self.rule.pack(before=self.foot, fill="x", pady=(self.px(10), 0))
            target = self.panel if which == "settings" else self.feed
            target.pack(before=self.foot, fill="x", padx=self.px(PAD), pady=(self.px(10), 0))
            if which == "settings":
                self.root.update_idletasks()
                self.fit_settings()

    def toggle_settings(self):
        if self.panel.winfo_manager():
            self.body("feed" if self.history else None)
        else:
            self.body("settings")

    def buddy(self):
        """The companion lives as long as the app, so it can fly from where it already is."""
        if self.settings.show_buddy and not self.overlay:
            self.overlay = Overlay()
        elif not self.settings.show_buddy and self.overlay and not self.busy:
            self.overlay.close()
            self.overlay = None

    def lit(self, text, color=None):
        self.status.set(text)
        c, r = self.stage, self.px(4)
        c.itemconfig(self.status_item, text=text if len(text) <= 38 else text[:37] + "\u2026")
        left, top, _, bottom = c.bbox(self.status_item)
        mid, x = (top + bottom) / 2, left - self.px(8)
        c.coords(self.lamp, x - 2 * r, mid - r, x, mid + r)  # the lamp sits just before the words
        c.itemconfig(self.lamp, fill=color or (LANDED if text == "Ready" else CANOPY))

    # --- modes and visibility ----------------------------------------------------

    def select(self, mode):
        if self.busy:
            return
        self.mode = mode
        self.hint.set(HINTS[mode])
        self.modes.show(mode, CUTAWAY if mode == "Live" else None)
        self.go.config(image=self.shape(*RUN, RUN[1] // 2, CUTAWAY if mode == "Live" else CANOPY))
        if mode != "Live" and mode != self.settings.mode:
            self.settings.mode = mode
            prefs.save(self.settings, self.file)
        if self.pill:
            self.pill.refresh()
        self.warm()

    @staticmethod
    def preload_speech():
        try:
            engine.whisper()
        except Exception:
            pass  # the mic reports the real error when it is pressed

    def warm(self):
        self.runner.submit(engine.warm(self.mode, self.settings))

    def send(self, kind, value):
        self.events.put((kind, value))

    def hide(self):
        if self.busy:
            self.stop()
        elif self.hotkey:
            try:
                self.perch()
            except RuntimeError:  # the pill cannot hide from capture, so the bar stays
                return
            self.root.withdraw()
        else:
            self.help.set("The shortcut is unavailable, so the bar stays open")

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.entry.focus_force()
        if self.pill and not (self.busy or self.ears):
            self.pill.close()
            self.pill = None
        self.warm()

    def perch(self):
        """The pill that stays on screen while the bar is hidden, like Freefall's companion pill."""
        if self.pill is None or not self.pill.top.winfo_exists():
            self.pill = Pill(self)
        return self.pill

    def close(self):
        if self.busy:
            self.closing = True
            self.stop()
        else:
            self.quit()

    def quit(self):
        if self.ears:
            self.ears.set()
        if self.listening:
            self.listening.cancel()
        if self.overlay:
            self.overlay.close()
        self.runner.close()
        self.root.destroy()

    # --- hands-free voice --------------------------------------------------------

    def speak(self):
        """The microphone switches hands-free listening on or off."""
        if self.ears:
            self.deafen()
        else:
            self.hear()

    def allow_live(self, words):
        return messagebox.askyesno(
            "Allow desktop control?",
            "Skydeck will use your real mouse and keyboard on the primary display.\n"
            "Press Esc twice or say \u201cstop\u201d to stop.\n\n" + words,
            default="no",
            parent=self.root,
        )

    def hear(self):
        if self.mode == "Live":
            self.show()  # the consent dialog belongs to the bar; a hidden owner can hide it
            if not self.allow_live("It will act on what you say until you turn the microphone off."):
                return
        self.live_ok = self.mode == "Live"
        self.log.write("mic", on=True, mode=self.mode)
        stop = self.ears = threading.Event()
        self.mic.config(image=self.icon("mic", CUTAWAY, 34))
        self.help.set("Listening  \u00b7  say a task, or \u201cstop\u201d")

        def event(ev):
            self.log.write(
                "voice", event=ev.kind, text=ev.text, p=ev.probability,
                stt_ms=ev.stt_ms and round(ev.stt_ms), judge_ms=ev.decide_ms and round(ev.decide_ms),
            )  # fmt: skip
            if self.overlay:
                if ev.kind == "start":
                    self.overlay.speech(True)
                elif ev.kind == "partial":
                    self.overlay.heard(ev.text)
                elif ev.kind == "waiting":
                    self.overlay.heard(ev.text + " \u2026")
                elif ev.kind in ("intent", "final"):
                    self.overlay.heard(ev.text, final=True)
                if ev.kind in ("final", "waiting", "ignored", "stt_error"):
                    self.overlay.speech(False)
            self.send("voice", (ev.kind, ev.text))

        job = self.listening = self.runner.submit(
            engine.listen(
                stop,
                ask=lambda text, partial: self.send("ask", (text, partial)),
                refine=lambda text: self.send("refine", text),
                halt=lambda: self.send("halt", None),
                event=event,
                level=lambda pcm: self.overlay and self.overlay.mic(pcm),
                settings=self.settings,
            )
        )
        job.add_done_callback(lambda f: self.send("deaf", (stop, None if f.cancelled() else f.exception())))
        try:
            self.perch().refresh()
        except RuntimeError:  # no pill: listening goes on with the bar showing
            return
        if not self.busy:
            self.root.withdraw()

    def deafen(self, error=None):
        if self.ears:
            self.ears.set()
        if self.listening:
            self.listening.cancel()  # do not wait for the next mic chunk to notice
        self.ears = self.listening = self.forming = None
        self.queue.clear()
        self.log.write("mic", on=False, error=error and str(error))
        self.live_ok = False
        self.mic.config(image=self.icon("mic", CANOPY, 34))
        self.help.set("Ctrl + Shift + Space shows or stops")
        if self.overlay:
            self.overlay.speech(False)
        if error:
            self.lit(f"Microphone: {str(error)[:40]}", CUTAWAY)
        if self.pill:
            self.pill.refresh(error and f"Microphone stopped: {error}")

    def asked(self, text, partial):
        """A spoken request. With no task running it starts at once. During a task it is
        routed once its final words are in (`partial`: they follow as a refine)."""
        self.log.write("ask", text=text, partial=partial, busy=self.busy)
        if self.busy:
            if partial:
                self.forming = text
            else:
                self.route(text)
            return
        if self.mode == "Live" and not self.live_ok:
            self.show()
            if not self.allow_live(text):
                return
            self.live_ok = True
        self.text.set(text)
        self.start(partial)

    def route(self, text):
        """Speech during a task: the judge says whether it is about that task (steer it now)
        or a separate request (next in line). Unjudged speech waits its turn."""
        self.forming = None
        if self.brain is None or self.mode != "Live":  # a preview or an instant command is over in a moment
            self.enqueue(text)
            return
        task = self.job
        job = self.runner.submit(engine.changes_task(self.request, text, settings=self.settings))
        job.add_done_callback(
            lambda f: self.send("routed", (task, text, None if f.cancelled() or f.exception() else f.result()))
        )

    def enqueue(self, text):
        self.queue.append(text)
        self.log.write("queue", text=text, waiting=len(self.queue))
        if self.pill:
            more = f"  (+{len(self.queue) - 1} more)" if len(self.queue) > 1 else ""
            self.pill.heard("next", self.queue[0] + more)

    # --- one request -------------------------------------------------------------

    def stop(self):
        self.queue.clear()  # stopping cancels what was waiting too
        self.forming = None
        if not self.kill:
            return
        self.kill.trigger("Stopped by user")
        if self.job:
            self.job.cancel()
        self.lit("Stopping", HOLD)

    def submit(self):
        if self.busy:
            self.stop()
            return
        if not self.text.get().strip():
            self.lit("Type a task or press the microphone", HOLD)
            return
        if self.mode == "Live" and not self.allow_live(self.text.get()):
            return
        self.start()

    def start(self, partial=False):
        self.busy = True
        self.kill = KillSwitch()
        self.started = time.monotonic()
        self.request = self.text.get().strip()
        self.partial = partial
        self.brain = self.pending = None
        self.steps = []
        models = self.settings.gemini_model if engine.hosted(self.settings) else "local"
        self.log.write("task", text=self.request, mode=self.mode, partial=partial, models=models)
        self.entry.config(state="disabled")
        self.go.config(text="Stop")
        self.lit("Working")
        self.root.withdraw()
        try:
            self.perch().task(self.mode, self.request)
        except Exception as exc:
            self.finish(str(exc), True)
            return
        self.job = self.runner.submit(self.work())

    async def work(self):
        try:
            result = await self.perform()
            error = self.kill.stopped
            if error:
                result = self.kill.reason or "Stopped"
        except (Exception, asyncio.CancelledError) as exc:
            result = self.kill.reason or str(exc) or type(exc).__name__
            error = True
            if self.overlay:
                self.overlay.line("KILL SWITCH")
        self.send("finish", (result, error))

    def bind(self, brain):
        self.send("bound", brain)

    async def perform(self):
        if self.kill.stopped:
            raise asyncio.CancelledError
        await asyncio.sleep(0.22)  # allow DWM to remove the bar before capturing
        if self.overlay and (self.overlay.error or not self.overlay.excluded_from_capture):
            raise RuntimeError(self.overlay.error or "Windows cannot exclude the overlay from capture.")
        return await engine.run(
            self.request,
            self.mode,
            self.kill,
            self.report,
            self.approve,
            lambda x, y: self.send("mark", (x, y)),
            stage=self.overlay,
            settings=self.settings,
            keep_alive=True,
            partial=self.partial,
            on_brain=self.bind,
            earlier=[
                (q, a) for at, mode, q, a in self.recall
                if mode == self.mode and time.monotonic() - at <= engine.EARLIER_TTL_S
            ],  # fmt: skip
        )

    async def approve(self, cmd, verdict):
        loop = asyncio.get_running_loop()
        choice = loop.create_future()
        wait = self.settings.countdown
        summary = describe(cmd.raw) or cmd.raw
        self.send("confirm", (choice, summary, verdict.reason, wait))
        self.asking = (choice, summary)  # while it waits, speech is an answer, not a new request
        self.log.write("confirm", step=summary, reason=verdict.reason)
        if self.overlay:
            self.overlay.confirm_start(summary, wait)
        try:
            ok = await asyncio.wait_for(choice, wait) and not self.kill.stopped
            self.log.write("confirmed", step=summary, allowed=bool(ok))
            return ok
        except TimeoutError:
            self.log.write("confirmed", step=summary, allowed=False, timed_out=True)
            return False
        finally:
            self.asking = None
            if self.overlay:
                self.overlay.confirm_end()

    def report(self, line):
        """Every engine line, on the worker loop: feed the companion and the step list."""
        self.log.write("line", text=line)
        if self.overlay:
            self.overlay.line(line)
        step = None
        if re.match(r"turn \d+:", line):
            self.send("step", "Thinking")
        elif line.startswith("cmd "):
            step = describe(line.split(None, 2)[-1])
        elif line.startswith("preview -> ") and self.steps:
            self.steps[-1][0] += "  \u00b7  " + line.partition(" at ")[2]
        elif "gate: deny" in line and self.steps:
            self.steps[-1][2] = "blocked by the safety check"
        elif line.startswith("  REFUSED") and self.steps:
            self.steps[-1][2] = "refused"
        if step:
            self.steps.append([step, time.monotonic(), ""])
            self.send("step", step)

    def finish(self, result, error):
        self.busy = False
        self.job = self.brain = None
        if self.closing:
            self.quit()
            return
        self.entry.config(state="normal")
        self.go.config(text="Run")
        elapsed = time.monotonic() - self.started
        self.log.write("result", text=result, error=bool(error), seconds=round(elapsed, 1), request=self.request)
        if self.request:
            self.recall.append((time.monotonic(), self.mode, self.request, ("Did not finish: " if error else "") + result))
            del self.recall[: -engine.EARLIER_KEPT]
        self.lit("Stopped" if error else "Ready", CUTAWAY if error else LANDED)
        ends = [s[1] for s in self.steps[1:]] + [self.started + elapsed]
        steps = [(text, end - at, note) for (text, at, note), end in zip(self.steps, ends)]
        self.history.append((self.request or "Task", self.mode, elapsed, steps, result, error))
        self.history = self.history[-8:]
        self.timeline()
        if not error:
            self.text.set("")
        # A spoken Live session keeps Live: the user allowed it when the microphone went on.
        self.select("Practice" if self.mode == "Live" and not self.ears else self.mode)
        # Like Freefall, the pill keeps the result on screen; the bar does not pop back.
        # The shortcut or a click on the pill opens it with the full timeline.
        try:
            self.perch().done(result, error)
        except RuntimeError:  # no pill (it cannot hide from capture): fall back to the bar
            self.show()
        if self.queue:
            self.asked(self.queue.pop(0), False)
        elif self.forming:  # heard mid-sentence while the task ran: its final words still refine it
            text, self.forming = self.forming, None
            self.asked(text, True)

    def timeline(self):
        feed = self.feed
        feed.config(state="normal")
        feed.delete("1.0", "end")
        for i, (title, mode, elapsed, steps, result, error) in enumerate(reversed(self.history)):
            if i:
                feed.insert("end", "\n", "gap")
            feed.insert("end", title[:60], "title")
            feed.insert("end", f"\t{mode}  {elapsed:.1f} s\n", "meta")
            for n, (text, took, note) in enumerate(steps):
                failed = bool(note) or (error and n == len(steps) - 1)
                feed.insert("end", "\u2715  " if failed else "\u2713  ", "bad" if failed else "ok")
                feed.insert("end", text + (f"  ({note})" if note else ""), "bad" if note else "")
                feed.insert("end", f"\t{took:.1f} s\n", "meta")
            for part in result.strip().splitlines():
                feed.insert("end", part + "\n", "bad" if error else "dim")
        feed.config(state="disabled")
        self.body("feed")
        feed.update_idletasks()
        feed.config(height=min(16, max(2, (feed.count("1.0", "end-1c", "displaylines") or [1])[0])))
        feed.yview_moveto(0)

    def poll(self):
        while not self.events.empty():
            kind, value = self.events.get()
            if kind == "shortcut_error":
                self.hotkey = False
                self.help.set("Shortcut in use by another app  \u00b7  Esc twice stops Live")
            elif kind == "shortcut" and not self.snip:
                self.stop() if self.busy else self.show()
            elif kind == "status":
                self.lit(value)
            elif kind == "gemini":
                self.gem_note.set(value[:70])
            elif kind == "voice":
                if self.pill:
                    self.pill.heard(*value)
                asking = self.asking
                if asking and value[0] in ("final", "ignored", "waiting") and value[1]:
                    # A step waits for permission: whatever was said is judged as its answer.
                    said = value[1]
                    job = self.runner.submit(engine.spoken_answer(asking[1], said, settings=self.settings))
                    job.add_done_callback(
                        lambda f, a=asking, s=said: self.send(
                            "answered", (a[0], s, None if f.cancelled() or f.exception() else f.result())
                        )
                    )
            elif kind == "answered":
                choice, said, ok = value
                self.log.write("answered", text=said, allowed=ok)
                if ok is not None and self.confirm and self.confirm.future is choice and not choice.done():
                    self.confirm.answer(ok)
            elif kind == "ask":
                if self.asking:
                    self.unasked = value[1]  # spoken to the question on screen, not a new task
                elif self.ears:
                    self.asked(*value)
            elif kind == "refine":
                # The final words belong to the latest ask: one heard during a task (now it can
                # be routed), else the task that started from a partial transcript (once).
                self.log.write("refine", text=value)
                if self.unasked:
                    self.unasked = False
                elif self.forming is not None:
                    self.route(value)
                elif self.busy and self.partial:
                    self.partial = False
                    self.request = value
                    if self.brain:
                        self.runner.loop.call_soon_threadsafe(self.brain.add_utterance, value)
                    else:
                        self.pending = value  # the task has not built its Brain yet
                    if self.pill:
                        self.pill.retitle(value)
            elif kind == "bound":
                if self.busy:
                    self.brain = value
                    if self.pending:
                        self.runner.loop.call_soon_threadsafe(value.add_utterance, self.pending)
                self.pending = None
            elif kind == "routed":
                task, text, p = value
                self.log.write("routed", text=text, changes_task=p, busy=self.busy)
                if not self.ears:
                    pass  # the microphone went off: nothing spoken still counts
                elif self.busy and task is self.job and self.brain and p is not None and p >= 0.5:
                    self.runner.loop.call_soon_threadsafe(engine.steer, self.brain, text)
                    self.request = f"{self.request}  \u00b7  then: {text}"
                    if self.pill:
                        self.pill.heard("change", text)
                elif self.busy:
                    self.enqueue(text)
                else:  # the task ended while the judge thought
                    self.asked(text, False)
            elif kind == "halt":
                self.log.write("halt")
                self.queue.clear()
                self.forming = None
                if self.busy:
                    self.stop()
            elif kind == "deaf":
                stop, error = value
                if stop is self.ears:  # the microphone failed; a switch-off already cleared it
                    self.deafen(error or "closed")
            elif kind == "step":
                if self.pill:
                    self.pill.step(value)
            elif kind == "confirm":
                if not value[0].done():
                    self.confirm = Confirm(self, *value)
            elif kind == "mark":
                windows.marker(self.root, *value)
            elif kind == "finish":
                self.finish(*value)
                if self.closing:
                    return
        self.root.after(30, self.poll)

    # --- local screenshot --------------------------------------------------------

    def capture(self):
        if self.busy or self.snip:
            return
        self.snip = True
        self.root.withdraw()
        self.root.after(220, self.region)

    def region(self):
        try:
            image = ImageGrab.grab()
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:
            self.snip = None
            self.show()
            self.lit(str(exc), CUTAWAY)
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry(f"{image.width}x{image.height}+0+0")
        canvas = tk.Canvas(win, highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        canvas.photo = photo
        canvas.create_image(0, 0, anchor="nw", image=photo)
        rect = canvas.create_rectangle(0, 0, 0, 0, outline=CANOPY, width=3)
        start = []

        def done(event=None):
            win.destroy()
            self.snip = None
            self.show()
            if event and start:
                try:
                    path = windows.save_crop(image, start, (event.x, event.y))
                    self.history.append(("Saved a snip on this PC", "Snip", 0.0, [], str(path), False))
                except (ValueError, OSError) as exc:
                    self.history.append(("Snip failed", "Snip", 0.0, [], str(exc), True))
                self.timeline()

        def begin(event):
            start[:] = [event.x, event.y]

        canvas.bind("<ButtonPress-1>", begin)
        canvas.bind("<B1-Motion>", lambda e: start and canvas.coords(rect, *start, e.x, e.y))
        canvas.bind("<ButtonRelease-1>", done)
        win.bind("<Escape>", lambda _: done())
        win.protocol("WM_DELETE_WINDOW", done)
        win.focus_force()


class Floating:
    """A borderless pill at the top of the screen that the planner never sees."""

    def __init__(self, deck, width, height, y, focus=False):
        self.deck = deck
        self.top = top = tk.Toplevel(deck.root)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.configure(bg=BG)
        w, h = deck.px(width), deck.px(height)
        top.geometry(f"{w}x{h}+{(top.winfo_screenwidth() - w) // 2}+{deck.px(y)}")
        top.update_idletasks()
        hwnd = windows.hwnd_of(top)
        if not focus:
            windows.no_activate(hwnd)
        windows.round_corners(hwnd)
        if not windows.exclude(hwnd):
            top.destroy()
            raise RuntimeError("Windows cannot hide Skydeck's status pill from screen capture.")
        self.hwnd = hwnd
        windows.OWN.add(hwnd)

    def close(self):
        windows.OWN.discard(getattr(self, "hwnd", None))
        if self.top.winfo_exists():
            self.top.destroy()


class Pill(Floating):
    """Freefall's floating pill for Windows: what Skydeck is doing, what it is hearing, and Stop,
    the microphone and the bar one click away. It stays while the bar is hidden (a finished task
    leaves its result here instead of reopening the bar) and never takes focus."""

    WIDTH, HEIGHT = 480, 44
    SETTLE_S = 6.0  # a result stays this long, then the pill goes back to idle

    def __init__(self, deck):
        super().__init__(deck, self.WIDTH, self.HEIGHT, 14)
        px, top = deck.px, self.top
        self.started = self.settle_at = self.clear_at = None
        self.height = px(self.HEIGHT)
        row = tk.Frame(top, bg=BG, height=px(self.HEIGHT))
        row.pack(fill="x")
        row.pack_propagate(False)
        self.dot = tk.Canvas(row, width=px(12), height=px(12), bg=BG, highlightthickness=0)
        self.lamp = self.dot.create_oval(px(2), px(2), px(10), px(10), fill=LANDED, outline="")
        self.dot.pack(side="left", padx=(px(14), px(8)))
        self.mode = tk.Label(row, bg=BG, fg=INK, font=(FONT, 10, "bold"))
        self.mode.pack(side="left")
        deck.chip(row, "\u2303", deck.show, 30, 28, CARD, INK2, BG, outline=EDGE).pack(side="right", padx=(px(6), px(10)))
        self.ear = tk.Label(row, bg=BG, bd=0, cursor="hand2")
        self.ear.bind("<Button-1>", lambda _: deck.speak())
        self.ear.pack(side="right")
        self.stopper = deck.chip(row, "\u25a0  Stop", deck.stop, 74, 28, CARD, INK, BG, bold=True, outline=EDGE)
        self.clock = tk.Label(row, bg=BG, fg=INK3, font=("Consolas", 10))
        self.label = tk.Label(row, bg=BG, fg=INK2, font=(FONT, 10), anchor="w", cursor="hand2", width=1)
        self.label.pack(side="left", fill="x", expand=True, padx=px(10))
        self.label.bind("<Button-1>", lambda _: deck.show())
        # The live transcript and results, under the row (Freefall's speech bubble).
        self.caption = tk.Label(
            top, bg=BG, fg=INK2, font=(FONT, 10), anchor="w", justify="left", wraplength=px(self.WIDTH - 44)
        )
        self.refresh()
        top.deiconify()
        self.tick()

    # --- what it shows -----------------------------------------------------------

    def refresh(self, note=None):
        """Idle: listening for a task, or just ready."""
        if not self.top.winfo_exists() or self.deck.busy:
            return
        self.started = self.settle_at = None
        listening = bool(self.deck.ears)
        self.ear.config(image=self.deck.icon("mic", CUTAWAY if listening else INK2, 24))
        self.mode.config(text=self.deck.named(self.deck.mode))
        self.label.config(text="Listening  \u00b7  say a task" if listening else "Ready  \u00b7  Ctrl+Shift+Space", fg=INK2)
        self.dot.itemconfig(self.lamp, fill=CANOPY if listening else LANDED)
        self.stopper.pack_forget()
        self.clock.pack_forget()
        self.say(note or "", INK3)

    def task(self, mode, request):
        self.started, self.settle_at = time.monotonic(), None
        self.mode.config(text=self.deck.named(mode))
        self.retitle(request)
        self.dot.itemconfig(self.lamp, fill=CUTAWAY if mode == "Live" else CANOPY)
        self.ear.config(image=self.deck.icon("mic", CUTAWAY if self.deck.ears else INK2, 24))
        self.stopper.pack(side="right", padx=self.deck.px(6), before=self.label)
        self.clock.pack(side="right", padx=self.deck.px(4), before=self.label)
        self.say("")

    def retitle(self, text):
        self.label.config(text=text[:52], fg=INK)

    def step(self, text):
        if self.top.winfo_exists():
            self.label.config(text=text[:52], fg=INK)

    def done(self, result, error):
        first, _, rest = result.strip().partition("\n")
        self.label.config(text=(first or ("Stopped" if error else "Done"))[:52], fg=CUTAWAY if error else INK)
        self.dot.itemconfig(self.lamp, fill=CUTAWAY if error else LANDED)
        self.stopper.pack_forget()
        more = (first[52:] + "\n" + rest).strip() if len(first) > 52 else rest.strip()
        self.say(more[:220], INK2)
        self.settle_at = time.monotonic() + self.SETTLE_S + (4 if more else 0)

    def heard(self, kind, text, *_):
        """Every voice event: the words appear while the user is still speaking."""
        if kind == "start":
            if self.settle_at and not self.deck.busy:
                self.refresh()  # new speech replaces a finished result
            self.say("\u2026", INK2)
        elif kind == "partial":
            self.say(text, INK)
        elif kind in ("intent", "final"):
            self.say(f"\u201c{text}\u201d", INK)
            self.clear_at = time.monotonic() + 2.5
        elif kind == "waiting":
            self.say(f"\u201c{text} \u2026\u201d  \u00b7  go on", INK2)
            self.clear_at = time.monotonic() + engine.CARRY_S
        elif kind == "ignored":
            self.say(f"\u201c{text}\u201d  \u00b7  not for me" if text else "", INK3)
            self.clear_at = time.monotonic() + 2.0
        elif kind == "next":
            self.say(f"Next: {text}", INK2)
        elif kind == "change":
            self.say(f"Changing course: {text}", INK)
            self.clear_at = time.monotonic() + 4.0
        elif kind == "stt_error":
            self.say(f"Could not transcribe ({text})", CUTAWAY)
            self.clear_at = time.monotonic() + 3.0

    def say(self, text, color=INK2):
        """Show or hide the caption line, growing the pill to fit it."""
        if not self.top.winfo_exists():
            return
        self.clear_at = None
        self.caption.config(text=text, fg=color)
        px = self.deck.px
        if text and not self.caption.winfo_manager():
            self.caption.pack(fill="x", padx=px(16), pady=(0, px(10)))
        elif not text and self.caption.winfo_manager():
            self.caption.pack_forget()
        self.top.update_idletasks()
        height = px(self.HEIGHT) + (self.caption.winfo_reqheight() + px(10) if text else 0)
        if height != self.height:
            self.height = height
            self.top.geometry(f"{px(self.WIDTH)}x{height}+{self.top.winfo_x()}+{self.top.winfo_y()}")

    def tick(self):
        if not self.top.winfo_exists():
            return
        now = time.monotonic()
        if self.started is not None and self.deck.busy:
            secs = int(now - self.started)
            self.clock.config(text=f"{secs // 60}:{secs % 60:02d}")
        if self.settle_at is not None and now >= self.settle_at and not self.deck.busy:
            self.refresh()
        if self.clear_at is not None and now >= self.clear_at:
            self.say("")
        if self.deck.ears and not self.deck.busy and self.settle_at is None:
            # A breathing dot while the microphone is open.
            px, r = self.deck.px, 3 + 2 * (1 + math.sin(now * 4.2)) / 2
            self.dot.coords(self.lamp, px(6 - r), px(6 - r), px(6 + r), px(6 + r))
        else:
            self.dot.coords(self.lamp, *(self.deck.px(v) for v in (2, 2, 10, 10)))
        self.top.after(60, self.tick)


class Confirm(Floating):
    """A risky step waits here. No answer before the countdown ends means no. It never
    takes keyboard focus: the app being driven must still be in front when the step runs."""

    def __init__(self, deck, future, summary, reason, wait):
        self.future, self.wait, self.shown = future, wait, time.monotonic()
        try:
            super().__init__(deck, 560, 62, 66)
        except RuntimeError:
            self.settle(False)
            return
        px, top = deck.px, self.top
        self.count = tk.Label(top, bg=BG, fg=HOLD, font=("Consolas", 12, "bold"), width=3)
        self.count.pack(side="left", padx=(px(14), px(6)))
        deck.chip(top, "Allow", lambda: self.answer(True), 70, 30, HOLD, BG, BG, bold=True).pack(
            side="right", padx=(px(6), px(12))
        )
        deck.chip(top, "Cancel", lambda: self.answer(False), 70, 30, CARD, INK, BG, outline=EDGE).pack(side="right")
        words = tk.Frame(top, bg=BG)
        words.pack(side="left", fill="x", expand=True)
        tk.Label(words, text=summary[:48], bg=BG, fg=INK, font=(FONT, 11, "bold"), anchor="w").pack(fill="x")
        how = "Say yes or no, or click" if deck.ears else "Click to answer"
        tk.Label(words, text=f"{how}  \u00b7  {reason or 'risky step'}"[:78], bg=BG, fg=INK2, font=(FONT, 9), anchor="w").pack(
            fill="x"
        )
        top.deiconify()
        self.tick()

    def settle(self, ok):
        future = self.future
        if not future.done():
            future.get_loop().call_soon_threadsafe(lambda: None if future.done() else future.set_result(ok))

    def answer(self, ok):
        # A key or click already on its way when the pill appears must not approve it.
        if ok and time.monotonic() - self.shown < APPROVE_SETTLE_S:
            return
        self.close()
        self.settle(ok)

    def tick(self):
        if not self.top.winfo_exists():
            return
        left = self.wait - (time.monotonic() - self.shown)
        if self.future.done() or left <= 0:
            self.answer(False)
            return
        self.count.config(text=str(int(left) + 1))
        self.top.after(200, self.tick)


def main():
    ensure_dpi_aware()
    root = tk.Tk()
    Deck(root)
    root.mainloop()


if __name__ == "__main__":
    main()
