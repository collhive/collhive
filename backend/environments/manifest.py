"""An execution environment's synthesised ``tools/list`` manifest.

The ONE place the built-in tools are defined: their names
(``EnvironmentBuiltinTool``, ``backend/db/constants.py`` — a CHECK mirrors
the set), input schemas and MCP annotations. ``environment_manifest`` builds
the manifest every reader of an environment server's tools sees
(``backend.mcp_client.tool_resolver.resolve_server_manifest``, hence the
persona attachment, security profiles, ``check_tool_access``, the mutating
classification and the admin manifest view):

    session_start, session_end,          always
    <the declared tools, by position>,
    exec                                 only when exec_tool_enabled
    read_file, write_file,
    import_attachment                    always

Every entry carries ``annotations.readOnlyHint`` and ``destructiveHint`` —
``backend.mcp_client.mutating`` classifies a tool from them, and an
unclassified tool is refused under a read-only automation ceiling. "Read-only"
here means read-only towards the world outside the sandbox: starting a
session and reading its files changes nothing anyone else sees, so a
read-only automation may use them. ``session_end`` erases the session,
``write_file`` can overwrite and ``exec`` runs arbitrary commands: all three
are mutating and destructive.

Every built-in's description names the environment (its display name,
``{environment}`` in ``BUILTIN_TOOL_SPECS``), so a model offered two
environments — or a ``read_file`` of another server — can tell them apart.

Pure (no database): the caller passes the environment's settings and its
declared tools, ORM rows or anything with the same attributes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from backend.db.constants import EnvironmentBuiltinTool

_NO_ARGS: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}

_PATH_DESCRIPTION = (
    "A path inside the session's working directory /work, relative to it "
    "(e.g. 'out/result.txt'). Paths outside /work are refused."
)

#: name -> (description, input schema, readOnlyHint, destructiveHint). The
#: description's ``{environment}`` is the environment's display name.
BUILTIN_TOOL_SPECS: dict[EnvironmentBuiltinTool, tuple[str, dict[str, Any], bool, bool]] = {
    EnvironmentBuiltinTool.SESSION_START: (
        "Start the session of the «{environment}» environment now, or reuse the one already "
        "running, and return its idle timeout and maximum lifetime. Optional: the first call "
        "to any tool of this environment starts the session on its own. It returns once the "
        "environment is ready. The session keeps its files under /work and its state across "
        "turns until session_end, or until it is idle too long (it then ends and its files "
        "are gone).",
        _NO_ARGS,
        True,
        False,
    ),
    EnvironmentBuiltinTool.SESSION_END: (
        "End the session of the «{environment}» environment and erase it, files included. "
        "Call it when the work in the environment is finished; a later call to any of its "
        "tools starts a new, empty session.",
        _NO_ARGS,
        False,
        False,
    ),
    EnvironmentBuiltinTool.EXEC: (
        "Run a shell command (/bin/sh -c) in the «{environment}» environment's working "
        "directory /work and return its exit_code, stdout, stderr, truncated and timed_out. "
        "A command that runs past its timeout or writes too much output is stopped, and so "
        "is every other process your commands started in the sandbox, background processes "
        "included. Files the user attached to this message are in /work/in. To give the "
        "user a file, write it to /work/out: it is delivered with your answer (with the "
        "run's output, in an automation).",
        {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to run."}
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        False,
        False,
    ),
    EnvironmentBuiltinTool.READ_FILE: (
        "Read a text file from the «{environment}» environment's working directory /work "
        "(a long file is cut; 'truncated' says so). Files the user attached to this "
        "message are in /work/in.",
        {
            "type": "object",
            "properties": {"path": {"type": "string", "description": _PATH_DESCRIPTION}},
            "required": ["path"],
            "additionalProperties": False,
        },
        True,
        False,
    ),
    EnvironmentBuiltinTool.WRITE_FILE: (
        "Write a text file into the «{environment}» environment's working directory "
        "/work, replacing it if it exists (missing parent directories are created). To "
        "give the user a file, write it to /work/out: it is delivered with your answer "
        "(with the run's output, in an automation).",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": _PATH_DESCRIPTION},
                "content": {"type": "string", "description": "The file's full text."},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        False,
        True,
    ),
    EnvironmentBuiltinTool.IMPORT_ATTACHMENT: (
        "Copy one of the files attached in this conversation into the «{environment}» "
        "environment's /work/in, by its <attachment:N> token (the exact string listed with "
        "the message). Files attached to the current message are copied in automatically; "
        "use this for a file from an earlier message. Without 'path' the file keeps its own "
        "name (a taken name gets a number: 'name (2).ext'); 'path' is a path under /work/in. "
        "Returns where the file is.",
        {
            "type": "object",
            "properties": {
                "attachment": {
                    "type": "string",
                    "description": "The attachment's token, exactly as listed: <attachment:N>.",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Optional destination under /work/in (relative to it, or absolute)."
                    ),
                },
            },
            "required": ["attachment"],
            "additionalProperties": False,
        },
        False,
        False,
    ),
}

#: Every name a declared tool may never take — reserved even while ``exec``
#: is off, so turning it on never collides with a declared tool.
RESERVED_TOOL_NAMES: frozenset[str] = frozenset(str(name) for name in EnvironmentBuiltinTool)

_LEADING = (EnvironmentBuiltinTool.SESSION_START, EnvironmentBuiltinTool.SESSION_END)
_TRAILING = (
    EnvironmentBuiltinTool.READ_FILE,
    EnvironmentBuiltinTool.WRITE_FILE,
    EnvironmentBuiltinTool.IMPORT_ATTACHMENT,
)


class DeclaredTool(Protocol):
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    destructive: bool
    position: int


#: The manifest entry key that names the inputs a tool takes as secrets (the employee types them in
#: an ``ask_user`` secret question; the model never sees the value). Present only on a tool that
#: declares one, and read by the run's registration (a secret question needs a tool that takes
#: one) and the admin views; the schema the model gets has no such keyword.
SECRET_INPUTS_KEY = "x-collhive-secret-inputs"


def _entry(
    name: str,
    description: str,
    schema: dict[str, Any],
    read_only: bool,
    destructive: bool,
    secret_inputs: list[str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name,
        "description": description,
        "inputSchema": schema,
        "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive},
    }
    if secret_inputs:
        entry[SECRET_INPUTS_KEY] = list(secret_inputs)
    return entry


def _builtin(name: EnvironmentBuiltinTool, environment: str) -> dict[str, Any]:
    description, schema, read_only, destructive = BUILTIN_TOOL_SPECS[name]
    return _entry(
        str(name), description.format(environment=environment), schema, read_only, destructive
    )


#: Keywords CollHive keeps on a stored input schema for its own use (e.g.
#: ``x-collhive-allow-leading-dash``). They are stripped from
#: the schema the manifest hands to the model: they describe how CollHive
#: renders a value, not what the model should send.
COLLHIVE_KEYWORD_PREFIX = "x-collhive-"
#: The property keyword that marks a string input as a SECRET: its value is never written by the
#: model but typed by the employee in an ``ask_user`` secret question, and reaches the tool on its
#: stdin, never argv, the environment or a file. Definition schema 6 / context API 7.
SECRET_KEYWORD = "x-collhive-secret"


#: Constraints a secret input may not carry: a validation error would quote or hint at the value.
SECRET_FORBIDDEN_KEYWORDS = ("minLength", "maxLength", "pattern", "format")


def declared_secret_inputs(schema: Any) -> list[str]:
    """The names of *schema*'s properties that carry ``x-collhive-secret: true``, sorted."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return []
    return sorted(
        name
        for name, prop in properties.items()
        if isinstance(prop, dict) and prop.get(SECRET_KEYWORD) is True
    )


