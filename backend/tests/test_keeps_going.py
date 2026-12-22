"""One worker, several tasks, and things that go away: whose turn it is, what a restart does, and what a model or a step that does not come back does."""

from __future__ import annotations

import asyncio
import os
import platform
from datetime import timedelta

import httpx
import pytest

from agent_control.orchestration import recovery
from agent_control.orchestration.check_entries import CHECK_ENTRY_APPROACH
from agent_control.orchestration.external import MODEL_WAITS, model_is_away
from agent_control.orchestration.worker import WORKABLE_STATUSES
from agent_control.schemas import TaskStatus, utc_now
from agent_control.storage.repositories import TURN_STEPS
from helpers import NO_OTHER_WAY, make_repos
from test_work_order import _call, _done, _Phone, _Provider, _Seen, _worker


async def _ticks(worker, count):
    """What the worker did in `count` steps: the objective of the task each step went to."""
    turns = []
    for _ in range(count):
        task = await worker.process_next()
        turns.append(task.objective if task is not None else None)
    return turns


# --- whose turn it is -------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_short_question_is_answered_while_a_long_task_is_running(tmp_path):
    repos, audit = make_repos(tmp_path)
    long = repos.tasks.create("Read all the receipts")
    operator = _Seen([*(_call(f"receipt {n}") for n in range(6)), _done("1.36 kg"), _call("receipt 6"), _done("All read.")], _Provider())
    worker = _worker(repos, audit, operator)
    assert await _ticks(worker, 6) == ["Read all the receipts"] * 6
    question = repos.tasks.create("How much is 3 lb in kg?")
    assert await _ticks(worker, 3) == ["How much is 3 lb in kg?", "Read all the receipts", "Read all the receipts"]
    assert repos.tasks.get(question.id).metadata["synthesized_answer"] == "1.36 kg" and repos.tasks.get(long.id).status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_two_long_tasks_take_turns_of_a_few_steps(tmp_path):
    repos, audit = make_repos(tmp_path)
    repos.tasks.create("first")
    repos.tasks.create("second")
    worker = _worker(repos, audit, _Seen([_call(str(n)) for n in range(40)], _Provider()), operator_max_steps=30)
    turns = await _ticks(worker, 4 * TURN_STEPS)
    assert turns == (["first"] * TURN_STEPS + ["second"] * TURN_STEPS) * 2


# --- a restart ------------------------------------------------------------------------------------------------------------------------


def test_a_worker_of_another_process_is_gone_when_the_process_is(monkeypatch):
    here = platform.node() or "here"
    monkeypatch.setattr(recovery, "pid_alive", lambda pid: pid == 4242)
    assert recovery.worker_is_gone(f"worker-{here}-4243-abc123") and not recovery.worker_is_gone(f"worker-{here}-4242-abc123")
    # nothing is known about another computer, or about a name that says no process: the claim ends by itself
    assert not recovery.worker_is_gone("worker-some-other-pc-4243-abc123") and not recovery.worker_is_gone("worker-abc123") and not recovery.worker_is_gone("w")


def test_a_worker_of_this_process_is_gone_when_it_has_stopped():
    name = recovery.new_worker_id()
    assert f"-{os.getpid()}-" in name and not recovery.worker_is_gone(name)
    recovery.worker_left(name)
    assert recovery.worker_is_gone(name)


@pytest.mark.asyncio
async def test_after_a_restart_the_task_goes_on_at_once_and_does_not_wait_for_the_old_claim(tmp_path, monkeypatch):
    """Delivery suite, first try (12/22): the old claim stood for twelve minutes, and the person saw nothing for as long."""
    repos, audit = make_repos(tmp_path)
    alive = [True]
    monkeypatch.setattr(recovery, "pid_alive", lambda pid: alive[0])
    done_before = {"tool_name": "llm", "input": {"prompt": "part 1"}, "status": "succeeded", "output_summary": "one"}
    task = repos.tasks.create("Add up the parts", metadata={"operator_loop": True, "operator_history": [done_before]})
    repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.RUNNING)
    dead = f"worker-{platform.node() or 'here'}-999999-abc123"
    assert repos.tasks.claim_next(WORKABLE_STATUSES, dead, claim_expiry_seconds=720).id == task.id
    operator = _Seen([_done("Together: 1.")], _Provider())
    worker = _worker(repos, audit, operator)
    assert await worker.process_next() is None  # its owner still runs
    alive[0] = False
    assert (await worker.process_next()).status == TaskStatus.COMPLETED
    assert operator.histories[0][0]["output_summary"] == "one"  # with what it had


def test_a_live_owner_keeps_its_claim(tmp_path, monkeypatch):
    repos, audit = make_repos(tmp_path)
    monkeypatch.setattr(recovery, "pid_alive", lambda pid: True)
    task = repos.tasks.create("Working on it")
    repos.tasks.claim_next(WORKABLE_STATUSES, f"worker-{platform.node() or 'here'}-999999-abc123", claim_expiry_seconds=720)
    recovery.reconcile_orphaned_tasks(repos, audit)
    assert repos.tasks.claim_next(WORKABLE_STATUSES, "worker-other") is None and repos.tasks.get(task.id) is not None


