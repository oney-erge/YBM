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
MADE_CHARS = 1200
_MAX_FILES = 8
_HEAD_LINES = 6
_MAX_READ_BYTES = 400_000
_CHANGED_KEYS = ("tables", "changed_paths", "files_created", "files_modified", "changed_files", "organized_paths")
_TEXT = frozenset({".txt", ".md", ".csv", ".tsv", ".json", ".py", ".html", ".htm", ".js", ".ts", ".css", ".log", ".xml", ".yaml", ".yml", ".ini", ".toml", ".bat", ".ps1", ".sh"})
_PATH = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/](?:(?![A-Za-z]:[\\/])[^\"'<>|?*\r\n])*|(?<![\w/:.])/(?:(?!\s/)[^\"'<>|?*\r\n])*")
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


#: What a command that starts a program begins with, when it is not the program's own name.
_RUNNERS = frozenset({"python", "python3", "py", "node", "npx", "bash", "sh"})


def _commands(request: str) -> list[tuple[str, str]]:
    """The commands the request gives between quotation marks or backticks, each with the program file it starts."""
    found: dict[str, str] = {}
    for named in re.finditer(NAMED_FILE, request):
        for mark in "`'\"":
            start, end = request.rfind(mark, 0, named.start()), request.find(mark, named.end())
            command = request[start + 1 : end] if start >= 0 and end >= 0 else ""
            words = command.split()
            if len(words) >= 2 and len(command) <= 160 and "\n" not in command and (words[0].lower() in _RUNNERS or words[0].endswith(named.group(0))):
                found.setdefault(command, named.group(0))
    return list(found.items())


def command_not_run(request: str, steps: list[dict[str, Any]]) -> str:
    """A sentence when the request gives the command that a program must answer to (`python todo.py list`) and no step ran it since the program was last written.
    A program that was only imported, or called in another way, is not proven to do what the person will type (live 12/22: it printed nothing at all)."""
    for command, name in _commands(request):
        fixed = [word for word in command.split() if not (word.isupper() or word[0] in "<[{")][1:]  # TEXT and <name> stand for a value
        written = ran = False
        for step in steps:
            tool_input = step.get("input") if isinstance(step.get("input"), dict) else {}
            operation = str(tool_input.get("operation") or "")
            files = [tool_input, *(tool_input.get("files") or []), *(tool_input.get("manifest") or [])]
            targets = [str(file.get("path") or file.get("destination") or "") for file in files if isinstance(file, dict)]
            if operation.startswith(("write", "edit", "apply")) and step.get("status") == "succeeded" and any(target.endswith(name) for target in targets):
                written, ran = True, False
            elif operation.startswith(("run", "start")) and name in str(tool_input) and all(word in str(tool_input) for word in fixed):
                ran = True
        if written and not ran:
            return (
                f"the request gives the command `{command}`, and it was not run since {name} was last written. Run exactly that command with code.interpreter (run_command; "
                "a word in capitals stands for a value, choose one), and compare what it prints with what the request says it must print."
            )
    return ""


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


def _opened(task: TaskRecord, files: list[Path], request: str, room: int) -> list[str]:
    """The files with what they hold, as far as `room` goes; the rest by name, one line for a folder, so nothing is left out.

    A file the request names comes first, then what was made last. One that was only moved is a name: it holds what it always held. (Live 12/22: eight sorted
    receipts were shown in full, summary.csv no longer fitted, and the Auditor said twice that it had not been made.)"""
    undo = task.metadata.get("undo_moves")
    moved = {Path(str(move["from"])) for move in (undo.get("moves") if isinstance(undo, dict) else None) or [] if isinstance(move, dict) and move.get("from")}
    asked = {name.casefold() for name in re.findall(NAMED_FILE, request)}
    lines: list[str] = []
    names: dict[Path, list[str]] = {}
    for path in sorted(reversed(files), key=lambda path: path.name.casefold() not in asked):
        line = ""
        if path not in moved and len(lines) < _MAX_FILES:
            try:
                line = f"{path}: " + (_listing(path) if path.is_dir() else _what_it_holds(path))
            except OSError as exc:
                line = f"{path}: cannot be read ({type(exc).__name__})"
        if line and (not lines or sum(map(len, lines)) + len(line) <= room):
            lines.append(line)
        else:
            names.setdefault(path.parent, []).append(path.name)
    return lines + [
        f"{folder}: also {', '.join(inside[:8])}{f' and {len(inside) - 8} more' if len(inside) > 8 else ''} (from this task)" for folder, inside in names.items()
    ]


def made(task: TaskRecord) -> str:
    """The files this task has made or moved so far, as they are now, for a piece of work that goes on from them."""
    return "\n".join(_opened(task, [path for path in _changed_files(task) if path.is_file()], "", MADE_CHARS))[: MADE_CHARS + 600]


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
    lines.extend(_opened(task, [path for path in files if path not in gone], request, MAX_CHARS - 1000))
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
