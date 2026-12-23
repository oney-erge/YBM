from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import webbrowser
from typing import Any

from agent_control.config import WorkspaceAdapterConfig
from agent_control.schemas import Capability, ToolCallRequest, ToolCallResult, ToolResultStatus, ToolVerification
from agent_control.tools.contracts import (
    WorkspaceLaunchStaticInput,
    WorkspaceLaunchStaticOutput,
    WorkspaceMaterializeStaticAppInput,
    WorkspaceMaterializeStaticAppOutput,
    WorkspacePrepareInput,
    WorkspacePrepareOutput,
    WorkspaceWriteFilesInput,
    WorkspaceWriteFilesOutput,
)
from agent_control.tools.page_check import describe, fetch_page, inspect_html, unmet_items
from agent_control.tools.path_utils import safe_path_segment
from agent_control.tools.spec import Adapters, Definitions, RegistryDeps, ToolDefinition, capability_enabled, failed_result


class LocalWorkspaceAdapter:
    """General local workspace tool for task files, generated code, and previews."""

    def __init__(self, config: WorkspaceAdapterConfig) -> None:
        self.config = config

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        if not self.config.enabled:
            return failed_result(request, "workspace adapter is disabled")

        operation = str(request.input.get("operation") or "prepare")
        try:
            if operation == "prepare":
                output = self._prepare(request)
            elif operation == "write_files":
                output = self._write_files(request)
            elif operation == "materialize_static_app":
                output = self._materialize_static_app(request)
            elif operation == "launch_static":
                output = self._launch_static(request)
            else:
                return failed_result(request, f"unsupported workspace operation: {operation}")
        except Exception as exc:
            return failed_result(request, f"workspace operation failed: {exc}")

        output["operation"] = operation
        output["terminal_output"] = [_terminal_output(operation, output)]
        return ToolCallResult(request_id=request.id, status=ToolResultStatus.SUCCEEDED, output=output)

    def _prepare(self, request: ToolCallRequest) -> dict[str, Any]:
        workspace_dir = workspace_dir_for_task(self.config.root_dir, request.task_id)
        requested_workspace = str(request.input.get("workspace_path") or "").strip()
        if requested_workspace and Path(requested_workspace).expanduser().resolve() != workspace_dir:
            raise ValueError(
                "workspace_path does not match this task's managed workspace; "
                f"expected {workspace_dir}"
            )
        workspace_dir.mkdir(parents=True, exist_ok=True)
        objective = str(request.input.get("objective") or "").strip()
        task_file = workspace_dir / "TASK.md"
        if not task_file.exists() or bool(request.input.get("refresh_task_file", True)):
            task_file.write_text(_task_markdown(request.task_id, objective), encoding="utf-8")
        return {
            "workspace_dir": str(workspace_dir),
            "files": [str(task_file)],
        }

    def _write_files(self, request: ToolCallRequest) -> dict[str, Any]:
        prepared = self._prepare(request)
        workspace_dir = Path(prepared["workspace_dir"])
        files = []
        for item in request.input.get("files") or []:
            if not isinstance(item, dict):
                continue
            relative_path = str(item.get("path") or "").strip()
            content = str(item.get("content") or "")
            if not relative_path:
                continue
            target = _safe_child_path(workspace_dir, _inside_workspace(workspace_dir, relative_path))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            files.append(str(target))
        return {
            "workspace_dir": str(workspace_dir),
            "files": [*prepared.get("files", []), *files],
            "changed_paths": files,
        }

    def _launch_static(self, request: ToolCallRequest) -> dict[str, Any]:
        prepared = self._prepare(request)
        workspace_dir = Path(prepared["workspace_dir"])
        objective = str(request.input.get("objective") or request.input.get("prompt") or "").strip()
        if not (workspace_dir / "index.html").exists():
            elsewhere = _pages_not_served(workspace_dir)
            raise ValueError(
                "there is no index.html in the top folder of the workspace, and that is the page the server shows"
                + (f" (there is a page at {elsewhere[0]}). Write it again with the path index.html and no folder in it" if elsewhere else ". Write it first with write_files")
            )
        port = _free_port(self.config.web_host, int(request.input.get("web_port_start") or self.config.web_port_start))
        url = f"http://{self.config.web_host}:{port}/"
        process = _start_static_server(workspace_dir, self.config.web_host, port)
        # Read the page back: the model's own report of what it built is the weakest evidence there is.
        html = fetch_page(url, timeout=20.0)
        if html is None:
            process.kill()
            raise ValueError(f"the page was started at {url} but did not answer within 20 seconds, so it was stopped again")
        if bool(request.input.get("open_browser", self.config.open_browser)):
            webbrowser.open(url)
        page = inspect_html(html)
        launched = {
            "workspace_dir": str(workspace_dir),
            "url": url,
            "server_pid": process.pid,
            "files": sorted(set([*prepared.get("files", []), *_workspace_preview_files(workspace_dir)])),
            "changed_paths": [],
            "page_controls": page.as_dict(),
            "page_check": describe(page, unmet_items(objective, page)),
        }
        if missing := _missing_assets(workspace_dir, html):
            launched["page_check"] += f" The page asks for {', '.join(missing)}, and there is no such file: write it, or take it out of the page."
        return launched

    def _materialize_static_app(self, request: ToolCallRequest) -> dict[str, Any]:
        prepared = self._prepare(request)
        workspace_dir = Path(prepared["workspace_dir"])
        overwrite = bool(request.input.get("overwrite", False))
        require_index = bool(request.input.get("require_index", False))
        source_text = str(request.input.get("source_text") or request.input.get("assistant_output") or "").strip()

        parsed_files = _extract_files_from_text(source_text)
        existing_index = workspace_dir / "index.html"
        if existing_index.exists() and not overwrite:
            return {
                "workspace_dir": str(workspace_dir),
                "files": sorted(set([*prepared.get("files", []), str(existing_index)])),
                "changed_paths": [],
                "materialized_from": "existing_files",
            }

        if not parsed_files:
            raise ValueError("assistant output did not include materializable static app files")
        if require_index and not _has_index_html(parsed_files):
            raise ValueError("assistant output did not include an index.html file")
        files = []
        for relative_path, content in parsed_files.items():
            target = _safe_child_path(workspace_dir, relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or overwrite:
                target.write_text(content, encoding="utf-8")
            files.append(str(target))
        return {
            "workspace_dir": str(workspace_dir),
            "files": sorted(set([*prepared.get("files", []), *files])),
            "changed_paths": sorted(set(files)),
            "materialized_from": "assistant_output",
        }


def workspace_dir_for_task(root_dir: str, task_id: str) -> Path:
    root = Path(root_dir).expanduser().resolve()
    workspace = (root / safe_path_segment(task_id, fallback="task")).resolve()
    if root != workspace and root not in workspace.parents:
        raise ValueError("workspace path escaped configured root")
    return workspace


def _safe_child_path(workspace_dir: Path, relative_path: str) -> Path:
    # Accept either a relative path or an absolute path that points INTO the
    # workspace. The LLM often gives us an absolute path after substituting
    # {{workspace_dir}} into a `path` field - that path is safe as long as it
    # actually resolves under the workspace, even if it was passed as absolute.
    raw = Path(relative_path)
    if raw.is_absolute():
        target = raw.resolve()
    else:
        target = (workspace_dir / raw).resolve()
    if workspace_dir != target and workspace_dir not in target.parents:
        raise ValueError(f"file path escaped workspace: {relative_path}")
    return target


def _extract_files_from_text(source_text: str) -> dict[str, str]:
    files: dict[str, str] = {}
    if not source_text:
        return files

    fence_pattern = re.compile(
        r"```(?P<lang>[A-Za-z0-9_+.-]*)[ \t]*(?P<meta>[^\n`]*)\n(?P<code>.*?)```",
        re.DOTALL,
    )
    for match in fence_pattern.finditer(source_text):
        language = (match.group("lang") or "").strip().lower()
        metadata = match.group("meta") or ""
        code = match.group("code")
        filename = _filename_from_fence(metadata) or _filename_before_fence(source_text[: match.start()])
        if filename is None and language in {"html", "htm"}:
            filename = "index.html"
        elif filename is None and language == "css":
            filename = "styles.css"
        elif filename is None and language in {"js", "javascript"}:
            filename = "script.js"
        if not filename:
            continue
        safe = _safe_relative_file(filename)
        if safe:
            files[safe] = code.rstrip() + "\n"
    return files


def _filename_from_fence(metadata: str) -> str | None:
    match = re.search(r"(?:filename|file|path)\s*=\s*['\"]?([^'\"\s`]+)", metadata, re.IGNORECASE)
    if match:
        return match.group(1)
    stripped = metadata.strip()
    if _looks_like_filename(stripped):
        return stripped
    return None


def _filename_before_fence(prefix: str) -> str | None:
    for line in reversed(prefix.splitlines()[-4:]):
        cleaned = line.strip().strip("`*: ")
        cleaned = re.sub(r"^(?:file|filename|path)\s*[:=-]\s*", "", cleaned, flags=re.IGNORECASE)
        if _looks_like_filename(cleaned):
            return cleaned
    return None


def _looks_like_filename(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-/ ]+\.(?:html|css|js|mjs|json|md|txt)", value.strip()))


_WORKSPACE_PREFIX = re.compile(r"^(?:\.agent_control/workspaces/[^/]+/)+", re.IGNORECASE)


def _inside_workspace(workspace_dir: Path, value: str) -> str:
    """A page path as the workspace means it: relative to the workspace, without a workspace-style folder in front of it.

    The tool's description says workspaces live under ".agent_control/workspaces", so the local model wrote
    ".agent_control/workspaces/bill_calculator/index.html" for a file in its workspace. That became a folder inside the workspace, the
    server went on showing the placeholder page, and seven rewrites later the task was blocked.
    """
    text = value.replace("\\", "/").strip()
    try:
        candidate = Path(value)
        if candidate.is_absolute():
            text = candidate.resolve().relative_to(workspace_dir.resolve()).as_posix()
    except ValueError:
        return value
    return _WORKSPACE_PREFIX.sub("", text) or value


def _pages_not_served(workspace_dir: Path) -> list[str]:
    """HTML pages written somewhere below the workspace that the static server will not serve as the page."""
    found: list[str] = []
    for page in sorted(workspace_dir.rglob("*.html"))[:50]:
        relative = page.relative_to(workspace_dir).as_posix()
        if relative != "index.html" and "node_modules" not in page.parts:
            found.append(relative)
    return found


def _safe_relative_file(value: str) -> str | None:
    normalized = value.replace("\\", "/").strip().lstrip("/")
    if not normalized or ".." in Path(normalized).parts:
        return None
    return normalized


def _has_index_html(files: dict[str, str]) -> bool:
    return any(path.replace("\\", "/").lower().endswith("index.html") for path in files)


def _missing_assets(workspace_dir: Path, html: str) -> list[str]:
    """The scripts and style sheets a page asks for that are not there."""
    return sorted(reference for reference in _local_asset_references(html) if not (workspace_dir / reference).is_file())


def _local_asset_references(html: str) -> set[str]:
    references: set[str] = set()
    for match in re.finditer(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html, re.IGNORECASE):
        raw = match.group(1).strip()
        if not raw:
            continue
        lowered = raw.lower()
        if lowered.startswith(("http://", "https://", "data:", "mailto:", "javascript:", "#", "/")):
            continue
        path = raw.split("#", 1)[0].split("?", 1)[0].strip()
        if Path(path).suffix.lower() in {".css", ".js"}:
            safe = _safe_relative_file(path)
            if safe:
                references.add(safe)
    return references


def _workspace_preview_files(workspace_dir: Path) -> list[str]:
    extensions = {".html", ".css", ".js", ".mjs", ".json", ".md", ".txt", ".png", ".jpg", ".jpeg", ".webp", ".svg"}
    files = []
    for path in workspace_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in extensions:
            files.append(str(path))
    return files


def _task_markdown(task_id: str, objective: str) -> str:
    return f"""# Task Workspace

Task: `{task_id}`

Objective:

```text
{objective or "No objective provided."}
```

Generated at: {datetime.now().isoformat(timespec="seconds")}
"""


def _free_port(host: str, start: int) -> int:
    for port in range(start, min(start + 200, 65536)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex((host, port)) != 0:
                return port
    raise RuntimeError(f"no free port found from {start}")


#: What `python -m http.server` does, without its look-up of the computer's name before it listens: on a Mac that can take longer than half a minute.
_SERVER = """import http.server, socketserver, sys
class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True
Server((sys.argv[1], int(sys.argv[2])), http.server.SimpleHTTPRequestHandler).serve_forever()"""


def _start_static_server(workspace_dir: Path, host: str, port: int) -> subprocess.Popen:
    log = (workspace_dir / "server.log").open("ab")
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        return subprocess.Popen(
            [sys.executable, "-c", _SERVER, host, str(port)],
            cwd=str(workspace_dir),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    finally:
        log.close()


def _terminal_output(operation: str, output: dict[str, Any]) -> dict[str, Any]:
    lines = [f"Workspace operation completed: {operation}"]
    if output.get("url"):
        lines.append(f"URL: {output['url']}")
    if output.get("workspace_dir"):
        lines.append(f"Workspace: {output['workspace_dir']}")
    if output.get("server_pid"):
        lines.append(f"Server PID: {output['server_pid']}")
    if output.get("page_check"):
        lines.append(str(output["page_check"]))
    if output.get("files"):
        lines.append("Files:")
        lines.extend(f"- {path}" for path in output["files"])
    return {
        "instance_id": "local-worker",
        "terminal_id": "workspace",
        "content": "\n".join(lines),
        "command_id": None,
        "is_final": True,
        "exit_code": 0,
        "source": "local_workspace",
    }




def _verify_local_workspace(request: ToolCallRequest, result: ToolCallResult) -> ToolVerification | None:
    """Re-reads the workspace after a SUCCEEDED call to confirm every path
    it claimed to have written actually exists (docs/ROADMAP.md "Finish
    the Proof") - `files`/`changed_paths` are already absolute paths this
    adapter itself resolved, not user input.

    Prefers `changed_paths` (what this specific call wrote) when present;
    falls back to `files` (the workspace's full accumulated listing) for
    `prepare`, which has no `changed_paths` key, and for a call whose
    `changed_paths` came back empty (e.g. materialize_static_app finding an
    existing index.html and writing nothing new) - re-checking the full
    claimed listing is a strictly stronger check in that case, not a
    weaker one.
    """
    paths = result.output.get("changed_paths")
    if not isinstance(paths, list) or not paths:
        paths = result.output.get("files")
    if not isinstance(paths, list) or not paths:
        return None
    checked = 0
    missing: list[str] = []
    for item in paths:
        if not isinstance(item, str) or not item:
            continue
        checked += 1
        if not Path(item).exists():
            missing.append(f"file not found: {item}")
    if checked == 0:
        return None
    return ToolVerification(checked=checked, verified=checked - len(missing), missing=missing)


def register(deps: RegistryDeps, definitions: Definitions, adapters: Adapters) -> None:
    settings = deps.settings
    enabled = capability_enabled(settings, Capability.FILESYSTEM_WRITE) and settings.adapters.workspace.enabled
    definitions.append(
        ToolDefinition(
            name="workspace.manage",
            group="code",
            provides=('workspace', 'project', 'folder', 'preview', 'scaffold', 'sandbox',),
            capability=Capability.FILESYSTEM_WRITE,
            enabled=enabled,
            description=f"manage task workspaces under {settings.adapters.workspace.root_dir}",
            operations=("prepare", "write_files", "materialize_static_app", "launch_static"),
            operation_schemas={
                "prepare": WorkspacePrepareInput,
                "write_files": WorkspaceWriteFilesInput,
                "materialize_static_app": WorkspaceMaterializeStaticAppInput,
                "launch_static": WorkspaceLaunchStaticInput,
            },
            operation_output_schemas={
                "prepare": WorkspacePrepareOutput,
                "write_files": WorkspaceWriteFilesOutput,
                "materialize_static_app": WorkspaceMaterializeStaticAppOutput,
                "launch_static": WorkspaceLaunchStaticOutput,
            },
            default_operation="prepare",
            verify=_verify_local_workspace,
        )
    )
    if settings.adapters.workspace.enabled:
        adapters["workspace.manage"] = LocalWorkspaceAdapter(settings.adapters.workspace)
