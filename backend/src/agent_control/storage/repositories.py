from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import logging
import re
import sqlite3
from typing import Any, Callable

from agent_control.schemas import (
    ApprovalGrant,
    ApprovalRequest,
    ApprovalStatus,
    Artifact,
    AuditEvent,
    AuditEventType,
    Capability,
    ChannelType,
    InboundMessage,
    LLMCallRecord,
    MemoryFact,
    ProjectRecord,
    ScheduleRecord,
    ScheduleStatus,
    TaskRecord,
    TaskSignal,
    TaskStatus,
    TaskWorkflow,
    ToolCallRequest,
    ToolCallResult,
    ToolResultStatus,
    new_id,
    utc_now,
)
from agent_control.goals import MAX_ATTEMPTS as GOAL_MAX_ATTEMPTS
from agent_control.goals import OPEN_STATUSES as GOAL_OPEN_STATUSES
from agent_control.goals import Goal, GoalStatus
from agent_control.jobs.model import Job, JobStatus
from agent_control.plans.model import MAX_STEPS, Plan, PlanStatus, PlanStep, StepOwner, StepStatus
from agent_control.storage.database import Database
from agent_control.storage.redaction import redact_text


logger = logging.getLogger(__name__)

WORKER_CLAIMABLE_STATUSES = (
    TaskStatus.RECEIVED, TaskStatus.INTERPRETING, TaskStatus.PLANNED, TaskStatus.RUNNING, TaskStatus.RETRYING,
)
#: How many steps of one task are run before another waiting task has its turn (claim_next).
TURN_STEPS = 4


class WorkerClaimLost(RuntimeError):
    """A claimed worker may no longer publish state or reserve a new call."""


_worker_claim: ContextVar[tuple[Database, str, str] | None] = ContextVar("worker_claim", default=None)


@contextmanager
def worker_claim_context(database: Database, task_id: str, worker_id: str) -> Iterator[None]:
    """Scope claimed worker writes to their task, including async child tasks."""
    token = _worker_claim.set((database, task_id, worker_id))
    try:
        yield
    finally:
        _worker_claim.reset(token)


def _check_worker_claim(database: Database, row: sqlite3.Row, now: str) -> None:
    claim = _worker_claim.get()
    if claim is None or claim[0] is not database or claim[1] != row["id"]:
        return
    expiry = row["claim_expires_at"]
    if row["claimed_by"] != claim[2] or expiry is None or expiry <= now:
        raise WorkerClaimLost(f"worker claim lost for task {row['id']}")


def _dump(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True)


def _question_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Notification bookkeeping is not part of the question or its authority."""
    return {key: value for key, value in metadata.items() if key != "notified_statuses"}


def _retain_notified(metadata: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    result = dict(metadata)
    if "notified_statuses" in current:
        result["notified_statuses"] = current["notified_statuses"]
    return result


def _load(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    return json.loads(value)


def _dt(value: datetime) -> str:
    return value.isoformat()


# The answer a task settles on is free text the model composed out of tool
# output, so a credential read from a user's file lands in it (docs/
# E2E_FINDINGS.md P0-1). The audit sink and the outbound channel message both
# scan for that now; the task row itself did not, leaving the raw value in
# tasks.metadata_json for anything reading metadata directly - the admin API,
# a trace export, a database backup.
#
# Scoped to answer-bearing keys and to the *content* scan on purpose. Running
# key-name redaction across all metadata would blank unrelated fields whose
# names merely contain "token", and the operator history is deliberately left
# alone: it is the model's working context, and blanking it mid-task would
# change what the next step can reason about.
_ANSWER_METADATA_KEYS = ("synthesized_answer", "final_answer", "clarifying_question")


def _redact_answer_fields(metadata: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return metadata
    redacted: dict[str, Any] | None = None
    for key in _ANSWER_METADATA_KEYS:
        value = metadata.get(key)
        if not isinstance(value, str) or not value:
            continue
        scrubbed = redact_text(value)
        if scrubbed != value:
            if redacted is None:
                redacted = dict(metadata)
            redacted[key] = scrubbed
    return redacted if redacted is not None else metadata


class ConversationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def get_or_create(self, channel: ChannelType, external_id: str) -> str:
        now = _dt(utc_now())
        with self.database.connect() as connection:
            # Insert-or-ignore, then read: with check-then-insert, two threads creating the same
            # conversation (two folder-watch ticks at once) both passed the check and the second
            # insert failed on the (channel, external_id) unique constraint.
            connection.execute(
                """
                INSERT OR IGNORE INTO conversations (id, channel, external_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (f"conv_{channel.value}_{external_id}", channel.value, external_id, now, now),
            )
            row = connection.execute(
                "SELECT id FROM conversations WHERE channel = ? AND external_id = ?",
                (channel.value, external_id),
            ).fetchone()
            return str(row["id"])

    def external_id(self, conversation_id: str | None) -> str | None:
        """The chat a conversation is (a Telegram chat id), or None."""
        if not conversation_id:
            return None
        with self.database.connect() as connection:
            row = connection.execute("SELECT external_id FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return str(row["external_id"]) if row else None


class MessageRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, message: InboundMessage, conversation_id: str | None = None) -> InboundMessage:
        self.try_create(message, conversation_id)
        return message

    def try_create(self, message: InboundMessage, conversation_id: str | None = None) -> bool:
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO messages (
                    id, conversation_id, channel, kind, sender_id, chat_id, text,
                    attachments_json, raw_json, correlation_id, received_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.id,
                    conversation_id,
                    message.channel.value,
                    message.kind.value,
                    message.sender_id,
                    message.chat_id,
                    message.text,
                    _dump([attachment.model_dump(mode="json") for attachment in message.attachments]),
                    _dump(message.raw) if message.raw is not None else None,
                    message.correlation_id,
                    _dt(message.received_at),
                ),
            )
            if cursor.rowcount > 0 and (message.text or "").strip():
                # What the owner says is searchable from every chat ("what did I say about the daycare?"): the same transaction as the message.
                connection.execute(
                    "INSERT OR IGNORE INTO episodes (id, kind, conversation_id, task_id, project_id, text, at) VALUES (?, 'said', ?, NULL, NULL, ?, ?)",
                    (f"ep_{message.id}", conversation_id, " ".join((message.text or "").split())[:4000], _dt(message.received_at)),
                )
            return cursor.rowcount > 0


class ConversationMemoryRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT summary, facts_json, updated_at FROM conversation_memory WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "conversation_id": conversation_id,
            "summary": row["summary"],
            "facts": _load(row["facts_json"], {}),
            "updated_at": row["updated_at"],
        }

    def upsert(self, conversation_id: str, summary: str, facts: dict[str, Any]) -> dict[str, Any]:
        now = _dt(utc_now())
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO conversation_memory (conversation_id, summary, facts_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    summary = excluded.summary,
                    facts_json = excluded.facts_json,
                    updated_at = excluded.updated_at
                """,
                (conversation_id, summary, _dump(facts), now),
            )
        return {
            "conversation_id": conversation_id,
            "summary": summary,
            "facts": facts,
            "updated_at": now,
        }


#: The history entry task_inbox.attach_note writes for something the person said while the task was working.
_USER_NOTE = "_user_note"


def _keep_notes_that_arrived(metadata: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Carry the person's notes that are in the stored history but not in the one being written.

    A step runs for seconds outside any transaction, holding its own copy of the history; a note the person sends meanwhile is appended to the stored one, and
    the step then wrote its copy over it. Found by the sealed Verdict 2 run (fin2_e1: "Find the tax letter", then "sorry, I meant the one from the council"):
    the assistant said "Noted" and answered about the other letter, because the note was gone from the history when the model next looked.
    """
    mine, stored = metadata.get("operator_history"), current.get("operator_history")
    if not isinstance(mine, list) or not isinstance(stored, list):
        return metadata
    lost = [entry for entry in stored if isinstance(entry, dict) and entry.get("tool_name") == _USER_NOTE and entry not in mine]
    if not lost:
        return metadata
    return {**metadata, "operator_history": [*mine, *lost], "user_note_count": max(int(metadata.get("user_note_count") or 0), int(current.get("user_note_count") or 0))}


class TaskRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        objective: str,
        conversation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskRecord:
        task = TaskRecord(objective=objective, conversation_id=conversation_id, metadata=metadata or {})
        with self.database.connect() as connection:
            self.insert(connection, task)
        return task

    @staticmethod
    def insert(connection: sqlite3.Connection, task: TaskRecord) -> None:
        connection.execute(
            """
            INSERT INTO tasks (
                id, objective, status, conversation_id,
                metadata_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                task.objective,
                task.status.value,
                task.conversation_id,
                _dump(task.metadata),
                _dt(task.created_at),
                _dt(task.updated_at),
            ),
        )

    def get(self, task_id: str) -> TaskRecord | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    def list_recent(self, limit: int = 20, offset: int = 0) -> list[TaskRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def list_for_conversation(self, conversation_id: str, limit: int = 50) -> list[TaskRecord]:
        """Oldest-first (a chat transcript reads top-to-bottom), unlike
        list_recent's newest-first - used by the local web chat channel
        (docs/archive/HISTORY.md Part 4 T2.8) to render one conversation's history.
        """
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def count(self) -> int:
        with self.database.connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()
        return int(row[0] if row else 0)

    def list_for_project(self, project_id: str, limit: int = 50) -> list[TaskRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE json_extract(metadata_json, '$.project_id') = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?", (project_id, limit),
            ).fetchall()
        return [self._row_to_task(row) for row in reversed(rows)]

    def clear_history(self, include_active: bool = False) -> int:
        where_clause = ""
        args: list[str] = []
        if not include_active:
            terminal_statuses = [
                TaskStatus.BLOCKED.value,
                TaskStatus.CANCELLED.value,
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
            ]
            where_clause = f"WHERE status IN ({','.join('?' for _ in terminal_statuses)})"
            args = terminal_statuses

        with self.database.connect() as connection:
            rows = connection.execute(f"SELECT id FROM tasks {where_clause}", args).fetchall()
            task_ids = [str(row["id"]) for row in rows]
            if not task_ids:
                return 0
            placeholders = ",".join("?" for _ in task_ids)
            for table in (
                "task_signals",
                "approvals",
                "tool_invocations",
                "artifacts",
                "audit_events",
            ):
                connection.execute(f"DELETE FROM {table} WHERE task_id IN ({placeholders})", task_ids)
            connection.execute(f"DELETE FROM tasks WHERE id IN ({placeholders})", task_ids)
        return len(task_ids)

    def list_by_statuses(self, statuses: list[TaskStatus], limit: int = 20) -> list[TaskRecord]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY created_at ASC, rowid ASC LIMIT ?",
                [*(status.value for status in statuses), limit],
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def list_since(self, cutoff: datetime, limit: int = 5000) -> list[TaskRecord]:
        """Every task created at or after `cutoff` (docs/ROADMAP.md
        "reliability dashboard") - the time-windowed view list_by_statuses
        doesn't give, since that one filters by status, not by when.
        """
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks WHERE created_at >= ? ORDER BY created_at ASC, rowid ASC LIMIT ?",
                (_dt(cutoff), limit),
            ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def claim_next(
        self,
        statuses: list[TaskStatus],
        worker_id: str,
        *,
        claim_expiry_seconds: int = 1200,
    ) -> TaskRecord | None:
        """Atomically claim the workable task whose turn it is for ``worker_id``.

        Turns are taken by the number of steps a task has had, a few at a time (``TURN_STEPS``), oldest first among equals. So a new request goes before long
        work, and two long ones alternate: "how much is 3 lb in kg?" is answered while the receipts are being read. A worker holds no claim on a task between
        its steps.

        Uses a single ``UPDATE ... WHERE id = (SELECT ... LIMIT 1) RETURNING *``
        statement, which SQLite serializes via its write lock. Two workers
        cannot both succeed at the same SELECT here - exactly one gets the
        row back; the other gets an empty result and tries again on the
        next poll.

        Returns ``None`` when no workable task is available. Claims that go
        stale (worker crashed) become eligible again after ``claim_expiry_seconds``.
        """
        if not statuses:
            return None
        now = utc_now()
        expires_at = now + timedelta(seconds=claim_expiry_seconds)
        placeholders = ",".join("?" for _ in statuses)
        # The inner SELECT picks the oldest task whose claim is either NULL or
        # already expired. The UPDATE writes the new claim and returns the row.
        # Eligible to claim: unclaimed, expired, OR already claimed by THIS
        # worker (so a single worker can iterate across multiple process_next
        # calls without re-racing for its own task).
        sql = f"""
            UPDATE tasks
            SET claimed_by = ?, claim_expires_at = ?, updated_at = ?, revision = revision + 1
            WHERE id = (
                SELECT id FROM tasks
                WHERE status IN ({placeholders})
                  AND (
                      claimed_by IS NULL
                      OR (claim_expires_at IS NOT NULL AND (
                          claimed_by = ?
                          -- A claim that expires at T is expired at T.
                          OR claim_expires_at <= ?
                      ))
                  )
                  -- A different worker's expired active task must be
                  -- reconciled before it can be claimed and run again.
                  AND NOT (
                      status IN ('running', 'interpreting')
                      AND claimed_by IS NOT NULL AND claimed_by <> ?
                      AND (claim_expires_at IS NULL OR claim_expires_at <= ?)
                  )
                  -- Skip a task that is deliberately waiting (retry backoff,
                  -- or a usage limit that resets hours from now). Without
                  -- this the oldest parked task is re-claimed on every poll
                  -- and immediately handed back, and with max_parallel_tasks
                  -- at 1 that starves every newer task behind it for the
                  -- whole wait. Both sides are datetime.isoformat(), which
                  -- compares correctly as text.
                  AND (
                      json_extract(metadata_json, '$.next_retry_at') IS NULL
                      OR json_extract(metadata_json, '$.next_retry_at') <= ?
                  )
                ORDER BY COALESCE(json_array_length(metadata_json, '$.operator_history'), 0) / {TURN_STEPS} ASC, created_at ASC, rowid ASC
                LIMIT 1
            )
            RETURNING *
        """
        with self.database.connect() as connection:
            row = connection.execute(
                sql,
                [
                    worker_id,
                    _dt(expires_at),
                    _dt(now),
                    *(status.value for status in statuses),
                    worker_id,
                    _dt(now),
                    worker_id,
                    _dt(now),
                    _dt(now),
                ],
            ).fetchone()
        if row is None:
            return None
        return self._row_to_task(row)

    def release_claim(self, task_id: str, *, worker_id: str | None = None) -> None:
        """Clear the worker claim on a task once it reaches a terminal state.

        Best-effort; failures are intentionally swallowed because this is
        purely a hint to other workers (the claim would also expire on its own).
        """
        try:
            with self.database.connect() as connection:
                connection.execute(
                    "UPDATE tasks SET claimed_by = NULL, claim_expires_at = NULL "
                    "WHERE id = ? AND (? IS NULL OR claimed_by = ?)",
                    (task_id, worker_id, worker_id),
                )
        except Exception:
            logger.debug("release_claim failed for task %s; claim will expire on its own", task_id, exc_info=True)

    def claim_owners(self) -> list[str]:
        """The workers that hold a claim now."""
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT claimed_by FROM tasks WHERE claimed_by IS NOT NULL AND claim_expires_at > ?", (_dt(utc_now()),)
            ).fetchall()
        return [str(row["claimed_by"]) for row in rows]

    def end_claims_of(self, worker_ids: list[str]) -> None:
        """Let the claims of workers that have stopped run out now, so that their tasks are looked at like any other whose claim ran out."""
        if not worker_ids:
            return
        now = _dt(utc_now())
        with self.database.connect() as connection:
            for worker_id in worker_ids:
                connection.execute("UPDATE tasks SET claim_expires_at = ? WHERE claimed_by = ? AND claim_expires_at > ?", (now, worker_id, now))

    def extend_claim(self, task_id: str, *, worker_id: str, claim_expiry_seconds: float) -> bool:
        """Extend an owned, unexpired claim; never reacquire one that was lost."""
        now = utc_now()
        expiry = _dt(now + timedelta(seconds=claim_expiry_seconds))
        with self.database.connect() as connection:
            result = connection.execute(
                "UPDATE tasks SET claim_expires_at = CASE WHEN claim_expires_at < ? THEN ? "
                "ELSE claim_expires_at END WHERE id = ? AND claimed_by = ? AND claim_expires_at > ?",
                (expiry, expiry, task_id, worker_id, _dt(now)),
            )
            return result.rowcount == 1

    def recovery_candidates(self, *, after_rowid: int, expired_only: bool, limit: int = 100) -> list[tuple[int, str]]:
        """Find active and missing-expiry claims requiring recovery, in stable pages."""
        claim_filter = (
            "claimed_by IS NOT NULL AND (claim_expires_at IS NULL OR claim_expires_at <= ?)"
            if expired_only else
            "claimed_by IS NULL OR claim_expires_at IS NULL OR claim_expires_at <= ?"
        )
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT rowid, id FROM tasks WHERE rowid > ? AND ("
                f"(status IN (?, ?) AND ({claim_filter})) OR "
                "(status IN (?, ?, ?, ?, ?) AND claimed_by IS NOT NULL AND claim_expires_at IS NULL)"
                ") ORDER BY rowid LIMIT ?",
                (after_rowid, TaskStatus.RUNNING.value, TaskStatus.INTERPRETING.value, _dt(utc_now()),
                 *(status.value for status in WORKER_CLAIMABLE_STATUSES), limit),
            ).fetchall()
        return [(int(row["rowid"]), str(row["id"])) for row in rows]

    def reconcile_claim(
        self,
        task_id: str,
        decide: Callable[[TaskRecord], tuple[dict[str, Any], TaskStatus]],
        *,
        expired_only: bool,
        decide_missing_expiry: Callable[[TaskRecord], tuple[dict[str, Any], TaskStatus]] | None = None,
    ) -> tuple[TaskRecord, TaskRecord] | None:
        """Recheck claim, status and metadata under the same write transaction."""
        now = _dt(utc_now())
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            owner, expires = row["claimed_by"], row["claim_expires_at"]
            missing_expiry = owner is not None and expires is None
            active = row["status"] in {TaskStatus.RUNNING.value, TaskStatus.INTERPRETING.value}
            if not active and not (missing_expiry and row["status"] in {item.value for item in WORKER_CLAIMABLE_STATUSES}):
                return None
            if (expired_only and owner is None) or (owner is not None and expires is not None and expires > now):
                return None
            previous = self._row_to_task(row)
            if missing_expiry:
                if decide_missing_expiry is None:
                    return None
                metadata, status = decide_missing_expiry(previous)
            else:
                metadata, status = decide(previous)
            connection.execute(
                "UPDATE tasks SET metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1, "
                "claimed_by = NULL, claim_expires_at = NULL WHERE id = ?",
                (_dump(_redact_answer_fields(metadata)), status.value, now, task_id),
            )
            updated = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return previous, self._row_to_task(updated)

    def update_status(self, task_id: str, status: TaskStatus) -> TaskRecord:
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (status.value, _dt(now), task_id),
            )
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"task not found: {task_id}")
        return self._row_to_task(row)

    def update_objective(self, task_id: str, objective: str) -> TaskRecord:
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE tasks SET objective = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (objective, _dt(now), task_id),
            )
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"task not found: {task_id}")
        return self._row_to_task(row)

    def answer_clarification(
        self, expected: TaskRecord, *, objective: str, metadata: dict[str, Any], status: TaskStatus,
        user_plan_step: bool,
    ) -> TaskRecord | None:
        """Commit an answer only to the same still-open question and plan step."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (expected.id,)).fetchone()
            if row is None:
                return None
            current = self._row_to_task(row)
            if (current.status != TaskStatus.CLARIFYING or current.revision != expected.revision
                    or current.objective != expected.objective or _question_metadata(current.metadata) != _question_metadata(expected.metadata)):
                return None
            plan_id, step_id = current.metadata.get("plan_id"), current.metadata.get("plan_step_id")
            step = connection.execute(
                "SELECT owner, status, task_id FROM project_plan_steps WHERE plan_id = ? AND id = ?",
                (plan_id, step_id),
            ).fetchone() if plan_id and step_id else None
            if plan_id and step_id:
                if step is None or step["task_id"] != current.id:
                    return None
                expected_step_status = StepStatus.RUNNING if step["owner"] == StepOwner.YBM.value else StepStatus.WAITING
                if step["status"] != expected_step_status.value:
                    return None
            waiting_for_user = bool(step and step["task_id"] == current.id
                                    and step["owner"] != StepOwner.YBM.value and step["status"] == StepStatus.WAITING.value)
            if waiting_for_user != user_plan_step:
                return None
            connection.execute(
                "UPDATE tasks SET objective = ?, metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (objective, _dump(_redact_answer_fields(_retain_notified(metadata, current.metadata))), status.value, _dt(utc_now()), expected.id),
            )
            return self._row_to_task(connection.execute("SELECT * FROM tasks WHERE id = ?", (expected.id,)).fetchone())

    def update_metadata(
        self,
        task_id: str,
        metadata: dict[str, Any],
        status: TaskStatus | None = None,
    ) -> TaskRecord:
        """Record worker progress without erasing a concurrent control decision.

        Worker model/tool calls run outside the SQLite transaction.  A user can
        cancel while one of those calls is in flight, so the worker may return
        with a stale pre-cancellation ``TaskRecord`` and try to persist it as
        RUNNING.  Keep cancellation authoritative at the repository boundary;
        the conditional write is atomic and protects every worker/callback
        path, including metadata-only writes.
        """
        now = utc_now()
        metadata = _redact_answer_fields(metadata)
        with self.database.connect() as connection:
            # Control and worker writes share this transaction boundary. The
            # worker's result is retained while a paused task stays paused.
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"task not found: {task_id}")
            _check_worker_claim(self.database, row, _dt(utc_now()))
            current = self._row_to_task(row)
            deferred = current.metadata.get("paused_from_status")
            if (
                current.status == TaskStatus.PAUSED
                and deferred in {TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}
                and status not in {TaskStatus.COMPLETED, TaskStatus.FAILED}
            ):
                return current
            if current.status != TaskStatus.CANCELLED:
                metadata = _keep_notes_that_arrived(dict(metadata), current.metadata)
                notified = current.metadata.get("notified_statuses")
                if isinstance(notified, list):
                    pending = metadata.get("notified_statuses")
                    metadata["notified_statuses"] = sorted({item for item in [*notified, *(pending if isinstance(pending, list) else [])]
                                                            if isinstance(item, str)})
                if "last_control_signal" in current.metadata:
                    metadata["last_control_signal"] = current.metadata["last_control_signal"]
                if current.status == TaskStatus.PAUSED:
                    # Resume should continue from the observed result, not the
                    # pre-call status. A completed effect is not replayed.
                    metadata["paused_from_status"] = (
                        status.value if status is not None and status != TaskStatus.PAUSED
                        else current.metadata.get("paused_from_status", TaskStatus.RECEIVED.value)
                    )
                    target = TaskStatus.PAUSED
                else:
                    metadata.pop("paused_from_status", None)
                    target = status or current.status
                connection.execute(
                    "UPDATE tasks SET metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (_dump(metadata), target.value, _dt(now), task_id),
                )
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def mark_notified(self, task_id: str, status_key: str) -> None:
        """Record delivery bookkeeping without changing the identity of a displayed question."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return
            _check_worker_claim(self.database, row, _dt(utc_now()))
            metadata = _load(row["metadata_json"], {})
            existing = metadata.get("notified_statuses")
            metadata["notified_statuses"] = sorted({item for item in [*(existing if isinstance(existing, list) else []), status_key]
                                                    if isinstance(item, str)})
            connection.execute("UPDATE tasks SET metadata_json = ? WHERE id = ?", (_dump(metadata), task_id))

    def admit_operator_call(
        self, task_id: str, in_flight: dict[str, Any], *, allow_awaiting_approval: bool = False
    ) -> tuple[TaskRecord, bool]:
        """Reserve a single tool call atomically against pause and cancellation."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"task not found: {task_id}")
            _check_worker_claim(self.database, row, _dt(utc_now()))
            task = self._row_to_task(row)
            allowed = {TaskStatus.RUNNING}
            if allow_awaiting_approval:
                allowed.add(TaskStatus.AWAITING_APPROVAL)
            if task.status not in allowed or "operator_in_flight" in task.metadata:
                return task, False
            metadata = {**task.metadata, "operator_in_flight": in_flight}
            connection.execute(
                "UPDATE tasks SET metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (_dump(_redact_answer_fields(metadata)), TaskStatus.RUNNING.value, _dt(utc_now()), task_id),
            )
            updated = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated), True

    def confirm_reserved_dispatch(self, task_id: str, step_id: str) -> tuple[TaskRecord, bool]:
        """Order a delegated dispatch against controls and claim changes."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"task not found: {task_id}")
            _check_worker_claim(self.database, row, _dt(utc_now()))
            task = self._row_to_task(row)
            marker = task.metadata.get("operator_in_flight")
            return task, bool(
                task.status == TaskStatus.RUNNING and isinstance(marker, dict) and marker.get("step_id") == step_id
            )

    def complete_external_session(
        self, task_id: str, session_id: str, result: dict[str, Any], brief: dict[str, Any],
        *, channel_available: bool = False,
    ) -> tuple[str, TaskRecord | None, int | None]:
        """Bind a completion to the currently awaited session under the task write lock."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or not session_id:
                return "ignored", None, None
            task = self._row_to_task(row)
            metadata = dict(task.metadata)
            awaiting = metadata.get("awaiting_external")
            paused_wait = task.status == TaskStatus.PAUSED and metadata.get("paused_from_status") == TaskStatus.AWAITING_EXTERNAL.value
            if task.status == TaskStatus.AWAITING_EXTERNAL or paused_wait:
                if (not isinstance(awaiting, dict) or awaiting.get("session_id") != session_id
                        or awaiting.get("tool_name") not in (None, "coding.agent")
                        or "pending_tool_result" in metadata):
                    return "ignored", task, None
                pending_call = metadata.get("operator_pending_call")
                if isinstance(pending_call, dict) and (
                    pending_call.get("tool_name") not in (None, "coding.agent")
                    or (pending_call.get("step_id") and awaiting.get("step_id")
                        and pending_call["step_id"] != awaiting["step_id"])
                ):
                    return "ignored", task, None
                metadata["coding_agent_session"] = brief
                metadata["pending_tool_result"] = {
                    "step_id": awaiting.get("step_id") or (pending_call.get("step_id") if isinstance(pending_call, dict) else None),
                    "tool_name": "coding.agent", "result": result,
                }
                if paused_wait:
                    metadata["paused_from_status"] = TaskStatus.RUNNING.value
                    target = TaskStatus.PAUSED
                else:
                    target = TaskStatus.RUNNING
                connection.execute(
                    "UPDATE tasks SET metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (_dump(_redact_answer_fields(metadata)), target.value, _dt(utc_now()), task_id),
                )
                notification_id = None
                source_channel = metadata.get("source_channel") or ChannelType.TELEGRAM.value
                if metadata.get("source_chat_id") and source_channel == ChannelType.TELEGRAM.value:
                    cursor = connection.execute(
                        "INSERT INTO coding_session_notifications (task_id, session_id, status, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, session_id, "unknown" if channel_available else "not-sent", _dt(utc_now())),
                    )
                    notification_id = cursor.lastrowid
                updated = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return "applied", self._row_to_task(updated), notification_id
            marker = metadata.get("operator_in_flight")
            paused_running = task.status == TaskStatus.PAUSED and metadata.get("paused_from_status") == TaskStatus.RUNNING.value
            if (task.status == TaskStatus.RUNNING or paused_running) and isinstance(marker, dict) and marker.get("tool_name") == "coding.agent":
                return "deferred", task, None
            return "ignored", task, None

    def record_coding_session_send_returned(self, notification_id: int, task_id: str, session_id: str) -> None:
        """Record only that the channel call returned, not that a user read it."""
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE coding_session_notifications SET status = 'send-returned', observed_at = ? "
                "WHERE id = ? AND task_id = ? AND session_id = ? AND status = 'unknown'",
                (_dt(utc_now()), notification_id, task_id, session_id),
            )

    def list_coding_session_notifications(self, task_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Return up to five per task, prioritizing unresolved observations."""
        task_ids = list(dict.fromkeys(task_ids))
        if not task_ids:
            return {}
        if len(task_ids) > 200:
            raise ValueError("At most 200 tasks may be queried")
        placeholders = ",".join("?" for _ in task_ids)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT task_id, session_id, status, created_at, observed_at FROM ("
                "SELECT *, ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY "
                "CASE status WHEN 'unknown' THEN 0 WHEN 'not-sent' THEN 1 ELSE 2 END, id DESC) AS rank "
                f"FROM coding_session_notifications WHERE task_id IN ({placeholders})) WHERE rank <= 5 "
                "ORDER BY task_id, rank", task_ids,
            ).fetchall()
        result: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            result.setdefault(row["task_id"], []).append({
                "session_id": redact_text(row["session_id"])[:200], "channel": "telegram", "status": row["status"],
                "created_at": row["created_at"], "observed_at": row["observed_at"],
            })
        return result

    def apply_control(self, task_id: str, action: str) -> tuple[TaskRecord, TaskRecord]:
        """Apply a user control to the current row, not a stale task snapshot."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"task not found: {task_id}")
            task = self._row_to_task(row)
            terminal = {TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED}
            if action not in {"pause", "resume", "cancel"}:
                raise ValueError(f"unsupported task signal: {action}")
            if task.status in terminal:
                if action == "cancel" and task.status == TaskStatus.CANCELLED:
                    return task, task
                raise ValueError(f"cannot {action} task in terminal status {task.status.value}")
            metadata = dict(task.metadata)
            target = task.status
            if action == "pause" and task.status != TaskStatus.PAUSED:
                metadata["paused_from_status"] = task.status.value
                target = TaskStatus.PAUSED
            elif action == "resume" and task.status == TaskStatus.PAUSED:
                try:
                    target = TaskStatus(metadata.pop("paused_from_status", TaskStatus.RECEIVED.value))
                except ValueError:
                    target = TaskStatus.RECEIVED
                if target in {TaskStatus.PAUSED, TaskStatus.CANCELLED}:
                    target = TaskStatus.RECEIVED
            elif action == "cancel":
                metadata["cancelled_from_status"] = task.status.value
                target = TaskStatus.CANCELLED
            metadata["last_control_signal"] = action
            connection.execute(
                "UPDATE tasks SET metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (_dump(metadata), target.value, _dt(utc_now()), task_id),
            )
            updated = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return task, self._row_to_task(updated)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            id=row["id"],
            objective=row["objective"],
            status=TaskStatus(row["status"]),
            conversation_id=row["conversation_id"],
            metadata=_load(row["metadata_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            revision=row["revision"],
        )


class TaskSignalRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, signal: TaskSignal) -> TaskSignal:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO task_signals (id, task_id, signal, actor, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.id,
                    signal.task_id,
                    signal.signal,
                    signal.actor,
                    _dump(signal.payload),
                    _dt(signal.created_at),
                ),
            )
        return signal

    def list_for_task(self, task_id: str) -> list[TaskSignal]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_signals WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [
            TaskSignal(
                id=row["id"],
                task_id=row["task_id"],
                signal=row["signal"],
                actor=row["actor"],
                payload=_load(row["payload_json"], {}),
                created_at=row["created_at"],
            )
            for row in rows
        ]


class ApprovalRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, approval: ApprovalRequest) -> ApprovalRequest:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO approvals (
                    id, task_id, capability, risk_level, summary, action_payload_json,
                    status, expires_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.id,
                    approval.task_id,
                    approval.capability.value,
                    approval.risk_level.value,
                    approval.summary,
                    _dump(approval.action_payload),
                    approval.status.value,
                    _dt(approval.expires_at),
                    _dt(approval.created_at),
                ),
            )
        return approval

    def set_status(self, approval_id: str, status: ApprovalStatus) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE approvals SET status = ? WHERE id = ?",
                (status.value, approval_id),
            )

    def decide_pending(self, approval_id: str, status: ApprovalStatus) -> bool:
        """Atomically decide a live pending approval.

        Approval UI/API races must not revive an expired request or overwrite
        an earlier decision. Every decision fails closed once the exact expiry
        timestamp has passed.
        """
        if status not in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            raise ValueError("approval decisions must be approved or rejected")
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE approvals
                SET status = ?
                WHERE id = ? AND status = ? AND expires_at > ?
                """,
                (
                    status.value,
                    approval_id,
                    ApprovalStatus.PENDING.value,
                    now,
                ),
            )
            if cursor.rowcount == 0:
                connection.execute(
                    """
                    UPDATE approvals
                    SET status = ?
                    WHERE id = ? AND status = ? AND expires_at <= ?
                    """,
                    (
                        ApprovalStatus.EXPIRED.value,
                        approval_id,
                        ApprovalStatus.PENDING.value,
                        now,
                    ),
                )
        return cursor.rowcount == 1

    def consume_approved(self, approval_id: str) -> bool:
        """Consume one unexpired approval exactly once before dispatch."""
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE approvals
                SET status = ?
                WHERE id = ? AND status = ? AND expires_at > ?
                """,
                (
                    ApprovalStatus.CONSUMED.value,
                    approval_id,
                    ApprovalStatus.APPROVED.value,
                    now,
                ),
            )
            if cursor.rowcount == 0:
                connection.execute(
                    """
                    UPDATE approvals
                    SET status = ?
                    WHERE id = ? AND status = ? AND expires_at <= ?
                    """,
                    (
                        ApprovalStatus.EXPIRED.value,
                        approval_id,
                        ApprovalStatus.APPROVED.value,
                        now,
                    ),
                )
        return cursor.rowcount == 1

    def get(self, approval_id: str) -> ApprovalRequest | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
        return self._row_to_approval(row) if row is not None else None

    def list_for_task(self, task_id: str) -> list[ApprovalRequest]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM approvals WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_approval(row) for row in rows]

    def list_pending(self, limit: int = 100) -> list[ApprovalRequest]:
        """Sweeps stale rows before listing, and orders by soonest expiry
        (docs/archive/UI_UX_AUDIT.md Phase 12) - previously ordered by created_at
        ASC with no expiry filter at all, so an approval that had already
        expired stayed PENDING (only decide_pending's own expiry check
        ever caught it) and, being the oldest, permanently led the list -
        a dead, unclickable first card in the review dialog that nothing
        behind it could ever displace.
        """
        self.expire_stale()
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY expires_at ASC LIMIT ?",
                (ApprovalStatus.PENDING.value, limit),
            ).fetchall()
        approvals = [self._row_to_approval(row) for row in rows]
        # A batch's children are minted PENDING and bound to their exact call,
        # but the human decides the batch, not each child. Listing them would
        # show N cards for one decision and let someone approve half a batch.
        #
        # Identified by what the parent references rather than by a marker on
        # the child: a child's action_payload is the serialized ToolCallRequest
        # the policy engine re-validates, and that model forbids extra keys.
        children = {
            str(entry.get("approval_id"))
            for approval in approvals
            for entry in (approval.action_payload.get("batch") or [])
            if isinstance(entry, dict) and entry.get("approval_id")
        }
        return [a for a in approvals if a.id not in children]

    def expire_stale(self) -> int:
        """Moves every PENDING approval whose expiry has passed into
        EXPIRED. Idempotent and cheap (a single indexed UPDATE) - safe to
        call on every list_pending rather than needing a separate periodic
        job.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE approvals SET status = ? WHERE status = ? AND expires_at <= ?",
                (ApprovalStatus.EXPIRED.value, ApprovalStatus.PENDING.value, now),
            )
        return cursor.rowcount

    def cancel_pending_for_task(self, task_id: str) -> int:
        """Called when a task is cancelled (docs/archive/UI_UX_AUDIT.md Phase 8) - a
        pending approval whose task is already dead must not keep sitting in
        the pending list looking actionable. Mirrors decide_pending's exact
        live-vs-already-expired split, just scoped to every pending approval
        on one task instead of a single id chosen by the caller.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE approvals SET status = ? WHERE task_id = ? AND status = ? AND expires_at > ?",
                (ApprovalStatus.CANCELLED.value, task_id, ApprovalStatus.PENDING.value, now),
            )
            cancelled = cursor.rowcount
            connection.execute(
                "UPDATE approvals SET status = ? WHERE task_id = ? AND status = ? AND expires_at <= ?",
                (ApprovalStatus.EXPIRED.value, task_id, ApprovalStatus.PENDING.value, now),
            )
        return cancelled

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> ApprovalRequest:
        return ApprovalRequest(
            id=row["id"],
            task_id=row["task_id"],
            capability=row["capability"],
            risk_level=row["risk_level"],
            summary=row["summary"],
            action_payload=_load(row["action_payload_json"], {}),
            status=ApprovalStatus(row["status"]),
            expires_at=row["expires_at"],
            created_at=row["created_at"],
        )


class ApprovalGrantRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, grant: ApprovalGrant) -> ApprovalGrant:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO approval_grants (
                    id, task_id, tool_name, capability, granted_from_approval_id,
                    created_at, expires_at, scope, max_operations, operations_used, revoked
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant.id,
                    grant.task_id,
                    grant.tool_name,
                    grant.capability.value,
                    grant.granted_from_approval_id,
                    _dt(grant.created_at),
                    _dt(grant.expires_at),
                    grant.scope,
                    grant.max_operations,
                    grant.operations_used,
                    int(grant.revoked),
                ),
            )
        return grant

    def find_matching(self, task_id: str, tool_name: str, capability: Capability) -> ApprovalGrant | None:
        """The most recent of `matching`, or None."""
        return next(iter(self.matching(task_id, tool_name, capability)), None)

    def matching(self, task_id: str, tool_name: str, capability: Capability) -> list[ApprovalGrant]:
        """Every grant for this (task, tool, capability), the most recent first, that is
        still usable by every criterion except scope (scope containment
        needs the calling request's own scope_target, which policy/engine.py
        checks - see ToolExecutor._grant_covers). Not-yet-at-cap and
        not-revoked are checked here since both are unconditional, unlike
        scope which only applies when the grant declares one.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM approval_grants
                WHERE task_id = ? AND tool_name = ? AND capability = ? AND expires_at > ?
                    AND revoked = 0 AND (max_operations IS NULL OR operations_used < max_operations)
                ORDER BY created_at DESC, rowid DESC
                """,
                (task_id, tool_name, capability.value, now),
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def record_usage(self, grant_id: str) -> bool:
        """Atomically counts one call against a grant's max_operations,
        mirroring ApprovalRepository.consume_approved's same
        check-and-update-in-one-statement shape so a grant right at its cap
        can't be raced past by two calls reading "still has room" before
        either writes back. False means the grant could not be charged
        (revoked, expired, or already at cap) - the caller must not let the
        dispatch through uncounted when that happens.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE approval_grants
                SET operations_used = operations_used + 1
                WHERE id = ? AND revoked = 0 AND expires_at > ?
                    AND (max_operations IS NULL OR operations_used < max_operations)
                """,
                (grant_id, now),
            )
        return cursor.rowcount > 0

    def revoke(self, grant_id: str) -> bool:
        """A human's early "no more" (docs/ROADMAP.md "scoped temporary
        authority") - the previously-missing revocation list. Only flips a
        grant that is still live; revoking an already-expired/revoked one
        is a no-op, not an error, since the end state is identical either
        way.
        """
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE approval_grants SET revoked = 1 WHERE id = ? AND revoked = 0",
                (grant_id,),
            )
        return cursor.rowcount > 0

    def get(self, grant_id: str) -> ApprovalGrant | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM approval_grants WHERE id = ?", (grant_id,)).fetchone()
        return self._row_to_grant(row) if row is not None else None

    def list_for_task(self, task_id: str) -> list[ApprovalGrant]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM approval_grants WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def list_active(self, limit: int = 200) -> list[ApprovalGrant]:
        """Every currently-usable grant across every task (docs/ROADMAP.md
        "Active grants" page) - the cross-task view list_for_task cannot
        give, since that one is scoped to a single task's own trace.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM approval_grants
                WHERE expires_at > ? AND revoked = 0 AND (max_operations IS NULL OR operations_used < max_operations)
                ORDER BY created_at DESC, rowid DESC LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def expire_for_task(self, task_id: str) -> int:
        """Revokes every still-active grant for a cancelled task by expiring
        it immediately - reuses find_matching's existing expires_at > now
        check rather than the revoked column, which is for an explicit
        human action on one grant, not this bulk end-of-task sweep.
        """
        now = _dt(utc_now())
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE approval_grants SET expires_at = ? WHERE task_id = ? AND expires_at > ?",
                (now, task_id, now),
            )
        return cursor.rowcount

    @staticmethod
    def _row_to_grant(row: sqlite3.Row) -> ApprovalGrant:
        return ApprovalGrant(
            id=row["id"],
            task_id=row["task_id"],
            tool_name=row["tool_name"],
            capability=row["capability"],
            granted_from_approval_id=row["granted_from_approval_id"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            scope=row["scope"],
            max_operations=row["max_operations"],
            operations_used=row["operations_used"],
            revoked=bool(row["revoked"]),
        )


class WorkflowRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, workflow: TaskWorkflow) -> TaskWorkflow:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO workflows (
                    id, name, source_task_id, objective_template, plan_json, parameters_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    workflow.id,
                    workflow.name,
                    workflow.source_task_id,
                    workflow.objective_template,
                    _dump(workflow.plan),
                    _dump(workflow.parameters),
                    _dt(workflow.created_at),
                ),
            )
        return workflow

    def get(self, workflow_id: str) -> TaskWorkflow | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        return self._row_to_workflow(row) if row is not None else None

    def list_all(self, limit: int = 200) -> list[TaskWorkflow]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM workflows ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_workflow(row) for row in rows]

    def delete(self, workflow_id: str) -> bool:
        with self.database.connect() as connection:
            cursor = connection.execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
        return cursor.rowcount > 0

    @staticmethod
    def _row_to_workflow(row: sqlite3.Row) -> TaskWorkflow:
        return TaskWorkflow(
            id=row["id"],
            name=row["name"],
            source_task_id=row["source_task_id"],
            objective_template=row["objective_template"],
            plan=_load(row["plan_json"], []),
            parameters=_load(row["parameters_json"], []),
            created_at=row["created_at"],
        )


class ProjectRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, project: ProjectRecord) -> ProjectRecord:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO projects (
                    id, name, instructions, root_paths_json, criteria_json, created_at, updated_at, hooks_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project.id, project.name, project.instructions, _dump(project.root_paths), _dump(project.criteria),
                    _dt(project.created_at), _dt(project.updated_at), _dump(project.hooks), project.status,
                ),
            )
        return project

    def set_memory(self, project_id: str, *, hooks: list[str] | None = None, status: str | None = None) -> None:
        """What the assistant remembers of a project (its hooks and whether it is still going); the console's own fields are untouched."""
        with self.database.connect() as connection:
            if hooks is not None:
                connection.execute("UPDATE projects SET hooks_json = ?, updated_at = ? WHERE id = ?", (_dump(hooks), _dt(utc_now()), project_id))
            if status is not None:
                connection.execute("UPDATE projects SET status = ? WHERE id = ?", (status, project_id))
            connection.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_dt(utc_now()), project_id))

    def get(self, project_id: str) -> ProjectRecord | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._row_to_project(row) if row is not None else None

    def list_all(self, limit: int = 200) -> list[ProjectRecord]:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT * FROM projects ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_project(row) for row in rows]

    def update(self, project: ProjectRecord) -> ProjectRecord:
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE projects
                SET name = ?, instructions = ?, root_paths_json = ?, criteria_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    project.name, project.instructions, _dump(project.root_paths), _dump(project.criteria),
                    _dt(project.updated_at), project.id,
                ),
            )
        if cursor.rowcount == 0:
            raise KeyError(project.id)
        return project

    def delete(self, project_id: str) -> bool:
        with self.database.connect() as connection:
            cursor = connection.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return cursor.rowcount > 0

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> ProjectRecord:
        return ProjectRecord(
            id=row["id"], name=row["name"], instructions=row["instructions"],
            root_paths=_load(row["root_paths_json"], []), criteria=_load(row["criteria_json"], []),
            created_at=row["created_at"], updated_at=row["updated_at"],
            hooks=_load(row["hooks_json"], []) if "hooks_json" in row.keys() else [],
            status=row["status"] if "status" in row.keys() else "active",
        )


class ProjectNoteRepository:
    """The notebook of a project: dated entries of what was decided, found, asked, bought, done (projects_memory.py)."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def add(self, project_id: str, kind: str, text: str, *, task_id: str | None = None, at: datetime | None = None) -> str:
        note_id = new_id("note")
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO project_notes (id, project_id, kind, text, task_id, at) VALUES (?, ?, ?, ?, ?, ?)",
                (note_id, project_id, kind, " ".join(text.split())[:600], task_id, _dt(at or utc_now())),
            )
            connection.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (_dt(utc_now()), project_id))
        return note_id

    def remove_duplicates(self) -> int:
        """Keep the first of any entries of one project that say the same thing of the same kind (a note written again every time the topic came up)."""
        with self.database.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM project_notes WHERE rowid NOT IN (SELECT MIN(rowid) FROM project_notes GROUP BY project_id, kind, text)"
            )
        return cursor.rowcount

    def list(self, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """The newest entries first, with `at` as a time."""
        with self.database.connect() as connection:
            rows = connection.execute("SELECT id, kind, text, task_id, at FROM project_notes WHERE project_id = ? ORDER BY at DESC LIMIT ?", (project_id, limit)).fetchall()
        return [{**dict(row), "at": datetime.fromisoformat(row["at"])} for row in rows]


class ToolInvocationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, request: ToolCallRequest, status: ToolResultStatus = ToolResultStatus.NEEDS_APPROVAL) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO tool_invocations (
                    id, task_id, tool_name, capability, request_json, result_json,
                    status, created_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.id,
                    request.task_id,
                    request.tool_name,
                    request.capability.value,
                    request.model_dump_json(),
                    None,
                    status.value,
                    _dt(request.created_at),
                    None,
                ),
            )

    def complete(self, result: ToolCallResult) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """
                UPDATE tool_invocations
                SET result_json = ?, status = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    result.model_dump_json(),
                    result.status.value,
                    _dt(result.completed_at),
                    result.request_id,
                ),
            )

    def list_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM tool_invocations
                WHERE task_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (task_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "tool_name": row["tool_name"],
                "capability": row["capability"],
                "request": _load(row["request_json"], {}),
                "result": _load(row["result_json"], None),
                "status": row["status"],
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
            }
            for row in rows
        ]

    def cancel_pending_for_task(self, task_id: str) -> int:
        """needs_approval is the only non-terminal status this table has -
        called when a task is cancelled so its trace doesn't show a call
        forever "awaiting" a decision that will never come.
        """
        now = _dt(utc_now())
        result = _dump({"status": "cancelled", "error_message": "Task was cancelled before this action was decided."})
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE tool_invocations SET status = ?, result_json = ?, completed_at = ? WHERE task_id = ? AND status = ?",
                (ToolResultStatus.CANCELLED.value, result, now, task_id, ToolResultStatus.NEEDS_APPROVAL.value),
            )
        return cursor.rowcount


class LLMCallRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, record: LLMCallRecord) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO llm_calls (
                    id, task_id, source, model, step_index, step_id, messages_json, response_text,
                    prompt_tokens, completion_tokens, total_tokens, latency_ms, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.task_id,
                    record.source,
                    record.model,
                    record.step_index,
                    record.step_id,
                    _dump(record.messages),
                    record.response_text,
                    record.prompt_tokens,
                    record.completion_tokens,
                    record.total_tokens,
                    record.latency_ms,
                    _dt(record.created_at),
                ),
            )

    def list_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM llm_calls WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "source": row["source"],
                "model": row["model"],
                "step_index": row["step_index"],
                "step_id": row["step_id"],
                "messages": _load(row["messages_json"], []),
                "response_text": row["response_text"],
                "prompt_tokens": row["prompt_tokens"],
                "completion_tokens": row["completion_tokens"],
                "total_tokens": row["total_tokens"],
                "latency_ms": row["latency_ms"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]


class ArtifactRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, artifact: Artifact) -> Artifact:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO artifacts (
                    id, task_id, artifact_type, uri, content_preview, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact.id,
                    artifact.task_id,
                    artifact.type.value,
                    artifact.uri,
                    artifact.content_preview,
                    _dump(artifact.metadata),
                    _dt(artifact.created_at),
                ),
            )
        return artifact

    def link_to_task(self, artifact_id: str, task_id: str) -> None:
        """Attaches an artifact created before its task existed (a chat
        upload) to the task it was sent with - list_for_task filters by
        this same column, so an unlinked upload would never appear
        anywhere the task's own artifacts do."""
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE artifacts SET task_id = ? WHERE id = ?",
                (task_id, artifact_id),
            )

    def list_for_task(self, task_id: str) -> list[Artifact]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [
            Artifact(
                id=row["id"],
                task_id=row["task_id"],
                type=row["artifact_type"],
                uri=row["uri"],
                content_preview=row["content_preview"],
                metadata=_load(row["metadata_json"], {}),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def list_recent_for_conversation(self, conversation_id: str, limit: int = 6) -> list[Artifact]:
        """Recent recorded artifacts in this conversation, newest first."""
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT a.* FROM artifacts a JOIN tasks t ON t.id = a.task_id "
                "WHERE t.conversation_id = ? ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?",
                (conversation_id, max(1, min(limit, 20))),
            ).fetchall()
        return [Artifact(
            id=row["id"], task_id=row["task_id"], type=row["artifact_type"], uri=row["uri"],
            content_preview=row["content_preview"], metadata=_load(row["metadata_json"], {}), created_at=row["created_at"],
        ) for row in rows]

    def list_recent(self, limit: int = 20, artifact_type: str | None = None) -> list[Artifact]:
        query = "SELECT * FROM artifacts"
        params: list[object] = []
        if artifact_type:
            query += " WHERE artifact_type = ?"
            params.append(artifact_type)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self.database.connect() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [
            Artifact(
                id=row["id"],
                task_id=row["task_id"],
                type=row["artifact_type"],
                uri=row["uri"],
                content_preview=row["content_preview"],
                metadata=_load(row["metadata_json"], {}),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def get(self, artifact_id: str) -> Artifact | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
        if row is None:
            return None
        return Artifact(
            id=row["id"],
            task_id=row["task_id"],
            type=row["artifact_type"],
            uri=row["uri"],
            content_preview=row["content_preview"],
            metadata=_load(row["metadata_json"], {}),
            created_at=row["created_at"],
        )


class MemoryFactRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, fact: MemoryFact) -> MemoryFact:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO memory_facts (
                    id, category, content, source, confidence, task_id,
                    supersedes_id, created_at, updated_at, about, valid_from, valid_to
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fact.id, fact.category, fact.content, fact.source.value, fact.confidence,
                    fact.task_id, fact.supersedes_id, _dt(fact.created_at), _dt(fact.updated_at),
                    fact.about, _dt(fact.valid_from or fact.created_at), _dt(fact.valid_to) if fact.valid_to else None,
                ),
            )
        return fact.model_copy(update={"valid_from": fact.valid_from or fact.created_at})

    def get(self, fact_id: str) -> MemoryFact | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM memory_facts WHERE id = ?", (fact_id,)).fetchone()
        return self._row_to_fact(row) if row is not None else None

    def list_all(self, *, category: str | None = None, query: str | None = None, include_closed: bool = False) -> list[MemoryFact]:
        """The facts that are true now; with `include_closed`, the ones that stopped being true too (newest first)."""
        sql = "SELECT * FROM memory_facts"
        clauses: list[str] = [] if include_closed else ["valid_to IS NULL"]
        params: list[object] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if query:
            clauses.append("(content LIKE ? OR category LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC"
        with self.database.connect() as connection:
            rows = connection.execute(sql, tuple(params)).fetchall()
        return [self._row_to_fact(row) for row in rows]

    def update_content(self, fact_id: str, *, category: str, content: str) -> MemoryFact | None:
        now = _dt(utc_now())
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE memory_facts SET category = ?, content = ?, updated_at = ? WHERE id = ?",
                (category, content, now, fact_id),
            )
        return self.get(fact_id)

    def close(self, fact_id: str, *, at: datetime | None = None) -> bool:
        """The fact stopped being true: it is kept, with when, and no longer offered as what is known."""
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE memory_facts SET valid_to = ?, updated_at = ? WHERE id = ? AND valid_to IS NULL", (_dt(at or utc_now()), _dt(utc_now()), fact_id),
            )
        return cursor.rowcount > 0

    def delete(self, fact_id: str) -> bool:
        with self.database.connect() as connection:
            cursor = connection.execute("DELETE FROM memory_facts WHERE id = ?", (fact_id,))
        return cursor.rowcount > 0

    @staticmethod
    def _row_to_fact(row: sqlite3.Row) -> MemoryFact:
        return MemoryFact(
            id=row["id"],
            category=row["category"],
            content=row["content"],
            source=row["source"],
            confidence=row["confidence"],
            task_id=row["task_id"],
            supersedes_id=row["supersedes_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            about=row["about"] if "about" in row.keys() else None,
            valid_from=row["valid_from"] if "valid_from" in row.keys() else None,
            valid_to=row["valid_to"] if "valid_to" in row.keys() else None,
        )


class EpisodeRepository:
    """Everything the owner said and everything the assistant answered, searchable in plain words across every chat (SQLite full text, no extra dependency)."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def add(self, kind: str, text: str, *, conversation_id: str | None = None, task_id: str | None = None, project_id: str | None = None, at: datetime | None = None) -> bool:
        """Keep one episode. An answer is kept once per task (a second call for the same task is ignored); an empty text is not kept."""
        text = " ".join((text or "").split())[:4000]
        if not text:
            return False
        with self.database.connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO episodes (id, kind, conversation_id, task_id, project_id, text, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (new_id("ep"), kind, conversation_id, task_id, project_id, text, _dt(at or utc_now())),
            )
        return cursor.rowcount > 0

    def search(self, query: str, *, limit: int = 8, kind: str | None = None) -> list[dict[str, Any]]:
        """The best matches for the words in `query` (every word must be in the episode, best match first), with when they were said."""
        words = [w for w in re.findall(r"[A-Za-z0-9]+", query or "") if len(w) > 1][:8]
        if not words:
            return []
        match = " ".join(f'"{w}"*' if len(w) > 3 else f'"{w}"' for w in words)
        sql = (
            "SELECT e.id, e.kind, e.conversation_id, e.task_id, e.project_id, e.text, e.at, bm25(episodes_fts) AS rank "
            "FROM episodes_fts JOIN episodes e ON e.rowid = episodes_fts.rowid WHERE episodes_fts MATCH ?"
        )
        params: list[Any] = [match]
        if kind:
            sql += " AND e.kind = ?"
            params.append(kind)
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        with self.database.connect() as connection:
            try:
                rows = connection.execute(sql, tuple(params)).fetchall()
            except sqlite3.OperationalError:
                return []
        return [dict(row) for row in rows]

    def recent(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT id, kind, conversation_id, task_id, project_id, text, at FROM episodes ORDER BY at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def latest(self, conversation_id: str, kind: str, *, limit: int = 1) -> list[dict[str, Any]]:
        """The newest episodes of one kind in one conversation, newest first: what was said, or answered, last."""
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, kind, conversation_id, task_id, project_id, text, at FROM episodes WHERE conversation_id = ? AND kind = ? ORDER BY at DESC LIMIT ?",
                (conversation_id, kind, limit),
            ).fetchall()
        return [dict(row) for row in rows]


class ScheduleRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def purge_deleted(self, older_than_iso: str) -> int:
        """Remove the schedules the person deleted before `older_than_iso` (their watched-file rows go with them: ON DELETE CASCADE)."""
        with self.database.connect() as connection:
            return connection.execute("DELETE FROM schedules WHERE status = 'deleted' AND updated_at < ?", (older_than_iso,)).rowcount

    def create(self, schedule: ScheduleRecord) -> ScheduleRecord:
        with self.database.connect() as connection:
            self.insert(connection, schedule)
        return schedule

    @staticmethod
    def insert(connection: sqlite3.Connection, schedule: ScheduleRecord) -> None:
        connection.execute(
            """
            INSERT INTO schedules (
                id, source_channel, source_chat_id, objective, cadence, timezone, status,
                next_run_at, last_run_at, last_task_id, metadata_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                schedule.id,
                schedule.source_channel.value,
                schedule.source_chat_id,
                schedule.objective,
                schedule.cadence,
                schedule.timezone,
                schedule.status.value,
                _dt(schedule.next_run_at),
                _dt(schedule.last_run_at) if schedule.last_run_at else None,
                schedule.last_task_id,
                _dump(schedule.metadata),
                _dt(schedule.created_at),
                _dt(schedule.updated_at),
            ),
        )

    def get(self, schedule_id: str) -> ScheduleRecord | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return self._row_to_schedule(row) if row else None

    def resume(self, schedule_id: str, next_run_at: datetime) -> ScheduleRecord:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE schedules SET status = ?, next_run_at = ?, updated_at = ?, "
                "metadata_json = json_set(metadata_json, '$.consecutive_failures', 0) WHERE id = ?",
                (ScheduleStatus.ENABLED.value, _dt(next_run_at), _dt(utc_now()), schedule_id),
            )
        result = self.get(schedule_id)
        if result is None:
            raise KeyError(schedule_id)
        return result

    def list_recent(self, limit: int = 50, *, include_deleted: bool = True) -> list[ScheduleRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM schedules " + ("" if include_deleted else "WHERE status != 'deleted' ") +
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_schedule(row) for row in rows]

    def list_due(self, now: datetime, limit: int = 20) -> list[ScheduleRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT schedules.*
                FROM schedules LEFT JOIN tasks ON tasks.id = schedules.last_task_id
                WHERE schedules.status = ? AND next_run_at <= ?
                  AND json_type(schedules.metadata_json, '$.folder_trigger') IS NULL
                  AND (tasks.id IS NULL OR tasks.status IN (?, ?, ?, ?))
                ORDER BY next_run_at ASC
                LIMIT ?
                """,
                (
                    ScheduleStatus.ENABLED.value, _dt(now),
                    TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value,
                    TaskStatus.FAILED.value, TaskStatus.BLOCKED.value, limit,
                ),
            ).fetchall()
        return [self._row_to_schedule(row) for row in rows]

    def update_status(self, schedule_id: str, status: ScheduleStatus) -> ScheduleRecord:
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE schedules SET status = ?, updated_at = ? WHERE id = ?",
                (status.value, _dt(now), schedule_id),
            )
            row = connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if row is None:
            raise KeyError(f"schedule not found: {schedule_id}")
        return self._row_to_schedule(row)

    def update_metadata(self, schedule_id: str, metadata: dict[str, Any]) -> ScheduleRecord:
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE schedules SET metadata_json = ?, updated_at = ? WHERE id = ?",
                (_dump(metadata), _dt(now), schedule_id),
            )
            row = connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if row is None:
            raise KeyError(f"schedule not found: {schedule_id}")
        return self._row_to_schedule(row)

    def mark_run(self, schedule_id: str, task_id: str, last_run_at: datetime, next_run_at: datetime) -> ScheduleRecord:
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(
                """
                UPDATE schedules
                SET last_run_at = ?, last_task_id = ?, next_run_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (_dt(last_run_at), task_id, _dt(next_run_at), _dt(now), schedule_id),
            )
            row = connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if row is None:
            raise KeyError(f"schedule not found: {schedule_id}")
        return self._row_to_schedule(row)

    def count(self) -> int:
        with self.database.connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM schedules").fetchone()
        return int(row[0] if row else 0)

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
        return ScheduleRecord(
            id=row["id"],
            source_channel=ChannelType(row["source_channel"]),
            source_chat_id=row["source_chat_id"],
            objective=row["objective"],
            cadence=row["cadence"],
            timezone=row["timezone"],
            status=ScheduleStatus(row["status"]),
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            last_task_id=row["last_task_id"],
            metadata=_load(row["metadata_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class FolderWatchRepository:
    """Persist observations and atomically bind one file version to one task."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, schedule: ScheduleRecord, files: dict[str, str]) -> ScheduleRecord:
        with self.database.connect() as connection:
            ScheduleRepository.insert(connection, schedule)
            connection.executemany(
                "INSERT INTO folder_watch_files (schedule_id, path, signature, stable_since, delivered_signature) "
                "VALUES (?, ?, ?, ?, ?)",
                [(schedule.id, path, signature, _dt(schedule.created_at), signature) for path, signature in files.items()],
            )
        return schedule

    def list_enabled(self) -> list[ScheduleRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM schedules WHERE status = 'enabled' "
                "AND json_type(metadata_json, '$.folder_trigger') = 'object' ORDER BY created_at, rowid LIMIT 200"
            ).fetchall()
        return [ScheduleRepository._row_to_schedule(row) for row in rows]

    def observe(self, schedule_id: str, files: dict[str, str], now: datetime) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            previous = connection.execute(
                "SELECT path FROM folder_watch_files WHERE schedule_id = ?", (schedule_id,),
            ).fetchall()
            connection.executemany(
                "DELETE FROM folder_watch_files WHERE schedule_id = ? AND path = ?",
                [(schedule_id, row['path']) for row in previous if row['path'] not in files],
            )
            connection.executemany(
                "INSERT INTO folder_watch_files (schedule_id, path, signature, stable_since) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(schedule_id, path) DO UPDATE SET signature = excluded.signature, "
                "stable_since = excluded.stable_since WHERE signature != excluded.signature",
                [(schedule_id, path, signature, _dt(now)) for path, signature in files.items()],
            )
            rows = connection.execute(
                "SELECT * FROM folder_watch_files WHERE schedule_id = ? "
                "AND (delivered_signature IS NULL OR delivered_signature != signature) ORDER BY stable_since, path",
                (schedule_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def output_paths(self) -> set[str]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT uri FROM artifacts WHERE uri IS NOT NULL",
            ).fetchall()
        return {str(row['uri']) for row in rows}

    def acknowledge(self, schedule_id: str, path: str, signature: str, digest: str) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE folder_watch_files SET delivered_signature = ?, delivered_digest = ? "
                "WHERE schedule_id = ? AND path = ? AND signature = ?",
                (signature, digest, schedule_id, path, signature),
            )

    def enqueue(self, schedule_id: str, task: TaskRecord, file: dict[str, Any], now: datetime) -> bool:
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            schedule = connection.execute(
                "SELECT schedules.status, tasks.status AS task_status FROM schedules "
                "LEFT JOIN tasks ON tasks.id = schedules.last_task_id WHERE schedules.id = ?", (schedule_id,),
            ).fetchone()
            if not schedule or schedule['status'] != 'enabled' or schedule['task_status'] not in (
                None, 'completed', 'failed', 'blocked', 'cancelled',
            ):
                return False
            updated = connection.execute(
                "UPDATE folder_watch_files SET delivered_signature = ?, delivered_digest = ? "
                "WHERE schedule_id = ? AND path = ? AND signature = ? "
                "AND (delivered_signature IS NULL OR delivered_signature != signature)",
                (file['signature'], file['sha256'], schedule_id, file['path'], file['signature']),
            )
            if updated.rowcount != 1:
                return False
            TaskRepository.insert(connection, task)
            connection.execute(
                "UPDATE schedules SET last_task_id = ?, last_run_at = ?, updated_at = ? WHERE id = ?",
                (task.id, _dt(now), _dt(now), schedule_id),
            )
        return True


class AuditRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def append(self, event: AuditEvent) -> AuditEvent:
        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_events (
                    id, event_type, actor, task_id, correlation_id, payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.type.value,
                    event.actor,
                    event.task_id,
                    event.correlation_id,
                    _dump(event.payload),
                    _dt(event.created_at),
                ),
            )
        return event

    def list_for_task(self, task_id: str) -> list[AuditEvent]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events WHERE task_id = ? ORDER BY created_at ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def list_by_correlation_id(self, correlation_id: str) -> list[AuditEvent]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events WHERE correlation_id = ? ORDER BY created_at ASC, rowid ASC",
                (correlation_id,),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def list_matching_payload_value(self, key: str, value: str, limit: int = 50) -> list[AuditEvent]:
        pattern = f'%"{key}": "{value}"%'
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM audit_events
                WHERE payload_json LIKE ?
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (pattern, limit),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def list_recent(self, limit: int = 50) -> list[AuditEvent]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def clear_all(self) -> int:
        with self.database.connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM audit_events").fetchone()
            count = int(row[0] if row else 0)
            connection.execute("DELETE FROM audit_events")
        return count

    def list_by_type(self, event_type: AuditEventType) -> list[AuditEvent]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events WHERE event_type = ? ORDER BY created_at ASC, rowid ASC",
                (event_type.value,),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def list_by_type_recent(self, event_type: AuditEventType, limit: int = 50) -> list[AuditEvent]:
        """Newest-first and bounded, unlike list_by_type() which returns every
        matching row ascending. Callers that only want "what happened lately"
        (the admin console's Telegram panel) must not pull an instance's entire
        history of an event type into memory to look at the tail of it.
        """
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events WHERE event_type = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (event_type.value, limit),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> AuditEvent:
        return AuditEvent(
            id=row["id"],
            type=AuditEventType(row["event_type"]),
            actor=row["actor"],
            task_id=row["task_id"],
            correlation_id=row["correlation_id"],
            payload=_load(row["payload_json"], {}),
            created_at=row["created_at"],
        )


class JobRepository:
    """Jobs (jobs/model.py): work that takes hours, saved after every unit so a restart picks it up where it stopped."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, job: Job) -> Job:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO background_jobs (id, kind, goal, status, state_json, routing_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job.id, job.kind, job.goal, job.status.value, _dump(job.state), _dump(job.routing), _dt(job.created_at), _dt(job.updated_at)),
            )
        return self.get(job.id) or job

    def get(self, job_id: str) -> Job | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM background_jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def pending_delivery(self) -> Job | None:
        """Find the oldest unsent report without scanning a fixed number of old jobs."""
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM background_jobs WHERE status = ? AND json_extract(state_json, '$.delivery.status') = ? "
                "ORDER BY created_at, rowid LIMIT 1", (JobStatus.DONE.value, "pending"),
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list(self, *, statuses: list[JobStatus] | None = None, chat_id: str | None = None, limit: int = 50) -> list[Job]:
        """The newest `limit` jobs, oldest first, so `[-1]` is the latest. It kept the oldest ones: in a chat with 54 jobs, "status" showed a report
        from the day before and not the investigation started a minute earlier, and the task asked again until it was stopped (live 11/20)."""
        clauses, params = [], []
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(status.value for status in statuses)
        if chat_id is not None:
            clauses.append("json_extract(routing_json, '$.source_chat_id') = ?")
            params.append(chat_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connect() as connection:
            rows = connection.execute(f"SELECT * FROM background_jobs {where} ORDER BY created_at DESC, rowid DESC LIMIT ?", (*params, limit)).fetchall()
        return [self._row_to_job(row) for row in reversed(rows)]

    def save(self, job_id: str, *, state: dict[str, Any] | None = None, status: JobStatus | None = None) -> None:
        """Keep a job's state and, when it changes, its status. The one write after every unit of work."""
        columns, params = [], []
        if state is not None:
            columns.append("state_json = ?")
            params.append(_dump(state))
        if status is not None:
            columns.append("status = ?")
            params.append(status.value)
        if not columns:
            return
        with self.database.connect() as connection:
            connection.execute(f"UPDATE background_jobs SET {', '.join(columns)}, updated_at = ?, revision = revision + 1 WHERE id = ?", (*params, _dt(utc_now()), job_id))

    def save_if_revision(
        self, job_id: str, revision: int, *, allowed: tuple[JobStatus, ...],
        state: dict[str, Any] | None = None, status: JobStatus | None = None,
    ) -> bool:
        """Apply a transition only if the saved generation and status still match."""
        if not allowed or (state is None and status is None):
            raise ValueError("A conditional job update needs a status guard and a change")
        columns, params = [], []
        if state is not None:
            columns.append("state_json = ?")
            params.append(_dump(state))
        if status is not None:
            columns.append("status = ?")
            params.append(status.value)
        placeholders = ",".join("?" for _ in allowed)
        with self.database.connect() as connection:
            cursor = connection.execute(
                f"UPDATE background_jobs SET {', '.join(columns)}, updated_at = ?, revision = revision + 1 "
                f"WHERE id = ? AND revision = ? AND status IN ({placeholders})",
                (*params, _dt(utc_now()), job_id, revision, *(item.value for item in allowed)),
            )
            return cursor.rowcount == 1

    def finish_if_running(
        self, job_id: str, revision: int, state: dict[str, Any], write_report: Callable[[], None],
    ) -> bool:
        """Publish a local report only if no control or competing completion won first.

        The callback must only write the local report, never call a model or network.
        A crash after the file write but before commit can leave an orphan report.
        """
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status, revision FROM background_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None or row["status"] != JobStatus.RUNNING.value or row["revision"] != revision:
                return False
            write_report()
            connection.execute(
                "UPDATE background_jobs SET state_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (_dump(state), JobStatus.DONE.value, _dt(utc_now()), job_id),
            )
            return True

    @staticmethod
    def _row_to_job(row: Any) -> Job:
        return Job(
            id=row["id"], kind=row["kind"], goal=row["goal"], status=JobStatus(row["status"]), state=_load(row["state_json"], {}),
            revision=row["revision"], routing=_load(row["routing_json"], {}), created_at=datetime.fromisoformat(row["created_at"]), updated_at=datetime.fromisoformat(row["updated_at"]),
        )


class GoalRepository:
    """Goals (goals.py): what the person wants, kept across the attempts at it. Every write is a compare-and-swap on `revision`, so two workers
    that touch one goal (an attempt ending while a message arrives) cannot overwrite each other."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, goal: Goal) -> Goal:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO goals (id, conversation_id, objective, words, status, waiting_json, declined_json, attempts_json, evidence_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (goal.id, goal.conversation_id, goal.objective, goal.words, goal.status.value, _dump(goal.waiting), _dump(goal.declined), _dump(goal.attempts),
                 _dump(goal.evidence), _dt(goal.created_at), _dt(goal.updated_at)),
            )
        return self.get(goal.id) or goal

    def get(self, goal_id: str) -> Goal | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        return self._row_to_goal(row) if row is not None else None

    def list_open(self, conversation_id: str, *, limit: int = 4) -> list[Goal]:
        """The goals of a chat that are still wanted and were touched lately, newest first."""
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM goals WHERE conversation_id = ? AND status IN (?, ?, ?) ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (conversation_id, *(status.value for status in GOAL_OPEN_STATUSES), limit * 3),
            ).fetchall()
        return [goal for goal in (self._row_to_goal(row) for row in rows) if goal.is_fresh()][:limit]

    def update(self, goal_id: str, change: Callable[[Goal], Goal | None]) -> Goal | None:
        """Read the goal, let `change` return its new form (None: leave it), and save it only if no one saved it meanwhile; tried a few times."""
        for _ in range(6):
            goal = self.get(goal_id)
            if goal is None:
                return None
            changed = change(goal.model_copy(deep=True))
            if changed is None:
                return goal
            attempts = changed.attempts[-GOAL_MAX_ATTEMPTS:]
            with self.database.connect() as connection:
                cursor = connection.execute(
                    "UPDATE goals SET objective = ?, status = ?, waiting_json = ?, declined_json = ?, attempts_json = ?, evidence_json = ?, updated_at = ?, "
                    "revision = revision + 1 WHERE id = ? AND revision = ?",
                    (changed.objective, changed.status.value, _dump(changed.waiting), _dump(sorted(set(changed.declined))), _dump(attempts), _dump(changed.evidence[-20:]),
                     _dt(utc_now()), goal_id, goal.revision),
                )
                saved = cursor.rowcount == 1
            if saved:  # read after the write is committed, not inside the transaction that makes it
                return self.get(goal_id)
        raise RuntimeError(f"goal {goal_id} was changed by someone else too many times in a row")

    @staticmethod
    def _row_to_goal(row: Any) -> Goal:
        return Goal(
            id=row["id"], conversation_id=row["conversation_id"], objective=row["objective"], words=row["words"], status=GoalStatus(row["status"]),
            waiting=_load(row["waiting_json"], {}), declined=_load(row["declined_json"], []), attempts=_load(row["attempts_json"], []),
            evidence=_load(row["evidence_json"], []), created_at=datetime.fromisoformat(row["created_at"]), updated_at=datetime.fromisoformat(row["updated_at"]),
            revision=int(row["revision"]),
        )


class PlanRepository:
    """Plans and their steps (plans/model.py). A plan outlives the tasks it starts, so it is stored on its own, not inside a task."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def create(self, plan: Plan) -> Plan:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO project_plans (id, conversation_id, goal, summary, status, source_task_id, routing_json, notes, check_in_days, "
                "last_check_in_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (plan.id, plan.conversation_id, plan.goal, plan.summary, plan.status.value, plan.source_task_id,
                 _dump(plan.routing), plan.notes, plan.check_in_days, _dt(plan.last_check_in_at) if plan.last_check_in_at else None,
                 _dt(plan.created_at), _dt(plan.updated_at)),
            )
            for step in plan.steps:
                self._insert_step(connection, plan.id, step)
        return self.get(plan.id) or plan

    def get(self, plan_id: str) -> Plan | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT * FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if row is None:
                return None
            steps = connection.execute("SELECT * FROM project_plan_steps WHERE plan_id = ? ORDER BY position", (plan_id,)).fetchall()
        return self._row_to_plan(row, steps)

    def list(self, *, statuses: list[PlanStatus] | None = None, conversation_id: str | None = None, limit: int = 50) -> list[Plan]:
        clauses, params = [], []
        if statuses:
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(status.value for status in statuses)
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connect() as connection:
            rows = connection.execute(f"SELECT id FROM project_plans {where} ORDER BY updated_at DESC, rowid DESC LIMIT ?", (*params, limit)).fetchall()
        return [plan for plan in (self.get(row["id"]) for row in rows) if plan is not None]

    def for_task(self, task_id: str) -> tuple[Plan, PlanStep] | None:
        """The plan and the step a task belongs to, if it was started for one."""
        with self.database.connect() as connection:
            row = connection.execute("SELECT plan_id, id FROM project_plan_steps WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        plan = self.get(row["plan_id"])
        step = next((s for s in plan.steps if s.id == row["id"]), None) if plan else None
        return (plan, step) if plan and step else None

    def set_status(self, plan_id: str, status: PlanStatus) -> None:
        with self.database.connect() as connection:
            connection.execute("UPDATE project_plans SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?", (status.value, _dt(utc_now()), plan_id))

    def transition_status(self, plan_id: str, status: PlanStatus, allowed: tuple[PlanStatus, ...], *, expected_revision: int | None = None) -> bool:
        placeholders = ",".join("?" for _ in allowed)
        version_check = " AND revision = ?" if expected_revision is not None else ""
        params = (status.value, _dt(utc_now()), plan_id, *(item.value for item in allowed))
        if expected_revision is not None:
            params += (expected_revision,)
        with self.database.connect() as connection:
            cursor = connection.execute(
                f"UPDATE project_plans SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ? AND status IN ({placeholders}){version_check}",
                params,
            )
            return cursor.rowcount == 1

    def cancel_active(self, plan_id: str) -> bool:
        """Cancel a plan and its unfinished children in the same write transaction."""
        now = _dt(utc_now())
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if plan is None or plan["status"] in (PlanStatus.DONE.value, PlanStatus.CANCELLED.value):
                return False
            steps = connection.execute(
                "SELECT * FROM project_plan_steps WHERE plan_id = ? AND status IN (?, ?, ?)",
                (plan_id, StepStatus.PENDING.value, StepStatus.RUNNING.value, StepStatus.WAITING.value),
            ).fetchall()
            for step in steps:
                task = connection.execute("SELECT * FROM tasks WHERE id = ?", (step["task_id"],)).fetchone() if step["task_id"] else None
                target, result = StepStatus.SKIPPED, step["result"]
                if task is not None and task["status"] == TaskStatus.COMPLETED.value:
                    metadata = _load(task["metadata_json"], {})
                    answer = str(metadata.get("plan_step_answer") or metadata.get("synthesized_answer") or "done")
                    if metadata.get("plan_delegated_from_owner"):
                        target, result = StepStatus.SKIPPED, ("Choice only: " + answer)[:1500]
                    elif step["owner"] != StepOwner.YBM.value and metadata.get("plan_step_answer"):
                        answer = f"User reported: {answer}"
                        target, result = StepStatus.DONE, answer[:1500]
                    else:
                        target, result = StepStatus.DONE, answer[:1500]
                elif task is not None and task["status"] in (TaskStatus.FAILED.value, TaskStatus.BLOCKED.value):
                    metadata = _load(task["metadata_json"], {})
                    target = StepStatus.FAILED
                    result = str(metadata.get("last_worker_error") or metadata.get("last_error") or task["status"])[:1500]
                elif task is not None and task["status"] != TaskStatus.CANCELLED.value:
                    connection.execute("UPDATE tasks SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                                       (TaskStatus.CANCELLED.value, now, task["id"]))
                connection.execute("UPDATE project_plan_steps SET status = ?, result = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                                   (target.value, result, now, step["id"]))
            connection.execute("UPDATE project_plans SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?", (PlanStatus.CANCELLED.value, now, plan_id))
            return True

    def begin_step(self, plan: Plan, step: PlanStep, task: TaskRecord) -> bool:
        """Atomically admit a still-ready step and insert its one linked child task."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM project_plans WHERE id = ?", (plan.id,)).fetchone()
            if row is None or row["status"] != PlanStatus.ACTIVE.value or row["revision"] != plan.revision:
                return False
            rows = connection.execute("SELECT * FROM project_plan_steps WHERE plan_id = ? ORDER BY position", (plan.id,)).fetchall()
            current = self._row_to_plan(row, rows)
            if any(item.status in (StepStatus.RUNNING, StepStatus.WAITING) for item in current.steps):
                return False
            if not any(item.id == step.id and item.revision == step.revision for item in current.ready_steps()):
                return False
            TaskRepository.insert(connection, task)
            target = StepStatus.WAITING if step.owner != StepOwner.YBM else StepStatus.RUNNING
            now = _dt(utc_now())
            connection.execute("UPDATE project_plan_steps SET status = ?, task_id = ?, updated_at = ?, revision = revision + 1 WHERE id = ? AND plan_id = ?",
                               (target.value, task.id, now, step.id, plan.id))
            connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan.id))
            return True

    def delegate_waiting_step(
        self, plan: Plan, step: PlanStep, task: TaskRecord, *, objective: str, metadata: dict[str, Any],
    ) -> TaskRecord | None:
        """Transfer one waiting user step to its existing task without marking it done."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current_plan = connection.execute("SELECT * FROM project_plans WHERE id = ?", (plan.id,)).fetchone()
            current_step = connection.execute("SELECT * FROM project_plan_steps WHERE id = ? AND plan_id = ?", (step.id, plan.id)).fetchone()
            current_task = connection.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
            if (current_plan is None or current_plan["status"] != PlanStatus.ACTIVE.value
                    or current_plan["revision"] != plan.revision or current_step is None
                    or current_step["status"] != StepStatus.WAITING.value or current_step["task_id"] != task.id
                    or current_step["revision"] != step.revision or current_step["owner"] == StepOwner.YBM.value
                    or current_task is None or current_task["status"] != TaskStatus.CLARIFYING.value
                    or current_task["revision"] != task.revision
                    or _question_metadata(TaskRepository._row_to_task(current_task).metadata) != _question_metadata(task.metadata)):
                return None
            now = _dt(utc_now())
            connection.execute("UPDATE project_plan_steps SET owner = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (StepOwner.YBM.value, StepStatus.RUNNING.value, now, step.id))
            connection.execute("UPDATE tasks SET objective = ?, metadata_json = ?, status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (objective, _dump(_redact_answer_fields(_retain_notified(metadata, TaskRepository._row_to_task(current_task).metadata))),
                                TaskStatus.RECEIVED.value, now, task.id))
            connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan.id))
            return TaskRepository._row_to_task(connection.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone())

    def finish_if_complete(self, plan_id: str) -> bool:
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if row is None or row["status"] != PlanStatus.ACTIVE.value:
                return False
            steps = connection.execute("SELECT status FROM project_plan_steps WHERE plan_id = ?", (plan_id,)).fetchall()
            if not steps or any(step["status"] not in (StepStatus.DONE.value, StepStatus.SKIPPED.value) for step in steps):
                return False
            connection.execute("UPDATE project_plans SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?", (PlanStatus.DONE.value, _dt(utc_now()), plan_id))
            return True

    def return_delegated_choice(self, plan_id: str, step: PlanStep, task: TaskRecord, *, question: str) -> TaskRecord | None:
        """Keep a choice separate from the rest of the user's original step."""
        owner = task.metadata.get("plan_delegated_from_owner")
        if owner not in (StepOwner.USER.value, StepOwner.ACCESS.value):
            return None
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            row = connection.execute("SELECT * FROM project_plan_steps WHERE id = ? AND plan_id = ?", (step.id, plan_id)).fetchone()
            current = connection.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
            if (plan is None or plan["status"] != PlanStatus.ACTIVE.value or row is None
                    or row["status"] != StepStatus.RUNNING.value or row["task_id"] != task.id
                    or row["revision"] != step.revision or current is None
                    or current["status"] != TaskStatus.COMPLETED.value or current["revision"] != task.revision
                    or _question_metadata(TaskRepository._row_to_task(current).metadata) != _question_metadata(task.metadata)):
                return None
            answer = str(task.metadata.get("synthesized_answer") or "No choice was recorded.")
            metadata = {key: task.metadata[key] for key in ("source_channel", "source_chat_id", "source_sender_id", "plan_id", "plan_step_id")
                        if key in task.metadata}
            metadata.update({"delegated_choice_result": answer, "delegated_choice_task_id": task.id,
                             "original_message_text": step.title, "clarifying_question": question,
                             "clarifying_options": ["It's ready" if owner == StepOwner.ACCESS.value else "Done", "Skip this step"]})
            waiting = TaskRecord(objective=f"Plan step {step.position}: {step.title}", conversation_id=task.conversation_id,
                                 status=TaskStatus.CLARIFYING, metadata=metadata)
            TaskRepository.insert(connection, waiting)
            now = _dt(utc_now())
            connection.execute("UPDATE project_plan_steps SET owner = ?, status = ?, result = ?, task_id = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (owner, StepStatus.WAITING.value, ("Choice: " + answer)[:1500], waiting.id, now, step.id))
            connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan_id))
            return TaskRepository._row_to_task(connection.execute("SELECT * FROM tasks WHERE id = ?", (waiting.id,)).fetchone())

    def settle_step(
        self, plan_id: str, step: PlanStep, task: TaskRecord | None, *, status: StepStatus,
        result: str | None = None, clear_task: bool = False, pause: bool = False,
    ) -> bool:
        """Apply an observed child outcome only while its plan and step still match."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            row = connection.execute("SELECT * FROM project_plan_steps WHERE id = ? AND plan_id = ?", (step.id, plan_id)).fetchone()
            if (plan is None or plan["status"] != PlanStatus.ACTIVE.value or row is None
                    or row["status"] != step.status.value or row["task_id"] != step.task_id
                    or row["revision"] != step.revision):
                return False
            task_row = connection.execute("SELECT * FROM tasks WHERE id = ?", (step.task_id,)).fetchone() if step.task_id else None
            if task is None:
                if task_row is not None:
                    return False
            elif task_row is None or task_row["status"] != task.status.value or task_row["revision"] != task.revision:
                return False
            elif _question_metadata(TaskRepository._row_to_task(task_row).metadata) != _question_metadata(task.metadata) or task_row["objective"] != task.objective:
                return False
            now = _dt(utc_now())
            connection.execute("UPDATE project_plan_steps SET status = ?, result = ?, task_id = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (status.value, row["result"] if result is None else result, None if clear_task else step.task_id, now, step.id))
            connection.execute("UPDATE project_plans SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (PlanStatus.PAUSED.value if pause else PlanStatus.ACTIVE.value, now, plan_id))
            return True

    def update_plan(self, plan_id: str, **fields: Any) -> None:
        """Change what a plan keeps beside its steps: notes, check_in_days, last_check_in_at."""
        allowed = {"notes", "check_in_days", "last_check_in_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot update plan fields: {sorted(unknown)}")
        columns = [f"{name} = ?" for name in fields]
        params = [_dt(value) if name == "last_check_in_at" and value is not None else value for name, value in fields.items()]
        with self.database.connect() as connection:
            connection.execute(f"UPDATE project_plans SET {', '.join(columns)}, updated_at = ?, revision = revision + 1 WHERE id = ?", (*params, _dt(utc_now()), plan_id))

    def shift_dates(self, plan_id: str, days: int, *, expected_revision: int | None = None) -> int:
        """Move unfinished due dates together, only while the observed plan is still open."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status, revision FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if plan is None:
                return 0
            if (plan["status"] not in (PlanStatus.PROPOSED.value, PlanStatus.ACTIVE.value, PlanStatus.PAUSED.value)
                    or (expected_revision is not None and plan["revision"] != expected_revision)):
                raise ValueError("the plan changed or is no longer open; check it before moving dates")
            rows = connection.execute("SELECT id, due FROM project_plan_steps WHERE plan_id = ? AND due IS NOT NULL "
                                      "AND status NOT IN (?, ?)", (plan_id, StepStatus.DONE.value, StepStatus.SKIPPED.value)).fetchall()
            now = _dt(utc_now())
            for row in rows:
                try:
                    due = (datetime.fromisoformat(row["due"]).date() + timedelta(days=days)).isoformat()
                except (ValueError, OverflowError) as exc:
                    raise ValueError("a due date cannot be shifted by that amount") from exc
                connection.execute("UPDATE project_plan_steps SET due = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                                   (due, now, row["id"]))
            if rows:
                connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan_id))
            return len(rows)

    def update_step(self, step_id: str, **fields: Any) -> None:
        """Change a step: status, task_id, result, title, detail, owner, needs, depends_on, ability, due."""
        allowed = {"status", "task_id", "result", "title", "detail", "owner", "choice_only", "needs", "depends_on", "ability", "due"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot update plan step fields: {sorted(unknown)}")
        columns, params = [], []
        for name, value in fields.items():
            column = {"needs": "needs_json", "depends_on": "depends_json"}.get(name, name)
            columns.append(f"{column} = ?")
            if name == "due":
                params.append(value.isoformat() if value is not None else None)
            else:
                params.append(_dump(value) if name in ("needs", "depends_on") else getattr(value, "value", value))
        now = utc_now()
        with self.database.connect() as connection:
            connection.execute(f"UPDATE project_plan_steps SET {', '.join(columns)}, updated_at = ?, revision = revision + 1 WHERE id = ?", (*params, _dt(now), step_id))
            connection.execute(
                "UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = (SELECT plan_id FROM project_plan_steps WHERE id = ?)", (_dt(now), step_id)
            )

    def edit_pending_step(self, plan: Plan, step: PlanStep, **fields: Any) -> bool:
        """Edit an unstarted step only if its plan and step still match the caller's snapshot."""
        allowed = {"status", "title", "detail", "owner", "choice_only", "needs", "depends_on", "ability", "due"}
        if not fields or set(fields) - allowed:
            raise ValueError("unsupported plan step edit")
        if fields.get("status") not in (None, StepStatus.PENDING, StepStatus.SKIPPED):
            raise ValueError("completion is recorded by the plan runner")
        candidate = PlanStep.model_validate({**step.model_dump(), **fields})
        if any(dep < 1 or dep >= step.position for dep in candidate.depends_on):
            raise ValueError("a step can depend only on earlier steps")
        if fields.get("choice_only") is True and (candidate.owner != StepOwner.USER or candidate.needs):
            raise ValueError("a decision-only step must be user-owned and need no separate access or action")
        columns, params = [], []
        for name, value in fields.items():
            columns.append(f"{ {'needs': 'needs_json', 'depends_on': 'depends_json'}.get(name, name) } = ?")
            if name == "due":
                params.append(value.isoformat() if value is not None else None)
            else:
                params.append(_dump(value) if name in ("needs", "depends_on") else getattr(value, "value", value))
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current_plan = connection.execute("SELECT status, revision FROM project_plans WHERE id = ?", (plan.id,)).fetchone()
            current_step = connection.execute("SELECT status, task_id, revision FROM project_plan_steps WHERE id = ? AND plan_id = ?",
                                              (step.id, plan.id)).fetchone()
            if (current_plan is None or current_plan["status"] not in (PlanStatus.PROPOSED.value, PlanStatus.ACTIVE.value, PlanStatus.PAUSED.value)
                    or current_plan["revision"] != plan.revision or current_step is None
                    or current_step["status"] != StepStatus.PENDING.value or current_step["task_id"] is not None
                    or current_step["revision"] != step.revision):
                return False
            now = _dt(utc_now())
            connection.execute(f"UPDATE project_plan_steps SET {', '.join(columns)}, updated_at = ?, revision = revision + 1 WHERE id = ?",
                               (*params, now, step.id))
            connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan.id))
            return True

    def claim_step(self, step_id: str, status: StepStatus) -> bool:
        """Move a pending step to `status` if it is still pending: true for exactly one of several workers that try at once."""
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE project_plan_steps SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ? AND status = ?",
                (status.value, _dt(utc_now()), step_id, StepStatus.PENDING.value),
            )
            if cursor.rowcount:
                connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 "
                                   "WHERE id = (SELECT plan_id FROM project_plan_steps WHERE id = ?)", (_dt(utc_now()), step_id))
        return cursor.rowcount == 1

    def add_step(self, plan_id: str, step: PlanStep, *, expected_revision: int | None = None) -> PlanStep:
        """Insert an unstarted step while preserving the identities of explicit prerequisites."""
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status, revision FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if (plan is None or plan["status"] not in (PlanStatus.PROPOSED.value, PlanStatus.ACTIVE.value, PlanStatus.PAUSED.value)
                    or (expected_revision is not None and plan["revision"] != expected_revision)):
                raise ValueError("the plan changed or is no longer open; check it before adding a step")
            rows = connection.execute("SELECT * FROM project_plan_steps WHERE plan_id = ? ORDER BY position", (plan_id,)).fetchall()
            if len(rows) >= MAX_STEPS or step.position > len(rows) + 1:
                raise ValueError("the plan is full or the insertion position is invalid")
            if step.status != StepStatus.PENDING or step.task_id is not None:
                raise ValueError("a new step must be unstarted")
            if any(dep < 1 or dep >= step.position for dep in step.depends_on):
                raise ValueError("a step can depend only on earlier steps")
            if any(row["position"] >= step.position and (row["status"] != StepStatus.PENDING.value or row["task_id"] is not None) for row in rows):
                raise ValueError("cannot insert before a step that has already started")
            now = _dt(utc_now())
            for row in rows:
                dependencies = _load(row["depends_json"], [])
                shifted = [dep + 1 if dep >= step.position else dep for dep in dependencies]
                position = row["position"] + (1 if row["position"] >= step.position else 0)
                if position != row["position"] or shifted != dependencies:
                    connection.execute("UPDATE project_plan_steps SET position = ?, depends_json = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                                       (position, _dump(shifted), now, row["id"]))
            self._insert_step(connection, plan_id, step)
            connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan_id))
        return step

    def replace_unstarted_steps(self, plan_id: str, steps: list[PlanStep], *, summary: str | None = None, expected_revision: int | None = None) -> int:
        """Rewrite the part of an open plan that has not started: the steps that started stay where they are, the rest are replaced by `steps`, in order.

        A revision of a plan (tools/plan_manage.py, `revise`): one transaction, so the plan is never seen half changed. Returns how many steps were kept.
        """
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            plan = connection.execute("SELECT status, revision FROM project_plans WHERE id = ?", (plan_id,)).fetchone()
            if (plan is None or plan["status"] not in (PlanStatus.PROPOSED.value, PlanStatus.ACTIVE.value, PlanStatus.PAUSED.value)
                    or (expected_revision is not None and plan["revision"] != expected_revision)):
                raise ValueError("the plan changed or is no longer open; look at it again before revising it")
            rows = connection.execute("SELECT * FROM project_plan_steps WHERE plan_id = ? ORDER BY position", (plan_id,)).fetchall()
            unstarted = [r for r in rows if r["status"] == StepStatus.PENDING.value and r["task_id"] is None]
            kept = len(rows) - len(unstarted)
            if any(r["position"] > kept for r in rows if r not in unstarted):
                raise ValueError("a step after an unstarted one has already started, so the plan cannot be rewritten as a whole; change its steps one at a time")
            if not steps or kept + len(steps) > MAX_STEPS:
                raise ValueError(f"a plan has between 1 and {MAX_STEPS} steps")
            connection.execute("DELETE FROM project_plan_steps WHERE plan_id = ? AND status = ? AND task_id IS NULL", (plan_id, StepStatus.PENDING.value))
            for index, step in enumerate(steps, start=kept + 1):
                if any(dep < 1 or dep >= index for dep in step.depends_on):
                    raise ValueError("a step can depend only on earlier steps")
                self._insert_step(connection, plan_id, step.model_copy(update={"position": index, "plan_id": plan_id}))
            now = _dt(utc_now())
            if summary is not None:
                connection.execute("UPDATE project_plans SET summary = ?, updated_at = ?, revision = revision + 1 WHERE id = ?", (summary, now, plan_id))
            else:
                connection.execute("UPDATE project_plans SET updated_at = ?, revision = revision + 1 WHERE id = ?", (now, plan_id))
        return kept

    @staticmethod
    def _insert_step(connection: sqlite3.Connection, plan_id: str, step: PlanStep) -> None:
        connection.execute(
            "INSERT INTO project_plan_steps (id, plan_id, position, title, detail, owner, choice_only, needs_json, depends_json, ability, due, status, task_id, "
            "result, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (step.id, plan_id, step.position, step.title, step.detail, step.owner.value, int(step.choice_only), _dump(step.needs), _dump(step.depends_on),
             step.ability, step.due.isoformat() if step.due else None, step.status.value, step.task_id, step.result, _dt(step.updated_at)),
        )

    @staticmethod
    def _row_to_plan(row: sqlite3.Row, step_rows: list[sqlite3.Row]) -> Plan:
        steps = [
            PlanStep(
                id=s["id"], plan_id=s["plan_id"], position=s["position"], title=s["title"], detail=s["detail"],
                owner=StepOwner(s["owner"]), choice_only=bool(s["choice_only"]), needs=_load(s["needs_json"], []), depends_on=_load(s["depends_json"], []),
                ability=s["ability"], due=s["due"], status=StepStatus(s["status"]), task_id=s["task_id"], result=s["result"],
                revision=s["revision"], updated_at=datetime.fromisoformat(s["updated_at"]),
            )
            for s in step_rows
        ]
        return Plan(
            id=row["id"], conversation_id=row["conversation_id"], goal=row["goal"], summary=row["summary"],
            status=PlanStatus(row["status"]), source_task_id=row["source_task_id"], routing=_load(row["routing_json"], {}), steps=steps,
            notes=row["notes"], check_in_days=row["check_in_days"], revision=row["revision"],
            last_check_in_at=datetime.fromisoformat(row["last_check_in_at"]) if row["last_check_in_at"] else None,
            created_at=datetime.fromisoformat(row["created_at"]), updated_at=datetime.fromisoformat(row["updated_at"]),
        )


