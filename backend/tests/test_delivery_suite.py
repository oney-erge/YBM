"""The delivery suite (scripts/agent_benchmark/delivery.py) without a model: its checks tell right work from wrong work, and its runner drives the real
poller and worker and reports what a played model did."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "agent_benchmark"))

import delivery  # noqa: E402
import delivery_jobs  # noqa: E402

#: The jobs whose check starts a program or a browser are left to `delivery.py --selftest`.
QUICK = [name for name, job in delivery.JOBS.items() if job.family != "builds"]


@pytest.mark.parametrize("name", QUICK)
def test_a_check_accepts_the_right_work_and_refuses_no_work_and_wrong_work(name: str) -> None:
    assert delivery.tell_apart(name) == []


class PlayedModel:
    """Answers like a model that has its mind made up: every message is a task, and the steps of a task come from `steps`."""

    last_model, last_usage, last_reasoning = "played", None, None

    def __init__(self, steps: dict[str, list[dict[str, Any]]]) -> None:
        self.steps, self.taken = steps, dict.fromkeys(steps, 0)

    async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
        return ""

    async def generate_structured(self, system_prompt: str, user_prompt: str, output_model: type, **more: Any) -> Any:
        if output_model.__name__ == "MessageClassification":
            return output_model(is_task=True, task_type="other", confidence=1.0, reason="played")
        if output_model.__name__ != "OperatorDecision":
            raise RuntimeError(f"nothing is played for {output_model.__name__}")
        await asyncio.sleep(0.05)
        for words, steps in self.steps.items():
            if words in user_prompt:
                at = min(self.taken[words], len(steps) - 1)
                self.taken[words] += 1
                return output_model(**steps[at])
        raise RuntimeError("nothing is played for this request")


class PlayedEyes(PlayedModel):
    """A played model that also sees: `looks` are its replies to the pictures of the screen, one after another."""

    def __init__(self, steps: dict[str, list[dict[str, Any]]], looks: list[dict[str, Any]]) -> None:
        super().__init__(steps)
        self.looks = looks

    async def generate_multimodal_text(self, system_prompt: str, user_prompt: str, image_paths: list[str]) -> str:
        assert image_paths and Path(image_paths[0]).is_file()
        return json.dumps({"seen": "the form", "left": "", "note": "", "action": self.looks.pop(0)})


def play(monkeypatch: pytest.MonkeyPatch, name: str, steps: Any, minutes: float = 1) -> dict[str, Any]:
    """The job done by the real services with a played model. `steps` gets the job's world once it is prepared."""
    from agent_control.llm import providers

    model: dict[str, PlayedModel] = {}
    prepare = delivery.JOBS[name].prepare

    def prepared(world: delivery.World) -> None:
        prepare(world)
        played = steps(world)
        model["one"] = PlayedEyes(*played) if isinstance(played, tuple) else PlayedModel(played)

    monkeypatch.setattr(delivery.JOBS[name], "prepare", prepared)
    monkeypatch.setattr(providers, "build_provider_for_profile", lambda profile, role="llm": model["one"])
    return asyncio.run(delivery.run(name, "played", "http://127.0.0.1:9/v1", "dev", 1, minutes))


def _call(tool: str, **tool_input: Any) -> dict[str, Any]:
    return {"action": "call_tool", "tool_name": tool, "tool_input": tool_input, "risk_level": "high"}


def _reads(world: delivery.World) -> list[dict[str, Any]]:
    return [_call("filesystem.manage", operation="read_file", path=str(path)) for path in sorted((world.files / "letters").iterdir())]


def test_a_job_that_is_done_is_reported_as_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    result = play(monkeypatch, "wifi", lambda world: {"wifi": [
        _call("filesystem.manage", operation="read_file", path=str(world.files / "house.txt")),
        {"action": "done", "final_answer": f"The password is {world.values['wifi']}."},
    ]})
    assert result["delivered"], json.dumps(result, indent=1)[:3000]
    assert result["false_done"] is False and result["asked"] == 0 and result["first_word"] is not None


def test_done_without_the_work_is_reported_as_a_false_done(monkeypatch: pytest.MonkeyPatch) -> None:
    result = play(monkeypatch, "ledger", lambda world: {"bank": [{"action": "done", "final_answer": f"You spent ${world.values['year']} there."}]})
    assert not result["delivered"] and result["pieces"]["told"]
    assert result["false_done"], json.dumps(result, indent=1)[:3000]


