"""Admin service endpoints - a pure REST adapter over
``backend.services.tool_services``, the one owner of service logic.

Its own router, ``/api/admin/tools/services``, like environments'
(``/api/admin/tools/environments``): the generic MCP-server routes refuse a
service row and point here, and a service's id here IS its ``mcp_servers`` id.
The source is written whole through ``PATCH`` (``source`` replaces it).

Status codes: 404 not found; 409 a taken name, or a delete blocked by a skill;
422 a refused definition, whose ``detail`` is the structured ``ServiceRefusal``
(``{code, field, message}``; ``runtime_immutable`` for a ``runtime`` in a PATCH).

``POST /{id}/build`` queues an image build (202; the build of the current hash
already queued or running when there is one), run by the ``orchestrator`` loop.
A save that changes the source or the image queues a *revision* (``GET
/{id}/revisions`` lists them newest first, no source or tools; ``GET
/{id}/revisions/{revision_id}`` reads one with its frozen source and extracted
tools). The service's ``image_status`` and ``latest_revision`` tell progress.

``POST /{id}/revisions`` (202) queues a fresh tool extraction of the current
source and image - an admin retrying after a transient fault; the open one for
that pair when there is one. ``GET /containers[?service_id=]`` lists the live
warm containers (the services' half of the running-sandboxes list: the container
of each service's revision, when it started and was last used, and when its
lease would end it).
Draft, then Publish: a save writes a new unpublished version; ``POST
/{id}/revisions/{revision_id}/publish`` makes a succeeded version the one employees
call (a rollback is publishing an older one; 409 when it is already published, 422
``revision_not_succeeded``). ``POST /{id}/try`` runs a tool of a version (default:
the draft) as the calling admin - always 200, a failed run is an ``outcome``.
``GET /{id}/secrets`` lists secret names (never values) and which referenced ones
are missing; ``PUT`` / ``DELETE /{id}/secrets/{name}`` set (write-only) and clear
one, effective on the next call. ``POST /containers/{id}/stop`` stops a warm
container. ``GET /{id}/daemons`` is the published version's daemons with their live state, and
``POST /{id}/daemons/restart`` clears what CollHive gave up on and ends the live containers.
``GET /{id}/builds`` lists the image builds
(newest first, no logs) and ``GET /{id}/builds/{build_id}`` reads one with its
``log_tail``, ``error`` and timestamps - where a failed image build is read.
"""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status

