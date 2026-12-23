"""One message on the phone with a picture of what a task is looking at, changed in place while it works, with Pause and Stop.

The pictures are the ones the task's own screen and browser steps save, so a task that never looks at the screen or a page sends none. Pictures pass through
Telegram's servers, which is why the card is a setting (`channels.telegram.live_card`, off by default).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Between two changes of one card. Telegram limits how often a chat may be edited, and a person cannot read faster.
CARD_MIN_SECONDS = 5.0
CARD_WIDTH = 1280
#: Telegram refuses a very tall picture, which a whole web page is: only its top is sent.
CARD_HEIGHT = 2560
_CAPTION_LIMIT = 1024


def run_keyboard(task_id: str, *, paused: bool = False) -> dict[str, Any]:
    """Under the live card: pause (or carry on) and stop."""
    first = {"text": "Resume", "callback_data": f"task:{task_id}:resume"} if paused else {"text": "Pause", "callback_data": f"task:{task_id}:pause"}
    return {"inline_keyboard": [[first, {"text": "Stop", "callback_data": f"task:{task_id}:cancel"}]]}


def with_watch(keyboard: dict[str, Any] | None, url: str, chat_id: str) -> dict[str, Any] | None:
    """The same buttons and one that opens the live page. Telegram allows it only in a private chat, whose id is positive."""
    if keyboard is None or not url or str(chat_id).startswith("-"):
        return keyboard
    return {"inline_keyboard": [*keyboard["inline_keyboard"], [{"text": "Watch", "web_app": {"url": url}}]]}


def unchecked_after(task_id: str, folder: Path, picture: Path) -> bool:
    """Whether the task has a picture newer than this one that could not be checked for password boxes: the screen has moved on."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("._")
    return any(path.stat().st_mtime_ns > picture.stat().st_mtime_ns for path in folder.glob(f"{safe}_*_unchecked.png"))


def newest_picture(task_id: str, folders: list[Path]) -> Path | None:
    """The last picture this task saved, or None. The adapters name theirs after the task."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("._")
    found = [
        path for folder in folders if folder.is_dir()
        for path in folder.glob(f"{safe}_*.png")
        if not path.stem.endswith(("_model", "_unchecked"))  # the model's own copy, and one whose password boxes could not be found
    ]
    return max(found, key=lambda path: path.stat().st_mtime_ns, default=None)


def phone_copy(picture: Path) -> Path:
    """A small JPEG of a screenshot: a 4K screen is megabytes, and the phone shows a fraction of it."""
    from PIL import Image

    target = picture.with_name(f"{picture.stem}_card.jpg")
    with Image.open(picture) as image:
        shown = image.convert("RGB")
        if shown.width > CARD_WIDTH:
            shown = shown.resize((CARD_WIDTH, round(shown.height * CARD_WIDTH / shown.width)))
        if shown.height > CARD_HEIGHT:
            shown = shown.crop((0, 0, shown.width, CARD_HEIGHT))
        shown.save(target, "JPEG", quality=75)
    return target


class LiveCards:
    """The cards on the phone, one a task. Kept by the process that reports on tasks, so that a card is changed rather than sent again."""

    def __init__(self, folders: list[Path], clock: Callable[[], float] = time.monotonic) -> None:
        self.folders = folders
        self._clock = clock
        self._cards: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def show(self, client: Any, chat_id: str, task_id: str, caption: str, keyboard: dict[str, Any], anchor: Any = None) -> bool:
        """Show or change the card. False while there is no picture to show, and after one could not be sent: the text line stands then."""
        async with self._locks.setdefault(task_id, asyncio.Lock()):
            card = self._cards.get(task_id)
            if card is not None and card.get("failed"):
                return False
            caption = caption[:_CAPTION_LIMIT]
            try:
                picture = newest_picture(task_id, self.folders)
                if card is None:
                    if picture is None:
                        return False
                    sent = await client.send_photo_file(chat_id, str(await asyncio.to_thread(phone_copy, picture)), caption, reply_markup=keyboard, quiet=True)
                    self._cards[task_id] = {"message": sent["result"]["message_id"], "picture": picture, "caption": caption, "at": self._clock()}
                    await _forget(client, chat_id, anchor)
                    return True
                if self._clock() - card["at"] < CARD_MIN_SECONDS:
                    return True
                if picture is not None and picture != card["picture"]:
                    card["picture"] = picture  # one that cannot be sent is not tried again
                    try:
                        await client.edit_message_picture(chat_id, card["message"], str(await asyncio.to_thread(phone_copy, picture)), caption, reply_markup=keyboard)
                    except Exception as exc:  # noqa: BLE001 - the words must still move on
                        logger.warning("live_card_picture_failed: %s", str(exc)[:200])
                        await client.edit_message_caption(chat_id, card["message"], caption, reply_markup=keyboard)
                    card.update(caption=caption, at=self._clock())
                elif caption != card["caption"]:
                    await client.edit_message_caption(chat_id, card["message"], caption, reply_markup=keyboard)
                    card.update(caption=caption, at=self._clock())
                return True
            except Exception as exc:  # noqa: BLE001 - a picture that cannot be sent or changed is never worth a failed task
                logger.warning("live_card_failed: %s", str(exc)[:200])
                if card is None:
                    self._cards[task_id] = {"failed": True}
                    return False
                card["at"] = self._clock()
                return True

    async def close(self, client: Any, chat_id: str, task_id: str) -> None:
        """Take the card away: the answer comes as its own message."""
        card = self._cards.pop(task_id, None)
        self._locks.pop(task_id, None)
        if card is not None and not card.get("failed"):
            await _forget(client, chat_id, card["message"])


async def _forget(client: Any, chat_id: str, message_id: Any) -> None:
    if not message_id:
        return
    try:
        await client.delete_message(chat_id, message_id)
    except Exception:  # noqa: BLE001 - tidying the chat must never lose anything
        pass
