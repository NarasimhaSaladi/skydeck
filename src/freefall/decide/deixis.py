from __future__ import annotations
import time
from ..types import Frame

DEIXIS_SCHEMA = {
    "anyOf": [
        {
            "properties": {
                "x": {
                    "description": "X coordinate as integer in [0, 1000]",
                    "maximum": 1000,
                    "minimum": 0,
                    "title": "X",
                    "type": "integer",
                },
                "y": {
                    "description": "Y coordinate as integer in [0, 1000]",
                    "maximum": 1000,
                    "minimum": 0,
                    "title": "Y",
                    "type": "integer",
                },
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
# The model's own prompt: it was trained on this wording, schema included.
DEIXIS_PROMPT = (
    "Localize an element on the GUI image according to the provided target and output a click position.\n"
    f" * You must output a valid JSON following the format: {DEIXIS_SCHEMA!r}\n"
    ' * If the target is not visible on the screen, output {"not_found": true} instead.\n'
    " Your target is:\n"
)


class DeixisGrounder:
    """Deixis click model (`deixis[:<model>]`) on an OpenAI-compatible server:
    one screenshot and a target phrase in, a point on a 0-1000 grid (or
    not_found) out, mapped back to frame pixels. Address: FREEFALL_DEIXIS_BASE_URL,
    else the openai-compatible base URL."""

    def __init__(self, base_url: str):
        self.model = "deixis-4b"
        self.base_url = base_url.rstrip("/")
        if not self.base_url:
            raise ValueError("deixis grounder needs FREEFALL_DEIXIS_BASE_URL")
        self.name = f"deixis:{self.model}"
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_ms = 0.0

    def body(self, target: str, frame: Frame) -> dict:
        import base64

        return {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 128,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "click", "schema": DEIXIS_SCHEMA}},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(frame.jpeg).decode()},
                        },
                        {"type": "text", "text": DEIXIS_PROMPT + target},
                    ],
                }
            ],
        }

    async def locate(self, target: str, frame: Frame) -> tuple[int, int] | None:
        import json

        from ..providers._http import client

        # The model invents a point for an empty target instead of saying not_found.
        if not target.strip():
            return None
        self.calls += 1
        t0 = time.perf_counter()
        r = await client(self.base_url).post(
            f"{self.base_url}/chat/completions", json=self.body(target, frame), timeout=30
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        r.raise_for_status()
        reply = r.json()
        usage = reply.get("usage") or {}
        self.input_tokens += usage.get("prompt_tokens") or 0
        self.output_tokens += usage.get("completion_tokens") or 0
        try:
            point = json.loads(reply["choices"][0]["message"]["content"])
            x, y = point["x"], point["y"]
        except (KeyError, IndexError, TypeError, ValueError):
            return None  # not_found, or nothing usable
        if not all(type(v) is int and 0 <= v <= 1000 for v in (x, y)):
            return None
        return min(frame.width - 1, x * frame.width // 1000), min(frame.height - 1, y * frame.height // 1000)
