"""Service layer for the caller's own profile and connected OAuth tokens.

Backs ``backend/api/me.py`` AND ``backend/api/auth_web.py``'s ``/me`` route —
both are the SAME logical operation (reload the caller fresh by id, touch
``last_seen_at``, return the profile+role) reached via two different auth
transports (bearer/cookie-dual vs cookie-only), so ``touch_last_seen_and_get_profile``
is the single place that logic lives rather than being duplicated per router.

Session-owning (shape (a) — see ``docs/claude-roles/CLAUDE-CODER.md``): every function opens its
own session via the seam and commits internally. Callers pass a plain
``user_id: UUID`` — the caller's own id from the frozen ``Actor`` the auth
boundary already resolved, never a session or an ORM row (see
``backend/services/actor.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from backend.db.constants import McpCredentialScope, UserRole
from backend.services import _auth_shared, service_sessions, user_tool_views
from backend.services._dev_seed import is_dev_seed_user
from backend.services._session import session
from backend.services._wrapper_key_rules import clean_credential
from backend.services.credential_crypto import encrypt_value
from backend.services.effective_access import effective_flags
from backend.services.errors import NotFoundError, ValidationError
from backend.services.usage_boxes import UsageBoxes


@dataclass(frozen=True)
class MeProfile:
    """The caller's own profile, including their role (``admin``/``user``)."""

    id: UUID
    email: str
    display_name: str
    active: bool
    role: str
    is_dev_seed: bool
    debug_enabled: bool
    usage: UsageBoxes
    last_seen_at: datetime | None
    created_at: datetime
    # Whether the Prompt improvement model list is set (the composer's Improve my prompt button).
    prompt_improvement: bool = False
    # Whether the workspace allows phone and desktop notifications (the chat's Notifications item).
    push_notifications: bool = True


@dataclass(frozen=True)
class OauthTokenInfo:
    """Metadata for one of the caller's connected OAuth integrations.

    SECURITY: never carries access_token/refresh_token — only metadata.

    ``is_static_credential``/``credential_scheme`` distinguish a real OAuth token from a per-user
    static
    credential stored in this same row shape (``server.auth_type ==
    "static_api_key"``) — the employee surfaces use this to offer a
    "Replace" action (re-opening CredentialForm) instead of Disconnect
    being the only way to change a stored value.
    """

    mcp_server_id: UUID
    server_display_name: str
    scopes: list[str]
    expires_at: datetime | None
    last_refreshed_at: datetime | None
    valid: bool
    is_static_credential: bool
    credential_scheme: str | None


async def _prompt_improvement_enabled(db) -> bool:
    from backend.services import prompt_improvement

    return await prompt_improvement.is_enabled(db)


async def _push_notifications_enabled(db) -> bool:
    from backend.services import push_notifications

    return await push_notifications.workspace_enabled(db)


