"""What a request says, read once, in one place.

The worker used to read the user's words in a dozen places, each with its own pattern and its own idea of which text to read: the words
the user wrote, or those plus the objective the concierge made from them, or a lower-cased copy. A delete was recognised in one place,
an "ask me first" in another, a request for the newest file in a third, and nothing said that they were the same kind of thing or which
text they came from. This module is that one place. It holds every pattern that decides what a request is about, builds one
`RequestFacts` per task, and says in a comment which text each fact is read from, so that a guard asks the facts instead of matching
words itself.

Behaviour is exactly what each guard did before: a fact is read from the same text with the same pattern. Where a fact should one day
be settled by the decision model instead of by words, this is the only place that changes.
"""

from __future__ import annotations

import re
from datetime import datetime
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# --- patterns: what a request is about ---------------------------------------------------------------------------------------------------

#: Delete, in the words people use. YBM has no delete operation, so a request that only asks for one is refused.
DELETE = re.compile(r"\b(?:delete|erase|wipe|trash|get rid of|remove all|throw away|destroy)\b", re.IGNORECASE)
#: Move, rename, sort and the like. A request that also says one of these keeps its move or rename operations.
MOVE = re.compile(
    r"\b(?:move|organi[sz]e|rename|sort|tidy|clean ?up|archive|copy|group|put (?:them|it|these|those)? ?(?:in|into|under))\b", re.IGNORECASE
)
#: Add to the end of a file ("on a new line", "at the end", "underneath").
APPEND = re.compile(
    r"\bappend\b|\b(?:on|in|as|onto)\s+(?:a\s+|the\s+)?(?:new|next|separate|second|another)\s+line\b"
    r"|\b(?:at|to)\s+the\s+(?:end|bottom|back)\b|\badd\s+(?:one\s+more|another|a\s+new|a)\s+(?:line|entry|item|row)\b|\bunderneath\b",
    re.IGNORECASE,
)
#: Change an existing file ("change it to say goodbye", "update the file").
CHANGE = re.compile(r"\b(?:change|update|edit|modify|replace|overwrite|rewrite|revise|correct)\b", re.IGNORECASE)
#: Which is newest, oldest, last changed.
RECENCY = re.compile(
    r"\b(?:newest|oldest|latest|most recent(?:ly)?|last (?:modified|changed|updated|edited)|recently (?:modified|changed|updated|edited)|"
    r"modified (?:most )?recently|(?:when|what time) (?:was|were) \w+(?: \w+){0,4} (?:last )?(?:modified|changed|updated|edited))\b",
    re.IGNORECASE,
)
#: The request says to ask the user before acting.
ASK_FIRST = re.compile(
    r"\b(?:ask|check with|confirm with|run (?:it|this|that) by|clear (?:it|this|that) with)\s+me\b"
    r"|\b(?:wait for|get|need|want|require)\s+(?:my|your)\s+(?:ok|okay|approval|permission|go-ahead|confirmation|consent|sign-off)\b"
    r"|\blet me (?:approve|confirm|review|decide)\b"
    r"|\bonly (?:after|with) (?:my|i)\s+(?:approve|approval|confirm|ok)\b",
    re.IGNORECASE,
)
#: An outside coding agent asked for by description ("use a coding agent").
CODING_AGENT_MENTION = re.compile(r"\b(?:coding|external|code)\s+(?:agent|assistant|session)\b", re.IGNORECASE)
#: The request is to understand a document, not to read it out.
DOCUMENT_UNDERSTANDING = re.compile(
    r"\b(?:summar\w*|explain\w*|overview|gist|main points|what\b[^.?!\n]{0,40}\babout)\b", re.IGNORECASE
)
URL = re.compile(r"https?://[^\s<>\"')\]]+")
#: Make an account on a website ("create an account", "sign me up", "register").
NEW_ACCOUNT = re.compile(
    r"\b(?:create|make|open|set\s*up|start|register|get)\b[^.?!\n]{0,40}\b(?:an?\s+)?(?:new\s+)?(?:account|login|profile)\b|\bsign\s*(?:me\s*|us\s*)?up\b|\bregister\b",
    re.IGNORECASE,
)
#: Give files new names ("rename every .txt so it starts with old-", "name them ...").
RENAME = re.compile(r"\brename\b|\bnew names?\b|\bnames? (?:should )?(?:start|begin|end)s? with\b|\b(?:prefix|suffix)\b", re.IGNORECASE)
#: Words that ask for files to be put somewhere else or sorted into folders, as opposed to being given other names.
ORGANIZING = re.compile(
    r"\b(?:organi[sz]e|sort|tidy|clean ?up|group|move|archive|file them|put (?:them|it|these|those)? ?(?:in|into|under)|into (?:a |the |new )?(?:sub-?)?folders?)\b",
    re.IGNORECASE,
)
#: Move files into a folder the user names ("move the .png files into a subfolder called pictures").
MOVE_VERB = re.compile(r"\bmove\b", re.IGNORECASE)
NAMED_FOLDER = re.compile(r"\b(?:sub-?)?(?:folder|directory)\s+(?:called|named)\s+\S", re.IGNORECASE)
#: Add up or average what several things hold ("how many lines in total", "the sum of", "the average of").
TALLY = re.compile(r"\b(?:in\s+total|total|sum|add(?:ed)?\s+up|adding|average|mean|median|altogether)\b", re.IGNORECASE)
#: Log in to a website.
LOG_IN = re.compile(r"\b(?:log\s*(?:me\s*)?in|sign\s*(?:me\s*)?in|login)\b", re.IGNORECASE)
_PROVIDERS = (
    ("codex", re.compile(r"\bcodex\b")),
    ("claude_code", re.compile(r"\bclaude(?:\s+code)?\b")),
    ("github_copilot", re.compile(r"\b(?:github\s+)?copilot\b")),
)


