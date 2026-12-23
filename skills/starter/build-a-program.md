---
name: Build a program or an app and try it
description: write a small app, web page, script or connector in the run's folder, start it, look at what it does, fix what is wrong and keep its history, without handing it to a coding agent
when: Is the user asking you to build, make or change a program, an app, a web page or a connector that has to run?
when_at: 0.6
tools:
  - code.interpreter
  - browser.control
---
Use this when the person wants something that runs: "make me an app that counts my books", "build a page for the garden plan and show me", "write the connector for my label printer". It needs `adapters.code_interpreter.allow_commands` (without it the operations below are not offered; say so and name the setting). Do not offer a coding agent; use one only when the person names it.

1. Say in two lines what you will build and what you assume, then build. Keep it small: the standard library and plain HTML, CSS and JavaScript where they do, one file or a few. Installing a package needs its own switch; if it is off, do without.
2. Write each file with `code.interpreter` operation `write_file`. To change one later, look at it with `read_file` (it shows part of a long file; `from_line` shows more), then use `edit_file` with a piece of text that is in the file once.
3. Start it. A script or a test: `run_command`. Something that keeps running, such as a web server: `start_program` (for plain pages, `python -m http.server 8000`), then read what it printed.
4. Look at it, do not assume it works. Open a page with `browser.control` operation `navigate` at `http://127.0.0.1:8000`, press its buttons with `click`, and read what it shows with `extract_page_state`. Read `program_output` for errors. Check a command line program by running it with real input and reading what it prints.
5. Fix what is wrong and look again, until it does what was asked. Restart a server after a change (`stop_program`, `start_program`).
6. Keep its history when `git` is there: `git init` once, then `git add -A` and `git commit -m "what works now"` after each working step. Never push.
7. End with what it is, the folder it is in, the command that starts it, what you checked and saw, and what you did not check. Stop the programs you started unless the person wants one left running.
