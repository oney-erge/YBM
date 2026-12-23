"""A request with several pieces of work is written down as pieces, each is done and checked by itself, and nothing ends while there is a way that was not tried."""

from __future__ import annotations

import json

import pytest

from agent_control.channels.task_notify import progress_text
from agent_control.config import AppSettings, CapabilityPolicy
from agent_control.clarification import resume_clarifying_task
from agent_control.orchestration import StaticToolAdapter, TaskWorker, ToolExecutor, retry, work_order
from agent_control.orchestration.auditor import AuditResult
from agent_control.orchestration.operator import _format_history
from agent_control.orchestration.check_entries import CHECK_ENTRY_APPROACH, CHECK_ENTRY_PIECE
from agent_control.orchestration.work_order import Piece, draft, parse_pieces, worth_asking
from agent_control.policy import PolicyEngine
from agent_control.schemas import ApprovalStatus, Capability, OperatorAction, OperatorDecision, ParallelToolCall, RiskLevel, TaskRecord, TaskStatus, utc_now
from agent_control.task_inbox import attach_note, status_reply
from agent_control.tools.filesystem_manage import FilesystemManageAdapter
from agent_control.tools.spec import ToolDefinition
from helpers import make_repos
from test_worker_operator_loop import QueueAuditor, QueueOperator

FIVE_SITES = (
    "Get the main headline from each of these sites and tell me which one is the shortest: "
    "https://a.example.org, https://b.example.org, https://c.example.org, https://d.example.org and https://e.example.org"
)


# --- whether a request is worth asking about (shape only) ---------------------------------------------------------------------


@pytest.mark.parametrize("request_text", [
    "How many Steam games do I have installed?", "Where is my resume?", "Read C:\\notes\\a.txt", "", "   ",
])
def test_a_short_single_line_request_is_one_piece_and_costs_no_call(request_text):
    assert worth_asking(request_text) is False


@pytest.mark.parametrize("request_text", [
    FIVE_SITES,
    "Compare C:\\a\\one.txt with C:\\a\\two.txt",
    "First do this\nthen do that\nthen the third thing",
    "x " * 90,
])
def test_a_long_request_or_one_naming_several_places_is_worth_asking_about(request_text):
    assert worth_asking(request_text) is True


# --- reading the model's reply ----------------------------------------------------------------------------------------------------


def _reply(*pieces):
    return json.dumps({"pieces": [{"title": t, "objective": o} for t, o in pieces]})


def test_a_clean_list_of_pieces_is_read():
    assert parse_pieces(_reply(("Read site A", "Fetch https://a.example.org."), ("Read site B", "Fetch https://b.example.org."))) == [
        Piece("Read site A", "Fetch https://a.example.org."), Piece("Read site B", "Fetch https://b.example.org."),
    ]


@pytest.mark.parametrize("raw", [
    None, "", "no json here", '{"pieces": []}', '{"pieces": "x"}', _reply(("Only one", "do it")),
    _reply(("A", "same"), ("B", "same")), _reply(("", "no title"), ("B", "ok")),
    '{"pieces": [{"title": "A", "objective": "o1"}, "not a dict"]}',
])
def test_anything_that_is_not_a_clean_list_of_at_least_two_means_one_piece(raw):
    assert parse_pieces(raw) == []


def test_text_around_the_json_is_ignored_and_the_list_is_capped():
    pieces = parse_pieces("Sure, here you go:\n" + _reply(*[(f"Piece {n}", f"Do thing {n}") for n in range(12)]) + "\nHope that helps")
    assert len(pieces) == work_order.PIECES_MAX and pieces[0].title == "Piece 0"


class _Provider:
    """The model behind the short questions: the pieces of a request (text) and yes or no about an answer (structured)."""

    def __init__(self, reply=None, error=None, declines=lambda reply: False):
        self.reply, self.error, self.declines, self.calls, self.asked = reply, error, declines, [], []

    async def generate_text(self, system_prompt, user_prompt):
        self.calls.append((system_prompt, user_prompt))
        if self.error:
            raise self.error
        return self.reply

    async def generate_structured(self, system_prompt, user_prompt, schema, **_kwargs):
        self.asked.append(user_prompt)
        return schema(yes=self.declines(user_prompt))


@pytest.mark.asyncio
async def test_the_model_is_asked_only_for_a_request_worth_asking_about_and_a_failure_means_one_piece():
    provider = _Provider(_reply(("A", "do a thing here"), ("B", "do another thing")))
    assert await draft(provider, "Where is my resume?") == [] and provider.calls == []
    assert len(await draft(provider, FIVE_SITES)) == 2 and len(provider.calls) == 1
    assert await draft(_Provider(error=RuntimeError("model down")), FIVE_SITES) is None  # not an answer: asked again at the next step
    assert await draft(None, FIVE_SITES) == []


# --- how the worker does the pieces ----------------------------------------------------------------------------------------------------


