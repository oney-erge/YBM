from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
import os
from pathlib import Path
import sys
from typing import Any

from agent_control.backup import restore_check, run_backup
from agent_control.export import run_export
from agent_control.bootstrap import admin_console_url, run_doctor, run_setup
from agent_control.updates import check_for_updates
from agent_control.config_sync import CONFIG_FILE_PATH, ENV_FILE_PATH, config_fingerprint, set_config_path
from agent_control.onboarding import run_onboard
from agent_control.db_tools import db_clean, db_inspect, db_reset
from agent_control.logging_setup import configure_logging
from agent_control.channels.telegram import (
    BOT_COMMANDS,
    PLAN_COMMANDS,
    TelegramAdapter,
    TelegramBotApi,
    TelegramIntakeService,
    TelegramPollingRunner,
    load_telegram_token,
)
from agent_control.channels.live_card import CARD_MIN_SECONDS, LiveCards
from agent_control.channels import live_page
from agent_control.channels.memory import ConversationMemoryService
from agent_control.channels.responder import LLMChatResponder
from agent_control.channels.telegram_notifications import TelegramTaskNotifier
from agent_control.channels.whatsapp import WhatsAppAdapter, WhatsAppBridgeClient, WhatsAppIntakeService, WhatsAppPollingRunner
from agent_control.channels.whatsapp_bridge_process import WhatsAppBridgeProcess, load_whatsapp_bridge_client
from agent_control.channels.whatsapp_notifications import WhatsAppTaskNotifier
from agent_control.config import AppSettings, backend_base_url, load_settings
from agent_control.llm import LLMMessageClassifier, build_default_llm_provider
from agent_control.llm.classifier import MessageClassifier
from agent_control.abilities.context import relevant, render as render_notes, route_of
from agent_control import gaming, places
from agent_control.llm.decision import DecisionModelClient, build_decision_classifier
from agent_control.task_inbox import find_steerable_task
from agent_control.llm.providers import build_major_llm_provider, build_role_llm_provider
from agent_control.observation import ArtifactService, ScreenshotService
from agent_control.persona import persona_prompt_section
from agent_control.tools.skills import skills_context_section
from agent_control.orchestration.away import AwayKeeper
from agent_control.orchestration import AuditorService, OperatorLoopService, TaskWorker, ToolExecutor, reconcile_orphaned_tasks
from agent_control.orchestration.request_facts import ALL_FACT_QUESTIONS, FACT_CONFIRM_AT, FACT_CONFIRM_AT_BY_NAME
from agent_control.orchestration.worker import TaskNotificationSink
from agent_control.policy import PolicyEngine
from agent_control.recovery import RetryPolicy
from agent_control.heartbeat import run_heartbeat_forever
from agent_control.scheduler import run_scheduler_forever
from agent_control.schemas import AuditEventType, ChannelType, TaskRecord, TaskStatus
from agent_control.jobs.io import build_io as build_job_io
from agent_control.jobs.io import make_browser_search
from agent_control.jobs.runner import DeliveryUnavailable, JobRunner
from agent_control.plans.context import open_plan_note
from agent_control.plans.planner import can_do_text
from agent_control.plans.runner import PlanRunner
from agent_control.jobs.context import has_open_job, open_job_note
from agent_control.orchestration.asking import users_own_words
from agent_control.jobs.awake import KeepAwake
from agent_control.orchestration.job_start import start_research_call
from agent_control.plans.stage import run_plan_stage
from agent_control.storage import ApprovalRepository, AuditLogger, Database, Repositories
from agent_control.storage.repositories import PlanRepository
from agent_control.tools.call_schema import CachedOperatorSchema
from agent_control.tools.registry import build_tool_registry
from agent_control.tools.stt import build_stt_adapter
from agent_control.tools.coding_agent import (
    load_sessions,
    mark_session_progress_notified,
    mark_session_notified,
    run_coding_agent_session as run_coding_agent_session_once,
    scan_coding_sessions_once,
    handle_session_completion,
    session_progress_due,
    session_progress_message,
)


logger = logging.getLogger(__name__)


def build_repositories() -> tuple[Repositories, AuditLogger]:
    settings = load_settings()
    database = Database(settings.storage.database_url)
    database.initialize()
    repositories = Repositories.for_database(database)
    return repositories, AuditLogger(repositories.audit, settings.logging.redact_patterns)


def _frontend_dir() -> Path:
    return places.shipped("frontend")


def _run_npm_script(script: str) -> int:
    """Shared front half of `ui-build` and `ui-dev`.

    Both used to bail with "frontend/node_modules is missing - run `npm
    install` in frontend/ first" and, if npm itself was absent, whatever
    FileNotFoundError/exit code the shell produced. That mattered because
    these two commands are the *only* documented way out of an unbuilt admin
    console: the placeholder page at /admin points here, so failing with a
    prerequisite the message doesn't name left no next step. Install what's
    missing, and when the missing thing is Node itself, say so.
    """
    import shutil
    import subprocess

    frontend_dir = _frontend_dir()
    if not frontend_dir.exists():
        print(f"no frontend/ checkout found at {frontend_dir}")
        return 1

    if shutil.which("npm") is None:
        print("npm was not found on PATH.")
        print()
        print("The admin console's locked dependencies declare Node 22.22.2+ on Node 22, 24.15.0+ on Node 24, or Node 26+:")
        print("  https://nodejs.org   (or: winget install OpenJS.NodeJS.LTS)")
        print()
        print("Open a NEW terminal after installing, then re-run this command.")
        return 1

    use_shell = os.name == "nt"
    if not (frontend_dir / "node_modules").exists():
        print("Installing admin console dependencies (npm install)...")
        installed = subprocess.run(["npm", "install"], cwd=frontend_dir, shell=use_shell)
        if installed.returncode != 0:
            print("`npm install` failed - see the output above.")
            return installed.returncode

    return subprocess.run(["npm", "run", script], cwd=frontend_dir, shell=use_shell).returncode


def ui_build() -> int:
    """`npm run build` for the React console (docs/archive/UI_REWRITE_PLAN.md §12.3) -
    output lands under agent_control/static/admin per vite.config.ts's
    build.outDir, where admin.py's SPA route serves it from."""
    code = _run_npm_script("build")
    if code == 0:
        print()
        print(f"Admin console built - reload {admin_console_url(with_token=False)}")
    return code


def ui_dev() -> int:
    """`npm run dev` for the React console - the Vite dev server with hot
    reload, proxying /admin/api/* to this backend (vite.config.ts)."""
    return _run_npm_script("dev")


def init_db() -> None:
    settings = load_settings()
    database = Database(settings.storage.database_url)
    database.initialize()
    print(f"initialized {settings.storage.database_url}")


