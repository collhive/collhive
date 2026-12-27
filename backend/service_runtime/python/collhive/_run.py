"""Run mode: ``python3 -I -m collhive._run <path-to-service.py>``.

Reads ONE JSON payload on stdin,

    {"tool": "...", "args": {...},     (or {"hook": "forget_user", "args": {"user_id": "..."}, ...})
     "context": {"call_id", "user": {"id", "email", "display_name"},
                 "credential"?: {"scheme", "value"}, "oauth_token"?: "...",
                 "secrets"?: {"NAME": "value"}}}

calls that tool of the service file and prints ONE JSON document on stdout:

    {"ok": true,  "result": ..., "logs": [...],
                  "files"?: [{"name", "content_type"?, "data": base64}]}
    {"ok": false, "kind": "tool_error",          "message": ..., "logs": [...]}
    {"ok": false, "kind": "credential_rejected", "message": ..., "logs": [...]}
    {"ok": false, "kind": "crash", "type": ..., "message": ..., "traceback": ..., "logs": [...]}

A fifth document, ``{"ok": false, "kind": "result_too_large", "bytes", "limit",
"logs"}``, replaces any document over ``limits.max_document_bytes`` (payload key,
default DEFAULT_MAX_DOCUMENT_BYTES); the files of an ``ok`` document are not counted
in that size (``limits.max_files`` / ``max_file_bytes`` / ``max_files_bytes`` bound
them while ``context.send_file`` runs) and are dropped with it. The employee's secrets are
never scrubbed out of file bytes. Every string of ``result``, ``message``,
``type``, ``traceback`` and ``logs`` has the employee's secrets (credential value,
basic password, OAuth token, the service's own secrets; 4+ characters) replaced by ``[redacted]``.
The document is written by author-reachable code: a process with no parseable
last line (os._exit, a signal) is a crash whatever its exit code.
Exit code 0 for ``ok``, 1 for every failure document. The credential travels
on stdin only: never in argv, the environment or a file name. Before the
author's code is imported the process gets a private temp directory (0700)
as ``HOME`` and ``TMPDIR`` and fd 1 is sent to stderr (as in list mode), so
whatever the author prints cannot reach the document. Nothing here imports
CollHive's backend.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import inspect
import json
import os
import shutil
import sys
import tempfile
import traceback
import types
import typing
from typing import Any

from collhive._context import Context, LogBuffer, scrub_text, set_secrets
from collhive._tool import (
    CredentialRejected,
    ToolError,
    allow_helper_imports,
    check_hook,
    describe,
    hook_of,
    is_tool,
)

_GROUP = getattr(builtins, "BaseExceptionGroup", ())  # Python 3.11+
MODULE_NAME = "collhive_service"
MAX_MESSAGE_CHARS = 8000
MAX_TRACEBACK_CHARS = 16000
DEFAULT_MAX_DOCUMENT_BYTES = 900 * 1024
REDACTED = "[redacted]"
UNPRINTABLE = "<unprintable>"
_TRUNCATED = "...[truncated]"

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
}


class _Failure(Exception):
    """A document to write, raised from helpers."""

    def __init__(self, document: dict):
        super().__init__(document.get("message"))
        self.document = document


def _clip(text: str, limit: int) -> str:
    """Scrub, then keep the head and the tail (a traceback's end names the
    failure). Scrubbing first, so a cut cannot split a secret."""
    text = scrub_text(text)
    if len(text) <= limit:
        return text
    head = limit // 4
    return text[:head] + _TRUNCATED + text[len(text) - (limit - head - len(_TRUNCATED)) :]


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return UNPRINTABLE


def _leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, _GROUP):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


def _crash(exc: BaseException) -> dict:
    try:
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    except Exception:  # noqa: BLE001
        text = UNPRINTABLE
    return {
        "ok": False,
        "kind": "crash",
        "type": type(exc).__name__,
        "message": _clip(_safe_str(exc), MAX_MESSAGE_CHARS),
        "traceback": _clip(text, MAX_TRACEBACK_CHARS),
    }


def _classify(exc: BaseException) -> dict:
    """The failure document of an exception (an ExceptionGroup is unwrapped)."""
    if isinstance(exc, _Failure):
        return exc.document
    leaves = _leaves(exc)
    for leaf in leaves:
        if isinstance(leaf, CredentialRejected):
            kind, first = "credential_rejected", leaf
            break
    else:
        if leaves and all(isinstance(leaf, ToolError) for leaf in leaves):
            kind, first = "tool_error", leaves[0]
        else:
            return _crash(exc)
    return {"ok": False, "kind": kind, "message": _clip(_safe_str(first), MAX_MESSAGE_CHARS)}


def _tool_error(message: str) -> _Failure:
    return _Failure(
        {"ok": False, "kind": "tool_error", "message": _clip(message, MAX_MESSAGE_CHARS)}
    )


def _load(path: str) -> Any:
    allow_helper_imports(path)
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _find(module: Any, name: str):
    for value in list(vars(module).values()):
        if is_tool(value) and value.__module__ == MODULE_NAME and value.__name__ == name:
            return value
    raise _tool_error(f"unknown tool {name!r}")


def _find_hook(module: Any, name: str):
    for value in list(vars(module).values()):
        if hook_of(value) == name and value.__module__ == MODULE_NAME:
            check_hook(value)
            return value
    raise _tool_error(f"the service declares no {name!r} hook")


def _is_optional(annotation: Any) -> bool:
    origin = typing.get_origin(annotation)
    return (origin is typing.Union or origin is types.UnionType) and type(None) in typing.get_args(
        annotation
    )


def _check(name: str, schema: dict, value: Any, optional: bool) -> Any:
    if value is None:
        if optional:
            return None
        raise _tool_error(f"argument {name!r} must not be null")
    kind = schema["type"]
    if kind == "integer" and isinstance(value, float) and value.is_integer():
        value = int(value)  # JSON Schema: 2.0 is an integer
    bad = isinstance(value, bool) and kind != "boolean"
    if not isinstance(value, _JSON_TYPES[kind]) or bad:
        article = "an" if kind[0] in "aeiou" else "a"
        raise _tool_error(f"argument {name!r} must be {article} {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise _tool_error(f"argument {name!r} must be one of {schema['enum']!r}")
    return value


def _arguments(fn, args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise _tool_error("the arguments must be a JSON object")
    schema = describe(fn)["input_schema"]
    properties, required = schema["properties"], set(schema["required"])
    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise _tool_error(f"unknown argument(s): {', '.join(unknown)}")
    missing = sorted(required - set(args))
    if missing:
        raise _tool_error(f"missing required argument(s): {', '.join(missing)}")
    parameters = inspect.signature(fn).parameters
    hints = typing.get_type_hints(fn)
    call: dict[str, Any] = {}
    for name, prop in properties.items():
        parameter = parameters[name]
        has_default = parameter.default is not inspect.Parameter.empty
        optional = _is_optional(hints[name])
        if name in args:
            call[name] = _check(name, prop, args[name], optional)
        elif not has_default:
            call[name] = None  # optional, no default: absent means None
    return call


def _invoke(fn, context: Context, call: dict[str, Any]) -> Any:
    outcome = fn(context, **call)
    if inspect.isawaitable(outcome):

        async def wait():
            return await outcome

        return asyncio.run(wait())
    return outcome


def _execute(path: str, payload: dict, context: Context) -> dict:
    module = _load(path)
    if isinstance(payload.get("hook"), str):
        # A hook CollHive calls (never a tool): its one argument is the user's id; the result
        # is ignored (success is "it returned").
        fn = _find_hook(module, payload["hook"])
        args = payload.get("args")
        user_id = args.get("user_id") if isinstance(args, dict) else None
        if not isinstance(user_id, str) or not user_id:
            raise _tool_error("the hook's arguments must be {'user_id': <string>}")
        _invoke(fn, context, {"user_id": user_id})
        return {"ok": True, "result": None}
    fn = _find(module, payload["tool"])
    call = _arguments(fn, payload.get("args", {}))
    result = _invoke(fn, context, call)
    try:
        result = json.loads(json.dumps(result, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"the tool returned a value that is not JSON-serialisable "
            f"(type {type(result).__name__}): {exc}"
        ) from None
    return {"ok": True, "result": result}


def _unique_key(key: str, used: set[str]) -> str:
    if key not in used:
        return key
    n = 2
    while f"{key}#{n}" in used:
        n += 1
    return f"{key}#{n}"


def _scrub(value: Any) -> Any:
    """A scrubbed copy, built iteratively (no recursion limit on deep nesting).
    A key that collides after scrubbing becomes ``key#2``, ``key#3``..."""
    root: list[Any] = [None]
    stack: list[tuple[Any, Any, Any]] = [(value, root, 0)]
    while stack:
        item, parent, slot = stack.pop()
        if isinstance(item, str):
            parent[slot] = scrub_text(item)
        elif isinstance(item, list):
            new_list: list[Any] = [None] * len(item)
            parent[slot] = new_list
            stack.extend((child, new_list, i) for i, child in enumerate(item))
        elif isinstance(item, dict):
            new_dict: dict[str, Any] = {}
            parent[slot] = new_dict
            pending = []
            for key, child in item.items():
                new_key = _unique_key(scrub_text(str(key)), set(new_dict))
                new_dict[new_key] = None
                pending.append((child, new_dict, new_key))
            stack.extend(reversed(pending))
        else:
            parent[slot] = item
    return root[0]


