"""A task that is still getting somewhere is not ended by its step limit (operator.check_ins)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_control.orchestration import TaskWorker, guards, retry
from agent_control.orchestration.check_entries import CHECK_ENTRY_CHECK_IN
from agent_control.orchestration.operator import _format_history
from agent_control.schemas import OperatorAction, OperatorDecision, RiskLevel, TaskStatus
from helpers import NO_OTHER_WAY, make_repos
from test_worker_operator_loop import QueueOperator, _executor, _settings


@pytest.fixture(autouse=True)
def _told_as_before(monkeypatch) -> None:
    monkeypatch.setattr(guards, "TOLD_EVERY", guards.TOLD_EVERY)  # what a test sets is put back


class Phone:
    def __init__(self) -> None:
        self.lines: list[str] = []

    async def notify(self, task) -> None:
        return None

    async def say(self, routing, text, reply_markup=None) -> None:
        self.lines.append(text)


def _call(prompt: str) -> OperatorDecision:
    return OperatorDecision(action=OperatorAction.CALL_TOOL, tool_name="llm", tool_input={"prompt": prompt}, risk_level=RiskLevel.LOW)


async def _run(tmp_path, decisions, told_every=timedelta(0), **kwargs):
    repos, audit = make_repos(tmp_path)
    guards.TOLD_EVERY = told_every
    task = repos.tasks.create("endless task", metadata=NO_OTHER_WAY)
    phone = Phone()
    worker = TaskWorker(
        repos, audit, executor=_executor(_settings(), audit, repos), operator=QueueOperator(decisions),
        operator_max_steps=3, notification_sink=phone, **kwargs,
    )
    for _ in range(30):
        task = await worker.process_task(task.id)
        if task.status != TaskStatus.RUNNING:
            break
    calls = [entry for entry in task.metadata["operator_history"] if entry["tool_name"] == "llm"]
    return repos, task, calls, phone


@pytest.mark.asyncio
async def test_a_task_that_is_getting_somewhere_goes_on_past_the_step_limit_and_says_so(tmp_path) -> None:
    decisions = [_call(f"part {number}") for number in range(7)]
    decisions.append(OperatorDecision(action=OperatorAction.DONE, final_answer="All seven parts are read."))

    repos, task, calls, phone = await _run(tmp_path, decisions, operator_check_ins=5)

    assert task.status == TaskStatus.COMPLETED
    assert len(calls) == 7
    assert task.metadata["check_ins"] == 2  # after 3 calls and after 6
    assert len(phone.lines) == 2 and phone.lines[0].startswith("Working on it") and "/stop" in phone.lines[0]
    notes = [event.payload["steps"] for event in repos.audit.list_for_task(task.id) if event.payload.get("reason") == "check_in"]
    assert notes == [3, 6]


@pytest.mark.asyncio
async def test_steps_that_took_seconds_are_not_a_message(tmp_path) -> None:
    """A 9B is through twelve steps in ten seconds. The line in the chat that is edited in place says where it is."""
    decisions = [_call(f"part {number}") for number in range(7)]
    decisions.append(OperatorDecision(action=OperatorAction.DONE, final_answer="All seven parts are read."))

    _repos, task, _calls, phone = await _run(tmp_path, decisions, told_every=timedelta(minutes=10), operator_check_ins=5)

    assert task.status == TaskStatus.COMPLETED and task.metadata["check_ins"] == 2 and phone.lines == []


@pytest.mark.asyncio
async def test_a_task_that_only_repeats_itself_still_ends(tmp_path) -> None:
    decisions = [_call("the same thing") for _ in range(12)]

    _repos, task, calls, phone = await _run(tmp_path, decisions, operator_check_ins=5)

    assert task.status == TaskStatus.BLOCKED  # one window had something new, the next one did not
    assert len(calls) == 6 and len(phone.lines) == 1


@pytest.mark.asyncio
async def test_the_number_of_check_ins_is_bounded(tmp_path) -> None:
    decisions = [_call(f"part {number}") for number in range(20)]

    _repos, task, calls, phone = await _run(tmp_path, decisions, operator_check_ins=1)

    assert task.status == TaskStatus.BLOCKED
    assert len(calls) == 6 and len(phone.lines) == 1


@pytest.mark.asyncio
async def test_a_newer_task_goes_ahead_of_one_that_has_checked_in(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    long_task = repos.tasks.create("read all of it")
    worker = TaskWorker(
        repos, audit, executor=_executor(_settings(), audit, repos),
        operator=QueueOperator([_call("part 0"), _call("part 1"), _call("part 2"),
                                OperatorDecision(action=OperatorAction.DONE, final_answer="Hello."), _call("part 3")]),
        operator_max_steps=3, operator_check_ins=5,
    )
    for _ in range(4):  # three calls, then the check-in
        await worker.process_next()
    question = repos.tasks.create("say hello")

    first = await worker.process_next()  # the newer task, not the long one
    assert first.id == question.id and first.status == TaskStatus.COMPLETED

    again = await worker.process_next()
    assert again.id == long_task.id and again.status == TaskStatus.RUNNING
    assert not [e for e in repos.audit.list_for_task(long_task.id) if "interrupted" in str(e.payload.get("error", ""))]


def test_only_a_new_call_that_worked_counts_as_getting_somewhere() -> None:
    step = {"tool_name": "web.search", "input": {"query": "a"}, "status": "succeeded", "output_summary": "one result"}
    other = {**step, "input": {"query": "b"}}
    failed = {**other, "status": "failed", "error": "no network"}

    assert retry.got_somewhere([step], 0)
    assert not retry.got_somewhere([step, step], 1)
    assert not retry.got_somewhere([step, failed], 1)
    assert retry.got_somewhere([step, other], 1)


def test_what_was_done_before_a_check_in_stays_in_view() -> None:
    note = {"tool_name": CHECK_ENTRY_CHECK_IN, "input": None, "status": "check_in", "error": "Carry on. 20 steps so far."}
    pages = [{"tool_name": "browser.control", "input": {"page": number}, "status": "succeeded", "output_summary": f"price {number}.50 " + "x" * 900} for number in range(20)]

    prompt = _format_history([*pages, note])

    assert all(f"price {number}.50" in prompt for number in range(20))
