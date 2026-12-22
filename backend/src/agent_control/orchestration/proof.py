"""What is really there after the work: read again from the disk and the network, just before an answer is accepted.

A small model says "done" with the same ease whether or not it is. The record of its steps says what the tools reported at the time; this looks at the world
once more. Files the task changed are opened again, folders the request names are listed again, a file the request asks for by name is looked for, a page the task
started is asked for. The Auditor judges the answer against these facts next to the steps, so "I wrote the table" is measured by the table.

Only facts, no judgment and no guess about intent. Reading is bounded, nothing here changes anything, and it looks only at what the task itself changed and at the
places named in the request that the file tool may read (`resolve_allowed`): a request, or a piece of it that a model worded, opens no folder the owner has not.
"""

from __future__ import annotations

import csv
import re
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_control.orchestration.check_entries import CHECK_ENTRY_NAMES
from agent_control.orchestration.claims import NAMED_FILE
from agent_control.schemas import TaskRecord
from agent_control.tools.effects import classify_effect

#: The line above the facts where they are shown.
HEADING = "On this computer now, read again after the work (where a step says otherwise, this is what counts):"
MAX_CHARS = 2600
_MAX_FILES = 8
_HEAD_LINES = 6
_MAX_READ_BYTES = 400_000
_CHANGED_KEYS = ("changed_paths", "files_created", "files_modified", "changed_files", "organized_paths")
_TEXT = frozenset({".txt", ".md", ".csv", ".tsv", ".json", ".py", ".html", ".htm", ".js", ".ts", ".css", ".log", ".xml", ".yaml", ".yml", ".ini", ".toml", ".bat", ".ps1", ".sh"})
_PATH = re.compile(r"[A-Za-z]:[\\/](?:(?![A-Za-z]:[\\/])[^\"'<>|?*\r\n])*|(?<![\w/:.])/(?:[\w.+-]+/)*[\w.+-]+")
#: Effects after which something in the world is different: worth a second look even when the answer quotes nothing.
_CHANGES = frozenset({"created", "modified", "moved", "deleted"})


def changed_something(history: list[dict[str, Any]]) -> bool:
    """Whether a step that worked changed files or ran a program."""
    for step in history:
        if not isinstance(step, dict) or step.get("status") != "succeeded" or step.get("tool_name") in CHECK_ENTRY_NAMES:
            continue
        tool_input = step.get("input")
        operation = str(tool_input.get("operation") or "") if isinstance(tool_input, dict) else ""
        if step.get("tool_name") == "code.interpreter" and operation.startswith("run"):
            return True
        if classify_effect(str(step.get("tool_name")), operation or None) in _CHANGES:
            return True
    return False


def _path(text: str) -> Path | None:
    """The longest beginning of `text` that is on the disk ("C:\\x\\in and write a table" names C:\\x\\in), or the folder for a file that is not there yet."""
    words = text.rstrip(" .,;:!)").split(" ")
    while words:
        candidate = Path(" ".join(words).rstrip(" .,;:!)"))
        try:
            if candidate.exists():
                return candidate
            if re.fullmatch(NAMED_FILE, candidate.name) and candidate.parent.is_dir():
                return candidate.parent
        except OSError:
            return None
        words.pop()
    return None


def _named_places(request: str, resolve_allowed: Callable[[str], Path] | None) -> list[Path]:
    if resolve_allowed is None:
        return []
    places: list[Path] = []
    for match in _PATH.finditer(request):
        place = _path(match.group(0))
        if place is None or len(place.parts) < 2:
            continue
        try:
            places.append(resolve_allowed(str(place)))
        except (ValueError, OSError):
            continue
    return list(dict.fromkeys(places))


def _changed_files(task: TaskRecord) -> list[Path]:
    root = task.metadata.get("workspace_dir")
    files: list[Path] = []
    for key in _CHANGED_KEYS:
        value = task.metadata.get(key)
        for item in value if isinstance(value, list) else []:
            path = Path(str(item))
            if not path.is_absolute() and root:
                path = Path(str(root)) / path
            if path.is_absolute():
                files.append(path)
    return list(dict.fromkeys(files))


def _not_where_asked(task: TaskRecord, request: str, folders: list[Path]) -> list[tuple[str, Path | None]]:
    """The files the request names that are in none of the folders it names, each with the copy the task left somewhere else."""
    made = {path.name.lower(): path for path in _changed_files(task) if path.is_file()}
    names = dict.fromkeys(re.findall(NAMED_FILE, request)) if folders else {}
    return [(name, made.get(name.lower())) for name in names if not any((folder / name).is_file() or folder.name.lower() == name.lower() for folder in folders)]


