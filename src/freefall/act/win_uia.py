"""The element with keyboard focus on Windows, from UI Automation (ctypes).

The CLI has no accessibility table on Windows, so the safety gate cannot name
what Space or Return would press and asks before every such line. This reads
IUIAutomation::GetFocusedElement right before a line runs (after the lines
before it), as an element dict in the roles the Windows client reports
(clients/windows/src/uia.rs): {role, title, id}. Values are never read.

Raw COM vtable calls: comtypes is not a dependency. Each thread that reads
initializes COM (multithreaded) and keeps its own IUIAutomation.
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
CLSCTX_INPROC_SERVER = 0x1
COINIT_MULTITHREADED = 0x0

# vtable slots (IUnknown is 0..2).
_RELEASE = 2
_GET_FOCUSED_ELEMENT = 8  # IUIAutomation
_CURRENT_PROCESS_ID = 20  # IUIAutomationElement get_Current*
_CURRENT_CONTROL_TYPE = 21
_CURRENT_NAME = 23
_CURRENT_AUTOMATION_ID = 29
_CURRENT_IS_PASSWORD = 35

# UIA_*ControlTypeId -> role, as the Windows client maps them.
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

MAX_NAME = 200


class _GUID(ctypes.Structure):
    _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]


_local = threading.local()


def _guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    return g


def _method(ptr: int, slot: int, *argtypes):
    vtbl = ctypes.cast(ctypes.c_void_p(ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(vtbl[slot])


def _release(ptr: int) -> None:
    vtbl = ctypes.cast(ctypes.c_void_p(ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[_RELEASE])(ptr)


def _automation() -> int:
    ptr = getattr(_local, "uia", None)
    if ptr:
        return ptr
    ole32 = ctypes.oledll.ole32
    try:
        ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    except OSError:
        pass  # already initialized on this thread (another mode is fine for an in-proc server)
    out = ctypes.c_void_p()
    clsid, iid = _guid(CLSID_CUIAUTOMATION), _guid(IID_IUIAUTOMATION)
    ole32.CoCreateInstance(ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER, ctypes.byref(iid), ctypes.byref(out))
    _local.uia = out.value
    return out.value


def _bstr(el: int, slot: int) -> str:
    out = ctypes.c_void_p()
    _method(el, slot, ctypes.POINTER(ctypes.c_void_p))(el, ctypes.byref(out))
    if not out.value:
        return ""
    try:
        return ctypes.wstring_at(out.value)
    finally:
        # SysFreeString returns nothing. Called through oledll, whatever is left in the
        # register is read as an HRESULT and raises, and the whole focus read fails.
        free = ctypes.windll.oleaut32.SysFreeString
        free.argtypes, free.restype = [ctypes.c_void_p], None
        free(out)


def _int(el: int, slot: int) -> int:
    out = ctypes.c_int()
    _method(el, slot, ctypes.POINTER(ctypes.c_int))(el, ctypes.byref(out))
    return out.value


def _clean(text: str) -> str:
    return "".join(ch for ch in text if ch.isprintable()).strip()[:MAX_NAME]


def focused_element() -> dict | None:
    """The focused element as {role, title?, id?, pid}, or None when it
    cannot be read (no focus, UIA error)."""
    try:
        uia = _automation()
        el = ctypes.c_void_p()
        _method(uia, _GET_FOCUSED_ELEMENT, ctypes.POINTER(ctypes.c_void_p))(uia, ctypes.byref(el))
        if not el.value:
            return None
        try:
            ptr = el.value
            out: dict = {"role": ROLES.get(_int(ptr, _CURRENT_CONTROL_TYPE), "group")}
            out["pid"] = _int(ptr, _CURRENT_PROCESS_ID)
            if name := _clean(_bstr(ptr, _CURRENT_NAME)):
                out["title"] = name
            if ident := _clean(_bstr(ptr, _CURRENT_AUTOMATION_ID)):
                out["id"] = ident
            if _int(ptr, _CURRENT_IS_PASSWORD):
                out["subrole"] = "secure"
            return out
        finally:
            _release(el.value)
    except Exception:
        return None
