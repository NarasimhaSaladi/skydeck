import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from freefall.act.quartz import DryRunBackend
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry
from skydeck import engine, windows
from test_brain import make


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.setattr(engine, "SPARK", "http://localhost:8001/v1")
    monkeypatch.setattr(engine.MSSBackend, "grab", lambda *_: Image.new("RGB", (800, 480)))
    monkeypatch.setattr(engine, "pick_display", lambda _: DisplayGeometry(1, 0, 0, 1600, 960, 1))
    monkeypatch.setattr(engine, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(engine, "Judge", Mock(return_value=FakeDecider()))
    backend = Mock(return_value=DryRunBackend())
    monkeypatch.setattr(engine, "make_input_backend", backend)
    return backend


def test_find_only_marks_scaled_point(monkeypatch, screen):
    monkeypatch.setattr(engine.DeixisGrounder, "locate", AsyncMock(return_value=(400, 220)))
    mark = Mock()
    asyncio.run(engine.run("Save", "Find", KillSwitch(), Mock(), None, mark))
    mark.assert_called_once_with(801, 441)
    screen.assert_not_called()


def test_practice_localizes_and_gates_without_claiming_success(monkeypatch, screen):
    provider = FakeProvider(script=['point "Click the Save button"\ndone "Saved"\n'])
    monkeypatch.setattr(engine, "OpenAICompatibleProvider", Mock(return_value=provider))
    locate = AsyncMock(return_value=(400, 220))
    monkeypatch.setattr(engine.DeixisGrounder, "locate", locate)
    report = Mock()
    result = asyncio.run(engine.run("Save", "Practice", KillSwitch(), report, None, Mock()))
    assert "Preview of the first step only" in result and "Saved" not in result
    screen.assert_called_once_with(False)
    assert locate.await_args.args[0] == "the Save button"
    assert any("gate: allow" in call.args[0] for call in report.call_args_list)
    assert screen.return_value.posted
    assert any(call.args[0].startswith("preview -> click at (") for call in report.call_args_list)


@pytest.mark.parametrize("changed", [False, True])
def test_missing_or_stale_target_stops_dependent_typing(changed):
    brain, _, backend, _ = make(['point "Click the search box"\ntype "wrong field"\ndone "ok"\n'])

    async def locate(target, frame):
        if changed:
            brain.ring.push(frame)
            return (27, 38)
        return None

    brain.pointer = Mock(name="Deixis", locate=locate)
    asyncio.run(brain.run("Search"))
    assert brain.killswitch.stopped
    assert backend.posted == []


def test_live_refuses_missing_monitor_without_planning(monkeypatch, screen):
    provider = FakeProvider(script=["click 30 40\n"])
    monkeypatch.setattr(engine, "OpenAICompatibleProvider", Mock(return_value=provider))
    monitor = Mock(error="hook unavailable")
    monkeypatch.setattr(engine, "UserInputMonitor", Mock(return_value=Mock(start=Mock(return_value=monitor))))
    with pytest.raises(RuntimeError, match="hook unavailable"):
        asyncio.run(engine.run("Click", "Live", KillSwitch(), Mock(), AsyncMock(), Mock()))
    assert not provider.calls and not screen.return_value.posted
    monitor.stop.assert_called_once()


def test_local_snip_reverse_drag_and_empty_selection(tmp_path):
    image = Image.new("RGB", (100, 70), "blue")
    path = windows.save_crop(image, (95, 90), (10, 15), tmp_path)
    with Image.open(path) as cropped:
        assert cropped.size == (85, 55)
        assert cropped.getpixel((0, 0)) == (0, 0, 255)
    with pytest.raises(ValueError):
        windows.save_crop(image, (10, 10), (10, 30), tmp_path)
    assert list(tmp_path.iterdir()) == [path]


def test_instant_requests_skip_the_planner_but_not_the_gate(monkeypatch, screen):
    planner = Mock()
    monkeypatch.setattr(engine, "OpenAICompatibleProvider", planner)
    report = Mock()
    result = asyncio.run(engine.run("can u scroll down pls", "Practice", KillSwitch(), report, None, Mock()))
    planner.assert_not_called()
    assert "Preview only" in result
    assert any("gate: allow" in call.args[0] for call in report.call_args_list)
    # A request with more than one step is a task for the planner.
    assert engine.instant_intent("open chrome and type hello") is None
    assert engine.instant_intent("could you open notepad").text == "notepad"


def test_open_resolves_start_apps_only():
    from skydeck import launcher

    apps = {"google chrome": "Chrome", "uninstall chrome helper": "X", "notepad": "N", "visual studio code": "VSC"}
    assert launcher.find_app("Chrome", apps) == ("google chrome", "Chrome")
    assert launcher.find_app("vscode", apps) == ("visual studio code", "VSC")
    assert launcher.find_app("notepad.exe", apps) == ("notepad", "N")
    assert launcher.find_app(r"C:\Windows\System32\cmd.exe /c del", apps) is None


def test_live_pointer_glides_to_the_target_and_open_reports_a_miss(monkeypatch):
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from skydeck import launcher

    moves = []
    backend = Mock(post=lambda e: moves.append((e.kind, e.x, e.y)))
    monkeypatch.setattr(engine, "cursor_position", lambda: (100.0, 100.0))
    ex = engine.DesktopExecutor(backend, SessionClock(), KillSwitch(), live=True, mark=Mock(), speed=1.6)
    asyncio.run(ex.glide(900, 500))
    assert len(moves) > 5 and all(kind == "mouse_move" for kind, _, _ in moves)
    assert abs(moves[-1][1] - 900) < 40 and abs(moves[-1][2] - 500) < 40
    # The path bows above the straight line, like the companion's flight.
    assert any(y < 100 + (x - 100) * 0.5 - 20 for _, x, y in moves)

    monkeypatch.setattr(launcher, "open_name", Mock(side_effect=ValueError('no app named "zzz" in Start')))
    res = asyncio.run(ex.execute(parse_line('open "zzz"', width=800, height=480), None))
    assert "no app named" in res.error and not res.injected


def test_settings_never_remember_live_and_stay_in_range(tmp_path):
    from skydeck import settings

    file = tmp_path / "s.json"
    file.write_text('{"mode": "Live", "max_turns": 999, "pace": "Warp", "countdown": 0, "junk": 1}')
    s = settings.load(file)
    assert (s.mode, s.max_turns, s.pace, s.countdown) == ("Practice", 40, "Balanced", 5)
    file.write_text("not json")
    assert settings.load(file) == settings.Settings()


def test_screen_check_reads_first_token_probability_not_written_numbers():
    from freefall.decide.base import MalformedDecision
    from skydeck.judge import yes_probability

    top = [{"token": " Yes", "logprob": -0.105}, {"token": "no", "logprob": -2.303}, {"token": "The", "logprob": -6.0}]
    assert yes_probability(top) == pytest.approx(0.9, abs=0.01)
    with pytest.raises(MalformedDecision):
        yes_probability([{"token": "The", "logprob": -0.01}])
