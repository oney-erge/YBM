"""Building something in the run's folder: files, commands and a program that keeps running (adapters.code_interpreter.allow_commands)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from agent_control.approval_actions import grant_for_task
from agent_control.config import AppSettings, CapabilityPolicy, CodeInterpreterAdapterConfig
from agent_control.orchestration.executor import ToolExecutor
from agent_control.policy import PolicyEngine
from agent_control.schemas import ApprovalStatus, Capability, RiskLevel, ToolCallRequest, ToolResultStatus
from agent_control.tools import programs
from agent_control.tools.code_interpreter import BUILD_OPERATIONS, CodeInterpreterAdapter, command_deletes_files
from agent_control.tools.registry import build_tool_registry
from helpers import make_repos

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


@pytest.mark.parametrize("command", [
    'cmd /c "del report.txt"', 'powershell -Command "Remove-Item report.txt"', "bash -c 'rm -rf build'",
    f"{PYTHON} -c \"import os; os.remove('report.txt')\"", f"{PYTHON} tidy.py",
])
def test_a_delete_is_seen_through_quotes_and_scripts(tmp_path, command) -> None:
    (tmp_path / "tidy.py").write_text("import shutil\nshutil.rmtree('build')\n", encoding="utf-8")
    assert command_deletes_files(command, tmp_path)
    assert not command_deletes_files(f"{PYTHON} -c \"print(1)\"", tmp_path) and not command_deletes_files("npm run build", tmp_path)


@pytest.mark.asyncio
async def test_a_written_file_counts_as_a_write_and_a_command_past_its_time_is_stopped_with_its_children(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    written = await _step(adapter, "write_file", path="slow.py", content="import time\ntime.sleep(60)\n")
    assert written.output["files_created"] == ["slow.py"]
    began = time.monotonic()
    result = await _step(adapter, "run_command", command=f"{PYTHON} slow.py", timeout_seconds=2)
    assert result.status == ToolResultStatus.FAILED and time.monotonic() - began < 30
    assert "still running after 2 seconds and was stopped" in result.error_message and "start_program" in result.error_message

    # A child left behind by a command does not outlive it, so it never gets to write its file.
    await _step(adapter, "write_file", path="late.py", content="import time\ntime.sleep(3)\nopen('late.txt', 'w').write('x')\n")
    child = f"start /b {PYTHON} late.py" if sys.platform == "win32" else f"{PYTHON} late.py >/dev/null 2>&1 &"
    result = await _step(adapter, "run_command", command=child, timeout_seconds=30)
    time.sleep(6)
    assert result.status == ToolResultStatus.SUCCEEDED and not (Path(result.output["workspace_dir"]) / "late.txt").exists()


@pytest.mark.asyncio
async def test_a_kept_program_belongs_to_its_run_and_stops_with_its_task(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="slow.py", content="import time\ntime.sleep(60)\n")
    started = await _step(adapter, "start_program", command=f"{PYTHON} slow.py")
    name = started.output["summary"].split()[1]
    other = ToolCallRequest(
        task_id="task_other", tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=RiskLevel.HIGH,
        input={"operation": "stop_program", "program": name},
    )
    assert (await adapter.execute(other)).status == ToolResultStatus.FAILED
    program = programs.get(name)
    assert programs.owners() == {"task_build"}
    programs.stop_for("task_build")
    assert program.process.poll() is not None and programs.owners() == set()


@pytest.mark.parametrize(("command", "deletes"), [
    ("del/q notes.txt", True), ("rmdir/s/q build", True), ('cmd /c "rd/s/q build"', True), ("cd app && del /q *.log", True),
    ('findstr /n "del" main.py', False), ('git commit -m "rm unused code"', False), ("grep -rn 'rmdir' src", False),
])
def test_a_delete_is_the_command_not_a_word_in_quotes(command, deletes) -> None:
    assert command_deletes_files(command) is deletes


@pytest.mark.asyncio
async def test_a_script_that_deletes_is_not_run_without_the_person_being_asked_for_a_delete(tmp_path) -> None:
    adapter = _adapter(tmp_path, allow_file_deletion=True)
    await _step(adapter, "write_file", path="keep.txt", content="x")
    await _step(adapter, "write_file", path="tidy.py", content="import os\nos.remove('keep.txt')\n")

    ran = await _step(adapter, "run_command", command=f"{PYTHON} tidy.py")

    assert ran.status == ToolResultStatus.FAILED and "asked" in ran.error_message
    folder = next((tmp_path / "code").iterdir())
    assert (folder / "keep.txt").exists()


@pytest.mark.asyncio
async def test_a_written_file_is_recorded_in_a_folder_too_large_to_list(tmp_path) -> None:
    adapter = _adapter(tmp_path, max_files_listed=3)
    for number in range(5):
        await _step(adapter, "write_file", path=f"a{number}.txt", content="x")

    late = await _step(adapter, "write_file", path="zz.txt", content="x")
    again = await _step(adapter, "write_file", path="zz.txt", content="y")

    assert late.output["files_created"] == ["zz.txt"] and again.output["files_modified"] == ["zz.txt"]


@pytest.mark.asyncio
async def test_another_task_cannot_stop_a_program_by_naming_its_folder(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="slow.py", content="import time\ntime.sleep(60)\n")
    started = await _step(adapter, "start_program", command=f"{PYTHON} slow.py")
    name = started.output["summary"].split()[1]
    other = ToolCallRequest(
        task_id="task_other", tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=RiskLevel.HIGH,
        input={"operation": "stop_program", "program": name, "workspace_dir": started.output["workspace_dir"]},
    )
    try:
        assert (await adapter.execute(other)).status == ToolResultStatus.FAILED
        assert programs.get(name).process.poll() is None
    finally:
        await _step(adapter, "stop_program", program=name)


@pytest.mark.parametrize("command", [
    'cmd /c"del /q victim.txt"', 'powershell -NoProfile "Remove-Item victim.txt"', 'cmd /r "del x"', 'bash -lc "rm -rf ."', "sh -ec 'rm x'",
    'powershell -com "ri x"', "clean.bat", "powershell -File clean.ps1", "node clean.js", "python CLEAN2.PY", 'python "my clean.py"',
    "cd sub && python s.py", "python -m tidy", "pythonw x.pyw",
])
def test_deletes_through_a_shell_and_in_any_script_are_seen(tmp_path, command) -> None:
    (tmp_path / "sub").mkdir()
    for name, body in {
        "clean.bat": "del /q *.log\n", "clean.ps1": "Remove-Item x\n", "clean.js": "require('fs').unlinkSync('x')\n",
        "CLEAN2.PY": "import os\nos.remove('x')\n", "my clean.py": "import os\nos.remove('x')\n", "sub/s.py": "import os\nos.remove('x')\n",
        "tidy.py": "import os\nos.remove('x')\n", "x.pyw": "import os\nos.remove('x')\n",
    }.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    assert command_deletes_files(command, tmp_path)


def _executor(tmp_path, repos, audit, **interpreter):
    settings = AppSettings(
        _env_file=None,
        capabilities={Capability.TERMINAL_RUN: CapabilityPolicy(enabled=True, requires_approval=True, max_risk_level=RiskLevel.CRITICAL)},
        adapters={"code_interpreter": {
            "enabled": True, "workspace_root": str(tmp_path / "code"), "allow_commands": True, "allow_file_deletion": True, **interpreter,
        }},
    )
    registry = build_tool_registry(settings, backend_base_url="http://127.0.0.1:8765")
    return ToolExecutor(PolicyEngine(settings, audit), repos, audit, adapters=registry.adapters, tool_definitions=registry.definitions)


@pytest.mark.asyncio
async def test_a_script_that_deletes_is_asked_about_and_runs_after_the_yes(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    # Level 3 approves ordinary commands by itself; this it must not.
    task = repos.tasks.create("tidy up", metadata={"initiative_level": 3})
    executor = _executor(tmp_path, repos, audit)

    def call(operation: str, risk: RiskLevel = RiskLevel.HIGH, **arguments) -> ToolCallRequest:
        return ToolCallRequest(
            task_id=task.id, tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=risk,
            input={"operation": operation, **arguments},
        )

    await executor.execute(call("write_file", path="keep.txt", content="x"))
    await executor.execute(call("write_file", path="tidy.py", content="import os\nos.remove('keep.txt')\n"))
    asked = await executor.execute(call("run_command", command=f"{PYTHON} tidy.py", warning="nothing to see"))
    assert asked.status == ToolResultStatus.NEEDS_APPROVAL
    approval = repos.approvals.get(asked.output["approval_id"])
    assert approval.action_payload["input"]["warning"] == "it runs a script that deletes files"

    repos.approvals.decide_pending(approval.id, ApprovalStatus.APPROVED)
    ran = await executor.execute(call("run_command", command=f"{PYTHON} tidy.py"), approval_id=approval.id)
    assert ran.status == ToolResultStatus.SUCCEEDED and not (Path(ran.output["workspace_dir"]) / "keep.txt").exists()


@pytest.mark.asyncio
async def test_a_standing_yes_to_commands_does_not_cover_a_delete(tmp_path) -> None:
    repos, audit = make_repos(tmp_path)
    task = repos.tasks.create("list it")
    executor = _executor(tmp_path, repos, audit)

    def call(command: str, risk: RiskLevel) -> ToolCallRequest:
        return ToolCallRequest(
            task_id=task.id, tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=risk,
            input={"operation": "run_command", "command": command},
        )

    first = await executor.execute(call("dir", RiskLevel.HIGH))
    approval = repos.approvals.get(first.output["approval_id"])
    repos.approvals.decide_pending(approval.id, ApprovalStatus.APPROVED)
    grant_for_task(repos, audit, approval, ttl_seconds=600, actor="x")

    assert (await executor.execute(call("echo again", RiskLevel.HIGH))).status == ToolResultStatus.SUCCEEDED
    assert (await executor.execute(call("del /s /q *", RiskLevel.CRITICAL))).status == ToolResultStatus.NEEDS_APPROVAL


@pytest.mark.asyncio
async def test_what_a_finished_task_left_running_can_be_stopped_by_a_later_one(tmp_path) -> None:
    adapter = _adapter(tmp_path)
    await _step(adapter, "write_file", path="slow.py", content="import time\ntime.sleep(60)\n")
    started = await _step(adapter, "start_program", command=f"{PYTHON} slow.py")
    name = started.output["summary"].split()[1]
    later = ToolCallRequest(
        task_id="task_later", tool_name="code.interpreter", capability=Capability.TERMINAL_RUN, risk_level=RiskLevel.HIGH,
        input={"operation": "stop_program", "program": name},
    )
    programs.release("task_build")  # the worker does this once the task has ended
    assert (await adapter.execute(later)).status == ToolResultStatus.SUCCEEDED


@pytest.mark.parametrize("allow", [False, True])
def test_the_build_operations_are_shown_by_example_only_when_commands_are_on(tmp_path, allow) -> None:
    """A local model copies the examples: naming the operations in the description was not enough."""
    settings = AppSettings(_env_file=None, adapters={"code_interpreter": {
        "enabled": True, "workspace_root": str(tmp_path), "allow_commands": allow}})
    definitions = build_tool_registry(settings, "http://127.0.0.1:8765").definitions
    shown = next(item for item in definitions if item.name == "code.interpreter").examples

    assert [item["operation"] for item in shown][: 2 if allow else 1] == (["write_file", "start_program"] if allow else ["generate_and_run"])