class _Seen(QueueOperator):
    def __init__(self, decisions, provider):
        super().__init__(decisions)
        self.provider = provider
        self.histories: list[list[dict]] = []
        self.objectives: list[str] = []

    async def decide(self, objective, config_context, history, **kwargs):
        self.histories.append([dict(entry) for entry in history])
        self.objectives.append(objective)
        return await super().decide(objective, config_context, history, **kwargs)


class _Phone:
    def __init__(self) -> None:
        self.lines: list[str] = []

    async def notify(self, task) -> None:
        return None

    async def say(self, routing, text, reply_markup=None) -> None:
        self.lines.append(text)


def _worker(repos, audit, operator, *, plan=True, adapter=None, tool="llm", **kwargs):
    settings = AppSettings(
        _env_file=None,
        capabilities={Capability.LLM_GENERATE: CapabilityPolicy(enabled=True, requires_approval=False, max_risk_level=RiskLevel.LOW)},
    )
    names = tuple(dict.fromkeys((tool, "llm", "code.interpreter")))
    definitions = {name: ToolDefinition(name=name, capability=Capability.LLM_GENERATE, enabled=True, description="t") for name in names}
    adapters = {name: adapter or StaticToolAdapter({"answer": "headline"}) for name in names}
    executor = ToolExecutor(PolicyEngine(settings, audit), repos, audit, adapters=adapters, tool_definitions=definitions)
    return TaskWorker(repos, audit, executor=executor, operator=operator, plan_parts=plan, **kwargs)


def _done(text):
    return OperatorDecision(action=OperatorAction.DONE, final_answer=text)


def _call(prompt, tool="llm"):
    return OperatorDecision(action=OperatorAction.CALL_TOOL, tool_name=tool, tool_input={"prompt": prompt}, risk_level=RiskLevel.LOW)


def _blocked(reason="there is no tool for it"):
    return OperatorDecision(action=OperatorAction.BLOCKED, reason=reason)


TWO = _reply(("Headline of site A", "Fetch https://a.example.org and return its headline."), ("Headline of site B", "Fetch https://b.example.org and return its headline."))


async def _until_it_ends(worker, task, limit=60):
    for _ in range(limit):
        task = await worker.process_task(task.id)
        if task.status not in {TaskStatus.RUNNING, TaskStatus.RETRYING}:
            return task
    raise AssertionError(f"still {task.status} after {limit} steps")


def _five_sites(repos, **metadata):
    return repos.tasks.create(FIVE_SITES, metadata={"original_message_text": FIVE_SITES, "source_chat_id": "42", **metadata})


@pytest.mark.asyncio
async def test_each_piece_is_done_by_itself_told_when_it_ends_and_the_answer_is_written_from_what_they_gave(tmp_path):
    repos, audit = make_repos(tmp_path)
    phone = _Phone()
    operator = _Seen([
        _call("open a"), _done("A: Alpha"),
        _call("open b"), _done("B: Beta News"),
        _done("A is shorter: Alpha (5 letters) against Beta News (9)."),
    ], _Provider(TWO))
    task = _five_sites(repos)
    done = await _until_it_ends(_worker(repos, audit, operator, notification_sink=phone), task)

    assert done.status == TaskStatus.COMPLETED and done.metadata["synthesized_answer"].startswith("A is shorter")
    assert [piece["state"] for piece in work_order.pieces_of(done.metadata)] == ["done", "done"]
    # the first decision is about the first piece only, with the whole request for its details
    assert operator.objectives[0].startswith("Fetch https://a.example.org and return its headline.") and FIVE_SITES in operator.objectives[0]
    assert "piece 1 of 2" in operator.objectives[0]
    # the second piece starts with nothing of its own, one line for each step before it, and what the first piece gave
    assert "1. Headline of site A: done" in operator.objectives[2]
    shown = _format_history(operator.histories[2])
    assert "- llm (open a): " in shown and "1. llm" not in shown
    assert "Piece 1 of 2 (Headline of site A) is done. What it gave: A: Alpha" in shown
    # the answer is asked for with the whole request and the result of every piece
    assert operator.objectives[4].startswith(FIVE_SITES)
    shown = _format_history(operator.histories[4])
    assert "is done. What it gave: A: Alpha" in shown and "is done. What it gave: B: Beta News" in shown
    # the person heard the pieces first, then the first one as it ended; the last one is told by the answer
    assert len(phone.lines) == 2
    assert "in 2 pieces" in phone.lines[0] and "1. Headline of site A\n2. Headline of site B" in phone.lines[0]
    assert phone.lines[1] == "1 of 2: Headline of site A - done. A: Alpha"
    # nothing of the record is lost: every step is still in the task
    assert [entry["tool_name"] for entry in done.metadata["operator_history"]] == ["llm", CHECK_ENTRY_PIECE, "llm", CHECK_ENTRY_PIECE]


