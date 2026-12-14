"""Integration tests for the Personas SERVICE layer.

Fixture patterns: a transactional ``db`` fixture for reads, committed
``session_factory`` for anything that needs to see a fire-and-forget audit
row written on a separate connection).

Covers:
  1. list_personas() / get_persona() basics, incl. skill/automation counts.
  2. create_persona() persists a shared persona (no backing group),
     writes a PERSONA_CREATED audit row; validation errors
     (blank name, unknown model, backup == primary, unknown backup).
  3. update_persona() applies a partial patch (incl. ``enabled``), writes
     PERSONA_UPDATED; validation errors; unknown id.
  4. delete_persona() removes the persona (persona_skills cascade, the
     shared skills themselves untouched; the personal skills living on it
     go with it); never refused; unknown id.
  5. attach_skill_to_persona() / detach_skill_from_persona(): creates/
     removes exactly the attachment row, idempotent-no-op on re-attach (no
     duplicate row, no second audit row), unknown persona/skill errors.
  6. get_persona()'s derived fields: "also in" (a skill attached to two
     personas shows the OTHER persona's name in each), the persona-level
     resolved mutating classification.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.automations import Automation, AutomationInstance
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.model_settings import ModelListModelEntry
from backend.schemas.personas import PersonaCreate, PersonaPatch
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.personas import (
    attach_automation_to_persona,
    attach_skill_to_persona,
    create_persona,
    delete_persona,
    detach_automation_from_persona,
    detach_skill_from_persona,
    get_persona,
    list_personas,
    update_persona,
)
from backend.tests.fixtures.persona_access import (
    make_home_persona,
    make_persona,
    set_persona_backups,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Session factory for committed reads/writes (audit-row tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _drain(before) -> None:
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)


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


async def _make_owner_user(db: AsyncSession) -> User:
    """A plain, non-admin user — the owner of a PERSONAL skill in a test."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"owner-{uid}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_personal_skill(
    db: AsyncSession, *, owner: User, model: LlmModel, display_name: str = "Personal Skill"
) -> tuple[Skill, Persona]:
    """A bare personal skill — *owner*'s, on a persona they reach
    (no declared tools needed here). Returns (skill, home persona)."""
    home = await make_home_persona(db, owner.id, model_id=model.id)
    skill = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name=display_name,
        owner_user_id=owner.id,
        owner_persona_id=home.id,
    )
    db.add(skill)
    await db.flush()
    return skill, home


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_provider_and_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    return model


async def _make_committed_model(session_factory: async_sessionmaker) -> LlmModel:
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
        s.add(model)
        await s.commit()
        await s.refresh(model)
        return model


async def _make_mcp_server(db: AsyncSession, *, name: str | None = None) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(
    db: AsyncSession,
    *,
    server: McpServer,
    display_name: str = "Test Skill",
    mutating: bool | None = False,
) -> Skill:
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name=display_name,
    )
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(
            skill_id=skill.id, mcp_server_id=server.id, mcp_tool="test-tool", mutating=mutating
        )
    )
    await db.flush()
    return skill


async def _make_persona(
    db: AsyncSession, *, model: LlmModel, name: str = "Test Persona"
) -> Persona:
    return await make_persona(db, model_id=model.id, name=name)


# ---------------------------------------------------------------------------
# 1. list_personas() / get_persona()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_personas_returns_all_with_counts(db):
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model, name="Sales Ops")
    skill = await _make_skill(db, server=server)
    db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
    await db.flush()

    results = await list_personas()
    row = next(r for r in results if r.id == persona.id)
    assert row.name == "Sales Ops"
    assert row.skill_count == 1
    assert row.automation_count == 0
    assert row.enabled is True


@pytest.mark.asyncio
async def test_list_personas_skill_count_excludes_personal_skills(db):
    """The rail's ``skill_count`` matches the detail view's skill count
    even when a personal skill is attached
    — before the fix, the rail counted every ``persona_skills`` row
    regardless of ownership, so a persona with one shared + one personal
    skill showed "2" on the rail but only 1 skill in its detail."""
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model, name="Support")
    shared = await _make_skill(db, server=server)
    db.add(PersonaSkill(persona_id=persona.id, skill_id=shared.id))

    owner = await _make_owner_user(db)
    personal, _private = await _make_personal_skill(db, owner=owner, model=model)
    await db.flush()

    results = await list_personas()
    row = next(r for r in results if r.id == persona.id)

    detail = await get_persona(persona.id)

    assert row.skill_count == 1
    assert len(detail.skills) == 1
    assert row.skill_count == len(detail.skills)


