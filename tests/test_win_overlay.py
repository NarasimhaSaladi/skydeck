import pytest

from freefall.ui.overlay import Overlay, humanize
from freefall.ui.render import View, Bubble, render, premultiplied_bgra


def _ov():
    return Overlay(enabled_window=False)


def test_printer_lines_drive_states():
    o = _ov()
    o.line("task: open chrome")
    assert o.state == "thinking"
    o.line("cmd 1.1  click 511 696")
    assert o.state == "working"
    o.line('say: "Opening Chrome."')
    assert o.say.text == "Opening Chrome."
    o.line("interrupted: waiting for the user to be idle for 1.5 s")
    assert o.state == "paused"
    o.line("result: done after 1 turn(s), 3 command(s): Chrome opened")
    assert o.state == "done"
    o.line("result: failed: model error")
    assert o.state == "error"


def test_voice_final_line_is_unquoted():
    o = _ov()
    o.line("voice final: 'Open the \"Downloads\" folder'")
    assert o.transcript == 'Open the "Downloads" folder'


def test_working_label_hides_coordinates_and_ignores_speech():
    assert humanize("click 511 696") == "Click"
    assert humanize('type "hi"') == 'Type "hi"'
    o = _ov()
    o.line("task: x")
    o.line('cmd 1.1  say "hi"')
    assert o.state == "thinking"


def test_confirm_countdown_shows_then_clears():
    o = _ov()
    o.confirm_start('type "hello"', 60)
    assert o.view(0.0, False).confirm
    o.confirm_end()
    assert not o.view(0.0, False).confirm


@pytest.mark.parametrize("state", ["idle", "listening", "thinking", "working", "paused", "waiting", "done", "error"])
def test_render_every_state(state):
    v = View(state=state, time=1.0, label=state.title(), bubble=Bubble("Hello there", "say"))
    img, _ = render(v, 1.5)
    assert img.width > 0 and img.height > 0
    assert len(premultiplied_bgra(img)) == img.width * img.height * 4
