"""A service's network access: ``none | allowlist | public_web``, the pairing
with the allowlist, and the credential guard (a ``public_web`` service has no auth and no
secret, both ways), on the service layer and the REST adapter. The database is real."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.services import Service, ServiceSecret
from backend.main import create_app
from backend.sandbox_runner.schemas import EnvironmentImagesRemoved
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import environment_builds as builds
from backend.services import service_secrets
from backend.services import tool_services as svc
from backend.services.errors import ValidationError
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/services"
_SOURCE = "from collhive import tool\n\n@tool(read_only=True)\ndef go(context):\n    '''Go.'''\n"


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


@pytest.fixture(autouse=True)
def _no_audit_writer(monkeypatch):
    """The real writer is a fire-and-forget task on its own connection, which cannot see this
    test's uncommitted rows."""
    for module in (svc, builds, service_secrets):
        monkeypatch.setattr(module, "write_admin_action", lambda **kwargs: None)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _create(**overrides: Any) -> ServiceCreate:
    values: dict[str, Any] = {
        "display_name": f"Web {uuid.uuid4().hex[:6]}",
        "runtime": "python",
        "source": _SOURCE,
    }
    values.update(overrides)
    return ServiceCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as exc_info:
        await coro
    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert set(detail) == {"code", "field", "message"}
    return detail


# --- the pairing with the allowlist, on create -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("access", "allowlist", "expected"),
    [
        ("none", [], ("none", [])),
        ("allowlist", ["example.com"], ("allowlist", ["example.com"])),
        ("public_web", [], ("public_web", [])),
        # Absent: derived from the allowlist, so every existing caller reads the same.
        (None, [], ("none", [])),
        (None, ["example.com"], ("allowlist", ["example.com"])),
    ],
)
async def test_create_accepts_a_consistent_pairing(db, access, allowlist, expected):
    admin = await _admin(db)
    body = _create(network_allowlist=allowlist, **({"network_access": access} if access else {}))
    created = await svc.create_service(admin, body)
    assert (created.network_access, created.network_allowlist) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("access", "allowlist", "code"),
    [
        ("none", ["example.com"], "allowlist_with_network_none"),
        ("allowlist", [], "allowlist_required"),
        ("public_web", ["example.com"], "allowlist_with_public_web"),
    ],
)
async def test_create_refuses_an_inconsistent_pairing_field_addressed(db, access, allowlist, code):
    admin = await _admin(db)
    detail = await _refusal(
        svc.create_service(admin, _create(network_access=access, network_allowlist=allowlist))
    )
    assert (detail["code"], detail["field"]) == (code, "network_allowlist")


# --- the pairing, on update ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_moves_between_the_three_modes_and_refuses_a_bad_pairing(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    assert created.network_access == "none"

    up = await svc.update_service(
        admin,
        created.id,
        ServicePatch(network_access="allowlist", network_allowlist=["example.com"]),
    )
    assert (up.network_access, up.network_allowlist) == ("allowlist", ["example.com"])

    # public_web needs the allowlist emptied in the same save.
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(network_access="public_web"))
    )
    assert (detail["code"], detail["field"]) == ("allowlist_with_public_web", "network_allowlist")
    web = await svc.update_service(
        admin, created.id, ServicePatch(network_access="public_web", network_allowlist=[])
    )
    assert (web.network_access, web.network_allowlist) == ("public_web", [])

    # An allowlist sent to a public_web service without saying otherwise is refused, not
    # silently turned into an allowlist service.
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(network_allowlist=["example.com"]))
    )
    assert detail["code"] == "allowlist_with_public_web"

    detail = await _refusal(
        svc.update_service(
            admin, created.id, ServicePatch(network_access="allowlist", network_allowlist=[])
        )
    )
    assert (detail["code"], detail["field"]) == ("allowlist_required", "network_allowlist")
    off = await svc.update_service(admin, created.id, ServicePatch(network_access="none"))
    assert (off.network_access, off.network_allowlist) == ("none", [])
    detail = await _refusal(
        svc.update_service(
            admin, created.id, ServicePatch(network_access="none", network_allowlist=["a.test"])
        )
    )
    assert detail["code"] == "allowlist_with_network_none"


