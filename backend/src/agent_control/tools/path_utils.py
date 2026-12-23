from __future__ import annotations

import difflib
import re
from pathlib import Path


def safe_path_segment(value: str, *, fallback: str) -> str:
    """Sanitize a model/user-derived value before using it as one path part."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return cleaned or fallback


#: Said when a call names a place outside the task's folder: which tool writes there.
ELSEWHERE = "This tool writes only in the task's own folder; a file in a folder of the person is written with filesystem.manage write_text_file."


def workspace_dir_for_task(root_dir: str | Path, task_id: str) -> Path:
    """The one folder of a task: what workspace.manage writes, what code.interpreter writes and runs, and the documents that go nowhere else are all here.

    Each tool had a folder of its own, and a small model went back and forth between them: it wrote a program with one, could not find it with the next, and
    copied it to a third (live 12/22, a 20 line program: 18 steps and not delivered)."""
    root = Path(root_dir).expanduser().resolve()
    workspace = (root / safe_path_segment(task_id, fallback="task")).resolve()
    if root != workspace and root not in workspace.parents:
        raise ValueError("workspace path escaped configured root")
    return workspace


# Windows marks a OneDrive "Files On-Demand" file that has not been downloaded with these attributes.
_RECALL_ON_DATA_ACCESS = 0x400000
_RECALL_ON_OPEN = 0x40000
_OFFLINE = 0x1000


def is_online_only(path: object) -> bool:
    """True for a cloud file (OneDrive Files On-Demand) whose content is not on this computer.

    Reading one fails with a misleading "not a zip file" or a permission error, and a model told only that
    reports the file as corrupted. The file is fine; it just has to be kept on the device first.
    """
    import os

    try:
        attributes = getattr(os.stat(str(path)), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & (_RECALL_ON_DATA_ACCESS | _RECALL_ON_OPEN | _OFFLINE))


ONLINE_ONLY_MESSAGE = (
    "{name} is stored only in the cloud (OneDrive) and has not been downloaded to this computer, so it cannot be read. "
    "In File Explorer, right-click it and choose \"Always keep on this device\", then ask again."
)


def names_in(folder: Path, wanted: str, *, folders: bool = False) -> str:
    """What is there instead of a name that is not, for the error: the closest names first. Told only "does not exist", a small model tries the next name it can think
    of (live 12/22: fourteen surnames, one after another, for a folder of twenty letters)."""
    try:
        names = sorted(item.name for item in folder.iterdir() if item.is_dir() == folders and not item.name.startswith("."))
    except OSError:
        return ""
    if not names:
        return ""
    close = difflib.get_close_matches(wanted, names, n=3, cutoff=0.6)
    shown = [*close, *[name for name in names if name not in close]]
    listed: list[str] = []
    while shown and sum(map(len, listed)) + len(shown[0]) < 360 and len(listed) < 24:
        listed.append(shown.pop(0))
    kind = "folder" if folders else "file"
    return f". In {folder} there {'is' if len(names) == 1 else 'are'} {len(names)} {kind}{'' if len(names) == 1 else 's'}: {', '.join(listed)}{', ...' if shown else ''}"
