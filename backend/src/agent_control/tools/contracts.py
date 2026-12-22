from __future__ import annotations

import re
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ToolInputModel(BaseModel):
    model_config = ConfigDict(
        extra="allow",
        str_strip_whitespace=True,
        validate_assignment=True,
    )

    #: For a model that several operations share: what each operation needs and what else it takes, as two lists of field names; "path|artifact_id" is one of them.
    #: The Operator's reply is held to it while it is written (tools/call_schema.py), and a call without what it needs is refused here.
    OPERATIONS: ClassVar[dict[str, tuple[str, str]]] = {}
    #: Fields that are set by YBM or by a setting, never by the model: its reply cannot hold them.
    NOT_THE_MODELS: ClassVar[frozenset[str]] = frozenset()

    scope_target: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _has_what_its_operation_needs(self) -> "ToolInputModel":
        operation = str(getattr(self, "operation", ""))
        missing = [
            " or ".join(f"'{name}'" for name in need.split("|"))
            for need in self.OPERATIONS.get(operation, ("", ""))[0].split() if not any(_is_given(getattr(self, name)) for name in need.split("|"))
        ]
        if missing:
            raise ValueError(f"operation={operation} requires " + ", and ".join(missing))
        return self


def _is_given(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return any(_is_given(item) for item in value) if isinstance(value, list) else value is not None


class ToolOutputModel(BaseModel):
    model_config = ConfigDict(
        extra="allow",
        str_strip_whitespace=True,
        validate_assignment=True,
    )

    operation: str | None = None
    terminal_output: list[dict[str, Any]] = Field(default_factory=list)


class WorkspaceFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    path: str = Field(min_length=1)
    content: str = ""


class WorkspacePrepareInput(ToolInputModel):
    operation: Literal["prepare"] = "prepare"
    objective: str | None = None
    refresh_task_file: bool = True


class WorkspaceWriteFilesInput(ToolInputModel):
    operation: Literal["write_files"] = "write_files"
    objective: str | None = None
    files: list[WorkspaceFileInput] = Field(min_length=1)


class WorkspaceMaterializeStaticAppInput(ToolInputModel):
    operation: Literal["materialize_static_app"] = "materialize_static_app"
    objective: str | None = None
    prompt: str | None = None
    source_text: str | None = None
    assistant_output: str | None = None
    allow_fallback_template: bool = True
    require_index: bool = False
    overwrite: bool = False


class WorkspaceLaunchStaticInput(ToolInputModel):
    operation: Literal["launch_static"] = "launch_static"
    objective: str | None = None
    prompt: str | None = None
    web_port_start: int | None = Field(default=None, ge=1, le=65535)
    open_browser: bool | None = None
    ensure_index: bool = True


class WorkspaceWebAppPreviewInput(ToolInputModel):
    operation: Literal["web_app_preview"] = "web_app_preview"
    objective: str | None = None
    prompt: str | None = None
    web_port_start: int | None = Field(default=None, ge=1, le=65535)
    open_browser: bool | None = None


class AdapterFactoryAssessInput(ToolInputModel):
    operation: Literal["assess"] = "assess"
    objective: str | None = None
    prompt: str | None = None
    adapter_name: str | None = None


class AdapterFactoryScaffoldInput(ToolInputModel):
    operation: Literal["scaffold"] = "scaffold"
    objective: str | None = None
    prompt: str | None = None
    adapter_name: str | None = None
    name: str | None = None
    description: str | None = None
    tool_name: str | None = None
    capability: str | None = None
    operations: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    api_endpoint: str | None = None
    auto_load: bool = False


class AdapterFactorySandboxExecuteInput(ToolInputModel):
    operation: Literal["sandbox_execute_once"] = "sandbox_execute_once"
    adapter_dir: str | None = None
    adapter_id: str | None = None
    objective: str | None = None
    code: str | None = None
    dry_run: bool = True


class AdapterFactoryTestConnectorInput(ToolInputModel):
    operation: Literal["test_connector"] = "test_connector"
    adapter_dir: str = Field(min_length=1)


class AdapterFactoryPromoteInput(ToolInputModel):
    operation: Literal["promote_after_approval"] = "promote_after_approval"
    adapter_dir: str = Field(min_length=1)
    approved: bool = False


class VSCodeCopilotTerminalInput(ToolInputModel):
    prompt: str | None = None
    command: str | None = None
    terminal_id: str = "agent-control-copilot"
    instance_id: str | None = None
    cwd: str | None = None
    capture_output: bool = True
    allow_local_fallback: bool = True

    @model_validator(mode="after")
    def prompt_or_command_required(self) -> "VSCodeCopilotTerminalInput":
        if not (self.prompt or self.command):
            raise ValueError("prompt or command is required")
        return self


class VSCodeTerminalCommandInput(ToolInputModel):
    command: str = Field(min_length=1)
    terminal_id: str = "agent-control"
    instance_id: str | None = None
    cwd: str | None = None
    capture_output: bool = True


class CodingAssistantInput(ToolInputModel):
    prompt: str = Field(min_length=1)


class TTSSynthesizeInput(ToolInputModel):
    operation: Literal["synthesize"] = "synthesize"
    text: str = Field(min_length=1)
    voice: str | None = None
    output_name: str | None = None


class ArtifactDeliverInput(ToolInputModel):
    OPERATIONS = {
        "send_file": ("path|artifact_id", "caption"), "send_latest": ("", "artifact_type caption"), "send_screenshot": ("", "caption"), "list_artifacts": ("", ""),
    }
    operation: Literal["send_file", "send_latest", "send_screenshot", "list_artifacts"] = "send_latest"
    artifact_id: str | None = None
    path: str | None = None
    artifact_type: str | None = None
    caption: str | None = None
    # The chat is the one the request came from.
    NOT_THE_MODELS = frozenset({"chat_id", "mime_type"})
    chat_id: str | None = None
    mime_type: str | None = None


class DocumentManageInput(ToolInputModel):
    OPERATIONS = {
        **dict.fromkeys(("inspect_document", "extract_text", "summarize_pdf"), ("path|artifact_id", "")),
        "compare_documents": ("source_paths criteria", "output_name"),
        "create_presentation": ("title|content|instructions", "output_name"),
        "update_presentation": ("path|artifact_id", "instructions title output_name"),
        "create_document": ("title|content|lines|instructions", "output_name"),
        "create_spreadsheet": ("rows", "title total_row output_name"),
        "ask_each": ("source_paths question columns", "output_name sort_by descending linked_pages link_contains"),
    }
    operation: Literal[
        "inspect_document", "extract_text", "summarize_pdf", "compare_documents", "create_presentation", "update_presentation",
        "create_document", "create_spreadsheet", "ask_each",
    ] = "inspect_document"
    path: str | None = None
    artifact_id: str | None = None
    source_paths: list[str] = Field(default_factory=list, max_length=12)
    criteria: list[str] = Field(default_factory=list, max_length=30)
    title: str | None = None
    content: str | None = None
    instructions: str | None = None
    output_name: str | None = None
    # create_spreadsheet: the rows, each a list of cells (the first row is the header), and whether to add a "Total" row that sums the number columns.
    rows: list[list[str | int | float | None]] | None = Field(default=None, max_length=2000)
    total_row: bool = False
    # ask_each: what to find in every file of the folder (or every web page) in source_paths, the columns of the table, and the order of its rows. For a web page,
    # `linked_pages` reads the pages it links to instead of the page itself, and `link_contains` says which of them.
    question: str | None = Field(default=None, max_length=1200)
    columns: list[str] = Field(default_factory=list, max_length=8)
    sort_by: str | None = None
    descending: bool = False
    linked_pages: bool = False
    link_contains: str | None = None
    # create_document: the text as a list of lines, when it is easier than one string with newlines (a model often writes it that way).
    lines: list[str] | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _two_documents_and_short_criteria(self) -> "DocumentManageInput":
        if self.operation == "compare_documents":
            if len(self.source_paths) < 2:
                raise ValueError("compare_documents requires at least two source_paths")
            if any(not item.strip() or len(item) > 300 for item in self.criteria):
                raise ValueError("compare_documents requires at least one comparison criterion")
        return self


class CodingAgentInput(ToolInputModel):
    OPERATIONS = {
        **dict.fromkeys(("start", "plan", "run_step", "run_goal", "resume"), ("provider prompt|objective", "workspace_dir session_id step_index")),
        **dict.fromkeys(("status", "limits", "stop", "get_latest_output"), ("", "provider session_id")),
    }
    operation: Literal[
        "start", "plan", "run_step", "run_goal", "status", "limits", "resume", "stop", "get_latest_output"
    ] = "run_goal"
    # Provider is required to start a run; status/stop/get_latest_output can
    # omit it and resolve the latest session.
    provider: Literal["codex", "github_copilot", "claude_code"] | None = None
    prompt: str | None = None
    objective: str | None = None
    workspace_dir: str | None = None
    session_id: str | None = None
    step_index: int | None = Field(default=None, ge=0)


SCHEDULE_ID_OPERATIONS = frozenset({"pause", "resume", "delete", "run_now"})


class ScheduleManageInput(ToolInputModel):
    OPERATIONS = {
        "create": ("objective", "cadence timezone source_chat_id metadata"), "list": ("", ""), **dict.fromkeys(("pause", "resume", "delete", "run_now"), ("schedule_id", "")),
    }
    operation: Literal["create", "list", "pause", "resume", "delete", "run_now"] = "create"
    schedule_id: str | None = None
    objective: str | None = None
    cadence: str | None = None
    timezone: str | None = None
    source_chat_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeBaseInput(ToolInputModel):
    OPERATIONS = {"list_sources": ("", ""), "search": ("query", "")}
    operation: Literal["list_sources", "search"] = "search"
    query: str | None = None


class PersonaInput(ToolInputModel):
    OPERATIONS = {"get": ("", ""), "update": ("content", "")}
    operation: Literal["get", "update"] = "get"
    # Required for operation=update - the complete new persona content,
    # replacing what's there now (read it first via operation=get).
    content: str | None = None


class WebSearchInput(ToolInputModel):
    operation: Literal["search"] = "search"
    query: str = Field(min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=25)


class DependenciesInstallInput(ToolInputModel):
    OPERATIONS = {"install": ("packages", ""), "list_allowed": ("", "")}
    operation: Literal["install", "list_allowed"] = "install"
    # Plain `name` or `name==version` only. URLs, local paths and VCS refs are
    # rejected by the adapter - each is a way to fetch code the allowlist never
    # described.
    packages: list[str] = Field(default_factory=list)


class SkillsInput(ToolInputModel):
    OPERATIONS = {"list": ("", ""), "read": ("name", "")}
    operation: Literal["list", "read"] = "list"
    # Required for operation=read - which skill's full body to load. Optional
    # for operation=list, which never needs one (docs/archive/HISTORY.md Part 4 T1.3).
    name: str | None = None


class AbilitiesInput(ToolInputModel):
    OPERATIONS = {"search": ("query", "limit"), "describe": ("name", ""), "overview": ("", "")}
    operation: Literal["search", "describe", "overview"] = "search"
    # search: what is needed, in the user's words. describe: the exact name of one ability from an earlier search.
    query: str | None = None
    name: str | None = None
    limit: int = Field(default=6, ge=1, le=15)


class PlanManageInput(ToolInputModel):
    OPERATIONS = {
        "create": ("goal", "summary steps"), "show": ("", "plan_id"), "revise": ("instruction", "plan_id"),
        "add_step": ("title", "plan_id position detail owner choice_only needs depends_on ability due"),
        "update_step": ("position", "plan_id title detail owner choice_only needs depends_on ability due status"),
        "set_status": ("status", "plan_id"), "set_check_in": ("days", "plan_id"), "shift_dates": ("days", "plan_id"), "add_note": ("note", "plan_id"),
    }
    operation: Literal["create", "show", "revise", "add_step", "update_step", "set_status", "set_check_in", "shift_dates", "add_note"] = "show"
    # create: the goal; the steps are optional, and when omitted a planner drafts them. Each step: title, detail, owner (ybm, user or
    # access), needs (what the user must give or do first), depends_on (positions of earlier steps it waits for), ability.
    goal: str | None = None
    summary: str | None = None
    steps: list[dict[str, Any]] | None = None
    # show, add_step, update_step, set_status: which plan (default: the newest in this chat) and which step.
    plan_id: str | None = None
    position: int | None = Field(default=None, ge=1)
    title: str | None = None
    detail: str | None = None
    owner: Literal["ybm", "user", "access"] | None = None
    choice_only: bool | None = None
    needs: list[str] | None = None
    depends_on: list[int] | None = None
    ability: str | None = None
    # add_step, update_step: the day the step is due, YYYY-MM-DD. set_check_in: how many days between check-ins (0 stops them). shift_dates: how
    # many days to move every unfinished step (negative: earlier). add_note: one fact the user told you about the project.
    due: str | None = None
    days: int | None = None
    note: str | None = None
    # update_step: skipped or pending for an unstarted step. Completion belongs to the plan runner.
    status: Literal["skipped", "pending", "active", "paused", "cancelled"] | None = None
    # revise: what the user wants changed in the plan, in their own words. The planner rewrites the unstarted steps.
    instruction: str | None = None

    @model_validator(mode="after")
    def _a_plan_is_active_paused_or_cancelled(self) -> "PlanManageInput":
        if self.operation == "set_status" and self.status not in ("active", "paused", "cancelled"):
            raise ValueError("operation=set_status requires 'status' of active, paused or cancelled")
        return self


class MailManageInput(ToolInputModel):
    OPERATIONS = {"status": ("", ""), "list": ("", "limit unread_only"), "read": ("message_id", ""), "draft": ("to subject body", ""), "send": ("to subject body", "")}
    operation: Literal["status", "list", "read", "draft", "send"] = "status"
    # list: how many messages (at most 30) and whether only the unread ones.
    limit: int = Field(default=10, ge=1, le=30)
    unread_only: bool = True
    # read: the number a list gave.
    message_id: str | None = None
    # draft, send: one recipient, a subject and the text.
    to: str | None = None
    subject: str | None = None
    body: str | None = None


class MailManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    summary: str = Field(min_length=1)


class JobManageInput(ToolInputModel):
    OPERATIONS = {
        "start_research": ("goal", "max_pages"), "start_investigation": ("goal", ""), "start_survey": ("goal", ""),
        "start_watch": ("target|script", "name every_minutes goal"), **dict.fromkeys(("status", "pause", "resume", "stop"), ("", "job_id")),
    }
    operation: Literal["start_research", "start_investigation", "start_watch", "start_survey", "status", "pause", "resume", "stop"] = "status"
    # start_research: what to find out, as a full goal with everything the user said (the topic, the place, the budget), and how many pages
    # at most (the person's own number if they gave one).
    goal: str | None = None
    max_pages: int | None = Field(default=None, ge=5, le=1000)
    # start_watch: what to watch (a folder path or an http(s) address) and how often to look.
    target: str | None = None
    every_minutes: int | None = Field(default=None, ge=1, le=1440)
    # start_watch with a script: the Python the assistant wrote (read only: it prints one line for each thing it sees) and a plain name for it. The tool saves it, runs it once
    # as a test, and watches what it prints; `target` is then made from the name.
    script: str | None = Field(default=None, max_length=20_000)
    name: str | None = Field(default=None, max_length=60)
    # status, pause, resume, stop: which job (default: the newest of this chat that has not ended).
    job_id: str | None = None

    @model_validator(mode="after")
    def _a_script_has_a_name(self) -> "JobManageInput":
        if self.operation == "start_watch" and not (self.target or "").strip() and not (self.name or "").strip():
            raise ValueError("operation=start_watch requires 'target', or 'script' with a 'name'")
        return self


class JobManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    job_id: str | None = None
    jobs: list[dict[str, Any]] = Field(default_factory=list)


class ImageDescribeInput(ToolInputModel):
    operation: Literal["describe"] = "describe"
    path: str
    # What to look for ("what does the error say?", "is there a person in it?"). Omitted: describe the picture and quote its text.
    question: str | None = None


class AudioTranscribeInput(ToolInputModel):
    operation: Literal["transcribe"] = "transcribe"
    path: str


class TaskStatusInput(ToolInputModel):
    operation: Literal["status"] = "status"
    limit: int = Field(default=10, ge=1, le=50)


class BrowserOpenInput(ToolInputModel):
    operation: Literal["open"] = "open"
    url: str | None = None
    query: str | None = None
    objective: str | None = None
    new_tab: bool = True
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserSearchInput(ToolInputModel):
    operation: Literal["search"] = "search"
    query: str | None = None
    url: str | None = Field(default=None, description="a page to search on (its own search box); leave empty to search the web")
    objective: str | None = None
    open_first_result: bool = False
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="after")
    def _require_query_or_objective(self) -> "BrowserSearchInput":
        if not (self.query or self.objective):
            raise ValueError("browser.search requires 'query' or 'objective'")
        return self