@pytest.mark.asyncio
async def test_an_allowlist_only_patch_keeps_working_for_a_listed_or_closed_service(db):
    """The earlier contract: sending only ``network_allowlist`` sets the allowlist; the access
    follows it (entries -> allowlist, none -> none)."""
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    listed = await svc.update_service(
        admin, created.id, ServicePatch(network_allowlist=["example.com"])
    )
    assert (listed.network_access, listed.network_allowlist) == ("allowlist", ["example.com"])
    closed = await svc.update_service(admin, created.id, ServicePatch(network_allowlist=[]))
    assert (closed.network_access, closed.network_allowlist) == ("none", [])


# --- the credential guard --------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [
        {"auth_type": "static_api_key", "credential_scope": "per_user"},
        {
            "auth_type": "oauth",
            "oauth_authorize_url": "https://idp.example.com/authorize",
            "oauth_token_url": "https://idp.example.com/token",
            "oauth_client_id": "client",
            "oauth_client_secret": "s3cret",
        },
    ],
)
async def test_public_web_is_refused_on_create_with_an_auth_mode(db, auth):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(network_access="public_web", **auth)))
    assert (detail["code"], detail["field"]) == ("public_web_with_credential", "network_access")


@pytest.mark.asyncio
async def test_public_web_is_refused_when_the_service_has_an_auth_mode_or_a_secret(db):
    admin = await _admin(db)
    keyed = await svc.create_service(
        admin, _create(auth_type="static_api_key", credential_scope="per_user")
    )
    detail = await _refusal(
        svc.update_service(admin, keyed.id, ServicePatch(network_access="public_web"))
    )
    assert (detail["code"], detail["field"]) == ("public_web_with_credential", "network_access")
    # Dropping the auth in the same save is fine.
    ok = await svc.update_service(
        admin, keyed.id, ServicePatch(network_access="public_web", auth_type="none")
    )
    assert (ok.network_access, ok.auth_type) == ("public_web", None)


@pytest.mark.asyncio
async def test_public_web_is_refused_when_a_secret_exists_and_a_secret_is_refused_on_public_web(
    db,
):
    admin = await _admin(db)
    secret_holder = await svc.create_service(admin, _create())
    await service_secrets.set_secret(admin, secret_holder.id, "API_KEY", "value-1234")
    detail = await _refusal(
        svc.update_service(admin, secret_holder.id, ServicePatch(network_access="public_web"))
    )
    assert (detail["code"], detail["field"]) == ("public_web_with_credential", "network_access")
    await service_secrets.clear_secret(admin, secret_holder.id, "API_KEY")
    await svc.update_service(admin, secret_holder.id, ServicePatch(network_access="public_web"))

    detail = await _refusal(service_secrets.set_secret(admin, secret_holder.id, "TOKEN", "v-1234"))
    assert (detail["code"], detail["field"]) == ("public_web_with_credential", "name")
    assert (await service_secrets.list_secrets(secret_holder.id)).secrets == []


@pytest.mark.asyncio
async def test_an_auth_mode_is_refused_on_a_public_web_service(db):
    admin = await _admin(db)
    web = await svc.create_service(admin, _create(network_access="public_web"))
    detail = await _refusal(
        svc.update_service(
            admin, web.id, ServicePatch(auth_type="static_api_key", credential_scope="per_user")
        )
    )
    assert (detail["code"], detail["field"]) == ("public_web_with_credential", "auth_type")
    # Moving to an allowlist and to a credential in one save is fine.
    moved = await svc.update_service(
        admin,
        web.id,
        ServicePatch(
            network_access="allowlist",
            network_allowlist=["api.example.com"],
            auth_type="static_api_key",
            credential_scope="per_user",
        ),
    )
    assert (moved.network_access, moved.auth_type) == ("allowlist", "static_api_key")


# --- the guard is serialised with a secret write ---------------------------------------------


