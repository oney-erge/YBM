# How YBM is put together, and the rule for changing it

Written 2026-11-19. This is the map every change is measured against. The plan for what to build is [PLAN.md](PLAN.md); this file says
**where** each kind of thing lives and **how** a change is allowed to touch it. A home marked (not built) is a decision not to build it yet, with the reason in [the earlier plan](archive/PLAN_2026-11-19.md) (D3); everything else exists.
The item numbers in section 5 (D1 to D7, P1) are from that plan too.

## 1. Why this file exists

Each failure on the real bot used to be fixed where it showed up: a pattern for one wording, a hint for one tool, an alias for one model habit.
The same job then lived in five places, and the next variant came in through a sixth. On 11/19 a plain "revise the plan" failed because no one
place owned "what the model sees", "which plan this is about" or "what to do when a call keeps failing". The cure is one home per job, and a rule
that stops new work from landing outside a home.

## 2. The homes: one per job

| Job | Its home | What still lives elsewhere and moves in |
|---|---|---|
| **Reading a message** (which goal, what it does to it, how big, what is assumed) | `channels/base.py` intake, then `llm/decision.py`, then the Concierge (`llm/classifier.py`), then `orchestration/goal_routing.py` | The phrase patterns in `clarification.py`; Telegram's own pre-routing of gaming, undo, accounts, workflows and chat commands (`channels/telegram.py`); `job_start.py` and `plans/stage.py` goal-guessing; request-fact patterns where tests show the Concierge matches them |
| **What the model sees** | `orchestration/context.py`: the notes about this person and this moment, in an order of importance, with their own room | The conversation summary and the recent turns (`channels/memory.py`) and skill text pasted whole into the prompt (`abilities/context.py`), until D5b gives them a place |
| **Asking the person** | `orchestration/autonomy.py` (the levels, the money rule, whether a hand-over may be asked) and the gate in `orchestration/worker.py`: at the autonomous level a question is sent back twice and a third becomes a last step that may only answer | `orchestration/initiative.py` (a sentence in the prompt), `orchestration/asking.py` as a separate path, the hand-over offer in `orchestration/guards.py`, repeated-question recovery in `worker.py` |
| **Done, and true** | (not built as one module) the done path runs one ordered pipeline: `answer_checks.py`, then the auditor, then the fulfillment gap; merging them is a change to the path every task takes and waits for the first full live exam to show where it fails | `auditor.py`, `claims.py`, `fulfillment.py` keyword checks, `answer_checks.py`, `number_check.py`, `grounding.py`, `page_check.py` |
| **After a failure** | `orchestration/retry.py`: notice it is stuck (and, at the step limit, whether it is still getting somewhere), diagnose once, change the kind of approach, start the next attempt from a short list of what failed; then the blocker report | The evidence hints of `ladder.py` stay (they are facts about files and forms); `repeats.py` stop rules and the hand-over question for the levels that ask are still separate until D3 and D1 |
| **Remembering** | `projects_memory.py` and the `memory.manage` tool, with a readable copy under `.agent_control/memory` (`INDEX.md`, `about-you.md`, one `PROJECT.md` per project); the database still holds the notes, hooks and search | The conversation summary, `channels/profile_facts.py`, `channels/memory_learning.py`, `preference_watch.py`, `persona_learning.py`, `projects_memory.py`, `tools/memory_manage.py` |
| **Turning the model's call into a real call** | `tools/call_schema.py` with the tool's own contract in `tools/contracts.py`, checked per operation | `orchestration/call_rewrites.py` keeps only rules that carry policy; alias tables that only fix the shape of a call are deleted |
| **Long work** | `jobs/` (one runner, one `Unit`, kinds: research, investigate, watch, survey, monitors) | Nothing: new long work is a new kind of job, not a new loop |
| **What it can do** | `abilities/` (one index) and `skills/` (procedures) | Nothing: a new capability is a record in the index |
| **The phone while it works** | `channels/live_card.py` (the picture card), `channels/live_page.py` (the page behind Watch) and `channels/telegram_notifications.py` (the text line); `orchestration/away.py` (away mode) | Nothing |
| **Seeing and using the screen** | `tools/screen.py`: the picture, the numbered elements, the one conversion from the model's 0 to 1000 scale to pixels, what changed between two pictures, and the actions | The desktop goal loop stays in `tools/computer_use.py` until the engine of [PLAN.md](PLAN.md) takes it |
| **One program that starts, watches and ends the services** | `supervisor.py`, with `processes.py` for what is asked about or done to a program by its number. `scripts/ybm.ps1` and `ybm.sh` only call it | Nothing |
| **Where things are** | `places.py`: the person's folder (`config/`, `.env`, `.agent_control/`) and what came with the program. `backend/hatch_build.py` puts the second into the Python package | Nothing |
| **The local model server** | `llm/ollama.py`: where Ollama answers, what it has, the models offered to someone who has none, and the download that brings one | Nothing |
| **Getting your data out** | `export.py` (`ybm export`): what is yours, as text and JSON, with no secrets; `backup.py` is the way back, not the way out | Nothing |

