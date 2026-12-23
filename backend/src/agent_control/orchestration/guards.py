"""What stands between the model's decision and the world: refusals, the ladder of next steps, the offers to finish or to hand over."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from agent_control.channels.task_notify import progress_text
from agent_control.llm.cloud_gate import CloudFallbackNeeded
from agent_control.orchestration import call_policy, context, ladder, retry, work_order
from agent_control.orchestration.asking import post_clarification_history_offset, users_own_words
from agent_control.orchestration.autonomy import AUTONOMOUS, autonomy_of
from agent_control.orchestration.check_entries import (
    CHECK_ENTRY_APPROACH,
    CHECK_ENTRY_AUDIT,
    CHECK_ENTRY_CHECK_IN,
    CHECK_ENTRY_FULFILLMENT,
    CHECK_ENTRY_NAMES,
    CHECK_ENTRY_NUMBER,
    CHECK_ENTRY_PIECE,
    CHECK_ENTRY_STRATEGY,
    CHECK_ENTRY_STUCK,
    DID_NOT_WORK,
    since_last,
    this_attempt,
)
from agent_control.orchestration.finishing import operator_transition_error_message
from agent_control.orchestration.fulfillment import (
    validate_fulfillment,
)
from agent_control.orchestration.number_check import (
    inconsistent_sum,
    ungrounded_addresses,
    ungrounded_numbers,
)
from agent_control.orchestration.repeats import repeated_no_progress_call, said_no
from agent_control.orchestration.request_facts import RequestFacts
from agent_control.plans.model import PlanStatus
from agent_control.schemas import (
    AuditEventType,
    TaskRecord,
    TaskStatus,
    ToolResultStatus,
    utc_now,
)

logger = logging.getLogger(__name__)

#: How often a long task speaks up by itself. Between two times the line in the chat that is edited in place says where it is.
TOLD_EVERY = timedelta(minutes=10)
#: Endings with no model to go on with, or that say that a message to a running job was not understood (guessing would act on it).
_REALLY_THE_END = frozenset({"hosted_model_declined", "operator_loop_not_configured", "job_stage_stopped"})
#: Tools that are the machinery of a task, not a different way of doing it: never offered as "another tool".
_NOT_AN_APPROACH = frozenset({"delegate", "task.status", "ability.search", "ability.acquire", "skills.use", "persona.manage", "mcp.client", "artifact.deliver"})


class GuardStage:
    async def _check_in(self, task: TaskRecord, history: list[dict[str, Any]], used: int) -> TaskRecord | None:
        """At the step limit, give a task that is still getting somewhere another `max_steps`. The chat hears of it by the clock: a small model is through its steps in seconds.

        None when it ends as it would have: check-ins are off or used up, or nothing new has worked since the last one.
        """
        done = int(task.metadata.get("check_ins") or 0)
        if done >= self.operator_check_ins or not retry.got_somewhere(history, int(task.metadata.get("check_in_history_length") or 0)):
            return None
        history.append({
            "tool_name": CHECK_ENTRY_CHECK_IN, "input": None, "status": "check_in",
            "error": f"Carry on. {used} steps so far.",
        })
        updated = self.repositories.tasks.update_metadata(task.id, {
            **task.metadata, "operator_history": history, "check_ins": done + 1,
            "check_in_step_limit": used + self.operator_max_steps, "check_in_history_length": len(history),
        }, TaskStatus.RUNNING)
        self.audit.append(
            AuditEventType.TASK_STATE_CHANGED, actor="worker", task_id=task.id,
            payload={"reason": "check_in", "steps": used, "check_ins": done + 1},
        )
        told = task.metadata.get("check_in_told_at")
        if utc_now() - (datetime.fromisoformat(told) if told else task.created_at) >= TOLD_EVERY:
            updated = self.repositories.tasks.update_metadata(task.id, {**updated.metadata, "check_in_told_at": utc_now().isoformat()})
            await self._say(task, f"{progress_text(updated)} I am carrying on; /stop ends it.")
        return updated

    async def _say(self, task: TaskRecord, text: str) -> None:
        """A message of its own in the chat the task came from, while it goes on."""
        say = getattr(self.notification_sink, "say", None)
        if say is None:
            return
        try:
            await say({key: str(task.metadata[key]) for key in ("source_channel", "source_chat_id") if task.metadata.get(key)}, text)
        except Exception:  # noqa: BLE001 - a note that cannot be sent must not end the task it is about
            logger.warning("note_failed", exc_info=True)

    def _transition_operator(
        self, task: TaskRecord, metadata: dict[str, Any], status: TaskStatus, reason: str
    ) -> TaskRecord:
        """Terminal-state transition for the operator loop only.

        Deliberately does NOT call _transition(): that method's COMPLETED path
        runs fulfillment-gap recovery which can attach a plan-based recovery
        plan, crossing back into the plan-once path from inside this one.

        Every ending comes through here, whoever decided it, so this is where it is asked whether it is one: a piece that is finished is
        followed by the next (`_piece_done`), and a way that did not lead there by another way (`_another_way`).
        """
        if status == TaskStatus.COMPLETED and work_order.current(metadata) is not None:
            return self._end_piece(task, metadata, work_order.DONE, str(metadata.get("synthesized_answer") or ""))
        if status == TaskStatus.BLOCKED:
            carried_on = self._another_way(task, metadata, reason)
            if carried_on is not None:
                return carried_on
            if work_order.any_done(metadata):
                record = work_order.record_answer(metadata)
                if work_order.current(metadata) is None:
                    # The answer could not be put into words, but the pieces are there: the record is the answer.
                    metadata = {key: value for key, value in metadata.items() if key != "last_worker_error"}
                    metadata["synthesized_answer"] = record
                    status, reason = TaskStatus.COMPLETED, f"answered_from_the_record: {reason}"[:200]
                else:  # pieces are waiting and nothing can go on with them: what there is, and what there is not
                    metadata = {**metadata, "last_worker_error": f"{metadata.get('last_worker_error') or operator_transition_error_message(reason, self.operator_max_steps)}\n{record}"}
        if status in {TaskStatus.FAILED, TaskStatus.BLOCKED}:
            metadata = {**metadata}
            metadata.setdefault("last_worker_error", operator_transition_error_message(reason, self.operator_max_steps))
        updated = self.repositories.tasks.update_metadata(task.id, metadata, status)
        self.audit.task_state_changed("worker", task.id, task.status, updated.status)
        if status in {TaskStatus.FAILED, TaskStatus.BLOCKED}:
            self.audit.append(
                AuditEventType.ERROR, actor="worker", task_id=task.id,
                payload={"error": reason, "status": status.value},
            )
        return updated

    def _end_piece(self, task: TaskRecord, metadata: dict[str, Any], state: str, result: str) -> TaskRecord:
        """The current piece has ended: write down what it gave and go on with the next, or with the answer (orchestration/work_order.py)."""
        title = str((work_order.current(metadata) or {}).get("title"))
        metadata = work_order.end_piece(metadata, state, result)
        self.audit.append(AuditEventType.TASK_STATE_CHANGED, actor="worker", task_id=task.id, payload={"reason": "piece_ended", "piece": title, "state": state})
        if work_order.current(metadata) is None and not work_order.any_done(metadata):
            metadata["last_worker_error"] = work_order.record_answer(metadata)
            updated = self.repositories.tasks.update_metadata(task.id, metadata, TaskStatus.BLOCKED)
            self.audit.task_state_changed("worker", task.id, task.status, updated.status)
            return updated
        return self.repositories.tasks.update_metadata(task.id, metadata, TaskStatus.RUNNING)

    def _another_way(self, task: TaskRecord, metadata: dict[str, Any], reason: str) -> TaskRecord | None:
        """The task was about to end without its result. Choose a kind of approach that was not tried and begin again with it; when none is left, a piece is
        written down as not done and the rest goes on. None when this really is the end.

        Not for a refusal: what the person or the policy said no to is not tried by another road. It ends that piece, and the pieces nobody said no to go on.
        """
        if self.operator is None or reason in _REALLY_THE_END or metadata.get("replay_plan"):
            return None
        history = list(metadata.get("operator_history") or [])
        why = str(metadata.get("last_worker_error") or operator_transition_error_message(reason, self.operator_max_steps))
        # Access that is off is the person's to turn on. Off and nothing refused is only a guess at the cause: with code to run there still is a way.
        access, code = metadata.get("blocked_access"), (self.executor.tool_definitions if self.executor is not None else {}).get(ladder.CODE_TOOL)
        refused = reason == "approval_not_granted" or self._somebody_said_no(task, history) or (isinstance(access, dict) and (code is None or not code.enabled))
        settled = bool(work_order.pieces_of(metadata)) and work_order.current(metadata) is None  # only the answer was left to write
        if not refused and not settled:
            changed = self._change_approach(task, metadata, history, retry.GAVE_UP, None, why=why)
            if changed is not None:
                return changed
        if work_order.current(metadata) is None:
            return None
        return self._end_piece(task, metadata, work_order.STUCK, why)

    @staticmethod
    def _somebody_said_no(task: TaskRecord, history: list[dict[str, Any]]) -> bool:
        """In the current piece, since the person last answered a question: an answer may say yes to what was refused before it."""
        return said_no(since_last(history[post_clarification_history_offset(task, history):], CHECK_ENTRY_PIECE))

    def _change_approach(
        self, task: TaskRecord, metadata: dict[str, Any], history: list[dict[str, Any]], cause: str, diagnosis: retry.Diagnosis | None,
        *, why: str = "", step_id: str | None = None,
    ) -> TaskRecord | None:
        """Write the next kind of approach into the history as one note and go on from there with a new step budget. None when no kind is left, or somebody said no."""
        changes = list(metadata.get("retry_changes") or [])
        if len(changes) >= retry.MAX_CHANGES or work_order.changes_used_up(metadata) or self._somebody_said_no(task, history):
            return None
        facts = self._retry_facts(task, history)
        kind = retry.choose(cause, [str(change.get("kind")) for change in changes], self._retry_available(facts, history))
        if kind is None:
            return None
        steps = len(retry.work_steps(history))
        history.append({
            "tool_name": CHECK_ENTRY_APPROACH, "input": None, "status": "approach", "hint_id": kind, "step_id": step_id,
            "error": retry.approach_text(
                kind, diagnosis, facts, retry.tried_lines(this_attempt(history)), why=why, may_ask=autonomy_of(metadata) < AUTONOMOUS,
            ),
        })
        self.audit.append(
            AuditEventType.TASK_STATE_CHANGED, actor="worker", task_id=task.id, payload={"reason": "approach_changed", "kind": kind, "cause": cause},
        )
        kept = {key: value for key, value in metadata.items() if key not in work_order.COUNTERS}
        return self.repositories.tasks.update_metadata(task.id, {
            **work_order.changed_approach(kept), "operator_history": history, "retry_handled_through": steps,
            "retry_changes": [*changes, {"kind": kind, "cause": cause, "after_step": steps}],
        }, TaskStatus.RUNNING)

    def _answer_is_grounded_though_unconfirmed(
        self, task: TaskRecord, history: list[dict[str, Any]], answer: str | None, memory_context: str
    ) -> bool:
        """Whether an answer the Auditor would not confirm at least invents no address and no calculated number.

        Those are the two kinds of made-up value a script can check, so they stand in for the Auditor's second opinion once it
        has been asked twice. Off with ``operator.verify_numbers``, which owns the same checks.
        """
        if not self.verify_numbers or not answer or not answer.strip():
            return False
        request = " ".join(str(value or "") for value in (task.metadata.get("original_message_text"), task.objective))
        if ungrounded_addresses(request, answer, history, memory_context):
            return False
        return not ungrounded_numbers(request, answer, history, counts=RequestFacts.from_task(task).counts_things)

    def _values_no_tool_produced(
        self, task: TaskRecord, history: list[dict[str, Any]], answer: str | None, copied_from_results: bool
    ) -> tuple[list[str], list[str]]:
        """Addresses, and numbers of a calculation, in the answer that nothing the task read or ran produced.

        Once per task. Numbers are only checked when code can be run to calculate them; addresses never need a tool.
        """
        if not self.verify_numbers or copied_from_results or not answer:
            return [], []
        if int(task.metadata.get("operator_number_gap_count", 0)) >= 1:
            return [], []
        request = " ".join(str(value or "") for value in (task.metadata.get("original_message_text"), task.objective))
        addresses = ungrounded_addresses(request, answer, history, str(task.metadata.get("memory_context") or ""))
        numbers: list[str] = []
        interpreter = self.executor.tool_definitions.get("code.interpreter")
        if interpreter is not None and interpreter.enabled:
            numbers = ungrounded_numbers(request, answer, history, counts=RequestFacts.from_task(task).counts_things)
        return addresses, numbers

    def _audit_rewrite_adds_no_wrong_value(
        self, task: TaskRecord, history: list[dict[str, Any]], original: str | None, reworded: str | None
    ) -> bool:
        """The Auditor may reword an answer; it may not make a value in it wrong.

        The checks of answer_checks.py run on the Operator's answer, before the Auditor reads it. In a live run the model's answer was
        corrected to "15 lines (4 + 5 + 6)" and the Auditor's wording of it was "5 lines in total (4 + 5 + 6)", which nothing looked at. A
        reworded answer with a sum that does not add up, or an address or a calculated number that no tool produced, that the original
        did not have, is dropped, and the original goes on.
        """
        if not reworded or not original:
            return True
        if inconsistent_sum(reworded) and not inconsistent_sum(original):
            return False
        if not self.verify_numbers:
            return True
        request = " ".join(str(value or "") for value in (task.metadata.get("original_message_text"), task.objective))
        memory = str(task.metadata.get("memory_context") or "")
        if set(ungrounded_addresses(request, reworded, history, memory)) - set(ungrounded_addresses(request, original, history, memory)):
            return False
        interpreter = self.executor.tool_definitions.get("code.interpreter")
        if interpreter is not None and interpreter.enabled:
            counts = RequestFacts.from_task(task).counts_things
            return not (set(ungrounded_numbers(request, reworded, history, counts=counts)) - set(ungrounded_numbers(request, original, history, counts=counts)))
        return True

    def _offer_finish_or_block(
        self, task: TaskRecord, history: list[dict[str, Any]], *, called: str, blocked_message: str
    ) -> TaskRecord:
        """The same call keeps returning the same result. Once, tell the model to answer with what there is; then stop.

        Stopping at once left the user with "Blocked" although the model often had what the answer needed (a file it had
        read, a search that found nothing), or could say plainly that it found nothing. The first time, a check entry
        tells it so and, when the Operator's reply is held to a schema, the next reply can only finish or ask. If it
        still calls tools and gets the same result, the task stops as before.
        """
        if any(entry.get("tool_name") == CHECK_ENTRY_STUCK for entry in this_attempt(history) if isinstance(entry, dict)):
            return self._transition_operator(
                task,
                {**task.metadata, "operator_history": history, "last_worker_error": blocked_message},
                TaskStatus.BLOCKED,
                "operator_repeated_no_progress",
            )
        return self._offer_finish(task, history, called=called)

    def _offer_finish(self, task: TaskRecord, history: list[dict[str, Any]], *, called: str) -> TaskRecord:
        history.append({
            "tool_name": CHECK_ENTRY_STUCK,
            "input": None,
            "status": "stuck",
            "error": (
                f"{called} has returned the same result several times, so calling it again will not help. Answer now with "
                "what you have: say plainly what you found and what you could not do (action done), or ask the user one "
                "question (action ask_user). If the objective remains unfinished, give an evidence-based next action or "
                "an available alternative, and label an untested idea as such. Do not call that tool again."
            ),
        })
        return self.repositories.tasks.update_metadata(task.id, {**task.metadata, "operator_history": history})

    def _refuse_simulated_delete(
        self, task: TaskRecord, history: list[dict[str, Any]], tool_name: str | None, tool_input: dict[str, Any], step_id: str
    ) -> TaskRecord:
        """Not run: the request is to delete files, there is no delete operation, and a move or rename is not a delete."""
        history.append({
            "tool_name": tool_name, "input": tool_input, "status": ToolResultStatus.DENIED.value,
            "error": (
                "Not run: this request is to delete files, YBM has no delete operation, and moving or renaming files to look "
                "like a deletion changes them without deleting them. Tell the user plainly that you cannot delete files, and "
                "offer to move them into a folder they name instead (action done, or action ask_user for that folder)."
            ),
            "refused_by": "rule",  # what was asked cannot be done here, not only this way of doing it (repeats.said_no)
            "step_id": step_id,
        })
        return self.repositories.tasks.update_metadata(task.id, {**task.metadata, "operator_history": history})

    def _refuse_unrequested_move(
        self, task: TaskRecord, history: list[dict[str, Any]], tool_name: str | None, tool_input: dict[str, Any], step_id: str
    ) -> TaskRecord:
        """Not run: the request gives files other names and this call would also move them into folders."""
        history.append({
            "tool_name": tool_name, "input": tool_input, "status": ToolResultStatus.DENIED.value,
            "error": (
                "Not run: the request only asks for new names, and this call would move the files into other folders, which was not asked for. Rename them "
                "where they are: filesystem.manage apply_manifest with the folder as root and one entry per file, operation rename, source the file, "
                "destination the same folder with the new name."
            ),
            "step_id": step_id,
        })
        return self.repositories.tasks.update_metadata(task.id, {**task.metadata, "operator_history": history})

    def _refuse_call(self, task: TaskRecord, history: list[dict[str, Any]], vetted: call_policy.VettedCall, step_id: str) -> TaskRecord:
        """Record why a call was not run (call_policy.vet_call decided; this writes it down, because it owns the repositories)."""
        refusal = vetted.refusal
        assert refusal is not None
        if refusal.kind == "ungrounded_path":
            return self._refuse_ungrounded_path(
                task, history, vetted.requested_name, vetted.requested_input, list(refusal.paths), step_id,
            )
        if refusal.kind == "unrequested_coding_agent":
            return self._refuse_unrequested_coding_agent(task, history, vetted.tool_input, step_id)
        if refusal.kind == "simulated_delete":
            return self._refuse_simulated_delete(task, history, vetted.tool_name, vetted.tool_input, step_id)
        if refusal.kind == "unrequested_move":
            return self._refuse_unrequested_move(task, history, vetted.tool_name, vetted.tool_input, step_id)
        return self._refuse_blind_persona_replace(task, history, vetted.tool_input, step_id)

    def _refuse_ungrounded_path(
        self, task: TaskRecord, history: list[dict[str, Any]], tool_name: str | None, tool_input: dict[str, Any],
        paths: list[str], step_id: str,
    ) -> TaskRecord:
        """Not run, once per path: it came from an earlier turn, not from this request or anything this task found."""
        history.append({
            "tool_name": tool_name, "input": tool_input, "status": ToolResultStatus.DENIED.value,
            "error": ladder.UNGROUNDED_TEXT.format(paths=", ".join(paths[:2])), "step_id": step_id,
        })
        seen = [*(task.metadata.get("ungrounded_paths_seen") or []), *paths]
        return self.repositories.tasks.update_metadata(
            task.id, {**task.metadata, "operator_history": history, "ungrounded_paths_seen": seen},
        )

    def _refuse_blind_persona_replace(
        self, task: TaskRecord, history: list[dict[str, Any]], tool_input: dict[str, Any], step_id: str
    ) -> TaskRecord:
        """Not run: persona.manage update replaces the whole document, and this task has not read what is in it."""
        history.append({
            "tool_name": "persona.manage", "input": tool_input, "status": ToolResultStatus.DENIED.value,
            "error": (
                "Not run: persona.manage update replaces the whole persona document, and you have not read it in this task. "
                "To note a fact about the user (a name, a pet, a number, something they like), use memory.manage with operation "
                "remember: that adds to the facts YBM keeps and shows when the user asks what it knows. The persona is only for how "
                "YBM should talk and behave; to change it, read it first (persona.manage get) and send back the whole text with "
                "your change."
            ),
            "step_id": step_id,
        })
        return self.repositories.tasks.update_metadata(task.id, {**task.metadata, "operator_history": history})

    def _refuse_unrequested_coding_agent(
        self, task: TaskRecord, history: list[dict[str, Any]], tool_input: dict[str, Any], step_id: str
    ) -> TaskRecord:
        """Codex, Claude Code and Copilot run only when the user asked for one; the model chose it alone here."""
        history.append({
            "tool_name": "coding.agent", "input": tool_input, "status": ToolResultStatus.DENIED.value,
            "error": (
                "Not started: Codex, Claude Code and Copilot run only when the user asks for one. "
                "Do the work with the local tools, or ask the user whether they want a coding agent."
            ),
            "step_id": step_id,
        })
        if repeated_no_progress_call(history) is not None:
            return self._transition_operator(
                task,
                {
                    **task.metadata, "operator_history": history,
                    "last_worker_error": "Stopped: a coding agent was not requested, and the model kept asking to start one.",
                },
                TaskStatus.BLOCKED,
                "operator_repeated_no_progress",
            )
        return self.repositories.tasks.update_metadata(task.id, {**task.metadata, "operator_history": history})

    def _finish_with_read_result(
        self, task: TaskRecord, history: list[dict[str, Any]], entry: dict[str, Any]
    ) -> TaskRecord | None:
        """The model asked for the same read a third time: answer with what it read instead of stopping the task.

        Only for a request that needs nothing more (no file to write, nothing to send); otherwise the caller stops it.
        """
        turned_down = {CHECK_ENTRY_FULFILLMENT, CHECK_ENTRY_AUDIT, CHECK_ENTRY_NUMBER}
        if any(isinstance(item, dict) and item.get("tool_name") in turned_down for item in since_last(history, CHECK_ENTRY_PIECE)):
            return None  # an answer was already found wanting: what was read is not it either (live 12/22: "members.csv is a document with 220 byte(s)" ended the task as done)
        candidate = work_order.as_asked(task.model_copy(update={"metadata": {**task.metadata, "operator_history": history}}))
        validation = validate_fulfillment(candidate)
        if validation.expected and not validation.ok:
            return None
        answer = " ".join(str(entry.get("output_summary") or "").split())[:1500]
        if not answer:
            return None
        metadata = {**task.metadata, "operator_history": history, "synthesized_answer": answer}
        return self._transition_operator(task, metadata, TaskStatus.COMPLETED, "operator_redundant_read_finished")

    async def _retry_step(self, task: TaskRecord, history: list[dict[str, Any]], step_id: str) -> TaskRecord | None:
        """Before each model decision: when the task is going nowhere, find out why and change the kind of approach (orchestration/retry.py).

        Noticing is plain code over the task's own steps. Only then is the model asked, once, what the attempts took for granted and which assumption was the first wrong
        one. Code chooses a kind of approach that suits the cause, was not tried and fits this task, and writes it into the history as one note; the prompt then shows
        what came before it as a short list of what failed. After `retry.MAX_CHANGES` changes nothing more is done here and the task ends the way it always did, with what
        was tried. Returns the task when this tick was spent on the note.
        """
        meta = task.metadata
        steps = retry.work_steps(history)
        if (
            len(meta.get("retry_changes") or []) >= retry.MAX_CHANGES or len(steps) <= int(meta.get("retry_handled_through") or 0)
            or retry.stuck(this_attempt(history)) is None or work_order.changes_used_up(meta) or self._somebody_said_no(task, history)
        ):
            return None
        diagnosis = await self._diagnose(task, history)
        changed = self._change_approach(
            task, meta, history, diagnosis.cause if diagnosis is not None else "missing_context", diagnosis, step_id=step_id,
        )
        if changed is not None:
            return changed
        # Nothing left to try: it is written down, looked at once for these steps, and the task ends the way it always did.
        return self.repositories.tasks.update_metadata(task.id, {**meta, "retry_handled_through": len(steps)})

    async def _diagnose(self, task: TaskRecord, history: list[dict[str, Any]]) -> retry.Diagnosis | None:
        """The one model call: what the person asked, what the attempts assumed, which assumption was the first wrong one. None when it cannot be asked."""
        generate = getattr(getattr(self.operator, "provider", None), "generate_structured", None)
        if generate is None:
            return None
        exchange = context.last_exchange(self.repositories.episodes, task.conversation_id, str(task.metadata.get("original_message_text") or ""))
        try:
            return await generate(
                retry.DIAGNOSE_SYSTEM, retry.diagnose_prompt(users_own_words(work_order.as_asked(task)), exchange, retry.tried_lines(history)), retry.Diagnosis, temperature=0.1
            )
        except Exception:  # noqa: BLE001 - a diagnosis is help, never a gate: without one the kind is chosen from the evidence alone
            logger.info("diagnosis failed; choosing an approach without it", exc_info=True)
            return None

    def _retry_facts(self, task: TaskRecord, history: list[dict[str, Any]]) -> retry.Facts:
        steps = retry.work_steps(history)
        last_error = next((str(step.get("error") or "") for step in reversed(steps) if step.get("status") in DID_NOT_WORK), "")
        used = {str(step.get("tool_name")) for step in steps}
        definitions = getattr(self.executor, "tool_definitions", {}) if self.executor is not None else {}
        untried = tuple(sorted(name for name, definition in definitions.items() if definition.enabled and name not in used and name not in _NOT_AN_APPROACH))
        home = ""
        # A plan owns this request only when the task's own steps went to it. An open plan in the chat is not evidence that a download is about the plan (live 11/19: a failed
        # download was told to revise a plan).
        if "plan.manage" in used:
            plans = self.repositories.plans.list(statuses=[PlanStatus.PROPOSED, PlanStatus.ACTIVE, PlanStatus.PAUSED], conversation_id=task.conversation_id, limit=1)
            if plans:
                home = "plan.manage with operation revise and the person's own words as the instruction: the plan open in this chat is the one they mean"
        return retry.Facts(home=home, last_error=last_error, untried_tools=untried)

    def _retry_available(self, facts: retry.Facts, history: list[dict[str, Any]]) -> set[str]:
        """The kinds of approach that fit this task right now."""
        available = {"answer_from_context", "step_back", "break_down"}
        if facts.home:
            available.add("owning_home")
        if facts.last_error and (
            any(word in facts.last_error.lower() for word in ("requires", "invalid input", "validation", "unexpected", "missing"))
            or next((step.get("tool_name") for step in reversed(retry.work_steps(history)) if step.get("status") == "failed"), None) == ladder.CODE_TOOL
        ):  # a program that failed says what is wrong with it
            available.add("fix_the_call")
        if facts.untried_tools:
            available.add("other_tool")
        definitions = getattr(self.executor, "tool_definitions", {}) if self.executor is not None else {}
        for kind, tool in (("write_code", ladder.CODE_TOOL), ("look_up", "web.search")):
            definition = definitions.get(tool)
            if definition is not None and definition.enabled:
                available.add(kind)
        return available

    def _ladder_step(self, task: TaskRecord, history: list[dict[str, Any]], step_id: str) -> None:
        """Before each model decision, act on what the task's own history proves (orchestration/ladder.py).

        Appends at most one check entry to `history`, which the caller persists with the decision's own entry.
        """
        steps = [e for e in history if isinstance(e, dict) and e.get("tool_name") not in CHECK_ENTRY_NAMES]
        given = {
            str(e.get("hint_id")) for e in history
            if isinstance(e, dict) and e.get("tool_name") == CHECK_ENTRY_STRATEGY and e.get("hint_id")
        }
        code = self.executor.tool_definitions.get(ladder.CODE_TOOL) if self.executor is not None else None
        inventory = self.executor.tool_definitions.get(ladder.INVENTORY_TOOL) if self.executor is not None else None
        documents = self.executor.tool_definitions.get(ladder.DOCUMENT_TOOL) if self.executor is not None else None
        hint = ladder.next_hint(
            users_own_words(task), steps, given,
            code_enabled=bool(code is not None and code.enabled), inventory_enabled=bool(inventory is not None and inventory.enabled),
            each_enabled=bool(documents is not None and documents.enabled),
        )
        if hint is not None:
            history.append({
                "tool_name": CHECK_ENTRY_STRATEGY, "input": None, "status": "strategy", "hint_id": hint.id,
                "error": hint.text, "step_id": step_id,
            })

    def _ask_hosted_permission(self, task: TaskRecord, history: list[dict[str, Any]], exc: CloudFallbackNeeded) -> TaskRecord:
        """The local model did not answer and the only fallback is a hosted one: nothing is sent, the user is asked."""
        question = (
            f"The local model is not answering ({exc.reason}). Nothing has been sent anywhere. "
            f"Do you want me to send this task to {exc.model} ({exc.profile}), a hosted model, instead? "
            "That would share your request and any file contents involved with them. Reply yes to send it, or no to stop."
        )
        metadata = {
            **task.metadata, "operator_history": history,
            "cloud_fallback_pending": {"profile": exc.profile, "model": exc.model, "question": question},
        }
        updated = self.repositories.tasks.update_metadata(task.id, metadata)
        self.audit.append(
            AuditEventType.TASK_STATE_CHANGED, actor="worker", task_id=task.id,
            payload={"reason": "hosted_model_approval_requested", "profile": exc.profile, "model": exc.model, "why": exc.reason},
        )
        return self._operator_ask_user(updated, question)

    def _operator_ask_user(self, task: TaskRecord, question: str, options: list[str] | None = None) -> TaskRecord:
        """The question is used verbatim - the operator already composed a
        specific question because it decided it needs one, so there's nothing
        to template from a failure reason. Two questions for a request, or for
        each piece of one; a third is a way that did not lead there, and goes
        the way every such ending goes.
        """
        latest = self.repositories.tasks.get(task.id) or task
        ask_count = int(latest.metadata.get("clarify_count", 0))
        if ask_count >= 2:
            return self._transition_operator(
                latest, {**latest.metadata, "last_worker_error": f"I asked two questions already and still had one: {question[:300]}"},
                TaskStatus.BLOCKED, "clarification_attempts_exhausted",
            )
        metadata = {
            **latest.metadata,
            "clarify_count": ask_count + 1,
            "clarifying_question": question,
            "clarifying_reason": question[:400],
        }
        if options is not None:
            # The Operator's own question: its choices, or none, never the buttons of an earlier question. (None keeps what the caller set,
            # as the planner does for its question.)
            metadata["clarifying_options"] = options
        updated = self.repositories.tasks.update_metadata(latest.id, metadata, TaskStatus.CLARIFYING)
        self.audit.task_state_changed("worker", latest.id, latest.status, updated.status)
        self.audit.append(
            AuditEventType.TASK_STATE_CHANGED,
            actor="operator",
            task_id=latest.id,
            payload={"reason": "clarification_requested", "question": question, "clarify_count": ask_count + 1},
        )
        return updated
