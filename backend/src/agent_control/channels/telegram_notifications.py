from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlparse
from pathlib import Path

from agent_control.channels.live_card import LiveCards, run_keyboard, with_watch
from agent_control.tools.screen import is_unchecked
from agent_control.channels.quick_answers import clarification_token, clarifying_options
from agent_control.channels.task_notify import format_task_message
from agent_control.channels.undo_command import can_undo
from agent_control.plans.card import card_keyboard, card_text
from agent_control.text import trim_text as _trim
from agent_control.channels.telegram import TelegramBotApi
from agent_control.schemas import ApprovalStatus, ChannelType, TaskRecord, TaskStatus, channel_chat_id
from agent_control.storage.repositories import ApprovalRepository, PlanRepository


def _approval_inline_keyboard(approval_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": f"approval:{approval_id}:approve"},
                {"text": "Reject", "callback_data": f"approval:{approval_id}:reject"},
            ],
            # One decision for the whole job: a web sign-up asks to go to the page, fill the form and click the button.
            [{"text": "Allow for this task", "callback_data": f"approval:{approval_id}:approve_task"}],
        ]
    }


def _stop_keyboard(task_id: str) -> dict[str, Any]:
    """Under the progress line: one tap stops the task (an edit must carry the keyboard again, or Telegram removes it)."""
    return {"inline_keyboard": [[{"text": "Stop", "callback_data": f"task:{task_id}:cancel"}]]}


def _undo_keyboard(task: TaskRecord) -> dict[str, Any] | None:
    """Under the answer to a move or rename: put the files back. Not offered once it was undone or when nothing was recorded."""
    if not can_undo(task):
        return None
    return {"inline_keyboard": [[{"text": "Undo", "callback_data": f"undo:{task.id}"}]]}


def _claude_code_offer_keyboard(task: TaskRecord) -> dict[str, Any] | None:
    """Yes / No under the question "shall I hand this to Claude Code?", so answering it is one tap (typing still works).

    "No" sends "No thanks", not "no": a bare "no" is one of the words that cancel a task, and declining the offer should end the
    task with what was found, not cancel it.
    """
    offer = task.metadata.get("claude_code_offer")
    if task.status != TaskStatus.CLARIFYING or not isinstance(offer, dict) or offer.get("state") != "pending":
        return None
    return {
        "inline_keyboard": [[
            {"text": "Yes, ask Claude Code", "callback_data": f"answer:{task.id}:yes:{clarification_token(task)}"},
            {"text": "No thanks", "callback_data": f"answer:{task.id}:no:{clarification_token(task)}"},
        ]]
    }


def _options_keyboard(task: TaskRecord) -> dict[str, Any] | None:
    """One button per quick answer under a question. A tap answers exactly as typing the words does (and the typed reply still works)."""
    options = clarifying_options(task)
    if not options:
        return None
    return {"inline_keyboard": [[{"text": text, "callback_data": f"answer:{task.id}:o{index}:{clarification_token(task)}"}] for index, text in enumerate(options)]}


#: Telegram allows an edit about once a second per chat; two seconds keeps well inside that and is
#: still quicker than anyone reads.
PROGRESS_EDIT_INTERVAL_SECONDS = 2.0
#: A task with no bubble to change gets a new message each time it is reported on, and with a live card that is every few seconds.
PROGRESS_MESSAGE_INTERVAL_SECONDS = 25.0
_PROGRESS_STATUSES = {TaskStatus.RUNNING, TaskStatus.RETRYING}
_FINISHED_STATUSES = {TaskStatus.COMPLETED, TaskStatus.BLOCKED, TaskStatus.FAILED, TaskStatus.CANCELLED}


