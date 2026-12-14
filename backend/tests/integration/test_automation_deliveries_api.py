"""Integration tests for GET /api/automations/deliveries.

Feeds the chat's delivery-thread strip — one entry per
``automation_run_deliveries`` row the caller's OWN automations produced,
newest first, with the first attached persona (if any) and the message
count THAT run posted to THAT conversation.

The harness mirrors ``test_automation_conversations.py`` (session-scoped
migrated schema + per-test rolled-back transactional session, an
``_authed_app`` overriding only ``get_current_user`` — the global conftest
override handles ``get_db``/the service seam via the published session).
"""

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
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.tests.fixtures.persona_access import set_persona_models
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


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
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


async def _make_delivery(
    db: AsyncSession,
    user: User,
    *,
    display_name: str = "Daily Digest",
    started_at: datetime | None = None,
    message_count_in_conversation: int = 0,
    conversation=None,
    admin_blueprint: bool = False,
) -> tuple[Automation, AutomationRunDelivery, AutomationRun]:
    """A minimal blueprint -> instance -> run -> delivery chain for *user*,
    with a real delivery conversation carrying *message_count_in_conversation*
    messages tagged with the delivering run's id."""
    # An owned automation belongs to a persona (the module's
    # marker defaults one); an ADMIN blueprint the user merely enabled does
    # not, and is the shape the persona_automations lookup is about.
    automation = (
        Automation(user_id=None, published=True, display_name=display_name)
        if admin_blueprint
        else Automation(user_id=user.id, display_name=display_name)
    )
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
    )
    db.add(instance)
    await db.flush()
    delivery_block = AutomationBlock(
        kind="delivery",
        subtype="chat",
        display_name="Chat Delivery",
        config={},
        parameter_schema={},
    )
    db.add(delivery_block)
    await db.flush()
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=0,
    )
    db.add(delivery_step)
    await db.flush()

    if conversation is None:
        conversation = await create_conversation(db, user.id, title=display_name)

    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
        started_at=started_at or datetime.now(UTC),
    )
    db.add(run)
    await db.flush()

    for i in range(message_count_in_conversation):
        await persist_user_message(
            db, conversation, f"prompt {i}", automation_run_id=run.id
        ) if i % 2 == 0 else await persist_assistant_message(
            db, conversation, f"result {i}", automation_run_id=run.id
        )

    delivery = AutomationRunDelivery(
        run_id=run.id, step_id=delivery_step.id, conversation_id=conversation.id
    )
    db.add(delivery)
    await db.flush()
    return automation, delivery, run


async def _make_instance_with_delivery_step(
    db: AsyncSession, user: User, *, display_name: str = "Daily Digest"
) -> tuple[Automation, AutomationInstance, AutomationStep]:
    """Blueprint + instance + one delivery step, with NO run/delivery yet —
    shared setup for `_add_delivery` below, for tests that need MULTIPLE
    deliveries against the SAME instance. `_make_delivery`
    above always mints a fresh blueprint+instance+step per call, so it can't
    produce this shape on its own."""
    automation = Automation(user_id=user.id, display_name=display_name)
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
    )
    db.add(instance)
    await db.flush()
    delivery_block = AutomationBlock(
        kind="delivery",
        subtype="chat",
        display_name="Chat Delivery",
        config={},
        parameter_schema={},
    )
    db.add(delivery_block)
    await db.flush()
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=0,
    )
    db.add(delivery_step)
    await db.flush()
    return automation, instance, delivery_step


async def _add_delivery(
    db: AsyncSession,
    user: User,
    instance: AutomationInstance,
    step: AutomationStep,
    *,
    started_at: datetime,
) -> AutomationRunDelivery:
    """One more run + delivery against an ALREADY-EXISTING instance/step —
    each call is a distinct run at *started_at*, delivering to its own
    fresh conversation."""
    conversation = await create_conversation(db, user.id, title="delivery")
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
        started_at=started_at,
    )
    db.add(run)
    await db.flush()
    delivery = AutomationRunDelivery(
        run_id=run.id, step_id=step.id, conversation_id=conversation.id
    )
    db.add(delivery)
    await db.flush()
    return delivery


