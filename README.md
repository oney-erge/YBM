<div align="center">

<img src="docs/brand/ybm-mark.svg" alt="YBM logo" width="112" />

# YBM

**An assistant for your own computer that runs on a local language model and records what it did.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](backend/pyproject.toml)
[![Docker ready](https://img.shields.io/badge/docker-ready-2496ED.svg)](docker-compose.yml)

<a href="https://oneyerge.com/media/ybm-tour.mp4"><img src="docs/screenshots/ybm-organize.gif" width="880" alt="A phone asks YBM to organize a Downloads folder. On the computer, each of the 24 files gets a tag with the folder the model planned for it; the phone shows an approval naming the exact move, Approve once is tapped, the files fly into seven folders, and a receipt lists every move. A replay of a real Qwen3.5 9B run on an 8 GB laptop GPU, with the real-time clock and the playback speed on screen." /></a>

<sub>A replay of a real run: Qwen3.5 9B on an 8 GB laptop GPU organizes 24 downloads, stops for an approval, then moves them. The messages, files and clock come from the run's log. <a href="https://oneyerge.com/media/ybm-tour.mp4">Watch the 80-second tour</a>, <a href="https://oneyerge.com/demo/ybm/">try the replays in a browser</a>, or read <a href="docs/demo/README.md">how they are made</a>.</sub>

</div>

YBM is an assistant that runs on your own computer. You send it a request from a web console, Telegram, or WhatsApp, and it works on the files, web pages, and programs on that machine. It uses a language model that you choose. I built and tested it on a small local model, Qwen3.5 9B on an 8 GB laptop GPU, so a task costs no API fees and your files stay on your machine.

A chat assistant answers in a window. YBM acts on this machine: it reads and changes files, opens pages, and runs programs, and it records what it did. I built it because I wanted to message my own computer and have it do the work. It is alpha software. The sections below say what it does, how it asks before it acts, how to try it, what I measured, and what I have not.

## What it does

- **Finds things and answers questions about them.** "How many Steam games do I have?" or "Which paper says when the warranty ends?" It says how thoroughly it looked.
- **Changes files after showing a plan.** Organizing a folder, renaming, moving. It lists the moves, waits for your approval, and writes a receipt. An Undo button on the receipt, or "undo that" on Telegram, moves the files back.
- **Writes a program when no tool fits.** A small web page that does a calculation, or a script that reads five websites and compares them. It runs the program on your machine and gives you the link or the result.
- **Works in a browser and on the desktop.** It opens pages, fills in forms, and reads what is on the screen. Desktop control is Windows only.
- **Remembers.** It keeps facts you tell it and projects with their decisions, across chats. You can list, correct, and delete them.
- **Repeats work.** Saved workflows on a schedule, folder watchers, and small monitors that speak only when something changes.
- **Researches in the background.** A request such as "find all the daycares around me" becomes a job that keeps searching until new searches stop finding anything. It keeps a source for each value and saves a report as Markdown and Word. This is the least finished part.

<p align="center"><a href="docs/screenshots/ybm-find.gif"><img src="docs/screenshots/ybm-find.webp" width="760" alt="Watch YBM read the Steam library and send the game count and size to a phone." /></a></p>

<p align="center"><sub>Asked from a phone, it reads the Steam library on the computer: 14 games, about 203 GB, answered in 27 seconds. A replay of a real run.</sub></p>

<p align="center"><a href="docs/screenshots/ybm-build.gif"><img src="docs/screenshots/ybm-build.webp" width="760" alt="Watch YBM build and start a small tip calculator." /></a></p>

<p align="center"><sub>Asked for a tip calculator, it writes the page, starts it on the computer and sends the link, 78 seconds in all. Then the page it wrote is used. A replay of a real run.</sub></p>

[Measured results](docs/MEASURED.md) lists the requests I test with and how many pass.

## How it asks before it acts

- **High-impact tools start off.** File changes, the terminal, the browser, desktop control, and Git pushes are each off until you turn them on. File access is limited to the folders you pick. YBM can fetch a few add-ons on its own when a request needs one (a voice, speech recognition, ffmpeg, or a vision model), and it asks first for a large download or a program that has to be installed.
- **Three levels of asking.** *Ask* checks with you before meaningful choices. *Balanced*, the default, chooses routine details and asks when a missing fact blocks the work. *Autonomous* does not ask, and grants routine approvals itself; each one is recorded as the assistant's own.
- **Spending money waits for you at every level.** This covers an order, a payment, a subscription, and card details. For a purchase it prepares everything up to the payment page, then asks once, with the items, seller, total, the last four digits of the card, and the address.
- **Clicks in the browser and desktop control also wait, unless you give them Full access.** With Full access they run without asking. This is useful while you are away from the computer, and it is a risk on pages that you do not trust.
- **An approval covers one operation.** It is bound to the exact request, it expires, and it is used once. The [threat model](docs/THREAT_MODEL.md) gives the details.
- **A receipt for every task.** It lists what the task touched, what ran, what left the machine, and what it is unsure of. Secrets are redacted from output and logs.

Underneath, each task goes through the same stages: plan, approve, execute, verify, receipt. [Architecture](docs/ARCHITECTURE.md) describes them.

## Install

The first start installs what YBM needs, opens the console, and finds a model already available on your machine. It takes about 2 to 5 minutes, not counting a model download; later starts take seconds.

**What you need.** A computer running Windows, macOS, or Linux, and a language model. I tested with Qwen3.5 9B, a 5.7 GB download, on an 8 GB GPU. A smaller model needs less memory, but I have not measured one. Without a GPU, a provider API key works, and your prompts then go to that provider.

**Windows**

1. [Download YBM-Setup.msi](https://github.com/oney-erge/YBM/releases/latest/download/YBM-Setup.msi)
   and leave **Launch YBM now** selected. Windows will say the publisher is unknown, because the installer is not code signed. The release page shows how to verify the file.
2. Or [download Install-YBM.bat](https://github.com/oney-erge/YBM/releases/latest/download/Install-YBM.bat)
   and double-click it. It needs no administrator access or script signing.

**macOS and Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/oney-erge/YBM/main/scripts/install.sh | bash
```

Run `~/ybm/ybm.sh` later. For a source checkout, use `run.bat` on Windows, `./run.command` on macOS, or `./run.sh` on Linux. Every install route and the headless Docker option are in [Install](docs/INSTALL.md).

## Your first task

1. YBM opens in your browser and shows the model it found. It can use a local model through Ollama, LM Studio, or [LocalDeploy](https://github.com/oney-erge/LocalDeploy) (a tool I wrote that picks, downloads, and runs a model for your hardware), or a provider API key you already have. It does not call a paid API just to choose a model. If it finds none, a short wizard lists the local models that fit your hardware and downloads the one you pick, or takes a provider API key.
2. Create a disposable test folder containing a few sample files. File access starts off; select that folder and allow changes after approval.
3. Ask: **"Organize the files in my test folder by type."** Review the plan and approve it. The receipt records what happened. Press **Undo** on the receipt (on Telegram, send "undo that") and approve the move back.

[Using YBM](docs/USING.md) explains the console, approvals, and troubleshooting.

## Choose a model and channel

| Local, no API key | Cloud API key |
|---|---|
| Ollama, LM Studio, LocalDeploy | Anthropic, OpenAI, OpenRouter, Google Gemini, Groq, DeepSeek, Mistral, xAI, Together AI |

A local model keeps prompts and completions on your machine. Other enabled tools, such as web search or HTTP requests, can still contact external services.

The web console is ready after setup. Telegram is optional and uses user and chat allowlists. WhatsApp is optional, text-only, and uses the unofficial Baileys client with a phone-number allowlist. An empty Telegram or WhatsApp allowlist denies all incoming messages.

## Measured results

These are my own results from one laptop with one model, on 19 November 2026. A suite is a fixed list of requests sent to the running assistant, with the outcome checked by code.

| Suite | Passed |
|---|---|
| Everyday requests (32) | 30 |
| Verdict 4, sealed before the work, run once (20) | 15 |
| Ultimate, longer and open-ended requests (14) | 12 |
| Memory (8) | 8 |
| Browser and desktop (10) | 5 to 9 across five runs |

The second row missed my target of 18. [Measured results](docs/MEASURED.md) lists each miss, the speeds, and what I have not measured: other people's machines, macOS and Linux tasks against a real model, runs longer than a day, and any comparison with other assistants.

## Limits

- **Platforms.** Continuous integration starts YBM and tests the backend on Windows, macOS, and Linux, including 16 recorded task scenarios. Almost all of my own use, and every run on a real model, is on Windows. Desktop observation and control are Windows only. Docker cannot reach the host desktop or editor, and can see only mounted paths.
- **Supervision.** At *Ask* and *Balanced* it stops for consequential actions. At *Autonomous* it does not, apart from money and, without Full access, browser clicks and desktop control. It is not a hardened production service. Keep the admin console on localhost unless you understand the authentication and network implications.
- **A task has a ceiling.** It stops after 12 steps or 10 minutes (both are settings). Only research, surveys, investigations, and monitors run longer.
- **Desktop control is early.** It clicks reliably in programs that describe their buttons to Windows. In a program that does not, such as a game or a remote desktop, its clicks land in the wrong place.
- **Small models make mistakes.** A 9B model can misread a request, take a wrong route, or claim a result without a record behind it. YBM checks a claim such as "I created the file" against a recorded write, and it says when it cannot do a task. These checks are imperfect; the measured results list the misses.
- **WhatsApp** uses an unofficial client and carries account risk. Voice transcription is off by default and needs the `voice` extra.
- **Undo covers moves and renames only.** It does not restore a deleted or edited file.
- **Start with a test folder** and review access settings before granting them.

YBM keeps its data in its own folder, and [Install](docs/INSTALL.md#local-data) lists the paths. Read the [threat model](docs/THREAT_MODEL.md) before granting access to important files or accounts. See [Security](SECURITY.md) to report a vulnerability.

## Where it is going

I would like to send one message from my phone and have the computer keep working on it until it is done, on a local model and without another coding assistant doing the work. Three things are missing today. The model works from a description of the screen, a task stops at its ceiling, and tasks, desktop goals, and long jobs each run on a separate path.

The next version replaces these paths with one loop that looks at the screen, keeps its own notes, and checks the result before it says that it is done. It will also show the screen in Telegram while it works. The [plan](docs/PLAN.md) has the steps in order and the first measurements. None of it is built yet.

## Documentation

| Guide | Use it for |
|---|---|
| [Install](docs/INSTALL.md) | Install routes, runtime commands, local data, and WhatsApp setup |
| [Using YBM](docs/USING.md) | Console tour, approvals, undo, and troubleshooting |
| [Capabilities](docs/CAPABILITIES.md) | Tools and their required access |
| [Measured results](docs/MEASURED.md) | What was tested, what passed, and what has not been measured |
| [Architecture](docs/ARCHITECTURE.md) | Components, policy, and task flow |
| [Threat model](docs/THREAT_MODEL.md) | Trust boundaries and residual risks |
| [Roadmap](docs/ROADMAP.md) | Built features, known limits, and planned work |
| [Database inspection](docs/DATABASE_INSPECTION.md) | Inspecting, pruning, and tracing local state |

For contributors: [Contributing](CONTRIBUTING.md), the [plan](docs/PLAN.md) for the work in order, and the [design rules](docs/DESIGN.md) for where each kind of change lives.

If you try YBM, I would like to hear what you asked it and what happened, including when it failed. [Open a discussion](https://github.com/oney-erge/YBM/discussions) or an issue.

MIT licensed.

Built by [Oney Erge](https://oneyerge.com).