def misplaced(task: TaskRecord, request: str, resolve_allowed: Callable[[str], Path] | None) -> str:
    """A sentence when a file the request asks for by name was made, but not in a folder the request names. Code writes to its own run folder unless it is given a
    full path, and "created compare.csv" is then true of the wrong place."""
    places = _named_places(request, resolve_allowed) or _named_places(task.objective, resolve_allowed)  # a piece may name the file and the request the folder
    folders = [place if place.is_dir() else place.parent for place in places]
    left = [(name, copy) for name, copy in _not_where_asked(task, request, folders) if copy is not None]
    if not left:
        return ""
    where = " or ".join(str(folder) for folder in dict.fromkeys(folders[:3]))
    return (
        "; ".join(f"{name} is only in {copy.parent}" for name, copy in left)
        + f", and the request asks for it in {where}. Write it there: run code that saves it under that full path, and say where it is."
    )


def _what_it_holds(path: Path) -> str:
    """One file as it is now: its size, and the first lines of a text."""
    size = path.stat().st_size
    if path.suffix.lower() not in _TEXT or size > _MAX_READ_BYTES:
        return f"{size} bytes"
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return "EMPTY"
    head = "\n".join(f"    {line[:160]}" for line in lines[:_HEAD_LINES])
    more = f"\n    ... {len(lines) - _HEAD_LINES} more lines" if len(lines) > _HEAD_LINES else ""
    if path.suffix.lower() in {".csv", ".tsv"}:
        rows = sum(1 for row in csv.reader(lines, delimiter="\t" if path.suffix.lower() == ".tsv" else ",") if any(cell.strip() for cell in row))
        return f"{max(0, rows - 1)} rows under the header\n{head}{more}"
    return f"{len(lines)} lines\n{head}{more}"


def _listing(folder: Path) -> str:
    entries = sorted(folder.iterdir(), key=lambda entry: (entry.is_file(), entry.name.lower()))
    names = [f"{entry.name}/ ({sum(1 for _ in entry.iterdir())} inside)" if entry.is_dir() else entry.name for entry in entries[:30]]
    return f"{len(entries)} entries: {', '.join(names)}{', ...' if len(entries) > 30 else ''}"


def _answers(url: str) -> bool:
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 80), timeout=2):
            return True
    except OSError:
        return False


def facts(task: TaskRecord, request: str, resolve_allowed: Callable[[str], Path] | None = None) -> str:
    """What is there now, for the request `request` of this task; empty when there is nothing on this computer to look at. `resolve_allowed` is the file tool's own
    check of a path (a ValueError outside the folders it may read); without it only what the task changed is looked at."""
    lines: list[str] = []
    places = _named_places(request, resolve_allowed)
    folders = [place for place in places if place.is_dir()]
    files = list(dict.fromkeys([*(place for place in places if place.is_file()), *_changed_files(task)]))
    files += [folder / name for name in dict.fromkeys(re.findall(NAMED_FILE, request)) for folder in folders if (folder / name).is_file() and folder / name not in files]
    for name, copy in _not_where_asked(task, request, [*folders, *(place.parent for place in places if place.is_file())]):
        lines.append(f"{name}: there is no file with this name in {', '.join(str(folder) for folder in folders[:3])}" + (f"; there is one in {copy.parent}" if copy else ""))
    gone = [path for path in files if not path.exists()]
    for path in [path for path in files if path not in gone][-_MAX_FILES:]:
        try:
            lines.append(f"{path}: " + (_listing(path) if path.is_dir() else _what_it_holds(path)))
        except OSError as exc:
            lines.append(f"{path}: cannot be read ({type(exc).__name__})")
    if gone and len(gone) <= 4:
        lines.extend(f"{path}: not there now" for path in gone)
    for folder in folders[:3]:
        try:
            lines.append(f"{folder}: {_listing(folder)}")
        except OSError as exc:
            lines.append(f"{folder}: cannot be read ({type(exc).__name__})")
    url = task.metadata.get("preview_url")
    if isinstance(url, str) and url.startswith("http"):
        lines.append(f"{url}: {'answers' if _answers(url) else 'DOES NOT ANSWER'}")
    return "\n".join(lines)[:MAX_CHARS]
