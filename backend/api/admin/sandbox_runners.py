"""Admin sandbox-runner endpoints - a pure REST adapter over
``backend.services.sandbox_runners``, the one owner of runners, their token and their health.
Admin only.

- ``GET / POST /api/admin/system/sandbox-runners`` list (with ``in_use`` counts, and the implicit
  in-process runner while there is no row) and add a runner.
- ``PATCH / DELETE .../{id}`` rename, re-address, change the CA, enable / disable; delete.
- ``PUT / DELETE .../{id}/token`` set and clear the access token. **Write-only**: no response
  carries it, only ``has_token``; the request body is never logged.
- ``POST .../{id}/check`` calls the runner's health route now and stores the result (a failed
  check is recorded and returned, not raised); ``POST .../{id}/default`` makes it the default.

Status codes: 404 unknown runner; 409 a taken name (``display_name_taken``), the default
(``runner_is_default``) or a runner in use (``runner_in_use``, naming up to 10 records), each with a
structured ``SandboxRunnerConflict`` detail; 422 a refusal, whose ``detail`` is the structured
``SandboxRunnerRefusal``.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status

from backend.api.admin.deps import AdminActor
from backend.schemas.sandbox_runners import (
    SANDBOX_RUNNER_RESPONSES,
    SandboxRunnerCreate,
    SandboxRunnerPatch,
    SandboxRunnerResponse,
    SandboxRunnersResponse,
    SandboxRunnerTokenSet,
)
from backend.services import sandbox_runners as runners
from backend.services.errors import ConflictError, NotFoundError, ValidationError

router = APIRouter(prefix="/api/admin/system/sandbox-runners", tags=["admin-sandbox-runners"])


def _conflict(exc: ConflictError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.detail)


def _not_found(exc: NotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


def _refused(exc: ValidationError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.http_detail)


@router.get("", response_model=SandboxRunnersResponse)
async def list_runners(admin: AdminActor) -> SandboxRunnersResponse:
    return await runners.list_runners()


@router.post(
    "",
    response_model=SandboxRunnerResponse,
    status_code=status.HTTP_201_CREATED,
    responses=SANDBOX_RUNNER_RESPONSES,
)
async def create_runner(body: SandboxRunnerCreate, admin: AdminActor) -> SandboxRunnerResponse:
    try:
        return await runners.create_runner(admin, body)
    except ValidationError as exc:
        raise _refused(exc) from exc
    except ConflictError as exc:
        raise _conflict(exc) from exc


@router.patch(
    "/{runner_id}", response_model=SandboxRunnerResponse, responses=SANDBOX_RUNNER_RESPONSES
)
async def update_runner(
    runner_id: UUID, body: SandboxRunnerPatch, admin: AdminActor
) -> SandboxRunnerResponse:
    try:
        return await runners.update_runner(admin, runner_id, body)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise _refused(exc) from exc
    except ConflictError as exc:
        raise _conflict(exc) from exc


@router.delete(
    "/{runner_id}", status_code=status.HTTP_204_NO_CONTENT, responses=SANDBOX_RUNNER_RESPONSES
)
async def delete_runner(runner_id: UUID, admin: AdminActor, force: bool = False) -> Response:
    """Delete the runner. ``force=true`` is for a runner that is gone for good: the sandbox rows
    and builds still recorded on it (``unreleased`` in the 409) are ended as part of the delete.
    A record that chose it still has to be moved."""
    try:
        await runners.delete_runner(admin, runner_id, force=force)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ConflictError as exc:
        raise _conflict(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/{runner_id}/token", response_model=SandboxRunnerResponse, responses=SANDBOX_RUNNER_RESPONSES
)
async def set_runner_token(
    runner_id: UUID, body: SandboxRunnerTokenSet, admin: AdminActor
) -> SandboxRunnerResponse:
    """Set or replace the access token. Write-only: stored encrypted and never returned."""
    try:
        return await runners.set_token(admin, runner_id, body.token.get_secret_value())
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise _refused(exc) from exc


@router.delete("/{runner_id}/token", response_model=SandboxRunnerResponse)
async def clear_runner_token(runner_id: UUID, admin: AdminActor) -> SandboxRunnerResponse:
    try:
        return await runners.clear_token(admin, runner_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post("/{runner_id}/check", response_model=SandboxRunnerResponse)
async def check_runner(runner_id: UUID, admin: AdminActor) -> SandboxRunnerResponse:
    """Check the runner now. The answer says how it went (``check_ok`` / ``check_error``)."""
    try:
        return await runners.check_runner(runner_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post(
    "/{runner_id}/default", response_model=SandboxRunnerResponse, responses=SANDBOX_RUNNER_RESPONSES
)
async def make_default_runner(runner_id: UUID, admin: AdminActor) -> SandboxRunnerResponse:
    """Make the runner the default (it must be enabled)."""
    try:
        return await runners.set_default(admin, runner_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise _refused(exc) from exc
