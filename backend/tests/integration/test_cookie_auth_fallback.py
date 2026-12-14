"""The session-cookie fallback inside ``get_current_user``.

``backend/auth/jwt.py``'s ``get_current_user`` has three branches: dev-bypass,
CollHive session token, and IdP-JWT — then, when there is **no Authorization
header at all**, it falls back to the employee web app's session cookie.

**That fallback branch had no test.** The existing cookie tests
(``test_web_logout.py``, ``test_web_login_page.py``) only drive
``/api/auth/web/*`` routes, which depend on ``get_current_user_from_session``
*directly*. Nothing drove an ordinary route — the shape a real employee web app
client uses on every request — through the fallback in ``get_current_user``.

That gap mattered once ``get_current_user`` opened its own session
instead of taking ``Depends(get_db)``: the fallback now runs inside that session
and passes it down to ``get_current_user_from_session``, and nothing verified it.

The fallback (like every other auth path) returns a frozen
``Actor`` built inside that session — these tests assert the resulting caller
identity through route behaviour (the caller sees their own conversations), so
they pin that the Actor carries the right user regardless of the return type.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.auth.session import (
    _COOKIE_NAME,
    _CSRF_COOKIE_NAME,
    build_cookie_value,
)
from backend.db.constants import SessionTransport
from backend.db.models.identity import User, WebSession
from backend.main import create_app
from backend.services._conversations_persistence import create_conversation
from backend.tests.integration.conftest import ASYNC_URL


async def _make_cookie_session(sf: async_sessionmaker, *, title: str):
    """Create a committed user + cookie-transport WebSession + a conversation.

    Returns (user, websession, cookie_value). Used by the fixture below.
    """
    uid = uuid.uuid4()
    now = datetime.now(UTC)

    async with sf() as s:
        await s.flush()
        user = User(
            email=f"cookie-{uid}@test.local",
            display_name="Cookie User",
            sso_subject=f"sub-cookie-{uid}",
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)

        websession = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.COOKIE,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(hours=24),
        )
        s.add(websession)
        await s.commit()
        await s.refresh(websession)

        await create_conversation(s, user.id, title=title)
        await s.commit()

    return user, websession, build_cookie_value(websession.id)


@pytest_asyncio.fixture
async def cookie_client():
    """A committed user + cookie-transport WebSession, and the cookie value.

    Everything is committed: these requests run on the app's own sessions, so
    uncommitted fixture rows would be invisible to them.
    """
    engine = create_async_engine(ASYNC_URL)
    sf = async_sessionmaker(engine, expire_on_commit=False)

    yield await _make_cookie_session(sf, title="Cookie user's conversation")
    await engine.dispose()


@pytest.mark.asyncio
async def test_ordinary_route_authenticates_via_session_cookie(cookie_client):
    """No Authorization header — the cookie must authenticate a normal route.

    This is the shape every employee web app request takes, and it is the branch of
    `get_current_user` that had no coverage before this file.
    """
    _user, _ws, cookie_value = cookie_client
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations", cookies={_COOKIE_NAME: cookie_value})

    assert resp.status_code == 200, resp.text
    titles = [c["title"] for c in resp.json()]
    assert "Cookie user's conversation" in titles, (
        "the cookie-authenticated caller should see their own conversations"
    )


@pytest.mark.asyncio
async def test_cookie_auth_refreshes_both_cookies_on_the_response(cookie_client):
    """Sliding renewal: the session and CSRF cookies are re-set on every request.

    `get_current_user_from_session` writes both onto the Response.
    That code runs inside a session `get_current_user` owns and closes, so this
    also pins that the renewal survives that session's lifecycle — the write
    commits internally (`session.py`), it does not rely on a caller committing.
    """
    _user, _ws, cookie_value = cookie_client
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations", cookies={_COOKIE_NAME: cookie_value})

    assert resp.status_code == 200
    set_cookie = "".join(resp.headers.get_list("set-cookie"))
    assert _COOKIE_NAME in set_cookie
    assert _CSRF_COOKIE_NAME in set_cookie


@pytest.mark.asyncio
async def test_no_cookie_and_no_bearer_is_401(cookie_client):
    """The fallback's own failure mode — neither credential present."""
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations")

    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_garbage_cookie_is_401_not_500(cookie_client):
    """A malformed cookie must be rejected cleanly.

    Worth pinning separately: this path runs inside a session
    `get_current_user` owns, so an unhandled error here would surface as a 500
    with an open connection rather than a clean 401.
    """
    app = create_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/conversations", cookies={_COOKIE_NAME: "not-a-real-cookie-value"}
        )

    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_expired_session_cookie_is_401(cookie_client):
    """An absolutely-expired session must not authenticate."""
    user, _ws, _cookie = cookie_client
    engine = create_async_engine(ASYNC_URL)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    past = datetime.now(UTC) - timedelta(hours=1)

    async with sf() as s:
        expired = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.COOKIE,
            created_at=past - timedelta(hours=24),
            last_active_at=past,
            absolute_expires_at=past,
        )
        s.add(expired)
        await s.commit()
        await s.refresh(expired)
        expired_cookie = build_cookie_value(expired.id)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations", cookies={_COOKIE_NAME: expired_cookie})

    await engine.dispose()
    assert resp.status_code == 401, resp.text
