"""Loaded by each Python program that the assistant runs (programs.program_env puts this folder on its PYTHONPATH): when the program ends in an error, the values it held
at the line where it stopped are printed under the traceback.

A small model gets a program wrong because it has not seen the data. "string indices must be integers" came eighteen times in one task, for a page that answered
{"page": 1, "items": [...]} where a list was expected (delivery suite, 12/22). It runs in the program's own Python, so it uses the standard library only.
"""

import os
import re
import reprlib
import sys
import types

HEADING = "The values where it stopped"
_SECRET = r"token|secret|passw|pwd|api_?key|private_?key|credential|authorization|cookie"
_HERE = os.path.dirname(os.path.abspath(__file__))
_NOT_DATA = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, type)

_short = reprlib.Repr()
_short.maxlevel, _short.maxdict, _short.maxlist, _short.maxtuple, _short.maxstring, _short.maxother = 4, 8, 3, 3, 240, 160


def _written(value):
    return re.sub(rf"(?i)([\w-]*(?:{_SECRET})[\w-]*['\"]?\s*[:=]\s*)(['\"]).*?\2", r"\1\2(hidden)\2", _short.repr(value))[:420]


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
        if not name.startswith("_") and not isinstance(value, _NOT_DATA) and not re.search(_SECRET, name, re.IGNORECASE)
    }
    named = [name for name in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", line)) if name in held]
    names = [*named, *[name for name in reversed(list(held)) if name not in named]][:6]
    return [f"{HEADING} ({os.path.basename(code.co_filename)}, line {number}: {line[:120]}):", *[f"  {name} = {_written(held[name])}" for name in names]] if names else []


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
