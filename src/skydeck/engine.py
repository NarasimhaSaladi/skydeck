"""One request at a time. Only Live constructs an input-injecting backend."""

import asyncio
import math
import os
import re
import threading
import time
from contextlib import ExitStack, aclosing
from functools import cache
from pathlib import Path

from freefall import instant
from freefall.act.backend import make_input_backend
from freefall.act.events import OSEvent
from freefall.act.executor import ExecResult, Executor
from freefall.act.focus import WinFrontApp
from freefall.act.interrupt import UserInputMonitor
from freefall.act.mapping import Mapping
from freefall.act.win_uia import focused_element
from freefall.audio.gpu_speech import Model
from freefall.audio.sources import mic_chunks
from freefall.audio.vad import EnergyVAD
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import coordinate_space
from freefall.brain.prompt import system_prompt
from freefall.capture.backends import MSSBackend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, pick_display
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.deixis import DeixisGrounder
from freefall.commands import ELEMENT_VERBS, Command, element_describe, quote
from freefall.providers._http import aclose_all, client
from freefall.providers.fake import FakeProvider
from freefall.providers.openai_compatible import OpenAICompatibleProvider
from freefall.safety import SafetyGate
from freefall.tasks import TaskStore
from freefall.ui.overlay import Flight

from . import launcher, uia
from .judge import Judge
from .settings import PACE, POINTER, THINKING, Settings


def spark_url():
    url = os.environ.get("SKYDECK_SPARK_URL", "").strip()
    local = Path(__file__).resolve().parents[2] / ".env.spark"
    if not url and local.is_file():
        url = local.read_text(encoding="utf-8-sig").strip()
    return url.rstrip("/")


SPARK = spark_url()
PLANNER = "qwen3.8-flash-next"
MODES = ("Practice", "Guide", "Find", "Live")
POINTER_VERBS = {"click", "double", "move", "scroll"}
PREVIEW_HOLD_S, GUIDE_HOLD_S = 3.5, 6.0
WARM_EVERY_S = 45.0
PARTIAL_EVERY_S = 0.6  # how often dictation re-reads what has been said so far
OUTCOMES = {
    "max_turns": "Ran out of turns before finishing. Raise Turns per task in Settings.",
    "timeout": "Ran out of time before finishing. Raise Time limit in Settings.",
    "unverified": "Finished, but the result could not be confirmed on screen.",
    "stuck": "Stopped: the screen stopped changing.",
    "stopped": "Stopped.",
    "error": "Stopped by an error.",
}
_warmed: dict[str, float] = {}
# "can u", "pls", "could u": spoken and typed habits instant.py's English grammar does not know.
_CASUAL = re.compile(r"^(?:(?:hey|ok|okay|pls|plz|please)[,\s]+)*(?:(?:can|could|will|would)\s+(?:u|you)\s+)?(?:pls\s+|plz\s+)?", re.I)


def instant_intent(text, app=None):
    """The instant command `text` asks for ("open chrome", "scroll down"), or None for the planner."""
    plain = re.sub(r"\s+(?:pls|plz)[.!]*$", "", _CASUAL.sub("", text.strip()), flags=re.I)
    return instant.match(plain, platform="windows", app=app, now=time.monotonic())


def planner(settings):
    return OpenAICompatibleProvider(THINKING[settings.thinking], None, SPARK)


async def warm(mode="Practice", settings=None):
    """Open the connection and prime the server's prompt cache before the user presses Run,
    so the first turn does not pay for either. Sends the system prompt only: no screen, no task."""
    settings = settings or Settings()
    guide = mode == "Guide"
    key = f"{THINKING[settings.thinking]}/{guide}"
    if not SPARK or mode == "Find" or time.monotonic() - _warmed.get(key, -WARM_EVERY_S) < WARM_EVERY_S:
        return False
    _warmed[key] = time.monotonic()
    provider = planner(settings)
    # Most turns carry an element table, so warm the prompt that includes the element commands.
    prompt = system_prompt(
        coordinate_space(provider, "auto"), pointer=not guide, elements=True, guide=guide, platform="windows",
        open_apps=not guide,
    )  # fmt: skip
    body = {
        "model": provider.model,
        "max_tokens": 1,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": "ready"}],
    }
    try:
        await client(SPARK).post(f"{SPARK}/chat/completions", json=body, timeout=20)
    except Exception:
        _warmed.pop(key, None)
        return False
    return True


