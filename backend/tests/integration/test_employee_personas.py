"""Integration tests for GET /api/personas (extended for the
``automations`` field).

Covers: access filtering (connected + enabled persona; a
persona's own ``enabled`` flag), the reachable skill count
(what the persona OFFERS, ``persona_skills``), and the caller's own private
persona (``private: true``). Skill groups are gone:
this file's ``_make_group`` records a model/enabled pair that
``_make_persona`` builds its persona from, and ``_make_skill(group_id)``
records a skill against that persona without offering it — the offer is
made by ``_grant_group``, mirroring the legacy group grant. Also: the ``automations``
field backing the Workforce sidebar's "Running" sub-list — the caller's own
automation instances attached to a persona via ``persona_automations``,
ownership-scoped.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import connect, offer_skill, set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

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


async def _make_model(db: AsyncSession) -> LlmModel:
    uid = uuid.uuid4()
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uid}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=f"model-{uid}", display_name="M")
    db.add(model)
    await db.flush()
    return model


class _Group:
    """The legacy skill group's stand-in: the model and enabled
    flag its persona is built with."""

    def __init__(self, model_id: uuid.UUID, enabled: bool) -> None:
        self.id = uuid.uuid4()
        self.model_id = model_id
        self.enabled = enabled


_GROUPS: dict[uuid.UUID, _Group] = {}
_PERSONA_OF_GROUP: dict[uuid.UUID, uuid.UUID] = {}
_GROUP_OF_SKILL: dict[uuid.UUID, uuid.UUID] = {}


async def _make_group(db: AsyncSession, model_id: uuid.UUID, *, enabled: bool = True) -> _Group:
    group = _Group(model_id, enabled)
    _GROUPS[group.id] = group
    return group


async def _make_persona(db: AsyncSession, group_id: uuid.UUID, *, name: str = "Persona") -> Persona:
    group = _GROUPS[group_id]
    persona = Persona(name=name, enabled=group.enabled)
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, group.model_id)
    _PERSONA_OF_GROUP[group_id] = persona.id
    return persona


async def _make_skill(
    db: AsyncSession,
    group_id: uuid.UUID,
    server_id: uuid.UUID,
    *,
    enabled: bool = True,
) -> Skill:
    uid = uuid.uuid4()
    skill = Skill(name=f"skill-{uid}", display_name="Skill", enabled=enabled)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="do_thing"))
    await db.flush()
    _GROUP_OF_SKILL[skill.id] = group_id
    return skill


async def _make_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}", base_url="https://mcp.example.com"
    )
    db.add(server)
    await db.flush()
    return server


async def _make_role_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant_group(db: AsyncSession, user_id: uuid.UUID, group_id: uuid.UUID) -> None:
    """The equivalent of a legacy group GRANT: the
    group's persona offers every skill recorded against the group so far
    and *user_id* is connected to it."""
    persona_id = _PERSONA_OF_GROUP[group_id]
    for sid, gid in _GROUP_OF_SKILL.items():
        if gid == group_id:
            await offer_skill(db, persona_id, sid)
    await connect(db, user_id, persona_id)


def _authed_app(user: User):
    app = create_app()

    async def override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override
    return app


@pytest.mark.asyncio
async def test_personas_authenticated_returns_only_accessible(db):
    """A persona the user is not connected to is absent; one they ARE
    connected to is present with the right fields."""
    model = await _make_model(db)
    accessible_group = await _make_group(db, model.id)
    inaccessible_group = await _make_group(db, model.id)
    accessible_persona = await _make_persona(db, accessible_group.id, name="Sales Ops")
    await _make_persona(db, inaccessible_group.id, name="Finance")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, accessible_group.id)

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    item = body[0]
    assert set(item.keys()) == {
        "id",
        "name",
        "description",
        "icon_url",
        "skill_count",
        "automations",
        "servers",  # the persona's attached tools, by server
        "attaches_environment",  # accepts sandbox-only files
        "attaches_file_tools",  # an environment or a service does
        "sandbox_file_max_bytes",
    }
    assert item["id"] == str(accessible_persona.id)
    assert item["name"] == "Sales Ops"
    assert item["automations"] == [], (
        "no persona_automations attachment exists "
        "for this persona, so the Running sub-list is empty, not absent/null"
    )


@pytest.mark.asyncio
async def test_personas_authenticated_no_grants_returns_empty(db):
    """A user with no persona connections sees no personas — not a 500."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    await _make_persona(db, group.id)
    user = await _make_role_user(db)
    # Deliberately no _grant_group call.

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_personas_authenticated_disabled_persona_not_listed(db):
    """A disabled persona (``personas.enabled`` false) is never
    listed (the enabled filter)."""
    model = await _make_model(db)
    group = await _make_group(db, model.id, enabled=False)
    await _make_persona(db, group.id)
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_personas_requires_authentication():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_personas_skill_count_follows_persona_skills_not_group_ownership(db):
    """``persona_skills`` governs — a skill
    offered by A and also attached to B counts for B, and a skill made for
    B but never attached to it does not count for B."""
    model = await _make_model(db)
    group_a = await _make_group(db, model.id)
    group_b = await _make_group(db, model.id)
    server = await _make_server(db)

    persona_a = await _make_persona(db, group_a.id, name="Sales Ops")
    persona_b = await _make_persona(db, group_b.id, name="Finance")

    skill_a = await _make_skill(db, group_a.id, server.id)
    db.add(PersonaSkill(persona_id=persona_b.id, skill_id=skill_a.id))
    await db.flush()

    user = await _make_role_user(db)
    await _grant_group(db, user.id, group_a.id)  # offers skill_a on A too
    await _grant_group(db, user.id, group_b.id)
    # Made for B after the connection, never attached to B.
    await _make_skill(db, group_b.id, server.id)

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id[str(persona_a.id)]["skill_count"] == 1
    assert by_id[str(persona_b.id)]["skill_count"] == 1, (
        "persona_b offers skill_a (attached) and not its own unattached group skill"
    )


