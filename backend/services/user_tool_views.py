"""Each employee's own view of a per-user static MCP server.

A per-user static server (``is_per_user_static_server``: ``native_mcp`` +
``auth_type=static_api_key`` + ``credential_scope=per_user``) sends each
employee's own credential on their calls, but has ONE tool catalogue for
everyone (``mcp_servers.capability_manifest``, the admin's). The view
(``user_mcp_tool_views``) records which tool names a ``tools/list`` made with
THIS employee's credential returned, so the subagent offers them only the
declared tools their credential can also see
(``backend.rbac.enforce.unavailable_tools_by_skill``). It narrows the offer;
it never adds a tool, and it is not part of the access gate.

The one module that writes a view. A view is fetched:

  - when the employee stores or replaces their credential
    (``backend.services.me.set_static_credential`` → ``fetch_view``);
  - lazily at dispatch, when it is missing or older than
    ``USER_TOOL_VIEW_TTL_SECONDS`` (``PersonaSubagent.run`` →
    ``refresh_view_if_stale``);
  - on the next dispatch after the upstream refused a tool for the
    employee's credential (``PersonaSubagent._dispatch_tool_call`` →
    ``mark_view_stale``, which fetches nothing itself).

Never from the background manifest refresher, which acts as nobody.

The ``tools/list`` answer is validated at fetch (``fetch_manifest``).
An invalid answer, a transport failure or a timeout is a failed
fetch, and a failed fetch never fails its caller: it is logged at INFO (the
exception class only — an upstream's error text may echo the credential
back), the previous view, or none, is kept, and a dispatch does not retry it
for ``USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS``. ``{"tools": []}`` — a real
answer — stores an empty view. The credential and the header built from it
are never logged.

Every function takes the CALLER's session and never opens one of its own:
the dispatch-time callers run on the turn's own session. Each public writer
commits that session, as ``PersonaSubagent._ensure_tool_in_manifest`` does
for the catalogue, so a view written mid-turn survives the turn rolling back
on a later failure; the write itself runs in a SAVEPOINT so a failed
statement (e.g. the credential row deleted meanwhile) leaves the caller's
transaction usable.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from backend.constants import (
    USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS,
    USER_TOOL_VIEW_FETCH_TIMEOUT_SECONDS,
    USER_TOOL_VIEW_TTL_SECONDS,
)
from backend.db.models.credentials import OauthToken, UserMcpToolView
from backend.identity.tokens import get_user_token
from backend.mcp_client.client import build_static_auth_header
from backend.mcp_client.manifest import fetch_manifest, manifest_tool_names
from backend.services.mcp_credentials import has_remote_tool_view

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)

# The ``checked_at`` a view is given when the upstream refuses one of its
# tools for the employee's credential (``mark_view_stale``): the epoch, older
# than any TTL, so the next dispatch re-fetches it. The names are kept rather
# than the row deleted: until a re-fetch succeeds the old view still narrows
# the offer, where a deleted row would widen it to every declared tool.
USER_TOOL_VIEW_STALE_AT = datetime(1970, 1, 1, tzinfo=UTC)


# Per-process backoff after a failed fetch: (user_id,
# server_id) -> the ``time.monotonic()`` before which a dispatch does not
# try that fetch again. Per process by design — each ``web`` replica and the
# worker keep their own, which only bounds how often each retries; nothing
# about the view's correctness depends on it. Set by a failed fetch,
# cleared by a successful one and by ``clear_fetch_backoff`` (a newly
# stored credential fetches at once).
_retry_not_before: dict[tuple[UUID, UUID], float] = {}
_clock = time.monotonic


def clear_fetch_backoff(user_id: UUID, server_id: UUID) -> None:
    """Forget a failed fetch's backoff for *user_id* on *server_id*."""
    _retry_not_before.pop((user_id, server_id), None)


def _backing_off(user_id: UUID, server_id: UUID) -> bool:
    return _clock() < _retry_not_before.get((user_id, server_id), float("-inf"))


def view_ttl() -> timedelta:
    """``USER_TOOL_VIEW_TTL_SECONDS`` — resolved and validated at import
    (``backend.constants``), so reading it here never raises."""
    return timedelta(seconds=USER_TOOL_VIEW_TTL_SECONDS)


async def view_checked_at(db: AsyncSession, user_id: UUID, server_id: UUID) -> datetime | None:
    """When *user_id*'s view of *server_id* was fetched, or ``None`` if there is none.

    Read as a column scalar so a long-lived session never hands back a stale
    identity-map value.
    """
    result = await db.execute(
        select(UserMcpToolView.checked_at).where(
            UserMcpToolView.user_id == user_id,
            UserMcpToolView.mcp_server_id == server_id,
        )
    )
    return result.scalar_one_or_none()


