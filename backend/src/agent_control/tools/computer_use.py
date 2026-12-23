from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from agent_control.config import ComputerUseAdapterConfig
from agent_control.llm.providers import LLMProvider
from agent_control.orchestration.autonomy import order_in, payment_in
from agent_control.prompts import prompt_text, render_prompt
from agent_control.schemas import Capability, RiskLevel, ToolCallRequest, ToolCallResult, ToolResultStatus
from agent_control.tools import screen
from agent_control.tools.contracts import (
    ComputerActInput,
    ComputerObserveInput,
    ComputerRunGoalInput,
    ComputerUseOutput,
)
from agent_control.tools.spec import (
    Adapters,
    Definitions,
    RegistryDeps,
    ToolDefinition,
    capability_enabled,
    failed_result,
    same_output_schema,
)


logger = logging.getLogger(__name__)

#: A goal stops itself before the worker's clock for one step (limits.task_budget_seconds, 600) would end the whole task.
RUN_GOAL_SECONDS = 480.0


class ComputerBackend(Protocol):
    def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
        ...

    def execute_action(self, action: dict[str, Any], config: ComputerUseAdapterConfig) -> dict[str, Any]:
        ...


class ComputerUseAdapter:
    """The desktop as a tool: look, do one action, or work a goal step by step. The screen itself is tools/screen.py."""

    def __init__(
        self,
        config: ComputerUseAdapterConfig,
        provider: LLMProvider | None = None,
        backend: ComputerBackend | None = None,
        should_continue: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self._blind = False  # set once a call with a picture fails: the rest of the goal is worked from the element list
        self.backend = backend or screen.WindowsScreen()
        self.should_continue = should_continue or (lambda task_id: True)
        self._seen: dict[str, dict[str, Any]] = {}  # task id -> the last observation, so an element number given to `act` means what it meant when shown

    def lands_on(self, request: ToolCallRequest) -> str:
        """The name of what an `act` call would press, from the last look. Policy reads it before the call runs, so that pressing
        "Place your order" by its number, by its place or with Enter is judged like pressing it by its name."""
        action, observation = request.input.get("action"), self._seen.get(request.task_id or "")
        if request.input.get("operation") != "act" or not isinstance(action, dict) or not observation:
            return ""
        try:
            return self._spends(screen.to_pixels(action, observation), observation)[0]
        except ValueError:  # an action the screen cannot take; the call itself says why
            return ""

    def _spends(self, pixels: dict[str, Any], observation: dict[str, Any]) -> tuple[str, str | None]:
        return _spends(pixels, observation, getattr(self.backend, "names_at", None))

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        if not self.config.enabled:
            return failed_result(request, "computer-use adapter is disabled")
        operation = str(request.input.get("operation") or "observe")
        try:
            if operation == "observe":
                output = await self._observe(request)
            elif operation == "act":
                output = await self._act(request)
            elif operation == "run_goal":
                output = await self._run_goal(request)
            else:
                return failed_result(request, f"unsupported computer-use operation: {operation}")
        except Exception as exc:
            return failed_result(request, f"computer-use operation failed: {exc}")

        output["operation"] = operation
        output["terminal_output"] = [_terminal_output(operation, output)]
        return ToolCallResult(request_id=request.id, status=ToolResultStatus.SUCCEEDED, output=output)

    async def _observe(self, request: ToolCallRequest) -> dict[str, Any]:
        observation = await self._look(request.task_id, bool(request.input.get("include_ui_tree", True)))
        shown = screen.view(observation)
        summary = _metadata_summary(observation)
        if request.input.get("summarize", True):
            summary = await self._summarize_observation(
                str(request.input.get("objective") or request.input.get("prompt") or ""),
                shown,
                fallback=summary,
            )
        return _output(shown, [], _screenshots(observation), summary, completed=True)

    async def _act(self, request: ToolCallRequest) -> dict[str, Any]:
        action = request.input.get("action") if isinstance(request.input.get("action"), dict) else {}
        if not action:
            raise ValueError("action is required for computer-use act")
        before = self._seen.get(request.task_id) or await self._look(request.task_id, True)
        pixels = screen.to_pixels(action, before)
        if _can_press(pixels):
            # Looked at again just before: the screen may no longer be what it was when this was asked for or approved.
            approved = str(request.input.get("lands_on") or "")
            name, reason = self._spends(pixels, await self._look(request.task_id, True))
            # A click must still land on what it was asked for; for keys a changed name matters only where money is involved.
            pointed = pixels.get("type") in ("click", "double_click", "drag")
            if approved != name and (reason or (approved and (pointed or _money(approved)))):
                money = f", and that spends money ({reason})" if reason else ""
                raise RuntimeError(f"not done: what is there now is '{name}'{money}; look again and ask with operation act")
        result = await asyncio.to_thread(self.backend.execute_action, pixels, self.config)
        observation = await self._look(request.task_id, True)
        change = screen.changed(before.get("screenshot_path"), observation.get("screenshot_path"))
        summary = f"{result.get('summary') or 'Action completed.'} After it, {change}."
        return _output(screen.view(observation), [{**action, "result": result, "change": change}], _screenshots(observation), summary, completed=True)

    async def _run_goal(self, request: ToolCallRequest) -> dict[str, Any]:
        """Look, decide one action, do it, write down what it changed; until the model says the goal is done, nothing works, or the steps run out."""
        objective = str(request.input["objective"])
        max_steps = int(request.input.get("max_steps") or self.config.max_steps)
        include_ui_tree = bool(request.input.get("include_ui_tree", True))
        self._blind = False  # each goal tries the model that sees first; a vision model that was down may be up now
        if request.input.get("require_vision", False) and not _has_multimodal_provider(self.provider):
            raise RuntimeError("local multimodal LLM is not available for computer-use run_goal")

        record = _Record()
        actions_taken: list[dict[str, Any]] = []
        screenshots: list[str] = []
        observation: dict[str, Any] = {}
        left_at: dict[str, int] | None = None  # where the mouse was left; if it is somewhere else, the person has taken it
        seen = ""

        def stop(summary: str, *, completed: bool = False) -> dict[str, Any]:
            return _output(screen.view(observation), actions_taken, screenshots, summary, completed=completed)

        deadline = time.monotonic() + RUN_GOAL_SECONDS
        for step in range(max_steps):
            if step and time.monotonic() > deadline:
                return stop(f"I stopped after {step} step(s) because this call's time is up; ask again to go on. Last seen: {seen}")
            previous = observation.get("screenshot_path")
            observation = await self._look(request.task_id, include_ui_tree)
            screenshots.extend(_screenshots(observation))
            record.outcome(screen.changed(previous, observation.get("screenshot_path")) if record.pending else "")
            if record.stuck:
                return stop(f"I stopped: {record.stuck}")
            if not self.should_continue(request.task_id):
                return stop("Stopped before the next computer-use action.")
            try:
                decision = await self._next_action(objective, screen.view(observation), record)
            except ValueError as exc:
                if not record.unreadable():
                    return stop(f"I stopped: the model's replies could not be read ({str(exc)[:200]}).")
                continue
            seen = str(decision.get("seen") or decision.get("summary") or "")
            record.note(decision.get("note"))
            action = decision.get("action") if isinstance(decision.get("action"), dict) else {"type": "wait", "seconds": 1}
            if decision.get("completed") or action.get("type") == "done":
                return stop(str(decision.get("summary") or seen or "Objective completed."), completed=True)
            try:
                pixels = screen.to_pixels(action, observation)
            except ValueError as exc:
                record.refused(screen.describe(action, observation), str(exc))
                continue
            name, reason = self._spends(pixels, observation)
            if not reason and _can_press(pixels):  # and on the screen as it is now, not as it was when the model was asked
                name, reason = self._spends(pixels, await self._look(request.task_id, include_ui_tree))
            if reason:  # money waits for the owner at every level, and a goal's clicks are not approved one by one
                return stop(f"I stopped before pressing '{name}': {reason}. Spending money needs your yes; ask for that one step (operation act).")
            if not self.should_continue(request.task_id):
                return stop("Stopped before the next computer-use action.")
            if _moved(left_at, self._cursor()):
                return stop("I let go of the screen because the mouse was moved. Tell me to go on when you are done.")
            try:
                result = await asyncio.to_thread(self.backend.execute_action, pixels, self.config)
            except Exception as exc:  # noqa: BLE001 - an app that is not allowed, a window that is gone: the model is told and tries another way
                record.refused(screen.describe(action, observation), str(exc))
                continue
            left_at = self._cursor()
            actions_taken.append({**action, "result": result})
            record.done(screen.describe(action, observation), action, seen, field=_in_a_field(pixels, observation))
            await asyncio.sleep(self.config.step_delay_seconds)

        return stop(f"Stopped after {max_steps} step(s) without reaching the goal. Last seen: {seen}" if seen else f"Stopped after {max_steps} step(s) without reaching the goal.")

    async def _look(self, task_id: str, include_ui_tree: bool) -> dict[str, Any]:
        path = _screenshot_path(self.config.screenshot_dir, task_id)
        observation = await asyncio.to_thread(self.backend.observe, path, include_ui_tree=include_ui_tree, max_ui_elements=self.config.max_ui_elements)
        self._seen[task_id] = observation
        while len(self._seen) > 8:
            self._seen.pop(next(iter(self._seen)))
        return observation

    def _cursor(self) -> dict[str, int] | None:
        cursor = getattr(self.backend, "cursor", None)
        return cursor() if cursor else None

    async def _summarize_observation(self, objective: str, shown: dict[str, Any], *, fallback: str) -> str:
        if not _has_multimodal_provider(self.provider) or not shown.get("screenshot_path"):
            return fallback
        try:
            text = await self.provider.generate_multimodal_text(
                prompt_text("base/computer_use_system.md"),
                render_prompt("tasks/computer_use_observe.md", objective=objective or "Observe the desktop.", observation=_json_compact(shown)),
                [screen.model_image(str(shown["screenshot_path"]))],
            )
            return _clean_summary_text(text)
        except Exception as exc:
            return f"{fallback}\nVision summary unavailable: {exc}"

    async def _next_action(self, objective: str, shown: dict[str, Any], record: "_Record") -> dict[str, Any]:
        system = prompt_text("base/computer_use_system.md")
        # A number is offered only when there are numbers to choose from: with no list the 9B still answered {"element": 3}, 18 times of 18.
        user = render_prompt(
            "tasks/computer_use_decision.md", objective=objective, click=_CLICK_AN_ELEMENT if shown.get("elements") else _CLICK_A_POINT, history=record.history(), 
            notes=record.notes_text(), observation=_json_compact(shown),
        )
        if _has_multimodal_provider(self.provider) and not self._blind:
            try:
                reply = await self.provider.generate_multimodal_text(system, user, [screen.model_image(str(shown.get("screenshot_path")))])
            except Exception as exc:  # noqa: BLE001 - the model that sees may be down or refuse images (live 11/19: "hosted fallback" with the local vision model not running)
                self._blind = True
                logger.info("computer_use_without_vision: %s", str(exc)[:160])
            else:
                return _parse_json_object(reply)
        # No picture: the goal is worked from the window list and the element list (accessibility), which is how a person using a screen reader would.
        blind = system + "\nYou cannot see the screen. Decide only from the window list and the elements. Click an element by its number. Prefer launch_app and hotkey for opening things and typing."
        generate = getattr(self.provider, "generate_text", None)
        if generate is None:
            raise RuntimeError("no model is available for computer-use run_goal")
        return _parse_json_object(await generate(blind, user))


_CLICK_AN_ELEMENT = '{"type": "click", "element": 3} or {"type": "click", "x": 500, "y": 500}'
_CLICK_A_POINT = '{"type": "click", "x": 500, "y": 500}: the middle of the thing, as you see it in the picture (0 to 1000 across and down)'


class _Record:
    """What a goal has done so far, as the next decision reads it: each action, what the screen did (from code), what the model saw, and its notes."""

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._notes: list[str] = []
        self._last: tuple[str, str] | None = None  # the last action done, as (what it was, the model's words when it chose it)
        self._nothing: list[str] = []  # the run of actions that changed nothing
        self._unreadable = 0
        self._key = ""
        self._field = False
        self.stuck = ""

    @property
    def pending(self) -> bool:
        return self._last is not None

    def done(self, what: str, action: dict[str, Any], seen: str, *, field: bool = False) -> None:
        self._last = (what, seen)
        self._field = field
        self._key = "wait" if action.get("type") == "wait" else json.dumps(action, sort_keys=True, default=str)
        self._unreadable = 0

    def outcome(self, change: str) -> None:
        if self._last is None:
            return
        what, seen = self._last
        self._last = None
        # A click on a text field shows nothing (the cursor is not counted) and still worked: a 9B clicked it again and again.
        hint = "; it is a text field and has the focus now: type into it" if self._field and change.startswith("nothing") else ""
        line = f"{what}: {change}{hint}" + (f" | you saw: {seen[:140]}" if seen else "")
        if change.startswith("nothing") and self._key != "wait":
            self._nothing = [*self._nothing, self._key] if self._nothing and self._nothing[-1] == self._key else [self._key]
            if len(self._nothing) == 2:
                line += " | that has now done nothing twice: do something else"
            elif len(self._nothing) >= 3:
                self.stuck = f"'{what}' changed nothing three times."
        else:
            self._nothing = []
        self._add(line)

    def refused(self, what: str, why: str) -> None:
        self._add(f"{what}: not done, {why[:200]}")
        self._unreadable = 0

    def unreadable(self) -> bool:
        """Note a reply that was not readable; False after the third in a row."""
        self._unreadable += 1
        self._add("your reply was not the JSON object asked for")
        return self._unreadable < 3

    def note(self, value: Any) -> None:
        text = str(value or "").strip()[:160]
        if text and text.lower() not in ("empty", "none", "n/a") and text not in self._notes:
            self._notes.append(text)

    def history(self) -> str:
        shown = self._lines[-14:]
        first = len(self._lines) - len(shown) + 1
        return "\n".join(f"{number}. {line}" for number, line in enumerate(shown, start=first)) or "(nothing yet)"

    def notes_text(self) -> str:
        return "\n".join(f"- {note}" for note in self._notes[-8:]) or "(none)"

    def _add(self, line: str) -> None:
        self._lines.append(line)


def _in_a_field(pixels: dict[str, Any], observation: dict[str, Any]) -> bool:
    """Whether this is a click on a control the window lists as a text field."""
    if pixels.get("type") not in ("click", "double_click") or pixels.get("x") is None:
        return False
    return any(
        item.get("control_type") == "Edit" and (box := item.get("rectangle"))
        and box["left"] <= pixels["x"] <= box["right"] and box["top"] <= pixels["y"] <= box["bottom"]
        for item in observation.get("ui_tree") or []
    )


#: Enter (which can send a form whatever has the keyboard) and Space (which presses what has it), under every name pyautogui takes.
_ENTER_KEYS = frozenset({"enter", "return", "\n", "\r"})
_SPACE_KEYS = frozenset({"space", " "})
#: Not a button's name; it has the word the money check knows, so that pressing in a window that cannot be read is asked about.
_UNREADABLE = "purchase check impossible: the buttons of this window cannot be read"


def _keys(pixels: dict[str, Any]) -> set[str]:
    return {str(key).lower() for key in pixels.get("keys") or []} if pixels.get("type") == "hotkey" else set()


def _typed(pixels: dict[str, Any]) -> str:
    return str(pixels.get("text") or "") if pixels.get("type") == "type" else ""


def _can_press(pixels: dict[str, Any]) -> bool:
    """Whether an action can set off a button: a click, a drag, Enter or Space, or typed text with a new line or a space in it."""
    if pixels.get("type") in ("click", "double_click", "drag"):
        return True
    return bool(_keys(pixels) & (_ENTER_KEYS | _SPACE_KEYS)) or any(character in _typed(pixels) for character in "\r\n ")


def _reaches_further(pixels: dict[str, Any]) -> bool:
    """Whether keys may press a button other than the one with the keyboard: Enter sends a form, and a tab moves on before a space."""
    typed = _typed(pixels)
    return bool(_keys(pixels) & _ENTER_KEYS) or "\r" in typed or "\n" in typed or ("\t" in typed and " " in typed)


def _money(name: str) -> str | None:
    return payment_in("computer.use", {"operation": "act", "target": name}) if name else None


def _labels_a_button(item: dict[str, Any], buttons: list[dict[str, Any]]) -> bool:
    """Whether a piece of text stands inside a button: then it is that button's label."""
    box = item.get("rectangle")
    if not box:
        return False
    x, y = (box["left"] + box["right"]) / 2, (box["top"] + box["bottom"]) / 2
    return any(other["left"] <= x <= other["right"] and other["top"] <= y <= other["bottom"] for other in buttons)


def _spends(pixels: dict[str, Any], observation: dict[str, Any], under: Callable[[int, int], list[str]] | None = None) -> tuple[str, str | None]:
    """What an action (in screen pixels) would press, and why that spends money (None when it does not). `under` names what is under a
    point in any window; the element list holds the front window only."""
    if not _can_press(pixels):
        return "", None
    controls = observation.get("controls", observation.get("ui_tree")) or []
    elsewhere: list[dict[str, Any]] = []
    if pixels.get("type") in ("click", "double_click", "drag"):
        points = [(x, y) for x, y in ((pixels.get("x"), pixels.get("y")), (pixels.get("to_x"), pixels.get("to_y"))) if x is not None]
        names = [name for x, y in points for name in screen.controls_at(x, y, controls)]
        names += [name for x, y in points for name in (under(x, y) if under else [])]
        names += [str(pixels["named"])] if pixels.get("named") else []
    else:
        names = [observation["focused"]] if observation.get("focused") else []
        elsewhere = controls if _reaches_further(pixels) else []
    for name in names:
        if reason := _money(name):
            return name, reason
    buttons = [item["rectangle"] for item in elsewhere if item.get("control_type") == "Button" and item.get("rectangle")]
    for item in elsewhere:
        kind = item.get("control_type")
        if kind == "Text" and not _labels_a_button(item, buttons):
            continue  # what a page only says ("Enter the security code we texted") presses nothing
        name = screen.name_of(item)
        if reason := order_in(name, button=kind in ("Button", "Text")):
            return name, reason
    if observation.get("elements_problem"):
        return _UNREADABLE, _money(_UNREADABLE)
    return (names[0] if names else ""), None


def _moved(left_at: dict[str, int] | None, now: dict[str, int] | None) -> bool:
    return bool(left_at and now) and abs(left_at["x"] - now["x"]) + abs(left_at["y"] - now["y"]) > 40


def _screenshots(observation: dict[str, Any]) -> list[str]:
    return [str(observation["screenshot_path"])] if observation.get("screenshot_path") else []


def _output(shown: dict[str, Any], actions: list[dict[str, Any]], screenshots: list[str], summary: str, *, completed: bool) -> dict[str, Any]:
    return {
        "observation": shown,
        "actions_taken": actions,
        "screenshots": screenshots,
        "screenshot_path": shown.get("screenshot_path"),
        "screenshot_uri": shown.get("screenshot_uri"),
        "final_summary": summary,
        "completed": completed,
    }


def _screenshot_path(root: str, task_id: str) -> Path:
    directory = Path(root).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")  # two pictures within one second must not be one file
    safe_task = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("._") or "task"
    return directory / f"{safe_task}_{stamp}.png"


def _metadata_summary(observation: dict[str, Any]) -> str:
    active = observation.get("active_window") if isinstance(observation.get("active_window"), dict) else {}
    windows = observation.get("visible_windows") if isinstance(observation.get("visible_windows"), list) else []
    title = active.get("title") or "unknown"
    if title == "UI Automation unavailable" and windows:
        title = str(windows[0].get("title") or title)
    return f"Observed desktop. Active window: {title}. Visible windows: {len(windows)}."


def _has_multimodal_provider(provider: LLMProvider | None) -> bool:
    return bool(provider and hasattr(provider, "generate_multimodal_text"))


def _parse_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", stripped, re.DOTALL)
        if not match:
            raise ValueError(f"computer-use decision was not JSON: {text[:500]}")
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("computer-use decision JSON must be an object")
    return parsed


def _clean_summary_text(text: str) -> str:
    stripped = text.strip()
    fenced = re.fullmatch(r"```(?:json|text)?\s*(.*?)\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        stripped = fenced.group(1).strip()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return stripped
    if isinstance(payload, dict):
        for key in ("summary", "description", "text", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return stripped


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:16000]


def _terminal_output(operation: str, output: dict[str, Any]) -> dict[str, Any]:
    summary = output.get("final_summary") or f"computer.use {operation} completed."
    screenshot = output.get("screenshot_path")
    content = f"{summary}\nScreenshot: {screenshot}" if screenshot else str(summary)
    return {"content": content, "is_final": True, "exit_code": 0}


def register(deps: RegistryDeps, definitions: Definitions, adapters: Adapters) -> None:
    settings = deps.settings
    enabled = (
        settings.adapters.computer_use.enabled
        and settings.adapters.desktop.control_enabled
        and capability_enabled(settings, Capability.DESKTOP_CONTROL)
    )
    definitions.append(
        ToolDefinition(
            name="computer.use",
            group="desktop",
            provides=('click', 'type', 'open', 'app', 'press', 'key', 'screen', 'window', 'mouse', 'keyboard', 'desktop', 'control',),
            capability=Capability.DESKTOP_CONTROL,
            enabled=enabled,
            description="see and control the local Windows desktop; positions are on a 0-1000 scale of the screenshot, or the number of an element from the last observe",
            operations=("observe", "act", "run_goal"),
            operation_schemas={
                "observe": ComputerObserveInput,
                "act": ComputerActInput,
                "run_goal": ComputerRunGoalInput,
            },
            output_schema=ComputerUseOutput,
            operation_output_schemas=same_output_schema(("observe", "act", "run_goal"), ComputerUseOutput),
            default_operation="observe",
            operation_risks={
                "observe": RiskLevel.LOW,
                "act": RiskLevel.CRITICAL,
                "run_goal": RiskLevel.CRITICAL,
            },
        )
    )
    if settings.adapters.computer_use.enabled:
        adapters["computer.use"] = ComputerUseAdapter(
            settings.adapters.computer_use,
            provider=deps.provider,
            should_continue=deps.should_continue,
        )

    # NOTE: There used to be a `desktop.screenshot` ToolDefinition here, but no
    # adapter was ever registered for it - the planner happily picked it from
    # the catalog and execution then failed with "tool adapter not registered".
    # All real screenshot work is done by `computer.use observe` (captures +
    # returns the image) and `artifact.deliver send_screenshot` (delivers it).
    # The legacy `/screenshot` command in telegram.py is a separate code path
    # that uses Capability.DESKTOP_SCREENSHOT directly, unaffected by removing
    # this tool advertisement.
