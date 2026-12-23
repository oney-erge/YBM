"""Shared "what happened" text for a task's notification (docs/archive/UI_UX_AUDIT.md
Phase 16) - pure formatting over `TaskRecord.metadata`, no channel API calls
anywhere in this file. Extracted out of `telegram_notifications.py` once
WhatsApp existed as a real second consumer to validate the extraction
against, the same reasoning `channels/base.py` already applied to the
classify/task stages.

Channel-specific richness (Telegram's inline Approve/Reject keyboard, its
screenshot-as-a-separate-photo delivery) stays in each channel's own
notifier module, layered on top of `format_task_message()`'s plain text.
"""

from __future__ import annotations

from pathlib import Path

from agent_control.human_text import clip_exact, describe_action, humanize, outside_exact, progress_phrase
from agent_control.orchestration.autonomy import is_code_work
from agent_control.error_text import explain_for_user, explain_tool_input_error, readable_reason
from agent_control.text import trim_text as _trim
from agent_control.schemas import ChannelType, TaskRecord, TaskStatus, utc_now
from agent_control.storage.redaction import redact_text
from agent_control.tools.mcp_client import mcp_output_text


def format_task_message(task: TaskRecord) -> str:
    """Channel-agnostic outbound text for a task, with credentials stripped.

    Every channel's notifier renders this, so it is the one place that can
    guarantee a credential read out of a user's file does not leave the system
    in a chat message (docs/archive/E2E_FINDINGS.md P0-1). The audit sink is covered
    separately by `AuditLogger.append`; a task's answer reaches the user through
    here regardless of which tool produced it.
    """
    return humanize(outside_exact(_format_task_message(task), redact_text))  # a command masks its own secrets (human_text.exact)


def _format_task_message(task: TaskRecord) -> str:
    if task.status == TaskStatus.RECEIVED:
        return "Got your message, working on it now…"
    if task.status in {TaskStatus.RUNNING, TaskStatus.RETRYING}:
        return progress_text(task)
    if task.status == TaskStatus.AWAITING_APPROVAL:
        preview = str(task.metadata.get("pending_approval_preview") or "").strip()
        actions = _pending_actions(task)
        asked = task.metadata.get("asked_by") == ChannelType.MCP.value
        lines = [f"Another agent on your computer asked me: {_trim(task.objective, 300)}\n"] if asked else []
        lines.append("I need your OK before I go on:" if actions else "I need approval before I can continue:")
        if actions:
            lines.extend(f"- {action}" for action in actions)
        elif preview:
            lines.append(preview)
        else:
            lines.append("(no preview available for this step)")
        lines = [clip_exact("\n".join(lines), 3600), ""]
        if asked:
            lines.append("Tap Approve or Reject.")  # a typed answer belongs to a conversation, and this task has none here
        elif actions:
            lines.append("Tap Approve, or reply 'approve', to go ahead. Say 'cancel' to stop.")
        else:
            lines.append("Reply 'approve' here to continue, or say 'cancel'.")
        return _trim("\n".join(lines), 3900)
    if task.status == TaskStatus.AWAITING_EXTERNAL:
        session = task.metadata.get("awaiting_external") if isinstance(task.metadata, dict) else None
        if isinstance(session, dict) and session.get("provider"):
            return f"{session['provider']} is working in the background. I will report back when it finishes."
        return "An external tool is working in the background. I will report back when it finishes."
    if task.status == TaskStatus.CANCELLED:
        return "Cancelled."
    if task.status == TaskStatus.CLARIFYING:
        question = str(task.metadata.get("clarifying_question") or "").strip()
        if question:
            return _trim(f"{question}\n\n(Reply here to continue this task, or say 'cancel'.)", 3900)
        return "I need more input to continue this task - reply here with details, or say 'cancel'."
    if task.status in {TaskStatus.BLOCKED, TaskStatus.FAILED}:
        error = _last_error(task)
        first_line = _failure_headline(task, error)
        lines = [first_line]
        lines.extend(_failure_lines(task))
        # "What was the last thing you actually tried?" is the first question a
        # user asks about a failure, and the answer is right there in
        # operator_history.
        attempt = _last_attempt_sentence(task)
        if attempt:
            lines.append(attempt)
        lines.extend(_blocker_report(task, error))
        return _trim("\n".join(lines), 3900)
    if task.status != TaskStatus.COMPLETED:
        return f"Status: {task.status.value}."

    # Synthesizer-produced focused answer wins over raw tool output.
    # The synthesizer was specifically prompted with the user's objective and
    # extracts ONLY what was asked for - sending the raw page dump instead
    # defeats the entire purpose of synthesis.
    synthesized = str(task.metadata.get("synthesized_answer") or "").strip()
    if synthesized:
        return _with_result_links(task, synthesized)

    answer = _completed_answer(task)
    if answer:
        return _with_result_links(task, answer)
    output = _last_output(task)
    if output:
        return _with_result_links(task, output)
    return _with_result_links(task, "Done.")