@pytest.mark.asyncio
async def test_get_persona_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await get_persona(uuid.uuid4())


@pytest.mark.asyncio
async def test_get_persona_empty_persona_has_no_skills_or_automations(db):
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    result = await get_persona(persona.id)
    assert result.skills == []
    assert result.automations == []
    assert [e.model_id for e in result.models] == [model.id]


# ---------------------------------------------------------------------------
# 2. create_persona()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_persona_persists_shared_persona_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    # Uniquely suffixed: this test COMMITS its persona (via
    # session_factory) and never deletes it, so a literal "Marketing" would
    # permanently occupy that name after the first run and collide with
    # migration 0099's case-insensitive uniqueness index on every re-run.
    name = f"Marketing-{uuid.uuid4().hex[:8]}"
    body = PersonaCreate(
        name=name, description="Drafts campaigns", models=[ModelListModelEntry(model_id=model.id)]
    )

    before = asyncio.all_tasks()
    result = await create_persona(admin, body)
    await _drain(before)

    assert result.name == name
    assert result.description == "Drafts campaigns"
    assert [e.model_id for e in result.models] == [model.id]
    assert result.enabled is True

    async with session_factory() as s:
        persisted_persona = await s.get(Persona, result.id)
        assert persisted_persona is not None
        assert persisted_persona.enabled is True

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_CREATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None
        assert audit_row.confirmed_payload["id"] == str(result.id)
        assert "skill_group_id" not in audit_row.confirmed_payload


@pytest.mark.asyncio
async def test_create_persona_blank_name_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    body = PersonaCreate(name="   ", models=[ModelListModelEntry(model_id=model.id)])

    with pytest.raises(ValidationError) as excinfo:
        await create_persona(admin, body)
    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
async def test_create_persona_unknown_model_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    body = PersonaCreate(name="Bad Model", models=[ModelListModelEntry(model_id=uuid.uuid4())])

    with pytest.raises(ValidationError) as excinfo:
        await create_persona(admin, body)
    # The shared ``model_settings`` service's 422, with its code.
    assert excinfo.value.status_code == 422
    assert excinfo.value.http_detail["code"] == "unknown_model"
    assert excinfo.value.http_detail["setting"] == "models"


# ---------------------------------------------------------------------------
# 2a. create_persona() / update_persona() name uniqueness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_persona_duplicate_name_exact_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")

    with pytest.raises(ConflictError) as excinfo:
        await create_persona(
            admin, PersonaCreate(name="Finance", models=[ModelListModelEntry(model_id=model.id)])
        )
    assert "Finance" in str(excinfo.value)


@pytest.mark.asyncio
async def test_create_persona_duplicate_name_case_insensitive_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")

    with pytest.raises(ConflictError) as excinfo:
        await create_persona(
            admin, PersonaCreate(name="FINANCE", models=[ModelListModelEntry(model_id=model.id)])
        )
    assert "Finance" in str(excinfo.value)


@pytest.mark.asyncio
async def test_create_persona_duplicate_name_leading_trailing_whitespace_raises_conflict_error(db):
    """The name is stripped before the uniqueness check runs — " Finance "
    collides with "Finance" exactly like "finance" does."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")

    with pytest.raises(ConflictError):
        await create_persona(
            admin,
            PersonaCreate(name="  Finance  ", models=[ModelListModelEntry(model_id=model.id)]),
        )


@pytest.mark.asyncio
async def test_create_persona_collides_with_a_stored_untrimmed_name(db):
    """The test above only exercises the INCOMING
    side of the `lower(btrim(...))` fix — `create_persona`'s own
    `.strip()` means the row it writes is never actually padded, so that
    test can't tell `lower(btrim(name))` apart from bare `lower(name)` on
    the STORED (column) side. This test writes the padded name directly
    via the ORM — the shape a legacy row or migration 0085's backfill
    could carry, bypassing `create_persona`'s own strip entirely — so the
    column-side `btrim` is what has to catch the collision.

    Mutation-proofed: reverting that fix wholesale
    (the index expression, `Persona.__table_args__`, and the column side
    of `check_persona_name_unique` — i.e. `lower(btrim(name))` back to
    bare `lower(name)` in all three places) leaves this the ONLY test in
    the suite that goes red; every other whitespace-adjacent test still
    passes, because they all submit the padding through a stripping
    service call rather than storing it directly.
    """
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="  Finance  ")  # direct ORM insert — no strip

    with pytest.raises(ConflictError) as excinfo:
        await create_persona(
            admin, PersonaCreate(name="Finance", models=[ModelListModelEntry(model_id=model.id)])
        )
    assert "Finance" in str(excinfo.value)


@pytest.mark.asyncio
async def test_create_persona_distinct_name_succeeds(db):
    """Sanity check: the uniqueness check does not false-positive on a
    genuinely distinct name."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")

    result = await create_persona(
        admin, PersonaCreate(name="Sales", models=[ModelListModelEntry(model_id=model.id)])
    )
    assert result.name == "Sales"