def config_summary() -> None:
    print(json.dumps(load_settings().safe_summary(), indent=2, default=str))


def trace_task(task_id: str, *, as_json: bool = False) -> int:
    """One-command task post-mortem, reading the DB directly - no running
    backend required, unlike the admin UI (docs/archive/HISTORY.md §2.4: "to debug a
    failed task today you need the stack running, then the admin UI, then
    click into a trace"). Shares `build_task_trace()` with the
    `/admin/api/tasks/{id}/trace` endpoint so the two never drift apart.
    Returns a process exit code (0 found, 1 not found).
    """
    from agent_control.admin import build_task_trace

    repositories, _audit = build_repositories()
    trace = build_task_trace(repositories, task_id)
    if trace is None:
        print(f"no task found with id {task_id}")
        return 1
    if as_json:
        print(json.dumps(trace, indent=2, default=str))
        return 0

    task = trace["task"]
    print(f"task    {task['id']}")
    print(f"status  {task['status']}")
    print(f"goal    {task['objective']}")
    metadata = task.get("metadata") or {}
    if metadata.get("synthesized_answer"):
        print(f"answer  {metadata['synthesized_answer']}")
    if metadata.get("last_worker_error"):
        print(f"error   {metadata['last_worker_error']}")
    usage = metadata.get("token_usage")
    if usage:
        by_source = usage.get("by_source") or {}
        breakdown = ", ".join(f"{name}={entry.get('total_tokens', 0)}" for name, entry in by_source.items())
        print(
            f"tokens  {usage.get('total_tokens', 0)} total over {usage.get('calls', 0)} call(s)"
            f"{f' ({breakdown})' if breakdown else ''}"
        )

    history = trace.get("operator_history") or []
    print(f"\noperator steps ({len(history)}):")
    if not history:
        print("  (none recorded)")
    for index, step in enumerate(history, 1):
        tool_name = step.get("tool_name") or "?"
        status = step.get("status") or "?"
        print(f"  {index}. {tool_name}  [{status}]")
        if step.get("input"):
            print(f"     input:  {json.dumps(step['input'], default=str)}")
        if step.get("output_summary"):
            summary = str(step["output_summary"]).replace("\n", " ")
            print(f"     output: {summary[:300]}")
        if step.get("error"):
            print(f"     error:  {step['error']}")

    tool_invocations = trace.get("tool_invocations") or []
    print(f"\ntool invocations recorded in DB: {len(tool_invocations)}")
    print(f"audit events: {len(trace.get('audit') or [])}")

    evidence = trace.get("evidence") or {}
    files = evidence.get("files") or []
    urls = evidence.get("urls") or []
    commands = evidence.get("commands") or []
    if files or urls or commands:
        print("\nevidence (what this task touched):")
        for label, items in (("files", files), ("urls", urls), ("commands", commands)):
            for item in items:
                print(f"  [{label}] {item.get('value')}  ({item.get('tool_name')})")
    return 0


def _concierge_parts(
    settings: AppSettings, repositories: Repositories
) -> tuple[MessageClassifier | None, LLMChatResponder | None, ConversationMemoryService]:
    """The model-backed pieces a chat channel's first-line handling needs.

    Telegram and WhatsApp intake each carried an identical copy of this, and
    both built it once at startup, so it lives here where a reload can rebuild
    it too. With no model configured the classifier and responder are None and
    the intake falls back to its plain-text handling.
    """
    provider = build_default_llm_provider(settings)
    concierge_provider = build_role_llm_provider(settings, "concierge") or provider
    classifier: MessageClassifier | None = LLMMessageClassifier(concierge_provider) if concierge_provider else None
    if classifier is not None:
        # Off by default; the other modes add the local decision model in front of the concierge.
        classifier = build_decision_classifier(
            classifier,
            settings.decision,
            AuditLogger(repositories.audit, settings.logging.redact_patterns),
            busy=lambda message: find_steerable_task(repositories, conversation_id=None, chat_id=message.chat_id)
            is not None,
        )
    responder = LLMChatResponder(concierge_provider, settings, repositories) if concierge_provider else None
    learner = None
    if concierge_provider is not None and settings.memory.enabled and settings.memory.auto_remember:
        from agent_control.channels.memory_learning import FactLearner

        learner = FactLearner(repositories, concierge_provider)
    return classifier, responder, ConversationMemoryService(
        repositories, provider=concierge_provider, summarize_in_background=settings.llm.summarize_memory_in_background, learner=learner,
    )


def _intake_parts(repositories: Repositories) -> tuple[AppSettings, Any, Any, Any]:
    settings = load_settings()
    return (settings, *_concierge_parts(settings, repositories))


class IntakeModelReloader:
    """Lets a running Telegram or WhatsApp intake follow a model or policy change.

    The task worker already follows config.yaml and .env while it runs
    (WorkerRuntimeReloader). The intake processes built their classifier,
    responder and memory service once, so a model chosen or changed later
    reached tasks but not the first-line chat replies and task classification
    until everything was restarted. Called once per poll; when either file has
    changed it rebuilds those parts and swaps them onto the live service. A bad
    edit is reported and the previous ones keep working. Rotating a channel's
    own token still needs a restart: the API client and its cursor are bound to
    the old bot.
    """

    def __init__(
        self,
        service: Any,
        build: Callable[[], tuple[AppSettings, Any, Any, Any]],
        audit: AuditLogger,
        *,
        actor: str,
        watched: tuple[Path, ...] = (CONFIG_FILE_PATH, ENV_FILE_PATH),
    ) -> None:
        self._service = service
        self._build = build
        self._audit = audit
        self._actor = actor
        self._watched = watched
        self._fingerprint = config_fingerprint(watched)

    def __call__(self) -> bool:
        """Returns True when the service was updated."""
        current = config_fingerprint(self._watched)
        if current == self._fingerprint:
            return False
        self._fingerprint = current
        try:
            settings, classifier, responder, memory_service = self._build()
        except Exception as exc:  # noqa: BLE001 - a bad edit must not stop the intake
            self._audit.append(
                AuditEventType.ERROR,
                actor=self._actor,
                payload={"error": "config_reload_failed", "reason": str(exc)},
            )
            return False
        self._service.settings = settings
        self._service.classifier = classifier
        self._service.responder = responder
        self._service.memory_service = memory_service
        logger.info("%s intake model rebuilt after a config change", self._actor)
        return True