@dataclass(frozen=True)
class Repositories:
    conversations: ConversationRepository
    conversation_memory: ConversationMemoryRepository
    messages: MessageRepository
    tasks: TaskRepository
    task_signals: TaskSignalRepository
    approvals: ApprovalRepository
    approval_grants: ApprovalGrantRepository
    tool_invocations: ToolInvocationRepository
    artifacts: ArtifactRepository
    memory_facts: MemoryFactRepository
    episodes: EpisodeRepository
    schedules: ScheduleRepository
    audit: AuditRepository
    llm_calls: LLMCallRepository
    workflows: WorkflowRepository
    projects: ProjectRepository
    project_notes: ProjectNoteRepository
    folder_watches: FolderWatchRepository
    plans: PlanRepository
    jobs: JobRepository
    goals: GoalRepository

    @classmethod
    def for_database(cls, database: Database) -> "Repositories":
        return cls(
            conversations=ConversationRepository(database),
            conversation_memory=ConversationMemoryRepository(database),
            messages=MessageRepository(database),
            tasks=TaskRepository(database),
            task_signals=TaskSignalRepository(database),
            approvals=ApprovalRepository(database),
            approval_grants=ApprovalGrantRepository(database),
            tool_invocations=ToolInvocationRepository(database),
            artifacts=ArtifactRepository(database),
            memory_facts=MemoryFactRepository(database),
            episodes=EpisodeRepository(database),
            schedules=ScheduleRepository(database),
            audit=AuditRepository(database),
            llm_calls=LLMCallRepository(database),
            workflows=WorkflowRepository(database),
            projects=ProjectRepository(database),
            project_notes=ProjectNoteRepository(database),
            folder_watches=FolderWatchRepository(database),
            plans=PlanRepository(database),
            jobs=JobRepository(database),
            goals=GoalRepository(database),
        )
