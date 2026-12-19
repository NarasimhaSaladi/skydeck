"""`open "Name"` on Windows: Start-menu apps, the user's folders, and web or mail links.

Only names Windows already lists in Start are launched, never a path or a
command line, so a planner line cannot run an arbitrary program.
"""

import json
import os
import re
import subprocess
import threading
from pathlib import Path

from freefall.open_links import instant_link, link_error

ALIASES = {
    "chrome": "google chrome",
    "edge": "microsoft edge",
    "vscode": "visual studio code",
    "vs code": "visual studio code",
    "code": "visual studio code",
    "explorer": "file explorer",
    "files": "file explorer",
    "cmd": "command prompt",
    "powershell": "windows powershell",
    "calc": "calculator",
    "word": "word",
    "excel": "excel",
    "powerpoint": "powerpoint",
}
FOLDERS = ("Downloads", "Documents", "Desktop", "Pictures", "Music", "Videos")
# Browsers with profiles: Start name -> (program, profile folder under %LOCALAPPDATA%, word for it).
BROWSERS = {
    "google chrome": ("chrome.exe", r"Google\Chrome\User Data", "chrome"),
    "microsoft edge": ("msedge.exe", r"Microsoft\Edge\User Data", "edge"),
    "brave": ("brave.exe", r"BraveSoftware\Brave-Browser\User Data", "brave"),
}
_LINK = re.compile(r"^(https?://|mailto:)", re.I)
_apps: dict[str, str] = {}
_loaded = threading.Event()
_lock = threading.Lock()


def _norm(name):
    return re.sub(r"\s+", " ", re.sub(r"\.(exe|lnk)$", "", name.strip().lower())).strip()


def load():
    """Read the Start app list once (about a second), off the UI thread."""
    with _lock:
        if _loaded.is_set():
            return
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"],
                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            ).stdout.decode("utf-8", "replace")  # fmt: skip
            rows = json.loads(out or "[]")
            for row in rows if isinstance(rows, list) else [rows]:
                name, app_id = _norm(str(row.get("Name", ""))), str(row.get("AppID", ""))
                if name and app_id:
                    _apps.setdefault(name, app_id)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        _loaded.set()


def preload():
    threading.Thread(target=load, name="start-apps", daemon=True).start()


def find_app(name, apps=None):
    """(display name, AppID) of the Start app `name` means, or None."""
    apps = _apps if apps is None else apps
    want = _norm(name)
    want = ALIASES.get(want, want)
    if not want:
        return None
    if want in apps:
        return want, apps[want]
    # "chrome" -> "google chrome"; never "uninstall chrome" style helpers.
    hits = [n for n in apps if re.search(rf"\b{re.escape(want)}\b", n) and not re.search(r"uninstall|setup|readme", n)]
    if not hits:
        return None
    best = min(hits, key=lambda n: (not n.startswith(want), not n.endswith(want), len(n)))
    return best, apps[best]


def folder(name):
    want = _norm(name).removesuffix(" folder")
    for known in FOLDERS:
        path = Path.home() / known
        if want == known.lower() and path.is_dir():
            return path
    return None