class BrowserResearchInput(ToolInputModel):
    operation: Literal["research"] = "research"
    objective: str = Field(min_length=1)
    url: str | None = None
    query: str | None = None
    open_first_result: bool | None = None
    screenshot: bool = False
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserInspectTabsInput(ToolInputModel):
    operation: Literal["inspect_tabs"] = "inspect_tabs"
    include_text: bool = False
    max_tabs: int = Field(default=8, ge=1, le=30)


class BrowserScreenshotInput(ToolInputModel):
    operation: Literal["screenshot"] = "screenshot"
    url: str | None = None
    tab_id: str | None = None
    filename: str | None = None
    full_page: bool = True
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserNavigateInput(ToolInputModel):
    operation: Literal["navigate"] = "navigate"
    url: str = Field(min_length=1)
    tab_id: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserCloseTabInput(ToolInputModel):
    operation: Literal["close_tab"] = "close_tab"
    tab_id: str | None = None
    url_contains: str | None = None
    title_contains: str | None = None


_CSS_LIKE = re.compile(r"^[#.\[]|[>~+\[\]=:]|^[a-z]+[.#]")


class BrowserClickInput(ToolInputModel):
    operation: Literal["click"] = "click"
    selector: str | None = None
    text: str | None = None
    tab_id: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="before")
    @classmethod
    def _what_is_clicked(cls, data: Any) -> Any:
        """`target`, `element`, `button`, `link`, `label` or `name` is what to click: CSS when it looks like CSS, the visible words otherwise. Refused four times in a row live
        (hands suite 11/19, `target: "Continue"`) and the task ended blocked."""
        if isinstance(data, dict) and not (data.get("selector") or data.get("text")):
            for key in ("target", "element", "button", "link", "label", "name", "locator"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    rest = {k: v for k, v in data.items() if k != key}
                    return {**rest, ("selector" if _CSS_LIKE.search(value.strip()) and not value.strip().lower().startswith("text=") else "text"): value.strip()}
        return data

    @model_validator(mode="after")
    def _require_selector_or_text(self) -> "BrowserClickInput":
        if not (self.selector or self.text):
            raise ValueError("browser.click requires 'selector' (CSS) or 'text' (visible text to match)")
        return self


_FIELD_NAMES = ("field", "field_name", "form_field", "field_id", "field_label", "input_name", "name", "label", "input", "key", "selector")
_FIELD_VALUES = ("value", "field_value", "input_value", "form_value", "text", "content")
#: Other names for the whole `fields` object, and for "press this button when done" (live 11/19, hands suite: `field_values` and `submit_button` were refused five times).
_FIELDS_OBJECT_NAMES = ("field_values", "form_values", "form_data", "values")
_BUTTON_NAMES = ("submit_button", "submit_text", "button_text", "button", "submit_label")


def _words(value: Any) -> str:
    """A value a model wrote as a list ("lighthouse") or a word is the words the field is to hold."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _spelled_for_fill(data: dict[str, Any]) -> dict[str, Any]:
    """`field_values`/`form_data`/`values` as the `fields` object, and a named button to press as `submit` with that button's words as `submit_selector`."""
    out = dict(data)
    if not out.get("fields"):
        for key in _FIELDS_OBJECT_NAMES:
            if isinstance(out.get(key), dict) and out[key]:
                out["fields"] = {str(name): _words(value) for name, value in out[key].items()}
                break
    for key in _FIELDS_OBJECT_NAMES:
        if key in out and out.get("fields"):
            out.pop(key, None)
    if not out.get("submit_selector"):
        for key in _BUTTON_NAMES:
            if isinstance(out.get(key), str) and out[key].strip():
                out["submit_selector"] = out[key].strip()
                out["submit"] = True
                break
    for key in _BUTTON_NAMES:
        out.pop(key, None)
    return out


def _fields_from_dialect(data: Any) -> Any:
    """What a model writes for "fill this field": a `fields` object, a list of {name, value} pairs, or one field as `field_name` and `value` (or `field`, `name`, `label` and `text`).
    Every spelling is the same request. Live, 11/19 (hands suite): `fill_form_step` with `field_name` and `value` was refused four times in a row and the task was blocked."""
    if not isinstance(data, dict):
        return data
    data = _spelled_for_fill(data)
    fields = data.get("fields")
    if isinstance(fields, dict) and fields:
        data = {**data, "fields": {str(name): _words(value) for name, value in fields.items()}}  # a value written as a list is its words
        return data
    if isinstance(fields, list):
        pairs = {}
        for item in fields:
            if isinstance(item, dict):
                name = next((item[k] for k in _FIELD_NAMES if item.get(k) not in (None, "")), None)
                value = next((item[k] for k in _FIELD_VALUES if item.get(k) is not None), "")
                if name is not None:
                    pairs[str(name)] = str(value)
        if pairs:
            return {**data, "fields": pairs}
        return data
    if fields:
        return data
    name = next((data[k] for k in _FIELD_NAMES if k != "selector" and data.get(k) not in (None, "")), None)
    if name is None:
        return data
    value = next((data[k] for k in _FIELD_VALUES if data.get(k) is not None), "")
    rest = {key: val for key, val in data.items() if key not in {*_FIELD_NAMES, *_FIELD_VALUES} or key == "selector"}
    return {**rest, "fields": {str(name): str(value)}}


class BrowserFillFormInput(ToolInputModel):
    operation: Literal["fill_form"] = "fill_form"
    # fields is logically required for fill_form - encoding that here instead
    # of in the browser adapter's runtime check eliminates a class of replans.
    fields: dict[str, str] = Field(..., min_length=1)
    submit: bool = False
    submit_selector: str | None = None
    tab_id: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="before")
    @classmethod
    def _accept_field_dialects(cls, data: Any) -> Any:
        return _fields_from_dialect(data)


