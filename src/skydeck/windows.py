import ctypes
import win32con as wc
import win32gui
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from freefall.ui.render import premultiplied_bgra
from freefall.ui.win_layered import LayeredWindow


def exclude(hwnd):
    return bool(ctypes.windll.user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), 0x11))


class StopBar:
    """Keep Stop accessible without activating a window over the target app."""

    def __init__(self, stop, mode):
        self.stop = stop
        self.hwnd = win32gui.CreateWindowEx(
            wc.WS_EX_TOPMOST | wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE,
            "BUTTON",
            f"{mode}    /    Stop",
            wc.WS_POPUP | wc.BS_PUSHBUTTON,
            ctypes.windll.user32.GetSystemMetrics(0) - 182,
            14,
            164,
            36,
            0,
            0,
            0,
            None,
        )
        self.original = win32gui.SetWindowLong(self.hwnd, wc.GWL_WNDPROC, self.proc)
        if not exclude(self.hwnd):
            self.close()
            raise RuntimeError("Cannot exclude the Stop bar from screen capture.")
        win32gui.ShowWindow(self.hwnd, wc.SW_SHOWNOACTIVATE)

    def proc(self, hwnd, msg, wparam, lparam):
        if msg == wc.WM_LBUTTONDOWN:
            self.stop()
            return 0
        if msg == wc.WM_MOUSEACTIVATE:
            return wc.MA_NOACTIVATE
        return win32gui.CallWindowProc(self.original, hwnd, msg, wparam, lparam)

    def close(self):
        win32gui.DestroyWindow(self.hwnd)


def shortcut(send):
    user = ctypes.windll.user32
    # Ctrl + Shift + Space, without auto-repeat.
    if not user.RegisterHotKey(None, 1, 0x4006, 0x20):
        send("shortcut_error", None)
        return
    try:
        msg = wintypes.MSG()
        while user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:
                send("shortcut", None)
    finally:
        user.UnregisterHotKey(None, 1)


def marker(root, x, y):
    image = Image.new("RGBA", (72, 72))
    pen = ImageDraw.Draw(image)
    pen.ellipse((4, 4, 67, 67), outline="#111827", width=8)
    pen.ellipse((6, 6, 65, 65), outline="#56efd0", width=4)
    window = LayeredWindow("Skydeck target")
    window.show(premultiplied_bgra(image), 72, 72, x - 36, y - 36)
    root.after(3500, window.close)


def save_crop(image, start, end, folder=None):
    x1, x2 = sorted((start[0], end[0]))
    y1, y2 = sorted((start[1], end[1]))
    box = max(0, x1), max(0, y1), min(image.width, x2), min(image.height, y2)
    if box[2] <= box[0] or box[3] <= box[1]:
        raise ValueError("Drag to select an area.")
    folder = folder or Path.home() / "Pictures" / "Skydeck"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"Snip-{datetime.now():%Y%m%d-%H%M%S-%f}.png"
    with path.open("xb") as file:
        image.crop(box).save(file, "PNG")
    return path
