"""YBM for other agents (Claude Code, Codex and others), over MCP: `ybm-mcp`. The repository's .mcp.json registers it for Claude Code.

It works on the same database as the running YBM, so a task made here is done like any other, under the same rules. One rule is only for here: another
agent can ask for work, read what was done and ask for it to be undone, and it never decides for the owner. There is no way to approve anything here, and
it answers only the questions of tasks it made itself. What waits for the owner is asked on their phone.
"""

from __future__ import annotations

from functools import lru_cache

from mcp.server.fastmcp import FastMCP

from agent_control import places
from agent_control.channels.undo_command import can_undo, start_undo
from agent_control.clarification import objective_after_answer
from agent_control.config import AppSettings, load_settings
from agent_control.schemas import ChannelType, InboundMessage, MessageKind, TaskRecord, TaskStatus
from agent_control.storage import AuditLogger, Database, Repositories
from agent_control.storage.redaction import redact_text
from agent_control.tools.coding_agent import (
    load_session,
    load_sessions,
    read_log_tail,
    stop_session_process,
)

mcp = FastMCP("ybm")


@lru_cache(maxsize=1)
def _state() -> tuple[Repositories, AppSettings]:
    settings = load_settings()
    database = Database(settings.storage.database_url)
    database.initialize()
    return Repositories.for_database(database), settings


@mcp.tool()
def create_task(objective: str) -> dict:
    """Create a YBM task; the running worker plans and executes it."""
    repositories, _ = _state()
    task = repositories.tasks.create(objective, metadata={"source_channel": ChannelType.MCP.value})
    return _task_brief(task)


@mcp.tool()
def get_task(task_id: str) -> dict:
    """Get a task's status, last output, pending question, and error."""
    repositories, _ = _state()
    task = repositories.tasks.get(task_id)
    if task is None:
        return {"error": f"task not found: {task_id}"}
    return _task_brief(task)


@mcp.tool()
def list_tasks(limit: int = 10) -> list[dict]:
    """List the most recent YBM tasks."""
    repositories, _ = _state()
    return [_task_brief(task) for task in repositories.tasks.list_recent(limit)]


@mcp.tool()
def answer_task_question(task_id: str, answer: str) -> dict:
    """Answer a question of a task you created, which is in 'clarifying' state, and let it go on."""
    repositories, _ = _state()
    task = repositories.tasks.get(task_id)
    if task is None:
        return {"error": f"task not found: {task_id}"}
    if task.metadata.get("source_channel") != ChannelType.MCP.value:
        return {"error": "the owner of this computer was asked, so only they can answer"}
    if task.status != TaskStatus.CLARIFYING:
        return {"error": f"task is not waiting for an answer (status: {task.status.value})"}
    repositories.tasks.update_objective(task.id, objective_after_answer(task, answer))
    answers = list(task.metadata.get("clarification_answers") or [])
    answers.append(
        {
            "question": task.metadata.get("clarifying_question"),
            "answer": answer,
            "source": "mcp",
        }
    )
    metadata = {
        **task.metadata,
        "clarification_answer": answer,
        "clarification_answers": answers,
        "answered_clarifying_question": task.metadata.get("clarifying_question"),
        "operator_history_offset_after_clarification": len(task.metadata.get("operator_history") or []),
        "retry_count": 0,
        "replan_count": 0,
        "evaluator_repair_count": 0,
        "fulfillment_retry_count": 0,
    }
    metadata.pop("clarifying_question", None)
    updated = repositories.tasks.update_metadata(task.id, metadata, TaskStatus.RECEIVED)
    return _task_brief(updated)


@mcp.tool()
def task_receipt(task_id: str) -> dict:
    """What a task really did: files changed, tools used, what was approved, what left the computer, what is uncertain, and whether it can be undone."""
    from agent_control.admin import build_task_receipt

    repositories, settings = _state()
    return build_task_receipt(repositories, settings, task_id) or {"error": f"task not found: {task_id}"}


