"""The ``tool`` decorator and the signature -> JSON Schema extraction.

Nothing here imports CollHive's backend: this file runs inside a sandbox.
"""

from __future__ import annotations

import inspect
import os
import re
import sys
import types
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Union

CONTEXT_API = 8


def allow_helper_imports(path: str) -> None:
    """Make the helper files beside the entry file importable: its folder goes at the END of
    ``sys.path`` (context API 6), so a helper module can never shadow the standard library or
    the ``collhive`` shim, and ``import helper_module`` finds a file of the service's
    ``helpers``."""
    folder = os.path.dirname(os.path.abspath(path))
    if folder not in sys.path:
        sys.path.append(folder)


_MARK = "__collhive_tool__"
_HOOK_MARK = "__collhive_hook__"
#: The hooks a service may declare (CollHive calls them; the model never sees them).
HOOK_FORGET_USER = "forget_user"
_BASE_TYPES: dict[type, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}


ATTACHMENT_KEYWORD = "x-collhive-attachment"
ATTACHMENT_HINT = (
    "A file from the conversation: pass its <attachment:N> token exactly as listed "
    "with the message."
)


class _AttachmentMarker:
    """The metadata ``Attachment`` carries; it only marks a string parameter."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "Attachment"


#: A string parameter that takes an ``<attachment:N>`` token of a file in the
#: conversation; read its bytes with ``context.read_file(value)``.
Attachment = Annotated[str, _AttachmentMarker()]


SECRET_KEYWORD = "x-collhive-secret"
SECRET_HINT = (
    "A secret the user types: ask for it first (ask_user with secret) and pass exactly the "
    "secret:N it returns."
)


class _SecretMarker:
    """The metadata ``Secret`` carries; it only marks a string parameter."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "Secret"


#: (context API 7) A string parameter that takes a secret the employee typed into a question the
#: model asked: the model never sees its value. The parameter holds the REAL value when the tool
#: runs, and ``context.secret_origin(name)`` the site it was asked for. Never log or return it:
#: CollHive replaces any exact occurrence in the result with ``[secret]``, but a tool that sends
#: it anywhere is the one that decides where.
Secret = Annotated[str, _SecretMarker()]


def _strip_annotated(annotation: Any) -> tuple[Any, bool, bool]:
    """(the type inside any ``Annotated[...]``, whether it carried ``Attachment``, whether it
    carried ``Secret``)."""
    marked = False
    secret = False
    while typing.get_origin(annotation) is Annotated:
        inner, *extras = typing.get_args(annotation)
        marked = marked or any(isinstance(extra, _AttachmentMarker) for extra in extras)
        secret = secret or any(isinstance(extra, _SecretMarker) for extra in extras)
        annotation = inner
    return annotation, marked, secret


class ToolError(Exception):
    """Raise this from a tool for a failure the model should see and may act
    on (a missing file, a bad id). Any other exception is an internal error."""


class CredentialRejected(Exception):
    """Raise this when the target system refuses the employee's credential (a
    failed logon, an HTTP 401). CollHive then asks the employee to replace the
    credential (or, for OAuth, to consent again) instead of showing a failure."""


class ToolDefinitionError(Exception):
    """A tool the shim cannot describe; the message names the function."""


@dataclass(frozen=True)
class ToolMarker:
    read_only: bool
    destructive: bool


def tool(fn: Callable | None = None, *, read_only: bool = False, destructive: bool = False):
    """Mark a function as a tool. Usable as ``@tool`` and ``@tool(read_only=True)``."""
    for label, value in (("read_only", read_only), ("destructive", destructive)):
        if not isinstance(value, bool):
            raise TypeError(f"tool({label}=...) must be True or False, got {value!r}")
    if read_only and destructive:
        raise ValueError("a tool cannot be both read_only and destructive")

    def mark(target: Callable) -> Callable:
        if not inspect.isfunction(target):
            raise TypeError(f"@tool applies to a function, got {target!r}")
        if hook_of(target) is not None:
            raise TypeError(f"{target.__name__!r} is a hook (@forget_user); a hook is never a tool")
        setattr(target, _MARK, ToolMarker(read_only, destructive))
        return target

    return mark(fn) if fn is not None else mark