@pytest.mark.asyncio
async def test_a_piece_that_cannot_be_done_is_tried_in_other_ways_then_written_down_and_the_rest_is_still_delivered(tmp_path):
    repos, audit = make_repos(tmp_path)
    phone = _Phone()
    operator = _Seen([_blocked() for _ in range(4)] + [_done("B: Beta News"), _done("Site B says Beta News. I could not read site A.")], _Provider(TWO))
    done = await _until_it_ends(_worker(repos, audit, operator, notification_sink=phone), _five_sites(repos))

    assert done.status == TaskStatus.COMPLETED and "could not read site A" in done.metadata["synthesized_answer"]
    first, second = work_order.pieces_of(done.metadata)
    assert (first["state"], second["state"]) == ("stuck", "done") and "there is no tool for it" in first["result"]
    ways = [entry["hint_id"] for entry in done.metadata["operator_history"] if entry["tool_name"] == CHECK_ENTRY_APPROACH]
    assert ways[0] == "write_code" and len(set(ways)) == 3  # when no tool does it, it writes one; never the same way twice
    assert "I could not do this one, I go on with the rest" in phone.lines[1]
    assert "1. Headline of site A: NOT done" in operator.objectives[4]  # the next piece knows that this one is missing


@pytest.mark.asyncio
async def test_when_no_piece_could_be_done_the_task_says_so_for_each(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_blocked("no network") for _ in range(8)], _Provider(TWO))
    ended = await _until_it_ends(_worker(repos, audit, operator), _five_sites(repos))
    assert ended.status == TaskStatus.BLOCKED
    assert "Not done: Headline of site A" in ended.metadata["last_worker_error"] and "Not done: Headline of site B" in ended.metadata["last_worker_error"]


@pytest.mark.asyncio
async def test_pieces_that_are_done_are_delivered_even_when_the_answer_cannot_be_put_into_words(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_done("A: Alpha"), _done("B: Beta News"), _blocked("I am confused")], _Provider(TWO))
    ended = await _until_it_ends(_worker(repos, audit, operator), _five_sites(repos))
    assert ended.status == TaskStatus.COMPLETED
    assert ended.metadata["synthesized_answer"] == "Done: Headline of site A. A: Alpha\nDone: Headline of site B. B: Beta News"


@pytest.mark.asyncio
async def test_the_step_budget_is_each_pieces_own(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([
        *[_call(f"a{n}") for n in range(4)], _done("A: Alpha"), *[_call(f"b{n}") for n in range(4)], _done("B: Beta News"), _done("Alpha is shorter."),
    ], _Provider(TWO))
    done = await _until_it_ends(_worker(repos, audit, operator, operator_max_steps=5), _five_sites(repos))
    assert done.status == TaskStatus.COMPLETED and not any(operator.finish_only_calls)


@pytest.mark.asyncio
async def test_what_the_person_adds_during_one_piece_is_still_in_view_in_the_next(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_call("open a"), _done("A: Alpha"), _call("open b"), _done("B: Beta"), _done("Alpha.")], _Provider(TWO))
    worker = _worker(repos, audit, operator)
    task = await worker.process_task(_five_sites(repos).id)
    attach_note(repos, audit, task, text="in capital letters please", actor="user")
    await _until_it_ends(worker, task)
    for history in operator.histories[1:]:
        assert any(entry.get("output_summary") == "in capital letters please" for entry in history)


@pytest.mark.asyncio
async def test_a_worker_that_starts_again_goes_on_with_the_piece_it_was_on(tmp_path):
    repos, audit = make_repos(tmp_path)
    before = _Seen([_done("A: Alpha"), _call("open b")], _Provider(TWO))
    task = _five_sites(repos)
    worker = _worker(repos, audit, before)
    await worker.process_task(task.id)
    await worker.process_task(task.id)
    after = _Seen([_done("B: Beta News"), _done("Alpha is shorter.")], _Provider("never asked"))
    done = await _until_it_ends(_worker(repos, audit, after), task)
    assert done.status == TaskStatus.COMPLETED and after.provider.calls == []
    assert after.objectives[0].startswith("Fetch https://b.example.org") and "What it gave: A: Alpha" in _format_history(after.histories[0])


@pytest.mark.asyncio
async def test_a_request_the_model_does_not_split_runs_as_it_always_did(tmp_path):
    repos, audit = make_repos(tmp_path)
    provider, phone = _Provider('{"pieces": []}'), _Phone()
    operator = _Seen([_done("Done in one go.")], provider)
    done = await _worker(repos, audit, operator, notification_sink=phone).process_task(_five_sites(repos).id)
    assert done.status == TaskStatus.COMPLETED and work_order.pieces_of(done.metadata) == [] and phone.lines == []
    assert len(provider.calls) == 1 and operator.objectives == [FIVE_SITES]


@pytest.mark.asyncio
async def test_pieces_are_off_unless_switched_on_and_never_drafted_mid_task(tmp_path):
    repos, audit = make_repos(tmp_path)
    provider = _Provider(TWO)
    done = await _worker(repos, audit, _Seen([_done("ok")], provider), plan=False).process_task(_five_sites(repos).id)
    assert provider.calls == [] and work_order.KEY not in done.metadata

    midway = _five_sites(repos, operator_loop=True, operator_history=[{"tool_name": "llm", "input": {}, "status": "succeeded"}])
    repos.tasks.update_metadata(midway.id, midway.metadata, TaskStatus.RUNNING)
    await _worker(repos, audit, _Seen([_done("ok")], provider)).process_task(midway.id)
    assert provider.calls == []