@mcp.tool()
def waiting_approvals() -> dict:
    """What waits for the owner's yes or no. You cannot decide it, and neither can YBM: tell the owner, or look again later."""
    from agent_control.bootstrap import admin_console_url

    repositories, settings = _state()
    waiting = [
        {"task_id": item.task_id, "what": redact_text(item.summary), "risk": item.risk_level.value, "expires_at": item.expires_at.isoformat()}
        for item in repositories.approvals.list_pending()
    ]
    on_the_phone = settings.channels.telegram.enabled and bool(repositories.tasks.owners_chat())
    return {"waiting": waiting, "the_owner_decides_at": [*(["Telegram"] if on_the_phone else []), admin_console_url(settings, with_token=False)]}


@mcp.tool()
def undo_task(task_id: str) -> dict:
    """Put the files that a task moved back where they were. That is a task of its own, and the owner is asked for it as for the move."""
    repositories, settings = _state()
    task = repositories.tasks.get(task_id)
    if task is None:
        return {"error": f"task not found: {task_id}"}
    if not can_undo(task):
        return {"error": "there is nothing to undo for this task"}
    asked = InboundMessage(channel=ChannelType.MCP, kind=MessageKind.TEXT, sender_id="agent", chat_id="", text="undo that")
    message = start_undo(repositories, AuditLogger(repositories.audit, settings.logging.redact_patterns), task, inbound=asked, conversation_id=None)
    made = str(repositories.tasks.get(task_id).metadata.get("undo_task_id") or "")
    return {"message": message, "undo_task_id": made or None}


@mcp.tool()
def coding_sessions(limit: int = 10) -> list[dict]:
    """List recent background coding-agent sessions (codex/claude_code/github_copilot)."""
    session_root = _state()[1].adapters.coding_agent.session_root
    return [_session_brief(session) for session in load_sessions(session_root, limit=limit)]


@mcp.tool()
def coding_session_log(session_id: str, max_chars: int = 4000) -> str:
    """Return the tail of a coding session's live log."""
    session_root = _state()[1].adapters.coding_agent.session_root
    session = load_session(session_root, session_id)
    if session is None:
        return f"session not found: {session_id}"
    return read_log_tail(str(session.get("log_path") or ""), max_chars=max_chars) or "(log is empty)"


@mcp.tool()
def stop_coding_session(session_id: str) -> dict:
    """Request termination of a running coding session."""
    session_root = _state()[1].adapters.coding_agent.session_root
    session = load_session(session_root, session_id)
    if session is None:
        return {"error": f"session not found: {session_id}"}
    if session.get("status") != "running":
        return {"session_id": session_id, "status": session.get("status"), "note": "session is not running"}
    stopped = stop_session_process(session)
    return {"session_id": session_id, "stop_requested": stopped}


def _task_brief(task: TaskRecord) -> dict:
    metadata = task.metadata
    return {
        "task_id": task.id,
        "status": task.status.value,
        "objective": task.objective,
        "question": metadata.get("clarifying_question"),
        "answer": metadata.get("synthesized_answer"),
        "last_tool": metadata.get("last_tool_name"),
        "last_output": str(metadata.get("last_tool_output_text") or "")[:2000] or None,
        "error": metadata.get("last_worker_error") or metadata.get("fulfillment_gap"),
        "workspace_dir": metadata.get("workspace_dir"),
        "preview_url": metadata.get("preview_url"),
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }


def _session_brief(session: dict) -> dict:
    return {
        key: session.get(key)
        for key in (
            "session_id",
            "provider",
            "status",
            "task_id",
            "workspace_dir",
            "returncode",
            "started_at",
            "ended_at",
            "changed_files",
            "summary",
        )
    }


def main() -> None:
    places.go_home()
    mcp.run()


if __name__ == "__main__":
    main()
