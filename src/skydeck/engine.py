"""One request at a time. Only Live constructs an input-injecting backend."""

import asyncio
import os
from contextlib import ExitStack, aclosing
from functools import cache
from pathlib import Path

from freefall.act.backend import make_input_backend
from freefall.act.executor import Executor
from freefall.act.focus import WinFrontApp
from freefall.act.interrupt import UserInputMonitor
from freefall.act.mapping import Mapping
from freefall.act.win_uia import focused_element
from freefall.audio.gpu_speech import Model
from freefall.audio.sources import mic_chunks
from freefall.audio.vad import EnergyVAD
from freefall.brain import Brain, BrainConfig
from freefall.capture.backends import MSSBackend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, pick_display
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.deixis import DeixisGrounder
from freefall.decide.sage import SageDecider
from freefall.providers._http import aclose_all
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.safety import SafetyGate
from freefall.tasks import TaskStore


def spark_url():
    url = os.environ.get("SKYDECK_SPARK_URL", "").strip()
    local = Path(__file__).resolve().parents[2] / ".env.spark"
    if not url and local.is_file():
        url = local.read_text(encoding="utf-8-sig").strip()
    return url.rstrip("/")


SPARK = spark_url()
PLANNER = "qwen3.8-flash-next"
MODES = ("Practice", "Guide", "Find", "Live")


@cache
def whisper():
    return Model("faster-whisper:turbo")


async def listen(report):
    vad = EnergyVAD(calibrate_ms=300)
    report("Opening microphone")
    async with asyncio.timeout(30), aclosing(mic_chunks()) as chunks:
        report("Listening")
        async for pcm, rate in chunks:
            for event in vad.feed(pcm, emit_speech=False):
                if event.kind == "end":
                    return event.pcm, rate
    raise RuntimeError("No speech detected")


async def dictate(report):
    pcm, rate = await listen(report)
    report("Transcribing locally")
    text = await asyncio.to_thread(lambda: whisper().transcribe(pcm, rate))
    if not text:
        raise ValueError("No clear speech detected. Try again.")
    return text


class DesktopExecutor(Executor):
    def __init__(self, *args, mark, **kwargs):
        super().__init__(*args, **kwargs)
        self.mark = mark

    async def execute(self, cmd, frame):
        if cmd.verb == "point_at" and frame and not self.killswitch.stopped:
            x, y = Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"])
            self.mark(round(x), round(y))
        return await super().execute(cmd, frame)


async def run(text, mode, stop, report, confirm, mark):
    if mode not in MODES or not text.strip():
        raise ValueError("Choose a mode and enter a task.")
    if not SPARK:
        raise ValueError("Set SKYDECK_SPARK_URL to your trusted Spark API base URL ending in /v1.")
    live = mode == "Live"
    clock = SessionClock()
    ring = FrameRing()
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()

    def abort(reason):
        stop.trigger(reason)
        loop.call_soon_threadsafe(owner.cancel)

    try:
        with ExitStack() as stack:
            report("task: " + text)
            capture = Capturer(
                MSSBackend(),
                pick_display(1),
                clock,
                ring,
                on_capture_lost=lambda: abort("Screen capture lost"),
            )
            capture.start()
            stack.callback(capture.stop)
            if mode == "Find":
                frame = await ring.wait_first()
                if not frame:
                    raise RuntimeError("No screen available")
                point = await DeixisGrounder(SPARK).locate(text, frame)
                if point is None:
                    return "Not found on the primary display."
                x, y = Mapping.for_frame(frame).to_global(*point)
                mark(round(x), round(y))
                return f"Marked ({x:.0f}, {y:.0f}) on the primary display. No click sent."

            sage = SageDecider(base_url=SPARK)
            executor = DesktopExecutor(make_input_backend(live), clock, stop, live=live, mark=mark)
            tasks = TaskStore()
            stack.callback(tasks.close)
            brain = Brain(
                provider=OpenAICompatibleProvider(PLANNER, None, SPARK),
                decider=sage,
                ring=ring,
                executor=executor,
                killswitch=stop,
                clock=clock,
                gate=SafetyGate(sage, confirm=confirm, live=live, confirmations=True),
                tasks=tasks,
                printer=report,
                cursor=cursor_position,
                pointer=None if mode == "Guide" else DeixisGrounder(SPARK),
                front_app=WinFrontApp() if live else None,
                focus_reader=focused_element if live else None,
                config=BrainConfig(
                    dry_run=not live,
                    guide=mode == "Guide",
                    show_events=False,
                    platform="windows",
                    verify_done=live,
                    max_turns=1 if mode == "Practice" else 6,
                ),
            )
            brain.note_task_id = tasks.add(text, activate=True).id
            if live:
                executor.user_event_count = lambda: brain.takeovers

                def takeover(kind, keycode, at):
                    loop.call_soon_threadsafe(brain.interrupt, f"user {kind}", keycode, at)

                monitor = UserInputMonitor(stop, on_user_input=takeover, on_kill=lambda: abort("Esc twice")).start()
                stack.callback(monitor.stop)
                if monitor.error:
                    raise RuntimeError(monitor.error)
                brain.user_idle = monitor.idle_for
            stack.callback(executor.release_all)
            result = await brain.run(text)
            report("result: " + result.status)
            if mode == "Practice" and brain._acted_in_task and result.status in {"done", "max_turns"}:
                return "Preview only. No clicks or keys were sent."
            answer = "\n".join(dict.fromkeys(brain.said)) or result.summary
            if result.error:
                answer = f"{answer}\n{result.error}".strip()
            label = "Practice only - no input sent" if mode == "Practice" else mode
            return f"{label} / {result.status}\n{answer}"
    finally:
        await aclose_all()
