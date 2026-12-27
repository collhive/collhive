"""Reading and editing the helper files of a workspace or a service draft.

The one owner of the per-file operations the admin API and the Studio Assistant share: list, read,
create or replace (with an optional rename) and delete a helper file. Every write goes through the
record's own update function (``execution_environments.update_execution_environment`` /
``tool_services.update_service``), so the same validation, the same audit row and the same
consequences apply as for any other edit:

- a **workspace** edit changes its image hash, which queues a build (the workspace needs a
  rebuild);
- a **service** edit changes the draft's source hash, which queues a new version (it needs a build
  and then a publish, like a code edit).

The audit row records each file's path, size, sha256 and executable flag, never the content. The
rules are ``backend/environments/helper_files.py``'s.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from backend.constants import HELPER_FILES_MAX_COUNT, WORKSPACE_HELPERS_DIR
from backend.db.constants import McpServerKind
from backend.db.models.configuration import McpServer
from backend.db.models.environments import ExecutionEnvironment
from backend.db.models.services import Service
from backend.environments import helper_files as rules
from backend.schemas.execution_environments import ExecutionEnvironmentPatch
from backend.schemas.helper_files import (
    HelperFileRead,
    HelperFilesResponse,
    HelperFileSummary,
    HelperFileWrite,
)
from backend.schemas.tool_services import ServicePatch
from backend.services import execution_environments as environments
from backend.services import tool_services as services
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError

_NO_FILE = "No helper file at that path."


def _listing(helpers: list[dict[str, Any]], placed_at: str) -> HelperFilesResponse:
    return HelperFilesResponse(
        files=[HelperFileSummary(**h) for h in rules.summary(helpers)],
        total_bytes=rules.total_bytes(helpers),
        placed_at=placed_at,
    )


def _find(helpers: list[dict[str, Any]], path: str) -> dict[str, Any]:
    """The file at *path* (case-insensitively: paths are unique ignoring case)."""
    folded = path.lower()
    for helper in helpers:
        if helper["path"].lower() == folded:
            return helper
    raise NotFoundError(_NO_FILE)


def _read(helpers: list[dict[str, Any]], path: str) -> HelperFileRead:
    helper = _find(helpers, path)
    return HelperFileRead(
        path=helper["path"],
        size=len(helper["content"].encode("utf-8")),
        sha256=rules.sha256_of(helper["content"]),
        executable=bool(helper.get("executable", False)),
        content=helper["content"],
    )


def _written(
    path: str, body: HelperFileWrite, *, must_exist: bool | None
) -> Any:  # a ``helper_edit`` function
    """The edit that creates or replaces the file at *path* (renaming it when ``rename_to`` is
    given). *must_exist*: True refuses a missing file (a replace), False an existing one (a
    create), None either."""

    def edit(helpers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        folded = path.lower()
        existing = next((h for h in helpers if h["path"].lower() == folded), None)
        if existing is None and must_exist:
            raise NotFoundError(_NO_FILE)
        if existing is not None and must_exist is False:
            raise ConflictError(f"A helper file already exists at {existing['path']!r}.")
        kept = [h for h in helpers if h is not existing]
        if existing is None and len(kept) >= HELPER_FILES_MAX_COUNT:
            raise ValidationError(
                f"At most {HELPER_FILES_MAX_COUNT} helper files are allowed.",
                detail={
                    "code": "helper_too_many",
                    "field": "helper_files",
                    "message": f"At most {HELPER_FILES_MAX_COUNT} helper files are allowed.",
                },
            )
        target = body.rename_to if body.rename_to is not None else path
        return [*kept, {"path": target, "content": body.content, "executable": body.executable}]

    return edit


def _removed(path: str) -> Any:
    def edit(helpers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        gone = _find(helpers, path)
        return [h for h in helpers if h is not gone]

    return edit


# --- workspaces ------------------------------------------------------------------------------


async def _environment_files(environment_id: UUID) -> list[dict[str, Any]]:
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        server = await db.get(McpServer, environment_id) if environment is not None else None
        if environment is None or server is None or server.kind != McpServerKind.ENVIRONMENT:
            raise NotFoundError("Execution environment not found")
        return [dict(h) for h in environment.helper_files or []]


async def environment_helper_files(environment_id: UUID) -> list[dict[str, Any]]:
    """The stored helper files of a workspace, with their content (an export reads them)."""
    return await _environment_files(environment_id)


async def list_environment_helpers(environment_id: UUID) -> HelperFilesResponse:
    return _listing(await _environment_files(environment_id), WORKSPACE_HELPERS_DIR)


async def read_environment_helper(environment_id: UUID, path: str) -> HelperFileRead:
    return _read(await _environment_files(environment_id), path)


async def write_environment_helper(
    actor: Actor,
    environment_id: UUID,
    path: str,
    body: HelperFileWrite,
    *,
    must_exist: bool | None = None,
) -> HelperFilesResponse:
    """Create or replace (and rename) a helper file of a workspace. Changing the image rebuilds
    it. ``NotFoundError``; ``ConflictError`` for a create onto an existing path; ``ValidationError``
    (422, the file and the rule) for a refused file."""
    updated = await environments.update_execution_environment(
        actor,
        environment_id,
        ExecutionEnvironmentPatch(),
        helper_edit=_written(path, body, must_exist=must_exist),
    )
    return _listing(await _environment_files(updated.id), WORKSPACE_HELPERS_DIR)


async def delete_environment_helper(
    actor: Actor, environment_id: UUID, path: str
) -> HelperFilesResponse:
    updated = await environments.update_execution_environment(
        actor, environment_id, ExecutionEnvironmentPatch(), helper_edit=_removed(path)
    )
    return _listing(await _environment_files(updated.id), WORKSPACE_HELPERS_DIR)


# --- services --------------------------------------------------------------------------------


async def _service_files(service_id: UUID) -> list[dict[str, Any]]:
    async with session() as db:
        service = await db.get(Service, service_id)
        if service is None:
            raise NotFoundError("Service not found")
        return [dict(h) for h in service.helper_files or []]


async def service_helper_files(service_id: UUID) -> list[dict[str, Any]]:
    """The stored helper files of a service's DRAFT, with their content."""
    return await _service_files(service_id)


async def list_service_helpers(service_id: UUID) -> HelperFilesResponse:
    return _listing(await _service_files(service_id), "/work (beside the entry file)")


async def read_service_helper(service_id: UUID, path: str) -> HelperFileRead:
    return _read(await _service_files(service_id), path)


async def write_service_helper(
    actor: Actor,
    service_id: UUID,
    path: str,
    body: HelperFileWrite,
    *,
    must_exist: bool | None = None,
) -> HelperFilesResponse:
    """Create or replace (and rename) a helper file of a service's draft. The edit changes the
    draft, so it queues a new version that needs a build and then a publish."""
    await services.update_service(
        actor,
        service_id,
        ServicePatch(),
        helper_edit=_written(path, body, must_exist=must_exist),
    )
    return _listing(await _service_files(service_id), "/work (beside the entry file)")


async def delete_service_helper(actor: Actor, service_id: UUID, path: str) -> HelperFilesResponse:
    await services.update_service(actor, service_id, ServicePatch(), helper_edit=_removed(path))
    return _listing(await _service_files(service_id), "/work (beside the entry file)")
