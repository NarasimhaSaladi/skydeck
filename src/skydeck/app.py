"""Windows command bar. Tk owns the UI; a worker owns each asyncio session."""

import asyncio
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox

from PIL import ImageGrab, ImageTk

from freefall._win32 import ensure_dpi_aware
from freefall.safety import KillSwitch
from freefall.ui.overlay import Overlay, humanize

from . import engine, windows

BG, PANEL, EDGE = "#111624", "#1c2436", "#303d54"
INK, MUTED, MINT, CORAL = "#f3f6ff", "#afbed8", "#69efd1", "#ff967f"
HINTS = {
    "Practice": "Preview steps without clicking or typing.",
    "Guide": "Ask how to do something. You stay in control.",
    "Find": "Name a visible control. Deixis marks it without clicking.",
    "Live": "Real clicks and typing. Press Esc twice to stop.",
}


def button(parent, text, action, color=INK, bg=PANEL):
    return tk.Button(
        parent,
        text=text,
        command=action,
        bg=bg,
        fg=color,
        font=("Segoe UI", 10, "bold"),
        activebackground=EDGE,
        activeforeground=INK,
        relief="flat",
        bd=0,
        padx=13,
        pady=6,
        cursor="hand2",
        highlightthickness=0,
    )


class Deck:
    def __init__(self, root, hotkey=True):
        self.root = root
        root.title("Skydeck")
        root.configure(bg=BG)
        root.resizable(False, False)
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.events = queue.SimpleQueue()
        self.busy = self.closing = False
        self.job = self.overlay = self.snip = self.bar = None
        self.history = []
        self.text = tk.StringVar()
        self.status = tk.StringVar(value="Ready")
        self.hint = tk.StringVar()
        self.help = tk.StringVar(value="Ctrl + Shift + Space   /   Show or stop")
        self.detail = tk.StringVar(value="Primary screen and task go to Spark on Run. Audio stays here.")

        def row():
            f = tk.Frame(root, bg=BG)
            f.pack(fill="x", padx=18, pady=6)
            return f

        head = row()
        logo = tk.Canvas(head, width=32, height=32, bg=BG, highlightthickness=0)
        logo.pack(side="left")
        logo.create_polygon(2, 16, 29, 3, 18, 30, 14, 19, fill=MINT)
        logo.create_line(14, 19, 23, 10, fill=BG, width=2)
        tk.Label(head, text=" Skydeck", font=("Segoe UI", 15, "bold"), bg=BG, fg=INK).pack(side="left")
        tk.Label(head, textvariable=self.status, bg=BG, fg=MINT, font=("Segoe UI", 10)).pack(side="right")
        modes = row()
        self.tabs = {}
        for name in engine.MODES:
            tab = button(modes, name, lambda m=name: self.select(m))
            tab.pack(side="left", padx=(0, 4))
            self.tabs[name] = tab
        self.clip = button(modes, "Snip locally", self.capture, MINT)
        self.clip.pack(side="right")
        tk.Label(root, textvariable=self.hint, bg=BG, fg=MUTED, font=("Segoe UI", 10)).pack(anchor="w", padx=18)
        composer = row()
        self.entry = tk.Entry(
            composer,
            textvariable=self.text,
            bg=PANEL,
            fg=INK,
            insertbackground=MINT,
            font=("Segoe UI", 13),
            width=36,
            relief="flat",
            highlightthickness=1,
            highlightbackground=EDGE,
            highlightcolor=MINT,
            disabledbackground=PANEL,
        )
        self.entry.pack(side="left", ipady=8, expand=True, fill="x")
        self.entry.bind("<Return>", lambda _: self.submit())
        self.mic = button(composer, "Speak", self.speak)
        self.mic.pack(side="left", padx=6, fill="y")
        self.go = button(composer, "Run", self.submit, BG, MINT)
        self.go.pack(side="left", fill="y")
        self.select("Practice")
        tk.Label(root, textvariable=self.detail, font=("Segoe UI", 9), fg=MUTED, bg=BG).pack(anchor="w", padx=18)
        self.feed = tk.Text(
            root,
            height=6,
            width=62,
            wrap="word",
            state="disabled",
            relief="flat",
            bg=PANEL,
            fg=INK,
            font=("Segoe UI", 10),
            padx=12,
            pady=8,
            spacing3=3,
        )
        self.feed.tag_configure("label", foreground=MINT, font=("Segoe UI", 9, "bold"))
        self.feed.tag_configure("error", foreground=CORAL)
        foot = row()
        tk.Label(foot, textvariable=self.help, fg=MUTED, bg=BG, font=("Segoe UI", 9)).pack(side="left")
        self.log = button(foot, "Activity", self.toggle, MUTED, BG)
        self.log.pack(side="right")
        button(foot, "Hide", self.hide, MUTED, BG).pack(side="right")
        self.foot = foot
        root.bind("<Escape>", lambda _: self.hide())
        root.update_idletasks()
        root.geometry(f"+{max(0, (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2)}+38")
        self.entry.focus_set()
        if hotkey:
            threading.Thread(target=windows.shortcut, args=(self.send,), daemon=True).start()
        root.after(30, self.poll)

    def select(self, mode):
        if self.busy:
            return
        self.mode = mode
        self.hint.set(HINTS[mode])
        accent = CORAL if mode == "Live" else MINT
        for name, tab in self.tabs.items():
            tab.config(bg=accent if mode == name else PANEL, fg=BG if mode == name else MUTED)
        self.go.config(bg=accent, text="Run live" if mode == "Live" else "Run")

    def toggle(self):
        if self.feed.winfo_manager():
            self.feed.pack_forget()
        else:
            self.feed.pack(before=self.foot, fill="x", padx=18, pady=6)

    def note(self, title, text, error=False):
        self.history.append((title, text, error))
        self.history = self.history[-30:]
        self.feed.config(state="normal")
        self.feed.delete("1.0", "end")
        for heading, body, failed in reversed(self.history):
            self.feed.insert("end", heading + "\n", "label")
            self.feed.insert("end", body + "\n\n", "error" if failed else "")
        self.feed.config(state="disabled")
        self.feed.yview_moveto(0)

    def send(self, kind, value):
        self.events.put((kind, value))

    def hide(self):
        if self.busy:
            self.stop()
        else:
            self.root.iconify()

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.entry.focus_force()

    def close(self):
        if self.busy:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()

    def stop(self):
        self.kill.trigger("Stopped by user")
        if self.job and not self.job.done():
            try:
                self.job.get_loop().call_soon_threadsafe(self.job.cancel)
            except RuntimeError:
                pass  # the worker has already closed its event loop
        self.status.set("Stopping")

    def speak(self):
        if not self.busy:
            self.start(True)

    def submit(self):
        if self.busy:
            self.stop()
            return
        if not self.text.get().strip():
            self.status.set("Type a task or press Speak")
            return
        if self.mode == "Live" and not messagebox.askyesno(
            "Allow desktop control?",
            "Skydeck can click and type on your primary display.\nPress Esc twice to stop.\n\n" + self.text.get(),
            default="no",
            parent=self.root,
        ):
            return
        self.start(False)

    def start(self, voice):
        self.busy = True
        self.kill = KillSwitch()
        self.started = time.monotonic()
        self.voice = voice
        self.request = self.text.get().strip()
        self.steps = []
        for w in [self.entry, self.mic, self.clip, *self.tabs.values()]:
            w.config(state="disabled")
        self.go.config(text="Stop", bg=CORAL)
        self.status.set("Starting")
        if not voice:
            self.root.withdraw()
            try:
                self.bar = windows.StopBar(self.stop, self.mode)
            except Exception as exc:
                self.finish(str(exc), True)
                return
        threading.Thread(target=self.worker, daemon=False).start()

    async def approve(self, cmd, verdict):
        loop = asyncio.get_running_loop()
        choice = loop.create_future()
        self.send("confirm", (choice, f"{cmd.raw}\n\n{verdict.reason}"))
        try:
            return await asyncio.wait_for(choice, 60) and not self.kill.stopped
        except TimeoutError:
            return False

    async def perform(self):
        self.job = asyncio.current_task()
        if self.kill.stopped:
            raise asyncio.CancelledError
        if self.voice:
            return await engine.dictate(lambda state: self.send("status", state))
        await asyncio.sleep(0.22)  # allow DWM to remove the bar before capturing
        if self.mode != "Find":
            self.overlay = Overlay()
            if self.overlay.error or not self.overlay.excluded_from_capture:
                raise RuntimeError(self.overlay.error or "Windows cannot exclude the overlay from capture.")
        return await engine.run(
            self.request,
            self.mode,
            self.kill,
            self.report,
            self.approve,
            lambda x, y: self.send("mark", (x, y)),
        )

    def report(self, line):
        if self.overlay:
            self.overlay.line(line)
        if line.startswith("cmd "):
            action = line.split(None, 2)[-1]
            verb = action.split()[0]
            if verb not in {"answer", "say", "done", "note"}:
                self.steps.append("Type" if verb == "type" else humanize(action))
        if line.startswith("  point ->"):
            self.steps.append("Deixis: " + line.split("->", 1)[1].strip())

    def worker(self):
        try:
            result = asyncio.run(self.perform())
            error = self.kill.stopped
            if error:
                result = self.kill.reason or "Stopped"
        except (Exception, asyncio.CancelledError) as exc:
            result = self.kill.reason or str(exc) or type(exc).__name__
            error = True
        finally:
            if self.overlay:
                self.overlay.close()
                self.overlay = None
        self.send("finish", (result, error))

    def finish(self, result, error):
        self.busy = False
        self.job = None
        if self.bar:
            self.bar.close()
            self.bar = None
        if self.closing:
            self.root.destroy()
            return
        for w in [self.entry, self.mic, self.clip, *self.tabs.values()]:
            w.config(state="normal")
        elapsed = time.monotonic() - self.started
        self.status.set(f"{'Stopped' if error else 'Ready'}  /  {elapsed:.1f}s")
        if self.voice and not error:
            self.text.set(result)
            self.status.set("Review transcript, then Run")
        else:
            steps = "  >  ".join(self.steps)
            self.note(self.mode + "  /  " + self.request, result + ("\n" + steps if steps else ""), error)
            if not self.feed.winfo_manager():
                self.toggle()
            if not error:
                self.text.set("")
        self.select("Practice" if self.mode == "Live" and not self.voice else self.mode)
        self.show()

    def poll(self):
        while not self.events.empty():
            kind, value = self.events.get()
            if kind == "shortcut_error":
                self.help.set("Shortcut busy  /  Esc twice stops Live")
            elif kind == "shortcut" and not self.snip:
                self.stop() if self.busy else self.show()
            elif kind == "status":
                self.status.set(value)
            elif kind == "confirm":
                future, message = value
                if not future.done():
                    self.prompt(future, message)
            elif kind == "mark":
                windows.marker(self.root, *value)
            elif kind == "finish":
                self.finish(*value)
                if self.closing:
                    return
        self.root.after(30, self.poll)

    def prompt(self, future, message):
        prompt = tk.Toplevel(self.root)
        prompt.title("Skydeck / Review action")
        prompt.attributes("-topmost", True)
        prompt.configure(bg=BG)
        tk.Label(prompt, text=message, bg=BG, fg=INK, wraplength=460, padx=25, pady=20).pack()
        tk.Label(prompt, text="Y  /  Allow once      N  /  Deny", bg=BG, fg=MINT, pady=15).pack()

        def answer(ok):
            prompt.destroy()
            if not future.done():
                future.get_loop().call_soon_threadsafe(lambda: None if future.done() else future.set_result(ok))

        def expire():
            if future.done():
                prompt.destroy()
            else:
                prompt.after(100, expire)

        prompt.bind("<Key-y>", lambda _: answer(True))
        prompt.bind("<Key-n>", lambda _: answer(False))
        prompt.protocol("WM_DELETE_WINDOW", lambda: answer(False))
        prompt.update_idletasks()
        if not windows.exclude(int(prompt.wm_frame(), 0)):
            answer(False)
            return
        prompt.focus_force()
        expire()

    def capture(self):
        if self.busy or self.snip:
            return
        self.snip = True
        self.root.withdraw()
        self.root.after(220, self.region)

    def region(self):
        try:
            image = ImageGrab.grab()
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:
            self.snip = None
            self.show()
            self.status.set(str(exc))
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry(f"{image.width}x{image.height}+0+0")
        canvas = tk.Canvas(win, highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        canvas.photo = photo
        canvas.create_image(0, 0, anchor="nw", image=photo)
        rect = canvas.create_rectangle(0, 0, 0, 0, outline=MINT, width=3)
        start = []

        def done(event=None):
            win.destroy()
            self.snip = None
            self.show()
            if event and start:
                try:
                    path = windows.save_crop(image, start, (event.x, event.y))
                    self.note("Saved locally", str(path))
                except (ValueError, OSError) as exc:
                    self.note("Snip failed", str(exc), True)
                if not self.feed.winfo_manager():
                    self.toggle()

        def begin(event):
            start[:] = [event.x, event.y]

        canvas.bind("<ButtonPress-1>", begin)
        canvas.bind("<B1-Motion>", lambda e: start and canvas.coords(rect, *start, e.x, e.y))
        canvas.bind("<ButtonRelease-1>", done)
        win.bind("<Escape>", lambda _: done())
        win.protocol("WM_DELETE_WINDOW", done)
        win.focus_force()


def main():
    ensure_dpi_aware()
    root = tk.Tk()
    Deck(root)
    root.mainloop()


if __name__ == "__main__":
    main()
