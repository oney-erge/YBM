from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from agent_control.channels.base import (
    ACKNOWLEDGMENT_TEXT,
    ChannelUpdateResult,
    answer_status_question,
    approve_latest_pending,
    classify_and_spawn_task,
    route_clarifying_reply,
    status_summary,
)
from agent_control.channels.live_card import run_keyboard, with_watch
from agent_control.orchestration import away
from agent_control.policy.access_modes import ACCESS_GROUPS
from agent_control.config import AppSettings, TelegramConfig
from agent_control.config_sync import read_env_value
from agent_control.egress import tls
from agent_control.channels.responder import ChatResponder
from agent_control.channels.memory import ConversationMemoryService, detect_remember_request
from agent_control.llm.warmup import warm_up
from agent_control.approval_actions import decide_with_children, grant_for_task
from agent_control.channels.profile_facts import describe_pairs, learn_sender_name, profile_pairs, store_profile_facts
from agent_control.channels.account_commands import account_command_reply
from agent_control.channels.undo_command import start_undo, undo_command_reply
from agent_control.channels.quick_answers import clarification_token, clarifying_options
from agent_control.learning_cards import decide as learning_decide
from agent_control.llm.decision import DecisionModelClient
from agent_control.preference_watch import PreferenceWatch
from agent_control.plans.card import card_keyboard, card_text
from agent_control.plans.model import PlanStatus
from agent_control.plans.runner import cancel_plan, pause_plan
from agent_control.channels.chat_commands import chat_command_reply
from agent_control.channels.gaming_command import gaming_command_reply, while_gaming_reply
from agent_control.channels.workflow_commands import workflow_command_reply
from agent_control.llm.classifier import MessageClassifier
from agent_control.orchestration.signals import apply_task_signal, requeue_after_approval_decision
from agent_control.schemas import (
    Attachment,
    ApprovalRequest,
    ApprovalStatus,
    AuditEventType,
    Artifact,
    ArtifactType,
    Capability,
    ChannelType,
    CommandEnvelope,
    InboundMessage,
    MemoryFact,
    MemorySource,
    MessageKind,
    OutboundMessage,
    TaskRecord,
    TaskSignal,
    TaskStatus,
    VoiceAttachment,
    channel_chat_id,
    utc_now,
)
from agent_control.clarification import resume_clarifying_task
from agent_control.error_text import explain_for_user, explain_voice_failure
from agent_control.storage.audit import AuditLogger
from agent_control.storage.repositories import Repositories
from agent_control.observation.screenshot import ScreenshotService
from agent_control.tools.coding_agent import (
    PROVIDERS as CODING_PROVIDERS,
    format_session_status,
    latest_session,
    load_sessions,
    read_log_tail,
    stop_session_process,
)
from agent_control.tools.stt import STTAdapter


def _about_file(path: Path) -> str:
    """What a file sent to the bot is, in a few words, from the file itself: type, pixels for a picture, size.

    A model that cannot see a picture answered "what is this and how big is it?" by trying to read it as text, failing, and offering to
    hand the task to Claude Code. The facts that can be known without looking inside are said up front.
    """
    size = path.stat().st_size
    shown = f"{size} bytes" if size < 1024 else f"{size / 1024:.0f} KB" if size < 1024 * 1024 else f"{size / (1024 * 1024):.1f} MB"
    kind, pixels = path.suffix.lstrip(".").upper(), ""
    try:
        from PIL import Image  # optional: only pictures are opened, and only for their header

        with Image.open(path) as picture:
            kind, pixels = str(picture.format or kind), f", {picture.width}x{picture.height} pixels"
    except Exception:  # noqa: BLE001 - not a picture, or Pillow is not installed: the extension and size are still true
        pass
    return f"[It is a {kind + ' ' if kind else ''}file{pixels}, {shown}.]"


def _preview(value: str | None, limit: int = 240) -> str | None:
    if value is None:
        return None
    return value if len(value) <= limit else f"{value[: limit - 3]}..."


def load_telegram_token(config: TelegramConfig) -> str:
    if config.token:
        return config.token.get_secret_value()
    token = read_env_value(config.token_env)
    if not token:
        raise RuntimeError(f"Telegram token not found in {config.token_env}")
    return token


logger = logging.getLogger(__name__)


class TelegramBotApi:
    def __init__(
        self,
        token: str,
        base_url: str = "https://api.telegram.org",
        audit: AuditLogger | None = None,
    ) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.audit = audit

    async def get_me(self) -> dict[str, Any]:
        """Cheapest possible "is this token real" probe - used by the admin
        console's Connect flow to verify a pasted token before it is written
        to .env, and to show the operator the bot handle it resolved to."""
        data = await self._post("getMe", {})
        return dict(data.get("result", {}))

    async def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        data = await self._post("getUpdates", payload)
        return list(data.get("result", []))

    async def send_message(
        self, chat_id: str | int, text: str, reply_markup: dict[str, Any] | None = None, *, private: bool = False
    ) -> dict[str, Any]:
        """``private``: the text holds a secret (a login made for the person); the audit trail records that it was sent, not what it said."""
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = await self._post("sendMessage", payload)
        self._log_sent(chat_id, kind="private" if private else "text", text=None if private else text, response=data)
        return data

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> dict[str, Any]:
        """The menu shown when the person types "/": (command, one-line description) pairs."""
        return await self._post("setMyCommands", {"commands": [{"command": name, "description": text} for name, text in commands]})

    async def edit_message_text(
        self, chat_id: str | int, message_id: int | str, text: str, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Change the text of a message this bot sent, so a long job updates one bubble. A keyboard must be sent again with each edit."""
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = await self._post("editMessageText", payload)
        self._log_sent(chat_id, kind="edit", text=text, response=data)
        return data

    async def delete_message(self, chat_id: str | int, message_id: int | str) -> dict[str, Any]:
        return await self._post("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def send_chat_action(self, chat_id: str | int, action: str = "typing") -> dict[str, Any]:
        """Show "typing…" in the chat: the quiet way to say "I am on it" without sending a message."""
        return await self._post("sendChatAction", {"chat_id": chat_id, "action": action})

    async def send_photo_file(
        self, chat_id: str | int, path: str, caption: str | None = None, *, reply_markup: dict[str, Any] | None = None, quiet: bool = False
    ) -> dict[str, Any]:
        """``quiet``: the phone does not buzz for it."""
        payload = {"chat_id": str(chat_id)}
        if caption:
            payload["caption"] = caption
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        if quiet:
            payload["disable_notification"] = "true"
        data = await self._upload("sendPhoto", payload, "photo", path)
        self._log_sent(chat_id, kind="photo", caption=caption, path=path, response=data)
        return data

    async def edit_message_picture(
        self, chat_id: str | int, message_id: int | str, path: str, caption: str, *, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Put another picture into a message that has one (editMessageMedia). The keyboard must be given again or Telegram drops it."""
        payload = {"chat_id": str(chat_id), "message_id": str(message_id), "media": json.dumps({"type": "photo", "media": "attach://picture", "caption": caption})}
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        return await self._upload("editMessageMedia", payload, "picture", path)

    async def edit_message_caption(
        self, chat_id: str | int, message_id: int | str, caption: str, *, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "caption": caption}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return await self._post("editMessageCaption", payload)

    async def _upload(self, method: str, payload: dict[str, str], field_name: str, path: str) -> dict[str, Any]:
        url = f"{self.base_url}/bot{self.token}/{method}"
        try:
            with open(path, "rb") as handle:
                async with httpx.AsyncClient(timeout=60, verify=tls()) as client:
                    response = await client.post(url, data=payload, files={field_name: handle})
                    response.raise_for_status()
                    data = response.json()
        except httpx.HTTPError as exc:
            raise _safe_telegram_http_error(method, exc) from None
        if not data.get("ok"):
            raise RuntimeError(f"Telegram Bot API call failed: {method}")
        return data

    async def send_document_file(self, chat_id: str | int, path: str, caption: str | None = None) -> dict[str, Any]:
        payload = {"chat_id": str(chat_id)}
        if caption:
            payload["caption"] = caption
        url = f"{self.base_url}/bot{self.token}/sendDocument"
        try:
            with open(path, "rb") as document:
                async with httpx.AsyncClient(timeout=60, verify=tls()) as client:
                    response = await client.post(url, data=payload, files={"document": document})
                    response.raise_for_status()
                    data = response.json()
        except httpx.HTTPError as exc:
            raise _safe_telegram_http_error("sendDocument", exc) from None
        if not data.get("ok"):
            raise RuntimeError("Telegram Bot API call failed: sendDocument")
        self._log_sent(chat_id, kind="document", caption=caption, path=path, response=data)
        return data

    def _log_sent(
        self,
        chat_id: str | int,
        *,
        kind: str,
        response: dict[str, Any],
        text: str | None = None,
        caption: str | None = None,
        path: str | None = None,
    ) -> None:
        # Durable local record of what YBM actually sent - the E2E runner's
        # truth source, independent of re-reading Telegram's live chat state.
        if self.audit is None:
            return
        result = response.get("result") if isinstance(response.get("result"), dict) else {}
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "kind": kind,
            "telegram_message_id": result.get("message_id"),
        }
        if text is not None:
            payload["text"] = text
        if caption is not None:
            payload["caption"] = caption
        if path is not None:
            payload["path"] = path
        try:
            self.audit.append(AuditEventType.MESSAGE_SENT, actor="telegram_bot_api", payload=payload)
        except Exception:
            # The message already went out to the user - this only means its
            # audit-trail record might be missing, which is worth knowing
            # about given how much this system leans on the audit trail for
            # "what did the agent actually do."
            logger.warning("failed to record MESSAGE_SENT audit event", exc_info=True)

    async def get_file(self, file_id: str) -> dict[str, Any]:
        data = await self._post("getFile", {"file_id": file_id})
        return dict(data.get("result", {}))

    async def download_file(self, file_path: str) -> bytes:
        url = f"{self.base_url}/file/bot{self.token}/{file_path}"
        try:
            async with httpx.AsyncClient(timeout=60, verify=tls()) as client:
                response = await client.get(url)
                response.raise_for_status()
                return response.content
        except httpx.HTTPError as exc:
            raise _safe_telegram_http_error("downloadFile", exc) from None

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        return await self._post("answerCallbackQuery", payload)

    async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/bot{self.token}/{method}"
        try:
            async with httpx.AsyncClient(timeout=60, verify=tls()) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPError as exc:
            raise _safe_telegram_http_error(method, exc) from None
        if not data.get("ok"):
            raise RuntimeError(f"Telegram Bot API call failed: {method}")
        return data


