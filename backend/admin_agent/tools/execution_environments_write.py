"""Mutating Admin Control tools over execution environments.

Five ``mutating=True`` tools, each a thin adapter over
``backend.services.execution_environments`` or, for
``build_environment`` and
``test_environment``,
``backend.services.environment_builds`` / ``environment_tests`` (no write
logic here). Every
call goes through ``wrapper.run_admin_tool``'s confirm gate: nothing is
written until the admin approves it in the panel. A ``ServiceError`` from
the service (a refused definition — its message names the field and the
rule —, a taken name, a delete blocked by a skill, a missing id) becomes a
clean ``error`` result in the wrapper.

``update_environment`` is ``ExecutionEnvironmentPatch`` plus the
target id, split back apart with ``model_fields_set`` so only the fields
the assistant sent change (the ``update_local_mcp_server`` shape). No
``on_success_ui``: the environments admin page.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools._runner_choice import (
    ENVIRONMENT_SIZE_RULE,
    RUNNER_ID_RULE,
    RunnerChoice,
    for_create,
    for_patch,
    runner_name,
    sizes_for_create,
    sizes_for_patch,
)
from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.constants import EnvironmentGpu
from backend.environments import helper_files as helper_rules
from backend.environments.build_files import file_host, file_name
from backend.schemas.execution_environments import (
    EnvironmentBuildResponse,
    EnvironmentTestResponse,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
    ExecutionEnvironmentResponse,
)
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails
from backend.services.environment_builds import request_build as _request_build_service
from backend.services.environment_tests import request_test as _request_test_service
from backend.services.execution_environments import (
    create_execution_environment as _create_service,
)
from backend.services.execution_environments import (
    delete_execution_environment as _delete_service,
)
from backend.services.execution_environments import get_execution_environment
from backend.services.execution_environments import (
    update_execution_environment as _update_service,
)

_LIST_ROUTE = ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS]
# The edit page of the environment a result names (by ``id`` or ``environment_id``).
EDIT_ROUTE_TEMPLATE = _LIST_ROUTE + "/{}"
_EDIT_PAGE_BY_ID = UiEffect(navigate=Ref("result.id", template=EDIT_ROUTE_TEMPLATE))
_EDIT_PAGE_BY_ENVIRONMENT_ID = UiEffect(
    navigate=Ref("result.environment_id", template=EDIT_ROUTE_TEMPLATE)
)

_TOOL_RULES = (
    "Each declared tool has a lower-case name (never session_start, session_end, "
    "exec, read_file, write_file or import_attachment — those are built in), an input_schema (a "
    "JSON-Schema object whose properties are string/integer/number/boolean; a string "
    'property may set "x-collhive-allow-leading-dash": true to accept a value starting '
    "with '-', refused otherwise), an argv_template (the command as a list of argv "
    "items, no shell: each item is one token, or an 'only when' group "
    '{"when": "<param>", "tokens": [...]} included only when that parameter is given '
    "(an optional parameter) or true (a boolean one); groups do not nest; the first "
    "item is the program, a fixed token; {param} placeholders name input_schema "
    "properties; a boolean parameter is only ever a group's condition, never a "
    "placeholder; a group's condition may not be a required non-boolean parameter; "
    "every property must appear as a placeholder or a condition; an omitted optional "
    "parameter outside a group takes its default, or the call is refused), a "
    "timeout_seconds, and read_only / destructive hints (never both). A tool may also set "
    "live_view true (default false) to show the employee a live view of what it does while it "
    "runs (JPEG frames and status lines it sends): the environment's stream_max_fps (1 to 30, "
    "default 10) and stream_max_frame_bytes (16384 to 2097152, default 524288) limit it. The "
    "exec tool never has one."
)

_GPU_RULE = (
    "gpu is the GPU its sandboxes ask for: none (the default), any (whichever is free), nvidia, "
    "amd or intel (when its software needs one vendor: OptiX and CUDA need NVIDIA, HIP needs AMD, "
    "oneAPI needs Intel). "
    "It runs only on a runner dedicated to GPU sandboxes (dedicated in list_sandbox_runners) "
    "whose last health check reported a matching GPU (gpus); anything else is refused naming "
    "the reason, on create, update (including moving it to another runner) and definition "
    "import. One GPU per session, never queued: a start with every GPU in use is refused as "
    "busy and the user tries again later. "
)
_SITES_RULE = (
    "network_allowlist limits an environment that has internet_access on to a list of sites: "
    "null (the default) is the whole public web, a list is ONLY these hosts. Each entry is a "
    "host name ('portal.example.com') or a one-level wildcard ('*.example.com': any single "
    "label in front, not the bare domain and not deeper names), at most 64, 1 or more; never a "
    "port, never an IP address ('a workspace reaches public sites only'), and the sites must "
    "resolve to public addresses. A list with internet_access off is refused; to remove a list "
    "send network_allowlist null. It applies to the NEXT sandbox: a running one keeps the rule "
    "it started with. get_environment shows the hosts it refused (blocked_sites): sites a page "
    "loads from other hosts (fonts, scripts) are refused and may need adding. "
)
_RUNNER_RULES = RUNNER_ID_RULE + ENVIRONMENT_SIZE_RULE + _GPU_RULE
_SIZE_FIELDS = ("cpus", "memory_mib", "work_mib")
_SIZE_LABELS = {"cpus": "CPUs", "memory_mib": "Memory (MiB)", "work_mib": "Work space (MiB)"}

_PACKAGE_RULES = (
    "Python and Node.js: python_enabled / node_enabled add python3 + python3-venv, or "
    "nodejs + npm, to the image and make the matching package list usable. "
    "pip_packages (needs python_enabled) and npm_packages (needs node_enabled) are "
    "installed from the public PyPI / npm registries into the image, for the sandbox user. "
    "Each entry is a name with an optional version: 'pandas', 'pandas==2.2.3', "
    "'pandas>=2,<3' for pip; 'lodash', 'lodash@4.17.21', '@types/node@^20' for npm. "
    "No extras, markers, URLs, git, file or path specs, no spaces; a package is listed once. "
    "A non-empty list with its box off is refused; clear the list when turning a box off. "
    "allow_install_scripts (off by default) lets npm run install scripts and pip build "
    "from source; off, npm uses --ignore-scripts and pip installs wheels only. Any of "
    "these changing queues an image build. "
)

_FILES_RULES = (
    "files are pinned build-time files (at most 32, replaced as a whole list when sent): each "
    "{url, sha256, path, unpack} is downloaded over https while the image is built, checked "
    "against its SHA-256 (a mismatch fails the build) and placed read-only at path, or, with "
    "unpack (a .zip, .tar, .tar.gz, .tgz, .tar.xz, .txz or .tar.bz2 address), extracted by "
    "CollHive into the folder path (strip_components 0 to 3 drops that many leading folders from "
    "every member, like tar --strip-components; a zip may use LZMA). "
    "The url must be public https with no credentials in it; "
    "path is absolute, under /opt/ or /usr/local/share/ and never /opt/collhive/; no two paths "
    "are equal; files are applied in order and a later one may sit inside an EARLIER archive's "
    "folder, but never replaces or merges into anything already in the image (the build fails). "
    "An earlier file may not sit inside a later one. Nothing from these files runs while the "
    "image is built; for a program, install its apt packages and point a tool at its path. "
    "Changing any file queues an image build. "
)


class CreateExecutionEnvironmentInput(ExecutionEnvironmentCreate):
    """``ExecutionEnvironmentCreate`` with the runner as the Assistant names it (an id, or
    "default"; ``_runner_choice``)."""

    runner_id: RunnerChoice = None  # type: ignore[assignment]


class UpdateExecutionEnvironmentInput(ExecutionEnvironmentPatch):
    """``ExecutionEnvironmentPatch`` plus the target environment id. Unlike the REST patch,
    ``runner_id`` null or absent is "unchanged"; "default" follows the default runner."""

    environment_id: UUID
    runner_id: RunnerChoice = None  # type: ignore[assignment]


class DeleteExecutionEnvironmentInput(BaseModel):
    environment_id: UUID


class BuildExecutionEnvironmentInput(BaseModel):
    environment_id: UUID


class TestExecutionEnvironmentInput(BaseModel):
    environment_id: UUID

    # Not a pytest test class (its name only reads like one).
    __test__ = False


_FIELD_LABELS = {"gpu": "GPU"}


def _internet_text(on: bool, sites: list[str] | None) -> str:
    if not on:
        return "off"
    return f"on, only {', '.join(sites)}" if sites else "on, the whole public web"


def _sites_text(sites: list[str] | None) -> str:
    return ", ".join(sites) if sites else "the whole public web"


def _size_show(value: int | None) -> str:
    return "runner default" if value is None else str(value)


def _files_text(files: Any) -> str:
    """Pinned build-time files as the confirm card lists them: name, host, where it goes, and the
    first 12 characters of its pinned SHA-256."""
    return (
        "; ".join(
            f"{file_name(f.url)} · {file_host(f.url)} · {f.path} · {f.sha256[:12]}" for f in files
        )
        or "none"
    )


async def _create_confirm_details(
    args: CreateExecutionEnvironmentInput, *, actor: Actor
) -> ConfirmDetails:
    runs_on = await runner_name("default" if args.runner_id is None else args.runner_id)
    sizes = sizes_for_create(args, _SIZE_FIELDS)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Name", args.display_name],
            ["Runs on", runs_on],
            *[[_SIZE_LABELS[f], _size_show(sizes.get(f))] for f in _SIZE_FIELDS if f in sizes],
            *([["GPU", str(args.gpu)]] if args.gpu != EnvironmentGpu.NONE else []),
            ["Tools", str(len(args.tools))],
            *(
                [["Helper files", helper_rules.card_text(args.helper_files)]]
                if args.helper_files
                else []
            ),
            *([["Files", _files_text(args.files)]] if args.files else []),
            ["Internet access", _internet_text(args.internet_access, args.network_allowlist)],
        ],
        notes=[
            "Its image is built on that runner before the first sandbox starts.",
            *(
                ["A GPU runs only on a runner dedicated to GPU sandboxes."]
                if args.gpu != EnvironmentGpu.NONE
                else []
            ),
        ],
    )


async def _update_confirm_details(
    args: UpdateExecutionEnvironmentInput, *, actor: Actor
) -> ConfirmDetails:
    current = await get_execution_environment(args.environment_id)
    rows: list[list[str]] = []
    notes = [f"Environment: {current.display_name}"]
    if args.runner_id is not None:
        after = await runner_name(args.runner_id)
        before = await runner_name(None, current.runner)
        rows.append(["Runs on", before, after])
        notes.append(
            "Moving it ends its running sandboxes on the old runner now, and builds its image "
            "on the new one before the next call."
        )
    for field_name, value in sizes_for_patch(args, _SIZE_FIELDS).items():
        old = getattr(current, field_name, None)
        if old != value:
            rows.append([_SIZE_LABELS[field_name], _size_show(old), _size_show(value)])
    if "files" in args.model_fields_set and args.files is not None:
        old_files = _files_text(current.files)
        new_files = _files_text(args.files)
        if old_files != new_files or current.files != args.files:
            rows.append(["files", old_files, new_files])
    if "helper_files" in args.model_fields_set and args.helper_files is not None:
        old_helpers = helper_rules.card_text(current.helper_files)
        new_helpers = helper_rules.card_text(args.helper_files)
        if old_helpers != new_helpers:
            rows.append(["Helper files", old_helpers, new_helpers])
    if "network_allowlist" in args.model_fields_set:
        old_sites, new_sites = (
            _sites_text(current.network_allowlist),
            _sites_text(args.network_allowlist),
        )
        if old_sites != new_sites:
            rows.append(["Sites it may reach", old_sites, new_sites])
            notes.append("It applies to the next sandbox; a running one keeps its rule.")
    skip = {
        "environment_id",
        "runner_id",
        "tools",
        "files",
        "helper_files",
        "network_allowlist",
        *_SIZE_FIELDS,
    }
    for field_name in sorted(args.model_fields_set - skip):
        new = getattr(args, field_name)
        if new is None:
            continue
        old = getattr(current, field_name, None)
        if old != new:
            rows.append(
                [_FIELD_LABELS.get(field_name, field_name.replace("_", " ")), str(old), str(new)]
            )
    if "tools" in args.model_fields_set and args.tools is not None:
        rows.append(["tools", f"{len(current.tools)} tool(s)", f"{len(args.tools)} tool(s)"])
        before_live = sorted(t.name for t in current.tools if t.live_view)
        after_live = sorted(t.name for t in args.tools if t.live_view)
        if before_live != after_live:
            rows.append(
                [
                    "live view tools",
                    ", ".join(before_live) or "(none)",
                    ", ".join(after_live) or "(none)",
                ]
            )
    if not rows:
        notes.append("Nothing in this update differs from the environment as it is now.")
    return ConfirmDetails(columns=["Setting", "Now", "After"], rows=rows, notes=notes)


@admin_tool(
    name="create_environment",
    mutating=True,
    redact_args=("helper_files",),
    input_model=CreateExecutionEnvironmentInput,
    confirm_details=_create_confirm_details,
    on_success_ui=UiEffect(navigate=_LIST_ROUTE, focus=Ref("result.id")),
    description=(
        "(Tools page, Environments tab.) "
        "Create an execution environment: an on-demand sandbox a persona can attach "
        "like an MCP server (display name; optional base image, default "
        "debian:trixie-slim; apt packages; Python / Node.js with pip / npm packages; "
        "internet access, off by default; the "
        "shell 'exec' tool, off by default; idle timeout, maximum lifetime and "
        f"instance ceiling; declared tools). {_RUNNER_RULES}{_PACKAGE_RULES}{_FILES_RULES}"
        f"{_SITES_RULE}{_TOOL_RULES} "
        "A sandbox of it starts on a "
        "persona's first call to one of its tools in chat or an automation run. "
        "MUTATING — this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is created."
    ),
)
async def create_environment(
    args: CreateExecutionEnvironmentInput, *, actor: Actor
) -> ExecutionEnvironmentResponse:
    fields = {
        f: getattr(args, f) for f in args.model_fields_set if f not in ("runner_id", *_SIZE_FIELDS)
    }
    body = ExecutionEnvironmentCreate(
        **fields, **sizes_for_create(args, _SIZE_FIELDS), runner_id=for_create(args.runner_id)
    )
    return await _create_service(actor, body)


@admin_tool(
    name="update_environment",
    mutating=True,
    redact_args=("helper_files",),
    input_model=UpdateExecutionEnvironmentInput,
    confirm_details=_update_confirm_details,
    on_success_ui=_EDIT_PAGE_BY_ID,
    description=(
        "(Tools page, Environments tab.) "
        "Update an execution environment by its id. Only the fields you provide "
        "change. 'tools', when given, REPLACES the whole declared-tool list — send "
        f"every tool to keep, in order. {_RUNNER_RULES}{_PACKAGE_RULES}{_FILES_RULES}"
        f"{_SITES_RULE}{_TOOL_RULES} "
        "MUTATING — this call is blocked "
        "until the admin explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def update_environment(
    args: UpdateExecutionEnvironmentInput, *, actor: Actor
) -> ExecutionEnvironmentResponse:
    patch = ExecutionEnvironmentPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name not in ("environment_id", "runner_id", *_SIZE_FIELDS)
        },
        **sizes_for_patch(args, _SIZE_FIELDS),
        **for_patch(args.runner_id),
    )
    return await _update_service(actor, args.environment_id, patch)


@admin_tool(
    name="delete_environment",
    mutating=True,
    input_model=DeleteExecutionEnvironmentInput,
    on_success_ui=UiEffect(navigate=_LIST_ROUTE),
    description=(
        "(Tools page, Environments tab.) "
        "Delete an execution environment by its id, with its tools and every persona "
        "attachment and security-profile entry for it. Fails while a shared skill "
        "declares one of its tools. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_environment(
    args: DeleteExecutionEnvironmentInput, *, actor: Actor
) -> dict[str, object]:
    await _delete_service(actor, args.environment_id)
    return {"deleted": True, "environment_id": str(args.environment_id)}


@admin_tool(
    name="build_environment",
    mutating=True,
    input_model=BuildExecutionEnvironmentInput,
    on_success_ui=_EDIT_PAGE_BY_ENVIRONMENT_ID,
    description=(
        "(Tools page, Environments tab.) "
        "Build an execution environment's image by its id: its base image with its apt, "
        "pip and npm packages installed (tools do not affect the image). Saving an "
        "environment whose base image, packages or Python / Node.js settings changed "
        "already queues a build; use this to rebuild (for "
        "example to pick up package updates, or after a failed build). The build runs in "
        "the background and can take minutes: the result's status is 'queued' or "
        "'running', and get_environment's image_status turns 'ready' or "
        "'failed'. MUTATING — this call is blocked until the admin explicitly confirms it "
        "in the panel; if declined, nothing is queued."
    ),
)
async def build_environment(
    args: BuildExecutionEnvironmentInput, *, actor: Actor
) -> EnvironmentBuildResponse:
    return await _request_build_service(actor, args.environment_id)


@admin_tool(
    name="test_environment",
    mutating=True,
    input_model=TestExecutionEnvironmentInput,
    on_success_ui=_EDIT_PAGE_BY_ENVIRONMENT_ID,
    description=(
        "(Tools page, Environments tab.) "
        "Test an execution environment by its id, like the admin's Test button: build its "
        "image if it is not ready, boot a throwaway sandbox, check that every declared "
        "tool's program is an executable file in the image, smoke-test the built-ins "
        "(exec when enabled, and a write_file/read_file round trip), then always delete "
        "the sandbox. The run is in the background: the result's status is 'queued' or 'running'; "
        "get_environment's test_status then reads 'passed' or 'failed' (or "
        "'stale' once the definition changes). MUTATING — this call is blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing runs."
    ),
)
async def test_environment(
    args: TestExecutionEnvironmentInput, *, actor: Actor
) -> EnvironmentTestResponse:
    return await _request_test_service(actor, args.environment_id)