@pytest.mark.asyncio
async def test_personas_skill_count_excludes_disabled_skills(db):
    """skill_count must count only ENABLED
    offered skills — dispatch and listing (``get_accessible_skills``)
    #both exclude a disabled skill, so the count must match."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    server = await _make_server(db)
    persona = await _make_persona(db, group.id, name="Sales Ops")

    await _make_skill(db, group.id, server.id, enabled=True)
    await _make_skill(db, group.id, server.id, enabled=False)

    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id[str(persona.id)]["skill_count"] == 1


@pytest.mark.asyncio
async def test_persona_card_counts_the_callers_personal_skills_but_never_anothers(db):
    """A personal skill is listed under (and counted on) the
    persona it was taught on — for its owner only. A colleague connected to
    the same persona sees the shared count; ``private`` is always false."""
    model = await _make_model(db)
    server = await _make_server(db)
    caller = await _make_role_user(db)
    other = await _make_role_user(db)
    home = Persona(name=f"Home {uuid.uuid4().hex[:6]}")
    db.add(home)
    await db.flush()
    await set_persona_models(db, home.id, model.id)
    shared_skill = Skill(name=f"shared-{uuid.uuid4()}", display_name="Shared")
    mine = Skill(
        name=f"p-skill-{uuid.uuid4()}",
        display_name="Mine",
        owner_user_id=caller.id,
        owner_persona_id=home.id,
    )
    db.add_all([shared_skill, mine])
    await db.flush()
    db.add(SkillTool(skill_id=mine.id, mcp_server_id=server.id, mcp_tool="do_thing"))
    await offer_skill(db, home.id, shared_skill.id)
    await connect(db, caller.id, home.id)
    await connect(db, other.id, home.id)

    async def _counts(user):
        app = _authed_app(user)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/personas")
        assert response.status_code == 200
        return [(item["id"], item["skill_count"]) for item in response.json()]

    assert await _counts(caller) == [(str(home.id), 2)]
    assert await _counts(other) == [(str(home.id), 1)]

    # Dormant once disconnected: the card is gone and nothing is counted.
    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == caller.id, UserPersona.persona_id == home.id
        )
    )
    await db.flush()
    assert await _counts(caller) == []


# ===========================================================================
# `automations` — the Running sub-list
# ===========================================================================


async def _make_running_instance(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    display_name: str = "Daily Digest",
    enabled: bool = True,
    status: str = AutomationStatus.ACTIVE,
    next_run_at: datetime | None = None,
    # The caller's Running list must resolve from the
    # INSTANCE side, covering an ADMIN blueprint (automations.user_id IS
    # NULL — the only shape the future admin-authoring surface actually
    # attaches personas to) as well as a private one (today's pre-existing
    # shape). `admin_blueprint=True` mints the blueprint with `user_id=None`
    # — the caller's own `instance.user_id` is unaffected either way, since
    # ownership of "is this running for me" always lives on the instance.
    admin_blueprint: bool = False,
    published: bool = False,
    persona_id: uuid.UUID | None = None,
) -> tuple[Automation, AutomationInstance]:
    """A minimal blueprint (private, unless *admin_blueprint*) + the given
    user's own instance of it, with one TRIGGER step whose instance-step
    ``next_run_at`` is *next_run_at* — everything ``EmployeePersonaAutomation``
    needs, nothing ``automation_out``'s full graph shape would also require."""
    automation = Automation(
        user_id=None if admin_blueprint else user_id,
        display_name=display_name,
        published=published if admin_blueprint else False,
        persona_id=persona_id,
    )
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user_id,
        enabled=enabled,
        status=status,
    )
    db.add(instance)
    await db.flush()

    trigger_block = AutomationBlock(
        kind="trigger",
        subtype="scheduled",
        display_name="Scheduled",
        config={},
        parameter_schema={},
    )
    db.add(trigger_block)
    await db.flush()
    trigger_step = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=0,
    )
    db.add(trigger_step)
    await db.flush()
    db.add(
        AutomationInstanceStep(
            instance_id=instance.id,
            step_id=trigger_step.id,
            next_run_at=next_run_at,
        )
    )
    await db.flush()
    return automation, instance


