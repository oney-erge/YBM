from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass, field
from itertools import islice
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Annotated, Any
from uuid import uuid4

from pydantic import BaseModel, Field

from agent_control.config import CodeInterpreterAdapterConfig
from agent_control.llm.providers import LLMProvider, strip_code_fences
from agent_control.prompts import prompt_text, render_prompt
from agent_control.tools import programs
from agent_control.schemas import (
    Artifact,
    ArtifactType,
    Capability,
    ErrorClass,
    RiskLevel,
    ToolCallRequest,
    ToolCallResult,
    ToolResultStatus,
    ToolVerification,
)
from agent_control.tools.contracts import (
    CodeInterpreterEditFileInput,
    CodeInterpreterProgramOutputInput,
    CodeInterpreterReadFileInput,
    CodeInterpreterRunCommandInput,
    CodeInterpreterStartProgramInput,
    CodeInterpreterStopProgramInput,
    CodeInterpreterWriteFileInput,
    CodeInterpreterBuildTempHelperInput,
    CodeInterpreterGenerateAndRunInput,
    CodeInterpreterHealthInput,
    CodeInterpreterInspectStateInput,
    CodeInterpreterOutput,
    CodeInterpreterRepairScriptInput,
    CodeInterpreterRunPythonInput,
    CodeInterpreterSolveOnceInput,
)
from agent_control.tools.path_utils import ELSEWHERE, workspace_dir_for_task
from agent_control.tools.spec import Adapters, Definitions, RegistryDeps, ToolDefinition, capability_enabled, failed_result, fenced


logger = logging.getLogger(__name__)


class GeneratedPythonScript(BaseModel):
    # The bounds on the side fields are for the grammar only (see channels/memory_learning.py): the code itself is as long as the script is.
    summary: str = Field(min_length=1, json_schema_extra={"maxLength": 240})
    code: str = Field(min_length=1)
    expected_files: list[Annotated[str, Field(json_schema_extra={"maxLength": 160})]] = Field(default_factory=list, json_schema_extra={"maxItems": 8})


class ApprovalRequired(RuntimeError):
    pass


@dataclass(frozen=True)
class CodeExecutionPlan:
    request_id: str
    task_id: str
    code: str
    workspace: Path
    script_path: Path
    timeout_seconds: int
    generated: bool
    backend: str
    execution_profile: str
    allow_network: bool
    requirements: list[str] = field(default_factory=list)
    session_id: str | None = None
    persist_session: bool = False


@dataclass(frozen=True)
class CodeExecutionResult:
    returncode: int
    stdout: str
    stderr: str
    backend: str
    sandboxed: bool
    resource_usage: dict[str, Any] = field(default_factory=dict)
    resource_limits: dict[str, Any] = field(default_factory=dict)
    network_enabled: bool = False
    session_id: str | None = None
    rich_outputs: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ProcessExecutionResult:
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    pid: int | None = None


class CodeExecutionBackend:
    name = "backend"
    sandboxed = False

    async def execute(self, plan: CodeExecutionPlan) -> CodeExecutionResult:
        raise NotImplementedError

    async def health(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": True,
            "available": False,
            "sandboxed": self.sandboxed,
            "summary": "backend does not implement health",
        }

    def available(self) -> bool:
        return True


class LocalSubprocessBackend(CodeExecutionBackend):
    name = "local_subprocess"
    sandboxed = False

    def __init__(self, config: CodeInterpreterAdapterConfig) -> None:
        self.config = config

    async def execute(self, plan: CodeExecutionPlan) -> CodeExecutionResult:
        executable = self.config.python_executable or sys.executable
        result = await _run_python_script(executable, plan.script_path, plan.workspace, timeout=plan.timeout_seconds)
        return CodeExecutionResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            backend=self.name,
            sandboxed=self.sandboxed,
            resource_usage={"duration_seconds": result.duration_seconds, "pid": result.pid},
            resource_limits=_resource_limits_dict(self.config),
            network_enabled=True,
            session_id=plan.session_id,
        )

    async def health(self) -> dict[str, Any]:
        executable = self.config.python_executable or sys.executable
        path = shutil.which(executable) if executable != sys.executable else executable
        return {
            "name": self.name,
            "enabled": True,
            "available": bool(path),
            "sandboxed": self.sandboxed,
            "python_executable": executable,
            "summary": "local Python subprocess backend is available" if path else "python executable was not found",
        }


class DockerPythonBackend(CodeExecutionBackend):
    name = "docker_python"
    sandboxed = True

    def __init__(self, config: CodeInterpreterAdapterConfig) -> None:
        self.config = config

    def available(self) -> bool:
        if not self.config.docker.enabled:
            return False
        return shutil.which(self.config.docker.docker_path) is not None

    async def execute(self, plan: CodeExecutionPlan) -> CodeExecutionResult:
        if not self.config.docker.enabled:
            raise RuntimeError("docker backend is disabled")
        docker = self.config.docker.docker_path
        if shutil.which(docker) is None:
            raise RuntimeError("docker executable was not found")
        await self._ensure_image()
        container_name = f"ybm-code-{uuid4().hex[:12]}"
        mount_target = self.config.docker.workspace_mount_target.rstrip("/") or "/workspace"
        script_inside = f"{mount_target}/{plan.script_path.name}"
        command = self._container_command(plan, script_inside)
        args = [
            docker,
            "run",
            "--rm" if self.config.docker.remove_container else "--name",
        ]
        if self.config.docker.remove_container:
            args.extend(["--name", container_name])
        else:
            args.append(container_name)
        args.extend(
            [
                "--workdir",
                mount_target,
                "--mount",
                f"type=bind,source={plan.workspace},target={mount_target}",
                "--memory",
                self.config.resource_limits.memory,
                "--cpus",
                str(self.config.resource_limits.cpus),
                "--pids-limit",
                str(self.config.resource_limits.pids_limit),
                "--security-opt",
                "no-new-privileges",
            ]
        )
        if not plan.allow_network:
            args.extend(["--network", "none"])
        if self.config.docker.read_only_rootfs:
            args.extend(["--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m"])
        if self.config.docker.run_as_user:
            args.extend(["--user", self.config.docker.run_as_user])
        args.append(self.config.docker.image)
        args.extend(command)

        try:
            result = await _run_command(args, cwd=plan.workspace, timeout=plan.timeout_seconds)
        except TimeoutError:
            await _best_effort_docker_rm(docker, container_name)
            raise

        return CodeExecutionResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            backend=self.name,
            sandboxed=self.sandboxed,
            resource_usage={
                "duration_seconds": result.duration_seconds,
                "pid": result.pid,
                "container_name": container_name,
            },
            resource_limits=_resource_limits_dict(self.config),
            network_enabled=plan.allow_network,
            session_id=plan.session_id,
        )

    async def health(self) -> dict[str, Any]:
        enabled = self.config.docker.enabled
        docker = self.config.docker.docker_path
        executable = shutil.which(docker)
        result: dict[str, Any] = {
            "name": self.name,
            "enabled": enabled,
            "available": False,
            "sandboxed": self.sandboxed,
            "docker_path": docker,
            "image": self.config.docker.image,
            "network_default": self.config.docker.network_enabled,
            "resource_limits": _resource_limits_dict(self.config),
        }
        if not enabled:
            result["summary"] = "docker backend is disabled"
            return result
        if executable is None:
            result["summary"] = "docker executable was not found"
            return result
        try:
            version = await _run_command(
                [docker, "version", "--format", "{{.Server.Version}}"],
                cwd=Path.cwd(),
                timeout=5,
            )
            result["available"] = version.returncode == 0
            result["server_version"] = version.stdout.strip()
            result["summary"] = "docker backend is available" if version.returncode == 0 else version.stderr.strip()
        except Exception as exc:
            result["summary"] = str(exc)
        return result

    async def _ensure_image(self) -> None:
        policy = self.config.docker.pull_policy
        if policy == "never":
            return
        docker = self.config.docker.docker_path
        image = self.config.docker.image
        if policy == "missing":
            inspect = await _run_command([docker, "image", "inspect", image], cwd=Path.cwd(), timeout=15)
            if inspect.returncode == 0:
                return
        pull = await _run_command([docker, "pull", image], cwd=Path.cwd(), timeout=300)
        if pull.returncode != 0:
            raise RuntimeError(f"docker image pull failed: {pull.stderr.strip() or pull.stdout.strip()}")

    def _container_command(self, plan: CodeExecutionPlan, script_inside: str) -> list[str]:
        if not plan.requirements:
            return ["python", script_inside]
        if self.config.package_policy != "allow_request":
            raise ValueError("package installation is disabled for code.interpreter")
        _validate_requested_packages(plan.requirements, set(self.config.allowed_packages))
        packages = " ".join(shlex.quote(item) for item in plan.requirements)
        script_arg = shlex.quote(script_inside)
        return ["sh", "-lc", f"python -m pip install --disable-pip-version-check {packages} && python {script_arg}"]


class UnavailableExecutionBackend(CodeExecutionBackend):
    sandboxed = True

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason

    def available(self) -> bool:
        return False

    async def execute(self, plan: CodeExecutionPlan) -> CodeExecutionResult:
        raise RuntimeError(self.reason)

    async def health(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": False,
            "available": False,
            "sandboxed": self.sandboxed,
            "summary": self.reason,
        }


