from __future__ import annotations

import pytest

from agent_control import cli
from agent_control.channels.task_notify import format_task_message
from agent_control.cli import RoutingNotificationSink
from agent_control.config import AppSettings
from agent_control.schemas import AuditEventType, ChannelType, TaskRecord, TaskStatus
from helpers import make_repos


class FakeSink:
    def __init__(self, fail: bool = False) -> None:
        self.notified: list[TaskRecord] = []
        self.fail = fail

    async def notify(self, task: TaskRecord) -> None:
        if self.fail:
            raise RuntimeError("boom")
        self.notified.append(task)


def _unexpected(*_args, **_kwargs):
    raise AssertionError("this notifier constructor should not have been called")


@pytest.mark.asyncio
async def test_routes_telegram_sourced_tasks_to_the_telegram_notifier(monkeypatch, tmp_path) -> None:
    _repos, audit = make_repos(tmp_path)
    telegram_sink = FakeSink()
    monkeypatch.setattr(cli, "_telegram_notifier", lambda *a, **k: telegram_sink)
    monkeypatch.setattr(cli, "_whatsapp_notifier", _unexpected)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={"source_channel": ChannelType.TELEGRAM.value})

    await router.notify(task)

    assert telegram_sink.notified == [task]


@pytest.mark.asyncio
async def test_routes_whatsapp_sourced_tasks_to_the_whatsapp_notifier(monkeypatch, tmp_path) -> None:
    _repos, audit = make_repos(tmp_path)
    whatsapp_sink = FakeSink()
    monkeypatch.setattr(cli, "_telegram_notifier", _unexpected)
    monkeypatch.setattr(cli, "_whatsapp_notifier", lambda: whatsapp_sink)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={"source_channel": ChannelType.WHATSAPP.value})

    await router.notify(task)

    assert whatsapp_sink.notified == [task]


@pytest.mark.asyncio
async def test_web_chat_sourced_tasks_are_not_routed_to_any_channel_notifier(monkeypatch, tmp_path) -> None:
    _repos, audit = make_repos(tmp_path)
    monkeypatch.setattr(cli, "_telegram_notifier", _unexpected)
    monkeypatch.setattr(cli, "_whatsapp_notifier", _unexpected)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={"source_channel": ChannelType.WEB.value})

    await router.notify(task)  # must not raise, and must not touch either notifier


@pytest.mark.asyncio
async def test_a_task_with_no_source_channel_at_all_defaults_to_telegram(monkeypatch, tmp_path) -> None:
    """Legacy, pre-channel-migration task records have no source_channel
    key at all (not even "web") - schemas.py's channel_chat_id has the
    matching fallback for these; this is the routing half of that same
    contract, not a bug (a task with an explicit non-Telegram
    source_channel is routed correctly by the tests above)."""
    _repos, audit = make_repos(tmp_path)
    telegram_sink = FakeSink()
    monkeypatch.setattr(cli, "_telegram_notifier", lambda *a, **k: telegram_sink)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={})

    await router.notify(task)

    assert telegram_sink.notified == [task]


@pytest.mark.asyncio
async def test_a_notify_failure_is_audited_but_does_not_raise(monkeypatch, tmp_path) -> None:
    _repos, audit = make_repos(tmp_path)
    monkeypatch.setattr(cli, "_telegram_notifier", lambda *a, **k: FakeSink(fail=True))
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={"source_channel": ChannelType.TELEGRAM.value})

    await router.notify(task)  # must not raise - notifying is best-effort

    errors = audit.repository.list_by_type(AuditEventType.ERROR)
    assert any(e.payload.get("error") == "notify_failed" for e in errors)


@pytest.mark.asyncio
async def test_an_unconfigured_channel_is_a_silent_no_op_not_audited(monkeypatch, tmp_path) -> None:
    """The 'nothing to notify' path (sink is None) is distinct from an
    actual notify failure above - it must not add audit noise for every
    web-chat task or every WhatsApp task sent while the bridge isn't
    running."""
    _repos, audit = make_repos(tmp_path)
    monkeypatch.setattr(cli, "_whatsapp_notifier", lambda: None)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit)
    task = TaskRecord(objective="x", status=TaskStatus.COMPLETED, metadata={"source_channel": ChannelType.WHATSAPP.value})

    await router.notify(task)

    assert audit.repository.list_by_type(AuditEventType.ERROR) == []


@pytest.mark.asyncio
async def test_what_another_agent_wants_is_asked_on_the_owners_phone_and_its_answers_are_not(monkeypatch, tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    repos.tasks.create("an older question", metadata={"source_channel": "telegram", "source_chat_id": "7"})
    repos.tasks.create("a newer one from the console", metadata={"source_channel": "web", "source_chat_id": "web"})
    phone = FakeSink()
    monkeypatch.setattr(cli, "_telegram_notifier", lambda *a, **k: phone)
    router = RoutingNotificationSink(AppSettings(_env_file=None), audit, owners_chat=repos.tasks.owners_chat)
    task = TaskRecord(objective="clean my downloads", status=TaskStatus.AWAITING_APPROVAL, metadata={"source_channel": "mcp"})

    await router.notify(task)
    await router.notify(task.model_copy(update={"status": TaskStatus.COMPLETED}))

    assert [sent.metadata["source_chat_id"] for sent in phone.notified] == ["7"]
    text = format_task_message(phone.notified[0])
    assert text.startswith("Another agent on your computer asked me: clean my downloads") and "Tap Approve or Reject" in text and "reply" not in text.lower()


@pytest.mark.asyncio
async def test_the_morning_line_finds_the_phone_when_the_last_task_came_from_somewhere_else(monkeypatch, tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    repos.tasks.create("from the phone", metadata={"source_channel": "telegram", "source_chat_id": "7"})
    repos.tasks.create("from another agent", metadata={"source_channel": "mcp"})
    said = []

    class Phone:
        async def say(self, routing, text) -> None:
            said.append((routing["source_chat_id"], text))

    monkeypatch.setattr(cli, "_telegram_notifier", lambda *a, **k: Phone())
    await cli._morning_say(AppSettings(_env_file=None), repos, audit, "All well.")
    assert said == [("7", "All well.")]