def _with_result_links(task: TaskRecord, message: str) -> str:
    """Append the URL/path a completed task produced, if the answer text does
    not already contain it.

    "Launch a web app" tasks stash the address in task.metadata["preview_url"],
    but the per-tool answer builders only look inside the tool's own output
    dict - so the reply was "The local workspace is ready." with no link, and
    the user had no way to reach the thing they asked for. The old plan-era
    formatter surfaced these via _result_lines(); nothing called it after the
    Operator migration, so the behavior was silently lost.
    """
    extras = []
    for label, value in (
        ("Open it here", task.metadata.get("preview_url") or _output_value(task, "preview_url")),
        ("Workspace", (task.metadata.get("workspace_dir") or _output_value(task, "workspace_dir")) if _workspace_holds_the_result(task) else None),
        ("Pull request", task.metadata.get("pull_request_url") or _output_value(task, "pull_request_url")),
    ):
        text = str(value or "").strip()
        if text and text not in message:
            extras.append(f"{label}: {text}")
    removed = task.metadata.get("removed_empty_folders")
    if isinstance(removed, list) and removed:
        names = ", ".join(Path(str(folder)).name for folder in removed[:5])
        extras.append(f"I also removed the empty folder{'s' if len(removed) > 1 else ''} the move had made: {names}")
    if not extras:
        return _trim(message, 3900)
    return _trim(message + "\n" + "\n".join(extras), 3900)


def _completed_answer(task: TaskRecord) -> str | None:
    result = task.metadata.get("last_tool_result")
    output = result.get("output") if isinstance(result, dict) else None
    if not isinstance(output, dict):
        return None
    tool_name = str(task.metadata.get("last_tool_name") or result.get("tool_name") or "")
    operation = str(output.get("operation") or "")

    if tool_name == "filesystem.manage":
        return _filesystem_answer(operation, output)
    if tool_name == "document.manage":
        return _document_answer(output)
    if tool_name in {"browser.open", "browser.control"}:
        return _browser_answer(operation, output)
    if tool_name == "computer.use":
        return _computer_answer(output)
    if tool_name == "code.interpreter":
        return _code_interpreter_answer(output)
    if tool_name == "workspace.manage":
        return _workspace_answer(output)
    if tool_name == "artifact.deliver":
        return _artifact_answer(output)
    if tool_name == "http.request":
        return _http_answer(output)
    if tool_name == "task.status":
        return str(output.get("summary") or output.get("text") or _last_output(task) or "").strip() or None
    if tool_name == "mcp.client":
        return _mcp_answer(output)
    return None


def _mcp_answer(output: dict) -> str:
    text = mcp_output_text(output).strip()
    if text:
        return _trim(text, 3600)
    return str(output.get("summary") or "MCP request completed.")


