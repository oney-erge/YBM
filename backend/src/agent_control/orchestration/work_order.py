"""The work order: the pieces a request is made of, where the work stands, and what is told about it.

A small model does a small thing well. "Sort my receipts, make a table of them and tell me what I spent each month" is three such things. Left to one
loop with one growing history, a 9B sorts, forgets the table and answers from what it remembers. So a request with several pieces of work is written down
as pieces, once, before the first step. Each piece runs in the ordinary loop with the ordinary tools, checks and approvals: it sees its own steps in full, the
earlier ones in one line each and what the earlier pieces gave, its result is checked against its own objective, and the person is told when it has ended. A request that is one thing is one piece and
costs no extra call.

A piece ends done (its result passed the checks) or stuck (every way was tried, orchestration/retry.py). A stuck piece does not end the request: the others
are done, and the answer says which one is not and why. When every piece has ended the Operator writes the answer from what they gave.

Whether a request has pieces is the model's call (one short question, answered as JSON), never a word list; code only decides whether the question is worth
asking. The state is kept with the task (`metadata["work"]`), so it survives a restart. Nothing here runs a tool or touches storage.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agent_control.human_text import humanize
from agent_control.orchestration import proof, retry
from agent_control.orchestration.check_entries import CHECK_ENTRY_PIECE, since_last
from agent_control.schemas import TaskRecord
from agent_control.tools.spec import UNTRUSTED_EXTERNAL, fenced

KEY = "work"
PIECES_MAX = 8
#: A longer request is not split: pieces written from the start of it would drop the rest.
REQUEST_CHARS = 8000
#: A request shorter than this, naming fewer than two places and written on one line, is one piece: asking would add seconds for nothing.
LONG_REQUEST_CHARS = 160
RESULT_CHARS = 3000
EARLIER_RESULT_CHARS = 500

WAITING, DONE, STUCK = "waiting", "done", "stuck"

#: What a task counts and notes while it works on one thing. A new piece and a new way start without them.
COUNTERS = frozenset({
    "operator_audit_gap_count", "operator_fulfillment_gap_count", "operator_number_gap_count", "operator_optional_question_recovery_count",
    "check_in_step_limit", "last_worker_error", "fulfillment_gap", "blocked_access", "synthesized_answer",
})
#: What one piece has used up of its own: its ways and its questions. A new way of doing the same piece does not give them back.
_OF_ONE_PIECE = frozenset({"retry_changes", "retry_handled_through", "clarify_count"})
#: What the message as a whole was taken to ask for: true of the request, not of one piece.
_WHOLE_REQUEST = frozenset({"orchestration_intent", "expected_postconditions"})

DRAFT_SYSTEM_PROMPT = """You write down the pieces of work in one request, for a helper that does them one after the other with tools.
The helper can read, write, move and rename files, read web pages, use the programs on the screen, and write and run programs.

Return ONLY JSON: {"pieces": [{"title": "...", "objective": "...", "leaves": "..."}]}

Rules:
- A piece is something with a result of its own: files sorted, a table written, a program that runs, a question answered.
- When the request is one thing, or many of the same small thing (read all these files and make one list), return {"pieces": []}.
- title: three to six words.
- objective: one complete instruction with the exact folders, file names, addresses, columns and formats from the request. Add nothing that was not asked for.
- leaves: what is new, moved or changed on the computer because of this piece, by name. "" when nothing is: it only reads, looks, counts or works something out.
- A program with everything it needs is one piece.
- Keep the order in which the work has to be done. At most 8 pieces.
- Telling the person the result is NOT a piece: the helper does that at the end, from what the pieces gave."""

_PLACE = re.compile(r"https?://\S+|[A-Za-z]:[\\/][^\s\"'<>|?*]+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|dev|gov|edu|co|ai)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Piece:
    title: str
    objective: str

    def as_dict(self) -> dict[str, str]:
        return {"title": self.title, "objective": self.objective, "state": WAITING, "result": ""}


def worth_asking(request: str) -> bool:
    """Whether asking the model for the pieces of this request is worth a call (its shape only, no words)."""
    text = (request or "").strip()
    places = {match.group(0).lower().rstrip(".,;)") for match in _PLACE.finditer(text)}
    return bool(text) and (len(text) >= LONG_REQUEST_CHARS or len(places) >= 2 or text.count("\n") >= 2)


def parse_pieces(raw: str | None) -> list[Piece]:
    """The pieces in a model's reply; nothing at all when the reply is not a clean list of at least two."""
    text = (raw or "").strip()
    try:
        payload = json.loads(text[text.index("{") : text.rindex("}") + 1])
    except ValueError:
        return []
    items = payload.get("pieces") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    pieces: list[Piece] = []
    seen: set[str] = set()
    left: list[str] = []
    waiting = ""  # what only reads or works something out belongs to the piece that uses it: "read the letters" and "write the list" are one thing
    for item in items:
        if not isinstance(item, dict):
            return []
        title = " ".join(str(item.get("title") or "").split())[:80]
        objective = " ".join(str(item.get("objective") or "").split())[:900]
        if not title or not objective or objective.casefold() in seen:
            return []
        seen.add(objective.casefold())
        leaves = " ".join(str(item.get("leaves", title) or "").split()).casefold().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if leaves and leaves not in left and len(pieces) < PIECES_MAX:
            pieces.append(Piece(title=title, objective=f"{waiting}{objective}"))
            left.append(leaves)
            waiting = ""
        elif pieces:
            also = " and more" if leaves and leaves not in left and not pieces[-1].title.endswith(" and more") else ""  # past the last piece there is room for
            pieces[-1] = Piece(title=f"{pieces[-1].title}{also}", objective=f"{pieces[-1].objective} {objective}")
        else:
            waiting += f"{objective} "
    return pieces if len(pieces) >= 2 else []


