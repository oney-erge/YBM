# Using YBM

What you see after it starts, what each page is for, and how to check that it is working. To get it
running in the first place, see [INSTALL.md](INSTALL.md).

## Your first ten minutes

1. **It starts and signs you in.** The launcher creates your config and admin token, picks a model from
   what is already on the machine (your own LocalDeploy, a running Ollama, or a provider key in your
   environment or `.env`; it never calls a paid API to choose), and opens the console already signed in.
   The model it chose is named in the launcher output and in the chat header.
2. **If no model was found,** a short wizard offers a local model or a cloud provider, verifies access,
   and makes one small completion before saving. Skipping it leaves chat unavailable until you configure
   a model under **Settings**.
3. **Choose folders.** File access is off on a fresh install. Chat offers a card with your Downloads,
   Documents, Desktop, and Pictures folders: pick the ones YBM may work in, choose **Read-only** or
   **Write with approval**, and it takes effect on the next task with no restart. It will not grant a
   whole drive, your home folder, or an operating-system folder.
4. **Try a starter.** Chat suggests three: "Organize my Downloads folder by type", "Summarize the PDFs on
   my desktop", and "Find the largest files filling up my disk". The first deliberately stops for an
   approval so you meet the approval gate straight away: it shows what it intends to move, and nothing
   moves until you approve.
5. **Read the receipt.** When a task finishes, the chat card lists what it touched, what ran, what left
   the machine, and what it is unsure of. **Tasks** keeps the full trace.