async def poll_telegram() -> None:
    settings = load_settings()
    repositories, audit = build_repositories()
    adapter = TelegramAdapter(settings.channels.telegram, audit)
    classifier, responder, memory_service = _concierge_parts(settings, repositories)
    client = TelegramBotApi(load_telegram_token(settings.channels.telegram), audit=audit)
    service = TelegramIntakeService(
        adapter,
        repositories,
        audit,
        settings=settings,
        bot_api=client,
        stt=build_stt_adapter(settings.adapters.stt),
        screenshot_service=_screenshot_service(settings, repositories),
        classifier=classifier,
        responder=responder,
        memory_service=memory_service,
    )
    runner = TelegramPollingRunner(client, service)
    try:
        # the "/" menu: status, tasks, stop, undo, passwords, screenshot, and plan when plans are on
        await client.set_my_commands(BOT_COMMANDS + (PLAN_COMMANDS if settings.plans.enabled else []))
    except Exception:  # noqa: BLE001 - a missing menu is not worth a poller that does not start
        pass
    warm_stt = getattr(service.stt, "warm", None)
    if warm_stt is not None:
        asyncio.ensure_future(warm_stt())  # the speech model loads while the poller starts, not on the first voice note
    model_reloader = IntakeModelReloader(
        service, lambda: _intake_parts(repositories), audit, actor="telegram_polling"
    )
    offset: int | None = None
    while True:
        # Pick up allowlist/enabled edits without a restart. Everything above
        # is built once from a startup snapshot, so before this the console
        # could save a perfectly correct allowlist and the running poller
        # would go on denying every message from it - with the save toast
        # saying only "restart polling to reload it" and offering no way to
        # do that. The authorization check reads adapter.config directly, so
        # refreshing that one object is enough for those edits to take effect
        # live. Rotating the *token* still needs a restart: the API client and
        # its offset cursor are bound to the old bot.
        try:
            adapter.config = load_settings().channels.telegram
        except Exception as exc:  # noqa: BLE001 - a bad edit must not kill the poller
            audit.append(
                AuditEventType.ERROR,
                actor="telegram_polling",
                payload={"error": "config_reload_failed", "reason": str(exc)},
            )
        # The model, its key and the capability policy follow the same files.
        model_reloader()
        try:
            offset, _ = await runner.poll_once(offset=offset, timeout=30)
        except Exception as exc:
            audit.append(
                AuditEventType.ERROR,
                actor="telegram_polling",
                payload={"error": "poll_once_failed", "reason": str(exc)},
            )
            await asyncio.sleep(5)


async def poll_whatsapp() -> None:
    """Mirrors poll_telegram() (docs/archive/UI_UX_AUDIT.md Phase 16), with one extra
    step: it also owns the whatsapp-bridge Node sidecar for its whole
    lifetime (start it before polling, stop it on exit) - see
    channels/whatsapp_bridge_process.py for why that lives here rather than
    as a separate service. Raises immediately, the same way
    load_telegram_token() already does for an unconfigured Telegram, if the
    channel isn't enabled - the supervisor's crash-loop breaker turns
    that into a clean "failed" status rather than a busy-loop, matching how
    an unconfigured Telegram already behaves.
    """
    settings = load_settings()
    if not settings.channels.whatsapp.enabled:
        raise RuntimeError("WhatsApp channel is not enabled (channels.whatsapp.enabled: false in config.yaml)")
    repositories, audit = build_repositories()
    bridge = WhatsAppBridgeProcess(settings.channels.whatsapp)
    try:
        await bridge.start()
    except Exception as exc:
        audit.append(AuditEventType.ERROR, actor="whatsapp_polling", payload={"error": "bridge_start_failed", "reason": str(exc)})
        # A health-check timeout still leaves a spawned node child running -
        # without this it survives this process's exit as an orphan holding
        # the bridge port, so every subsequent start fails the same way.
        bridge.stop()
        raise

    adapter = WhatsAppAdapter(settings.channels.whatsapp, audit)
    classifier, responder, memory_service = _concierge_parts(settings, repositories)
    client = WhatsAppBridgeClient(bridge.base_url, bridge.secret)
    service = WhatsAppIntakeService(
        adapter, repositories, audit,
        settings=settings, bridge_client=client,
        classifier=classifier, responder=responder, memory_service=memory_service,
    )
    runner = WhatsAppPollingRunner(client, service)
    model_reloader = IntakeModelReloader(
        service, lambda: _intake_parts(repositories), audit, actor="whatsapp_polling"
    )
    offset = 0
    try:
        while True:
            model_reloader()
            if not bridge.is_alive():
                # The node child exited on its own (crash, killed
                # externally, port taken by something else) - without this
                # check, poll_once below would just fail against a closed
                # port every 2s forever with a "running" service status.
                # Raising instead lets the supervisor's existing
                # restart-with-backoff / crash-loop breaker handle recovery,
                # the same machinery every other supervised service already
                # relies on.
                audit.append(
                    AuditEventType.ERROR,
                    actor="whatsapp_polling",
                    payload={"error": "bridge_process_exited", "reason": f"whatsapp-bridge child exited (code {bridge.returncode})"},
                )
                raise RuntimeError(f"whatsapp-bridge child process exited unexpectedly (code {bridge.returncode})")
            try:
                offset, _ = await runner.poll_once(offset=offset)
            except Exception as exc:
                audit.append(
                    AuditEventType.ERROR,
                    actor="whatsapp_polling",
                    payload={"error": "poll_once_failed", "reason": str(exc)},
                )
            await asyncio.sleep(2)
    finally:
        bridge.stop()