def profiles(folder):
    """The browser's profiles, {folder name: its names}, from the browser's own Local State file."""
    try:
        state = json.loads((Path(os.environ.get("LOCALAPPDATA", "")) / folder / "Local State").read_text("utf-8"))
        cache = state["profile"]["info_cache"]
        return {
            d: {str(n).strip() for n in (i.get("name"), i.get("gaia_given_name"), i.get("gaia_name")) if n}
            for d, i in cache.items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def wanted_profile(app, instructions, known=None):
    """(folder, name) of the one profile the user's instructions name for this browser, or None.
    Only sentences about the browser or about profiles count, and a name that fits several
    profiles ("Work", three times) picks none: Skydeck must not guess whose account to open."""
    _, folder, word = BROWSERS[app]
    about = [s for s in re.split(r"[.\n;!?]+", instructions or "") if re.search(rf"\b(profile|{word})\b", s, re.I)]
    if not about:
        return None
    hits = {}
    for directory, names in (profiles(folder) if known is None else known).items():
        for name in names:
            if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", s, re.I) for s in about):
                hits[directory] = name
    return next(iter(hits.items())) if len(hits) == 1 else None


def program(exe):
    """Where Windows says `exe` is installed (App Paths), or None."""
    import winreg

    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                path = winreg.QueryValue(key, None).strip('"')
            if path.lower().endswith(exe) and Path(path).is_file():
                return path
        except OSError:
            continue
    return None


def browser_windows(exe):
    """The browser's visible windows, front to back."""
    import win32api
    import win32con
    import win32gui
    import win32process

    found = []

    def each(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd):
            try:
                pid = win32process.GetWindowThreadProcessId(hwnd)[1]
                handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                try:
                    path = win32process.GetModuleFileNameEx(handle, 0)
                finally:
                    win32api.CloseHandle(handle)
                if Path(path).name.lower() == exe:
                    found.append(hwnd)
            except Exception:  # a window of a process we may not ask about
                pass
        return True

    win32gui.EnumWindows(each, None)
    return found


def shows_profile(hwnd, name):
    """True when the browser window's toolbar has the profile button named `name`. App-mode
    windows (installed web apps) have no toolbar, so they are never taken for a browser window."""
    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitialize()
    except OSError:
        pass
    from comtypes.gen import UIAutomationClient as U

    uia = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
    buttons = uia.ElementFromHandle(hwnd).FindAll(
        U.TreeScope_Descendants, uia.CreatePropertyCondition(U.UIA_ControlTypePropertyId, U.UIA_ButtonControlTypeId)
    )
    want = name.lower()
    return any((buttons.GetElement(i).CurrentName or "").strip().lower() == want for i in range(buttons.Length))


REUSED = "the window already open"


def bring_forward(hwnd):
    """Put a window in front. Windows may refuse a background app; restoring the window
    from minimized is allowed, so that is the second try."""
    import time

    import win32con
    import win32gui

    from freefall.act.focus import WinFrontApp

    if WinFrontApp()._raise(hwnd):
        return True
    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    time.sleep(0.25)
    return win32gui.GetForegroundWindow() == hwnd


def open_browser(app, instructions):
    """Open the browser in the profile the user's instructions name: its window if one is
    open, else a new one, never the profile picker. None when no single profile is named."""
    exe = BROWSERS[app][0]
    wanted = wanted_profile(app, instructions)
    path = program(exe)
    if not wanted or not path:
        return None
    directory, name = wanted
    try:
        for hwnd in browser_windows(exe):
            if shows_profile(hwnd, name) and bring_forward(hwnd):
                return f"{app.title()} ({name}, {REUSED})"
    except Exception:  # no UI Automation, or the window closed meanwhile: open a new one
        pass
    # The folder name comes from the browser's own profile list, never from a planner line.
    subprocess.Popen([path, f"--profile-directory={directory}"], creationflags=subprocess.CREATE_NO_WINDOW)
    return f"{app.title()} ({name})"


def resolves(name):
    """True when `open_name` has something to open for `name`: a link, a folder or a Start app."""
    text = name.strip()
    if _LINK.match(text) or instant_link(text) or folder(text):
        return True
    load()
    return find_app(text) is not None


def open_name(name, instructions=""):
    """Open `name`. Returns what was opened; raises ValueError with a line the planner can act on.
    `instructions`: the user's standing instructions, read for which browser profile to use."""
    text = name.strip()
    link = text if _LINK.match(text) else instant_link(text)
    if link:
        if error := link_error(link):
            raise ValueError(error)
        os.startfile(link)
        return link
    if path := folder(text):
        os.startfile(path)
        return path.name
    load()
    hit = find_app(text)
    if not hit:
        raise ValueError(f'no app named "{text}" in Start; press win, type its name and press return instead')
    if hit[0] in BROWSERS and (opened := open_browser(hit[0], instructions)):
        return opened
    subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + hit[1]], creationflags=subprocess.CREATE_NO_WINDOW)
    return hit[0].title()