def _encode(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=True, allow_nan=False) + "\n").encode()


def _finish(
    document: dict, logs: LogBuffer, limit: int, files: list[dict] | None = None
) -> tuple[bytes, bool]:
    """(the line to write, ok). Never raises: the last resort is a crash document."""
    try:
        for field in ("result", "message", "type", "traceback"):
            if field in document:
                document[field] = _scrub(document[field])
        log_part = _scrub(logs.as_document())
        data = _encode({**document, **log_part})
        ok = bool(document["ok"])
        if len(data) <= limit:
            if ok and files:
                # After the size check: the files are bounded by their own limits.
                data = _encode({**document, **log_part, "files": files})
            return data, ok
        size = len(data)
        too_large = {"ok": False, "kind": "result_too_large", "bytes": size, "limit": limit}
        data = _encode({**too_large, **log_part})
        if len(data) > limit:
            dropped = len(logs.lines) + logs.dropped
            data = _encode({**too_large, "logs": [], "logs_dropped": dropped})
        return data, False
    except BaseException as exc:  # noqa: BLE001 - e.g. a result nested too deep to encode
        fallback = {
            "ok": False,
            "kind": "crash",
            "type": type(exc).__name__,
            "message": "the document could not be encoded (" + type(exc).__name__ + ")",
            "traceback": "",
            "logs": [],
        }
        return _encode(fallback), False