# --- one gate before a task ends without its result ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_task_that_says_it_is_blocked_is_told_to_write_a_program_first_and_can_still_finish(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_blocked("no tool reads this kind of file"), _call("the program", "code.interpreter"), _done("It holds 12 entries.")], _Provider())
    done = await _until_it_ends(_worker(repos, audit, operator), repos.tasks.create("How many entries are in the ledger?"))
    assert done.status == TaskStatus.COMPLETED and "last_worker_error" not in done.metadata
    note = operator.histories[1][-1]
    assert note["tool_name"] == CHECK_ENTRY_APPROACH and note["hint_id"] == "write_code"
    assert "no tool reads this kind of file" in note["error"] and "what was asked still stands" in note["error"]


@pytest.mark.asyncio
async def test_after_every_way_the_task_ends_and_says_why(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_blocked("still no way") for _ in range(9)], _Provider())
    ended = await _until_it_ends(_worker(repos, audit, operator), repos.tasks.create("Open the safe"))
    assert ended.status == TaskStatus.BLOCKED and "still no way" in ended.metadata["last_worker_error"]
    assert operator.calls == 4  # the first way and three others


@pytest.mark.asyncio
async def test_each_way_has_its_own_steps_and_its_own_chance_to_answer(tmp_path):
    repos, audit = make_repos(tmp_path)
    # Two steps are allowed. Used up, one last step may only answer; it calls a tool instead, and the task goes on in another way with two new steps.
    operator = _Seen([_call("1"), _call("2"), _call("again"), _call("3", "code.interpreter"), _done("Found it: 7.")], _Provider())
    done = await _until_it_ends(_worker(repos, audit, operator, operator_max_steps=2), repos.tasks.create("Find the number"))
    assert done.status == TaskStatus.COMPLETED and operator.finish_only_calls == [False, False, True, False, False]


@pytest.mark.asyncio
async def test_an_answer_that_says_it_was_not_done_is_a_way_of_giving_up_while_a_way_is_left(tmp_path):
    repos, audit = make_repos(tmp_path)
    provider = _Provider(declines=lambda reply: "could not" in reply)
    operator = _Seen([_done("I could not open the archive."), _call("a program", "code.interpreter"), _done("The archive holds 3 letters.")], provider)
    done = await _until_it_ends(_worker(repos, audit, operator), repos.tasks.create("What is in the archive?"))
    assert done.metadata["synthesized_answer"] == "The archive holds 3 letters."
    assert "I could not open the archive." in operator.histories[1][-1]["error"]


@pytest.mark.asyncio
async def test_an_answer_that_keeps_saying_it_cannot_be_done_is_delivered_when_every_way_was_tried(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_done("I cannot place a phone call.") for _ in range(6)], _Provider(declines=lambda reply: True))
    done = await _until_it_ends(_worker(repos, audit, operator), repos.tasks.create("Call the bakery"))
    assert done.status == TaskStatus.COMPLETED and done.metadata["synthesized_answer"] == "I cannot place a phone call." and operator.calls == 4


@pytest.mark.asyncio
async def test_work_that_went_well_is_not_asked_whether_it_gave_up(tmp_path):
    repos, audit = make_repos(tmp_path)
    provider = _Provider(declines=lambda reply: True)
    done = await _until_it_ends(_worker(repos, audit, _Seen([_call("x"), _done("It is 12.")], provider)), repos.tasks.create("How many?"))
    assert done.status == TaskStatus.COMPLETED and provider.asked == []


@pytest.mark.asyncio
async def test_a_no_is_not_worked_around(tmp_path):
    repos, audit = make_repos(tmp_path)
    denied = {"tool_name": "llm", "input": {"operation": "x"}, "status": "denied", "error": "scope_not_allowed"}
    task = repos.tasks.create("Read the private folder", metadata={"operator_loop": True, "operator_history": [denied, denied]})
    repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.RUNNING)
    worker = _worker(repos, audit, _Seen([_blocked("the settings do not allow it")], _Provider()))
    ended = await _until_it_ends(worker, task)
    assert ended.status == TaskStatus.BLOCKED and not [e for e in ended.metadata["operator_history"] if e["tool_name"] == CHECK_ENTRY_APPROACH]
    for reason in ("approval_not_granted", "hosted_model_declined"):
        fresh = repos.tasks.create("Send it")
        assert worker._transition_operator(fresh, {"operator_history": []}, TaskStatus.BLOCKED, reason).status == TaskStatus.BLOCKED