def _filesystem_answer(operation: str, output: dict) -> str:
    root = output.get("root")
    path = output.get("path")
    entries = output.get("entries") if isinstance(output.get("entries"), list) else []
    if operation == "read_file":
        text = str(output.get("text") or output.get("content_preview") or "").strip()
        header = f"I read {Path(str(path)).name if path else 'the file'}."
        if text:
            return f"{header}\n\n{text[:3400]}"
        return f"{header}\n\nNo readable text was extracted."
    if operation in {"inspect_folder", "collect_folder_snapshot"}:
        lines = [f"I found {len(entries)} item(s)" + (f" in {root}." if root else ".")]
        lines.extend(_entry_lines(entries, include_preview=False, limit=80))
        return "\n".join(lines)
    if operation == "search":
        lines = [f"I found {len(entries)} matching item(s)" + (f" under {root}." if root else ".")]
        lines.extend(_entry_lines(entries, include_preview=True, limit=12))
        return "\n".join(lines)
    if operation == "describe_folder":
        lines = [str(output.get("summary") or f"I described {len(entries)} file(s).")]
        lines.extend(_entry_lines(entries, include_preview=True, limit=20))
        return "\n".join(lines)
    if operation == "write_text_file":
        return f"I created the file:\n{path}"
    changed = output.get("changed_paths") if isinstance(output.get("changed_paths"), list) else []
    if changed:
        lines = [str(output.get("summary") or f"Changed {len(changed)} path(s).")]
        lines.extend(f"- {item}" for item in changed[:40])
        return "\n".join(lines)
    return str(output.get("summary") or "Filesystem request completed.")


def _entry_lines(entries: list, *, include_preview: bool, limit: int) -> list[str]:
    lines: list[str] = []
    for item in entries[:limit]:
        if not isinstance(item, dict):
            continue
        kind = "folder" if item.get("is_dir") else "file"
        name = item.get("relative_path") or item.get("path") or ""
        size = item.get("size_bytes")
        size_text = f" ({size} bytes)" if size is not None and kind == "file" else ""
        lines.append(f"- [{kind}] {name}{size_text}")
        if include_preview:
            preview = item.get("content_summary") or item.get("content_preview") or item.get("ocr_text")
            if preview:
                lines.append(f"  {str(preview)[:900]}")
    if len(entries) > limit:
        lines.append(f"- ... {len(entries) - limit} more item(s)")
    return lines


def _document_answer(output: dict) -> str:
    path = output.get("path")
    summary = output.get("summary") or output.get("text")
    if path and summary:
        return f"Here is what I found in {Path(str(path)).name}:\n\n{str(summary)[:3400]}"
    if summary:
        return str(summary)
    if path:
        return f"Document output created:\n{path}"
    return "Document task completed."


def _browser_answer(operation: str, output: dict) -> str:
    title = output.get("page_title") or "Untitled page"
    url = output.get("url") or output.get("browser_url")
    summary = str(output.get("summary") or "").strip()
    lower_summary = summary.lower()
    if "chatgpt" in str(url).lower() and any(marker in lower_summary for marker in ("log in", "sign up", "sign in", "login")):
        return (
            f"I opened ChatGPT, but the page appears to require login before I can send the prompt.\n\n"
            f"Page: {title}\nURL: {url}\n\n"
            "Log in in the opened browser session, then ask me to continue, or tell me to use normal web search instead."
        )
    lines = [f"Page: {title}"]
    if url:
        lines.append(f"URL: {url}")
    if output.get("visited_urls"):
        lines.append(f"Visited {len(output['visited_urls'])} page(s).")
    if summary:
        lines.append("")
        lines.append(summary[:3200])
    screenshot = output.get("screenshot_path")
    if screenshot:
        lines.append("")
        lines.append(f"Screenshot saved locally: {screenshot}")
    return "\n".join(lines)