_whisper_lock = threading.Lock()


@cache
def _load_whisper():
    return Model("faster-whisper:turbo")


def whisper():
    with _whisper_lock:  # a startup preload and the first mic press must not load it twice
        return _load_whisper()


async def dictate(report, partial=None):
    """Listen for one utterance and transcribe it locally. While the user is
    still speaking, `partial(text)` gets a fresh transcript of everything said
    so far about every PARTIAL_EVERY_S; the final pass runs once speech ends."""
    loading = asyncio.create_task(asyncio.to_thread(whisper))  # load while the mic opens
    vad = EnergyVAD(calibrate_ms=300)
    heard, guess, last, final = "", None, 0.0, None

    async def transcribe(pcm, rate):
        nonlocal heard
        text = await asyncio.to_thread(lambda: whisper().transcribe(pcm, rate))
        if text and final is None:
            heard = text
            partial(text)

    report("Opening microphone")
    try:
        async with asyncio.timeout(30), aclosing(mic_chunks()) as chunks:
            report("Listening")
            async for pcm, rate in chunks:
                for event in vad.feed(pcm, emit_speech=False):
                    if event.kind == "start":
                        report("Hearing you")
                    elif event.kind == "end":
                        final = event.pcm
                if final is not None:
                    break
                now = time.monotonic()
                # One Whisper call at a time: a partial that is still running is never queued behind.
                if (
                    partial and loading.done() and (guess is None or guess.done())
                    and now - last >= PARTIAL_EVERY_S and len(vad.utterance()) >= rate // 2
                ):  # fmt: skip
                    last = now
                    guess = asyncio.create_task(transcribe(vad.utterance(), rate))
    finally:
        if guess is not None:
            await asyncio.gather(guess, return_exceptions=True)
    if final is None:
        raise RuntimeError("No speech detected")
    await loading
    report("Transcribing locally")
    text = await asyncio.to_thread(lambda: whisper().transcribe(final, rate))
    if not (text or heard):
        raise ValueError("No clear speech detected. Try again.")
    return text or heard


