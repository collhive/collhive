"""A persona's Answer check list (``persona_check_model_entries``): the shared model-settings
service owns it like every other list; the persona's admin API and the Studio Assistant carry it.

Covers: validation (every shared refusal; unlike the persona's own list it may be empty), persist
and load, the persona's create / patch / read / list round trip, the delete refusals (a model, a
provider and a chain each name "<persona> (Answer check)"), the persona delete cascade, and the
Studio Assistant's ``set_model_setting`` / ``update_persona`` parity.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.model_settings import PersonaCheckModelEntry
from backend.db.models.personas import Persona
from backend.schemas.model_settings import ModelListChainEntry, ModelListModelEntry
from backend.schemas.personas import PersonaCreate, PersonaPatch
from backend.services import model_chains as chains_svc
from backend.services import model_settings as ms
from backend.services.errors import ConflictError, ValidationError
from backend.services.llm_models import delete_model
from backend.services.personas import (
    create_persona,
    delete_persona,
    get_persona,
    list_personas,
    update_persona,
)
from backend.services.providers import delete_provider
from backend.tests.fixtures.persona_access import make_persona
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_model_settings import _chain, _models, _provider
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

M = ModelListModelEntry
C = ModelListChainEntry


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


async def _admin(db):
    return make_actor(await make_user(db, is_admin=True))


async def _save_check(db, persona_id, entries) -> None:
    owner = ms.SettingOwner.persona_check(persona_id)
    await ms.persist(db, owner, await ms.validate(db, entries, field=ms.PERSONA_CHECK_MODELS_FIELD))


@pytest.mark.asyncio
async def test_the_check_list_may_be_empty_but_every_other_rule_holds(db):
    a, b = await _models(db, 2)
    chain = await _chain(db, "EU", a)
    # Empty is valid (no check offered); an empty chain too.
    await ms.validate(db, [], field="check_models")
    await ms.validate(db, [C(chain_id=(await _chain(db, "Empty")).id)], field="check_models")
    cases = [
        ([M(model_id=b.id), M(model_id=b.id)], "duplicate_model"),
        ([C(chain_id=chain.id), C(chain_id=chain.id)], "duplicate_chain"),
        ([M(model_id=uuid.uuid4())], "unknown_model"),
        ([C(chain_id=uuid.uuid4())], "unknown_chain"),
    ]
    for entries, code in cases:
        with pytest.raises(ValidationError) as exc:
            await ms.validate(db, entries, field=ms.PERSONA_CHECK_MODELS_FIELD)
        assert exc.value.http_detail["code"] == code
        assert exc.value.http_detail["setting"] == "check_models"
    assert ms.owner_models_field(ms.SettingOwner.persona_check(uuid.uuid4())) == "check_models"


@pytest.mark.asyncio
async def test_persist_load_and_expand_the_check_list_apart_from_the_personas_own(db):
    first, a, b = await _models(db, 3)
    chain = await _chain(db, "EU", a, b)
    persona = await make_persona(db, model_id=first.id)
    entries = [C(chain_id=chain.id), M(model_id=first.id)]
    await _save_check(db, persona.id, entries)

    assert await ms.load_list(db, ms.SettingOwner.persona_check(persona.id)) == entries
    # The persona's own list is untouched.
    assert await ms.load_list(db, ms.SettingOwner.persona(persona.id)) == [M(model_id=first.id)]
    expanded = await ms.expand(db, entries)
    assert [e.model_id for e in expanded] == [a.id, b.id, first.id]
    many = await ms.load_lists_many(db, "persona_check", [persona.id, uuid.uuid4()])
    assert many[persona.id] == entries
    # Replace in a new order, then clear.
    await _save_check(db, persona.id, entries[::-1])
    assert await ms.load_list(db, ms.SettingOwner.persona_check(persona.id)) == entries[::-1]
    await _save_check(db, persona.id, [])
    assert await ms.load_list(db, ms.SettingOwner.persona_check(persona.id)) == []


@pytest.mark.asyncio
async def test_create_patch_read_and_list_carry_the_check_list(db):
    admin = await _admin(db)
    first, a, b = await _models(db, 3)

    created = await create_persona(
        admin,
        PersonaCreate(
            name=f"Checked {uuid.uuid4().hex[:6]}",
            models=[M(model_id=first.id)],
            check_models=[M(model_id=a.id)],
        ),
    )
    assert created.check_models == [M(model_id=a.id)]
    plain = await create_persona(
        admin, PersonaCreate(name=f"Plain {uuid.uuid4().hex[:6]}", models=[M(model_id=first.id)])
    )
    assert plain.check_models == []

    # A patch without the field leaves it; a list replaces it; [] clears it.
    unchanged = await update_persona(admin, created.id, PersonaPatch(description="x"))
    assert unchanged.check_models == [M(model_id=a.id)]
    replaced = await update_persona(
        admin, created.id, PersonaPatch(check_models=[M(model_id=b.id), M(model_id=a.id)])
    )
    assert replaced.check_models == [M(model_id=b.id), M(model_id=a.id)]
    assert [e.model_id for e in replaced.models] == [first.id]
    assert (await get_persona(created.id)).check_models == replaced.check_models
    listed = {p.id: p for p in await list_personas()}
    assert listed[created.id].check_models == replaced.check_models
    assert listed[plain.id].check_models == []
    cleared = await update_persona(admin, created.id, PersonaPatch(check_models=[]))
    assert cleared.check_models == []


@pytest.mark.asyncio
async def test_a_bad_check_list_is_refused_and_changes_nothing(db):
    admin = await _admin(db)
    first, a = await _models(db, 2)
    persona = await create_persona(
        admin,
        PersonaCreate(
            name=f"Keeps {uuid.uuid4().hex[:6]}",
            models=[M(model_id=first.id)],
            check_models=[M(model_id=a.id)],
        ),
    )
    with pytest.raises(ValidationError) as exc:
        await update_persona(
            admin,
            persona.id,
            PersonaPatch(description="changed", check_models=[M(model_id=uuid.uuid4())]),
        )
    assert exc.value.http_detail["code"] == "unknown_model"
    assert exc.value.http_detail["setting"] == "check_models"
    with pytest.raises(ValidationError) as exc:
        await update_persona(admin, persona.id, PersonaPatch.model_construct(check_models=None))
    assert exc.value.status_code == 400
    after = await get_persona(persona.id)
    assert after.check_models == [M(model_id=a.id)]
    assert after.description != "changed"
    # A bad list on create makes no persona.
    with pytest.raises(ValidationError):
        await create_persona(
            admin,
            PersonaCreate(
                name=f"Never {uuid.uuid4().hex[:6]}",
                models=[M(model_id=first.id)],
                check_models=[C(chain_id=uuid.uuid4())],
            ),
        )


@pytest.mark.asyncio
async def test_a_model_chain_and_provider_in_a_check_list_block_their_delete(db):
    admin = await _admin(db)
    provider = await _provider(db)
    from backend.tests.integration.test_model_chains import _model

    own = await _model(db, provider, "Own")
    reviewer = await _model(db, await _provider(db), "Reviewer")
    via = await _model(db, await _provider(db), "Via")
    chain = await _chain(db, "Reviewers", via)
    persona = await make_persona(db, model_id=own.id, name=f"Finance {uuid.uuid4().hex[:4]}")
    await _save_check(db, persona.id, [M(model_id=reviewer.id), C(chain_id=chain.id)])
    label = f"{persona.name} (Answer check)"

    # The model, directly.
    with pytest.raises(ConflictError) as exc:
        await delete_model(admin, reviewer.provider_id, reviewer.id)
    assert [
        (a["id"], a["name"], a["via_chain"]) for a in exc.value.detail["persona_assignments"]
    ] == [(str(persona.id), label, None)]
    # The model, through the chain.
    with pytest.raises(ConflictError) as exc:
        await delete_model(admin, via.provider_id, via.id)
    assert [(a["name"], a["via_chain"]) for a in exc.value.detail["persona_assignments"]] == [
        (label, chain.name)
    ]
    # The provider.
    with pytest.raises(ConflictError) as exc:
        await delete_provider(admin, reviewer.provider_id)
    assert [a["name"] for a in exc.value.detail["persona_assignments"]] == [label]
    # The chain.
    with pytest.raises(ConflictError) as exc:
        await chains_svc.delete_model_chain(admin, chain.id)
    assert exc.value.detail["usages"] == [
        {"kind": "persona_check", "id": str(persona.id), "name": label}
    ]


@pytest.mark.asyncio
async def test_a_persona_delete_drops_its_check_list(session_factory):
    from backend.tests.integration.test_model_chains import _model

    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        model = await _model(s, provider, "Reviewer")
        persona = await make_persona(s, model_id=model.id)
        await _save_check(s, persona.id, [M(model_id=model.id)])
        await s.commit()
    before = asyncio.all_tasks()
    await delete_persona(make_actor(user), persona.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    async with session_factory() as s:
        assert await s.get(Persona, persona.id) is None
        rows = (
            await s.execute(
                select(PersonaCheckModelEntry).where(
                    PersonaCheckModelEntry.persona_id == persona.id
                )
            )
        ).all()
        assert rows == []


async def _run(tool_name: str, args: dict, actor):
    tool = get_admin_tool(tool_name)
    assert tool is not None, tool_name
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    before = asyncio.all_tasks()
    result = await run_admin_tool(tool, args, actor=actor, audit_ctx=ctx, confirmed=True)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result, ctx


@pytest.mark.asyncio
async def test_the_studio_assistant_sets_and_clears_the_check_list(db):
    """Parity with the persona page: ``set_model_setting`` (persona_check) and
    ``update_persona`` (check_models) write the same list through the same service."""
    admin = await make_user(db, is_admin=True)
    first, a, b = await _models(db, 3)
    persona = await make_persona(db, model_id=first.id)

    result, _ = await _run(
        "set_model_setting",
        {
            "setting": "persona_check",
            "owner_id": str(persona.id),
            "models": [{"model_id": str(a.id)}],
        },
        admin,
    )
    assert result.status == "success", result.error
    assert result.payload["models"] == [{"model_id": str(a.id)}]
    assert await ms.load_list(db, ms.SettingOwner.persona_check(persona.id)) == [M(model_id=a.id)]

    result, _ = await _run(
        "update_persona",
        {"persona_id": str(persona.id), "check_models": [{"model_id": str(b.id)}]},
        admin,
    )
    assert result.status == "success", result.error
    assert result.payload.check_models == [M(model_id=b.id)]
    assert [e.model_id for e in (await get_persona(persona.id)).models] == [first.id]

    # [] clears it: no check is offered. The persona's own list is still required.
    result, _ = await _run(
        "set_model_setting",
        {"setting": "persona_check", "owner_id": str(persona.id), "models": []},
        admin,
    )
    assert result.status == "success", result.error
    assert await ms.load_list(db, ms.SettingOwner.persona_check(persona.id)) == []
    result, _ = await _run(
        "set_model_setting",
        {"setting": "persona_check", "models": []},
        admin,
    )
    assert result.status == "error"
    assert result.error == "owner_id is required for a persona_check setting."

    for name in ("get_persona", "list_personas", "update_persona", "create_persona"):
        description = get_admin_tool(name).description
        assert "check_models" in description, name
    assert "persona_check" in get_admin_tool("set_model_setting").description
