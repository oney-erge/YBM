"""A fact the request's words matched is believed once the decision model agrees (request_facts.py, planning.py, cli._fact_checker)."""

from __future__ import annotations

import asyncio

import pytest

from agent_control.cli import _fact_checker
from agent_control.config import AppSettings, DecisionConfig
from agent_control.orchestration import TaskWorker, ToolExecutor
from agent_control.orchestration.request_facts import CHECKS_KEY, FACT_QUESTIONS, RequestFacts
from agent_control.orchestration.signals import apply_task_signal
from agent_control.policy import PolicyEngine
from agent_control.schemas import OperatorDecision, TaskStatus
from helpers import make_repos


class _Task:
    def __init__(self, text: str, metadata: dict | None = None) -> None:
        self.objective = text
        self.metadata = {"original_message_text": text, **(metadata or {})}


def test_a_word_alone_is_still_a_fact_when_the_model_was_not_asked() -> None:
    facts = RequestFacts.from_text("Sort the files into folders. Keep every file; do not delete anything.")
    assert facts.deletes and facts.moves  # the pattern's word, as before this existed


def test_a_no_from_the_model_cancels_a_match_and_a_yes_keeps_it() -> None:
    text = "Sort the files into folders. Keep every file; do not delete anything."
    cancelled = RequestFacts(text, text, {"deletes": False, "moves": True})
    assert not cancelled.deletes and cancelled.moves
    assert RequestFacts(text, text, {"deletes": True}).deletes


def test_a_fact_with_no_word_match_is_never_made_by_the_model() -> None:
    text = "Hello there."
    assert not RequestFacts(text, text, {"deletes": True, "tallies": True}).deletes
    assert not RequestFacts(text, text, {"tallies": True}).tallies


def test_only_the_facts_the_words_matched_are_asked_about() -> None:
    assert RequestFacts.from_text("Delete notes.txt").candidates() == ("deletes",)
    assert RequestFacts.from_text("How many lines in total? Sort them.").candidates() == ("moves", "tallies")
    assert RequestFacts.from_text("Hello there.").candidates() == ()


def test_facts_the_model_does_not_confirm_stay_the_patterns() -> None:
    facts = RequestFacts.from_text("Move the .png files into a subfolder called pictures.")
    assert facts.moves and facts.moves_into_a_named_folder and set(FACT_QUESTIONS) == {"deletes", "moves", "changes", "asks_to_understand_a_document", "tallies"}


def test_a_task_carries_the_answers_to_every_rule_that_reads_it() -> None:
    task = _Task("Keep every file; do not delete anything.", {CHECKS_KEY: {"deletes": False}})
    assert not RequestFacts.from_task(task).deletes
    assert RequestFacts.from_task(_Task("Keep every file; do not delete anything.")).deletes
    assert not RequestFacts.from_task(_Task("x", {CHECKS_KEY: "not a dict"})).deletes


# --- the worker ----------------------------------------------------------------------------------------------------------------------------


async def _decided(answer: str = "decision") -> str:
    return answer


async def _first_step(worker: TaskWorker, task):
    """The two moments of a first step: before the model call, and beside it."""
    task = await worker._with_facts_for_the_prompt(task)
    _, names, answers = await worker._beside(task, _decided())
    return worker._keep_facts(task, names, answers)