**Planned, not built:** [PLAN.md](PLAN.md#4-the-design-one-engine) puts the rows "After a failure", "Done, and true" and "Long work", and the loop inside `computer.use`, into one
engine. Until its step E3 is merged the table above is the rule. From then on "a new kind of job" is no longer the way to add long work: it is a skill and a run.

Objects that already exist are reused, not paralleled: **project** (long-lived), **goal** (one thing wanted now), **plan** (dated steps),
**job** (background work), **memory fact**, **skill**. A project holds goals; a goal holds attempts (tasks, plans, jobs).

## 3. The rule: every change is Minimal or Design

A pull request that touches `backend/src/agent_control/` ticks exactly one box in its description.

**Minimal.** It fits a home above and adds none of these:

- a module;
- a database table or column;
- a config key;
- a tool or a tool operation;
- a prompt file;
- a pattern that matches wording (`re.compile` in the code that reads messages or tool calls).

It is also small: at most 150 added lines of product code. It comes with the failing case it fixes and a test. A fix for one wording is not Minimal; it is
rejected, and the home is fixed instead.

**Design.** Anything else. In the same series of pull requests it:

1. adds an entry to section 5 of this file: the problem, which home changes, what it replaces;
2. **deletes what it replaces**. What has to stay for a while is named in the entry with a day: "**Still to delete by 2027-02-01.** The old loop in
   `x.py`". Once that day has passed, no Design change is accepted until it is gone or the entry says why it stays;
3. re-records the recorded scenario fixtures when it changes a prompt, a tool schema or the workspace layout;
4. compares the same live cases before and after, and says the numbers. The entry says which of them come from a real model and what was not tried.

A change that touches no product code (docs, tests, CI, dependencies) needs no label.

## 4. What enforces it

- `scripts/check_design_change.py`, run by the `design-rule` job of CI on every pull request (seconds). It fails when no label or two labels are
  ticked, when a Minimal change adds something only a Design change may, when a Design change has no entry here, when a new entry does not say what failed,
  its home, what it replaces and deletes, and how it was measured, and when an earlier entry's day for deleting something has passed.
- `docs/design_baseline.json`: three counts that may only go down: the patterns that match wording in the code that reads messages and tool calls, the
  lines of `call_rewrites.py`, and the lines of the engine (`orchestration/` and `jobs/`). A change that lowers a count writes it down
  (`python scripts/check_design_change.py --update-baseline`) so it cannot creep back; a count goes up only in a Design change that says so. The engine's
  count may be 100 lines off before either is asked, so that a fix does not have to touch it.
- The pull request template carries the two boxes, and `AGENTS.md` carries the rule for anyone working in the repository.

## 5. Design entries

One entry per Design change, newest last. Format: **what failed**, **which home**, **what it replaces and deletes**, **how it was measured**.

### D0. The change rule (2026-11-19)

**What failed.** Fixes landed where the failure showed, so one job (reading a message, asking, deciding done, recovering, remembering) lived in several
places, and a new variant needed a new patch. **Home.** This file and the `design-rule` check. **Replaces.** The habit of a pattern or an alias per
wording. **Measured.** The counts in `docs/design_baseline.json` on the day the rule started: 100 wording patterns, 854 lines in `call_rewrites.py`.

### D5a. What the model sees (2026-11-19)

**What failed.** On 11/19 "revise the plan" failed twice. The notes about the person and the moment (the plan open in the chat, the goal, the project, what bears on
the request, today's date) were glued on behind the tool catalog and the whole was cut to one size from the end. With a catalog over the limit, the open plan, the
one thing that said what "it" was, went first; the decision preference was cut in the middle of a sentence; the last exchange was never in the prompt in full (the
rolling summary keeps the gist). The model searched the disk for a notebook. **Home.** `orchestration/context.py`; the Operator takes the notes as `situation`
and cuts only the catalog to what is left. **What it adds.** An order of importance (the date, what was said just before, the goal, the project, then what bears
on the request, with the open plan and job first inside it), shortened from the least important at a line with a note, never mid-sentence; and the last exchange
word for word (what they said, what was answered) when it was within six hours. **What it replaces and deletes.** The notes no longer travel inside `config_context`
(`_planner_context` is kept only for sub-tasks); the one-size cut of the notes is gone. **Measured.** Unit tests reproduce the failure (a 70-tool catalog and an open
plan: the plan is whole, the preference is whole, every tool is named). The live case is `cont_plan_revised_twice_stays_the_plan` in the continuity suite.

### P1. Revising a plan (2026-11-19)

**What failed.** "Revise the plan" had no operation. The Operator had to edit steps one at a time with exact field names (`position`, `title`), and on 11/19 it wrote
`step_id` and `step_text`, was refused twice, repeated the same call, and gave up; the plan it had saved never changed, and what it showed in the chat was text it
wrote on the side. The plan card showed step titles only, so even a good revision could not show "how" (the owner asked where the pictures and the animation come from).
**Home.** `plan.manage`, the planner (`plans/planner.py`) and the plan store. **What it adds.** One operation, `revise`, with one argument, the user's words: the planner
that wrote the plan is given the plan as it stands and the instruction, and rewrites the steps that have not started in one transaction (steps that started stay, the
plan keeps its id, a "Revised (version N)" line is kept with it). The plan card of a proposed plan, the plan the stage shows and `show` carry each step's detail (the
sentence that says how it will be done). **What it replaces and deletes.** Nothing is deleted: `add_step` and `update_step` stay for one small edit, and the open-plan
note now says when to use which. **Measured.** Unit tests (`test_plan_revise.py`); live, `cont_plan_revised_twice_stays_the_plan` before and after.

### D4. After a failure: try differently before giving up (2026-11-19)

**What failed.** A plan edit failed twice with the same wrong call and the task went on the way a fixed ladder goes: search the disk with other spellings, three sub-tasks
that ran out of steps, "write a Python program", then a question to the owner. Nothing asked why it was failing: the person meant the plan in the last reply, and every
attempt assumed a file. The ladder was a list of hints for finding files; the same list was shown for every kind of task. **Home.** `orchestration/retry.py`, called by
the guards before each model decision. **What it adds.** (1) Noticing in plain code: the same call failing with the same error twice, two lookups in a row that found
nothing, three failed steps, a sub-task out of steps. (2) One short model call, once for those steps, that says what the person asked, what the attempts assumed and which
assumption was the first wrong one, with a cause. (3) A kind of approach chosen by code from that cause, never one already tried, only one that fits this task: answer
from the conversation, use the part that owns it (the planner for a plan), fix the call from its error, do one small part, another tool, a short program, look it up, or
step back and say what result would satisfy the person. (4) A note in the history that says what went wrong, what to do instead and what already failed; the prompt then
shows what came before it as a short list of what failed, not as the transcript. At most three changes; then the task ends as it always did, with the blocker report.
**What it replaces and deletes.** The generic "write a short program after three failures" hint (`try_code`) and the "use a materially different method" nudge
(`alternative_after_repeat`); the evidence hints about files and forms stay. **Measured.** Unit tests (`test_retry.py`), including the 11/19 chain; live, the continuity case
`cont_plan_revised_twice_stays_the_plan` and the stuck set before and after.

### D5b-1. Projects the person can ask about (2026-11-19)

**What failed.** "Which projects are we working on?" had nothing to be answered from: the model saw a project only when a hook word of the message matched, and no project had
a hook (the small model gave none). A project was "active" forever. The notebook could be read only as five latest lines in the chat context; the owner could not open anything.
**Home.** `projects_memory.py` (projects, hooks, notes), with the tool `memory.manage`. **What it adds.** (1) Where a project stands is the calendar's, never stored: active when touched
in the last two weeks, parked after; done and dropped are the person's word (`set_project`). (2) An index in what the model always sees: one line per active project, the names
of the parked ones, a count of the finished (`orchestration/context.py`, priority with the last exchange). (3) Three operations on `memory.manage`: `projects` (active, parked,
done, dropped, with their words), `project` (one project's page: where we are, decisions, open questions, bought, steps, results) and `set_project`. (4) A readable copy
under `.agent_control/memory` (INDEX.md, about-you.md, `projects/<name>/PROJECT.md`), rewritten by the daily upkeep and whenever a list or a page is asked for; the notes stay in
the database for search. (5) Words that point to a project when the model gave none: its name, then the longer words of what was said. **What it replaces and deletes.** Nothing yet:
the hook-confirmed notebook lines in the chat context stay as the second layer until the first live comparison; the nightly rewrite of each page's "where we are" by the model
is the next piece. **Measured.** Unit tests (`test_projects_index.py`); live, project questions ("which are active", "tell me about the pool") and the switch-and-return cases.

### D6-2. Every field the model writes under a grammar has a size (2026-11-20)

**What failed.** One of the five misses of the sealed Verdict 4 exam, and the slowest live case after it, were one thing: the 9B under the JSON grammar. Where a field is
open it can write on to the 4,096-token cap (90 to 210 seconds): "I live in Dallas." waited three and a half minutes behind an invented fact `id`, and a plan, made and then
revised, lost three minutes to each of two planner calls (`cont_plan_revised_twice_stays_the_plan`, 533 s). (Correction, 11/20: the twelve-minute stall of
`v4_script_rename`, first given here as code crawling under the grammar, was the laptop in connected standby, 19:59:35 to 20:11:51 on 11/19 by Windows' power log; see the keep-awake change, #315.) The model server has one slot, so every other call waits behind such a call, and giving
up on it does not help (the server goes on writing; the next call waited 104 s). The model server's log for 11/19 shows 19 calls that ran to the cap in 2,523; nothing in
YBM's own logs said which call it was. **Home.** The output models of the structured calls (`schemas.MessageClassification`, the planner, the three jobs, the job starter, the
learning calls) and `llm/providers.py`. **What it adds.** (1) A size on every string and every list those models write under the grammar, in `json_schema_extra`, so the grammar
holds it and what is read back is not refused for its length; the sizes are the ones the code keeps after the call (25 rows a page, a quote of 300, a search of 160), and on an
optional field the size sits on the string itself, where the grammar sees it. (2) `generate_structured(..., grammar=False)`: an answer whose field cannot have a size is asked for
as JSON in words, through the path a refused schema already took; the code interpreter's script is the one that does (on the rename prompt, three tries each, it was as valid and as fast as with the grammar). (3) A warning that names the schema when a structured call
stops at the cap or takes more than a minute (`structured_call_ran_long`). (4) `tests/test_grammar_sizes.py`: every file that asks for a structured answer is listed, and every
field of its models has a size or is asked for without the grammar. **What it replaces and deletes.** Nothing is removed: it is #300's four sizes made the rule for every
structured answer. The operator's own reply stays with its per-tool schema (D6 part 1): none of its 2,362 recorded calls on 11/19 came near the cap. No recorded fixture
changes (they are keyed on the prompts, and the scripted provider takes the new argument and ignores it). **Measured.** On the live model, the same calls before and after:
classify 6.8 / 6.9 / 10.5 s and 8.9 / 6.8 / 6.1 s, a plan 32.4 s and 13.0 s, survey rows 20.2 s and 13.8 s, the fact keeper 3.9 s and 3.3 s; the server took every sized
grammar. Live after the deploy (11/20, the computer kept awake, no standby in Windows' power log): the continuity suite 11 of 11 (9 of 11 on 11/19), `cont_plan_revised_twice_stays_the_plan` 189.5 s (533 s), and no call ran to the cap in 235 (19 in 2,523 on 11/19).

### D7. Your data in open formats (2026-11-19)

**What failed.** Bar 12 says everything is kept in open formats the owner can read and move, and it was not true of most of it: the only way out was `ybm backup`, a zip of the
database with the settings and the secrets, which only the assistant can open. **Home.** A new module, `export.py`, behind `ybm export`: the one command that writes what is the
person's (messages, answers, facts with when they became and stopped being true, projects and their notebooks, plans with their steps, goals, schedules, jobs, the learned
procedures, and the readable project pages) as JSONL, JSON-lines and markdown in a new folder under `.agent_control/exports`. **What it leaves out, on purpose.** Passwords and keys (`.env`,
the vault, the logins it made), the raw record of what each tool was given and returned (it can hold a password typed into a form), logs, and the files it made, which are
ordinary files already. Only named columns of each table leave it. **What it replaces and deletes.** Nothing. **Measured.** Unit tests (`test_export.py`): the files and their
contents, and that a password in a raw message and in a tool's input appears in nothing exported.

### D8. What the September audit found that still holds (2026-12-07)

**What failed.** A governance audit on 2026-09-04 left fourteen fixes on a branch that never merged while main moved on by 326 commits. Re-checked
against today's code, these still failed: "Full write", "Full run" and "Full control" asked before every call anyway, because the global risk floor
(`approval_policy.require_approval_at_or_above`, MEDIUM) applied on top of the capability's own setting; a batch approval took its risk level from its
first call, so a critical call bundled after a high one skipped the console's extra confirmation; a batch nobody decided in time stayed in
AWAITING_APPROVAL, because the expiry sweep read only `operator_pending_call`; one uncaught error ended the scheduler for good; a request with a forged
Host header could get past the same-origin check (DNS rebinding); the sandbox health warning was inverted; secrets, the database and logs were created
with default file permissions; a backup did not include the vault salt; and the update check called GitHub on every `ybm run` with no way to turn it off.
**Home.** The homes that own each job: `policy/engine.py` and `policy/access_modes.py` (a `CapabilityPolicy.exempt_from_approval_floor` field, set only
by an explicit Full Access choice), `orchestration/approvals.py`, `orchestration/signals.py`, `scheduler.py`, `main.py`, `tools/adapter_factory.py`,
a new `file_permissions.py` used by the vault, the database, the logs and the supervisor, `backup.py`, and `cli.py` behind a new
`updates.check_enabled` key (default on). **What it replaces and deletes.** The approval floor's unconditional OR, the batch's first-call risk, the
pending-call-only sweep and the scheduler's bare loop are replaced in place. The rest of the audit was not ported because main already does it another
way (orphan paging, in-flight marking, metadata revisions, clarification routing, model-error classification, container restarts) or because the
change no longer fits (WAL journaling broke the cross-process tests, because the test setup changed the journal mode under them; it is on since 12/23; a cap on changed-file lists would cut the evidence claim checks read; mypy in CI
needs its own typing pass). Four findings stay open and are listed under Known limits in `ROADMAP.md`. **Measured.** The full suite: 3,529 passed and
5 skipped (3,522 and 2 before), with the audit's own tests for each kept fix. No prompt, tool schema or recorded fixture changes, so there is no live
before-and-after.

### E1. Aim and sight (2026-12-22)

**What failed.** The desktop loop missed what it clicked and did not know what it had done. (1) The list of Windows elements was always empty: the code called a method
pywinauto does not have, and the error was caught. (2) The 9B gives positions on a 0 to 1000 scale of the picture and the code read them as pixels: of 18 buttons on drawn
screens, 0 were hit as read and 18 on the scale. (3) Each step was asked without the steps before it, so it repeated one or said it was done: 0 of 15 drawn goals on the 9B
and 1 on the 27B. (4) A scroll of three notches moved 3/120 of one, letters outside ASCII were dropped, the offset of a second monitor was ignored, and there was no right
click. (5) On a card under 24 GB, Ollama gives 4,096 tokens of context unless it is asked for more, and its OpenAI-shaped address cannot ask; it also runs a thinking model
with thinking on. **Home.** A new one for the screen, `tools/screen.py`; the loop stays in `tools/computer_use.py`; talking to a local Ollama is `llm/providers.py`.
**What it adds.** (1) One unit: a model sees and answers positions on 0 to 1000, and can click a listed element by its number. (2) A record of the goal's own steps: each
action, what the screen then did (computed by code from the two pictures), what the model saw and what it chose to remember; an action that changes nothing three times ends
the goal, and so does a mouse the person has moved. (3) Right click, drag, wheel notches, any character, every monitor, and the element list read in one cached call. (4)
`OllamaProvider`: Ollama's own API, a 16K context unless the profile says otherwise, thinking off, the schema as `format`. The model offered first is `qwen3.5:9b`, which
reads and sees in 6.6 GB. (5) One desktop goal may take 30 steps instead of 8. (6) The money check reads every control of the window, looks again just before it presses, and counts Enter as a press; it reads names, so a button with no name or drawn as a picture is not recognised. **What it replaces and deletes.** `WindowsComputerBackend`, the click by name in pixels
(`_named_click`), the step prompt without a record, and Ollama through `/v1`. **Measured.** Unit tests (`test_screen.py`, `test_llm_provider.py`); no recorded scenario
fixture holds the desktop prompts. Live comparison: not run yet.

### E2. On the phone (2026-12-22)

**What failed.** While a task worked, the phone showed one line of text, with no picture of what it was doing and no pause; a task that should keep working while the
person was out needed two settings in two places and still stopped at every approval of a critical call. The line's rate limit never held, because the worker made a new
notifier, with an empty memory, for every message. **Home.** A new one for the phone: `channels/live_card.py` and `orchestration/away.py`; the approval path stays in
`orchestration/executor.py`. **What it adds.** (1) With `channels.telegram.live_card`, one quiet message with the newest picture the task's own screen or browser step saved,
changed in place (`editMessageMedia`, at most every five seconds), with Pause and Stop; the text line stands until there is a picture. (2) The password fields of the window in front are blacked out in
the desktop screenshot itself before the card can see it, and a picture whose fields could not be read stays on the computer. (3) `/away [hours]` and `/back`: tasks do not stop to ask a question, the chosen access groups (`channels.telegram.away_groups`, empty by default) need no
approval (and nothing outside them is approved, unless the owner's own level already does), the computer and screen are kept awake; it ends on time, on `/back`, or on mouse or keyboard input that was not the assistant's. Money, operations that always ask
(sending mail, installing) and policy limits are unchanged. An approval asked for while away stays open until the time given (a purchase does not). **Not built.** Away mode cannot yet hold back a deletion or a message made by clicking on the screen: the loop
has no approval at each step until E3. **What it replaces and deletes.** Nothing; the notifier's per-message memory is now kept by the worker. **Measured.** Unit tests
(`test_live_card.py`, `test_away.py`). Not yet run against a real Telegram chat.

### E3.1. Check-ins instead of a step limit (2026-12-22)

**What failed.** A task ended at 12 tool calls whether or not it was getting somewhere: long work was reported as blocked while each step was still finding new things.
**Home.** "After a failure": `orchestration/retry.py` says whether the latest window of steps got somewhere (a call that had not worked before worked and found
something); the worker's step gate asks it before it ends a task. **What it adds.** `operator.check_ins` (default 0): how many times a task at the limit gets another
`max_steps`, with a note in the chat. The note lists the calls that already worked, and stays in the model's view when the history is cut, so the first steps are not
done again. A task that has checked in also goes behind one that has checked in less, between steps, so a newer request does not wait for long work; and a
job no longer gives way to a task that only waits for an approval. The two tasks share the browser and the screen, so the long one may find another page on its next
step. **What it replaces and deletes.** The job runner's second list of task states. Otherwise nothing yet: the old limit stays behind the default so that both can be run on the same cases, and is deleted with the old
loop (PLAN.md section 4.3). **Measured.** Unit tests (`test_check_ins.py`). Not run live: whether a 9B task that passes 12 steps then finishes is not known.

### E4.1. Building something that runs (2026-12-22)

**What failed.** The assistant could run one Python script for 60 seconds and nothing else: it could not change part of a file it had written, run a build or a test
command, or start a server and look at what it serves, so it could not make an app without a coding agent. **Home.** "What it can do": `code.interpreter` (the run's
folder and its approval already live there), with `tools/programs.py` for what keeps running. **What it adds.** With `adapters.code_interpreter.allow_commands` (off by
default): `write_file`, `edit_file`, `read_file`, `run_command`, `start_program`, `program_output`, `stop_program`; a command and a start ask first like running code
does, and Full access or away mode do not answer for that (the autonomous level does, as for running code). Commands get no secrets from the environment or `.env`, and so do the scripts `run_python` runs, which
inherited all of them before. A push, an install and a delete are refused on the command's text unless their own settings allow them; this is a second line, not a
sandbox. A card shows the command itself; allowing file writes for a task does not allow commands. A command past its time or cancelled is stopped with everything it started. At most three programs run at once; each is seen only by the task that started it, and all are stopped when that task is cancelled or the worker stops. The steps are a starter skill (`skills/starter/build-a-program.md`).
**What it replaces and deletes.** Nothing. **Measured.** Unit tests (`test_programs.py`). Not run with a model: whether a 9B builds a working app with these is not
known: the `builder` suite of 8 apps and 2 connectors (`scripts/agent_benchmark/builder_goals.py`) has not been run with one.

### E7.1. The live page (2026-12-22)

**What failed.** The phone shows one line or one picture, changed at most every few seconds; the steps of a long task and its controls cannot be seen in one place.
**Home.** "The phone while it works", a new module `channels/live_page.py`. **What it adds.** With `channels.telegram.live_page_url`, the worker serves a small page on
its own local port: the chat's tasks, their last steps (tool and outcome only), the newest picture, and Pause, Resume and Stop. The owner reaches it through their own
private tunnel. Data is given only to a request that carries what Telegram signed for this bot, from a chat in `allowed_chat_ids`, at most a day old. It is a separate
application because the admin console trusts the local machine and has no login, and a tunnel to the backend would open that too. **What it replaces and deletes.**
Nothing. **Measured.** Unit tests (`test_live_page.py`) and a local start of the server. Not yet opened from a real Telegram client or through a tunnel.

### E7.2. A tap from the phone (2026-12-22)

**What failed.** A task that needs the owner's hand (a button it cannot find, a sign-in step) waits until the owner is back at the computer. **Home.** "The phone while it
works", `channels/live_page.py`, with the screen of `tools/screen.py`. **What it adds.** With `channels.telegram.live_page_control` (off by default) and the desktop.control
capability and control switched on (read again on every request): a tap on the desktop picture clicks there, and text and Enter can be typed. Only while the task is paused, clarifying or awaiting approval and nothing else runs, only on the newest picture when it is under a minute old (else a new one is taken), only from a page
opened within the last hour, and each action is recorded without its text. The owner's own tap is not held by the money check. **What it replaces and deletes.** Nothing.
**Measured.** Unit tests (`test_live_page.py`) with a stand-in screen. Not tried on a real screen or from a phone.

### R1. One supervisor (2026-12-23)

**What failed.** Starting, watching and stopping the services was done twice. On Windows a PowerShell script watched each service: four processes for one service, twenty for
YBM, and 685 MB of memory for ten PowerShells that do nothing. Everywhere else a Python one started the services and never looked at them again, so a service that fell stayed
down. They wrote different files, and the console read half of each: it showed no service as running on Linux and macOS, and found no log on Windows. A process was known by its
number alone, or by words in its command line, which is how one YBM came to stop another. **Home.** "One program that starts, watches and ends the services":
`supervisor.py`. **What it adds.** (1) A supervisor that stays: it starts a service again after five seconds, gives up on one that falls four times within a minute, and writes the
status file the console already reads. (2) The module `processes.py`: a program is its number and the moment it started, so a number that was given to another program is never
stopped. (3) A service is the real interpreter and not the launcher of the virtual environment in front of it. **What it replaces and deletes.** `run_supervised.ps1`, the seven
scripts of `scripts/services/`, 380 lines of `ybm.ps1` and `common.ps1`, the command `channel-enabled`, and four other copies of "is this process alive" and "stop it with its
children". **Temporary.** `_end_older_supervisors` ends what YBM 0.2 left running when somebody updates over it; it goes with 0.4. **Measured.** On the reference laptop, the
backend, the worker, the watcher and the scheduler: one process each and 312 MB with the supervisor, which is 30 MB of it. A worker that was killed was back after 6 seconds. A killed
supervisor left four services, and the next `stop` ended those four and nothing of a second YBM on the same computer. No live case of a model changes with this.

### R2. What waits costs little (2026-12-23)

**What failed.** Waiting for the next message, YBM held about 1.6 GB. Two of its programs, the scheduler and the coding-session watcher, each loaded all of YBM (69 MB) to look at a
table every few seconds. The Telegram poller held 683 MB, and the speech model in it is only 120 MB of that: `numpy` sets aside a buffer for every thread of the processor, 506 MB on
the 16 threads of the reference laptop, for matrix work that nothing here does. **Home.** The worker (`cli.run_worker`) and `processes.py`. **What it adds.** (1) The schedules and the
watcher run inside the worker. When one falls it is started again by itself after 30 seconds, and the tasks go on. (2) The daily chores run in a thread, because a backup takes
seconds. (3) `import_numpy()` loads `numpy` without the buffers. The setting is taken back at once, so a program that a task starts still uses the whole processor. **What it replaces
and deletes.** Two services, the commands `run-scheduler` and `run-coding-session-watcher`, and the option `--no-scheduler` (the setting `scheduler.enabled` does it, without a
restart). **Measured.** On the reference laptop, without Telegram: three processes and 174 MB where R1 had five and 312 MB, and 0.6% of one core while waiting. The speech model with its
libraries: 174 MB where it was 681 MB. A spoken note of 12 seconds takes the same 2.3 seconds to write out, with and without the buffers. No live case of a model changes with this.

### R3. YBM without its repository (2026-12-23)

**What failed.** Five modules each worked out for themselves where the repository is, and everything else trusted the folder a command was given in. So the Python package was an
empty promise: no console, no starter skills, no example config, and its settings landed wherever the terminal happened to be. Every install carried the repository, 2 to 5 minutes of
setup and a launcher for each system. **Home.** A new row, "Where things are": `places.py`. **What it adds.** (1) Two answers, `home()` and `shipped(name)`. In a repository nothing
moves; a package keeps the person's things in `~/.ybm`; `YBM_HOME` gives a second YBM a folder of its own. (2) The build puts the starter skills and the example config into the package
and stops when the console has not been built. (3) `ybm` without a command sets up what is missing, starts everything, opens the console, and ends it all with Ctrl+C. **What it
replaces and deletes.** Five ways to find the repository, the setup's refusal to work outside one, and the package name `agent-control-backend`, which is `ybm` now. **Measured.**
`scripts/check_package.py` builds the package, installs it in an empty environment, uses it with an empty home folder, and is part of the CI: 30 seconds on the reference laptop, with
the locked dependencies and with the newest ones. That found one that would have broken every voice note: `av` 19 with `faster-whisper` 1.2.1, so `av` stays below 19. No live case of a
model changes with this.

### R4. Another agent asks, the owner decides (2026-12-23)

**What failed.** `ybm-mcp` let another agent give YBM work and little else. A call of such a task that needed the owner's yes was shown in the console only, so on the phone nothing
happened and the task ended when the time was up. The agent could not read what had been done. And it could answer a question that YBM had asked the owner about a task of their own.
The daily morning line had the first fault too: it went to the chat of the newest task, and was lost when that task came from the console or from an agent. **Home.** `mcp_server.py`
for the agent's side, `RoutingNotificationSink` in `cli.py` for the owner's. **What it adds.** (1) `task_receipt`, `waiting_approvals` and `undo_task`, each over what the console
already uses. (2) What waits for the owner is asked on their phone, with who asked and for what. (3) `TaskRepository.owners_chat()`, the one place that knows where the owner writes
from. **The rule.** Another agent never decides for the owner: the server has no way to approve anything, a test reads its source for one, and it answers only the questions of tasks
it made. **What it replaces and deletes.** The morning line's own guess. **Left out.** Asking the owner about something the other agent wants to do itself: that waits for the
comparison with Hermes ([PLAN.md](PLAN.md)), which decides whether YBM becomes that layer. **Measured.** Unit tests over a real MCP connection. No live case of a model changes with this.

### R5. A local model is one click (2026-12-23)

**What failed.** The first screen offered five local models and said that picking one "installs LocalDeploy if it is missing, downloads the model, and runs it on this computer". No code
did any of that. Picking one wrote a profile, said "selected", and left a new user with an assistant that could not answer. Without Ollama the screen recommended a cloud key as the
quickest way to start, with Ollama and no model it named an older model than the one YBM is measured with, and every Mac was told that a local model would be slow. **Home.** A new
row, "The local model server": `llm/ollama.py`. **What it adds.** (1) One look at Ollama for everything that asks where it is and what it has, also from inside a container. (2) The
models to offer, each with whether this computer's graphics memory holds it. (3) A download with progress, a stop that is called stopped only when it is, and the model in use once
Ollama has it, unless the person picked another one meanwhile. (4) The recorded runs of `docs/demo/stage` inside the console, to watch while a model downloads. **What it replaces and
deletes.** The five presets, their memory table, their endpoint and the two lists in the wizard and in Settings; three other copies of Ollama's address; the call to `wmic`, which
Windows 11 no longer has. **Measured.** The first screen of an empty install in a real browser, with a real Ollama and a 0.5 GB model: download, stop (0.3 s), again (it continued
from where it was), and the model in use. No live case of a model changes with this.

### S1. What a third review broke (2026-12-22)

**What failed.** A review that tried to break the rules of E1, E2, E4 and E7 got through: a purchase click could be approved from a card that showed only the model's own goal;
Space, a button in a window behind, a long page, and buttons named "Pay" or "Order now" were not judged; `cmd /c"del x"` ran with deletion off; masking a secret could hide the
rest of a command; a batch card could drop the delete at its end; an unchecked screenshot could be sent by its path. **Home.** The same ones: `orchestration/autonomy.py`,
`tools/computer_use.py`, `tools/screen.py`, `orchestration/executor.py`, `human_text.py`. **What it adds.** One idea, twice: what a call would do that its words do not say is
put on the call by the tool before policy reads it (what a click lands on; that a script deletes), so the card, the money check and the grants see it. A desktop action and a
call with such a warning are never part of a batch. **What it replaces and deletes.** The refusal of every script that deletes (it asks instead). **Measured.** A unit test for
each case the review gave, and the whole suite. None of it was tried with a model or on a real window beyond reading the controls of one.