# --- each piece is judged by itself, against what is really there -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_piece_is_checked_against_its_own_objective_and_the_files_as_they_are_now(tmp_path):
    repos, audit = make_repos(tmp_path)
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "table.csv").write_text("name,amount\n", encoding="utf-8")
    request = f"Write what the notes in {folder} say into {folder}/table.csv with the columns name and amount, then tell me the total of the amounts, and be careful with the numbers please."
    provider = _Provider(_reply(("Write the table", f"Write the notes in {folder} into table.csv with the columns name and amount."), ("Add it up", "Add up the amounts.")))
    step = OperatorDecision(action=OperatorAction.CALL_TOOL, tool_name="code.interpreter", tool_input={"operation": "run_python", "code": "x"}, risk_level=RiskLevel.LOW)
    operator = _Seen([step, step.model_copy(update={"tool_input": {"operation": "run_python", "code": "y"}}), _done("I wrote the table."), _blocked()], provider)
    auditor = QueueAuditor([AuditResult(sufficient=False, reason="the table has no rows")])
    worker = _worker(repos, audit, operator, auditor=auditor)
    worker.executor.adapters["filesystem.manage"] = FilesystemManageAdapter([str(tmp_path)])  # which folders may be looked at is the file tool's to say
    task = repos.tasks.create(request, metadata={"original_message_text": request})
    for _ in range(3):
        task = await worker.process_task(task.id)
    objective, evidence = auditor.calls[0]
    assert objective.startswith("Write the notes in") and "total" not in objective
    assert "read again after the work" in evidence and "0 rows under the header" in evidence
    assert "the table has no rows" in task.metadata["operator_history"][-1]["error"] and task.status == TaskStatus.RUNNING


# --- the person sees where it stands ---------------------------------------------------------------------------


def _standing(states, **metadata):
    pieces = [{"title": f"Headline of site {name}", "objective": "x", "state": state, "result": ""} for name, state in zip("ABC", states)]
    return TaskRecord(objective="x", status=TaskStatus.RUNNING, metadata={"work": {"pieces": pieces, "told": 1}, **metadata})


def test_the_progress_line_says_how_many_pieces_are_done_and_which_one_is_being_worked_on():
    assert progress_text(_standing(["done", "waiting"])) == "Working on it: 1 of 2 done, now on 2: Headline of site B\u2026"
    assert progress_text(_standing(["done", "done"])) == "Working on it: 2 of 2 done, writing the answer\u2026"
    assert progress_text(_standing(["waiting", "waiting"], progress_waiting_seconds=45)).endswith("(still going, 45 s on this step)")


def test_how_far_are_you_is_answered_from_the_record(tmp_path):
    repos, _audit = make_repos(tmp_path)
    task = _standing(["done", "stuck", "waiting"], source_chat_id="42", operator_history=[{"tool_name": "llm", "input": {}, "status": "succeeded"}])
    created = repos.tasks.create("Compare the sites", metadata=task.metadata)
    repos.tasks.update_metadata(created.id, task.metadata, TaskStatus.RUNNING)
    said = status_reply(repos, conversation_id=None, chat_id="42")
    assert "1 of 3 done, now on 3: Headline of site C" in said


def test_a_piece_that_ends_while_nothing_was_told_is_told_with_the_next_one():
    metadata = _standing(["done", "stuck", "waiting"]).metadata
    text, kept = work_order.news(metadata)
    assert text.splitlines()[0].startswith("1 of 3: Headline of site A - done.") and text.splitlines()[1].startswith("2 of 3: Headline of site B - I could not")
    assert kept["told"] == 3 and work_order.news({"work": kept}) is None


@pytest.mark.asyncio
async def test_while_a_tick_runs_long_the_progress_line_is_sent_again_with_the_time(tmp_path):
    import asyncio

    repos, audit = make_repos(tmp_path)

    class _Slow(QueueOperator):
        provider = None

        async def decide(self, *args, **kwargs):
            await asyncio.sleep(0.35)
            return await super().decide(*args, **kwargs)

    sent = []

    class _Sink:
        async def notify(self, task):
            sent.append(dict(task.metadata))

    operator = _Slow([OperatorDecision(action=OperatorAction.DONE, final_answer="ok")])
    worker = _worker(repos, audit, operator, plan=False)
    worker.heartbeat_seconds = 0.1
    worker.notification_sink = _Sink()
    task = repos.tasks.create("Find a thing")
    await worker.process_task(task.id)
    waits = [m["progress_waiting_seconds"] for m in sent if "progress_waiting_seconds" in m]
    assert waits and all(isinstance(w, int) for w in waits)


def test_the_planner_knows_the_date_and_is_told_to_work_backwards_from_a_dated_goal() -> None:
    from datetime import date

    from agent_control.plans.planner import SYSTEM_PROMPT, user_prompt

    prompt = user_prompt("Move apartment on December 20", "", "", may_ask=False, today=date(2026, 11, 14))
    assert prompt.startswith("Today is Saturday, November 14, 2026.\n\nGoal: Move apartment on December 20")
    assert "work backwards from it" in SYSTEM_PROMPT and "YYYY-MM-DD" in SYSTEM_PROMPT and "Do not put the day in the title" in SYSTEM_PROMPT
    assert "Do not invent chores on the computer" in SYSTEM_PROMPT  # a move is boxes and utilities, not folders and spreadsheets