def _worker_kwargs(settings: AppSettings, repositories: Repositories, audit: AuditLogger) -> dict[str, Any]:
    """Everything a TaskWorker derives from settings, built in one place.

    The initial worker and every rebuild after a config change go through here,
    so they cannot drift apart.
    """
    provider = build_default_llm_provider(settings)
    policy = PolicyEngine(settings, audit)
    registry = build_tool_registry(
        settings,
        backend_base_url(settings),
        provider=provider,
        should_continue=lambda task_id: _task_allows_tool_continue(repositories, task_id),
        artifact_repository=repositories.artifacts,
        task_repository=repositories.tasks,
        repositories=repositories,
        audit_logger=audit,
        telegram_client=_telegram_client(settings, audit),
    )
    notification_sink = RoutingNotificationSink(settings, audit, approvals=repositories.approvals, plans=repositories.plans, owners_chat=repositories.tasks.owners_chat)
    major_provider = build_major_llm_provider(settings)
    operator_provider = build_role_llm_provider(settings, "operator") or provider
    auditor_provider = build_role_llm_provider(settings, "auditor") or provider
    executor = ToolExecutor(
        policy,
        repositories,
        audit,
        adapters=registry.adapters,
        tool_definitions=registry.definition_index,
        away_groups=lambda: settings.channels.telegram.away_groups,
    )
    return {
        "executor": executor,
        "retry_policy": RetryPolicy(settings.limits),
        "config_context": _worker_config_context(registry, settings),
        "config_context_factory": lambda registry=registry, settings=settings: _worker_config_context(registry, settings),
        "notification_sink": notification_sink,
        "plan_runner": (
            PlanRunner(repositories, audit, say=notification_sink.say, announce=notification_sink.notify)
            if settings.plans.enabled
            else None
        ),
        "job_runner": _job_runner(settings, repositories, audit, registry, notification_sink, operator_provider),
        "task_budget_seconds": float(settings.limits.task_budget_seconds),
        "operator": (
            OperatorLoopService(
                operator_provider,
                major_provider=major_provider,
                response_schema=CachedOperatorSchema(registry) if settings.operator.constrain_calls else None,
            )
            if operator_provider
            else None
        ),
        "operator_max_steps": settings.operator.max_steps,
        "operator_check_ins": settings.operator.check_ins,
        "initiative_level": settings.operator.effective_autonomy,
        "auto_close_blocked_hours": settings.limits.auto_close_blocked_hours,
        "fulfillment_mode": settings.operator.fulfillment_mode,
        "audit_min_tool_calls": settings.operator.audit_min_tool_calls,
        "scope_tools": settings.operator.scope_tools,
        "verify_numbers": settings.operator.verify_numbers,
        "plan_parts": settings.operator.plan_parts,
        "voice_pass": settings.operator.voice_pass,
        "heartbeat_seconds": _heartbeat_seconds(settings),
        "ability_notes": _task_notes(registry, settings, repositories),
        "fact_checks": _fact_checker(settings),
        "gpu_hold": _gpu_hold(settings),
        "plan_stage": _plan_stage(registry, settings, repositories, audit, operator_provider),
        "job_stage": _job_stage(settings, operator_provider),
        "persona_config": settings.adapters.persona,
        "skills_config": settings.adapters.skills,
        "auditor": AuditorService(auditor_provider) if auditor_provider else None,
        "persist_llm_calls": settings.storage.persist_llm_calls,
        "llm_call_max_chars": settings.storage.llm_call_max_chars,
        "redact_patterns": settings.logging.redact_patterns,
    }


def _task_notes(
    registry, settings: AppSettings, repositories: Repositories
) -> Callable[[str, str | None], Awaitable[tuple[str, str]]] | None:
    """What to tell the Operator before a task's first step beyond its tool list: what bears on the request (abilities/context.py) and the
    plan open in the chat (plans/context.py). None when both are off."""
    catalog = registry.abilities
    if catalog is None and not settings.plans.enabled and not settings.jobs.enabled:
        return None
    client = DecisionModelClient(settings.decision) if settings.decision.mode != "off" else None

    async def notes(request: str, conversation_id: str | None) -> tuple[str, str]:
        # The plan and the job that are open come first: they say what "it" is, and when the notes are too long the end is what is shortened (orchestration/context.py).
        abilities, text, route = "", "", ""
        if catalog is not None:
            shown = await relevant(catalog.index(), request, confirm=client.yes_no if client else None)
            abilities = render_notes(shown)
            route = route_of(shown)
        if settings.plans.enabled:
            text += open_plan_note(repositories.plans, conversation_id)
        if settings.jobs.enabled:
            chat_id = repositories.conversations.external_id(conversation_id)
            text += open_job_note(repositories.jobs, chat_id, settings.jobs.reports_dir)
            if not route and has_open_job(repositories.jobs, chat_id):
                # While a job is open, any message may be about it ("pause the research" is nothing a yes/no question can recognize). That is a route of its own, because
                # no skill matched: only a control (status, pause, resume, stop) may come of it. Otherwise any question asked while a job runs could be taken for a new
                # job (frozen exam 11/18: a count of lines in log files became an investigation).
                route = "job_open"
        return text + abilities, route

    return notes


def _job_runner(settings: AppSettings, repositories: Repositories, audit: AuditLogger, registry, sink, provider) -> JobRunner | None:
    """Carries long jobs (jobs/) forward one unit at a time between tasks; None when jobs are off or the model, the search or the web read is missing."""
    search, fetch = registry.adapters.get("web.search"), registry.adapters.get("http.request")
    if not settings.jobs.enabled or provider is None or search is None or fetch is None:
        return None
    from agent_control.folder_triggers import MAX_FOLDER_ENTRIES, validate_watch_folder

    async def list_folder(path: str) -> list[tuple[str, int, int]]:
        """The files directly in a folder the assistant may read (the same check as a watch made in the console), with size and modified time."""
        import os

        folder = validate_watch_folder(path, settings)
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if len(found) >= MAX_FOLDER_ENTRIES:
                    break
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    found.append((entry.name, info.st_size, info.st_mtime_ns))
        return found

    async def run_monitor(name: str) -> str:
        """The output of a saved monitor script (jobs/monitors.py): only a script in the monitors folder is ever run."""
        import asyncio

        from agent_control.jobs import monitors

        return await asyncio.to_thread(monitors.run_script, settings.jobs.monitors_dir, name)

    io = build_job_io(provider, search, fetch, browser_search=make_browser_search(settings.adapters.browser), list_folder=list_folder, run_monitor=run_monitor)
    from agent_control.scheduler import resolve_timezone
    from agent_control.schemas import utc_now

    timezone = resolve_timezone(settings.scheduler.default_timezone)
    return JobRunner(repositories, audit, lambda _job: io, say=sink.say, send_file=sink.send_file,
                     reports_dir=settings.jobs.reports_dir, quiet_hours=(settings.jobs.quiet_start, settings.jobs.quiet_end),
                     clock=lambda: utc_now().astimezone(timezone), awake=KeepAwake() if settings.jobs.keep_awake else None)


def _gpu_hold(settings: AppSettings) -> Callable[[], bool]:
    """True while gaming mode is on (gaming.py); the first time the worker is idle with it on, the GPU is freed."""
    profile = settings.llm.profiles.get(settings.llm.default_profile)
    root = gaming.localdeploy_root(profile.base_url if profile else None)

    def hold() -> bool:
        if not gaming.is_on():
            return False
        if gaming.gpu_still_to_free():
            gaming.free_gpu(root)
            gaming.mark_gpu_freed()
        return True

    return hold


def _fact_checker(settings: AppSettings) -> Callable[[str, tuple[str, ...]], Awaitable[dict[str, bool]]] | None:
    """What the decision model says about the facts a request's words matched (request_facts.FACT_QUESTIONS), or None when it is off."""
    if settings.decision.mode == "off":
        return None
    client = DecisionModelClient(settings.decision)

    async def check(request: str, names: tuple[str, ...]) -> dict[str, bool]:
        answers = await client.yes_no(request, {name: ALL_FACT_QUESTIONS[name] for name in names})
        return {name: answers[name] >= FACT_CONFIRM_AT_BY_NAME.get(name, FACT_CONFIRM_AT) for name in names if name in answers}

    return check


