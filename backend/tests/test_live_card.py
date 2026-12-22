"""The live card (channels/live_card.py): a picture of what a task looks at, changed in place, with Pause and Stop; and password fields covered."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agent_control.channels.live_card import LiveCards, newest_picture
from agent_control.channels.telegram_notifications import TelegramTaskNotifier
from agent_control.config import TelegramConfig
from agent_control.schemas import TaskStatus
from agent_control.tools import screen
from test_telegram import _service


class _Bot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def send_photo_file(self, chat_id, path, caption=None, *, reply_markup=None, quiet=False):
        self.calls.append(("photo", {"path": path, "caption": caption, "keyboard": reply_markup, "quiet": quiet}))
        return {"ok": True, "result": {"message_id": 77}}

    async def edit_message_picture(self, chat_id, message_id, path, caption, *, reply_markup=None):
        self.calls.append(("picture", {"message": message_id, "path": path}))

    async def edit_message_caption(self, chat_id, message_id, caption, *, reply_markup=None):
        self.calls.append(("caption", {"message": message_id, "caption": caption, "keyboard": reply_markup}))

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.calls.append(("text", {"message": message_id, "text": text}))

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete", message_id))

    async def send_message(self, chat_id, text, reply_markup=None, *, private=False):
        self.calls.append(("message", text))

    async def answer_callback_query(self, callback_query_id, text=None):
        self.calls.append(("answered", text))


def _shot(folder: Path, task_id: str, name: str, size=(3840, 2160)) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{task_id}_{name}.png"
    Image.new("RGB", size, "white").save(path)
    return path


class _Task:
    def __init__(self, status: TaskStatus, task_id: str = "task_1") -> None:
        self.id, self.status, self.objective = task_id, status, "do it"
        self.metadata = {"source_chat_id": "100", "source_channel": "telegram", "progress_message_id": 5}


@pytest.mark.asyncio
async def test_a_card_replaces_the_text_line_once_there_is_a_picture_and_goes_when_the_task_ends(tmp_path, monkeypatch) -> None:
    now = [100.0]
    bot, shots = _Bot(), tmp_path / "shots"
    cards = LiveCards([shots], clock=lambda: now[0])
    lines = iter(["Looking…", "Looking…", "Typing…", "Typing…", "Done."])
    monkeypatch.setattr("agent_control.channels.telegram_notifications.format_task_message", lambda task: next(lines))
    shown: dict = {}

    async def notify(status: TaskStatus) -> None:  # a new notifier each time, as the worker does it
        await TelegramTaskNotifier(bot, cards=cards, shown=shown).notify(_Task(status))

    await notify(TaskStatus.RUNNING)  # no picture yet: the text line, as before
    assert [kind for kind, _ in bot.calls] == ["text"]

    _shot(shots, "task_1", "20261222_1")
    _shot(shots, "task_1", "20261222_1_model", (10, 10))
    bot.calls.clear()
    await notify(TaskStatus.RUNNING)
    assert [kind for kind, _ in bot.calls] == ["photo", "delete"] and bot.calls[1][1] == 5
    sent = bot.calls[0][1]
    assert sent["quiet"] and [button["text"] for button in sent["keyboard"]["inline_keyboard"][0]] == ["Pause", "Stop"]
    with Image.open(sent["path"]) as phone:
        assert phone.size == (1280, 720)

    bot.calls.clear()
    await notify(TaskStatus.RUNNING)  # too soon after the last change
    now[0] += 6
    _shot(shots, "task_1", "20261222_2")
    await notify(TaskStatus.RUNNING)
    assert [kind for kind, _ in bot.calls] == ["picture"]

    bot.calls.clear()
    await notify(TaskStatus.COMPLETED)
    assert ("delete", 77) in bot.calls and ("message", "Done.") in bot.calls


def test_the_newest_picture_is_this_tasks_own(tmp_path) -> None:
    mine, other = _shot(tmp_path, "task_1", "a", (4, 4)), _shot(tmp_path, "task_10", "b", (4, 4))
    assert newest_picture("task_1", [tmp_path, tmp_path / "missing"]) == mine != other


@pytest.mark.asyncio
async def test_a_tap_on_pause_redraws_the_card_with_resume(tmp_path) -> None:
    bot = _Bot()
    service, repos = _service(tmp_path, TelegramConfig(enabled=True, allowed_user_ids=[42], allowed_chat_ids=[100]), bot_api=bot)
    task = repos.tasks.create("t", metadata={"source_chat_id": "100"})
    repos.tasks.update_metadata(task.id, task.metadata, TaskStatus.RUNNING)

    await service.handle_update_async({
        "callback_query": {
            "id": "c1", "from": {"id": 42}, "data": f"task:{task.id}:pause",
            "message": {"message_id": 77, "chat": {"id": 100}, "photo": [{"file_id": "x"}], "caption": "Working"},
        }
    })

    assert repos.tasks.get(task.id).status == TaskStatus.PAUSED
    [edit] = [call for kind, call in bot.calls if kind == "caption"]
    assert edit["message"] == 77 and edit["caption"] == "Paused."
    assert [button["text"] for button in edit["keyboard"]["inline_keyboard"][0]] == ["Resume", "Stop"]


def test_password_fields_are_blacked_out_in_the_picture_itself(tmp_path) -> None:
    path = tmp_path / "screen.png"
    Image.new("RGB", (200, 100), "white").save(path)
    screen.cover(path, [{"left": -80, "top": 10, "right": -40, "bottom": 30}], {"left": -100, "top": 0, "width": 200, "height": 100})
    with Image.open(path) as image:
        assert image.getpixel((40, 20)) == (0, 0, 0) and image.getpixel((100, 20)) == (255, 255, 255)


@pytest.mark.asyncio
async def test_a_whole_page_is_cut_to_size_and_a_refused_picture_still_moves_the_words(tmp_path) -> None:
    now, bot = [100.0], _Bot()

    async def refuse(*args, **kwargs):
        raise RuntimeError("PHOTO_INVALID_DIMENSIONS")

    cards = LiveCards([tmp_path], clock=lambda: now[0])
    _shot(tmp_path, "task_1", "1", (1280, 20000))
    assert await cards.show(bot, "100", "task_1", "Reading…", {})
    with Image.open(bot.calls[0][1]["path"]) as phone:
        assert phone.size == (1280, 2560)
    bot.edit_message_picture = refuse
    now[0] += 6
    _shot(tmp_path, "task_1", "2", (4, 4))
    bot.calls.clear()
    assert await cards.show(bot, "100", "task_1", "Still reading…", {})
    assert bot.calls == [("caption", {"message": 77, "caption": "Still reading…", "keyboard": {}})]


@pytest.mark.asyncio
async def test_a_task_with_no_bubble_is_not_reported_on_every_few_seconds(tmp_path, monkeypatch) -> None:
    now, bot, shown = [100.0], _Bot(), {}
    lines = iter(["one", "two", "three"])
    monkeypatch.setattr("agent_control.channels.telegram_notifications.format_task_message", lambda task: next(lines))
    cards = LiveCards([tmp_path], clock=lambda: now[0])
    task = _Task(TaskStatus.RUNNING)
    del task.metadata["progress_message_id"]
    for seconds in (0, 5, 26):
        now[0] = 100.0 + seconds
        await TelegramTaskNotifier(bot, cards=cards, shown=shown, clock=lambda: now[0]).notify(task)
    assert bot.calls == [("message", "one"), ("message", "three")]


@pytest.mark.asyncio
async def test_a_picture_that_could_not_be_checked_is_not_sent_at_the_end_either(tmp_path, monkeypatch) -> None:
    bot = _Bot()
    monkeypatch.setattr("agent_control.channels.telegram_notifications.format_task_message", lambda task: "Done.")
    task = _Task(TaskStatus.COMPLETED)
    task.metadata["screenshot_path"] = str(_shot(tmp_path, "task_1", "1_unchecked", (4, 4)))
    await TelegramTaskNotifier(bot).notify(task)
    assert not [kind for kind, _ in bot.calls if kind == "photo"]
    assert any("could not check it" in str(text) for kind, text in bot.calls if kind == "message")