class CodeInterpreterAdapter:
    """Bounded local Python execution in a managed task workspace."""

    def __init__(
        self,
        config: CodeInterpreterAdapterConfig,
        provider: LLMProvider | None = None,
        artifacts: object | None = None,
        installable: frozenset[str] = frozenset(),
        may_push: bool = False,
    ) -> None:
        self.config = config
        # A command is no way around the switches for Git pushes and installs (tools/programs.py).
        self.may_push = may_push
        self.provider = provider
        # The packages `dependencies.install` may install (normalized names; empty when that tool is off): a script that fails for want
        # of one of them is told to install it instead of to do without.
        self.installable = installable
        # Optional artifact repository - when present, files produced by a script
        # are registered as task artifacts so later steps (e.g. artifact.deliver)
        # can find them by id without any path guessing.
        self.artifacts = artifacts
        self._backends = self._build_backends()
        self._last_backend_failures: dict[str, str] = {}
        self._failed_programs: dict[str, str] = {}

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        if not self.config.enabled:
            return failed_result(request, "code interpreter adapter is disabled")
        operation = str(request.input.get("operation") or "run_python")
        try:
            if operation == "run_python":
                output = await self._run_python(request, generated=False)
            elif operation in {"generate_and_run", "solve_once", "build_temp_helper", "repair_script"}:
                output = await self._generate_and_run(_normalize_generation_request(request, operation))
            elif operation == "inspect_state":
                output = self._inspect_state(request)
            elif operation == "health":
                output = await self._health(request)
            elif operation in BUILD_OPERATIONS and self.config.allow_commands:
                output = await self._build_step(request, operation)
            else:
                return failed_result(request, f"unsupported code interpreter operation: {operation}")
        except ApprovalRequired as exc:
            return ToolCallResult(
                request_id=request.id,
                status=ToolResultStatus.NEEDS_APPROVAL,
                error_class=ErrorClass.POLICY_DENIED,
                error_message=str(exc),
            )
        except TimeoutError:
            return failed_result(request, self._past_its_time(request))
        except Exception as exc:
            return failed_result(request, f"code interpreter operation failed: {exc}")

        output["operation"] = operation
        output["terminal_output"] = [_terminal_output(operation, output)]
        status = ToolResultStatus.SUCCEEDED if int(output.get("returncode") or 0) == 0 else ToolResultStatus.FAILED
        return ToolCallResult(
            request_id=request.id,
            status=status,
            output=output,
            error_class=ErrorClass.ADAPTER_FAILED if status == ToolResultStatus.FAILED else None,
            error_message=(output.get("summary") if status == ToolResultStatus.FAILED else None),
        )

    def _past_its_time(self, request: ToolCallRequest) -> str:
        """The outcome is known: it was stopped, like a program that ended with an error. Nobody has to be asked what became of it."""
        seconds = int(request.input.get("timeout_seconds") or self.config.timeout_seconds)
        text = f"It was still running after {seconds} seconds and was stopped, with everything it had started. What it did until then stays."
        if self.config.allow_commands:
            text += " A program that is meant to keep running (a server, a page) is started with start_program and looked at with program_output."
        return f"{text} Long work gets a larger timeout_seconds, or is done in parts."

    async def _generate_and_run(self, request: ToolCallRequest) -> dict[str, Any]:
        if self.provider is None:
            raise ValueError("LLM provider is required for generate_and_run")
        objective = str(request.input["objective"]).strip()
        workspace = self._workspace(request)
        context_text = str(request.input.get("context") or "No extra context.")
        generation_repaired = False
        regenerated_from_failure = False

        # The last program of this task that failed, with what it said and what it was for: the next request may be for something else.
        started_from = self._failed_programs.pop(str(workspace), "")

        async def _generate(previous_attempt: str) -> "GeneratedPythonScript":
            return await self.provider.generate_structured(
                prompt_text("base/code_interpreter_system.md"),
                render_prompt(
                    "tasks/code_interpreter_user.md",
                    objective=objective,
                    context=context_text,
                    workspace_dir=str(workspace),
                    previous_attempt=previous_attempt,
                ),
                GeneratedPythonScript,
                grammar=False,  # the script is the one field that cannot have a size (docs/DESIGN.md, D6-2)
            )

        try:
            generated = await _generate(started_from)
            generated = generated.model_copy(update={"code": _clean_generated_code(generated.code)})
        except Exception:
            fallback = _fallback_generated_script(objective)
            if fallback is None:
                raise
            generated = fallback
            generation_repaired = True

        updated = request.model_copy(update={"input": {**request.input, "code": generated.code}})
        try:
            output = await self._run_python(updated, generated=True)
        except (SyntaxError, ValueError) as exc:
            # Syntax errors mean the LLM produced invalid Python. Regenerate
            # with the offending code + the parser error. If the retry still
            # raises (e.g. the LLM produced the same broken code, or
            # regeneration itself failed), fall back to the static template.
            regenerated_from_failure = True
            output = None
            try:
                retry_gen = await _generate(_previous_attempt_block(generated.code, str(exc), kind="parse_error"))
                retry_generated = retry_gen.model_copy(update={"code": _clean_generated_code(retry_gen.code)})
                retry_updated = request.model_copy(update={"input": {**request.input, "code": retry_generated.code}})
                try:
                    output = await self._run_python(retry_updated, generated=True)
                    generated = retry_generated
                    updated = retry_updated
                except (SyntaxError, ValueError):
                    output = None
            except Exception:
                output = None
            if output is None:
                fallback = _fallback_generated_script(objective)
                if fallback is None:
                    raise exc
                generation_repaired = True
                generated = fallback
                updated = request.model_copy(update={"input": {**request.input, "code": generated.code}})
                output = await self._run_python(updated, generated=True)

        if int(output.get("returncode") or 0) != 0:
            # Runtime crash. Show the LLM what its code produced and ask it to
            # take a different approach (different libraries, different
            # algorithm, defensive defaults). This is the key fix for the
            # "LLM regenerates the same broken script" failure class.
            regenerated_from_failure = True
            previous_block = _previous_attempt_block(
                generated.code,
                f"stdout: {str(output.get('stdout') or '')[-300:]}\n{output.get('stderr') or ''}",
                kind="runtime_error",
            )
            try:
                retry_gen = await _generate(previous_block)
                generated = retry_gen.model_copy(update={"code": _clean_generated_code(retry_gen.code)})
                updated = request.model_copy(update={"input": {**request.input, "code": generated.code}})
                output = await self._run_python(updated, generated=True)
            except Exception:
                # If the LLM regen call itself fails (provider error, schema
                # validation, etc.), fall back to the static template as a
                # final attempt - same as before.
                fallback = _fallback_generated_script(objective)
                if fallback is not None and fallback.code != generated.code:
                    generation_repaired = True
                    generated = fallback
                    updated = request.model_copy(update={"input": {**request.input, "code": generated.code}})
                    output = await self._run_python(updated, generated=True)

        if int(output.get("returncode") or 0) != 0:
            self._failed_programs[str(workspace)] = _previous_attempt_block(generated.code, str(output.get("stderr") or ""), kind="runtime_error", written_for=objective)
        output["generation_summary"] = generated.summary
        output["expected_files"] = generated.expected_files
        if generation_repaired:
            output["generation_repaired"] = True
        if regenerated_from_failure:
            output["regenerated_from_failure"] = True
        return output

    def warning(self, request: ToolCallRequest) -> str:
        """What a command would do that its words do not say: run a script that deletes files. The executor then asks, whatever
        would otherwise have let the call through."""
        command = str(request.input.get("command") or "")
        if request.input.get("operation") not in ("run_command", "start_program") or not command or not self.config.allow_file_deletion:
            return ""
        try:
            folder = self._workspace(request)
        except ValueError:
            return ""
        return "it runs a script that deletes files" if command_deletes_files(command, folder) and not command_deletes_files(command) else ""

    def _refused(self, command: str, workspace: Path) -> str | None:
        """Why a command is not run, whether it is given as one, stands in a program that is run, or in a script that the command runs."""
        commands = [command]
        for script in _named_scripts(command, workspace):
            text = script.read_text(encoding="utf-8", errors="replace")[:200_000]
            commands += text.splitlines() if script.suffix.lower() in _SHELL_SCRIPTS else _commands_in(text)
        reasons = (programs.refusal(each, may_push=self.may_push, may_install=bool(self.installable)) for each in commands)
        return next((reason for reason in reasons if reason), None)

    async def _build_step(self, request: ToolCallRequest, operation: str) -> dict[str, Any]:
        """One step of building something in the run's folder: a file written, edited or read, a command run, a program started or stopped."""
        workspace = self._workspace(request)
        workspace.mkdir(parents=True, exist_ok=True)
        returncode, stdout, script_path = 0, "", None
        created, modified = set(), set()
        before = _file_snapshot(workspace, max_files=self.config.max_files_listed)
        if operation in {"write_file", "edit_file", "read_file"}:
            target = _safe_child_path(workspace, str(request.input["path"]))
            name = str(target.relative_to(workspace))
            if operation != "read_file":
                (modified if target.exists() else created).add(name)
            if operation == "write_file":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(request.input["content"]), encoding="utf-8", newline="")
                summary = f"Wrote {name} ({target.stat().st_size} bytes)."
            elif operation == "edit_file":
                text = target.read_bytes().decode("utf-8")
                find, replace = str(request.input["find"]), str(request.input["replace"])
                if "\r\n" in text and "\r\n" not in find:
                    find, replace = find.replace("\n", "\r\n"), replace.replace("\n", "\r\n")
                if text.count(find) != 1:
                    raise ValueError(f"the text to replace is in {name} {text.count(find)} times; give a longer piece that is there once")
                target.write_bytes(text.replace(find, replace).encode("utf-8"))
                summary = f"Edited {name}."
            else:
                stdout, summary = _page_of(target, name, int(request.input.get("from_line") or 1))
            script_path = str(target)
        elif operation in {"run_command", "start_program"}:
            command = str(request.input["command"])
            refused = self._refused(command, workspace)
            if refused is None and not self.config.allow_file_deletion and command_deletes_files(command, workspace):
                refused = "deleting files is switched off, so this command was not run; move them instead"
            # A script that deletes runs only after a person was asked about that: the executor puts `warning` on the call, and asks.
            if refused is None and self.warning(request) and not request.input.get("warning"):
                refused = "this runs a script that deletes files, and nobody was asked about that"
            if refused:
                raise ValueError(refused)
            if operation == "run_command":
                timeout = int(request.input.get("timeout_seconds") or self.config.timeout_seconds)
                result = await _run_command(command, cwd=workspace, timeout=min(timeout, 900))
                returncode, stdout = result.returncode, (result.stdout + result.stderr)[-self.config.max_output_chars :]
                summary = f"The command ended with exit code {returncode}.\n{stdout[-_TAIL_SHOWN:]}"
            else:
                key, program = programs.start(command, workspace, request.task_id or "")
                await asyncio.sleep(3)  # long enough for a server to say where it listens, or to fail
                returncode, stdout = program.process.poll() or 0, program.tail()
                state = "is running" if program.process.poll() is None else f"ended with exit code {returncode}"
                summary = f"Program {key} {state}.\n{stdout[-_TAIL_SHOWN:]}"
        else:
            key = str(request.input["program"])
            program = programs.stop(key, request.task_id or "") if operation == "stop_program" else programs.get(key, request.task_id or "")
            code = program.process.poll()
            stdout = program.tail()
            state = "was stopped" if operation == "stop_program" else "is running" if code is None else f"ended with exit code {code}"
            summary = f"Program {key} {state}.\n{stdout[-_TAIL_SHOWN:]}"
        after = _file_snapshot(workspace, max_files=self.config.max_files_listed)
        return {
            "workspace_dir": str(workspace), "script_path": script_path, "stdout": stdout, "stderr": "", "returncode": returncode,
            "summary": summary, "generated": False, "backend": None, "execution_profile": "build", "sandboxed": False,
            # What the step made or changed is the record an answer's "I wrote it" is checked against.
            "files_created": sorted(created | (set(after) - set(before))),
            "files_modified": sorted((modified | {name for name in set(after) & set(before) if after[name] != before[name]}) - created),
        }

    def _inspect_state(self, request: ToolCallRequest) -> dict[str, Any]:
        workspace = self._workspace(request)
        files = _relative_files(workspace, max_files=int(request.input.get("max_files") or self.config.max_files_listed))
        return {
            "workspace_dir": str(workspace),
            "script_path": None,
            "files_before": files,
            "files_after": files,
            "files_created": [],
            "stdout": "\n".join(files),
            "stderr": "",
            "returncode": 0,
            "summary": f"Inspected {len(files)} file(s) in {workspace}.",
            "generated": False,
            "backend": None,
            "execution_profile": "inspect",
            "sandboxed": False,
            "resource_usage": {},
            "resource_limits": _resource_limits_dict(self.config),
            "network_enabled": False,
            "session_id": request.input.get("session_id"),
            "files_modified": [],
            "files_deleted": [],
            "rich_outputs": [],
        }

    async def _health(self, request: ToolCallRequest) -> dict[str, Any]:
        backends = []
        for name, backend in self._backends.items():
            health = await backend.health()
            if name in self._last_backend_failures:
                health["last_failure"] = self._last_backend_failures[name]
            backends.append(health)
        configured_remote = sorted(self.config.remote_backends)
        available = [item["name"] for item in backends if item.get("available")]
        safety_warnings = []
        if self.config.default_backend == "local_subprocess":
            # Unconditional, not just when the list is empty: _validate_python
            # only walks Import/ImportFrom nodes and a fixed builtin-call
            # denylist. A blocklist that isn't empty still doesn't stop
            # open("~/.ssh/id_rsa").read() (no import at all), a renamed
            # reference to a blocked builtin, or reaching subprocess/os
            # through attribute traversal (e.g. object.__subclasses__()) -
            # none of which are import statements or the exact call names
            # checked. An empty list is a strictly worse special case of the
            # same underlying gap, not a separate condition worth gating on;
            # this is true of local_subprocess regardless of what the list
            # contains.
            safety_warnings.append(
                "local_subprocess is a plain host process, not a sandbox: the import blocklist is "
                "static-analysis best-effort and does not stop code that reaches the filesystem or "
                "process APIs without importing a blocked module by name. Approval on untrusted/"
                "generated runs is the real control here, not this list."
            )
        if self.config.untrusted_default_backend == "docker_python" and "docker_python" not in available:
            safety_warnings.append(
                "untrusted_default_backend is docker_python but the Docker backend is unavailable "
                "(disabled or not running); "
                + (
                    "local fallback is enabled, so untrusted/generated code currently runs UNSANDBOXED "
                    "on the host. Enable adapters.code_interpreter.docker or set "
                    "fallback_to_local_when_backend_unavailable: false to require Docker."
                    if self.config.fallback_to_local_when_backend_unavailable
                    else "untrusted/generated runs will be refused until Docker is available."
                )
            )
        stdout = "\n".join(f"{item['name']}: {item.get('summary', '')}" for item in backends)
        if safety_warnings:
            stdout = f"{stdout}\nSafety warnings:\n" + "\n".join(f"- {item}" for item in safety_warnings)
        summary = (
            f"Code interpreter health: {len(available)} available backend(s)."
            if available
            else "Code interpreter health: no execution backend is currently available."
        )
        return {
            "workspace_dir": str(self._workspace(request)),
            "script_path": None,
            "files_before": [],
            "files_after": [],
            "files_created": [],
            "files_modified": [],
            "files_deleted": [],
            "artifact_ids": [],
            "stdout": stdout,
            "stderr": "",
            "returncode": 0 if available else 1,
            "summary": summary,
            "generated": False,
            "backend": None,
            "execution_profile": "health",
            "sandboxed": False,
            "resource_usage": {},
            "resource_limits": _resource_limits_dict(self.config),
            "network_enabled": False,
            "session_id": None,
            "rich_outputs": [],
            "health": {
                "default_backend": self.config.default_backend,
                "untrusted_default_backend": self.config.untrusted_default_backend,
                "configured_backends": list(self.config.backends),
                "available_backends": available,
                "backends": backends,
                "configured_remote_backends": configured_remote,
                "last_failures": dict(self._last_backend_failures),
                "safety_warnings": safety_warnings,
            },
        }

    async def _run_python(self, request: ToolCallRequest, *, generated: bool) -> dict[str, Any]:
        code = str(request.input["code"])
        if len(code) > self.config.max_code_chars:
            raise ValueError(f"code exceeds configured limit of {self.config.max_code_chars} characters")
        # With commands allowed a program may do whatever the person can: a list of modules would only stop the honest route to the same thing.
        listed = not self.config.allow_commands
        _validate_python(
            code, allowed_imports=set(self.config.allowed_imports) if listed else set(),
            blocked_imports=set(self.config.blocked_imports) if listed else set(),
            allow_deletion=self.config.allow_file_deletion and not generated,  # generated code is not what anybody was asked about
        )
        workspace = self._workspace(request)
        for command in _commands_in(code):
            if refused := self._refused(command, workspace):
                raise ValueError(refused)
        workspace.mkdir(parents=True, exist_ok=True)
        execution_profile = _execution_profile(request, generated=generated)
        # Backend selection has no side effects (it doesn't touch the
        # filesystem or execute anything) - resolving it before the approval
        # check lets that check see whether this run silently fell back to
        # an unsandboxed backend, not just whether the code is "generated".
        backend, backend_fallback_warning = self._select_backend(request, generated=generated, execution_profile=execution_profile)
        if self._approval_required_for_run_python(
            request,
            generated=generated,
            execution_profile=execution_profile,
            backend_fallback_warning=backend_fallback_warning,
        ):
            reason = (
                f"generated code would run unsandboxed: {backend_fallback_warning}"
                if generated and backend_fallback_warning
                else "untrusted run_python requires approval before execution"
            )
            raise ApprovalRequired(reason)
        before_snapshot = _file_snapshot(workspace, max_files=self.config.max_files_listed)
        before = sorted(before_snapshot)
        named_before = {folder: _named_folder_snapshot(folder, max_files=self.config.max_files_listed) for folder in _folders_the_code_names(code, workspace)}
        script_path = _safe_child_path(workspace, str(request.input.get("script_name") or "script.py"))
        if script_path.suffix.lower() != ".py":
            script_path = script_path.with_suffix(".py")
        script_path.write_text(code, encoding="utf-8")
        timeout = int(request.input.get("timeout_seconds") or self.config.timeout_seconds)
        allow_network = self._network_enabled(request)
        plan = CodeExecutionPlan(
            request_id=request.id,
            task_id=request.task_id,
            code=code,
            workspace=workspace,
            script_path=script_path,
            timeout_seconds=timeout,
            generated=generated,
            backend=backend.name,
            execution_profile=execution_profile,
            allow_network=allow_network,
            requirements=[str(item).strip() for item in request.input.get("requirements", []) if str(item).strip()],
            session_id=str(request.input.get("session_id") or "") or None,
            persist_session=bool(request.input.get("persist_session") or False),
        )
        try:
            execution = await backend.execute(plan)
        except Exception as exc:
            self._last_backend_failures[backend.name] = str(exc)
            raise
        stdout = execution.stdout[: self.config.max_output_chars]
        stderr = execution.stderr[: self.config.max_output_chars]
        after_snapshot = _file_snapshot(workspace, max_files=self.config.max_files_listed)
        after = sorted(after_snapshot)
        created = sorted(set(after_snapshot) - set(before_snapshot))
        modified = sorted(
            name
            for name, metadata in after_snapshot.items()
            if name in before_snapshot and before_snapshot[name] != metadata
        )
        deleted = sorted(set(before_snapshot) - set(after_snapshot))
        changed_elsewhere = _changes_in_named_folders(named_before, max_files=self.config.max_files_listed)
        summary = _summary(execution.returncode, stdout, stderr, created, self.installable)
        if changed_elsewhere:
            summary = f"{summary}\nAlso wrote or changed outside the workspace: " + "; ".join(changed_elsewhere[:6])
        if backend_fallback_warning:
            summary = f"{summary}\nWarning: {backend_fallback_warning}"
        artifact_ids = self._register_created_artifacts(request.task_id, workspace, created)
        # Same exclusion as _register_created_artifacts: script.py is the
        # generator's own implementation detail, not a user-facing output.
        preview_candidates = [name for name in created + modified if name != "script.py"]
        file_previews = _file_content_previews(workspace, preview_candidates)
        return {
            "workspace_dir": str(workspace),
            "script_path": str(script_path),
            "files_before": before,
            "files_after": after,
            "files_created": created,
            "files_modified": modified,
            "files_deleted": deleted,
            "changed_paths": changed_elsewhere,
            "file_previews": [{"path": name, "content": text} for name, text in file_previews],
            "artifact_ids": artifact_ids,
            "stdout": stdout,
            "stderr": stderr,
            "returncode": execution.returncode,
            "summary": summary,
            "generated": generated,
            "backend": execution.backend,
            "execution_profile": execution_profile,
            "sandboxed": execution.sandboxed,
            "resource_usage": execution.resource_usage,
            "resource_limits": execution.resource_limits,
            "network_enabled": execution.network_enabled,
            "session_id": execution.session_id,
            "rich_outputs": execution.rich_outputs,
            "backend_fallback_warning": backend_fallback_warning,
        }

    def _build_backends(self) -> dict[str, CodeExecutionBackend]:
        backends: dict[str, CodeExecutionBackend] = {
            "local_subprocess": LocalSubprocessBackend(self.config),
            "docker_python": DockerPythonBackend(self.config),
            "jupyter_kernel": UnavailableExecutionBackend(
                "jupyter_kernel",
                "jupyter backend is configured for a future stateful session runner and is disabled in this build",
            ),
        }
        for name, remote in self.config.remote_backends.items():
            reason = (
                f"remote backend {name!r} is disabled"
                if not remote.enabled
                else f"remote backend {name!r} is configured but no SDK adapter is installed in this build"
            )
            backends.setdefault(name, UnavailableExecutionBackend(name, reason))
        for name in ("e2b", "daytona", "modal", "openai_code_interpreter"):
            backends.setdefault(name, UnavailableExecutionBackend(name, f"remote backend {name!r} is not configured"))
        return backends

    def _select_backend(
        self,
        request: ToolCallRequest,
        *,
        generated: bool,
        execution_profile: str,
    ) -> tuple[CodeExecutionBackend, str | None]:
        explicit = str(request.input.get("backend") or "").strip()
        requested = explicit
        if not requested:
            requested = self.config.untrusted_default_backend if _is_untrusted_profile(execution_profile) else self.config.default_backend
        if requested not in self._backends:
            raise ValueError(f"unsupported code interpreter backend: {requested}")
        backend = self._backends[requested]
        if requested == "docker_python" and not backend.available():
            if explicit or not self.config.fallback_to_local_when_backend_unavailable:
                raise RuntimeError("docker backend is not available")
            warning = (
                "docker_python backend is unavailable (Docker disabled or not running); fell back to "
                f"local_subprocess, which does NOT sandbox this {execution_profile} code. Enable "
                "adapters.code_interpreter.docker or set fallback_to_local_when_backend_unavailable: false "
                "to refuse untrusted runs instead."
            )
            return self._backends["local_subprocess"], warning
        if requested not in self.config.backends and requested not in self.config.remote_backends:
            if explicit:
                raise ValueError(f"code interpreter backend is not enabled in config: {requested}")
            return self._backends.get(self.config.default_backend, self._backends["local_subprocess"]), None
        return backend, None

    def _network_enabled(self, request: ToolCallRequest) -> bool:
        requested = bool(request.input.get("allow_network") or False)
        if self.config.network_policy == "always_disabled":
            return False
        if self.config.network_policy in {"allow_if_requested", "disabled_by_default"}:
            return requested
        return bool(self.config.docker.network_enabled)

    def _approval_required_for_run_python(
        self,
        request: ToolCallRequest,
        *,
        generated: bool,
        execution_profile: str,
        backend_fallback_warning: str | None,
    ) -> bool:
        if not self.config.require_approval_for_untrusted_run_python:
            return False
        if bool(request.input.get("approved") or False):
            return False
        if generated:
            # generate_and_run is meant to be a self-contained, automatic
            # operation, so generated code is normally exempt from approval -
            # but not when it silently fell back from the configured
            # sandboxed backend to unsandboxed local_subprocess (Docker
            # unavailable): that's full process-privilege execution of
            # LLM-authored code with no human review at all (docs/archive/HISTORY.md
            # P5). An admin who explicitly configured local_subprocess as
            # untrusted_default_backend (no fallback occurred, this is None)
            # has already made that call and isn't re-prompted per call.
            return backend_fallback_warning is not None
        if not _is_untrusted_profile(execution_profile):
            return False
        return True

    def _register_created_artifacts(self, task_id: str, workspace: Path, created: list[str]) -> list[str]:
        """Register each newly-created file as a task artifact.

        Skip the generator's own ``script.py`` (an implementation detail, not a
        user-facing output). The returned ids let downstream tools like
        ``artifact.deliver`` resolve the file without path guessing.
        """
        if self.artifacts is None or not created:
            return []
        ids: list[str] = []
        for relative in created:
            if relative == "script.py":
                continue
            full = (workspace / relative).resolve()
            try:
                if not full.is_file():
                    continue
            except OSError:
                continue
            try:
                artifact = self.artifacts.create(   # type: ignore[attr-defined]
                    Artifact(
                        task_id=task_id,
                        type=ArtifactType.GENERATED_FILE,
                        uri=str(full),
                        content_preview=f"Generated by code.interpreter: {relative}",
                        metadata={"source": "code.interpreter", "workspace_dir": str(workspace)},
                    )
                )
                ids.append(artifact.id)
            except Exception:
                # Registration is best-effort - a missing repo or DB hiccup must
                # not break the actual code execution result. But it does mean
                # a generated file that artifact.deliver won't be able to find
                # later, which is worth knowing about, not just swallowing.
                logger.warning("failed to register generated artifact %s", relative, exc_info=True)
                continue
        return ids

    def _workspace(self, request: ToolCallRequest) -> Path:
        """One stable workspace per TASK, not per call.

        This used to append `uuid4().hex[:8]`, giving every individual
        code.interpreter call its own fresh directory. Task ids are already
        unique, so that suffix only ever distinguished repeated calls *within
        one task* - and it silently broke every multi-step file workflow the
        Operator loop is built to do:

        - `generate_and_run` writes report.csv into dir A; the next
          `generate_and_run` in the same task gets empty dir B and cannot see
          it, so "make a file, then summarize it" can never work.
        - `inspect_state` always got a brand-new empty directory, so it
          reported zero files no matter what the task had just created.
        - `run_python` could never read a file an earlier step generated.

        Found 2026-07-29 re-recording the code_interpreter_csv_summary
        scenario (docs/archive/HISTORY.md Part 2 §4 item 7), which failed identically
        on three independent live attempts. A caller can still pass an
        explicit `workspace_dir` to opt out; the containment check below is
        what keeps that from escaping the configured root.
        """
        root = Path(self.config.workspace_root).expanduser().resolve()
        if request.input.get("workspace_dir"):
            workspace = Path(str(request.input["workspace_dir"])).expanduser().resolve()
        else:
            workspace = workspace_dir_for_task(root, request.task_id)
        if root != workspace and root not in workspace.parents:
            raise ValueError(f"workspace is outside configured code interpreter root: {workspace}")
        return workspace


