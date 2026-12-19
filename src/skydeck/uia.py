"""Accessibility element tables on Windows, read with UI Automation.

The planner gets the app's controls as `#N button "Save" @x,y` next to the
screenshot and can write `press #12` or `type #7 "text"` instead of guessing
pixels (freefall.elements). This reads the table for the window the user sees
(the top window that is not Skydeck), in one cached cross-process call, and
acts on an element after checking that it is still the same control.

Privacy, as Freefall's Windows client: only the target window's process, only
elements on screen, values only for plain text fields, never a password field.
All COM work runs on one MTA worker thread; comtypes is imported there.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ctypes
import os
import queue
import sys
import threading
import time
from ctypes import wintypes

from freefall.elements import ElementStore, parse_table

ROLES = {
    50000: "button",
    50031: "button",
    50004: "field",
    50030: "document",
    50005: "link",
    50019: "tab",
    50011: "menuitem",
    50029: "cell",
    50007: "row",
    50024: "row",
    50002: "checkbox",
    50013: "radio",
    50003: "combobox",
    50015: "slider",
    50016: "slider",
    50020: "text",
    50006: "image",
    50032: "window",
}
ACTIONABLE = {"button", "field", "link", "tab", "menuitem", "cell", "row", "checkbox", "radio", "combobox", "slider"}
VALUE_ROLES = {"field", "combobox"}

# UIA property ids
BOUNDS, PID, CONTROL_TYPE, NAME, ENABLED, AUTOMATION_ID, CLASS_NAME, HELP, PASSWORD = (
    30001, 30002, 30003, 30005, 30010, 30011, 30012, 30013, 30019,
)  # fmt: skip
OFFSCREEN, VALUE, VALUE_READONLY = 30022, 30045, 30046
HAS_INVOKE, HAS_EXPAND, HAS_SELECT, HAS_TOGGLE, HAS_VALUE, HAS_LEGACY = 30031, 30028, 30036, 30041, 30043, 30090
CACHED = (BOUNDS, PID, CONTROL_TYPE, NAME, ENABLED, AUTOMATION_ID, CLASS_NAME, HELP, PASSWORD,
          VALUE, VALUE_READONLY, HAS_INVOKE, HAS_EXPAND, HAS_SELECT, HAS_TOGGLE, HAS_VALUE, HAS_LEGACY)  # fmt: skip
# UIA pattern ids
INVOKE, VALUE_PATTERN, EXPAND, SELECT, TOGGLE, LEGACY = 10000, 10002, 10005, 10010, 10015, 10018

TREE_DESCENDANTS = 4
MAX_SCAN = 1500  # elements looked at per read; a huge web page is cut, not waited on
LAYERS = {"#32768": "menu", "#32770": "dialog"}

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetTopWindow.argtypes = [wintypes.HWND]
_user32.GetTopWindow.restype = wintypes.HWND
_user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetWindow.restype = wintypes.HWND
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetForegroundWindow.restype = wintypes.HWND
_dwm = ctypes.WinDLL("dwmapi")


def _pid(hwnd):
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _class(hwnd):
    buf = ctypes.create_unicode_buffer(64)
    _user32.GetClassNameW(hwnd, buf, 64)
    return buf.value


def _cloaked(hwnd):
    out = ctypes.c_int(0)
    _dwm.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(out), ctypes.sizeof(out))  # DWMWA_CLOAKED
    return bool(out.value)


def _shown(hwnd):
    r = wintypes.RECT()
    if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd) or _cloaked(hwnd):
        return False
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.right - r.left > 1 and r.bottom - r.top > 1


def _child_pids(hwnd):
    """Processes that own child windows of `hwnd`: a UWP app's content lives in
    a CoreWindow of the app's process inside ApplicationFrameHost's frame."""
    pids = set()
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(lambda h, _: pids.add(_pid(h)) or True)
    _user32.EnumChildWindows(hwnd, proc, 0)
    return pids


def target_windows(own_pid=None):
    """The windows of the app the user sees, top first, and the processes
    whose elements count: the top visible window that is not ours, plus that
    process's menus and dialogs above it."""
    own = own_pid or os.getpid()
    hwnd = _user32.GetTopWindow(None)
    above = []
    while hwnd:
        if _shown(hwnd) and _pid(hwnd) != own:
            ex = _user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
            cls = _class(hwnd)
            if cls in LAYERS:
                above.append(hwnd)
            elif not ex & 0x80 and not ex & 0x20 and cls not in {"Shell_TrayWnd", "Progman", "WorkerW"}:
                pid = _pid(hwnd)  # not a tool window or click-through overlay: the app
                pids = {pid} | (_child_pids(hwnd) - {own}) if cls == "ApplicationFrameWindow" else {pid}
                return [h for h in above if _pid(h) in pids] + [hwnd], pids
        hwnd = _user32.GetWindow(hwnd, 2)  # GW_HWNDNEXT
    return [], set()


