"""Reading and validating a service's list-mode output.

Pure and database-free. The orchestrator's extraction job runs the shim's list
mode in a sandbox (``python3 -m collhive._list`` / ``node list.mjs``) and hands
the exit code, stdout and stderr here. What comes back is author-controlled:
the shim refuses only what it cannot express, the backend validates the
result - every bound below is the backend's, none is trusted from the shim.

``interpret_list_output`` returns the tools to store (``{name, description,
input_schema, read_only, destructive}``) or raises ``ToolExtractionError``
whose message is ONE LINE, bounded, and fit for an admin (it comes from
author code: it is shown to admins only, never to the model or an employee).

The tool rules are those of an environment's declared tools, reused: the name
pattern, the reserved built-in names, ``ENVIRONMENT_MAX_TOOLS``, unique names,
``read_only`` and ``destructive`` never both, and the input schema through
``validation.validate_input_schema`` - the shims emit exactly its shape
(``type: object`` with ``properties`` / ``required`` / ``additionalProperties:
false``; per property ``type`` / ``description`` / ``enum`` / ``default``).
One adaptation at the boundary: a service has no argv, so the environment rule
that refuses a string default or allowed value starting with ``-`` (the
renderer would refuse it at call time) does not apply; it is validated with
the ``x-collhive-allow-leading-dash`` keyword added to such a property, on a
copy - the stored schema is the shim's.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from backend.constants import (
    ENVIRONMENT_MAX_TOOLS,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_LISTING_CONTEXT_APIS,
    SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS,
    SERVICE_MCP_TOOL_NAME_PATTERN,
    SERVICE_REVISION_ERROR_MAX_CHARS,
    SERVICE_REVISION_STDERR_TAIL_CHARS,
    SERVICE_SECRET_MIN_CONTEXT_API,
    SERVICE_TOOL_DESCRIPTION_MAX_CHARS,
    SERVICE_TOOL_LIST_MAX_BYTES,
    SERVICE_TOOL_SCHEMA_MAX_BYTES,
)
from backend.db.constants import ServiceRuntime
from backend.environments.manifest import (
    RESERVED_TOOL_NAMES,
    SECRET_FORBIDDEN_KEYWORDS,
    declared_secret_inputs,
)
from backend.environments.validation import (
    ALLOW_LEADING_DASH_KEYWORD,
    EnvironmentDefinitionError,
    validate_input_schema,
)

_TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MCP_TOOL_NAME_RE = re.compile(SERVICE_MCP_TOOL_NAME_PATTERN)
_TOO_DEEP = "is nested too deeply."
_TOOL_KEYS = frozenset({"name", "description", "input_schema", "read_only", "destructive", "line"})


class ToolExtractionError(Exception):
    """The extraction failed; ``str()`` is the one-line reason."""


def one_line(text: str, limit: int = SERVICE_REVISION_ERROR_MAX_CHARS) -> str:
    """*text* on one line (whitespace runs collapsed, NUL and other control
    characters dropped), clipped to *limit* characters with an ellipsis."""
    cleaned = "".join(ch if ch.isprintable() or ch.isspace() else " " for ch in text)
    flat = " ".join(cleaned.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def stderr_tail(stderr: str) -> str:
    """The end of *stderr*, one line, bounded - where a crash message sits."""
    flat = one_line(stderr, limit=10**9)
    if len(flat) <= SERVICE_REVISION_STDERR_TAIL_CHARS:
        return flat
    return "…" + flat[-SERVICE_REVISION_STDERR_TAIL_CHARS:]


def _failure(summary: str, stderr: str = "") -> ToolExtractionError:
    tail = stderr_tail(stderr)
    text = f"{summary} (stderr: {tail})" if tail else summary
    return ToolExtractionError(one_line(text))


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _parse_document(stdout: str) -> Any:
    try:
        return json.loads(stdout, parse_constant=_refuse_constant)
    except RecursionError:
        raise ToolExtractionError("The tool listing is nested too deeply to read.") from None
    except ValueError:
        return None


#: The hooks a service may declare (the shims' ``forget_user``); the only one there is.
HOOK_FORGET_USER = "forget_user"
KNOWN_HOOKS = frozenset({HOOK_FORGET_USER})


@dataclass(frozen=True)
class ListedService:
    """What a finished list-mode run found: the tools to store, and the hooks the service
    declares (CollHive calls them; they are never tools). A stdio MCP service has no hooks."""

    tools: list[dict[str, Any]]
    hooks: list[str]


def validate_hooks(hooks: Any) -> list[str]:
    """The hooks the shim reported, as a sorted list of known names. A shim older than hooks
    reports none (absent is empty); anything else that is not a list of known names is refused."""
    if hooks is None:
        return []
    if (
        not isinstance(hooks, list)
        or not all(isinstance(h, str) for h in hooks)
        or len(set(hooks)) != len(hooks)
    ):
        raise ToolExtractionError("The tool listing's 'hooks' must be a list of distinct names.")
    unknown = sorted(set(hooks) - KNOWN_HOOKS)
    if unknown:
        raise ToolExtractionError(
            one_line(f"The service declares an unknown hook: {unknown[0]!r}.")
        )
    return sorted(hooks)


def interpret_list_output(
    *, runtime: str, exit_code: int | None, stdout: str, stderr: str
) -> list[dict[str, Any]]:
    """The validated tools of a finished list-mode run (see ``interpret_list``)."""
    return interpret_list(runtime=runtime, exit_code=exit_code, stdout=stdout, stderr=stderr).tools


def interpret_list(
    *, runtime: str, exit_code: int | None, stdout: str, stderr: str
) -> ListedService:
    """The validated tools and hooks of a finished list-mode run. ``ToolExtractionError``
    with the first problem found: a reported ``error`` document; no document;
    or the first tool/field violation, naming both."""
    if len(stdout.encode(errors="replace")) > SERVICE_TOOL_LIST_MAX_BYTES:
        raise _failure(
            f"The tool listing is larger than {SERVICE_TOOL_LIST_MAX_BYTES} bytes.", stderr
        )
    # The shim writes its document LAST, as one line. Anything before it is
    # noise the author's code (or a child process / native addon holding the
    # same file descriptor) wrote to stdout: only the last non-empty line counts.
    lines = [line for line in stdout.splitlines() if line.strip()]
    document = _parse_document(lines[-1].strip()) if lines else None
    if isinstance(document, dict) and isinstance(document.get("error"), str):
        # The shim reports a load failure (a syntax error, an unsupported
        # parameter type, a refused option) as a document with `error`.
        raise ToolExtractionError(one_line(document["error"]))
    if exit_code != 0:
        raise _failure(
            f"The tool listing exited with code {exit_code} and no error report.", stderr
        )
    if not isinstance(document, dict):
        raise _failure("The tool listing is not a JSON document.", stderr)
    if document.get("context_api") not in SERVICE_LISTING_CONTEXT_APIS:
        raise _failure(
            f"The tool listing is for context API {document.get('context_api')!r}, "
            f"not {SERVICE_CONTEXT_API_VERSION}."
        )
    if document.get("runtime") != runtime:
        raise _failure(f"The tool listing is for runtime {document.get('runtime')!r}.")
    mcp = runtime == ServiceRuntime.STDIO_MCP
    tools = validate_tools(document.get("tools"), mcp=mcp)
    _check_secret_inputs(tools, document.get("context_api"), mcp=mcp)
    # A stdio MCP server has no CollHive SDK, so no hook, whatever its listing says.
    return ListedService(tools=tools, hooks=[] if mcp else validate_hooks(document.get("hooks")))


def _check_secret_inputs(tools: list[dict[str, Any]], context_api: Any, *, mcp: bool) -> None:
    """A tool that takes a secret needs context API 7 (an older shim cannot deliver it), and a
    stdio MCP server takes none (a server's own schema is not CollHive's to read secrets from)."""
    for tool in tools:
        secrets = declared_secret_inputs(tool.get("input_schema"))
        if not secrets:
            continue
        if mcp:
            raise _bad(
                repr(tool["name"]),
                "input_schema",
                f"the input {secrets[0]!r} is marked secret, which a stdio MCP server cannot take.",
                tool.get("line"),
            )
        properties = tool["input_schema"].get("properties", {})
        for secret in secrets:
            for keyword in SECRET_FORBIDDEN_KEYWORDS:
                if keyword in properties[secret]:
                    raise _bad(
                        repr(tool["name"]),
                        "input_schema",
                        f"the secret input {secret!r} cannot have '{keyword}': a refusal of the "
                        "value would hint at it.",
                        tool.get("line"),
                    )
        if not isinstance(context_api, int) or context_api < SERVICE_SECRET_MIN_CONTEXT_API:
            raise _bad(
                repr(tool["name"]),
                "input_schema",
                f"the input {secrets[0]!r} is a secret, which needs context API "
                f"{SERVICE_SECRET_MIN_CONTEXT_API}.",
                tool.get("line"),
            )


def _bad(tool: str, field: str, message: str, line: Any = None) -> ToolExtractionError:
    """The refusal of one tool's field. *line* is the line the shim saw the tool
    defined on (author-controlled: used only when it is a positive integer)."""
    where = (
        f" (line {line})"
        if isinstance(line, int) and not isinstance(line, bool) and line > 0
        else ""
    )
    return ToolExtractionError(one_line(f"tool {tool}: {field}: {message}{where}"))


def _label(index: int, entry: Any) -> str:
    name = entry.get("name") if isinstance(entry, dict) else None
    return repr(name) if isinstance(name, str) else f"#{index + 1}"


def _allowing_leading_dash(schema: dict[str, Any]) -> dict[str, Any]:
    adapted = copy.deepcopy(schema)
    properties = adapted.get("properties")
    if isinstance(properties, dict):
        for prop in properties.values():
            if isinstance(prop, dict) and prop.get("type") == "string":
                prop[ALLOW_LEADING_DASH_KEYWORD] = True
    return adapted


def _validate_mcp_schema(schema: dict[str, Any]) -> None:
    """An MCP server's own JSON Schema: kept exactly as the server sent
    it (``$schema``, arrays, nested objects, ``anyOf``... - every real server uses some of
    it), so only what CollHive itself relies on is checked: an object schema whose
    ``properties`` and ``required`` have the right shape. The server validates the values
    it is called with."""
    if schema.get("type") != "object":
        raise EnvironmentDefinitionError(
            "input_schema_invalid", "input_schema", 'The input schema must have "type": "object".'
        )
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or not all(isinstance(k, str) for k in properties):
        raise EnvironmentDefinitionError(
            "input_schema_invalid",
            "input_schema",
            "The input schema's 'properties' must be an object.",
        )
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise EnvironmentDefinitionError(
            "input_schema_invalid",
            "input_schema",
            "The input schema's 'required' must be a list of names.",
        )


def validate_tools(tools: Any, *, mcp: bool = False) -> list[dict[str, Any]]:
    """The tool list the shim reported, validated; the entries to store.
    ``ToolExtractionError`` naming the first tool and field that fail.

    *mcp* (a stdio MCP service): the tools are an existing server's. Names, descriptions,
    flags, sizes and storability are judged exactly as for code, but the input schema is
    the server's own JSON Schema (``_validate_mcp_schema``), not the code shims' small
    dialect."""
    if not isinstance(tools, list):
        raise ToolExtractionError("The tool listing has no 'tools' list.")
    if not tools:
        raise ToolExtractionError(
            "The server lists no tools."
            if mcp
            else "The service defines no tools: decorate a function with @tool (Python) or "
            "export a tool(...) (Node.js)."
        )
    if len(tools) > ENVIRONMENT_MAX_TOOLS:
        raise ToolExtractionError(
            f"The service defines {len(tools)} tools; at most {ENVIRONMENT_MAX_TOOLS} are allowed."
        )
    stored: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(tools):
        label = _label(index, entry)
        if not isinstance(entry, dict):
            raise _bad(label, "tool", "is not an object.")
        line = entry.get("line")
        unknown = sorted(set(entry) - _TOOL_KEYS)
        if unknown:
            raise _bad(label, unknown[0], "is not a field of a tool.", line)
        name = entry.get("name")
        if not isinstance(name, str):
            raise _bad(label, "name", "must be a string.", line)
        # A stdio MCP service names its tools as the server does; the model-facing name is
        # made unique per server by the persona's tool registration (a server-id
        # discriminator when two attached servers publish one name), so even an
        # environment's built-in names are fine here.
        if not mcp and name in RESERVED_TOOL_NAMES:
            raise _bad(
                label,
                "name",
                f"is a built-in tool name ({', '.join(sorted(RESERVED_TOOL_NAMES))}); "
                "choose another.",
                line,
            )
        if mcp and not _MCP_TOOL_NAME_RE.fullmatch(name):
            raise _bad(
                label,
                "name",
                "is not a valid tool name (letters, digits, '_' and '-', 1 to 64 characters).",
                line,
            )
        if not mcp and not _TOOL_NAME_RE.fullmatch(name):
            raise _bad(
                label,
                "name",
                "is not a valid tool name (lower-case letters, digits and '_', starting "
                "with a letter, at most 64 characters).",
                line,
            )
        if name in seen:
            raise _bad(label, "name", "is used by another tool.", line)
        seen.add(name)
        description = entry.get("description")
        if not isinstance(description, str) or not description.strip():
            raise _bad(
                label,
                "description",
                "must not be empty (the server gave the tool no description)."
                if mcp
                else "must not be empty (give the function a docstring).",
                line,
            )
        limit = (
            SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS if mcp else SERVICE_TOOL_DESCRIPTION_MAX_CHARS
        )
        if len(description) > limit:
            raise _bad(
                label,
                "description",
                f"is longer than {limit} characters.",
                line,
            )
        for flag in ("read_only", "destructive"):
            if not isinstance(entry.get(flag), bool):
                raise _bad(label, flag, "must be true or false.", line)
        if entry["read_only"] and entry["destructive"]:
            raise _bad(label, "read_only", "a tool cannot be both read-only and destructive.", line)
        schema = entry.get("input_schema")
        if not isinstance(schema, dict):
            raise _bad(label, "input_schema", "must be an object.", line)
        try:
            size = len(json.dumps(schema).encode(errors="replace"))
        except RecursionError:
            raise _bad(label, "input_schema", _TOO_DEEP, line) from None
        except (TypeError, ValueError):
            raise _bad(label, "input_schema", "is not JSON.", line) from None
        if size > SERVICE_TOOL_SCHEMA_MAX_BYTES:
            raise _bad(
                label,
                "input_schema",
                f"is larger than {SERVICE_TOOL_SCHEMA_MAX_BYTES} bytes.",
                line,
            )
        try:
            if mcp:
                _validate_mcp_schema(schema)
            else:
                validate_input_schema(_allowing_leading_dash(schema), "input_schema")
        except EnvironmentDefinitionError as exc:
            raise _bad(label, exc.field or "input_schema", exc.message, line) from exc
        except RecursionError:
            raise _bad(label, "input_schema", _TOO_DEEP, line) from None
        stored.append(
            {
                "name": name,
                "description": description,
                "input_schema": schema,
                "read_only": entry["read_only"],
                "destructive": entry["destructive"],
            }
        )
    _check_storable(stored)
    return stored


def _contains_nul(value: Any) -> bool:
    """Whether any string in *value* (keys included) holds a NUL character.
    Looks at the strings themselves, not their JSON text (a literal backslash
    followed by ``u0000`` is not a NUL). Iterative: the schemas can be deep."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _check_storable(tools: list[dict[str, Any]]) -> None:
    """Postgres JSONB holds neither NUL nor a lone surrogate; author text can
    carry both. Refuse the listing rather than fail the write."""
    if _contains_nul(tools):
        raise ToolExtractionError("A tool's text contains a NUL character.")
    try:
        json.dumps(tools, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise ToolExtractionError("A tool's text contains an invalid Unicode character.") from None
    except RecursionError:
        raise ToolExtractionError("A tool's schema is " + _TOO_DEEP.rstrip(".") + ".") from None
