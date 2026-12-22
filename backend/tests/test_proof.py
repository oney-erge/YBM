"""What is read again after the work, before an answer is accepted (orchestration/proof.py): the disk and the network, not what a step said."""

from __future__ import annotations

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