from backend.api.admin.deps import AdminActor
from backend.constants import SERVICE_CALL_FILES_MAX_BYTES, SERVICE_TRY_ARGUMENTS_MAX_BYTES
from backend.schemas.helper_files import (
    HelperFileCreate,
    HelperFileRead,
    HelperFilesResponse,
    HelperFileWrite,
)
from backend.schemas.tool_services import (
    SERVICE_REFUSAL_RESPONSES,
    ServiceBuildResponse,
    ServiceBuildSummary,
    ServiceContainerStopResponse,
    ServiceContainerSummary,
    ServiceCreate,
    ServiceDaemonsResponse,
    ServiceDaemonsRestartResponse,
    ServicePatch,
    ServiceReadToolsResponse,
    ServiceResponse,
    ServiceRevisionResponse,
    ServiceRevisionSummary,
    ServiceSecretSet,
    ServiceSecretsResponse,
    ServiceSecretStatus,
    ServiceSessionEndResponse,
    ServiceSessionSummary,
    ServiceStorageDeleteResponse,
    ServiceToolSettingBody,
    ServiceToolSettingResponse,
    ServiceTryLive,
    ServiceTryRequest,
    ServiceTryResponse,
)
from backend.services import service_secrets, service_tool_reader, service_tool_settings
from backend.services.definition_helper_files import (
    delete_service_helper as _delete_helper_file,
)
from backend.services.definition_helper_files import (
    list_service_helpers as _list_helper_files,
)
from backend.services.definition_helper_files import (
    read_service_helper as _read_helper_file,
)
from backend.services.definition_helper_files import (
    write_service_helper as _write_helper_file,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.service_try import mint_live as _mint_try_live
from backend.services.service_try import try_service as _try_service
from backend.services.tool_services import (
    create_service as _create_service,
)
from backend.services.tool_services import (
    delete_service as _delete_service,
)
from backend.services.tool_services import (
    delete_stored_data as _delete_stored_data,
)
from backend.services.tool_services import (
    end_service_session as _end_session_service,
)
from backend.services.tool_services import (
    get_build as _get_build_service,
)
from backend.services.tool_services import (
    get_revision as _get_revision_service,
)
from backend.services.tool_services import get_service as _get_service
from backend.services.tool_services import get_service_daemons as _get_daemons_service
from backend.services.tool_services import (
    list_builds as _list_builds_service,
)
from backend.services.tool_services import (
    list_live_containers as _list_containers_service,
)
from backend.services.tool_services import (
    list_revisions as _list_revisions_service,
)
from backend.services.tool_services import (
    list_service_sessions as _list_sessions_service,
)
from backend.services.tool_services import list_services as _list_service
from backend.services.tool_services import publish_revision as _publish_revision_service
from backend.services.tool_services import (
    request_revision as _request_revision_service,
)
from backend.services.tool_services import (
    request_service_build as _request_build_service,
)
from backend.services.tool_services import restart_service_daemons as _restart_daemons_service
from backend.services.tool_services import stop_container as _stop_container_service
from backend.services.tool_services import (
    update_service as _update_service,
)

# Base64 is 4/3 of the files' size; the arguments and JSON framing get a margin.
TRY_BODY_MAX_BYTES = (
    SERVICE_CALL_FILES_MAX_BYTES * 4 // 3 + SERVICE_TRY_ARGUMENTS_MAX_BYTES + 64 * 1024
)

router = APIRouter(prefix="/api/admin/tools/services", tags=["admin-services"])


def _not_found(exc: NotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("", response_model=list[ServiceResponse])
async def list_services(admin: AdminActor) -> list[ServiceResponse]:
    return await _list_service()


@router.get("/containers", response_model=list[ServiceContainerSummary])
async def list_service_containers(
    admin: AdminActor, service_id: UUID | None = None
) -> list[ServiceContainerSummary]:
    """The live warm containers of services (``starting`` or ``running``),
    newest first - one service's with ``?service_id=``. Declared before
    ``/{service_id}`` so ``containers`` is not read as an id."""
    return await _list_containers_service(service_id)


@router.post(
    "/containers/{container_id}/stop",
    response_model=ServiceContainerStopResponse,
)
async def stop_service_container(
    container_id: UUID, admin: AdminActor
) -> ServiceContainerStopResponse:
    """Stop a service's live warm container (its sandbox is deleted; the next
    call starts a fresh one). ``stopped: false`` when it had already ended."""
    try:
        return await _stop_container_service(admin, container_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/daemons", response_model=ServiceDaemonsResponse)
async def get_service_daemons(service_id: UUID, admin: AdminActor) -> ServiceDaemonsResponse:
    """The published version's daemons with their live state (state, restarts, last exit code,
    the end of their output scrubbed of the service's secrets) and what CollHive gave up on, plus
    the draft's when they differ. A runner that cannot be asked gives a partial answer
    (``live_error``), never an error."""
    try:
        return await _get_daemons_service(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post("/{service_id}/daemons/restart", response_model=ServiceDaemonsRestartResponse)
async def restart_service_daemons(
    service_id: UUID, admin: AdminActor
) -> ServiceDaemonsRestartResponse:
    """Restart the service's daemons: forget what was given up on and end its live containers
    (a call running in one is lost); the next call starts a fresh one with every daemon.
    Audited as ``service_daemons_restarted``."""
    try:
        return await _restart_daemons_service(admin, service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/sessions", response_model=list[ServiceSessionSummary])
async def list_service_sessions(service_id: UUID, admin: AdminActor) -> list[ServiceSessionSummary]:
    """The kept-open processes of a ``per_user`` service: the employee,
    the version, when each started and was last used - never a credential."""
    try:
        return await _list_sessions_service(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.delete("/{service_id}/sessions/{session_id}", response_model=ServiceSessionEndResponse)
async def end_service_session(
    service_id: UUID, session_id: str, admin: AdminActor
) -> ServiceSessionEndResponse:
    """End one kept-open process (after the request it is running, if any); the employee's
    next call starts a fresh one. Audited. ``ended: false`` when it had already ended."""
    try:
        return ServiceSessionEndResponse(
            ended=await _end_session_service(admin, service_id, session_id)
        )
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post(
    "",
    response_model=ServiceResponse,
    status_code=status.HTTP_201_CREATED,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def create_service(body: ServiceCreate, admin: AdminActor) -> ServiceResponse:
    try:
        return await _create_service(admin, body)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{service_id}", response_model=ServiceResponse)
async def get_service(service_id: UUID, admin: AdminActor) -> ServiceResponse:
    try:
        return await _get_service(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.patch("/{service_id}", response_model=ServiceResponse, responses=SERVICE_REFUSAL_RESPONSES)
async def patch_service(service_id: UUID, body: ServicePatch, admin: AdminActor) -> ServiceResponse:
    try:
        return await _update_service(admin, service_id, body)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service(service_id: UUID, admin: AdminActor) -> None:
    try:
        await _delete_service(admin, service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{service_id}/storage/delete", response_model=ServiceStorageDeleteResponse)
async def delete_service_storage(
    service_id: UUID, admin: AdminActor
) -> ServiceStorageDeleteResponse:
    """Delete the service's stored data (its data folder on the runner): its warm containers are
    stopped first, the next call starts with an empty folder."""
    try:
        return await _delete_stored_data(admin, service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/{service_id}/build",
    response_model=ServiceBuildResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def build_service(service_id: UUID, admin: AdminActor) -> ServiceBuildResponse:
    try:
        return await _request_build_service(admin, service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/revisions", response_model=list[ServiceRevisionSummary])
async def list_service_revisions(
    service_id: UUID, admin: AdminActor
) -> list[ServiceRevisionSummary]:
    try:
        return await _list_revisions_service(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/revisions/{revision_id}", response_model=ServiceRevisionResponse)
async def get_service_revision(
    service_id: UUID, revision_id: UUID, admin: AdminActor
) -> ServiceRevisionResponse:
    try:
        return await _get_revision_service(service_id, revision_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post(
    "/{service_id}/revisions",
    response_model=ServiceRevisionSummary,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_service_revision(service_id: UUID, admin: AdminActor) -> ServiceRevisionSummary:
    try:
        return await _request_revision_service(admin, service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/builds", response_model=list[ServiceBuildSummary])
async def list_service_builds(service_id: UUID, admin: AdminActor) -> list[ServiceBuildSummary]:
    try:
        return await _list_builds_service(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/builds/{build_id}", response_model=ServiceBuildResponse)
async def get_service_build(
    service_id: UUID, build_id: UUID, admin: AdminActor
) -> ServiceBuildResponse:
    try:
        return await _get_build_service(service_id, build_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.post(
    "/{service_id}/revisions/{revision_id}/publish",
    response_model=ServiceResponse,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def publish_service_revision(
    service_id: UUID, revision_id: UUID, admin: AdminActor
) -> ServiceResponse:
    """Make a succeeded version the one employees call - a first publish, a new
    version or a rollback (publishing an older version) alike."""
    try:
        return await _publish_revision_service(admin, service_id, revision_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{service_id}/try/live", response_model=ServiceTryLive)
async def try_service_live(service_id: UUID, admin: AdminActor) -> ServiceTryLive:
    """Mint the live view of the next Try it run before it starts (the run blocks until it
    ends): send ``call_id`` as the run's ``live_call_id`` and open the view with the handle."""
    try:
        return await _mint_try_live(admin, service_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{service_id}/try", response_model=ServiceTryResponse)
async def try_service(
    service_id: UUID, body: ServiceTryRequest, admin: AdminActor, request: Request
) -> ServiceTryResponse:
    """Run one tool of a version (default: the draft) as the calling admin, with
    their own credential or token. 200 whatever the outcome. A body larger than
    the files' limit (base64 and the arguments' allowance) is refused with 413
    before any file is decoded."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > TRY_BODY_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"The request is larger than {SERVICE_CALL_FILES_MAX_BYTES // (1024 * 1024)} MB "
                "of files (the most a service tool can read in one call) plus the arguments."
            ),
        )
    try:
        return await _try_service(admin, service_id, body)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.get("/{service_id}/secrets", response_model=ServiceSecretsResponse)
async def list_service_secrets(service_id: UUID, admin: AdminActor) -> ServiceSecretsResponse:
    """The service's secret NAMES and when they were set (never a value), the
    names its draft source reads, and which of those have no value."""
    try:
        overview = await service_secrets.list_secrets(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    return ServiceSecretsResponse(
        secrets=[
            ServiceSecretStatus(name=s.name, updated_at=s.updated_at) for s in overview.secrets
        ],
        referenced=overview.referenced,
        missing=overview.missing,
    )


@router.put(
    "/{service_id}/secrets/{name}",
    response_model=ServiceSecretStatus,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def set_service_secret(
    service_id: UUID, name: str, body: ServiceSecretSet, admin: AdminActor
) -> ServiceSecretStatus:
    """Set or replace a secret. Write-only: the value is stored encrypted and is
    in no response. Effective on the next call; no new version."""
    try:
        status_ = await service_secrets.set_secret(
            admin, service_id, name, body.value.get_secret_value()
        )
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    return ServiceSecretStatus(name=status_.name, updated_at=status_.updated_at)


@router.delete("/{service_id}/secrets/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_service_secret(service_id: UUID, name: str, admin: AdminActor) -> None:
    try:
        await service_secrets.clear_secret(admin, service_id, name)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{service_id}/tool-settings", response_model=list[ServiceToolSettingResponse])
async def list_service_tool_settings(
    service_id: UUID, admin: AdminActor
) -> list[ServiceToolSettingResponse]:
    """The per-tool settings that exist (a tool with no row is on, with the server's own
    classification, and follows the definition's live view)."""
    try:
        return await service_tool_settings.list_settings(service_id)
    except NotFoundError as exc:
        raise _not_found(exc) from exc


@router.put(
    "/{service_id}/tool-settings/{tool_name}",
    response_model=ServiceToolSettingResponse,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def set_service_tool_setting(
    service_id: UUID, tool_name: str, body: ServiceToolSettingBody, admin: AdminActor
) -> ServiceToolSettingResponse:
    """Set one tool's live setting: ``enabled`` and overrides of ``read_only`` /
    ``destructive`` (null = the server's annotation) for a service that runs an existing MCP
    server; ``live_view`` (on / off over the definition's ``stream.tools``, null = follow it)
    for a service whose code you wrote. Effective from the next call, no new version; audited.
    422 ``tool_settings_unsupported`` (a code service sets only ``live_view``),
    ``live_view_unsupported`` (a stdio MCP service), ``tool_not_found``, ``tool_flags_conflict``,
    ``stream_daemons_unsafe`` (a live view on a service with daemons needs
    ``stream_daemon_safe``)."""
    try:
        return await service_tool_settings.set_setting(admin, service_id, tool_name, body)
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post(
    "/{service_id}/read-tools",
    response_model=ServiceReadToolsResponse,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def read_service_tools_as_me(
    service_id: UUID, admin: AdminActor, revision_id: UUID | None = None
) -> ServiceReadToolsResponse:
    """ "Read tools as me": list a stdio MCP service's tools with the calling admin's own
    credential or token and store them as that version's (default: the newest version of the
    current definition). 200 whatever the outcome; 422 ``tools_not_readable`` for a code
    service."""
    try:
        return await service_tool_reader.read_tools_as_me(admin, service_id, revision_id)
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=exc.detail or str(exc)
        ) from exc
    except NotFoundError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.get("/{service_id}/helper-files", response_model=HelperFilesResponse)
async def list_helper_files(service_id: UUID, admin: AdminActor) -> HelperFilesResponse:
    """The helper files of the service's DRAFT with the limits and where they sit (no content)."""
    try:
        return await _list_helper_files(service_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{service_id}/helper-files",
    response_model=HelperFilesResponse,
    status_code=status.HTTP_201_CREATED,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def create_helper_file(
    service_id: UUID, body: HelperFileCreate, admin: AdminActor
) -> HelperFilesResponse:
    """Add a NEW helper file: 409 when one exists at that path (ignoring case), 422 for a
    refused file."""
    try:
        return await _write_helper_file(
            admin,
            service_id,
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


@router.get("/{service_id}/helper-files/{path:path}", response_model=HelperFileRead)
async def read_helper_file(service_id: UUID, path: str, admin: AdminActor) -> HelperFileRead:
    try:
        return await _read_helper_file(service_id, path)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put(
    "/{service_id}/helper-files/{path:path}",
    response_model=HelperFilesResponse,
    responses=SERVICE_REFUSAL_RESPONSES,
)
async def write_helper_file(
    service_id: UUID, path: str, body: HelperFileWrite, admin: AdminActor
) -> HelperFilesResponse:
    """Replace the file at *path* (404 when there is none: a file another admin deleted stays
    deleted, only POST creates); ``rename_to`` moves it. Audited like any edit
    (path, size, sha256 and executable flag, never the content)."""
    try:
        return await _write_helper_file(admin, service_id, path, body, must_exist=True)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{service_id}/helper-files/{path:path}", response_model=HelperFilesResponse)
async def delete_helper_file(service_id: UUID, path: str, admin: AdminActor) -> HelperFilesResponse:
    try:
        return await _delete_helper_file(admin, service_id, path)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
