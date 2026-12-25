<div align="center">

# Skydeck

**A Windows desktop agent you talk to. It can explain, point, preview, or act.**

Turn the microphone on and say what you want, or type it. You decide how much control to hand over.

![Windows 11](https://img.shields.io/badge/Windows-11-6c9bff?style=flat-square&labelColor=0c0e14)
![Python 3.12](https://img.shields.io/badge/Python-3.12-a8c7fa?style=flat-square&labelColor=0c0e14)
![Speech stays on your PC](https://img.shields.io/badge/Speech-stays_on_your_PC-b78cff?style=flat-square&labelColor=0c0e14)
[![MIT License](https://img.shields.io/badge/License-MIT-81c995?style=flat-square&labelColor=0c0e14)](LICENSE)

![Planner: Qwen3.8-Flash-Next](https://img.shields.io/badge/Planner-Qwen3.8--Flash--Next-6c9bff?style=flat-square&labelColor=0c0e14)
![Pointer: Deixis-4B](https://img.shields.io/badge/Pointer-Deixis--4B-b78cff?style=flat-square&labelColor=0c0e14)
![Judge: Sage-Decision-1.5-4B](https://img.shields.io/badge/Judge-Sage--Decision--1.5--4B-f28b82?style=flat-square&labelColor=0c0e14)
![Speech: Whisper large-v3-turbo](https://img.shields.io/badge/Speech-Whisper_large--v3--turbo-81c995?style=flat-square&labelColor=0c0e14)

<img src="docs/live.png" width="640" alt="Skydeck's command bar on a deep blue glow, in Live mode: a greeting, a pill-shaped input holding the request open notepad and type hello from skydeck, a red Run button, four mode chips with Live chosen in red, and the hint Uses your real mouse and keyboard. Press Esc twice to stop">

[A quick look](#a-quick-look) · [Modes](#one-task-four-levels-of-control) · [Talk to it](#talk-to-it) · [How it works](#how-it-works) · [Engineering decisions](#engineering-decisions) · [Quick start](#quick-start) · [Tests](#tests)

</div>

## A quick look

<table>
<tr>
<td width="50%" valign="top">
<img src="docs/pill.png" alt="A small floating pill showing Live, the current step Type text, a Stop button, a red microphone, and the words being heard: and then open the images tab">

**Hands-free.** Turn the microphone on once. A small pill stays on screen with what Skydeck hears, the step it is on and **Stop**. The big bar stays out of the way.

<img src="docs/confirm.png" alt="A confirmation pill with a 30 second countdown: Press delete. Say yes or no, or click. Cancel and Allow buttons">

**It asks first.** A risky step waits for you. Say “yes” or “no”, or click. No answer before the countdown ends means no.

**Live is always marked.** The chip and **Run** turn red, as in the picture above, and Live is never the mode Skydeck starts in.
</td>
<td width="50%" valign="top">
<img src="docs/settings.png" alt="The settings panel: Models set to Gemini with a key field and model name, a Custom instructions box reading In Chrome, always use the Narasimha profile, then turns per task, time limit, pace, pointer speed and instant commands">

**Yours to tune.** Pick whose models run, write standing instructions in your own words, and set the pace, limits and confirmations.
</td>
</tr>
</table>

## One task, four levels of control

Imagine you're looking at an unfamiliar editor and want to save your work.

| Mode | What you ask | What happens |
| :--- | :--- | :--- |
| **Find** | “The Save button” | The companion flies to the control and rings it for 3.5 seconds. Your pointer does not move. |
| **Guide** | “How do I save this file?” | Skydeck explains the next step and can point to the control. You click. |
| **Practice** | “Click the Save button” | The planner proposes actions. The companion flies to the first target; a simulated input backend previews one turn. |
| **Live** | “Click the Save button” | After your approval, the pointer glides to the target, Skydeck clicks, and it checks the resulting screen. |

Skydeck starts in **Practice** and returns to it after a Live run, except while a spoken Live session is on (you allowed it when you turned the microphone on). Only Live can send mouse or keyboard input.

## Talk to it

There is no wake word and no Run click. The microphone stays open, [Whisper](src/freefall/audio/voice.py) transcribes on your PC, and the decision model reads the words to work out what you meant.

| You | Skydeck |
| :--- | :--- |
| Say a request | The words appear as you speak. A request that is clearly complete starts before you finish, and your last words correct it. |
| Talk to someone else, or take a call | Ignored. Speech that is not addressed to Skydeck starts nothing, and if the judge cannot answer, nothing starts either. |
| Pause mid-sentence (“Can you open … calculator”) | It waits 6 seconds for the rest instead of acting on half a sentence. |
| Say “stop”, “cancel” or “never mind” | The task stops at once. Stop words are never second-guessed. |
| Correct it while it works (“no, type goodbye instead”) | In Live, the rest of the step in progress is dropped and the task changes course. |
| Ask for something else while it works | It waits its turn, in the order you asked. |
| Answer a confirmation (“yes”, “go ahead”, “haan kar do”, “no”) | The waiting step is allowed or refused. Anything else leaves it waiting. |
| Follow up (“do that again”, “now close it”) | The planner sees your last 6 requests and how they ended, for 30 minutes. |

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

    classDef local fill:#131a36,color:#e9ebf0,stroke:#6c9bff
    classDef model fill:#1e1742,color:#ece4ff,stroke:#b78cff
    classDef live fill:#3d2023,color:#ffe3df,stroke:#f28b82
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
| [Hands-free voice](src/freefall/audio/voice.py) | Freefall's voice pipeline. Voice activity detection splits utterances, and Whisper (CUDA, CPU fallback) re-reads the words every 0.6 s while you speak. The decision model judges each transcript's text: is it addressed to Skydeck (start at p ≥ 0.5), and, for a partial, is the request already complete (start early when both are ≥ 0.7)? A final transcript that is addressed but not yet a complete request waits for the next utterance and joins it. [What that means in use](#talk-to-it). |
| [Typing that arrives intact](src/freefall/act/windows.py) | Text of two or more characters is pasted with <kbd>Ctrl</kbd> + <kbd>V</kbd> and your clipboard text is put back; line breaks and tabs stay real keys, so a search still submits. On the author's PC, keys sent 15 ms apart scrambled Windows 11 Notepad 4 times out of 4, and paste was exact 18 times out of 18. A clipboard holding an image or files is left alone, and the text is typed with keys 30 ms apart. |
| [Windows input monitoring](src/freefall/act/interrupt_win.py) | Tagged input distinguishes the agent's events from yours. Live refuses to start if the monitor is unavailable. |
| [Completion check with a fallback](src/skydeck/judge.py) | Sage judges whether the task is done. If its image path fails, Qwen answers the same yes-or-no question and Skydeck reads the probability of its first token, not a number the model wrote. When the check cannot see the result, the planner is told to look again without repeating a step; if it still says done, the run ends as “not confirmed” instead of redoing finished work. The risk check never falls back. |

<details>
<summary><b>11 more design choices</b></summary>

| Design choice | Why it matters |
| :--- | :--- |
| [Change-gated capture](src/freefall/capture/gate.py) | A small grayscale comparison filters nearly identical frames before JPEG encoding. Periodic refreshes keep the view current. |
| [Follow-ups](src/skydeck/engine.py) | Like Freefall, the planner sees the last 6 requests in the same mode and how they ended, for 30 minutes, fenced as untrusted context. “Do that again” or “now close it” then has something to refer to. |
| [Your way of saying it](src/skydeck/engine.py) | The planner gets a note for the Windows region. In India, “7 into 8” means 7 × 8 and “9 by 3” means 9 ÷ 3; without the note the planner read “7 into 8” as division. |
| [Session journal](src/skydeck/journal.py) | One JSON line per event in `%APPDATA%\Skydeck\logs\<date>.jsonl`: what the microphone heard and how it was judged, every request, every engine line and each result. Kept for 14 days. |
| [Custom instructions](src/skydeck/launcher.py) | A box in Settings for standing instructions in your own words. The planner reads them on every task (on Chrome's profile picker it then presses the profile you named instead of guessing). The launcher reads them too: if they name exactly one browser profile, “open chrome” raises that profile's open window, or starts it with that profile, and the picker never appears. A name that fits several profiles picks none. |
| [Gemini for comparison](src/skydeck/gemini.py) | **Settings → Models → Gemini** runs the same pipeline with Gemini as planner, judge and click model, so a failure can be pinned on the models or on the code. It uses Gemini's ordinary chat API for the planner and the click model, and Gemini's Decisions API (`gemini-decision-2`) for the judge: the counterpart of Sage, with typed questions in and calibrated probabilities out. A key that cannot use the Decisions API falls back to a chat call that writes JSON probabilities. Never the Live API. Free-tier keys have small or zero quotas on the larger models; the error then names the limit. The key is kept in Windows Credential Manager, not in a file. Speech recognition stays local either way. |
| [Confirmations that stay out of the way](src/skydeck/app.py) | The confirmation pill never takes keyboard focus, so the app being driven is still in front when the step runs. Moving the mouse to answer it is not treated as you taking over. |
| [Floating pill](src/skydeck/app.py) | Like Freefall's companion pill, it stays on screen while the bar is hidden. It shows the mode, the live transcript, the current step, the elapsed time, **Stop** and the microphone. A finished task leaves its result there instead of reopening the bar. Click the pill or press the shortcut to open the bar with the full timeline. |
| [Instant commands](src/freefall/instant.py) and [Start-app launcher](src/skydeck/launcher.py) | One-step requests never wait for a model. `open "Name"` resolves against the Start app list, so a planner line cannot run an arbitrary program or path. |
| [Companion flight and pointer glide](src/freefall/ui/overlay.py) | The companion flies to each target on an arc with a trail; in Live the real pointer follows the same curve. Every overlay window is excluded from screen capture, so the planner never sees it. |
| [Independent task state](src/skydeck/engine.py) | Each request gets a fresh in-memory task store, so unfinished work cannot silently become part of the next prompt. |

</details>

**Example from a Practice run:** On a generated 800 × 480 screen, the Save button occupied `(310, 180)` to `(490, 260)`. Qwen requested a named click, Deixis returned `(400, 218)` in screen pixels, and Sage allowed the simulated action. That was two pixels from the button's center. No input was sent. This is one integration example, not an accuracy benchmark.

## Click accuracy

[`scripts/deixis_eval.py`](scripts/deixis_eval.py) draws Windows-like screens with known target boxes, asks Deixis-4B for each target, and counts a hit when the point lands inside the box. One run on 19 December 2026 ([raw results](scripts/deixis_eval_results.json)):

| How the target was described | Hits |
| :--- | :--- |
| By its name (“the Save button”) | 29 of 29 |
| By what it does | 17 of 18 |
| By position (“the fourth file in the list”) | 5 of 8 |
| **All targets** | **51 of 55** |
| Target not on screen, correctly refused | 9 of 10 |

Median response time was 1.2 s, measured from the laptop over Tailscale. These are generated screens, not real apps. Counting by position is the weak spot, which is one reason Live prefers pressing controls by name.

## Compared with OpenAI Skydive

Skydeck is an independent project inspired by Skydive, not a copy, and has not been benchmarked against it.

| Idea | In Skydeck |
| :--- | :--- |
| Change the task while it runs | Yes, by voice. New requests wait in a queue. |
| Take over at any moment | Yes. Your mouse or keyboard input interrupts the step; <kbd>Esc</kbd> twice stops the task. |
| Point instead of act | Yes: Find and Guide. |
| Ask before risky steps | Yes, by voice or click. No answer means no. |
| Work in apps that have no API | Yes, through UI Automation and vision. |
| Keep screen and audio private | Partly. Audio stays on the PC and screenshots are not saved by the client, but screenshots do go to the model server. |
| Continuous video and audio into one model | No. Speech is transcribed locally and the planner sees screenshots. |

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
3. Try **Find** or **Practice** first. In Live, approve each typed run, or approve once when you turn the microphone on in Live. A risky step shows a pill with a countdown: say “yes” or “no” while the microphone is on, or choose **Allow** or **Cancel**. No answer before the countdown ends denies the action.
4. A pill at the top of the screen shows what Skydeck hears and does: the live transcript, the current step, the elapsed time and **Stop**. It stays after the task with the result and never takes focus from the app being driven.

| Control | Action |
| :--- | :--- |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>Space</kbd> | Show the command bar or cancel the current request |
| <kbd>Esc</kbd> twice or **Stop** | Stop a Live run |
| **Snip** | Drag to save a PNG to `~\Pictures\Skydeck` without a model call |
| **Local** or **Gemini** badge | Shows whose models run the next task. Select it to change them. |
| Gear icon | Settings: models (local or Gemini, with its key and model name), custom instructions, turns per task, time limit, pace, pointer speed, instant commands, reading app controls, planner thinking, confirmations and their countdown, result check, companion |

Settings are saved in `%APPDATA%\Skydeck\settings.json`. Live is never remembered as the starting mode.

### Privacy and limits

- **Leaves the device:** the task and primary-screen images go to the configured server, including in Practice. With **Models → Gemini** they go to Google's Gemini API instead, under your API key and Google's terms. Find sends the target and a screenshot. While the microphone is on, the text of what you say (never the audio) goes to the server to judge whether it is meant for Skydeck. Use only a trusted endpoint.
- **Stays local:** microphone audio, saved snips, the in-memory timeline of the last 8 requests, and the session journal (`%APPDATA%\Skydeck\logs`, 14 days), which holds the text of what you said and asked. Delete that folder to clear it. The microphone is on only while you leave hands-free listening on, and the pill's red microphone shows it.
- **Live is not sandboxed.** Watch each run and do not launch elevated. Screen-change detection can miss small changes, Qwen can emit direct coordinates, and visual verification can be wrong.
- **Known rough edges.** The planner sometimes picks the wrong row from the list of controls (it once pressed “Videos” for “Images”, then corrected itself). The completion check can say “not done” for results a screenshot cannot show, which costs extra turns. Whisper can mishear names, and the planner types what it heard. One task runs at a time.

## Tests

The offline suite uses simulated input and fake providers. It covers stale targets, missing input hooks, display scaling, keyboard and mouse handling, hands-free voice, confirmations, the Gemini adapters, and local screenshot cropping.

```powershell
.\.venv\Scripts\python -m pytest -q
.\.venv\Scripts\ruff check src tests
```

[`scripts/e2e.py`](scripts/e2e.py) runs 14 real tasks on your desktop in Calculator, Notepad, Chrome and File Explorer, and checks what actually happened: the text in the document, the number on the display, the page in front. It drives the real mouse and keyboard, so leave the PC alone while it runs. It refuses every confirmation and reports each one, along with refused lines, model errors and presses that hit a different control than the planner named.

```powershell
.\.venv\Scripts\python scripts\e2e.py                  # local models
.\.venv\Scripts\python scripts\e2e.py --models gemini
```

## Project origins

Skydeck builds on the [MIT-licensed Freefall engine](https://github.com/walidboulanouar/freefall/tree/8fc22dd0255aebf05d1aa777dd2920ebdcdd472a). The adapted runtime and upstream tests live in [`src/freefall`](src/freefall) and [`tests`](tests). The [Skydeck application](src/skydeck) brings together the Windows command bar, hands-free voice, Spark and Gemini routing, and native controls.

Design references: Gemini's dark theme for the night-sky look, [OpenSky](https://github.com/saadkamal/opensky/blob/main/design/SCREENS.md) for practice and confirmation flows, [openSkydive](https://github.com/ThinkFlowLab/openSkydive) for shortcut-driven interaction, and [Microsoft UFO](https://github.com/microsoft/UFO/blob/main/ufo/README.md) for combining Windows accessibility signals with vision.

[MIT License](LICENSE)