class BrowserSummarizePageInput(ToolInputModel):
    operation: Literal["summarize_page"] = "summarize_page"
    tab_id: str | None = None
    url: str | None = None
    url_contains: str | None = None
    title_contains: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserCheckPageUpdateInput(ToolInputModel):
    operation: Literal["check_page_update"] = "check_page_update"
    url: str | None = None
    objective: str | None = None
    previous_observation: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="after")
    def _require_target(self) -> "BrowserCheckPageUpdateInput":
        if not (self.url or self.objective):
            raise ValueError("browser.check_page_update requires 'url' or 'objective' to identify the page")
        return self


class BrowserResearchPagesInput(ToolInputModel):
    operation: Literal["research_pages"] = "research_pages"
    query: str | None = None
    objective: str | None = None
    page_limit: int = Field(default=10, ge=1, le=50)
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="after")
    def _require_query_or_objective(self) -> "BrowserResearchPagesInput":
        if not (self.query or self.objective):
            raise ValueError("browser.research_pages requires 'query' or 'objective'")
        return self


class BrowserExtractPageStateInput(ToolInputModel):
    operation: Literal["extract_page_state"] = "extract_page_state"
    tab_id: str | None = None
    url: str | None = None
    url_contains: str | None = None
    title_contains: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)


class BrowserFillFormStepInput(ToolInputModel):
    operation: Literal["fill_form_step"] = "fill_form_step"
    # Required, like fill_form's: a step with nothing to fill cannot succeed, and it used to fail inside the adapter
    # AFTER the person had approved it (a live run spent eleven approvals on empty steps).
    fields: dict[str, str] = Field(..., min_length=1)
    submit: bool = False
    submit_selector: str | None = None
    tab_id: str | None = None
    url_contains: str | None = None
    title_contains: str | None = None
    wait_seconds: float | None = Field(default=None, ge=0.0, le=30.0)

    @model_validator(mode="before")
    @classmethod
    def _one_field_as_a_pair(cls, data: Any) -> Any:
        """A model often fills one field per step as `field` and `value`, or `field_name` and `value`; that is a one-entry `fields`."""
        return _fields_from_dialect(data)


