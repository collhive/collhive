"""Model chains: the service (CRUD, the ordered member
replace, validation, the in-use refusal via the usage-finder registry, the
unusable-member flag), what a model or provider delete does to chains, and
the ``/api/admin/model-chains`` REST adapter (admin-only, audited).
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider, ModelChain, ModelChainMember
from backend.main import create_app
from backend.schemas.model_chains import ModelChainCreate, ModelChainUsage
from backend.services import model_chains as svc
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.llm_models import delete_model, model_delete_impact
from backend.services.providers import delete_provider, provider_delete_impact
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _provider(db: AsyncSession, *, enabled: bool = True, name: str | None = None):
    provider = LlmProvider(
        kind="openai_compatible",
        name=name or f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
        enabled=enabled,
    )
    db.add(provider)
    await db.flush()
    return provider


async def _model(db: AsyncSession, provider: LlmProvider, name: str, *, enabled: bool = True):
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"m-{uuid.uuid4()}",
        display_name=name,
        enabled=enabled,
    )
    db.add(model)
    await db.flush()
    return model


async def _members(db: AsyncSession, chain_id) -> list[tuple[int, uuid.UUID]]:
    rows = await db.execute(
        select(ModelChainMember.position, ModelChainMember.model_id)
        .where(ModelChainMember.chain_id == chain_id)
        .order_by(ModelChainMember.position)
    )
    return [tuple(r) for r in rows.all()]


# ---------------------------------------------------------------------------
# Service — CRUD and the ordered replace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_get_list_rename_delete_round_trip(db):
    admin = make_actor(await make_user(db, is_admin=True))
    provider = await _provider(db, name="Mistral EU")
    large = await _model(db, provider, "Mistral Large")
    small = await _model(db, provider, "Mistral Small")

    created = await svc.create_model_chain(
        admin, ModelChainCreate(name="  EU only ", model_ids=[large.id, small.id])
    )
    assert created.name == "EU only"
    assert [(m.position, m.model_id, m.display_name) for m in created.members] == [
        (0, large.id, "Mistral Large"),
        (1, small.id, "Mistral Small"),
    ]
    assert all(m.usable and m.unusable_reason is None for m in created.members)
    assert created.members[0].provider_name == "Mistral EU"

    fetched = await svc.get_model_chain(created.id)
    assert fetched == created
    assert created.id in {c.id for c in await svc.list_model_chains()}

    renamed = await svc.rename_model_chain(admin, created.id, " Europe ")
    assert renamed.name == "Europe"
    assert [m.model_id for m in renamed.members] == [large.id, small.id]

    await svc.delete_model_chain(admin, created.id)
    with pytest.raises(NotFoundError):
        await svc.get_model_chain(created.id)
    assert await _members(db, created.id) == []


@pytest.mark.asyncio
async def test_set_members_replaces_the_list_in_the_given_order(db):
    """The ordered replace: the stored positions follow the request order
    exactly, a dropped model is gone, a new one is added — mutation-checked
    against ``_replace_members`` writing positions in another order."""
    admin = make_actor(await make_user(db, is_admin=True))
    provider = await _provider(db)
    a = await _model(db, provider, "A")
    b = await _model(db, provider, "B")
    c = await _model(db, provider, "C")
    chain = await svc.create_model_chain(
        admin, ModelChainCreate(name="Order", model_ids=[a.id, b.id])
    )

    out = await svc.set_model_chain_members(admin, chain.id, [c.id, a.id])
    assert [m.model_id for m in out.members] == [c.id, a.id]
    assert await _members(db, chain.id) == [(0, c.id), (1, a.id)]

    out = await svc.set_model_chain_members(admin, chain.id, [a.id, b.id, c.id])
    assert await _members(db, chain.id) == [(0, a.id), (1, b.id), (2, c.id)]
    assert [m.display_name for m in out.members] == ["A", "B", "C"]


@pytest.mark.asyncio
async def test_validation_errors(db):
    admin = make_actor(await make_user(db, is_admin=True))
    provider = await _provider(db)
    a = await _model(db, provider, "A")
    chain = await svc.create_model_chain(admin, ModelChainCreate(name="Valid", model_ids=[a.id]))

    with pytest.raises(ValidationError, match="at least one"):
        await svc.set_model_chain_members(admin, chain.id, [])
    with pytest.raises(ValidationError, match="only once"):
        await svc.set_model_chain_members(admin, chain.id, [a.id, a.id])
    ghost = uuid.uuid4()
    with pytest.raises(ValidationError, match=str(ghost)):
        await svc.set_model_chain_members(admin, chain.id, [a.id, ghost])
    with pytest.raises(ValidationError, match="blank"):
        await svc.rename_model_chain(admin, chain.id, "   ")
    with pytest.raises(ValidationError, match="blank"):
        await svc.create_model_chain(admin, ModelChainCreate(name="  ", model_ids=[a.id]))
    with pytest.raises(NotFoundError):
        await svc.set_model_chain_members(admin, uuid.uuid4(), [a.id])
    with pytest.raises(NotFoundError):
        await svc.rename_model_chain(admin, uuid.uuid4(), "X")
    with pytest.raises(NotFoundError):
        await svc.delete_model_chain(admin, uuid.uuid4())
    # The failed writes left the chain as it was.
    assert await _members(db, chain.id) == [(0, a.id)]


@pytest.mark.asyncio
async def test_names_are_unique_ignoring_case_and_whitespace(db):
    admin = make_actor(await make_user(db, is_admin=True))
    a = await _model(db, await _provider(db), "A")
    await svc.create_model_chain(admin, ModelChainCreate(name="EU only", model_ids=[a.id]))
    other = await svc.create_model_chain(admin, ModelChainCreate(name="US", model_ids=[a.id]))
    with pytest.raises(ConflictError, match="already exists"):
        await svc.create_model_chain(admin, ModelChainCreate(name=" eu ONLY ", model_ids=[a.id]))
    with pytest.raises(ConflictError, match="already exists"):
        await svc.rename_model_chain(admin, other.id, "EU ONLY")
    # Renaming to its own name (any case) is not a conflict with itself.
    assert (await svc.rename_model_chain(admin, other.id, "us")).name == "us"


# ---------------------------------------------------------------------------
# Unusable members: flagged, not refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_model_and_disabled_provider_are_flagged(db):
    admin = make_actor(await make_user(db, is_admin=True))
    live = await _provider(db)
    dead = await _provider(db, enabled=False)
    ok = await _model(db, live, "OK")
    off = await _model(db, live, "Off", enabled=False)
    orphaned = await _model(db, dead, "Provider off")
    both = await _model(db, dead, "Both off", enabled=False)

    chain = await svc.create_model_chain(
        admin, ModelChainCreate(name="Flags", model_ids=[ok.id, off.id, orphaned.id, both.id])
    )
    for read in (chain, await svc.get_model_chain(chain.id)):
        flags = [(m.display_name, m.usable, m.unusable_reason) for m in read.members]
        assert flags == [
            ("OK", True, None),
            ("Off", False, "model_disabled"),
            ("Provider off", False, "provider_disabled"),
            # The model's own flag is named first.
            ("Both off", False, "model_disabled"),
        ]
    listed = next(c for c in await svc.list_model_chains() if c.id == chain.id)
    assert [m.usable for m in listed.members] == [True, False, False, False]


# ---------------------------------------------------------------------------
# The in-use refusal (registry-shaped; the real finders: test_model_settings.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_refused_while_a_registered_finder_reports_usage(db, monkeypatch):
    admin = make_actor(await make_user(db, is_admin=True))
    a = await _model(db, await _provider(db), "A")
    used = await svc.create_model_chain(admin, ModelChainCreate(name="Used", model_ids=[a.id]))
    free = await svc.create_model_chain(admin, ModelChainCreate(name="Free", model_ids=[a.id]))
    persona_id = uuid.uuid4()

    async def persona_finder(_db, chain_id):
        if chain_id == used.id:
            return [ModelChainUsage(kind="persona", id=persona_id, name="Finance")]
        return []

    async def system_finder(_db, chain_id):
        if chain_id == used.id:
            return [ModelChainUsage(kind="system", name="Supervisor")]
        return []

    monkeypatch.setattr(svc, "_USAGE_FINDERS", {})
    monkeypatch.setattr(svc, "_USAGE_FINDER_TABLES", {})
    svc.register_chain_usage_finder("system", system_finder, table="system_backup_entries")
    svc.register_chain_usage_finder("persona", persona_finder, table="persona_backup_entries")

    with pytest.raises(ConflictError) as exc:
        await svc.delete_model_chain(admin, used.id)
    assert exc.value.detail == {
        "usages": [
            {"kind": "persona", "id": str(persona_id), "name": "Finance"},
            {"kind": "system", "id": None, "name": "Supervisor"},
        ]
    }
    assert (await svc.get_model_chain(used.id)).id == used.id  # still there

    await svc.delete_model_chain(admin, free.id)  # an unused chain deletes
    with pytest.raises(NotFoundError):
        await svc.get_model_chain(free.id)


# ---------------------------------------------------------------------------
# Model and provider deletion: removed from chains, recorded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_delete_removes_it_from_chains_and_records_them(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        keep = await _model(s, provider, "Keep")
        gone = await _model(s, provider, "Gone")
        await s.commit()
    actor = make_actor(user)
    shared = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Shared {uuid.uuid4()}", model_ids=[gone.id, keep.id])
    )
    alone = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Alone {uuid.uuid4()}", model_ids=[gone.id])
    )
    before = asyncio.all_tasks()
    await delete_model(actor, provider.id, gone.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    after_shared = await svc.get_model_chain(shared.id)
    # The stored row keeps position 1 (the cascade leaves a gap); every read
    # renumbers contiguously.
    assert [(m.position, m.model_id) for m in after_shared.members] == [(0, keep.id)]
    async with session_factory() as s:
        assert await _members(s, shared.id) == [(1, keep.id)]
    assert (await svc.get_model_chain(alone.id)).members == []

    async with session_factory() as s:
        row = (
            await s.execute(
                select(AdminAction).where(
                    AdminAction.admin_user_id == user.id,
                    AdminAction.action_type == AdminActionType.MODEL_DELETED.value,
                )
            )
        ).scalar_one()
    removed = {c["id"]: c for c in row.confirmed_payload["removed_from_chains"]}
    assert removed[str(shared.id)]["left_empty"] is False
    assert removed[str(alone.id)]["left_empty"] is True
    assert "model_chain_members" in row.tables_written


@pytest.mark.asyncio
async def test_provider_delete_removes_its_models_from_chains(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        doomed = await _provider(s)
        other = await _provider(s)
        a = await _model(s, doomed, "A")
        b = await _model(s, other, "B")
        await s.commit()
    actor = make_actor(user)
    chain = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Mixed {uuid.uuid4()}", model_ids=[a.id, b.id])
    )
    before = asyncio.all_tasks()
    await delete_provider(actor, doomed.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert [m.model_id for m in (await svc.get_model_chain(chain.id)).members] == [b.id]
    async with session_factory() as s:
        row = (
            await s.execute(
                select(AdminAction).where(
                    AdminAction.admin_user_id == user.id,
                    AdminAction.action_type == AdminActionType.PROVIDER_DELETED.value,
                )
            )
        ).scalar_one()
    assert row.confirmed_payload["removed_from_chains"] == [
        {"id": str(chain.id), "name": chain.name, "left_empty": False}
    ]


@pytest.mark.asyncio
async def test_chain_delete_cascades_members_but_never_models(db):
    admin = make_actor(await make_user(db, is_admin=True))
    a = await _model(db, await _provider(db), "A")
    chain = await svc.create_model_chain(admin, ModelChainCreate(name="C", model_ids=[a.id]))
    await svc.delete_model_chain(admin, chain.id)
    assert await db.get(ModelChain, chain.id) is None
    assert await db.get(LlmModel, a.id) is not None


# ---------------------------------------------------------------------------
# REST adapter: admin-only, status codes, audit rows
# ---------------------------------------------------------------------------


def _app(user: User, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_route(db):
    """Only ``get_current_user`` is overridden (with a ``user`` role), so
    the REAL ``get_admin_user`` gate decides."""
    user = await make_user(db)
    a = await _model(db, await _provider(db), "A")
    cid = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        calls = [
            client.get("/api/admin/model-chains"),
            client.post("/api/admin/model-chains", json={"name": "X", "model_ids": [str(a.id)]}),
            client.get(f"/api/admin/model-chains/{cid}"),
            client.patch(f"/api/admin/model-chains/{cid}", json={"name": "Y"}),
            client.put(f"/api/admin/model-chains/{cid}/members", json={"model_ids": [str(a.id)]}),
            client.delete(f"/api/admin/model-chains/{cid}"),
        ]
        for call in calls:
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_api_crud_and_status_codes(db, monkeypatch):
    admin = await make_user(db, is_admin=True)
    provider = await _provider(db)
    a = await _model(db, provider, "A")
    b = await _model(db, provider, "B", enabled=False)
    async with _client(_app(admin)) as client:
        resp = await client.post(
            "/api/admin/model-chains", json={"name": "EU only", "model_ids": [str(a.id), str(b.id)]}
        )
        assert resp.status_code == 201
        body = resp.json()
        cid = body["id"]
        assert [m["model_id"] for m in body["members"]] == [str(a.id), str(b.id)]
        assert body["members"][1]["usable"] is False
        assert body["members"][1]["unusable_reason"] == "model_disabled"

        dup = await client.post(
            "/api/admin/model-chains", json={"name": "eu ONLY", "model_ids": [str(a.id)]}
        )
        assert dup.status_code == 409
        empty = await client.post("/api/admin/model-chains", json={"name": "E", "model_ids": []})
        assert empty.status_code == 422
        ghost = await client.post(
            "/api/admin/model-chains", json={"name": "G", "model_ids": [str(uuid.uuid4())]}
        )
        assert ghost.status_code == 422

        listed = await client.get("/api/admin/model-chains")
        assert cid in [c["id"] for c in listed.json()]

        reorder = await client.put(
            f"/api/admin/model-chains/{cid}/members", json={"model_ids": [str(b.id), str(a.id)]}
        )
        assert reorder.status_code == 200
        assert [m["model_id"] for m in reorder.json()["members"]] == [str(b.id), str(a.id)]
        repeat = await client.put(
            f"/api/admin/model-chains/{cid}/members", json={"model_ids": [str(a.id), str(a.id)]}
        )
        assert repeat.status_code == 422

        renamed = await client.patch(f"/api/admin/model-chains/{cid}", json={"name": "Europe"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "Europe"
        assert (await client.get(f"/api/admin/model-chains/{uuid.uuid4()}")).status_code == 404

        async def finder(_db, chain_id):
            return [ModelChainUsage(kind="persona", id=uuid.uuid4(), name="Finance")]

        monkeypatch.setattr(svc, "_USAGE_FINDERS", {"persona": finder})
        refused = await client.delete(f"/api/admin/model-chains/{cid}")
        assert refused.status_code == 409
        assert refused.json()["detail"]["usages"][0]["name"] == "Finance"

        monkeypatch.setattr(svc, "_USAGE_FINDERS", {})
        assert (await client.delete(f"/api/admin/model-chains/{cid}")).status_code == 204
        assert (await client.get(f"/api/admin/model-chains/{cid}")).status_code == 404


@pytest.mark.asyncio
async def test_writes_are_audited_and_a_same_name_rename_is_not(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        a = await _model(s, provider, "A")
        b = await _model(s, provider, "B")
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    chain = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Audited {uuid.uuid4()}", model_ids=[a.id])
    )
    await svc.rename_model_chain(actor, chain.id, chain.name)  # no-op
    await svc.rename_model_chain(actor, chain.id, f"Renamed {uuid.uuid4()}")
    await svc.set_model_chain_members(actor, chain.id, [b.id, a.id])
    await svc.delete_model_chain(actor, chain.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == user.id)))
            .scalars()
            .all()
        )
    assert sorted(r.action_type for r in rows) == sorted(
        [
            AdminActionType.MODEL_CHAIN_CREATED.value,
            AdminActionType.MODEL_CHAIN_UPDATED.value,
            AdminActionType.MODEL_CHAIN_UPDATED.value,
            AdminActionType.MODEL_CHAIN_DELETED.value,
        ]
    )
    members_row = next(
        r
        for r in rows
        if r.action_type == "model_chain_updated" and "model_ids" in r.confirmed_payload
    )
    assert members_row.confirmed_payload["model_ids"] == [str(b.id), str(a.id)]
    assert members_row.confirmed_payload["previous_model_ids"] == [str(a.id)]
    created_row = next(r for r in rows if r.action_type == "model_chain_created")
    assert created_row.confirmed_payload["chain_id"] == str(chain.id)


# ---------------------------------------------------------------------------
# Contiguous positions, no-op member write,
# concurrent model delete, the server-owned delete impact, the tool result
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_positions_are_contiguous_on_every_read_despite_stored_gaps(db):
    admin = make_actor(await make_user(db, is_admin=True))
    provider = await _provider(db)
    a = await _model(db, provider, "A")
    b = await _model(db, provider, "B")
    c = await _model(db, provider, "C")
    chain = await svc.create_model_chain(
        admin, ModelChainCreate(name="Gappy", model_ids=[a.id, b.id, c.id])
    )
    # What the FK cascade leaves behind when A and B are deleted: a lone
    # member stored at position 2.
    await db.execute(
        ModelChainMember.__table__.delete().where(ModelChainMember.model_id.in_([a.id, b.id]))
    )
    await db.flush()
    assert await _members(db, chain.id) == [(2, c.id)]
    for read in (
        await svc.get_model_chain(chain.id),
        next(x for x in await svc.list_model_chains() if x.id == chain.id),
    ):
        assert [(m.position, m.model_id) for m in read.members] == [(0, c.id)]


@pytest.mark.asyncio
async def test_identical_member_list_is_a_no_op_with_no_audit_row(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        a = await _model(s, provider, "A")
        b = await _model(s, provider, "B")
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    chain = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Same {uuid.uuid4()}", model_ids=[a.id, b.id])
    )
    same = await svc.set_model_chain_members(actor, chain.id, [a.id, b.id])
    assert [m.model_id for m in same.members] == [a.id, b.id]
    await asyncio.gather(*(asyncio.all_tasks() - before))
    async with session_factory() as s:
        types = (
            (
                await s.execute(
                    select(AdminAction.action_type).where(AdminAction.admin_user_id == user.id)
                )
            )
            .scalars()
            .all()
        )
    assert types == [AdminActionType.MODEL_CHAIN_CREATED.value]


@pytest.mark.asyncio
async def test_a_model_deleted_between_validation_and_insert_is_a_422(db, monkeypatch):
    admin = make_actor(await make_user(db, is_admin=True))
    a = await _model(db, await _provider(db), "A")
    chain = await svc.create_model_chain(admin, ModelChainCreate(name="Race", model_ids=[a.id]))

    async def passes(_db, _ids):  # the validation ran before the concurrent delete
        return None

    monkeypatch.setattr(svc, "_validate_members", passes)
    with pytest.raises(ValidationError, match="no longer exists"):
        await svc.set_model_chain_members(admin, chain.id, [a.id, uuid.uuid4()])
    assert await _members(db, chain.id) == [(0, a.id)]


@pytest.mark.asyncio
async def test_delete_impact_dry_runs_name_the_chains_and_change_nothing(db):
    admin = make_actor(await make_user(db, is_admin=True))
    p1 = await _provider(db)
    p2 = await _provider(db)
    a = await _model(db, p1, "A")
    b = await _model(db, p1, "B")
    c = await _model(db, p2, "C")
    mixed = await svc.create_model_chain(
        admin, ModelChainCreate(name="Mixed", model_ids=[a.id, c.id])
    )
    only_p1 = await svc.create_model_chain(
        admin, ModelChainCreate(name="Only p1", model_ids=[a.id, b.id])
    )
    await svc.create_model_chain(admin, ModelChainCreate(name="Elsewhere", model_ids=[c.id]))

    model_impact = await model_delete_impact(p1.id, a.id)
    assert [(r.id, r.name, r.left_empty) for r in model_impact.removed_from_chains] == [
        (mixed.id, "Mixed", False),
        (only_p1.id, "Only p1", False),
    ]
    provider_impact = await provider_delete_impact(p1.id)
    assert [(r.name, r.left_empty) for r in provider_impact.removed_from_chains] == [
        ("Mixed", False),
        ("Only p1", True),
    ]
    assert (await model_delete_impact(p2.id, c.id)).removed_from_chains[0].name == "Elsewhere"
    with pytest.raises(NotFoundError):
        await model_delete_impact(p2.id, a.id)  # wrong provider
    with pytest.raises(NotFoundError):
        await provider_delete_impact(uuid.uuid4())
    # A dry run changes nothing.
    assert await _members(db, only_p1.id) == [(0, a.id), (1, b.id)]


@pytest.mark.asyncio
async def test_delete_impact_endpoints(db):
    admin = await make_user(db, is_admin=True)
    provider = await _provider(db)
    a = await _model(db, provider, "A")
    chain = await svc.create_model_chain(
        make_actor(admin), ModelChainCreate(name="Solo", model_ids=[a.id])
    )
    # A model a list holds cannot be deleted at all (a 409 names
    # the lists), so the dry run only has the chains to report.
    expected = {
        "removed_from_chains": [{"id": str(chain.id), "name": "Solo", "left_empty": True}],
    }
    async with _client(_app(admin)) as client:
        r = await client.get(f"/api/admin/providers/{provider.id}/models/{a.id}/delete-impact")
        assert r.status_code == 200 and r.json() == expected
        r = await client.get(f"/api/admin/providers/{provider.id}/delete-impact")
        assert r.status_code == 200 and r.json() == expected
        r = await client.get(f"/api/admin/providers/{uuid.uuid4()}/delete-impact")
        assert r.status_code == 404
    user = await make_user(db)
    async with _client(_app(user, admin=False)) as client:
        r = await client.get(f"/api/admin/providers/{provider.id}/delete-impact")
        assert r.status_code == 403


@pytest.mark.asyncio
async def test_admin_tool_delete_model_reports_the_chains_it_left(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        a = await _model(s, provider, "A")
        await s.commit()
    actor = make_actor(user)
    chain = await svc.create_model_chain(
        actor, ModelChainCreate(name=f"Tool {uuid.uuid4()}", model_ids=[a.id])
    )
    tool = get_admin_tool("delete_model")
    assert "removed from every chain" in tool.description.lower() or "REMOVED" in tool.description
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {"provider_id": str(provider.id), "model_id": str(a.id)},
        actor=actor,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))
    assert result.status == "success"
    assert result.payload["removed_from_chains"] == [
        {"id": str(chain.id), "name": chain.name, "left_empty": True}
    ]
    assert (await svc.get_model_chain(chain.id)).members == []
