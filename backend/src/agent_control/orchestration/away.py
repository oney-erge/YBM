"""Away mode: for some hours the assistant does not stop to ask, keeps the computer awake, and asks again when the time is up or the person returns.

It changes no setting. While it is on for a chat:
- a task from that chat does not stop to ask a question (worker.py). It approves nothing more because of that;
- the access groups chosen in `channels.telegram.away_groups` are used without an approval, critical calls included (executor.py);
- the computer and its screen are kept awake, so that it does not lock itself (`AwayKeeper`);
- an approval that is asked for stays open until the time given, not the usual few minutes; a purchase does not (`open_until_back`).
Policy still decides what is allowed at all, money still waits, and an operation that always asks still asks. The state is one small file, written by the
chat process and read by the worker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agent_control.jobs.awake import KeepAwake
from agent_control.policy.access_modes import ACCESS_GROUPS
from agent_control.schemas import ApprovalRequest, Capability, TaskRecord, ToolCallRequest, utc_now

logger = logging.getLogger(__name__)

AWAY_FILE = Path(".agent_control/away.json")
#: Input right after away mode starts is the person finishing up, not coming back.
_LEAVING_SECONDS = 120.0


@dataclass(frozen=True)
class Away:
    since: datetime
    until: datetime


def start(chat_id: str, hours: float, *, path: Path = AWAY_FILE, now: datetime | None = None) -> Away:
    moment = now or utc_now()
    away = Away(since=moment, until=moment + timedelta(hours=hours))
    _write(path, {**_read(path), str(chat_id): away})
    return away


def stop(chat_id: str, *, path: Path = AWAY_FILE) -> bool:
    entries = _read(path)
    if entries.pop(str(chat_id), None) is None:
        return False
    _write(path, entries)
    return True


def current(chat_id: str, *, path: Path = AWAY_FILE, now: datetime | None = None) -> Away | None:
    """Away mode for this chat, if it is on now."""
    away = _read(path).get(str(chat_id))
    return away if away is not None and away.until > (now or utc_now()) else None


def capabilities_of(groups: list[str]) -> set[Capability]:
    chosen = [ACCESS_GROUPS[name] for name in groups if name in ACCESS_GROUPS]
    return {capability for group in chosen for capability in (*group.read_capabilities, *group.write_capabilities)}


def allows(task: TaskRecord | None, request: ToolCallRequest, groups: list[str], *, path: Path = AWAY_FILE) -> bool:
    """Whether away mode lets this call run without asking. The executor still refuses money and what policy does not allow."""
    if task is None or request.requires_approval or request.capability not in capabilities_of(groups):
        return False
    chat = str(task.metadata.get("source_chat_id") or "")
    return bool(chat) and current(chat, path=path) is not None


def open_until_back(approval: ApprovalRequest, task: TaskRecord | None, *, path: Path = AWAY_FILE) -> ApprovalRequest:
    """A question asked while the person is away stays open until the time they gave, so that the task is not lost after the usual
    few minutes. Callers keep that short time for a purchase: prices and stock change."""
    chat = str(task.metadata.get("source_chat_id") or "") if task is not None else ""
    entry = current(chat, path=path) if chat else None
    if entry is None or entry.until <= approval.expires_at:
        return approval
    return approval.model_copy(update={"expires_at": entry.until})


def idle_seconds() -> float | None:
    """Seconds since the last mouse or keyboard input on this computer, or None where it cannot be told."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class LastInput(ctypes.Structure):
        _fields_ = [("size", wintypes.UINT), ("ticks", wintypes.DWORD)]

    info = LastInput(size=ctypes.sizeof(LastInput))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):  # type: ignore[attr-defined]
        return None
    return ((ctypes.windll.kernel32.GetTickCount() - info.ticks) & 0xFFFFFFFF) / 1000.0  # type: ignore[attr-defined]


class AwayKeeper:
    """Run beside the workers: ends away mode when its time is up or the person is back, and holds the computer awake while it is on."""

    def __init__(
        self,
        say: Callable[[str, str], Awaitable[None]],
        *,
        path: Path = AWAY_FILE,
        awake: KeepAwake | None = None,
        idle: Callable[[], float | None] = idle_seconds,
        own_input: Callable[[], float | None] | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._say = say
        self.path = path
        self.awake = awake or KeepAwake(name="away", display=True)
        self._idle = idle
        self._own_input = own_input or _seconds_since_own_input
        self._now = now

    async def tick(self) -> None:
        moment = self._now()
        entries = _read(self.path)
        for chat, away in list(entries.items()):
            if away.until <= moment:
                words = "Away mode is over: the time you gave is up. I ask again as before."
            elif self._came_back(away, moment):
                words = "You are back, so away mode is off. I ask again as before."
            else:
                continue
            stop(chat, path=self.path)
            entries.pop(chat)
            try:
                await self._say(chat, words)
            except Exception:  # noqa: BLE001 - away mode is off either way
                logger.warning("away_end_not_told", exc_info=True)
        self.awake.want(bool(entries))

    def _came_back(self, away: Away, moment: datetime) -> bool:
        idle = self._idle()
        if idle is None or (moment - away.since).total_seconds() < _LEAVING_SECONDS or idle > 30:
            return False
        own = self._own_input()
        return own is None or idle < own - 5  # the last input was not the assistant's own click or key

    async def run_forever(self, poll_seconds: float = 15.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - never take the workers down with it
                logger.warning("away_tick_failed", exc_info=True)
            await asyncio.sleep(poll_seconds)


def _seconds_since_own_input() -> float | None:
    from agent_control.tools import screen

    if screen.ACTING:
        return 0.0
    return None if screen.LAST_ACTED is None else time.monotonic() - screen.LAST_ACTED


def _read(path: Path) -> dict[str, Away]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(chat): Away(since=datetime.fromisoformat(entry["since"]), until=datetime.fromisoformat(entry["until"]))
            for chat, entry in raw.items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("away_file_unreadable", exc_info=True)
        return {}  # unreadable means off: asking is the safe side


def _write(path: Path, entries: dict[str, Away]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {chat: {"since": away.since.isoformat(), "until": away.until.isoformat()} for chat, away in entries.items()}
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(body), encoding="utf-8")
    scratch.replace(path)