class ComputerObserveInput(ToolInputModel):
    operation: Literal["observe"] = "observe"
    objective: str | None = None
    include_screenshot: bool = True
    include_ui_tree: bool = True
    summarize: bool = True


class ComputerActInput(ToolInputModel):
    operation: Literal["act"] = "act"
    objective: str | None = None
    action: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _require_action(self) -> "ComputerActInput":
        if not self.action:
            raise ValueError("computer.use act requires an 'action' dict describing the UI action")
        return self


class ComputerRunGoalInput(ToolInputModel):
    operation: Literal["run_goal"] = "run_goal"
    objective: str = Field(min_length=1)
    max_steps: int | None = Field(default=None, ge=1, le=50)
    include_ui_tree: bool = True
    # Vision is used when there is a model that can see; without one the goal is worked from the window list and the UI tree alone (tools/computer_use.py).
    require_vision: bool = False

    @model_validator(mode="before")
    @classmethod
    def _goal_is_the_objective(cls, data: Any) -> Any:
        """`goal`, `task` or `instruction` for `objective`: the same thing, refused live (hands suite 11/19) until the model happened to spell it the other way."""
        if isinstance(data, dict) and not data.get("objective"):
            for key in ("goal", "task", "instruction", "request"):
                if data.get(key):
                    return {**{k: v for k, v in data.items() if k != key}, "objective": data[key]}
        return data


