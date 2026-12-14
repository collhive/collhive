"""Each employee's own tool view of a per-user static MCP server.

Covers the table and the fetch on store/replace:

  1. ``me.set_static_credential`` (``PUT /api/me/tokens/{id}``) fetches the
     employee's view with the credential just stored: success stores the
     names; a failed fetch stores no view and the credential still stands;
     a replace re-fetches with the new credential, and a replace whose
     fetch fails leaves no view (the old one described the old credential).
     The credential never reaches a log record.
  2. The view follows the credential row: disconnect, the admin's
     revoke-all and server delete drop it through the FK cascade; a server
     edit that keeps the credential rows but changes what a view describes
     (per-user static -> shared, a new base URL) drops the server's views
     explicitly; an unrelated edit keeps them.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import USER_TOOL_VIEW_FETCH_TIMEOUT_SECONDS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.credentials import OauthToken, UserMcpToolView
from backend.mcp_client.manifest import ManifestFetchError
from backend.schemas.mcp_servers import McpServerPatch
from backend.services import mcp_servers as mcp_servers_service
from backend.services import me as me_service
from backend.services import user_tool_views
from backend.services.credentials import rotate_oauth_tokens
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_mcp_static_credentials import (
    SECRET,
    _make_role_user,
    _make_static_server,
    _store_user_credential,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
FETCH = "backend.services.user_tool_views.fetch_manifest"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n, "description": f"{n} tool"} for n in names]}


class _Upstream:
    """A fake ``tools/list``: records the headers of each call, answers with
    the next queued manifest or raises the next queued exception."""

    def __init__(self, *answers: dict | Exception) -> None:
        self.answers = list(answers)
        self.headers: list[dict | None] = []

    async def __call__(self, base_url, *, auth_headers=None, **_kw):
        self.headers.append(auth_headers)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def view_row(db: AsyncSession, user_id: uuid.UUID, server_id: uuid.UUID):
    return (
        await db.execute(
            select(UserMcpToolView)
            .where(
                UserMcpToolView.user_id == user_id,
                UserMcpToolView.mcp_server_id == server_id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def insert_view(
    db: AsyncSession,
    user_id: uuid.UUID,
    server_id: uuid.UUID,
    names: list[str],
    *,
    checked_at: datetime | None = None,
) -> None:
    db.add(
        UserMcpToolView(
            user_id=user_id,
            mcp_server_id=server_id,
            tool_names=names,
            checked_at=checked_at or datetime.now(UTC),
        )
    )
    await db.flush()


async def _per_user_server(db: AsyncSession):
    return await _make_static_server(db, credential_scope="per_user", static_api_key=None)


def _assert_secret_never_logged(caplog, secret: str = SECRET) -> None:
    formatter = logging.Formatter("%(message)s")
    for record in caplog.records:
        line = formatter.format(record)
        assert secret not in line, f"credential leaked into a log record: {line!r}"


# ---------------------------------------------------------------------------
# 1. Fetch on store / replace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_fetches_the_view_with_the_stored_credential(db, caplog):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    upstream = _Upstream(_manifest("read_rows", "write_rows"))

    before = datetime.now(UTC)
    with caplog.at_level(logging.DEBUG), patch(FETCH, new=upstream):
        await me_service.set_static_credential(user.id, server.id, SECRET)

    assert upstream.headers == [{"Authorization": f"Bearer {SECRET}"}]
    row = await view_row(db, user.id, server.id)
    assert row is not None
    assert row.tool_names == ["read_rows", "write_rows"]
    assert row.checked_at >= before
    _assert_secret_never_logged(caplog)


@pytest.mark.asyncio
async def test_store_whose_fetch_fails_keeps_the_credential_and_stores_no_view(db, caplog):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    # An upstream error that echoes the credential back: only the exception
    # class may be logged.
    upstream = _Upstream(ManifestFetchError(f"tools/list refused key {SECRET}"))

    with caplog.at_level(logging.DEBUG), patch(FETCH, new=upstream):
        await me_service.set_static_credential(user.id, server.id, SECRET)

    assert len(upstream.headers) == 1
    assert await view_row(db, user.id, server.id) is None
    token = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one_or_none()
    assert token is not None, "the credential store must succeed whatever the fetch did"
    infos = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "tool view" in r.getMessage()
    ]
    assert any("ManifestFetchError" in m for m in infos), infos
    _assert_secret_never_logged(caplog)


@pytest.mark.asyncio
async def test_replace_refetches_with_the_new_credential(db, caplog):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    upstream = _Upstream(_manifest("read_rows", "write_rows"), _manifest("read_rows"))

    with caplog.at_level(logging.DEBUG), patch(FETCH, new=upstream):
        await me_service.set_static_credential(user.id, server.id, "first-key")
        await me_service.set_static_credential(user.id, server.id, SECRET)

    assert upstream.headers == [
        {"Authorization": "Bearer first-key"},
        {"Authorization": f"Bearer {SECRET}"},
    ]
    row = await view_row(db, user.id, server.id)
    assert row is not None and row.tool_names == ["read_rows"]
    _assert_secret_never_logged(caplog)


@pytest.mark.asyncio
async def test_replace_whose_fetch_fails_leaves_no_view_of_the_old_credential(db):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    upstream = _Upstream(_manifest("read_rows"), ManifestFetchError("unreachable"))

    with patch(FETCH, new=upstream):
        await me_service.set_static_credential(user.id, server.id, "first-key")
        assert await view_row(db, user.id, server.id) is not None
        await me_service.set_static_credential(user.id, server.id, "second-key")

    assert await view_row(db, user.id, server.id) is None


@pytest.mark.asyncio
async def test_an_empty_tool_list_stores_an_empty_view(db):
    """``{"tools": []}`` is a real answer: the view is stored, empty."""
    user = await _make_role_user(db)
    server = await _per_user_server(db)

    with patch(FETCH, new=_Upstream({"tools": []})):
        await me_service.set_static_credential(user.id, server.id, SECRET)

    row = await view_row(db, user.id, server.id)
    assert row is not None
    assert row.tool_names == []


# What ``fetch_manifest`` raises for an answer it rejects: every tools/list answer is
# validated at fetch, whole or nothing.
_INVALID_ANSWER = ManifestFetchError(
    "tools/list returned an invalid result: result.tools.1.name: Input should be a valid string"
)


@pytest.mark.asyncio
async def test_an_invalid_answer_on_store_stores_no_view_keeps_the_credential_and_backs_off(
    db, caplog
):
    user = await _make_role_user(db)
    server = await _per_user_server(db)

    with caplog.at_level(logging.INFO), patch(FETCH, new=_Upstream(_INVALID_ANSWER)):
        await me_service.set_static_credential(user.id, server.id, SECRET)

    assert await view_row(db, user.id, server.id) is None
    token = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one_or_none()
    assert token is not None
    assert (user.id, server.id) in user_tool_views._retry_not_before
    assert any(
        "ManifestFetchError" in r.getMessage() for r in caplog.records if r.levelno == logging.INFO
    )


@pytest.mark.asyncio
async def test_an_invalid_answer_at_dispatch_keeps_the_previous_view_and_backs_off(db):
    """``refresh_view_if_stale`` → ``fetch_view``: a stale view whose
    re-fetch is rejected is kept as it was, and the next dispatch within the
    backoff does not ask again."""
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    await _store_user_credential(db, user.id, server.id, SECRET)
    old = datetime.now(UTC) - timedelta(days=3)
    await insert_view(db, user.id, server.id, ["read_rows"], checked_at=old)
    upstream = _Upstream(_INVALID_ANSWER)

    with patch(FETCH, new=upstream):
        await user_tool_views.refresh_view_if_stale(db, user.id, server)
        await user_tool_views.refresh_view_if_stale(db, user.id, server)

    assert len(upstream.headers) == 1
    row = await view_row(db, user.id, server.id)
    assert row.tool_names == ["read_rows"] and row.checked_at == old
    assert (user.id, server.id) in user_tool_views._retry_not_before


@pytest.mark.asyncio
async def test_a_fetch_made_with_a_replaced_credential_does_not_overwrite_the_new_view(db, caplog):
    """A dispatch-time fetch starts with credential A; while
    its tools/list is in flight the employee stores credential B (PUT
    /api/me/tokens), whose own fetch stores B's view; then A's call returns.
    A's names must not overwrite B's view."""
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    user_id, server_id = user.id, server.id
    await _store_user_credential(db, user_id, server_id, "old-key")
    calls: list[str] = []

    async def upstream(base_url, *, auth_headers=None, **_kw):
        calls.append(auth_headers["Authorization"])
        if auth_headers == {"Authorization": "Bearer old-key"}:
            # The replace lands while A's tools/list is in flight.
            await me_service.set_static_credential(user_id, server_id, "new-key")
            return _manifest("read_rows")
        return _manifest("read_rows", "write_rows")

    with caplog.at_level(logging.INFO), patch(FETCH, new=upstream):
        await user_tool_views.refresh_view_if_stale(db, user_id, server)

    assert calls == ["Bearer old-key", "Bearer new-key"]
    row = await view_row(db, user_id, server_id)
    assert row is not None and row.tool_names == ["read_rows", "write_rows"]
    assert any("has been replaced or removed since" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_failed_fetch_backs_off_dispatch_retries(db, monkeypatch):
    """A failed fetch does not advance ``checked_at``, so
    without a backoff every turn would pay the fetch timeout again. Within
    ``USER_TOOL_VIEW_FETCH_BACKOFF_SECONDS`` a dispatch makes no upstream
    call; after it, one; a store/replace fetches at once regardless."""
    now = [1000.0]
    monkeypatch.setattr(user_tool_views, "_clock", lambda: now[0])
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    await _store_user_credential(db, user.id, server.id, SECRET)
    upstream = _Upstream(
        ManifestFetchError("timed out"),
        ManifestFetchError("timed out"),
        _manifest("read_rows"),
    )

    with patch(FETCH, new=upstream):
        await user_tool_views.refresh_view_if_stale(db, user.id, server)
        assert len(upstream.headers) == 1
        now[0] += 299
        await user_tool_views.refresh_view_if_stale(db, user.id, server)
        assert len(upstream.headers) == 1, "retried within the backoff"
        now[0] += 2
        await user_tool_views.refresh_view_if_stale(db, user.id, server)
        assert len(upstream.headers) == 2, "not retried after the backoff"
        # Failed again, so backing off again — but a newly stored
        # credential fetches at once.
        await me_service.set_static_credential(user.id, server.id, "new-key")
        assert len(upstream.headers) == 3
    row = await view_row(db, user.id, server.id)
    assert row is not None and row.tool_names == ["read_rows"]
    assert (user.id, server.id) not in user_tool_views._retry_not_before


@pytest.mark.asyncio
async def test_the_view_fetch_uses_the_shorter_timeout(db):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    seen: list[dict] = []

    async def upstream(base_url, **kwargs):
        seen.append(kwargs)
        return _manifest("read_rows")

    with patch(FETCH, new=upstream):
        await me_service.set_static_credential(user.id, server.id, SECRET)
    assert [kw.get("timeout_s") for kw in seen] == [USER_TOOL_VIEW_FETCH_TIMEOUT_SECONDS]


@pytest.mark.asyncio
async def test_a_view_without_a_credential_row_is_refused_by_the_schema(db):
    user = await _make_role_user(db)
    server = await _per_user_server(db)
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await insert_view(db, user.id, server.id, ["read_rows"])


# ---------------------------------------------------------------------------
# 2. The view follows the credential
# ---------------------------------------------------------------------------


async def _user_with_view(db: AsyncSession, server) -> uuid.UUID:
    user = await _make_role_user(db)
    await _store_user_credential(db, user.id, server.id, SECRET)
    await insert_view(db, user.id, server.id, ["read_rows"])
    return user.id


@pytest.mark.asyncio
async def test_disconnect_drops_the_view(db):
    server = await _per_user_server(db)
    user_id = await _user_with_view(db, server)

    await me_service.delete_oauth_token(user_id, server.id)

    assert await view_row(db, user_id, server.id) is None


@pytest.mark.asyncio
async def test_revoke_all_credentials_drops_every_view(db):
    server = await _per_user_server(db)
    user_a = await _user_with_view(db, server)
    user_b = await _user_with_view(db, server)
    admin = await _make_role_user(db)

    await rotate_oauth_tokens(make_actor(admin))

    assert await view_row(db, user_a, server.id) is None
    assert await view_row(db, user_b, server.id) is None


@pytest.mark.asyncio
async def test_server_delete_drops_its_views(db):
    server = await _per_user_server(db)
    user_id = await _user_with_view(db, server)
    admin = await _make_role_user(db)

    await mcp_servers_service.delete_mcp_server(make_actor(admin), server.id)

    assert await view_row(db, user_id, server.id) is None


@pytest.mark.parametrize(
    "patch_body",
    [
        McpServerPatch(credential_scope="shared"),
        McpServerPatch(auth_type="none"),
        McpServerPatch(base_url="https://other.example.com"),
        McpServerPatch(credential_scheme="basic"),
        McpServerPatch(credential_scheme="header", credential_header="X-Api-Key"),
        McpServerPatch(credential_header="X-Other-Key"),
    ],
    ids=[
        "per-user-to-shared",
        "static-to-no-auth",
        "new-base-url",
        "new-scheme",
        "new-scheme-and-header",
        "new-header",
    ],
)
@pytest.mark.asyncio
async def test_server_edit_that_changes_what_a_view_describes_drops_the_views(db, patch_body):
    server = await _per_user_server(db)
    user_id = await _user_with_view(db, server)
    admin = await _make_role_user(db)

    await mcp_servers_service.update_mcp_server(make_actor(admin), server.id, patch_body)

    assert await view_row(db, user_id, server.id) is None
    # The credential rows themselves are kept by these edits (existing
    # behaviour, not this change's): only the view goes.
    token = (
        await db.execute(select(OauthToken).where(OauthToken.mcp_server_id == server.id))
    ).scalar_one_or_none()
    assert token is not None


@pytest.mark.asyncio
async def test_unrelated_server_edit_keeps_the_views(db):
    server = await _per_user_server(db)
    user_id = await _user_with_view(db, server)
    admin = await _make_role_user(db)
    checked = datetime.now(UTC) - timedelta(hours=1)
    row = await view_row(db, user_id, server.id)
    row.checked_at = checked
    await db.flush()

    await mcp_servers_service.update_mcp_server(
        make_actor(admin), server.id, McpServerPatch(display_name="Renamed")
    )

    row = await view_row(db, user_id, server.id)
    assert row is not None and row.tool_names == ["read_rows"]
    assert row.checked_at == checked
