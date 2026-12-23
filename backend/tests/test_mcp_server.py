"""YBM for other agents, through a real MCP connection (in memory)."""

from __future__ import annotations

import inspect
import json
from datetime import timedelta

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from agent_control import mcp_server
from agent_control.config import AppSettings
from agent_control.schemas import ApprovalRequest, ApprovalStatus, Capability, RiskLevel, TaskStatus, utc_now
from helpers import make_repos


@pytest.fixture
def repos(tmp_path, monkeypatch):
    repositories, _audit = make_repos(tmp_path)
    monkeypatch.setattr(mcp_server, "_state", lambda: (repositories, AppSettings(_env_file=None)))
    return repositories


async def _ask(tool: str, **arguments):
    async with create_connected_server_and_client_session(mcp_server.mcp._mcp_server) as client:
        answer = await client.call_tool(tool, arguments)
    assert not answer.isError, answer.content
    return json.loads(answer.content[0].text)


@pytest.mark.asyncio
async def test_what_waits_for_the_owner_can_be_seen_and_not_decided(repos) -> None:
    task = repos.tasks.create("clean my downloads", metadata={"source_channel": "mcp"})
    approval = repos.approvals.create(ApprovalRequest(
        task_id=task.id, capability=Capability.FILESYSTEM_WRITE, risk_level=RiskLevel.MEDIUM, summary="Delete 3 files", expires_at=utc_now() + timedelta(minutes=5),
    ))
    seen = await _ask("waiting_approvals")
    assert [item["what"] for item in seen["waiting"]] == ["Delete 3 files"] and seen["the_owner_decides_at"][-1].endswith("/admin")
    assert repos.approvals.get(approval.id).status == ApprovalStatus.PENDING

    # Not only this tool: nothing in the server can write a decision.
    source = inspect.getsource(mcp_server)
    assert not any(word in source for word in ("decide_pending", "decide_with_children", "set_status", "consume_approved", "grant_for_task", "ApprovalStatus"))


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, may", [("mcp", True), ("telegram", False), ("web", False)])
async def test_an_agent_answers_the_questions_of_its_own_tasks_only(repos, channel, may) -> None:
    task = repos.tasks.create("rename the photos", metadata={"source_channel": channel, "clarifying_question": "Which folder?"})
    repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.CLARIFYING)
    answer = await _ask("answer_task_question", task_id=task.id, answer="the first one")
    assert (not answer.get("error")) is may
    assert repos.tasks.get(task.id).status == (TaskStatus.RECEIVED if may else TaskStatus.CLARIFYING)


@pytest.mark.asyncio
async def test_a_move_can_be_read_in_the_receipt_and_undone_once(repos, tmp_path) -> None:
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "a.txt").write_text("a", encoding="utf-8")
    moves = [{"from": str(tmp_path / "new" / "a.txt"), "to": str(tmp_path / "a.txt")}]
    task = repos.tasks.create("sort my files", metadata={"source_channel": "telegram", "source_chat_id": "7"})
    repos.tasks.update_metadata(task.id, {**task.metadata, "undo_moves": {"root": str(tmp_path), "moves": moves}}, TaskStatus.COMPLETED)

    assert (await _ask("task_receipt", task_id=task.id))["can_undo"] is True
    undone = await _ask("undo_task", task_id=task.id)
    made = repos.tasks.get(undone["undo_task_id"])
    assert made.metadata["source_channel"] == "mcp" and made.metadata["undo_of_task_id"] == task.id
    assert "nothing to undo" in (await _ask("undo_task", task_id=task.id))["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_task", "task_receipt", "undo_task"])
async def test_a_task_that_does_not_exist_is_said_to_be_missing(repos, tool) -> None:
    assert "not found" in (await _ask(tool, task_id="task_none"))["error"]
