"""InternLM Sage-Decision on a self-hosted DecisionEngine (`sage[:<model>]`).

POST {base_url}/decisions with `state`, named `questions` (choice, noul,
score) and optional `images` as data URLs. The reply has the System One
shape (`answers[name]` with probabilities, choice/noul/score), so the
parsing is shared with Jev. No key is sent.

The server answers one request at a time and pictures are slow (measured
from a laptop over Tailscale: about 2.5 s at 320 px wide, 3 s at 384, 6.7 s
at 640, nearly double with two), so frames are shrunk to
FREEFALL_SAGE_IMAGE_WIDTH (default IMAGE_WIDTH) and the timeout is long.
The safety gate's risk question has its own width,
FREEFALL_SAGE_RISK_IMAGE_WIDTH (default 0: text only, about 1 s, within
the gate's 2.5 s budget). A text-only risk check marks the decider
text_only, so the gate adds its keyword check. Other questions (step_done)
must see the screen, so keep their width above 0. Set the address with
FREEFALL_SAGE_BASE_URL (or `base_urls.sage` in config).

A reply that is not a complete answer set raises MalformedDecision, so the
safety gate asks instead of reading it as "no risk".
"""

from __future__ import annotations

import base64
import os
from io import BytesIO
from time import perf_counter

from PIL import Image

from ..providers._http import client
from .base import MalformedDecision
from .jev import systemone_answers, systemone_questions
from .structured import validate

MODEL = "Sage-Decision-1.5-4B"
IMAGE_WIDTH = 384
MAX_IMAGES = 8
TIMEOUT_S = 60


RISK_IMAGE_WIDTH = 0


def image_width(env: str = "FREEFALL_SAGE_IMAGE_WIDTH", default: int = IMAGE_WIDTH) -> int:
    """Picture width from `env`, or `default`; 0 sends no pictures."""
    raw = os.environ.get(env, "").strip()
    try:
        return max(0, int(raw)) if raw else default
    except ValueError:
        return default


def data_url(jpeg: bytes, width: int = IMAGE_WIDTH) -> str:
    """A JPEG data URL no wider than `width` pixels."""
    with Image.open(BytesIO(jpeg)) as im:
        if im.width > width:
            im = im.convert("RGB").resize((width, max(1, round(im.height * width / im.width))))
            buf = BytesIO()
            im.save(buf, "JPEG", quality=80)
            jpeg = buf.getvalue()
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


class SageDecider:
    def __init__(self, model=MODEL, *, base_url: str, width: int | None = None, risk_width: int | None = None):
        if not base_url:
            raise ValueError("sage decider needs a base URL: set FREEFALL_SAGE_BASE_URL")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.width = image_width() if width is None else width
        self.risk_width = (
            image_width("FREEFALL_SAGE_RISK_IMAGE_WIDTH", RISK_IMAGE_WIDTH) if risk_width is None else risk_width
        )
        # Only the safety gate reads this, and it asks only `risk`: without
        # pictures there, the gate also runs its keyword check (safety/gate.py).
        self.text_only = self.risk_width == 0
        self.name = f"sage:{model}"
        self.last_timing: dict = {}

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        start = perf_counter()
        body: dict = {
            "state": {"text": text, "context": state or {}} if state else (text or "(see the screenshot)"),
            "questions": systemone_questions(questions),
        }
        width = self.risk_width if all(q.name == "risk" for q in questions) else self.width
        if images and width:
            body["images"] = [data_url(f.jpeg, width) for f in list(images)[-MAX_IMAGES:]]
        response = await client(self.base_url).post(f"{self.base_url}/decisions", json=body, timeout=TIMEOUT_S)
        if response.status_code >= 400:
            raise MalformedDecision(f"Sage server answered HTTP {response.status_code}")
        try:
            reply = response.json()
            self.last_timing = reply.get("timing") or {} if isinstance(reply, dict) else {}
            return systemone_answers(questions, reply, self.name, start)
        except (ValueError, RecursionError):
            raise MalformedDecision("Sage server sent no usable answers") from None


def create(model, config):
    return SageDecider(model or MODEL, base_url=config.base_url("sage"))