#: Facts whose pattern is only a candidate. "Do not delete anything", "do not make that change", "the latest price" and "put together" match a
#: word and mean the opposite or something else, so each is believed only when one yes/no question to the decision model (the CPU model that
#: routes the message) agrees; a model that is down or unsure leaves the pattern's word as it was. Over the 199 messages the end-to-end suites
#: send, the model said no to all 13 false matches of these five and to none of the true ones, and over 60 true phrasings it said yes to 58 (it
#: missed "calculate the median"). For appends, renames, a named folder, recency and asking first it said no to true matches too, or yes to
#: false ones, so those stay words only. A fact the model has not been asked about is the pattern's.
FACT_QUESTIONS: dict[str, str] = {
    "deletes": "Does the user ask to delete, erase or get rid of files, folders or data?",
    "moves": "Does the user ask to move, rename, sort, copy or reorganize files or folders?",
    "changes": "Does the user ask to change, rewrite or replace the contents of an existing file?",
    "asks_to_understand_a_document": "Does the user ask what a document is about, or for a summary or explanation of it?",
    "tallies": "Does the user ask to add up, total, count or average numbers or items across several things?",
}
#: Facts the decision model can raise on its own, asked about every request (the facts above are only asked about when their words matched, and
#: the model can only cancel them). Counting is the one a pattern missed: "How many times does the word error appear across the log files?"
#: has none of the words, the model added three counts in its head and answered 17 where the files hold 16 (the sealed Verdict run, 11/14).
#: Measured on the running decision model: 8 of 10 phrasings of a count or a total clear 0.5 (the two it missed are an average and a
#: percentage, which the number check's own words already cover), one of ten ordinary requests does ("add its total to expenses.xlsx", 0.57,
#: harmless: a number that a tool produced is never pushed back), and 13 of 178 messages in the e2e suites do, all of them counts or totals.
ADDED_FACT_QUESTIONS: dict[str, str] = {
    "counts_things": "Does answering this request mean counting or adding up several things (words, lines, files, amounts, or how many times something appears)?",
    "depends_on_today": "Does this request refer to a time relative to now, such as today, yesterday, tomorrow, last week, recently, the last few days, or in two weeks?",
    # Measured on the running decision model (11/18): 7 of 7 requests to install something clear 0.93, none of 14 ordinary requests clears 0.17; of 251 messages in the e2e
    # suites 9 clear 0.5, and the ones between 0.5 and 0.9 are asks to a coding agent to build something ("scaffold a minimal VS Code extension", "create a job that runs every
    # day"), which are not installs: the mark is 0.9. Asked about every request in the call that is already made, so a plan step "Install the required packages" and a request
    # "install ffmpeg" are known to need an install without a list of words for it.
    "installs_software": "Does the request ask for something to be installed or added to this computer (a package, library, program or tool)?",
}
#: Questions about the assistant's own answer, not about the request: asked only where the worker needs them, never with the request's facts.
#: answer_declines, measured on the running decision model (11/19): six answers that say a thing was not or cannot be done scored 0.43 to 0.88 (the 0.43 is "that folder
#: does not exist", a claim about the world the audit should keep checking), eight answers that report a result scored 0.03 to 0.16. The mark is 0.6.
ANSWER_FACT_QUESTIONS: dict[str, str] = {
    "answer_declines": "Does this reply say that what was asked was not done, or that the assistant cannot do it?",
}
#: Every fact the decision model is asked about, with its question.
ALL_FACT_QUESTIONS: dict[str, str] = {**FACT_QUESTIONS, **ADDED_FACT_QUESTIONS, **ANSWER_FACT_QUESTIONS}
#: The probability of "yes" at which a pattern-matched fact is confirmed (the corpus above was read at this).
FACT_CONFIRM_AT = 0.5
#: A fact whose "yes" costs almost nothing (a line of date in the prompt) is read at a lower mark, so that the requests it should reach are reached.
#: depends_on_today, measured on the running decision model: 11 of 12 phrasings of a relative time clear 0.35 (the one that does not is "what day of the week
#: is it?", 0.11), none of 12 ordinary requests does (the highest is 0.30), and 19 of 251 messages in the e2e suites clear 0.5, nearly all of them about a time.
FACT_CONFIRM_AT_BY_NAME = {"depends_on_today": 0.35, "installs_software": 0.9, "answer_declines": 0.6}
#: Where the answers are kept: a task's metadata, `{fact: bool}`, written during its first step (orchestration/planning.py), and which facts were asked.
CHECKS_KEY = "fact_checks"
ASKED_KEY = "fact_checks_asked"
#: The facts that say something in the Operator's prompt, so they are asked before its first call. Every other fact is read by a rule about the
#: call or the answer that comes back.
FACTS_IN_THE_PROMPT = ("depends_on_today",)


