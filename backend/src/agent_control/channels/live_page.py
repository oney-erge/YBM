"""The page behind the "Watch" button: what a task of yours is doing, its newest picture, and Pause, Resume and Stop.

With `live_page_control` and desktop control switched on, a tap on a picture of the desktop also clicks there, and text can be typed, while
the task is waiting for the owner, nothing else is running, and the picture tapped is the newest one and new enough to trust.

It is its own small application on its own local port, so that opening it to your own devices (for example with `tailscale serve`)
opens nothing else: the admin console trusts this computer and has no login of its own. The page itself holds no data. Every request
for data carries what Telegram signed when you opened the page, checked against the bot's token and your allowed chat ids
(core.telegram.org/bots/webapps, "Validating data received via the Mini App").
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
import hashlib
import hmac
import json
import logging
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
import uvicorn

from agent_control.storage.audit import AuditLogger
from agent_control.channels.live_card import newest_picture, phone_copy, unchecked_after
from agent_control.config import AppSettings
from agent_control.config_sync import config_fingerprint
from agent_control.orchestration.check_entries import CHECK_ENTRY_NAMES
from agent_control.orchestration.signals import apply_task_signal
from agent_control.policy.engine import RISK_ORDER
from agent_control.schemas import AuditEventType, Capability, RiskLevel, TaskRecord, TaskStatus
from agent_control.storage.repositories import Repositories
from agent_control.tools.computer_use import ComputerBackend, _screenshot_path
from agent_control.tools.screen import WindowsScreen, is_unchecked

logger = logging.getLogger(__name__)

#: How long what Telegram signed is accepted: after this the page is opened again from the chat.
MAX_AGE_SECONDS = 24 * 3600
#: Clicking and typing on the computer asks for a page opened more recently than looking does.
CONTROL_MAX_AGE_SECONDS = 3600
#: A tap is taken on a picture at most this old: after that the screen may show something else.
FRESH_SECONDS = 60
#: The owner acts only while the task is not acting.
_WAITING = {TaskStatus.PAUSED, TaskStatus.CLARIFYING, TaskStatus.AWAITING_APPROVAL}
_OVER = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.BLOCKED, TaskStatus.CANCELLED}


def visitor(init_data: str, token: str, allowed: set[str], now: float, max_age: int = MAX_AGE_SECONDS) -> str | None:
    """The chat id of the person who opened the page, when Telegram signed `init_data` for this bot and they are allowed; else None."""
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    given = fields.pop("hash", "")
    if not given or not token:
        return None
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()

    def signed(parts: dict[str, str]) -> bool:
        check = "\n".join(f"{name}={value}" for name, value in sorted(parts.items()))
        return hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest().encode(), given.encode())  # bytes: any text may arrive

    # "All received fields"; Telegram's page does not say whether the newer `signature` field is one of them, and either needs the token.
    if not (signed(fields) or signed({name: value for name, value in fields.items() if name != "signature"})):
        return None
    try:
        user, age = str(int(json.loads(fields["user"])["id"])), now - int(fields["auth_date"])
    except (KeyError, TypeError, ValueError):
        return None
    return user if user in allowed and -300 <= age <= max_age else None


class Signal(BaseModel):
    task: str
    action: str


class Tap(BaseModel):
    task: str
    #: The name of the picture that was tapped.
    frame: str = Field(max_length=200)
    #: Where on the picture, as a part of its width and height.
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)


class Typing(BaseModel):
    task: str
    frame: str = Field(max_length=200)
    text: str = Field(default="", max_length=500)
    enter: bool = False


def _may_control(settings: AppSettings) -> bool:
    """Whether the settings allow a tap to be a click: its own switch, and everything the assistant's own clicks need."""
    capability = settings.capability_policy(Capability.DESKTOP_CONTROL)
    return bool(
        settings.channels.telegram.live_page_control and settings.adapters.computer_use.enabled and settings.adapters.desktop.control_enabled
        and capability and capability.enabled and RISK_ORDER[capability.max_risk_level] >= RISK_ORDER[RiskLevel.CRITICAL]
    )


