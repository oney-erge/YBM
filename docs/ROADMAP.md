# Roadmap

What is built, what is next, what is deliberately not on the list, and the limits that exist today.

[PLAN.md](PLAN.md) is the one plan: what the assistant must do, what stops it today, and the work in order, from a click that lands to one engine that keeps working
until the goal is reached. [DESIGN.md](DESIGN.md) says where each kind of thing lives and how a change may touch it. The earlier plans
are in [archive/](archive/). The feature list below remains the broader backlog; proposed behavior in a plan is not yet an implemented capability.

The spine every item serves:

**Plan -> Approve -> Execute -> Verify -> Receipt**

And the three jobs that have to be excellent:

1. Safely organise and change files on your actual computer.
2. Do browser and desktop work, asking before anything consequential.
3. Run a long multi-step task and prove afterwards exactly what happened.

## Built

- **Finds a way, and says what it proved.** A search says how hard it looked ("I looked through all 250,804 folders ...") or that it
  ran out of time; "it is not there" is only said when a read of the very path failed or a search finished. What a task has proven,
  and which search to try next, is read off its own history by code
  ([`orchestration/ladder.py`](../backend/src/agent_control/orchestration/ladder.py)), and shown to the model as a check entry, never
  as a prompt change.
- **A task does not end on its first dead end.** When the model says it is blocked, its steps run out, its answer is turned down twice
  or its answer is "I could not", the task goes on in another way, a short program first, up to three times
  ([`orchestration/guards.py`](../backend/src/agent_control/orchestration/guards.py)). A no from the owner or from a setting is not
  tried by another road.
- **Big requests are done piece by piece.** A long request, or one naming several places, is written down once as up to eight pieces.
  Each is done by the ordinary loop with its own steps, checked by itself and told when it ends; one that cannot be done does not stop
  the others ([`orchestration/work_order.py`](../backend/src/agent_control/orchestration/work_order.py)). Short requests cost no
  extra call.
- **Work that changed something is looked at again.** Before such an answer is accepted, the files it changed or named are opened, the
  folders listed and a started page asked for, and the Auditor judges by that
  ([`orchestration/proof.py`](../backend/src/agent_control/orchestration/proof.py)).
- **Answers a person can read.** A bare value or a tool's own wording is said as a sentence, a quoted title or name must be in something
  the task saw, a long step re-sends its progress line with the time, and every file a task changed is compared with the places the
  request named.
- **Open web reads.** With `adapters.http_request.allow_public_reads`, `http.request` reads any public page (GET and HEAD, redirects
  checked hop by hop, never this computer or its network) and hands the model the exact page title and readable text.
- **A permanent check that it still does what was asked.** `--suite vision` runs Oney's own examples (Steam games, find a file, read
  five sites, build and run an app, a script-only answer, Claude Code on request, parts, memory, an honest "I can't") live on the real
  bot before a release. It is frozen like the held-out suites.