def _computer_answer(output: dict) -> str:
    summary = str(output.get("final_summary") or output.get("summary") or "").strip()
    observation = output.get("observation") if isinstance(output.get("observation"), dict) else {}
    lines = []
    if summary:
        lines.append(summary)
    active = observation.get("active_window") if isinstance(observation, dict) else None
    if isinstance(active, dict) and active.get("title"):
        lines.append(f"Active window: {active['title']}")
    windows = observation.get("visible_windows") if isinstance(observation, dict) else None
    if isinstance(windows, list) and windows:
        lines.append("Visible windows:")
        for item in windows[:10]:
            if isinstance(item, dict) and item.get("title"):
                lines.append(f"- {item['title']}")
    screenshot = output.get("screenshot_path") or output.get("screenshot_uri")
    if screenshot:
        lines.append(f"Screenshot captured: {screenshot}")
    return "\n".join(lines) or "I inspected the desktop."


#: The file a code interpreter run writes its own code to. It is in `files_created` like anything else the run wrote, but it is an
#: implementation detail, never what the user asked to be made (artifact registration leaves it out for the same reason).
_INTERPRETER_SCRIPT = "script.py"


def _files_made_for_the_user(output: dict) -> list[str]:
    files = output.get("files_created") if isinstance(output.get("files_created"), list) else []
    return [str(item) for item in files if str(item) != _INTERPRETER_SCRIPT]


def _workspace_holds_the_result(task: TaskRecord) -> bool:
    """Whether the folder a task worked in is worth telling the user about.

    "Workspace: task_task_ab12..." is a label for a program. A script that only printed its answer ran in a scratch folder
    nobody needs; the folder that holds what was made (a page, a report, a project) is where the user goes next.
    """
    result = task.metadata.get("last_tool_result")
    output = result.get("output") if isinstance(result, dict) else None
    tool_name = str(task.metadata.get("last_tool_name") or (result.get("tool_name") if isinstance(result, dict) else "") or "")
    if tool_name == "code.interpreter" and isinstance(output, dict):
        return bool(_files_made_for_the_user(output))
    return True


def _code_interpreter_answer(output: dict) -> str:
    summary = str(output.get("summary") or "").strip()
    stdout = str(output.get("stdout") or "").strip()
    stderr = str(output.get("stderr") or "").strip()
    workspace = output.get("workspace_dir")
    files = _files_made_for_the_user(output)

    lines: list[str] = []
    if stdout:
        lines.append(stdout[:3000])
    elif summary:
        lines.append(summary)
    else:
        lines.append("The script ran successfully.")

    if files:
        lines.append("")
        lines.append("Created files:")
        lines.extend(f"- {item}" for item in files[:40])
    if workspace and files:
        # Where the files are matters; the folder a script that only printed an answer ran in is an internal detail.
        lines.append(f"Workspace: {workspace}")
    if stderr:
        lines.append("")
        lines.append("Errors:")
        lines.append(stderr[:1200])
    if stdout and summary and summary not in stdout:
        lines.append("")
        lines.append(summary)
    return "\n".join(lines)


def _workspace_answer(output: dict) -> str:
    url = output.get("preview_url") or output.get("url")
    workspace = output.get("workspace_dir")
    lines = [str(output.get("summary") or "The local workspace is ready.")]
    if url:
        lines.append(f"Open it here: {url}")
    if workspace:
        lines.append(f"Workspace: {workspace}")
    return "\n".join(lines)


def _artifact_answer(output: dict) -> str:
    if output.get("delivered"):
        path = output.get("path")
        return "I sent the file or screenshot." + (f"\n{path}" if path else "")
    return str(output.get("summary") or "Artifact delivery completed.")


def _http_answer(output: dict) -> str:
    status_code = output.get("status_code")
    url = output.get("url")
    body = output.get("json")
    if body is None:
        body = str(output.get("text") or "").strip()
    lines = [f"HTTP {status_code} from {url}"]
    if body:
        if isinstance(body, str):
            lines.append(body[:3400])
        else:
            import json

            lines.append(json.dumps(body, ensure_ascii=False, indent=2, default=str)[:3400])
    return "\n\n".join(lines)