class TelegramTaskNotifier:
    def __init__(
        self, client: TelegramBotApi, approvals: ApprovalRepository | None = None,
        clock: Callable[[], float] = time.monotonic, plans: PlanRepository | None = None,
        logins: Callable[[str], list[dict[str, Any]]] | None = None,
        cards: LiveCards | None = None, shown: dict[str, tuple[float, str]] | None = None, watch_url: str = "",
    ) -> None:
        self.client = client
        self.cards = cards
        # task id -> the logins that task made (accounts.AccountVault.made_by): the person is told them once the answer is sent.
        self.logins = logins
        self._clock = clock
        # Optional: lets the answer that drafted a plan carry the plan, with its Start and Cancel buttons.
        self.plans = plans
        # Optional: lets an AWAITING_APPROVAL notification carry a real
        # Approve/Reject inline keyboard instead of only the plain-text
        # "reply 'approve'" instruction. None (e.g. in tests) just skips it.
        self.approvals = approvals
        # task id -> (time of the last edit, the text shown), so progress can be rate limited and an
        # unchanged line is not sent again (Telegram rejects an edit that changes nothing). The worker makes a notifier for
        # every message, so it gives them one dictionary to share.
        self._progress_shown: dict[str, tuple[float, str]] = {} if shown is None else shown
        self.watch_url = watch_url  # the live page (channels/live_page.py); "" when there is none

    async def notify(self, task: TaskRecord) -> None:
        chat_id = channel_chat_id(task, ChannelType.TELEGRAM)
        if not chat_id:
            return

        message_text = format_task_message(task)
        anchor = task.metadata.get("progress_message_id")
        if self.cards is not None:
            if task.status in _PROGRESS_STATUSES and await self.cards.show(self.client, chat_id, task.id, message_text, with_watch(run_keyboard(task.id), self.watch_url, chat_id), anchor):
                return
            if task.status in _FINISHED_STATUSES:
                await self.cards.close(self.client, chat_id, task.id)
        if task.status in _PROGRESS_STATUSES and anchor:
            # Progress is one bubble that changes, not a new message per step.
            await self._edit_progress(chat_id, anchor, task.id, message_text)
            return
        if task.status in _PROGRESS_STATUSES and self.cards is not None:
            now, last = self._clock(), self._progress_shown.get(task.id)
            if last is not None and (last[1] == message_text or now - last[0] < PROGRESS_MESSAGE_INTERVAL_SECONDS):
                return
            self._progress_shown[task.id] = (now, message_text)

        reply_markup = (
            self._pending_approval_keyboard(task) or _claude_code_offer_keyboard(task) or _options_keyboard(task) or _undo_keyboard(task)
        )
        card = self._plan_card(task)
        if card is not None:
            message_text, reply_markup = card
        await self.client.send_message(chat_id, message_text, reply_markup=reply_markup)
        if anchor and task.status in _FINISHED_STATUSES:
            # The answer is its own message (so the phone buzzes); the progress bubble has done its job.
            self._progress_shown.pop(task.id, None)
            try:
                await self.client.delete_message(chat_id, anchor)
            except Exception:  # noqa: BLE001 - tidying the chat must never lose the answer
                pass

        if task.status == TaskStatus.COMPLETED and self.logins is not None:
            await self._tell_logins(chat_id, task)

        # Send screenshot as separate photo if available
        screenshot_path = _get_screenshot_path(task)
        if screenshot_path and is_unchecked(screenshot_path):
            await self.client.send_message(
                chat_id, f"I did not send the picture: I could not check it for password boxes. It is on the computer: {screenshot_path}"
            )
        elif screenshot_path:
            try:
                caption = f"Screenshot - {_trim(task.objective, 80)}"
                await self.client.send_photo_file(chat_id, screenshot_path, caption)
            except Exception as exc:
                await self.client.send_message(
                    chat_id,
                    "Screenshot was captured, but Telegram photo delivery failed.\n"
                    f"Local file: {screenshot_path}\n"
                    f"Error: {_trim(str(exc), 600)}",
                )

    async def _tell_logins(self, chat_id: str, task: TaskRecord) -> None:
        """An account was made for the person: say the username and the password, once, in a message of its own (it is the person's PC and chat; the model never saw the password)."""
        try:
            made = self.logins(task.id) if self.logins is not None else []
            if not made:
                return
            lines = ["I made you an account, so here is the login:"]
            lines.extend(f"- {entry['host']}: username {entry['username'] or '(none)'}, password {entry['password']}" for entry in made)
            lines.append("You can delete this message once you have saved it; the console's Accounts page keeps the record.")
            await self.client.send_message(chat_id, "\n".join(lines), private=True)  # the audit trail must not keep the password
        except Exception:  # noqa: BLE001 - the answer was already sent; a login that could not be read out is not worth a failure
            return

    def _plan_card(self, task: TaskRecord) -> tuple[str, dict[str, Any] | None] | None:
        """The plan this task drafted, as the message under its answer: the steps (whatever the model wrote around them) and the buttons."""
        plan_id = task.metadata.get("plan_card")
        if self.plans is None or task.status != TaskStatus.COMPLETED or not plan_id:
            return None
        plan = self.plans.get(str(plan_id))
        return (card_text(plan), card_keyboard(plan)) if plan is not None else None

    async def say(self, routing: dict[str, str], text: str, reply_markup: dict[str, Any] | None = None) -> None:
        """A line to the chat a plan belongs to, outside any task: "Step 2 of 5: ...", "The plan is finished". Optionally with buttons."""
        chat_id = routing.get("source_chat_id")
        if chat_id and routing.get("source_channel", ChannelType.TELEGRAM.value) == ChannelType.TELEGRAM.value:
            await self.client.send_message(chat_id, text, reply_markup=reply_markup)

    async def _edit_progress(self, chat_id: str, anchor: Any, task_id: str, text: str) -> None:
        now = self._clock()
        last = self._progress_shown.get(task_id)
        if last is not None and (last[1] == text or now - last[0] < PROGRESS_EDIT_INTERVAL_SECONDS):
            return
        try:
            await self.client.edit_message_text(chat_id, anchor, text, reply_markup=with_watch(_stop_keyboard(task_id), self.watch_url, chat_id))
        except Exception:  # noqa: BLE001 - a missed progress line is not worth failing a task over
            return
        self._progress_shown[task_id] = (now, text)

    def _pending_approval_keyboard(self, task: TaskRecord) -> dict[str, Any] | None:
        if self.approvals is None or task.status != TaskStatus.AWAITING_APPROVAL:
            return None
        pending = [a for a in self.approvals.list_for_task(task.id) if a.status == ApprovalStatus.PENDING]
        if not pending:
            return None
        # The one the task is waiting on, from its own record: a batch is created before the approvals of its calls, so the
        # newest is one call of it, and approving that would not answer the batch.
        waiting = task.metadata.get("operator_pending_batch") or task.metadata.get("operator_pending_call") or {}
        wanted = str(waiting.get("approval_id") or "") if isinstance(waiting, dict) else ""
        return _approval_inline_keyboard(next((item.id for item in pending if item.id == wanted), pending[-1].id))


def _get_screenshot_path(task: TaskRecord) -> str | None:
    for value in (
        task.metadata.get("screenshot_path"),
        _output_value(task, "screenshot_path"),
        task.metadata.get("screenshot_uri"),
        _output_value(task, "screenshot_uri"),
    ):
        path = _path_from_screenshot_value(value)
        if path is not None:
            return str(path)
    return None


def _output_value(task: TaskRecord, key: str) -> str | None:
    result = task.metadata.get("last_tool_result")
    if not isinstance(result, dict):
        return None
    output = result.get("output")
    if isinstance(output, dict) and output.get(key):
        return str(output[key])
    return None


def _path_from_screenshot_value(value: object) -> Path | None:
    if not value:
        return None
    text = str(value)
    if text.startswith("file:///"):
        parsed = urlparse(text)
        raw_path = unquote(parsed.path)
        if raw_path.startswith("/") and len(raw_path) > 3 and raw_path[2] == ":":
            raw_path = raw_path[1:]
        path = Path(raw_path)
    else:
        path = Path(text)
    return path if path.exists() and path.is_file() else None
