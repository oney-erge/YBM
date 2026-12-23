"""The Operator's reply as one JSON schema in which every tool call is a real tool, a real operation and its real arguments.

The Operator used to be held to OperatorDecision's own shape, where ``tool_name`` is any text and ``tool_input`` is any
object. A small local model then wrote ``task_name`` where schedule.manage needs ``objective``, called a tool named
``filesystem``, or left the operation out, and the call was refused afterwards: half of the requests that failed on the
local Qwen3.5-9B since 10/25 had at least one such call. llama.cpp (and Ollama) can enforce a JSON schema while the model
writes, so here every tool operation becomes one branch of an ``anyOf`` and a wrong call cannot be written at all.

The branches come from the tool definitions, so they cannot drift from what ``ToolDefinition.validate_input`` checks.
This is a constraint on writing only: the reply is still validated as an OperatorDecision, and the tool's own validation
still runs.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from agent_control.schemas import OperatorAction, OperatorDecision
from agent_control.tools.spec import ToolDefinition

_MAX_REF_DEPTH = 8
#: Bounds the grammar would have to spell out. llama.cpp turns `maxItems` and `maxLength` into that many repeated rules: document.manage's rows (up to 2000, each an array
#: of up to four kinds of value) and lines (up to 500) made the whole reply schema unparseable ("failed to parse grammar"), so on 11/19 the server refused it on every call
#: (2,266 times in the log) and the Operator ran with no constraint at all, inventing fields. A bound above these is left to the tool's own validation, which runs after the
#: reply is written; the shape (the tool, the operation, the names of the arguments, their kinds) stays enforced.
_MAX_GRAMMAR_ITEMS = 16
_MAX_GRAMMAR_LENGTH = 240
_GRAMMAR_BOUNDS = {"maxItems": _MAX_GRAMMAR_ITEMS, "maxLength": _MAX_GRAMMAR_LENGTH, "minItems": 2}

# Actions that finish or hand control back, as opposed to running a tool.
FINISH_ACTIONS = (OperatorAction.DONE.value, OperatorAction.ASK_USER.value, OperatorAction.BLOCKED.value)


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema with every local ``$ref`` replaced by the definition it names.

    The branches sit inside a larger schema, where a ``#/$defs/...`` reference would point at the wrong document. A
    definition that refers to itself is cut at ``_MAX_REF_DEPTH`` and left permissive there.
    """
    defs = schema.get("$defs") or {}

    def walk(node: Any, depth: int) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                if depth >= _MAX_REF_DEPTH:
                    return {}
                target = defs.get(str(node["$ref"]).rsplit("/", 1)[-1], {})
                merged = {**target, **{key: value for key, value in node.items() if key != "$ref"}}
                return walk(merged, depth + 1)
            return {key: walk(value, depth) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [walk(item, depth) for item in node]
        return node

    return walk(schema, 0)


def grammar_friendly(node: Any) -> Any:
    """The schema without the bounds a grammar cannot afford (see `_GRAMMAR_BOUNDS`); everything else as it was."""
    if isinstance(node, dict):
        return {
            key: grammar_friendly(value)
            for key, value in node.items()
            if not (key in _GRAMMAR_BOUNDS and isinstance(value, int) and not isinstance(value, bool) and value > _GRAMMAR_BOUNDS[key])
        }
    if isinstance(node, list):
        return [grammar_friendly(item) for item in node]
    return node


def _fields(model: Any) -> dict[str, Any]:
    """A model's own fields as the properties and required list of an object schema."""
    described = grammar_friendly(inline_refs(model.model_json_schema()))
    return {
        "type": "object",
        "properties": {name: field for name, field in (described.get("properties") or {}).items() if name not in getattr(model, "NOT_THE_MODELS", ())},
        "required": list(described.get("required") or []),
        "additionalProperties": False,
    }


def _arguments_schema(model: Any, operation: str | None) -> dict[str, Any]:
    """The ``tool_input`` object for one operation: the model's fields, the operation fixed, nothing else allowed."""
    if model is None:
        # A tool whose arguments are not described (a bridged MCP tool, a tool made at run time): any object.
        return {"type": "object"}
    arguments = _fields(model)
    if operation in getattr(model, "OPERATIONS", {}):
        needs, takes = (names.split() for names in model.OPERATIONS[operation])
        fields = arguments["properties"]
        # In this order, and "one of these" stays open: the tool's own validation asks for one.
        arguments["properties"] = {
            **{name: _filled(fields[name]) for name in needs if "|" not in name},
            **{name: fields[name] for group in (*needs, *takes) if "|" in group or group in takes for name in group.split("|")},
        }
        arguments["required"] = [name for name in needs if "|" not in name]
    if operation is not None:
        arguments["properties"]["operation"] = {"const": operation}
        arguments["required"] = sorted(set(arguments["required"]) | {"operation"})
    return arguments


def _filled(field: dict[str, Any]) -> dict[str, Any]:
    """The schema of a field that has to be given: no null, no empty text, no empty list."""
    kinds = [_filled(kind) for kind in field.get("anyOf") or [] if kind.get("type") != "null"]
    if kinds:
        return kinds[0] if len(kinds) == 1 else {"anyOf": kinds}
    least = {"string": "minLength", "array": "minItems"}.get(str(field.get("type")))
    kept = {key: value for key, value in field.items() if key != "default"}
    return {least: 1, **kept} if least else kept


def _tool_branches(definition: ToolDefinition, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """One branch per operation (or one for a tool that has none), each a complete ``call_tool`` decision. What each takes goes into ``arguments`` once, under its name."""
    if definition.operation_schemas:
        pairs: list[tuple[str | None, Any]] = list(definition.operation_schemas.items())
    elif shared := getattr(definition.input_schema, "OPERATIONS", None):
        pairs = [(operation, definition.input_schema) for operation in definition.operations or shared if operation in shared]
    else:
        pairs = [(None, definition.input_schema)]
    branches = []
    for operation, model in pairs:
        name = f"{definition.name}.{operation}" if operation else definition.name
        arguments[name] = _arguments_schema(model, operation)
        branches.append({
            "type": "object",
            "properties": {
                "action": {"const": OperatorAction.CALL_TOOL.value},
                "reasoning": {"type": "string"},
                "tool_name": {"const": definition.name},
                "tool_input": {"$ref": f"#/$defs/{name}"},
                "risk_level": _risk_levels(),
            },
            "required": ["action", "tool_name", "tool_input"],
            "additionalProperties": False,
        })
    return branches


def _one_of_several(branch: dict[str, Any]) -> dict[str, Any]:
    """A call as one of several made at once: the same tool, operation and arguments as when it is made alone."""
    fields = {name: branch["properties"][name] for name in ("tool_name", "tool_input", "risk_level")}
    return {"type": "object", "properties": fields, "required": ["tool_name", "tool_input"], "additionalProperties": False}


def _risk_levels() -> dict[str, Any]:
    return inline_refs(OperatorDecision.model_json_schema())["properties"]["risk_level"]


def operator_response_schema(
    definitions: Iterable[ToolDefinition],
    *,
    tool_names: Iterable[str] | None = None,
    actions: Iterable[str] | None = None,
) -> dict[str, Any]:
    """The schema the Operator's reply must satisfy.

    ``tool_names`` narrows the callable tools (default: every enabled tool) and ``actions`` narrows the kinds of reply
    (default: all of OperatorAction), for the steps where only some may be taken. Several calls at once are held to the
    same arguments as one: while they were not, a small model used that reply for calls that were refused (12/22: five
    ask_each calls in one task, every one with a field that does not exist or a text where a list belongs).
    """
    wanted = None if tool_names is None else set(tool_names)
    usable = [d for d in definitions if d.enabled and (wanted is None or d.name in wanted)]
    allowed = {action.value for action in OperatorAction} if actions is None else set(actions)
    names = sorted(d.name for d in usable)

    arguments: dict[str, Any] = {}
    calls = [branch for definition in usable for branch in _tool_branches(definition, arguments)]
    branches: list[dict[str, Any]] = list(calls) if OperatorAction.CALL_TOOL.value in allowed else []
    if OperatorAction.CALL_TOOLS_PARALLEL.value in allowed and names:
        branches.append(
            {
                "type": "object",
                "properties": {
                    "action": {"const": OperatorAction.CALL_TOOLS_PARALLEL.value},
                    "reasoning": {"type": "string"},
                    "parallel_calls": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 8,
                        "items": {"anyOf": [_one_of_several(call) for call in calls]},
                    },
                },
                "required": ["action", "parallel_calls"],
                "additionalProperties": False,
            }
        )
    if OperatorAction.DELEGATE.value in allowed and names:
        branches.append(
            {
                "type": "object",
                "properties": {
                    "action": {"const": OperatorAction.DELEGATE.value},
                    "reasoning": {"type": "string"},
                    "delegate_objective": {"type": "string", "minLength": 1},
                    "delegate_tools": {"type": "array", "items": {"enum": names}},
                },
                "required": ["action", "delegate_objective"],
                "additionalProperties": False,
            }
        )
    finishing = [action for action in FINISH_ACTIONS if action in allowed]
    if finishing:
        branches.append(
            {
                "type": "object",
                "properties": {
                    "action": {"enum": finishing},
                    "reasoning": {"type": "string"},
                    "final_answer": {"type": "string"},
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 40}, "maxItems": 4},
                    "reason": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            }
        )
    return {"$defs": arguments, "anyOf": branches} if arguments else {"anyOf": branches}


