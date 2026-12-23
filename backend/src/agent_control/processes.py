"""Programs by their number: whether one is still the same program, what it was started with, and how to end it with everything it started.

The system gives the number of a program that has ended to the next one. A number kept in a file therefore names nothing by itself: keep it with
`started(pid)`, and ask `same(pid, started)` before doing anything to it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

_QUIET = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def import_numpy() -> None:
    """Load numpy without the buffer its maths library sets aside for every thread of the processor: 500 MB on 16 threads, and nothing here uses them
    (the speech models have threads of their own). The setting is read once, while numpy loads, and taken back: a program started from here must not get it."""
    name = "OPENBLAS_NUM_THREADS"
    if "numpy" in sys.modules or name in os.environ:
        return
    os.environ[name] = "1"
    try:
        import numpy  # noqa: F401
    finally:
        del os.environ[name]


def started(pid: int) -> str | None:
    """When the program with this number started, in the system's own words, or None when there is none."""
    if pid <= 0:
        return None
    if sys.platform == "win32":
        return _started_windows(pid)
    if sys.platform.startswith("linux"):
        try:  # after the name in brackets, which may hold anything: the state, and nineteen fields on the start in clock ticks
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
        except OSError:
            return None
        return None if fields[0] in {"Z", "X"} else fields[19]
    state, _, when = _ps(pid, "stat=,lstart=").partition(" ")
    return None if not state or state.startswith("Z") else when.strip()


def same(pid: int, when: str | None) -> bool:
    """Whether the program that had this number then still runs."""
    return when is not None and started(pid) == when


def command_line(pid: int) -> str:
    """What the program was started with, or "" when that cannot be told."""
    if sys.platform != "win32":
        return _ps(pid, "args=")
    try:
        return subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, timeout=15, creationflags=_QUIET,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def end_tree(pid: int, *, gently: bool = False) -> None:
    """Stop a program and everything it started. `gently` lets it tidy up first, where the system has a way to ask (not for a Windows program without a window)."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10, creationflags=_QUIET)
        else:
            os.killpg(pid, signal.SIGTERM if gently else signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass


def _ps(pid: int, columns: str) -> str:
    try:
        return subprocess.run(["ps", "-p", str(int(pid)), "-o", columns], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _started_windows(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # ask about it, and nothing else
    if not handle:
        return None
    try:
        code, made, *rest = wintypes.DWORD(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # 259: still running
            return None
        if not kernel.GetProcessTimes(handle, ctypes.byref(made), *(ctypes.byref(value) for value in rest)):
            return None
        return str((made.dwHighDateTime << 32) + made.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)