async def draft(provider: Any, request: str) -> list[Piece] | None:
    """Ask the model for the pieces; none when the request is one piece or the reply is no clean list. None when the model did not answer: ask again at the next step."""
    if provider is None or not worth_asking(request) or len(request) > REQUEST_CHARS:
        return []
    try:
        raw = await provider.generate_text(DRAFT_SYSTEM_PROMPT, f"Request:\n{request.strip()}")
    except Exception:  # noqa: BLE001 - writing the pieces down is a help; it must never fail a task
        return None
    return parse_pieces(raw)


# --- where the work stands ------------------------------------------------------------------------------------------------------------------


def pieces_of(metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
    kept = metadata.get(KEY)
    return [piece for piece in (kept.get("pieces") if isinstance(kept, Mapping) else None) or [] if isinstance(piece, dict)]


def current(metadata: Mapping[str, Any]) -> dict[str, Any] | None:
    """The piece being worked on. None for a request that is one piece, and when every piece has ended and the answer is being written."""
    return next((piece for piece in pieces_of(metadata) if piece.get("state") == WAITING), None)


def any_done(metadata: Mapping[str, Any]) -> bool:
    return any(piece.get("state") == DONE for piece in pieces_of(metadata))


def changes_used_up(metadata: Mapping[str, Any]) -> bool:
    """Whether a request in pieces has changed its approach as often as it may: a few times, and once more for each piece. Without a limit over the whole
    request, eight pieces that all fail for one reason were each tried in every way there is."""
    pieces = pieces_of(metadata)
    return bool(pieces) and int(metadata[KEY].get("changes") or 0) >= retry.MAX_CHANGES + len(pieces)


def changed_approach(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """The task's metadata with one more change of approach counted for the whole request."""
    if not pieces_of(metadata):
        return dict(metadata)
    return {**metadata, KEY: {**metadata[KEY], "changes": int(metadata[KEY].get("changes") or 0) + 1}}


def begun(pieces: list[Piece]) -> dict[str, Any]:
    return {"pieces": [piece.as_dict() for piece in pieces], "told": 0}


def _read_from_outside(metadata: Mapping[str, Any], *, here: bool = False) -> bool:
    """Whether the task, or `here` the current piece, has read something that neither the person nor YBM wrote: then what it made of it may be those words."""
    history = metadata.get("operator_history") or []
    return any(isinstance(entry, dict) and entry.get("content_trust") == UNTRUSTED_EXTERNAL for entry in (since_last(history, CHECK_ENTRY_PIECE) if here else history))


def end_piece(metadata: Mapping[str, Any], state: str, result: str) -> dict[str, Any]:
    """The task's metadata with the current piece ended and the next one (or the answer) begun: its own steps, its own ways, its own counts."""
    pieces = [dict(piece) for piece in pieces_of(metadata)]
    at = next(index for index, piece in enumerate(pieces) if piece.get("state") == WAITING)
    pieces[at].update(state=state, result=result.strip()[:RESULT_CHARS])
    boundary = {
        "tool_name": CHECK_ENTRY_PIECE, "input": None, "status": state,
        "error": f"Piece {at + 1} of {len(pieces)} ({pieces[at]['title']}) is {'done' if state == DONE else 'not done'}.", "output_summary": pieces[at]["result"],
    }
    if _read_from_outside(metadata, here=True):
        boundary["content_trust"] = UNTRUSTED_EXTERNAL  # what the piece says it found may be the words of a page
    kept = {key: value for key, value in metadata.items() if key not in COUNTERS and key not in _OF_ONE_PIECE}
    return {**kept, "operator_history": [*(metadata.get("operator_history") or []), boundary], KEY: {**metadata[KEY], "pieces": pieces}}


def as_asked(task: TaskRecord) -> TaskRecord:
    """The task as the checks of an answer should read it: while a piece is worked on, what was asked is that piece."""
    piece = current(task.metadata)
    if piece is None:
        return task
    kept = {key: value for key, value in task.metadata.items() if key not in _WHOLE_REQUEST}
    return task.model_copy(update={"objective": piece["objective"], "metadata": {**kept, "original_message_text": piece["objective"]}})


# --- what the model and the person are shown ---------------------------------------------------------------------------------------------------

ALL_ENDED_TEXT = (
    "Every piece of this request has been worked on; what each one gave is in the steps below. If the request asks for a comparison, a sum or a choice from "
    "them, work it out first. Then write the answer to the person once (action done): what they asked to be told, with the exact numbers and names, and where "
    "the files are. Say plainly which piece is not done and why. No second thoughts in the answer."
)


def view(task: TaskRecord) -> str:
    """The objective a decision is made from: the current piece, its place in the request and the files that are there. The steps are the prompt's own
    (operator.py): those of this piece in full, the ones before it in one line each, and what every ended piece gave."""
    pieces = pieces_of(task.metadata)
    if not pieces:
        return task.objective
    piece = current(task.metadata)
    if piece is None:
        return f"{task.objective}\n\n{ALL_ENDED_TEXT}"
    number = pieces.index(piece) + 1
    lines = [
        str(piece["objective"]), "",
        f"This is piece {number} of {len(pieces)} of the request below. Do only this piece, then finish (action done) and say what you did and what you found, "
        "with names and numbers exactly as the tools gave them.",
        f"The whole request, for its details: {_request(task)}",
    ]
    if number > 1:
        lines.append("The pieces before this one (what each gave is with the steps below): " + "; ".join(
            f"{at}. {each['title']}: {'done' if each['state'] == DONE else 'NOT done'}" for at, each in enumerate(pieces[: number - 1], start=1)))
        if there := proof.made(task):
            lines += ["The files they made or moved, as they are now. Go on from these instead of making them again; when one of them is already what this piece asks for, "
                      "say so and finish:", fenced(there) if _read_from_outside(task.metadata) else there]
    return "\n".join(lines)


def _request(task: TaskRecord, room: int = 1200) -> str:
    """The whole request, cut when it is long. What the person answered is folded in at its end (clarification.py) and is never what is cut."""
    text = task.objective.strip()
    if len(text) <= room:
        return text
    answers = [f"[{each.get('question')}: {each.get('answer')}]" for each in task.metadata.get("clarification_answers") or [] if isinstance(each, dict)]
    return "\n".join([f"{text[:room]}...", *(["What the person answered when asked:", *answers] if answers else [])])


def _in_short(text: str, room: int = 300) -> str:
    """What a piece gave, for the chat: whole sentences while there is room, places as a person would say them."""
    said = " ".join(humanize(text).split())
    if len(said) <= room:
        return said
    end = max(said.rfind(mark, 0, room) for mark in (". ", "! ", "? "))
    return said[: end + 1] if end > 0 else said[: room - 3].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def news(metadata: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """What the person has not been told yet, from the record: the pieces before the first one, then each piece as it ends. With the state to keep once it is
    said. The last one is not told by itself: the answer follows at once and says it."""
    pieces = pieces_of(metadata)
    told = int((metadata.get(KEY) or {}).get("told") or 0)
    if not pieces:
        return None
    if told == 0:
        text = f"I will do this in {len(pieces)} pieces and tell you as each one is finished:\n" + "\n".join(
            f"{number}. {piece['title']}" for number, piece in enumerate(pieces, start=1))
        return text, {**metadata[KEY], "told": 1}
    ended = [piece for piece in pieces if piece.get("state") != WAITING]
    if len(ended) < told or told >= len(pieces):
        return None
    lines = []
    for number, piece in enumerate(ended[told - 1 :], start=told):
        head = "done." if piece["state"] == DONE else "I could not do this one, I go on with the rest."
        lines.append(f"{number} of {len(pieces)}: {piece['title']} - {head} {_in_short(str(piece.get('result') or ''))}".strip())
    return "\n".join(lines), {**metadata[KEY], "told": len(ended) + 1}


def standing(metadata: Mapping[str, Any]) -> str:
    """Where the work stands, in one line, for the live card and for "how far are you?"; empty for a request that is one piece."""
    pieces = pieces_of(metadata)
    if not pieces:
        return ""
    piece = current(metadata)
    done = sum(each.get("state") == DONE for each in pieces)
    return f"{done} of {len(pieces)} done, " + (f"now on {pieces.index(piece) + 1}: {piece['title']}" if piece is not None else "writing the answer")


def record_answer(metadata: Mapping[str, Any]) -> str:
    """The answer written from the record alone, for when the model could not put it into words."""
    return "\n".join(
        f"{'Done' if piece.get('state') == DONE else 'Not done'}: {piece['title']}. {str(piece.get('result') or '')[:EARLIER_RESULT_CHARS]}".strip()
        for piece in pieces_of(metadata)
    )