#: Menu shortcuts that mean a sentence the chat already understands.
# What Telegram says an audio file is, as the suffix the file tools and the speech tool know it by, for a recording sent without a file name.
_AUDIO_SUFFIXES = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/ogg": ".ogg",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/flac": ".flac", "audio/aac": ".aac", "audio/webm": ".webm",
}

_COMMANDS_THAT_ARE_SAYINGS = {
    "undo": "undo that", "passwords": "which accounts did you make", "logins": "which accounts did you make", "plan": "show my plan",
}

#: What the "/" menu offers (command, description). Shown by Telegram next to the text box.
BOT_COMMANDS: list[tuple[str, str]] = [
    ("status", "What I am working on"),
    ("tasks", "Recent tasks"),
    ("stop", "Stop what I am doing now"),
    ("away", "Work without asking while I am away"),
    ("back", "Ask me again as usual"),
    ("undo", "Put the last moved files back"),
    ("passwords", "Logins I made for you"),
    ("screenshot", "Show your screen"),
]
#: Added to the menu when plans are on (`plans.enabled`).
PLAN_COMMANDS: list[tuple[str, str]] = [("plan", "Show the plan we are working on")]


def _safe_telegram_http_error(method: str, exc: httpx.HTTPError) -> RuntimeError:
    """Describe a Telegram transport failure without echoing its token URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return RuntimeError(
            f"Telegram Bot API request failed: {method} (HTTP {exc.response.status_code})"
        )
    return RuntimeError(f"Telegram Bot API request failed: {method} ({type(exc).__name__})")


class TelegramPollingRunner:
    def __init__(self, client: TelegramBotApi, intake: "TelegramIntakeService") -> None:
        self.client = client
        self.intake = intake
        intake.defer_summary = True  # this loop runs what is kept for after the reply

    async def poll_once(self, offset: int | None = None, timeout: int = 30) -> tuple[int | None, list[ChannelUpdateResult]]:
        updates = await self.client.get_updates(offset=offset, timeout=timeout)
        results: list[ChannelUpdateResult] = []
        next_offset = offset
        for update in updates:
            update_id = update.get("update_id")
            try:
                result = await self.intake.handle_update_async(update)
                results.append(result)
                if result.outbound_message and result.outbound_message.text:
                    await self.client.send_message(result.outbound_message.chat_id, result.outbound_message.text)
                if result.outbound_message and result.outbound_message.artifact_ids:
                    await self._send_artifacts(result.outbound_message)
                await self.intake.run_after_reply()
            except Exception as exc:
                if self.intake.audit:
                    self.intake.audit.append(
                        AuditEventType.ERROR,
                        actor="telegram_polling",
                        payload={
                            "error": "update_processing_failed",
                            "update_id": update_id,
                            "reason": str(exc),
                        },
                    )
            finally:
                if isinstance(update_id, int):
                    next_offset = update_id + 1
        return next_offset, results

    async def _send_artifacts(self, outbound_message: "OutboundMessage") -> None:
        for artifact_id in outbound_message.artifact_ids:
            artifact = self.intake.repositories.artifacts.get(artifact_id)
            if artifact and artifact.type == ArtifactType.SCREENSHOT and artifact.uri:
                await self.client.send_photo_file(outbound_message.chat_id, artifact.uri, artifact.content_preview)
            elif artifact and artifact.uri:
                await self.client.send_document_file(outbound_message.chat_id, artifact.uri, artifact.content_preview)


class TelegramAdapter:
    """Implements the `ChannelAdapter` Protocol (channels/base.py,
    docs/archive/UI_UX_AUDIT.md Phase 16): the intake half of Telegram support -
    raw webhook JSON in, `ChannelUpdateResult` out. A future channel's
    adapter (WhatsApp/Discord/...) implements the same shape."""

    channel: ChannelType = ChannelType.TELEGRAM

    def __init__(self, config: TelegramConfig, audit: AuditLogger | None = None) -> None:
        self.config = config
        self.audit = audit

    def normalize_update(self, update: dict[str, Any]) -> ChannelUpdateResult:
        if "callback_query" in update:
            return self._normalize_callback(update["callback_query"], update)
        if "message" in update:
            return self._normalize_message(update["message"], update)
        return ChannelUpdateResult(authorized=False, denial_reason="unsupported_update")

    def _normalize_message(self, message: dict[str, Any], raw_update: dict[str, Any]) -> ChannelUpdateResult:
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")

        text = self._message_text(message)
        allowed, reason = self._authorization_decision(user_id, chat_id)
        if not allowed:
            self._audit_telegram_access(False, reason, user_id, chat_id, text, message)
            return ChannelUpdateResult(authorized=False, denial_reason="unauthorized")

        voice = message.get("voice")
        photo = message.get("photo")
        document = message.get("document")
        # A recording sent as a file ("audio" to Telegram: an mp3, a wav, an m4a) is a file like any other. It was ignored: no text, no task, no reply.
        audio = message.get("audio")
        kind = MessageKind.VOICE if voice else MessageKind.IMAGE if photo else MessageKind.DOCUMENT if (document or audio) else MessageKind.TEXT
        attachments = []
        if isinstance(photo, list) and photo:
            # Telegram sends every size of a photo; the biggest one is the picture.
            best = max((item for item in photo if isinstance(item, dict)), key=lambda item: (item.get("file_size") or 0, item.get("width") or 0), default=None)
            if best and best.get("file_id"):
                attachments.append(Attachment(
                    kind=MessageKind.IMAGE, file_id=best.get("file_id"), file_name=f"photo_{message.get('message_id')}.jpg",
                    mime_type="image/jpeg", size_bytes=best.get("file_size"),
                ))
        elif isinstance(document, dict) and document.get("file_id"):
            attachments.append(Attachment(
                kind=MessageKind.DOCUMENT, file_id=document.get("file_id"), file_name=document.get("file_name"),
                mime_type=document.get("mime_type"), size_bytes=document.get("file_size"),
            ))
        elif isinstance(audio, dict) and audio.get("file_id"):
            mime = str(audio.get("mime_type") or "")
            suffix = _AUDIO_SUFFIXES.get(mime.lower(), ".audio")
            attachments.append(Attachment(
                kind=MessageKind.DOCUMENT, file_id=audio.get("file_id"), file_name=audio.get("file_name") or f"audio_{message.get('message_id')}{suffix}",
                mime_type=mime or None, size_bytes=audio.get("file_size"),
            ))
        if voice:
            attachments.append(
                VoiceAttachment(
                    file_id=voice.get("file_id"),
                    duration_seconds=voice.get("duration"),
                    mime_type=voice.get("mime_type"),
                    size_bytes=voice.get("file_size"),
                    metadata={"file_unique_id": voice.get("file_unique_id")},
                )
            )

        inbound = InboundMessage(
            id=f"telegram_{message.get('message_id')}",
            channel=ChannelType.TELEGRAM,
            kind=kind,
            sender_id=str(user_id),
            chat_id=str(chat_id),
            text=text,
            attachments=attachments,
            raw=raw_update,
        )

        spoken = _COMMANDS_THAT_ARE_SAYINGS.get(text.strip().split()[0].removeprefix("/").split("@", 1)[0].lower()) if text and text.startswith("/") and len(text.split()) == 1 else None
        if spoken is not None:
            # "/undo" and "/passwords" are menu shortcuts for sentences the chat already understands.
            inbound = inbound.model_copy(update={"text": spoken})
            text = spoken
        elif text and text.startswith("/"):
            command = self._command_from_text(text, inbound)
            return ChannelUpdateResult(authorized=True, inbound_message=inbound, command=command)

        if self.audit:
            self.audit.append(
                AuditEventType.MESSAGE_RECEIVED,
                actor=f"telegram:user:{user_id}",
                correlation_id=inbound.correlation_id,
                payload={
                    "message_id": inbound.id,
                    "kind": inbound.kind.value,
                    "sender_id": inbound.sender_id,
                    "chat_id": inbound.chat_id,
                    "text": text,
                    "text_preview": _preview(text),
                    "has_forward_origin": "forward_origin" in message or "forward_from" in message,
                    "forward_origin": message.get("forward_origin") or message.get("forward_from"),
                },
            )
        return ChannelUpdateResult(authorized=True, inbound_message=inbound)

    def _normalize_callback(self, callback: dict[str, Any], raw_update: dict[str, Any]) -> ChannelUpdateResult:
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")

        allowed, reason = self._authorization_decision(user_id, chat_id)
        if not allowed:
            self._audit_telegram_access(False, reason, user_id, chat_id, None, callback)
            return ChannelUpdateResult(authorized=False, denial_reason="unauthorized")

        data = callback.get("data") or ""
        payload = self._parse_callback_data(data)
        command = CommandEnvelope(
            type="telegram.callback",
            source=f"telegram:{user_id}",
            payload={**payload, "callback_query_id": callback.get("id"), "raw": raw_update},
        )
        return ChannelUpdateResult(authorized=True, command=command)

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str | None:
        value = message.get("text") or message.get("caption")
        return str(value) if value is not None else None

    def _authorization_decision(self, user_id: int | None, chat_id: int | None) -> tuple[bool, str]:
        if not self.config.enabled:
            return False, "telegram_disabled"
        has_user_allowlist = bool(self.config.allowed_user_ids)
        has_chat_allowlist = bool(self.config.allowed_chat_ids)
        if not has_user_allowlist and not has_chat_allowlist:
            return False, "allowlist_empty"
        if has_user_allowlist and user_id not in self.config.allowed_user_ids:
            return False, "user_not_allowed"
        if has_chat_allowlist and chat_id not in self.config.allowed_chat_ids:
            return False, "chat_not_allowed"
        return True, "allowed"

    def _command_from_text(self, text: str, inbound: InboundMessage) -> CommandEnvelope:
        parts = text.strip().split()
        command = parts[0].removeprefix("/").split("@", 1)[0].lower()
        return CommandEnvelope(
            type="telegram.command",
            source=f"telegram:{inbound.sender_id}",
            correlation_id=inbound.correlation_id,
            payload={
                "command": command,
                "args": parts[1:],
                "chat_id": inbound.chat_id,
                "message_id": inbound.id,
            },
        )

    @staticmethod
    def _parse_callback_data(data: str) -> dict[str, Any]:
        parts = data.split(":")
        if len(parts) == 3 and parts[0] == "approval":
            return {"kind": "approval", "approval_id": parts[1], "decision": parts[2]}
        if len(parts) == 3 and parts[0] == "task":
            return {"kind": "task", "task_id": parts[1], "action": parts[2]}
        if len(parts) in (3, 4) and parts[0] == "answer" and parts[2] in {"yes", "no"}:
            return {"kind": "answer", "task_id": parts[1], "answer": parts[2], "question_token": parts[3] if len(parts) == 4 else ""}
        if len(parts) in (3, 4) and parts[0] == "answer" and parts[2][:1] == "o" and parts[2][1:].isdigit():
            return {"kind": "answer", "task_id": parts[1], "option": int(parts[2][1:]), "question_token": parts[3] if len(parts) == 4 else ""}
        if len(parts) == 3 and parts[0] == "plan" and parts[2] in {"start", "resume", "pause", "cancel"}:
            return {"kind": "plan", "plan_id": parts[1], "action": parts[2]}
        if len(parts) == 4 and parts[0] == "learn" and parts[1] in {"s", "p"} and parts[3] in {"k", "d"}:
            return {"kind": "learn", "what": parts[1], "id": parts[2], "keep": parts[3] == "k"}
        if len(parts) == 2 and parts[0] == "undo":
            return {"kind": "undo", "task_id": parts[1]}
        return {"kind": "unknown", "data": data}

    def _audit_telegram_access(
        self,
        allowed: bool,
        reason: str,
        user_id: int | None,
        chat_id: int | None,
        text: str | None,
        raw: dict[str, Any],
    ) -> None:
        if self.audit:
            self.audit.append(
                AuditEventType.TELEGRAM_ACCESS_DECISION,
                actor="telegram",
                payload={
                    "allowed": allowed,
                    "reason": reason,
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "telegram_enabled": self.config.enabled,
                    "allowed_user_ids": self.config.allowed_user_ids,
                    "allowed_chat_ids": self.config.allowed_chat_ids,
                    "text_preview": _preview(text),
                    "message_id": raw.get("message_id") or raw.get("id"),
                },
            )


class TelegramIntakeService:
    def __init__(
        self,
        adapter: TelegramAdapter,
        repositories: Repositories,
        audit: AuditLogger,
        settings: AppSettings | None = None,
        bot_api: TelegramBotApi | None = None,
        stt: STTAdapter | None = None,
        screenshot_service: ScreenshotService | None = None,
        classifier: MessageClassifier | None = None,
        responder: ChatResponder | None = None,
        memory_service: ConversationMemoryService | None = None,
    ) -> None:
        self.adapter = adapter
        self.repositories = repositories
        self.audit = audit
        self.settings = settings
        self.bot_api = bot_api
        self.stt = stt
        self.screenshot_service = screenshot_service
        self.classifier = classifier
        self.responder = responder
        self.memory_service = memory_service or ConversationMemoryService(repositories)
        # Set per callback by _apply_callback, read once at the answer site.
        # Updates are handled one at a time by the polling loop, so this never
        # spans two presses.
        self._callback_ack: str | None = None
        # Looks at answered chat messages in the background; kept so they are not collected before they finish.
        self._background: set[asyncio.Future[bool]] = set()
        # Work that is only worth doing once the reply is on its way (the conversation summary): run by the polling loop right after it sends.
        self._after_reply: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        # Set by the polling loop, which runs the after-reply work: with no loop to run it (a test, a caller that handles one update) the summary is written inline, as it was.
        self.defer_summary = False
        # (chat id, message id, text, keyboard) to show again once a button has been handled: the plan card after a tap.
        self._callback_edit: tuple[str, Any, str, dict[str, Any] | None] | None = None

    def handle_update(self, update: dict[str, Any]) -> ChannelUpdateResult:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.handle_update_async(update))
        raise RuntimeError("handle_update cannot run inside an active event loop; use handle_update_async")

    async def handle_update_async(self, update: dict[str, Any]) -> ChannelUpdateResult:
        result = self.adapter.normalize_update(update)
        if not result.authorized:
            return result

        if result.inbound_message:
            conversation_id = self.repositories.conversations.get_or_create(
                result.inbound_message.channel,
                result.inbound_message.chat_id,
            )
            inbound = result.inbound_message
            if inbound.kind in (MessageKind.IMAGE, MessageKind.DOCUMENT):
                try:
                    inbound = await self._receive_files(inbound)
                except Exception as exc:
                    self.audit.append(
                        AuditEventType.ERROR, actor=f"telegram:user:{inbound.sender_id}", correlation_id=inbound.correlation_id,
                        payload={"error": "file_download_failed", "message_id": inbound.id, "reason": str(exc)},
                    )
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=self._out(inbound.chat_id, str(exc)))
            if inbound.kind == MessageKind.VOICE and not inbound.text:
                # Quiet signs of life first: the language model starts loading while the audio is transcribed, and "typing" shows.
                self._start_warming()
                await self._say_typing(inbound.chat_id)
                try:
                    inbound = await self._transcribe_voice(inbound)
                    await self._echo_heard(inbound)
                except Exception as exc:
                    self.audit.append(
                        AuditEventType.ERROR,
                        actor=f"telegram:user:{inbound.sender_id}",
                        correlation_id=inbound.correlation_id,
                        payload={
                            "error": "voice_transcription_failed",
                            "message_id": inbound.id,
                            "reason": str(exc),
                        },
                    )
                    return ChannelUpdateResult(
                        authorized=True,
                        inbound_message=inbound,
                        # Was f"Voice transcription failed: {exc}", which sent
                        # "RuntimeError: STT adapter is disabled" to a person -
                        # and called a feature being switched off a failure.
                        outbound_message=self._out(inbound.chat_id, explain_voice_failure(exc)),
                    )
            if not self.repositories.messages.try_create(inbound, conversation_id):
                return ChannelUpdateResult(authorized=True, inbound_message=inbound)
            if result.command is None and inbound.text:
                # First, before the memory update below (a model call that can queue behind the running task for
                # tens of seconds) and before the clarifying check: "how's it going?" is answered at once from the
                # task's record, and must not be swallowed as the answer to a question.
                status_answer = answer_status_question(self.repositories, inbound, conversation_id)
                if status_answer is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=status_answer)
            if inbound.text:
                self._start_warming()
                # The first sign of life, before any model call: "typing" shows within a second, not after the conversation summary was written.
                asyncio.ensure_future(self._say_typing(inbound.chat_id))
            if inbound.text:
                await self._update_conversation_memory(conversation_id, inbound.text)
            try:
                learn_sender_name(self.repositories, inbound.raw)
            except Exception:  # noqa: BLE001 - knowing the name is a convenience, never a reason to drop a message
                logger.warning("could not remember the sender's name", exc_info=True)

            if result.command is None:
                plain_response = self._plain_text_command_response(inbound)
                if plain_response is not None:
                    return ChannelUpdateResult(
                        authorized=True,
                        inbound_message=inbound,
                        outbound_message=plain_response,
                    )
                gaming_reply = gaming_command_reply(self.repositories, inbound, localdeploy_url=self._model_server_url())
                if gaming_reply is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=gaming_reply)
                undo_reply = undo_command_reply(self.repositories, self.audit, inbound, conversation_id)
                if undo_reply is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=undo_reply)
                account_reply = account_command_reply(self.settings.secrets if self.settings is not None else None, self.audit, inbound)
                if account_reply is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=account_reply)
                workflow_reply = workflow_command_reply(self.repositories, self.audit, inbound, conversation_id)
                if workflow_reply is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=workflow_reply)
                command_reply = chat_command_reply(self.repositories, inbound, conversation_id)
                if command_reply is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=command_reply)
                clarify_response = await route_clarifying_reply(self.repositories, self.audit, inbound, conversation_id, self.settings)
                if clarify_response is not None:
                    return ChannelUpdateResult(
                        authorized=True,
                        inbound_message=inbound,
                        outbound_message=clarify_response,
                    )
                if inbound.text and re.match(r"(?is)^new\s*:\s*\S", inbound.text.strip()):
                    inbound = inbound.model_copy(update={"text": re.sub(r"(?is)^new\s*:\s*", "", inbound.text.strip(), count=1)})
                gaming_hold = while_gaming_reply(inbound)  # a message that needs the model waits while the person is gaming
                if gaming_hold is not None:
                    return ChannelUpdateResult(authorized=True, inbound_message=inbound, outbound_message=gaming_hold)
                answered = await classify_and_spawn_task(
                    inbound, conversation_id,
                    repositories=self.repositories, audit=self.audit,
                    classifier=self.classifier, responder=self.responder, settings=self.settings,
                    send_progress=self._send_progress,
                    before_task=(lambda: self._summary_before_task(conversation_id)) if self.defer_summary else None,
                )
                self._watch_for_a_preference(inbound, answered)
                return answered

        if result.command:
            self._callback_ack = None
            self._callback_edit = None
            signal = self._apply_command(result.command)
            outbound = self._command_response(result.command, signal)
            if result.command.type == "telegram.callback" and self.bot_api:
                callback_query_id = result.command.payload.get("callback_query_id")
                if callback_query_id:
                    try:
                        # Pass the note through. Telegram shows this as a toast
                        # on the button press - the only channel that can tell
                        # the operator whether the tap did anything, since
                        # _command_response() never builds a reply for callbacks.
                        await self.bot_api.answer_callback_query(
                            callback_query_id, text=self._callback_ack
                        )
                    except Exception:
                        # The decision was already recorded (_apply_callback already
                        # wrote it); this only stops the button's loading spinner,
                        # so a failure here shouldn't surface as a handling error.
                        logger.warning("failed to answer Telegram callback query", exc_info=True)
                if self._callback_edit is not None:
                    chat_id, message_id, text, keyboard = self._callback_edit
                    try:
                        tapped = (result.command.payload.get("raw") or {}).get("callback_query", {}).get("message") or {}
                        edit = self.bot_api.edit_message_caption if tapped.get("photo") else self.bot_api.edit_message_text
                        await edit(chat_id, message_id, text, reply_markup=keyboard)
                    except Exception:  # noqa: BLE001 - the tap was handled; a card that is not redrawn is not worth an error
                        logger.debug("failed to redraw the plan card", exc_info=True)
            return ChannelUpdateResult(
                authorized=True,
                inbound_message=result.inbound_message,
                command=result.command,
                signal=signal,
                outbound_message=outbound,
            )

        return result

    def _model_server_url(self) -> str | None:
        """Where the default model is served (LocalDeploy), for the commands that ask it to do something."""
        if self.settings is None:
            return None
        profile = self.settings.llm.profiles.get(self.settings.llm.default_profile)
        return profile.base_url if profile else None

    def _start_warming(self) -> None:
        """Fire and forget: loads an idle local model while the message is routed (llm/warmup.py). Once per message."""
        if self.settings is None or not getattr(self.settings.llm, "warm_on_message", False):
            return
        current = getattr(self, "_warming", None)
        if current is not None and not current.done():
            return
        self._warming = asyncio.ensure_future(warm_up(self.settings))

    async def _say_typing(self, chat_id: str) -> None:
        if self.bot_api is None:
            return
        try:
            await self.bot_api.send_chat_action(chat_id, "typing")
        except Exception:  # noqa: BLE001 - a missing "typing" is not worth losing the message
            pass

    async def _echo_heard(self, inbound: InboundMessage) -> None:
        """Say what the voice note was heard as, before anything is done with it."""
        config = self.adapter.config
        if self.bot_api is None or not getattr(config, "echo_voice_transcript", True) or not inbound.text:
            return
        try:
            await self.bot_api.send_message(inbound.chat_id, f"I heard: {inbound.text}")
        except Exception:  # noqa: BLE001 - the echo is a courtesy
            pass

    async def _receive_files(self, inbound: InboundMessage) -> InboundMessage:
        """Save the photos and files a message carries into the inbox and tell the task where they are.

        The task's text becomes the caption (if any) plus one line per file with its path, which is all the model and the tools need:
        the inbox is readable by the file and document tools.
        """
        files = [item for item in inbound.attachments if item.kind in (MessageKind.IMAGE, MessageKind.DOCUMENT) and item.file_id]
        if not files:
            return inbound
        if self.bot_api is None:
            raise RuntimeError("I cannot take files here: the Telegram connection is not set up for downloads.")
        config = self.adapter.config
        limit = int(getattr(config, "max_file_mb", 20)) * 1024 * 1024
        day_dir = Path(getattr(config, "inbox_dir", ".agent_control/inbox")).expanduser().resolve() / inbound.received_at.strftime("%Y-%m-%d")
        saved: list[Path] = []
        for item in files:
            if item.size_bytes and item.size_bytes > limit:
                raise RuntimeError(f"That file is {item.size_bytes // (1024 * 1024)} MB; Telegram only lets me take files up to {limit // (1024 * 1024)} MB.")
            info = await self.bot_api.get_file(item.file_id or "")
            remote = str(info.get("file_path") or "")
            if not remote:
                raise RuntimeError("Telegram would not give me that file. Try sending it again.")
            data = await self.bot_api.download_file(remote)
            name = re.sub(r"[^A-Za-z0-9._ -]+", "_", item.file_name or Path(remote).name).strip(" .") or "file"
            day_dir.mkdir(parents=True, exist_ok=True)
            target = day_dir / f"{inbound.received_at.strftime('%H%M%S')}_{name}"
            counter = 1
            while target.exists():
                counter += 1
                target = day_dir / f"{inbound.received_at.strftime('%H%M%S')}_{counter}_{name}"
            target.write_bytes(data)
            saved.append(target)
        noun = "a picture" if all(item.kind == MessageKind.IMAGE for item in files) else "a file"
        lines = "\n".join(f"[The user sent {noun}: {path}]\n{_about_file(path)}" for path in saved)
        text = f"{inbound.text}\n{lines}" if inbound.text else f"Here is {noun}.\n{lines}"
        return inbound.model_copy(update={"text": text})

    async def _update_conversation_memory(self, conversation_id: str, text: str) -> None:
        if not self.defer_summary:
            await self.memory_service.update_from_user_message(conversation_id, text)
            return
        await self.memory_service.update_from_user_message(conversation_id, text, summarize=False)
        self._after_reply.append((conversation_id, lambda: self.memory_service.refresh_summary(conversation_id)))

    async def _summary_before_task(self, conversation_id: str) -> None:
        """A message that turned out to be a task: its summary is written now, not after a reply there will not be."""
        mine = [work for conversation, work in self._after_reply if conversation == conversation_id]
        self._after_reply = [(conversation, work) for conversation, work in self._after_reply if conversation != conversation_id]
        for work in mine:
            await work()

    async def run_after_reply(self) -> None:
        """Do what was kept for after the reply, once: each item may fail without affecting the others or the message that was answered."""
        pending, self._after_reply = self._after_reply, []
        for _conversation_id, work in pending:
            try:
                await work()
            except Exception:  # noqa: BLE001
                logger.warning("work after a reply failed", exc_info=True)

    async def _transcribe_voice(self, inbound: InboundMessage) -> InboundMessage:
        if self.bot_api is None or self.stt is None:
            raise RuntimeError("voice transcription is not configured")
        voice = next((attachment for attachment in inbound.attachments if isinstance(attachment, VoiceAttachment)), None)
        if voice is None or not voice.file_id:
            raise RuntimeError("voice file id is missing")

        file_info = await self.bot_api.get_file(voice.file_id)
        file_path = file_info.get("file_path")
        if not file_path:
            raise RuntimeError("Telegram did not return a voice file path")

        audio = await self.bot_api.download_file(file_path)
        transcript = await self.stt.transcribe(
            audio,
            file_name=file_path.rsplit("/", 1)[-1],
            mime_type=voice.mime_type,
        )
        text = transcript.text.strip()
        if not text:
            raise RuntimeError("voice transcript was empty")

        updated_attachments = [
            attachment.model_copy(update={"transcript": text}) if isinstance(attachment, VoiceAttachment) else attachment
            for attachment in inbound.attachments
        ]
        self.audit.append(
            AuditEventType.MESSAGE_RECEIVED,
            actor=f"telegram:user:{inbound.sender_id}",
            correlation_id=inbound.correlation_id,
            payload={
                "message_id": inbound.id,
                "kind": MessageKind.VOICE.value,
                "sender_id": inbound.sender_id,
                "chat_id": inbound.chat_id,
                "text": text,
                "text_preview": _preview(text),
                "voice_file_id": voice.file_id,
                "voice_transcribed": True,
                "transcription": transcript.model_dump(mode="json"),
            },
        )
        return inbound.model_copy(update={"text": text, "attachments": updated_attachments})

    async def _send_progress(self, chat_id: str, text: str) -> str | None:
        """Say "I am on it". The first acknowledgment is the typing indicator, not a message: it
        disappears by itself. "On it" is a real message and its id is returned, because every later
        progress update edits that one bubble."""
        if self.bot_api is None:
            return None
        try:
            if text == ACKNOWLEDGMENT_TEXT:
                await self.bot_api.send_chat_action(chat_id, "typing")
                return None
            sent = await self.bot_api.send_message(chat_id, text)
            result = sent.get("result") if isinstance(sent, dict) else None
            message_id = result.get("message_id") if isinstance(result, dict) else None
            return str(message_id) if message_id is not None else None
        except Exception as exc:
            self.audit.append(
                AuditEventType.ERROR,
                actor="telegram_progress",
                payload={"error": "progress_send_failed", "reason": str(exc), "chat_id": chat_id},
            )
        return None

    def _apply_command(self, command: CommandEnvelope) -> TaskSignal | None:
        payload = command.payload
        if command.type == "telegram.callback":
            return self._apply_callback(payload, command.source)

        name = payload.get("command")
        args = payload.get("args") or []
        if name in {"pause", "resume", "cancel"} and args:
            return self._create_task_signal(args[0], name, command.source, payload)
        return None

    def _command_response(self, command: CommandEnvelope, signal: TaskSignal | None) -> OutboundMessage | None:
        if command.type != "telegram.command":
            return None
        payload = command.payload
        name = payload.get("command")
        chat_id = str(payload.get("chat_id"))
        args = payload.get("args") or []

        if name == "status":
            return self._out(chat_id, status_summary(self.repositories))
        if name == "away":
            return self._out(chat_id, self._go_away(chat_id, args))
        if name == "back":
            return self._out(chat_id, "Away mode is off. I ask again as before." if away.stop(chat_id) else "Away mode was not on.")
        if name == "agents":
            return self._out(chat_id, self._agents_summary())
        if name == "tasks":
            tasks = self.repositories.tasks.list_recent(10)
            if not tasks:
                return self._out(chat_id, "No tasks found.")
            lines = [f"{task.id} | {task.status.value} | {task.objective[:80]}" for task in tasks]
            return self._out(chat_id, "\n".join(lines))
        if name == "task" and args:
            task = self.repositories.tasks.get(args[0])
            if not task:
                return self._out(chat_id, f"Task not found: {args[0]}")
            return self._out(chat_id, f"{task.id}\nstatus: {task.status.value}\nobjective: {task.objective}")
        if name == "logs" and args:
            events = self.repositories.audit.list_for_task(args[0])[-10:]
            if not events:
                return self._out(chat_id, f"No logs found for {args[0]}.")
            lines = [f"{event.created_at.isoformat()} | {event.type.value} | {event.actor}" for event in events]
            return self._out(chat_id, "\n".join(lines))
        if name == "screenshot":
            policy = self.settings.capabilities.get(Capability.DESKTOP_SCREENSHOT) if self.settings else None
            enabled = bool(policy and policy.enabled)
            if not enabled:
                return self._out(
                    chat_id,
                    "Screenshots are turned off. Enable them in the admin console under "
                    "Access > desktop.screenshot, and set adapters.desktop.screenshot_enabled: "
                    "true in config/config.yaml - both are required.",
                )
            if not self.screenshot_service:
                return self._out(
                    chat_id,
                    "Screenshots are allowed by policy, but capture is not set up on this "
                    "machine. Set adapters.desktop.screenshot_enabled: true in "
                    "config/config.yaml, then restart the stack.",
                )
            try:
                artifact = self.screenshot_service.capture()
            except Exception as exc:
                # Same class of leak as the voice reply above.
                return self._out(chat_id, f"I couldn't take the screenshot. {explain_for_user(exc)}")
            return OutboundMessage(
                channel=ChannelType.TELEGRAM,
                chat_id=chat_id,
                text="Screenshot captured.",
                artifact_ids=[artifact.id],
            )
        if name == "stop":
            # No task id to type: the task of this chat that is working now.
            running = next(
                (t for t in self.repositories.tasks.list_recent(20)
                 if str(t.metadata.get("source_chat_id") or "") == chat_id
                 and t.status in {TaskStatus.RECEIVED, TaskStatus.INTERPRETING, TaskStatus.PLANNED, TaskStatus.RUNNING, TaskStatus.RETRYING,
                                  TaskStatus.AWAITING_APPROVAL, TaskStatus.CLARIFYING}),
                None,
            )
            if running is None:
                return self._out(chat_id, "Nothing is running.")
            self._create_task_signal(running.id, "cancel", f"telegram:{chat_id}", {})
            return self._out(chat_id, f"Stopping: {running.objective[:100]}")
        if name in {"pause", "resume", "cancel"}:
            if signal:
                return self._out(chat_id, f"{name} signal recorded for {signal.task_id}.")
            return self._out(chat_id, f"Usage: /{name} <task_id>")
        return None

    def _remember_from_message(self, inbound: InboundMessage) -> OutboundMessage | None:
        content = detect_remember_request(inbound.text or "")
        if content is None:
            return None
        pairs = profile_pairs(content)
        if pairs:
            store_profile_facts(self.repositories, pairs)
            return self._out(inbound.chat_id, f"Got it, I'll remember {describe_pairs(pairs)}.")
        self.repositories.memory_facts.create(
            MemoryFact(category="user_note", content=content, source=MemorySource.USER_STATED)
        )
        return self._out(inbound.chat_id, f"Got it, I'll remember: {content}")

    def _plain_text_command_response(self, inbound: InboundMessage) -> OutboundMessage | None:
        # "Remember that ..." (docs/archive/UI_UX_AUDIT.md Phase 15) is checked here,
        # at the runtime level, before the LLM classifier ever sees the
        # message - provenance is decided by the runtime, never selectable
        # by the model, same guarantee task_derived facts already have via
        # memory.manage. Same precedence as every other plain-text command:
        # it wins even while a clarification is pending (see the caller).
        remember_response = self._remember_from_message(inbound)
        if remember_response is not None:
            return remember_response
        text = (inbound.text or "").strip().lower()
        if text in {"approve", "approved", "approve it", "yes approve", "yes, approve"}:
            return approve_latest_pending(self.repositories, self.audit, inbound)
        if text in {"status", "task status", "tasks status", "what is the status"}:
            return self._out(inbound.chat_id, status_summary(self.repositories))
        if text in {"tasks", "list tasks", "show tasks"}:
            tasks = self.repositories.tasks.list_recent(10)
            if not tasks:
                return self._out(inbound.chat_id, "No tasks found.")
            lines = [f"{task.id} | {task.status.value} | {task.objective[:80]}" for task in tasks]
            return self._out(inbound.chat_id, "\n".join(lines))
        agent_reply = self._coding_agent_fast_reply(text)
        if agent_reply is not None:
            return self._out(inbound.chat_id, agent_reply)
        return None

    # Deterministic coding-agent queries answered straight from session files,
    # so "what is codex doing" works instantly even when every LLM is down.
    _CODING_ALIASES = {"codex": "codex", "claude": "claude_code", "copilot": "github_copilot"}
    _CODING_STATUS_MARKERS = (
        "status", "doing", "done", "finished", "finish", "progress", "update",
        "up to", "how is", "how's", "going", "say", "output", "working",
    )
    _CODING_STOP_MARKERS = ("stop", "kill", "abort", "terminate")

    def _coding_agent_fast_reply(self, text: str) -> str | None:
        if not text or len(text) > 120 or self.settings is None:
            return None
        provider = next(
            (canonical for alias, canonical in self._CODING_ALIASES.items() if alias in text),
            None,
        )
        if provider is None:
            return None
        session_root = self.settings.adapters.coding_agent.session_root
        if any(marker in text for marker in self._CODING_STOP_MARKERS):
            session = latest_session(session_root, provider=provider)
            if session is None or session.get("status") != "running":
                return f"No running {provider} session to stop."
            stop_session_process(session)
            return f"Stop requested for {provider} session {session.get('session_id')}. A final report follows once it exits."
        if any(marker in text for marker in self._CODING_STATUS_MARKERS) or text.strip() == provider:
            session = latest_session(session_root, provider=provider)
            if session is None:
                return f"No {provider} sessions have run yet."
            log_tail = read_log_tail(str(session.get("log_path") or ""))
            return format_session_status(session, log_tail=log_tail)[:3900]
        return None

    def _go_away(self, chat_id: str, args: list[str]) -> str:
        """/away [hours]: say until when, what will still be asked, and whether pictures are on."""
        config = self.settings.channels.telegram if self.settings is not None else TelegramConfig()
        try:
            hours = min(max(float(str(args[0]).rstrip("h")), 0.25), 72.0) if args else config.away_hours
        except ValueError:
            return "Say how many hours, for example /away 6."
        until = away.start(chat_id, hours).until.astimezone()
        groups = [ACCESS_GROUPS[name].label for name in config.away_groups if name in ACCESS_GROUPS]
        used = (
            f"Used without asking: {', '.join(groups)}." if groups
            else "Actions that need an approval still ask: choose the groups once in channels.telegram.away_groups."
        )
        pictures = "Live pictures are on." if config.live_card else "Live pictures are off (channels.telegram.live_card)."
        return (
            f"Away mode until {until:%H:%M on %A}. I will not stop to ask, and I never spend money without your yes. {used} "
            f"The computer and its screen stay awake. {pictures} /back ends it, and so does using the mouse or keyboard."
        )

    def _agents_summary(self) -> str:
        if self.settings is None:
            return "Coding agent sessions are not configured."
        sessions = load_sessions(self.settings.adapters.coding_agent.session_root, limit=8)
        if not sessions:
            return "No coding agent sessions yet. Providers: " + ", ".join(CODING_PROVIDERS)
        lines = ["Recent coding sessions:"]
        for session in sessions:
            lines.append(
                f"- {session.get('provider')} | {session.get('status')} | {session.get('session_id')} | "
                f"{str(session.get('prompt') or '')[:60]}"
            )
        return "\n".join(lines)

    @staticmethod
    def _out(chat_id: str, text: str) -> OutboundMessage:
        return OutboundMessage(channel=ChannelType.TELEGRAM, chat_id=chat_id, text=text)

    def _stale_approval_note(self, approval: ApprovalRequest | None) -> str:
        """Say why a button press did nothing, in the operator's terms."""
        if approval is None:
            return "That approval is no longer available."
        if approval.status in (ApprovalStatus.APPROVED, ApprovalStatus.CONSUMED):
            return "Already approved - this button was from an earlier step."
        if approval.status == ApprovalStatus.REJECTED:
            return "Already rejected - this button was from an earlier step."
        if approval.status == ApprovalStatus.EXPIRED:
            return "That approval expired. Send the request again."
        return f"No longer actionable (status: {approval.status.value})."

    def _apply_callback(self, payload: dict[str, Any], actor: str) -> TaskSignal | None:
        if payload.get("kind") == "approval":
            approval_id = str(payload.get("approval_id") or "")
            approval = self.repositories.approvals.get(approval_id) if approval_id else None
            decision = payload.get("decision")
            decided = False
            if approval is not None and decision in {"approve", "approve_task"}:
                decided = decide_with_children(self.repositories, approval, ApprovalStatus.APPROVED)
            elif approval is not None and decision == "reject":
                decided = decide_with_children(self.repositories, approval, ApprovalStatus.REJECTED)
            if decided and decision == "approve_task" and approval is not None:
                ttl = self.settings.limits.task_budget_seconds if self.settings is not None else 3600
                grant_for_task(self.repositories, self.audit, approval, ttl_seconds=ttl, actor=actor)
            if decided:
                if approval is not None:
                    requeue_after_approval_decision(self.repositories, approval.task_id)
                self.audit.append(
                    AuditEventType.APPROVAL_DECIDED,
                    actor=actor,
                    task_id=approval.task_id if approval is not None else None,
                    payload={"approval_id": approval_id, "decision": decision},
                )
                self._callback_ack = {
                    "approve": "Approved - continuing.",
                    "approve_task": "Allowed for this task - I won't ask again for this kind of step.",
                }.get(str(decision), "Rejected.")
            else:
                # Every non-decision used to be silent. decide_pending() returns
                # False for an approval that is already decided, expired, or
                # unknown, and the only acknowledgement sent was an empty
                # answerCallbackQuery - which just stops the button spinner. A
                # successful approve looked exactly like a dead button, so a
                # stale message from an earlier step read as "I click approve
                # and nothing happens." Each of these now says which one it was.
                self._callback_ack = self._stale_approval_note(approval)
            return None

        if payload.get("kind") == "task" and payload.get("action") in {"pause", "resume", "cancel"}:
            self._callback_ack = {"cancel": "Stopping.", "pause": "Paused.", "resume": "Carrying on."}[str(payload["action"])]
            signal = self._create_task_signal(payload["task_id"], payload["action"], actor, payload)
            self._redraw_card(payload, str(payload["action"]))
            return signal
        if payload.get("kind") == "undo":
            self._start_undo_from_button(payload, actor)
            return None
        if payload.get("kind") == "answer":
            if "option" in payload:
                self._answer_option(payload, actor)
            else:
                self._answer_offer(payload, actor)
        if payload.get("kind") == "plan":
            self._plan_button(payload, actor)
        if payload.get("kind") == "learn":
            self._learning_button(payload, actor)
        return None

    def _redraw_card(self, payload: dict[str, Any], action: str) -> None:
        """The live card says at once what the tap did: a paused task sends no further update of its own."""
        tapped = (payload.get("raw") or {}).get("callback_query", {}).get("message") or {}
        if not tapped.get("photo") or (tapped.get("chat") or {}).get("id") is None:
            return
        keyboard = None if action == "cancel" else run_keyboard(str(payload["task_id"]), paused=action == "pause")
        page = self.settings.channels.telegram.live_page_url if self.settings is not None else ""
        keyboard = with_watch(keyboard, page, str(tapped["chat"]["id"]))
        self._callback_edit = (str(tapped["chat"]["id"]), tapped["message_id"], self._callback_ack or "", keyboard)

    def _learning_button(self, payload: dict[str, Any], actor: str) -> None:
        """Keep or Drop under a skill or a preference the assistant proposed: the person's answer is the review (learning_cards.py)."""
        if self.settings is None:
            self._callback_ack = "I cannot save that here."
            return
        shown = learning_decide(self.settings, str(payload["what"]), str(payload["id"]), bool(payload["keep"]))
        if shown is None:
            self._callback_ack = "That was already answered."
            return
        self._callback_ack = shown[:190]
        self.audit.append(AuditEventType.CONFIG_UPDATED, actor=actor, payload={
            "what": "skill_suggestion" if payload["what"] == "s" else "persona_suggestion", "suggestion_id": payload["id"],
            "decision": "accepted" if payload["keep"] else "rejected", "via": "telegram_button",
        })
        raw = (payload.get("raw") or {}).get("callback_query", {}).get("message") or {}
        if raw.get("message_id") and (raw.get("chat") or {}).get("id") is not None:
            self._callback_edit = (str(raw["chat"]["id"]), raw["message_id"], shown, None)

    def _watch_for_a_preference(self, inbound: InboundMessage, answered: ChannelUpdateResult) -> None:
        """After a chat message has been answered (no task was started), see whether it stated a lasting preference (preference_watch.py).

        In the background, so the reply is never held up by it. A message that became a task is looked at by the worker after the task.
        """
        if answered.task is not None or self.settings is None or self.bot_api is None or not inbound.text:
            return
        config = self.settings.adapters.persona
        if not (config.enabled and config.learning_enabled):
            return
        bot_api = self.bot_api
        client = DecisionModelClient(self.settings.decision) if self.settings.decision.mode != "off" else None

        async def say(routing: dict[str, str], text: str, keyboard: dict[str, Any] | None) -> None:
            await bot_api.send_message(routing["source_chat_id"], text, reply_markup=keyboard)

        watch = PreferenceWatch(config, getattr(self.responder, "provider", None), client.yes_no if client else None, say)
        routing = {"source_channel": ChannelType.TELEGRAM.value, "source_chat_id": str(inbound.chat_id)}
        pending = asyncio.ensure_future(watch.consider(inbound.text, routing))
        self._background.add(pending)
        pending.add_done_callback(self._background.discard)

    def _answer_option(self, payload: dict[str, Any], actor: str) -> None:
        """A quick-answer button under a question: the same as typing its words, once, and only while the question is open."""
        task = self.repositories.tasks.get(str(payload.get("task_id") or ""))
        options = clarifying_options(task) if task is not None else []
        index = int(payload.get("option", -1))
        if task is None or task.status != TaskStatus.CLARIFYING or not 0 <= index < len(options):
            self._callback_ack = "That question was already answered."
            return
        if not self._callback_matches_task(payload, task):
            self._callback_ack = "That question is not open in this chat."
            return
        if payload.get("question_token") != clarification_token(task):
            self._callback_ack = "This button is out of date. Reply to the current question."
            return
        result = resume_clarifying_task(
            self.repositories, self.audit, task, text=options[index],
            actor=actor, message_id=str(payload.get("callback_query_id") or "button"), received_at=utc_now(),
        )
        self._callback_ack = f"Okay: {options[index]}"[:190] if result.accepted else "That question was already answered."

    def _plan_button(self, payload: dict[str, Any], actor: str) -> None:
        """Start, pause, continue or cancel a plan from its card, and show the card again as it now stands."""
        plan = self.repositories.plans.get(str(payload.get("plan_id") or ""))
        if plan is None:
            self._callback_ack = "I cannot find that plan any more."
            return
        action = str(payload.get("action"))
        if action in ("start", "resume"):
            if self.repositories.plans.transition_status(plan.id, PlanStatus.ACTIVE, (PlanStatus.PROPOSED, PlanStatus.PAUSED)):
                self._callback_ack = "Starting." if action == "start" else "Carrying on."
            else:
                current = self.repositories.plans.get(plan.id)
                self._callback_ack = f"The plan is {current.status.value}." if current else "I cannot find that plan any more."
        elif action == "pause":
            current = pause_plan(self.repositories, self.audit, plan.id)
            self._callback_ack = "Paused after the step in progress." if current and current.status == PlanStatus.PAUSED else "The plan is no longer active."
        else:
            current = cancel_plan(self.repositories, self.audit, plan.id)
            self._callback_ack = "Plan cancelled." if current and current.status == PlanStatus.CANCELLED else "The plan has already finished."
        self.audit.append(AuditEventType.TASK_STATE_CHANGED, actor=actor, task_id=plan.source_task_id,
                          payload={"reason": f"plan_{action}_button", "plan_id": plan.id})
        raw = (payload.get("raw") or {}).get("callback_query", {}).get("message") or {}
        updated = self.repositories.plans.get(plan.id)
        if updated is not None and raw.get("message_id") and (raw.get("chat") or {}).get("id") is not None:
            self._callback_edit = (str(raw["chat"]["id"]), raw["message_id"], card_text(updated), card_keyboard(updated))

    def _start_undo_from_button(self, payload: dict[str, Any], actor: str) -> None:
        """The Undo button under the answer to a move: the same as saying "undo that" about that task."""
        source = self.repositories.tasks.get(str(payload.get("task_id") or ""))
        if source is None or not source.metadata.get("undo_moves"):
            self._callback_ack = "There is nothing to undo there any more."
            return
        inbound = InboundMessage(
            channel=ChannelType.TELEGRAM, kind=MessageKind.TEXT, sender_id=actor.removeprefix("telegram:"),
            chat_id=str(source.metadata.get("source_chat_id") or ""), text="undo that",
        )
        self.audit.append(
            AuditEventType.TASK_STATE_CHANGED, actor=actor, task_id=source.id, payload={"reason": "undo_button"},
        )
        self._callback_ack = start_undo(self.repositories, self.audit, source, inbound=inbound, conversation_id=source.conversation_id)[:190]

    def _answer_offer(self, payload: dict[str, Any], actor: str) -> None:
        """A Yes / No button under the Claude Code offer: the same as typing the answer, once, and only while the question is open."""
        task = self.repositories.tasks.get(str(payload.get("task_id") or ""))
        offer = task.metadata.get("claude_code_offer") if task is not None else None
        if task is None or task.status != TaskStatus.CLARIFYING or not isinstance(offer, dict) or offer.get("state") != "pending":
            self._callback_ack = "That question was already answered."
            return
        if not self._callback_matches_task(payload, task):
            self._callback_ack = "That question is not open in this chat."
            return
        if payload.get("question_token") != clarification_token(task):
            self._callback_ack = "This button is out of date. Reply to the current question."
            return
        yes = payload.get("answer") == "yes"
        result = resume_clarifying_task(
            self.repositories, self.audit, task,
            text="Yes" if yes else "No thanks",
            actor=actor, message_id=str(payload.get("callback_query_id") or "button"), received_at=utc_now(),
        )
        self._callback_ack = ("Okay, asking Claude Code." if yes else "Okay, I'll look for another local approach.") if result.accepted else "That question was already answered."

    @staticmethod
    def _callback_matches_task(payload: dict[str, Any], task: TaskRecord) -> bool:
        message = ((payload.get("raw") or {}).get("callback_query") or {}).get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        target = channel_chat_id(task, ChannelType.TELEGRAM)
        return target is not None and chat_id is not None and target == str(chat_id)

    def _create_task_signal(
        self,
        task_id: str,
        action: str,
        actor: str,
        payload: dict[str, Any],
    ) -> TaskSignal:
        signal, _, _ = apply_task_signal(
            self.repositories, self.audit, task_id, action, actor, payload, settings=self.settings
        )
        return signal


