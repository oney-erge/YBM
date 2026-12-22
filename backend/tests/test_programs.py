"""Building something in the run's folder: files, commands and a program that keeps running (adapters.code_interpreter.allow_commands)."""

from __future__ import annotations

import sys

import pytest

from agent_control.config import AppSettings, CapabilityPolicy, CodeInterpreterAdapterConfig
from agent_control.schemas import Capability, RiskLevel, ToolCallRequest, ToolResultStatus
from agent_control.tools import programs
from agent_control.tools.code_interpreter import BUILD_OPERATIONS, CodeInterpreterAdapter
from agent_control.tools.registry import build_tool_registry

PYTHON = f'"{sys.executable}"'


def _adapter(tmp_path, **config) -> CodeInterpreterAdapter:
    return CodeInterpreterAdapter(CodeInterpreterAdapterConfig(workspace_root=str(tmp_path / "code"), **{"allow_commands": True, **config}))


async def _step(adapter, operation: str, **arguments):
    request = ToolCallRequest(
        task_id="task_build", tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=RiskLevel.HIGH,
        input={"operation": operation, **arguments},
    )
    return await adapter.execute(request)


@pytest.mark.asyncio
async def test_a_file_is_written_read_and_edited_in_the_run_folder(tmp_path) -> None:
    adapter = _adapter(tmp_path)

    written = await _step(adapter, "write_file", path="app/main.py", content="    value = 1\nprint(value)\n")
    edited = await _step(adapter, "edit_file", path="app/main.py", find="    value = 1\n", replace="    value = 2\n")
    read = await _step(adapter, "read_file", path="app/main.py")

    assert written.status == edited.status == read.status == ToolResultStatus.SUCCEEDED
    assert read.output["stdout"] == "    value = 2\nprint(value)\n"
    twice = await _step(adapter, "edit_file", path="app/main.py", find="value", replace="other")
    assert twice.status == ToolResultStatus.FAILED and "2 times" in twice.error_message
    outside = await _step(adapter, "write_file", path="../../outside.txt", content="no")
    assert outside.status == ToolResultStatus.FAILED and not (tmp_path / "outside.txt").exists()


@pytest.mark.asyncio
async def test_a_command_does_not_see_the_secrets_of_the_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EXAMPLE_API_KEY", "not-to-be-printed")
    monkeypatch.setenv("EXAMPLE_GREETING", "hello")
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="show.py", content="import os\nprint(os.environ.get('EXAMPLE_GREETING'), os.environ.get('EXAMPLE_API_KEY'))\n")

    ran = await _step(adapter, "run_command", command=f"{PYTHON} show.py")

    assert ran.status == ToolResultStatus.SUCCEEDED and ran.output["stdout"].split() == ["hello", "None"]


def test_names_set_by_the_env_file_are_left_out_too(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# private\nexport EXAMPLE_CHAT_ID=1\n", encoding="utf-8")
    monkeypatch.setenv("EXAMPLE_CHAT_ID", "1")

    assert "EXAMPLE_CHAT_ID" not in programs.clean_env(env_file)


@pytest.mark.parametrize("command", ["git push origin main", "cd app && pip install requests", "npm i", "rm -r build", "del notes.txt"])
@pytest.mark.asyncio
async def test_a_command_is_no_way_around_the_switches(tmp_path, command) -> None:
    ran = await _step(_adapter(tmp_path), "run_command", command=command)

    assert ran.status == ToolResultStatus.FAILED and "switched off" in ran.error_message


@pytest.mark.asyncio
async def test_a_program_keeps_running_until_it_is_stopped(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="serve.py", content="import time\nprint('ready', flush=True)\ntime.sleep(60)\n")

    started = await _step(adapter, "start_program", command=f"{PYTHON} serve.py")
    name = started.output["summary"].split()[1]
    try:
        looked = await _step(adapter, "program_output", program=name)
        assert "is running" in looked.output["summary"] and "ready" in looked.output["stdout"]
        assert programs.get(name).process.poll() is None
    finally:
        stopped = await _step(adapter, "stop_program", program=name)
    assert stopped.status == ToolResultStatus.SUCCEEDED
    gone = await _step(adapter, "program_output", program=name)
    assert gone.status == ToolResultStatus.FAILED and "no program" in gone.error_message


@pytest.mark.asyncio
async def test_without_the_setting_there_are_no_build_operations(tmp_path) -> None:
    ran = await _step(_adapter(tmp_path, allow_commands=False), "run_command", command="echo hello")

    assert ran.status == ToolResultStatus.FAILED and "unsupported" in ran.error_message


def test_the_catalog_offers_the_build_operations_only_with_the_setting_and_asks_before_a_command(tmp_path) -> None:
    def definition(allow: bool):
        settings = AppSettings(
            _env_file=None,
            capabilities={Capability.TERMINAL_RUN: CapabilityPolicy(enabled=True, max_risk_level=RiskLevel.HIGH)},
            adapters={"code_interpreter": {"enabled": True, "workspace_root": str(tmp_path / "code"), "allow_commands": allow}},
        )
        registry = build_tool_registry(settings, backend_base_url="http://127.0.0.1:8765")
        return next(item for item in registry.definitions if item.name == "code.interpreter")

    off, on = definition(False), definition(True)

    assert not set(off.operations) & set(BUILD_OPERATIONS) and "start_program" not in off.description
    assert set(BUILD_OPERATIONS) <= set(on.operations) and "start_program" in on.description
    assert {"run_command", "start_program"} <= set(on.approval_required_operations)
    assert "write_file" not in on.approval_required_operations


@pytest.mark.asyncio
async def test_the_model_is_told_the_name_of_a_program_and_reads_a_long_file_a_part_at_a_time(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="long.txt", content="".join(f"line {number}\n" for number in range(1, 401)))

    first = await _step(adapter, "read_file", path="long.txt")
    seen = first.output["terminal_output"][0]["content"]
    assert "lines 1-" in seen and "of 400 (from_line " in seen and len(seen) < 2_000 and "line 1\n" in seen
    later = await _step(adapter, "read_file", path="long.txt", from_line=390)
    assert "lines 390-400 of 400:" in later.output["terminal_output"][0]["content"]

    started = await _step(adapter, "start_program", command=f"{PYTHON} -c \"print('up')\"")
    name = started.output["summary"].split()[1]
    try:
        assert f"Program {name} " in started.output["terminal_output"][0]["content"]
    finally:
        await _step(adapter, "stop_program", program=name)