def _plan_stage(registry, settings: AppSettings, repositories: Repositories, audit: AuditLogger, provider) -> Callable | None:
    """The planner for requests a skill routes to it (plans/stage.py), or None when plans or the model are not there."""
    if not settings.plans.enabled or provider is None:
        return None

    async def stage(task):
        return await run_plan_stage(repositories, audit, provider, can_do_text(registry.abilities), task)

    return stage


def _job_stage(settings: AppSettings, provider) -> Callable | None:
    """The call that starts a long job for a request a skill routes to one (orchestration/job_start.py), or None when jobs are off."""
    if not settings.jobs.enabled:
        return None

    async def stage(task):
        return await start_research_call(provider, users_own_words(task))  # None: not a start

    return stage


#: How often an idle worker looks for a new task. A task waited, on average, half of this before anything started; 3 s was the default.
WORKER_POLL_SECONDS = 1.0


class WorkerRuntimeReloader:
    """Keeps a running worker in step with config.yaml and .env.

    The worker built its policy, tools and model clients once, at startup. So
    switching file access on, or choosing a model, in the console changed the
    files and nothing else: the worker went on refusing, or having nothing to
    think with, until the whole stack was restarted - and the console said "Restart
    long-running processes to pick it up", which a person who just installed
    YBM cannot act on. This is called before every claim; when either file has
    changed it rebuilds the settings-derived state, and each worker adopts it
    the next time it is between tasks. A bad edit is reported and the previous
    runtime keeps working.
    """

    def __init__(
        self,
        build: Callable[[], dict[str, Any]],
        audit: AuditLogger,
        watched: tuple[Path, ...] = (CONFIG_FILE_PATH, ENV_FILE_PATH),
    ) -> None:
        self._build = build
        self._audit = audit
        self._watched = watched
        self._fingerprint = self._current()
        self.kwargs = build()
        self.version = 0

    def _current(self) -> tuple[tuple[int, int] | None, ...]:
        return config_fingerprint(self._watched)

    def __call__(self, worker: TaskWorker) -> None:
        current = self._current()
        if current != self._fingerprint:
            self._fingerprint = current
            try:
                self.kwargs = self._build()
            except Exception as exc:  # noqa: BLE001 - a bad edit must not stop the worker
                self._audit.append(
                    AuditEventType.ERROR,
                    actor="worker",
                    payload={"error": "config_reload_failed", "reason": str(exc)},
                )
            else:
                self.version += 1
                logger.info("worker runtime rebuilt after a config change")
        if worker.runtime_version != self.version:
            worker.reconfigure(**self.kwargs)
            worker.runtime_version = self.version


async def run_worker() -> None:
    settings = load_settings()
    repositories, audit = build_repositories()
    reconciled = reconcile_orphaned_tasks(repositories, audit)
    if reconciled:
        print(f"reconciled {reconciled} task(s) left running/interpreting by a previous worker (failed explicitly)")
    reloader = WorkerRuntimeReloader(lambda: _worker_kwargs(load_settings(), repositories, audit), audit)
    notifier = reloader.kwargs["notification_sink"]
    # Run max_parallel_tasks worker loops in one process. claim_next() claims
    # atomically per worker_id, so quick tasks (status, delivery) are not
    # starved behind a long-running coding or browser task.
    workers = [
        TaskWorker(repositories, audit, **reloader.kwargs, runtime_refresh=reloader)
        for _ in range(max(settings.limits.max_parallel_tasks, 1))
    ]
    loops = [worker.run_forever(poll_interval_seconds=WORKER_POLL_SECONDS) for worker in workers]
    loops.append(AwayKeeper(lambda chat, text: notifier.say({"source_chat_id": chat, "source_channel": ChannelType.TELEGRAM.value}, text)).run_forever())
    # Beside the workers, not inside them: a worker awaiting a long subprocess
    # cannot emit anything, which is exactly when an update matters most.
    if settings.limits.heartbeat_interval_seconds > 0:
        loops.append(
            run_heartbeat_forever(
                repositories,
                notifier,
                interval_seconds=float(settings.limits.heartbeat_interval_seconds),
            )
        )
    loops += [_kept_running("scheduler", run_scheduler), _kept_running("coding_session_watcher", run_coding_session_watcher)]
    telegram = settings.channels.telegram
    if telegram.enabled and telegram.live_page_url:
        # Read once: a changed address or port needs a restart of the worker.
        try:
            page = live_page.build_app(repositories, audit, settings, load_telegram_token(telegram), reload=load_settings)
            loops.append(live_page.serve(page, telegram.live_page_port))
        except RuntimeError as exc:
            logger.error("live_page_not_served: %s", exc)
    try:
        await asyncio.gather(*loops)
    except Exception:
        # Structured service logs are append-only, unlike the supervisor's
        # redirected child stderr file which is reopened on a restart. Keep
        # the terminating traceback durable so a self-restart is diagnosable.
        logger.exception("worker_service_terminated")
        raise


async def _kept_running(name: str, start: Callable[[], Awaitable[None]], wait_seconds: float = 30.0) -> None:
    """A small service inside the worker: when it falls it is started again, and the tasks that are being worked on do not notice."""
    while True:
        try:
            await start()
        except Exception:  # noqa: BLE001 - it is written down here, and a fault in a schedule must not end somebody's task
            logger.exception("%s_failed: starting it again in %d s", name, wait_seconds)
        await asyncio.sleep(wait_seconds)


def run_health() -> int:
    """Print the morning line now (upkeep.py): whether the model answers, the disk, the jobs and the last backup."""
    from agent_control.upkeep import morning_line

    settings = load_settings()
    repositories, _audit = build_repositories()
    line, problems = morning_line(settings, repositories)
    print(line)
    return 1 if problems else 0


def run_restore_check() -> int:
    """Open the newest backup in a scratch folder and count what it holds (upkeep.py): a backup that cannot be read is found now, not when it is needed."""
    from agent_control.upkeep import newest_backup

    latest = newest_backup()
    if latest is None:
        print("There is no backup yet: run `ybm backup` first.")
        return 1
    result = restore_check(latest)
    if result["ok"]:
        print(f"{result['archive']} restores: " + ", ".join(f"{count} {table}" for table, count in result["counts"].items()))
        return 0
    print(f"{result['archive']} does NOT restore: {result['problem']}")
    return 1