class FilesystemInspectInput(ToolInputModel):
    operation: Literal["inspect_folder"] = "inspect_folder"
    root: str = Field(min_length=1)
    max_depth: int = Field(default=2, ge=0, le=10)
    max_entries: int = Field(default=200, ge=1, le=5000)
    # Show each file's modified time in the listing. None: the tool's own default (on for a listing and a search). Not False by default: a validated call
    # carried an explicit False, which turned the default off for every call that came through here (Verdict 2, fin2_d3: "which files changed in the last
    # three days?" got names and sizes and was answered "no tool shows modification times").
    with_dates: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_folder_path(cls, value: Any) -> Any:
        # Some clients split a target into an allowed ``root`` plus a relative
        # ``folder_path``. The adapter historically ignored the latter and
        # inspected the entire allowed root, which can look successful while
        # making no progress toward the requested folder.
        if not isinstance(value, dict) or not value.get("folder_path"):
            return value
        normalized = dict(value)
        folder = Path(str(normalized.pop("folder_path")))
        parent = normalized.get("root")
        normalized["root"] = str(folder if folder.is_absolute() or not parent else Path(str(parent)) / folder)
        return normalized


class FilesystemSearchInput(ToolInputModel):
    operation: Literal["search"] = "search"
    root: str = Field(min_length=1)
    query: str = Field(min_length=1)
    include_content: bool = False
    max_results: int = Field(default=100, ge=1, le=1000)
    with_dates: bool | None = None


class FilesystemResolveDesktopItemInput(ToolInputModel):
    operation: Literal["resolve_desktop_item"] = "resolve_desktop_item"
    name: str | None = None
    query: str | None = None
    item_type: Literal["file", "folder", "any"] = "any"


class FilesystemFindByDescriptionInput(ToolInputModel):
    operation: Literal["find_by_description"] = "find_by_description"
    root: str | None = None
    description: str = Field(min_length=1)
    max_results: int = Field(default=20, ge=1, le=200)


class FilesystemOpenFileInput(ToolInputModel):
    operation: Literal["open_file"] = "open_file"
    path: str = Field(min_length=1)


class FilesystemReadFileInput(ToolInputModel):
    operation: Literal["read_file"] = "read_file"
    path: str = Field(min_length=1)
    max_chars: int = Field(default=12000, ge=100, le=100000)


class FilesystemWriteTextFileInput(ToolInputModel):
    operation: Literal["write_text_file"] = "write_text_file"
    path: str = Field(min_length=1)
    content: str = ""
    overwrite: bool = False
    # Add `content` to the end of a file that exists (on a new line) instead of replacing it or saving a copy.
    append: bool = False

    @model_validator(mode="before")
    @classmethod
    def _accept_text_alias(cls, value: Any) -> Any:
        # ``text`` is the natural field name models and API clients use for a
        # text-writing operation. Keep ``content`` canonical while accepting
        # that equivalent spelling; without normalization the permissive base
        # schema retained ``text`` as an extra and silently wrote an empty file.
        if isinstance(value, dict) and "content" not in value and "text" in value:
            value = dict(value)
            value["content"] = value.pop("text")
        return value


class FilesystemCollectFolderSnapshotInput(ToolInputModel):
    operation: Literal["collect_folder_snapshot"] = "collect_folder_snapshot"
    root: str = Field(min_length=1)
    max_depth: int = Field(default=2, ge=0, le=10)
    max_entries: int = Field(default=200, ge=1, le=5000)


class FilesystemDescribeFolderInput(ToolInputModel):
    operation: Literal["describe_folder"] = "describe_folder"
    root: str = Field(min_length=1)
    recursive: bool = False
    include_ocr: bool = True
    max_files: int = Field(default=50, ge=1, le=500)
    max_chars_per_file: int = Field(default=4000, ge=100, le=50000)


class FilesystemOrganizePlanInput(ToolInputModel):
    operation: Literal["organize_plan"] = "organize_plan"
    root: str = Field(min_length=1)
    strategy: Literal["by_type", "by_extension"] = "by_type"
    recursive: bool = False
    max_files: int = Field(default=1000, ge=1, le=10000)


class FilesystemRenamePlanInput(ToolInputModel):
    operation: Literal["rename_plan"] = "rename_plan"
    root: str = Field(min_length=1)
    strategy: Literal["by_content", "by_name"] = "by_content"
    recursive: bool = False
    max_files: int = Field(default=1000, ge=1, le=10000)


class FilesystemManifestItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation: Literal["move", "copy", "rename"] = "move"
    source: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    reason: str | None = None
    before_name: str | None = None
    after_name: str | None = None


class FilesystemApplyManifestInput(ToolInputModel):
    operation: Literal["apply_manifest"] = "apply_manifest"
    root: str = Field(min_length=1)
    manifest: list[FilesystemManifestItem] = Field(min_length=1)
    dry_run: bool = False
    overwrite: bool = False