class DesktopExecutor(Executor):
    """Shows every pointer step before it happens: in Live the real pointer
    glides to the target along the Drop's arc; in the other modes only the
    Drop flies there and the user's pointer stays put."""

    def __init__(self, *args, mark, report=None, stage=None, speed=1.0, front=None, elements=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.mark = mark
        self.report = report
        self.stage = stage  # the overlay: fly(x, y, hold, ripple) and ripple(x, y)
        self.speed = speed
        self.front = front
        self.elements = elements  # uia.UiaStore: the table the planner saw, and its live controls

    async def glide(self, x, y):
        sx, sy = cursor_position()
        d = math.hypot(x - sx, y - sy)
        if d < 4:
            return
        path = Flight.plan((sx, sy), (x, y), time.monotonic(), self.speed)
        path.duration = min(max(d / 2400, 0.14), 0.45) / self.speed
        while not path.finished(time.monotonic()) and not self.killswitch.stopped:
            self.backend.post(OSEvent("mouse_move", *path.point(time.monotonic())))
            await asyncio.sleep(0.008)

    async def open(self, cmd):
        res = ExecResult(cmd)
        before = self.front.front_pid() if self.front else None
        try:
            name = await asyncio.to_thread(launcher.open_name, cmd.args["text"])
        except (ValueError, OSError) as exc:
            res.error = str(exc)
            return res
        # The window takes a moment; the next turn must see it, not the old screen.
        for _ in range(40):
            if self.killswitch.stopped or (self.front and self.front.front_pid() not in (None, before)):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.4)
        pid = self.front.front_pid() if self.front else None
        res.opened_app = (self.front.app_name(pid) if pid else None) or str(name)
        res.posted_t = self.clock.now()
        res.injected = True
        return res

    async def element(self, cmd, frame):
        """`press #N`, `type #N "text"`, `focus #N` and Guide's `point #N`.
        Previews fly to the element; Live re-reads it, then clicks its live
        centre or sets the text through UI Automation."""
        res = ExecResult(cmd)
        el = cmd.args["element"]
        what = element_describe(el)
        fx, fy = el["x"] + el["w"] // 2, el["y"] + el["h"] // 2
        if not self.live or cmd.verb == "el_point":
            x, y = Mapping.for_frame(frame).to_global(fx, fy)
            if self.stage:
                hold = GUIDE_HOLD_S if cmd.verb == "el_point" else PREVIEW_HOLD_S
                await asyncio.sleep(min(1.5, self.stage.fly(x, y, hold)))
            self.mark(round(x), round(y))
            if cmd.verb != "el_point" and self.report:
                self.report(f"preview -> {cmd.as_written} ({what}) at ({x:.0f}, {y:.0f})")
            res.posted_t = self.clock.now()
            return res
        if self.elements is None:
            res.error = "element commands need an element table"
            return res
        try:
            x, y = await self.elements.call(lambda: uia.locate(self.elements, cmd), timeout=2.0)
        except LookupError as exc:
            res.error = str(exc)
            return res
        except Exception:
            res.error = f"stale_target: #{cmd.args['el']} could not be read"
            return res
        if cmd.verb in {"el_type", "el_focus"}:
            try:
                how = await self.elements.call(lambda: uia.act(self.elements, cmd), timeout=3.0)
            except Exception as exc:
                res.error = f"{cmd.as_written} failed: {exc}"
                return res
            if how:
                if self.stage:
                    self.stage.ripple(x, y)
                res.posted_t = self.clock.now()
                res.injected = True
                return res
        # A press, or a field without a text pattern: click the control where it is now.
        at = Mapping.for_frame(frame).to_shot(x, y)
        if at is None:
            res.error = f"stale_target: #{cmd.args['el']} is off the screen"
            return res
        click = await self.execute(Command("click", {"x": at[0], "y": at[1], "button": "left", "count": 1}, cmd.raw), frame)
        if click.error or cmd.verb != "el_type":
            click.command = cmd
            return click
        typed = await super().execute(Command("type", {"text": cmd.args["text"]}, cmd.raw), frame)
        typed.command = cmd
        typed.events = click.events + typed.events
        return typed

    async def execute(self, cmd, frame):
        if (cmd.verb in ELEMENT_VERBS or cmd.verb == "el_point") and frame is not None:
            return await self.element(cmd, frame)
        if cmd.verb == "open" and self.live:
            return await self.open(cmd)
        shown = cmd.verb in POINTER_VERBS or cmd.verb == "point_at"
        if not shown or not frame or self.killswitch.stopped:
            return await super().execute(cmd, frame)
        x, y = Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"])
        if self.live and cmd.verb != "point_at":
            await self.glide(x, y)
            res = await super().execute(cmd, frame)
            if self.stage and cmd.verb in {"click", "double"} and not res.error:
                self.stage.ripple(x, y)
            return res
        if self.stage and cmd.verb not in {"scroll", "move"}:  # those act where the pointer already is
            hold = GUIDE_HOLD_S if cmd.verb == "point_at" else PREVIEW_HOLD_S
            await asyncio.sleep(min(1.5, self.stage.fly(x, y, hold)))
        self.mark(round(x), round(y))
        if cmd.verb != "point_at" and self.report:
            self.report(f"preview -> {cmd.verb} at ({x:.0f}, {y:.0f})")
        return await super().execute(cmd, frame)