def model_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """*schema* without any ``x-collhive-*`` keyword, at the top level or on a
    property. A copy: the stored schema is left as it is."""

    def clean(obj: Any) -> Any:
        if not isinstance(obj, dict):
            return obj
        return {k: v for k, v in obj.items() if not k.startswith(COLLHIVE_KEYWORD_PREFIX)}

    out = clean(schema)
    properties = out.get("properties") if isinstance(out, dict) else None
    if isinstance(properties, dict):
        out["properties"] = {name: clean(prop) for name, prop in properties.items()}
    return out


def takes_secrets(
    input_schemas: Iterable[Any], settings: Iterable[Mapping[str, Any]] | None = None
) -> bool:
    """Whether a workspace TAKES SECRETS: any of its declared tools (their *input_schemas*) has a
    secret input, or its stored settings declaration (*settings*, the canonical dicts) has a
    ``secret`` setting. The one place the rule is decided. A workspace that takes secrets offers
    no model-written code: the command tool stays off, ``write_file`` is not offered, helpers are
    neither synced nor saved (validation on save and import, the manifest, and again at
    dispatch)."""
    return any(declared_secret_inputs(schema) for schema in input_schemas) or any(
        s.get("type") == "secret" for s in settings or ()
    )


def environment_manifest(
    *,
    display_name: str,
    exec_tool_enabled: bool,
    tools: Iterable[DeclaredTool],
    settings: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The environment's ``tools/list``-shaped manifest (see the module
    docstring for its order, annotations and descriptions)."""
    tools = list(tools)
    # No model-written code where a secret is delivered, whatever the stored flag says.
    secret_workspace = takes_secrets((t.input_schema for t in tools), settings)
    entries = [_builtin(name, display_name) for name in _LEADING]
    for tool in sorted(tools, key=lambda t: t.position):
        entries.append(
            _entry(
                tool.name,
                tool.description,
                model_input_schema(tool.input_schema),
                tool.read_only,
                tool.destructive,
                declared_secret_inputs(tool.input_schema),
            )
        )
    if exec_tool_enabled and not secret_workspace:
        entries.append(_builtin(EnvironmentBuiltinTool.EXEC, display_name))
    entries.extend(
        _builtin(name, display_name)
        for name in _TRAILING
        if not (secret_workspace and name == EnvironmentBuiltinTool.WRITE_FILE)
    )
    return {"tools": entries}