async def touch_last_seen_and_get_profile(user_id: UUID) -> MeProfile:
    """Reload the caller fresh, write ``last_seen_at``, and return their profile.

    The auth boundary hands routes a frozen ``Actor`` — never a
    row to mutate — so this reloads the caller by id in a session THIS
    function owns and writes through (the reload-then-write shape; a detached
    mutate-and-commit-elsewhere is a SILENT no-op). Raises
    ``NotFoundError`` if the user vanished between authentication and this
    call — the caller decides the HTTP status for that (401, not the usual
    404, at both existing call sites).
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:  # pragma: no cover - the caller authenticated moments ago
            raise NotFoundError("User no longer exists")
        user.last_seen_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(user)
        flags = await effective_flags(db, user)  # direct or through a group
        return MeProfile(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            active=user.active,
            role=UserRole.ADMIN.value if flags.is_admin else user.role,  # effective
            is_dev_seed=is_dev_seed_user(user),
            debug_enabled=flags.debug,
            usage=flags.usage,
            last_seen_at=user.last_seen_at,
            created_at=user.created_at,
            prompt_improvement=await _prompt_improvement_enabled(db),
            push_notifications=await _push_notifications_enabled(db),
        )


async def list_oauth_tokens(user_id: UUID) -> list[OauthTokenInfo]:
    """Metadata for all OAuth tokens belonging to *user_id*.

    SECURITY: selects only metadata columns — access_token and refresh_token
    are never fetched or returned.
    """
    async with session() as db:
        rows = await _auth_shared.list_oauth_tokens_for_user(db, user_id)

    now = datetime.now(UTC)
    result: list[OauthTokenInfo] = []
    for row in rows:
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        valid = expires is None or expires > now
        result.append(
            OauthTokenInfo(
                mcp_server_id=row.mcp_server_id,
                server_display_name=row.display_name,
                scopes=row.scopes or [],
                expires_at=row.expires_at,
                last_refreshed_at=row.last_refreshed_at,
                valid=valid,
                is_static_credential=row.auth_type == "static_api_key",
                credential_scheme=row.credential_scheme
                if row.auth_type == "static_api_key"
                else None,
            )
        )
    return result


async def delete_oauth_token(user_id: UUID, mcp_server_id: UUID) -> None:
    """Delete the caller's OAuth token for *mcp_server_id*.

    Raises ``NotFoundError`` if no such token exists (the caller maps this to
    404, matching the pre-refactor handler). Also the delete path for a
    per-user static credential — both live in the same
    ``oauth_tokens`` row shape, so this one function already covers both;
    the employee-facing "Disconnect" action is unchanged either way.
    """
    async with session() as db:
        token = await _auth_shared.get_oauth_token(db, user_id, mcp_server_id)
        if token is None:
            raise NotFoundError("Token not found")
        await _auth_shared.delete_oauth_token(db, user_id, mcp_server_id)
        await db.commit()
    # A service that keeps a process per employee started it with this credential.
    await service_sessions.end_sessions(mcp_server_id, user_id=user_id)


async def set_static_credential(user_id: UUID, mcp_server_id: UUID, credential: str) -> None:
    """Store (or replace) the caller's own per-user static credential.

    Only valid for a server with ``auth_type="static_api_key"`` and
    ``credential_scope="per_user"`` — raises ``ValidationError`` otherwise
    (a ``shared`` server has nothing for an individual employee to store;
    an ``oauth``/``none`` server has no static credential at all). Raises
    ``NotFoundError`` if the server doesn't exist, or ``ValidationError`` if
    *credential* is blank. Stored via the SAME per-(user, server)
    ``oauth_tokens`` row OAuth tokens use (access_token = the credential, no
    refresh token, no expiry) — reuses its encryption and key-rotation
    machinery rather than adding a second credential store. The plaintext
    credential is never logged.

    Then fetches the caller's own tool view of the server with that
    credential (``backend.services.user_tool_views.fetch_view``);
    the view of a replaced credential is deleted first. A failed fetch is
    logged and changes nothing about the result.
    """
    if not credential or not credential.strip():
        raise ValidationError("credential must not be blank")
    credential = clean_credential(credential, field="credential")

    async with session() as db:
        server = await _auth_shared.get_mcp_server_for_credential(db, mcp_server_id)
        if server is None:
            raise NotFoundError("MCP server not found")
        is_per_user_static = (
            server.auth_type == "static_api_key"
            and server.credential_scope == McpCredentialScope.PER_USER
        )
        if not is_per_user_static:
            raise ValidationError(
                "This server does not accept a per-user credential — it must have "
                "auth_type=static_api_key and credential_scope=per_user"
            )

        encrypted = await encrypt_value(db, credential)
        assert encrypted is not None  # credential is non-blank, checked above
        await _auth_shared.upsert_static_credential(db, user_id, mcp_server_id, encrypted)
        # A replaced credential's row is updated in place, so the
        # FK cascade never fires — the view fetched with the OLD credential
        # goes in the same transaction as the new credential goes in.
        await user_tool_views.delete_view(db, user_id, mcp_server_id)
        await db.commit()

        # Fetch this employee's view of the server with the
        # credential just stored. Best effort: a failed fetch stores no view
        # (logged at INFO) and the stored credential stands either way.
        user_tool_views.clear_fetch_backoff(user_id, mcp_server_id)
        await user_tool_views.fetch_view(db, user_id, server)
    # A service that keeps a process per employee started it with the old credential.
    await service_sessions.end_sessions(mcp_server_id, user_id=user_id)