async def run_calibrate() -> int:
    """Check that the decision model's yes/no questions still separate what the skills' marks assume (calibrate.py); exit 1 when one no longer does."""
    from agent_control.calibrate import calibrate, render
    from agent_control.llm.decision import DecisionModelClient

    settings = load_settings()
    client = DecisionModelClient(settings.decision)
    results = await calibrate(places.shipped("skills/starter"), places.shipped("e2e/calibration_cases.json"), client.yes_no)
    print(render(results))
    return 0 if all(result.ok for result in results) else 1


async def _morning_say(settings, repositories, audit, text: str) -> None:
    """The morning line goes to the chat the owner last used."""
    notifier, routing = _telegram_notifier(settings, audit), repositories.tasks.owners_chat()
    if notifier is not None and routing:
        await notifier.say(routing, text)


async def run_scheduler() -> None:
    settings = load_settings()
    repositories, audit = build_repositories()
    await run_scheduler_forever(
        repositories,
        audit,
        poll_interval_seconds=settings.scheduler.poll_interval_seconds,
        max_consecutive_failures=settings.scheduler.max_consecutive_failures,
        retention_days=settings.storage.retention_days,
        settings_loader=load_settings,
        daily=lambda current: _daily_upkeep(current, repositories, audit),
    )


async def _daily_upkeep(settings, repositories, audit) -> None:
    from agent_control.upkeep import run_daily

    async def say(text: str) -> None:
        await _morning_say(settings, repositories, audit, text)

    await run_daily(settings, repositories, say)


async def run_coding_agent_session(session_root: str, session_id: str) -> None:
    await run_coding_agent_session_once(session_root, session_id)


async def run_coding_session_watcher(poll_interval_seconds: float = 5.0) -> None:
    settings = load_settings()
    repositories, audit = build_repositories()
    telegram = _telegram_client(settings, audit)
    while True:
        try:
            sessions = await scan_coding_sessions_once(settings.adapters.coding_agent.session_root)
            for session in sessions:
                handled, error = await _handle_coding_session_completion(settings, repositories, session, telegram)
                if not handled:
                    continue
                mark_session_notified(
                    settings.adapters.coding_agent.session_root,
                    str(session.get("session_id")),
                    error=error,
                )
            if telegram is not None:
                active_sessions = load_sessions(settings.adapters.coding_agent.session_root, limit=None)
                for session in active_sessions:
                    if not session_progress_due(
                        session,
                        settings.adapters.coding_agent.progress_interval_seconds,
                    ):
                        continue
                    if await _handle_coding_session_progress(repositories, session, telegram):
                        mark_session_progress_notified(
                            settings.adapters.coding_agent.session_root,
                            str(session.get("session_id")),
                        )
        except Exception as exc:
            audit.append(
                AuditEventType.ERROR,
                actor="coding_session_watcher",
                payload={"error": "watcher_scan_failed", "reason": str(exc)},
            )
        await asyncio.sleep(poll_interval_seconds)


async def _handle_coding_session_progress(repositories: Repositories, session: dict, telegram) -> bool:
    """Send one durable heartbeat only for the task actually awaiting this session."""
    task_id = session.get("task_id")
    task = repositories.tasks.get(str(task_id)) if task_id else None
    if task is None or task.status != TaskStatus.AWAITING_EXTERNAL:
        return False
    awaiting = task.metadata.get("awaiting_external") if isinstance(task.metadata, dict) else None
    expected_session_id = str(awaiting.get("session_id") or "") if isinstance(awaiting, dict) else ""
    if expected_session_id != str(session.get("session_id") or ""):
        return False
    if (task.metadata.get("source_channel") or ChannelType.TELEGRAM.value) != ChannelType.TELEGRAM.value:
        return False
    chat_id = task.metadata.get("source_chat_id")
    if not chat_id:
        return False
    await telegram.send_message(str(chat_id), session_progress_message(session))
    return True


async def _handle_coding_session_completion(
    settings, repositories: Repositories, session: dict, telegram
) -> tuple[bool, str | None]:
    return await handle_session_completion(repositories.tasks, session, telegram)


def _telegram_notifier(
    settings, audit: AuditLogger | None = None, approvals: ApprovalRepository | None = None, plans: PlanRepository | None = None,
    cards: LiveCards | None = None, shown: dict | None = None,
) -> TelegramTaskNotifier | None:
    if not settings.channels.telegram.enabled:
        return None
    try:
        client = _telegram_client(settings, audit)
        from agent_control.accounts import AccountVault

        vault = AccountVault(settings.secrets)
        return TelegramTaskNotifier(
            client, approvals=approvals, plans=plans, logins=vault.made_by, cards=cards, shown=shown,
            watch_url=settings.channels.telegram.live_page_url,
        ) if client else None
    except RuntimeError:
        return None


def _telegram_client(settings, audit: AuditLogger | None = None) -> TelegramBotApi | None:
    if not settings.channels.telegram.enabled:
        return None
    try:
        return TelegramBotApi(load_telegram_token(settings.channels.telegram), audit=audit)
    except RuntimeError:
        return None


def _whatsapp_notifier() -> WhatsAppTaskNotifier | None:
    """No settings check here (unlike _telegram_notifier) - if the bridge's
    state file exists at all, WhatsApp must be enabled, since only
    poll_whatsapp() (which refuses to start otherwise) ever writes it."""
    client = load_whatsapp_bridge_client()
    return WhatsAppTaskNotifier(client) if client else None