#: Calls that remove a file or folder whatever they are called on (Path.unlink, shutil.rmtree, ...).
_DELETING_METHODS = frozenset({"unlink", "rmtree", "rmdir", "removedirs", "send2trash", "trash"})
_DELETING_MODULE_NAMES = {"os": {"remove", "unlink", "rmdir", "removedirs"}, "shutil": {"rmtree"}, "pathlib": set()}
_SHELL_CALLS = frozenset({"run", "call", "Popen", "check_call", "check_output", "system", "popen"})
#: Also in the quotes a shell takes a command in (`cmd /c "del x"`, `powershell -Command "Remove-Item x"`), and with a switch
#: stuck to the word (`del/q`). A quoted word anywhere else (`findstr "del"`) is only text.
_SHELL_DELETE = re.compile(
    r"""(?:^|[\s;&|({]|(?:/c|/k|-c|-command)\s+["']|(?:powershell|pwsh)(?:\.exe)?\s+["'])"""
    r"""(?:rm|del|erase|rd|rmdir|Remove-Item|ri)(?=[\s;&|)}"']|/[a-z?](?![\w])|$)""",
    re.IGNORECASE,
)
_PYTHON_INLINE = re.compile(r"""\s-c\s+(?:"((?:\\.|[^"\\])*)"|'([^']*)')""")
#: Programs that take a command in quotes: after one of these, a quote hides nothing.
_SHELLS = frozenset({"cmd", "powershell", "pwsh", "bash", "sh", "zsh", "wsl"})
_SHELL_SCRIPTS = frozenset({".bat", ".cmd", ".ps1", ".sh"})
_NODE_SCRIPTS = frozenset({".js", ".mjs", ".cjs"})
_NODE_DELETES = ("unlink", "rmsync", "rmdir", ".rm(")


