"""Names of the pseudo-entries a check appends to `operator_history`, so the next decide() call can see why `done` was turned down.

They are observations, not work: `_tool_call_count()` leaves them out of the step budget. They live here, not in the worker, so the
modules that write them (answer_checks.py) and the worker that reads them do not import each other.
"""

from __future__ import annotations

from typing import Any

CHECK_ENTRY_FULFILLMENT = "_fulfillment_check"
CHECK_ENTRY_AUDIT = "_audit_check"
CHECK_ENTRY_CLARIFICATION = "_clarification_check"
# Offered once, when the same call keeps returning the same result: answer with what there is instead of stopping.
CHECK_ENTRY_STUCK = "_stuck_check"
# A calculated number in the answer that no tool result produced (orchestration/number_check.py).
CHECK_ENTRY_NUMBER = "_number_check"
# What the task's own evidence says to do next (orchestration/ladder.py): a search that is settled, a script to write, a result
# that is not where the request said.
CHECK_ENTRY_STRATEGY = "_strategy_check"
# A change of approach after the task went nowhere (orchestration/retry.py): why, what to do instead, what already failed. The prompt shows what came before it as
# short lines, not as the failed transcript.
CHECK_ENTRY_APPROACH = "_approach_check"
# Left at a check-in: a task that ran past its step limit and goes on (operator.check_ins), with the calls that already worked.
CHECK_ENTRY_CHECK_IN = "_check_in"
# Where one piece of the request ended and the next began (orchestration/work_order.py). What the task counts, it counts from here.
CHECK_ENTRY_PIECE = "_piece"
CHECK_ENTRY_NAMES = frozenset(
    {CHECK_ENTRY_FULFILLMENT, CHECK_ENTRY_AUDIT, CHECK_ENTRY_CLARIFICATION, CHECK_ENTRY_STUCK, CHECK_ENTRY_NUMBER,
     CHECK_ENTRY_STRATEGY, CHECK_ENTRY_APPROACH, CHECK_ENTRY_CHECK_IN, CHECK_ENTRY_PIECE}
)


#: How a call that did not work is written down. A timeout is one: the model was told that the search which never came back had "worked".
DID_NOT_WORK = frozenset({"failed", "denied", "timeout", "rate_limited"})


def since_last(history: list[dict[str, Any]], *names: str) -> list[dict[str, Any]]:
    """The entries after the last one with any of these names (all of them when there is none)."""
    for index in range(len(history) - 1, -1, -1):
        if isinstance(history[index], dict) and history[index].get("tool_name") in names:
            return history[index + 1:]
    return history


def this_attempt(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What was done since the current piece, or the current way of doing it, began. Older entries stay as evidence; the step budget, the stop markers and the
    look for repeated calls start anew with each."""
    return since_last(history, CHECK_ENTRY_APPROACH, CHECK_ENTRY_PIECE)