def _failure_headline(task: TaskRecord, error: str | None) -> str:
    if not error:
        return "I could not complete this request."
    low = error.lower()
    # Only when Chrome itself cannot be reached. Any error that merely mentions "browser" used to say this, so a form
    # step with no fields was reported as "Chrome is not running".
    if any(marker in low for marker in ("devtools", "remote debugging", "websocket", "9222", "chrome is not")):
        return (
            "Browser task failed - Chrome is not running with remote debugging enabled.\n"
            "Start Chrome with: chrome --remote-debugging-port=9222 --remote-allow-origins=*"
        )
    if "planning" in low or "plan failed" in low or "no plan" in low:
        return "I could not plan this task."
    if "capability" in low or "disabled" in low or "not enabled" in low:
        return "A required capability is not enabled for this task."
    return "I could not complete this request."


def _tried(task: TaskRecord, limit: int = 6) -> list[str]:
    """What was tried, one short line each, from the task's own record: the distinct steps and how each ended."""
    history = task.metadata.get("operator_history")
    if not isinstance(history, list):
        return []
    seen: dict[str, str] = {}
    for item in history:
        if not isinstance(item, dict) or str(item.get("tool_name") or "").startswith("_") or not item.get("tool_name"):
            continue
        phrase = _step_phrase(item)
        status = str(item.get("status") or "")
        seen[phrase] = "worked" if status in {"succeeded", "ok", "completed"} else "did not work" if status in {"failed", "denied", "timeout", "rate_limited"} else status or "ran"
    return [f"- {phrase}: {result}" for phrase, result in list(seen.items())[-limit:]]


def _blocker_report(task: TaskRecord, error: str | None) -> list[str]:
    """The standard ending when a task cannot go on: what was tried, and the ways forward with a pick, so the person never gets a bare "I could not".

    The goal stays open (orchestration/goal_routing.py): "try again", or any of the routes below, continues it. The routes are a menu made from facts: what is switched off, what
    was declined, what the record shows; the first line of a route is the thing the person says.
    """
    lines: list[str] = []
    tried = _tried(task)
    if tried:
        lines.extend(["", "What I tried:", *tried])
    metadata = task.metadata if isinstance(task.metadata, dict) else {}
    low = (error or "").lower()
    routes: list[str] = []
    if any(word in low for word in ("capability", "disabled", "not enabled", "capability_disabled")):
        routes.append("Turn the missing access on in Settings, then say 'try again' and I will carry on from here.")
    if any(marker in low for marker in ("devtools", "remote debugging", "chrome is not")):
        routes.append("Start Chrome with remote debugging (the command above), then say 'try again'.")
    routes.append("Say 'try again' and I will keep working on it from where it stopped, using a different way than the ones above.")
    if "claude_code" not in (metadata.get("declined_methods") or []) and is_code_work(metadata):
        routes.append("Say 'hand it to Claude Code' and a coding agent on this computer takes it, with what I learned.")
    routes.append("Tell me what you see or what you would change (a name, a place, a folder), and I will use it.")
    lines.extend(["", "Ways forward:", *(f"{chr(65 + index)}. {route}" for index, route in enumerate(routes[:4]))])
    lines.append("My pick: A. I am keeping this open, so any of these continues it.")
    return lines


def _failure_lines(task: TaskRecord) -> list[str]:
    lines = []
    gap = task.metadata.get("fulfillment_gap")
    if gap:
        lines.append(f"What was missing: {str(gap).replace('_', ' ')}.")
    error = _last_error(task)
    if error:
        lines.append(_trim(explain_tool_input_error(error), 900))
    return lines


