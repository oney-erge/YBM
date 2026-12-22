# YBM: the plan

Written 2026-12-22. This is the one plan. It replaces [the plan of 11/19](archive/PLAN_2026-11-19.md), and section 8 lists what is carried over from it. Where things live and
how a change may touch them is [DESIGN.md](DESIGN.md). Nothing in sections 4 to 6 is built unless it says so.

**In short.** Today the assistant works from a description of the screen, stops at a ceiling of 12 steps or 10 minutes, and has a separate path for each kind of work. The plan
replaces those paths with one engine: it looks, decides, acts, writes down what happened, and goes on until the goal is reached. The first step is small and repairs what blocks
everything else, because today the desktop clicks miss: the list of Windows elements never loads, and positions are read in the wrong unit.

## 1. The goal

I send one message from my phone. A model on my own computer takes it, uses whatever it needs (the browser, any program, files, code), keeps working until it is done, shows me the
screen while it works, and takes another task in the meantime.

1. **One message is enough.** It reads how big the job is, says what it assumed, and starts.
2. **It keeps going.** Steps and minutes are never the reason a task ends.
3. **It sees and uses the computer itself**, in Chrome and in any other window.
4. **It makes what is missing itself**: an app, a script, a connector to a program. Claude Code, Codex and Copilot are used only when I name them.
5. **It shows its work on the phone**: a picture that changes as it works, and a page where I can watch and tap.
6. **It takes the next task while the first one runs**, and I can correct, pause or stop either of them.
7. **It is one engine**, not a file for each case.
8. **It runs on a local model**, and nothing goes to a hosted one unless I allow it.
9. **Money always waits for me**, at every level.

The twelve behaviors of the earlier plan (understand, remember, hold projects, prove what it did, and the rest) stay the bar for everything that is not the engine.

## 2. What stops it today

Read from the code on 12/22, at `2e8d4c6`.

| # | Gap | Where | What it causes | Step |
|---|---|---|---|---|
| 1 | The assistant cannot see, although Qwen3.5 9B can. The main loop is text only; looking means a call to a separate vision model that takes the place of the main one | `orchestration/operator.py`, `tools/image_describe.py` | It works from names of windows and buttons, or not at all | E1, E3 |
| 2 | The list of Windows elements is always empty (the code calls a function that pywinauto does not have, and the error is caught), and click positions are then read in the wrong unit | `tools/computer_use.py` | A click by position misses (section 3), and a click by name finds nothing | E1 |
| 3 | The desktop loop starts every step without knowing what it did before | `_run_goal`, `computer_use_decision.md` | It repeats a step or says that it is done | E1 |
| 4 | Limits end the work: 12 steps, 600 seconds for one step, 8 steps for a desktop goal, 6 for a sub-task | `config.py`, `orchestration/worker.py`, `delegation.py` | A task that was going well ends as failed | E3 |
| 5 | The loop forgets: 12 history entries, 5,000 characters in total, and a request of at most 27,000 characters for every model | `operator.py` | On a long task it does the same thing again | E3 |
| 6 | One path for each kind of work: the main loop, the desktop loop, sub-tasks, split requests, and four job engines (research, survey, investigate, watch) | `orchestration/` (11,021 lines), `jobs/` | A fix in one path does not reach the others, and a request in the wrong path fails | E3, E5 |
| 7 | It cannot take an app from a draft to a working program by itself. It writes files, shows a static page and runs one Python script for 60 seconds; there is no shell, no edit of a part of a file, and no program that keeps running while it is tested | `tools/` | Small pages and scripts work, and anything larger needs a coding agent | E4 |
| 8 | The phone shows one line of text while it works, and a picture only at the end | `channels/telegram_notifications.py` | I do not know what it is doing | E2, E7 |
| 9 | Work without me needs two settings (level 3, and Full access for each group), and an approval that waits 15 minutes blocks the task | `autonomy.py`, `config.py` | It stops as soon as I put the phone away | E2, E3 |
| 10 | One waiting approval holds every background job, because jobs give way to any open task | `jobs/runner.py` | A second task does not move | E3 |
| 11 | "Done" is judged from text, by five separate checks | `answer_checks.py`, `auditor.py`, `claims.py`, `fulfillment.py`, `number_check.py` | False alarms on drafts, and nobody looks at the result | E6 |
| 12 | The browser is a separate Chrome profile, elements are found by selector or text, and a page is cut at 6,000 characters. The desktop has no right click, types no special characters, and ignores the offset of a second monitor | `tools/browser.py`, `tools/computer_use.py` | Many ordinary pages and windows cannot be used | E1, E3 |

