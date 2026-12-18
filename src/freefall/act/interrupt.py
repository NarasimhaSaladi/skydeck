from __future__ import annotations

import sys
import threading
import time
from typing import Callable

from ..safety.killswitch import KillSwitch

ESC_KEYCODE = 0x1B if sys.platform == "win32" else 53


class UserInputMonitor:
    def __init__(
        self,
        killswitch: KillSwitch,
        # (kind, keycode, at): `at` is the event's time.monotonic.
        on_user_input: Callable[[str, int | None, float], None] | None = None,
        on_kill: Callable[[], None] | None = None,
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.last_user_input: float | None = None  # time.monotonic
        self.user_events = 0
        self.error: str | None = None
        self._loop = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    # Exposed for tests: feed a synthetic event description.
    def handle(self, kind: str, keycode: int | None, tagged: bool, now: float | None = None) -> None:
        if tagged:
            return
        now = time.monotonic() if now is None else now
        if kind == "key_down" and keycode == ESC_KEYCODE:
            if self.killswitch.on_escape(now) and self.on_kill:
                self.on_kill()
                return
        self.last_user_input = now
        self.user_events += 1
        if self.on_user_input:
            # The event's own time, not when its callback runs: the brain
            # judges a confirmation's answer keys by it (Brain._answers_prompt).
            self.on_user_input(kind, keycode, now)

    def idle_for(self) -> float:
        if self.last_user_input is None:
            return float("inf")
        return time.monotonic() - self.last_user_input

    def _run(self) -> None:
        if sys.platform == "win32":
            try:
                from .interrupt_win import run_hook

                run_hook(self)
            except Exception as exc:
                self.error = f"Windows input monitor failed: {exc}"
                if self._ready.is_set():
                    self.killswitch.trigger(self.error)
                self._ready.set()
            return
        raise RuntimeError("Skydeck requires Windows")

    def start(self) -> "UserInputMonitor":
        self._thread = threading.Thread(target=self._run, name="freefall-input-tap", daemon=True)
        self._thread.start()
        if not self._ready.wait(2.0):
            self.error = "input monitor startup timed out"
        return self

    def stop(self) -> None:
        if sys.platform == "win32":
            from .interrupt_win import stop_hook

            stop_hook(self)
            return
