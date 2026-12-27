"""Admin Control tools over the helper files of a workspace or a service draft.

Thin adapters over ``backend.services.definition_helper_files``, the functions the REST routes
call. The two ``list_`` and two ``read_`` tools are read-only; the ``write_`` and ``delete_``
ones are ``mutating=True``, so nothing changes until the admin approves it in the panel
(``wrapper.run_admin_tool``'s confirm gate). A refused file becomes a clean ``error`` result
naming the file and the rule. The content of a written file is redacted from the trace and the
confirm card (the card shows path, size and the executable flag).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage, service_route
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.constants import (
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    HELPER_FILES_MAX_TOTAL_BYTES,
)
from backend.environments import helper_files as helper_rules
from backend.schemas.helper_files import HelperFileRead, HelperFilesResponse, HelperFileWrite
from backend.services import definition_helper_files as helper_files
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails, approved_confirm_details
from backend.services.errors import NotFoundError

_RULES = (
    f"A helper file is a UTF-8 text file (no binary): at most {HELPER_FILES_MAX_COUNT} files, "
    f"{HELPER_FILE_MAX_BYTES // 1024} KiB each and {HELPER_FILES_MAX_TOTAL_BYTES // 1024} KiB "
    "in all. path is relative with '/' separators, at most 4 segments of letters, digits, '.', "
    "'_' and '-' (none empty, '.' or '..', none starting with '.'), unique ignoring case, and "
    "no path may be a folder of another; 'definition.yaml', 'README.md' and a service's entry "
    "file are reserved. executable marks a script. "
)
_WORKSPACE_RULES = (
    "A workspace's helper files are baked into its image read-only under "
    "/opt/collhive/definition/<path> (root-owned; executable ones 0555), so a declared tool can "
    "run them; changing one queues an image build. "
)
_SERVICE_RULES = (
    "A service's helper files are written beside its entry file in the sandbox, read-only "
    "(executable ones 0555), so its source can import them (Python 'import module', Node "
    "'import \"./file.mjs\"'). Changing one saves a new unpublished version: build, then "
    "publish_service_version. Not for a stdio_mcp service. "
)


class _EnvironmentInput(BaseModel):
    environment_id: UUID


class _EnvironmentFileInput(_EnvironmentInput):
    path: str


class WriteEnvironmentHelperInput(_EnvironmentFileInput, HelperFileWrite):
    """Create the file at path, or replace it; ``rename_to`` moves it."""


class _ServiceInput(BaseModel):
    service_id: UUID


class _ServiceFileInput(_ServiceInput):
    path: str


class WriteServiceHelperInput(_ServiceFileInput, HelperFileWrite):
    """Create the file at path, or replace it; ``rename_to`` moves it."""


# A result that carries its own ``route``: the page that shows the change.
_PAGE_BY_ROUTE = UiEffect(navigate=Ref("result.route"))


def _approved_replaces() -> bool | None:
    """What the approved card said: True for "Replaces" (the file must still be there), False for
    "Creates" (it must still be absent), so a change during the confirm window is refused rather
    than silently overwritten or re-created. None when the call had no card."""
    approved = approved_confirm_details.get()
    if approved is None or not isinstance(approved.payload, dict):
        return None
    return bool(approved.payload["replaces"])


def _with_route(listing: HelperFilesResponse, route: str) -> dict[str, Any]:
    return {**listing.model_dump(mode="json"), "route": route}


def _environment_route(environment_id: UUID) -> str:
    return f"{ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS]}/{environment_id}"


def _write_details(
    args: HelperFileWrite, path: str, noun: str, existing: HelperFilesResponse | None
) -> ConfirmDetails:
    """The card: path, size, sha and flag, never the content; "replaces" when a file is there."""
    folded = path.lower()
    there = next(
        (f for f in (existing.files if existing else []) if f.path.lower() == folded), None
    )
    content = {
        "content": args.content,
        "path": args.rename_to or path,
        "executable": args.executable,
    }
    rows = [
        ["Path", path],
        *([["Renamed to", args.rename_to]] if args.rename_to else []),
        ["File", helper_rules.card_text([content])],
        ["Executable", "yes" if args.executable else "no"],
    ]
    if there is None:
        note = f"Creates a new helper file in the {noun}."
    else:
        note = (
            f"Replaces the existing helper file {there.path!r} of the {noun} "
            f"({there.size} bytes, sha256 {there.sha256[:12]})."
        )
    return ConfirmDetails(
        columns=["", "Value"], rows=rows, notes=[note], payload={"replaces": there is not None}
    )


async def _env_write_details(args: WriteEnvironmentHelperInput, *, actor: Actor) -> ConfirmDetails:
    try:
        existing = await helper_files.list_environment_helpers(args.environment_id)
    except NotFoundError:
        existing = None
    return _write_details(args, args.path, "workspace", existing)


async def _service_write_details(args: WriteServiceHelperInput, *, actor: Actor) -> ConfirmDetails:
    try:
        existing = await helper_files.list_service_helpers(args.service_id)
    except NotFoundError:
        existing = None
    return _write_details(args, args.path, "service draft", existing)


@admin_tool(
    name="list_environment_helper_files",
    mutating=False,
    input_model=_EnvironmentInput,
    description=(
        "(Tools page, Environments tab.) List the helper files of a workspace (execution "
        "environment): path, size, sha256 and executable flag, with the limits and where they "
        f"sit. No content (read_environment_helper_file). {_WORKSPACE_RULES}Read-only."
    ),
)
async def list_environment_helper_files(
    args: _EnvironmentInput, *, actor: Actor
) -> HelperFilesResponse:
    return await helper_files.list_environment_helpers(args.environment_id)


@admin_tool(
    name="read_environment_helper_file",
    mutating=False,
    input_model=_EnvironmentFileInput,
    description=(
        "(Tools page, Environments tab.) Read one helper file of a workspace by path, with "
        "its content. Read-only."
    ),
)
async def read_environment_helper_file(
    args: _EnvironmentFileInput, *, actor: Actor
) -> HelperFileRead:
    return await helper_files.read_environment_helper(args.environment_id, args.path)


@admin_tool(
    name="write_environment_helper_file",
    mutating=True,
    on_success_ui=_PAGE_BY_ROUTE,
    redact_args=("content",),
    redact_card=True,
    input_model=WriteEnvironmentHelperInput,
    confirm_details=_env_write_details,
    description=(
        "(Tools page, Environments tab.) Create or replace one helper file of a workspace "
        "(content, executable; rename_to moves it). "
        f"{_RULES}{_WORKSPACE_RULES}MUTATING — blocked until the admin explicitly confirms "
        "it in the panel; if declined, nothing changes."
    ),
)
async def write_environment_helper_file(
    args: WriteEnvironmentHelperInput, *, actor: Actor
) -> dict[str, Any]:
    body = HelperFileWrite(
        content=args.content, executable=args.executable, rename_to=args.rename_to
    )
    listing = await helper_files.write_environment_helper(
        actor, args.environment_id, args.path, body, must_exist=_approved_replaces()
    )
    return _with_route(listing, _environment_route(args.environment_id))


@admin_tool(
    name="delete_environment_helper_file",
    mutating=True,
    on_success_ui=_PAGE_BY_ROUTE,
    input_model=_EnvironmentFileInput,
    description=(
        "(Tools page, Environments tab.) Delete one helper file of a workspace by path; "
        "queues an image build. MUTATING — blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing is deleted."
    ),
)
async def delete_environment_helper_file(
    args: _EnvironmentFileInput, *, actor: Actor
) -> dict[str, Any]:
    listing = await helper_files.delete_environment_helper(actor, args.environment_id, args.path)
    return _with_route(listing, _environment_route(args.environment_id))


@admin_tool(
    name="list_service_helper_files",
    mutating=False,
    input_model=_ServiceInput,
    description=(
        "(Tools page, Services tab.) List the helper files of a service's DRAFT: path, size, "
        f"sha256 and executable flag, with the limits. No content. {_SERVICE_RULES}Read-only."
    ),
)
async def list_service_helper_files(args: _ServiceInput, *, actor: Actor) -> HelperFilesResponse:
    return await helper_files.list_service_helpers(args.service_id)


@admin_tool(
    name="read_service_helper_file",
    mutating=False,
    input_model=_ServiceFileInput,
    description=(
        "(Tools page, Services tab.) Read one helper file of a service's draft by path, with "
        "its content. Read-only."
    ),
)
async def read_service_helper_file(args: _ServiceFileInput, *, actor: Actor) -> HelperFileRead:
    return await helper_files.read_service_helper(args.service_id, args.path)


@admin_tool(
    name="write_service_helper_file",
    mutating=True,
    on_success_ui=_PAGE_BY_ROUTE,
    redact_args=("content",),
    redact_card=True,
    input_model=WriteServiceHelperInput,
    confirm_details=_service_write_details,
    description=(
        "(Tools page, Services tab.) Create or replace one helper file of a service's draft "
        "(content, executable; rename_to moves it). "
        f"{_RULES}{_SERVICE_RULES}MUTATING — blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing changes."
    ),
)
async def write_service_helper_file(
    args: WriteServiceHelperInput, *, actor: Actor
) -> dict[str, Any]:
    body = HelperFileWrite(
        content=args.content, executable=args.executable, rename_to=args.rename_to
    )
    listing = await helper_files.write_service_helper(
        actor, args.service_id, args.path, body, must_exist=_approved_replaces()
    )
    return _with_route(listing, service_route(args.service_id, "code"))


@admin_tool(
    name="delete_service_helper_file",
    mutating=True,
    on_success_ui=_PAGE_BY_ROUTE,
    input_model=_ServiceFileInput,
    description=(
        "(Tools page, Services tab.) Delete one helper file of a service's draft by path; "
        "saves a new unpublished version. MUTATING — blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_service_helper_file(args: _ServiceFileInput, *, actor: Actor) -> dict[str, Any]:
    listing = await helper_files.delete_service_helper(actor, args.service_id, args.path)
    return _with_route(listing, service_route(args.service_id, "code"))