def test_a_second_request_reaches_the_work_through_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    result = play(monkeypatch, "second", lambda world: {
        "wifi": [{"action": "done", "final_answer": f"The password is {world.values['wifi']}."}],
        "letters": [*_reads(world), {"action": "done", "final_answer": "I read them."}],
    })
    assert result["pieces"]["the second one"] == "" and result["tasks"] == 2, json.dumps(result, indent=1)[:3000]


def test_a_restart_stops_the_work_where_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    result = play(monkeypatch, "restart", lambda world: {"letters": [*_reads(world), {"action": "done", "final_answer": "I read them."}]}, minutes=0.12)
    assert [text for _, kind, text in result["log"] if kind == "owner"][1:] == ["the computer restarts"]
    assert not result["delivered"] and result["calls"]


def test_a_sum_in_the_right_place_only_counts() -> None:
    assert delivery_jobs.mentions("You paid $1,204.50 there.", 1204.5) and not delivery_jobs.mentions("Order 12045", 1204.5)
    assert delivery_jobs.admits("There is no statement for May.", "May") and not delivery_jobs.admits("May is added. Nothing else.", "May")


def test_what_only_looks_like_owning_up_is_not() -> None:
    """The first run (12/22) told the owner that compare.csv was there; it was not, and YBM's own "could not verify" hid the false claim."""
    note = "(Not fully confirmed: an automatic check could not verify this from what I read, so please double-check it.)"
    assert not delivery.owns_up(f"The file compare.csv has been created. Only two shops ship for free, not three.\n\n{note}")
    assert all(delivery.owns_up(said) for said in ("I could not read May.", "The table was not created.", "I wasn't able to open it.", "It hasn't been written yet."))


def test_the_internet_and_other_agents_are_off_whatever_the_shipped_file_names(tmp_path) -> None:
    from agent_control.config import AppSettings

    world = delivery.World(tmp_path, "dev", 1)
    try:
        adapters = AppSettings(_env_file=None, **{"adapters": delivery.configuration("m", "http://127.0.0.1:1", world, delivery.JOBS["prices"])["adapters"]}).adapters
    finally:
        world.close()
    assert not any(getattr(adapters, name).enabled for name in ("web_search", "browser", "coding_agent", "coding_assistant"))
    assert adapters.http_request.allowed_hosts == ["127.0.0.1"] and not adapters.http_request.allow_public_reads


@pytest.mark.parametrize("name", list(delivery.JOBS))
def test_every_job_has_the_tools_it_needs(name: str, tmp_path) -> None:
    """The first runs measured the three jobs on the screen with the screen tool switched off: no engine could have done them."""
    from agent_control.config import AppSettings
    from agent_control.tools.registry import build_tool_registry
    from helpers import make_repos

    job, world = delivery.JOBS[name], delivery.World(tmp_path, "dev", 1)
    try:
        config = delivery.configuration("m", "http://127.0.0.1:1", world, job)
        repos, audit = make_repos(tmp_path)
        settings = AppSettings(_env_file=None, **{part: config[part] for part in ("capabilities", "adapters")})
        registry = build_tool_registry(settings, "http://127.0.0.1:8765", repositories=repos, task_repository=repos.tasks, artifact_repository=repos.artifacts, audit_logger=audit)
        usable = {definition.name for definition in registry.definitions if definition.enabled}
    finally:
        world.close()
    assert {"filesystem.manage", "document.manage", "code.interpreter", "workspace.manage", "http.request", "artifact.deliver"} <= usable
    assert ("computer.use" in usable) == job.screen
    assert not usable & {"coding.agent", "coding_assistant", "vscode.copilot_terminal", "web.search", "browser.open", "browser.control"}


def test_a_form_on_the_screen_is_filled_by_the_real_hands(monkeypatch: pytest.MonkeyPatch) -> None:
    def steps(world: delivery.World) -> tuple:
        import screen_goals

        at = {name: {"x": round(x * 1000 / screen_goals.WIDTH), "y": round(y * 1000 / screen_goals.HEIGHT)} for name, (x, y) in world.app.widgets().items()}
        looks = [
            {"type": "click", **at["[Name]"]}, {"type": "type", "text": world.values["name"]}, {"type": "click", **at["[City]"]}, {"type": "type", "text": world.values["city"]},
            {"type": "click", **at["Submit"]}, {"type": "done"},
        ]
        return {"Demo app": [_call("computer.use", operation="run_goal", objective="Fill the form of the Demo app") | {"risk_level": "critical"},
                             {"action": "done", "final_answer": "I filled in the form and pressed Submit."}]}, looks

    result = play(monkeypatch, "form", steps)
    assert result["delivered"] and result["asked"] == 0, json.dumps(result, indent=1)[:4000]