@pytest.mark.asyncio
async def test_only_the_fact_the_prompt_needs_is_waited_for_and_each_is_asked_once(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    asked: list[tuple[str, tuple[str, ...]]] = []

    async def checks(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        asked.append((request, names))
        return {name: name == "moves" for name in names}

    text = "Sort the files. Do not delete anything."
    worker = TaskWorker(repos, audit, fact_checks=checks)
    task = await _first_step(worker, repos.tasks.create(text, metadata={"original_message_text": text}))
    assert asked == [(text, ("depends_on_today",)), (text, ("deletes", "moves", "counts_things", "installs_software"))]
    assert task.metadata[CHECKS_KEY] == {
        "depends_on_today": False, "deletes": False, "moves": True, "counts_things": False, "installs_software": False,
    }
    assert not RequestFacts.from_task(task).deletes
    await _first_step(worker, task)
    assert len(asked) == 2  # not again


@pytest.mark.asyncio
async def test_the_other_facts_are_asked_while_the_model_decides(tmp_path) -> None:
    """They used to be asked first, about a third of a second each, with the graphics card idle."""
    repos, audit = make_repos(tmp_path)
    deciding, answered = asyncio.Event(), asyncio.Event()

    async def checks(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        await asyncio.wait_for(deciding.wait(), 5)  # answers only once the model call has begun
        answered.set()
        return {"counts_things": True}

    async def decide() -> str:
        deciding.set()
        await asyncio.wait_for(answered.wait(), 5)  # and the model call ends only once they are answered: neither may wait for the other
        return "decision"

    worker = TaskWorker(repos, audit, fact_checks=checks)
    decision, _, answers = await worker._beside(repos.tasks.create("How many?"), decide())
    assert (decision, answers) == ("decision", {"counts_things": True})


@pytest.mark.asyncio
async def test_a_model_call_that_fails_ends_the_questions_too(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    ended = asyncio.Event()

    async def checks(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        try:
            await asyncio.sleep(60)
        finally:
            ended.set()
        return {}

    async def decide() -> str:
        await asyncio.sleep(0.01)
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError, match="model down"):
        await TaskWorker(repos, audit, fact_checks=checks)._beside(repos.tasks.create("How many?"), decide())
    await asyncio.wait_for(ended.wait(), 5)


@pytest.mark.asyncio
async def test_a_pause_while_the_model_decides_is_not_lost_to_the_answers(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("How many files are there?")

    async def checks(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        return {name: True for name in names}

    class Pausing:
        async def decide(self, *args, **kwargs):
            apply_task_signal(repos, audit, task.id, "pause", "operator", {})
            return OperatorDecision(action="done", final_answer="Three.", reasoning="counted")

    executor = ToolExecutor(PolicyEngine(AppSettings(_env_file=None), audit), repos, audit, adapters={}, tool_definitions={})
    result = await TaskWorker(repos, audit, executor=executor, operator=Pausing(), fact_checks=checks).process_task(task.id)
    assert result.status == TaskStatus.PAUSED and repos.tasks.get(task.id).status == TaskStatus.PAUSED


@pytest.mark.asyncio
async def test_a_request_no_pattern_matched_is_asked_only_the_added_questions(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    asked: list = []

    async def checks(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        asked.extend(names)
        return {}

    task = await _first_step(TaskWorker(repos, audit, fact_checks=checks), repos.tasks.create("Hello there.", metadata={"original_message_text": "Hello there."}))
    assert sorted(asked) == ["counts_things", "depends_on_today", "installs_software"] and CHECKS_KEY in task.metadata


@pytest.mark.asyncio
async def test_a_model_that_fails_leaves_the_patterns_words_and_a_worker_without_it_is_unchanged(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)

    async def broken(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        raise RuntimeError("model down")

    text = "Delete the old files."
    task = repos.tasks.create(text, metadata={"original_message_text": text})
    failed = await _first_step(TaskWorker(repos, audit, fact_checks=broken), task)
    assert CHECKS_KEY not in failed.metadata and RequestFacts.from_task(failed).deletes
    plain = await _first_step(TaskWorker(repos, audit), task)
    assert CHECKS_KEY not in plain.metadata


# --- the cli's checker ---------------------------------------------------------------------------------------------------------------------


def test_there_is_no_checker_when_the_decision_model_is_off() -> None:
    assert _fact_checker(AppSettings(_env_file=None, decision=DecisionConfig(mode="off"))) is None


@pytest.mark.asyncio
async def test_the_checker_asks_one_call_and_confirms_at_one_half(monkeypatch) -> None:
    sent: list[dict] = []

    async def fake_yes_no(self, text: str, questions: dict[str, str]) -> dict[str, float]:
        sent.append({"text": text, "questions": dict(questions)})
        return {"deletes": 0.04, "moves": 0.5}

    monkeypatch.setattr("agent_control.llm.decision.DecisionModelClient.yes_no", fake_yes_no)
    checker = _fact_checker(AppSettings(_env_file=None, decision=DecisionConfig(mode="decision")))
    assert checker is not None
    assert await checker("Sort them; do not delete anything.", ("deletes", "moves")) == {"deletes": False, "moves": True}
    assert sent == [{"text": "Sort them; do not delete anything.", "questions": {name: FACT_QUESTIONS[name] for name in ("deletes", "moves")}}]
