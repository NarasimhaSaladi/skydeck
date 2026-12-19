<div align="center">

# Skydeck

**A Windows desktop agent you can ask to explain, point, preview, or act.**

Turn the microphone on and just say what you want, or type it. Decide how much control to hand over.

<img src="docs/skydeck.png" width="632" alt="Skydeck's floating command bar in Practice mode, with a timeline of two earlier requests and their timings">

[How it works](#how-it-works) · [Engineering decisions](#engineering-decisions) · [Quick start](#quick-start) · [Tests](#tests)

</div>

## One task, four levels of control

Imagine you're looking at an unfamiliar editor and want to save your work.

| Mode | What you ask | What happens |
| :--- | :--- | :--- |
| **Find** | “The Save button” | The companion flies to the control and rings it for 3.5 seconds. Your pointer does not move. |
| **Guide** | “How do I save this file?” | Skydeck explains the next step and can point to the control. You click. |
| **Practice** | “Click the Save button” | The planner proposes actions. The companion flies to the first target; a simulated input backend previews one turn. |
| **Live** | “Click the Save button” | After your approval, the pointer glides to the target, Skydeck clicks, and it checks the resulting screen. |

Skydeck starts in **Practice** and returns to it after a Live run, except while a spoken Live session is on (you allowed it when you turned the microphone on). Only Live can send mouse or keyboard input.

### Fast paths

| Request | What Skydeck does | Measured on the author's setup |
| :--- | :--- | :--- |
| “open chrome”, “scroll down”, “press ctrl+s”, “type hello” | Matches a small command grammar and skips the planner. The lines still pass the safety check and the mode. | 0.05–0.7 s in Practice, against about 4 s through the planner |
| “open calculator” in Live | Launches the app from the Start list in one step, with no Start-menu typing. Only apps Windows lists in Start, the user's folders and web links can be opened. | 2.6 s, including the safety check and waiting for the window |
| Any planned task | Connections stay open between requests, and the planner's prompt is sent ahead of time so the server has it cached. | Wait for the first word of a plan: 1.9 s to about 1.0 s |
| “open calculator and work out 7 times 6” in Live | The planner reads the app's controls by name through UI Automation (`#37 button "Equals"`) and writes `press #37` instead of guessing pixels. | 28.6 s and 3 turns, against 36.9 s and 6 turns with pixel clicks, which missed the keypad three times |
| “Open notepad and type hello world”, spoken | The words appear while you speak. Once a partial transcript is judged a complete request, the task starts before you finish, and the final words correct it. | Started 1.5 s before the clip ended. Each partial took about 0.43 s on CUDA, and each judgement about 0.4 s. |

These are single runs over Tailscale to a shared server, not a benchmark.

## How it works

Skydeck splits the work between a Windows client and a private inference server. Speech audio stays on the laptop. The server handles visual reasoning, target location, and risk assessment.

```mermaid
flowchart TD
    Voice["Speak · mic stays on"] --> Whisper["Local Whisper large-v3-turbo"]
    Whisper -->|Meant for Skydeck? Sage| Task["Spoken or typed task"]
    Task -->|Simple command| Instant["Instant grammar · no planner"]
    Instant --> Gate
    Task --> Context["Task + primary screen"]
    Context -->|Find| Deixis["Deixis-4B · locate a control"]
    Context -->|Guide, Practice, Live| Qwen["Qwen3.8-Flash-Next · plan"]
    Context -->|Controls by name| Qwen
    Qwen -->|Guide| Guide["Explain and mark"]
    Qwen -->|Named click| Deixis
    Deixis -->|Find| Mark["Show a ring"]
    Deixis -->|Click coordinates| Gate["Windows safety rules + Sage-Decision"]
    Qwen -->|Other actions| Gate
    Gate -->|Practice| Preview["Simulate input"]
    Gate -->|Allowed in Live| Win["Win32 mouse and keyboard"]
    Win --> Verify["Check updated screen · Sage, else Qwen first-token probability"]
    Verify -->|More work| Qwen

    classDef local fill:#172337,color:#eaf2ff,stroke:#8eaaca
    classDef model fill:#123831,color:#c8fff2,stroke:#50d7b8
    classDef live fill:#452722,color:#ffe1d9,stroke:#ff967f
    class Voice,Whisper,Task,Context,Guide,Mark,Preview,Instant local
    class Qwen,Deixis,Gate,Verify model
    class Win live
```

## Engineering decisions

**What if the screen changes while the model is thinking?** A click that was correct a second ago might now land on a different control. For a named click, Skydeck records the screen-change counter before asking Deixis for coordinates. It checks again after localization and before dispatch. If the target disappears or a change is detected, the run stops instead of typing into the wrong field. [Implementation](src/freefall/brain/loop.py) · [Regression test](tests/test_skydeck.py)

| Design choice | Why it matters |
| :--- | :--- |
| [Separate Find path](src/skydeck/engine.py) | A request to locate a button skips the planner and never constructs an input backend. |
| [Element tables from UI Automation](src/skydeck/uia.py) | Each turn lists the front app's enabled controls, plus its open menus and dialogs, with role, name, value and position. One cached UI Automation query per window takes about 50 ms. Before a Live `press #N`, Skydeck re-reads the control and refuses with `stale_target` if its role, name or position changed. Text goes in through the control's value when it has one. Password fields are never listed. Turn it off with Settings → Read app controls. |
| [Change-gated capture](src/freefall/capture/gate.py) | A small grayscale comparison filters nearly identical frames before JPEG encoding. Periodic refreshes keep the view current. |
| [Hands-free voice](src/freefall/audio/voice.py) | Freefall's voice pipeline: the microphone stays open, voice activity detection splits utterances, and Whisper (CUDA, CPU fallback) re-reads the words every 0.6 s while you speak. Sage judges each transcript's text: is it addressed to Skydeck (start at p ≥ 0.5), and, for a partial, is the request already complete (start early when both are ≥ 0.7)? Asides and phone calls are ignored. There is no wake word and no keyword list. Stop words (“stop”, “cancel”, “never mind”) always stop the task and are never judged. If the judge fails, nothing starts. A sentence cut off by a pause (“Can you open … calculator”) waits 6 s for its rest instead of starting on half. While a risky step waits for permission, what you say is judged as the answer: “yes”, “go ahead” or “haan kar do” allow it, “no” refuses it, anything else leaves it waiting. Speech during a Live task is judged once more: a correction or addition to that task (“no, type goodbye instead”) drops the rest of the step in progress and steers the task; a separate request waits its turn, in order. |
| [Follow-ups](src/skydeck/engine.py) | Like Freefall, the planner sees the last 6 requests in the same mode and how they ended, for 30 minutes, fenced as untrusted context. “Do that again” or “now close it” then has something to refer to. |
| [Session journal](src/skydeck/journal.py) | One JSON line per event in `%APPDATA%\Skydeck\logs\<date>.jsonl`: what the microphone heard and how it was judged, every request, every engine line and each result. Kept for 14 days. |
| [Custom instructions](src/skydeck/launcher.py) | A box in Settings for standing instructions in your own words. The planner reads them on every task (on Chrome's profile picker it then presses the profile you named instead of guessing). The launcher reads them too: if they name exactly one browser profile, “open chrome” raises that profile's open window, or starts it with that profile, and the picker never appears. A name that fits several profiles picks none. |
| [Gemini for comparison](src/skydeck/gemini.py) | **Settings → Models → Gemini** runs the same pipeline with Gemini as planner, judge and click model, so a failure can be pinned on the models or on the code. It uses Gemini's ordinary chat API for the planner and the click model, and Gemini's Decisions API (`gemini-decision-2`) for the judge: the counterpart of Sage, with typed questions in and calibrated probabilities out. A key that cannot use the Decisions API falls back to a chat call that writes JSON probabilities. Never the Live API. Free-tier keys have small or zero quotas on the larger models; the error then names the limit. The key is kept in Windows Credential Manager, not in a file. Speech recognition stays local either way. |
| [Floating pill](src/skydeck/app.py) | Like Freefall's companion pill, it stays on screen while the bar is hidden. It shows the mode, the live transcript, the current step, the elapsed time, **Stop** and the microphone. A finished task leaves its result there instead of reopening the bar. Click the pill or press the shortcut to open the bar with the full timeline. |
| [Windows input monitoring](src/freefall/act/interrupt_win.py) | Tagged input distinguishes the agent's events from yours. Live refuses to start if the monitor is unavailable. |
| [Instant commands](src/freefall/instant.py) and [Start-app launcher](src/skydeck/launcher.py) | One-step requests never wait for a model. `open "Name"` resolves against the Start app list, so a planner line cannot run an arbitrary program or path. |
| [Completion check with a fallback](src/skydeck/judge.py) | Sage judges whether the task is done. If its image path fails, Qwen answers the same yes-or-no question and Skydeck reads the probability of its first token, not a number the model wrote. The risk check never falls back. |
| [Companion flight and pointer glide](src/freefall/ui/overlay.py) | The companion flies to each target on an arc with a trail; in Live the real pointer follows the same curve. Every overlay window is excluded from screen capture, so the planner never sees it. |
| [Independent task state](src/skydeck/engine.py) | Each request gets a fresh in-memory task store, so unfinished work cannot silently become part of the next prompt. |

**Example from a Practice run:** On a generated 800 × 480 screen, the Save button occupied `(310, 180)` to `(490, 260)`. Qwen requested a named click, Deixis returned `(400, 218)` in screen pixels, and Sage allowed the simulated action. That was two pixels from the button's center. No input was sent. This is one integration example, not an accuracy benchmark.

## Quick start

**Requirements:** Windows 11 x64, Python 3.12 with Tcl/Tk, [uv](https://docs.astral.sh/uv/), and access to a compatible inference server. NVIDIA acceleration is optional.

> [!IMPORTANT]
> This repository contains the Windows client, not the model servers. A generic OpenAI-compatible endpoint alone is insufficient. The configured base URL must serve the APIs below.

| Endpoint | Required capability |
| :--- | :--- |
| `POST /v1/chat/completions` | Streaming vision requests for `qwen3.8-flash-next` and structured coordinates for `deixis-4b` |
| `POST /v1/decisions` | [Sage-Decision-1.5-4B adapter](src/freefall/decide/sage.py) for risk and completion checks |

```powershell
git clone https://github.com/NarasimhaSaladi/skydeck.git
cd skydeck
.\Setup.ps1

# Replace the placeholder with your trusted server's private address.
$env:SKYDECK_SPARK_URL = "http://<your-spark-ip>:8001/v1"
.\Skydeck.ps1
```

For a persistent setup, put just the base URL in `.env.spark` at the project root. Git ignores this file. The environment variable takes precedence. Launch without a console using `.\.venv\Scripts\skydeck.exe`.

### First run

1. Connect to your private network, such as Tailscale. Close sensitive windows and open a harmless test document on the primary display.
2. Type a command and select **Run**, or select the microphone to turn on hands-free listening and say what you want. No Run click is needed, and saying “stop” stops the task. Select the microphone again to turn listening off. Whisper loads when the app starts; the first launch may download its weights.
3. Try **Find** or **Practice** first. In Live, approve each typed run, or approve once when you turn the microphone on in Live. A risky step shows a pill with a countdown: choose **Allow** or **Cancel** (or press **Y** or **N**). No answer before the countdown ends denies the action.
4. A pill at the top of the screen shows what Skydeck hears and does: the live transcript, the current step, the elapsed time and **Stop**. It stays after the task with the result and never takes focus from the app being driven.

| Control | Action |
| :--- | :--- |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>Space</kbd> | Show the command bar or cancel the current request |
| <kbd>Esc</kbd> twice or **Stop** | Stop a Live run |
| **Snip** | Drag to save a PNG to `~\Pictures\Skydeck` without a model call |
| Gear icon | Settings: turns per task, time limit, pace, pointer speed, instant commands, planner thinking, confirmations and their countdown, result check, companion |

Settings are saved in `%APPDATA%\Skydeck\settings.json`. Live is never remembered as the starting mode.

### Privacy and limits

- **Leaves the device:** the task and primary-screen images go to the configured server, including in Practice. With **Models → Gemini** they go to Google's Gemini API instead, under your API key and Google's terms. Find sends the target and a screenshot. While the microphone is on, the text of what you say (never the audio) goes to the server to judge whether it is meant for Skydeck. Use only a trusted endpoint.
- **Stays local:** microphone audio, saved snips, the in-memory timeline of the last 8 requests, and the session journal (`%APPDATA%\Skydeck\logs`, 14 days), which holds the text of what you said and asked. Delete that folder to clear it. The microphone is on only while you leave hands-free listening on, and the pill's red microphone shows it.
- **Live is not sandboxed.** Watch each run and do not launch elevated. Screen-change detection can miss small changes, Qwen can emit direct coordinates, and visual verification can be wrong.

## Tests

The offline suite uses simulated input and fake providers. It covers stale targets, missing input hooks, display scaling, keyboard and mouse handling, and local screenshot cropping.

```powershell
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\ruff check src tests
```

## Project origins

Skydeck builds on the [MIT-licensed Freefall engine](https://github.com/walidboulanouar/freefall/tree/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a). The adapted runtime and upstream tests live in [`src/freefall`](src/freefall) and [`tests`](tests). The [Skydeck application](src/skydeck) brings together the Windows command bar, local voice review, Spark routing, and native controls.

Design references: [OpenSky](https://github.com/saadkamal/opensky/blob/main/design/SCREENS.md) for practice and confirmation flows, [openSkydive](https://github.com/ThinkFlowLab/openSkydive) for shortcut-driven interaction, and [Microsoft UFO](https://github.com/microsoft/UFO/blob/main/ufo/README.md) for combining Windows accessibility signals with vision.

[MIT License](LICENSE)
