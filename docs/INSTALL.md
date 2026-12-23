# Install and run

Every way to get YBM running, and the commands for running it day to day. Once it is up, [USING.md](USING.md)
tours the console and walks through a first task.

## Before you start

The normal installers provide Python, YBM, and the built web console. Windows needs only an internet
connection. macOS and Linux also need Bash, `curl`, and `tar`, which are normally preinstalled.
Git, Node.js, and a system Python are not required.

The first start downloads the runtime and usually takes 2-5 minutes. Later starts take seconds.

## Source checkout

Use the stable root launcher when running from a clone:

```powershell
.\run.bat          # Windows
```

```bash
./run.command      # macOS
./run.sh           # Linux
```

Use `.\run.ps1` from PowerShell. Append `doctor`, `repair`, `docker`, `logs`,
or `stop` for the same lifecycle operations on every platform. The default
action is safe to rerun and opens the console only after readiness succeeds.
If source-checkout setup fails, inspect `.setup/install.log` in the checkout.

**For a checkout, use Node.js 22.22.2+ on Node 22, 24.15.0+ on Node 24, or Node 26+.**
These are the ranges declared by the console's locked dependencies. The built console is not committed, so the launcher builds it
from source, which the installers above do not need to do. With a missing Node or one below the
existing 22.22.0 build minimum, the launcher carries on with the JSON API only. Other versions
outside the locked dependencies' declared ranges produce a warning but still attempt a build; install a supported Node from
<https://nodejs.org> and run the launcher again (or `ybm ui-build`). If you only want to use YBM, use an
installer instead.

## Windows option 1: MSI