@pytest.mark.asyncio
async def test_personas_automations_lists_callers_own_running_instance(db):
    """A persona attached (via persona_automations) to a blueprint the
    CALLER owns and has enabled surfaces exactly that instance — id,
    display_name, next_run_at, enabled, status."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    next_run = datetime.now(UTC) + timedelta(hours=1)
    # An own automation belongs to its persona (no
    # persona_automations row).
    automation, instance = await _make_running_instance(
        db, user.id, display_name="Daily Digest", next_run_at=next_run, persona_id=persona.id
    )

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    automations = by_id[str(persona.id)]["automations"]
    assert len(automations) == 1
    entry = automations[0]
    assert entry["id"] == str(instance.id)
    # The attached automation's own blueprint
    # id, distinct from `id` (the caller's instance id) whenever the two
    # differ; here the automation is a caller-owned "private blueprint" so
    # blueprint_id == automation.id by construction, but the FIELD must be
    # the automation's id specifically, never accidentally the instance's.
    assert entry["blueprint_id"] == str(automation.id)
    assert entry["display_name"] == "Daily Digest"
    assert entry["enabled"] is True
    assert entry["status"] == "active"
    assert entry["next_run_at"] is not None
    assert datetime.fromisoformat(entry["next_run_at"]) == next_run


@pytest.mark.asyncio
async def test_personas_automations_paused_instance_has_null_next_run_at(db):
    """A disabled instance's trigger step carries no scheduler cursor
    (mirrors the real disable write path, backend/services/automations.py)
    — ``next_run_at`` is null, ``enabled`` is false, ``status`` reflects the
    lifecycle state the frontend renders as "paused"."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    automation, instance = await _make_running_instance(
        db,
        user.id,
        display_name="Pipeline Sync",
        enabled=False,
        status=AutomationStatus.DISABLED,
        next_run_at=None,
        persona_id=persona.id,
    )

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    entry = by_id[str(persona.id)]["automations"][0]
    assert entry["enabled"] is False
    assert entry["status"] == "disabled"
    assert entry["next_run_at"] is None


@pytest.mark.asyncio
async def test_personas_automations_excludes_another_users_automation(db):
    """Mutation-provable ownership boundary: a blueprint attached to a
    persona the caller CAN see, but owned (and instanced) by ANOTHER user,
    must never appear in the caller's own Running list — even though the
    persona itself is reachable and the attachment row exists."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    caller = await _make_role_user(db)
    other_user = await _make_role_user(db)
    await _grant_group(db, caller.id, group.id)

    other_automation, _other_instance = await _make_running_instance(
        db, other_user.id, display_name="Someone Else's Automation"
    )
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=other_automation.id))
    await db.flush()

    app = _authed_app(caller)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id[str(persona.id)]["automations"] == [], (
        "another user's automation instance must never leak into the caller's "
        "own Running list, even though the persona_automations attachment exists"
    )


@pytest.mark.asyncio
async def test_personas_automations_empty_when_no_attachment(db):
    """No persona_automations row at all — the field is an empty list, not
    an error or a missing key (matches production reality: nothing writes
    this table yet outside admin authoring)."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)
    # The caller owns an automation, but on a persona they cannot reach —
    # it is on no card of theirs (dormant).
    elsewhere = await _make_persona(db, (await _make_group(db, model.id)).id, name="Elsewhere")
    await _make_running_instance(db, user.id, persona_id=elsewhere.id)

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id[str(persona.id)]["automations"] == []


# ===========================================================================
# Running must resolve from the INSTANCE, not the
# author-scoped blueprint list (an admin/shared blueprint the caller merely
# ENABLED has no `automations` row of the caller's own).
# ===========================================================================


