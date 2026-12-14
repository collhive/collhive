"""Genuine multi-connection concurrency test for the OAuth token-refresh
advisory lock.

``backend/identity/tokens.py::_refresh_with_lock`` takes a
**transaction-scoped** PostgreSQL advisory lock
(``pg_advisory_xact_lock`` — auto-released on commit *or* rollback,
deliberately) and then, in that SAME transaction, re-checks the token, reads
the encrypted refresh_token, calls the IdP, and writes the new token. That
guarantee — "at most one concurrent refresh actually calls the IdP; every
other caller observes the already-refreshed token" — can only be
demonstrated with GENUINELY concurrent, independent connections. A
sequential "call A, then call B" test proves nothing: nothing physically
overlaps, so the lock is never actually contended.

This mirrors ``test_automation_engine_concurrency.py``'s established shape
for the automations engine's own advisory lock: two brand-new
engines/connection pools (never sharing a connection), an artificial delay
inside the mocked IdP call to hold the winning transaction open long enough
for the loser's lock-acquire to genuinely block behind it, and an
``asyncio.wait_for`` bound around the whole race (this repo has
no pytest timeout, so an unbounded wait would hang the pre-commit hook
forever instead of failing cleanly).

⚠️ Uses REAL, COMMITTED sessions on purpose — genuine cross-connection
concurrency needs genuinely committed state, which the transactional-rollback
fixture every other integration test in this suite relies on would defeat.
Cleans up everything it commits in its own ``finally``.

**Red/green proof (not re-run automatically here):** the assertions below fail if
``backend.services._identity_tokens.take_advisory_xact_lock`` is made a no-op — both
connections then proceed to call the (mocked) IdP independently, the IdP-call count is 2
instead of 1, and the two connections observe different "new" access tokens instead of a
single shared one.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AuditOauthEvent
from backend.db.models.identity import User
from backend.identity.tokens import get_or_refresh_token
from backend.tests.fixtures.oauth_consent import stream_via_post

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

# Every concurrency wait in this file is bounded by this — see the module
# docstring's note.
CONCURRENCY_TIMEOUT = 30

# How long the mocked IdP call sleeps before responding — long enough that
# the OTHER connection's lock-acquire has time to arrive at Postgres and
# genuinely block behind the winner, on any reasonably-loaded dev box or CI
# runner (a real advisory-lock round trip is sub-millisecond).
_IDP_CALL_DELAY_SECONDS = 0.5


def _new_worker() -> tuple[AsyncEngine, async_sessionmaker]:
    """A brand-new engine + sessionmaker — a genuinely separate connection
    pool, standing in for a separate worker PROCESS (never shares a
    connection with any other worker created this way in the same test)."""
    engine = create_async_engine(ASYNC_URL)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _make_user_committed(maker: async_sessionmaker) -> User:
    async with maker() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_oauth_server_committed(maker: async_sessionmaker) -> McpServer:
    async with maker() as s:
        server = McpServer(
            display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="oauth",
            oauth_client_id="client-123",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_token_url="https://idp.example.com/token",
            oauth_scopes=["read"],
        )
        s.add(server)
        await s.flush()
        await s.execute(
            text(
                "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt('secret-xyz', :key)"
                " WHERE id = :id"
            ),
            {"key": KEY, "id": str(server.id)},
        )
        await s.commit()
        await s.refresh(server)
        return server


async def _store_expired_token_committed(
    maker: async_sessionmaker, user_id: uuid.UUID, server_id: uuid.UUID
) -> None:
    """A token whose access_token is already expired but whose refresh_token
    is valid — exactly the state that forces ``get_or_refresh_token`` down
    the ``_refresh_with_lock`` path."""
    async with maker() as s:
        past = datetime.now(UTC) - timedelta(minutes=5)
        await s.execute(
            text(
                "INSERT INTO oauth_tokens"
                " (user_id, mcp_server_id, access_token, refresh_token, expires_at, scopes)"
                " VALUES (:u, :s, pgp_sym_encrypt(:a, :key), pgp_sym_encrypt(:r, :key),"
                "         :expires_at, :scopes)"
            ),
            {
                "u": str(user_id),
                "s": str(server_id),
                "a": "old-access-token",
                "r": "old-refresh-token",
                "key": KEY,
                "expires_at": past,
                "scopes": ["read"],
            },
        )
        await s.commit()


async def _token_row_count(
    maker: async_sessionmaker, user_id: uuid.UUID, server_id: uuid.UUID
) -> int:
    async with maker() as s:
        result = await s.execute(
            text("SELECT count(*) FROM oauth_tokens WHERE user_id = :u AND mcp_server_id = :s"),
            {"u": str(user_id), "s": str(server_id)},
        )
        return result.scalar_one()


async def _cleanup_committed_rows(
    maker: async_sessionmaker, *, user_id: uuid.UUID, server_id: uuid.UUID
) -> None:
    """FK-safe delete of everything this test commits.

    ``audit_oauth_events``/``oauth_tokens`` both cascade from ``mcp_servers``
    (``ON DELETE CASCADE`` on both FKs) and ``oauth_tokens.user_id`` also
    cascades from ``users`` — but ``AuditOauthEvent`` carries no cascade
    guarantee we want to rely on implicitly here, so it is deleted
    explicitly first, mirroring ``test_automation_engine_concurrency.py``'s
    ``_cleanup_committed_rows`` ordering discipline (append-only audit tables
    never auto-cascade by convention; delete them before the rows they
    reference, then the user, then the role, then the server).
    """
    async with maker() as s:
        await s.execute(delete(AuditOauthEvent).where(AuditOauthEvent.user_id == user_id))
        await s.execute(text("DELETE FROM oauth_tokens WHERE user_id = :u"), {"u": str(user_id)})
        await s.execute(delete(User).where(User.id == user_id))
        await s.execute(delete(McpServer).where(McpServer.id == server_id))
        await s.commit()


def _patch_slow_idp(call_log: list[str]):
    """Patch ``identity.tokens``'s ``httpx.AsyncClient`` (patch-where-imported
    — that module does ``import httpx`` at module scope) so every POST sleeps
    ``_IDP_CALL_DELAY_SECONDS`` before responding with a token distinguishable
    by call order, and records one entry per call in *call_log*."""

    async def _mock_post(url, data=None, **kwargs):
        call_log.append(data.get("refresh_token", "") if data else "")
        await asyncio.sleep(_IDP_CALL_DELAY_SECONDS)
        return httpx.Response(
            200,
            json={
                "access_token": f"new-access-token-{len(call_log)}",
                "refresh_token": f"new-refresh-token-{len(call_log)}",
                "expires_in": 3600,
                "scope": "read",
            },
            request=httpx.Request("POST", "https://idp.example.com/token"),
        )

    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(side_effect=_mock_post)
    mock_http.stream = stream_via_post(mock_http.post)
    return patch("backend.identity.tokens.httpx.AsyncClient", return_value=mock_http)


@pytest.mark.asyncio
async def test_concurrent_refresh_calls_idp_exactly_once():
    """Two concurrent ``get_or_refresh_token`` calls on SEPARATE connections
    for the SAME (user, server): exactly one performs the IdP call, the
    other observes the already-refreshed token via the re-check-after-lock
    path, and only one oauth_tokens row results."""
    engine_a, maker_a = _new_worker()
    engine_b, maker_b = _new_worker()
    user = None
    server = None
    try:
        user = await _make_user_committed(maker_a)
        server = await _make_oauth_server_committed(maker_a)
        await _store_expired_token_committed(maker_a, user.id, server.id)

        call_log: list[str] = []
        db_a = maker_a()
        db_b = maker_b()
        try:
            with _patch_slow_idp(call_log):
                results = await asyncio.wait_for(
                    asyncio.gather(
                        get_or_refresh_token(db_a, user.id, server.id),
                        get_or_refresh_token(db_b, user.id, server.id),
                    ),
                    timeout=CONCURRENCY_TIMEOUT,
                )
        finally:
            await db_a.close()
            await db_b.close()

        (token_a, status_a), (token_b, status_b) = results

        assert status_a == "ok", f"connection A did not resolve to ok: {status_a!r}"
        assert status_b == "ok", f"connection B did not resolve to ok: {status_b!r}"
        assert len(call_log) == 1, (
            f"expected exactly ONE call to the IdP across both concurrent "
            f"connections, got {len(call_log)} — the advisory lock did not "
            f"serialize the refresh"
        )
        assert token_a == token_b, (
            "both connections must observe the SAME refreshed access token "
            f"(one performed the refresh, the other re-checked and found "
            f"it) — got token_a={token_a!r} token_b={token_b!r}"
        )
        assert token_a == "new-access-token-1"

        row_count = await _token_row_count(maker_a, user.id, server.id)
        assert row_count == 1, f"expected exactly one oauth_tokens row, found {row_count}"
    finally:
        if user is not None and server is not None:
            await _cleanup_committed_rows(maker_a, user_id=user.id, server_id=server.id)
        await engine_a.dispose()
        await engine_b.dispose()
