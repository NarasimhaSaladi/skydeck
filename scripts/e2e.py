"""End-to-end checks: real Live tasks on this desktop, each with a check of what happened.

    .\\.venv\\Scripts\\python.exe scripts\\e2e.py                 # every task, local models
    .\\.venv\\Scripts\\python.exe scripts\\e2e.py --models gemini --only calc_into,scroll
    .\\.venv\\Scripts\\python.exe scripts\\e2e.py --repeat 2

It drives the real mouse and keyboard (Calculator, Notepad, Chrome, File Explorer). Do not
touch the PC while it runs. Every confirmation is refused and counted. Results go to
E:\\tmp\\e2e-<models>.json, one row per run: outcome, seconds, turns, commands, and the
problems seen (a press that hit a control other than the one the planner named, refused
or skipped lines, confirmations, model errors).
"""

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

import comtypes
import comtypes.client
import win32clipboard
import win32con
import win32gui

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from freefall.safety.killswitch import KillSwitch  # noqa: E402
from skydeck import engine, launcher  # noqa: E402
from skydeck import settings as prefs  # noqa: E402

RULES = "In Chrome, always use the Narasimha profile."
WORDS = re.compile(r"[a-z0-9]{3,}")
GENERIC = {"the", "tab", "button", "link", "field", "box", "icon", "menu", "item", "and", "for", "bar", "page"}


def front_title():
    return win32gui.GetWindowText(win32gui.GetForegroundWindow())


def windows_titled(part):
    found = []
    win32gui.EnumWindows(
        lambda h, _: (found.append(h) if win32gui.IsWindowVisible(h) and part.lower() in win32gui.GetWindowText(h).lower() else None) or True,
        None,
    )  # fmt: skip
    return found


def texts(hwnd, control_types):
    """Names and values of the window's controls of these UI Automation types."""
    try:
        comtypes.CoInitialize()
    except OSError:  # this thread already has COM in another mode: that works too
        pass
    from comtypes.gen import UIAutomationClient as U

    uia = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
    root, out = uia.ElementFromHandle(hwnd), []
    for kind in control_types:
        found = root.FindAll(U.TreeScope_Descendants, uia.CreatePropertyCondition(U.UIA_ControlTypePropertyId, kind))
        for i in range(found.Length):
            e = found.GetElement(i)
            out.append(e.CurrentName or "")
            try:
                out.append(e.GetCurrentPropertyValue(U.UIA_ValueValuePropertyId) or "")
            except Exception:
                pass
            try:
                pattern = e.GetCurrentPattern(U.UIA_TextPatternId)
                if pattern:
                    out.append(pattern.QueryInterface(U.IUIAutomationTextPattern).DocumentRange.GetText(4000))
            except Exception:
                pass
    return [t for t in out if t]


def calculator_shows(number):
    for hwnd in windows_titled("Calculator"):
        if any(re.search(rf"(^|\D){number}($|\D)", t.replace(",", "")) and "isplay" in t for t in texts(hwnd, [50020])):
            return True
    return False


def notepad_has(*parts):
    for hwnd in windows_titled("Notepad"):
        body = "\n".join(texts(hwnd, [50030, 50004])).lower()
        if all(p.lower() in body for p in parts):
            return True
    return False


def chrome_url():
    for hwnd in launcher.browser_windows("chrome.exe"):
        if hwnd == win32gui.GetForegroundWindow():
            return " ".join(texts(hwnd, [50004])).lower()
    return ""


def clipboard():
    try:
        win32clipboard.OpenClipboard()
        return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
    except Exception:
        return ""
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass


def show(name):
    """Put an app in front before a task that assumes it is."""
    launcher.open_name(name, RULES)
    time.sleep(2.5)


def close(part):
    for hwnd in windows_titled(part):
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    time.sleep(1.0)


# name, mode, request, set-up, check -> True or a reason it is not right, follow-up of (name or None)
TASKS = [
    ("calc_open", "Live", "open calculator", lambda: close("Calculator"), lambda r: bool(windows_titled("Calculator")), None),
    ("calc_into", "Live", "Can you calculate 7 into 8?", lambda: show("calculator"), lambda r: calculator_shows(56) or "56" in r, None),
    ("calc_chain", "Live", "work out 125 plus 375 and then divide the result by 5", lambda: show("calculator"), lambda r: calculator_shows(100) or "100" in r, None),
    ("note_type", "Live", "open notepad and type hello from skydeck", None, lambda r: notepad_has("hello from skydeck"), None),
    ("note_more", "Live", "now add a second line that says this is line two", None, lambda r: notepad_has("hello from skydeck", "line two"), "note_type"),
    ("note_copy", "Live", "select everything in this note and copy it", None, lambda r: "hello from skydeck" in clipboard().lower(), "note_more"),
    ("web_search", "Live", "open chrome and search for weather in hyderabad", None, lambda r: "weather" in front_title().lower(), None),
    ("web_images", "Live", "click on the Images tab", None, lambda r: bool(re.search(r"udm=2|tbm=isch", chrome_url())) or "image" in front_title().lower(), "web_search"),
    ("web_wiki", "Live", "go to wikipedia.org and search for Alan Turing", lambda: show("chrome"), lambda r: "turing" in front_title().lower(), None),
    ("web_back", "Live", "go back to the previous page", None, lambda r: "turing" not in front_title().lower(), "web_wiki"),
    ("scroll", "Live", "scroll down", lambda: show("chrome"), lambda r: "instantly" in r.lower(), None),
    ("folder", "Live", "open the downloads folder", None, lambda r: "downloads" in front_title().lower(), None),
    ("guide", "Guide", "which app is in front right now and what is it showing?", lambda: show("calculator"), lambda r: "calculator" in r.lower(), None),
    ("find", "Find", "the equals button", lambda: show("calculator"), lambda r: "marked" in r.lower(), None),
]