@pytest.mark.asyncio
async def test_personas_automations_admin_blueprint_published_shows_callers_instance(db):
    """The caller's own instance of a PUBLISHED admin blueprint
    (automations.user_id IS NULL) surfaces in Running — the shape the
    admin-authoring surface actually attaches personas to."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    next_run = datetime.now(UTC) + timedelta(hours=1)
    automation, instance = await _make_running_instance(
        db,
        user.id,
        display_name="Company Daily Digest",
        admin_blueprint=True,
        published=True,
        next_run_at=next_run,
    )
    assert automation.user_id is None, "sanity: this must be a real admin (unowned) blueprint"
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=automation.id))
    await db.flush()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    automations = by_id[str(persona.id)]["automations"]
    assert len(automations) == 1, (
        "the caller's own instance of a shared admin blueprint must appear in Running "
        "(the author-scoped list this used to read from never "
        "returns a blueprint the caller doesn't own, even though they enabled it)"
    )
    assert automations[0]["id"] == str(instance.id)
    # blueprint_id must be the SHARED
    # blueprint's own id (automation.id), never the caller's instance id,
    # so a click-through can address the instance-scoped
    # /blueprints/{blueprint_id}/instance* surface (keyed by blueprint_id,
    # not instance id) without a second round trip.
    assert automations[0]["blueprint_id"] == str(automation.id)
    assert automations[0]["blueprint_id"] != automations[0]["id"]
    assert automations[0]["display_name"] == "Company Daily Digest"
    assert automations[0]["next_run_at"] is not None


@pytest.mark.asyncio
async def test_personas_automations_admin_blueprint_unpublished_still_shows_callers_instance(db):
    """The UNPUBLISHED-blueprint case: an admin blueprint's
    still-running instance must not disappear from Running just because
    the blueprint itself is no longer listed on GET /api/automations/blueprints
    — publication gates NEW enablement, not an existing instance's
    visibility to its own owner."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group.id)

    automation, instance = await _make_running_instance(
        db,
        user.id,
        display_name="Company Daily Digest",
        admin_blueprint=True,
        published=False,
    )
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=automation.id))
    await db.flush()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    automations = by_id[str(persona.id)]["automations"]
    assert len(automations) == 1
    assert automations[0]["id"] == str(instance.id)


@pytest.mark.asyncio
async def test_personas_automations_excludes_another_users_instance_of_the_same_admin_blueprint(db):
    """Mutation-provable ownership boundary, the exact regression shape:
    TWO users each enable the SAME shared admin blueprint (two DIFFERENT
    `automation_instances` rows, one `automations` row). The persona is
    attached to the BLUEPRINT (shared by construction), so the caller's own
    Running list must show only THEIR OWN instance — never the other
    enabler's — even though both instances point at the identical
    blueprint_id the attachment names."""
    model = await _make_model(db)
    group = await _make_group(db, model.id)
    persona = await _make_persona(db, group.id, name="Sales Ops")
    caller = await _make_role_user(db)
    other_user = await _make_role_user(db)
    await _grant_group(db, caller.id, group.id)

    automation, caller_instance = await _make_running_instance(
        db, caller.id, display_name="Company Daily Digest", admin_blueprint=True, published=True
    )
    # A second, independent instance of the SAME blueprint, owned by someone else.
    other_instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=other_user.id,
        enabled=True,
        status=AutomationStatus.ACTIVE,
    )
    db.add(other_instance)
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=automation.id))
    await db.flush()

    app = _authed_app(caller)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    automations = by_id[str(persona.id)]["automations"]
    assert len(automations) == 1
    assert automations[0]["id"] == str(caller_instance.id), (
        "the caller's OWN instance of the shared blueprint, never the other user's"
    )


# ===========================================================================
# Per-persona attachment grouping must not leak
# ===========================================================================


@pytest.mark.asyncio
async def test_personas_automations_per_persona_grouping_is_not_shared(db):
    """Two granted personas, each attached to a DIFFERENT blueprint the
    caller owns an instance of: each persona's `automations` must hold
    EXACTLY its own attachment, never the other's. A mapping that hands
    every persona every attached blueprint
    would pass a single-persona or zero-attachment test but fails here."""
    model = await _make_model(db)
    group_a = await _make_group(db, model.id)
    group_b = await _make_group(db, model.id)
    persona_a = await _make_persona(db, group_a.id, name="Sales Ops")
    persona_b = await _make_persona(db, group_b.id, name="Finance")
    user = await _make_role_user(db)
    await _grant_group(db, user.id, group_a.id)
    await _grant_group(db, user.id, group_b.id)

    _automation_a, instance_a = await _make_running_instance(
        db, user.id, display_name="Digest A", persona_id=persona_a.id
    )
    _automation_b, instance_b = await _make_running_instance(
        db, user.id, display_name="Digest B", persona_id=persona_b.id
    )

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/personas")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    a_ids = {a["id"] for a in by_id[str(persona_a.id)]["automations"]}
    b_ids = {a["id"] for a in by_id[str(persona_b.id)]["automations"]}
    assert a_ids == {str(instance_a.id)}
    assert b_ids == {str(instance_b.id)}
