"""A deactivated user is refused on EVERY bearer/cookie path of the
HTTP API, ``/ws/chat`` and ``/ws/admin/agent``, and ``auth_sources = local`` refuses
an IdP token on all three.

The IdP-JWT fallback is one resolver (``backend.auth.jwt.resolve_idp_user``); the
session-token and cookie paths refuse inactive users in ``load_and_renew_session``.
Everything runs in one rolled-back transaction (the integration conftest points the
service seam at it), with ``validate_token`` stubbed to return the user's ``sub``.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api import chat as chat_module
from backend.auth.jwt import authenticate_admin_ws
from backend.auth.session import build_bearer_token, build_cookie_value
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    SessionTransport,
    TenantAuthSources,
)
from backend.db.models.groups import Group, GroupMember
from backend.db.models.identity import User, WebSession
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_precedence = iter(range(20000, 10**6))
STUB = "backend.auth.jwt.validate_token"


@pytest.fixture(autouse=True)
def _no_dev_bypass(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)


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


async def _sources(db, value: str) -> None:
    from sqlalchemy import select

    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="T",
            app_display_name="T",
            public_url="https://collhive.example.com",
            auth_sources=value,
        )
        db.add(cfg)
    else:
        cfg.auth_sources = value
    await db.flush()


async def _user(db, *, kind: str, active: bool) -> User:
    """kind: admin | user | group_admin (a plain user in a members_are_admins group)."""
    user = User(
        email=f"u-{uuid.uuid4()}@test.local",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin" if kind == "admin" else "user",
        active=active,
    )
    db.add(user)
    await db.flush()
    if kind == "group_admin":
        g = Group(
            name=f"g-{uuid.uuid4().hex[:10]}",
            profile_precedence=next(_precedence),
            members_are_admins=True,
        )
        db.add(g)
        await db.flush()
        db.add(GroupMember(group_id=g.id, user_id=user.id))
        await db.flush()
    return user


async def _web_session(db, user, transport) -> WebSession:
    now = datetime.now(UTC)
    ws = WebSession(
        id=uuid.uuid4(),
        user_id=user.id,
        csrf_token=uuid.uuid4(),
        transport=transport,
        created_at=now,
        last_active_at=now,
        absolute_expires_at=now + timedelta(days=30),
    )
    db.add(ws)
    await db.flush()
    return ws


class _FakeWS:
    def __init__(self, cookies=None):
        self.cookies = cookies or {}
        self.sent: list[dict] = []
        self.close_code = None

    async def send_json(self, data):
        self.sent.append(data)

    async def close(self, code=1000, reason=""):
        self.close_code = code


async def _http(token=None, cookie=None) -> int:
    app = create_app()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        if cookie:
            c.cookies.set(chat_module_cookie(), cookie)
        return (await c.get("/api/me", headers=headers)).status_code


def chat_module_cookie() -> str:
    from backend.auth.session import _COOKIE_NAME

    return _COOKIE_NAME


async def _chat_ok(db, token=None, cookie=None, csrf=None) -> bool:
    ws = _FakeWS({chat_module_cookie(): cookie} if cookie else {})
    try:
        await chat_module._auth(token, csrf, ws, db)
    except Exception:
        return False
    return True


async def _admin_ok(token) -> bool:
    try:
        await authenticate_admin_ws(token)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# IdP-JWT path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["admin", "user", "group_admin"])
async def test_idp_jwt_inactive_refused_active_accepted_on_all_three(db, kind):
    await _sources(db, TenantAuthSources.BOTH)
    for active in (True, False):
        user = await _user(db, kind=kind, active=active)
        with patch(STUB, AsyncMock(return_value={"sub": user.sso_subject})):
            assert await _chat_ok(db, token="idp.jwt") is active
            if kind != "user":
                assert await _admin_ok("idp.jwt") is active
            assert await _http(token="idp.jwt") == (200 if active else 401)


@pytest.mark.asyncio
async def test_active_plain_user_is_refused_by_the_admin_role_gate(db):
    await _sources(db, TenantAuthSources.BOTH)
    user = await _user(db, kind="user", active=True)
    with patch(STUB, AsyncMock(return_value={"sub": user.sso_subject})):
        assert await _admin_ok("idp.jwt") is False  # role gate, unchanged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sources", "accepted"),
    [
        (TenantAuthSources.LOCAL, False),
        (TenantAuthSources.OIDC, True),
        (TenantAuthSources.BOTH, True),
    ],
)
async def test_auth_sources_gates_the_idp_token_on_every_path(db, sources, accepted):
    await _sources(db, sources)
    user = await _user(db, kind="admin", active=True)
    with patch(STUB, AsyncMock(return_value={"sub": user.sso_subject})):
        assert await _chat_ok(db, token="idp.jwt") is accepted
        assert await _admin_ok("idp.jwt") is accepted
        assert await _http(token="idp.jwt") == (200 if accepted else 401)


# ---------------------------------------------------------------------------
# Every other credential path refuses an inactive user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["admin", "user", "group_admin"])
async def test_session_token_and_cookie_paths_refuse_inactive(db, kind):
    await _sources(db, TenantAuthSources.BOTH)
    for active in (True, False):
        user = await _user(db, kind=kind, active=active)
        bearer = build_bearer_token((await _web_session(db, user, SessionTransport.BEARER)).id)
        cws = await _web_session(db, user, SessionTransport.COOKIE)
        cookie, csrf = build_cookie_value(cws.id), str(cws.csrf_token)

        assert await _chat_ok(db, token=bearer) is active
        assert await _chat_ok(db, cookie=cookie, csrf=csrf) is active
        assert await _http(token=bearer) == (200 if active else 401)
        assert await _http(cookie=cookie) == (200 if active else 401)
        if kind != "user":
            assert await _admin_ok(bearer) is active


@pytest.mark.asyncio
async def test_dev_bypass_never_resolves_an_arbitrary_inactive_user(db, monkeypatch):
    """The dev-bypass path does not admit an arbitrary inactive user: it resolves the fixed
    seed user (``dev:bypass``) only, and with the bypass off the dev token is just an
    unknown IdP token."""
    await _sources(db, TenantAuthSources.BOTH)
    inactive = await _user(db, kind="admin", active=False)
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", "dev")
    with patch(STUB, AsyncMock(return_value={"sub": inactive.sso_subject})):
        assert (await authenticate_admin_ws("dev")).email != inactive.email
    monkeypatch.delenv("DEV_AUTH_BYPASS")
    with patch(STUB, AsyncMock(side_effect=ValueError("bad"))):
        assert await _admin_ok("dev") is False
        assert await _chat_ok(db, token="dev") is False


# ---------------------------------------------------------------------------
# Deactivated mid-session: refused at the next re-authentication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["idp", "session"])
async def test_deactivated_after_connecting_is_refused_at_the_next_turn(db, via):
    await _sources(db, TenantAuthSources.BOTH)
    user = await _user(db, kind="admin", active=True)
    if via == "idp":
        token = "idp.jwt"
        cm = patch(STUB, AsyncMock(return_value={"sub": user.sso_subject}))
    else:
        token = build_bearer_token((await _web_session(db, user, SessionTransport.BEARER)).id)
        cm = patch(STUB, AsyncMock(side_effect=ValueError("unused")))
    with cm:
        # admin socket: connect, then the per-turn re-authentication
        assert await _admin_ok(token) is True
        # chat socket: the per-frame intake re-authenticates through `_auth`
        assert await _chat_ok(db, token=token) is True
        user.active = False
        await db.flush()
        assert await _admin_ok(token) is False

        ws = _FakeWS()
        actor = await chat_module._intake_one_turn(
            ws, token, None, {"message": "hi"}, None, user.email
        )
        assert actor is None
        assert ws.close_code == 4001
        assert any(f.get("type") == "error" for f in ws.sent)


# ---------------------------------------------------------------------------
# An Approve from an admin who is no longer one is a Decline (confirm card)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deactivated", "demoted", "still_admin"])
async def test_approve_after_losing_admin_is_a_decline(db, change):
    from backend.api.admin import agent_ws
    from backend.api.ws_router import PendingReplyRegistry

    await _sources(db, TenantAuthSources.BOTH)
    user = await _user(db, kind="admin", active=True)
    token = build_bearer_token((await _web_session(db, user, SessionTransport.BEARER)).id)
    ws, replies = _FakeWS(), PendingReplyRegistry()
    cb = agent_ws._build_confirm_cb(ws, replies, lambda: authenticate_admin_ws(token))
    tool_stub = type("T", (), {"name": "create_admin", "secret_args": frozenset()})()

    task = asyncio.create_task(cb(tool_stub, {"email": "x@test.local"}))
    for _ in range(200):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    assert ws.sent[0]["type"] == "confirm_request"  # the card is showing
    if change == "deactivated":
        user.active = False
    elif change == "demoted":
        user.role = "user"
    await db.flush()
    replies.resolve(ws.sent[0]["request_id"], {"approved": True})
    assert await task is (change == "still_admin")