def _shown(task: TaskRecord, picture: str | None) -> dict:
    """What the page shows of a task. Of each step only the tool and how it ended: inputs and outputs can hold private text."""
    steps = [
        {"tool": str(step.get("tool_name")), "operation": str((step.get("input") or {}).get("operation") or ""), "status": str(step.get("status"))}
        for step in task.metadata.get("operator_history") or []
        if isinstance(step, dict) and step.get("tool_name") not in CHECK_ENTRY_NAMES
    ]
    return {
        "id": task.id, "objective": task.objective[:200], "status": task.status.value, "count": len(steps), "steps": steps[-8:],
        "picture": picture,
    }


def build_app(
    repositories: Repositories, audit: AuditLogger, settings: AppSettings, token: str, screen: ComputerBackend | None = None, settle_seconds: float = 1.0,
    reload: Callable[[], AppSettings] | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    folders = [Path(settings.adapters.computer_use.screenshot_dir), Path(settings.adapters.browser.screenshot_dir)]
    allowed = {str(chat) for chat in settings.channels.telegram.allowed_chat_ids}
    desktop = Path(settings.adapters.computer_use.screenshot_dir)
    if screen is None and sys.platform == "win32":
        screen = WindowsScreen()
    live: list = [settings, config_fingerprint() if reload else None]  # the settings as they are now, and the files they came from
    #: Per task, the picture a tap or keys were already sent from; one at a time, so that two taps cannot both use it.
    acted: dict[str, str] = {}
    one_at_a_time, reading = threading.Lock(), threading.Lock()

    def may_control() -> bool:
        """Read every time: switching desktop control off ends the taps at once."""
        with reading:  # a second request must not go on with the settings from before the change
            if reload is not None and (mark := config_fingerprint()) != live[1]:
                try:
                    live[0] = reload()
                except Exception as exc:  # noqa: BLE001 - settings that do not load allow nothing
                    logger.warning("live_page_settings_not_loaded: %s", str(exc)[:200])
                    live[0] = None
                live[1] = mark
        return screen is not None and live[0] is not None and _may_control(live[0])

    def controllable(task: TaskRecord) -> bool:
        """Whether a tap on this task's picture can be a click: it waits for the owner, and its newest picture is of the desktop."""
        newest = newest_picture(task.id, folders)
        return may_control() and task.status in _WAITING and newest is not None and newest.parent.resolve() == desktop.resolve()

    def who(request: Request) -> str:
        chat = visitor(request.headers.get("X-Telegram-Init-Data", ""), token, allowed, time.time())
        if chat is None:
            raise HTTPException(status_code=401, detail="open this page from the chat")
        return chat

    def mine(chat: str) -> list[TaskRecord]:
        return [task for task in repositories.tasks.list_recent(50) if str(task.metadata.get("source_chat_id") or "") == chat]

    @app.get("/")
    def page() -> HTMLResponse:
        return HTMLResponse(PAGE, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/api/state")
    def state(request: Request) -> dict:
        tasks = mine(who(request))
        open_tasks = [task for task in tasks if task.status not in _OVER][:4]
        over = [task for task in tasks if task.status in _OVER][:1]
        shown = []
        for task in [*open_tasks, *over]:
            picture = newest_picture(task.id, folders)
            shown.append({**_shown(task, picture.name if picture else None), "control": controllable(task)})
        return {"tasks": shown}

    @app.get("/api/picture")
    def picture(request: Request, task: str) -> FileResponse:
        if task not in {item.id for item in mine(who(request))}:
            raise HTTPException(status_code=404, detail="no such task")
        newest = newest_picture(task, folders)
        if newest is None:
            raise HTTPException(status_code=404, detail="no picture yet")
        return FileResponse(phone_copy(newest), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/signal")
    def signal(request: Request, asked: Signal) -> dict:
        chat = who(request)
        if asked.action not in {"pause", "resume", "cancel"} or asked.task not in {item.id for item in mine(chat)}:
            raise HTTPException(status_code=404, detail="no such task or action")
        try:
            apply_task_signal(repositories, audit, asked.task, asked.action, f"live_page:{chat}", {}, settings=settings)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True}

    def look(task_id: str) -> str:
        """A new picture of the desktop for the task. Returns its path; one that could not be checked is named so."""
        observation = screen.observe(_screenshot_path(str(desktop), task_id), include_ui_tree=False, max_ui_elements=0)
        return str(observation.get("screenshot_path") or "")

    def act(request: Request, task_id: str, frame: str, actions: Callable[[], list[dict]], record: dict) -> dict:
        """The owner's own click or keys, on their own computer: recorded (never the text), then a new picture is taken."""
        chat = visitor(request.headers.get("X-Telegram-Init-Data", ""), token, allowed, time.time(), CONTROL_MAX_AGE_SECONDS)
        if chat is None:
            raise HTTPException(status_code=401, detail="open this page from the chat again")
        with one_at_a_time:
            task = next((item for item in mine(chat) if item.id == task_id), None)
            if task is None or not controllable(task):
                raise HTTPException(status_code=409, detail="control is off, or the task is not waiting for you")
            if any(item.status in {TaskStatus.RUNNING, TaskStatus.RETRYING} for item in repositories.tasks.list_recent(50)):
                raise HTTPException(status_code=409, detail="another task is using the computer: pause it first")
            newest = newest_picture(task.id, folders)
            if frame != newest.name:
                raise HTTPException(status_code=409, detail="the picture changed: tap again on the new one")
            try:
                # A newer picture that could not be checked is not shown, but it says the screen has moved on since this one.
                later = unchecked_after(task.id, desktop, newest)
                if later or acted.get(task.id) == frame or time.time() - newest.stat().st_mtime > FRESH_SECONDS:
                    checked = not is_unchecked(look(task.id))
                    raise HTTPException(status_code=409, detail=(
                        "that picture was old, so nothing was done: here is the screen as it is now" if checked
                        else "that picture was old, and I cannot check the screen for password boxes now, so tapping is off"
                    ))
                audit.append(AuditEventType.TOOL_REQUESTED, actor=f"live_page:{chat}", task_id=task.id, payload={"tool_name": "live_page", **record})
                acted[task.id] = frame
                for action in actions():
                    screen.execute_action(action, live[0].adapters.computer_use)
                time.sleep(settle_seconds)  # let the program answer before it is looked at
                seen = look(task.id)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - a locked screen or a failed click is told, not raised
                logger.warning("live_page_control_failed: %s", str(exc)[:200])
                raise HTTPException(status_code=409, detail="the computer did not take it") from exc
        if is_unchecked(seen):
            return {"ok": True, "note": "Done. I could not check the new picture for password boxes, so it is not shown."}
        return {"ok": True}

    @app.post("/api/tap")
    def tap(request: Request, asked: Tap) -> dict:
        def click() -> list[dict]:
            x, y = screen.point(asked.x, asked.y)
            return [{"type": "click", "x": x, "y": y}]

        return act(request, asked.task, asked.frame, click, {"action": "tap", "x": round(asked.x, 3), "y": round(asked.y, 3)})

    @app.post("/api/type")
    def type_text(request: Request, asked: Typing) -> dict:
        actions = ([{"type": "type", "text": asked.text}] if asked.text else []) + ([{"type": "hotkey", "keys": ["enter"]}] if asked.enter else [])
        return act(request, asked.task, asked.frame, lambda: actions, {"action": "type", "characters": len(asked.text), "enter": asked.enter})

    return app


class _Server(uvicorn.Server):
    def capture_signals(self):  # the worker owns Ctrl+C and the stop signal; a server inside it must not take them
        return nullcontext()


async def serve(app: FastAPI, port: int) -> None:
    """Serve on this computer only. A port that cannot be taken is logged and the worker goes on without the page."""
    server = _Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False, lifespan="off"))
    try:
        await server.serve()
    except SystemExit:  # uvicorn's answer to a port that is taken
        logger.error("live_page_not_served: port %s cannot be opened", port)
    except asyncio.CancelledError:
        server.should_exit = True
        raise


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YBM live</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  body { font: 15px/1.4 system-ui, sans-serif; margin: 12px; background: var(--tg-theme-bg-color, #fff); color: var(--tg-theme-text-color, #111); }
  h2 { font-size: 16px; margin: 16px 0 4px; }
  img { width: 100%; border-radius: 8px; margin: 6px 0; }
  ul { padding-left: 18px; margin: 4px 0; }
  .dim { color: var(--tg-theme-hint-color, #777); }
  input { font: inherit; padding: 8px; width: 100%; box-sizing: border-box; }
  button { font: inherit; padding: 8px 16px; margin: 4px 8px 0 0; border: 0; border-radius: 8px;
           background: var(--tg-theme-button-color, #1f3a5f); color: var(--tg-theme-button-text-color, #fff); }
</style>
</head>
<body>
<div id="tasks" class="dim">Loading.</div>
<div id="typing" hidden>
  <p class="dim">Tap the picture to click there.</p>
  <input id="text" placeholder="Text to type on the computer">
  <button id="send">Type</button><button id="enter">Enter</button>
</div>
<script>
const signed = (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData) || "";
const headers = { "X-Telegram-Init-Data": signed };
const box = document.getElementById("tasks");
const pictures = {};

function make(tag, text, parent, name) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (name) element.className = name;
  parent.appendChild(element);
  return element;
}

const typing = document.getElementById("typing");
const text = document.getElementById("text");
let typingFor = null, typingFrame = null;

async function post(path, body) {
  const answer = await fetch(path, { method: "POST", headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const said = await answer.json();
  if (!answer.ok || said.note) alert(said.detail || said.note);
  refresh();
  return answer.ok;
}

// The text stays in the box until the computer took it: a refused tap must not lose it.
document.getElementById("send").onclick = async () => { if (text.value && await post("api/type", { task: typingFor, frame: typingFrame, text: text.value })) text.value = ""; };
document.getElementById("enter").onclick = () => post("api/type", { task: typingFor, frame: typingFrame, enter: true });

async function signal(task, action) {
  await fetch("api/signal", { method: "POST", headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify({ task, action }) });
  refresh();
}

// What is shown, with the name of that picture: a tap says which one it was made on.
async function pictureFor(task) {
  const held = pictures[task.id];
  if (held && held.frame === task.picture) return held;
  const answer = await fetch("api/picture?task=" + encodeURIComponent(task.id), { headers });
  if (!answer.ok) return held || null;
  if (held) URL.revokeObjectURL(held.url);
  pictures[task.id] = { frame: task.picture, url: URL.createObjectURL(await answer.blob()) };
  return pictures[task.id];
}

async function refresh() {
  const answer = await fetch("api/state", { headers });
  if (!answer.ok) { box.textContent = "Open this page from the chat."; return false; }
  const { tasks } = await answer.json();
  const next = document.createElement("div");
  if (!tasks.length) make("p", "Nothing is running.", next, "dim");
  let controlled = null, shown = null;
  for (const task of tasks) {
    make("h2", task.objective, next);
    make("div", task.status.replaceAll("_", " ") + ", " + task.count + " steps", next, "dim");
    if (task.picture) {
      const picture = await pictureFor(task);
      if (picture) {
        const image = make("img", "", next);
        image.src = picture.url;
        if (task.control) {
          controlled = task.id;
          shown = picture.frame;
          image.onclick = (event) => post("api/tap", { task: task.id, frame: picture.frame, x: event.offsetX / image.clientWidth, y: event.offsetY / image.clientHeight });
        }
      }
    }
    const list = make("ul", "", next);
    for (const step of task.steps) make("li", step.tool + " " + step.operation + ": " + step.status, list);
    if (!["completed", "failed", "blocked", "cancelled"].includes(task.status)) {
      const action = task.status === "paused" ? "resume" : "pause";
      make("button", action === "resume" ? "Resume" : "Pause", next).onclick = () => signal(task.id, action);
      make("button", "Stop", next).onclick = () => signal(task.id, "cancel");
    }
  }
  box.className = "";
  box.replaceChildren(next);
  typingFor = controlled;
  typingFrame = shown;
  typing.hidden = !controlled;
  return true;
}

if (window.Telegram && window.Telegram.WebApp) window.Telegram.WebApp.expand();
(async function again() { if (await refresh().catch(() => true)) setTimeout(again, 3000); })();
</script>
</body>
</html>
"""