class Worker:
    """One MTA thread that owns every UI Automation call."""

    def __init__(self):
        self.jobs = queue.SimpleQueue()
        self.uia = None
        self.mod = None
        threading.Thread(target=self._run, daemon=True, name="skydeck-uia").start()

    def _run(self):
        sys.coinit_flags = 0  # comtypes initializes COM multithreaded on import, on this thread
        import comtypes
        import comtypes.client

        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        self.mod = comtypes.client.GetModule("UIAutomationCore.dll")
        self.uia = comtypes.client.CreateObject(self.mod.CUIAutomation, interface=self.mod.IUIAutomation)
        while True:
            fn, fut = self.jobs.get()
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except BaseException as exc:
                    fut.set_exception(exc)

    def submit(self, fn):
        fut = concurrent.futures.Future()
        self.jobs.put((fn, fut))
        return fut


_worker = None


def worker():
    global _worker
    if _worker is None:
        _worker = Worker()
    return _worker


def _text(v):
    if not isinstance(v, str):
        return None
    v = " ".join("".join(ch for ch in v if ch.isprintable()).split())
    return v[:200] or None


class Snapshot:
    """One read: the payload for parse_table and the live elements by id."""

    def __init__(self, payload, handles, pid):
        self.payload, self.handles, self.pid = payload, handles, pid


def read(w, display, size, seq, table_id, own_pid=None):
    """Read the target app's elements into frame pixels. Runs on the worker."""
    hwnds, pids = target_windows(own_pid)
    W, H = size
    sx, sy = W / display.width_pt, H / display.height_pt
    uia = w.uia
    cr = uia.CreateCacheRequest()
    for p in CACHED:
        cr.AddProperty(p)
    cond = uia.CreateAndCondition(uia.ControlViewCondition, uia.CreatePropertyCondition(OFFSCREEN, False))
    rows = []
    for hwnd in hwnds:
        layer = LAYERS.get(_class(hwnd))
        try:
            root = uia.ElementFromHandle(hwnd)
            found = root.FindAllBuildCache(TREE_DESCENDANTS, cond, cr)
        except Exception:
            continue
        for i in range(min(found.Length, MAX_SCAN)):
            e = found.GetElement(i)
            try:
                if e.GetCachedPropertyValue(PID) not in pids or e.GetCachedPropertyValue(PASSWORD):
                    continue
                # BoundingRectangle reads as (left, top, width, height)
                left, top, bw, bh = e.GetCachedPropertyValue(BOUNDS) or (0, 0, 0, 0)
            except Exception:
                continue
            if bw <= 1 or bh <= 1:
                continue
            role = ROLES.get(e.GetCachedPropertyValue(CONTROL_TYPE), "group")
            name = _text(e.GetCachedPropertyValue(NAME))
            ident = _text(e.GetCachedPropertyValue(AUTOMATION_ID))
            if role == "window" or (role not in ACTIONABLE and not name):
                continue
            if role == "group" and not (e.GetCachedPropertyValue(HAS_INVOKE) or e.GetCachedPropertyValue(HAS_TOGGLE)):
                continue
            el = {
                "role": role,
                "x": round((left - display.x) * sx),
                "y": round((top - display.y) * sy),
                "w": max(1, round(bw * sx)),
                "h": max(1, round(bh * sy)),
            }
            if name:
                el["title"] = name
            if ident and not ident.isdigit():
                el["id"] = ident
            if help_text := _text(e.GetCachedPropertyValue(HELP)):
                el["help"] = help_text
            if role in VALUE_ROLES and (value := _text(e.GetCachedPropertyValue(VALUE))):
                el["value"] = value
            if not e.GetCachedPropertyValue(ENABLED):
                el["enabled"] = False
            if layer:
                el["layer"] = layer
            rank = (0 if layer else 1, 0 if role in ACTIONABLE and el.get("enabled", True) else 1)
            rows.append((rank, len(rows), el, e))
    rows.sort(key=lambda r: (r[0], r[1]))
    elements, handles = [], {}
    for n, (_, _, el, e) in enumerate(rows[:300], 1):
        elements.append({"n": n, **el})
        handles[n] = e
    payload = {"table": table_id, "frame_seq": seq, "frame": [W, H], "elements": elements}
    return Snapshot(payload, handles, pids)