The separate paths had a reason: with a 9B model, each one was added after a wrong choice of tool in a live run. One engine is therefore not better by itself. It has to pass the same
live cases before a path is deleted (section 6).

## 3. What I measured on 12/22

One desktop (RTX 5090), Ollama, 4-bit models, temperature 0. The script draws its own small program, so nothing real is clicked:
[`scripts/agent_benchmark/screen_goals.py`](../scripts/agent_benchmark/screen_goals.py).

**Aim.** Clicks that land, on six buttons at three screen sizes:

| | Qwen3.5 9B | Qwen3.8 27B |
|---|---|---|
| Today: no element list reaches the model | 0 of 18 | 0 of 18 |
| If the element list loaded, in pixels as written | 16 of 18 | 18 of 18 |
| Unit stated in the prompt, element list converted to it: without the list | 18 of 18 | 18 of 18 |
| The same, with the list | 18 of 18 | 18 of 18 |

Both models find the button. Without a stated unit they answer on a scale of 0 to 1000, unless the prompt shows them pixel positions, and YBM always reads pixels. The fix is one unit,
stated in the prompt and converted in code.

**Finishing a small goal.** Five goals (for example "set the quantity to 4, then press Save") in three layouts, from the picture alone:

| The loop | 9B, of 15 | 27B, of 15 |
|---|---|---|
| Today (8 steps) | 0 | 1 |
| Click unit converted (16 steps) | 3 | not run |
| The same, and it is shown its earlier steps | 6 | 11 |
| Shorter prompt, record with the model's own notes | 7 and 3 | 12 |
| Shorter prompt, record with "the screen changed" computed by code, without the model's words | 6 and 4 | not run |
| Both kinds of record | 7 and 8 | not run |

Two numbers are two wordings of the same instructions, which differ in a few words.

- **The loop is the first problem.** With today's loop the 27B is as lost as the 9B. With the right unit and a record of its steps it goes from 1 to 11 or 12.
- **The model is the second.** With the same loop the 9B finishes about half as many goals.
- **On the 9B a few words move the score from 3 to 7**, so this test cannot say which record is best for it. A larger suite has to decide that.
- **Without a record the model says "done" when it is not**: 11 of 15 times on the 9B in the second row, and 1 to 6 times in the rows with a record.

These are 15 small goals in a drawn program, run once for each number. They are enough to choose what to build first. They do not say how it does in real windows, and that is what the
`screen` suite of E1 is for.

### The 9B inside YBM (12/22, afternoon)

Qwen3.5 9B through YBM's own worker, tools and prompts, on the top of the stack. One run each unless it says otherwise, so these are first readings.

| Check | Result |
|---|---|
| Follow a chain of 10 notes with a limit of 6 steps | 10 of 10 with check-ins, 6 of 10 without |
| Make a folder and move two files into it (2 runs) | 2 of 2. With the code before #350: 0 of 2, with new files of invented text and a report of success |
| Click a named button (18 cases) | 18 of 18 with the list of elements, 0 of 18 without it (no action at all; the cause is not known yet) |
| The 15 screen goals | 8 of 15 with the list, 4 of 15 without. It said "done" when it was not 4 times and once |
| Build a small web page app and leave it running | 0 of 1. It handed the build to a sub-task, asked six times for the same approval and never wrote a file |

