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


def open_name(name):
    """Open `name`. Returns what was opened; raises ValueError with a line the planner can act on."""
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
    subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + hit[1]], creationflags=subprocess.CREATE_NO_WINDOW)
    return hit[0].title()
