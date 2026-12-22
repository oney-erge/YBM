"""Programs the assistant runs while it builds something: what a command may not do, what it may see, and the ones that keep running.

A command runs in the run's folder, behind `adapters.code_interpreter.allow_commands`, the terminal capability and the same approval as
running code. The checks here are a second line, not a sandbox: a command can do what its program can do, which is why it is shown to the
owner before it runs.
"""

from __future__ import annotations

import atexit
import itertools
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import re
import signal
import subprocess
import sys

logger = logging.getLogger(__name__)

#: Variables whose names say they hold a secret are not given to anything the assistant runs: it could print one into a task's output.
_SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASS|CREDENTIAL|COOKIE|AUTH", re.IGNORECASE)
_PUSH = re.compile(r"\bgit\b[^|;&\n]*\bpush\b", re.IGNORECASE)
_INSTALL = re.compile(
    r"\b(?:pip3?|npm|pnpm|yarn|winget|choco|apt|apt-get|brew|cargo|go|gem|uv)(?:\.cmd|\.exe)?\b[^|;&\n]*\b(?:install|add)\b|\bnpm\s+(?:i|ci)\b",
    re.IGNORECASE,
)
MAX_RUNNING = 3
TAIL_CHARS = 4_000


def clean_env(env_file: str | Path = ".env") -> dict[str, str]:
    """This process's environment without secrets: the names that look like one, and every name the .env file sets."""
    private: set[str] = set()
    try:
        for line in Path(env_file).read_text(encoding="utf-8", errors="replace").splitlines():
            name, separator, _value = line.strip().removeprefix("export ").partition("=")
            if separator and not name.startswith("#"):
                private.add(name.strip().upper())
    except OSError:
        pass
    return {name: value for name, value in os.environ.items() if not _SECRET_NAME.search(name) and name.upper() not in private}


def refusal(command: str, *, may_push: bool, may_install: bool) -> str | None:
    """Why this command is not run, or None: a push and an install have their own switches, and a command is no way around them."""
    if not may_push and _PUSH.search(command):
        return "pushing to a Git remote is switched off (the github.push capability), so this command was not run"
    if not may_install and _INSTALL.search(command):
        return "installing packages is switched off (adapters.dependencies and the dependencies.install capability), so this command was not run"
    return None


def kill_tree(pid: int) -> None:
    """Stop a program and everything it started."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.killpg(pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        logger.debug("could not stop program %s", pid, exc_info=True)


@dataclass
class Program:
    process: subprocess.Popen
    command: str
    log: Path

    def tail(self) -> str:
        try:
            return self.log.read_bytes()[-TAIL_CHARS:].decode(errors="replace")
        except OSError:
            return ""


#: Module-wide, so a program outlives the rebuild of the tools that follows a changed config. All are stopped when the process ends.
_RUNNING: dict[str, Program] = {}
_numbers = itertools.count(1)


def start(command: str, cwd: Path) -> tuple[str, Program]:
    """Start a command that keeps running (a server), with what it prints going to a file. The oldest is stopped when a fourth starts."""
    while len(_RUNNING) >= MAX_RUNNING:
        stop(next(iter(_RUNNING)))
    name = f"p{next(_numbers)}"
    log = cwd / f".{name}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            command, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, env=clean_env(),
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            start_new_session=sys.platform != "win32",
        )
    _RUNNING[name] = Program(process, command, log)
    return name, _RUNNING[name]


def get(name: str) -> Program:
    program = _RUNNING.get(name)
    if program is None:
        running = ", ".join(f"{key} ({value.command[:40]})" for key, value in _RUNNING.items()) or "none"
        raise ValueError(f"no program {name}; running: {running}")
    return program


def stop(name: str) -> Program:
    program = get(name)
    if program.process.poll() is None:
        kill_tree(program.process.pid)
        try:
            program.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("program %s did not stop", name)
    _RUNNING.pop(name, None)
    return program


@atexit.register
def stop_all() -> None:
    for name in list(_RUNNING):
        try:
            stop(name)
        except ValueError:
            pass
