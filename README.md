<div align="center">

# Skydeck

**A Windows desktop agent you can ask to explain, point, preview, or act.**

Speak a task, review the transcript, and decide how much control to hand over.

<img src="docs/skydeck.png" width="632" alt="Skydeck in Practice mode with Click the Save button entered, ready to preview without sending input">

[How it works](#how-it-works) · [Engineering decisions](#engineering-decisions) · [Quick start](#quick-start) · [Tests](#tests)

</div>

## One task, four levels of control

Imagine you're looking at an unfamiliar editor and want to save your work.

| Mode | What you ask | What happens |
| :--- | :--- | :--- |
| **Find** | “The Save button” | Deixis marks the control for 3.5 seconds without moving your pointer. |
| **Guide** | “How do I save this file?” | Skydeck explains the next step and can point to the control. You click. |
| **Practice** | “Click the Save button” | The planner proposes actions. A simulated input backend previews one turn. |
| **Live** | “Click the Save button” | After your approval, Skydeck can click and check the resulting screen. |

Skydeck starts in **Practice** and returns to it after a Live run. Only Live can send mouse or keyboard input.

## How it works

Skydeck splits the work between a Windows client and a private inference server. Speech stays on the laptop. The server handles visual reasoning, target location, and risk assessment.

```mermaid
flowchart TD
    Voice["Speak"] --> Whisper["Local Whisper large-v3-turbo"]
    Whisper --> Task["Review or type a task"]
    Task --> Context["Task + primary screen"]
    Context -->|Find| Deixis["Deixis-4B · locate a control"]
    Context -->|Guide, Practice, Live| Qwen["Qwen3.8-Flash-Next · plan"]
    Qwen -->|Guide| Guide["Explain and mark"]
    Qwen -->|Named click| Deixis
    Deixis -->|Find| Mark["Show a ring"]
    Deixis -->|Click coordinates| Gate["Windows safety rules + Sage-Decision"]
    Qwen -->|Other actions| Gate
    Gate -->|Practice| Preview["Simulate input"]
    Gate -->|Allowed in Live| Win["Win32 mouse and keyboard"]
    Win --> Verify["Check updated screen with Sage"]
    Verify -->|More work| Qwen

    classDef local fill:#172337,color:#eaf2ff,stroke:#8eaaca
    classDef model fill:#123831,color:#c8fff2,stroke:#50d7b8
    classDef live fill:#452722,color:#ffe1d9,stroke:#ff967f
    class Voice,Whisper,Task,Context,Guide,Mark,Preview local
    class Qwen,Deixis,Gate,Verify model
    class Win live
```

## Engineering decisions

**What if the screen changes while the model is thinking?** A click that was correct a second ago might now land on a different control. For a named click, Skydeck records the screen-change counter before asking Deixis for coordinates. It checks again after localization and before dispatch. If the target disappears or a change is detected, the run stops instead of typing into the wrong field. [Implementation](src/freefall/brain/loop.py) · [Regression test](tests/test_skydeck.py)

| Design choice | Why it matters |
| :--- | :--- |
| [Separate Find path](src/skydeck/engine.py) | A request to locate a button skips the planner and never constructs an input backend. |
| [Change-gated capture](src/freefall/capture/gate.py) | A small grayscale comparison filters nearly identical frames before JPEG encoding. Periodic refreshes keep the view current. |
| [Local speech recognition](src/freefall/audio/gpu_speech.py) | Voice activity detection isolates one utterance. Whisper runs on CUDA with a CPU fallback. A transcript is editable, not an instruction to act. |
| [Windows input monitoring](src/freefall/act/interrupt_win.py) | Tagged input distinguishes the agent's events from yours. Live refuses to start if the monitor is unavailable. |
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
2. Choose **Speak** or type a command. The first voice request may download Whisper weights. Review the text before selecting **Run**.
3. Try **Find** or **Practice** first. In Live, approve each run and answer any additional action prompts with **Y** or **N**. A timeout denies the action.

| Control | Action |
| :--- | :--- |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>Space</kbd> | Show the command bar or cancel the current request |
| <kbd>Esc</kbd> twice or **Stop** | Stop a Live run |
| **Snip locally** | Drag to save a PNG to `~\Pictures\Skydeck` without a model call |

### Privacy and limits

- **Leaves the device:** the task and primary-screen images go to the configured server, including in Practice. Find sends the target and a screenshot. Use only a trusted endpoint.
- **Stays local:** microphone audio, saved snips, and the in-memory activity list of up to 30 results. The microphone is not always on.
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
