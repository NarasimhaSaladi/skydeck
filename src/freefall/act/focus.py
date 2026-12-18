import time
from typing import Callable, Protocol

REFOCUS_TIMEOUT_S = 1.0
REFOCUS_POLL_S = 0.05


class FrontApp(Protocol):
    def front_pid(self) -> int | None:
        """The frontmost app's process id, None if it cannot be read."""

    def activate(self, pid: int) -> bool:
        """Ask for the app with this pid to come to the front."""

    def open_app(self, pid: int) -> bool:
        """Fallback: open the app with this pid by its bundle id."""

    def bundle_id(self, pid: int) -> str | None:
        """The app's bundle id, None if it cannot be read."""

    def app_name(self, pid: int) -> str | None:
        """The app's display name, None if it cannot be read."""


def bring_to_front(
    front: FrontApp,
    pid: int,
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Bring `pid` to the front and wait until it is frontmost. Returns how it
    got there ("already", "activate", "open") only once the frontmost app has
    been read back as `pid`; None if it never was (activation declined or not
    obeyed, and the `open -b` fallback did not bring it either)."""
    if front.front_pid() == pid:
        return "already"

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_pid() == pid:
                return True
        return False

    if front.activate(pid) and read_back():
        return "activate"
    if front.open_app(pid) and read_back():
        return "open"
    return None


class WinFrontApp:
    """The foreground window's process on Windows (GetForegroundWindow).

    Remember the last foreground window per process so keyboard input can
    return to the target after the confirmation dialog closes."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ct, self._wt = ctypes, wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self._user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self._user32.IsWindow.argtypes = [wintypes.HWND]
        self._user32.IsIconic.argtypes = [wintypes.HWND]
        self._user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self._user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        self._user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        k = self._kernel32
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.GetCurrentThreadId.restype = wintypes.DWORD
        self._windows: dict[int, int] = {}  # pid -> its last foreground window

    def _pid_of(self, hwnd: int) -> int | None:
        pid = self._wt.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return int(pid.value) or None

    def _front_window(self) -> int | None:
        hwnd = self._user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None

    def front_pid(self) -> int | None:
        hwnd = self._front_window()
        if hwnd is None:
            return None
        pid = self._pid_of(hwnd)
        if pid is not None:
            self._windows[pid] = hwnd
        return pid

    def _raise(self, hwnd: int) -> bool:
        """SetForegroundWindow, with the input of the thread in front
        attached so Windows lets a background process change it."""
        u = self._user32
        if not u.IsWindow(hwnd):
            return False
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        front = self._front_window()
        ours = self._kernel32.GetCurrentThreadId()
        theirs = u.GetWindowThreadProcessId(front, None) if front else 0
        attached = bool(theirs and theirs != ours and u.AttachThreadInput(ours, theirs, True))
        try:
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(ours, theirs, False)
        return self._front_window() == hwnd

    def activate(self, pid: int) -> bool:
        hwnd = self._windows.get(pid)
        return hwnd is not None and self._pid_of(hwnd) == pid and self._raise(hwnd)

    def open_app(self, pid: int) -> bool:
        return False  # no second way to bring an app forward here

    def bundle_id(self, pid: int) -> str | None:
        """The executable's file name, lowercase (`chrome.exe`)."""
        ct, wt = self._ct, self._wt
        handle = self._kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            buf = ct.create_unicode_buffer(1024)
            size = wt.DWORD(len(buf))
            if not self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ct.byref(size)):
                return None
            return buf.value.rsplit("\\", 1)[-1].lower() or None
        finally:
            self._kernel32.CloseHandle(handle)

    def app_name(self, pid: int) -> str | None:
        hwnd = self._windows.get(pid)
        if hwnd is None:
            return self.bundle_id(pid)
        buf = self._ct.create_unicode_buffer(256)
        self._user32.GetWindowTextW(hwnd, buf, 256)
        name = "".join(ch for ch in buf.value if ch.isprintable())[:60].strip()
        return name or self.bundle_id(pid)
