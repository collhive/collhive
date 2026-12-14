"""The helper library's admin side: the environment's
two limit fields (structured 422), the Helpers section's REST routes (list,
view with code, delete; 403 for a non-admin, 404s), the
``environment_helper_deleted`` audit row and the Admin Assistant tools.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.environments import EnvironmentHelper
from backend.db.models.governance import AdminAction
from backend.main import create_app
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_helpers as svc
from backend.services import execution_environments as env_svc
from backend.tests.fixtures.persona_access import ensure_model_id, make_persona
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/environments"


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _app(user, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(db: AsyncSession, *, helpers: int = 1):
    """An environment, two users with a persona each, and *helpers* helpers
    saved by the first user."""
    admin = await make_user(db, is_admin=True)
    environment = await env_svc.create_execution_environment(
        make_actor(admin), ExecutionEnvironmentCreate(display_name=f"Env {uuid.uuid4().hex[:6]}")
    )
    owner = await make_user(db)
    persona = await make_persona(
        db, model_id=await ensure_model_id(db), name=f"Analyst {uuid.uuid4().hex[:8]}"
    )
    scope = svc.HelperScope(environment.id, environment.display_name, 20, 65536)
    for i in range(helpers):
        await svc.save_helper(
            owner.id,
            persona.id,
            scope,
            name=f"h{i}.py",
            description=f"helper {i}",
            content=f"print({i})  # SECRET-CODE",
        )
    return admin, owner, persona, environment


# --- the two limits ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_limits_default_round_trip_and_are_validated(db):
    admin = make_actor(await make_user(db, is_admin=True))
    created = await env_svc.create_execution_environment(
        admin, ExecutionEnvironmentCreate(display_name="Lim")
    )
    assert (created.helper_max_count, created.helper_max_bytes) == (20, 65536)
    updated = await env_svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(helper_max_count=5, helper_max_bytes=2048)
    )
    assert (updated.helper_max_count, updated.helper_max_bytes) == (5, 2048)
    # null = unchanged; an unrelated patch keeps them.
    kept = await env_svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(max_instances=4)
    )
    assert (kept.helper_max_count, kept.helper_max_bytes) == (5, 2048)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("helper_max_count", 0, "helper_max_count_out_of_range"),
        ("helper_max_count", 101, "helper_max_count_out_of_range"),
        ("helper_max_bytes", 1023, "helper_max_bytes_out_of_range"),
        ("helper_max_bytes", 256 * 1024 + 1, "helper_max_bytes_out_of_range"),
    ],
)
async def test_an_out_of_range_limit_is_a_structured_422(db, field, value, code):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        created = await client.post(_BASE, json={"display_name": "Lim", field: value})
        assert created.status_code == 422
        assert created.json()["detail"]["code"] == code
        assert created.json()["detail"]["field"] == field
        ok = await client.post(_BASE, json={"display_name": "Lim"})
        patched = await client.patch(f"{_BASE}/{ok.json()['id']}", json={field: value})
        assert patched.status_code == 422
        assert patched.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_the_edges_of_the_ranges_are_accepted(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        for count, size in ((1, 1024), (100, 256 * 1024)):
            r = await client.post(
                _BASE,
                json={
                    "display_name": f"Edge {count}",
                    "helper_max_count": count,
                    "helper_max_bytes": size,
                },
            )
            assert r.status_code == 201, r.text
            assert (r.json()["helper_max_count"], r.json()["helper_max_bytes"]) == (count, size)


# --- the Helpers section -------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_view_and_delete_over_rest(db):
    admin, owner, persona, environment = await _seed(db, helpers=2)
    other = await env_svc.create_execution_environment(
        make_actor(admin), ExecutionEnvironmentCreate(display_name="Other env")
    )
    async with _client(_app(admin)) as client:
        listed = await client.get(f"{_BASE}/{environment.id}/helpers")
        assert listed.status_code == 200
        rows = listed.json()
        assert sorted(r["name"] for r in rows) == ["h0.py", "h1.py"]
        row = rows[0]
        assert set(row) == {
            "id",
            "user",
            "persona",
            "name",
            "description",
            "byte_size",
            "created_at",
            "updated_at",
            "last_used_at",
        }  # no code in the list
        assert row["user"] == {
            "id": str(owner.id),
            "email": owner.email,
            "display_name": owner.display_name,
        }
        assert row["persona"] == {"id": str(persona.id), "name": persona.name}
        assert row["last_used_at"] is None

        detail = await client.get(f"{_BASE}/{environment.id}/helpers/{row['id']}")
        assert detail.status_code == 200
        assert "SECRET-CODE" in detail.json()["content"]

        # Not that environment's helper: 404 on view and delete.
        assert (await client.get(f"{_BASE}/{other.id}/helpers/{row['id']}")).status_code == 404
        assert (await client.delete(f"{_BASE}/{other.id}/helpers/{row['id']}")).status_code == 404
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}/helpers")).status_code == 404
        assert (await client.get(f"{_BASE}/{other.id}/helpers")).json() == []

        deleted = await client.delete(f"{_BASE}/{environment.id}/helpers/{row['id']}")
        assert deleted.status_code == 204
        assert (
            await client.delete(f"{_BASE}/{environment.id}/helpers/{row['id']}")
        ).status_code == 404
        remaining = (await client.get(f"{_BASE}/{environment.id}/helpers")).json()
        assert len(remaining) == 1 and remaining[0]["id"] != row["id"]


@pytest.mark.asyncio
async def test_a_non_admin_is_refused_on_the_helper_routes(db):
    admin, owner, _persona, environment = await _seed(db)
    helper = (await svc.list_for_environment(environment.id))[0]
    async with _client(_app(owner, admin=False)) as client:
        base = f"{_BASE}/{environment.id}/helpers"
        assert (await client.get(base)).status_code == 403
        assert (await client.get(f"{base}/{helper.id}")).status_code == 403
        assert (await client.delete(f"{base}/{helper.id}")).status_code == 403
    assert len(await svc.list_for_environment(environment.id)) == 1


@pytest.mark.asyncio
async def test_deleting_the_environment_or_the_persona_or_the_user_removes_their_helpers(db):
    admin, owner, persona, environment = await _seed(db, helpers=1)
    await db.delete(persona)
    await db.flush()
    assert (await db.execute(select(EnvironmentHelper))).scalars().all() == []
    admin2, owner2, persona2, environment2 = await _seed(db, helpers=1)
    await env_svc.delete_execution_environment(make_actor(admin2), environment2.id)
    assert (await db.execute(select(EnvironmentHelper))).scalars().all() == []
    admin3, owner3, persona3, environment3 = await _seed(db, helpers=1)
    await db.delete(owner3)
    await db.flush()
    assert (await db.execute(select(EnvironmentHelper))).scalars().all() == []


# --- audit ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_delete_writes_an_audit_row(session_factory):
    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        owner = await make_user(s)
        persona = await make_persona(s, model_id=await ensure_model_id(s))
        await s.commit()
    actor = make_actor(admin)
    environment = await env_svc.create_execution_environment(
        actor, ExecutionEnvironmentCreate(display_name=f"Aud {uuid.uuid4().hex[:6]}")
    )
    scope = svc.HelperScope(environment.id, environment.display_name, 20, 65536)
    meta, _ = await svc.save_helper(
        owner.id, persona.id, scope, name="x.py", description="d", content="zzq"
    )
    before = asyncio.all_tasks()
    await svc.admin_delete_helper(actor, environment.id, meta.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.action_type == AdminActionType.ENVIRONMENT_HELPER_DELETED.value,
                        AdminAction.admin_user_id == admin.id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].status == "confirmed"
    assert rows[0].tables_written == ["environment_helpers"]
    assert rows[0].confirmed_payload == {
        "helper_id": str(meta.id),
        "environment_id": str(environment.id),
        "user_id": str(owner.id),
        "persona_id": str(persona.id),
        "name": "x.py",
        "byte_size": 3,
    }
    # The row names the helper, never its code.
    assert "zzq" not in str(rows[0].confirmed_payload.values())


# --- the Admin Assistant ------------------------------------------------------------


def _ctx() -> AdminToolAuditCtx:
    return AdminToolAuditCtx(audit_event_id=uuid.uuid4())


async def _run(tool_name: str, args: dict, actor, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        get_admin_tool(tool_name), args, actor=actor, audit_ctx=_ctx(), **kwargs
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return result


@pytest.mark.asyncio
async def test_the_assistant_lists_and_reads_directly_and_deletes_only_when_confirmed(db):
    admin, _owner, _persona, environment = await _seed(db)
    actor = make_actor(admin)
    assert get_admin_tool("list_environment_helpers").mutating is False
    assert get_admin_tool("get_environment_helper").mutating is False
    assert get_admin_tool("delete_environment_helper").mutating is True
    env_args = {"environment_id": str(environment.id)}

    listed = await _run("list_environment_helpers", env_args, actor)
    assert listed.status == "success", listed.error
    helper_id = str(listed.payload[0].id)

    read = await _run("get_environment_helper", {**env_args, "helper_id": helper_id}, actor)
    assert read.status == "success" and "SECRET-CODE" in read.payload.content

    delete_args = {**env_args, "helper_id": helper_id}

    async def _decline(tool, args):
        return False

    async def _approve(tool, args):
        return True

    assert (await _run("delete_environment_helper", delete_args, actor)).status != "success"
    declined = await _run("delete_environment_helper", delete_args, actor, confirm_cb=_decline)
    assert declined.status == "declined"
    assert len(await svc.list_for_environment(environment.id)) == 1

    ctx = _ctx()
    done = await run_admin_tool(
        get_admin_tool("delete_environment_helper"),
        delete_args,
        actor=actor,
        audit_ctx=ctx,
        confirm_cb=_approve,
    )
    assert done.status == "success", done.error
    # The approved delete lands the admin on the environment's page.
    assert ctx.actions == [NavigateTo(route=f"/admin/tools/environments/{environment.id}")]
    assert await svc.list_for_environment(environment.id) == []
    gone = await _run("delete_environment_helper", delete_args, actor, confirmed=True)
    assert gone.status == "error"