def is_tool(obj: Any) -> bool:
    return inspect.isfunction(obj) and isinstance(getattr(obj, _MARK, None), ToolMarker)


def forget_user(fn: Callable) -> Callable:
    """Declare the function CollHive calls when an employee is deleted, so the service can
    remove that employee's data from its own storage (``/data``):

        @forget_user
        def forget(context, user_id: str) -> None:
            ...

    At most one per service. It is NOT a tool: the model never sees it and no persona can
    call it. It may run more than once for one employee (a failed run is retried), so it must be
    idempotent, and it must delete every record of that user. Raise any exception to have the
    call retried later."""
    if not inspect.isfunction(fn):
        raise TypeError(f"@forget_user applies to a function, got {fn!r}")
    if is_tool(fn):
        raise TypeError(f"{fn.__name__!r} is a tool (@tool); a hook is never a tool")
    setattr(fn, _HOOK_MARK, HOOK_FORGET_USER)
    return fn


def hook_of(obj: Any) -> str | None:
    """The hook a function was declared as (``"forget_user"``), else None."""
    if not inspect.isfunction(obj):
        return None
    value = getattr(obj, _HOOK_MARK, None)
    return value if isinstance(value, str) else None


def check_hook(fn: Callable) -> None:
    """The signature rule of a hook: ``(context, user_id: str)`` and nothing else.
    ``ToolDefinitionError`` naming the function when it does not hold."""
    params = list(inspect.signature(fn).parameters.values())
    ok = (
        len(params) == 2
        and [p.name for p in params] == ["context", "user_id"]
        and all(
            p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.POSITIONAL_ONLY)
            for p in params
        )
    )
    if not ok:
        raise ToolDefinitionError(
            f"hook {fn.__name__!r}: the signature must be (context, user_id: str)"
        )


# --- the schema ---------------------------------------------------------------------------


def _fail(fn: Callable, param: str | None, why: str) -> ToolDefinitionError:
    where = f"tool {fn.__name__!r}" + (f", parameter {param!r}" if param else "")
    return ToolDefinitionError(f"{where}: {why}")


def _scalar(fn: Callable, param: str, annotation: Any) -> dict[str, Any]:
    if annotation in _BASE_TYPES:
        return {"type": _BASE_TYPES[annotation]}
    if typing.get_origin(annotation) is Literal:
        values = list(typing.get_args(annotation))
        kinds = {type(v) for v in values}
        if not values or len(kinds) != 1 or next(iter(kinds)) not in _BASE_TYPES:
            raise _fail(
                fn,
                param,
                "Literal[...] must list values of one type (str, int, float or bool), "
                f"got {annotation!r}",
            )
        return {"type": _BASE_TYPES[next(iter(kinds))], "enum": values}
    raise _fail(
        fn,
        param,
        f"the annotation {annotation!r} is not supported; use str, int, float, bool, "
        "Literal[...] of one type, or one of those or None (X | None)",
    )


def _is_none_type(a: Any) -> bool:
    return a is type(None)


def _parameter(fn: Callable, param: inspect.Parameter, annotation: Any) -> tuple[dict, bool]:
    """(property schema, optional) for one parameter."""
    optional = False
    annotation, marked, secret = _strip_annotated(annotation)
    origin = typing.get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        members = typing.get_args(annotation)
        rest = [m for m in members if not _is_none_type(m)]
        if len(rest) != 1 or len(rest) == len(members):
            raise _fail(
                fn,
                param.name,
                f"the annotation {annotation!r} is not supported; a union must be "
                "exactly one type and None (X | None)",
            )
        optional = True
        annotation, inner_marked, inner_secret = _strip_annotated(rest[0])
        marked = marked or inner_marked
        secret = secret or inner_secret
    schema = _scalar(fn, param.name, annotation)
    if secret:
        if schema["type"] != "string" or "enum" in schema or marked:
            raise _fail(fn, param.name, "Secret applies to a plain string parameter only")
        if param.default is not inspect.Parameter.empty and param.default is not None:
            raise _fail(fn, param.name, "a Secret parameter cannot have a default value")
        schema[SECRET_KEYWORD] = True
    if marked:
        if schema["type"] != "string" or "enum" in schema:
            raise _fail(fn, param.name, "Attachment applies to a string parameter only")
        schema[ATTACHMENT_KEYWORD] = True
    if param.default is not inspect.Parameter.empty and param.default is not None:
        default = param.default
        allowed = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
        if type(default) not in allowed[schema["type"]] or (
            isinstance(default, float)
            and default in (float("inf"), float("-inf"), float("nan"))
            or default != default
        ):
            raise _fail(fn, param.name, f"the default {default!r} is not a valid {schema['type']}")
        if "enum" in schema and default not in schema["enum"]:
            raise _fail(fn, param.name, f"the default {default!r} is not one of the Literal values")
        schema["default"] = default
    return schema, optional


