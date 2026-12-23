# Capabilities

What YBM can do, and what has to be switched on first. See [ARCHITECTURE.md](ARCHITECTURE.md)
for how it fits together and [THREAT_MODEL.md](THREAT_MODEL.md) before enabling anything
high-impact.

## How access works

Every tool declares a **capability**. A capability is off until you enable it, and each one has
its own risk ceiling and approval setting.

```mermaid
flowchart LR
    T["Tool call"] --> C{"Capability<br/>enabled?"}
    C -->|no| D["denied"]
    C -->|yes| R{"Risk within<br/>ceiling?"}
    R -->|no| D
    R -->|yes| S{"In scope /<br/>allowlist?"}
    S -->|no| D
    S -->|yes| A{"Approval<br/>required?"}
    A -->|yes| H["wait for human"]
    A -->|no| X["execute"]
    H -->|approved| X
```

Five capabilities ship enabled: `agent.core` (YBM's own built-in helpers), `telegram.receive`, `telegram.send`,
`llm.generate`, and `dependencies.install`, which `ability.acquire` uses to fetch a curated add-on (a voice, speech
recognition, ffmpeg, a vision model). The pip tool that shares that capability stays off (`adapters.dependencies`).
**Everything else starts off** - including all filesystem, terminal, browser, desktop, and
network access.

Set access from the admin console's **Access** page, which groups capabilities into four modes:

| Mode | Means |
|---|---|
| **Off** | Tool is unavailable |
| **Read-only** | Read operations only |
| **Write with approval** | Writes allowed, each one pauses for a human |
| **Full access** | Writes allowed without per-call approval |

Changes to access, folders and the model take effect on the next task: the worker, and the Telegram
and WhatsApp intake, follow `config/config.yaml` and `.env` while they run, so nothing needs
restarting. (Changing a channel's own token does; see [Known limits](ROADMAP.md#known-limits).) A
config that enables only `filesystem.write` keeps working: being allowed to change files implies
being allowed to look at them.

> "Full access" runs that group's calls without asking, critical ones such as desktop control included. It does **not**
> bypass a payment, or an approval that a tool declares for a specific operation (installing an MCP server, promoting
> generated code, running generated Python). At the Autonomous level the assistant grants the declared ones itself, on the
> record; a payment always waits for you. See [THREAT_MODEL.md](THREAT_MODEL.md).

## Tools

### One table from many files or pages

`document.manage` with `ask_each` reads every file of a folder (or every page that a web page links to), asks the local
model the same question about each one alone, and gives one table: up to 300 files or 100 pages and 8 columns in a call,
sorted and added up by code, saved as CSV or Excel where the request says. It names what it could not read. Pages need
`network.http` without an approval for each read, and are read with the checks of `http.request`.

### Document comparison

`document.manage` with `compare_documents` accepts 2-12 distinct PDF, UTF-8 text, Markdown, CSV, TSV,
or JSON files and 1-30 criteria (at most 300 characters each). Each source is limited to 10 MB.
Extraction stops at 40,000 characters or 100 PDF pages per source and reports truncation. Corrupt PDFs,
PDFs requiring a password, and empty or scanned PDFs without extractable text fail visibly; OCR is not included.

The output is an XLSX evidence table and a Markdown report. Matching is literal keyword overlap,
not semantic comparison, scoring, or a recommendation. A missing match does not establish that a
document lacks the information. The report includes source paths, SHA-256 fingerprints, and excerpt
line locations in the extracted text. Input documents are treated as untrusted content.

Both output names are reserved without overwriting existing files. Verification checks each output's
hash and the workbook's requested dimensions; it does not establish semantic accuracy or full Office
application compatibility. Creating these artifacts requires filesystem write access and the normal
approval policy. Adding a source folder to a project never grants that access.

### Catalog

| Tool | Capability | What it does |
|---|---|---|
| `filesystem.manage` | `filesystem.read` for looking, `filesystem.write` for changing | Inspect, search, describe, organize, and rename files inside allowed roots. Builds a manifest first, then applies only approved moves/copies. Rejects path escapes. The read operations (`inspect_folder`, `search`, `read_file`, `organize_plan`, and the other lookups) run under `filesystem.read`, so **Read-only** access genuinely lets it look without being able to change anything; moving, copying, renaming, writing and opening a file need `filesystem.write`. |
| `workspace.manage` | `filesystem.write` | Per-task workspace under `.agent_control/workspaces/task_<id>`: prepare, write files, materialize a static app, serve it on localhost. |
| `document.manage` | `filesystem.read` for reading, `filesystem.write` for creating | Inspect/extract documents and summarize PDFs (read), compare supplied documents into an evidence spreadsheet and report, put one question to every file or page (`ask_each`), or create Word and Excel files and create and update PowerPoint files (write). The comparison preserves matching passages; it does not manufacture a score or recommendation. |
| `adapter.factory` | `filesystem.write` | Scaffolds a reviewable adapter proposal when a needed tool doesn't exist. Never auto-loaded. |
| `code.interpreter` | `terminal.run` | Run or generate-and-run Python. Local subprocess by default; optional Docker sandbox for untrusted code with network off and memory/CPU/pid limits. With `adapters.code_interpreter.allow_commands` (off by default): write and edit files in the run's folder, run shell commands and keep a program running (on the host, not in Docker). |
| `coding.agent` | `terminal.run` | Session-backed Codex, Claude Code, and GitHub Copilot CLI runs with durable session files and restart-safe completion. |
| `mcp.client` | `terminal.run` | Discover, health-check, and call configured external MCP servers. Can install a new stdio server config. |
| `browser.open` | `browser.open` | Open URLs, search, summarize pages, inspect tabs, screenshot. |
| `browser.control` | `browser.control` | Navigate, click, fill forms, close tabs. |
| `computer.use` | `desktop.control` | Windows-only. `observe` returns a screenshot plus UI tree; `act` does one click, key or text entry; `run_goal` runs a bounded mouse/keyboard loop (30 steps by default) and stops when an action keeps changing nothing. See the limits below. |
| `vscode.copilot_terminal` | `vscode.write_files` | Queue a Copilot prompt into the VS Code terminal, with a local Copilot CLI fallback. |
| `vscode.terminal_command` | `vscode.write_files` | Queue a shell command into the VS Code terminal. |
| `http.request` | `network.http` | Call allowlisted HTTP APIs, injecting vault secrets at call time without logging them. |
| `web.search` | `network.http` | Search the web and get title/URL/snippet results back as data; the Operator follows up with `http.request` to read a page. Results are treated as untrusted content. |
| `dependencies.install` | `dependencies.install` | Install allowlisted Python packages into a per-task directory, never the system environment. Installing asks for approval in every access mode; at the Autonomous level the assistant grants it itself, on the record. |
| `ability.search`, `ability.acquire` | `agent.core`, `dependencies.install` | Find out what this machine can do, and fetch a curated add-on that a request needs (files checked against their hash, or a winget or Ollama download). Asks for anything of 500 MB or more and for anything that installs a program. |
| `image.describe` | `agent.core` | Look at a picture with a vision model through LocalDeploy, after an approval. Off unless `vision.enabled`. |
| `audio.transcribe` | `agent.core` | Turn an audio file into text. Needs speech recognition, which `ability.acquire` can fetch. |
| `plan.manage` | `agent.core` | Draft, revise, show, start and update a plan whose steps have an owner. Off unless `plans.enabled`. |
| `schedule.manage` | `schedule.manage` | Create, list, pause, resume, delete, and run recurring schedules. |
| `job.manage` | `agent.core` | Start and control work that takes hours, after an approval: `start_research` (up to 1000 pages, a cited report), `start_investigation` (read-only checks of this computer and network to work out why something does not work), `start_survey` (find every one of something in a place, with a source for every value, until new searches stop finding anything new), `start_watch` (a folder, a web page, or a script the assistant wrote and tested, speaking only on a change); `status`, `pause`, `resume`, `stop`. Off unless `jobs.enabled`. |
| `mail.manage` | `network.http` | The assistant's own mailbox: status, list, read, follow a confirmation link, draft, and send after approval. Off unless `mail.enabled`; the password is read from the vault. |
| `memory.manage` | `memory.manage` | Remember, list, search and forget structured facts. `search` finds what is known and what was said or answered about something in any chat, with dates; a fact that stopped being true is shown with when. |
| `system.inventory` | `system.inventory` | Read-only questions about this computer: installed games and apps, free disk space, hardware, Windows desktop displays, and finding a file by name or content (Windows Search; only files in readable folders are returned). Display enumeration does not discover network TVs or verify playback. Off by default; enable it under `capabilities`. |
| `tts.synthesize` | `tts.synthesize` | Text to speech. |
| `artifact.deliver` | `telegram.send` | Send a generated file or screenshot back to the chat. |
| `knowledge.search` | `agent.core` | Keyword-overlap search across a folder of your documents. Not embeddings. |
| `persona.manage` | `agent.core` | Read/update the global preference document injected into every Operator prompt. |
| `skills.use` | `agent.core` | List and load user-droppable skill instructions. |
| `task.status` | `agent.core` | Active tasks, background sessions, and what's waiting on approval or external work. |

## Channels

| | Telegram | WhatsApp | Web chat |
|---|---|---|---|
| Default | **off** (turn on, add a token) | **off** | on |
| Setup | BotFather token + allowlist | QR link a number | none |
| Text | ✅ | ✅ | ✅ |
| Slash commands | ✅ | ❌ | ❌ |
| Inline approve/reject buttons | ✅ | ❌ | ✅ |
| Voice transcription | ✅ | ❌ | ✅ |
| File / screenshot delivery | ✅ | ❌ | ✅ |

Plain-text `approve`, `status`, and `remember that ...` work on every channel. Telegram's `/` menu offers `/status`, `/tasks`, `/stop`,
`/undo`, `/passwords` (logins it made for you), `/screenshot`, `/away` and `/back` (work without asking for a few hours) and, when plans are on, `/plan`.
With `channels.telegram.live_card` on, a task that uses the screen or a browser shows its pictures in one message with Pause and Stop.

## Not implemented

- Direct GitHub Copilot **Chat panel** capture - no stable public API exists. Copilot routing
  goes through the VS Code terminal or the CLI fallback instead.
- Persistent editable config for every advanced adapter field.
- A single unified process supervisor: Windows `scripts\ybm.ps1` and the cross-platform `ybm`
  command are both complete, but they're two implementations.

## Platform limits

- **Desktop screenshot/control is Windows-only.** Everything else - filesystem, browser, code
  interpreter, MCP, scheduling, coding agents, web chat - runs on Linux, Windows, and macOS in CI.
- `scripts\ybm.ps1` is Windows-only; other platforms use the `ybm` command.
- `browser.*` sees only Chrome tabs on the configured DevTools debugging port (default `9222`).
  Ordinary Chrome windows launched without it are invisible to the adapter.
- `computer.use run_goal` works best with a model endpoint that accepts OpenAI-compatible image payloads. When a picture is
  refused, it goes on from the window list and the accessibility tree alone.
- **Desktop clicks miss.** The list of Windows elements does not load, and Qwen3.5 answers with positions on a 0 to 1000 scale, which are
  used as pixels. Each step also starts without a record of the steps before it. Both are in the first step of
  [the plan](PLAN.md#6-the-steps-in-order).
- VS Code terminal stdout capture needs VS Code shell integration; without it the bridge records
  dispatch only.
- WhatsApp's privacy-preserving **LID** addressing hides some senders' real numbers, and there's
  no way to resolve one back. Those senders can never match `allowed_numbers`; the audit trail
  labels this `lid_jid_no_resolvable_number` so it doesn't read as a config mistake.