def today_note(checks: Any, now: datetime | None = None) -> str:
    """"Today is ..." for a request that refers to a time relative to now, and nothing for any other: their prompts do not change.

    The Operator's prompt never said what day it is. Asked "which files in this folder were modified in the last week?" the assistant answered
    "What is today's date? I need it to determine which files were modified" (live 11/15, after the listing already showed each file's date).
    """
    if not isinstance(checks, dict) or not checks.get("depends_on_today"):
        return ""
    moment = now or datetime.now().astimezone()
    return f"\n\nToday is {moment.strftime('%A, %B')} {moment.day}, {moment.year}; it is {moment.strftime('%H:%M')} on this computer's clock. Work out what \"today\", \"yesterday\", \"last week\" and the like mean from it; do not ask the person for the date."


def own_words(task: Any) -> str:
    """What the user wrote, without the question and answer a clarification round appends to the task's objective.

    After "Question to the user: ... offer to move them to a folder ..." the objective holds the model's words as well, and a check that
    acts on the user's behalf (a delete refused, a file overwritten) must not read the model's words as theirs.
    """
    original = str(task.metadata.get("original_message_text") or "").strip()
    return original or str(task.objective or "")


#: A question the assistant put to the user, as clarification.objective_with_answer folds it into the objective. Its answer stays: that is the user's.
_ASSISTANTS_QUESTION = re.compile(r"\n?\[Question to the user: .*?\](?=\n\[User clarification:|\s*$)", re.DOTALL)


def own_and_objective(task: Any) -> str:
    """The user's words and the objective made from them, for a fact the objective may state in other words (newest, ask me first).

    Without the assistant's own questions. Live on 11/15 the assistant offered to hand a task to Claude Code, was told no, and then handed it over: the
    offer sat in the objective, "Claude Code" in it counted as the user naming a coding agent, and the check that refuses one nobody asked for let it through.
    """
    objective = _ASSISTANTS_QUESTION.sub("", str(task.objective or ""))
    return " ".join(str(value or "") for value in (task.metadata.get("original_message_text"), objective))


