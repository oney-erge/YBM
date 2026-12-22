"""Programs the assistant runs while it builds something: what a command may not do, what it may see, and the ones that keep running.

A command runs in the run's folder, behind `adapters.code_interpreter.allow_commands`, the terminal capability and the same approval as
running code. The checks here are a second line, not a sandbox: a command can do what its program can do, which is why it is shown to the
owner before it runs.
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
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


def program_env() -> dict[str, str]:
    """What a program is started with. A Python program also says which values it held where an error stopped it (program_start/sitecustomize.py)."""
    env = clean_env()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).parent / "program_start"), env.get("PYTHONPATH")]))
    return env


def refusal(command: str, *, may_push: bool, may_install: bool) -> str | None:
    """Why this command is not run, or None: a push and an install have their own switches, and a command is no way around them."""
    if not may_push and _PUSH.search(command):
        return "pushing to a Git remote is switched off (the github.push capability), so this command was not run"
    if not may_install and _INSTALL.search(command):
        return "installing packages is switched off (adapters.dependencies and the dependencies.install capability), so this command was not run"
    return None


class Group:
    """A program and everything it starts, stopped together, also after the first one has ended. On Windows that takes a job object:
    `taskkill /T` follows parents, and a child started with `start /b` outlives its parent."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._job = _job_of(pid) if sys.platform == "win32" else None

    def kill(self) -> None:
        if self._job:
            ctypes.windll.kernel32.TerminateJobObject(wintypes.HANDLE(self._job), 1)
        else:
            kill_tree(self.pid)

    def close(self) -> None:
        """Whatever of the group still runs ends here."""
        if self._job:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._job))
            self._job = None
        elif sys.platform != "win32":
            kill_tree(self.pid)


def _job_of(pid: int) -> int | None:
    """A job holding this process and its later children, which ends them when it is closed; None where one cannot be made."""
    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("Memory", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = Extended()
    limits.Basic.LimitFlags = 0x2000  # kill everything when the job is closed, also if this process dies
    process = kernel.OpenProcess(0x0101, False, pid)  # set quota and terminate
    made = bool(
        process
        and kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        and kernel.AssignProcessToJobObject(job, process)
    )
    if process:
        kernel.CloseHandle(process)
    if not made:
        kernel.CloseHandle(job)
        return None
    return job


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
    #: The task that started it: another task does not see it, whatever folder it names.
    task_id: str
    group: Group

    def tail(self) -> str:
        try:
            return self.log.read_bytes()[-TAIL_CHARS:].decode(errors="replace")
        except OSError:
            return ""


#: Module-wide, so a program outlives the rebuild of the tools that follows a changed config. All are stopped when the process ends.
_RUNNING: dict[str, Program] = {}
_numbers = itertools.count(1)


def start(command: str, cwd: Path, task_id: str = "") -> tuple[str, Program]:
    """Start a command that keeps running (a server), with what it prints going to a file. When a fourth starts, one that has ended
    makes room, or else the oldest is stopped."""
    for name, running in list(_RUNNING.items()):
        if len(_RUNNING) >= MAX_RUNNING and running.process.poll() is not None:
            stop(name)
    while len(_RUNNING) >= MAX_RUNNING:
        stop(next(iter(_RUNNING)))
    name = f"p{next(_numbers)}"
    log = cwd / f".{name}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            command, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, env=program_env(),
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
            start_new_session=sys.platform != "win32",
        )
    _RUNNING[name] = Program(process, command, log, task_id, Group(process.pid))
    return name, _RUNNING[name]


def get(name: str, task_id: str | None = None) -> Program:
    """The program by its name; with a task, only one that task started, or one that a finished task left running."""
    mine = {key: value for key, value in _RUNNING.items() if task_id is None or value.task_id in (task_id, "")}
    program = mine.get(name)
    if program is None:
        running = ", ".join(f"{key} ({value.command[:40]})" for key, value in mine.items()) or "none"
        raise ValueError(f"no program {name}; running: {running}")
    return program


def stop(name: str, task_id: str | None = None) -> Program:
    program = get(name, task_id)
    program.group.kill()
    try:
        program.process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        logger.warning("program %s did not stop", name)
    program.group.close()
    _RUNNING.pop(name, None)
    return program


def owners() -> set[str]:
    """The tasks that have a program kept."""
    return {program.task_id for program in _RUNNING.values() if program.task_id}


def release(task_id: str) -> None:
    """What a task that has ended left running is the owner's: a later task may look at it or stop it."""
    for program in _RUNNING.values():
        if program.task_id == task_id:
            program.task_id = ""


def stop_for(task_id: str) -> None:
    for name, program in list(_RUNNING.items()):
        if program.task_id == task_id:
            stop(name)


@atexit.register
def stop_all() -> None:
    for name in list(_RUNNING):
        try:
            stop(name)
        except ValueError:
            pass
