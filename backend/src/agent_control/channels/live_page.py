"""The page behind the "Watch" button: what a task of yours is doing, its newest picture, and Pause, Resume and Stop.

It is its own small application on its own local port, so that opening it to your own devices (for example with `tailscale serve`)
opens nothing else: the admin console trusts this computer and has no login of its own. The page itself holds no data. Every request
for data carries what Telegram signed when you opened the page, checked against the bot's token and your allowed chat ids
(core.telegram.org/bots/webapps, "Validating data received via the Mini App").
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import hmac
import json
import logging
from pathlib import Path
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
import uvicorn

from agent_control.storage.audit import AuditLogger
from agent_control.channels.live_card import newest_picture, phone_copy
from agent_control.config import AppSettings
from agent_control.orchestration.check_entries import CHECK_ENTRY_NAMES
from agent_control.orchestration.signals import apply_task_signal
from agent_control.schemas import TaskRecord, TaskStatus
from agent_control.storage.repositories import Repositories

logger = logging.getLogger(__name__)

#: How long what Telegram signed is accepted: after this the page is opened again from the chat.
MAX_AGE_SECONDS = 24 * 3600
_OVER = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.BLOCKED, TaskStatus.CANCELLED}


def visitor(init_data: str, token: str, allowed: set[str], now: float) -> str | None:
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
    return user if user in allowed and -300 <= age <= MAX_AGE_SECONDS else None


class Signal(BaseModel):
    task: str
    action: str


def _shown(task: TaskRecord, picture: int | None) -> dict:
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


def build_app(repositories: Repositories, audit: AuditLogger, settings: AppSettings, token: str) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    folders = [Path(settings.adapters.computer_use.screenshot_dir), Path(settings.adapters.browser.screenshot_dir)]
    allowed = {str(chat) for chat in settings.channels.telegram.allowed_chat_ids}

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
            shown.append(_shown(task, picture.stat().st_mtime_ns if picture else None))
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
  button { font: inherit; padding: 8px 16px; margin: 4px 8px 0 0; border: 0; border-radius: 8px;
           background: var(--tg-theme-button-color, #1f3a5f); color: var(--tg-theme-button-text-color, #fff); }
</style>
</head>
<body>
<div id="tasks" class="dim">Loading.</div>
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

async function signal(task, action) {
  await fetch("api/signal", { method: "POST", headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify({ task, action }) });
  refresh();
}

async function pictureFor(task) {
  const held = pictures[task.id];
  if (held && held.stamp === task.picture) return held.url;
  const answer = await fetch("api/picture?task=" + encodeURIComponent(task.id), { headers });
  if (!answer.ok) return held ? held.url : null;
  if (held) URL.revokeObjectURL(held.url);
  pictures[task.id] = { stamp: task.picture, url: URL.createObjectURL(await answer.blob()) };
  return pictures[task.id].url;
}

async function refresh() {
  const answer = await fetch("api/state", { headers });
  if (!answer.ok) { box.textContent = "Open this page from the chat."; return false; }
  const { tasks } = await answer.json();
  const next = document.createElement("div");
  if (!tasks.length) make("p", "Nothing is running.", next, "dim");
  for (const task of tasks) {
    make("h2", task.objective, next);
    make("div", task.status.replaceAll("_", " ") + ", " + task.count + " steps", next, "dim");
    if (task.picture) {
      const url = await pictureFor(task);
      if (url) make("img", "", next).src = url;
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
  return true;
}

if (window.Telegram && window.Telegram.WebApp) window.Telegram.WebApp.expand();
(async function again() { if (await refresh().catch(() => true)) setTimeout(again, 3000); })();
</script>
</body>
</html>
"""
