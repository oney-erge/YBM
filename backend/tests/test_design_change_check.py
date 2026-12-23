"""The change rule's check (scripts/check_design_change.py, docs/DESIGN.md): a Minimal change may not do what only a Design change may do."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_design_change.py"
spec = importlib.util.spec_from_file_location("check_design_change", SCRIPT)
rule = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules["check_design_change"] = rule  # a dataclass looks its module up here
spec.loader.exec_module(rule)

P = rule.PRODUCT
GOOD = {"wording_patterns": 10, "call_rewrite_lines": 100}


def _body(minimal: bool = False, design: bool = False) -> str:
    return f"- [{'x' if minimal else ' '}] Minimal: fits a home\n- [{'X' if design else ' '}] Design: has an entry\n"


def test_the_ticked_box_is_the_label():
    assert rule.labels_in(_body(minimal=True)) == ["minimal"]
    assert rule.labels_in(_body(design=True)) == ["design"]
    assert rule.labels_in(_body()) == []
    assert rule.labels_in(_body(minimal=True, design=True)) == ["minimal", "design"]
    assert rule.labels_in("") == []


def test_a_change_with_no_product_code_needs_no_label():
    changes = [rule.Change("docs/USING.md", "M", ["words"]), rule.Change("backend/tests/test_x.py", "A", ["def test(): pass"])]
    assert rule.check(changes, "", GOOD, GOOD) == []


def test_product_code_needs_exactly_one_label():
    changes = [rule.Change(P + "goals.py", "M", ["x = 1"])]
    assert "neither" in rule.check(changes, "", GOOD, GOOD)[0]
    assert "both" in rule.check(changes, _body(minimal=True, design=True), GOOD, GOOD)[0]
    assert rule.check(changes, _body(minimal=True), GOOD, GOOD) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (rule.Change(P + "new_thing.py", "A", ["x = 1"]), "a new module"),
        (rule.Change(P + "storage/migrations.py", "M", ['    "CREATE TABLE plans (id TEXT)",']), "a new table"),
        (rule.Change(P + "storage/migrations.py", "M", ['    "ALTER TABLE tasks ADD COLUMN note TEXT",']), "a new table"),
        (rule.Change(P + "config.py", "M", ["    scope_more: bool = False"]), "a new config key"),
        (rule.Change(P + "tools/plan_manage.py", "M", ["    ToolDefinition("]), "a new tool"),
        (rule.Change(P + "tools/plan_manage.py", "M", ["        operations=('create', 'show'),"]), "a new tool"),
        (rule.Change(P + "tools/contracts.py", "M", ['    operation: Literal["a", "b"]']), "a new tool operation"),
        (rule.Change(P + "orchestration/ladder.py", "M", ["_X = re.compile(r'try again')"]), "new pattern that matches wording"),
        (rule.Change(P + "clarification.py", "M", ["_X = re.compile(r'you choose')"]), "new pattern that matches wording"),
        (rule.Change(P + "prompts/tasks/new.md", "A", ["a rule"]), "a new prompt file"),
    ],
)
def test_minimal_may_not_do_what_only_design_may(change, expected):
    problems = rule.check([change], _body(minimal=True), GOOD, GOOD)
    assert problems and expected in " ".join(problems), problems


@pytest.mark.parametrize(
    ("path", "added", "removed"),
    [
        ("tools/local_workspace.py", '            operations=("prepare", "launch"),', '            operations=("prepare", "launch", "preview"),'),
        ("tools/contracts.py", '    made_from: Literal["output", "files"]', '    made_from: Literal["output", "template", "files"]'),
        ("tools/plan_manage.py", "    ToolDefinition(  # moved", "    ToolDefinition("),
        ("config.py", "    scope_more: bool = True", "    scope_more: bool = False"),
    ],
)
def test_what_was_there_before_is_not_new(path, added, removed):
    assert rule.check([rule.Change(P + path, "M", [added], [removed])], _body(minimal=True), GOOD, GOOD) == []
    assert rule.check([rule.Change(P + path, "M", [removed], [])], _body(minimal=True), GOOD, GOOD) != []


def test_a_new_operation_beside_the_old_ones_is_new():
    change = rule.Change(P + "tools/plan_manage.py", "M", ["        operations=('create', 'show'),"], ["        operations=('create',),"])
    assert "a new tool or tool operation" in " ".join(rule.check([change], _body(minimal=True), GOOD, GOOD))


def test_a_pattern_outside_the_homes_that_read_wording_is_not_wording():
    change = rule.Change(P + "storage/redaction.py", "M", ["_KEY = re.compile(r'sk-[a-z]+')"])
    assert rule.check([change], _body(minimal=True), GOOD, GOOD) == []


def test_minimal_is_small():
    big = rule.Change(P + "goals.py", "M", [f"x{i} = {i}" for i in range(rule.MINIMAL_LINES + 1)])
    assert "added lines of product code" in " ".join(rule.check([big], _body(minimal=True), GOOD, GOOD))
    comments_and_blanks = rule.Change(P + "goals.py", "M", ["# note", "", "x = 1"] * 100)
    assert rule.check([comments_and_blanks], _body(minimal=True), GOOD, GOOD) == []


def test_design_needs_an_entry_in_the_design_doc():
    changes = [rule.Change(P + "memory_index.py", "A", ["x = 1"])]
    assert "docs/DESIGN.md" in rule.check(changes, _body(design=True), GOOD, GOOD)[0]
    changes.append(rule.Change("docs/DESIGN.md", "M", ["entry"]))
    assert rule.check(changes, _body(design=True), GOOD, GOOD) == []


ENTRY = """### X1. One loop (2026-12-23)

