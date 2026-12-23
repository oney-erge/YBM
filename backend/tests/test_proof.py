"""What is read again after the work, before an answer is accepted (orchestration/proof.py): the disk and the network, not what a step said."""

from __future__ import annotations

from dataclasses import replace
import socket

import pytest

from agent_control.orchestration import proof
from agent_control.schemas import TaskRecord
from agent_control.tools.filesystem_manage import FilesystemManageAdapter


def _facts(tmp_path, request, *, roots=None, **metadata):
    allowed = FilesystemManageAdapter([str(root) for root in (roots if roots is not None else [tmp_path])]).resolve_allowed
    return proof.facts(TaskRecord(objective=request, metadata=metadata), request, allowed)


def test_a_table_is_opened_and_its_rows_are_counted_whatever_the_step_said(tmp_path):
    table = tmp_path / "out" / "receipts.csv"
    table.parent.mkdir()
    table.write_text("shop,amount\n" + "".join(f"shop {n},{n}\n" for n in range(9)), encoding="utf-8")
    found = _facts(tmp_path, f"Write the receipts into {table.parent} as a table", changed_paths=[str(table)])
    assert "9 rows under the header" in found and "shop,amount" in found and "more lines" in found
    table.write_text("shop,amount\n", encoding="utf-8")
    assert "0 rows under the header" in _facts(tmp_path, "x", changed_paths=[str(table)])
    table.write_text("", encoding="utf-8")
    assert "EMPTY" in _facts(tmp_path, "x", changed_paths=[str(table)])


def test_a_file_the_request_asks_for_that_is_not_there_is_named(tmp_path):
    folder = tmp_path / "with a space"
    folder.mkdir()
    (folder / "notes.txt").write_text("one\ntwo\n", encoding="utf-8")
    found = _facts(tmp_path, f"Read {folder} and write summary.md there")
    assert "summary.md: there is no file with this name" in found and "1 entries: notes.txt" in found
    (folder / "summary.md").write_text("# Both\n", encoding="utf-8")
    found = _facts(tmp_path, f"Read {folder} and write summary.md there")
    assert "no file with this name" not in found and "# Both" in found


def test_two_folders_and_an_address_in_one_sentence_are_told_apart(tmp_path):
    """The path is read the same way on every system: spaces belong to it, and an address before it does not swallow it."""
    for name in ("in here", "out there"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name[:2]}.txt").write_text("x\n", encoding="utf-8")
    found = _facts(tmp_path, f"Compare http://127.0.0.1:9/list with {tmp_path / 'in here'} and {tmp_path / 'out there'} please")
    assert "1 entries: in.txt" in found and "1 entries: ou.txt" in found


def test_a_file_the_task_changed_that_is_gone_is_said_to_be_gone(tmp_path):
    assert "report.md: not there now" in _facts(tmp_path, "x", files_created=["report.md"], workspace_dir=str(tmp_path))


def test_a_place_the_file_tool_may_not_read_is_not_opened_by_naming_it(tmp_path):
    """A request can name any path, and the wording of a piece is the model's: neither opens a folder that the settings do not."""
    private, open_folder = tmp_path / "private", tmp_path / "open"
    for folder in (private, open_folder):
        folder.mkdir()
        (folder / "keys.txt").write_text(f"secret of {folder.name}", encoding="utf-8")
    request = f"Compare {private / 'keys.txt'} with {open_folder / 'keys.txt'}, both in {private}"
    found = _facts(tmp_path, request, roots=[open_folder])
    assert "secret of open" in found and "secret of private" not in found and "private" not in found
    assert _facts(tmp_path, request, roots=[]) == ""
    assert proof.facts(TaskRecord(objective=request), request) == ""  # and nothing at all when the file tool is off


def test_a_page_the_task_started_is_asked_for(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}/"
        assert f"{url}: answers" in _facts(tmp_path, "x", preview_url=url)
    assert f"{url}: DOES NOT ANSWER" in _facts(tmp_path, "x", preview_url=url)


@pytest.mark.parametrize("step, changed", [
    ({"tool_name": "code.interpreter", "input": {"operation": "run_python"}, "status": "succeeded"}, True),
    ({"tool_name": "filesystem.manage", "input": {"operation": "write_text_file"}, "status": "succeeded"}, True),
    ({"tool_name": "filesystem.manage", "input": {"operation": "write_text_file"}, "status": "failed"}, False),
    ({"tool_name": "filesystem.manage", "input": {"operation": "read_file"}, "status": "succeeded"}, False),
    ({"tool_name": "web.search", "input": {"query": "x"}, "status": "succeeded"}, False),
])
def test_the_second_look_is_for_work_that_changed_something(step, changed):
    assert proof.changed_something([step]) is changed


def test_what_is_shown_is_bounded(tmp_path):
    for number in range(60):
        (tmp_path / f"a rather long file name number {number}.txt").write_text("x" * 500, encoding="utf-8")
    found = _facts(tmp_path, f"Look through {tmp_path}", changed_paths=[str(path) for path in tmp_path.iterdir()])
    assert len(found) <= proof.MAX_CHARS


