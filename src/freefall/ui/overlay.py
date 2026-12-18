"""The Drop overlay for Windows: the macOS app's buddy and pills, driven by
the events freefall already prints.

`Overlay.line(msg)` takes every printer line; the voice pipeline feeds the
microphone, speech start/end and transcripts. A thread of its own follows the
pointer with the Mac app's spring and draws through a layered window that is
click-through and excluded from screen capture, so the planner never sees it.
"""

from __future__ import annotations

import math
import re
import sys
import threading
import time
from dataclasses import dataclass

from . import render as R

FOLLOW_K = 120.0  # Theme.Buddy spring
FOLLOW_DAMP = 2 * math.sqrt(FOLLOW_K) * 0.72
REST = (24.0, 20.0)  # tip offset from the pointer, points
SETTLE_S = 4.0  # done / error fall back to idle
FPS_MOVE, FPS_DRAW = 60.0, 30.0


@dataclass
class _Say:
    text: str
    start: float

    def visible(self, now: float) -> int:
        per = min(0.022, 0.9 / max(1, len(self.text)))
        return min(len(self.text), int((now - self.start) / per) + 1)

    def opacity(self, now: float) -> float:
        typed = min(0.9, 0.022 * len(self.text))
        hold = 3.0 + 0.04 * len(self.text.split())
        t = now - self.start - typed - hold
        return 1.0 if t <= 0 else max(0.0, 1 - t / 0.4)


def humanize(action: str) -> str:
    """'click 511 696' -> 'Click', 'type "hi"' -> 'Type "hi"' (the working detail)."""
    verb, _, rest = action.strip().partition(" ")
    if re.fullmatch(r"[\d\s.,-]*", rest):
        rest = ""
    text = (verb[:1].upper() + verb[1:] + (" " + rest if rest else "")).strip()
    return text if len(text) <= 28 else text[:27].rstrip() + "\u2026"


def _quoted(s: str) -> str:
    m = re.search(r'"(.*)"', s, re.S)
    return m.group(1) if m else s