class WorkspacePrepareOutput(ToolOutputModel):
    workspace_dir: str = Field(min_length=1)
    files: list[str] = Field(default_factory=list)


class WorkspaceWriteFilesOutput(WorkspacePrepareOutput):
    files: list[str] = Field(min_length=1)


class WorkspaceMaterializeStaticAppOutput(WorkspacePrepareOutput):
    materialized_from: Literal["assistant_output", "fallback_template", "existing_files"]


class WorkspaceLaunchStaticOutput(WorkspacePrepareOutput):
    url: str = Field(pattern=r"^https?://")
    server_pid: int = Field(ge=1)


class WorkspaceWebAppPreviewOutput(WorkspaceLaunchStaticOutput):
    pass


#: One folder for a task (path_utils.workspace_dir_for_task), and where and how code runs is the owner's setting.
_THE_OWNERS = frozenset({"workspace_dir", "backend", "execution_profile", "session_id", "persist_session", "allowed_packages", "files", "approved"})


class CodeInterpreterRunPythonInput(ToolInputModel):
    NOT_THE_MODELS = _THE_OWNERS
    operation: Literal["run_python"] = "run_python"
    code: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _script_is_the_code(cls, data: Any) -> Any:
        """`script`, `source` or `python` for `code`."""
        if isinstance(data, dict) and not data.get("code"):
            for key in ("script", "source", "python", "program"):
                if isinstance(data.get(key), str) and data[key].strip():
                    return {**{k: v for k, v in data.items() if k != key}, "code": data[key]}
        return data

    objective: str | None = None
    workspace_dir: str | None = None
    script_name: str = "script.py"
    backend: str | None = None
    execution_profile: str | None = None
    session_id: str | None = None
    allow_network: bool | None = None
    allowed_packages: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    persist_session: bool = False
    approved: bool = False


class CodeInterpreterGenerateAndRunInput(ToolInputModel):
    NOT_THE_MODELS = _THE_OWNERS
    operation: Literal["generate_and_run"] = "generate_and_run"
    objective: str = Field(min_length=1)
    context: str | None = None
    workspace_dir: str | None = None
    script_name: str = "script.py"
    backend: str | None = None
    execution_profile: str | None = None
    session_id: str | None = None
    allow_network: bool | None = None
    allowed_packages: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    persist_session: bool = False
    # Runtime-only approval marker. The model cannot bypass policy by setting
    # this: ToolDefinition.approval_required_operations gates the request
    # before adapter dispatch, and ToolExecutor overwrites this to True only
    # when a human already authorized this call - either by approving this
    # exact request (approval consumed) or via an active ApprovalGrant
    # ("Allow for this task", docs/archive/UI_UX_AUDIT.md Phase 1). Adapter-level
    # approval gates (e.g. code.interpreter's unsandboxed-fallback check)
    # must see the same signal a policy-level bypass already granted, or a
    # grant silently stops working the moment an adapter has its own gate.
    approved: bool = False


class CodeInterpreterSolveOnceInput(CodeInterpreterGenerateAndRunInput):
    operation: Literal["solve_once"] = "solve_once"


class CodeInterpreterBuildTempHelperInput(CodeInterpreterGenerateAndRunInput):
    operation: Literal["build_temp_helper"] = "build_temp_helper"


class CodeInterpreterRepairScriptInput(CodeInterpreterGenerateAndRunInput):
    operation: Literal["repair_script"] = "repair_script"
    failing_code: str | None = None
    error_text: str | None = None


class CodeInterpreterInspectStateInput(ToolInputModel):
    NOT_THE_MODELS = _THE_OWNERS
    operation: Literal["inspect_state"] = "inspect_state"
    workspace_dir: str | None = None
    max_files: int = Field(default=200, ge=1, le=5000)


class CodeInterpreterHealthInput(ToolInputModel):
    operation: Literal["health"] = "health"


class _RunFolderInput(ToolInputModel):
    NOT_THE_MODELS = _THE_OWNERS
    # A file's text is kept exactly: stripping it would cut the last newline and break an edit that starts with spaces.
    model_config = ConfigDict(extra="allow", str_strip_whitespace=False, validate_assignment=True)

    workspace_dir: str | None = None


class CodeInterpreterWriteFileInput(_RunFolderInput):
    operation: Literal["write_file"] = "write_file"
    path: str = Field(min_length=1)
    content: str


class CodeInterpreterEditFileInput(_RunFolderInput):
    operation: Literal["edit_file"] = "edit_file"
    path: str = Field(min_length=1)
    find: str = Field(min_length=1)
    replace: str


class CodeInterpreterReadFileInput(_RunFolderInput):
    operation: Literal["read_file"] = "read_file"
    path: str = Field(min_length=1)
    from_line: int = Field(default=1, ge=1)


class CodeInterpreterRunCommandInput(_RunFolderInput):
    operation: Literal["run_command"] = "run_command"
    command: str = Field(min_length=1)


class CodeInterpreterStartProgramInput(_RunFolderInput):
    operation: Literal["start_program"] = "start_program"
    command: str = Field(min_length=1)


class CodeInterpreterProgramOutputInput(_RunFolderInput):
    operation: Literal["program_output"] = "program_output"
    program: str = Field(min_length=1)


class CodeInterpreterStopProgramInput(_RunFolderInput):
    operation: Literal["stop_program"] = "stop_program"
    program: str = Field(min_length=1)


class MCPClientInput(ToolInputModel):
    OPERATIONS = {
        "discover": ("", ""), "list_tools": ("", "server"), "health": ("", "server"), "call_tool": ("server tool", "arguments"),
        "install_server": ("name command", "args env cwd disabled_tools capability risk_level max_output_chars"),
    }
    operation: Literal["discover", "list_tools", "call_tool", "health", "install_server"] = "list_tools"
    server: str | None = None
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    name: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    disabled_tools: list[str] = Field(default_factory=list)
    capability: str | None = None
    risk_level: str | None = None
    max_output_chars: int | None = Field(default=None, ge=100, le=200000)

    @field_validator("args", mode="before")
    @classmethod
    def _reject_dict_args(cls, value: Any) -> Any:
        # 'args' (install_server's command-line arguments, a list of
        # strings) and 'arguments' (call_tool's key-value tool arguments,
        # a dict) are easy to conflate - the local 8B model reliably does,
        # reproduced across three independent live recordings with zero
        # self-correction against the raw Pydantic "should be a valid
        # list" message (docs/archive/HISTORY.md Part 4's re-recording note).
        # Naming the correct field explicitly here gives it something
        # actionable to react to instead.
        if isinstance(value, dict):
            raise ValueError(
                "'args' must be a list of command-line strings (install_server only) - "
                "key-value tool arguments for call_tool belong in 'arguments' instead"
            )
        return value