async def fetch_view(db: AsyncSession, user_id: UUID, server: McpServer) -> bool:
    """``tools/list`` on *server* with *user_id*'s own credential; store the names.

    Returns True when a view was stored. Returns False, storing nothing and
    leaving any previous view as it was, when *server* is not a per-user
    static server, *user_id* has no credential stored for it, the fetch (or
    the write) fails, or the credential was replaced or removed while the
    fetch was in flight — the last three logged at INFO. Commits the
    caller's session once the write step is reached.
    """
    if not has_remote_tool_view(server):
        return False
    # Which credential this fetch is made with: its stored
    # ciphertext, read BEFORE the plaintext. pgcrypto's pgp_sym_encrypt
    # salts every encryption, so a replace always stores different bytes —
    # even for the same key — while nothing else rewrites the column but
    # the admin's rekey. (``last_refreshed_at`` is no marker: a replace sets
    # it to NULL, which is what a first store leaves too.)
    fingerprint = await _credential_ciphertext(db, user_id, server.id)
    if fingerprint is None:
        return False
    credential = await get_user_token(db, user_id, server.id)
    if credential is None:
        return False
    headers = build_static_auth_header(
        server.credential_scheme, server.credential_header, credential
    )
    try:
        manifest = await fetch_manifest(
            server.base_url,
            auth_headers=headers,
            timeout_s=USER_TOOL_VIEW_FETCH_TIMEOUT_SECONDS,
        )
        names = sorted(manifest_tool_names(manifest))
    except Exception as exc:  # noqa: BLE001 - any failure keeps the previous view
        _retry_not_before[(user_id, server.id)] = _clock() + USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS
        logger.info(
            "Could not fetch user %s's tool view of MCP server %r (%s) — keeping the "
            "previous view, if any; not retried at dispatch for %ds",
            user_id,
            server.display_name,
            type(exc).__name__,
            USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS,
        )
        return False
    clear_fetch_backoff(user_id, server.id)

    now = datetime.now(UTC)
    stmt = insert(UserMcpToolView).values(
        user_id=user_id, mcp_server_id=server.id, tool_names=names, checked_at=now
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[UserMcpToolView.user_id, UserMcpToolView.mcp_server_id],
        set_={"tool_names": stmt.excluded.tool_names, "checked_at": stmt.excluded.checked_at},
    )
    try:
        async with db.begin_nested():
            # Written only while the credential row still holds the bytes the
            # fetch was made with. The row is locked first, so a replace
            # committing meanwhile is seen here (READ COMMITTED re-reads a
            # locked row) and a replace starting now waits for this commit.
            current = await _credential_ciphertext(db, user_id, server.id, lock=True)
            superseded = current != fingerprint
            if not superseded:
                await db.execute(stmt)
    except Exception as exc:  # noqa: BLE001 - e.g. the credential row deleted meanwhile
        logger.info(
            "Could not store user %s's tool view of MCP server %r (%s)",
            user_id,
            server.display_name,
            type(exc).__name__,
        )
        return False
    # Commit either way: it releases the row lock taken above, which a
    # replace would otherwise wait on for the rest of the caller's turn.
    await db.commit()
    if superseded:
        logger.info(
            "Not storing user %s's tool view of MCP server %r: the credential it was "
            "fetched with has been replaced or removed since",
            user_id,
            server.display_name,
        )
        return False
    logger.info(
        "Stored user %s's tool view of MCP server %r (%d tool(s))",
        user_id,
        server.display_name,
        len(names),
    )
    return True


async def _credential_ciphertext(
    db: AsyncSession, user_id: UUID, server_id: UUID, *, lock: bool = False
) -> bytes | None:
    """The stored (encrypted) credential bytes of *user_id* on *server_id* —
    an identity of the credential, never decrypted here; ``None`` if none."""
    stmt = select(OauthToken.access_token).where(
        OauthToken.user_id == user_id, OauthToken.mcp_server_id == server_id
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def refresh_view_if_stale(db: AsyncSession, user_id: UUID, server: McpServer) -> None:
    """Fetch *user_id*'s view of *server* when it is missing or older than the TTL.

    For the dispatch path: a per-user static server only, silent (never
    prompts, never raises — a failed fetch keeps the previous view). A view
    whose ``checked_at`` is within ``USER_TOOL_VIEW_TTL_SECONDS`` of now is
    fresh and nothing is fetched; nor is anything fetched within
    ``USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS`` of a failed fetch for the same
    user and server in this process.
    """
    if not has_remote_tool_view(server):
        return
    checked_at = await view_checked_at(db, user_id, server.id)
    if checked_at is not None and checked_at > datetime.now(UTC) - view_ttl():
        return
    if _backing_off(user_id, server.id):
        return
    await fetch_view(db, user_id, server)


async def mark_view_stale(db: AsyncSession, user_id: UUID, server_id: UUID) -> None:
    """Make the next dispatch re-fetch *user_id*'s view of *server_id*.

    Called when the upstream refused a tool for the employee's own
    credential. Sets ``checked_at`` to ``USER_TOOL_VIEW_STALE_AT`` and keeps
    the names (until a re-fetch succeeds the old view still narrows the
    offer); a no-op when there is no view. Fetches nothing. Never raises —
    it runs on a failing call's path. Commits the caller's session when a
    view was marked.
    """
    try:
        async with db.begin_nested():
            result = await db.execute(
                update(UserMcpToolView)
                .where(
                    UserMcpToolView.user_id == user_id,
                    UserMcpToolView.mcp_server_id == server_id,
                )
                .values(checked_at=USER_TOOL_VIEW_STALE_AT)
            )
        if result.rowcount:
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - never mask the refusal being raised
        logger.warning(
            "Could not mark user %s's tool view of mcp_server_id=%s stale (%s)",
            user_id,
            server_id,
            type(exc).__name__,
        )


async def delete_view(db: AsyncSession, user_id: UUID, server_id: UUID) -> None:
    """Delete *user_id*'s view of *server_id* (no commit — the caller's
    transaction decides). For a credential being replaced: the old view
    described the old credential."""
    await db.execute(
        delete(UserMcpToolView).where(
            UserMcpToolView.user_id == user_id,
            UserMcpToolView.mcp_server_id == server_id,
        )
    )


async def delete_views_for_server(db: AsyncSession, server_id: UUID) -> None:
    """Delete every employee's view of *server_id* (no commit). For a server
    edit that keeps the credential rows but changes what a view describes."""
    await db.execute(delete(UserMcpToolView).where(UserMcpToolView.mcp_server_id == server_id))
