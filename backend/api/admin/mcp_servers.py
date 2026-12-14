"""Admin CRUD for native MCP servers (thinned to a pure REST
adapter, mirroring ``backend/api/admin/llm_models.py`` / ``skills.py``).

Every handler here is a thin wrapper: parse the request, call the shared
service layer (``backend.services.mcp_servers``), translate any raised
``backend.services.errors.ServiceError`` into this transport's HTTP status
code, and return. All business logic — display-name uniqueness, the OAuth
cascade/eager-token-delete rules, the pgcrypto secret writes, the
skill-reference delete guard, the best-effort manifest fetch on create, and
the ``audit_admin_actions`` write — lives in the service, so the REST path
and the Admin Control MCP tools (``backend/admin_agent/tools/mcp_servers.py``
/ ``mcp_servers_write.py``) produce identical rows regardless of entry path.

Endpoint function names are preserved exactly from the pre-refactor
inline-CRUD version (they double as FastAPI's default ``operationId``, which
the TypeScript codegen pipeline depends on) — do not rename them.
``enable_mcp_server``/``disable_mcp_server`` are NEW endpoints in this
refactor (see ``backend/services/mcp_servers.py``'s module docstring for
why).

``test_mcp_server`` (``POST /{server_id}/test``, a live connectivity probe)
stays INLINE here — it's a diagnostic action, not CRUD, and
``test_mcp_test_endpoint.py`` pins its ``fetch_manifest`` patch target to
this module. It reads the server through the service (no
direct DB access anywhere in this module).

Local MCP servers (``backend/api/admin/local_mcp_servers.py``) and API
wrappers (``backend/api/admin/api_wrappers.py``) are separate slices —
untouched here.
"""

import time
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, status

from backend.api.admin.deps import AdminActor
from backend.mcp_client.manifest import ManifestFetchError, fetch_manifest, manifest_tools
from backend.schemas.mcp_servers import (
    ManifestRefreshResult,
    McpOAuthConnectStart,
    McpOAuthRefusedResponse,
    McpRefreshRefusedResponse,
    McpServerCreate,
    McpServerManifest,
    McpServerPatch,
    McpServerResponse,
    McpTestResult,
    OAuthRediscoverResult,
    ToolAskModeIn,
    ToolAskModeOut,
    ToolOut,
)
from backend.services import tool_confirm
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.mcp_credentials import (
    admin_oauth_connect_reason as _admin_oauth_connect_reason,
)
from backend.services.mcp_credentials import (
    is_admin_oauth_token_refused as _is_admin_oauth_token_refused,
)
from backend.services.mcp_servers import create_mcp_server as _create_mcp_server_service
from backend.services.mcp_servers import delete_mcp_server as _delete_mcp_server_service
from backend.services.mcp_servers import disable_mcp_server as _disable_mcp_server_service
from backend.services.mcp_servers import enable_mcp_server as _enable_mcp_server_service
from backend.services.mcp_servers import get_mcp_server as _get_mcp_server_service
from backend.services.mcp_servers import (
    get_mcp_server_manifest as _get_mcp_server_manifest_service,
)
from backend.services.mcp_servers import list_mcp_server_tools as _list_mcp_server_tools_service
from backend.services.mcp_servers import list_mcp_servers as _list_mcp_servers_service
from backend.services.mcp_servers import probe_refusal as _probe_refusal
from backend.services.mcp_servers import rediscover_oauth as _rediscover_oauth_service
from backend.services.mcp_servers import refresh_manifest as _refresh_manifest_service
from backend.services.mcp_servers import (
    resolve_mcp_server_auth_headers as _resolve_auth_headers_service,
)
from backend.services.mcp_servers import update_mcp_server as _update_mcp_server_service
from backend.services.oauth_consent import begin_own_consent_flow as _begin_own_consent_service

router = APIRouter(prefix="/api/admin/tools/mcp-servers", tags=["admin-mcp-servers"])


@router.get("", response_model=list[McpServerResponse])
async def list_mcp_servers(
    admin: AdminActor,
):
    return await _list_mcp_servers_service()


