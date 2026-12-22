"""The live page (channels/live_page.py): only a person Telegram vouches for and the owner allows sees their own tasks, and can stop one."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from urllib.parse import urlencode

from fastapi.testclient import TestClient
from PIL import Image

from agent_control.channels.live_card import run_keyboard, with_watch
from agent_control.channels.live_page import build_app, visitor
from agent_control.config import AppSettings, CapabilityPolicy
from agent_control.schemas import Capability, RiskLevel, TaskStatus
from helpers import make_repos

TOKEN = "1234:not-a-real-token"


def _signed(user: int = 100, *, token: str = TOKEN, at: float | None = None, **extra: str) -> str:
    fields = {"auth_date": str(int(time.time() if at is None else at)), "query_id": "q", "user": json.dumps({"id": user}), **extra}
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join(f"{name}={value}" for name, value in sorted(fields.items()))
    return urlencode({**fields, "hash": hmac.new(key, check.encode(), hashlib.sha256).hexdigest()})


def test_only_what_telegram_signed_for_this_bot_and_an_allowed_person_is_let_in() -> None:
    allowed, now = {"100"}, time.time()

    assert visitor(_signed(), TOKEN, allowed, now) == "100"
    assert visitor(_signed(signature="abc"), TOKEN, allowed, now) == "100"
    assert visitor(_signed(user=200), TOKEN, allowed, now) is None
    assert visitor(_signed(), TOKEN, set(), now) is None
    assert visitor(_signed(token="999:other"), TOKEN, allowed, now) is None
    assert visitor(_signed(at=now - 2 * 86400), TOKEN, allowed, now) is None
    assert visitor(_signed().replace("query_id=q", "query_id=r"), TOKEN, allowed, now) is None
    assert visitor("", TOKEN, allowed, now) is None and visitor("nonsense", TOKEN, allowed, now) is None
    assert visitor("auth_date=1&hash=%C3%A9", TOKEN, allowed, now) is None


def test_a_person_sees_their_own_tasks_without_the_private_parts_and_can_stop_one(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    mine = repos.tasks.create("Find the cheapest flight")
    other = repos.tasks.create("Somebody else's")
    repos.tasks.update_metadata(mine.id, {"source_chat_id": "100", "operator_history": [
        {"tool_name": "browser.control", "input": {"operation": "fill_form", "value": "hunter2"}, "status": "succeeded", "output_summary": "secret page"},
    ]}, TaskStatus.RUNNING)
    repos.tasks.update_metadata(other.id, {"source_chat_id": "200"}, TaskStatus.RUNNING)
    shots = tmp_path / "shots"
    shots.mkdir()
    Image.new("RGB", (2000, 1000), "white").save(shots / f"{mine.id}_1.png")
    settings = AppSettings(
        _env_file=None, channels={"telegram": {"allowed_chat_ids": [100]}},
        adapters={"computer_use": {"screenshot_dir": str(shots)}, "browser": {"screenshot_dir": str(tmp_path / "none")}},
    )
    client = TestClient(build_app(repos, audit, settings, TOKEN))
    signed = {"X-Telegram-Init-Data": _signed()}

    assert client.get("/api/state").status_code == 401
    assert client.get("/").status_code == 200 and "Find the cheapest flight" not in client.get("/").text

    state = client.get("/api/state", headers=signed)
    assert [task["objective"] for task in state.json()["tasks"]] == ["Find the cheapest flight"]
    assert state.json()["tasks"][0]["steps"] == [{"tool": "browser.control", "operation": "fill_form", "status": "succeeded"}]
    assert "hunter2" not in state.text and "secret page" not in state.text
    assert client.get(f"/api/picture?task={mine.id}", headers=signed).headers["content-type"] == "image/jpeg"

    assert client.get(f"/api/picture?task={other.id}", headers=signed).status_code == 404
    assert client.post("/api/signal", json={"task": other.id, "action": "cancel"}, headers=signed).status_code == 404
    assert client.post("/api/signal", json={"task": mine.id, "action": "cancel"}).status_code == 401
    assert client.post("/api/signal", json={"task": mine.id, "action": "cancel"}, headers=signed).status_code == 200
    assert repos.tasks.get(mine.id).status == TaskStatus.CANCELLED
    assert repos.tasks.get(other.id).status == TaskStatus.RUNNING
    assert client.get("/docs").status_code == 404 and client.get("/admin").status_code == 404


def test_the_watch_button_is_offered_in_a_private_chat_only_when_there_is_a_page() -> None:
    keyboard = run_keyboard("task_1")

    with_page = with_watch(keyboard, "https://pc.example.ts.net/", "100")
    assert with_page["inline_keyboard"][-1] == [{"text": "Watch", "web_app": {"url": "https://pc.example.ts.net/"}}]
    assert with_watch(keyboard, "", "100") == keyboard
    assert with_watch(keyboard, "https://pc.example.ts.net/", "-100123") == keyboard


class _Screen:
    def __init__(self, shots: Path) -> None:
        self.shots, self.done = shots, []

    def box(self) -> dict:
        return {"left": -1000, "top": 0, "width": 3000, "height": 1000}

    def execute_action(self, action, config) -> dict:
        self.done.append(action)
        return {"ok": True}

    def observe(self, path, *, include_ui_tree, max_ui_elements) -> dict:
        Image.new("RGB", (4, 4), "white").save(path)
        return {}


def test_a_tap_clicks_only_when_it_is_switched_on_and_the_task_waits(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    shots = tmp_path / "desktop"
    shots.mkdir()
    task = repos.tasks.create("fill the form", metadata={"source_chat_id": "100"})
    Image.new("RGB", (4, 4), "white").save(shots / f"{task.id}_1.png")
    settings = AppSettings(
        _env_file=None, channels={"telegram": {"allowed_chat_ids": [100]}},
        adapters={"computer_use": {"screenshot_dir": str(shots)}, "browser": {"screenshot_dir": str(tmp_path / "none")}},
    )
    settings.capabilities[Capability.DESKTOP_CONTROL] = CapabilityPolicy(enabled=True, max_risk_level=RiskLevel.CRITICAL)
    screen = _Screen(shots)

    def client() -> TestClient:
        return TestClient(build_app(repos, audit, settings, TOKEN, screen=screen, settle_seconds=0))

    headers, tap = {"X-Telegram-Init-Data": _signed()}, {"task": task.id, "x": 0.5, "y": 1.0}
    repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.PAUSED)
    assert client().post("/api/tap", json=tap, headers=headers).status_code == 409  # not switched on
    settings.channels.telegram.live_page_control = True
    assert client().get("/api/state", headers=headers).json()["tasks"][0]["control"] is True
    old = {"X-Telegram-Init-Data": _signed(at=time.time() - 7200)}
    assert client().post("/api/tap", json=tap, headers=old).status_code == 401  # open long enough to look, not to click
    assert client().post("/api/tap", json=tap, headers={"X-Telegram-Init-Data": _signed(user=200)}).status_code == 401
    assert client().post("/api/tap", json=tap, headers=headers).status_code == 200
    assert client().post("/api/type", json={"task": task.id, "text": "hunter2", "enter": True}, headers=headers).status_code == 200
    assert screen.done == [{"type": "click", "x": 500, "y": 999}, {"type": "type", "text": "hunter2"}, {"type": "hotkey", "keys": ["enter"]}]
    records = [event.payload for event in repos.audit.list_for_task(task.id) if event.payload.get("tool_name") == "live_page"]
    assert [record["action"] for record in records] == ["tap", "type"] and "hunter2" not in json.dumps(records)
    assert client().post("/api/signal", json={"task": task.id, "action": "resume"}, headers=headers).status_code == 200  # it goes on: hands off
    assert client().post("/api/tap", json=tap, headers=headers).status_code == 409 and len(screen.done) == 3