class RoutingNotificationSink:
    """Implements `TaskNotificationSink` (orchestration/worker.py) - routes
    a task-completion notification to whichever channel it came from
    (docs/archive/UI_UX_AUDIT.md Phase 16), replacing the single hardcoded
    `notifier` `run_worker()` used to build once at startup for every task
    regardless of source. Rebuilds the per-channel notifier fresh on every
    call rather than caching one at construction time: WhatsApp's bridge
    lives in a different process (poll-whatsapp) that can start, restart,
    or reconfigure independently of run-worker's own lifetime, and this
    keeps Telegram consistent with that rather than special-cased.
    An unconfigured channel (e.g. a web-chat task, or WhatsApp with no
    bridge running) is a silent no-op, not a hard failure - notifying is
    best-effort and must never block the task itself finishing. Only a
    failure while actually attempting to notify a configured channel is
    audited (below), not the "nothing to notify" case itself.
    """

    def __init__(
        self, settings: AppSettings, audit: AuditLogger, approvals: ApprovalRepository | None = None,
        plans: PlanRepository | None = None, owners_chat: Callable[[], dict[str, str]] = dict,
    ) -> None:
        self.settings = settings
        self.audit = audit
        self.owners_chat = owners_chat
        self.approvals = approvals
        self.plans = plans
        # What is on the phone already, kept here because a notifier is made anew for every message.
        self.shown: dict = {}
        self.cards = (
            LiveCards([Path(settings.adapters.computer_use.screenshot_dir), Path(settings.adapters.browser.screenshot_dir)])
            if settings.channels.telegram.live_card else None
        )

    async def say(self, routing: dict[str, str], text: str, reply_markup: dict | None = None) -> None:
        """A line to the chat a plan belongs to, outside any task, optionally with buttons. Best effort, like every notification."""
        if routing.get("source_channel", ChannelType.TELEGRAM.value) != ChannelType.TELEGRAM.value:
            return
        notifier = _telegram_notifier(self.settings, self.audit, approvals=self.approvals, plans=self.plans)
        if notifier is None:
            return
        try:
            await notifier.say(routing, text, reply_markup)
        except Exception as exc:  # noqa: BLE001
            self.audit.append(AuditEventType.ERROR, actor="notifier", payload={"error": "say_failed", "reason": str(exc)})

    async def send_file(self, routing: dict[str, str], path: str, caption: str = "") -> None:
        """A file to the chat a job belongs to (the report a research job ends with). Best effort, like every notification."""
        if routing.get("source_channel", ChannelType.TELEGRAM.value) != ChannelType.TELEGRAM.value or not routing.get("source_chat_id"):
            raise DeliveryUnavailable("This channel cannot send research reports automatically")
        client = _telegram_client(self.settings, self.audit)
        if client is None:
            raise DeliveryUnavailable("Telegram is not configured for report delivery")
        try:
            await client.send_document_file(routing["source_chat_id"], path, caption)
        except Exception as exc:  # noqa: BLE001
            self.audit.append(AuditEventType.ERROR, actor="notifier", payload={"error": "send_file_failed", "reason": str(exc)})
            raise

    async def notify(self, task: TaskRecord) -> None:
        source_channel = task.metadata.get("source_channel") or ChannelType.TELEGRAM.value
        if source_channel == ChannelType.MCP.value and task.status == TaskStatus.AWAITING_APPROVAL and (chat := self.owners_chat()):
            # Another agent reads its own answers. What only the owner may decide goes to the owner's phone.
            task = task.model_copy(update={"metadata": {**task.metadata, **chat, "asked_by": source_channel}})
            source_channel = chat["source_channel"]
        sink: TaskNotificationSink | None = None
        if source_channel == ChannelType.TELEGRAM.value:
            sink = _telegram_notifier(self.settings, self.audit, approvals=self.approvals, plans=self.plans, cards=self.cards, shown=self.shown)
        elif source_channel == ChannelType.WHATSAPP.value:
            sink = _whatsapp_notifier()
        if sink is None:
            return
        try:
            await sink.notify(task)
        except Exception as exc:
            self.audit.append(
                AuditEventType.ERROR, actor="notifier", task_id=task.id,
                payload={"error": "notify_failed", "channel": source_channel, "reason": str(exc)},
            )


def _heartbeat_seconds(settings: AppSettings) -> float:
    """How often a long step is reported on. A live card shows the screen while it is being used, so it is looked at more often."""
    seconds = settings.operator.heartbeat_seconds
    return min(seconds, CARD_MIN_SECONDS) if settings.channels.telegram.live_card else seconds


def _task_allows_tool_continue(repositories: Repositories, task_id: str) -> bool:
    task = repositories.tasks.get(task_id)
    if task is None:
        return False
    return task.status not in {TaskStatus.PAUSED, TaskStatus.CANCELLED}


def _screenshot_service(settings, repositories: Repositories) -> ScreenshotService | None:
    if not settings.adapters.desktop.screenshot_enabled:
        return None
    return ScreenshotService(
        settings.adapters.desktop,
        ArtifactService(settings.storage, repositories.artifacts),
    )



def _worker_config_context(registry, settings: AppSettings) -> str:
    persona_section = persona_prompt_section(settings.adapters.persona)
    # Rebuilt per decide() call via config_context_factory, so installing a
    # skill takes effect on the next step rather than needing a worker restart.
    skills_section = (
        skills_context_section(
            settings.adapters.skills.root_dir, settings.adapters.skills.max_skills_listed
        )
        if settings.adapters.skills.enabled
        else ""
    )
    # registry.vault_summary() used to be rendered here too. It lists the same
    # 24 tools with the same descriptions as registry.context() above, differing
    # only in the words "available/known_gap" versus "enabled/disabled" - ~790
    # tokens of duplication in every single Operator step. Measured: the static
    # prefix was 4247 tokens against an average completion of 93, so this loop
    # is prefill-bound and the catalog is the largest single item in it.
    return f"""{registry.context()}

{persona_section}

{skills_section}

Prefer conservative plans. Use registered tool names exactly and include explicit operations when a tool supports them. For exact JSON/REST APIs, prefer http.request when the target is allowlisted. If a needed connector is missing, refresh or install MCP when a matching server is known; otherwise use adapter.factory to scaffold and test a proposal instead of inventing unregistered tool names."""


# Long-running services get their own log file, named to match ybm.ps1's
# service names (`ybm logs <service>` / `ybm start` use the same strings) so
# a log file and a running process are trivially correlated. One-off CLI
# utility commands (doctor, db-*, config-*) share a catch-all "cli" log.
_COMMAND_SERVICE_NAMES = {
    "run-worker": "worker",
    "poll-telegram": "telegram_polling",
    "poll-whatsapp": "whatsapp",
    "run-coding-agent-session": "coding_agent_session",
}


def _configure_logging_for_command(command: str) -> None:
    service_name = _COMMAND_SERVICE_NAMES.get(command, "cli")
    try:
        configure_logging(load_settings(), service_name)
    except Exception:
        # Config itself might be broken (that's what `doctor` exists to
        # diagnose) - fall back to basic stderr logging rather than let a
        # settings-loading failure take down the command before it even runs.
        logging.basicConfig(level=logging.INFO, stream=sys.stderr)
        logging.getLogger(__name__).warning(
            "structured logging setup failed; falling back to basic logging", exc_info=True
        )


