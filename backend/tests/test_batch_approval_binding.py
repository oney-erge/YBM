"""A batch the person approved must run the calls they approved.

The executor fills in a tool's schema defaults before it checks policy, so the call that runs is the call
with those defaults. A batch approval used to bind the raw call, so for any tool whose schema adds a default
(browser form steps do) the approved batch was refused on replay as "approval_invalid_or_mismatched" and the
person's approvals were wasted.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from agent_control.config import ApprovalPolicyConfig, AppSettings, CapabilityPolicy
from agent_control.orchestration import TaskWorker, ToolExecutor
from agent_control.policy import PolicyEngine
from agent_control.schemas import (
    ApprovalStatus, Capability, OperatorAction, OperatorDecision, ParallelToolCall, RiskLevel, TaskStatus,
)
from agent_control.tools.registry import ToolDefinition
from helpers import make_repos
from test_worker_parallel_and_delegate import QueueOperator, RecordingAdapter


class FillStep(BaseModel):
    """Like a browser form step: the schema adds a default the model never wrote."""

    operation: str = "fill_form_step"
    field: str
    value: str
    fields: dict[str, str] = Field(default_factory=dict)
    wait_seconds: float = 1.0


@pytest.mark.asyncio
async def test_an_approved_batch_runs_when_the_schema_adds_defaults(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("sign me up")
    settings = AppSettings(
        _env_file=None,
        capabilities={Capability.TERMINAL_RUN: CapabilityPolicy(enabled=True, requires_approval=True, max_risk_level=RiskLevel.HIGH)},
    )
    adapter = RecordingAdapter("form", delay=0.0)
    executor = ToolExecutor(
        PolicyEngine(settings, audit), repos, audit, adapters={"form": adapter},
        tool_definitions={"form": ToolDefinition(
            name="form", capability=Capability.TERMINAL_RUN, enabled=True, description="x", input_schema=FillStep,
        )},
    )
    calls = [
        ParallelToolCall(tool_name="form", tool_input={"operation": "fill_form_step", "field": "Name", "value": "Oney"}, risk_level=RiskLevel.HIGH),
        ParallelToolCall(tool_name="form", tool_input={"operation": "fill_form_step", "field": "Size", "value": "M"}, risk_level=RiskLevel.HIGH),
    ]
    worker = TaskWorker(repos, audit, executor=executor, operator=QueueOperator([
        OperatorDecision(action=OperatorAction.CALL_TOOLS_PARALLEL, parallel_calls=calls),
    ]))

    paused = await worker.process_task(task.id)
    assert paused.status == TaskStatus.AWAITING_APPROVAL

    batch = repos.approvals.list_pending()[0]
    for entry in batch.action_payload["batch"]:
        repos.approvals.decide_pending(entry["approval_id"], ApprovalStatus.APPROVED)
    repos.approvals.decide_pending(batch.id, ApprovalStatus.APPROVED)

    resumed = await worker.process_task(task.id)
    statuses = [entry["status"] for entry in resumed.metadata["operator_history"]]
    errors = [entry.get("error") for entry in resumed.metadata["operator_history"]]
    assert statuses == ["succeeded", "succeeded"], errors
    assert len(adapter.started_at) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("requires_approval", [False, True])
async def test_batch_coalesces_equivalent_validated_effects(tmp_path, requires_approval) -> None:
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("fill two distinct values")
    settings = AppSettings(
        _env_file=None,
        approval_policy=ApprovalPolicyConfig(require_approval_at_or_above=RiskLevel.CRITICAL),
        capabilities={
            Capability.TERMINAL_RUN: CapabilityPolicy(
                enabled=True, requires_approval=requires_approval, max_risk_level=RiskLevel.HIGH
            )
        },
    )
    adapter = RecordingAdapter("form", delay=0.0)
    executor = ToolExecutor(
        PolicyEngine(settings, audit), repos, audit, adapters={"form": adapter},
        tool_definitions={"form": ToolDefinition(
            name="form", capability=Capability.TERMINAL_RUN, enabled=True, description="test",
            input_schema=FillStep,
        )},
    )
    calls = [
        ParallelToolCall(tool_name="form", tool_input={"field": "Name", "value": "A"}, risk_level=RiskLevel.HIGH),
        ParallelToolCall(tool_name="form", tool_input={"field": "Name", "value": "A", "wait_seconds": 1.0}, risk_level=RiskLevel.HIGH),
        ParallelToolCall(tool_name="form", tool_input={"field": "Name", "value": "B"}, risk_level=RiskLevel.HIGH),
    ]
    worker = TaskWorker(repos, audit, executor=executor, operator=QueueOperator([
        OperatorDecision(action=OperatorAction.CALL_TOOLS_PARALLEL, parallel_calls=calls),
    ]))

    result = await worker.process_task(task.id)
    if requires_approval:
        assert result.status == TaskStatus.AWAITING_APPROVAL
        batch = repos.approvals.list_pending()[0]
        for entry in batch.action_payload["batch"]:
            repos.approvals.decide_pending(entry["approval_id"], ApprovalStatus.APPROVED)
        repos.approvals.decide_pending(batch.id, ApprovalStatus.APPROVED)
        result = await worker.process_task(task.id)

    assert len(adapter.started_at) == 2
    assert [entry["status"] for entry in result.metadata["operator_history"]] == [
        "succeeded", "already_done", "succeeded",
    ]


def test_the_approve_button_of_a_batch_answers_the_batch_not_one_of_its_calls(tmp_path) -> None:
    from datetime import timedelta

    from agent_control.channels.telegram_notifications import TelegramTaskNotifier
    from agent_control.schemas import ApprovalRequest, TaskStatus, utc_now

    repos, _ = make_repos(tmp_path)
    task = repos.tasks.create("two things")
    made = [
        ApprovalRequest(
            task_id=task.id, capability=Capability.TERMINAL_RUN, risk_level=RiskLevel.HIGH, summary=summary, action_payload={},
            expires_at=utc_now() + timedelta(minutes=15),
        )
        for summary in ("batch", "one call")
    ]
    for approval in made:
        repos.approvals.create(approval)
    waiting = repos.tasks.update_metadata(task.id, {"operator_pending_batch": {"approval_id": made[0].id}}, TaskStatus.AWAITING_APPROVAL)
    notifier = TelegramTaskNotifier.__new__(TelegramTaskNotifier)
    notifier.approvals = repos.approvals

    keyboard = notifier._pending_approval_keyboard(waiting)

    assert keyboard["inline_keyboard"][0][0]["callback_data"] == f"approval:{made[0].id}:approve"


def test_a_click_is_never_one_of_a_batch(tmp_path) -> None:
    from agent_control.config import ComputerUseAdapterConfig
    from agent_control.schemas import ToolCallRequest
    from agent_control.tools.computer_use import ComputerUseAdapter

    repos, audit = make_repos(tmp_path)
    executor = ToolExecutor(
        PolicyEngine(AppSettings(_env_file=None), audit), repos, audit, adapters={"computer.use": ComputerUseAdapter(ComputerUseAdapterConfig())},
    )
    click = ToolCallRequest(
        task_id="t", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
        input={"operation": "act", "action": {"type": "click", "element": 1}},
    )

    assert executor.one_at_a_time(click)
    assert not executor.one_at_a_time(click.model_copy(update={"input": {"operation": "observe"}}))