class HttpRequestInput(ToolInputModel):
    operation: Literal["request"] = "request"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    url: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    json_body: Any | None = None
    body: str | None = None
    secret_refs: dict[str, Any] = Field(default_factory=dict)
    parse_json: bool = True
    max_response_chars: int | None = Field(default=None, ge=100, le=1000000)

    @field_validator("method", mode="before")
    @classmethod
    def _normalize_method(cls, value: Any) -> Any:
        return str(value).upper() if value is not None else value

    @model_validator(mode="after")
    def _body_is_bounded_to_one_field(self) -> "HttpRequestInput":
        if self.json_body is not None and self.body is not None:
            raise ValueError("http.request accepts only one of 'json_body' or 'body'")
        return self


class CodeInterpreterOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    workspace_dir: str = Field(min_length=1)
    script_path: str | None = None
    files_before: list[str] = Field(default_factory=list)
    files_after: list[str] = Field(default_factory=list)
    files_created: list[str] = Field(default_factory=list)
    files_modified: list[str] = Field(default_factory=list)
    files_deleted: list[str] = Field(default_factory=list)
    file_previews: list[dict[str, str]] = Field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None
    summary: str | None = None
    generated: bool = False
    backend: str | None = None
    execution_profile: str | None = None
    sandboxed: bool = False
    resource_usage: dict[str, Any] = Field(default_factory=dict)
    resource_limits: dict[str, Any] = Field(default_factory=dict)
    network_enabled: bool = False
    session_id: str | None = None
    rich_outputs: list[dict[str, Any]] = Field(default_factory=list)
    backend_fallback_warning: str | None = None


class AdapterFactoryAssessOutput(ToolOutputModel):
    adapter_name: str = Field(min_length=1)
    assessment: str = Field(min_length=1)
    cacheable: bool = True
    execution_policy: str = Field(min_length=1)


class AdapterFactoryScaffoldOutput(ToolOutputModel):
    adapter_dir: str = Field(min_length=1)
    adapter_name: str = Field(min_length=1)
    files: list[str] = Field(min_length=1)
    cacheable: bool = True
    execution_policy: str = Field(min_length=1)


class AdapterFactorySandboxOutput(ToolOutputModel):
    adapter_dir: str | None = None
    result: str = Field(min_length=1)
    execution_policy: str = Field(min_length=1)
    returncode: int = 0
    promoted: bool = False


class MCPClientOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    servers: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    result: dict[str, Any] | None = None
    healthy: bool | None = None
    installed: bool = False
    summary: str | None = None
    catalog_path: str | None = None
    catalog_updated_at: str | None = None
    catalog_entries: list[dict[str, Any]] = Field(default_factory=list)
    selected_tool: dict[str, Any] | None = None


class HttpRequestOutput(ToolOutputModel):
    operation: Literal["request"] = "request"
    url: str = Field(min_length=1)
    method: str = Field(min_length=1)
    status_code: int = Field(ge=100, le=599)
    ok: bool
    headers: dict[str, str] = Field(default_factory=dict)
    response_json: Any | None = Field(default=None, alias="json")
    text: str = ""
    truncated: bool = False
    elapsed_ms: int | None = Field(default=None, ge=0)
    #: The exact <title> of an HTML page (what a request for "the title of this site" wants), read by code rather than by the model.
    page_title: str | None = None
    summary: str | None = None


class VSCodeTerminalToolOutput(ToolOutputModel):
    command_id: str | None = None
    queued: dict[str, Any] | None = None
    usage: dict[str, str] = Field(default_factory=dict)
    retried: bool | None = None
    terminal_output: list[dict[str, Any]] = Field(default_factory=list)


class CodingAssistantOutput(ToolOutputModel):
    stdout: str = ""
    stderr: str = ""
    returncode: int


class TTSSynthesizeOutput(ToolOutputModel):
    operation: Literal["synthesize"] = "synthesize"
    path: str = Field(min_length=1)
    voice: str | None = None
    provider: str = Field(min_length=1)
    sample_rate: int | None = Field(default=None, ge=1)
    summary: str | None = None


class ArtifactDeliveryOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    delivered: bool = False
    delivery_method: str | None = None
    artifact_id: str | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    path: str | None = None
    chat_id: str | None = None
    summary: str | None = None
    telegram_result: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)


class DocumentManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    path: str | None = None
    artifact_id: str | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    text: str | None = None
    summary: str | None = None
    slide_count: int | None = None
    workbook_path: str | None = None
    report_path: str | None = None
    source_count: int | None = None
    criterion_count: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class CodingAgentOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    provider: str = ""
    workspace_dir: str | None = None
    session_id: str | None = None
    status: str | None = None
    pid: int | None = None
    returncode: int | None = None
    started_at: str | None = None
    ended_at: str | None = None
    limit_state: dict[str, Any] = Field(default_factory=dict)
    changed_files: list[str] = Field(default_factory=list)
    log_path: str | None = None
    log_tail: str = ""
    summary: str | None = None


class ScheduleManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    schedule_id: str | None = None
    schedules: list[dict[str, Any]] = Field(default_factory=list)
    task_id: str | None = None
    next_run_at: str | None = None
    summary: str | None = None


class MemoryManageInput(ToolInputModel):
    OPERATIONS = {
        "remember": ("category content", ""), "list": ("", "query"), "forget": ("fact_id", ""), "search": ("query", ""), "projects": ("", ""), "project": ("name", ""),
        "set_project": ("name status|hooks", ""),
    }
    operation: Literal["remember", "list", "forget", "search", "projects", "project", "set_project"] = "remember"
    category: str | None = None
    content: str | None = None
    fact_id: str | None = None
    query: str | None = None
    # project, set_project: the project's name (or words that point to it). set_project: where it stands, and the words that point to it.
    name: str | None = None
    status: Literal["active", "done", "dropped"] | None = None
    hooks: list[str] | None = None


class MemoryManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    fact_id: str | None = None
    facts: list[dict[str, Any]] = Field(default_factory=list)
    summary: str | None = None


class SystemInventoryInput(ToolInputModel):
    operation: Literal["steam_games", "installed_apps", "disk_space", "hardware", "displays", "find_files"] = "find_files"
    query: str | None = None
    extensions: list[str] = Field(default_factory=list, max_length=12)
    match: Literal["name", "content"] = "name"
    limit: int = Field(default=8, ge=1, le=100)

    @model_validator(mode="after")
    def _require_inputs_per_operation(self) -> "SystemInventoryInput":
        if self.operation == "find_files" and not (self.query or "").strip():
            raise ValueError("system.inventory find_files requires 'query'")
        return self


class SystemFindFilesInput(ToolInputModel):
    operation: Literal["find_files"] = "find_files"
    query: str = Field(min_length=1, max_length=200)
    extensions: list[str] = Field(default_factory=list, max_length=12)
    match: Literal["name", "content"] = "name"
    limit: int = Field(default=8, ge=1, le=50)


class SystemInstalledAppsInput(ToolInputModel):
    operation: Literal["installed_apps"] = "installed_apps"
    query: str | None = None
    limit: int = Field(default=40, ge=1, le=200)


class SystemSimpleInput(ToolInputModel):
    operation: Literal["steam_games", "disk_space", "hardware", "displays"] = "steam_games"


class SystemInventoryOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    count: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)
    source: str | None = None
    #: find_files with nothing found: what the folder walk covered, and whether it finished (see system_inventory.WalkReport).
    searched: dict[str, Any] | None = None


class TaskStatusOutput(ToolOutputModel):
    operation: Literal["status"] = "status"
    summary: str = Field(min_length=1)
    task_status: dict[str, Any] = Field(default_factory=dict)
    plan: dict[str, Any] | None = None


class KnowledgeBaseOutput(ToolOutputModel):
    operation: Literal["list_sources", "search"] = "search"
    summary: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list)
    results: list[dict[str, Any]] = Field(default_factory=list)


class PersonaOutput(ToolOutputModel):
    operation: Literal["get", "update"] = "get"
    summary: str = Field(min_length=1)
    content: str = ""


class WebSearchOutput(ToolOutputModel):
    operation: Literal["search"] = "search"
    summary: str = Field(min_length=1)
    query: str = ""
    provider: str = ""
    # title / url / snippet per entry.
    results: list[dict[str, Any]] = Field(default_factory=list)


class DependenciesOutput(ToolOutputModel):
    operation: Literal["install", "list_allowed"] = "install"
    summary: str = Field(min_length=1)
    installed: list[str] = Field(default_factory=list)
    allowed_packages: list[str] = Field(default_factory=list)
    target_dir: str | None = None


class AbilityAcquireInput(ToolInputModel):
    operation: Literal["plan", "install"] = "install"
    # The id of one recipe this assistant has (see the tool's description).
    recipe: str = Field(min_length=1)
    # True when the user should be asked before this is fetched; a large download or a program installed on their computer is always asked.
    ask_first: bool = False
    # Why it is needed, in a few words that finish "so I can ...": shown on the approval.
    reason: str = ""
    # Start the request that needed this again once it is set up, so it sees the new capability.
    resume: bool = True


class AbilityAcquireOutput(ToolOutputModel):
    operation: Literal["plan", "install"] = "install"
    summary: str = Field(min_length=1)
    recipe: str = ""
    ready: bool = False
    installed: bool = False
    size_mb: int = 0
    source: str = ""
    # The request that needed the capability, started again as a new task that sees it.
    retry_task_id: str | None = None


class AbilitiesOutput(ToolOutputModel):
    operation: Literal["search", "describe", "overview"] = "search"
    summary: str = Field(min_length=1)
    abilities: list[dict[str, Any]] = Field(default_factory=list)


class PlanManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    plan_id: str | None = None
    plan: dict[str, Any] | None = None


class ImageDescribeOutput(ToolOutputModel):
    operation: Literal["describe"] = "describe"
    summary: str = Field(min_length=1)
    description: str = ""
    model: str | None = None
    file: str | None = None


class AudioTranscribeOutput(ToolOutputModel):
    operation: Literal["transcribe"] = "transcribe"
    summary: str = Field(min_length=1)
    transcript: str = ""
    file: str | None = None
    language: str | None = None


class SkillsOutput(ToolOutputModel):
    operation: Literal["list", "read"] = "list"
    summary: str = Field(min_length=1)
    # operation=list: name+description only (progressive disclosure - the
    # full body is never in this response). operation=read: exactly one
    # entry, with "body" populated.
    skills: list[dict[str, Any]] = Field(default_factory=list)


class BrowserToolOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    browser_state: dict[str, Any] | None = None
    browser_url: str | None = None
    url: str | None = None
    page_title: str | None = None
    summary: str | None = None
    tabs: list[dict[str, Any]] = Field(default_factory=list)
    links: list[dict[str, str]] = Field(default_factory=list)
    screenshot_path: str | None = None
    screenshot_uri: str | None = None
    visited_urls: list[str] = Field(default_factory=list)
    page_summaries: list[dict[str, Any]] = Field(default_factory=list)
    forms: list[dict[str, Any]] = Field(default_factory=list)


class ComputerUseOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    observation: dict[str, Any] | None = None
    actions_taken: list[dict[str, Any]] = Field(default_factory=list)
    screenshots: list[str] = Field(default_factory=list)
    screenshot_path: str | None = None
    screenshot_uri: str | None = None
    final_summary: str | None = None
    completed: bool = False


class FilesystemManageOutput(ToolOutputModel):
    operation: str = Field(min_length=1)
    root: str | None = None
    path: str | None = None
    entries: list[dict[str, Any]] = Field(default_factory=list)
    text: str | None = None
    content_preview: str | None = None
    content_summary: str | None = None
    manifest: list[dict[str, Any]] = Field(default_factory=list)
    changed_paths: list[str] = Field(default_factory=list)
    dry_run: bool = False
    summary: str | None = None