def main() -> None:
    parser = argparse.ArgumentParser("ybm")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        help="without one, `run`: set up what is missing, start everything, open the console, and end it all with Ctrl+C",
        choices=[
            "run",
            "doctor",
            "setup",
            "onboard",
            "start",
            "stop",
            "status",
            "logs",
            "ui-build",
            "ui-dev",
            "init-db",
            "config-summary",
            "config-set",
            "db-inspect",
            "db-clean",
            "db-reset",
            "trace-task",
            "poll-telegram",
            "poll-whatsapp",
            "run-worker",
            "run-coding-agent-session",
            "backup",
            "export",
            "health",
            "calibrate",
            "restore-check",
            "check-updates",
            "admin-url",
        ],
    )
    parser.add_argument("--session-root", default=None)
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--telegram-token", default=None, help="used by `setup` to save TELEGRAM_BOT_TOKEN")
    parser.add_argument("path", nargs="?", default=None,
                         help="dotted config path (config-set) / task id (trace-task) / service name (logs)")
    parser.add_argument("value", nargs="?", default=None, help="new value, for `config-set`")
    parser.add_argument("--days", type=int, default=30, help="retention window for `db-clean`")
    parser.add_argument("--yes", action="store_true", help="required to confirm `db-reset`")
    parser.add_argument("--json", action="store_true", help="raw JSON output for `trace-task`")
    parser.add_argument("--follow", "-f", action="store_true", help="follow log output, for `logs`")
    parser.add_argument("--lines", type=int, default=60, help="tail line count, for `logs`")
    parser.add_argument("--no-telegram", action="store_true", help="for `start`: skip the Telegram polling service")
    parser.add_argument("--no-whatsapp", action="store_true", help="for `start`: skip the WhatsApp polling service")
    parser.add_argument("--no-worker", action="store_true", help="for `start`: skip the worker, and with it the schedules and the coding session watcher")
    parser.add_argument("--no-localdeploy", action="store_true", help="for `start`: skip launching LocalDeploy")
    parser.add_argument("--open", action="store_true", help="for `start`: open the admin console in a browser once ready")
    parser.add_argument(
        "--foreground", action="store_true",
        help="for `start`: stay in the foreground until a service exits or a signal arrives "
             "(what a container or systemd Type=simple needs; a detached start would look like an immediate exit)",
    )
    parser.add_argument(
        "--quiet", action="store_true",
        help="for `doctor` and `setup`: print only what needs attention (what the launchers use)",
    )
    parser.add_argument("--out", default=None, help="output directory for `backup` (default: .agent_control/backups)")
    args = parser.parse_args()
    args.out = os.path.abspath(args.out) if args.out else None  # a folder named from where the command was given
    places.go_home()

    _configure_logging_for_command(args.command)

    if args.command == "run":
        from agent_control.supervisor import run_foreground
        raise SystemExit(run_setup(telegram_token=args.telegram_token, quiet=True) or run_foreground(
            no_telegram=args.no_telegram, no_whatsapp=args.no_whatsapp, no_worker=args.no_worker, no_localdeploy=args.no_localdeploy, open_browser=True,
        ))
    elif args.command == "doctor":
        raise SystemExit(run_doctor(quiet=args.quiet))
    elif args.command == "setup":
        raise SystemExit(run_setup(telegram_token=args.telegram_token, quiet=args.quiet))
    elif args.command == "admin-url":
        # The address to open the console at, already signed in. The one thing a
        # headless or containerised install needs to print, since there is no
        # launcher there to open a browser for you.
        print(admin_console_url())
        raise SystemExit(0)
    elif args.command == "onboard":
        raise SystemExit(run_onboard())
    elif args.command == "start":
        from agent_control.supervisor import run_foreground, start_all
        launch = run_foreground if args.foreground else start_all
        raise SystemExit(launch(
            no_telegram=args.no_telegram, no_whatsapp=args.no_whatsapp, no_worker=args.no_worker,
            no_localdeploy=args.no_localdeploy,
            open_browser=args.open,
        ))
    elif args.command == "stop":
        from agent_control.supervisor import stop_all
        raise SystemExit(stop_all())
    elif args.command == "status":
        from agent_control.supervisor import status_all
        raise SystemExit(status_all())
    elif args.command == "logs":
        from agent_control.supervisor import tail_log
        if not args.path:
            raise SystemExit("usage: ybm logs <service> [--follow] [--lines N]")
        raise SystemExit(tail_log(args.path, follow=args.follow, lines=args.lines))
    elif args.command == "ui-build":
        raise SystemExit(ui_build())
    elif args.command == "ui-dev":
        raise SystemExit(ui_dev())
    elif args.command == "init-db":
        init_db()
    elif args.command == "config-summary":
        config_summary()
    elif args.command == "config-set":
        if not args.path or args.value is None:
            raise SystemExit("usage: ybm config-set <dotted.path> <value>")
        ok, message = set_config_path(args.path, args.value)
        print(message)
        raise SystemExit(0 if ok else 1)
    elif args.command == "db-inspect":
        raise SystemExit(db_inspect())
    elif args.command == "db-clean":
        raise SystemExit(db_clean(args.days))
    elif args.command == "db-reset":
        raise SystemExit(db_reset(yes=args.yes))
    elif args.command == "trace-task":
        if not args.path:
            raise SystemExit("usage: ybm trace-task <task_id> [--json]")
        raise SystemExit(trace_task(args.path, as_json=args.json))
    elif args.command == "poll-telegram":
        asyncio.run(poll_telegram())
    elif args.command == "poll-whatsapp":
        asyncio.run(poll_whatsapp())
    elif args.command == "run-worker":
        asyncio.run(run_worker())
    elif args.command == "run-coding-agent-session":
        if not args.session_root or not args.session_id:
            raise SystemExit("--session-root and --session-id are required")
        asyncio.run(run_coding_agent_session(args.session_root, args.session_id))
    elif args.command == "backup":
        raise SystemExit(run_backup(args.out))
    elif args.command == "export":
        raise SystemExit(run_export(args.out))
    elif args.command == "health":
        raise SystemExit(run_health())
    elif args.command == "restore-check":
        raise SystemExit(run_restore_check())
    elif args.command == "calibrate":
        raise SystemExit(asyncio.run(run_calibrate()))
    elif args.command == "check-updates":
        settings = load_settings()
        if not settings.updates.check_enabled:
            print("Update checks are disabled (updates.check_enabled: false in config.yaml).")
            raise SystemExit(0)
        # This is the one outbound request anywhere in this codebase that a
        # user doesn't make in the moment - `ybm run`'s startup sequence
        # calls this same command unprompted. Recorded as a general
        # (task_id=None) audit event, visible in the admin console's
        # /api/audit view with no task filter, since egress.record_egress
        # itself requires a task_id and this action has none.
        _repositories, audit = build_repositories()
        audit.append(
            AuditEventType.EGRESS_CONTACTED,
            actor="updates",
            payload={"host": "api.github.com", "tool_name": "check_for_updates"},
        )
        result = check_for_updates()
        if result.status == "update_available":
            print(f"Update available: {result.latest_version} (currently {result.current_version}) - {result.release_url}")
        elif result.status == "up_to_date":
            print(f"Up to date ({result.current_version}).")
        elif result.status == "no_releases":
            print(f"Running {result.current_version}. {result.detail}")
        else:
            print(f"Could not check for updates: {result.detail}")
        raise SystemExit(0 if result.status != "check_failed" else 1)


if __name__ == "__main__":
    main()