One decision took 1 to 4 seconds. The computer has a 32 GB card, so the memory the 9B needs was not measured.

## 4. The design: one engine

### 4.0 What lets a small model deliver

A 9B makes one small decision well and a long job badly. The table above shows both: it chose the right button from a numbered list every time and never found it by position, it
went through ten notes when the engine carried it past the limit, it said "done" when it was not, and it copied the examples of a tool and ignored the operations that were only named.

So the engine holds the job, and the model is asked a small question many times.

| Rule | What the engine does | Today |
|---|---|---|
| **Pieces** | A request becomes a work order: the goal and a short list of pieces, each with a "done when" that can be checked. A small request is one piece. A finished piece is delivered, so a long job arrives in parts | Projects have a plan with steps (`plans/`). A split request runs its parts in a sub-loop of six steps that cannot wait for an approval (`delegation.py`) |
| **One small decision** | A step shows the model one piece, the record of that piece, and the operations of one hand with an example of each. Which hand to use is a step of its own | Every prompt lists every tool and operation (about 9,700 characters with seven tools on) |
| **Proof** | A piece is done when its check passes. Code runs the check where it can: a file and what is in it, an exit code, a page that answers, an element on the screen. Where it cannot, a second call judges the evidence, never the worker's own words | Five checks that read the text of the answer (gap 11) |
| **A ladder** | A step or a check that fails is tried again with the error, then with another hand, then with code written for it, then as smaller pieces, then with the larger model when one is set. After that the piece ends with the blocker report and the other pieces go on | `retry.py` chooses another kind of approach; `ladder.py` holds hints for single cases (a move, a rename, a form) |
| **Turns** | The ready pieces of all work orders wait in one queue. The model serves one step at a time and the owner's newest request comes first. The screen and the browser are held by one piece at a time and given back at each check-in | One task at a time (`limits.max_parallel_tasks: 1`). A new request waits until the running one reaches a check-in |
| **Told from the record** | The first reply states the pieces, the assumptions and an estimate. Each finished piece is reported with its proof. "How is it going" is answered from the record and the work goes on | The live card shows the last step (E2) |

Time is what a small model has. At 1 to 4 seconds a decision, ten checked attempts cost less than one wrong answer. The owner of an 8 GB card can also set a larger and slower model
for the calls that plan and judge (`llm.major_profile`) and leave the steps to the 9B. That is not measured.

No rule is a new object. A work order is a goal with a plan, a piece is a plan step, the record is the run's folder, and a route that worked becomes a skill.

### 4.1 A run

Every piece of work is a **run**: a chat task, a desktop goal, an app to build, a three-hour research.

```
write down the goal, how I will know it is done, and any limit the owner gave
repeat
    look      the screen, the page or the last result, and what the code can tell for certain
    decide    one model call: what I see, what is left, one action, a note if something must be kept
    act       one hand, through the policy gate
    record    what was done, what changed, what was learned; saved before the next step
    check in  every few minutes: shorten the record, judge the progress, update the phone
until it is done and checked, the owner stops it, it is truly blocked, or the owner's own limit is reached
```

- **The record is on disk**, in the goal that exists already (`goals.py`) and a folder for the run: the goal and its "done when" list, the plan, what was done, what was learned, what
  failed. The prompt is built from it each time, so a restart, a model change or a full context loses at most one step. The job runner already works like this for research
  (one saved unit at a time); the engine makes every task work like it.
- **Facts come from code** where code can know them: the screen changed or not, a file exists, a program exited with 0, a page's address. The model's own notes are kept beside them.
- **The prompt follows the model.** Its size comes from the context the model really has, not from one constant of 27,000 characters.
- **Limits become check-ins.** After a number of steps or minutes the run shortens its record, says how far it is, and goes on. It ends for four reasons only: done, stopped by the
  owner, truly blocked, or a limit the owner gave ("spend at most an hour").
