"""Integration tests for GET /api/personas/{id}/history — the persona track record: the caller's
own recent
conversations that selected this persona (``conversation_personas``)
and recent runs of the caller's own instances of blueprints attached to it
(``persona_automations``).

Harness mirrors ``test_employee_personas.py`` (RBAC/persona helpers) and
``test_automation_run_history_api.py`` (automation/run/delivery helpers)
verbatim — both already establish the exact fixture shapes this endpoint's
two lists are built from.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._conversations_persistence import create_conversation
from backend.tests.fixtures.persona_access import connect, set_persona_models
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


# --- persona/RBAC helpers (mirrors test_employee_personas.py) --------------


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


async def _make_persona(
    db: AsyncSession, model_id: uuid.UUID, *, name: str = "Persona", enabled: bool = True
) -> Persona:
    persona = Persona(name=name, enabled=enabled)
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model_id)
    return persona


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


def _authed_app(user: User):
    app = create_app()

    async def override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override
    return app


# --- automation/run helpers (mirrors test_automation_run_history_api.py) ---


async def _make_automation_with_instance(
    db: AsyncSession,
    owner: User,
    *,
    blueprint_owner: User | None = None,
    persona_id: uuid.UUID | None = None,
    display_name: str = "Daily Digest",
) -> tuple[Automation, AutomationInstance]:
    automation_owner = blueprint_owner if blueprint_owner is not None else owner
    # persona_id: the employee's OWN automation's persona; left
    # None the conftest hook gives an owned row the owner's first persona.
    automation = Automation(
        user_id=automation_owner.id, display_name=display_name, persona_id=persona_id
    )
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=owner.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
    )
    db.add(instance)
    await db.flush()
    return automation, instance


async def _attach_automation_to_persona(
    db: AsyncSession, persona_id: uuid.UUID, automation_id: uuid.UUID
) -> None:
    db.add(PersonaAutomation(persona_id=persona_id, automation_id=automation_id))
    await db.flush()


async def _make_run(
    db: AsyncSession,
    instance: AutomationInstance,
    *,
    status: str = AutomationRunStatus.SUCCESS,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> AutomationRun:
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=status,
        started_at=started_at or datetime.now(UTC),
        finished_at=finished_at,
    )
    db.add(run)
    await db.flush()
    return run


async def _make_delivery_step(db: AsyncSession, automation: Automation) -> AutomationStep:
    block = AutomationBlock(
        kind="delivery",
        subtype="chat",
        display_name="Chat Delivery",
        config={},
        parameter_schema={},
    )
    db.add(block)
    await db.flush()
    step = AutomationStep(
        automation_id=automation.id, block_id=block.id, role=StepRole.DELIVERY, position=0
    )
    db.add(step)
    await db.flush()
    return step


async def _add_delivery_conversation(
    db: AsyncSession, user: User, run: AutomationRun, step: AutomationStep
) -> uuid.UUID:
    conversation = await create_conversation(db, user.id, title="delivery")
    db.add(AutomationRunDelivery(run_id=run.id, step_id=step.id, conversation_id=conversation.id))
    await db.flush()
    return conversation.id


# ---------------------------------------------------------------------------
# 404s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_unknown_persona_404(db):
    user = await _make_role_user(db)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{uuid.uuid4()}/history")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_history_unconnected_persona_404_indistinguishable_from_unknown(db):
    """A persona that exists but that the caller is not connected to 404s exactly like an unknown id
    — never a 403 (spec: "persona
    the caller can't see -> 404 like the other persona routes")."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    # Deliberately not connected.
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        known_resp = await client.get(f"/api/personas/{persona.id}/history")
        unknown_resp = await client.get(f"/api/personas/{uuid.uuid4()}/history")
    assert known_resp.status_code == 404
    assert unknown_resp.status_code == 404
    assert known_resp.json() == unknown_resp.json()


@pytest.mark.asyncio
async def test_history_requires_authentication(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    await db.commit()

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Empty state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_empty_when_no_runs(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    assert resp.json() == {"runs": []}


# ---------------------------------------------------------------------------
# Runs list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_runs_newest_first_and_bounded_by_limit(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)

    automation, instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, automation.id)
    now = datetime.now(UTC)
    r1 = await _make_run(db, instance, started_at=now - timedelta(minutes=30))
    r2 = await _make_run(db, instance, started_at=now - timedelta(minutes=20))
    r3 = await _make_run(db, instance, started_at=now - timedelta(minutes=10))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history", params={"limit": 2})
    assert resp.status_code == 200
    body = resp.json()
    ids = [r["id"] for r in body["runs"]]
    assert ids == [str(r3.id), str(r2.id)]
    assert str(r1.id) not in ids
    assert body["runs"][0]["automation_id"] == str(automation.id)
    assert body["runs"][0]["display_name"] == "Daily Digest"


@pytest.mark.asyncio
async def test_history_run_conversation_id_from_most_recent_delivery(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)

    automation, instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, automation.id)
    step = await _make_delivery_step(db, automation)
    run = await _make_run(db, instance, status=AutomationRunStatus.ERROR)
    conversation_id = await _add_delivery_conversation(db, user, run, step)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    row = resp.json()["runs"][0]
    assert row["status"] == "error"
    assert row["conversation_id"] == str(conversation_id)


@pytest.mark.asyncio
async def test_history_run_with_no_delivery_has_null_conversation_id(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)

    automation, instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, automation.id)
    await _make_run(db, instance)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    assert resp.json()["runs"][0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_history_automation_not_attached_to_persona_is_excluded(db):
    """A run of an automation the caller enabled but that is attached to a
    DIFFERENT persona (not this one) must not appear — proves the
    ``AutomationInstance.blueprint_id.in_(blueprint_ids)`` filter itself is
    doing the excluding, not merely an empty ``blueprint_ids`` short-circuit
    (the original version of this test attached the
    decoy automation to NO persona at all, so ``blueprint_ids`` for the
    persona under test was empty and the ``if blueprint_ids:`` guard never
    even reached the instance/run query — vacuously green regardless of
    whether the ``.in_()`` filter worked at all)."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    other_persona = await _make_persona(db, model.id, name="Other")
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    await connect(db, user.id, other_persona.id)

    # An automation actually attached to THIS persona — non-empty
    # blueprint_ids, so the instance/run query actually runs at all.
    own_automation, own_instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, own_automation.id)
    own_run = await _make_run(db, own_instance)

    # A DECOY automation, enabled by the SAME user, attached to a
    # DIFFERENT persona only.
    decoy_automation, decoy_instance = await _make_automation_with_instance(
        db, user, persona_id=other_persona.id
    )
    await _attach_automation_to_persona(db, other_persona.id, decoy_automation.id)
    decoy_run = await _make_run(db, decoy_instance)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    ids = [r["id"] for r in resp.json()["runs"]]
    assert ids == [str(own_run.id)]
    assert str(decoy_run.id) not in ids


@pytest.mark.asyncio
async def test_history_includes_the_callers_own_automation_runs(db):
    """The caller's OWN automation belongs to one persona
    (``automations.persona_id``) and is never in ``persona_automations`` - its
    runs and delivery thread must still be on that persona's history, and not
    on another persona's."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    other_persona = await _make_persona(db, model.id, name="Other")
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    await connect(db, user.id, other_persona.id)
    own, own_instance = await _make_automation_with_instance(
        db, user, persona_id=persona.id, display_name="Mine"
    )
    run = await _make_run(db, own_instance)
    step = await _make_delivery_step(db, own)
    conversation_id = await _add_delivery_conversation(db, user, run, step)
    elsewhere, elsewhere_instance = await _make_automation_with_instance(
        db, user, persona_id=other_persona.id, display_name="Elsewhere"
    )
    await _make_run(db, elsewhere_instance)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    runs = resp.json()["runs"]
    assert [r["id"] for r in runs] == [str(run.id)]
    assert runs[0]["automation_id"] == str(own.id)
    assert runs[0]["conversation_id"] == str(conversation_id)


@pytest.mark.asyncio
async def test_history_every_automation_gets_its_rows_beside_a_busy_one(db):
    """With 4 automations on a persona, one running every minute,
    the newest runs overall all belong to the busy one - and every other
    automation still gets its rows. The limit is per automation, not total."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    now = datetime.now(UTC)
    busy, busy_instance = await _make_automation_with_instance(
        db, user, persona_id=persona.id, display_name="Busy"
    )
    busy_runs = [
        await _make_run(db, busy_instance, started_at=now - timedelta(minutes=i)) for i in range(30)
    ]
    quiet = []
    for n in range(3):
        automation, instance = await _make_automation_with_instance(
            db, user, persona_id=persona.id, display_name=f"Quiet {n}"
        )
        runs = [
            await _make_run(db, instance, started_at=now - timedelta(days=2 + n, hours=h))
            for h in range(5)
        ]
        quiet.append((automation, runs))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    runs = resp.json()["runs"]
    by_automation: dict[str, list[str]] = {}
    for r in runs:
        by_automation.setdefault(r["automation_id"], []).append(r["id"])
    # 3 rows each, newest first, for all four automations.
    assert by_automation[str(busy.id)] == [str(r.id) for r in busy_runs[:3]]
    for automation, qruns in quiet:
        assert by_automation[str(automation.id)] == [str(r.id) for r in qruns[:3]]
    assert len(runs) == 12


@pytest.mark.asyncio
async def test_history_a_single_thread_delivered_by_many_runs_is_one_row(db):
    """A "single"-mode thread that many runs delivered into is ONE
    row (labelled by its latest run), so it leaves room for other threads."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    automation, instance = await _make_automation_with_instance(db, user, persona_id=persona.id)
    step = await _make_delivery_step(db, automation)
    now = datetime.now(UTC)
    shared = await create_conversation(db, user.id, title="shared")
    newest = None
    for i in range(6):
        run = await _make_run(db, instance, started_at=now - timedelta(hours=i))
        db.add(AutomationRunDelivery(run_id=run.id, step_id=step.id, conversation_id=shared.id))
        newest = newest or run
    older = await _make_run(db, instance, started_at=now - timedelta(days=1))
    other = await _add_delivery_conversation(db, user, older, step)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    runs = resp.json()["runs"]
    assert [(r["id"], r["conversation_id"]) for r in runs] == [
        (str(newest.id), str(shared.id)),
        (str(older.id), str(other)),
    ]


@pytest.mark.asyncio
async def test_history_another_users_run_never_returned(db):
    """Ownership boundary — mutation-provable: a DIFFERENT user's own
    instance/run of a blueprint attached to the SAME persona must never
    appear in the caller's own history, even though the blueprint (and its
    persona attachment) are shared."""
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    other_user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    await connect(db, other_user.id, persona.id)

    # A single shared blueprint, authored by `user`, attached to the
    # persona; BOTH users enable their OWN instance of the SAME blueprint
    # (not two separate automations — the point of this test is that one
    # attached blueprint can have more than one enabler's instance).
    automation, own_instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, automation.id)
    others_instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=other_user.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
    )
    db.add(others_instance)
    await db.flush()
    own_run = await _make_run(db, own_instance)
    others_run = await _make_run(db, others_instance)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    ids = [r["id"] for r in resp.json()["runs"]]
    assert ids == [str(own_run.id)]
    assert str(others_run.id) not in ids


# ---------------------------------------------------------------------------
# limit validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_limit_default_is_3_per_automation(db):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)

    automation, instance = await _make_automation_with_instance(db, user)
    await _attach_automation_to_persona(db, persona.id, automation.id)
    now = datetime.now(UTC)
    for i in range(12):
        await _make_run(db, instance, started_at=now - timedelta(minutes=i))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    assert resp.status_code == 200
    assert len(resp.json()["runs"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, 51])
async def test_history_limit_out_of_range_is_422(db, bad_limit):
    model = await _make_model(db)
    persona = await _make_persona(db, model.id)
    user = await _make_role_user(db)
    await connect(db, user.id, persona.id)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history", params={"limit": bad_limit})
    assert resp.status_code == 422
