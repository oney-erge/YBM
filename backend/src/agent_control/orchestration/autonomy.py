"""How much the assistant does without asking (three levels), and the one thing it never does alone: spend the owner's money.

Levels (`operator.autonomy_level`):

1. Ask: asks before meaningful implementation choices.
2. Balanced (the default): chooses routine details, asks when a missing fact blocks the work.
3. Autonomous: does not ask. It works out what is meant, says what it assumed, chooses methods and recovery routes, and the routine
   approvals a tool call would wait for are granted by the assistant itself and recorded as such.

Two things wait for the owner at every level: a payment or purchase (`payment_reason`), and any call whose risk is critical (an
unrecoverable change). Neither the level nor a grant ("Allow for this task") covers them.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from agent_control.schemas import RiskLevel, ToolCallRequest

ASK, BALANCED, AUTONOMOUS = 1, 2, 3

#: The old five-level `initiative_level` as a new level: 1-2 asked, 3 was balanced, 4-5 chose for themselves.
_FROM_LEGACY = {1: ASK, 2: ASK, 3: BALANCED, 4: AUTONOMOUS, 5: AUTONOMOUS}


def level_from_legacy(value: int) -> int:
    return _FROM_LEGACY.get(int(value), BALANCED)


def autonomy_of(metadata: Mapping[str, Any] | None) -> int:
    """How much the task asks questions (1-3). While the person is away it does not stop to ask (orchestration/away.py)."""
    return AUTONOMOUS if (metadata or {}).get("away") else _chosen_level(metadata)


def _chosen_level(metadata: Mapping[str, Any] | None) -> int:
    """The level the owner set for the task; a task made before the levels were three keeps what it meant."""
    value = (metadata or {}).get("initiative_level")
    if isinstance(value, bool) or not isinstance(value, int):
        return BALANCED
    return value if 1 <= value <= 3 else level_from_legacy(value)


# --- money -------------------------------------------------------------------------------------------------------------------------------

#: Words on a button, a link or in a goal that spend money or commit to paying. A guard, not the whole defence: the purchase skill says the same
#: and the model is told it first. It is deliberately broad; a false match costs one tap, a miss costs an order.
_PAYMENT_WORDS = re.compile(
    r"\b(?:place\s+(?:your\s+|my\s+|the\s+)?order|pay\s+now|pay\s+with|buy\s+now|buy\s+it|complete\s+(?:the\s+|my\s+|your\s+)?(?:purchase|order|checkout|payment)"
    r"|confirm\s+(?:the\s+|my\s+|your\s+)?(?:purchase|order|payment)|submit\s+(?:the\s+|my\s+|your\s+)?(?:order|payment)|checkout|check\s+out"
    r"|purchase|subscribe|start\s+(?:my\s+|your\s+|a\s+)?(?:free\s+)?trial|add\s+(?:a\s+)?payment|add\s+(?:a\s+)?card|order\s+(?:it|now|this|that|me)\b"
    r"|pay\s+[$\u20ac\u00a3]?\s?\d|pay\s+[$\u20ac\u00a3])",
    re.IGNORECASE,
)
#: Field names that only a payment form has.
_CARD_FIELDS = re.compile(r"(?:card[\s_-]?number|cc[\s_-]?num|cvv|cvc|security[\s_-]?code|expir(?:y|ation)|credit[\s_-]?card|debit[\s_-]?card)", re.IGNORECASE)
#: Operations that only look (nothing is clicked, typed or submitted): never a payment.
_LOOKING = frozenset({"open", "search", "research", "inspect_tabs", "screenshot", "summarize_page", "research_pages", "observe", "extract_page_state", "navigate", "read"})
_ACTING_TOOLS = frozenset({"browser.control", "computer.use", "desktop.control"})


def button_pays(name: str) -> str | None:
    """A button or link named "Pay", "Buy ...", or "... and pay" takes money, whatever else it says."""
    words = name.lower().replace("-", " ").split()
    if words and (words[0] in ("pay", "buy") or words[-2:] == ["and", "pay"]):
        return f"it would {' '.join(words[:4])}"
    return None


def payment_reason(request: ToolCallRequest) -> str | None:
    """Why this call would spend money, or None. Such a call is an approval-only action at every autonomy level."""
    return payment_in(request.tool_name, request.input)


def payment_in(tool_name: str, tool_input: Mapping[str, Any] | None) -> str | None:
    """The same test on a tool name and its input, so the record of a finished step can be read the way the request was."""
    if tool_name not in _ACTING_TOOLS or not isinstance(tool_input, Mapping):
        return None
    operation = str(tool_input.get("operation") or "")
    if operation in _LOOKING:
        return None
    try:
        text = json.dumps(tool_input, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(tool_input)
    found = _CARD_FIELDS.search(text)
    if found:
        return f"it fills in payment details ({found.group(0).strip()})"
    found = _PAYMENT_WORDS.search(text)
    if found:
        return f"it would {found.group(0).strip().lower()}"
    # The name of the one thing being pressed, where it is known: what a click lands on, or the words a browser click goes by.
    for name in (tool_input.get("lands_on"), tool_input.get("target"), tool_input.get("text") if operation == "click" else None):
        if isinstance(name, str) and (reason := button_pays(name)):
            return reason
    return None


def order_in(name: str, *, button: bool = False) -> str | None:
    """Whether a control standing in a window means that Enter could send an order: a card field, or a button that pays. A mere
    "Subscribe" or "Checkout" elsewhere on a page does not, and a link's "Purchase history" does not either."""
    found = _CARD_FIELDS.search(name)
    if found:
        return f"the window takes payment details ({found.group(0).strip()})"
    starts = ("place", "pay", "buy", "complete", "confirm", "submit", *(("order", "purchase", "start", "add") if button else ()))
    for found in _PAYMENT_WORDS.finditer(name):  # every match: "Subscribe and pay now" starts with a harmless one
        if found.group(0).lower().startswith(starts):
            return f"the window has a button to {found.group(0).strip().lower()}"
    return button_pays(name) if button else None