def test_the_day_is_required_in_the_schema_the_model_is_held_to_but_a_draft_without_one_is_still_accepted() -> None:
    """Live 11/14: the same goal gave a day on 1 step of 9 and, drafted again, on all of them. Required, 6 of 6 drafts had a day on every step."""
    from agent_control.plans.planner import PlanDraft, StepDraft

    assert "due" in PlanDraft.model_json_schema()["$defs"]["StepDraft"]["required"]
    assert "choice_only" in PlanDraft.model_json_schema()["$defs"]["StepDraft"]["required"]
    assert StepDraft(title="a step").due == "" and PlanDraft(steps=[StepDraft(title="a step")]).steps[0].due == ""


def test_finding_things_out_is_told_to_be_the_assistants_step_and_needs_is_not_for_tool_names() -> None:
    from agent_control.plans.planner import SYSTEM_PROMPT

    assert "Finding things out is the assistant's step (ybm)" in SYSTEM_PROMPT and "never the name of a tool" in SYSTEM_PROMPT


def test_the_next_piece_sees_the_files_that_the_ones_before_it_made(tmp_path):
    """Live 12/22: the first piece had read and sorted twelve receipts and made the table; the second was only told so in a sentence and began all over, with a worse table."""
    rows = tmp_path / "rows.csv"
    rows.write_text("file,date,total\nC:\\r\\a.txt,2026-06-23,39.65\n", encoding="utf-8")
    metadata = {"work": work_order.begun([work_order.Piece("Sort", "Sort the receipts"), work_order.Piece("Table", "Make summary.csv")])}
    task = TaskRecord(objective="Sort the receipts and make summary.csv", metadata={**metadata, "tables": [str(rows)]})
    assert str(rows) not in work_order.view(task)  # the first piece is told nothing about files before it
    done = task.model_copy(update={"metadata": work_order.end_piece(task.metadata, work_order.DONE, "Sorted 12 receipts.")})
    asked = work_order.view(done)
    assert "What it gave: Sorted 12 receipts." in _format_history(done.metadata["operator_history"]) and f"{rows}: 1 rows under the header" in asked and "39.65" in asked


def test_what_only_reads_or_works_something_out_is_part_of_the_piece_that_uses_it():
    """Live 12/22: the 9B split "read the letters and make a list" into reading and writing; the second piece had one line of what the first one read, and the list was invented."""
    def drafted(*pieces: tuple[str, str]) -> list[tuple[str, str]]:
        rows = [{"title": title, "objective": f"{title}.", "leaves": leaves} for title, leaves in pieces]
        return [(piece.title, piece.objective) for piece in work_order.parse_pieces(json.dumps({"pieces": rows}))]

    assert drafted(("Read the letters", ""), ("Write guests.csv", "guests.csv"), ("Count the guests", "")) == []  # one thing, done as one
    assert drafted(("Read the page", ""), ("Look for the file", "")) == []
    assert drafted(("Read the receipts", ""), ("Write the table", "C:/a/summary.csv"), ("Check the sums", ""), ("Sort the photos", "C:/a/photos")) == [
        ("Write the table", "Read the receipts. Write the table. Check the sums."), ("Sort the photos", "Sort the photos."),
    ]
    assert drafted(("Make the form", "C:/app/index.html"), ("Add the export", "index.html")) == []  # both are the same file


def test_what_a_piece_gave_is_told_in_whole_sentences_and_with_places_a_person_knows(tmp_path) -> None:
    folder = tmp_path / "receipts"
    folder.mkdir()
    said = work_order._in_short(f"The 12 receipts are sorted into three folders in {folder}. " + "Each one has a date, a shop and a total, and all of them were read. " * 6)

    assert str(folder) not in said and "receipts" in said
    assert len(said) <= 300 and said.endswith("were read.")
    assert work_order._in_short("word " * 100).endswith("word...")


# --- a no holds, for what it was said to, and for nothing else ------------------------------------------------------------------------------


def _asking_worker(repos, audit, operator, phone=None):
    """A worker whose tool "send" needs a yes; code can be written and run without one."""
    settings = AppSettings(_env_file=None, capabilities={
        Capability.LLM_GENERATE: CapabilityPolicy(enabled=True, requires_approval=False, max_risk_level=RiskLevel.HIGH),
        Capability.TERMINAL_RUN: CapabilityPolicy(enabled=True, requires_approval=True, max_risk_level=RiskLevel.HIGH),
    })
    of = {"llm": Capability.LLM_GENERATE, "send": Capability.TERMINAL_RUN, "off": Capability.FILESYSTEM_WRITE, "filesystem.manage": Capability.LLM_GENERATE, "code.interpreter": Capability.LLM_GENERATE}
    definitions = {name: ToolDefinition(name=name, capability=capability, enabled=True, description="t") for name, capability in of.items()}
    executor = ToolExecutor(
        PolicyEngine(settings, audit), repos, audit, adapters={name: StaticToolAdapter({"answer": f"{name} worked"}) for name in of}, tool_definitions=definitions,
    )
    return TaskWorker(repos, audit, executor=executor, operator=operator, plan_parts=True, notification_sink=phone)