1. **[Download YBM for Windows](https://github.com/oney-erge/YBM/releases/latest/download/YBM-Setup.msi).**
2. Open the file, install, and leave **Launch YBM now** selected.
3. In the browser page that opens, choose a model and start chatting.

Open **YBM** from the Start Menu next time. The per-user install lives in `%LOCALAPPDATA%\YBM`,
needs no administrator account, and can be removed from **Add or remove programs**. Start-at-login
is optional and off by default.

Windows shows an unknown-publisher warning because the MSI is not yet code signed. The MSI now has
a visible install/progress/completion flow and is installed, started, health-checked, stopped, and
uninstalled on a clean Windows CI runner before a release can publish. The release page also provides
checksums and signed build provenance. To verify a downloaded installer with GitHub CLI:

```powershell
gh attestation verify .\YBM-Setup.msi --repo oney-erge/YBM
```

## Windows option 2: double-click script

1. **[Download Install-YBM.bat](https://github.com/oney-erge/YBM/releases/latest/download/Install-YBM.bat).**
2. Double-click it and leave the progress window open for 2-5 minutes.
3. Configure a model in the browser page that opens.

The batch file downloads the plain-text `Install-YBM.ps1` from the same release. The PowerShell
installer downloads the complete release, verifies its SHA256 checksum, installs to
`%USERPROFILE%\ybm`, starts YBM, runs its health checks, and reports the failed step if anything goes
wrong. It needs no administrator account or script signature. Re-running it refreshes application
files while preserving settings and task data.

For a terminal instead of a double-click:

```powershell
irm https://raw.githubusercontent.com/oney-erge/YBM/main/scripts/install.ps1 | iex
```

Use `irm <url> | more` instead to inspect the script. From a checkout, the same bootstrap supports
`-DryRun`, `-Verify`, `-NoPrompt`, and `-InstallDir C:\path\to\ybm`. The corresponding environment
variables are `YBM_DRY_RUN`, `YBM_NO_PROMPT`, and `YBM_INSTALL_DIR`.

## macOS and Linux: install in three steps

1. Open Terminal.
2. Paste this command:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/oney-erge/YBM/main/scripts/install.sh | bash
   ```

3. In the browser page that opens, choose a model and start chatting.

Run `~/ybm/ybm.sh` next time. Re-running the installer refreshes the application while preserving
local settings and task data. Use `--no-desktop` with `ybm.sh` on a headless machine.

From a checkout, `install.sh` also accepts `--dry-run`, `--verify`, `--no-prompt`, and
`--install-dir DIR`. `YBM_INSTALL_DIR` and `YBM_DRY_RUN=1` provide environment equivalents.

## Python package

From the release after 0.2.1 on, YBM is also a Python package with the console in it. With [uv](https://docs.astral.sh/uv/) installed, download `ybm-<version>-py3-none-any.whl` from the
release and run:

```bash
uvx --from ./ybm-<version>-py3-none-any.whl ybm   # try it: runs until Ctrl+C
uv tool install ./ybm-<version>-py3-none-any.whl  # keep it: then `ybm start`, `ybm stop`
```

Your settings, history and logs are in `.ybm` in your home folder. Set `YBM_HOME` to use another folder. For voice, write `[voice]` after the file's name, and `[desktop]` to let it
control the screen on Windows: `uv tool install "./ybm-<version>-py3-none-any.whl[voice,desktop]"`. WhatsApp and the VS Code extension are not in the package.

## Docker for a headless server

Docker runs the published `ghcr.io/oney-erge/ybm:latest` headless image. It bundles the admin
console and WhatsApp dependencies, but it cannot attach to the host desktop, Chrome display, or
VS Code session.

```bash
docker compose pull
docker compose up -d
docker compose exec ybm ybm admin-url
```

`./run.sh docker` (or `.\run.ps1 docker`) builds the image from the checkout instead of pulling it, starts it and opens the console
for you. Nothing
needs configuring first: the container generates its admin token and vault key on first start and
keeps them in the `ybm-state` volume, and `ybm admin-url` prints a link that opens the console
already signed in. The first-run setup writes `config/config.yaml` on the host. To use a cloud
model, put its key in a `.env` next to `docker-compose.yml` (for example `OPENAI_API_KEY=...`); it is
picked up on the next start. A key saved through the console is kept in the same volume, so it
survives recreating the container. Needs Docker Compose 2.24 or newer.

Compose publishes the console only on host loopback, keeps runtime state in the `ybm-state` volume,
and exposes `./workspace` as the allowed host workspace. To add the optional Ollama service:

```bash
docker compose --profile ollama up -d
docker compose exec ollama ollama pull qwen3.5:9b
```

To build the same image from a source checkout instead of pulling it:

```bash
docker build --tag ybm-control:local .
```

## What installation creates

1. The bootstrap downloads the latest release, including the prebuilt web console.
2. `uv` provides Python 3.12 and creates `backend/.venv`.
3. YBM creates ignored local config and secret files when they do not exist.
4. YBM initializes its local database, starts the services, and opens the console.

Existing config, tokens, task history, and other local state are retained.

## First-run configuration

First run picks a model for you from what is already on the machine (your own LocalDeploy, a
running Ollama, or a provider API key that you put into YBM's own `.env`), without asking and without
calling a paid API, and says which one it chose. A key that another program set on this computer is offered
in the wizard and not used by itself. The browser wizard is shown only when none of those exist. It lets you:

1. Download a model that fits this computer and use it. This goes through [Ollama](https://ollama.com/download), which you
   install yourself; the wizard notices when it is there, shows the download's progress, and can stop it.
2. Or use LM Studio, LocalDeploy, a cloud provider, or another OpenAI-compatible endpoint. The key or endpoint is verified
   and the model must answer once before anything is saved.
3. Use web chat immediately or optionally verify and connect a Telegram bot.

The wizard can be skipped. Without a working model, chat replies and task classification remain
unavailable until you configure one under Settings.

For a headless source install with no browser:

```bash
./backend/.venv/bin/ybm onboard
```

The Windows equivalent is:

```powershell
& .\backend\.venv\Scripts\ybm.exe onboard
```

## Runtime interfaces

The Windows wrapper and installed Python CLI share the main runtime operations, but they are not
identical.

| Operation | Windows source path | macOS/Linux source path |
|---|---|---|
| Start and open | `run.bat` or `.\run.ps1` | `./run.command` (macOS) or `./run.sh` (Linux) |
| Diagnose | `.\run.ps1 doctor` | `./run.sh doctor` |
| Status | `.\scripts\ybm.ps1 status` | `./backend/.venv/bin/ybm status` |
| Follow service log | `.\run.ps1 logs` | `./run.sh logs` |
| Stop | `.\run.ps1 stop` | `./run.sh stop` |
| Trace a task | `.\scripts\ybm.ps1 trace <task_id>` | `./backend/.venv/bin/ybm trace-task <task_id>` |
| Change config | `.\scripts\ybm.ps1 config set <path> <value>` | `./backend/.venv/bin/ybm config-set <path> <value>` |
| Build UI | `.\scripts\ybm.ps1 ui-build` | `./backend/.venv/bin/ybm ui-build` |

Run `.\scripts\ybm.ps1 help` or `./backend/.venv/bin/ybm --help` for the authoritative command list.
The PowerShell wrapper also includes development tests, live E2E helpers, scenarios, cleanup,
extension packaging, tray, autostart, and restart workflows.

## Manual Windows setup

For development or recovery after the bootstrap installer has provided `uv`:

```powershell
.\scripts\ybm.ps1 setup
.\scripts\ybm.ps1 doctor
.\scripts\ybm.ps1 start -Open
```

The developer setup installs the test, E2E, lint, voice, tray, and desktop extras. The normal
`YBM.bat` path installs runtime extras only.

To save a Telegram token during setup:

```powershell
.\scripts\ybm.ps1 setup --telegram-token <token>
```

To point YBM at a local [LocalDeploy](https://github.com/oney-erge/LocalDeploy) checkout, add this to
`.env` before starting:

```text
YBM_LOCALDEPLOY_ROOT=C:\path\to\LocalDeploy
```

You can instead configure any catalog provider or custom OpenAI-compatible endpoint in the browser.

## Optional: a local decision model for routing

Every message first has to be sorted: chat, a question about YBM's own work, or a task, and for a task which route
(files, browser, documents, schedules, and so on). By default one LLM call, the Concierge, does this. With a local 8B
model that call took about 15 s per message here (11 to 22 s in live use), and the Concierge reports a confidence of
0.95 to 1.00 whether it is right or wrong. A small *decision model* served by
[LocalDeploy](https://github.com/oney-erge/LocalDeploy) answers the same question in under a second on the CPU, with a
probability for every route, and does not compete with the chat model for the GPU. It is off by default.

1. **In LocalDeploy**, install llama.cpp b11976 or newer (`winget install ggml.llamacpp`, or `winget upgrade
   ggml.llamacpp` if an older one is installed; `brew install llama.cpp` on macOS) and set `"enabled": true` on the
   `d3_lite_decision` profile in `config.json`. Its first request downloads the model (about 1.7 GB) and makes a smaller
   Q4_K_M file once (25 s here on a fast connection); until then YBM keeps using the Concierge.
2. **In YBM**, open Settings, "Message routing" (or set `decision.mode` in `config/config.yaml`):

   | Choice | `decision.mode` | What happens |
   |---|---|---|
   | LLM only | `off` | The Concierge decides every message (the default). |
   | LLM decides, decision model compared | `shadow` | Nothing changes; both answers are recorded so you can see how often they agree. |
   | Decision model for clear task routes | `cascade` | The decision model decides alone when it is at least `min_confidence` sure of a file, desktop, document, script, workspace, new-tool or website request. |
   | Decision model first | `decision` | The decision model decides every message it is that sure of, chat and status included; the LLM still writes chat replies. Coding-agent requests and unsure messages go to the Concierge. |

   In every mode a failure, a timeout, or a message that arrives while a task is running goes to the Concierge.
   The card's "Try a message" box asks both models about one message without acting on it, and shows how often they
   agreed on recorded messages. `ybm doctor` reports whether the chosen decision profile is reachable.
3. Start with `shadow` for a while, then switch if the recorded agreement looks right for how you use YBM.

What to expect, from the test in LocalDeploy's
[`benchmarks/decision-routing`](https://github.com/oney-erge/LocalDeploy/tree/main/benchmarks/decision-routing)
on a Ryzen 9 5900HS with 8 threads: d3-lite sent 93% of 98 hand-written messages and 86% of 43 messages from YBM's own
e2e catalogue to the right route, and never treated a real task as chat. The Concierge scored 92% and 88%, and
answered 2 real tasks as chat. YBM asks d3-lite two questions in one call, the route and whether the message only asks
what the bot can do (so "can you read PDFs?" is answered by the LLM, not started as document work); that takes about
0.8 s. With `decision` mode at a 0.9 cut-off, replayed on the same messages, accuracy matched or beat the Concierge's
(93% and 88%) while the decision model settled 68 of the 141 messages alone (1 wrongly), most of them tasks, which then
start about 15 s sooner. Chat rarely reaches 0.9, so a chat reply usually still waits for the
LLM. Kept running, the decision model holds about 1 GB of RAM and about 2% of one CPU core while idle; after
LocalDeploy restarts, the first answer takes about 1.6 s.
## Access and approvals

High-impact capabilities start disabled. Enable only the access needed for the current workflow
from the console's Access page, or change a specific value on Windows:

```powershell
.\scripts\ybm.ps1 config set <dotted.path> <value>
```

An enabled adapter does not override capability policy. Approval gates, risk ceilings, allowlists,
and allowed roots still apply. See [CAPABILITIES.md](CAPABILITIES.md) and
[THREAT_MODEL.md](THREAT_MODEL.md).

## Link WhatsApp

WhatsApp is disabled by default. It uses [Baileys](https://github.com/WhiskeySockets/Baileys), an
unofficial WhatsApp Web client. It does not need a Meta developer account or public webhook, but it
does carry a small account-flagging risk.

1. Set `channels.whatsapp.enabled: true` in `config/config.yaml`. There is no WhatsApp card in the
   console yet.
2. Start or restart YBM.
3. Follow the bridge log: `.\scripts\ybm.ps1 logs whatsapp -Follow` on Windows, or
   `./backend/.venv/bin/ybm logs whatsapp --follow` on macOS/Linux.
4. Scan the QR code from WhatsApp under Settings, Linked Devices.
5. Add your number to `channels.whatsapp.allowed_numbers` as E.164 digits without `+`, such as
   `"15551234567"`, then restart.

The linked session persists under `.agent_control/whatsapp_auth/`. An empty allowed-number list
denies every message. Consider testing with a secondary number, and never commit a real number or
session data.

## Common Windows operations

```powershell
.\scripts\ybm.ps1 status
.\scripts\ybm.ps1 logs backend -Follow
.\scripts\ybm.ps1 logs worker -Follow
.\scripts\ybm.ps1 backup
.\scripts\ybm.ps1 check-updates
.\scripts\ybm.ps1 package-extension
.\scripts\ybm.ps1 stop
Invoke-RestMethod http://127.0.0.1:8765/health
```

To debug one service in isolation, stop YBM and start it by hand from the repo root, for example
`backend\.venv\Scripts\python -m agent_control.cli run-worker`.

## Local data

| Path | Contents |
|---|---|
| `.env` | Local tokens and provider keys |
| `config/config.yaml` | Local settings and access policy |
| `.agent_control/agent_control.db` | SQLite task, message, approval, and audit state |
| `.agent_control/workspaces/task_<id>` | Per-task generated files |
| `.agent_control/logs/<service>.jsonl` | Structured logs with secret redaction |
| `.agent_control/browser/screenshots` | Browser screenshots |
| `.agent_control/computer_use/screenshots` | Desktop screenshots |
| `.agent_control/coding_sessions` | Coding-agent session state |
| `.agent_control/adapters` | Generated adapter proposals, never auto-loaded |
| `.agent_control/whatsapp_auth` | WhatsApp linked-device credentials |
| `.agent_control/browser/chrome-profile` | The Chrome profile YBM uses, with the sign-ins made in it |
| `.agent_control/secrets/vault.json` | Encrypted secrets and the logins it made |
| `.agent_control/memory` | Readable copies of what it remembers and of each project |
| `.agent_control/jobs`, `.agent_control/monitors` | Reports of long jobs, and the scripts its monitors run |
| `.agent_control/skills`, `.agent_control/inbox` | Skills you add or it learns, and files you sent it |
| `.agent_control/backups`, `.agent_control/exports` | Output of `ybm backup` and `ybm export` |

All of these paths are private and ignored by Git. Use
[DATABASE_INSPECTION.md](DATABASE_INSPECTION.md) to inspect or prune database state.