If a task needs something that is switched off, it says which switch to flip (for example "Turn on
Browser") and offers a button, instead of failing with a code.

## The console

| Page | What it is for |
|---|---|
| **Chat** | Talk to YBM. A question gets a direct reply; a request becomes a task shown inline with its approvals and receipt. Slash commands are not used here; plain `approve`, `status`, and `remember that ...` work. |
| **Tasks** | Every task, with filters and a detailed trace per task: each tool call, its result, approvals, the model calls and their cost, and timing. Completed tasks can be replayed or saved as a workflow. |
| **Insights** | How often work actually finishes *verified*, not just how often the model said it did: success rates by tool, which tools have no mechanical check yet, cost and duration. |
| **Access** | What YBM can observe, what needs your review, and what may run on its own, grouped into Off, Read-only, Write with approval, and Full access. Runtime approval gates still apply to critical operations. **Security review** (linked from here) shows what the machine is exposed to right now, from configuration and recorded activity rather than a live scan. |
| **Agent** | What YBM is made of. **Projects**: reusable folders, instructions, and success criteria. Selecting one in chat snapshots that context onto the task without granting folder access. **Memory**: durable facts it remembers, with where each came from; correct or delete any of them. **Skills**: instructions it reads when relevant (a runbook, a style guide); a skill cannot execute anything. **Tools**: the tool catalog and the capability each needs. **Workflows**: completed tasks saved as named, reusable plans; run or automate one on a cadence through the same approval and verification checks as any task. |
| **Settings** | The model (including a one-message test), per-role models, Telegram, MCP servers, computer use, voice, the VS Code bridge, the workspace, diagnostics, and the audit log. WhatsApp is configured in `config/config.yaml`, not here; see [INSTALL.md](INSTALL.md#link-whatsapp). |

The status strip in the header shows the model, Telegram, VS Code, workspace, and database at a glance.

### How much it asks

In Settings, the "Decision preference" card has three levels (`operator.autonomy_level` in `config.yaml`): 1 Ask, which asks before meaningful choices; 2 Balanced, the default, which chooses routine details and asks only when a missing fact blocks the work; and 3 Autonomous, which does not ask. At level 3 it works out what you mean from your words, says what it assumed in its first reply so a wrong guess can be corrected in a word, chooses its own methods, and approves the routine approvals a tool call would wait for (each one is recorded as the assistant's own). The older five-level `initiative_level` is still read when `autonomy_level` is not set (1-2 became Ask, 3 Balanced, 4-5 Autonomous).

Anything that would spend your money waits for you at every level: placing an order, paying, subscribing, starting a trial, filling in card details. A call with critical risk, which includes clicking in the browser and controlling the desktop, also waits, unless you set that group to **Full access** on the Access page. So for work that should not stop while you are away, both settings matter: level 3 here, and Full access for the groups the work needs, or the `/away` switch in Telegram (below), which does both for a few hours. The assistant prepares a purchase up to the payment page and asks once, with the items, seller, total with tax and shipping, the card's last four digits and the address; a yes covers that one order. On the desktop this check reads the names of the buttons in the window and of what is under the click, so a button that has no name or is only a picture is not recognised. The level never turns a tool on: access stays as configured.

### What it remembers

Both are on by default (`memory.enabled`, `memory.auto_remember`). It keeps what you say about yourself, your family, your home, your plans and your projects as facts, without being asked. A fact that stops being true is closed, not deleted ("we moved": the old address stays with the day it stopped). Everything said and answered in any chat is searchable ("what did I say about the daycare?"), and a project you work on over time has a notebook of decisions and facts that is brought back when you mention it, even weeks later. The Memory page lists the facts; "forget that" removes one.

Projects are held, not just remembered. Ask "which projects am I working on?" and it answers from an index it always has in front of it: the projects you touched in the last two weeks are active, the others are parked (still held, with their decisions, and picked up again when you mention them), and you say when one is done or dropped ("the pool is done"). "Tell me about the pool" reads that project's page: where it stands, what was decided and why, what is open, what was bought. The same pages are plain files you can open and move, under `.agent_control/memory` (`INDEX.md`, `about-you.md`, and one `PROJECT.md` per project), written again every morning and whenever a list or a page is asked for. They are copies for you to read; to change what it knows, tell it in the chat.

### Long tasks

A task ends after `operator.max_steps` tool calls (12). With `operator.check_ins` above 0 in `config.yaml`, a task that is still getting somewhere is given another 12 instead, that many times, and each time a short note goes to the chat; `/stop` ends it. A task whose latest steps only failed, found nothing or repeated earlier calls ends as before. Money, approvals and the clock for one step (`limits.task_budget_seconds`) are unchanged.

A request with several pieces of work ("read these five sites and tell me which is the shortest") is done piece by piece: you get the list first, then each piece as it is finished, then the answer. A piece that cannot be done is said to be so, and the others still arrive. "How far are you?" is answered from the record while the work goes on.

You can ask for something else at any moment. The model works on one step at a time and gives a new request its turn before long work, so a short question is answered while a long task runs; two long tasks take turns.

### Building a program

With `adapters.code_interpreter.allow_commands: true` in `config.yaml`, the assistant can build something that runs: it writes the files in the task's folder (under `.agent_control/workspaces`), runs or starts it, looks at what it does and fixes it. Each command is shown to you before it runs, unless you switched the approval for running code off or set the level or access so that it does not ask. A command runs on your computer with your rights; it is not sandboxed. Secrets in the environment and in `.env` are not passed to it, and Git pushes, package installs and deletes stay behind their own settings, checked on the command's text and on the scripts it names, which is a second line and not a guarantee. With file deletion switched on, a command that runs a script which deletes is always asked about, and neither "Allow for this task" nor away mode covers a delete. The skill "Build a program or an app and try it" (in the console's starter skills) gives the model the steps.

### When a task goes wrong

A task that fails twice in the same way, or finds nothing twice, is not repeated. The assistant works out why (what you asked, what it took for granted, which assumption was the first wrong one), then tries a different kind of approach: answering from what was said, using the part that owns the thing (the planner for a plan), fixing the call from its error, doing one small part, another tool, a short program, looking it up, or stepping back to what result would satisfy you. The same happens when it runs out of steps or is about to tell you that it could not do it: it first tries another way, a short program before anything else. It changes approach at most three times, then says what it tried, why it failed and what would unblock it. What you or a setting said no to is not tried in another way. It does not offer to hand the work to Claude Code or another coding agent; name one if you want it. If the model on your computer stops answering, the task waits and tries again for about an hour. To revise a plan it just showed you, say what you want changed ("add a short animation", "I do not see where the pictures come from"): the planner rewrites the steps that have not started and the plan stays the same plan, with its steps' details on the card.

### Long jobs, surveys and monitors

Say "all", "every", "take your time" or "overnight" and the request becomes a long job: `find all the daycares around me and compare them` is a survey that keeps going until new searches stop finding anything new, with a source for every value. "Tell me when a new device shows up on my network" becomes a monitor: a small read-only script the assistant writes, tests once, and keeps; it speaks only when something changes. A task that cannot go on ends with what was tried and the ways forward, and the goal stays open.

### Staying up

Once a day after `upkeep.hour` (8) the assistant makes a backup if the last is older than a day, once a month checks that the newest backup can be restored, and sends one morning line saying whether all is well. By hand: `ybm health`, `ybm restore-check`, and `ybm calibrate` (checks that the decision model's yes/no marks still separate what each skill expects: run it after changing the model). These three belong to the `ybm` command; `scripts\ybm.ps1` does not have them.

Changing the model, and going back. A different model behind the assistant is one setting (`llm.default_profile` and the profile it names in `config.yaml`; the decision model has its own under `decision`). After changing it, restart (`ybm stop`, then `ybm start`; in a Windows checkout `.\scripts\ybm.ps1 restart`), run `ybm calibrate`, which checks that the yes/no marks still separate what each skill expects (it exits with an error when one does not), and run a short live check (`python scripts/run_all_e2e_tests.py --budget-seconds 300`, five minutes) before relying on it; keep the old profile in the file as `fallback_profile` so a failing call has somewhere to go. To go back, put the old profile name back and restart. Going back to an earlier release of the assistant itself: `ybm backup` first (it keeps the database, `config.yaml`, `.env` and the vault in one zip under `.agent_control/backups`), then, in a source checkout, check out the earlier tag (`git checkout v0.1.8`) and restart as above. A newer release may have added tables or columns to the database; if the earlier one does not start on it, put the database from the backup back (stop first with `ybm stop`) and start again.

Research jobs default to 60 pages and can be configured up to 1,000. A request above the configured limit is refused with the limit rather than silently reduced. Reports are saved locally as Markdown and, when creation succeeds, Word. A send with an uncertain result is not automatically repeated; ask YBM to send the saved report again if needed. Review the sources and claims before relying on the report.

## Projects and recurring work

In **Agent -> Projects**, create a project with folders, instructions, and success criteria. Use
**Edit** to record corrections for future tasks. **Open project chat and history** opens a separate
conversation; a reply to one project's clarification cannot resume another project's task. General
chat remains separate. Project questions go to the worker so it receives the project's context.

New tasks snapshot the project's instructions. Editing or deleting a project does not rewrite past
tasks or schedules. Folder paths are context, not permission: grant the required access in **Access**.
The history view is task history, not automatic retrieval or learning from all previous outcomes.
For project-specific corrections, edit the project's instructions; global Memory remains separate.

In Telegram you can do the same without the dashboard: after a task finishes, say `save that as a workflow called weekly report`; `my workflows` lists them; `run weekly report` runs one again (a workflow that takes parameters is run with `run <name> with folder=Downloads`). A message is only treated as a workflow command when it names a real workflow, so `run the tests` is still an ordinary request, and a run goes through the same approvals as any task.

From a completed task's trace, choose **Save as workflow**. In **Agent -> Workflows**, choose
**Automate**, fill any parameters, select a project if desired, and set a cadence and timezone.
Supported cadences are `daily`, `weekly`, `every day`, `every week`, or `every N minutes/hours/days/weeks`
with N from 1 to 9999, or days of the week and a time: `every monday at 09:00`, `every monday and thursday at 18:00`,
`every weekday at 08:30`, `every weekend`, `daily at 07:00` (the Telegram chat and the schedule tool also take
"every Monday at 9am" and store it in that form). Use an IANA timezone such as `America/Chicago` or `UTC`. The first
run of an interval is one interval from creation; a schedule with days fires on the next matching day, and every
daily or weekday schedule keeps its local time across daylight-saving changes.

The Automations card shows the next due time, status, failure count, and a link to the last run and
receipt. **Pause** stops future runs; **Resume** restarts the trigger and clears the failure streak
(time-based schedules start a new interval from now); **Delete automation** removes the schedule from
this list. Already-created tasks retain their state. A run waiting for work or approval prevents
overlapping runs of the same schedule. Every run
still uses the normal policy, approvals, and verification pipeline. YBM must be running for scheduled
work to start. Schedules retain the workflow parameters and project context captured at creation;
recreate a schedule to use changed parameters or project instructions.

To process incoming files, first complete a task on an example file. In **Save as workflow**, turn that
file's exact input path from the task trace into a parameter such as `input_file`. In **Automate**,
choose **When a file changes**, enter the inbox folder, select that parameter, and choose extensions
and a settling delay. YBM fills this parameter with each changed file's path; other parameter values
and project instructions remain as saved. This repeats the recorded tool steps; it does not ask a
model to invent a new workflow for each file.

The watcher observes top-level regular files of 1 byte to 10 MB in an inbox with at most 500 entries.
Existing files form its baseline; new or modified files must remain unchanged across polls for the
settling delay. The scheduler's polling interval also affects response time (30 seconds by default).
Files run one at a time. Pending observations survive restarts and collect while a prior task waits
for approval. Repeated observations do not create duplicate runs. After a file has triggered a task,
rewrites with identical content are also deduplicated.
YBM artifact outputs, symlinks, hidden files, temporary downloads, and subfolders are excluded.

Folder observation requires currently permitted filesystem read access; adding a project folder does
not grant it. A revoked permission or scan error appears on the automation card and prevents a new
run until corrected. Every actual workflow tool call still uses its normal approval and access checks.
The chat shows which file triggered a task, and its trace records the observed file fingerprint.
The input remains a live path: editing it after task creation can change what the approved workflow
reads. Replay a failed task from its trace to retry that version's work; resuming a watcher handles
future changes and any pending files rather than automatically retrying failed tasks.

Polling coalesces changes to the latest observed state of each path. A file created and deleted between
polls, or transient versions overwritten before observation, cannot be recovered. Recursive watching,
multi-file batch reports, version snapshots, and explicit exclusion rules are still future work.

For document comparisons, provide two or more supported source files and explicit criteria, for
example: `Compare these two proposals by cost and timeline; create a spreadsheet and evidence report`.
The current tool extracts literal keyword matches into XLSX and Markdown. It does not evaluate which
proposal is best. Review the source locations, missing matches, and extraction-limit notices before
using the result. Supported formats and limits are in [CAPABILITIES.md](CAPABILITIES.md#document-comparison).

## Approvals

Anything consequential stops and asks, showing what it will do before it does it. An approval belongs to
one task, one tool, and one exact request; it expires, and it is used once. Changing the request or
replaying the approval fails closed. When a task needs several approvals for related changes it asks
once with the whole list. Approve in the console, or on Telegram with the inline buttons or by replying
`approve`. The task waits for a day while others go on; after that the approval expires and the task is
marked blocked. A purchase, and a click on the screen, are only good for 15 minutes.

**Full access** runs a group's ordinary calls without asking, including clicks in the browser and control of the
desktop. It does not skip a payment, or the approval a tool declares for one operation, such as installing an MCP
server, promoting generated code, or running generated Python. At level 3 of the decision preference the assistant
grants those declared approvals itself and records it; a payment still waits for you. See [CAPABILITIES.md](CAPABILITIES.md) and the [threat model](THREAT_MODEL.md).

## Undoing a move

After YBM moves or renames files, you can put them back. In the console, press **Undo** on the task's receipt. On Telegram, send `undo that` (also `undo`, `revert`, `put them back`, or the `/undo` command), or press the Undo button under the task's result. YBM records where every file came from, so a file that was moved twice goes back to where it started. The move back is a new task and asks for approval like the first one did.

It never overwrites. A file that is no longer where YBM left it is skipped, and a name that is taken is saved as a copy. Folders that the move created are removed only if they are empty. A task keeps at most 300 moves. Undo covers moves and renames only: it does not restore a deleted or edited file.

## Check that the whole chain works

This proves intake, classification, persistence, the worker, tool execution, the audit trail, and result
delivery are all connected. It needs a working model and nothing else.

```mermaid
flowchart LR
    M["message"] --> C["Concierge classifies"]
    C --> T["task persisted"]
    T --> W["worker picks it up"]
    W --> X["Operator calls a tool"]
    X --> R["result back to the channel"]
    R --> A["audit trail + trace"]
```

1. Start YBM and open the console (the launcher does both).
2. In **Settings**, press **Send a test message to the current model**. It must pass; all text is
   processed by it. General chat uses classification; project messages go directly to the task worker.
3. In **Chat**, ask `what can you do?`. It answers directly and creates no task.
4. Ask `what tasks are running right now?`. It creates a task that calls `task.status` and replies.
5. Confirm: **Tasks** shows it reaching `completed`; `ybm trace-task <task_id>` (Windows wrapper:
   `.\scripts\ybm.ps1 trace <task_id>`) lists the tool call and its result; **Settings -> Audit** shows
   the classification and task-created events.

For a task that produces files, grant a folder first (above) and try
`create a hello world web app and launch it`. Expect a localhost preview URL plus files under
`.agent_control/workspaces/task_<id>`. The Operator chooses its own tool sequence each run, so judge the
result, not the route.

### Telegram

Telegram adds real channel intake. You need a BotFather token and your Telegram user ID and chat ID.

1. Add `TELEGRAM_BOT_TOKEN=...` to `.env`, or paste the token in the **Telegram** card under Settings,
   which verifies it before saving.
2. Enable Telegram, add your user ID and chat ID to the allowlist, and save. An empty allowlist denies
   every message.
3. Restart YBM so the Telegram intake process starts.
4. Send `what tasks are running right now?` to your bot, then `/tasks`.
5. Confirm the reply comes back in the same chat and **Tasks** shows the task completing.

**The live card.** With `channels.telegram.live_card: true`, a task that uses the screen or a browser shows one message with a picture of what it is looking at, changed while it works, with Pause and Stop under it. It does not make the phone buzz, and it goes away when the answer arrives. Password boxes of the window in front are blacked out before the picture can be sent; if the window's controls cannot be read, the desktop picture is not sent at all. The pictures pass through Telegram's servers, and a chat with a bot is not end-to-end encrypted, so it is off until you turn it on.

**Away mode.** `/away` (or `/away 6` for six hours) is for work that should not stop while you are out. Until the time is up, you send `/back`, or you use the computer's mouse or keyboard again:

- tasks from that chat do not stop to ask you a question. This alone approves nothing;
- the access groups listed in `channels.telegram.away_groups` are used without an approval, critical actions included. Choose them once, for example `[browser, desktop_control]`. With the list empty, actions that need an approval still wait for you;
- the computer and its screen are kept awake, so it does not lock itself. Anybody at the keyboard can use it in that time;
- an approval you are asked for stays open until the time you gave, not the usual day. A purchase still expires after 15 minutes.

Spending money still waits for your yes, sending mail still asks, and a group that is turned off stays off.

**Gaming mode.** The model that runs the assistant sits in the video memory of the machine you may also play on. Tell it so in the chat
("I'm about to play a game", "gaming mode", "free up the GPU") and it unloads the model at once (through LocalDeploy) and loads nothing
again, not for a message, not to warm up, not for a scheduled job, until you say you are done ("I'm done gaming", "gaming mode off").
Messages you send meanwhile get one reply saying it is waiting, and are listed when you come back so nothing is silently dropped. It only
ever turns on because you said so. A task that is running is finished first. Needs a LocalDeploy whose `/models/free` also stops the
llama.cpp server (LocalDeploy pull request 98); with an older one the assistant says the language model is still running.

#### Watch a task from your phone

The live page shows the tasks of your chat: what each is doing, the newest picture from its screen or browser step, and Pause, Resume and Stop. It is off until you give it an address, and it is not the admin console: it runs on its own port and serves nothing else.

1. Install Tailscale on the computer and on the phone, sign both into your account, and enable HTTPS certificates for your tailnet.
2. On the computer run `tailscale serve --bg 8770`. It prints an `https://...ts.net` address that only your own devices can open.
3. Put that address in `channels.telegram.live_page_url`, keep your chat id in `allowed_chat_ids`, and restart.
4. While a task runs, tap Watch under its progress message.

**Clicking and typing.** With `channels.telegram.live_page_control: true` and desktop control switched on, a tap on a picture of the desktop clicks that spot on the computer, and a box under the page types text. This works only while the task is paused, or waits for your answer or approval, and nothing else is running, so that you and the assistant do not move the mouse at the same time. A tap is taken only on the newest picture, and only if it is less than a minute old: otherwise the page takes a new one and you tap again. It needs a page opened from the chat within the last hour. Switching desktop control off ends it at once. Each tap is recorded; what you type is not.

Every request is checked against what Telegram signed for your bot, so the address alone shows nothing. Do not open it to the Internet (`tailscale funnel`): there is no reason to.

## If something stalls

Commands here use the `ybm` CLI; [INSTALL.md](INSTALL.md#runtime-interfaces) gives the exact path or
Windows wrapper command for your install.

| Symptom | Check |
|---|---|
| Message ignored | The allowlist. An empty one denies everything. |
| Chat says no model is configured | Settings, **Model**. Add a local endpoint or an API key. |
| Task stuck in `received` | Is the worker running? `ybm status` (Windows wrapper: `.\scripts\ybm.ps1 status`). |
| Task `awaiting_approval` | Approve it in the console, or on Telegram. |
| Tool "denied" or "blocked" | The capability is off. Follow the card in chat, or see Access and [CAPABILITIES.md](CAPABILITIES.md). |
| The console asks for a token | Run the launcher again (it opens a signed-in console), or `ybm admin-url` for a link, or copy `AGENT_ADMIN_TOKEN` from `.env`. |
| Anything else | `ybm trace-task <task_id>` and `ybm logs worker --follow`, then `ybm doctor`. |

`ybm doctor` checks the runtime, ports, model, and the capability configuration and says what to fix.
Stop everything with the command for how you started it: `run.bat stop` or `./run.sh stop` from a checkout,
`.\scripts\ybm.ps1 stop` in the install folder for a Windows installer copy (the MSI and `Install-YBM.bat`),
or `ybm stop` on macOS and Linux. The two Windows and cross-platform supervisors are separate, so
`ybm stop` does not see services the PowerShell wrapper started.
