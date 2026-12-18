# Skydeck for Windows

Windows 11 x64 desktop command bar for the private Spark pipeline. No Mac client, browser server, Gemini key or sibling Freefall checkout required.

```powershell
cd "$HOME\dev\skydeck"
$env:SKYDECK_SPARK_URL = "http://<your-spark-ip>:8001/v1"
.\Skydeck.ps1
```

On a new machine, install `uv` and Python 3.12 with Tcl/Tk, then run `.\Setup.ps1` first. For a console-free launch use `.\.venv\Scripts\skydeck.exe`. The GPU extra targets NVIDIA; Whisper falls back to CPU if CUDA cannot start. The first speech request may download the model if not cached.

## Try it

1. Connect Tailscale. Close sensitive windows and put a harmless test window on the primary display.
2. Press **Ctrl+Shift+Space** to bring back the bar. Type or choose **Speak** and pause after one sentence. Check the editable transcript before Run. There is no always-on mic.
3. **Practice** previews a single planner turn, never injecting input. **Guide** explains and can mark controls. **Find** takes a target like `the Save button` directly to Deixis without clicking. Marks last 3.5 seconds.
4. **Live** requires approval each run and returns to Practice afterward. Check the target window before starting. Mouse or keyboard takeover interrupts actions. Answer an action prompt with **Y** or **N**; timeout denies. Press **Esc twice** during Live, use **Stop**, or press the global shortcut again to cancel. Do not run elevated.
5. For an actual screenshot, choose **Snip locally** and drag a rectangle. Esc cancels. This separate action writes a PNG to `~\Pictures\Skydeck` without a model call. A planner description is not a saved image.

## Data and behavior

Run sends the task and primary-screen images to your configured Spark over the private tailnet, including in Practice. Use only a trusted endpoint. To save the URL locally, put just the base URL in `.env.spark` in the project root (ignored by Git). `SKYDECK_SPARK_URL` takes precedence. This is not offline or sandboxed. Find sends only the target and screenshot. Local microphone audio is processed by energy VAD and faster-whisper large-v3-turbo. Cached weights use `~\.freefall\models` (or `FREEFALL_MODELS_DIR`). The only shared coordination file is Freefall's per-user acting lock. Requests use separate in-memory task stores. Activity shows the last 30 results, not a conversation or disk log.

Qwen3.8-Flash-Next streams commands. For `point "Click ..."` Deixis-4B locates the named target and the resulting click passes through the normal safety gate. A missing target or detected screen change cancels it. Qwen can also emit ordinary coordinates. Sage-Decision handles risk and Live completion checks. Neither localization nor completion checks are infallible. Watch Live runs; never assume a change on screen proves success.

## Design sources

- [Freefall](https://github.com/walidboulanouar/freefall/tree/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a): MIT-licensed engine and test subset under `src\freefall` and `tests`, including local Windows changes. Original notice in `LICENSE`. Keep streaming, change-gated capture, Windows input hooks, UI Automation focus checks, cursor overlay and gate. Omit Swift, macOS capture/input implementations, installers, MCP and multi-provider services.
- [OpenSky screens](https://github.com/saadkamal/opensky/blob/main/design/SCREENS.md): compact bar, practice before action, explicit sharing and confirmation. Keep speech local and require transcript review rather than continuously streaming.
- [openSkydive](https://github.com/ThinkFlowLab/openSkydive): shortcut, voice/text entry and visible progress. Use Tk and Win32 rather than adding a second webview/Rust build.
- [Microsoft UFO](https://github.com/microsoft/UFO/blob/main/ufo/README.md): combine native Windows signals with vision. Skydeck reads focused-control metadata, not a full accessibility tree or multi-agent system.

Run offline tests with `.\.venv\Scripts\python -m pytest -q`. They use fake providers and simulated input.