class TelegramVoiceIntakeService:
    def __init__(
        self,
        adapter: TelegramAdapter,
        bot_api: TelegramBotApi,
        stt: STTAdapter,
        repositories: Repositories,
        audit: AuditLogger,
    ) -> None:
        self.adapter = adapter
        self.bot_api = bot_api
        self.stt = stt
        self.repositories = repositories
        self.audit = audit

    async def _tell_user(self, result: "ChannelUpdateResult", text: str) -> None:
        """Say something back when a voice note cannot be handled.

        Every failure path here used to write an audit event and return, so a
        voice message that could not be transcribed produced complete silence -
        no reply, no error, nothing. That is indistinguishable from the bot
        being offline, and it is what "I sent a voice message and it didn't
        work" looks like from the outside.
        """
        message = result.inbound_message
        if message is None:
            return
        try:
            await self.bot_api.send_message(message.chat_id, text)
        except Exception:  # noqa: BLE001 - never let the reply mask the cause
            logger.warning("failed to tell the user why a voice note failed", exc_info=True)

    async def handle_update(self, update: dict[str, Any]) -> ChannelUpdateResult:
        result = self.adapter.normalize_update(update)
        if not result.authorized or not result.inbound_message:
            return result
        if result.inbound_message.kind != MessageKind.VOICE:
            return result

        conversation_id = self.repositories.conversations.get_or_create(
            result.inbound_message.channel,
            result.inbound_message.chat_id,
        )
        if not self.repositories.messages.try_create(result.inbound_message, conversation_id):
            return result

        voice = next(
            (attachment for attachment in result.inbound_message.attachments if isinstance(attachment, VoiceAttachment)),
            None,
        )
        if voice is None or not voice.file_id:
            self.audit.append(
                AuditEventType.ERROR,
                actor=f"telegram:{result.inbound_message.sender_id}",
                correlation_id=result.inbound_message.correlation_id,
                payload={"error": "voice_file_id_missing", "message_id": result.inbound_message.id},
            )
            await self._tell_user(
                result, "That voice message arrived without any audio I could download. Could you send it again?"
            )
            return result

        file_info = await self.bot_api.get_file(voice.file_id)
        file_path = file_info.get("file_path")
        if not file_path:
            self.audit.append(
                AuditEventType.ERROR,
                actor=f"telegram:{result.inbound_message.sender_id}",
                correlation_id=result.inbound_message.correlation_id,
                payload={"error": "telegram_file_path_missing", "file_id": voice.file_id},
            )
            await self._tell_user(
                result, "Telegram would not give me that audio file. Could you send the voice message again?"
            )
            return result

        audio = await self.bot_api.download_file(file_path)
        transcript = await self.stt.transcribe(
            audio,
            file_name=file_path.rsplit("/", 1)[-1],
            mime_type=voice.mime_type,
        )
        if not transcript.text.strip():
            self.audit.append(
                AuditEventType.ERROR,
                actor=f"telegram:{result.inbound_message.sender_id}",
                correlation_id=result.inbound_message.correlation_id,
                payload={"error": "empty_transcript", "file_id": voice.file_id},
            )
            await self._tell_user(
                result, "I could not make out any words in that recording. Could you try again, or send it as text?"
            )
            return result

        artifact = Artifact(
            type=ArtifactType.TRANSCRIPT,
            content_preview=transcript.text,
            metadata=transcript.model_dump(mode="json"),
        )
        task = self.repositories.tasks.create(
            transcript.text,
            conversation_id=conversation_id,
            metadata={
                "source_message_id": result.inbound_message.id,
                "source_channel": result.inbound_message.channel.value,
                "source_chat_id": result.inbound_message.chat_id,
                "source_sender_id": result.inbound_message.sender_id,
                "transcript_artifact_id": artifact.id,
                "voice_file_id": voice.file_id,
            },
        )
        artifact = self.repositories.artifacts.create(artifact.model_copy(update={"task_id": task.id}))

        self.audit.append(
            AuditEventType.ARTIFACT_CREATED,
            actor=f"telegram:{result.inbound_message.sender_id}",
            task_id=task.id,
            correlation_id=result.inbound_message.correlation_id,
            payload={"artifact_id": artifact.id, "type": ArtifactType.TRANSCRIPT.value},
        )
        self.audit.append(
            AuditEventType.TASK_CREATED,
            actor=f"telegram:user:{result.inbound_message.sender_id}",
            task_id=task.id,
            correlation_id=result.inbound_message.correlation_id,
            payload={
                "objective": task.objective,
                "conversation_id": conversation_id,
                "task_type": "voice",
                "source_message_id": result.inbound_message.id,
            },
        )

        return ChannelUpdateResult(authorized=True, inbound_message=result.inbound_message, task=task)