async def run(text, mode, stop, report, confirm, mark, *, stage=None, settings=None, keep_alive=False):
    """One request. `stage` is the overlay (fly, ripple); `keep_alive` leaves the
    HTTP connections open for the next request on the same event loop."""
    if mode not in MODES or not text.strip():
        raise ValueError("Choose a mode and enter a task.")
    if not SPARK:
        raise ValueError("Set SKYDECK_SPARK_URL to your trusted Spark API base URL ending in /v1.")
    settings = settings or Settings()
    live = mode == "Live"
    speed = POINTER[settings.pointer_speed]
    if stage:
        stage.speed = speed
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
            display = pick_display(1)
            capture = Capturer(
                MSSBackend(),
                display,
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
                if stage:
                    await asyncio.sleep(min(1.5, stage.fly(x, y, PREVIEW_HOLD_S)))
                mark(round(x), round(y))
                return f"Marked ({x:.0f}, {y:.0f}) on the primary display. No click sent."

            sage = Judge(SPARK, PLANNER)
            front = WinFrontApp()
            # The app's controls by name (UI Automation), so the planner presses #N instead of guessing pixels.
            elements = uia.UiaStore(display) if settings.elements else None
            executor = DesktopExecutor(
                make_input_backend(live), clock, stop, live=live, mark=mark, report=report, stage=stage,
                speed=speed, front=front, elements=elements,
            )  # fmt: skip
            tasks = TaskStore()
            stack.callback(tasks.close)
            # "open chrome", "scroll down", "press ctrl+s": no planner call. The lines still pass the
            # safety gate and the mode, exactly like lines the planner wrote.
            lines = None
            if settings.instant and mode != "Guide":
                pid = front.front_pid() if front else None
                intent = instant_intent(text, front.bundle_id(pid) if pid else None)
                if intent is not None:
                    frame = await ring.wait_first()
                    if not frame:
                        raise RuntimeError("No screen available")
                    try:
                        at = Mapping.for_frame(frame).to_shot(*cursor_position())
                        lines = instant.plan(intent, frame.width, frame.height, at)
                    except instant.InstantError as exc:
                        raise ValueError(str(exc)) from None
                    report("instant: " + "; ".join(lines))
            script = "\n".join([*lines, "done " + quote("Done: " + text.strip()[:80])]) + "\n" if lines else None
            spoken = []

            def tell(line):
                # Guide answers arrive as `answer "..."` lines; keep them for the timeline.
                if said := re.match(r'cmd \S+\s+(?:answer|say)\s+"(.*)"\s*$', line, re.S):
                    spoken.append(said.group(1).replace('\\"', '"'))
                report(line)

            brain = Brain(
                provider=FakeProvider("instant", script=script) if script else planner(settings),
                decider=sage,
                ring=ring,
                executor=executor,
                killswitch=stop,
                clock=clock,
                gate=SafetyGate(sage, confirm=confirm, live=live, confirmations=settings.confirm_risky),
                tasks=tasks,
                printer=tell,
                cursor=cursor_position,
                pointer=None if mode == "Guide" else DeixisGrounder(SPARK),
                front_app=front if live else None,
                elements=None if script else elements,
                focus_reader=focused_element if live else None,
                config=BrainConfig(
                    dry_run=not live,
                    guide=mode == "Guide",
                    show_events=False,
                    platform="windows",
                    open_apps=mode != "Guide",
                    verify_done=live and settings.verify_done and not script,
                    max_turns=1 if mode == "Practice" or script else settings.max_turns,
                    max_seconds=float(settings.max_seconds),
                    app_response_timeout_s=PACE[settings.pace],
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
            if script and result.status == "done":
                return "Done instantly, without the planner." if live else "Preview only. Use Live to run it."
            if mode == "Practice" and brain._acted_in_task and result.status in {"done", "max_turns"}:
                return (
                    "Preview of the first step only (marked on screen). No clicks or keys were sent.\n"
                    "Later steps depend on the screen changing, so use Live to run the whole task."
                )
            answer = "\n".join(dict.fromkeys([*brain.said, *spoken])) or result.summary
            if result.error:
                answer = f"{answer}\n{result.error}".strip()
            if result.status in {"done", "asked"}:
                return answer or "Done."
            return f"{OUTCOMES.get(result.status, result.status.capitalize())}\n{answer}".strip()
    finally:
        if not keep_alive:
            await aclose_all()
