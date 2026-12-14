"""List mode: ``python3 -m collhive._list <path-to-service.py>``.

Imports the service file, collects its ``@tool`` functions in definition
order and prints ONE JSON document on stdout:

    {"runtime": "python", "context_api": 1, "tools": [...]}
    {"runtime": "python", "context_api": 1, "error": "<one line>"}   (exit 1)

The author's top-level code runs here, so anything it prints is sent to
stderr (at the file-descriptor level too); only the shim writes stdout.
Nothing here imports CollHive's backend.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import traceback

from collhive._tool import CONTEXT_API, ToolDefinitionError, describe, is_tool

RUNTIME = "python"
MODULE_NAME = "collhive_service"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:2000]


def _error_text(exc: BaseException, path: str) -> str:
    if isinstance(exc, SyntaxError):
        where = f" (line {exc.lineno})" if exc.lineno else ""
        return _one_line(f"SyntaxError{where}: {exc.msg}")
    line = ""
    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        if frame.filename == path:
            line = f" (line {frame.lineno})"
            break
    return _one_line(f"{type(exc).__name__}: {exc}{line}")


def _collect(path: str) -> list[dict]:
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    tools, seen = [], set()
    for value in list(vars(module).values()):
        # Only functions defined in the file; a re-export or alias counts once.
        if is_tool(value) and value.__module__ == MODULE_NAME and id(value) not in seen:
            seen.add(id(value))
            line = value.__code__.co_firstlineno
            try:
                entry = describe(value)
            except ToolDefinitionError as exc:
                raise ToolDefinitionError(f"{exc} (line {line})") from exc
            tools.append({**entry, "line": line})
    return tools


def main(argv: list[str]) -> int:
    real_stdout = os.dup(1)
    document: dict = {"runtime": RUNTIME, "context_api": CONTEXT_API}
    code = 0
    os.dup2(2, 1)
    saved, sys.stdout = sys.stdout, sys.stderr
    try:
        if len(argv) != 2:
            raise SystemExit("usage: python3 -m collhive._list <path-to-service.py>")
        path = os.path.abspath(argv[1])
        document["tools"] = _collect(path)
    except BaseException as exc:  # noqa: BLE001 - every failure is reported as JSON
        document = {"runtime": RUNTIME, "context_api": CONTEXT_API}
        document["error"] = _error_text(exc, os.path.abspath(argv[1]) if len(argv) > 1 else "")
        code = 1
    finally:
        sys.stdout = saved
        try:
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
    payload = (json.dumps(document, ensure_ascii=True) + "\n").encode()
    view = memoryview(payload)
    while view:
        view = view[os.write(real_stdout, view) :]
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
