"""Admin execution-environment endpoints — a pure REST
adapter over ``backend.services.execution_environments``, the one owner of
environment logic.

Its own router, ``/api/admin/tools/environments``, like the closer
precedent ``/api/admin/tools/local-mcp-servers`` (a sidecar kind with its own
CRUD), not nested under ``/api/admin/tools/mcp-servers``: the generic MCP-server
routes stay kind-agnostic, and an environment's id here IS its
``mcp_servers`` id. Tools are written whole through ``PATCH`` (``tools``
replaces the list; see the service docstring for why).

Status codes: 404 not found; 409 a taken name, or a delete blocked by a
skill; 422 a refused definition, whose ``detail`` is the structured
``ExecutionEnvironmentRefusal`` (``{code, field, message}``).

Image builds (``backend.services.environment_builds``):
``POST /{id}/build`` queues one (202; the build of the current hash already
queued or running when there is one), ``GET /{id}/builds`` lists them
(newest first, no logs), ``GET /{id}/builds/{build_id}`` reads one with its
log tail. The ``orchestrator`` loop runs them; poll the build or the
environment's ``image_status``.

Running sandboxes (``backend.services.environment_session_admin``):
``GET /sessions[?environment_id=]`` lists the live sessions (no conversation
content), ``POST /sessions/{id}/stop`` ends one (``admin_stopped``) and
deletes its sandbox after the commit; 200 with ``stopped=false`` when it had
already ended, 404 for an unknown id.

The sandbox View page: ``GET /sessions/ended[?limit=&offset=]``
is the "Recently ended" page (the last
``ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS`` days, newest first, offset-paged);
``GET /sessions/{id}`` is one sandbox, live or ended — overview, activity,
files in/out, and for a running one the runner's live resources and
processes (as a state, never an error, when the runner cannot be asked); 404
for an unknown id. Both are declared before ``/{environment_id}``.

The helper library: ``GET /{id}/helpers`` lists every user's
saved helpers of the environment (owner, persona, name, description, size,
last used; no code), ``GET /{id}/helpers/{helper_id}`` reads one with its
code, ``DELETE /{id}/helpers/{helper_id}`` deletes one and writes an
``environment_helper_deleted`` audit row. 404 for an unknown environment or a
helper that is not that environment's.

Test runs (``backend.services.environment_tests``): ``POST
/{id}/test`` queues one (202; the run already queued or running when there
is one), ``GET /{id}/tests`` lists them (newest first, no checks), ``GET
/{id}/tests/{test_id}`` reads one with its per-check results. The
environment's ``test_status`` is the badge.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from backend.api.admin.deps import AdminActor
from backend.constants import (
    ENVIRONMENT_SESSION_ENDED_PAGE_SIZE,
    ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX,
)
from backend.schemas.execution_environments import (
    EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES,
    BlockedSitesResponse,
    EnvironmentBuildResponse,
    EnvironmentBuildSummary,
    EnvironmentEndedSessionPage,
    EnvironmentHelperDetail,
    EnvironmentHelperSummary,
    EnvironmentSessionDaemonList,
    EnvironmentSessionDaemonsRestarted,
    EnvironmentSessionDetail,
    EnvironmentSessionStopResponse,
    EnvironmentSessionSummary,
    EnvironmentTestResponse,
    EnvironmentTestSummary,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
    ExecutionEnvironmentResponse,
)
from backend.schemas.helper_files import (
    HelperFileCreate,
    HelperFileRead,
    HelperFilesResponse,
    HelperFileWrite,
)
from backend.services.definition_helper_files import (
    delete_environment_helper as _delete_helper_file,
)
from backend.services.definition_helper_files import (
    list_environment_helpers as _list_helper_files,
)
from backend.services.definition_helper_files import (
    read_environment_helper as _read_helper_file,
)
from backend.services.definition_helper_files import (
    write_environment_helper as _write_helper_file,
)
from backend.services.environment_builds import get_build as _get_build_service
from backend.services.environment_builds import list_builds as _list_builds_service
from backend.services.environment_builds import request_build as _request_build_service
from backend.services.environment_egress_refusals import blocked_sites as _blocked_sites_service
from backend.services.environment_helpers import admin_delete_helper as _delete_helper_service
from backend.services.environment_helpers import get_helper_for_admin as _get_helper_service
from backend.services.environment_helpers import list_for_environment as _list_helpers_service
from backend.services.environment_session_admin import (
    get_session_daemons as _session_daemons_service,
)
from backend.services.environment_session_admin import get_session_detail as _session_detail_service
from backend.services.environment_session_admin import list_ended_sessions as _list_ended_service
from backend.services.environment_session_admin import list_live_sessions as _list_sessions_service
from backend.services.environment_session_admin import (
    restart_session_daemons as _restart_session_daemons_service,
)
from backend.services.environment_session_admin import stop_session as _stop_session_service
from backend.services.environment_tests import get_test as _get_test_service
from backend.services.environment_tests import list_tests as _list_tests_service
from backend.services.environment_tests import request_test as _request_test_service
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.execution_environments import (
    create_execution_environment as _create_service,
)
from backend.services.execution_environments import (
    delete_execution_environment as _delete_service,
)
from backend.services.execution_environments import get_execution_environment as _get_service
from backend.services.execution_environments import (
    list_execution_environments as _list_service,
)
from backend.services.execution_environments import (
    update_execution_environment as _update_service,
)

router = APIRouter(prefix="/api/admin/tools/environments", tags=["admin-execution-environments"])


@router.get("", response_model=list[ExecutionEnvironmentResponse])
async def list_execution_environments(admin: AdminActor) -> list[ExecutionEnvironmentResponse]:
    return await _list_service()


@router.get("/sessions", response_model=list[EnvironmentSessionSummary])
async def list_environment_sessions(
    admin: AdminActor, environment_id: UUID | None = None
) -> list[EnvironmentSessionSummary]:
    """The live sandboxes (``starting`` or ``running``), optionally one
    environment's. Declared before ``/{environment_id}`` so ``sessions`` is
    not read as an id."""
    return await _list_sessions_service(environment_id)


@router.get("/sessions/ended", response_model=EnvironmentEndedSessionPage)
async def list_ended_environment_sessions(
    admin: AdminActor,
    limit: int = Query(
        ENVIRONMENT_SESSION_ENDED_PAGE_SIZE, ge=1, le=ENVIRONMENT_SESSION_ENDED_PAGE_SIZE_MAX
    ),
    offset: int = Query(0, ge=0),
) -> EnvironmentEndedSessionPage:
    """The recently ended sandboxes (the last 7 days), newest first, paged."""
    return await _list_ended_service(limit, offset)


@router.get("/sessions/{session_id}", response_model=EnvironmentSessionDetail)
async def get_environment_session(session_id: UUID, admin: AdminActor) -> EnvironmentSessionDetail:
    """One sandbox's View page (live or ended)."""
    try:
        return await _session_detail_service(session_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/sessions/{session_id}/daemons", response_model=EnvironmentSessionDaemonList)
async def get_environment_session_daemons(
    session_id: UUID, admin: AdminActor
) -> EnvironmentSessionDaemonList:
    """A running sandbox's background processes, read from its runner now."""
    try:
        return await _session_daemons_service(session_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/sessions/{session_id}/daemons/restart", response_model=EnvironmentSessionDaemonsRestarted
)
async def restart_environment_session_daemons(
    session_id: UUID, admin: AdminActor
) -> EnvironmentSessionDaemonsRestarted:
    """Restart a running sandbox's background processes: the sandbox and its /work stay."""
    try:
        return await _restart_session_daemons_service(admin, session_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/sessions/{session_id}/stop", response_model=EnvironmentSessionStopResponse)
async def stop_environment_session(
    session_id: UUID, admin: AdminActor
) -> EnvironmentSessionStopResponse:
    try:
        return await _stop_session_service(admin, session_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "",
    response_model=ExecutionEnvironmentResponse,
    status_code=status.HTTP_201_CREATED,
    responses=EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES,
)
async def create_execution_environment(
    body: ExecutionEnvironmentCreate, admin: AdminActor
) -> ExecutionEnvironmentResponse:
    try:
        return await _create_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{environment_id}", response_model=ExecutionEnvironmentResponse)
async def get_execution_environment(
    environment_id: UUID, admin: AdminActor
) -> ExecutionEnvironmentResponse:
    try:
        return await _get_service(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.patch(
    "/{environment_id}",
    response_model=ExecutionEnvironmentResponse,
    responses=EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES,
)
async def patch_execution_environment(
    environment_id: UUID, body: ExecutionEnvironmentPatch, admin: AdminActor
) -> ExecutionEnvironmentResponse:
    try:
        return await _update_service(admin, environment_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{environment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_execution_environment(environment_id: UUID, admin: AdminActor) -> None:
    try:
        await _delete_service(admin, environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/{environment_id}/build",
    response_model=EnvironmentBuildResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def build_execution_environment(
    environment_id: UUID, admin: AdminActor
) -> EnvironmentBuildResponse:
    try:
        return await _request_build_service(admin, environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/blocked-sites", response_model=BlockedSitesResponse)
async def list_execution_environment_blocked_sites(
    environment_id: UUID, admin: AdminActor
) -> BlockedSitesResponse:
    """The hosts the workspace's site list refused (newest first), for Studio's Blocked sites
    card. Adding one to the list is the ordinary ``PATCH`` of ``network_allowlist``."""
    try:
        return await _blocked_sites_service(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/builds", response_model=list[EnvironmentBuildSummary])
async def list_execution_environment_builds(
    environment_id: UUID, admin: AdminActor
) -> list[EnvironmentBuildSummary]:
    try:
        return await _list_builds_service(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/builds/{build_id}", response_model=EnvironmentBuildResponse)
async def get_execution_environment_build(
    environment_id: UUID, build_id: UUID, admin: AdminActor
) -> EnvironmentBuildResponse:
    try:
        return await _get_build_service(environment_id, build_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{environment_id}/test",
    response_model=EnvironmentTestResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def test_execution_environment(
    environment_id: UUID, admin: AdminActor
) -> EnvironmentTestResponse:
    try:
        return await _request_test_service(admin, environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/tests", response_model=list[EnvironmentTestSummary])
async def list_execution_environment_tests(
    environment_id: UUID, admin: AdminActor
) -> list[EnvironmentTestSummary]:
    try:
        return await _list_tests_service(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/tests/{test_id}", response_model=EnvironmentTestResponse)
async def get_execution_environment_test(
    environment_id: UUID, test_id: UUID, admin: AdminActor
) -> EnvironmentTestResponse:
    try:
        return await _get_test_service(environment_id, test_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/helpers", response_model=list[EnvironmentHelperSummary])
async def list_environment_helpers(
    environment_id: UUID, admin: AdminActor
) -> list[EnvironmentHelperSummary]:
    """Every user's saved helpers of this environment: owner,
    persona, name, description, size, last use; no code."""
    try:
        return await _list_helpers_service(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/helpers/{helper_id}", response_model=EnvironmentHelperDetail)
async def get_environment_helper(
    environment_id: UUID, helper_id: UUID, admin: AdminActor
) -> EnvironmentHelperDetail:
    """One helper with its code."""
    try:
        return await _get_helper_service(environment_id, helper_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{environment_id}/helpers/{helper_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_environment_helper(
    environment_id: UUID, helper_id: UUID, admin: AdminActor
) -> None:
    """Delete one user's helper (audited as ``environment_helper_deleted``)."""
    try:
        await _delete_helper_service(admin, environment_id, helper_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{environment_id}/helper-files", response_model=HelperFilesResponse)
async def list_helper_files(environment_id: UUID, admin: AdminActor) -> HelperFilesResponse:
    """The helper files of a workspace with the limits and where they are placed (no content)."""
    try:
        return await _list_helper_files(environment_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{environment_id}/helper-files",
    response_model=HelperFilesResponse,
    status_code=status.HTTP_201_CREATED,
    responses=EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES,
)
async def create_helper_file(
    environment_id: UUID, body: HelperFileCreate, admin: AdminActor
) -> HelperFilesResponse:
    """Add a NEW helper file: 409 when one exists at that path (ignoring case), 422 for a
    refused file."""
    try:
        return await _write_helper_file(
            admin,
            environment_id,
            body.path,
            HelperFileWrite(content=body.content, executable=body.executable),
            must_exist=False,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{environment_id}/helper-files/{path:path}", response_model=HelperFileRead)
async def read_helper_file(environment_id: UUID, path: str, admin: AdminActor) -> HelperFileRead:
    try:
        return await _read_helper_file(environment_id, path)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put(
    "/{environment_id}/helper-files/{path:path}",
    response_model=HelperFilesResponse,
    responses=EXECUTION_ENVIRONMENT_REFUSAL_RESPONSES,
)
async def write_helper_file(
    environment_id: UUID, path: str, body: HelperFileWrite, admin: AdminActor
) -> HelperFilesResponse:
    """Replace the file at *path* (404 when there is none: a file another admin deleted stays
    deleted, only POST creates); ``rename_to`` moves it. Audited like any edit
    (path, size, sha256 and executable flag, never the content)."""
    try:
        return await _write_helper_file(admin, environment_id, path, body, must_exist=True)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{environment_id}/helper-files/{path:path}", response_model=HelperFilesResponse)
async def delete_helper_file(
    environment_id: UUID, path: str, admin: AdminActor
) -> HelperFilesResponse:
    try:
        return await _delete_helper_file(admin, environment_id, path)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
