"""User settings, kept in one small JSON file in the user's profile."""

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

PACE = {"Careful": 2.5, "Balanced": 1.5, "Fast": 0.8}  # seconds to wait for the screen to react
POINTER = {"Slow": 0.65, "Normal": 1.0, "Fast": 1.6}
THINKING = {"Off": "qwen3.8-flash-next", "On": "qwen3.8-flash-next-thinking"}
BACKENDS = ("Local", "Gemini")


@dataclass
class Settings:
    max_turns: int = 12  # planner turns per Live task
    max_seconds: int = 180
    pace: str = "Balanced"
    pointer_speed: str = "Normal"
    thinking: str = "Off"
    confirm_risky: bool = True
    countdown: int = 30  # seconds a confirmation waits before it counts as no
    verify_done: bool = True
    instant: bool = True  # "open chrome", "scroll down" run without the planner
    elements: bool = True  # the planner sees the app's controls by name (UI Automation)
    show_buddy: bool = True
    mode: str = "Practice"
    backend: str = "Local"  # whose models plan, judge and point: "Local" (the Spark) or "Gemini"
    gemini_model: str = "gemini-helium"
    instructions: str = ""  # the user's standing instructions, read by the planner and the launcher

    def clean(self):
        self.instructions = str(self.instructions).strip()[:1500]
        self.backend = self.backend if self.backend in BACKENDS else "Local"
        self.gemini_model = str(self.gemini_model).strip()[:80] or "gemini-helium"
        self.max_turns = min(40, max(1, int(self.max_turns)))
        self.max_seconds = min(900, max(20, int(self.max_seconds)))
        self.countdown = min(120, max(5, int(self.countdown)))
        self.pace = self.pace if self.pace in PACE else "Balanced"
        self.pointer_speed = self.pointer_speed if self.pointer_speed in POINTER else "Normal"
        self.thinking = self.thinking if self.thinking in THINKING else "Off"
        # Live is never the remembered mode: real input always starts from a deliberate choice.
        self.mode = self.mode if self.mode in ("Practice", "Guide", "Find") else "Practice"
        return self


def path():
    return Path(os.environ.get("APPDATA") or Path.home()) / "Skydeck" / "settings.json"


def load(file=None):
    try:
        raw = json.loads((file or path()).read_text(encoding="utf-8"))
        known = {f.name: f.type for f in fields(Settings)}
        return Settings(**{k: v for k, v in raw.items() if k in known and isinstance(v, (bool, int, str))}).clean()
    except (OSError, ValueError, TypeError):
        return Settings()


def save(settings, file=None):
    file = file or path()
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(asdict(settings.clean()), indent=1), encoding="utf-8")
    except OSError:
        pass  # a full or read-only disk must not stop a task