@router.get("/{server_id}", response_model=McpServerResponse)
async def get_mcp_server(
    server_id: UUID,
    admin: AdminActor,
):
    try:
        return await _get_mcp_server_service(server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/{server_id}/tools", response_model=list[ToolOut])
async def list_mcp_server_tools(
    server_id: UUID,
    admin: AdminActor,
):
    """Return the available tools for an MCP server.

    For ``native_mcp`` servers this reads the cached ``capability_manifest``.
    For ``wrapper`` servers this synthesises tools from the ``api_wrappers.operations`` list.
    Returns an empty list (not an error) when no manifest or operations are present.
    """
    try:
        return await _list_mcp_server_tools_service(server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.put("/{server_id}/tools/{tool_name:path}/ask", response_model=ToolAskModeOut)
async def set_tool_ask_mode_route(
    server_id: UUID, tool_name: str, body: ToolAskModeIn, admin: AdminActor
):
    """Set one tool's own "Ask before running": ``default`` follows the
    workspace setting, ``ask`` always asks the employee before the tool runs in chat,
    ``dont_ask`` never does. Every kind of server (MCP, local, wrapper, environment,
    service, built-in) - 404 for an unknown server or a tool it does not list now."""
    try:
        previous, mode = await tool_confirm.set_tool_ask_mode(
            admin, server_id, tool_name, body.mode
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return ToolAskModeOut(mcp_server_id=server_id, tool=tool_name, previous=previous, mode=mode)


@router.get("/{server_id}/manifest", response_model=McpServerManifest)
async def get_mcp_server_manifest(
    server_id: UUID,
    admin: AdminActor,
):
    """Return the server's manifest as stored, with its refresh time.

    Native: the cached ``capability_manifest``; wrapper: synthesised from its
    operations; local: the declared manifest. ``manifest`` is null when there
    is none.
    """
    try:
        return await _get_mcp_server_manifest_service(server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


# An OAuth refusal's body is a McpOAuthRefusal ``{code, field,
# message}``; any other refusal keeps a plain string ``detail``.
_OAUTH_REFUSALS = {
    409: {"model": McpOAuthRefusedResponse},
    422: {"model": McpOAuthRefusedResponse},
    502: {"model": McpOAuthRefusedResponse},
}


def _conflict_detail(exc: ConflictError) -> object:
    return exc.detail if exc.detail is not None else str(exc)


@router.post(
    "",
    response_model=McpServerResponse,
    status_code=status.HTTP_201_CREATED,
    responses=_OAUTH_REFUSALS,
)
async def create_mcp_server(
    body: McpServerCreate,
    admin: AdminActor,
):
    try:
        return await _create_mcp_server_service(admin, body)
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_conflict_detail(exc)
        ) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.patch("/{server_id}", response_model=McpServerResponse, responses=_OAUTH_REFUSALS)
async def patch_mcp_server(
    server_id: UUID,
    body: McpServerPatch,
    admin: AdminActor,
):
    try:
        return await _update_mcp_server_service(admin, server_id, body)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_conflict_detail(exc)
        ) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mcp_server(
    server_id: UUID,
    admin: AdminActor,
):
    try:
        await _delete_mcp_server_service(admin, server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{server_id}/enable", response_model=McpServerResponse)
async def enable_mcp_server(
    server_id: UUID,
    admin: AdminActor,
):
    try:
        return await _enable_mcp_server_service(admin, server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{server_id}/disable", response_model=McpServerResponse)
async def disable_mcp_server(
    server_id: UUID,
    admin: AdminActor,
):
    try:
        return await _disable_mcp_server_service(admin, server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{server_id}/refresh",
    response_model=ManifestRefreshResult,
    # 503: the acting admin's OAuth token could not be refreshed right now
    # (a transient IdP failure) — try again.
    responses={
        400: {"model": McpRefreshRefusedResponse},
        503: {"model": McpRefreshRefusedResponse},
    },
)
async def refresh_manifest(
    server_id: UUID,
    admin: AdminActor,
):
    """Fetch tools/list live and update the cached capability manifest.

    Resolves auth as the CALLING ADMIN (``acting_user_id=admin.id``)
    — a ``per_user`` server (never a shared key) resolves as the
    admin's own stored credential (same ``oauth_tokens`` row an employee's
    ``PUT /api/me/tokens/{server_id}`` would write); with none stored, this
    400s with the reason (``ValidationError``'s own status-code hint). An
    OAuth server resolves as the admin's own OAuth token,
    refreshed if expired; with none, the 400's ``detail`` is a
    ``McpAuthSkipDetail`` (``code="needs_admin_oauth_connect"``).
    """
    try:
        return await _refresh_manifest_service(server_id, acting_user_id=admin.id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{server_id}/connect-my-account", response_model=McpOAuthConnectStart)
async def connect_my_mcp_account(
    server_id: UUID,
    admin: AdminActor,
):
    """Start the calling admin's OWN OAuth consent for an OAuth server.

    Returns the authorize URL to open in a popup — the existing consent
    flow (``backend.oauth.consent.begin_consent``) and its callback; the
    portal claims the result and the token is stored as the
    admin's own ``oauth_tokens`` row; the manifest
    refresh and Test connection then run as the admin. 400 when the server
    does not use OAuth.
    """
    try:
        authorize_url, state = await _begin_own_consent_service(server_id, admin.id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return McpOAuthConnectStart(authorize_url=authorize_url, state=state)


@router.post(
    "/{server_id}/rediscover-oauth",
    response_model=OAuthRediscoverResult,
    responses={**_OAUTH_REFUSALS, 400: {"model": McpOAuthRefusedResponse}},
)
async def rediscover_mcp_server_oauth(
    server_id: UUID,
    admin: AdminActor,
):
    """Re-run OAuth discovery for an OAuth server.

    Updates only the values discovery (or dynamic client registration)
    supplied — never one the admin entered — and returns what changed.
    400 when the server does not use OAuth; 422 when its settings were
    entered manually (nothing to re-discover), the authorization server
    changed under a typed client (re-enter it), or a re-registration is
    refused; 409 when the server changed meanwhile; 502 when discovery fails.
    """
    try:
        return await _rediscover_oauth_service(admin, server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_conflict_detail(exc)
        ) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc


@router.post("/{server_id}/test", response_model=McpTestResult)
async def test_mcp_server(
    server_id: UUID,
    admin: AdminActor,
):
    """Live connectivity probe.

    Resolves auth as the CALLING ADMIN (``acting_user_id=admin.id``)
    — see ``refresh_manifest`` above. ``McpTestResult.needs_admin_credential``
    is set whenever the skip reason is specifically "this admin has no
    stored credential for this per_user server", so the admin UI can
    offer to store one inline instead of just showing the failure.
    ``needs_admin_oauth_connect`` is its OAuth counterpart:
    the admin has no usable token for this OAuth server, so the UI offers
    "Connect your account".
    """
    try:
        server = await _get_mcp_server_service(server_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    refusal = _probe_refusal(server)
    if refusal is not None:  # an execution environment has nothing to probe
        raise HTTPException(status_code=refusal.status_code, detail=refusal.http_detail)

    auth = await _resolve_auth_headers_service(server_id, acting_user_id=admin.id)
    if auth.skip_reason is not None:
        return McpTestResult(
            reachable=False,
            error=auth.skip_reason,
            needs_admin_credential=auth.needs_admin_credential,
            needs_admin_oauth_connect=auth.needs_admin_oauth_connect,
        )

    start = time.monotonic()
    try:
        manifest = await fetch_manifest(server.base_url, auth_headers=auth.headers)
        latency_ms = int((time.monotonic() - start) * 1000)
        return McpTestResult(
            reachable=True,
            latency_ms=latency_ms,
            tool_count=len(manifest_tools(manifest)),
        )
    except ManifestFetchError as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        if _is_admin_oauth_token_refused(server, auth, exc.status_code):
            # Upstream refused the admin's own OAuth token (e.g.
            # revoked) — offer Connect again, as with no token.
            return McpTestResult(
                reachable=False,
                latency_ms=latency_ms,
                error=_admin_oauth_connect_reason(server.display_name),
                needs_admin_oauth_connect=True,
            )
        return McpTestResult(reachable=False, latency_ms=latency_ms, error=str(exc))
    except httpx.TimeoutException:
        latency_ms = int((time.monotonic() - start) * 1000)
        return McpTestResult(
            reachable=False, latency_ms=latency_ms, error="Connection timed out after 10s"
        )
    except httpx.HTTPError as exc:
        latency_ms = int((time.monotonic() - start) * 1000)
        return McpTestResult(
            reachable=False,
            latency_ms=latency_ms,
            error=f"Transport error: {type(exc).__name__}: {exc}",
        )
