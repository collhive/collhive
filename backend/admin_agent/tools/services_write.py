"""Mutating Admin Control tools over services.

The Admin Assistant can do everything the Services pages can: create a service, edit its code,
packages, network allowlist, auth and settings, publish a version or roll back to an older one,
switch it on or off, delete it, retry a build or an extraction, set or clear a secret, change a
tool's live setting, read an MCP server's tools as the admin, run Try it (any tool, with the
admin's attached files), end a kept process and stop a warm container. Every tool is
``mutating=True``, so each goes through ``wrapper.run_admin_tool``'s confirm gate: nothing is
written until the admin approves it in the panel, and a decline (or the confirm timeout) means the
handler never runs. The tools that change what a person must judge - ``update_service`` (the code
and settings), ``publish_service_version``, ``rollback_service_version``, ``try_service_tool`` and
the secret and session tools - show a "What will change" card (``confirm_details``) first.

**A secret's value is typed into the chat** (decision 2026-11-03): ``set_service_secret`` and
the OAuth client secret of ``create_service`` / ``update_service`` take it as a ``secret_args``
field. The model necessarily sees it; it is kept out of the trace (only its length), the confirm
frame and the card (a length, not the value), the service layer never audits it, and once the
turn is over ``agent_ws`` scrubs it from the debug payloads, the answer and the stored prompt.

Each tool is a thin adapter over ``backend.services.tool_services`` / ``service_secrets`` /
``service_try`` (no write logic here); a ``ServiceError`` (a refused definition - its message names
the field and the rule -, a taken name, a missing id) becomes a clean ``error`` result in the
wrapper. Every success lands the admin on the page that shows the change (``on_success_ui``).
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools._runner_choice import (
    RUNNER_ID_RULE,
    SERVICE_SIZE_RULE,
    RunnerChoice,
    for_create,
    for_patch,
    runner_name,
    sizes_for_create,
    sizes_for_patch,
)
from backend.admin_agent.tools.execution_environments_write import (
    _FILES_RULES,
    _files_text,
)
from backend.admin_agent.tools.navigation import (
    ADMIN_PAGE_ROUTES,
    AdminPage,
    service_route,
)
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.constants import (
    SERVICE_CALL_FILES_MAX_BYTES,
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    service_max_concurrent_calls_allowed,
)
from backend.environments import helper_files as helper_rules
from backend.environments.files import human_size
from backend.schemas.execution_environments import EnvironmentBuildResponse  # noqa: F401
from backend.schemas.service_daemons import daemons_json
from backend.schemas.service_stream import stream_json
from backend.schemas.tool_services import (
    ServiceBuildResponse,
    ServiceContainerStopResponse,
    ServiceCreate,
    ServicePatch,
    ServiceResponse,
    ServiceRevisionSummary,
    ServiceTryFile,
    ServiceTryRequest,
)
from backend.services import admin_chat_files, service_secrets, service_try
from backend.services import tool_services as services
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails, approved_confirm_details
from backend.services.errors import ConflictError, NotFoundError, ValidationError

_LIST_ROUTE = ADMIN_PAGE_ROUTES[AdminPage.SERVICES]
# The page of the service a result names (by ``id`` or ``service_id``).
EDIT_ROUTE_TEMPLATE = _LIST_ROUTE + "/{}"
_PAGE_BY_ID = UiEffect(navigate=Ref("result.id", template=EDIT_ROUTE_TEMPLATE))
# A result that carries its own ``route`` (a service page on a given tab).
_PAGE_BY_ROUTE = UiEffect(navigate=Ref("result.route"))

#: Diff lines shown on a confirm card (the full diff is in the audit row).
_CARD_DIFF_LINES = 40

_CODE_RULES = (
    "The source is ONE file. Python: 'from collhive import tool', then "
    "'@tool(read_only=True)' (or destructive=True, or neither) on "
    '\'def name(context, p: str, q: int = 3, r: Literal["a","b"] = "a", s: float | None = None)\': '
    "the tool name is the function name, its description the docstring's first paragraph "
    "(parameter descriptions from a Google-style 'Args:' section), the input schema comes "
    "from the type hints (str, int, float, bool, X | None, Literal of one type; defaults); "
    "an undecorated function is private. Node.js: 'import { tool } from \"collhive\"' and "
    "'export const searchFiles = tool({ description, readOnly, destructive, parameters: "
    '{ share: { type: "string", description }, ... } }, async (context, args) => ...)\' '
    "(a parameter is required unless it has a default or optional: true). The function "
    "returns JSON-serialisable data; raise ToolError('message') for a failure the model should "
    "see and CredentialRejected('...') when the target refuses the employee's credential. "
    "'context' has context.user (id, email, display_name), context.credential "
    "(the employee's own credential; .basic() splits user:password), context.oauth_token "
    "(Node: context.oauthToken), context.secrets['NAME'] (the service's own secrets, set by "
    "the admin, or you for them with set_service_secret), "
    "context.settings['NAME'] (the values the admin sets in Studio for the settings the "
    "definition declares, typed as declared; context API 8, and a declared secret setting is "
    "read as context.secrets['NAME']), "
    "context.log(message) (visible to the admin only in Try it) and context.call_id. "
    "Files: a tool takes a file as a str parameter marked 'file: Attachment' (Python: 'from "
    "collhive import Attachment'; Node: 'attachment(\"description\")' in parameters), which "
    "receives an <attachment:N> token; context.read_file(ref) returns its bytes (Node: "
    "context.readFile), context.file_info(ref) its name, content_type and size, and "
    "context.send_file(name, data: bytes, content_type=None) (Node: context.sendFile) sends the "
    "employee a file with the answer, only if the call succeeds (at most 10 files and 16 MiB "
    "each way per call). Live view: in a tool the definition's stream block (or the Live view "
    "switch) turns on, context.stream_frame(jpeg_bytes) (Node: context.streamFrame) shows the "
    "employee a picture and context.stream_text(line) (Node: context.streamText) a one-line "
    "status while the call runs. Neither ever raises; with the live view off, or no viewer, they "
    "do nothing, so never rely on them; the read-only context.streaming (context API 5) says "
    "whether this call may stream (true even with nobody watching; code that reads it "
    "directly must declare context API 5, code that falls back when it is missing may keep an "
    "older API and should then assume the call may stream), "
    "so check it before work that exists only for the live view. "
    "A frame must be a JPEG (anything else is dropped), and a "
    "status line is scrubbed of the call's secrets and cut at 300 characters. "
    "A tool that writes anywhere (an upload, an email) must not be marked "
    "read_only: employees are asked before it runs. Raise CredentialRejected BEFORE any side "
    "effect: it is never retried with the same credential. "
    "A service with its persistent data folder on (storage_enabled) finds it at the path in the "
    "COLLHIVE_DATA_DIR environment variable (os.environ / process.env), shared by EVERY "
    "employee's calls and kept across versions: keep each employee's files apart by "
    "context.user.id, and create files group-writable only through the default umask (never "
    "chmod 600). "
    "A service that keeps per-employee data in that folder should declare ONE hook CollHive "
    "calls when an employee is deleted: Python '@forget_user' (from collhive import forget_user) "
    "on 'def forget(context, user_id: str) -> None', Node 'export const forget = "
    "forgetUser(async (context, userId) => {...})'. It is not a tool, may run more than once "
    "(be idempotent) and must delete every record of that user; context.user has only the id "
    "there. "
    "Helper files: a python or node service may carry text helper files beside its entry file "
    "(a module the source imports: Python 'import helper_module', Node 'import \"./helper.mjs\"'); "
    "see list_service_helper_files, write_service_helper_file. "
    "Never put a password, key or token in the source or a helper file. "
)

_SERVICE_FILES_RULES = (
    "A python or node service (not stdio_mcp) may also carry the build-time files below, for "
    "something apt, pip and npm cannot provide (a source archive, a model): " + _FILES_RULES
)

_STREAM_RULES = (
    "A python or node service (not stdio_mcp) may show the employee a live view of a running "
    "call (JPEG frames and short status lines the tool sends while it runs; off unless asked "
    "for). stream is {tools: [tool names that stream], kinds: ['video', 'text']} and rides with "
    "the version like the code (every name must be a tool the code defines, or the build fails; "
    "null removes it); stream_max_fps (1 to 30, default 10) and stream_max_frame_bytes (16384 "
    "to 2097152, default 524288) limit what a streaming tool may send and take effect "
    "immediately. A service with daemons may stream only when stream_daemon_safe is true: the "
    "admin's statement that no daemon produces what is streamed, because a daemon is shared by "
    "every employee (a browser daemon would show one employee another's pages). Ask the admin "
    "before setting it. set_service_tool_setting turns one tool's live view on or off over the "
    "definition without a new version. "
)

_STDIO_RULES = (
    "A stdio_mcp service's source is a YAML launch spec, not code: "
    "'package: \"@scope/name@1.2.3\"' (npm) or 'package: \"name==1.2.3\"' (pip) - ONE "
    "package, an exact version, never npx, uvx "
    'or @latest; \'command: ["bin-the-package-installs", "--fixed", "arg"]\' - a plain bin '
    "name, no shell, interpreter or package runner; 'env:' maps NAME to a template; and "
    "optionally 'config_file:' with 'template' (the file's text), 'filename' and 'path_in' "
    '({env: NAME} or {arg_placeholder: true} with "{{ config_file }}" in command). Templates '
    "may use {{ credential.value }}, {{ credential.username }}, {{ credential.password }}, "
    "{{ oauth_token }}, {{ secrets.NAME }}, {{ user.id }}, {{ user.email }} and "
    "{{ config_file }}; in command only {{ config_file }} may appear - a credential is never on "
    "the command line. The server is started once per call (or kept per employee, see "
    "lifecycle). Its tools are the server's own; if it will not list them without a real "
    "credential, the admin connects their account and read_service_tools_as_me reads them. "
)

_SAVE_RULES = (
    "Saving new code or packages writes a NEW UNPUBLISHED VERSION: employees keep calling "
    "the published version until publish_service_version moves them, and the new version's "
    "tools are extracted in the background (get_service_status says when, and names the "
    "line of any error). The network allowlist, auth settings, limits, name and enabled "
    "switch are not versioned and take effect immediately. "
    "memory_mib (1024 to 16384, default 2048) is the container's memory: every concurrent call "
    "gets an equal share of it (less 160 MiB of temporary space) and a share below "
    f"{SERVICE_CALL_MEMORY_FLOOR_BYTES // (1024 * 1024)} MiB is refused, so max_concurrent_calls "
    f"is at most {service_max_concurrent_calls_allowed()} with the default memory; raise "
    "memory_mib to allow more. "
    "call_nproc (64 to 512, default 64) is the threads and processes one call may hold: "
    "a headless browser (chromium driven by playwright) needs about 130, so give it 256, "
    "with memory_mib about 700 MiB per concurrent call. A higher value lets one call "
    "starve its own container's other calls of threads, never another service's. "
    "lifecycle ('per_call': a fresh process for every call; 'per_user': one process kept open "
    "per employee and credential, reused by their next calls) is offered to a stdio_mcp service "
    "only (a new stdio service defaults to per_user, a code service to per_call). A kept "
    "process ends after session_idle_seconds unused (60 to 86400, default 600) or "
    "session_max_lifetime_seconds from its start (300 to 86400, default 3600, never below the "
    "idle time); max_warm_sessions (1 to 64, default 5) is how many one container keeps, each "
    "holding one of the memory shares above (so it obeys the same memory limit). A kept "
    "server may remember state between ONE employee's calls, never between employees. "
)

_STORAGE_RULES = (
    "storage_enabled (default false) gives the service a persistent data folder at "
    "COLLHIVE_DATA_DIR, kept when its container is removed or replaced and when a new version "
    "is published, removed only with the service (turning it off keeps the data); "
    "storage_size_mb (16 to 10240, default 512) is the most it may hold. It is one folder for "
    "the whole service, never per employee, and CollHive never reads it. Changing either takes "
    "effect immediately. "
)


class CreateServiceInput(ServiceCreate):
    """``ServiceCreate`` as the assistant sends it (its OAuth client secret is a secret value:
    ``secret_args``; the runner is an id or "default", ``_runner_choice``)."""

    runner_id: RunnerChoice = None  # type: ignore[assignment]


class UpdateServiceInput(ServicePatch):
    """``ServicePatch`` plus the target service id. Unlike the REST patch, ``runner_id`` null or
    absent is "unchanged"; "default" follows the default runner."""

    service_id: UUID
    runner_id: RunnerChoice = None  # type: ignore[assignment]


class SetServiceToolSettingInput(BaseModel):
    """The WHOLE live setting of one tool (every field is required: nothing is left to
    a default that could re-enable a tool or drop its description)."""

    service_id: UUID
    tool_name: str
    enabled: bool
    classification: Literal["server", "read_only", "write", "destructive"]
    description: str | None
    # A python or node service's only setting: true turns the tool's live view on, false off,
    # null follows the definition. A stdio_mcp service has none (null).
    live_view: bool | None = None


class ServiceIdInput(BaseModel):
    service_id: UUID


class ServiceVersionInput(BaseModel):
    service_id: UUID
    revision_id: UUID


class ClearServiceSecretInput(BaseModel):
    service_id: UUID
    name: str


class StopServiceContainerInput(BaseModel):
    container_id: UUID


# --- results ------------------------------------------------------------------------------


def _with_route(service: ServiceResponse, tab: str | None = None) -> dict[str, Any]:
    """The service as the tool returns it, plus the route of its page (on *tab*):
    the source is left out, as in the list (``get_service`` has it)."""
    data = service.model_dump(mode="json", exclude={"source"})
    data["source_bytes"] = len(service.source.encode())
    data["route"] = service_route(service.id, tab)
    return data


# --- the confirm cards --------------------------------------------------------------------

_LABELS = {
    "display_name": "Name",
    "enabled": "Enabled",
    "runner_id": "Runs on",
    "source": "Code",
    "base_image": "Base image",
    "packages": "System packages",
    "pip_packages": "pip packages",
    "npm_packages": "npm packages",
    "files": "Build-time files",
    "allow_install_scripts": "Install scripts",
    "network_access": "Network access",
    "network_allowlist": "Network allowlist",
    "call_timeout_seconds": "Call timeout (seconds)",
    "max_concurrent_calls": "Concurrent calls",
    "memory_mib": "Memory (MiB)",
    "cpus": "CPUs",
    "call_nproc": "Threads per call",
    "storage_enabled": "Persistent data folder",
    "storage_size_mb": "Data folder size (MB)",
    "stream": "Live view",
    "stream_max_fps": "Live view frames per second",
    "stream_max_frame_bytes": "Live view bytes per frame",
    "stream_daemon_safe": "No daemon produces what is streamed",
    "idle_timeout_seconds": "Idle timeout (seconds)",
    "max_lifetime_seconds": "Maximum lifetime (seconds)",
    "lifecycle": "Process lifecycle",
    "session_idle_seconds": "Kept process idle time (seconds)",
    "session_max_lifetime_seconds": "Kept process lifetime (seconds)",
    "max_warm_sessions": "Kept processes",
    "auth_type": "Auth type",
    "credential_scope": "Credential scope",
    "credential_scheme": "Credential scheme",
    "credential_header": "Credential header",
    "oauth_authorize_url": "OAuth authorize URL",
    "oauth_token_url": "OAuth token URL",
    "oauth_scopes": "OAuth scopes",
    "oauth_client_id": "OAuth client ID",
}
_RUNNER_RULES = RUNNER_ID_RULE + SERVICE_SIZE_RULE
_VERSIONED = frozenset(
    {
        "source",
        "base_image",
        "packages",
        "pip_packages",
        "npm_packages",
        "files",
        "allow_install_scripts",
        "stream",
        # A safety net: the dedicated helper_files branch marks the change versioned itself.
        "helper_files",
    }
)


def _show(value: Any) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) if value else "(empty)"
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _daemon_names(daemons: list[dict[str, Any]] | None) -> str:
    return ", ".join(str(d["name"]) for d in daemons) if daemons else "(none)"


def _stream_names(stream: dict[str, Any] | None) -> str:
    return ", ".join(stream["tools"]) if stream else "(none)"


def _short(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _diff_note_lines(old: str, new: str) -> tuple[list[str], int, int]:
    """The unified diff of two sources (cut for the card) and the counts of
    added and removed lines."""
    lines = list(
        difflib.unified_diff(old.splitlines(), new.splitlines(), "now", "after", lineterm="", n=1)
    )
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    shown = lines[:_CARD_DIFF_LINES]
    if len(lines) > _CARD_DIFF_LINES:
        shown.append(f"... {len(lines) - _CARD_DIFF_LINES} more diff lines")
    return shown, added, removed


async def _update_confirm_details(args: UpdateServiceInput, *, actor: Actor) -> ConfirmDetails:
    """What the update will change, field by field, as read now."""
    current = await services.get_service(args.service_id)
    current_data = current.model_dump()
    rows: list[list[str]] = []
    notes: list[str] = [f"Service: {current.display_name}"]
    versioned = False
    for field in sorted(args.model_fields_set - {"service_id"}):
        new = getattr(args, field)
        if field == "runner_id":
            # null is "unchanged" for the Assistant; "default" follows the default runner.
            if new is not None:
                rows.append(
                    ["Runs on", await runner_name(None, current.runner), await runner_name(new)]
                )
                notes.append(
                    "Moving it ends its warm containers and kept processes on the old runner now, "
                    "and builds its image on the new one before the next call."
                )
            continue
        if new is None or field == "runtime":
            continue  # null means unchanged; runtime is refused by the service
        if field == "cpus":
            # 0 clears it back to the runner's default.
            after_cpus = None if new == 0 else new
            if current.cpus != after_cpus:
                rows.append(
                    [
                        "CPUs",
                        "runner default" if current.cpus is None else str(current.cpus),
                        "runner default" if after_cpus is None else str(after_cpus),
                    ]
                )
            continue
        if field == "oauth_client_secret":
            # A secret value: the card says it will be set, never what it is.
            rows.append(["OAuth client secret", "(hidden)", f"set ({len(new)} characters)"])
            continue
        if field == "source":
            versioned = versioned or new != current.source
            diff, added, removed = _diff_note_lines(current.source, new)
            now_text = f"{len(current.source.splitlines())} lines"
            after = f"{len(new.splitlines())} lines (+{added} -{removed})"
            rows.append(
                [
                    "Code",
                    f"{now_text}, hash {current.source_hash[:12]}",
                    f"{after}, hash {hashlib.sha256(new.encode()).hexdigest()[:12]}",
                ]
            )
            notes.extend(diff)
            continue
        if field == "files":
            # Compared as canonical JSON, in order (a later file may nest in an earlier one);
            # shown as name, host, path and the first characters of each pinned sha256.
            if _canonical([f.model_dump() for f in new]) != _canonical(
                [f.model_dump() for f in current.files]
            ):
                rows.append(["Build-time files", _files_text(current.files), _files_text(new)])
                versioned = True
            continue
        if field == "helper_files":
            # Path, size, sha and flag of each file, never a content; a new version like the code.
            before_helpers = helper_rules.card_text(current.helper_files)
            after_helpers = helper_rules.card_text(new)
            if before_helpers != after_helpers:
                rows.append(["Helper files", before_helpers, after_helpers])
                versioned = True
            continue
        if field == "daemons":
            # Compared as canonical JSON (a list of dicts cannot be sorted), shown by name.
            before_daemons = daemons_json(current.daemons)
            after_daemons = daemons_json(new)
            if _canonical(before_daemons) != _canonical(after_daemons):
                rows.append(
                    [
                        "Daemons",
                        _daemon_names(before_daemons),
                        _daemon_names(after_daemons),
                    ]
                )
                # Like the code: saved into the draft, run once a version is published.
                versioned = True
            continue
        if field == "stream":
            before_stream = stream_json(current.stream)
            after_stream = stream_json(new)
            if _canonical(before_stream) != _canonical(after_stream):
                rows.append(
                    ["Live view", _stream_names(before_stream), _stream_names(after_stream)]
                )
                versioned = True
            continue
        before = current_data.get(field)
        if field == "network_allowlist" or isinstance(before, list):
            changed = sorted(before or []) != sorted(new)
        else:
            changed = before != new
        if not changed:
            continue
        versioned = versioned or field in _VERSIONED
        rows.append([_LABELS.get(field, field), _short(_show(before)), _short(_show(new))])
    if not rows:
        notes.append("Nothing in this update differs from the service as it is now.")
    if versioned:
        number = (current.latest_revision.number + 1) if current.latest_revision else 1
        published = (
            f"version {current.published_revision.number}"
            if current.published_revision is not None
            else "nothing (no version is published)"
        )
        notes.append(
            f"This writes version {number} as an unpublished draft. Employees keep calling "
            f"{published} until a version is published."
        )
    return ConfirmDetails(columns=["Setting", "Now", "After"], rows=rows, notes=notes)


async def _version_details(
    service_id: UUID, revision_id: UUID, *, verb: str
) -> tuple[ServiceResponse, ConfirmDetails]:
    service = await services.get_service(service_id)
    version = await services.get_revision(service_id, revision_id)
    published = service.published_revision
    after = sorted(t.name for t in (version.tools or []))
    before: list[str] = []
    if published is not None:
        before = sorted(
            t.name for t in (await services.get_revision(service_id, published.id)).tools or []
        )
    rows = [
        ["Version", f"{published.number}" if published else "none", f"{version.number}"],
        ["Code hash", published.source_hash[:12] if published else "-", version.source_hash[:12]],
        ["Tools", ", ".join(before) or "(none)", ", ".join(after) or "(none)"],
    ]
    notes = [f"Service: {service.display_name}"]
    removed = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    if added:
        notes.append(f"Tools added: {', '.join(added)}.")
    if removed:
        notes.append(
            f"Tools removed: {', '.join(removed)}. A persona that attached one of them by "
            "name loses it."
        )
    if version.diff_from_previous and published is not None and version.number != published.number:
        notes.append(f"Code changes against version {version.previous_number}:")
        notes.extend(version.diff_from_previous.splitlines()[:_CARD_DIFF_LINES])
    notes.append(
        f"{verb}: every new call from employees runs version {version.number}; a call already "
        "running finishes on the version it started with."
    )
    return service, ConfirmDetails(columns=["", "Now", "After"], rows=rows, notes=notes)


async def _publish_confirm_details(args: ServiceVersionInput, *, actor: Actor) -> ConfirmDetails:
    return (await _version_details(args.service_id, args.revision_id, verb="Publishing"))[1]


async def _rollback_confirm_details(args: ServiceVersionInput, *, actor: Actor) -> ConfirmDetails:
    return (await _version_details(args.service_id, args.revision_id, verb="Rolling back"))[1]


# --- the tools ----------------------------------------------------------------------------


async def _create_confirm_details(args: CreateServiceInput, *, actor: Actor) -> ConfirmDetails:
    """What the create will make: every argument the Assistant sent (limits, lifecycle, OAuth URLs,
    packages, ...), as the update card names them, with the code as its size and hash, the client
    secret never shown, and the build-time files as name, host, path and the first 12 sha256
    characters."""
    rows: list[list[str]] = [["Name", args.display_name]]
    for field in sorted(args.model_fields_set - {"display_name"}):
        value = getattr(args, field)
        if value is None:
            continue
        if field == "runner_id":
            rows.append(["Runs on", await runner_name(value)])
        elif field == "oauth_client_secret":
            rows.append(["OAuth client secret", f"set ({len(value)} characters)"])
        elif field == "source":
            rows.append(
                [
                    "Code",
                    f"{len(value.splitlines())} lines, hash "
                    f"{hashlib.sha256(value.encode()).hexdigest()[:12]}",
                ]
            )
        elif field == "files":
            if value:
                rows.append(["Build-time files", _files_text(value)])
        elif field == "helper_files":
            if value:
                rows.append(["Helper files", helper_rules.card_text(value)])
        elif field == "daemons":
            rows.append(["Daemons", _daemon_names(daemons_json(value))])
        elif field == "stream":
            rows.append(["Live view", _stream_names(stream_json(value))])
        else:
            rows.append([_LABELS.get(field, field), _short(_show(value))])
    if "runner_id" not in args.model_fields_set:
        rows.insert(1, ["Runs on", await runner_name("default")])
    return ConfirmDetails(
        columns=["Setting", "Value"],
        rows=rows,
        notes=[
            "It is created as an unpublished draft: nobody can call it until a version is "
            "published.",
            *(["Its image downloads the files above when it is built."] if args.files else []),
        ],
    )


@admin_tool(
    name="create_service",
    mutating=True,
    redact_args=("source", "helper_files"),
    secret_args=("oauth_client_secret",),
    input_model=CreateServiceInput,
    confirm_details=_create_confirm_details,
    on_success_ui=_PAGE_BY_ID,
    description=(
        "(Tools page, Services tab.) "
        "Create a service: a tool function written once and run by CollHive in a sandbox AS THE "
        "EMPLOYEE (their own credential or account, never a shared account). display_name is "
        "its only name (unique across every tool source); runtime 'python' or 'node' is fixed "
        "for life ('stdio_mcp' runs an EXISTING MCP server unchanged: its source is a launch "
        "spec, see below, and the pip and npm lists stay empty); source is the whole code; "
        "pip_packages (python) or "
        "npm_packages (node) and "
        "apt packages for the image; network_access is 'none' (no network), 'allowlist' "
        "(network_allowlist says where it may connect: 'host' = ports 80/443 public "
        "addresses, '*.host', 'host:port' or 'ip:port'; only an explicit port may be an "
        "internal address; at least one entry) or 'public_web' (ANY public website on ports "
        "80/443, for a service that fetches pages; network_allowlist must be empty and the "
        "service can have no auth and no secrets, so no employee credential or secret can "
        "reach an arbitrary site; a call's arguments still can); leave network_access out and "
        "it follows network_allowlist (entries = allowlist, empty = none); "
        "auth_type 'static_api_key' "
        "(each employee's own credential: credential_scope 'per_user', credential_scheme "
        "'bearer' | 'basic' | 'header') or 'oauth' (authorize/token URLs and client ID; the "
        "client secret is oauth_client_secret, a secret value the admin gave you: it is kept out "
        "of the audit, the trace and the confirm card, and removed from the conversation after "
        "this turn) or none. "
        f"{_RUNNER_RULES}{_CODE_RULES}{_STDIO_RULES}{_STORAGE_RULES}{_SERVICE_FILES_RULES}"
        f"{_STREAM_RULES}"
        "The first version is created as an unpublished draft: nobody can call the service "
        "until it succeeds extraction and publish_service_version publishes it. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is created."
    ),
)
async def create_service(args: CreateServiceInput, *, actor: Actor) -> dict[str, Any]:
    body = ServiceCreate(
        **{f: getattr(args, f) for f in args.model_fields_set if f not in ("runner_id", "cpus")},
        **sizes_for_create(args, ("cpus",)),
        runner_id=for_create(args.runner_id),
    )
    return _with_route(await services.create_service(actor, body))


@admin_tool(
    name="update_service",
    mutating=True,
    redact_args=("source", "helper_files"),
    secret_args=("oauth_client_secret",),
    redact_card=True,
    input_model=UpdateServiceInput,
    on_success_ui=_PAGE_BY_ID,
    confirm_details=_update_confirm_details,
    description=(
        "(Tools page, Services tab.) "
        "Update a service by id: its code (source REPLACES the whole file - send all of it), "
        "packages, base image, network access (network_access 'none' | 'allowlist' | "
        "'public_web', with network_allowlist: empty unless 'allowlist'; 'public_web' is "
        "refused while the service has an auth mode or any secret, and a secret or auth mode "
        "is refused on a 'public_web' service), auth settings, limits "
        "(call_timeout_seconds, max_concurrent_calls, memory_mib, cpus, call_nproc, "
        "idle_timeout_seconds, max_lifetime_seconds), data folder (storage_enabled, "
        "storage_size_mb), daemons (a list of long-running processes kept up in the service's "
        "container, each {name, command, ready, restart, memory_mib, max_processes, env}; "
        "it REPLACES the whole list - send every daemon to keep; null or absent leaves them "
        "as they are, and this tool cannot remove them all; like the code they go into the "
        "draft version and run once it is published), process lifecycle (lifecycle, "
        "session_idle_seconds, "
        "session_max_lifetime_seconds, max_warm_sessions), name or enabled switch "
        "(enabled=false stops employees' calls; "
        "the admin can still Try it). Only the fields you provide change. runtime cannot "
        "change. oauth_client_secret is a secret value the admin gave you (it is kept out of "
        "the audit, the trace and the confirm card, and removed from the conversation after "
        "this turn; never repeat it). Changing the auth type or OAuth settings removes the "
        f"credentials employees stored. {_RUNNER_RULES}{_SAVE_RULES}{_CODE_RULES}{_STDIO_RULES}"
        f"{_STORAGE_RULES}{_SERVICE_FILES_RULES}{_STREAM_RULES}"
        "The admin's confirm card shows what changes, including the code diff. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def update_service(args: UpdateServiceInput, *, actor: Actor) -> dict[str, Any]:
    patch = ServicePatch(
        **{
            f: getattr(args, f)
            for f in args.model_fields_set
            if f not in ("service_id", "runner_id", "cpus")
            # null is "unchanged" here: the Assistant never removes every daemon (the admin UI
            # and a definition do), and the card says nothing about a removal.
            and not (f == "daemons" and args.daemons is None)
        },
        **sizes_for_patch(args, ("cpus",)),
        **for_patch(args.runner_id),
    )
    return _with_route(await services.update_service(actor, args.service_id, patch))


async def _publish(args: ServiceVersionInput, actor: Actor, *, rollback: bool) -> dict[str, Any]:
    current = await services.get_service(args.service_id)
    target = await services.get_revision(args.service_id, args.revision_id)
    published = current.published_revision
    if published is not None and target.number == published.number:
        raise ConflictError(f"Version {target.number} is already published.")
    older = published is not None and target.number < published.number
    if rollback and not older:
        raise ValidationError(
            "rollback_service_version needs a version OLDER than the published one"
            + (
                " (nothing is published yet: use publish_service_version)."
                if published is None
                else f" (version {published.number} is published: use publish_service_version "
                f"for version {target.number})."
            )
        )
    if not rollback and older:
        raise ValidationError(
            f"Version {target.number} is older than the published version {published.number}: "
            "use rollback_service_version to go back to it."
        )
    return _with_route(
        await services.publish_revision(actor, args.service_id, args.revision_id), "versions"
    )


@admin_tool(
    name="publish_service_version",
    mutating=True,
    redact_card=True,
    input_model=ServiceVersionInput,
    on_success_ui=_PAGE_BY_ROUTE,
    confirm_details=_publish_confirm_details,
    description=(
        "(Tools page, Services tab.) "
        "Publish a version of a service (a revision id from list_service_versions) - the "
        "first publish, or a newer version than the published one: from then on EVERY NEW "
        "call from employees runs it (a call already running finishes on the version it "
        "started with). Only a version whose extraction succeeded can be published. To go "
        "back to an older version use rollback_service_version. Audited with the code hash, "
        "the tools added and removed and a diff against the version replaced. The confirm "
        "card shows the version, its tools and the code changes. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def publish_service_version(args: ServiceVersionInput, *, actor: Actor) -> dict[str, Any]:
    return await _publish(args, actor, rollback=False)


@admin_tool(
    name="rollback_service_version",
    mutating=True,
    redact_card=True,
    input_model=ServiceVersionInput,
    on_success_ui=_PAGE_BY_ROUTE,
    confirm_details=_rollback_confirm_details,
    description=(
        "(Tools page, Services tab.) "
        "Roll a service back to an OLDER version (a revision id from list_service_versions): "
        "publishes it, so every new call from employees runs it again. Refused unless the "
        "version is older than the published one and succeeded. The newer versions stay in "
        "the list (the draft is not deleted). The confirm card shows what changes. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def rollback_service_version(args: ServiceVersionInput, *, actor: Actor) -> dict[str, Any]:
    return await _publish(args, actor, rollback=True)


async def _set_enabled(args: ServiceIdInput, actor: Actor, enabled: bool) -> dict[str, Any]:
    return _with_route(
        await services.update_service(actor, args.service_id, ServicePatch(enabled=enabled)),
        "settings",
    )


@admin_tool(
    name="enable_service",
    mutating=True,
    input_model=ServiceIdInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab.) "
        "Switch a service on by id, so employees' calls to its published version run. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def enable_service(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    return await _set_enabled(args, actor, True)


@admin_tool(
    name="disable_service",
    mutating=True,
    input_model=ServiceIdInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab.) "
        "Switch a service off by id: employees' calls to it are refused (the admin can still "
        "Try it). Warm containers idle out. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def disable_service(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    return await _set_enabled(args, actor, False)


async def _delete_confirm_details(args: ServiceIdInput, *, actor: Actor) -> ConfirmDetails:
    preview = await services.delete_preview(args.service_id)
    return ConfirmDetails(
        columns=["", "Goes with it"],
        rows=[
            ["Service", preview.display_name],
            ["Versions", str(preview.versions)],
            ["Secrets", ", ".join(preview.secret_names) or "none"],
            ["Attached to personas", ", ".join(preview.personas) or "none"],
            ["Warm containers", str(preview.live_containers)],
        ],
        notes=[
            "Its versions, secrets (the values are erased), image builds, warm containers, "
            "persona attachments and security-profile entries are all deleted. "
            "This cannot be undone."
        ],
    )


@admin_tool(
    name="delete_service",
    mutating=True,
    confirm_details=_delete_confirm_details,
    input_model=ServiceIdInput,
    on_success_ui=UiEffect(navigate=_LIST_ROUTE),
    description=(
        "(Tools page, Services tab.) "
        "Delete a service by id, with its versions, secrets, builds, warm containers and every "
        "persona attachment and security-profile entry for it. Fails while a shared skill "
        "declares one of its tools. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is deleted."
    ),
)
async def delete_service(args: ServiceIdInput, *, actor: Actor) -> dict[str, object]:
    await services.delete_service(actor, args.service_id)
    return {"deleted": True, "service_id": str(args.service_id)}


@admin_tool(
    name="build_service",
    mutating=True,
    input_model=ServiceIdInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab.) "
        "Build a service's image by id (its base image with its apt, pip or npm packages "
        "and CollHive's runtime). Saving changed packages already queues a build; use this to "
        "retry after a failed build or to pick up package updates. It runs in the background "
        "and can take minutes: get_service_status reads the result (a failed build's error "
        "and log tail name the package). "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is queued."
    ),
)
async def build_service(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    build: ServiceBuildResponse = await services.request_service_build(actor, args.service_id)
    return {**build.model_dump(mode="json"), "route": service_route(args.service_id, "status")}


@admin_tool(
    name="retry_service_extraction",
    mutating=True,
    input_model=ServiceIdInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab.) "
        "Run tool extraction again for a service's current code and image by id - after a "
        "transient failure (for example the sandbox runner was down). A code error is not "
        "transient: fix it with update_service instead. The result is the version being "
        "extracted; get_service_status reads the outcome. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is queued."
    ),
)
async def retry_service_extraction(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    revision: ServiceRevisionSummary = await services.request_revision(actor, args.service_id)
    return {**revision.model_dump(mode="json"), "route": service_route(args.service_id, "status")}


@admin_tool(
    name="clear_service_secret",
    mutating=True,
    input_model=ClearServiceSecretInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab.) "
        "Clear (delete) one of a service's secrets by name (names from list_service_secrets). "
        "Calls whose code reads it fail until it is set again (set_service_secret). "
        "Takes effect on the next call and creates no new version. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def clear_service_secret(args: ClearServiceSecretInput, *, actor: Actor) -> dict[str, Any]:
    await service_secrets.clear_secret(actor, args.service_id, args.name)
    return {
        "cleared": True,
        "service_id": str(args.service_id),
        "name": args.name,
        "route": service_route(args.service_id, "secrets"),
    }


@admin_tool(
    name="stop_service_container",
    mutating=True,
    input_model=StopServiceContainerInput,
    on_success_ui=UiEffect(
        navigate=Ref("result.route"),
    ),
    description=(
        "(Tools page, Services tab.) "
        "Stop a service's warm container by its container id (from get_service_status or "
        "the Running sandboxes page): its sandbox is deleted, so a call running in it is "
        "lost; the next call starts a fresh container. Stopping one that already ended "
        "changes nothing (stopped: false). "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is stopped."
    ),
)
async def stop_service_container(
    args: StopServiceContainerInput, *, actor: Actor
) -> dict[str, Any]:
    stopped: ServiceContainerStopResponse = await services.stop_container(actor, args.container_id)
    return {**stopped.model_dump(mode="json"), "route": service_route(stopped.service_id, "status")}


# --- Try it ---------------------------------------------------------------------------------


class TryServiceToolInput(BaseModel):
    service_id: UUID
    tool: str
    # A parameter that takes a file holds its `<attachment:N>` token (the files the admin attached).
    arguments: dict[str, Any] = {}
    # Omit for the draft (the newest succeeded version of the current code).
    revision_id: UUID | None = None


async def _tryable_version(args: TryServiceToolInput, actor: Actor):
    """The service, the version to run, the tool and the admin's files the arguments name, after
    checking the tool exists in that version and every file token is the admin's own file of THIS
    conversation (not another admin's, not a reset conversation's, not an expired one). Anything
    wrong is refused here - before the confirm card - with a message for the model."""
    service = await services.get_service(args.service_id)
    version_id = args.revision_id or (
        service.draft_revision.id if service.draft_revision is not None else None
    )
    if version_id is None:
        raise ValidationError(
            "No version of this service has succeeded yet, so there is nothing to try."
        )
    version = await services.get_revision(args.service_id, version_id)
    found = next((t for t in version.tools or [] if t.name == args.tool), None)
    if found is None:
        names = ", ".join(t.name for t in version.tools or []) or "none"
        raise ValidationError(
            f"Version {version.number} has no tool {args.tool!r} (its tools: {names})."
        )
    attached = []
    for argument in service_try.file_argument_names(args.arguments):
        token = args.arguments[argument]
        try:
            attached.append((argument, await admin_chat_files.lookup(actor.id, token)))
        except NotFoundError as exc:
            raise ValidationError(f"The argument {argument!r}: {exc}") from exc
    # The files' total, from metadata, before any byte is read or encoded.
    total = sum({f.token: f.size for _arg, f in attached}.values())
    if total > SERVICE_CALL_FILES_MAX_BYTES:
        raise ValidationError(
            f"The files are larger than {human_size(SERVICE_CALL_FILES_MAX_BYTES)}, the most a "
            "service tool can read in one call."
        )
    # A tool may send files; a run that did its work must not then fail for want of room.
    if await admin_chat_files.free_slots(actor.id) == 0:
        raise ValidationError(
            "This conversation has no room for another file, so a file the tool sends could not "
            "be kept. Ask the admin to reset the conversation (or wait for the older files to "
            "expire), then try again."
        )
    return service, version, found, attached


def _try_gate_note(found) -> str:
    if found.destructive:
        return (
            "This tool is marked destructive: running it may delete or overwrite data in the "
            "system the service connects to."
        )
    if not found.read_only:
        return (
            "This tool is not marked read-only: running it may change data in the system the "
            "service connects to."
        )
    return ""


async def _try_confirm_details(args: TryServiceToolInput, *, actor: Actor) -> ConfirmDetails:
    service, version, found, attached = await _tryable_version(args, actor)
    which = "draft" if args.revision_id is None else "chosen version"
    kind = "destructive" if found.destructive else "read-only" if found.read_only else "may write"
    rows = [
        ["Service", service.display_name],
        ["Version", f"v{version.number} ({which})"],
        ["Tool", f"{args.tool} ({kind})"],
        ["Arguments", _short(json.dumps(args.arguments, sort_keys=True), 500)],
    ]
    if attached:
        rows.append(
            ["Files", ", ".join(f"{f.name} ({human_size(f.size)})" for _arg, f in attached)]
        )
    notes = [
        "Runs the tool for real, as you, with your own credential or account - exactly like "
        "Try it on the service's page. Nothing is stored; the output and log lines come back "
        "to the assistant, and any file the tool sends comes to you as a download."
    ]
    if _try_gate_note(found):
        notes.insert(0, _try_gate_note(found))
    return ConfirmDetails(
        # Server-side only: the version the card names, which is the one that runs.
        payload=version.id,
        columns=["", "Value"],
        rows=rows,
        notes=notes,
    )


@admin_tool(
    name="try_service_tool",
    mutating=True,
    redact_args=("arguments",),
    redact_card=True,
    input_model=TryServiceToolInput,
    on_success_ui=_PAGE_BY_ROUTE,
    confirm_details=_try_confirm_details,
    description=(
        "(Tools page, Services tab, Try it.) "
        "Run ONE tool of a service version (default: the draft; or a revision_id from "
        "list_service_versions) as the admin, with the admin's own credential or account, to "
        "see its output and its context.log lines - the same as Try it on the service's page, "
        "for ANY tool: one that is not marked read-only may change data in the system the "
        "service connects to, and the admin's confirm card says so. A parameter that takes a "
        "file is given the token of a file the admin attached to a message "
        '(for example "<attachment:2>", listed after their message); you never see the '
        "file's content. Files the tool sends come back as downloads for the admin (their tokens, "
        "names and sizes are in files). The result has the outcome (ok, tool_error, crash, "
        "needs_credential - the admin has not connected their account - and so on), the "
        "output, the log lines, the crash details and the duration. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing runs."
    ),
)
async def try_service_tool(args: TryServiceToolInput, *, actor: Actor) -> dict[str, Any]:
    # The version the admin approved: the card named it (a draft that changed since
    # is not run). The tool and the files are checked again against that very version.
    approved = approved_confirm_details.get()
    pinned = approved.payload if approved is not None else None
    _service, version, _found, attached = await _tryable_version(
        args.model_copy(update={"revision_id": pinned}) if pinned is not None else args, actor
    )
    sent: list[ServiceTryFile] = []
    for argument, _meta in attached:
        token = args.arguments[argument]
        if any(f.token == token for f in sent):
            continue
        try:
            file, data = await admin_chat_files.resolve(actor.id, token)
        except NotFoundError as exc:
            raise ValidationError(f"The argument {argument!r}: {exc}") from exc
        sent.append(
            ServiceTryFile(
                token=token,
                name=file.name,
                content_type=file.content_type,
                data_base64=base64.b64encode(data).decode("ascii"),
            )
        )
    answer = await service_try.try_service(
        actor,
        args.service_id,
        ServiceTryRequest(
            tool=args.tool, arguments=args.arguments, files=sent, revision_id=version.id
        ),
    )
    payload = answer.model_dump(mode="json", exclude={"files"})
    # The files the call sent go to the panel as downloads; the model is told their token, name,
    # size and type, never their bytes.
    payload["files"] = []
    not_kept = []
    for produced in answer.files:
        try:
            stored = await admin_chat_files.store_download(
                actor.id,
                produced.name,
                base64.b64decode(produced.data_base64),
                produced.content_type,
            )
        except ValidationError as exc:
            # The tool really ran: report its outcome, and that this file could not be kept.
            not_kept.append({"name": produced.name, "size": produced.size, "reason": str(exc)})
            continue
        payload["files"].append(
            {
                "token": stored.token,
                "name": stored.name,
                "size": stored.size,
                "content_type": stored.content_type,
            }
        )
    if not_kept:
        payload["files_not_kept"] = not_kept
    return {**payload, "route": service_route(args.service_id, "try")}


@admin_tool(
    name="set_service_tool_setting",
    mutating=True,
    input_model=SetServiceToolSettingInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab, Tools tab.) "
        "Set the live setting of ONE tool. For a service that runs an existing MCP server "
        "(runtime stdio_mcp; tool names from list_service_tool_settings) the setting below. "
        "For a python or node service the ONLY setting is live_view: true turns the tool's live "
        "view on, false turns it off even where the definition names it, null follows the "
        "definition; send enabled true, classification 'server' and description null there. "
        "Turning a live view on for a service with daemons is refused until its "
        "stream_daemon_safe is set (update_service). It REPLACES the "
        "whole setting, so send all of it: enabled (false = employees are not offered the "
        "tool and it cannot run); classification - server (as the server annotates it), "
        "read_only, write or destructive (decides whether employees are asked before it "
        "runs); description - the text the model reads instead of the server's "
        "own, or null for the server's. Takes effect on the next call and creates no new "
        "version. MUTATING - blocked until the admin explicitly confirms it in the panel; "
        "if declined, nothing changes."
    ),
)
async def set_service_tool_setting(
    args: SetServiceToolSettingInput, *, actor: Actor
) -> dict[str, Any]:
    from backend.schemas.tool_services import ServiceToolSettingBody
    from backend.services import service_tool_settings

    overrides = {
        "server": (None, None),
        "read_only": (True, False),
        "write": (False, False),
        "destructive": (False, True),
    }[args.classification]
    saved = await service_tool_settings.set_setting(
        actor,
        args.service_id,
        args.tool_name,
        ServiceToolSettingBody(
            enabled=args.enabled,
            read_only=overrides[0],
            destructive=overrides[1],
            description=args.description,
            live_view=args.live_view,
        ),
    )
    return {
        **saved.model_dump(mode="json"),
        "service_id": str(args.service_id),
        "route": service_route(args.service_id, "tools"),
    }


# --- kept-open processes ---------------------------------------------------------------------


def _mb(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "unknown"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


async def _delete_storage_confirm_details(args: ServiceIdInput, *, actor: Actor) -> ConfirmDetails:
    service = await services.get_service(args.service_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Service", service.display_name],
            ["Stored data", f"{_mb(service.storage_used_bytes)} of {service.storage_size_mb} MB"],
            ["Folder", "full (read-only)" if service.storage_locked else "writable"],
        ],
        notes=[
            "Deletes everything the service stored in its data folder, and stops its warm "
            "containers (a call in flight is lost). Its next call starts with an empty folder. "
            "This cannot be undone."
        ],
    )


@admin_tool(
    name="delete_service_storage",
    mutating=True,
    confirm_details=_delete_storage_confirm_details,
    input_model=ServiceIdInput,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "(Tools page, Services tab, Storage.) "
        "Delete everything a service stored in its persistent data folder (get_service shows "
        "storage_used_bytes, storage_size_mb and storage_locked: a full folder is read-only for "
        "its calls). Its warm containers are stopped first; the next call starts with an empty "
        "folder. Audited. Needed before moving a service that holds data to another runner. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is deleted."
    ),
)
async def delete_service_storage(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    result = await services.delete_stored_data(actor, args.service_id)
    return {
        "deleted": result.deleted,
        "deleted_bytes": result.deleted_bytes,
        "service_id": str(args.service_id),
        "route": service_route(args.service_id, "settings"),
    }


class EndServiceSessionInput(BaseModel):
    service_id: UUID
    session_id: str


async def _end_session_confirm_details(
    args: EndServiceSessionInput, *, actor: Actor
) -> ConfirmDetails:
    service = await services.get_service(args.service_id)
    found = next(
        (
            s
            for s in await services.list_service_sessions(args.service_id)
            if s.id == args.session_id
        ),
        None,
    )
    if found is None:
        rows = [["Service", service.display_name], ["Process", "no longer running"]]
        notes = ["It had already ended, so nothing will change."]
    else:
        who = f"{found.user.display_name} <{found.user.email}>" if found.user is not None else "-"
        rows = [
            ["Service", service.display_name],
            ["Employee", who],
            ["Version", str(found.revision_number or "-")],
            ["Started", found.started_at.isoformat(timespec="seconds")],
            ["Last used", found.last_used_at.isoformat(timespec="seconds")],
        ]
        notes = [
            "Ends this employee's kept-open process of the service"
            + (" after the request it is running" if found.busy else "")
            + "; their next call starts a fresh one, so anything the server remembered between "
            "their calls is lost."
        ]
    return ConfirmDetails(columns=["", "Value"], rows=rows, notes=notes)


@admin_tool(
    name="end_service_session",
    mutating=True,
    input_model=EndServiceSessionInput,
    confirm_details=_end_session_confirm_details,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "(Tools page, Services tab, Status.) "
        "End ONE kept-open process of a per_user service by its opaque session id (from "
        "list_service_sessions) - after the request it is running, if any. The employee's next "
        "call starts a fresh process. Audited. ended is false when it had already ended. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is ended."
    ),
)
async def end_service_session(args: EndServiceSessionInput, *, actor: Actor) -> dict[str, Any]:
    ended = await services.end_service_session(actor, args.service_id, args.session_id)
    return {
        "ended": ended,
        "service_id": str(args.service_id),
        "route": service_route(args.service_id, "status"),
    }


async def _restart_daemons_confirm_details(args: ServiceIdInput, *, actor: Actor) -> ConfirmDetails:
    service = await services.get_service(args.service_id)
    live = await services.list_live_containers(args.service_id)
    status = await services.get_service_daemons(args.service_id)  # the published version's
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Service", service.display_name],
            ["Daemons", ", ".join(d.definition.name for d in status.daemons) or "(none)"],
            ["Live containers", str(len(live))],
        ],
        notes=[
            "Forgets every daemon CollHive gave up on and ends the service's live containers, "
            "so a call running in one is lost; the next call starts a fresh container with "
            "every daemon."
        ],
    )


@admin_tool(
    name="restart_service_daemons",
    mutating=True,
    input_model=ServiceIdInput,
    confirm_details=_restart_daemons_confirm_details,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "(Tools page, Services tab, Status.) "
        "Restart a service's daemons: forget every daemon CollHive gave up on (failed) and end "
        "the service's live containers, so a call running in one is lost; the next call starts "
        "a fresh container with all its daemons. Audited. Use it after fixing why a daemon kept "
        "failing. MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is restarted."
    ),
)
async def restart_service_daemons(args: ServiceIdInput, *, actor: Actor) -> dict[str, Any]:
    restarted = await services.restart_service_daemons(actor, args.service_id)
    return {
        **restarted.model_dump(mode="json"),
        "route": service_route(args.service_id, "status"),
    }


# --- a secret's value ------------------------------------------------------------------------


class SetServiceSecretInput(BaseModel):
    service_id: UUID
    name: str
    value: str


async def _set_secret_confirm_details(
    args: SetServiceSecretInput, *, actor: Actor
) -> ConfirmDetails:
    """What will be stored - by name and length only: the card never holds the value."""
    service = await services.get_service(args.service_id)
    overview = await service_secrets.list_secrets(args.service_id)
    replaces = any(s.name == args.name for s in overview.secrets)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Service", service.display_name],
            ["Secret", args.name],
            ["Value", f"{len(args.value)} characters (not shown)"],
        ],
        notes=[
            ("This replaces the secret's current value." if replaces else "This is a new secret."),
            "It is stored encrypted and can never be read back. Calls use it from their next "
            "call; a kept process of the service restarts. No new version is written.",
        ],
    )


@admin_tool(
    name="set_service_secret",
    mutating=True,
    secret_args=("value",),
    input_model=SetServiceSecretInput,
    confirm_details=_set_secret_confirm_details,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab, Secrets.) "
        "Set (create or replace) a service's secret by name, to the value the admin gave you in "
        "this conversation - the same as typing it into the Secrets tab. The name is "
        "UPPER_CASE (letters, digits, underscores; the names the code reads as "
        'context.secrets["NAME"] are in list_service_secrets). The value is stored encrypted and '
        "can never be read back by anyone. It is kept out of the audit, the trace and the "
        "confirm card, and removed from the conversation once this turn ends; never repeat it in "
        "your answers, never write it into a service's code, and do not call this with a value "
        "the admin did not give you. A service that reaches any public website "
        "(network_access 'public_web') cannot have secrets: this is refused for it. "
        "Takes effect on the next call, creates no new version. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is stored."
    ),
)
async def set_service_secret(args: SetServiceSecretInput, *, actor: Actor) -> dict[str, Any]:
    stored = await service_secrets.set_secret(actor, args.service_id, args.name, args.value)
    return {
        "name": stored.name,
        "updated_at": stored.updated_at.isoformat(),
        "service_id": str(args.service_id),
        "route": service_route(args.service_id, "secrets"),
    }


# --- Read tools as me ------------------------------------------------------------------------


class ReadServiceToolsAsMeInput(BaseModel):
    service_id: UUID
    # Omit for the newest version of the current definition.
    revision_id: UUID | None = None


async def _read_tools_confirm_details(
    args: ReadServiceToolsAsMeInput, *, actor: Actor
) -> ConfirmDetails:
    service = await services.get_service(args.service_id)
    if args.revision_id is not None:
        version = (
            f"version {(await services.get_revision(args.service_id, args.revision_id)).number}"
        )
    else:
        version = "the newest version of the current definition"
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[["Service", service.display_name], ["Version", version]],
        notes=[
            "Starts the MCP server and lists its tools with YOUR OWN credential or account "
            "(the one you connected for this service), exactly like the Read tools as me button. "
            "The tools it lists are stored as that version's tools; the credential is not kept.",
        ],
    )


@admin_tool(
    name="read_service_tools_as_me",
    mutating=True,
    input_model=ReadServiceToolsAsMeInput,
    confirm_details=_read_tools_confirm_details,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "(Tools page, Services tab, Tools.) "
        "For a service that runs an existing MCP server (runtime stdio_mcp) whose server will "
        "not list its tools without a real credential: start it with the ADMIN's OWN credential "
        "or account (the one they connected for this service - same as Try it) and store the "
        "tools it lists as that version's tools (default: the newest version of the current "
        "definition; the published version is refused). The result's outcome is ok (the tools "
        "are stored; see tools), needs_credential or needs_oauth (the admin has not connected: "
        "tell them to connect their account for the service), not_runnable (still being "
        "extracted, or no runner) or failed (the server's own message, credentials scrubbed). "
        "A code service is refused. MUTATING - blocked until the admin explicitly confirms it "
        "in the panel; if declined, nothing runs."
    ),
)
async def read_service_tools_as_me(
    args: ReadServiceToolsAsMeInput, *, actor: Actor
) -> dict[str, Any]:
    from backend.services import service_tool_reader

    answer = await service_tool_reader.read_tools_as_me(actor, args.service_id, args.revision_id)
    return {**answer.model_dump(mode="json"), "route": service_route(args.service_id, "tools")}


# --- the admin's own credential for a service ---------------------------------------------------


class SetMyServiceCredentialInput(BaseModel):
    service_id: UUID
    credential: str


async def _my_credential_confirm_details(
    args: SetMyServiceCredentialInput, *, actor: Actor
) -> ConfirmDetails:
    service = await services.get_service(args.service_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Service", service.display_name],
            ["For", "you (your own credential, not an employee's)"],
            ["Credential", f"{len(args.credential)} characters (not shown)"],
        ],
        notes=[
            "Stored encrypted for your account only, exactly like the Connect form in Try it. "
            "It replaces the credential you stored before. Try it and Read tools as me use it.",
        ],
    )


@admin_tool(
    name="set_my_service_credential",
    mutating=True,
    secret_args=("credential",),
    input_model=SetMyServiceCredentialInput,
    confirm_details=_my_credential_confirm_details,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Services tab, Try it.) "
        "Store (or replace) the ADMIN'S OWN credential for a service that takes each person's "
        "own static credential (auth_type static_api_key, credential_scope per_user) - the "
        "Connect form that Try it and Read tools as me show when the admin has not connected. "
        "It is the admin's account only, never an employee's, and it is stored encrypted. The "
        "credential is a secret value the admin gave you: kept out of the audit, the trace and "
        "the confirm card, removed from the conversation after this turn; never repeat it. A "
        "service with OAuth sign-in needs the admin to connect their account in the portal "
        "(a browser consent); a service with no per-user credential is refused. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is stored."
    ),
)
async def set_my_service_credential(
    args: SetMyServiceCredentialInput, *, actor: Actor
) -> dict[str, Any]:
    from backend.services import me as me_service

    await me_service.set_static_credential(actor.id, args.service_id, args.credential)
    return {
        "connected": True,
        "service_id": str(args.service_id),
        "route": service_route(args.service_id, "try"),
    }