@pytest.mark.asyncio
async def test_a_racing_secret_write_and_a_switch_to_public_web_cannot_both_pass(
    session_factory, monkeypatch
):
    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await svc.create_service(actor, _create())

    a_past_the_guard = asyncio.Event()
    real_free = svc.check_display_name_free

    async def slow_free(db, name, **kwargs):
        # Runs after update_service's guard and before its commit: A holds the row lock.
        a_past_the_guard.set()
        await asyncio.sleep(0.6)
        return await real_free(db, name, **kwargs)

    monkeypatch.setattr(svc, "check_display_name_free", slow_free)
    try:
        task_a = asyncio.create_task(
            svc.update_service(
                actor,
                created.id,
                ServicePatch(
                    display_name=f"Renamed {uuid.uuid4().hex[:6]}", network_access="public_web"
                ),
            )
        )
        await a_past_the_guard.wait()
        task_b = asyncio.create_task(
            service_secrets.set_secret(actor, created.id, "API_KEY", "value-1234")
        )
        a_result, b_result = await asyncio.gather(task_a, task_b, return_exceptions=True)

        assert not isinstance(a_result, BaseException), a_result
        assert isinstance(b_result, ValidationError), b_result
        assert b_result.detail["code"] == "public_web_with_credential"
        async with session_factory() as s:
            row = (await s.execute(select(Service).where(Service.id == created.id))).scalar_one()
            secrets = (
                (
                    await s.execute(
                        select(ServiceSecret).where(ServiceSecret.service_id == created.id)
                    )
                )
                .scalars()
                .all()
            )
        assert row.network_access == "public_web" and secrets == []
    finally:
        await svc.delete_service(actor, created.id)


@pytest.mark.asyncio
async def test_both_guarded_writes_read_the_service_row_under_its_lock(db):
    """The statements each path sends: the service row is selected ``FOR UPDATE`` before the
    check, in the save and in the secret write."""
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    seen: list[str] = []

    def spy(conn, cursor, statement, *args):
        seen.append(statement)

    engine = db.bind.sync_engine if hasattr(db.bind, "sync_engine") else db.get_bind()
    event.listen(engine, "before_cursor_execute", spy)
    try:
        await service_secrets.set_secret(admin, created.id, "API_KEY", "value-1234")
        secret_sql = [s for s in seen if "FROM services" in s]
        seen.clear()
        await svc.update_service(admin, created.id, ServicePatch(call_timeout_seconds=30))
        save_sql = [s for s in seen if "FROM services" in s]
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert secret_sql and "FOR UPDATE" in secret_sql[0]
    assert save_sql and "FOR UPDATE" in save_sql[0]


# --- the REST adapter ------------------------------------------------------------------------


def _app(user):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


@pytest.mark.asyncio
async def test_rest_exposes_the_mode_and_refuses_field_addressed(db):
    admin = await make_user(db, is_admin=True)
    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://test") as c:
        body = {"display_name": "Pages", "runtime": "python", "source": _SOURCE}
        created = await c.post(_BASE, json={**body, "network_access": "public_web"})
        assert created.status_code == 201, created.text
        assert created.json()["network_access"] == "public_web"
        sid = created.json()["id"]
        assert (await c.get(f"{_BASE}/{sid}")).json()["network_access"] == "public_web"
        assert (await c.get(_BASE)).json()[0]["network_access"] == "public_web"

        bad = await c.post(
            _BASE,
            json={
                **body,
                "display_name": "Bad",
                "network_access": "public_web",
                "network_allowlist": ["example.com"],
            },
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "allowlist_with_public_web"
        assert bad.json()["detail"]["field"] == "network_allowlist"

        unknown = await c.post(_BASE, json={**body, "display_name": "U", "network_access": "all"})
        assert unknown.status_code == 422

        clash = await c.put(f"{_BASE}/{sid}/secrets/API_KEY", json={"value": "value-1234"})
        assert clash.status_code == 422
        assert clash.json()["detail"]["code"] == "public_web_with_credential"


@pytest.mark.asyncio
async def test_the_response_says_whether_the_service_has_a_secret(db):
    """What the Network tab reads to explain why Any public website is off."""
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    assert created.has_secrets is False
    await service_secrets.set_secret(admin, created.id, "API_KEY", "value-1234")
    assert (await svc.get_service(created.id)).has_secrets is True
    assert [s for s in await svc.list_services() if s.id == created.id][0].has_secrets is True
    await service_secrets.clear_secret(admin, created.id, "API_KEY")
    assert (await svc.get_service(created.id)).has_secrets is False
