"""User <-> persona connections over HTTP:
``GET /api/admin/users/{id}/personas``, ``POST``/``DELETE
/api/admin/users/{id}/personas/{persona_id}``, plus the admin persona
routes' new ``prompt`` / ``connected_user_count`` fields.

Helpers come from ``test_user_personas_service.py``.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.dev import get_or_create_dev_admin
from backend.auth.jwt import get_current_user
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import (
    connect_rows,
    make_model,
    make_persona,
    make_user,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


def _admin_app(admin: User):
    app = create_app()

    async def _override():
        return make_actor(admin)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_connect_list_disconnect_round_trip(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db), name="Finance")

    async with _client(_admin_app(admin)) as client:
        resp = await client.post(f"/api/admin/users/{user.id}/personas/{persona.id}")
        assert resp.status_code == 200
        assert resp.json()["persona_id"] == str(persona.id)
        assert set(resp.json()) == {
            "persona_id",
            "name",
            "description",
            "icon_url",
            "enabled",
            "connected_at",
        }
        # Idempotent: the same pair again is still 200, same connection.
        again = await client.post(f"/api/admin/users/{user.id}/personas/{persona.id}")
        assert again.status_code == 200
        assert again.json() == resp.json()

        listed = await client.get(f"/api/admin/users/{user.id}/personas")
        assert listed.status_code == 200
        assert [c["name"] for c in listed.json()] == ["Finance"]

        gone = await client.delete(f"/api/admin/users/{user.id}/personas/{persona.id}")
        assert gone.status_code == 204
        assert (await client.get(f"/api/admin/users/{user.id}/personas")).json() == []

        again_gone = await client.delete(f"/api/admin/users/{user.id}/personas/{persona.id}")
        assert again_gone.status_code == 404


@pytest.mark.asyncio
async def test_unknown_user_or_persona_is_404(db):
    admin = await make_user(db, is_admin=True)
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db))

    async with _client(_admin_app(admin)) as client:
        assert (
            await client.post(f"/api/admin/users/{uuid.uuid4()}/personas/{persona.id}")
        ).status_code == 404
        assert (
            await client.post(f"/api/admin/users/{user.id}/personas/{uuid.uuid4()}")
        ).status_code == 404
        assert (await client.get(f"/api/admin/users/{uuid.uuid4()}/personas")).status_code == 404


@pytest.mark.asyncio
async def test_hidden_seed_user_is_409(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    seed = await get_or_create_dev_admin(db)
    admin = await make_user(db, is_admin=True)
    persona = await make_persona(db, await make_model(db))
    await connect_rows(db, seed, persona)
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)

    async with _client(_admin_app(admin)) as client:
        for method, url in (
            ("POST", f"/api/admin/users/{seed.id}/personas/{persona.id}"),
            ("GET", f"/api/admin/users/{seed.id}/personas"),
            ("DELETE", f"/api/admin/users/{seed.id}/personas/{persona.id}"),
        ):
            resp = await client.request(method, url)
            assert resp.status_code == 409, (method, resp.text)
            assert "seed user is hidden" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_non_admin_is_forbidden(db):
    """The real get_admin_user gate, decided by the user's own ``role``."""
    user = await make_user(db)
    persona = await make_persona(db, await make_model(db))
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override
    async with _client(app) as client:
        assert (await client.get(f"/api/admin/users/{user.id}/personas")).status_code == 403
        assert (
            await client.post(f"/api/admin/users/{user.id}/personas/{persona.id}")
        ).status_code == 403


@pytest.mark.asyncio
async def test_admin_persona_routes_carry_prompt_and_connected_user_count(db):
    admin = await make_user(db, is_admin=True)
    model = await make_model(db)
    persona = await make_persona(db, model, prompt="Be Ada.")
    await connect_rows(db, await make_user(db), persona)

    async with _client(_admin_app(admin)) as client:
        rows = {r["id"]: r for r in (await client.get("/api/admin/personas")).json()}
        row = rows[str(persona.id)]
        assert (row["prompt"], row["connected_user_count"], row["enabled"]) == ("Be Ada.", 1, True)

        patched = await client.patch(f"/api/admin/personas/{persona.id}", json={"prompt": "Be Bo."})
        assert patched.status_code == 200
        assert patched.json()["prompt"] == "Be Bo."
        assert patched.json()["connected_user_count"] == 1

        created = await client.post(
            "/api/admin/personas",
            json={
                "name": f"New {uuid.uuid4()}",
                "models": [{"model_id": str(model.id)}],
                "prompt": "Hi.",
            },
        )
        assert created.status_code == 201
        assert created.json()["prompt"] == "Hi."
        assert created.json()["connected_user_count"] == 0