@pytest.mark.asyncio
async def test_update_persona_rename_to_existing_name_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    await _make_persona(db, model=model, name="Finance")
    other = await _make_persona(db, model=model, name="Support")

    with pytest.raises(ConflictError) as excinfo:
        await update_persona(admin, other.id, PersonaPatch(name="finance"))
    assert "Finance" in str(excinfo.value)


@pytest.mark.asyncio
async def test_update_persona_rename_to_own_current_name_different_case_succeeds(db):
    """Renaming a persona to a case-variant of its OWN current name is not
    a conflict against itself — `_check_name_unique` excludes this row."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Finance")

    result = await update_persona(admin, persona.id, PersonaPatch(name="FINANCE"))
    assert result.name == "FINANCE"


@pytest.mark.asyncio
async def test_update_persona_rename_to_distinct_name_succeeds(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model, name="Finance")

    result = await update_persona(admin, persona.id, PersonaPatch(name="Sales"))
    assert result.name == "Sales"


@pytest.mark.asyncio
async def test_create_persona_race_backstop_translates_index_violation_to_conflict_error(
    db, monkeypatch
):
    """Sequential-in-one-session complement to the REAL two-session races
    below (insufficient
    ALONE). Kept anyway as the cheap, deterministic case: two
    ``create_persona`` calls that both pass the SELECT-based
    ``check_persona_name_unique`` precheck before either commits —
    simulated by patching that check to a no-op — still can't create a
    second persona of the same name; ``raise_on_persona_name_conflict``
    translates the resulting ``IntegrityError`` into ``ConflictError``,
    never a raw 500.
    """
    import backend.services.personas as personas_module

    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    name = "Race Condition"

    async def _no_check(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(personas_module, "check_persona_name_unique", _no_check)

    await create_persona(
        admin, PersonaCreate(name=name, models=[ModelListModelEntry(model_id=model.id)])
    )
    with pytest.raises(ConflictError) as excinfo:
        await create_persona(
            admin, PersonaCreate(name=name, models=[ModelListModelEntry(model_id=model.id)])
        )
    assert "Race Condition" in str(excinfo.value)


@pytest.mark.asyncio
async def test_create_persona_real_concurrent_race_returns_conflict_not_raw_500(
    session_factory,
):
    """Two REAL
    concurrent sessions (not the transactional ``db`` fixture — a single
    connection can't race with itself), same name: the loser trips
    ``ix_personas_name_lower_unique`` and must get a ``ConflictError``,
    never a raw ``IntegrityError`` (HTTP 500). (Before the backing group was removed the loser
    tripped the backing group's slug index one INSERT earlier — the gap
    this test was written for.)

    Gate: ``check_persona_name_unique`` is wrapped (not replaced — the
    REAL gate still runs, unaltered) to await a 2-party
    ``asyncio.Barrier`` right after it returns, so both concurrent calls'
    prechecks complete — finding no collision, since neither has flushed
    yet — before either is allowed to proceed into its own persona
    insert. This is the shape of the actual race, not an approximation.
    """
    import backend.services.personas as personas_module
    from backend.services.personas import create_persona as _create_persona_direct

    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    name = f"RaceReal-{uuid.uuid4().hex[:8]}"

    real_check = personas_module.check_persona_name_unique
    barrier = asyncio.Barrier(2)

    async def barrier_gated_check(db, check_name, **kwargs):
        await real_check(db, check_name, **kwargs)
        await barrier.wait()

    original = personas_module.check_persona_name_unique
    personas_module.check_persona_name_unique = barrier_gated_check
    try:
        results = await asyncio.gather(
            _create_persona_direct(
                admin, PersonaCreate(name=name, models=[ModelListModelEntry(model_id=model.id)])
            ),
            _create_persona_direct(
                admin, PersonaCreate(name=name, models=[ModelListModelEntry(model_id=model.id)])
            ),
            return_exceptions=True,
        )
    finally:
        personas_module.check_persona_name_unique = original

    successes = [r for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(successes) == 1, f"expected exactly one winner, got: {results}"
    assert len(failures) == 1, f"expected exactly one loser, got: {results}"
    assert isinstance(failures[0], ConflictError), (
        f"the race's loser must get ConflictError (409), not a raw "
        f"IntegrityError/500 — got {type(failures[0])}: {failures[0]}"
    )

    async with session_factory() as s:
        winner = successes[0]
        await s.execute(delete(Persona).where(Persona.id == winner.id))
        await s.commit()


@pytest.mark.asyncio
async def test_update_persona_real_concurrent_race_returns_conflict_not_missing_greenlet(
    session_factory,
):
    """Two REAL
    concurrent sessions renaming TWO DIFFERENT personas to the SAME new
    name. Before the fix, the loser's ``except IntegrityError`` block read
    ``updates.get("name", persona.name)`` — ``dict.get``'s default
    argument is evaluated EAGERLY, so it always re-reads ``persona.name``,
    even on the success path where the key IS present; here the key is
    present, so this specific eager-read is masked... except
    ``begin_nested()``'s rollback on the IntegrityError EXPIRES every
    attribute on ``persona`` regardless, and even a *present* key's
    default expression is still evaluated (Python does not short-circuit
    it), so `persona.name` is read from inside a bare ``except`` frame,
    outside SQLAlchemy's greenlet context — ``MissingGreenlet`` (HTTP
    500), not the ``ConflictError`` this backstop exists to produce. The
    fix captures ``current_name`` BEFORE the savepoint.

    Same barrier-gating approach as the create/create test above — the
    real ``check_persona_name_unique`` runs for both renames, and both
    prechecks pass (each only sees the other's ORIGINAL, distinct name)
    before either UPDATE flushes.
    """
    import backend.services.personas as personas_module
    from backend.services.personas import update_persona as _update_persona_direct

    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    stamp = uuid.uuid4().hex[:8]
    target_name = f"RaceRename-{stamp}"

    async def _make_committed_persona_local(name: str) -> Persona:
        async with session_factory() as s:
            persona = Persona(name=name)
            s.add(persona)
            await s.flush()
            await set_persona_models(s, persona.id, model.id)
            await s.commit()
            await s.refresh(persona)
            return persona

    persona_a = await _make_committed_persona_local(f"RaceOrig-A-{stamp}")
    persona_b = await _make_committed_persona_local(f"RaceOrig-B-{stamp}")

    real_check = personas_module.check_persona_name_unique
    barrier = asyncio.Barrier(2)

    async def barrier_gated_check(db, check_name, **kwargs):
        await real_check(db, check_name, **kwargs)
        await barrier.wait()

    original = personas_module.check_persona_name_unique
    personas_module.check_persona_name_unique = barrier_gated_check
    try:
        results = await asyncio.gather(
            _update_persona_direct(admin, persona_a.id, PersonaPatch(name=target_name)),
            _update_persona_direct(admin, persona_b.id, PersonaPatch(name=target_name)),
            return_exceptions=True,
        )
    finally:
        personas_module.check_persona_name_unique = original

    successes = [r for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(successes) == 1, f"expected exactly one winner, got: {results}"
    assert len(failures) == 1, f"expected exactly one loser, got: {results}"
    assert isinstance(failures[0], ConflictError), (
        f"the race's loser must get ConflictError (409), never MissingGreenlet "
        f"or any other 500 — got {type(failures[0])}: {failures[0]}"
    )

    async with session_factory() as s:
        for p in (persona_a, persona_b):
            await s.execute(delete(Persona).where(Persona.id == p.id))
        await s.commit()


@pytest.mark.asyncio
async def test_create_persona_without_a_model_raises_validation_error_422(db):
    """A persona always needs a model: an empty list is the
    shared service's ``empty_list`` refusal."""
    admin = await _make_admin_user(db)
    body = PersonaCreate(name="No Model", models=[])

    with pytest.raises(ValidationError) as excinfo:
        await create_persona(admin, body)
    assert excinfo.value.status_code == 422
    assert excinfo.value.http_detail["code"] == "empty_list"


@pytest.mark.asyncio
async def test_create_persona_repeated_model_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    entry = ModelListModelEntry(model_id=model.id)
    body = PersonaCreate(name="Same Model", models=[entry, entry])

    with pytest.raises(ValidationError) as excinfo:
        await create_persona(admin, body)
    assert excinfo.value.status_code == 422
    assert excinfo.value.http_detail["code"] == "duplicate_model"


@pytest.mark.asyncio
async def test_create_persona_persists_its_list_in_order_with_a_chain_first(db):
    from backend.db.models.providers import ModelChain, ModelChainMember
    from backend.schemas.model_settings import ModelListChainEntry

    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    other = await _make_provider_and_model(db)
    chain = ModelChain(name=f"Lead {uuid.uuid4().hex[:6]}")
    db.add(chain)
    await db.flush()
    db.add(ModelChainMember(chain_id=chain.id, model_id=other.id, position=0))
    await db.flush()
    models = [ModelListChainEntry(chain_id=chain.id), ModelListModelEntry(model_id=model.id)]

    result = await create_persona(
        admin, PersonaCreate(name=f"Chained-{uuid.uuid4().hex[:6]}", models=models)
    )
    assert result.models == models
    assert (await get_persona(result.id)).models == models
    assert next(p for p in await list_personas() if p.id == result.id).models == models


# ---------------------------------------------------------------------------
# 3. update_persona()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_persona_applies_patch_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    # Uniquely suffixed (see the create test's own comment):
    # both names below are committed and never deleted.
    original_name = f"Original-{uuid.uuid4().hex[:8]}"
    renamed_name = f"Renamed-{uuid.uuid4().hex[:8]}"
    async with session_factory() as s:
        persona = Persona(name=original_name)
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        persona_id = persona.id

    before = asyncio.all_tasks()
    result = await update_persona(admin, persona_id, PersonaPatch(name=renamed_name))
    await _drain(before)

    assert result.name == renamed_name

    async with session_factory() as s:
        assert (await s.get(Persona, persona_id)).name == renamed_name

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_UPDATED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_update_persona_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await update_persona(admin, uuid.uuid4(), PersonaPatch(name="Nope"))


@pytest.mark.asyncio
async def test_update_persona_unknown_model_raises_validation_error_422(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    with pytest.raises(ValidationError) as excinfo:
        await update_persona(
            admin, persona.id, PersonaPatch(models=[ModelListModelEntry(model_id=uuid.uuid4())])
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.http_detail["code"] == "unknown_model"


@pytest.mark.asyncio
async def test_update_persona_null_or_empty_models_rejected(db):
    """``models`` must handle null/empty the OPPOSITE way from a skill's
    override: a persona always needs a model (every skill it offers without
    an override runs on it), so an explicit ``"models": null``
    raises ValidationError (400) and ``[]`` the shared ``empty_list`` refusal
    (422), both before mutating anything."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    with pytest.raises(ValidationError) as excinfo:
        await update_persona(admin, persona.id, PersonaPatch(models=None))
    assert excinfo.value.status_code == 400
    with pytest.raises(ValidationError) as excinfo:
        await update_persona(admin, persona.id, PersonaPatch(models=[]))
    assert excinfo.value.status_code == 422
    assert excinfo.value.http_detail["code"] == "empty_list"

    assert [e.model_id for e in (await get_persona(persona.id)).models] == [model.id]


@pytest.mark.asyncio
async def test_update_persona_enabled_toggle_persists_and_null_is_rejected(db):
    """``personas.enabled`` is the persona's own flag (the
    backing group's before). ``enabled: false`` persists; an explicit
    null is a 400."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    result = await update_persona(admin, persona.id, PersonaPatch(enabled=False))
    assert result.enabled is False
    await db.refresh(persona)
    assert persona.enabled is False
    row = next(r for r in await list_personas() if r.id == persona.id)
    assert row.enabled is False

    with pytest.raises(ValidationError) as excinfo:
        await update_persona(admin, persona.id, PersonaPatch(enabled=None))
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_update_persona_replaces_the_whole_list_in_the_sent_order(db):
    """The list is written whole: reordering is a save of the new order, and
    the first entry is the persona's first choice."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    other = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    await set_persona_backups(db, persona.id, [other.id])
    assert [e.model_id for e in (await get_persona(persona.id)).models] == [model.id, other.id]

    reordered = [ModelListModelEntry(model_id=other.id), ModelListModelEntry(model_id=model.id)]
    result = await update_persona(admin, persona.id, PersonaPatch(models=reordered))
    assert result.models == reordered
    assert (await get_persona(persona.id)).models == reordered


@pytest.mark.asyncio
async def test_update_persona_blank_name_raises_validation_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    with pytest.raises(ValidationError):
        await update_persona(admin, persona.id, PersonaPatch(name="   "))


# ---------------------------------------------------------------------------
# 4. delete_persona()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_persona_removes_persona_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        persona = Persona(name=f"Doomed-{uuid.uuid4().hex[:8]}")
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        persona_id = persona.id

    before = asyncio.all_tasks()
    await delete_persona(admin, persona_id)
    await _drain(before)

    async with session_factory() as s:
        assert await s.get(Persona, persona_id) is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_DELETED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_delete_persona_cascades_persona_skills_but_not_the_skills_themselves(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, server=server)
    db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
    await db.flush()

    await delete_persona(admin, persona.id)

    assert await db.get(Persona, persona.id) is None
    # The shared skill itself is untouched — it stays in the library.
    assert await db.get(Skill, skill.id) is not None
    remaining = (
        (await db.execute(select(PersonaSkill).where(PersonaSkill.persona_id == persona.id)))
        .scalars()
        .all()
    )
    assert remaining == []


@pytest.mark.asyncio
async def test_delete_persona_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await delete_persona(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_persona_deletes_the_personal_skills_taught_on_it(db):
    """Deleting a persona deletes the personal skills taught on
    it (``skills.owner_persona_id`` ON DELETE CASCADE). A shared skill
    attached elsewhere is untouched."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    owner = await _make_owner_user(db)
    personal, private = await _make_personal_skill(db, owner=owner, model=model)
    personal_id = personal.id
    shared = await _make_skill(db, server=server)

    await delete_persona(admin, private.id)

    assert await db.get(Persona, private.id, populate_existing=True) is None
    assert await db.get(Skill, personal_id, populate_existing=True) is None
    assert await db.get(Skill, shared.id, populate_existing=True) is not None


# ---------------------------------------------------------------------------
# 5. attach_skill_to_persona() / detach_skill_from_persona()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_skill_creates_row_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        # Uniquely suffixed (see the create test's own
        # comment): this persona is committed and never deleted.
        persona_name = f"Sales Ops-{uuid.uuid4().hex[:8]}"
        skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Book a meeting")
        s.add(skill)
        persona = Persona(name=persona_name)
        s.add(persona)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        server = McpServer(
            display_name=f"Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="none",
        )
        s.add(server)
        await s.flush()
        s.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t", mutating=False))
        await s.commit()
        await s.refresh(skill)
        await s.refresh(persona)
        skill_id, persona_id = skill.id, persona.id

    before = asyncio.all_tasks()
    summary = await attach_skill_to_persona(admin, persona_id, skill_id)
    await _drain(before)

    assert summary.id == skill_id
    assert summary.display_name == "Book a meeting"
    assert summary.tool_count == 1
    assert summary.mutating is False

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaSkill).where(
                        PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id == skill_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_SKILL_ATTACHED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_attach_skill_twice_is_idempotent_no_op(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, server=server)

    first = await attach_skill_to_persona(admin, persona.id, skill.id)
    second = await attach_skill_to_persona(admin, persona.id, skill.id)

    assert first.id == second.id == skill.id
    rows = (
        (
            await db.execute(
                select(PersonaSkill).where(
                    PersonaSkill.persona_id == persona.id, PersonaSkill.skill_id == skill.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1, "re-attaching must not create a duplicate row"


@pytest.mark.asyncio
async def test_attach_skill_unknown_persona_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, server=server)

    with pytest.raises(NotFoundError):
        await attach_skill_to_persona(admin, uuid.uuid4(), skill.id)


@pytest.mark.asyncio
async def test_attach_skill_unknown_skill_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)

    with pytest.raises(ValidationError) as excinfo:
        await attach_skill_to_persona(admin, persona.id, uuid.uuid4())
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_detach_skill_removes_only_the_attachment_row(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, server=server)
    await attach_skill_to_persona(admin, persona.id, skill.id)

    await detach_skill_from_persona(admin, persona.id, skill.id)

    remaining = (
        (
            await db.execute(
                select(PersonaSkill).where(
                    PersonaSkill.persona_id == persona.id, PersonaSkill.skill_id == skill.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert remaining == []
    # The skill itself — and its declared tool — stay in the library.
    assert await db.get(Skill, skill.id) is not None


@pytest.mark.asyncio
async def test_detach_skill_not_attached_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model)
    skill = await _make_skill(db, server=server)

    with pytest.raises(NotFoundError):
        await detach_skill_from_persona(admin, persona.id, skill.id)


@pytest.mark.asyncio
async def test_detach_skill_unknown_persona_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await detach_skill_from_persona(admin, uuid.uuid4(), uuid.uuid4())


# ---------------------------------------------------------------------------
# 6. get_persona() derivations: also_in, resolved classification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_persona_also_in_shows_other_personas_sharing_a_skill(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    sales = await _make_persona(db, model=model, name="Sales Ops")
    finance = await _make_persona(db, model=model, name="Finance")
    skill = await _make_skill(db, server=server, display_name="Prep brief")

    await attach_skill_to_persona(admin, sales.id, skill.id)
    await attach_skill_to_persona(admin, finance.id, skill.id)

    sales_detail = await get_persona(sales.id)
    finance_detail = await get_persona(finance.id)

    sales_skill = next(s for s in sales_detail.skills if s.id == skill.id)
    finance_skill = next(s for s in finance_detail.skills if s.id == skill.id)
    assert sales_skill.also_in == ["Finance"]
    assert finance_skill.also_in == ["Sales Ops"]


@pytest.mark.asyncio
async def test_get_persona_resolved_classification_is_read_write_unless_every_tool_read_only(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    server = await _make_mcp_server(db)
    persona = await _make_persona(db, model=model)

    read_only_skill = await _make_skill(
        db, server=server, display_name="Read Only Skill", mutating=False
    )
    mutating_skill = await _make_skill(
        db, server=server, display_name="Mutating Skill", mutating=True
    )
    unclassified_skill = await _make_skill(
        db, server=server, display_name="Unclassified Skill", mutating=None
    )

    for s in (read_only_skill, mutating_skill, unclassified_skill):
        await attach_skill_to_persona(admin, persona.id, s.id)

    detail = await get_persona(persona.id)
    by_id = {s.id: s for s in detail.skills}
    assert by_id[read_only_skill.id].mutating is False
    assert by_id[mutating_skill.id].mutating is True
    # Fail-safe: an unclassified tool reads as read/write, same posture as
    # dispatch's own "mutating is not False" checks.
    assert by_id[unclassified_skill.id].mutating is True


# ---------------------------------------------------------------------------
# 7. attach_automation_to_persona() / detach_automation_from_persona()
#
# ---------------------------------------------------------------------------


async def _make_blueprint(db: AsyncSession, *, display_name: str = "Test Blueprint") -> Automation:
    blueprint = Automation(user_id=None, display_name=display_name)
    db.add(blueprint)
    await db.flush()
    return blueprint


@pytest.mark.asyncio
async def test_attach_automation_creates_row_and_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        # Uniquely suffixed (see the create test's own
        # comment): this persona is committed and never deleted.
        persona = Persona(
            name=f"Ops-{uuid.uuid4().hex[:8]}",
        )
        s.add(persona)
        blueprint = Automation(user_id=None, display_name="Daily Digest")
        s.add(blueprint)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.commit()
        await s.refresh(persona)
        await s.refresh(blueprint)
        persona_id, blueprint_id = persona.id, blueprint.id

    before = asyncio.all_tasks()
    summary = await attach_automation_to_persona(admin, persona_id, blueprint_id)
    await _drain(before)

    assert summary.id == blueprint_id
    assert summary.display_name == "Daily Digest"
    assert summary.instance_count == 0

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(PersonaAutomation).where(
                        PersonaAutomation.persona_id == persona_id,
                        PersonaAutomation.automation_id == blueprint_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.PERSONA_AUTOMATION_ATTACHED.value,
            )
        )
        assert audit_result.scalar_one_or_none() is not None

    detail = await get_persona(persona_id)
    assert [a.id for a in detail.automations] == [blueprint_id]

    listed = await list_personas()
    row = next(p for p in listed if p.id == persona_id)
    assert row.automation_count == 1


@pytest.mark.asyncio
async def test_attach_automation_twice_is_idempotent_no_op(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)

    first = await attach_automation_to_persona(admin, persona.id, blueprint.id)
    second = await attach_automation_to_persona(admin, persona.id, blueprint.id)

    assert first.id == second.id == blueprint.id
    rows = (
        (
            await db.execute(
                select(PersonaAutomation).where(
                    PersonaAutomation.persona_id == persona.id,
                    PersonaAutomation.automation_id == blueprint.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1, "re-attaching must not create a duplicate row"


@pytest.mark.asyncio
async def test_attach_automation_instance_count_reflects_enablers(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    model = await _make_committed_model(session_factory)
    async with session_factory() as s:
        # Uniquely suffixed (see the create test's own
        # comment): this persona is committed and never deleted.
        persona = Persona(
            name=f"Ops2-{uuid.uuid4().hex[:8]}",
        )
        s.add(persona)
        blueprint = Automation(user_id=None, display_name="Shared", published=True)
        s.add(blueprint)
        await s.flush()
        await set_persona_models(s, persona.id, model.id)
        await s.flush()
        owner = User(
            email=f"owner-{uuid.uuid4()}@test.local",
            display_name="Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(owner)
        await s.flush()
        s.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner.id))
        await s.commit()
        await s.refresh(persona)
        await s.refresh(blueprint)
        persona_id, blueprint_id = persona.id, blueprint.id

    await attach_automation_to_persona(admin, persona_id, blueprint_id)
    detail = await get_persona(persona_id)
    assert detail.automations[0].instance_count == 1
    assert detail.automations[0].published is True


@pytest.mark.asyncio
async def test_attach_automation_unknown_persona_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    with pytest.raises(NotFoundError):
        await attach_automation_to_persona(admin, uuid.uuid4(), blueprint.id)


@pytest.mark.asyncio
async def test_attach_automation_unknown_blueprint_raises_validation_error_400(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    with pytest.raises(ValidationError):
        await attach_automation_to_persona(admin, persona.id, uuid.uuid4())


@pytest.mark.asyncio
async def test_attach_automation_private_blueprint_raises_validation_error_400(db):
    """An employee's PRIVATE automation
    (``user_id IS NOT NULL``) must be refused exactly like an unknown id —
    every other admin route in this domain (``_load_admin_blueprint``)
    already enforces this; this closes the one route that didn't."""
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    employee = await _make_admin_user(db)  # any real user id works as an owner
    private_automation = Automation(user_id=employee.id, display_name="My private salary reminder")
    db.add(private_automation)
    await db.flush()

    with pytest.raises(ValidationError):
        await attach_automation_to_persona(admin, persona.id, private_automation.id)

    rows = (
        (
            await db.execute(
                select(PersonaAutomation).where(
                    PersonaAutomation.persona_id == persona.id,
                    PersonaAutomation.automation_id == private_automation.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows == [], "a refused attach must not create a persona_automations row"

    # The private automation's name must never surface through get_persona.
    detail = await get_persona(persona.id)
    assert detail.automations == []


@pytest.mark.asyncio
async def test_detach_automation_removes_only_the_attachment_row(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)
    await attach_automation_to_persona(admin, persona.id, blueprint.id)

    await detach_automation_from_persona(admin, persona.id, blueprint.id)

    rows = (
        (
            await db.execute(
                select(PersonaAutomation).where(
                    PersonaAutomation.persona_id == persona.id,
                    PersonaAutomation.automation_id == blueprint.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert rows == []
    # The blueprint itself is untouched.
    still_there = await db.get(Automation, blueprint.id)
    assert still_there is not None


@pytest.mark.asyncio
async def test_detach_automation_not_attached_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    model = await _make_provider_and_model(db)
    persona = await _make_persona(db, model=model)
    blueprint = await _make_blueprint(db)
    with pytest.raises(NotFoundError):
        await detach_automation_from_persona(admin, persona.id, blueprint.id)


@pytest.mark.asyncio
async def test_detach_automation_unknown_persona_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await detach_automation_from_persona(admin, uuid.uuid4(), uuid.uuid4())