def _ways(task):
    return [entry["hint_id"] for entry in task.metadata["operator_history"] if entry["tool_name"] == CHECK_ENTRY_APPROACH]


THREE = _reply(("Write the report", "Write the report."), ("Mail the report", "Send the report to Ann."), ("Sort the photos", "Sort the photos by year."))


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED])
async def test_a_no_to_one_piece_ends_that_piece_only_and_the_others_are_still_done(tmp_path, answer):
    repos, audit = make_repos(tmp_path)
    phone = _Phone()
    operator = _Seen([
        _call("write"), _done("The report is written."), _call("mail", "send"),
        _call("sort"), _done("The photos are sorted."), _done("The report is written and the photos are sorted. I did not mail the report."),
    ], _Provider(THREE))
    worker = _asking_worker(repos, audit, operator, phone)
    task = await _until_it_ends(worker, _five_sites(repos))
    assert task.status == TaskStatus.AWAITING_APPROVAL
    repos.approvals.set_status(repos.approvals.list_pending()[0].id, answer)
    done = await _until_it_ends(worker, task)

    assert done.status == TaskStatus.COMPLETED and "photos are sorted" in done.metadata["synthesized_answer"]
    assert [piece["state"] for piece in work_order.pieces_of(done.metadata)] == ["done", "stuck", "done"]
    result = work_order.pieces_of(done.metadata)[1]["result"]
    assert result.startswith("You said no to this step" if answer == ApprovalStatus.REJECTED else "There was no yes in time")
    assert _ways(done) == [] and "operator_pending_call" not in done.metadata
    assert result in phone.lines[-1]  # told when it happens, not at the end


@pytest.mark.asyncio
async def test_a_no_to_several_calls_at_once_is_not_done_by_a_program_instead(tmp_path):
    repos, audit = make_repos(tmp_path)
    calls = [ParallelToolCall(tool_name="send", tool_input={"to": name}, risk_level=RiskLevel.LOW) for name in ("ann", "bob")]
    operator = _Seen([OperatorDecision(action=OperatorAction.CALL_TOOLS_PARALLEL, parallel_calls=calls), _done("I did not send them.")], _Provider(declines=lambda reply: True))
    worker = _asking_worker(repos, audit, operator)
    task = await _until_it_ends(worker, repos.tasks.create("Mail Ann and Bob"))
    batch = next(approval for approval in repos.approvals.list_pending() if approval.action_payload.get("batch"))
    repos.approvals.decide_pending(batch.id, ApprovalStatus.REJECTED)
    done = await _until_it_ends(worker, task)
    assert done.status == TaskStatus.COMPLETED and done.metadata["synthesized_answer"] == "I did not send them." and _ways(done) == []
    assert "the person said no" in operator.histories[1][-1]["error"]


