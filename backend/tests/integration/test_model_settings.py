"""Model settings — the shared "one ordered model list" service (one list per setting):
``backend.services.model_settings``.

Covers, once and thoroughly (the reuse requirement — owners get thin
"wired to the shared service" tests):
  - ``validate``: every refusal, and what is accepted;
  - ``persist`` / ``load_list`` / ``load_lists_many`` per owner kind;
  - ``expand``: chain order, dedupe, an empty chain, provenance, no cap,
    disabled models kept;
  - ``first_usable_model``: a chain first, a disabled first model, an empty
    list, a skill's own list over its persona's;
  - the chain-usage finders: a chain in use refuses its delete (409) naming
    the persona, skill or system setting; every FK to ``model_chains.id``
    has a finder (metadata-driven); the RESTRICT race is the same 409;
  - the model / provider delete blockers: a model in any list — directly or
    through a chain a list holds — cannot be deleted;
  - the API round-trips of the lists on system config, persona and skill.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.db.models  # noqa: F401 -- every table on Base.metadata
from backend.db.base import Base
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    SystemModelSetting,
)
from backend.db.models.governance import AdminAction
from backend.db.models.model_settings import (
    PersonaModelEntry,
    SkillModelEntry,
    SystemModelEntry,
)
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider, ModelChain, ModelChainMember
from backend.schemas.model_settings import ModelListChainEntry, ModelListModelEntry
from backend.services import model_chains as chains_svc
from backend.services import model_settings as ms
from backend.services.errors import ConflictError, ValidationError
from backend.services.llm_models import delete_model, model_delete_impact
from backend.services.providers import delete_provider
from backend.tests.fixtures.model_lists import (
    chain as chain_entry,
)
from backend.tests.fixtures.model_lists import (
    ensure_system_config,
    set_skill_models,
    set_system_models,
)
from backend.tests.fixtures.persona_access import make_persona, set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_model_chains import (
    _app,
    _client,
    _model,
    _provider,
)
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


async def _chain(db, name: str, *models: LlmModel) -> ModelChain:
    chain = ModelChain(name=f"{name} {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add_all(
        ModelChainMember(chain_id=chain.id, model_id=m.id, position=i) for i, m in enumerate(models)
    )
    await db.flush()
    return chain


async def _save(db, owner, entries) -> None:
    """``persist`` takes only a validated list — the one write path."""
    await ms.persist(db, owner, await ms.validate(db, entries))


async def _models(db, n: int, **kw) -> list[LlmModel]:
    provider = await _provider(db)
    return [await _model(db, provider, f"M{i}", **kw) for i in range(n)]


async def _skill(db, name: str = "Skill"):
    from backend.db.models.configuration import Skill

    skill = Skill(name=f"s-{uuid.uuid4().hex[:10]}", display_name=name)
    db.add(skill)
    await db.flush()
    return skill


_GUARD = ms.SettingOwner.system(SystemModelSetting.GUARD)


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_refuses_every_broken_list(db):
    a, b = await _models(db, 2)
    chain = await _chain(db, "EU", a)
    cases = [
        ([], True, "at least one model", "empty_list"),
        (
            [M(model_id=b.id), M(model_id=b.id)],
            False,
            "model may appear only once",
            "duplicate_model",
        ),
        (
            [C(chain_id=chain.id), C(chain_id=chain.id)],
            False,
            "chain may appear only once",
            "duplicate_chain",
        ),
        ([M(model_id=uuid.uuid4())], False, "Unknown model", "unknown_model"),
        ([C(chain_id=uuid.uuid4())], False, "Unknown model chain", "unknown_chain"),
    ]
    for entries, required, message, code in cases:
        with pytest.raises(ValidationError) as exc:
            await ms.validate(db, entries, field="models", required=required)
        assert message in str(exc.value), entries
        assert exc.value.status_code == 422
        # The structured detail the REST adapters return: the code, the
        # owner's field, the same message.
        assert exc.value.http_detail == {
            "code": code,
            "setting": "models",
            "message": str(exc.value),
        }, entries
    # No field named: the detail says so (setting None).
    with pytest.raises(ValidationError) as exc:
        await ms.validate(db, [], required=True)
    assert exc.value.http_detail["setting"] is None


@pytest.mark.asyncio
async def test_validate_accepts_a_chain_holding_a_listed_model_and_disabled_models(db):
    """A chain may hold a model the list names too (``expand`` keeps the
    first occurrence), a disabled model is a valid entry (skipped at runtime),
    and an empty list is valid unless the setting must
    have a model."""
    a, b = await _models(db, 2)
    (off,) = await _models(db, 1, enabled=False)
    chain = await _chain(db, "With a", a, b)
    await ms.validate(db, [M(model_id=a.id), C(chain_id=chain.id), M(model_id=off.id)])
    await ms.validate(db, [C(chain_id=chain.id)], required=True)
    await ms.validate(db, [])


@pytest.mark.asyncio
async def test_a_required_list_must_expand_to_at_least_one_model(db):
    """A persona's list holding only an EMPTY chain is
    refused (it would fail at runtime with "no model configured"); a chain
    whose members are all disabled still counts."""
    (off,) = await _models(db, 1, enabled=False)
    empty = await _chain(db, "Empty")
    disabled = await _chain(db, "All off", off)
    with pytest.raises(ValidationError) as exc:
        await ms.validate(db, [C(chain_id=empty.id)], field="models", required=True)
    assert exc.value.http_detail["code"] == "empty_list"
    assert exc.value.http_detail["setting"] == "models"
    await ms.validate(db, [C(chain_id=disabled.id)], required=True)
    await ms.validate(db, [C(chain_id=empty.id), M(model_id=off.id)], required=True)
    # An optional setting may hold an empty chain.
    await ms.validate(db, [C(chain_id=empty.id)])


def test_list_entry_is_exactly_one_of_model_or_chain():
    """The schema half: an entry with both keys, or neither, is refused."""
    from pydantic import TypeAdapter
    from pydantic import ValidationError as PydanticValidationError

    from backend.schemas.model_settings import ModelListEntry

    adapter = TypeAdapter(ModelListEntry)
    mid, cid = uuid.uuid4(), uuid.uuid4()
    assert adapter.validate_python({"model_id": str(mid)}) == M(model_id=mid)
    assert adapter.validate_python({"chain_id": str(cid)}) == C(chain_id=cid)
    for bad in ({"model_id": str(mid), "chain_id": str(cid)}, {}):
        with pytest.raises(PydanticValidationError):
            adapter.validate_python(bad)


# ---------------------------------------------------------------------------
# persist / load, per owner kind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_and_load_for_every_owner_kind(db):
    first, a, b = await _models(db, 3)
    chain = await _chain(db, "EU", a)
    persona = await make_persona(db, model_id=first.id)
    skill = await _skill(db)
    entries = [M(model_id=b.id), C(chain_id=chain.id), M(model_id=a.id)]
    owners = [
        ms.SettingOwner.persona(persona.id),
        ms.SettingOwner.skill(skill.id),
        ms.SettingOwner.system(SystemModelSetting.GUARD),
    ]
    await ensure_system_config(db)
    for owner in owners:
        await _save(db, owner, entries)
        assert await ms.load_list(db, owner) == entries
        # A replace, in the new order; [] clears.
        await _save(db, owner, entries[::-1])
        assert await ms.load_list(db, owner) == entries[::-1]
    # Stored where each kind lives, positions 0..n-1.
    rows = (
        await db.execute(
            select(PersonaModelEntry.position).where(PersonaModelEntry.persona_id == persona.id)
        )
    ).scalars()
    assert sorted(rows) == [0, 1, 2]
    assert (
        (
            await db.execute(
                select(SkillModelEntry.position).where(SkillModelEntry.skill_id == skill.id)
            )
        )
        .scalars()
        .all()
    )
    assert (
        (
            await db.execute(
                select(SystemModelEntry.position).where(SystemModelEntry.setting == "guard")
            )
        )
        .scalars()
        .all()
    )

    await _save(db, owners[0], [])
    assert await ms.load_list(db, owners[0]) == []
    # A refused list writes nothing.
    with pytest.raises(ValidationError):
        await _save(db, owners[1], [M(model_id=a.id), M(model_id=a.id)])
    assert await ms.load_list(db, owners[1]) == entries[::-1]


@pytest.mark.asyncio
async def test_load_lists_many_is_batched_and_maps_every_owner(db):
    first, a, b = await _models(db, 3)
    p1 = await make_persona(db, model_id=first.id, backup_model_id=a.id)
    p2 = await make_persona(db, model_id=first.id)
    p3 = await make_persona(db, model_id=first.id)
    await set_persona_models(db, p3.id, b.id, a.id)
    got = await ms.load_lists_many(db, "persona", [p1.id, p2.id, p3.id])
    assert got == {
        p1.id: [M(model_id=first.id), M(model_id=a.id)],
        p2.id: [M(model_id=first.id)],
        p3.id: [M(model_id=b.id), M(model_id=a.id)],
    }
    system = await ms.load_lists_many(db, "system", list(SystemModelSetting))
    assert set(system) == set(SystemModelSetting)
    assert await ms.load_lists_many(db, "skill", []) == {}


# ---------------------------------------------------------------------------
# expand
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expand_orders_chains_dedupes_and_records_provenance(db):
    a, b, c, d = await _models(db, 4)
    # Members in a non-insertion order: position decides.
    eu = ModelChain(name=f"EU {uuid.uuid4().hex[:6]}")
    db.add(eu)
    await db.flush()
    db.add_all(
        [
            ModelChainMember(chain_id=eu.id, model_id=c.id, position=1),
            ModelChainMember(chain_id=eu.id, model_id=a.id, position=0),
            ModelChainMember(chain_id=eu.id, model_id=b.id, position=2),
        ]
    )
    us = await _chain(db, "US", b, d)
    empty = await _chain(db, "Empty")
    entries = [
        C(chain_id=eu.id),  # 0: a, c, b — a CHAIN first, its members in member order
        C(chain_id=empty.id),  # 1: nothing
        M(model_id=a.id),  # 2: skipped — the chain yielded it
        C(chain_id=us.id),  # 3: b (skipped), d
    ]
    expanded = await ms.expand(db, entries)
    assert [(e.model_id, e.via_chain, e.entry_position) for e in expanded] == [
        (a.id, eu.id, 0),
        (c.id, eu.id, 0),
        (b.id, eu.id, 0),
        (d.id, us.id, 3),
    ]
    assert expanded[0].via_chain_name == eu.name
    # A model entry after a chain that already yielded it is skipped too.
    later = [C(chain_id=us.id), M(model_id=d.id), M(model_id=a.id)]
    assert [e.model_id for e in await ms.expand(db, later)] == [b.id, d.id, a.id]


@pytest.mark.asyncio
async def test_expand_has_no_cap_and_keeps_disabled_models(db):
    """No cap — every model is in the expansion; a
    disabled model stays (the engine skips and traces it)."""
    first, *rest = await _models(db, 9)
    (off,) = await _models(db, 1, enabled=False)
    entries = [M(model_id=m.id) for m in [first, *rest]] + [M(model_id=off.id)]
    expanded = await ms.expand(db, entries)
    assert [e.model_id for e in expanded] == [m.id for m in [first, *rest]] + [off.id]
    assert expanded[-1].unusable_reason == "model_disabled"
    assert await ms.expand(db, []) == []


# ---------------------------------------------------------------------------
# first_usable_model — code that needs ONE model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_usable_model_of_a_chain_first_list_is_the_chains_first_enabled_member(db):
    """A chain as entry 1 stands for its members in order, then the rest."""
    off, a, b, later = await _models(db, 4)
    off.enabled = False
    await db.flush()
    chain = await _chain(db, "Lead", off, a, b)
    persona = await make_persona(db, model_id=later.id)
    await set_persona_models(db, persona.id, chain_entry(chain.id), later.id)
    owner = ms.SettingOwner.persona(persona.id)

    got = await ms.first_usable_model(db, owner)
    assert got is not None and got.model_id == a.id
    assert got.via_chain == chain.id


@pytest.mark.asyncio
async def test_first_usable_model_skips_a_disabled_first_model_and_a_disabled_provider(db):
    off, behind_off_provider, ok = await _models(db, 3)
    off.enabled = False
    provider = await _provider(db, enabled=False)
    behind_off_provider = await _model(db, provider, "Behind")
    persona = await make_persona(db, model_id=off.id)
    await set_persona_models(db, persona.id, off.id, behind_off_provider.id, ok.id)
    got = await ms.first_usable_model(db, ms.SettingOwner.persona(persona.id))
    assert got is not None and got.model_id == ok.id


@pytest.mark.asyncio
async def test_first_usable_model_is_none_for_an_empty_list_or_when_nothing_is_enabled(db):
    (off,) = await _models(db, 1, enabled=False)
    await ensure_system_config(db)
    guard = ms.SettingOwner.system(SystemModelSetting.GUARD)
    assert await ms.first_usable_model(db, guard) is None
    await set_system_models(db, "guard", off.id)
    assert await ms.first_usable_model(db, guard) is None
    await set_system_models(db, "guard", chain_entry((await _chain(db, "Empty")).id))
    assert await ms.first_usable_model(db, guard) is None


@pytest.mark.asyncio
async def test_first_usable_model_of_several_owners_uses_the_first_non_empty_list(db):
    """A skill's own list wins over its persona's; an EMPTY skill list means
    the persona's; a skill list with nothing enabled is still
    the skill's — it is not skipped over for the persona's."""
    persona_model, skill_model, off = await _models(db, 3)
    off.enabled = False
    await db.flush()
    persona = await make_persona(db, model_id=persona_model.id)
    skill = await _skill(db)
    owners = [ms.SettingOwner.skill(skill.id), ms.SettingOwner.persona(persona.id)]

    assert (await ms.first_usable_model(db, owners)).model_id == persona_model.id
    await set_skill_models(db, skill.id, skill_model.id)
    assert (await ms.first_usable_model(db, owners)).model_id == skill_model.id
    await set_skill_models(db, skill.id, off.id)
    assert await ms.first_usable_model(db, owners) is None
    assert (await ms.effective_owner(db, persona.id, skill.id)) == owners[0]
    await set_skill_models(db, skill.id)
    assert (await ms.effective_owner(db, persona.id, skill.id)) == owners[1]


# ---------------------------------------------------------------------------
# The chain-usage finders
# ---------------------------------------------------------------------------


def test_every_fk_to_model_chains_has_a_registered_finder():
    """Metadata-driven: every table with a foreign key to ``model_chains.id``
    (other than the chain's own member table) has a usage finder registered
    for it, and that FK is ``ON DELETE RESTRICT`` — so no setting can hold a
    chain its delete would not see."""
    chain_fk_tables = {
        table.name: fk.ondelete
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.column.table.name == "model_chains" and table.name != "model_chain_members"
    }
    assert set(chain_fk_tables) == {
        "persona_model_entries",
        "persona_check_model_entries",
        "skill_model_entries",
        "system_model_entries",
    }
    assert set(chains_svc._USAGE_FINDER_TABLES.values()) == set(chain_fk_tables)
    assert set(chain_fk_tables.values()) == {"RESTRICT"}
    assert set(chains_svc._USAGE_FINDERS) == {"persona", "persona_check", "skill", "system"}


def test_every_fk_to_llm_models_from_a_list_is_restrict():
    """A model a list holds cannot be deleted — the
    entry FK is the race backstop behind the service's 409."""
    fks = {
        table.name: fk.ondelete
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
        if fk.column.table.name == "llm_models" and table.name.endswith("_model_entries")
    }
    assert fks == {
        "persona_model_entries": "RESTRICT",
        "persona_check_model_entries": "RESTRICT",
        "skill_model_entries": "RESTRICT",
        "system_model_entries": "RESTRICT",
    }


@pytest.mark.asyncio
async def test_deleting_a_chain_in_use_is_refused_naming_every_owner_kind(db):
    admin = make_actor(await make_user(db, is_admin=True))
    first, a = await _models(db, 2)
    chain = await _chain(db, "In use", a)
    free = await _chain(db, "Free", a)
    shared = await make_persona(db, model_id=first.id, name=f"Finance {uuid.uuid4().hex[:4]}")
    skill = await _skill(db, "Summarise")
    await ensure_system_config(db)
    entries = [M(model_id=first.id), C(chain_id=chain.id)]
    for owner in (
        ms.SettingOwner.persona(shared.id),
        ms.SettingOwner.skill(skill.id),
        ms.SettingOwner.system(SystemModelSetting.SUPERVISOR),
        ms.SettingOwner.system(SystemModelSetting.TITLE_GENERATOR),
    ):
        await _save(db, owner, entries)

    with pytest.raises(ConflictError) as exc:
        await chains_svc.delete_model_chain(admin, chain.id)
    usages = exc.value.detail["usages"]
    assert sorted((u["kind"], u["id"], u["name"]) for u in usages) == sorted(
        [
            ("persona", str(shared.id), shared.name),
            ("skill", str(skill.id), "Summarise"),
            ("system", None, "Supervisor"),
            ("system", None, "Title generator"),
        ]
    )
    # The unused chain deletes; the used one is still there.
    await chains_svc.delete_model_chain(admin, free.id)
    assert (await chains_svc.get_model_chain(chain.id)).id == chain.id


@pytest.mark.asyncio
async def test_a_list_entry_written_after_the_check_is_the_same_409(db, monkeypatch):
    """The RESTRICT race: the in-use check sees nothing, a model list takes
    the chain before the delete, the FK refuses the delete — answered with
    the same 409, the usages read again (not a 500)."""
    admin = make_actor(await make_user(db, is_admin=True))
    first, a = await _models(db, 2)
    chain = await _chain(db, "Raced", a)
    persona = await make_persona(db, model_id=first.id, name=f"Racer {uuid.uuid4().hex[:4]}")
    real = chains_svc._find_usages
    calls = 0

    async def racing_find_usages(session, chain_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The check runs before the concurrent write lands.
            await _save(
                session,
                ms.SettingOwner.persona(persona.id),
                [M(model_id=first.id), C(chain_id=chain_id)],
            )
            return []
        return await real(session, chain_id)

    monkeypatch.setattr(chains_svc, "_find_usages", racing_find_usages)
    with pytest.raises(ConflictError) as exc:
        await chains_svc.delete_model_chain(admin, chain.id)
    assert exc.value.detail == {
        "usages": [{"kind": "persona", "id": str(persona.id), "name": persona.name}]
    }
    assert calls == 2


# ---------------------------------------------------------------------------
# Model / provider delete: a model in any list blocks it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_models_using_names_every_list_directly_and_through_a_chain(db):
    provider = await _provider(db)
    gone = await _model(db, provider, "Gone")
    other = await _model(db, await _provider(db), "Other")
    chain = await _chain(db, "Holds gone", gone)
    direct = await make_persona(db, model_id=gone.id, name=f"Direct {uuid.uuid4().hex[:4]}")
    via = await make_persona(db, model_id=other.id, name=f"Via {uuid.uuid4().hex[:4]}")
    await set_persona_models(db, via.id, other.id, chain_entry(chain.id))
    both = await make_persona(db, model_id=gone.id, name=f"Both {uuid.uuid4().hex[:4]}")
    await set_persona_models(db, both.id, chain_entry(chain.id), gone.id)
    skill = await _skill(db, "Skill with it")
    await ensure_system_config(db)
    await set_skill_models(db, skill.id, gone.id)
    await set_system_models(db, "admin_agent", other.id, chain_entry(chain.id))
    await set_system_models(db, "guard", gone.id)

    users = await ms.models_using(db, [gone.id])
    got = [(u.kind, u.id, u.name, u.setting, u.via_chain) for u in users]
    assert got == sorted(
        [
            ("persona", both.id, both.name, None, None),
            ("persona", direct.id, direct.name, None, None),
            ("persona", via.id, via.name, None, chain.name),
            ("skill", skill.id, "Skill with it", None, None),
            ("system", None, "Studio Assistant", SystemModelSetting.ADMIN_AGENT, chain.name),
            ("system", None, "Chat-policy guard", SystemModelSetting.GUARD, None),
        ],
        key=lambda r: (("persona", "skill", "system").index(r[0]), r[2]),
    )
    # A model in no list: nothing.
    assert await ms.models_using(db, [uuid.uuid4()]) == []


@pytest.mark.asyncio
async def test_deleting_a_model_a_list_holds_is_refused_naming_each_list(db):
    admin = make_actor(await make_user(db, is_admin=True))
    provider = await _provider(db)
    gone = await _model(db, provider, "Gone")
    other = await _model(db, await _provider(db), "Other")
    chain = await _chain(db, "Holds gone", gone)
    direct = await make_persona(db, model_id=gone.id, name=f"Direct {uuid.uuid4().hex[:4]}")
    via = await make_persona(db, model_id=other.id, name=f"Via {uuid.uuid4().hex[:4]}")
    await set_persona_models(db, via.id, other.id, chain_entry(chain.id))
    await ensure_system_config(db)
    await set_system_models(db, "supervisor", gone.id)

    with pytest.raises(ConflictError) as exc:
        await delete_model(admin, provider.id, gone.id)
    detail = exc.value.detail
    assert detail["system_assignments"] == ["supervisor"]
    assert sorted((a["name"], a["via_chain"]) for a in detail["persona_assignments"]) == sorted(
        [(direct.name, None), (via.name, chain.name)]
    )
    assert detail["skill_assignments"] == []
    # The provider delete says the same.
    with pytest.raises(ConflictError) as exc:
        await delete_provider(admin, provider.id)
    assert exc.value.detail["system_assignments"] == ["supervisor"]
    assert len(exc.value.detail["persona_assignments"]) == 2
    assert (await db.get(LlmModel, gone.id)) is not None


@pytest.mark.asyncio
async def test_deleting_a_model_only_a_free_chain_holds_removes_it_from_the_chain(session_factory):
    """A chain no list holds never blocks: the model
    leaves the chain."""
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        keep = await _model(s, provider, "Keep")
        gone = await _model(s, provider, "Gone")
        chain = await _chain(s, "Free", keep, gone)
        await s.commit()
    try:
        before = asyncio.all_tasks()
        impact = await model_delete_impact(provider.id, gone.id)
        assert [(r.id, r.left_empty) for r in impact.removed_from_chains] == [(chain.id, False)]
        result = await delete_model(make_actor(user), provider.id, gone.id)
        await asyncio.gather(*(asyncio.all_tasks() - before))
        assert [(r.id, r.left_empty) for r in result.removed_from_chains] == [(chain.id, False)]
        async with session_factory() as s:
            assert await s.get(LlmModel, gone.id) is None
            members = (
                (
                    await s.execute(
                        select(ModelChainMember.model_id).where(
                            ModelChainMember.chain_id == chain.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert members == [keep.id]
            row = (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == user.id,
                        AdminAction.action_type == AdminActionType.MODEL_DELETED.value,
                    )
                )
            ).scalar_one()
            assert row.confirmed_payload["removed_from_chains"][0]["name"] == chain.name
            assert "model_chain_members" in row.tables_written
    finally:
        async with session_factory() as s:
            await s.execute(delete(ModelChain).where(ModelChain.id == chain.id))
            await s.commit()


@pytest.mark.asyncio
async def test_a_list_entry_written_during_a_provider_delete_is_the_same_409(session_factory):
    """The RESTRICT race: the blockers check sees no list, a list write takes
    one of the provider's models (uncommitted) before the delete reaches it,
    the delete waits and then the entry FK refuses it — answered with the
    same 409 naming the list, not a 500. (A MODEL delete cannot race this
    way: it holds the model's row lock from its first statement, so a list
    write waits for it instead.)"""
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        first = await _model(s, await _provider(s), "First")
        doomed = await _model(s, provider, "Doomed")
        persona = await make_persona(s, model_id=first.id)
        await s.commit()
    written = asyncio.Event()

    async def writing() -> None:
        async with session_factory() as other:
            await set_persona_models(other, persona.id, first.id, doomed.id)
            written.set()
            await asyncio.sleep(1.5)  # the delete runs against this open write
            await other.commit()

    async def deleting() -> BaseException | None:
        await written.wait()
        try:
            await delete_provider(make_actor(user), provider.id)
        except Exception as e:  # noqa: BLE001 — the outcome is the assertion
            return e
        return None

    try:
        _, outcome = await asyncio.wait_for(asyncio.gather(writing(), deleting()), timeout=30)
        assert isinstance(outcome, ConflictError), outcome
        assert [a["name"] for a in outcome.detail["persona_assignments"]] == [persona.name]
        async with session_factory() as s:
            assert await s.get(LlmProvider, provider.id) is not None
    finally:
        async with session_factory() as s:
            await s.execute(delete(Persona).where(Persona.id == persona.id))
            await s.commit()


# ---------------------------------------------------------------------------
# API round-trips — the owners are wired to the shared service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_system_config_round_trips_each_settings_list(db):
    admin = await make_user(db, is_admin=True)
    first, a, b = await _models(db, 3)
    chain = await _chain(db, "Sys", a)
    await ensure_system_config(db)
    async with _client(_app(admin)) as client:
        sent = [{"chain_id": str(chain.id)}, {"model_id": str(first.id)}, {"model_id": str(b.id)}]
        r = await client.patch(
            "/api/admin/system/config",
            json={"supervisor_models": sent, "guard_models": [{"model_id": str(a.id)}]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        # A chain as the FIRST entry round-trips.
        assert body["supervisor_models"] == sent
        assert body["guard_models"] == [{"model_id": str(a.id)}]
        assert body["admin_agent_models"] == [] and body["title_generator_models"] == []
        for old in ("supervisor_model_id", "supervisor_backups", "guard_backups"):
            assert old not in body
        assert (await client.get("/api/admin/system/config")).json() == body

        # Omitted leaves it; [] and null clear it.
        r = await client.patch("/api/admin/system/config", json={"update_channel": "stable"})
        assert r.json()["supervisor_models"] == sent
        r = await client.patch("/api/admin/system/config", json={"guard_models": []})
        assert r.status_code == 200 and r.json()["guard_models"] == []
        r = await client.patch("/api/admin/system/config", json={"supervisor_models": None})
        assert r.status_code == 200 and r.json()["supervisor_models"] == []


@pytest.mark.asyncio
async def test_persona_api_round_trips_a_list_with_a_chain_first(db):
    admin = await make_user(db, is_admin=True)
    first, a = await _models(db, 2)
    chain = await _chain(db, "Persona", a)
    models = [{"chain_id": str(chain.id)}, {"model_id": str(first.id)}]
    async with _client(_app(admin)) as client:
        r = await client.post(
            "/api/admin/personas",
            json={"name": f"BL {uuid.uuid4().hex[:6]}", "models": models},
        )
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        assert r.json()["models"] == models
        assert "model_id" not in r.json() and "backups" not in r.json()
        assert (await client.get(f"/api/admin/personas/{pid}")).json()["models"] == models
        listed = (await client.get("/api/admin/personas")).json()
        assert next(p for p in listed if p["id"] == pid)["models"] == models
        # Mixed entry: refused at the schema.
        r = await client.patch(
            f"/api/admin/personas/{pid}",
            json={"models": [{"model_id": str(a.id), "chain_id": str(chain.id)}]},
        )
        assert r.status_code == 422
        # A persona always needs a model: [] is refused (422 empty_list), null (400).
        r = await client.patch(f"/api/admin/personas/{pid}", json={"models": []})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "empty_list", r.text
        r = await client.patch(f"/api/admin/personas/{pid}", json={"models": None})
        assert r.status_code == 400, r.text
        # …and a list that is only an empty chain is the same refusal.
        empty = await _chain(db, "Empty")
        r = await client.patch(
            f"/api/admin/personas/{pid}", json={"models": [{"chain_id": str(empty.id)}]}
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "empty_list", r.text
        # Reordered, saved, still in that order.
        r = await client.patch(f"/api/admin/personas/{pid}", json={"models": models[::-1]})
        assert r.status_code == 200 and r.json()["models"] == models[::-1]


@pytest.mark.asyncio
async def test_skill_api_round_trips_the_override_list(db):
    admin = await make_user(db, is_admin=True)
    first, a = await _models(db, 2)
    chain = await _chain(db, "Skill", a)
    models = [{"chain_id": str(chain.id)}, {"model_id": str(first.id)}]
    async with _client(_app(admin)) as client:
        r = await client.post(
            "/api/admin/skills",
            json={
                "display_name": f"BL skill {uuid.uuid4().hex[:6]}",
                "tools": [],
                "models": models,
            },
        )
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        assert r.json()["models"] == models
        assert "subagent_model_id" not in r.json() and "subagent_backups" not in r.json()
        assert (await client.get(f"/api/admin/skills/{sid}")).json()["models"] == models
        listed = (await client.get("/api/admin/skills")).json()
        assert next(s for s in listed if s["id"] == sid)["models"] == models
        # No override at all is a normal skill.
        r = await client.post(
            "/api/admin/skills", json={"display_name": "No override", "tools": []}
        )
        assert r.status_code == 201 and r.json()["models"] == []
        # [] / null remove the override (= the offering persona's list).
        r = await client.patch(f"/api/admin/skills/{sid}", json={"models": []})
        assert r.status_code == 200 and r.json()["models"] == []
        r = await client.patch(f"/api/admin/skills/{sid}", json={"models": models})
        assert r.status_code == 200 and r.json()["models"] == models
        r = await client.patch(f"/api/admin/skills/{sid}", json={"models": None})
        assert r.status_code == 200 and r.json()["models"] == []


@pytest.mark.asyncio
async def test_the_apis_return_a_structured_refusal_naming_the_setting(db):
    """Every API that writes a model setting returns its refusal as
    ``{code, setting, message}`` — the system config naming the one of its
    four settings the refusal is about."""
    admin = await make_user(db, is_admin=True)
    first, a, b = await _models(db, 3)
    chain = await _chain(db, "Refusals", a)
    await ensure_system_config(db)
    sys_cases = [
        (
            {"title_generator_models": [{"model_id": str(b.id)}, {"model_id": str(b.id)}]},
            "duplicate_model",
            "title_generator_models",
        ),
        (
            {"guard_models": [{"chain_id": str(chain.id)}, {"chain_id": str(chain.id)}]},
            "duplicate_chain",
            "guard_models",
        ),
        (
            {"supervisor_models": [{"model_id": str(uuid.uuid4())}]},
            "unknown_model",
            "supervisor_models",
        ),
        (
            {"admin_agent_models": [{"chain_id": str(uuid.uuid4())}]},
            "unknown_chain",
            "admin_agent_models",
        ),
    ]
    async with _client(_app(admin)) as client:
        for body, code, setting in sys_cases:
            r = await client.patch("/api/admin/system/config", json=body)
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["code"] == code and detail["setting"] == setting, (body, detail)
            assert detail["message"]

        r = await client.post(
            "/api/admin/personas", json={"name": f"Refused {uuid.uuid4().hex[:6]}", "models": []}
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == {
            "code": "empty_list",
            "setting": "models",
            "message": "This setting needs at least one model.",
        }
        persona = await make_persona(db, model_id=first.id)
        r = await client.patch(
            f"/api/admin/personas/{persona.id}",
            json={"models": [{"chain_id": str(uuid.uuid4())}]},
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "unknown_chain"
        assert r.json()["detail"]["setting"] == "models"

        skill = await _skill(db)
        r = await client.patch(
            f"/api/admin/skills/{skill.id}",
            json={"models": [{"model_id": str(a.id)}, {"model_id": str(a.id)}]},
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "duplicate_model"
        assert r.json()["detail"]["setting"] == "models"
        # A refusal that is not a model setting's stays a plain message.
        r = await client.patch(f"/api/admin/personas/{persona.id}", json={"name": "  "})
        assert r.status_code == 422 and isinstance(r.json()["detail"], str), r.text


# ---------------------------------------------------------------------------
# Concurrent writes of one owner's list serialize
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_persists_of_one_list_serialize_instead_of_colliding(session_factory):
    """Two transactions replacing the same persona's list: the second waits
    on the list's advisory lock until the first commits, then replaces its
    rows — no ``(persona_id, position)`` collision (a 500 before the lock)."""
    async with session_factory() as s:
        first, a, b = await _models(s, 3)
        persona = await make_persona(s, model_id=first.id)
        await s.commit()
    owner = ms.SettingOwner.persona(persona.id)
    first_written = asyncio.Event()

    async def first_writer() -> None:
        async with session_factory() as s:
            await _save(s, owner, [M(model_id=a.id)])
            first_written.set()
            await asyncio.sleep(0.5)  # hold the transaction open while `second` starts
            await s.commit()

    async def second() -> None:
        await first_written.wait()
        async with session_factory() as s:
            await _save(s, owner, [M(model_id=b.id), M(model_id=a.id)])
            await s.commit()

    try:
        await asyncio.wait_for(asyncio.gather(first_writer(), second()), timeout=20)
        async with session_factory() as s:
            assert await ms.load_list(s, owner) == [M(model_id=b.id), M(model_id=a.id)]
    finally:
        async with session_factory() as s:
            await s.execute(delete(Persona).where(Persona.id == persona.id))
            await s.commit()


@pytest.mark.asyncio
async def test_a_list_write_and_a_model_delete_never_deadlock(session_factory):
    """A list write holds its list's lock and then inserts an entry naming
    model M (a key-share lock on M) while ``delete_model`` removes M. The
    delete never takes a list lock (it writes no list), so the two
    cannot wait on each other in a cycle: whichever lands first decides — the
    delete wins and the write is the mapped 422 (M is gone)."""
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        provider = await _provider(s)
        keep = await _model(s, provider, "Keep")
        doomed = await _model(s, provider, "Doomed")
        await ensure_system_config(s)
        await s.commit()
    owner = ms.SettingOwner.system(SystemModelSetting.SUPERVISOR)
    outcome: dict[str, object] = {}

    async def deleting() -> None:
        try:
            await delete_model(make_actor(user), provider.id, doomed.id)
            outcome["delete"] = "committed"
        except Exception as e:  # noqa: BLE001 — the outcome is the assertion
            outcome["delete"] = e

    try:
        async with session_factory() as a:
            validated = await ms.validate(a, [M(model_id=keep.id), M(model_id=doomed.id)])
            await ms._lock_owner(a, owner)  # persist's first step, held open
            task = asyncio.create_task(deleting())
            await asyncio.sleep(1.5)  # the delete runs while the write is open
            try:
                await ms.persist(a, owner, validated)
                await a.commit()
                outcome["write"] = "committed"
            except Exception as e:  # noqa: BLE001
                outcome["write"] = e
                await a.rollback()
        await asyncio.wait_for(task, timeout=20)
        # The delete ran while the write was uncommitted (it saw no list
        # holding the model) and the write came second: 422, model gone.
        assert outcome["delete"] == "committed", outcome
        assert isinstance(outcome["write"], ValidationError), outcome
        assert "no longer exists" in str(outcome["write"])
    finally:
        async with session_factory() as s:
            await s.execute(delete(SystemModelEntry))
            await s.commit()


@pytest.mark.asyncio
async def test_system_config_audit_records_a_cleared_list(session_factory):
    """The audit payload keeps ``exclude_none`` for the other
    fields, but each touched setting's resulting list is recorded — an
    explicit ``null`` clear lands as ``[]`` instead of vanishing."""
    from backend.schemas.system_config import SystemConfigPatch
    from backend.services.system_config import update_system_config
    from backend.telemetry.writer import drain_pending_writes

    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        first, a = await _models(s, 2)
        await ensure_system_config(s)
        before = await ms.load_list(s, _GUARD)
        await s.commit()
    actor = make_actor(user)
    try:
        await update_system_config(
            actor, SystemConfigPatch(guard_models=[M(model_id=first.id), M(model_id=a.id)])
        )
        result = await update_system_config(
            actor, SystemConfigPatch.model_validate({"guard_models": None})
        )
        assert result.guard_models == []
        await drain_pending_writes()
        async with session_factory() as s:
            payloads = [
                r.confirmed_payload
                for r in (
                    await s.execute(
                        select(AdminAction)
                        .where(
                            AdminAction.admin_user_id == user.id,
                            AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
                        )
                        .order_by(AdminAction.timestamp)
                    )
                ).scalars()
            ]
        assert payloads[0]["guard_models"] == [
            {"model_id": str(first.id)},
            {"model_id": str(a.id)},
        ]
        assert payloads[1] == {"guard_models": []}
    finally:
        async with session_factory() as s:
            await _save(s, _GUARD, before)
            await s.commit()


@pytest.mark.asyncio
async def test_skill_audit_records_a_cleared_list(session_factory):
    """Like system config, ``update_skill``'s audit records the
    resulting list, so an explicit ``null`` clear lands as ``[]``."""
    from backend.schemas.skills import SkillCreate, SkillUpdate
    from backend.services.skills import create_skill, update_skill
    from backend.telemetry.writer import drain_pending_writes

    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        first, a = await _models(s, 2)
        await s.commit()
    actor = make_actor(user)
    skill = await create_skill(
        actor,
        SkillCreate(
            display_name=f"Audited {uuid.uuid4().hex[:6]}",
            tools=[],
            models=[M(model_id=first.id), M(model_id=a.id)],
        ),
    )
    result = await update_skill(actor, skill.id, SkillUpdate.model_validate({"models": None}))
    assert result.models == []
    await drain_pending_writes()
    async with session_factory() as s:
        payloads = [
            r.confirmed_payload
            for r in (
                await s.execute(
                    select(AdminAction)
                    .where(
                        AdminAction.admin_user_id == user.id,
                        AdminAction.action_type == AdminActionType.SKILL_CONFIRMED.value,
                    )
                    .order_by(AdminAction.timestamp)
                )
            ).scalars()
        ]
    assert payloads[-1] == {"id": str(skill.id), "models": []}