def _command_words(command: str) -> list[str]:
    """The words of a command without their quotes; a quoted command gives its own words too."""
    try:
        words = [word.strip("\"'") for word in shlex.split(command, posix=False)]
    except ValueError:  # a quote that is never closed
        words = command.split()
    return [*words, *(part.strip("\"'") for word in words if " " in word for part in word.split())]


def _through_a_shell(command: str) -> bool:
    spaced = command.translate(str.maketrans({character: " " for character in "&|;()\"'"}))
    return any(word.lower().replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe") in _SHELLS for word in spaced.split())


def _says_delete(command: str) -> bool:
    """The delete is in the command's own words; through a shell, also inside its quotes."""
    if _SHELL_DELETE.search(command):
        return True
    return _through_a_shell(command) and bool(_SHELL_DELETE.search(command.replace('"', " ").replace("'", " ")))


def _named_scripts(command: str, folder: Path) -> list[Path]:
    """The scripts of the run folder that a command runs: by path, as a module (`-m`), or by name from a folder further down."""
    words = _command_words(command)
    wanted: list[tuple[str, bool]] = []  # the name, and whether to look for it further down too (`cd sub && python s.py`)
    for position, word in enumerate(words):
        if position and words[position - 1] == "-m":  # a module is the folder's only where it lies; `-m http.server` is not ours
            wanted += [(f"{word.replace('.', '/')}.py", False), (f"{word.replace('.', '/')}/__main__.py", False)]
        elif Path(word).suffix.lower() in {".py", ".pyw"} | _SHELL_SCRIPTS | _NODE_SCRIPTS:
            wanted.append((word, True))
    found: list[Path] = []
    for name, deeper in wanted:
        try:
            direct = _safe_child_path(folder, name)
            found += [direct] if direct.is_file() else list(islice(folder.rglob(Path(name).name), 5)) if deeper else []
        except (OSError, ValueError):
            continue
    return [path for path in dict.fromkeys(found) if path.is_file()]


def _commands_in(code: str) -> list[str]:
    """The commands a Python program gives to the shell, as far as they stand in it: a text, or a list of words."""
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and _call_name(node.func) in _SHELL_CALLS:
            found.append(" ".join(part.value for part in ast.walk(node.args[0]) if isinstance(part, ast.Constant) and isinstance(part.value, str)))
    return [command for command in found if command]


def _file_deletes(script: Path) -> bool:
    text = script.read_text(encoding="utf-8", errors="replace")[:200_000]
    suffix = script.suffix.lower()
    if suffix in _SHELL_SCRIPTS:
        return bool(_SHELL_DELETE.search(text))
    if suffix in _NODE_SCRIPTS:
        return any(word in text.lower() for word in _NODE_DELETES)
    return bool(script_deletes_files(text))


def command_deletes_files(command: str, folder: Path | None = None) -> bool:
    """Whether a command deletes files: in its own words, in Python given with -c, or in a script of the run folder that it runs.
    A second line, not a sandbox: a program can delete in ways nobody can read from its command."""
    if _says_delete(command):
        return True
    if any(script_deletes_files(double.replace('\\"', '"') or single) for double, single in _PYTHON_INLINE.findall(command)):
        return True
    for script in _named_scripts(command, folder) if folder else ():
        try:
            if _file_deletes(script):
                return True
        except OSError:
            continue
    return False


def script_deletes_files(code: str) -> list[str]:
    """What a Python script calls to delete files or folders ([] when it deletes none, or cannot be parsed)."""
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError:
        return []
    imported_deleters: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _DELETING_MODULE_NAMES:
            for alias in node.names:
                if alias.name in _DELETING_MODULE_NAMES[node.module]:
                    imported_deleters.add(alias.asname or alias.name)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            owner = func.value.id if isinstance(func.value, ast.Name) else None
            if func.attr in _DELETING_METHODS or (owner is not None and func.attr in _DELETING_MODULE_NAMES.get(owner, ())):
                found.add(func.attr)
            if func.attr in _SHELL_CALLS and any(
                isinstance(part, ast.Constant) and isinstance(part.value, str) and _SHELL_DELETE.search(part.value)
                for argument in [*node.args, *(keyword.value for keyword in node.keywords)] for part in ast.walk(argument)
            ):
                found.add("a shell delete command")
        elif isinstance(func, ast.Name) and func.id in imported_deleters:
            found.add(func.id)
    return sorted(found)


#: Offered only with `allow_commands`: what it takes to build something in the run's folder, start it and fix it.
BUILD_OPERATIONS = ("write_file", "edit_file", "read_file", "run_command", "start_program", "program_output", "stop_program")
_BUILD_SCHEMAS = {
    "write_file": CodeInterpreterWriteFileInput, "edit_file": CodeInterpreterEditFileInput, "read_file": CodeInterpreterReadFileInput,
    "run_command": CodeInterpreterRunCommandInput, "start_program": CodeInterpreterStartProgramInput,
    "program_output": CodeInterpreterProgramOutputInput, "stop_program": CodeInterpreterStopProgramInput,
}
_BUILD_RISKS = {
    "write_file": RiskLevel.MEDIUM, "edit_file": RiskLevel.MEDIUM, "read_file": RiskLevel.LOW, "run_command": RiskLevel.HIGH,
    "start_program": RiskLevel.HIGH, "program_output": RiskLevel.LOW, "stop_program": RiskLevel.LOW,
}
_CODE_OPERATION_RISKS = {
    **_BUILD_RISKS,
    "inspect_state": RiskLevel.LOW, "health": RiskLevel.LOW, "run_python": RiskLevel.HIGH, "generate_and_run": RiskLevel.HIGH,
    "solve_once": RiskLevel.HIGH, "build_temp_helper": RiskLevel.HIGH, "repair_script": RiskLevel.HIGH,
}


def _validate_python(code: str, *, allowed_imports: set[str], blocked_imports: set[str], allow_deletion: bool = False) -> None:
    tree = ast.parse(code, mode="exec")
    deleters = [] if allow_deletion else script_deletes_files(code)
    if deleters:
        raise ValueError(
            f"blocked: this script deletes files ({', '.join(deleters)}), and YBM does not delete files. "
            "Tell the user plainly that you cannot delete, and offer to move the files into a folder they name instead."
        )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _validate_import(alias.name, allowed_imports=allowed_imports, blocked_imports=blocked_imports)
        elif isinstance(node, ast.ImportFrom):
            _validate_import(node.module or "", allowed_imports=allowed_imports, blocked_imports=blocked_imports)
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            # Two of these are also harmless methods (re.compile is in half of all scripts, fileinput.input): only the builtin is refused. The others by any road.
            method = isinstance(node.func, ast.Attribute) and name in {"compile", "input"}
            if not method and name in {"eval", "exec", "compile", "__import__", "input"}:
                raise ValueError(f"blocked unsafe builtin call: {name}")


def _validate_import(module: str, *, allowed_imports: set[str], blocked_imports: set[str]) -> None:
    root = module.split(".", 1)[0]
    if root in blocked_imports:
        raise ValueError(f"blocked import: {root}")
    # When an allowlist is configured (non-empty), any import outside it is
    # rejected. Empty allowlist = no whitelist constraint (default behavior).
    if allowed_imports and root not in allowed_imports:
        raise ValueError(f"import not in allowed_imports allowlist: {root}")


def _call_name(value: ast.AST) -> str | None:
    if isinstance(value, ast.Name):
        return value.id
    if isinstance(value, ast.Attribute):
        return value.attr
    return None


def _normalize_generation_request(request: ToolCallRequest, operation: str) -> ToolCallRequest:
    payload = dict(request.input)
    objective = str(payload.get("objective") or "").strip()
    context = str(payload.get("context") or "").strip()
    if operation == "solve_once":
        context = f"{context}\nSolve this with one bounded Python helper run.".strip()
    elif operation == "build_temp_helper":
        context = f"{context}\nBuild a temporary helper script; do not promote it as a permanent connector.".strip()
    elif operation == "repair_script":
        failing_code = str(payload.get("failing_code") or "").strip()
        error_text = str(payload.get("error_text") or "").strip()
        repair_context = _previous_attempt_block(failing_code, error_text, kind="runtime_error") if failing_code or error_text else ""
        context = f"{context}\n{repair_context}".strip()
        if not objective:
            objective = "Repair the failing Python helper script and run the corrected version."
    payload["operation"] = "generate_and_run"
    if objective:
        payload["objective"] = objective
    if context:
        payload["context"] = context
    return request.model_copy(update={"input": payload})


def _previous_attempt_block(prev_code: str, error_text: str, *, kind: str, written_for: str = "") -> str:
    """Format the failed prior attempt so the LLM can fix its own mistake.

    ``kind`` is ``"parse_error"`` or ``"runtime_error"``. Truncated aggressively
    to keep the regeneration prompt under control.
    """
    # Why it stopped comes first and is never what is cut: six long values pushed it out.
    text, _, held = (error_text or "").strip().partition(f"\n{VALUES_HEADING}")
    error_snippet = text.strip()[-900:] + (f"\n{VALUES_HEADING}{held.rstrip()[:1200]}" if held else "")
    code_snippet = (prev_code or "").strip()
    if len(code_snippet) > 1800:
        code_snippet = code_snippet[:1800] + "\n# ... (truncated)"
    label = "parse error" if kind == "parse_error" else "runtime error"
    way = (
        "What it held where it stopped shows how the real data is built. Change the program to fit it: which keys there are, what is a list and what is one item, "
        "how a text is written, whether there are more pages.\n"
        if VALUES_HEADING in error_snippet else
        "DO NOT regenerate the same script. Take a different approach: use a different\n"
        "library, a different algorithm, or simpler defensive defaults. If the previous\n"
        "attempt depended on a non-standard package that wasn't installed, switch to the\n"
        "Python standard library only.\n"
    )
    return (
        f"Previous attempt to write code for this objective FAILED with a {label}.\n"
        f"{way}"
        f"\n"
        f"Previous code:\n"
        f"```python\n{code_snippet}\n```\n"
        f"\n"
        f"Error/stderr from the failed run:\n"
        f"{fenced(error_snippet)}"
        + (f"\n\nThat program was written for: {written_for[:400]}\nWhen something else is asked now, leave it aside." if written_for else "")
    )


def _clean_generated_code(code: str) -> str:
    text = strip_code_fences(code)
    if "\\n" in text and "\n" not in text:
        try:
            text = text.encode("utf-8").decode("unicode_escape")
        except Exception:
            logger.debug("unicode_escape decode failed; leaving text unchanged", exc_info=True)
    return text


def _fallback_generated_script(objective: str) -> GeneratedPythonScript | None:
    output_name = _output_name_from_objective(objective)
    if output_name is None:
        return None
    suffix = Path(output_name).suffix.lower()
    if suffix == ".xlsx":
        return _fallback_excel_script(output_name, objective)
    if suffix not in {".md", ".txt", ".json", ".csv"}:
        return None
    content = _fallback_content(objective, output_name)
    code = (
        "from pathlib import Path\n"
        f"output = Path({output_name!r})\n"
        f"output.write_text({content!r}, encoding='utf-8')\n"
        "print(f'created {output}')\n"
    )
    return GeneratedPythonScript(
        summary=f"Create {output_name} with a deterministic fallback script.",
        code=code,
        expected_files=[output_name],
    )


def _output_name_from_objective(objective: str) -> str | None:
    match = re.search(r"\b(?:named|called|file)\s+([A-Za-z0-9_.-]+\.(?:md|txt|json|csv|xlsx))\b", objective, flags=re.IGNORECASE)
    if match:
        return _safe_output_name(match.group(1))
    match = re.search(r"\b([A-Za-z0-9_.-]+\.(?:md|txt|json|csv|xlsx))\b", objective, flags=re.IGNORECASE)
    if match:
        return _safe_output_name(match.group(1))
    if re.search(r"\b(excel|xlsx|spreadsheet|workbook)\b", objective, flags=re.IGNORECASE):
        return "workbook.xlsx"
    return None


def _safe_output_name(value: str) -> str | None:
    name = Path(value.replace("\\", "/")).name.strip()
    if not name or name in {".", ".."}:
        return None
    if ".." in Path(name).parts:
        return None
    return name


def _fallback_content(objective: str, output_name: str) -> str:
    suffix = Path(output_name).suffix.lower()
    notes = _notes_from_objective(objective)
    if suffix == ".md":
        title = Path(output_name).stem.replace("-", " ").replace("_", " ").title()
        bullets = "\n".join(f"- {item}" for item in notes) if notes else f"- Generated from request: {objective}"
        return f"# {title}\n\n{bullets}\n"
    if suffix == ".json":
        import json

        return json.dumps({"source": objective, "items": notes}, indent=2) + "\n"
    if suffix == ".csv":
        rows = ["item"] + [item.replace(",", " ") for item in notes]
        return "\n".join(rows) + "\n"
    return "\n".join(notes or [objective]) + "\n"


def _fallback_excel_script(output_name: str, objective: str) -> GeneratedPythonScript:
    rows = [["Item", "Value"], ["alpha", "2"], ["beta", "4"], ["gamma", "6"]]
    if "hello" in objective.lower():
        rows = [["Message"], ["Hello from the generated workbook"]]
    code = f"""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape
import re

output = Path({output_name!r})
rows = {rows!r}

def sheet_xml(rows):
    xml_rows = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for col_index, value in enumerate(row, 1):
            col = chr(64 + col_index)
            text = escape(str(value))
            cells.append(f'<c r="{{col}}{{row_index}}" t="inlineStr"><is><t>{{text}}</t></is></c>')
        xml_rows.append(f'<row r="{{row_index}}">' + ''.join(cells) + '</row>')
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + ''.join(xml_rows) + '</sheetData></worksheet>'

with ZipFile(output, "w", ZIP_DEFLATED) as workbook:
    workbook.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
    workbook.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    workbook.writestr("xl/workbook.xml", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    workbook.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
    workbook.writestr("xl/worksheets/sheet1.xml", sheet_xml(rows))

with ZipFile(output) as workbook:
    xml = workbook.read("xl/worksheets/sheet1.xml").decode("utf-8")
loaded_values = re.findall(r"<t>(.*?)</t>", xml)
print(f"created and loaded {{output}}")
print("values: " + ", ".join(loaded_values))
"""
    return GeneratedPythonScript(
        summary=f"Create and load {output_name} using only the Python standard library.",
        code=_clean_generated_code(code),
        expected_files=[output_name],
    )


def _notes_from_objective(objective: str) -> list[str]:
    text = objective.split(":", 1)[1] if ":" in objective else objective
    parts = re.split(r"[,;\n]+|\s+-\s+", text)
    notes = [re.sub(r"\s+", " ", item).strip(" .") for item in parts]
    return [item for item in notes if item][:20]


def _execution_profile(request: ToolCallRequest, *, generated: bool) -> str:
    explicit = str(request.input.get("execution_profile") or "").strip().lower()
    if explicit:
        return explicit
    return "generated" if generated else "trusted"


def _is_untrusted_profile(value: str) -> bool:
    return value.strip().lower() in {"generated", "telegram", "untrusted", "external", "user"}


def _resource_limits_dict(config: CodeInterpreterAdapterConfig) -> dict[str, Any]:
    return {
        "timeout_seconds": config.timeout_seconds,
        "memory": config.resource_limits.memory,
        "cpus": config.resource_limits.cpus,
        "pids_limit": config.resource_limits.pids_limit,
        "max_code_chars": config.max_code_chars,
        "max_output_chars": config.max_output_chars,
    }


def _validate_requested_packages(requirements: list[str], allowed_packages: set[str]) -> None:
    if not requirements:
        return
    for requirement in requirements:
        name = re.split(r"[<>=!~\[]", requirement, maxsplit=1)[0].strip().lower()
        if not name:
            raise ValueError(f"invalid package requirement: {requirement}")
        if allowed_packages and name not in allowed_packages:
            raise ValueError(f"package is not allowed for code.interpreter: {name}")


async def _run_python_script(executable: str, script_path: Path, workspace: Path, *, timeout: int) -> ProcessExecutionResult:
    return await _run_command([executable, str(script_path)], cwd=workspace, timeout=timeout)


async def _run_command(args: list[str] | str, *, cwd: Path, timeout: int) -> ProcessExecutionResult:
    """Run a program (a list of arguments) or a shell command (one string), with no secrets in its environment."""
    creationflags = 0
    start_new_session = False
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        start_new_session = True
    started = time.perf_counter()
    run = asyncio.create_subprocess_shell if isinstance(args, str) else asyncio.create_subprocess_exec
    process = await run(
        *([args] if isinstance(args, str) else args),
        cwd=str(cwd),
        env=programs.program_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=start_new_session,
    )
    group = programs.Group(process.pid)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        group.kill()
        await _terminate_process_tree(process)
        try:
            await asyncio.wait_for(process.communicate(), timeout=10)
        except asyncio.TimeoutError:
            logger.warning("a stopped command still holds its output: %s", process.pid)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise TimeoutError from exc
    finally:
        group.close()
    duration = time.perf_counter() - started
    return ProcessExecutionResult(
        returncode=process.returncode or 0,
        stdout=stdout.decode(errors="replace"),
        stderr=stderr.decode(errors="replace"),
        duration_seconds=round(duration, 3),
        pid=process.pid,
    )


async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if sys.platform == "win32":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(process.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await asyncio.wait_for(killer.communicate(), timeout=10)
            return
        except Exception:
            logger.debug("taskkill failed; falling back to process.kill", exc_info=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except Exception:
            logger.debug("process group kill failed; falling back to process.kill", exc_info=True)
    try:
        process.kill()
    except ProcessLookupError:
        pass


async def _best_effort_docker_rm(docker: str, container_name: str) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            docker,
            "rm",
            "-f",
            container_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        await asyncio.wait_for(process.communicate(), timeout=10)
    except Exception:
        # No further fallback after this - an orphaned container is a real
        # resource leak (unlike a zombie process, it keeps consuming disk/CPU
        # until someone notices and runs `docker rm` by hand).
        logger.warning("docker cleanup failed for %s; container may be orphaned", container_name, exc_info=True)


def _safe_child_path(workspace: Path, relative_path: str) -> Path:
    # Block obviously-malicious traversal even when an absolute path is given.
    if ".." in Path(relative_path).parts:
        raise ValueError(f"script path escaped workspace: {relative_path}. {ELSEWHERE}")
    # Accept either a relative path or an absolute path that already points
    # INTO the workspace (e.g. the LLM emitted "{{workspace_dir}}/script.py"
    # which the executor substituted into an absolute path).
    raw = Path(relative_path)
    if raw.is_absolute():
        target = raw.resolve()
    else:
        cleaned = relative_path.replace("\\", "/").strip().lstrip("/")
        if not cleaned:
            raise ValueError(f"script path escaped workspace: {relative_path}. {ELSEWHERE}")
        target = (workspace / cleaned).resolve()
    if workspace != target and workspace not in target.parents:
        raise ValueError(f"script path escaped workspace: {relative_path}. {ELSEWHERE}")
    return target


def _relative_files(workspace: Path, *, max_files: int) -> list[str]:
    if not workspace.exists():
        return []
    files = []
    for path in sorted(item for item in workspace.rglob("*") if item.is_file()):
        files.append(str(path.resolve().relative_to(workspace)))
        if len(files) >= max_files:
            break
    return files


_ABSOLUTE_PATH = re.compile(
    r"""(?:[A-Za-z]:[\\/](?:[^\\/"'\r\n<>|?*]+[\\/])*[^\\/"'\r\n<>|?*]*)|(?:(?<![\w:/.])/(?:[^/\s"'<>|?*]+/)+[^/\s"'<>|?*]*)"""
)
#: Places a script may name that are not where a person's files go; they are never looked at.
_SYSTEM_FOLDERS = frozenset({
    "windows", "program files", "program files (x86)", "programdata", "$recycle.bin", "system volume information",
    "usr", "etc", "bin", "sbin", "lib", "lib64", "var", "proc", "sys", "dev", "opt", "snap", "boot", "run",
})


def _folders_the_code_names(code: str, workspace: Path) -> list[Path]:
    """The folders (at least two levels down) that the code names by absolute path, as they are or their parent for a file path. A script writes where its own code says."""
    found: list[Path] = []
    for match in _ABSOLUTE_PATH.findall(code.replace("\\\\", "\\")):
        candidate = Path(match.strip().rstrip("\\/"))
        folder = candidate if candidate.suffix == "" else candidate.parent
        top = folder.parts[1].lower() if len(folder.parts) > 1 else ""
        if len(folder.parts) < 3 or top in _SYSTEM_FOLDERS or folder == workspace or workspace in folder.parents or folder in found:
            continue
        found.append(folder)
    return found[:3]


def _named_folder_snapshot(folder: Path, *, max_files: int) -> dict[str, tuple[int, int]]:
    """The files directly in a folder the code named, with size and time. Not its subfolders: a script writes where it says, and a walk of a whole profile would cost more than it shows."""
    snapshot: dict[str, tuple[int, int]] = {}
    try:
        for entry in folder.iterdir():
            if entry.is_file():
                stat = entry.stat()
                snapshot[entry.name] = (stat.st_size, stat.st_mtime_ns)
                if len(snapshot) >= max_files:
                    break
    except OSError:
        return {}
    return snapshot


def _changes_in_named_folders(before: dict[Path, dict[str, tuple[int, int]]], *, max_files: int) -> list[str]:
    """Full paths of the files that appeared or changed in the folders the code named, from a snapshot taken before the run."""
    changed: list[str] = []
    for folder, snapshot in before.items():
        after = _named_folder_snapshot(folder, max_files=max_files)
        for name, metadata in after.items():
            if snapshot.get(name) != metadata:
                changed.append(str(folder / name))
    return changed[:200]


def _file_snapshot(workspace: Path, *, max_files: int) -> dict[str, tuple[int, int]]:
    if not workspace.exists():
        return {}
    snapshot: dict[str, tuple[int, int]] = {}
    for path in sorted(item for item in workspace.rglob("*") if item.is_file()):
        try:
            stat = path.stat()
            snapshot[str(path.resolve().relative_to(workspace))] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            continue
        if len(snapshot) >= max_files:
            break
    return snapshot


def _summary(returncode: int, stdout: str, stderr: str, created: list[str], installable: frozenset[str] = frozenset()) -> str:
    if returncode == 0:
        prefix = f"Python completed successfully and created {len(created)} file(s)."
        text = stdout.strip()
        return f"{prefix} {text[:500]}" if text else prefix
    text, _, values = (stderr or stdout).strip().partition(f"\n{VALUES_HEADING}")
    text = text.strip()
    # The last line of a traceback says why. It comes first here, because the start of an error is what every short form of it keeps.
    why = f": {text.splitlines()[-1].strip()[:200]}" if "Traceback" in text else "."
    if values:  # they say where it stopped and why better than the frames do
        return f"Python failed with exit code {returncode}{why}\n{VALUES_HEADING}{values.rstrip()[:700]}\n[That is how the real data is built: write the program for it.]"
    return f"Python failed with exit code {returncode}{why}" + (f" {_failure_text(text, installable)}" if text else "")


#: What the start-up hook of a program prints above the shape of what it held (program_start/sitecustomize.py).
VALUES_HEADING = "What it held where it stopped"
_MISSING_MODULE = re.compile(r"ModuleNotFoundError: No module named '([\w.]+)'|Missing optional dependency '([\w.-]+)'")
_FAILURE_TEXT_CHARS = 500
#: A module's import name where the package that provides it is named differently.
_PACKAGE_FOR_MODULE = {"docx": "python-docx", "pptx": "python-pptx"}


def _normalized_package(name: str) -> str:
    return name.lower().replace("_", "-")


def _failure_text(text: str, installable: frozenset[str] = frozenset()) -> str:
    """What a failed script said, ending with the line that says why.

    A Python traceback puts the cause last. Cutting a long one to its first 500 characters kept the frames and lost the
    line (a missing package) the model needed, and it tried the same import again. A missing package also gets the way
    round it, since the model cannot see which packages exist here: install it when `dependencies.install` may (the
    package is on its allowlist), otherwise do without it.
    """
    shown = text if len(text) <= _FAILURE_TEXT_CHARS else "..." + text[-(_FAILURE_TEXT_CHARS - 3):]
    missing = _MISSING_MODULE.search(text)
    if missing:
        module = (missing.group(1) or missing.group(2)).split(".")[0]
        package = _PACKAGE_FOR_MODULE.get(module, module)
        if _normalized_package(package) in installable:
            shown += (
                f" [The package {package!r} is not installed here, but this assistant can install it: call dependencies.install "
                f"with operation install and packages [{package!r}] (the user is asked first), then add the directory it reports to "
                "sys.path at the top of the script and run it again.]"
            )
        else:
            shown += (
                f" [The package {module!r} is not installed here. Use the standard library. For text in "
                "a Word, Excel or PowerPoint file call document.manage extract_text, then calculate from that text.]"
            )
    elif _is_about_the_data(text.splitlines()[-1] if text else ""):
        shown += (
            " [The data does not have the shape this program expects. Do not guess again: first run a program that only prints the data, its type and its first 500 "
            "characters, then write the program for what is there.]"
        )
    return shown


def _is_about_the_data(why: str) -> bool:
    return why.startswith(("KeyError", "IndexError")) or "indices must be" in why or ("object has no attribute" in why and "module" not in why)


# Bounds for the file-content previews added to created/modified files below.
# Existed to close a real gap (docs/archive/HISTORY.md Part 3 W1): the Auditor grounds
# its "did this actually satisfy the objective" check in terminal_output text,
# but that used to list only file NAMES plus stdout - a script that computed
# the wrong number and wrote it to result.json passed every check because
# nothing downstream ever looked inside the file. Kept deliberately small:
# the Auditor's own raw_output budget is 6000 chars total
# (orchestration/auditor.py), and this is meant to give it enough to check an
# answer against the objective, not to replace filesystem.manage.read_file
# for a task that actually needs the full file.
_FILE_PREVIEW_MAX_FILES = 3
_FILE_PREVIEW_MAX_CHARS_PER_FILE = 600


def _file_content_previews(workspace: Path, names: list[str]) -> list[tuple[str, str]]:
    """Best-effort small text previews of the given files, workspace-relative.

    Silently skips anything that isn't decodable as UTF-8 text (binaries,
    images) or that no longer exists - this is a preview for grounding an
    answer, not a guarantee, so a skip here should never fail the tool call.
    """
    previews: list[tuple[str, str]] = []
    for name in names[:_FILE_PREVIEW_MAX_FILES]:
        path = workspace / name
        try:
            raw = path.read_bytes()[: _FILE_PREVIEW_MAX_CHARS_PER_FILE * 4]
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text = text.strip()
        if not text:
            continue
        if len(text) > _FILE_PREVIEW_MAX_CHARS_PER_FILE:
            text = text[:_FILE_PREVIEW_MAX_CHARS_PER_FILE] + "…"
        previews.append((name, text))
    return previews


#: The model is shown about a thousand characters of a step (orchestration/operator.py): the end of what a command printed, where the
#: error is, and a file a part at a time.
_TAIL_SHOWN = 600
_PAGE_CHARS = 1_500


def _page_of(target: Path, name: str, first: int) -> tuple[str, str]:
    """Whole lines of a file from line `first` on, as much as is shown at once, and a heading that says which lines they are."""
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    if not lines:
        return "", f"{name} is empty."
    start = min(first, len(lines)) - 1
    page, end = "", start
    while end < len(lines) and (end == start or len(page) + len(lines[end]) <= _PAGE_CHARS):
        page += lines[end][:_PAGE_CHARS]
        end += 1
    more = "" if end >= len(lines) else f" (from_line {end + 1} shows more)"
    return page, f"{name}, lines {start + 1}-{end} of {len(lines)}{more}:\n{page}"


def _shows_nothing(operation: str, output: dict[str, Any]) -> bool:
    """A run that ended well, said nothing and left nothing. "Return code: 0" was read as proof that the program works (live 12/22: its main part never ran)."""
    ran = operation in {"run_python", "generate_and_run", "run_script"} and output.get("returncode") == 0
    own = {Path(str(output.get("script_path") or "script.py")).name, "script.py"}
    made = [path for key in ("files_created", "files_modified") for path in output.get(key) or [] if Path(str(path)).name not in own and "__pycache__" not in str(path)]
    return ran and not made and not str(output.get("stdout") or "").strip() and not str(output.get("stderr") or "").strip()


def _terminal_output(operation: str, output: dict[str, Any]) -> dict[str, Any]:
    # What it gave comes first and where it ran last: the short form of a step keeps the start.
    lines = [f"Code interpreter operation completed: {operation}"]
    if operation in BUILD_OPERATIONS:
        # What was done, in words: the name of a started program, needed to ask about it or stop it, is only here.
        lines.append(str(output.get("summary") or ""))
        output = {**output, "stdout": ""}
    if output.get("stdout"):
        lines.append("Stdout:")
        lines.append(str(output["stdout"])[:2000])
    if output.get("stderr"):
        lines.append("Stderr:")
        lines.append(str(output["stderr"])[:2000])
    if _shows_nothing(operation, output):
        lines.append("It printed nothing and made no file, so this run does not show that anything works.")
    if output.get("files_created"):
        lines.append("Created files:")
        lines.extend(f"- {path}" for path in output["files_created"])
    if output.get("files_modified"):
        lines.append("Modified files:")
        lines.extend(f"- {path}" for path in output["files_modified"])
    if output.get("files_deleted"):
        lines.append("Deleted files:")
        lines.extend(f"- {path}" for path in output["files_deleted"])
    for preview in output.get("file_previews") or []:
        lines.append(f"Content of {preview['path']}:")
        lines.append(str(preview["content"]))
    lines.append(f"Return code: {output.get('returncode')}")
    lines.append(f"Workspace: {output.get('workspace_dir')}")
    if output.get("backend"):
        sandbox = "sandboxed" if output.get("sandboxed") else "not sandboxed"
        lines.append(f"Backend: {output.get('backend')} ({sandbox})")
    if output.get("script_path"):
        lines.append(f"Script: {output['script_path']}")
    return {
        "instance_id": "local-worker",
        "terminal_id": "code-interpreter",
        "content": "\n".join(line for line in lines if line is not None),
        "is_final": True,
        "exit_code": output.get("returncode") or 0,
        "source": "code_interpreter",
    }


def _verify_code_interpreter(request: ToolCallRequest, result: ToolCallResult) -> ToolVerification | None:
    """Re-reads the workspace after a SUCCEEDED run to confirm every file
    the adapter's own before/after snapshot diff claimed as created or
    modified now actually exists, and every file it claimed deleted does
    not (docs/ROADMAP.md "Finish the Proof"). files_created/files_modified/
    files_deleted are workspace-relative names computed by _file_snapshot's
    own diff, not user input, and workspace_dir is the adapter's own
    resolved absolute path - both already trustworthy by the time a
    SUCCEEDED result carries them.

    Operations that never touch files (inspect_state, health) report empty
    lists, so this returns None for those - nothing was claimed, so there
    is nothing to re-check, the same "no verification possible" as a dry
    run in filesystem_manage's verifier.
    """
    workspace_dir = result.output.get("workspace_dir")
    if not isinstance(workspace_dir, str) or not workspace_dir:
        return None
    workspace = Path(workspace_dir)
    checked = 0
    missing: list[str] = []
    for name in result.output.get("files_created") or []:
        if not isinstance(name, str) or not name:
            continue
        checked += 1
        if not (workspace / name).exists():
            missing.append(f"created file not found: {name}")
    for name in result.output.get("files_modified") or []:
        if not isinstance(name, str) or not name:
            continue
        checked += 1
        if not (workspace / name).exists():
            missing.append(f"modified file not found: {name}")
    for name in result.output.get("files_deleted") or []:
        if not isinstance(name, str) or not name:
            continue
        checked += 1
        if (workspace / name).exists():
            missing.append(f"deleted file still present: {name}")
    if checked == 0:
        return None
    return ToolVerification(checked=checked, verified=checked - len(missing), missing=missing)


def register(deps: RegistryDeps, definitions: Definitions, adapters: Adapters) -> None:
    settings = deps.settings
    enabled = capability_enabled(settings, Capability.TERMINAL_RUN) and settings.adapters.code_interpreter.enabled
    build = BUILD_OPERATIONS if settings.adapters.code_interpreter.allow_commands else ()
    ask_first = settings.adapters.code_interpreter.require_approval_for_untrusted_run_python
    definitions.append(
        ToolDefinition(
            name="code.interpreter",
            group="code",
            provides=('script', 'python', 'calculate', 'compute', 'count', 'sum', 'total', 'average', 'parse', 'csv', 'json', 'data', 'convert', 'analyze', 'chart', 'generate', 'run', 'program',),
            capability=Capability.TERMINAL_RUN,
            enabled=enabled,
            description=(
                "generate and run bounded Python scripts through configured local/container backends under "
                f"{settings.adapters.code_interpreter.workspace_root}"
            )
            + (
                ". To build or change a program there: write_file and edit_file its files, run_command to build or test it, "
                "start_program for one that keeps running (a web server), program_output to read what it prints, stop_program"
                if build else ""
            ),
            operations=(
                "run_python",
                "generate_and_run",
                "solve_once",
                "inspect_state",
                "build_temp_helper",
                "repair_script",
                "health",
                *build,
            ),
            operation_schemas={
                "run_python": CodeInterpreterRunPythonInput,
                "generate_and_run": CodeInterpreterGenerateAndRunInput,
                "solve_once": CodeInterpreterSolveOnceInput,
                "inspect_state": CodeInterpreterInspectStateInput,
                "build_temp_helper": CodeInterpreterBuildTempHelperInput,
                "repair_script": CodeInterpreterRepairScriptInput,
                "health": CodeInterpreterHealthInput,
                **{name: _BUILD_SCHEMAS[name] for name in build},
            },
            operation_output_schemas={
                "run_python": CodeInterpreterOutput,
                "generate_and_run": CodeInterpreterOutput,
                "solve_once": CodeInterpreterOutput,
                "inspect_state": CodeInterpreterOutput,
                "build_temp_helper": CodeInterpreterOutput,
                "repair_script": CodeInterpreterOutput,
                "health": CodeInterpreterOutput,
                **{name: CodeInterpreterOutput for name in build},
            },
            default_operation="run_python",
            risk_resolver=lambda value: (
                RiskLevel.CRITICAL
                if settings.adapters.code_interpreter.allow_file_deletion
                and (script_deletes_files(str(value.get("code") or "")) or command_deletes_files(str(value.get("command") or "")))
                else _CODE_OPERATION_RISKS.get(str(value.get("operation") or "run_python"), RiskLevel.HIGH)
            ),
            operation_risks={
                "inspect_state": RiskLevel.LOW,
                "health": RiskLevel.LOW,
                "run_python": RiskLevel.HIGH,
                "generate_and_run": RiskLevel.HIGH,
                "solve_once": RiskLevel.HIGH,
                "build_temp_helper": RiskLevel.HIGH,
                "repair_script": RiskLevel.HIGH,
                **{name: _BUILD_RISKS[name] for name in build},
            },
            # Execution may fall back to a local unsandboxed process. This
            # gate is runtime-owned and cannot be bypassed by Full Access or
            # by setting input.approved in model output.
            # A person who runs this on their own computer with a local model can switch the prompt off with
            # adapters.code_interpreter.require_approval_for_untrusted_run_python: false; the default keeps it.
            approval_required_operations=(
                (
                    "run_python",
                    "generate_and_run",
                    "solve_once",
                    "build_temp_helper",
                    "repair_script",
                    *(name for name in ("run_command", "start_program") if name in build),
                )
                if ask_first
                else ()
            ),
            approval_reasons={
                "run_python": "runs the given Python code, possibly unsandboxed if Docker is unavailable",
                "generate_and_run": "generates Python code from your objective, then runs it - possibly unsandboxed if Docker is unavailable - review what it wrote before approving",
                "solve_once": "generates and runs Python code to answer a one-off computation",
                "build_temp_helper": "generates and runs a helper Python script",
                "repair_script": "generates and runs a modified version of a previously failing script",
                **({"run_command": "runs this command on your computer, with your rights",
                    "start_program": "starts this program on your computer and leaves it running"} if build else {}),
            },
            verify=_verify_code_interpreter,
            examples=(
                # The model imitates these: with only generate_and_run shown, a 9B never wrote a file or started a program.
                *(({"operation": "write_file", "path": "index.html", "content": "<!doctype html><title>Notes</title><h1>Notes</h1>"},
                   {"operation": "start_program", "command": "python -m http.server 8000 --bind 127.0.0.1"}) if build else ()),
                {"operation": "generate_and_run",
                 "objective": "compute the 20th Fibonacci number and print it"},
                {"operation": "generate_and_run",
                 "objective": "write a Python script using openpyxl that creates sales_data.xlsx with sample sales rows"},
            ),
        )
    )
    if settings.adapters.code_interpreter.enabled:
        dependencies = settings.adapters.dependencies
        installer_on = dependencies.enabled and capability_enabled(settings, Capability.DEPENDENCIES_INSTALL)
        adapters["code.interpreter"] = CodeInterpreterAdapter(
            settings.adapters.code_interpreter,
            provider=deps.provider,  # type: ignore[arg-type]
            artifacts=deps.artifact_repository,
            installable=frozenset(_normalized_package(name) for name in dependencies.allowed_packages) if installer_on else frozenset(),
            may_push=capability_enabled(settings, Capability.GITHUB_PUSH),
        )