# --- the model is away -----------------------------------------------------------------------------------------------------------------


class _Away(_Seen):
    """A model that raises what is in `errors` first, then decides."""

    def __init__(self, decisions, errors, provider=None):
        super().__init__(decisions, provider or _Provider())
        self.errors = list(errors)

    async def decide(self, *args, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        return await super().decide(*args, **kwargs)


def _http(status):
    response = httpx.Response(status, request=httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions"))
    error = ValueError(f"HTTP {status}")
    error.__cause__ = httpx.HTTPStatusError("x", request=response.request, response=response)
    return error


def test_away_is_no_connection_or_a_server_that_cannot_serve_now_and_not_a_bad_answer():
    assert all(model_is_away(error) for error in (httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), _http(503), _http(500), _http(429)))
    assert not any(model_is_away(error) for error in (ValueError("not json"), _http(404), _http(401), KeyError("x")))


def _make_due(repos, task):
    repos.tasks.update_metadata(task.id, {**task.metadata, "next_retry_at": (utc_now() - timedelta(seconds=1)).isoformat()})


@pytest.mark.asyncio
async def test_a_task_waits_for_a_model_that_is_away_and_goes_on_with_what_it_had(tmp_path):
    repos, audit = make_repos(tmp_path)
    phone = _Phone()
    operator = _Away([_call("part 1"), _done("One part.")], [])
    worker = _worker(repos, audit, operator, notification_sink=phone)
    task = await worker.process_task(repos.tasks.create("Read the parts", metadata={"source_chat_id": "42"}).id)
    operator.errors = [httpx.ConnectError("refused"), httpx.ConnectError("refused")]
    for wait in MODEL_WAITS[:2]:
        task = await worker.process_task(task.id)
        due = (task.metadata["next_retry_at"], utc_now() + timedelta(seconds=wait - 5))
        assert task.status == TaskStatus.RETRYING and due[0] > due[1].isoformat()
        assert await worker.process_next() is None  # not before it is due
        _make_due(repos, task)
        task = await worker.process_task(task.id)
        assert task.status == TaskStatus.RUNNING
    assert len(phone.lines) == 1 and "not answering" in phone.lines[0]  # once, and not for the first hiccup
    done = await worker.process_task(task.id)
    assert done.status == TaskStatus.COMPLETED and done.metadata["model_waits"] == 0
    assert [entry["tool_name"] for entry in operator.histories[-1]] == ["llm"]


@pytest.mark.asyncio
async def test_a_model_that_never_comes_back_ends_the_task_with_the_reason(tmp_path):
    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Away([], [httpx.ConnectError("refused")] * 20))
    task = repos.tasks.create("Read the parts")
    for waited in range(40):
        task = await worker.process_task(task.id)
        if task.status == TaskStatus.RETRYING:
            _make_due(repos, task)
        elif task.status != TaskStatus.RUNNING:
            break
    assert task.status == TaskStatus.FAILED and "refused" in str(task.metadata["last_worker_error"]) and waited == 2 * len(MODEL_WAITS)


@pytest.mark.asyncio
async def test_a_reply_that_cannot_be_read_changes_the_way_and_does_not_wait(tmp_path):
    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Away([_done("Done: 4.")], [ValueError("LLM structured output failed validation")]))
    task = await worker.process_task(repos.tasks.create("Count them").id)
    assert task.status == TaskStatus.RUNNING and task.metadata["operator_history"][-1]["tool_name"] == CHECK_ENTRY_APPROACH
    assert (await worker.process_task(task.id)).status == TaskStatus.COMPLETED


# --- a step that does not come back ----------------------------------------------------------------------------------------------------


class _Hangs:
    async def execute(self, request):
        await asyncio.sleep(30)


@pytest.mark.asyncio
async def test_a_step_that_takes_too_long_is_a_way_that_did_not_work_and_not_the_end(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_call("the slow one"), _done("It went another way.")], _Provider())
    worker = _worker(repos, audit, operator, adapter=_Hangs(), task_budget_seconds=0.3)
    task = repos.tasks.create("Do the long thing")
    first = await worker.process_next()
    assert first.status == TaskStatus.RUNNING
    slow, note = first.metadata["operator_history"][-2:]
    assert slow["status"] == "timeout" and slow["input"]["prompt"] == "the slow one" and note["tool_name"] == CHECK_ENTRY_APPROACH and "longer than" in note["error"]
    assert "- llm: failed" in note["error"] and "worked" not in note["error"]
    after = await worker.process_next()
    assert after.metadata["synthesized_answer"] == "It went another way." and repos.tasks.get(task.id).status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_when_no_way_is_left_a_step_that_takes_too_long_ends_the_task(tmp_path):
    repos, audit = make_repos(tmp_path)
    worker = _worker(repos, audit, _Seen([_call("the slow one")], _Provider()), adapter=_Hangs(), task_budget_seconds=0.3)
    repos.tasks.create("Do the long thing", metadata=NO_OTHER_WAY)
    assert (await worker.process_next()).status == TaskStatus.FAILED