def _pending_actions(task: TaskRecord) -> list[str]:
    """The step or steps waiting for approval, each as a sentence, from the task's own record."""
    batch = task.metadata.get("operator_pending_batch")
    # Of a batch, the calls that are waiting for the answer, riskiest first; the others run either way.
    calls = (batch.get("asking") or batch.get("calls")) if isinstance(batch, dict) else None
    if not calls and isinstance(task.metadata.get("operator_pending_call"), dict):
        calls = [task.metadata["operator_pending_call"]]
    actions: list[str] = []
    for call in calls or []:
        if isinstance(call, dict) and call.get("tool_name"):
            tool_input = call.get("tool_input") if isinstance(call.get("tool_input"), dict) else {}
            # What a click lands on and what a script would do come from the program, never from the model's input.
            tool_input = {key: value for key, value in tool_input.items() if key not in ("lands_on", "warning")}
            tool_input.update({key: call[key] for key in ("lands_on", "warning") if call.get(key)})
            said = describe_action(str(call["tool_name"]), tool_input)
            actions.append(f"{said}\nWarning: {tool_input['warning']}." if tool_input.get("warning") else said)
    if len(actions) > 12:
        actions = [*actions[:12], f"and {len(actions) - 12} more steps that are not shown here: open the console before you approve"]
    return actions


def _latest_real_step(task: TaskRecord) -> dict | None:
    history = task.metadata.get("operator_history")
    if not isinstance(history, list):
        return None
    return next(
        (
            item
            for item in reversed(history)
            if isinstance(item, dict) and not str(item.get("tool_name") or "").startswith("_")
        ),
        None,
    )


def _step_phrase(step: dict) -> str:
    tool_input = step.get("input") if isinstance(step.get("input"), dict) else {}
    return progress_phrase(str(step.get("tool_name") or ""), str(tool_input.get("operation") or ""), tool_input)


def progress_text(task: TaskRecord) -> str:
    """One plain sentence about what is going on now, for a progress update.

    No tool names, no paths, no outcome codes and no model reasoning: those are in the task trace
    for whoever wants them. A person asked for something and wants to know it is being worked on,
    roughly where it is, and how long it has been.
    """
    plan = task.metadata.get("plan_parts") if isinstance(task.metadata, dict) else None
    if isinstance(plan, list) and plan and task.status == TaskStatus.RUNNING:
        # A planned task: say which part is being worked on, which is more use than the last tool's name.
        started = min(max(int(task.metadata.get("plan_index") or 0), 1), len(plan))
        title = str(plan[started - 1].get("title") or "") if isinstance(plan[started - 1], dict) else ""
        text = f"Working on part {started} of {len(plan)}" + (f": {title}…" if title else "…")
        return text + _time_so_far(task)
    step = _latest_real_step(task)
    if step is None:
        return "Working on it: that did not work, so I am trying another way…" if task.status == TaskStatus.RETRYING else "On it."
    if task.status == TaskStatus.RETRYING or str(step.get("status") or "") in {"failed", "denied", "timeout"}:
        text = "Working on it: that last step did not work, so I am trying another way…"
    else:
        text = f"Working on it: {_step_phrase(step)}…"
    return text + _time_so_far(task)