class UiaStore(ElementStore):
    """An ElementStore that reads the table on demand, once per frame, when
    the brain asks for the one matching that frame."""

    def __init__(self, display, read_timeout=1.2, own_pid=None):
        super().__init__()
        self.display = display
        self.read_timeout = read_timeout
        self.own_pid = own_pid
        self.handles = {}  # table id -> {n: live element}
        self.count = 0
        self.last_ms = None

    async def call(self, fn, timeout=None):
        return await asyncio.wait_for(asyncio.wrap_future(worker().submit(fn)), timeout or self.read_timeout)

    async def wait_for(self, seq, width, height, timeout=0.3):
        t = self.latest
        if t is not None and t.frame_seq >= seq and t.fits(width, height):
            return t
        self.count += 1
        table_id, w, t0 = f"uia{self.count}", worker(), time.monotonic()
        try:
            snap = await self.call(lambda: read(w, self.display, (width, height), seq, table_id, self.own_pid))
            table = parse_table(snap.payload)
        except Exception:  # slow app, UIA error: this turn plans on pixels
            return None
        self.last_ms = round((time.monotonic() - t0) * 1000)
        self.handles = {table.table: snap.handles}
        self.put(table)
        return self.for_frame(width, height)

    def handle(self, cmd):
        return self.handles.get(cmd.args.get("table"), {}).get(cmd.args.get("el"))


def locate(store, cmd):
    """The element's centre in screen pixels now, after checking it is still
    the control the table listed: same role and name, within 8 screen pixels.
    Raises LookupError("stale_target: ...") otherwise. Runs on the worker."""
    n, el = cmd.args.get("el"), cmd.args["element"]
    e = store.handle(cmd)
    if e is None:
        raise LookupError(f"stale_target: #{n} is from an older list; use this turn's list")
    try:
        r = e.CurrentBoundingRectangle
        role, name = ROLES.get(e.CurrentControlType, "group"), _text(e.CurrentName)
    except Exception:
        raise LookupError(f"stale_target: #{n} is gone") from None
    d = store.display
    t = store.latest
    sx, sy = (d.width_pt / t.width, d.height_pt / t.height) if t else (1, 1)
    cx, cy = (r.left + r.right) / 2, (r.top + r.bottom) / 2
    was = (d.x + (el["x"] + el["w"] / 2) * sx, d.y + (el["y"] + el["h"] / 2) * sy)
    if role != el["role"] or name != el.get("title") or abs(cx - was[0]) > 8 or abs(cy - was[1]) > 8:
        raise LookupError(f"stale_target: #{n} changed since the list was read")
    return cx, cy


def act(store, cmd):
    """Type into or focus the element through UI Automation. Returns how it
    was done, or None when the element has no pattern for it (the caller
    clicks it and types with the keyboard). Runs on the worker."""
    e = store.handle(cmd)
    if e is None:
        return None
    if cmd.verb == "el_focus":
        e.SetFocus()
        return "focus"
    if cmd.verb == "el_type":
        if e.CurrentIsPassword:
            raise ValueError("secure text fields are never typed by element")
        if e.GetCachedPropertyValue(HAS_VALUE) and not e.GetCachedPropertyValue(VALUE_READONLY):
            p = e.GetCurrentPattern(VALUE_PATTERN).QueryInterface(worker().mod.IUIAutomationValuePattern)
            e.SetFocus()
            p.SetValue((p.CurrentValue or "") + cmd.args["text"])
            return "value"
    return None