class Overlay:
    def __init__(self, enabled_window: bool = True):
        self._lock = threading.Lock()
        self.t0 = time.monotonic()
        self.state = "idle"
        self.state_since = self.t0
        self.label = ""
        self.listening = False  # the VAD hears speech
        self.transcript = ""
        self.transcript_at = 0.0
        self.transcript_final = False
        self.say: _Say | None = None
        self.confirm: tuple[str, float, float] | None = None  # summary, start, total
        self.burst_at: float | None = None
        self.error_at: float | None = None
        self.ripples: list[tuple[int, int, float]] = []
        self.level = 0.0
        self._target_level = 0.0
        self._noise_db = -60.0
        self._level_at = self.t0
        self.busy = False  # a task is running
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None
        self.excluded_from_capture: bool | None = None
        if enabled_window:
            self.start()

    # --- inputs (any thread) -------------------------------------------------

    def _set(self, state: str, label: str = "") -> None:
        now = time.monotonic()
        if state != self.state:
            self.state_since = now
        self.state, self.label = state, label
        if state == "done":
            self.burst_at = now
        if state == "error":
            self.error_at = now

    def line(self, msg: str) -> None:
        m = msg.strip()
        with self._lock:
            if m.startswith("task:"):
                self.busy = True
                self._set("thinking", "Thinking")
            elif re.match(r"turn \d+:", m):
                self.busy = True
                self._set("thinking", "Thinking")
            elif m.startswith("cmd "):
                parts = m.split(None, 2)
                action = parts[2] if len(parts) > 2 else ""
                verb = action.split(" ", 1)[0]
                if verb not in ("say", "done", "ask"):
                    self._set("working", humanize(action))
            elif m.startswith("say:"):
                self.say = _Say(_quoted(m[4:].strip()), time.monotonic())
            elif m.startswith("interrupted"):
                self._set("paused", "Paused")
            elif m.startswith("result:"):
                self.busy = False
                status = (m.split() + ["", ""])[1]
                if status in ("done", "asked"):
                    self._set("done", "Done")
                else:
                    reason = {
                        "max_turns": "Out of turns",
                        "unverified": "Not verified",
                        "killed": "Stopped",
                        "stopped": "Stopped",
                        "timeout": "Timed out",
                    }.get(status, "Stopped" if "kill" in m.lower() else "Error")
                    self._set("error", reason)
            elif m.startswith("KILL SWITCH"):
                self._set("error", "Stopped")
            elif m.startswith("posted:"):
                hit = re.search(r"mouse_down\(([-\d.]+),([-\d.]+)\)", m)
                if hit:
                    self.ripples.append((round(float(hit.group(1))), round(float(hit.group(2))), time.monotonic()))
            elif m.startswith(("voice intent:", "voice final:")):
                raw = m.split(":", 1)[1].strip()
                if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
                    raw = raw[1:-1]
                self._heard(raw, final=True)

    def _heard(self, text: str, final: bool) -> None:
        self.transcript = text
        self.transcript_at = time.monotonic()
        self.transcript_final = final

    def heard(self, text: str, final: bool = False) -> None:
        if text:
            with self._lock:
                self._heard(text, final)

    def speech(self, active: bool) -> None:
        with self._lock:
            self.listening = active
            if active:
                self.transcript, self.transcript_final = "", False
                self.transcript_at = time.monotonic()
            elif not self.transcript_final:
                self.transcript_at = time.monotonic()

    def mic(self, pcm: bytes) -> None:
        """One chunk of 16-bit microphone audio: drives rings and waveform."""
        import numpy as np

        a = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32)
        if not len(a):
            return
        db = 20 * math.log10(max(1e-9, float(np.sqrt(np.mean(a * a))) / 32768))
        # The room's floor: follow it down at once, up slowly (speech is short).
        self._noise_db = db if db < self._noise_db else self._noise_db + 0.004 * (db - self._noise_db)
        self._target_level = min(1.0, max(0.0, (db - self._noise_db - 4) / 22))

    def confirm_start(self, summary: str, total_s: float = 60.0) -> None:
        with self._lock:
            self.confirm = (summary[:1].upper() + summary[1:], time.monotonic(), total_s)
            self._set("waiting", "Waiting")

    def confirm_end(self) -> None:
        with self._lock:
            self.confirm = None
            if self.state == "waiting":
                self._set("working", "Working")

    # --- the view ----------------------------------------------------------------

    def view(self, now: float, flip: bool = False) -> R.View:
        with self._lock:
            # Mic level: attack 40 ms, release 180 ms.
            dt = max(0.0, now - self._level_at)
            self._level_at = now
            tau = 0.04 if self._target_level > self.level else 0.18
            self.level += (self._target_level - self.level) * (1 - math.exp(-dt / tau))
            if self.state in ("done", "error") and now - self.state_since > SETTLE_S:
                self._set("idle", "")
            state, label = self.state, self.label
            if state == "idle" and self.listening:
                state, label = "listening", "Listening"
            v = R.View(state=state, time=now - self.t0, level=self.level, label=label, flip=flip)
            if state == "idle" and now - self.state_since > 2:
                v.breath = (1 - math.cos(2 * math.pi * (now - self.state_since - 2) / 3.6)) / 2
            if self.error_at is not None and now - self.error_at < 0.4:
                e = (now - self.error_at) / 0.4
                v.shake = 6 * math.sin(e * 3 * 2 * math.pi) * (1 - e)
            if self.burst_at is not None and now - self.burst_at < 0.6:
                v.burst = now - self.burst_at
            if self.confirm is not None:
                summary, start, total = self.confirm
                v.confirm, v.confirm_total = summary, total
                v.confirm_left = max(0.0, total - (now - start))
            # The transcript while speaking and 1.5 s after; else the agent's say.
            since = now - self.transcript_at
            if self.listening or (self.transcript and since < 1.5):
                fade = 1.0 if self.listening or since < 1.1 else max(0.0, 1 - (since - 1.1) / 0.4)
                v.bubble = R.Bubble(self.transcript, "transcript", opacity=fade, level=self.level)
            elif self.say is not None:
                op = self.say.opacity(now)
                if op <= 0:
                    self.say = None
                else:
                    v.bubble = R.Bubble(self.say.text, "say", self.say.visible(now), op)
            return v

    def take_ripples(self, now: float) -> list[tuple[int, int, float]]:
        with self._lock:
            self.ripples = [r for r in self.ripples if now - r[2] < 0.6]
            return list(self.ripples)

    # --- the window thread --------------------------------------------------------

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), name="overlay", daemon=True)
        self._thread.start()
        ready.wait(3)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)
            self._thread = None

    def _run(self, ready: threading.Event) -> None:
        try:
            from . import win_layered as W

            W.set_dpi_aware()
            win, rip = W.LayeredWindow("Freefall"), W.LayeredWindow("Freefall click")
            self.excluded_from_capture = win.excluded_from_capture
        except Exception as exc:  # no overlay is never fatal for the agent
            self.error = str(exc)
            ready.set()
            return
        ready.set()
        tip = vel = None
        last_draw = 0.0
        frame = None  # (w, h, ox, oy, scale)
        last = time.monotonic()
        try:
            while not self._stop.is_set():
                W.pump_messages()
                now = time.monotonic()
                dt = min(0.05, now - last)
                last = now
                cx, cy = W.cursor_pos()
                scale = W.monitor_scale_at(cx, cy)
                left, top, right, bottom = W.work_area_at(cx, cy)
                goal = (cx + REST[0] * scale, cy + REST[1] * scale)
                if tip is None:
                    tip, vel = list(goal), [0.0, 0.0]
                elif self.state not in ("working", "waiting"):
                    for i in (0, 1):
                        acc = FOLLOW_K * (goal[i] - tip[i]) - FOLLOW_DAMP * vel[i]
                        vel[i] += acc * dt
                        tip[i] += vel[i] * dt
                # Keep the body and its pill on this monitor.
                tx = min(max(tip[0], left + 4 * scale), right - 40 * scale)
                ty = min(max(tip[1], top + 4 * scale), bottom - 80 * scale)
                flip = tx + (13 + 24 + 240) * scale > right
                if frame is None or now - last_draw >= 1 / FPS_DRAW:
                    img, (ox, oy) = R.render(self.view(now, flip), scale)
                    frame = (img.width, img.height, ox, oy, scale)
                    x = round(tx - (R.TIP[0] - ox) * scale)
                    y = round(ty - (R.TIP[1] - oy) * scale)
                    win.show(R.premultiplied_bgra(img), img.width, img.height, x, y)
                    last_draw = now
                else:
                    _, _, ox, oy, s = frame
                    win.move(round(tx - (R.TIP[0] - ox) * s), round(ty - (R.TIP[1] - oy) * s))
                ripples = self.take_ripples(now)
                if ripples:
                    x0, y0, t0 = ripples[-1]
                    s = W.monitor_scale_at(x0, y0)
                    im = R.render_ripple((now - t0) / 0.6, s)
                    rip.show(R.premultiplied_bgra(im), im.width, im.height, x0 - im.width // 2, y0 - im.height // 2)
                else:
                    rip.hide()
                time.sleep(max(0.0, 1 / FPS_MOVE - (time.monotonic() - now)))
        finally:
            win.close()
            rip.close()