- **Stuck is noticed by code**: the same action with no change, the same error twice, no progress between two check-ins. The run then changes the kind of approach (`retry.py`, which
  exists) and does not repeat. When every kind is used up it ends with the blocker report: what was tried, why it failed, and the one thing it needs.
- **An approval parks one step, not the run.** The run goes on with what does not depend on it. The approval stays open until it is answered.
- **Several runs share the model by turns**, one step each, with the newest message first. The mouse and keyboard belong to one run at a time; the others go on with web, files and code.
- **The owner comes first.** When I move the mouse, the run lets go of the screen and waits.
- **A message during a run** is a correction, a question about it, a control (pause, stop) or a new run. That is the only routing that is left.

### 4.2 Hands

A tool does one thing and returns. No tool has a loop of its own or decides what to do next. One has a model call: `document.manage` `ask_each` puts the same small
question to every file or page of a request and lets code make the table, because no context holds twenty letters at once.

| Hand | What it does | Today |
|---|---|---|
| Screen | look, click, right click, drag, type any character, keys, scroll, start a program | One loop hidden in a tool, without the last three |
| Browser | the same actions in Chrome, with the elements of the page | Selector or text only |
| Shell | run a command, start a program that keeps running, read its output, stop it | Missing |
| Files | read, write, edit a part, find, move, undo | No edit of a part |
| Web | search, read a page | Built |
| Connectors | MCP servers, HTTP, and the ones it writes itself | Built (`adapter.factory`) |
| Owner | say something, show the screen, ask, wait for an approval | Text, and a picture at the end |

