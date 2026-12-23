# Changelog

What changed in YBM, one line for each change. Versions follow [semantic versioning](https://semver.org/spec/v2.0.0.html). The reasons and the measurements behind a change
are in [docs/DESIGN.md](docs/DESIGN.md) and in its pull request. The long entries that this file held for the releases up to 0.2.1 are in
[the changelog as it was then](https://github.com/oney-erge/YBM/blob/v0.2.1/CHANGELOG.md).

## [Unreleased]

### Added

- YBM is a Python package: `ybm` alone sets up what is missing, starts everything, opens the console and ends it all with Ctrl+C (R3).
- A local model is one click: the first screen finds Ollama, says which models fit this computer, and downloads and uses the one you pick (R5).
- Three recorded runs can be watched in the console, in the README and on the website.
- A desktop goal sees what each click did, works on every monitor, can click with the right button, drag and type any character, and may take 30 steps (E1).
- Telegram can show one live picture of what a task is doing, with Pause and Stop (E2, off by default).
- `/away` lets chosen kinds of work go on without asking while you are out. Purchases and sending mail still ask (E2).
- A page on your phone shows a task's steps and picture and can pause, resume and stop it; you can also tap and type on the computer from it (E7, both off by default).
- A task that is still getting somewhere at its step limit can check in and carry on (E3.1, off by default).
- With commands allowed, the assistant edits files, runs builds and tests, and keeps a program running to look at it (E4.1, off by default).
- Another agent (Claude Code, Codex) can read what its task did, see what waits for you and ask for a move to be undone, over `ybm-mcp` (R4).
- An account the assistant made for you is told to you in a private message. The password is never written to the log or the database.
- A suite of 25 whole jobs measures what YBM delivers with a local model.

### Changed

- YBM's own work between two answers of the model takes less than a quarter of the time (a recorded job of 45 steps: 25 seconds instead of 51). The database stays open and uses SQLite's write-ahead log; every write still reaches the disk before the work goes on.
- A cloud key that another program set on this computer is offered in the first screen and never used by itself. A key in YBM's own `.env` still is.
- One supervisor in Python starts, watches and ends the services on Windows, macOS and Linux. A service that falls is started again (R1).
- Waiting for work takes three processes and 174 MB instead of five and 312 MB (R2).
- An idle worker uses 0.8% of a processor core instead of 4.8% on a database with 1,866 tasks.
- A task starts about 0.8 seconds sooner: questions that no prompt needs are asked while the model works.
- The computer stays awake while a task is being worked on, not only during a long job.
- Handing work to Claude Code is offered for code work only.
- A script that deletes asks for approval instead of being refused, and the approval says that it deletes (S1).
- Every field the model writes has a size limit, so that it cannot write on for minutes.
- A `config.yaml` with one of ten settings that nothing read still loads, with a warning.
- A Design change is held to what it promised to delete (`docs/DESIGN.md`, section 3).

### Fixed

- The assistant always knows today's date. Before, it was told only when the request itself spoke of a time, so "by January 13" in your notes could become last January.
- A damaged or password-protected PDF is said to be unreadable. Before, its raw bytes came back as the text of the document.
- A program or a page that failed is said to have failed. Before, YBM could write a file of its own in its place (a workbook with example rows, a page with the request on it, a script with facts about monkeys) and report success.
- A purchase could be approved from a card that showed only the model's own words. The card now says what the click lands on (S1).
- Commands and scripts of the assistant no longer get your keys from the environment.
- A backup is made by SQLite while YBM works, and is opened and checked before it is kept. One of seven real backups could not be opened.
- The daily morning line reaches the phone also when the newest task came from somewhere else.
- An agent connected over MCP can no longer answer a question that was asked of you.
- The console shows which services run on Linux and macOS, and finds the logs on Windows.
- "How is the research going?" names the job that is running, not an old one.
- A Mac is no longer told that every local model will be slow, and Windows 11 is recognised without an NVIDIA card.

### Removed

- The PowerShell supervisor and seven service scripts, the five model presets, `ybm channel-enabled`, `run-scheduler` and `run-coding-session-watcher`.

## [0.2.1] - 2026-11-19

- Added: an Undo button on the console's task receipt.
- Fixed: a question about a date was taken for a request to watch something.
- Fixed: a short remark could hold the assistant up for three minutes.

## [0.2.0] - 2026-11-19

### Added

- "Revise the plan" goes through the planner that wrote the plan, and a revision that loses most of the steps is not kept.
- Projects you can ask about: what is active, where one stands, what was decided and why.
- `ybm export` puts what is yours into one folder, as text and JSON.
- A memory suite, a long-run suite and the fourth sealed exam (Verdict 4, 20 cases).

### Changed

- After a failure the assistant works out why and tries a different kind of approach before it gives up.
- What the model sees (the open plan, the last exchange, your notes) has an order of importance and room of its own.
- At the autonomous level a question is not put to you, and the last step can only answer.
- A survey goes on until its own measure says stop, and looks for a gap on a different page each time.
- A research question that no page answered is searched again before the report says so.
- One plan (`docs/PLAN.md`) and one rule for changing the product (`docs/DESIGN.md`).
- The backend tests run in parallel: 35 seconds instead of 7 minutes.

### Fixed

- The server refused the strict call schema on every call.
- An answer that says what will be written was read as a claim that it was written.
- A live test left its projects, notes, plans and skills in the owner's memory.

## [0.1.8] - 2026-11-19

### Added

- Goals: a message can open, change, pause or finish one, and a reply to a goal that waits is the answer.
- "Tell me when": a page, a folder or a script is watched and you are told of a change.
- Investigations: working out why something does not work, as a job with evidence.
- Surveys: "find all the daycares around me and compare them" runs as a job of its own.
- Three levels of autonomy (Ask, Balanced, Autonomous). Money always waits for you.
- A mailbox of the assistant's own, and accounts it makes on websites, with their passwords in the vault.
- A daily backup, a monthly restore check and one morning message about how things stand.
- The "Plan a project" skill: assumptions, a bill of materials, permits, a weekly check-in and a notebook of decisions.
- Research of up to 1,000 pages, with a Markdown report and a Word copy.

### Changed

- A task that cannot go on says what was tried and which ways are left.
- A job whose step fails waits longer each time and gives up after 8 failures in a row.
- A chat reply is sent before the summary of the conversation is written.
- A long job keeps the computer awake.
- A research claim is checked against the quotations it cites.

### Fixed

- Forms: fields are found whatever the model calls them, buttons by their visible words, and pages without a form are described.
- An honest "I cannot" ends the task instead of being sent back.
- An install is done when an install tool ran, not when a package was named.
- Plan steps and questions change state in one transaction, so that a restart does not repeat or lose one.

## [0.1.7] - 2026-11-15

### Added

- Plans for goals too big for one task, with steps for you and for the assistant, and days that hold for months.
- Research jobs that read the pages they find, take the number of pages you ask for and cite quotations.
- One index of everything the assistant can do, could do with your help, or cannot do, which answers "what can't you do?".
- Capabilities it can get with your approval: a local voice, transcription, ffmpeg, a vision model.
- `image.describe` looks at a photo, a screenshot or a scanned PDF. `audio.transcribe` writes down a recording.
- Word documents and spreadsheets.
- Photos and files sent in Telegram are saved and used in the task.
- Website accounts: the vault makes the password, the browser types it, and the console shows it on request.
- Schedules with days and times ("every weekday at 8:30"), and a schedule says when it first runs.
- Gaming mode frees the graphics card until you say you are done.
- Lasting preferences are noticed and offered as a card: Remember or No.
- Answers as buttons in Telegram.
- The challenge suite (39 cases) and two sealed exams.

### Changed

- A claim that something was sent, deleted, installed or paid for is checked against the record of the task.
- Totals and counts come from code. An answer with a wrong sum is sent back.
- A request to buy or book something is answered honestly.
- A clear task no longer waits for a second model to say that it is one.
- Voice notes are quicker and clearer.
- The worker is split by stage: 4,100 lines became 1,470.

### Fixed

- A correction sent while a step is running reaches the answer.
- "Search the web for X" works on a connection that DuckDuckGo refuses.
- A Word or Excel file goes where you asked for it.
- Pause, resume, stop and "how far along?" for research are answered by code.
- The console no longer waits four seconds before it draws a page.
- The model is told today's date when a request depends on it.

## [0.1.6] - 2026-11-13

### Added

- `system.inventory`: installed games and apps, free disk space, and where a file is.
- Projects, workflows that start when a file lands in a folder, and workflows that are saved, run and scheduled from Telegram.
- Undo for the last move or rename.
- `document.manage compare_documents`: 2 to 12 documents against your criteria, with an evidence workbook.
- "How's it going?" is answered at once from the record of the running task.
- "Allow for this task" on a Telegram approval, and an offer to hand code work to Claude Code after repeated failures.
- A big request is split into parts.
- Public web pages can be read (`allow_public_reads`, off by default).
- The model's calls are held to a schema built from the tool definitions.
- Three frozen test suites.

### Changed

- Progress is one message that changes, and approvals list what will happen in sentences.
- Quotations, names, links, addresses and numbers in an answer must come from something the task saw.
- YBM starts at login 45 seconds after sign-in, and the model wakes when a message arrives.
- What you say about yourself is remembered one fact at a time.

### Fixed

- Moves, copies and "change it" requests no longer make `list_2.txt` or rename files that did not collide.
- A form step that typed nothing, a click that matched nothing and a form that was not submitted are failures.
- A missing file is said to be missing, instead of a question about another file.
- A model that repeats itself gets a chance to answer before the task ends as blocked.

### Security

- A script that deletes files is refused unless you allow it. `opentelemetry-api` was updated (CVE-2026-126360).

## [0.1.5] - 2026-10-22

- Fixed: the one-line installer for macOS and Linux had failed since 2026-08-26.
- Fixed: the Windows launcher started the Telegram poller without a token.
- Fixed: the messages about stopping YBM named a command that did not exist or did not work.
- Changed: a shorter README with "Is YBM for you?".
- Security: `pypdf`, Pillow, `certifi` and `follow-redirects` were updated, and the `shadcn` package was removed.

## [0.1.4] - 2026-10-02

### Added

- First run needs no input: YBM names the model it found.
- "Where may YBM work?" gives folders and file access in one step, and a blocked task offers the access it needs.
- Docker needs no setup, and the console signs in once.
- Different models for the concierge, the operator and the auditor.
- "Allow for this task" grants that keep to the path they were given for.
- MCP servers can be added, tested and removed in Settings.
- Replay a finished task, or save it as a workflow with parameters.
- An Insights page and a Security review page.
- Receipts say what was checked and what was not.

### Changed

- Text from web pages, documents and MCP servers is fenced as untrusted in the prompt.
- CI runs every launcher for real.

### Fixed

- Changes to settings, access and models take effect without a restart.
- The Windows and macOS launchers failed on a first start.
- Web chat said "remembered" and stored nothing.
- File access in the console did not make the file tool available.

## [0.1.3] - 2026-08-11

- Fixed: the release job makes the release page without a local checkout.

## [0.1.2] - 2026-08-11

- Changed: the installers download the latest release with the console built, so Node.js is not needed.
- Added: `Install-YBM.bat` for an install without the MSI, and the container image at `ghcr.io/oney-erge/ybm`.
- Changed: the MSI has a small window and a final **Launch YBM now**.

## [0.1.1] - 2026-08-11

- Added: one file to double-click on Windows (`YBM.bat`) and one script for macOS and Linux (`ybm.sh`). Nothing has to be installed before.
- Added: a container without a desktop, winget manifests, and a daily audit of the dependencies.
- Changed: the first screen recommends an Ollama model.
- Fixed: two shapes of credentials were not redacted.
- Fixed: a file path outside the allowed folders could be listed through the desktop alias.
- Security: tokens are compared in constant time, and `pypdf` was updated (CVE-2026-71852, CVE-2026-71870).

## [0.1.0] - 2026-08-11

- The first public release.