@pytest.mark.asyncio
async def test_one_refusal_by_the_settings_is_a_no_until_something_else_works(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([_call("x", "off"), _done("Your settings do not allow writing there.")], _Provider(declines=lambda reply: True))
    done = await _until_it_ends(_asking_worker(repos, audit, operator), repos.tasks.create("Write a.txt in C:/private"))
    assert done.status == TaskStatus.COMPLETED and _ways(done) == []

    # A wrong guess that was refused, then a step that worked: what fails after that is tried in another way.
    operator = _Seen([_call("x", "off"), _call("the right place"), _blocked("I cannot read the picture"), _done("It says 7.")], _Provider())
    done = await _until_it_ends(_asking_worker(repos, audit, operator), repos.tasks.create("What does the picture say?"))
    assert done.status == TaskStatus.COMPLETED and _ways(done) == ["write_code"]


@pytest.mark.asyncio
async def test_deleting_is_not_done_by_a_program_after_it_was_refused(tmp_path):
    repos, audit = make_repos(tmp_path)
    move = {"operation": "apply_manifest", "root": str(tmp_path), "manifest": [{"operation": "move", "source": "a.txt", "destination": "trash/a.txt"}]}
    request = f"Delete the file a.txt in {tmp_path}"
    operator = _Seen([
        OperatorDecision(action=OperatorAction.CALL_TOOL, tool_name="filesystem.manage", tool_input=move, risk_level=RiskLevel.LOW),
        _done("I cannot delete files. I can move them to a folder you name."),
    ], _Provider(declines=lambda reply: True))
    done = await _until_it_ends(_asking_worker(repos, audit, operator), repos.tasks.create(request, metadata={"original_message_text": request}))
    assert done.status == TaskStatus.COMPLETED and done.metadata["synthesized_answer"].startswith("I cannot delete files") and _ways(done) == []


@pytest.mark.asyncio
async def test_a_no_said_before_the_person_answered_a_question_does_not_outlive_the_answer(tmp_path):
    repos, audit = make_repos(tmp_path)
    refused = {"tool_name": "send", "input": {}, "status": "denied", "refused_by": "person", "error": "Not run"}
    task = repos.tasks.create("Mail it", metadata={"operator_history": [refused], "clarification_answer": "yes, by the web page", "operator_history_offset_after_clarification": 1})
    worker = _asking_worker(repos, audit, _Seen([], _Provider()))
    assert worker._somebody_said_no(task, [refused]) is False and worker._somebody_said_no(task, [refused, refused]) is True


# --- questions, limits and long requests ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_piece_has_its_own_two_questions(tmp_path):
    repos, audit = make_repos(tmp_path)
    ask = lambda question: OperatorDecision(action=OperatorAction.ASK_USER, question=question)  # noqa: E731
    operator = _Seen([
        ask("Which report?"), _call("a"), _done("Written."), ask("Which Ann?"), _call("b"), _done("Mailed."), ask("Which photo folder?"), _call("c"), _done("Sorted."), _done("All three are done."),
    ], _Provider(_reply(("Write the report", "Write the report."), ("Find Ann", "Find the desk of Ann."), ("Sort the photos", "Sort the photos by year."))))
    worker = _worker(repos, audit, operator)
    task = _five_sites(repos, autonomy_level=1)
    asked = 0
    for _ in range(12):
        task = await _until_it_ends(worker, task)
        if task.status != TaskStatus.CLARIFYING:
            break
        asked += 1
        resume_clarifying_task(repos, audit, task, text="the first one", actor="u", message_id=str(asked), received_at=utc_now())
        task = repos.tasks.get(task.id)
    assert asked == 3 and task.status == TaskStatus.COMPLETED and task.metadata["synthesized_answer"] == "All three are done."


@pytest.mark.asyncio
async def test_a_third_question_about_one_thing_is_another_way_and_never_a_failed_task(tmp_path):
    repos, audit = make_repos(tmp_path)
    operator = _Seen([OperatorDecision(action=OperatorAction.ASK_USER, question="And which color?"), _done("I took blue.")], _Provider())
    task = repos.tasks.create("Paint it", metadata={"clarify_count": 2, "autonomy_level": 1})
    done = await _until_it_ends(_worker(repos, audit, operator), task)
    assert done.status == TaskStatus.COMPLETED and "And which color?" in operator.histories[1][-1]["error"]


def test_what_the_person_answered_is_in_view_however_long_the_request_is():
    objective = f"{'Do it with care. ' * 200}\n[Question to the user: Which folder?]\n[User clarification: ZEBRA-42]"
    task = _standing(["waiting", "waiting"], clarification_answers=[{"question": "Which folder?", "answer": "ZEBRA-42"}]).model_copy(update={"objective": objective})
    shown = work_order.view(task)
    assert "Which folder?: ZEBRA-42" in shown and len(shown) < 2000


def test_pieces_past_the_last_there_is_room_for_are_part_of_the_last_and_nothing_is_dropped():
    pieces = parse_pieces(json.dumps({"pieces": [{"title": f"Job {n}", "objective": f"Do job number {n}.", "leaves": f"f{n}.txt"} for n in range(1, 12)]}))
    assert len(pieces) == work_order.PIECES_MAX and pieces[-1].title == "Job 8 and more"
    assert all(f"Do job number {n}." in pieces[-1].objective for n in range(8, 12))


@pytest.mark.asyncio
async def test_a_request_too_long_to_be_shown_whole_is_one_piece():
    provider = _Provider(TWO)
    assert await draft(provider, FIVE_SITES + " x" * work_order.REQUEST_CHARS) == [] and provider.calls == []
    assert len(await draft(provider, FIVE_SITES + " y" * 3000 + " and the end")) == 2 and provider.calls[0][1].endswith("and the end")


@pytest.mark.asyncio
async def test_pieces_are_asked_for_again_when_the_model_was_away(tmp_path):
    repos, audit = make_repos(tmp_path)
    provider = _Provider(TWO, error=RuntimeError("model down"))
    worker = _worker(repos, audit, _Seen([_done("A: Alpha")], provider))
    task = _five_sites(repos)
    assert work_order.KEY not in (await worker._work_step(task, [])).metadata
    provider.error = None
    assert len(work_order.pieces_of((await worker._work_step(task, [])).metadata)) == 2


@pytest.mark.asyncio
async def test_a_request_whose_pieces_all_fail_ends_after_a_bounded_number_of_ways(tmp_path):
    repos, audit = make_repos(tmp_path)
    eight = _reply(*[(f"Piece {n}", f"Do thing number {n} of the eight.") for n in range(8)])
    operator = _Seen([_blocked(f"no way {n}") for n in range(60)], _Provider(eight))
    ended = await _until_it_ends(_worker(repos, audit, operator), _five_sites(repos))
    assert ended.status == TaskStatus.BLOCKED and len(_ways(ended)) == retry.MAX_CHANGES + 8
    assert ended.metadata["last_worker_error"].count("Not done:") == 8
