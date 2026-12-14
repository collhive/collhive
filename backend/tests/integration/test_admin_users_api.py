"""Integration tests for the admin Users REST API.

HTTP-level: proves the thin REST adapter in ``backend/api/admin/users.py``
translates ``ServiceError``s to the right status codes and returns the
right response shapes. Business-logic edge cases (filters, guard details,
audit-row content, session revocation) are covered exhaustively in
``test_admin_users_service.py`` — this file does not re-derive them, only
confirms the transport wiring. Mirrors
``test_personas_admin_api.py``'s ``_make_app``/``db`` pattern.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.dev import get_or_create_dev_admin
from backend.auth.jwt import get_current_user
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC, AuthSource
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_role(db: AsyncSession, *, is_admin: bool = False) -> str:
    """The ``users.role`` value — roles are a fixed enum."""
    return "admin" if is_admin else "user"


async def _make_local_user(
    db: AsyncSession, *, role: str, is_bootstrap_admin: bool = False
) -> User:
    user = User(
        email=f"local-{uuid.uuid4()}@test.local",
        display_name="Local User",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=True,
        is_bootstrap_admin=is_bootstrap_admin,
    )
    db.add(user)
    await db.flush()
    return user


async def _make_local_admin_user(db: AsyncSession) -> User:
    """A ``local``-auth-source, admin-role, PASSWORD-SET user — unlike ``_make_admin_user``
    above (SSO, no password), this one actually satisfies
    ``_auth_shared.count_admins_able_to_sign_in`` under the default
    (no-tenant-config-row -> ``auth_sources='local'``) fallback. Used
    wherever a test needs a SECOND, genuinely sign-in-capable admin
    distinct from the target — ``_make_admin_user`` no longer incidentally
    satisfies the zero-active-admin guard the way it did before that guard
    became auth_sources-aware."""
    role = await _make_role(db, is_admin=True)
    user = User(
        email=f"local-admin-{uuid.uuid4()}@test.local",
        display_name="Local Admin",
        role=role,
        auth_source=AuthSource.LOCAL,
        active=True,
        password_hash="argon2-fake-hash",
    )
    db.add(user)
    await db.flush()
    return user


async def _ensure_tenant_config(db: AsyncSession) -> None:
    existing = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if existing is None:
        db.add(
            TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url="https://collhive.example.com",
            )
        )
        await db.flush()


async def _set_auth_sources(db: AsyncSession, value: str) -> None:
    """Update-or-insert (never a second row) — this table is read via
    ``select(TenantConfig).limit(1)`` everywhere, so a second row within
    this test's own transaction would make which one comes back
    non-deterministic."""
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        db.add(
            TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url="https://collhive.example.com",
                auth_sources=value,
            )
        )
    else:
        cfg.auth_sources = value
    await db.flush()


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


# ---------------------------------------------------------------------------
# Auth required
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_requires_auth():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_users_returns_200_with_rows(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users")

    assert resp.status_code == 200
    body = resp.json()
    ids = {row["id"] for row in body["items"]}
    assert str(target.id) in ids
    assert isinstance(body["total"], int)


@pytest.mark.asyncio
async def test_list_users_hides_dev_seed_user_when_bypass_off(db, monkeypatch):
    """GET /api/admin/users must not surface the seeded
    dev-bypass admin while DEV_AUTH_BYPASS is off, at the HTTP layer just
    as at the service layer (test_admin_users_service.py)."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users", params={"search": dev_user.email})

    assert resp.status_code == 200
    assert resp.json()["items"] == []
    assert resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_list_users_shows_dev_seed_user_when_bypass_on(db, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users", params={"search": dev_user.email})

    assert resp.status_code == 200
    assert {row["id"] for row in resp.json()["items"]} == {str(dev_user.id)}


@pytest.mark.asyncio
async def test_list_users_returns_is_last_admin_field(db):
    """The REST list response carries the computed
    `is_last_admin` UI hint (`backend.schemas.users.UserListItem`)."""
    await db.execute(sa_update(User).where(User.role == "admin").values(active=False))
    only_admin = await _make_local_admin_user(db)  # active, local, admin-role, password set
    non_admin_role = await _make_role(db, is_admin=False)
    other = await _make_local_user(db, role=non_admin_role)
    app = _make_app(only_admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users")

    assert resp.status_code == 200
    rows = {row["id"]: row for row in resp.json()["items"]}
    assert rows[str(only_admin.id)]["is_last_admin"] is True
    assert rows[str(other.id)]["is_last_admin"] is False


@pytest.mark.asyncio
async def test_list_users_active_filter_returns_200_and_filters(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users", params={"active": "false"})

    assert resp.status_code == 200
    assert str(target.id) not in {row["id"] for row in resp.json()["items"]}


@pytest.mark.asyncio
async def test_list_users_pagination_returns_200_with_bounded_page_and_total(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    marker = f"page-{uuid.uuid4()}"
    for _ in range(5):
        user = await _make_local_user(db, role=role)
        user.display_name = marker
    await db.flush()
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/admin/users",
            params={"search": marker, "role": role, "limit": 2, "offset": 0},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 2
    assert body["total"] == 5


@pytest.mark.asyncio
async def test_list_users_limit_out_of_range_returns_422(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/users", params={"limit": 100_000})

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Get single user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_user_returns_200_with_the_row(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/users/{target.id}")

    assert resp.status_code == 200
    assert resp.json()["id"] == str(target.id)


@pytest.mark.asyncio
async def test_get_user_unknown_id_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/users/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_user_returns_201_with_setup_link(db):
    await _ensure_tenant_config(db)
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/users",
            json={
                "email": f"new-{uuid.uuid4()}@test.local",
                "display_name": "New Employee",
                "role": role,
            },
        )

    assert resp.status_code == 201
    body = resp.json()
    assert body["user"]["display_name"] == "New Employee"
    assert "/setup/" in body["setup_link"]


@pytest.mark.asyncio
async def test_create_user_duplicate_email_returns_409(db):
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    existing = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/users",
            json={"email": existing.email, "display_name": "Dup", "role": role},
        )

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_create_user_local_sign_in_disabled_returns_409(db):
    await _set_auth_sources(db, "oidc")
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/users",
            json={
                "email": f"x-{uuid.uuid4()}@test.local",
                "display_name": "X",
                "role": role,
            },
        )

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_create_user_role_outside_the_enum_returns_422(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/users",
            json={"email": f"x-{uuid.uuid4()}@test.local", "display_name": "X", "role": "owner"},
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_user_missing_fields_returns_422(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/users", json={"email": "no-role@test.local"})

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Reset credential
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_user_credential_returns_200_with_new_link(db):
    await _ensure_tenant_config(db)
    admin = await _make_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/users/{target.id}/reset-credential")

    assert resp.status_code == 200
    assert "/setup/" in resp.json()["setup_link"]


@pytest.mark.asyncio
async def test_reset_user_credential_unknown_user_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/users/{uuid.uuid4()}/reset-credential")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Deactivate / Reactivate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivate_then_reactivate_user_returns_200(db):
    # A real local admin, not the SSO stub — see _make_local_admin_user's
    # own docstring.
    admin = await _make_local_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        deactivated = await client.post(f"/api/admin/users/{target.id}/deactivate")
        assert deactivated.status_code == 200
        assert deactivated.json()["active"] is False

        reactivated = await client.post(f"/api/admin/users/{target.id}/reactivate")
        assert reactivated.status_code == 200
        assert reactivated.json()["active"] is True


@pytest.mark.asyncio
async def test_reactivate_dev_seed_user_returns_409_not_500(db, monkeypatch):
    """POST /api/admin/users/{id}/reactivate on
    the dev-bypass seed user must map the service's ConflictError to a
    409, the same as every other refusal on this router
    (create/reset-credential/deactivate/change-role already had the
    ``except ConflictError`` clause; reactivate did not, so this refusal
    escaped as an unhandled 500)."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    dev_user.active = False
    await db.commit()
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/users/{dev_user.id}/reactivate")

    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_deactivate_bootstrap_admin_returns_409(db):
    admin = await _make_admin_user(db)
    admin_role = await _make_role(db, is_admin=True)
    bootstrap = await _make_local_user(db, role=admin_role, is_bootstrap_admin=True)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/users/{bootstrap.id}/deactivate")

    assert resp.status_code == 409
    # Pins WHICH guard spoke — a bare 409 can't distinguish this from the
    # zero-active-admin lockout guard.
    assert "bootstrap admin" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_deactivate_self_returns_409(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/users/{admin.id}/deactivate")

    assert resp.status_code == 409
    assert "own account" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Change role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_change_user_role_returns_200(db):
    # See test_deactivate_then_reactivate_user_returns_200's own comment.
    admin = await _make_local_admin_user(db)
    target = await _make_local_user(db, role="user")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/users/{target.id}/role", json={"role": "admin"})
        assert resp.status_code == 200
        assert resp.json()["role"] == "admin"

        back = await client.patch(f"/api/admin/users/{target.id}/role", json={"role": "user"})
        assert back.status_code == 200
        assert back.json()["role"] == "user"


@pytest.mark.asyncio
async def test_change_user_role_outside_the_enum_returns_422(db):
    """The role is 'admin' or 'user' — anything else (incl. the
    old role_id body) is a validation error, never a 404."""
    admin = await _make_admin_user(db)
    target = await _make_local_user(db, role="user")
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for body in ({"role": "owner"}, {"role_id": str(uuid.uuid4())}):
            resp = await client.patch(f"/api/admin/users/{target.id}/role", json=body)
            assert resp.status_code == 422, (body, resp.text)

    assert (await db.get(User, target.id)).role == "user"


@pytest.mark.asyncio
async def test_change_user_role_self_demotion_returns_409(db):
    """Self-demotion is refused CATEGORICALLY, checked BEFORE the
    zero-active-admin lockout guard is ever consulted — so, unlike the
    bootstrap-demotion tests in this file and test_admin_users_service.py, no
    second counting admin is required here to isolate this assertion
    (a self-demotion never reaches that guard at all)."""
    admin = await _make_admin_user(db)
    await _make_local_user(db, role="admin")
    non_admin_role = await _make_role(db, is_admin=False)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/users/{admin.id}/role", json={"role": non_admin_role}
        )

    assert resp.status_code == 409
    assert "own role" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_change_user_role_refuses_dev_seed_user_as_target_when_bypass_on(db, monkeypatch):
    """HTTP-level: demoting the dev-bypass seed user (always an admin)
    is refused with a 409."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/users/{dev_user.id}/role", json={"role": "user"})

    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_change_user_role_refuses_dev_seed_user_as_target_when_bypass_off(db, monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_admin_user(db)
    dev_user = await get_or_create_dev_admin(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/users/{dev_user.id}/role", json={"role": "user"})

    assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_user_returns_204(db):
    # See test_deactivate_then_reactivate_user_returns_200's own comment.
    admin = await _make_local_admin_user(db)
    role = await _make_role(db)
    target = await _make_local_user(db, role=role)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/users/{target.id}")

    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_delete_self_returns_409(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/users/{admin.id}")

    assert resp.status_code == 409
    assert "own account" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_delete_user_unknown_id_returns_404(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/users/{uuid.uuid4()}")

    assert resp.status_code == 404
