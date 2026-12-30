from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from backend.auth.dual import get_current_user_dual
from backend.auth.jwt import get_current_user
from backend.schemas.tool_ask_grants import ToolAskGrantOut
from backend.schemas.usage import UsageBoxesOut
from backend.schemas.users import UserRoleLiteral
from backend.services import me as me_service
from backend.services import tool_ask_grants as grants_service
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.usage_boxes import UsageBoxes
from backend.services.usage_view import effective_visibility

router = APIRouter(tags=["me"])


class MeResponse(BaseModel):
    id: UUID
    email: str
    display_name: str
    active: bool
    # ``admin`` or ``user``.
    role: UserRoleLiteral
    # True only for the dev-auth-bypass seed admin. It no
    # longer gates debug — ``can_debug`` does.
    is_dev_seed: bool = False
    # The caller's debug grant (``users.debug_enabled``) — the
    # same column the chat and Admin Assistant WebSockets gate the debug
    # payloads on, so a client renders its DEBUG switch from this alone and
    # never re-derives the rule.
    can_debug: bool = False
    # What the caller is shown of the model names, tokens and
    # estimated cost of their answers - the EFFECTIVE boxes (their own and their
    # groups', per box the most permissive; a DEBUG user always all three), so a
    # client shows or hides the usage line and the conversation's Usage entry
    # from this alone. The server applies the same rule before it sends any usage.
    usage: UsageBoxesOut
    last_seen_at: datetime | None
    created_at: datetime
    # Whether the composer offers "Improve my prompt": true when an admin has set the Prompt
    # improvement model list (Models). A boolean only, never the model.
    can_improve_prompt: bool = False
    # Whether the workspace allows phone and desktop notifications: the chat shows its
    # Notifications item only then.
    push_notifications_enabled: bool = True

    model_config = {"from_attributes": True}


class MeTokenOut(BaseModel):
    """Metadata for one of the caller's connected OAuth integrations.

    SECURITY: never includes access_token or refresh_token — only metadata.

    ``is_static_credential``/``credential_scheme`` let the client render a "Replace" action
    (re-opening
    CredentialForm) for a per-user static credential row, instead of
    Disconnect being the only way to change one.
    """

    mcp_server_id: UUID
    server_display_name: str
    scopes: list[str]
    expires_at: datetime | None
    last_refreshed_at: datetime | None
    valid: bool
    is_static_credential: bool = False
    credential_scheme: str | None = None

    model_config = {"from_attributes": True}


def _boxes_out(boxes: UsageBoxes) -> UsageBoxesOut:
    return UsageBoxesOut(model=boxes.model, tokens=boxes.tokens, cost=boxes.cost)


def build_me_response(profile: me_service.MeProfile) -> MeResponse:
    return MeResponse(
        id=profile.id,
        email=profile.email,
        display_name=profile.display_name,
        active=profile.active,
        role=profile.role,
        is_dev_seed=profile.is_dev_seed,
        can_debug=profile.debug_enabled,
        usage=_boxes_out(effective_visibility(profile.debug_enabled, profile.usage)),
        last_seen_at=profile.last_seen_at,
        created_at=profile.created_at,
        can_improve_prompt=profile.prompt_improvement,
        push_notifications_enabled=profile.push_notifications,
    )


@router.get("/api/me", response_model=MeResponse)
async def get_me(
    actor: Annotated[Actor, Depends(get_current_user)],
):
    # The auth boundary returns a frozen `Actor` — a value
    # object, not a row. This route needs fields beyond it (`created_at`,
    # `last_seen_at`) AND performs a write, so the service reloads the caller
    # fresh by `actor.id` in a session it owns and writes through. This is the
    # pattern for any route needing more than the Actor carries: load fresh
    # state in a service, never mutate anything handed across the auth
    # boundary.
    try:
        profile = await me_service.touch_last_seen_and_get_profile(actor.id)
    except NotFoundError as e:  # pragma: no cover - the caller authenticated moments ago
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(e)) from e
    return build_me_response(profile)


@router.get("/api/me/tokens", response_model=list[MeTokenOut])
async def list_my_tokens(
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> list[MeTokenOut]:
    """Return metadata for all OAuth tokens belonging to the caller.

    SECURITY: selects only metadata columns — access_token and refresh_token
    are never fetched or returned.
    """
    tokens = await me_service.list_oauth_tokens(user.id)
    return [
        MeTokenOut(
            mcp_server_id=t.mcp_server_id,
            server_display_name=t.server_display_name,
            scopes=t.scopes,
            expires_at=t.expires_at,
            last_refreshed_at=t.last_refreshed_at,
            valid=t.valid,
            is_static_credential=t.is_static_credential,
            credential_scheme=t.credential_scheme,
        )
        for t in tokens
    ]


@router.delete("/api/me/tokens/{mcp_server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_my_token(
    mcp_server_id: UUID,
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> None:
    """Delete the caller's OAuth token for the given MCP server (user-scoped).

    404 if the token does not exist; 204 on success.
    """
    try:
        await me_service.delete_oauth_token(user.id, mcp_server_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


class SetMyCredentialRequest(BaseModel):
    """Body for ``PUT /api/me/tokens/{mcp_server_id}``.

    Body-only, deliberately — the credential must never appear in a URL,
    which would land it in access/exception logs and browser history.
    """

    credential: str


@router.put("/api/me/tokens/{mcp_server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def set_my_credential(
    mcp_server_id: UUID,
    body: SetMyCredentialRequest,
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> None:
    """Store (or replace) the caller's own per-user static credential for an MCP server.

    Only valid for a server with ``auth_type=static_api_key`` and
    ``credential_scope=per_user`` — a ``shared``/``oauth``/``none`` server
    returns 422 (ValidationError's default status_code — see
    ``backend.services.errors.ValidationError``), matching this codebase's
    existing convention for a domain-validation failure rather than a
    malformed-request 400. 404 if the server doesn't exist. This is the
    credential-entry
    counterpart to the OAuth consent popup: the employee surfaces render a
    form here (instead of an OAuth redirect) when a tool call on a per-user
    static-credential server signals ``needs_credential`` — see
    ``backend/api/chat.py``.
    """
    try:
        await me_service.set_static_credential(user.id, mcp_server_id, body.credential)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e


@router.get("/api/me/tool-ask-grants", response_model=list[ToolAskGrantOut])
async def list_my_tool_ask_grants(
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> list[ToolAskGrantOut]:
    """The tools the caller chose "Approve and don't ask again" for,
    by server then tool. ``active`` is false while their security profile forbids
    the choice: the grant is kept but ignored."""
    return await grants_service.list_grants(user.id)


@router.delete("/api/me/tool-ask-grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_my_tool_ask_grant(
    grant_id: UUID,
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> None:
    """Revoke one of the caller's own grants (its card comes back). 404 for an unknown
    grant or another user's."""
    try:
        await grants_service.revoke_grant(user.id, grant_id)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e


@router.delete("/api/me/tool-ask-grants", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_all_my_tool_ask_grants(
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> None:
    """Revoke every grant of the caller's."""
    await grants_service.revoke_all(user.id)
