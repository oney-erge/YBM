"""Away mode (orchestration/away.py): what it lets through without asking, what still asks, when it ends, and the two commands."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_control.config import AppSettings, CapabilityPolicy, TelegramConfig
from agent_control.jobs.awake import ES_CONTINUOUS, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED, KeepAwake
from agent_control.orchestration import away
from agent_control.orchestration.autonomy import AUTONOMOUS, autonomy_of, grants_itself
from agent_control.orchestration.executor import StaticToolAdapter, ToolExecutor
from agent_control.policy import PolicyEngine
from agent_control.schemas import Capability, RiskLevel, ToolCallRequest, ToolResultStatus, utc_now
from helpers import make_repos
from test_telegram import _service

CHAT = "100"


def _call(task_id: str, **input_) -> ToolCallRequest:
    return ToolCallRequest(
        task_id=task_id, tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
        input={"operation": "run_goal", **input_},
    )


def _executor(repos, audit, groups: list[str]) -> ToolExecutor:
    settings = AppSettings()
    settings.capabilities[Capability.DESKTOP_CONTROL] = CapabilityPolicy(enabled=True, requires_approval=True, max_risk_level=RiskLevel.CRITICAL)
    return ToolExecutor(PolicyEngine(settings, audit), repos, audit, adapters={"computer.use": StaticToolAdapter()}, away_groups=lambda: groups)


@pytest.mark.asyncio
async def test_away_mode_skips_asking_only_in_the_chosen_groups_and_never_for_money(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("open the app", metadata={"source_chat_id": CHAT})

    async def status(groups: list[str], **input_) -> ToolResultStatus:
        return (await _executor(repos, audit, groups).execute(_call(task.id, **input_))).status

    assert await status(["desktop_control"], objective="open Notepad") == ToolResultStatus.NEEDS_APPROVAL  # not away
    away.start(CHAT, 1)
    assert await status(["desktop_control"], objective="open Notepad") == ToolResultStatus.SUCCEEDED
    assert await status(["filesystem"], objective="open Notepad") == ToolResultStatus.NEEDS_APPROVAL  # that group was not chosen
    assert await status(["desktop_control"], objective="press Buy now and pay") == ToolResultStatus.NEEDS_APPROVAL
    away.stop(CHAT)
    assert await status(["desktop_control"], objective="open Notepad") == ToolResultStatus.NEEDS_APPROVAL
    [record] = [event for event in repos.audit.list_for_task(task.id) if event.actor == "away"]
    assert record.payload["source"] == "away_mode" and record.payload["capability"] == "desktop.control"


@pytest.mark.asyncio
async def test_away_mode_ends_when_the_time_is_up_or_the_person_is_back_and_holds_the_computer_awake(tmp_path) -> None:
    path, said, flags = tmp_path / "away.json", [], []
    started = utc_now()
    clock = {"now": started, "idle": 1.0, "own": None}

    async def say(chat: str, words: str) -> None:
        said.append((chat, words))

    keeper = away.AwayKeeper(
        say, path=path, awake=KeepAwake(flags.append, name="away", display=True),
        idle=lambda: clock["idle"], own_input=lambda: clock["own"], now=lambda: clock["now"],
    )
    away.start(CHAT, 2, path=path, now=started)
    await keeper.tick()  # input just after /away is the person finishing up
    assert flags == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED] and said == []
    clock.update(now=started + timedelta(minutes=10), own=1.0)
    await keeper.tick()  # that input was the assistant's own click
    assert away.current(CHAT, path=path, now=clock["now"]) and said == []
    clock.update(own=600.0)
    await keeper.tick()
    assert away.current(CHAT, path=path, now=clock["now"]) is None and "You are back" in said[0][1]
    assert flags[-1] == ES_CONTINUOUS

    away.start(CHAT, 1, path=path, now=started)
    clock.update(now=started + timedelta(hours=2), idle=5000.0)
    await keeper.tick()
    assert "time you gave is up" in said[-1][1]


def test_the_two_holders_of_the_computer_do_not_let_go_of_each_other() -> None:
    calls: list[int] = []
    setter = calls.append  # one setter object, as in the program, where both use the system call
    jobs, away_hold = KeepAwake(setter), KeepAwake(setter, name="away", display=True)
    jobs.want(True)
    away_hold.want(True)
    jobs.want(False)
    assert calls[-1] == ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    away_hold.want(False)
    assert calls[-1] == ES_CONTINUOUS


def test_slash_away_and_slash_back(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    service, _ = _service(tmp_path, TelegramConfig(enabled=True, allowed_user_ids=[42], allowed_chat_ids=[100]))

    numbers = iter(range(1, 20))

    def send(text: str) -> str:
        return service.handle_update({"message": {"message_id": next(numbers), "from": {"id": 42}, "chat": {"id": 100}, "text": text}}).outbound_message.text

    reply = send("/away 3")
    assert reply.startswith("Away mode until ") and "never spend money" in reply and "Live pictures are off" in reply
    assert away.current(CHAT) is not None
    assert send("/back").startswith("Away mode is off")
    assert away.current(CHAT) is None and send("/back") == "Away mode was not on."
    assert send("/away soon") == "Say how many hours, for example /away 6."


def test_away_stops_questions_and_approves_nothing_outside_the_chosen_groups() -> None:
    call = ToolCallRequest(task_id="t", tool_name="filesystem", capability=Capability.FILESYSTEM_WRITE, risk_level=RiskLevel.HIGH, input={"operation": "write"})
    away_now = {"initiative_level": 2, "away": True}
    assert autonomy_of(away_now) == AUTONOMOUS
    assert not grants_itself(away_now, call)
    assert autonomy_of({**away_now, "away": False}) == 2  # after /back the task asks again
    assert grants_itself({"initiative_level": 3, "away": False}, call)


@pytest.mark.asyncio
async def test_a_question_asked_while_away_stays_open_but_a_purchase_does_not(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("open the app", metadata={"source_chat_id": CHAT})
    until = away.start(CHAT, 6).until

    async def asked(**input_):
        result = await _executor(repos, audit, []).execute(_call(task.id, **input_))
        return repos.approvals.get(result.output["approval_id"])

    assert (await asked(objective="open Notepad")).expires_at == until
    assert (await asked(objective="press Buy now and pay")).expires_at < until - timedelta(hours=5)


@pytest.mark.asyncio
async def test_a_question_waits_a_day_and_one_about_the_screen_or_a_purchase_a_quarter_of_an_hour(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("tidy up", metadata={"source_chat_id": CHAT})
    executor = _executor(repos, audit, [])
    executor.policy.settings.capabilities[Capability.TERMINAL_RUN] = CapabilityPolicy(enabled=True, requires_approval=True, max_risk_level=RiskLevel.CRITICAL)

    async def open_for(call: ToolCallRequest) -> timedelta:
        result = await executor.execute(call)
        return repos.approvals.get(result.output["approval_id"]).expires_at - utc_now()

    code = _call(task.id).model_copy(update={"capability": Capability.TERMINAL_RUN, "input": {"operation": "run_python", "script": "print(1)"}})
    assert timedelta(hours=23) < await open_for(code) <= timedelta(days=1)
    assert await open_for(_call(task.id, objective="open Notepad")) <= timedelta(minutes=15)
    assert await open_for(_call(task.id, objective="press Buy now and pay")) <= timedelta(minutes=15)
