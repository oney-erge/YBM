"""Where the person's things and the shipped things are, in a repository and in a package (scripts/check_package.py tries the real package)."""

from __future__ import annotations

import re
from pathlib import Path

from agent_control import places

SOURCE = Path(places.__file__).parent
REPOSITORY = SOURCE.parents[2]


def test_in_a_repository_a_command_stays_where_it_was_given(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("YBM_HOME", raising=False)
    places.go_home()
    assert Path.cwd() == tmp_path and places.home() == REPOSITORY


def test_a_package_works_from_the_persons_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("YBM_HOME", raising=False)
    monkeypatch.setattr(places, "IN_A_REPOSITORY", False)
    monkeypatch.setattr(places.Path, "home", lambda: tmp_path / "person")
    places.go_home()
    assert Path.cwd() == tmp_path / "person" / ".ybm"
    assert places.shipped("skills/starter") == SOURCE / "shipped" / "skills/starter"


def test_a_second_ybm_has_a_folder_of_its_own(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("YBM_HOME", str(tmp_path / "second"))
    places.go_home()
    assert Path.cwd() == places.home() == (tmp_path / "second").resolve()


def test_everything_the_program_asks_for_is_put_in_the_package() -> None:
    hook = (REPOSITORY / "backend" / "hatch_build.py").read_text(encoding="utf-8")
    shipped = set(re.findall(r'"([^"]+)"', re.search(r"SHIPPED = \((.*?)\)", hook, re.S).group(1)))
    asked = {name for path in SOURCE.rglob("*.py") for name in re.findall(r'places\.shipped\("([^"]+)"\)', path.read_text(encoding="utf-8"))}
    assert asked - shipped == {"frontend", "whatsapp-bridge"}  # the console's source, and a program for Node.js: who needs one is told where to get it
    assert all((REPOSITORY / name).exists() for name in shipped)