@dataclass(frozen=True)
class RequestFacts:
    """Facts about one request. Each says which text it reads: `own` (what the user wrote) or `both` (that and the objective)."""

    own: str
    both: str
    #: What the decision model said about each fact in FACT_QUESTIONS that the pattern matched: a "no" cancels the match.
    confirmed: Mapping[str, bool] = field(default_factory=dict)

    def _believed(self, name: str, matched: bool) -> bool:
        return matched and self.confirmed.get(name, True)

    def candidates(self) -> tuple[str, ...]:
        """The facts in FACT_QUESTIONS whose pattern matched, which the decision model is asked about."""
        return tuple(name for name in FACT_QUESTIONS if getattr(RequestFacts(self.own, self.both), name))

    # read from `own`
    @property
    def deletes(self) -> bool:
        return self._believed("deletes", bool(DELETE.search(self.own)))

    @property
    def only_renames(self) -> bool:
        """Asks for files to be given other names and not to be moved, sorted or organized."""
        return bool(RENAME.search(URL.sub(" ", self.own))) and not ORGANIZING.search(self.own)

    @property
    def moves(self) -> bool:
        return self._believed("moves", bool(MOVE.search(self.own)))

    @property
    def appends(self) -> bool:
        return bool(APPEND.search(self.own))

    @property
    def changes(self) -> bool:
        return self._believed("changes", bool(CHANGE.search(self.own)))

    @property
    def asks_to_understand_a_document(self) -> bool:
        return self._believed("asks_to_understand_a_document", bool(DOCUMENT_UNDERSTANDING.search(self.own)))

    @property
    def tallies(self) -> bool:
        return self._believed("tallies", bool(TALLY.search(URL.sub(" ", self.own))))

    @property
    def moves_into_a_named_folder(self) -> bool:
        own = URL.sub(" ", self.own)
        return bool(MOVE_VERB.search(own) and NAMED_FOLDER.search(own))

    @property
    def renames(self) -> bool:
        return bool(RENAME.search(URL.sub(" ", self.own)))

    @property
    def wants_a_new_account(self) -> bool:
        return bool(NEW_ACCOUNT.search(URL.sub(" ", self.own)))  # "/signup" in an address is not a request to sign up

    @property
    def wants_to_log_in(self) -> bool:
        return bool(LOG_IN.search(URL.sub(" ", self.own)))

    @property
    def urls(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(match.rstrip(".,;:!?") for match in URL.findall(self.own)))

    # read from `both`
    @property
    def wants_recency(self) -> bool:
        return bool(RECENCY.search(self.both))

    @property
    def asks_to_be_asked_first(self) -> bool:
        return bool(ASK_FIRST.search(self.both))

    @property
    def providers(self) -> tuple[str, ...]:
        text = self.both.casefold()
        return tuple(name for name, pattern in _PROVIDERS if pattern.search(text))

    @property
    def installs_software(self) -> bool:
        """The decision model said the request is to install something (no pattern: with the model off or unsure it is False)."""
        return bool(self.confirmed.get("installs_software", False))

    @property
    def counts_things(self) -> bool:
        """The decision model said answering means counting or adding up (no pattern: with the model off or unsure it is False)."""
        return bool(self.confirmed.get("counts_things", False))

    @property
    def names_a_coding_agent(self) -> bool:
        return bool(self.providers or CODING_AGENT_MENTION.search(self.both))

    # derived
    @property
    def only_deletes(self) -> bool:
        """Asks to delete and does not also ask to move, rename or organise (a delete cannot be faked with those)."""
        return self.deletes and not self.moves

    @classmethod
    def from_task(cls, task: Any) -> RequestFacts:
        checks = task.metadata.get(CHECKS_KEY)
        return cls(own=own_words(task), both=own_and_objective(task), confirmed=checks if isinstance(checks, dict) else {})

    @classmethod
    def from_text(cls, text: str) -> RequestFacts:
        return cls(own=text, both=text)