def _misplaced(tmp_path, request, **metadata):
    task = TaskRecord(objective=request, metadata={"workspace_dir": str(tmp_path / "run"), **metadata})
    return proof.misplaced(task, request, FilesystemManageAdapter([str(tmp_path / "mine")]).resolve_allowed)


def test_a_file_that_was_made_only_in_the_runs_own_folder_is_not_where_it_was_asked_for(tmp_path):
    """Delivery suite, old engine (12/22): compare.csv was right and in the scratch folder of the run, and the answer named the owner's folder."""
    for name in ("mine", "run"):
        (tmp_path / name).mkdir()
    (tmp_path / "run" / "compare.csv").write_text("shop,total\nA,1\n", encoding="utf-8")
    into, as_path = f"Make compare.csv in {tmp_path / 'mine'} with the cheapest first", f"Write the prices to {tmp_path / 'mine' / 'compare.csv'}, cheapest first"
    for request in (into, as_path):
        said = _misplaced(tmp_path, request, files_created=["script.py", "compare.csv"])
        assert "compare.csv is only in" in said and str(tmp_path / "mine") in said and "script.py" not in said
        assert "there is one in" in _facts(tmp_path, request, files_created=["compare.csv"], workspace_dir=str(tmp_path / "run"))
    (tmp_path / "mine" / "compare.csv").write_text("shop,total\nA,1\n", encoding="utf-8")
    for request in (into, as_path):
        assert _misplaced(tmp_path, request, files_created=["script.py", "compare.csv"]) == ""


def test_a_file_that_is_asked_for_nowhere_in_particular_may_stay_in_the_runs_folder(tmp_path):
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "compare.csv").write_text("x", encoding="utf-8")
    assert _misplaced(tmp_path, "Make compare.csv with the prices", files_created=["compare.csv"]) == ""


@pytest.mark.asyncio
async def test_the_model_is_sent_back_to_put_the_file_where_it_was_asked_for(tmp_path):
    from agent_control.schemas import TaskStatus
    from helpers import make_repos
    from test_work_order import _done, _Provider, _Seen, _worker

    for name in ("mine", "run"):
        (tmp_path / name).mkdir()
    (tmp_path / "run" / "compare.csv").write_text("shop,total\nA,1\n", encoding="utf-8")
    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Seen([_done("The table is there.")], _Provider()))
    worker.executor.adapters["filesystem.manage"] = FilesystemManageAdapter([str(tmp_path / "mine")])
    ran = {"tool_name": "code.interpreter", "input": {"operation": "run_python"}, "status": "succeeded", "output_summary": "Created: compare.csv"}
    task = repos.tasks.create(f"Make compare.csv in {tmp_path / 'mine'}", metadata={
        "operator_loop": True, "operator_history": [ran], "workspace_dir": str(tmp_path / "run"), "files_created": ["compare.csv"], "work": {"pieces": [], "told": 0},
    })
    task = await worker.process_task(repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.RUNNING).id)
    assert task.status == TaskStatus.RUNNING and "compare.csv is only in" in task.metadata["operator_history"][-1]["error"]


def _receipts(tmp_path, count=12):
    """Twelve receipts that were sorted into a folder, and the table that was asked for, made last."""
    folder = tmp_path / "receipts" / "2026-06"
    folder.mkdir(parents=True)
    moved = []
    for number in range(count):
        moved.append(folder / f"scan_{number}.txt")
        moved[-1].write_text("\n".join(["NOLAN HARDWARE", "Date: 2026-06-23", *[f"  item {n}   24.84" for n in range(9)]]), encoding="utf-8")
    table = tmp_path / "summary.csv"
    table.write_text("date,shop,total\n" + "2026-06-23,Nolan Hardware,39.65\n" * count, encoding="utf-8")
    moves = {"moves": [{"from": str(path), "to": str(tmp_path / path.name)} for path in moved]}
    return table, {"changed_paths": [str(path) for path in [*moved, table]], "undo_moves": moves}


def test_the_file_that_was_asked_for_is_shown_first_and_sorted_files_are_only_named(tmp_path):
    """Live 12/22: eight sorted receipts were shown in full, summary.csv no longer fitted, and the Auditor said twice that it had not been made."""
    table, record = _receipts(tmp_path)
    found = _facts(tmp_path, f"Make summary.csv in {tmp_path}", **record)
    assert found.index("12 rows under the header") < found.index("scan_") and "NOLAN HARDWARE" not in found
    assert "and 4 more (from this task)" in found and len(found) < proof.MAX_CHARS


def test_what_does_not_fit_is_named_and_never_left_out(tmp_path):
    files = []
    for number in range(12):
        files.append(tmp_path / f"page_{number}.html")
        files[-1].write_text("\n".join(["x" * 150] * 9), encoding="utf-8")
    found = proof.made(TaskRecord(objective="x", metadata={"files_created": [str(path) for path in files]}))
    assert all(path.name in found or "more (from this task)" in found for path in files)
    assert "page_11.html: 9 lines" in found  # the newest one is opened
    assert len(found) <= proof.MADE_CHARS + 600
    assert proof.made(TaskRecord(objective="x")) == ""


