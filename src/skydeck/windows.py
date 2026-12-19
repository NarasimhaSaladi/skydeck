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


def hwnd_of(window):
    """The top-level HWND of a Tk window."""
    return int(window.wm_frame(), 16)


def round_corners(hwnd):
    """Windows 11 rounded corners and shadow for a borderless window; a no-op on Windows 10."""
    try:
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), 33, ctypes.byref(ctypes.c_int(2)), ctypes.sizeof(ctypes.c_int)
        )
    except (OSError, AttributeError):
        pass


def clip_children(widget):
    """Stop a Tk widget used as a background image from painting over the widgets placed inside it."""
    hwnd = widget.winfo_id()
    style = win32gui.GetWindowLong(hwnd, wc.GWL_STYLE)
    win32gui.SetWindowLong(hwnd, wc.GWL_STYLE, style | wc.WS_CLIPCHILDREN)


def first_name():
    """The user's first name as Windows knows it ("Narasimha"), or "" for an account without one."""
    try:
        size, name = wintypes.DWORD(256), ctypes.create_unicode_buffer(256)
        if ctypes.windll.secur32.GetUserNameExW(3, name, ctypes.byref(size)):  # NameDisplay
            first = name.value.split()[0]
            return first.title() if first.isupper() else first
    except (OSError, IndexError, AttributeError):
        pass
    return ""


OWN = set()  # Skydeck's own clickable windows (bar, pill, confirmation), by top-level HWND


def pointer_on_own():
    """True when the pointer is over one of Skydeck's own windows: a click there answers
    Skydeck, it does not take the desktop over from it."""
    try:
        hwnd = win32gui.WindowFromPoint(win32gui.GetCursorPos())
        return ctypes.windll.user32.GetAncestor(wintypes.HWND(hwnd), 2) in OWN  # GA_ROOT
    except Exception:
        return False


def no_activate(hwnd):
    """Clicks reach the window, but it never takes focus from the app being driven."""
    style = win32gui.GetWindowLong(hwnd, wc.GWL_EXSTYLE)
    win32gui.SetWindowLong(hwnd, wc.GWL_EXSTYLE, style | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW)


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
    pen.ellipse((4, 4, 67, 67), outline="#15171c", width=8)
    pen.ellipse((6, 6, 65, 65), outline="#ff7246", width=4)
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
