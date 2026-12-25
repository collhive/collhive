"""Assert a request holds ONE pooled connection, not two.

Every route converted to the service layer currently checks out **two**
connections for the whole of one request: the auth dependency's ``get_db``
session stays open until the response is sent, and the service opens its own on
top of it. Against SQLAlchemy's defaults (``pool_size=5 + max_overflow=10``) that
is hold-and-wait at 15 concurrent requests — each holding one connection while
waiting for a second, resolved only when the 30s ``pool_timeout`` expires into a
burst of 500s.

**This test cannot use the normal harness.** ``conftest.patch_app_db_session``
points BOTH ``backend.db.session.AsyncSessionLocal`` and the service seam at the
same ``_AppSessionFactory``, so in an ordinary test ``get_db()`` and ``session()``
hand back the *identical* session object and the count is trivially 1 — passing
while proving nothing. That is the blind spot recorded in ``docs/claude-roles/CLAUDE-CODER.md``.

So this file deliberately runs against **real** sessions on its own engine, with
committed fixture data, and counts pool checkouts via SQLAlchemy's ``checkout``/
``checkin`` events. It is the only place in the suite that observes the
production connection topology.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.auth.dev import get_or_create_dev_admin
from backend.constants import ENV_DEV_AUTH_BYPASS, ENV_DEV_AUTH_TOKEN
from backend.main import create_app
from backend.services._conversations_persistence import create_conversation
from backend.tests.integration.conftest import ASYNC_URL

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")


class _CheckoutCounter:
    """Tracks concurrent pool checkouts, and the high-water mark."""

    def __init__(self) -> None:
        self.live = 0
        self.max_live = 0

    def attach(self, engine) -> None:
        sa.event.listen(engine.sync_engine, "checkout", self._on_checkout)
        sa.event.listen(engine.sync_engine, "checkin", self._on_checkin)

    def detach(self, engine) -> None:
        sa.event.remove(engine.sync_engine, "checkout", self._on_checkout)
        sa.event.remove(engine.sync_engine, "checkin", self._on_checkin)

    def _on_checkout(self, dbapi_conn, conn_record, conn_proxy) -> None:
        self.live += 1
        self.max_live = max(self.max_live, self.live)

    def _on_checkin(self, dbapi_conn, conn_record) -> None:
        self.live -= 1

    def reset(self) -> None:
        self.live = 0
        self.max_live = 0


@pytest_asyncio.fixture
async def dev_user_with_conversation(monkeypatch):
    """Seed the dev-admin user and give them a conversation, COMMITTED.

    Authentication happens for real through `get_current_user` (dev-bypass
    branch) rather than via a dependency override — overriding it would remove
    the very `Depends(get_db)` session this test exists to count.
    """
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    monkeypatch.setenv(ENV_DEV_AUTH_TOKEN, "dev")

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        user = await get_or_create_dev_admin(s)
        await create_conversation(s, user.id, title="Conn test conversation")
        await s.commit()
        user_id = user.id
    await engine.dispose()
    yield user_id


@pytest.mark.asyncio
async def test_a_request_holds_one_connection_not_two(dev_user_with_conversation, monkeypatch):
    """A single GET /api/conversations must never hold 2 pooled connections.

    Before the connection-per-request change this fails with ``max_live == 2``: `get_current_user`
    takes `db: Annotated[AsyncSession, Depends(get_db)]` (auth/jwt.py:97), and
    FastAPI holds a dependency's yielded session open until the response is
    sent — so the conversations service opens its own on top. Afterwards the
    auth path resolves the caller through the service layer too, and the request
    holds one at a time.

    ⚠️ If this starts failing again, do NOT raise `pool_size` to make it pass.
    The number asserted is *connections held simultaneously by ONE request*;
    growing the pool hides hold-and-wait rather than removing it.
    """
    import backend.db.session as db_session_module
    from backend.services._session import override_session_factory

    # Real sessions on our own engine — deliberately NOT the conftest
    # passthrough, which collapses both sessions into one and would pass
    # trivially. See this module's docstring.
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    counter = _CheckoutCounter()
    counter.attach(engine)

    monkeypatch.setattr(db_session_module, "AsyncSessionLocal", maker)

    app = create_app()

    try:
        # override_session_factory restores the PREVIOUS factory, not the real
        # one. Using set/reset here would un-patch conftest's session-scoped
        # override for every test that runs after this file — their services
        # would then open real connections outside the test transaction and fail
        # in a heap, while each still passed in isolation.
        with override_session_factory(maker):
            counter.reset()
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get(
                    "/api/conversations", headers={"Authorization": "Bearer dev"}
                )

            assert resp.status_code == 200, resp.text
            assert len(resp.json()) >= 1, "the committed conversation should be visible"
            assert counter.max_live == 1, (
                f"one request held {counter.max_live} pooled connections at once. "
                "Two means the auth dependency's get_db session is held open "
                "across the whole request while a service opens its own — "
                "hold-and-wait against a default pool of 15. ."
            )
    finally:
        counter.detach(engine)
        await engine.dispose()


@pytest.mark.asyncio
async def test_an_admin_request_holds_one_connection_not_two(
    dev_user_with_conversation, monkeypatch
):
    """An ADMIN route must never hold 2 pooled connections either.

    Although `get_current_user` owns its session, admin routes once
    held two: `get_admin_user` took `db: Depends(get_db)` to load the caller's
    role for the admin check, and FastAPI held that session open until the
    response was sent while the route's service opened its own on top.
    That moved into the auth boundary (the returned `Actor` carries the
    user's `role`, a plain `users.role` column), so
    `get_admin_user` is now a pure check with no session — this pins that,
    on a service-layer admin route.

    ⚠️ Same rule as above: if this fails, do NOT raise `pool_size` to pass it.
    """
    import backend.db.session as db_session_module
    from backend.services._session import override_session_factory

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    counter = _CheckoutCounter()
    counter.attach(engine)

    monkeypatch.setattr(db_session_module, "AsyncSessionLocal", maker)

    app = create_app()

    try:
        with override_session_factory(maker):
            counter.reset()
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # The dev-bypass user is an admin; automation-blocks is a
                # fully-migrated service-layer route with no Depends(get_db).
                resp = await client.get(
                    "/api/admin/automation-blocks", headers={"Authorization": "Bearer dev"}
                )

            assert resp.status_code == 200, resp.text
            assert counter.max_live == 1, (
                f"one admin request held {counter.max_live} pooled connections at "
                "once. Two means get_admin_user re-grew a Depends(get_db) session "
                "held across the request while the service opens its own. ."
            )
    finally:
        counter.detach(engine)
        await engine.dispose()


@pytest.mark.asyncio
async def test_auth_returns_a_frozen_actor_never_a_detached_orm_row(
    dev_user_with_conversation, monkeypatch
):
    """The invariant that replaced the detached-`User` hazard.

    This test's predecessor (`test_a_detached_user_write_is_silently_discarded`)
    pinned a hazard: `get_current_user` returned a DETACHED `User`, and mutating
    it + committing in another session did not raise — the write was SILENTLY
    discarded while the request returned 200 (verified at the time, not
    assumed).

    That hazard is now structurally gone at the boundary: every auth path
    returns a frozen `Actor` value object, so no ORM object escapes
    `get_current_user`'s session and there is nothing detached to mis-write.
    A mistaken write now fails LOUDLY (`FrozenInstanceError`) instead of
    silently doing nothing — which is exactly the asymmetry the old test said
    only the Actor migration could fix.

    Runs against REAL sessions like the rest of this file: under the normal
    harness the passthrough session would keep any ORM row attached and hide
    the difference this test exists to observe.
    """
    from dataclasses import FrozenInstanceError

    from fastapi.security import HTTPAuthorizationCredentials

    import backend.db.session as db_session_module
    from backend.auth.jwt import get_current_user
    from backend.services._session import override_session_factory
    from backend.services.actor import Actor

    user_id = dev_user_with_conversation
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session_module, "AsyncSessionLocal", maker)

    try:
        with override_session_factory(maker):
            # Drive the dependency directly, through the dev-bypass branch.
            # request/response are only touched by the cookie-fallback path,
            # which a Bearer credential never reaches.
            actor = await get_current_user(
                request=None,  # type: ignore[arg-type]
                response=None,  # type: ignore[arg-type]
                credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="dev"),
            )

            assert isinstance(actor, Actor), (
                f"get_current_user returned {type(actor).__name__} — the auth "
                "boundary must return the frozen Actor value object, never an "
                "ORM row. See backend/auth/jwt.py."
            )
            assert actor.id == user_id
            assert actor.role == "admin", "the dev-bypass seed user is an admin"
            assert actor.is_dev_seed is True

            # The old silent failure mode is now a loud one.
            with pytest.raises(FrozenInstanceError):
                actor.display_name = "should-raise"  # type: ignore[misc]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("chained", [False, True], ids=["single", "chained"])
@pytest.mark.parametrize("branch", ["session_token", "cookie", "dev_bypass", "idp_jwt"])
async def test_an_attachment_chat_turn_holds_one_connection_not_two(monkeypatch, branch, chained):
    """A chat turn WITH an attachment must never hold 2 pooled connections.

    Drives the production per-frame intake, `chat._intake_one_turn` (auth, then the
    effective actor in its own short session, then `_process_turn`), once per `_auth`
    branch. The hazards this pins: `load_and_renew_session` committing and THEN
    re-reading the user (leaving a transaction open), the dev-bypass and legacy
    IdP-JWT branches never ending their read transaction, and the effective actor
    being built on the turn's own `db` - each leaves `db`'s connection held while a
    seam session (the attachment capability gate) opens on top. Reverting any of them
    makes `max_live` 2.

    ⚠️ Same rule as above: if this fails, do NOT raise `pool_size` to pass it.
    """
    import uuid
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock, MagicMock, patch

    import backend.db.session as db_session_module
    from backend.agents.supervisor import SupervisorResult
    from backend.api import chat as chat_module
    from backend.auth.dev import get_or_create_dev_admin
    from backend.auth.session import build_bearer_token, build_cookie_value
    from backend.db.constants import SessionTransport
    from backend.db.models.identity import User, WebSession
    from backend.services._session import override_session_factory

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    counter = _CheckoutCounter()
    counter.attach(engine)

    monkeypatch.setattr(db_session_module, "AsyncSessionLocal", maker)
    if branch == "dev_bypass":
        monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
        monkeypatch.setenv(ENV_DEV_AUTH_TOKEN, "dev")

    class _FakeWebSocket:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self.cookies: dict[str, str] = {}

        async def send_json(self, data: dict) -> None:
            self.sent.append(data)

    try:
        with override_session_factory(maker):
            # --- committed fixtures: user, session, titled conversation ---
            # (title set so the turn does not spawn the background title task,
            # whose unrelated seam session would muddy the checkout counting)
            now = datetime.now(UTC)
            ws = _FakeWebSocket()
            token: str | None = None
            csrf: str | None = None
            async with maker() as s:
                if branch == "dev_bypass":
                    user_row = await get_or_create_dev_admin(s)
                    await s.commit()
                    token = "dev"
                else:
                    user_row = User(
                        email=f"user-{uuid.uuid4()}@test.local",
                        display_name="Conn Test",
                        sso_subject=f"sub-{uuid.uuid4()}",
                        role="user",
                    )
                    s.add(user_row)
                    await s.flush()
                    if branch in ("session_token", "cookie"):
                        web_session = WebSession(
                            id=uuid.uuid4(),
                            user_id=user_row.id,
                            csrf_token=uuid.uuid4(),
                            transport=(
                                SessionTransport.BEARER
                                if branch == "session_token"
                                else SessionTransport.COOKIE
                            ),
                            created_at=now,
                            last_active_at=now,
                            absolute_expires_at=now + timedelta(days=30),
                        )
                        s.add(web_session)
                        await s.flush()
                        if branch == "session_token":
                            token = build_bearer_token(web_session.id)
                        else:
                            ws.cookies[chat_module_cookie_name()] = build_cookie_value(
                                web_session.id
                            )
                            csrf = str(web_session.csrf_token)
                    else:  # idp_jwt: a non-session bearer token, validated by the IdP
                        token = "not-a-session-token"
                conversation = await create_conversation(s, user_row.id, title="conn probe")
                await s.commit()
                conversation_id = conversation.id
                subject = user_row.sso_subject

            mock_sup = MagicMock()
            # A chained turn: two steps (the first asks for another, the second is closed by
            # the router), each of which must hold the one connection too.
            outcomes = (
                [
                    SupervisorResult(response="ok", persona_name="test-group", chain_more=True),
                    SupervisorResult(response="done", chain_done=True),
                ]
                if chained
                else [SupervisorResult(response="ok", persona_name="test-group")]
            )
            mock_sup.run = AsyncMock(side_effect=outcomes)

            from backend.services.attachment_uploads import store_pending_upload

            pending = await store_pending_upload(
                user_id=user_row.id,
                conversation_id=conversation_id,
                media_type="image/png",
                filename=None,
                data=b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
            )

            counter.reset()
            patches = [patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup))]
            if chained:
                patches.append(
                    patch("backend.api.chat.live_persona_count", AsyncMock(return_value=2))
                )
                patches.append(
                    patch(
                        "backend.api.chat.get_chat_max_personas_per_turn",
                        AsyncMock(return_value=3),
                    )
                )
            if branch == "idp_jwt":
                patches.append(
                    patch(
                        "backend.auth.jwt.validate_token",
                        AsyncMock(return_value={"sub": subject}),
                    )
                )
                # the shared test database's auth_sources is not what this probe is about
                patches.append(
                    patch(
                        "backend.services._auth_shared.sso_login_allowed",
                        AsyncMock(return_value=True),
                    )
                )
            for p in patches:
                p.start()
            try:
                actor = await chat_module._intake_one_turn(
                    ws,
                    token,
                    csrf,
                    {
                        "message": "look at this",
                        "conversation_id": str(conversation_id),
                        "attachment_ids": [str(pending.attachment_id)],
                    },
                    None,  # no queue: the turn runs in-process against the mocked Supervisor
                    "conn@test.local",
                )
            finally:
                for p in patches:
                    p.stop()

            assert actor is not None, ws.sent
            responses = [f for f in ws.sent if f.get("type") == "response"]
            assert responses and responses[0]["content"] == "ok", ws.sent
            assert counter.max_live == 1, (
                f"an attachment chat turn ({branch}) held {counter.max_live} pooled "
                "connections at once. Two means an auth branch or the effective actor "
                "left a transaction open on the turn's db while a service seam session "
                "opened on top - hold-and-wait on the chat hot path. ."
            )
    finally:
        counter.detach(engine)
        await engine.dispose()


def chat_module_cookie_name() -> str:
    from backend.auth.session import _COOKIE_NAME

    return _COOKIE_NAME