def _write(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        view = view[os.write(fd, view) :]


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def main(argv: list[str]) -> int:
    pid = os.getpid()
    real_stdout = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logs = LogBuffer()
    limit = DEFAULT_MAX_DOCUMENT_BYTES
    private = None
    context = None
    try:
        if len(argv) != 2:
            raise SystemExit("usage: python3 -m collhive._run <path-to-service.py>")
        raw = sys.stdin.buffer.read()
        sys.stdin = open(os.devnull)  # noqa: SIM115 - the payload is consumed; the author gets nothing
        payload = json.loads(raw, parse_constant=_reject_constant)
        named = isinstance(payload, dict) and (
            isinstance(payload.get("tool"), str) != isinstance(payload.get("hook"), str)
        )
        if not named:
            raise ValueError("the payload must be an object with a 'tool' name or a 'hook' name")
        raw_context = payload.get("context")
        limits = payload.get("limits")
        context = Context.from_payload(
            raw_context if isinstance(raw_context, dict) else {},
            logs,
            payload.get("files"),
            limits,
            payload.get("stream"),
        )
        set_secrets(context.scrub_list())
        wanted = limits.get("max_document_bytes") if isinstance(limits, dict) else None
        if isinstance(wanted, int) and not isinstance(wanted, bool) and wanted > 0:
            limit = wanted
        private = tempfile.mkdtemp(prefix="collhive-")
        os.chmod(private, 0o700)
        os.environ.update(HOME=private, TMPDIR=private)
        tempfile.tempdir = private
        document = _execute(os.path.abspath(argv[1]), payload, context)
    except BaseException as exc:  # noqa: BLE001 - every failure is reported as JSON
        document = _classify(exc)
    if os.getpid() != pid:  # a forked child of the author's code that came back here
        os._exit(0)
    if private:
        shutil.rmtree(private, ignore_errors=True)
    try:
        sent = context.sent_files() if context is not None and document.get("ok") else None
    except BaseException:  # noqa: BLE001 - never lose the document over the files
        sent = None
    data, ok = _finish(document, logs, limit, sent)
    code = 0 if ok else 1
    for stream in (sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    _write(real_stdout, data)
    # Not a return: a lingering non-daemon thread must not hold the call open.
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