SHOP = 'My shop answers at http://127.0.0.1:1/api. Write connector.py for it, so that `python connector.py list` prints the name of every item, one a line.'


def _code(operation, status="succeeded", **tool_input):
    return {"tool_name": "code.interpreter", "input": {"operation": operation, **tool_input}, "status": status, "output_summary": "ok"}


def test_the_command_the_request_gives_has_to_be_run_after_the_program_was_last_written():
    """Live 12/22: connector.py was only imported and its list() called; the command itself printed nothing, and the task said it was done."""
    write = _code("write_file", path="C:/run/connector.py", content="def list(): ...")
    imported = _code("run_python", code="import connector\nconnector.list()")
    command = _code("run_command", command="python connector.py list")
    said = proof.command_not_run(SHOP, [write, imported])
    assert "`python connector.py list`" in said and "was not run since connector.py was last written" in said
    assert proof.command_not_run(SHOP, [write, command]) == ""
    assert proof.command_not_run(SHOP, [write, _code("run_command", status="failed", command="python connector.py list")]) == ""  # it was run: what it says is for the Auditor
    assert proof.command_not_run(SHOP, [write, _code("run_command", command="python connector.py")]) != ""  # without its argument it is another command
    assert proof.command_not_run(SHOP, [write, command, write]) != ""  # written again since
    in_code = _code("run_python", code="import subprocess, sys\nprint(subprocess.run([sys.executable, 'connector.py', 'list'], capture_output=True, text=True).stdout)")
    assert proof.command_not_run(SHOP, [write, in_code]) == ""
    several = {"tool_name": "workspace.manage", "status": "succeeded", "input": {"operation": "write_files", "files": [{"path": "README.md"}, {"path": "src/connector.py"}]}}
    assert "was not run since connector.py" in proof.command_not_run(SHOP, [several])  # written with the other file tool, among others
    moved = {"tool_name": "filesystem.manage", "status": "succeeded", "input": {"operation": "apply_manifest", "manifest": [{"source": "C:/run/a.py", "destination": "C:/shop/connector.py"}]}}
    assert "was not run since connector.py" in proof.command_not_run(SHOP, [moved])


def test_a_word_in_capitals_is_a_value_and_every_command_is_looked_at():
    request = "Make todo.py: 'python todo.py add TEXT' adds one and \"python todo.py list\" shows them. Don't use a database, it's too much for todo.py."
    write = _code("write_file", path="todo.py", content="x")
    add, listed = _code("run_command", command="python todo.py add 'Buy milk'"), _code("run_command", command="python todo.py list")
    assert "`python todo.py add TEXT`" in proof.command_not_run(request, [write, listed])
    assert "`python todo.py list`" in proof.command_not_run(request, [write, add])
    assert proof.command_not_run(request, [write, add, listed]) == ""


def test_a_program_the_task_did_not_write_or_a_request_without_a_command_asks_for_nothing():
    assert proof.command_not_run(SHOP, [_code("run_python", code="print(1)")]) == ""
    write = _code("write_file", path="connector.py", content="x")
    assert proof.command_not_run("Write connector.py, it's for the shop, and don't forget the header", [write]) == ""
    assert proof.command_not_run('Write "connector.py" and "notes.txt"', [write]) == ""


@pytest.mark.asyncio
async def test_the_model_is_sent_back_to_run_the_command_it_was_given(tmp_path):
    from agent_control.schemas import TaskStatus
    from helpers import make_repos
    from test_work_order import _done, _Provider, _Seen, _worker

    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Seen([_done("connector.py lists the items.")], _Provider()))
    task = repos.tasks.create(SHOP, metadata={
        "operator_loop": True, "operator_history": [_code("write_file", path="connector.py", content="x")], "work": {"pieces": [], "told": 0},
    })
    code = worker.executor.tool_definitions["code.interpreter"]
    worker.executor.tool_definitions["code.interpreter"] = replace(code, operations=("run_python", "run_command"))
    task = await worker.process_task(repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.RUNNING).id)
    assert task.status == TaskStatus.RUNNING and "Run exactly that command" in task.metadata["operator_history"][-1]["error"]


def test_a_command_is_asked_for_only_where_commands_can_be_run(tmp_path):
    from helpers import make_repos
    from test_work_order import _Provider, _Seen, _worker

    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Seen([], _Provider()))
    code = worker.executor.tool_definitions["code.interpreter"]
    for operations, enabled, runs in ((("run_python",), True, False), (("run_python", "run_command"), True, True), (("run_command",), False, False)):
        worker.executor.tool_definitions["code.interpreter"] = replace(code, operations=operations, enabled=enabled)
        assert worker._runs_commands() is runs