@pytest.mark.asyncio
async def test_deliveries_interleaves_newest_first_across_multiple_instances_and_bounds_by_limit(
    db,
):
    """The LATERAL query's outer merge must interleave
    deliveries from DIFFERENT instances by actual timestamp (grouped-by-
    instance or all-of-A-then-all-of-B would both be wrong), and its outer
    LIMIT must bound the TOTAL across instances, not per instance. No
    existing test exercises more than one delivery per instance, so this
    is the first to prove the merge itself."""
    user = await _make_role_user(db)
    _auto_a, instance_a, step_a = await _make_instance_with_delivery_step(
        db, user, display_name="Instance A"
    )
    _auto_b, instance_b, step_b = await _make_instance_with_delivery_step(
        db, user, display_name="Instance B"
    )

    now = datetime.now(UTC)
    # Three deliveries on instance A, two on instance B, interleaved in
    # time so neither "grouped by instance" nor "all of A then all of B"
    # could accidentally satisfy the assertions below.
    a1 = await _add_delivery(db, user, instance_a, step_a, started_at=now - timedelta(minutes=50))
    b1 = await _add_delivery(db, user, instance_b, step_b, started_at=now - timedelta(minutes=40))
    a2 = await _add_delivery(db, user, instance_a, step_a, started_at=now - timedelta(minutes=30))
    b2 = await _add_delivery(db, user, instance_b, step_b, started_at=now - timedelta(minutes=20))
    a3 = await _add_delivery(db, user, instance_a, step_a, started_at=now - timedelta(minutes=10))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries", params={"limit": 20})
    assert response.status_code == 200
    ids_in_order = [item["id"] for item in response.json()]
    assert ids_in_order == [str(a3.id), str(b2.id), str(a2.id), str(b1.id), str(a1.id)], (
        "deliveries from different instances must interleave by actual timestamp"
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries", params={"limit": 3})
    assert response.status_code == 200
    limited_ids = [item["id"] for item in response.json()]
    assert limited_ids == [str(a3.id), str(b2.id), str(a2.id)], (
        "limit must bound the TOTAL across both instances (the 3 newest overall), "
        "not the newest 3 of one instance alone"
    )


@pytest.mark.asyncio
async def test_deliveries_requires_authentication():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_deliveries_empty_when_none(db):
    user = await _make_role_user(db)
    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_deliveries_shape_and_message_count(db):
    user = await _make_role_user(db)
    automation, delivery, run = await _make_delivery(
        db,
        user,
        display_name="Daily Digest",
        message_count_in_conversation=3,
        admin_blueprint=True,
    )
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    item = body[0]
    assert set(item.keys()) == {
        "id",
        "conversation_id",
        "run_id",
        "automation_id",
        "instance_id",
        "persona_id",
        "display_name",
        "run_at",
        "message_count",
        "status",
        "token_usage",
    }
    assert item["id"] == str(delivery.id)
    assert item["conversation_id"] == str(delivery.conversation_id)
    assert item["run_id"] == str(run.id)
    assert item["automation_id"] == str(automation.id)
    assert uuid.UUID(item["instance_id"]), "instance_id must be a well-formed UUID"
    assert item["display_name"] == "Daily Digest"
    assert item["persona_id"] is None
    assert item["message_count"] == 3
    assert item["status"] == AutomationRunStatus.SUCCESS
    assert item["token_usage"] is None


@pytest.mark.asyncio
async def test_deliveries_message_count_scoped_to_this_run_not_conversation_total(db):
    """A 'single'-mode delivery conversation reused across two runs: each
    delivery row's message_count is THAT run's own messages, not the
    conversation's lifetime total (which would double-count)."""
    user = await _make_role_user(db)
    automation, delivery_1, run_1 = await _make_delivery(
        db, user, display_name="Daily Digest", message_count_in_conversation=2
    )
    await db.commit()

    conversation_id = delivery_1.conversation_id
    from sqlalchemy import select as sa_select

    from backend.db.models.conversations import Conversation

    conv = (
        await db.execute(sa_select(Conversation).where(Conversation.id == conversation_id))
    ).scalar_one()

    _automation_2, delivery_2, run_2 = await _make_delivery(
        db,
        user,
        display_name="Daily Digest",
        message_count_in_conversation=1,
        conversation=conv,
        started_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id[str(delivery_1.id)]["message_count"] == 2
    assert by_id[str(delivery_2.id)]["message_count"] == 1


@pytest.mark.asyncio
async def test_deliveries_newest_first(db):
    user = await _make_role_user(db)
    now = datetime.now(UTC)
    _a1, older, _r1 = await _make_delivery(
        db, user, display_name="Older", started_at=now - timedelta(hours=1)
    )
    await db.commit()
    _a2, newer, _r2 = await _make_delivery(db, user, display_name="Newer", started_at=now)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    body = response.json()
    ids_in_order = [item["id"] for item in body]
    assert ids_in_order == [str(newer.id), str(older.id)], (
        "deliveries must be ordered newest-first by the delivering run's started_at"
    )


@pytest.mark.asyncio
async def test_deliveries_respects_limit(db):
    user = await _make_role_user(db)
    now = datetime.now(UTC)
    for i in range(3):
        await _make_delivery(
            db, user, display_name=f"Run {i}", started_at=now - timedelta(minutes=i)
        )
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries", params={"limit": 2})

    assert response.status_code == 200
    assert len(response.json()) == 2


@pytest.mark.asyncio
async def test_deliveries_resolves_first_attached_persona(db):
    user = await _make_role_user(db)
    automation, delivery, _run = await _make_delivery(
        db, user, display_name="Daily Digest", admin_blueprint=True
    )

    model = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(model)
    await db.flush()
    llm_model = LlmModel(
        provider_id=model.id, model_identifier=f"model-{uuid.uuid4()}", display_name="M"
    )
    db.add(llm_model)
    await db.flush()
    persona = Persona(name=f"Sales Ops {uuid.uuid4().hex[:6]}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, llm_model.id)
    db.add(PersonaAutomation(persona_id=persona.id, automation_id=automation.id))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    body = response.json()
    assert body[0]["persona_id"] == str(persona.id)


@pytest.mark.asyncio
async def test_deliveries_carries_an_own_automations_persona(db):
    """An employee's OWN automation belongs to one persona itself
    (no ``persona_automations`` row) — its delivery row carries that persona."""
    user = await _make_role_user(db)
    automation, _delivery, _run = await _make_delivery(db, user, display_name="Own recap")

    provider = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(provider)
    await db.flush()
    llm_model = LlmModel(
        provider_id=provider.id, model_identifier=f"model-{uuid.uuid4()}", display_name="M"
    )
    db.add(llm_model)
    await db.flush()
    persona = Persona(name=f"Own Persona {uuid.uuid4().hex[:6]}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, llm_model.id)
    automation.persona_id = persona.id
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    assert response.json()[0]["persona_id"] == str(persona.id)


@pytest.mark.asyncio
async def test_deliveries_excludes_another_users_delivery(db):
    """Ownership boundary, mutation-proved: another user's
    delivery must never be returned, not merely omitted client-side."""
    caller = await _make_role_user(db)
    other_user = await _make_role_user(db)
    await _make_delivery(db, other_user, display_name="Someone Else's Digest")
    await db.commit()

    app = _authed_app(caller)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/automations/deliveries")

    assert response.status_code == 200
    assert response.json() == []