_ARGS_HEADER = re.compile(r"^(args|arguments|parameters)\s*:\s*$", re.IGNORECASE)
_ENTRY = re.compile(r"^(\*{0,2}\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$")
_SECTION = re.compile(r"^[A-Z][A-Za-z ]*:\s*$")


def _docstring(fn: Callable) -> tuple[str, dict[str, str]]:
    raw = inspect.getdoc(fn) or ""
    lines = raw.splitlines()
    paragraph: list[str] = []
    for line in lines:
        if not line.strip():
            if paragraph:
                break
            continue
        if _ARGS_HEADER.match(line.strip()) and not paragraph:
            break
        paragraph.append(line.strip())
    descriptions: dict[str, str] = {}
    in_args = False
    current: str | None = None
    entry_indent = 0
    for line in lines:
        stripped = line.strip()
        if not in_args:
            if _ARGS_HEADER.match(stripped) and not line[: len(line) - len(line.lstrip())]:
                in_args = True
            continue
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            break  # the next section (Returns:, Raises:, ...)
        if current is None or indent <= entry_indent:
            match = _ENTRY.match(stripped)
            if match:
                current = match.group(1).lstrip("*")
                entry_indent = indent
                descriptions[current] = match.group(2).strip()
                continue
        if current is not None:
            descriptions[current] = (descriptions[current] + " " + stripped).strip()
    return " ".join(paragraph), descriptions


def describe(fn: Callable) -> dict[str, Any]:
    """The list-mode entry of one decorated function:
    ``{name, description, input_schema, read_only, destructive}``."""
    marker: ToolMarker = getattr(fn, _MARK)
    description, arg_docs = _docstring(fn)
    if not description:
        raise _fail(fn, None, "it needs a docstring; its first paragraph is the tool description")
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception as exc:
        raise _fail(
            fn, None, f"an annotation cannot be resolved ({type(exc).__name__}: {exc})"
        ) from exc
    params = list(inspect.signature(fn).parameters.values())
    if not params or params[0].name != "context":
        raise _fail(
            fn, params[0].name if params else None, "the first parameter must be named 'context'"
        )
    if params[0].kind not in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.POSITIONAL_ONLY,
    ):
        raise _fail(fn, "context", "'context' must be the first positional parameter")
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in params[1:]:
        name = param.name
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            raise _fail(fn, f"*{name}", "*args is not supported")
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            raise _fail(fn, f"**{name}", "**kwargs is not supported")
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            raise _fail(fn, name, "keyword-only parameters are not supported; remove the '*'")
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise _fail(fn, name, "positional-only parameters are not supported; remove the '/'")
        if param.annotation is inspect.Parameter.empty or name not in hints:
            raise _fail(fn, name, "it has no type annotation")
        schema, optional = _parameter(fn, param, hints[name])
        if schema.get(ATTACHMENT_KEYWORD):
            doc = arg_docs.get(name)
            schema["description"] = f"{doc} {ATTACHMENT_HINT}" if doc else ATTACHMENT_HINT
        elif schema.get(SECRET_KEYWORD):
            doc = arg_docs.get(name)
            schema["description"] = f"{doc} {SECRET_HINT}" if doc else SECRET_HINT
        elif arg_docs.get(name):
            schema["description"] = arg_docs[name]
        properties[name] = schema
        if param.default is inspect.Parameter.empty and not optional:
            required.append(name)
    return {
        "name": fn.__name__,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "read_only": marker.read_only,
        "destructive": marker.destructive,
    }