class CachedOperatorSchema:
    """The schema for the registry's current tools, rebuilt only when a tool is added, removed, enabled or disabled.

    Building it walks every operation's model, so it is done once rather than on every step. A tool made at run time
    (adapter.factory promotes one) changes the key and gets its branch on the next step.
    """

    def __init__(self, registry: Any) -> None:
        self._registry = registry
        self._key: tuple | None = None
        self._schema: dict[str, Any] = {}
        self._finish_only = operator_response_schema([], actions=FINISH_ACTIONS)
        # The same, for a step where the person may not be asked anything more (the autonomous level, after its question was sent back twice): it can only answer. A "blocked"
        # here was the model's reasoning pasted as the reason (live 11/19, ult_phone); an answer says what was done, what could not be, and the nearest thing.
        self._finish_without_asking = operator_response_schema([], actions=[OperatorAction.DONE.value])

    def __call__(self, *, finish_only: bool = False, may_ask: bool = True) -> dict[str, Any]:
        if finish_only:
            return self._finish_only if may_ask else self._finish_without_asking
        definitions = tuple(self._registry.definitions)
        key = tuple((d.name, d.enabled, tuple(d.operations or ())) for d in definitions)
        if key != self._key:
            self._schema = operator_response_schema(definitions)
            self._key = key
        return self._schema
