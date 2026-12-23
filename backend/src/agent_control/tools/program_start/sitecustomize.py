"""Loaded by each Python program that the assistant runs (programs.program_env puts this folder on its PYTHONPATH): when the program ends in an error, the shape of what
it held at the line where it stopped is printed under the traceback: types, sizes, the keys of a record, and how a text is built ("9999-99-99" for a date).

A small model gets a program wrong because it has not seen the data. "string indices must be integers" came eighteen times in one task, for a page that answered
{"page": 1, "items": [...]} where a list was expected (delivery suite, 12/22). The shape answers that. The values themselves stay out of it: a program reads bank rows,
letters and passwords, and what it prints is kept in the task's record. It runs in the program's own Python, so it uses the standard library only.
"""

import os
import re
import sys
import types

HEADING = "What it held where it stopped"
_HERE = os.path.dirname(os.path.abspath(__file__))
_NOT_DATA = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, type)

def _text(value):
    built = re.sub(r"\d", "9", re.sub(r"[^\W\d_]+", "a", value[:80]))
    return f"text of {len(value)}" + (f" like {built[:40]!r}{'...' if len(value) > 80 or len(built) > 40 else ''}" if value.strip() else "")


def shape(value, depth=0):
    """What kind of thing it is, without what it says."""
    if value is None or isinstance(value, bool):
        return repr(value)
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        if depth > 2:
            return f"dict of {len(value)}"
        inside = [f"{key!r}: {shape(value[key], depth + 1)}" if isinstance(key, str) and len(key) <= 40 else f"{shape(key, 3)}: {shape(value[key], depth + 1)}" for key in list(value)[:8]]
        return "{" + ", ".join(inside) + (f", ... {len(value) - 8} more" if len(value) > 8 else "") + "}"
    if isinstance(value, (list, tuple, set, frozenset)):
        kind = type(value).__name__
        if not value or depth > 2:
            return f"{kind} of {len(value)}"
        kinds = list(dict.fromkeys(shape(item, depth + 1) for item in list(value)[:3]))
        return f"{kind} of {len(value)}: [{', '.join(kinds)}{', ...' if len(value) > len(kinds) else ''}]"
    return f"{type(value).__name__} of {len(value)}" if isinstance(value, (bytes, bytearray)) else type(value).__name__


def values(trace):
    """The lines that say what the program held in its own last frame, the names of the failing line first."""
    own, libraries = None, tuple(os.path.normcase(os.path.abspath(path)) for path in {sys.prefix, sys.base_prefix, os.path.dirname(os.__file__)})
    while trace is not None:
        path = trace.tb_frame.f_code.co_filename
        if not path.startswith("<") and not os.path.normcase(os.path.abspath(path)).startswith(libraries):
            own = trace
        trace = trace.tb_next
    if own is None:
        return []
    import linecache

    code, number = own.tb_frame.f_code, own.tb_lineno
    line = linecache.getline(code.co_filename, number).strip()
    held = {
        name: value for name, value in own.tb_frame.f_locals.items()
        if not name.startswith("_") and not isinstance(value, _NOT_DATA)
    }
    named = [name for name in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", line)) if name in held]
    names = [*named, *[name for name in reversed(list(held)) if name not in named]][:6]
    return [f"{HEADING} ({os.path.basename(code.co_filename)}, line {number}: {line[:120]}):", *[f"  {name} = {shape(held[name])[:300]}" for name in names]] if names else []


def _say_the_values(kind, error, trace):
    sys.__excepthook__(kind, error, trace)
    if issubclass(kind, Exception):
        try:
            print("\n".join(values(trace)), file=sys.stderr)
        except Exception:  # noqa: BLE001 - this is a help: what went wrong was already said
            pass


if __name__ == "sitecustomize":
    # Out of the program's sight again, and the file of this name that the Python installation has itself still runs.
    sys.path[:] = [path for path in sys.path if os.path.abspath(path or os.curdir) != _HERE]
    _this = sys.modules.pop("sitecustomize")
    try:
        import sitecustomize  # noqa: F401
    except ImportError:
        sys.modules["sitecustomize"] = _this
    sys.excepthook = _say_the_values
