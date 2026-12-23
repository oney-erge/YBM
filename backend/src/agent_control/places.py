"""Two places: what belongs to the person, and what came with the program.

In a copy of the repository both are the repository. Installed as a package (`uvx ybm`, `uv tool install ybm`), what came with the program is inside the
package, and the person's settings, database and logs are in the folder `.ybm` of their home. `YBM_HOME` names another folder, for a second YBM on one
computer.
"""

from __future__ import annotations

import os
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
_REPOSITORY = _PACKAGE.parents[2]
IN_A_REPOSITORY = (_REPOSITORY / "backend" / "pyproject.toml").is_file()
CONSOLE = _PACKAGE / "static" / "admin"


def home() -> Path:
    """The folder that holds `config/`, `.env` and `.agent_control/`."""
    named = os.environ.get("YBM_HOME", "").strip()
    if named:
        return Path(named).expanduser().resolve()
    return _REPOSITORY if IN_A_REPOSITORY else Path.home() / ".ybm"


def shipped(name: str) -> Path:
    """A file or folder that came with the program, named as in the repository: `skills/starter`. backend/hatch_build.py puts it in the package."""
    return _REPOSITORY / name if IN_A_REPOSITORY else _PACKAGE / "shipped" / name


def go_home() -> None:
    """Work from the person's folder, because everything in it is opened by its path from there. In a repository the folder the command was given in
    stays, as the launchers have already gone to the right one."""
    if IN_A_REPOSITORY and not os.environ.get("YBM_HOME", "").strip():
        return
    home().mkdir(parents=True, exist_ok=True)
    os.chdir(home())