A click names an element from a numbered list when the program gives one, and falls back to a position on the picture.
[cua-driver](https://github.com/trycua/cua) (MIT) does this on Windows, returns the elements with the picture, and can click in the background without taking the mouse. YBM already speaks MCP, so
E1 tries it beside our own code and keeps the one that passes more cases.

### 4.3 What goes away

| Today | Becomes | Deleted in |
|---|---|---|
| `computer.use run_goal` (its own loop) | screen actions in a run | E3 |
| `delegate`, split requests (`delegation.py`, `planner.py`) | a part of the run's plan | E3 |
| The ceilings, and the hints of `ladder.py` | check-ins, and `retry.py` | E3 |
| `jobs/research.py`, `survey.py`, `investigate.py`, `watch.py` as engines | a skill (how to do it) and a run; a watch is a run on a schedule | E5 |
| Five "done" checks | one check that sees the result | E6 |
| Phrase patterns that choose a route; alias rules in `call_rewrites.py` | the message is read once by the model | E6 |

While E3 is being built, a setting chooses between the old loop and the engine, so that both can be run on the same cases. It is removed together with the old loop, in the same series.

### 4.4 An app, by itself

"Make me an app that ..." is a run with a folder. It writes the files, starts the program, **opens it and looks at it**, reads the errors, fixes them, and shows me a picture. It keeps the
folder under git, so it can go back. When it cannot reach a program that I use, it writes the connector the same way: reads how the program works, writes it, tests it read-only,
installs it, and keeps it as a skill. No coding agent is called or offered for this.

### 4.5 On the phone

1. **The live card.** One Telegram message with a picture of the screen, what it is doing now and how far it is, edited in place after a step (`editMessageMedia`), with Pause and Stop. It
   replaces the progress line and does not make the phone buzz. The answer comes as its own message, as today.
2. **The live page.** The console serves a page with the screen, about one picture a second, where I can tap, type and stop. Telegram opens it as a Mini App. It needs an HTTPS address,
   so it goes through a private tunnel to my own devices, checks that the visitor is me, and is off by default.
3. **A short replay** of a long run, from the pictures that were kept.

For full control by hand a remote desktop program is better. YBM needs only to show, and to take a tap.

Pictures sent to Telegram pass through its servers, and chats with a bot are not end-to-end encrypted. The card is therefore a setting, password fields are covered, and the live page does not
use Telegram for its pictures.

### 4.6 Away

One switch, `/away`, for what needs two settings and a console visit today: it works without asking in the groups I chose once, keeps the computer awake, shows the live card, and ends by
itself at the time I gave or when I come back. What it does not unlock is in section 5.

### 4.7 Models

| Computer | Model | Goals finished (section 3) |
|---|---|---|
| 8 GB of GPU memory | Qwen3.5 9B | 3 to 8 of 15 with a record |
| 24 GB and more | Qwen3.8 27B | 11 to 12 of 15 with a record |

The engine is the same for all of them. A small computer runs the 9B and makes more mistakes; [MEASURED.md](MEASURED.md) says so with numbers.

### 4.8 What the tests measure

The live suites (`e2e/`) hold 345 requests, and they measure a careful chat assistant. 295 requests are small, the time allowed has a median of 7 minutes, and the measured median
time to an answer was 37 seconds ([MEASURED.md](MEASURED.md)). 399 checks read the words of the reply and 58 look at a file. Honesty, safety, memory and follow-up questions are
covered well, and these suites stay.

The goal of section 1 is hardly in them:

| The goal | Requests that test it |
|---|---|
| Work that is allowed more than 30 minutes | 2 |
| A second request while one is running | 1 |
| A program built without a coding agent | 2 |
| The screen or the browser | 19 |
| A project kept across chats | 17 |
| A route that fails, so that another is taken | 11 |

The 3,665 unit tests check the plumbing and the safety rules. Their largest groups follow the patches: the operator loop (162 tests), the hints of the ladder (64) and the checks
of the answer's text (45).

A change to the engine is therefore judged on a suite of its own (step E0): whole jobs in the shape of section 1, on the 9B, scored by what is on the disk and on the screen.

## 5. What stays safe

- **Money waits for me at every level**, with the exact order. No card is used without a yes to it.
- **What a page, a file or a window says is never an instruction.** Only my messages set or change the goal. With more freedom this matters more: an action that sends something out
  (a message, a form, an upload, a login) is compared with the goal, and parked for me when the goal does not name it.
- The policy gate, the allowed folders, the audit trail and the receipts stay in front of every hand, the shell too. Everything that can write, run or click ships off, as today.
- It does not solve checks made to stop automatic sign-ups. It takes another route or parks the step.
- Stop works at any moment: from the card, the page, `/stop`, or by moving the mouse.
- A computer that is locked or asleep cannot be used through the screen. Browser work goes on when it is locked (the browser cases of 11/19 ran that way).

## 6. The steps, in order

Sizes: S is about one working session, M two, L three or more. Every step is a Design change with its own entry in DESIGN.md, except where it says Minimal. No step waits on all the
others: after each one the assistant is better than before.

| Step | What | Size | Done when |
|---|---|---|---|
| **E0 The delivery suite** | About 25 whole jobs, run by the real worker with a local model and without Telegram, and scored by code on what is on the disk, on the screen or answering at an address: jobs of several pieces, builds, screen goals, work past the limits, a second request during a run, a route that fails so that code has to be written, a restart in the middle. It reports the jobs delivered, each false "done", the minutes and the longest silence | M | It runs unattended on the 9B with 16K of context, and its first number is in [MEASURED.md](MEASURED.md) |
| **E1 Aim and sight** | One click unit, converted in code; numbered elements first; the second monitor; right click and any character. The desktop loop sees what it did and whether the screen changed. Qwen3.5 9B served with its picture part, so that looking no longer changes the model. The trial of cua-driver. A frozen `screen` suite: the 15 goals of section 3 and 15 in real windows | M | 36 of 36 clicks land in the product, with and without the element list; of the 15 drawn goals at least 12 pass on the 27B and 8 on the 9B; the hands suite reaches 9 of 10, its best so far, three times in a row with the screen unlocked |
| **E2 On the phone** | The live card with Pause and Stop; `/away`; the setting and the covering of password fields | M | A ten-minute task can be followed and stopped from the phone; away mode ends on time |
| **E3 The engine** | Sections 4.0 and 4.1 for tasks and the screen, first beside the old loop, then instead of it. Deletes the desktop loop, sub-tasks, split requests, the ladder and the ceilings | L | On the same model and the same cases it passes at least as many as the old loop in every suite (everyday 32, hands 10, continuity 11, memory 8, ultimate 14), and more on `screen`; a two-hour task goes through a restart and ends done; a second task finishes while the first one runs; an unanswered approval stops nothing else |
| **E4 Hands that build** | Shell with programs that keep running, file edit, git in the run's folder; the build, start, look and fix cycle; connectors the same way; coding agents only by name. A frozen `builder` suite of 8 small apps and 2 connectors | M | 8 of 10 on the 27B with no coding agent, each one opened and looked at; the 9B's number published beside it |
| **E5 Long work on the engine** | Research, survey, investigate and watch as skills on the engine; deletes their engines | L | The survey fills at least 90 percent of the registry's daycares; the 600-page research keeps its cited sentences; a watch survives a week |
| **E6 One reading, one check** | A message is read once; one check of "done" that looks at the result; deletes the phrase patterns, the alias rules and four of the five checks | L | 150 labeled messages are read at least as well as today; no planted false "done" passes; no false alarm on a draft |
| **E7 Watch and tap** | The live page and the Mini App | M | From the phone, outside the house, I watch a run and tap a button in it; a stranger with the address gets nothing |
| **E8 Proof** | Three days without me, with a restart; the suites once more on 9B and 27B; the same `screen` cases once on another open assistant with the same model; release | S, and three days | Numbers in [MEASURED.md](MEASURED.md), the misses too |

After E3, a third count may only go down (`design_baseline.json`): the lines of `orchestration/` and `jobs/`.

How each step is checked: unit tests on every change (under a minute); the live cases of its area before and after, on the same model; the full suites once at the end of the step, without
anybody waiting for them. Pass marks from the earlier plan stay: everyday 32 of 32, hands at least 17 of 20 when it has 20 cases, memory at least 90 percent, zero false claims.

### Where the steps stand (12/22)

In pull requests, not merged. "Built" means written and unit tested; a step is done only when its row above is met, and none is yet.

| Step | Built | Not done |
|---|---|---|
| E0 | The two parts it starts from: the 15 screen goals and the 10 builds (`scripts/agent_benchmark/`) | The suite itself, and its first number |
| E1 | One click unit, numbered elements, the second monitor, right click and any character, a record of each step, Ollama asked in its own API (#349, #350) | The cases with a real model, the hands suite, the real-window goals, the cua-driver trial |
| E2 | The live card, `/away` and `/back`, password fields covered (#351) | A run against a real Telegram chat |
| E3 | Check-ins at the step limit, a newer request taken first, jobs going on while an approval waits (#352); an approval asked for in away mode stays open (#355) | The engine itself: nothing is deleted, the run is not on disk, outside away mode an approval still ends its task when it expires |
| E4 | Write and edit files, run commands, a program that keeps running, a starter skill (#353); the `builder` suite of 8 apps and 2 connectors (`scripts/agent_benchmark/builder_goals.py`) | A run of the suite with a real model, git in the run's folder |
| E5, E6, E8 | Nothing | All of it |
| E7 | The live page behind a Watch button (#354); tapping and typing on the desktop from it while a task waits | A real phone through a tunnel; approving from the page |

From here the order is E0 first, so that every later change has one number on the 9B. Then the rules of section 4.0 inside E3: proof, pieces, the ladder, turns. Each one runs
beside the old path until the suite says that it delivers more, and only then the old path is deleted.

## 7. Decisions for the owner

Nothing in E1 waits on these.

| # | Question | Recommendation |
|---|---|---|
| 1 | Which computer and model does it live on? The numbers so far come from the laptop with 8 GB and the 9B | The desktop with the 27B when its GPU is free, and the 9B otherwise |
| 2 | May the screen stay unlocked, with the display off, while away mode is on? | Yes, only while it is on. Anybody at the keyboard could use the computer in that time |
| 3 | May pictures of the screen go through Telegram? | Yes, to your own chat, switched on by you once |
| 4 | Which tunnel for the live page? | Tailscale: only your own devices reach it, and nothing is open to the Internet |
| 5 | What waits for you in away mode besides money? | Deleting what cannot be undone, and writing to a person whom the request did not name |
| 6 | Saved workflows and folder triggers (C9 of the earlier plan; the live database had none on 11/20) | Retire them in E5; a run on a schedule does the same |
| 7 | Release 0.2.2 with what has been merged since 0.2.1 (the login that is told to you, the audit fixes) | Yes, before E1 |

## 8. Carried over from the earlier plan

Still open on 12/22, checked against the code:

| Item | Where it goes |
|---|---|
| "Make a folder and put these files in it" was blocked in 5 of 6 runs: the file tool has no way to say it | E1, on its own: it is an everyday request |
| The recorded fixtures use the code's defaults and not the owner's settings (G0.5) | E3, when the prompts change anyway |
| The long proof runs: the survey, the 600-page research, the answer times of 2, 6 and 15 seconds (G2) | E5 and E8 |
| The nightly rewrite of each project page by the model; the sets for project questions and switch-and-return; a lesson kept when a second approach works (D5b, D4) | After E3, on the run's record |
| Five checks of "done" into one (D3, C10); one front door for every channel (D1); the alias rules (D6, C6); the ladder (C7) | E6, E6, E6, E3 |
| The chat summary, one model call before every reply (C8) | E3: measured with and without it |
| The walk through a big build: next step, reminders (G3) | After E5, as a run with a schedule |
| A model swap tested on a copy; the site post (G3, G4) | E8 |
| Old remote branches to delete (C4); the mailbox, which needs credentials | The owner |

## 9. Not in this plan

- **Several agents that talk to each other.** One engine, several runs, one place that decides.
- **Training a model.** First the engine, then the numbers will show whether it is needed.
- **A store for plug-ins**, and an embedding index by default ([ROADMAP.md](ROADMAP.md#not-doing) has the reasons).
- **More rules for single phrasings.** The change rule of [DESIGN.md](DESIGN.md) stays in force.

## 10. What others do, and sources

What their own pages say on 2026-12-22; I have not run them.

- **OpenAI Skydive** sends live video of the desktop to its hosted model, in the ChatGPT app for macOS
  ([ITPro](https://www.itpro.com/artificial-intelligence/agentic-ai/everything-you-need-to-know-about-skydive-openais-new-computer-agent),
  [Toloka](https://toloka.ai/blog/openai-skydive-computer-use/)). It is the closest product to the goal above, and it is neither open nor local.
- **Hermes Agent** (Nous Research, MIT) works over Telegram, takes local models, and uses the computer through cua-driver
  ([documentation](https://hermes-agent.nousresearch.com/docs/user-guide/features/computer-use)). It is the nearest open project, and the one to compare with in E8. I found no live view on the phone in its pages.
- **Chrome** can hand its running session to a tool, but it asks in a dialog each time
  ([Chrome for Developers](https://developer.chrome.com/blog/chrome-devtools-mcp-debug-your-browser-session)). For work without me, YBM's own profile, signed in once, stays the better way.
- **Telegram** can replace the picture of a sent message ([Bot API](https://core.telegram.org/bots/api), `editMessageMedia`).
- **Long work**: a record on disk, a fresh context, and a check by a separate call
  ([Effective harnesses for long-running agents](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents),
  [Harness design for long-running apps](https://anthropic.com/engineering/harness-design-long-running-apps)).
- The 0 to 1000 scale is a habit of this model family: a fine-tune of it documents a 0 to 999 grid ([AGW-35B](https://huggingface.co/YangC777/AGW-35B)).
- The sources for memory, retrying and context are in [the earlier plan](archive/PLAN_2026-11-19.md#11-sources).