- **Ask once, not thirty times.** Organising 128 files used to ask 128 times, because the only batching
  primitive failed any call that needed approval. A parallel batch is now pre-flighted through the
  policy engine and the user gets one approval listing every call; each call still has its own approval
  bound to its exact request, so authority does not widen. How it works:
  [ARCHITECTURE.md](ARCHITECTURE.md#decisions-decide-can-return).
- **Continuity.** If the process dies or the machine reboots, a task resumes instead of being lost; an
  ambiguous in-flight write is never silently retried or skipped, it asks. How it works:
  [ARCHITECTURE.md](ARCHITECTURE.md#task-states).
- **A first run with nothing to enter.** The launcher creates the config and admin token, picks a model
  from what is already on the machine, signs the console in, and offers to grant a folder; access,
  folders, and the model apply to the next task without a restart.
- **Editable projects.** Save folders, instructions, corrections, and criteria; open a project-specific
  chat and history. New tasks capture that context without granting file access. Existing tasks and
  schedules keep their original context when a project changes.
- **Recurring saved workflows.** Schedule a recorded workflow with parameters, timezone, and optional
  project context. Inspect the next run and last receipt, pause, resume, or delete it. Approval waits
  cannot pile up overlapping runs or block unrelated schedules.
- **Document evidence exports.** Compare literal passages across supported documents into XLSX and
  Markdown, with source fingerprints, extraction limits, collision-safe filenames, and output checks.
  This is an evidence collection tool, not a semantic ranking engine.
- **Folder-triggered workflows.** Bind a saved workflow's input-file parameter to an inbox. New or
  changed files settle before they run, one at a time. Observations survive restarts; task creation
  and event acknowledgement share a transaction. Normal approvals apply, and registered artifact
  outputs are excluded to prevent feedback loops. Read access is checked on every poll. See
  [USING.md](USING.md#projects-and-recurring-work) for the top-level polling limits.

## Backlog: proposed, not built

What is left to build, in order, is [PLAN.md](PLAN.md#6-the-steps-in-order). This list is the broader backlog of features that make YBM useful every week: proposed, not
implemented. Prioritize a complete user outcome and measure repeat use after a real task. The differentiator to validate is a local work system that keeps project
instructions, produces reviewable deliverables, and repeats successful work with receipts.

| Priority | User-visible feature | Completion condition |
|---|---|---|
| 1 | **Whole-batch inbox reports:** drop several related files and get one combined result. | Add reviewed multi-file bindings, version snapshots, exclusion rules, and recursive watching. Current inbox triggers persist and deduplicate observed changes, wait for stable files, recover after restart, and show the triggering file, but process files separately rather than combining a batch. |
| 2 | **Decision-ready comparisons:** an evidence-backed recommendation using the user's rubric. | Extract typed facts with source page/section citations; label missing and conflicting evidence; let the user set weights; recompute scores deterministically; export a readable report. Evaluate against reviewed documents, including misleading numbers and scanned files. Current keyword tables do not meet this bar. |
| 3 | **One complete connected-work flow:** import selected work documents, prepare a deliverable, and draft its handoff. | Choose one ecosystem based on pilot users; implement OAuth, least-privilege scopes, secure token storage, refresh/revocation, account selection, and reviewed sends. Existing MCP/HTTP primitives are not a finished connector experience. |
| 4 | **Explicit browser/file handoff:** act on exactly what the user selected. | Show the selected tab or file, capture its identity and context, detect stale selections, and confirm destinations before consequential actions. Generic browser control is not this workflow. |

Built since this list was written (11/20): **recoverable file work**, where `/undo` and the console's Undo button restore a move, with the manifest kept; **reviewed project memory**,
in part, where projects, their notes, hooks and readable files exist and are answered from an index ([the earlier plan, section 5](archive/PLAN_2026-11-19.md)); what is
missing is asking before a correction is retained.

Ship each vertical slice with a short guided example and a real-stack integration test. Track time to first usable artifact, verified completion, corrections per task, repeat
workflow use, and retained weekly users. Do not use tool count or a scripted demo as evidence that users will prefer YBM.

Proof, still open: **screenshots as evidence** (capture the screen before and after a consequential browser or desktop action and attach it to the receipt; today that work leaves
no visual record), and **check the goal, do not infer it** (`fulfillment.py` still infers success from the wording; [PLAN.md](PLAN.md) E6 is the change). Smaller and real: a WhatsApp card in
Settings (QR pairing and the allowlist), and a human clean-machine pass of the installers on Windows, macOS, and Linux.

## Not doing

- **An embedding stack by default.** Start project retrieval with explicit corrections and provenance.
  Add semantic retrieval only when measured recall failures justify its dependency and resource cost.
- **Multi-agent runtimes** (gateways, swarms, agent-to-agent). Feature competition; none of it makes the
  three jobs better. Splitting one request into parts that run one after another, each in its own bounded sub-loop (see Built), is not
  this: there is no second agent, no gateway, and one place that decides. The plan folds those parts into the one engine (E3).
- **A plugin marketplace.** If extensibility becomes a priority, the differentiated answer is the
  existing `adapter.factory`: "I do not know how to operate your application. I generated a connector.
  Here is exactly what it will access. Tests pass. Install it?" A hosted registry is a network-effects
  game and a supply-chain surface.
- **Keyword-triggered plans.** Plans and batches are surfaced by the model's judgment, never by matching
  on words like "plan". `config.py` records that the previous plan path "and its keyword-driven recovery
  were deleted, not just defaulted off"; rebuilding it would repeat a mistake this repository already
  made once.

## Known limits

The current list of product and engineering limitations. Completed plans and review snapshots live in
Git history and [archive/](archive/), not here.

### Security boundaries

- **Indirect prompt injection remains possible.** Tool results, web pages, documents, and MCP output are
  untrusted. Runtime capability policy, allowlists, workspace boundaries, and one-shot approvals limit
  impact. Operations that return content this machine does not control are labelled
  (`ToolDefinition.operation_content_trust`), and the Operator prompt wraps that content in an explicit
  `[UNTRUSTED CONTENT ...]` fence, neutralised first so a payload cannot forge a fake boundary. This is a
  textual mitigation, not a guarantee: the deterministic suite covers the fence's mechanics, but only a
  live model can show whether it declines a given injection. See the [threat model](THREAT_MODEL.md).
- **Redaction is pattern-based.** Known secret fields, configured secret values, and provider-token
  shapes are redacted. A novel high-entropy secret with no recognizable name or prefix may pass through.
  Entropy scanning is off because it would also hide hashes, UUIDs, and generated identifiers.
- **The MCP server intake has no gate or audit trail of its own.** Any MCP client set up to start the stdio server can create tasks
  with the configured capabilities and answer an open question, including the one asked after an interrupted write. Only a program on
  this machine can start a stdio server; a default-off switch would have broken existing setups, so none was added (see DESIGN.md D8).
- **YBM is single-operator software.** It is not a hardened multi-tenant or Internet-facing control
  plane. Keep the backend and preview servers on loopback and use an admin token when the bind host is
  broader.

### Behavior still needing live validation

- The project/comparison/automation flow has a browser test using the real API, SQLite, worker,
  approvals, and file adapter with scripted model decisions. It does not demonstrate that a live model
  selects the right tools or follows a user's comparison rubric. Live model and desktop/Office checks
  remain necessary before advertising that reliability.

- The Auditor checks grounding and objective completion, but does not reliably challenge an implausible
  value such as a zero total for a non-empty expense file. Improving it needs a reviewed live fixture
  re-record.
- The starter suggestions have deterministic UI and worker coverage, but the wording has not been
  exercised against a configured live model.
- Voice failure paths and transcription are tested with simulated audio. A real microphone recording and
  Telegram voice note have not been transcribed end to end in the release environment.
- WhatsApp's sidecar imports and health are checked, but live QR pairing and send/receive need a real
  account.
- The live suites under `e2e/` need a Telegram account and a model, so CI does not run them. Their last pass rates are from
  19 and 20 November 2026 ([MEASURED.md](MEASURED.md)); the changes since then have only the deterministic suite behind them.

### Product limitations

- Desktop observation/control and computer-use actions are Windows-only.
- Desktop clicks miss: the list of Windows elements does not load, and Qwen3.5 answers on a scale of 0 to 1000 that is used as pixels.
  Measured on 2026-12-22: 0 of 18 land, and 18 of 18 when the prompt states the scale and the code converts it ([PLAN.md](PLAN.md#3-what-i-measured-on-1222), step E1).
- A desktop goal keeps no record of its own earlier steps, so it can repeat one, or say that it is done when it is not (E1).
- A task ends at 12 steps or 10 minutes, whichever comes first; only jobs (research, survey, investigation, watch) run longer (E3).
- YBM can write files, show a static page and run one Python script for a minute. It has no shell, no way to edit a part of a file and no program that keeps running
  while it is tested, so an app beyond that needs a coding agent today (E4).
- One task that waits for an approval holds every background job until it is answered or expires (E3).
- A receipt's "left the machine" line covers the browser and HTTP tools (`operation_egress`). Web search, MCP servers, coding agents,
  dependency installs and calls to a cloud model reach the network without appearing in it.
- A bare "no" to an open yes/no question cancels the task, unless "no" is one of the offered answers or declines a pending offer.
- WhatsApp is text-only (no buttons, voice, or artifact delivery) and uses an unofficial client.
- GitHub Copilot Chat panel responses cannot be captured through the VS Code API; the bridge and the
  CLI-based coding-agent flow are supported.
- The Windows PowerShell supervisor and the cross-platform `ybm` supervisor are separate
  implementations.
- The task worker and the Telegram and WhatsApp intake follow `config.yaml` and `.env` while they run,
  except that rotating a channel's own token needs a restart.
- The launchers (`run.*`, `scripts/ybm.ps1`) and the tray icon assume the default port 8765 when they
  probe or open the console. The backend, `ybm start`, and `ybm doctor` honour `server.port`, but if you
  change it, open the console with `ybm admin-url` rather than relying on the launcher's readiness check.
- Receipts include the Concierge's call once a task exists. A classification for a message that never
  becomes a task, and conversation-memory summary calls, have no task to attach to and are not recorded.
- Status requests cost two LLM calls. The old LLM-free keyword shortcut was deliberately not rebuilt: it
  was brittle and silently misroutable.
- Installing from a source checkout uses Node 22.22.2+ on Node 22, 24.15.0+ on Node 24, or Node 26+ to build the console, because the built
  console is not committed. Unsupported versions are warned about; versions below 22.22.0 skip the build and keep the JSON API. Release installs
  ship it prebuilt.

### Maintainability

- The changed-file lists in task metadata (`changed_paths`, `files_created`, `files_modified`, `organized_paths`) have no cap, so
  a task that touches thousands of files rewrites a growing record on every update. Claim checks read these lists as evidence, so a
  cap has to keep what they need.
- `orchestration/worker.py`, `admin.py`, and the frontend API client remain large coordination modules.
  Shared path/text helpers have been extracted, but decomposing them should be incremental and
  contract-tested rather than a release-blocking rewrite.

### Release validation

- CI installs the MSI on a clean Windows runner, provisions the packaged runtime, checks backend health,
  stops it, and uninstalls it, and the launchers are smoke-tested on Windows, macOS, and Linux runners.
  The final visual interaction with the MSI dialogs and first-run browser wizard still needs a human
  clean-machine pass before onboarding is called stable.