# --- the hand-over question -------------------------------------------------------------------------------------------------------------

def may_ask_to_hand_over(metadata: Mapping[str, Any] | None) -> bool:
    """Whether the assistant may ask "hand this to a coding agent?". At the autonomous level it never asks a question like that: when its own ways have run
    out the task ends with the blocker report, which names the hand-over as a route the person can pick ("say 'hand it to Claude Code'").
    On 11/19 it asked at the top level, about a text edit of a plan."""
    return autonomy_of(metadata) < AUTONOMOUS


#: Tools whose use shows the task is code work, the one kind a coding agent is for.
_CODE_TOOLS = frozenset({"code.interpreter", "coding.agent", "adapter.factory", "workspace.manage"})


def is_code_work(metadata: Mapping[str, Any] | None) -> bool:
    """Whether handing the task to a coding agent fits it: it was taken for development, or its own steps ran or wrote code. Judged from the record, not the
    words. A plan edit, a search or a question about a date is not: on 11/19 a revised plan that was blocked by a false check ended with "say 'hand it to
    Claude Code'", which the owner had said must never be offered for a simple thing (sealed exam, v4_plan_revise_twice)."""
    metadata = metadata or {}
    if str(metadata.get("task_type") or "") == "development":
        return True
    intent = metadata.get("orchestration_intent")
    if isinstance(intent, Mapping) and str(intent.get("route") or "") in _CODE_TOOLS:
        return True
    return any(isinstance(entry, Mapping) and str(entry.get("tool_name") or "") in _CODE_TOOLS for entry in metadata.get("operator_history") or [])


# --- approvals the assistant grants itself ----------------------------------------------------------------------------------------------

def grants_itself(metadata: Mapping[str, Any] | None, request: ToolCallRequest) -> bool:
    """Whether the assistant approves this call itself: only at the autonomous level, never for money, never for a critical call.

    Only the level the owner set counts here. Away mode approves nothing but the access groups chosen for it (executor.py).

    Policy has already decided that the capability is enabled and the call is inside its scope; this only skips the wait for a person.
    """
    if _chosen_level(metadata) < AUTONOMOUS:
        return False
    if payment_reason(request) is not None or request.input.get("warning"):
        return False
    return request.risk_level != RiskLevel.CRITICAL