def _time_so_far(task: TaskRecord) -> str:
    """How long it has been, once it has been a while; the heartbeat adds how long the current step has taken."""
    created = getattr(task, "created_at", None)
    minutes = 0
    if created is not None:
        try:
            minutes = int((utc_now() - created).total_seconds() // 60)
        except TypeError:
            minutes = 0
    waiting = int(task.metadata.get("progress_waiting_seconds") or 0) if isinstance(task.metadata, dict) else 0
    if minutes >= 2:
        return f" ({minutes} min so far)"
    if waiting >= 20:
        return f" (still going, {waiting} s on this step)"
    return ""


def _last_attempt_sentence(task: TaskRecord) -> str | None:
    """What the last step was and how it ended, as a sentence."""
    step = _latest_real_step(task)
    if step is None:
        return None
    status = str(step.get("status") or "")
    phrase = _step_phrase(step)
    if status == "denied":
        return f"The last thing I tried was {phrase}, and I was not allowed to."
    if status in {"failed", "timeout", "rate_limited"}:
        reason = readable_reason(explain_tool_input_error(str(step.get("error") or "")))
        return f"The last thing I tried was {phrase}, and it did not work" + (f": {reason}." if reason else ".")
    return None


def _latest_attempt_summary(task: TaskRecord) -> str | None:
    """Last real step the operator took, for the "what went wrong" message.

    Reads operator_history. This used to read metadata["attempt_history"], a
    plan-era field with zero writers since P3 - so it silently returned None
    and every failure message lost its explanation. See docs/archive/HISTORY.md §3.3.
    """
    history = task.metadata.get("operator_history")
    if not isinstance(history, list) or not history:
        return None
    latest = next(
        (
            item
            for item in reversed(history)
            if isinstance(item, dict) and not str(item.get("tool_name") or "").startswith("_")
        ),
        None,
    )
    if not latest:
        return None
    tool = latest.get("tool_name") or "tool"
    status = latest.get("status") or "unknown"
    # Name the operation and the thing it acted on. "filesystem.manage ended
    # with succeeded" tells the operator nothing they can follow; "read_file
    # on budget.csv" is the same information they would have watched over
    # someone's shoulder.
    tool_input = latest.get("input") if isinstance(latest.get("input"), dict) else {}
    operation = str(tool_input.get("operation") or "").strip()
    target = next(
        (
            str(tool_input[key])
            for key in ("path", "root", "query", "url", "name", "folder_path", "objective")
            if tool_input.get(key)
        ),
        "",
    )
    described = f"{tool} {operation}".strip()
    if target:
        described += f" on {_trim(target, 120)}"
    line = f"Latest attempt: {described} ended with {status}."
    # Why it chose this, which the model already produced and nothing kept.
    reasoning = str(latest.get("reasoning") or "").strip()
    if reasoning:
        line += f"\nWhy: {_trim(reasoning, 300)}"
    detail = str(latest.get("error") or "").strip()
    if detail and status != "succeeded":
        line += f"\nReason: {_trim(explain_tool_input_error(detail), 500)}"
    return _trim(line, 900)


def _output_value(task: TaskRecord, key: str) -> str | None:
    result = task.metadata.get("last_tool_result")
    if not isinstance(result, dict):
        return None
    output = result.get("output")
    if isinstance(output, dict) and output.get(key):
        return str(output[key])
    return None


def _last_output(task: TaskRecord) -> str | None:
    result = task.metadata.get("last_tool_result")
    if not isinstance(result, dict):
        return None
    output = result.get("output")
    if isinstance(output, dict):
        terminal_output = output.get("terminal_output")
        if isinstance(terminal_output, list) and terminal_output:
            last = terminal_output[-1]
            if isinstance(last, dict) and last.get("content"):
                return str(last["content"]).strip()
        for key in ("final_summary", "summary", "stdout", "response", "text"):
            if output.get(key):
                return str(output[key]).strip()
    return None


def _last_error(task: TaskRecord) -> str | None:
    # `planning_error` / `last_replan_reason` used to be chained in here as
    # further fallbacks; both were plan-era keys with zero writers left after
    # P3, so they could only ever contribute None (docs/archive/HISTORY.md Part 2 §4
    # item 10). Same for `intervention_summary` in _failure_lines() above.
    fallback = task.metadata.get("last_worker_error")
    result = task.metadata.get("last_tool_result")
    if not isinstance(result, dict):
        return fallback
    value = result.get("error_message") or fallback
    if not value:
        return None
    # Stored worker errors are describe_exception strings - correct for the
    # trace, unreadable in a chat message. Anything already written for a
    # person passes through untouched.
    return explain_for_user(str(value))