**What failed.** Two loops. **Home.** `orchestration/`. **What it replaces
and deletes.** The desktop loop. {promise}**Measured.** Unit tests; not tried with a model.
"""


def test_a_new_entry_says_all_four_things():
    changes = [rule.Change(P + "goals.py", "M", ["x = 1"]), rule.Change("docs/DESIGN.md", "M", ["### X1. One loop (2026-12-23)"])]
    whole = ENTRY.format(promise="")  # the part's name broken over two lines is still there
    assert rule.check(changes, _body(design=True), GOOD, GOOD, design=whole) == []
    problems = rule.check(changes, _body(design=True), GOOD, GOOD, design=whole.replace("**Measured.**", ""))
    assert len(problems) == 1 and "does not say: Measured" in problems[0]
    older = [changes[0], rule.Change("docs/DESIGN.md", "M", ["a sentence added to an entry that was there"])]
    assert rule.check(older, _body(design=True), GOOD, GOOD, design="### D0. The rule\n\n**What failed.** Much.\n") == []


def test_a_promise_to_delete_holds_up_the_next_design_change_once_its_day_has_passed():
    changes = [rule.Change(P + "goals.py", "M", ["x = 1"]), rule.Change("docs/DESIGN.md", "M", ["entry"])]
    promised = ENTRY.format(promise="**Still to delete by 2027-02-01.** The old loop in the worker. ")
    assert rule.check(changes, _body(design=True), GOOD, GOOD, design=promised, today=date(2027, 2, 1)) == []
    problems = rule.check(changes, _body(design=True), GOOD, GOOD, design=promised, today=date(2027, 2, 2))
    assert len(problems) == 1 and "The old loop in the worker" in problems[0] and "X1. One loop" in problems[0]
    assert rule.check(changes[:1], _body(minimal=True), GOOD, GOOD, design=promised, today=date(2027, 2, 2)) == []  # a fix is never held up by it


def test_the_engine_s_size_may_move_a_little_and_no_more():
    limit = rule.DRIFT["engine_lines"]
    before = {**GOOD, "engine_lines": 1000}
    for now in (1000 - limit, 1000 + limit):
        assert rule.check([], "", {**GOOD, "engine_lines": now}, before) == []
    assert "went up" in rule.check([], "", {**GOOD, "engine_lines": 1001 + limit}, before)[0]
    assert "went down" in rule.check([], "", {**GOOD, "engine_lines": 999 - limit}, before)[0]


def test_a_count_may_go_down_only_when_it_is_written_down():
    lower = {"wording_patterns": 8, "call_rewrite_lines": 100}
    assert "went down" in rule.check([], "", lower, GOOD)[0]
    assert rule.check([rule.Change("docs/design_baseline.json", "M", ["8"])], "", lower, GOOD) == []


def test_a_count_goes_up_only_in_a_design_change_that_says_so():
    higher = {"wording_patterns": 11, "call_rewrite_lines": 100}
    product = rule.Change(P + "goals.py", "M", ["x = 1"])
    problems = rule.check([product], _body(minimal=True), higher, GOOD)
    assert any("went up" in p for p in problems)
    design = [product, rule.Change("docs/DESIGN.md", "M", ["entry"])]
    assert any("went up" in p for p in rule.check(design, _body(design=True), higher, GOOD))
    design.append(rule.Change("docs/design_baseline.json", "M", ["11"]))
    assert rule.check(design, _body(design=True), higher, GOOD) == []


def test_a_missing_baseline_is_asked_for():
    assert "no baseline" in rule.check([], "", GOOD, {})[0]


def test_the_counts_read_the_tree(tmp_path):
    (tmp_path / (P + "orchestration")).mkdir(parents=True)
    (tmp_path / (P + "orchestration") / "a.py").write_text("import re\nA = re.compile('x')\nB = re.compile('y')\n", encoding="utf-8")
    (tmp_path / (P + "orchestration") / "call_rewrites.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (tmp_path / (P + "tools")).mkdir(parents=True)
    (tmp_path / (P + "tools") / "other.py").write_text("C = re.compile('z')\n", encoding="utf-8")
    assert rule.counts(tmp_path) == {"wording_patterns": 2, "call_rewrite_lines": 3, "engine_lines": 6}


def test_the_baseline_in_the_repository_is_today_s_count():
    # The ratchet only means something when the file in the repository is true: a count that went down was written down in the same change.
    assert not rule.ratchet_problems(rule.counts(), rule.read_baseline(), label=None, baseline_changed=False)


def test_the_diff_is_read_from_git(tmp_path, monkeypatch):
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("one = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("checkout", "-q", "-b", "change")
    (tmp_path / "a.py").write_text("one = 1\ntwo = 2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("three = 3\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "change")
    monkeypatch.setattr(rule, "ROOT", tmp_path)
    got = {c.path: c for c in rule.changes_since("main")}
    assert got["a.py"].status == "M" and got["a.py"].added == ["two = 2"]
    assert got["b.py"].status == "A" and got["b.py"].added == ["three = 3"]