async def run_one(task, settings, earlier):
    name, mode, request, setup, check, _ = task
    if setup:
        await asyncio.to_thread(setup)
    lines, confirms, t0 = [], [], time.monotonic()

    async def confirm(cmd, verdict):
        confirms.append(f"{cmd.raw} ({verdict.reason})")
        return False

    try:
        result = await engine.run(
            request, mode, KillSwitch(), lines.append, confirm, lambda x, y: None,
            settings=settings, keep_alive=True, earlier=earlier,
        )  # fmt: skip
    except Exception as exc:
        result = f"EXCEPTION {type(exc).__name__}: {exc}"
    seconds = time.monotonic() - t0
    await asyncio.sleep(1.5)
    try:
        ok = await asyncio.to_thread(check, result)
    except Exception as exc:
        ok = f"check failed: {type(exc).__name__}: {exc}"
    problems = list(dict.fromkeys(confirm_notes(confirms) + line_problems(lines)))
    return {
        "task": name, "request": request, "ok": ok is True, "why": "" if ok is True else str(ok or "the check did not pass"),
        "seconds": round(seconds, 1), "turns": sum(bool(re.match(r"turn \d+:", line)) for line in lines),
        "commands": sum(line.startswith("cmd ") for line in lines), "problems": problems,
        "result": " / ".join(result.splitlines())[:200], "lines": lines,
    }  # fmt: skip


def confirm_notes(confirms):
    return [f"asked to confirm: {c}"[:110] for c in confirms]


def line_problems(lines):
    """What went wrong on the way, from the engine's own lines."""
    out, label = [], {}
    for line in lines:
        text = line.strip()
        if m := re.match(r'cmd \S+\s+box #(\d+) "(.*)"', text):
            label[m.group(1)] = m.group(2)
        if m := re.match(r"cmd \S+\s+press #(\d+)", text):
            pressed = m.group(1)
        if m := re.match(r"element -> (\w+)(?: \"(.*?)\")?", text):
            want = set(WORDS.findall(label.get(pressed, "").lower())) - GENERIC
            have = set(WORDS.findall((m.group(2) or "").lower()))
            if want and have and not want & have:
                out.append(f"wrong control: meant {label[pressed]!r}, pressed {m.group(1)} {m.group(2)!r}")
        for mark, what in (("REFUSED", "refused"), ("SKIPPED", "skipped"), ("DENIED", "denied"), ("rejected:", "unreadable line")):
            if mark in text:
                out.append(f"{what}: {text[:90]}")
        if re.search(r"provider error|model call failed|decide \w+ failed|done refused|not done yet|stale_target", text):
            out.append(text[:100])
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="local", choices=["local", "gemini"])
    ap.add_argument("--gemini-model", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()
    settings = prefs.Settings(instructions=RULES, backend="Gemini" if args.models == "gemini" else "Local")
    if args.gemini_model:
        settings.gemini_model = args.gemini_model
    settings.max_turns, settings.max_seconds = 10, 150
    launcher.load()
    wanted = set(filter(None, args.only.split(",")))
    rows, done = [], {}
    for round_no in range(args.repeat):
        for task in TASKS:
            if wanted and task[0] not in wanted:
                continue
            before = done.get(task[5])
            row = await run_one(task, settings, [before] if before else [])
            row["round"] = round_no + 1
            done[task[0]] = (task[2], row["result"])
            rows.append(row)
            flag = "PASS" if row["ok"] else "FAIL"
            print(f"{flag} {task[0]:11} {row['seconds']:5.1f}s turns={row['turns']} cmds={row['commands']:2}  {row['why'][:60]}", flush=True)
            for p in row["problems"]:
                print(f"       - {p}", flush=True)
    await engine.aclose_all()
    out = Path(rf"E:\tmp\e2e-{args.models}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    passed = sum(r["ok"] for r in rows)
    print(f"\n{passed}/{len(rows)} passed, {sum(r['seconds'] for r in rows):.0f} s in all, {sum(len(r['problems']) for r in rows)} problems. Details: {out}")


if __name__ == "__main__":
    asyncio.run(main())
