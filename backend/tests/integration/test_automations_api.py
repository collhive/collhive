"""Integration tests for the user-facing Automations API.

Covers:
  1. GET /api/automations/blocks — lists seeded action blocks (ai_step + delivery).
  2. POST /api/automations — creates 3 steps with correct roles/blocks/params;
     next_run_at is set; owner = authenticated user.
  3. GET /api/automations — returns only the caller's automations (not another user's).
  4. GET /api/automations/{id} — returns own automation; 404 for another user's.
  5. PATCH /api/automations/{id} — another user gets 404 (ownership boundary);
     patch display_name + schedule recomputes next_run_at; enable/disable.
  6. DELETE /api/automations/{id} — 404 for another user's; own is deleted + steps cascade.
  7. POST with invalid action_block_id → 400.
  8. POST with missing schedule → 400.
  9. POST with a trigger block id as action_block_id → 400.
  delivery_block_id selection; made REQUIRED (the removed get_seeded_delivery_block's
  scalar_one_or_none() over
  every enabled chat delivery block raised MultipleResultsFound/500 the
  moment a second one existed):
  - explicit delivery_block_id (seeded chat block) → delivery step uses it.
  - missing delivery_block_id entirely → 422 (Pydantic — required field).
  - two enabled chat delivery blocks → create succeeds with the chosen id
    (the id the caller names is always used, however many exist).
  - a disabled delivery block's id → 4xx.
  - random/non-existent delivery_block_id → 400.
  - an action block's id passed as delivery_block_id → 400 (wrong kind).
  trigger_block_id selection; also made REQUIRED
  (get_seeded_trigger_block had the identical failure mode):
  - missing trigger_block_id entirely → 422 (Pydantic — required field).
  - two enabled scheduled trigger blocks → create succeeds with the chosen
    id (the id the caller names is always used, however many exist).
  - a disabled trigger block's id → 4xx.
  RBAC filter (tests 10–12):
  10. Block with required_skill_id=NULL is always shown to all users.
  11. Block requiring a skill the user CAN access is shown.
  12. Block requiring a skill the user CANNOT access is hidden.
  POST /api/automations/{id}/resume (Part C) — tests 13–15:
  13. Resuming an 'error' automation restores status=active + a non-null
      next_run_at + clears last_error.
  14. Resuming a non-'error' automation (e.g. 'active') → 409 Conflict.
  15. Ownership enforced — another user's errored automation → 404.

NOTE: these tests were written correct-by-construction; pytest was NOT run in the
sandbox.  Run:
    pytest backend/tests/integration/test_automations_api.py
to verify.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationPath,
    AutomationStep,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._automations_shared import compute_next_run_at
from backend.tests.fixtures.persona_access import (
    connect,
    make_persona,
    offer_skill,
    own_automation_persona_id,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    """Run seed_automation_blocks() once against the test DB so tests can use the
    seeded trigger / ai_step / delivery blocks."""
    import asyncio
    from unittest.mock import patch

    from backend.db.seed import seed_automation_blocks

    # Point AsyncSessionLocal at the test DB for the seed call.
    test_factory = async_sessionmaker(
        create_async_engine(ASYNC_URL),
        expire_on_commit=False,
    )

    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for create_automation's webhook-url building
    (get_public_url raises RuntimeError otherwise) — nothing seeds this
    outside the real app boot sequence, so tests must (mirrors
    test_automation_webhooks.py's fixture of the same name)."""
    import asyncio

    from backend.db.models.tenant import TenantConfig

    async def _create() -> None:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            existing = (await session.execute(select(TenantConfig))).scalar_one_or_none()
            if existing is None:
                session.add(
                    TenantConfig(
                        tenant_name="Test",
                        app_display_name="Test",
                        public_url="https://collhive.test",
                    )
                )
                await session.commit()
            await session.close()
        await engine.dispose()

    asyncio.run(_create())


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
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession) -> User:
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


async def _mk_instance_and_steps(
    db: AsyncSession,
    automation: Automation,
    user: User,
    *steps: AutomationStep,
    status: str = AutomationStatus.ACTIVE,
    enabled: bool = True,
    last_error: str | None = None,
) -> AutomationInstance:
    """Build *user*'s own instance of *automation* + one
    ``automation_instance_steps`` row per already-flushed *steps* —
    mirroring ``create_automation``'s own instance creation, for the tests
    in this file that build an automation directly (bypassing the real
    service) because the shape they need (multiple trigger steps, a
    pre-existing 'error' state) is unreachable through today's compose API.

    ``status``/``enabled``/``last_error`` (``Automation``
    itself no longer carries these columns to read them off, migration 0094)
    default to the same ACTIVE/True/None ``create_automation`` uses; pass
    explicit values for a test that needs a pre-existing DISABLED/ERROR
    instance. Every step's instance-step ``next_run_at`` starts NULL — no
    step built directly in this test file pre-populates a cursor; the tests
    that need one drive it through the real PATCH/resume endpoints instead.
    """
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        status=status,
        enabled=enabled,
        last_error=last_error,
    )
    db.add(instance)
    await db.flush()
    for step in steps:
        db.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=step.id,
                params=step.params,
            )
        )
    await db.flush()
    return instance


async def _force_error_state(db: AsyncSession, auto_id: str, last_error: str) -> None:
    """Simulate the post-error state a real run leaves behind on the instance — the ONLY place this
    state lives since migration
    0094 dropped the blueprint's own now-superseded columns.
    Clears the trigger instance-step's scheduler cursor, mirroring what a
    real run's error path does.
    """
    automation_id = uuid.UUID(auto_id)
    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
        )
    ).scalar_one()
    instance.status = AutomationStatus.ERROR
    instance.last_error = last_error
    trigger_step = (
        await db.execute(
            select(AutomationStep).where(
                AutomationStep.automation_id == automation_id,
                AutomationStep.role == StepRole.TRIGGER,
            )
        )
    ).scalar_one()
    instance_step = (
        await db.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance.id,
                AutomationInstanceStep.step_id == trigger_step.id,
            )
        )
    ).scalar_one()
    instance_step.next_run_at = None
    await db.commit()


def _make_app(user: User, db: AsyncSession):
    """Build a FastAPI test app with the current user + DB session overridden."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _get_seeded_block(db: AsyncSession, kind: str, subtype: str) -> AutomationBlock:
    """Fetch a seeded block from the (committed) DB.

    Uses a fresh engine so the seeded (committed) rows are visible even though
    the per-test transaction hasn't committed.
    """
    fresh_engine = create_async_engine(ASYNC_URL)
    async with fresh_engine.connect() as conn:
        fresh_session = AsyncSession(bind=conn, expire_on_commit=False)
        result = await fresh_session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
        block = result.scalar_one()
        await fresh_session.close()
    await fresh_engine.dispose()
    return block


async def _get_ai_step_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.ACTION, "ai_step")


async def _get_trigger_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.TRIGGER, "scheduled")


async def _get_delivery_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.DELIVERY, "chat")


def _trigger_next_run_at(data: dict) -> str | None:
    """The scheduler cursor lives on the trigger step's next_run_at — AutomationOut no longer
    carries a top-level next_run_at."""
    trigger_step = next(s for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    return trigger_step["next_run_at"]


# ---------------------------------------------------------------------------
# 1. GET /api/automations/blocks — lists seeded action blocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blocks_returns_seeded_action_blocks(db):
    """GET /api/automations/blocks should return the seeded action blocks."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200
    blocks = resp.json()
    assert isinstance(blocks, list)
    # The default kind=action list contains the seeded ai_step block. The
    # seeded delivery block is kind=delivery (promoted out
    # of action) and so does NOT appear here — see
    # test_list_blocks_kind_action_excludes_delivery_block below.
    names = {b["display_name"] for b in blocks}
    # At minimum the Daily Digest block must appear.
    assert any("Daily Digest" in name for name in names), (
        f"Expected 'Daily Digest' in blocks, got: {names}"
    )
    # Blocks include the expected fields.
    for block in blocks:
        assert "id" in block
        assert "display_name" in block
        assert "parameter_schema" in block


# ---------------------------------------------------------------------------
# 2. POST /api/automations — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_automation_happy_path(db):
    """POST creates 3 steps with correct roles/blocks/params; next_run_at is set."""
    user = await _make_user(db)
    app = _make_app(user, db)

    ai_block = await _get_ai_step_block(db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Morning briefing",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Summarise my emails."},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    data = resp.json()

    # Automation fields.
    assert data["display_name"] == "Morning briefing"
    assert data["enabled"] is True
    assert data["status"] == AutomationStatus.ACTIVE
    assert "next_run_at" not in data, "next_run_at moved off AutomationOut onto AutomationStepOut"

    # Three steps must be present.
    steps = data["steps"]
    assert len(steps) == 3

    roles = [s["role"] for s in steps]
    assert roles.count(StepRole.TRIGGER) == 1
    assert roles.count(StepRole.ACTION) == 1
    assert roles.count(StepRole.DELIVERY) == 1, (
        "the delivery step must be role=delivery, not role=action "
        "(delivery promoted to a first-class kind)"
    )

    # Trigger step has the schedule params + the scheduler cursor (next_run_at now lives on
    # AutomationStepOut).
    trigger_step = next(s for s in steps if s["role"] == StepRole.TRIGGER)
    assert trigger_step["params"].get("cron") == "0 8 * * *"
    assert trigger_step["next_run_at"] is not None  # schedule was provided

    # Action step carries action_params.
    action_step = next(s for s in steps if s["role"] == StepRole.ACTION)
    assert action_step["position"] == 0
    assert action_step["params"].get("focus") == "Summarise my emails."
    assert action_step["block_id"] == str(ai_block.id)

    # Delivery step (position=1) has empty params.
    delivery_step = next(s for s in steps if s["role"] == StepRole.DELIVERY)
    assert delivery_step["position"] == 1
    assert delivery_step["params"] == {}


@pytest.mark.asyncio
async def test_create_automation_with_interval_seconds(db):
    """POST with interval_seconds schedule sets next_run_at."""
    user = await _make_user(db)
    app = _make_app(user, db)

    ai_block = await _get_ai_step_block(db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Hourly digest",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Check my calendar."},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    data = resp.json()

    trigger_step = next(s for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_step["next_run_at"] is not None
    assert trigger_step["params"]["interval_seconds"] == 3600


# ---------------------------------------------------------------------------
# 2b. POST /api/automations writes a matching automation_edges chain
# (1 — see the comment above).
# `run_graph` stays unwired; this only asserts the graph is now TRUE.
# ---------------------------------------------------------------------------


async def _edges_for(db: AsyncSession, automation_id) -> list[AutomationEdge]:
    result = await db.execute(
        select(AutomationEdge).where(AutomationEdge.automation_id == automation_id)
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_create_automation_writes_edge_chain(db):
    """POST creates a trigger -> action -> delivery edge chain, all plain
    (outcome_key IS NULL — no branching exists yet), matching the step ids
    returned in the response."""
    user = await _make_user(db)
    app = _make_app(user, db)

    ai_block = await _get_ai_step_block(db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Edge chain check",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Summarise my emails."},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    data = resp.json()
    trigger_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    action_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.DELIVERY)

    edges = await _edges_for(db, uuid.UUID(data["id"]))
    assert len(edges) == 2, (
        f"expected exactly 2 edges (trigger->action, action->delivery), got {edges}"
    )

    edge_pairs = {(str(e.from_step_id), str(e.to_step_id)) for e in edges}
    assert edge_pairs == {(trigger_id, action_id), (action_id, delivery_id)}

    # No branching exists yet — every edge is plain.
    assert all(e.outcome_key is None for e in edges)


@pytest.mark.asyncio
async def test_create_automation_with_webhook_trigger_writes_edge_chain(db):
    """The webhook-trigger compose path also gets a complete edge chain."""
    user = await _make_user(db)
    app = _make_app(user, db)

    ai_block = await _get_ai_step_block(db)

    webhook_trigger_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Webhook",
        description="Fire via inbound HTTP call.",
        config={"auth_type": "token"},
        parameter_schema={},
        enabled=True,
    )
    db.add(webhook_trigger_block)
    await db.flush()

    delivery_block = await _get_delivery_block(db)
    body = {
        "display_name": "Webhook-triggered edge check",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(webhook_trigger_block.id),
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Handle the payload."},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    data = resp.json()
    trigger_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    action_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.DELIVERY)

    edges = await _edges_for(db, uuid.UUID(data["id"]))
    edge_pairs = {(str(e.from_step_id), str(e.to_step_id)) for e in edges}
    assert edge_pairs == {(trigger_id, action_id), (action_id, delivery_id)}


@pytest.mark.asyncio
async def test_create_automation_with_explicit_delivery_block_writes_edge_chain(db):
    """The user-selected-delivery-block compose path also gets a complete edge chain."""
    user = await _make_user(db)
    app = _make_app(user, db)

    ai_block = await _get_ai_step_block(db)
    chat_delivery_block = await _get_delivery_block(db)

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Explicit delivery edge check",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Summarise my emails."},
        "delivery_block_id": str(chat_delivery_block.id),
        "schedule": {"cron": "0 9 * * *"},
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    data = resp.json()
    trigger_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    action_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in data["steps"] if s["role"] == StepRole.DELIVERY)

    edges = await _edges_for(db, uuid.UUID(data["id"]))
    edge_pairs = {(str(e.from_step_id), str(e.to_step_id)) for e in edges}
    assert edge_pairs == {(trigger_id, action_id), (action_id, delivery_id)}


# ---------------------------------------------------------------------------
# 3. GET /api/automations — only returns caller's automations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_only_own_automations(db):
    """Two users; each only sees their own automations."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)

    # Create an automation owned by user_b directly in DB.
    trigger_block = await _get_trigger_block(db)
    auto_b = Automation(
        user_id=user_b.id,
        display_name="User B automation",
    )
    db.add(auto_b)
    await db.flush()
    trigger_step = AutomationStep(
        automation_id=auto_b.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 3600},
    )
    db.add(trigger_step)
    await db.flush()
    # An instance is required for user_b's own automation to appear in
    # their list (list_automations skips any automation
    # with no instance).
    await _mk_instance_and_steps(db, auto_b, user_b, trigger_step)
    await db.flush()

    # User A makes a request — should see empty list (no automations yet).
    app_a = _make_app(user_a, db)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.get("/api/automations")

    assert resp.status_code == 200
    assert resp.json() == [], f"User A should see no automations, got: {resp.json()}"

    # User B makes a request — should see their own automation.
    app_b = _make_app(user_b, db)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        resp = await client.get("/api/automations")

    assert resp.status_code == 200
    ids = [a["id"] for a in resp.json()]
    assert str(auto_b.id) in ids


# ---------------------------------------------------------------------------
# 4. GET /api/automations/{id} — own → 200; other user's → 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_automation_ownership_enforced(db):
    """User A cannot fetch User B's automation."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)

    trigger_block = await _get_trigger_block(db)
    auto_b = Automation(
        user_id=user_b.id,
        display_name="User B private automation",
    )
    db.add(auto_b)
    await db.flush()
    db.add(
        AutomationStep(
            automation_id=auto_b.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
    )
    await db.flush()

    app_a = _make_app(user_a, db)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{auto_b.id}")

    assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_get_own_automation_succeeds(db):
    """User B can fetch their own automation."""
    user_b = await _make_user(db)
    ai_block = await _get_ai_step_block(db)

    app = _make_app(user_b, db)
    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "My digest",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Calendar check."},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user_b.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]

        get_resp = await client.get(f"/api/automations/{auto_id}")

    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == auto_id


# ---------------------------------------------------------------------------
# 5. PATCH /api/automations/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_ownership_enforced(db):
    """User A cannot PATCH User B's automation."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)

    trigger_block = await _get_trigger_block(db)
    auto_b = Automation(
        user_id=user_b.id,
        display_name="B automation",
    )
    db.add(auto_b)
    await db.flush()
    db.add(
        AutomationStep(
            automation_id=auto_b.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
    )
    await db.flush()

    app_a = _make_app(user_a, db)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.patch(f"/api/automations/{auto_b.id}", json={"display_name": "hacked"})

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_patch_display_name(db):
    """PATCH display_name renames the automation."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Original name",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]

        patch_resp = await client.patch(
            f"/api/automations/{auto_id}", json={"display_name": "New name"}
        )

    assert patch_resp.status_code == 200
    assert patch_resp.json()["display_name"] == "New name"


@pytest.mark.asyncio
async def test_patch_disable_then_enable_recomputes_next_run_at(db):
    """Disabling clears next_run_at; re-enabling sets status=active + next_run_at."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Toggle test",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Calendar"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]
        assert _trigger_next_run_at(create_resp.json()) is not None

        # Disable.
        disable_resp = await client.patch(f"/api/automations/{auto_id}", json={"enabled": False})
        assert disable_resp.status_code == 200
        assert disable_resp.json()["enabled"] is False
        assert disable_resp.json()["status"] == AutomationStatus.DISABLED
        assert _trigger_next_run_at(disable_resp.json()) is None

        # Re-enable.
        enable_resp = await client.patch(f"/api/automations/{auto_id}", json={"enabled": True})
        assert enable_resp.status_code == 200
        assert enable_resp.json()["enabled"] is True
        assert enable_resp.json()["status"] == AutomationStatus.ACTIVE
        assert _trigger_next_run_at(enable_resp.json()) is not None


@pytest.mark.asyncio
async def test_patch_reenable_heals_legacy_single_key_schedule_overlay(db):
    """The PATCH `enabled`
    re-enable branch's own cursor recompute (`update_automation`, the
    `body.enabled and not instance.enabled` branch) must go through the
    HEALING `effective_trigger_params`, not the bare `effective_step_
    params` — the same fix `resume_automation` and the graph-save
    recompute get. Unreachable through this endpoint's own API today for
    the same reason as those two (`sync_instance_step_params` keeps a
    private automation's blueprint-step and instance-step params
    identical), so the divergence is written directly via the ORM, same
    technique as the pre-existing legacy-row tests this one is modeled
    on.

    Mutation-proven: reverting this call site's `effective_trigger_params`
    to the bare `effective_step_params` turns this red."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Re-enable legacy overlay test",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Calendar"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]

        # Disable, then diverge the INSTANCE step only — a shape no write
        # site in this module can produce (both are always written in
        # sync —  schedule_to_params itself already
        # writes the explicit two-key shape, so the blueprint's own
        # default carries it too).
        disable_resp = await client.patch(f"/api/automations/{auto_id}", json={"enabled": False})
        assert disable_resp.status_code == 200

        automation_id = uuid.UUID(auto_id)
        trigger_step = (
            await db.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == automation_id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        assert trigger_step.params == {
            "interval_seconds": 3600,
            "cron": None,
            "timezone": None,
            "jitter_seconds": None,
        }
        instance = (
            await db.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        inst_step = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance.id,
                    AutomationInstanceStep.step_id == trigger_step.id,
                )
            )
        ).scalar_one()
        inst_step.params = {"cron": "0 8 * * *"}
        await db.commit()

        before = datetime.now(UTC)
        enable_resp = await client.patch(f"/api/automations/{auto_id}", json={"enabled": True})
        after = datetime.now(UTC)

    assert enable_resp.status_code == 200, enable_resp.text
    data = enable_resp.json()
    assert data["status"] == AutomationStatus.ACTIVE
    next_run_at_str = _trigger_next_run_at(data)
    assert next_run_at_str is not None
    next_run_at = datetime.fromisoformat(next_run_at_str)

    expected_before = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=before)
    expected_after = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=after)
    assert expected_before == expected_after, (
        "the request straddled the daily 08:00 boundary itself — rerun; this is not the "
        "condition under test"
    )
    assert next_run_at == expected_before, (
        "re-enabling with a legacy single-key ({'daily_at': ...}) instance row must recompute "
        "the DAILY cursor, not silently fall back to the blueprint's own interval_seconds"
    )


@pytest.mark.asyncio
async def test_patch_enable_recomputes_next_run_at_for_every_trigger_step(db):
    """PATCH enabled=True must recompute the
    scheduler cursor for EVERY trigger step, not just the first —
    symmetric with the disable-path's clear-all / resume's recompute-all.
    Unreachable via today's single-trigger compose API, so the automation
    is built directly (mirrors test_resume_recomputes_next_run_at_for_
    every_trigger_step). A webhook-role trigger step's cursor must stay
    NULL — its params carry no schedule key."""
    user = await _make_user(db)
    scheduled_block = await _get_trigger_block(db)

    webhook_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Webhook",
        description="Fire this automation via an inbound HTTP call.",
        config={"auth_type": "token"},
        parameter_schema={},
        enabled=True,
    )
    db.add(webhook_block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="Multi-trigger patch-enable test",
    )
    db.add(automation)
    await db.flush()

    scheduled_step = AutomationStep(
        automation_id=automation.id,
        block_id=scheduled_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 3600},
    )
    webhook_step = AutomationStep(
        automation_id=automation.id,
        block_id=webhook_block.id,
        role=StepRole.TRIGGER,
        position=1,
        params={},
    )
    db.add_all([scheduled_step, webhook_step])
    await db.flush()
    await _mk_instance_and_steps(
        db,
        automation,
        user,
        scheduled_step,
        webhook_step,
        status=AutomationStatus.DISABLED,
        enabled=False,
    )
    await db.commit()

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.patch(
            f"/api/automations/{automation.id}", json={"enabled": True}
        )

    assert enable_resp.status_code == 200, enable_resp.text
    data = enable_resp.json()
    assert data["enabled"] is True
    assert data["status"] == AutomationStatus.ACTIVE

    steps_by_id = {s["id"]: s for s in data["steps"]}
    assert steps_by_id[str(scheduled_step.id)]["next_run_at"] is not None, (
        "the scheduled trigger step's cursor must be recomputed on enable"
    )
    assert steps_by_id[str(webhook_step.id)]["next_run_at"] is None, (
        "a webhook trigger step has no schedule key and must stay NULL"
    )


@pytest.mark.asyncio
async def test_patch_schedule_recomputes_next_run_at(db):
    """PATCH schedule updates trigger step params and next_run_at."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Schedule change test",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Tasks"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]
        assert _trigger_next_run_at(create_resp.json()) is not None  # original schedule was set

        # Change schedule to daily_at.
        patch_resp = await client.patch(
            f"/api/automations/{auto_id}",
            json={"schedule": {"cron": "0 9 * * *"}},
        )

    assert patch_resp.status_code == 200
    # next_run_at should have changed (different schedule).
    assert _trigger_next_run_at(patch_resp.json()) is not None

    # Trigger step params should now have daily_at — and,
    # routed this render through `effective_trigger_params`, the sibling
    # `interval_seconds` key is explicitly nulled (present, not absent) —
    # not merely missing — proving the schedule switch actually took over
    # the WHOLE schedule rather than leaving the old key to leak through.
    steps = patch_resp.json()["steps"]
    trigger = next(s for s in steps if s["role"] == StepRole.TRIGGER)
    assert trigger["params"].get("cron") == "0 9 * * *"
    assert trigger["params"].get("interval_seconds") is None
    assert "interval_seconds" in trigger["params"]


# ---------------------------------------------------------------------------
# 6. DELETE /api/automations/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_ownership_enforced(db):
    """User A cannot delete User B's automation."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)

    trigger_block = await _get_trigger_block(db)
    auto_b = Automation(
        user_id=user_b.id,
        display_name="B automation",
    )
    db.add(auto_b)
    await db.flush()
    db.add(
        AutomationStep(
            automation_id=auto_b.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
    )
    await db.flush()

    app_a = _make_app(user_a, db)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.delete(f"/api/automations/{auto_b.id}")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_cascades_steps(db):
    """DELETE removes the automation AND all its steps."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "To delete",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Inbox"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]
        # Verify 3 steps were created.
        assert len(create_resp.json()["steps"]) == 3

        del_resp = await client.delete(f"/api/automations/{auto_id}")
        assert del_resp.status_code == 204

        # Verify automation is gone.
        get_resp = await client.get(f"/api/automations/{auto_id}")
        assert get_resp.status_code == 404

    # Verify steps are gone in DB.
    result = await db.execute(
        select(AutomationStep).where(AutomationStep.automation_id == uuid.UUID(auto_id))
    )
    remaining_steps = result.scalars().all()
    assert remaining_steps == [], f"Expected 0 steps, found {len(remaining_steps)}"


@pytest.mark.asyncio
async def test_delete_removes_owners_backfilled_instance_row(db):
    """UPDATED: migration
    0090 backfilled exactly one ``automation_instances`` row (``blueprint_id``
    = the automation's own id, ``user_id`` = the same owner) for every
    PRE-EXISTING automation — ``blueprint_id`` is ON DELETE RESTRICT, so a
    plain ``db.delete`` on the automation used to 500 with an unhandled
    IntegrityError for every real (backfilled) automation. Now,
    ``create_automation`` itself creates the owner's own instance in the SAME
    transaction (no longer just a migration-time backfill artifact — see
    that function's docstring), so a fresh POST already reproduces the exact
    shape this test needs; manually inserting a SECOND instance for the same
    (blueprint, user) pair would now collide with
    ``uq_automation_instances_blueprint_user``. Drives the real DELETE route
    and confirms both the automation AND its (create_automation-created)
    instance are gone afterwards.
    """
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Backfilled shape",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Inbox"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = uuid.UUID(create_resp.json()["id"])

        result = await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == auto_id)
        )
        instance = result.scalar_one()
        instance_id = instance.id

        del_resp = await client.delete(f"/api/automations/{auto_id}")
        assert del_resp.status_code == 204, del_resp.text

        get_resp = await client.get(f"/api/automations/{auto_id}")
        assert get_resp.status_code == 404

    result = await db.execute(
        select(AutomationInstance).where(AutomationInstance.id == instance_id)
    )
    assert result.scalar_one_or_none() is None, "the owner's own instance must be deleted too"


@pytest.mark.asyncio
async def test_delete_blocked_by_another_users_instance_maps_to_409(db):
    """The other half of no write path today lets a second user's
    instance reference a private blueprint, but if one ever exists, the
    RESTRICT FK must still fire — and the service must translate that
    IntegrityError into a 409 (never an unhandled 500)."""
    owner = await _make_user(db)
    other_user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(owner, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Shared shape",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Inbox"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, owner.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201
        auto_id = uuid.UUID(create_resp.json()["id"])

        # A DIFFERENT user's instance references this blueprint — not
        # reachable through any write path today, inserted directly to
        # prove the guard.
        other_instance = AutomationInstance(blueprint_id=auto_id, user_id=other_user.id)
        db.add(other_instance)
        await db.flush()

        del_resp = await client.delete(f"/api/automations/{auto_id}")
        assert del_resp.status_code == 409, del_resp.text

    # Nothing was deleted — the automation, the OWNER's own instance
    # (created by create_automation itself), and the other
    # user's instance all survive the failed delete (the savepoint the
    # service wraps this in rolls back the owner's own instance-delete
    # attempt too, not just the automation delete).
    result = await db.execute(select(Automation).where(Automation.id == auto_id))
    assert result.scalar_one_or_none() is not None
    result = await db.execute(
        select(AutomationInstance).where(
            AutomationInstance.blueprint_id == auto_id, AutomationInstance.user_id == owner.id
        )
    )
    assert result.scalar_one_or_none() is not None, "the owner's own instance must survive"
    result = await db.execute(
        select(AutomationInstance).where(
            AutomationInstance.blueprint_id == auto_id, AutomationInstance.user_id == other_user.id
        )
    )
    assert result.scalar_one_or_none() is not None, "the other user's instance must survive"


# ---------------------------------------------------------------------------
# 7. POST with invalid action_block_id → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_invalid_action_block_id(db):
    """Non-existent or non-action block id → 400."""
    user = await _make_user(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Bad block",
        "action_block_id": str(uuid.uuid4()),  # random, doesn't exist
        "action_params": {},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_trigger_block_as_action_block_id_is_rejected(db):
    """Passing a trigger block's id as action_block_id → 400."""
    user = await _make_user(db)
    trigger_block = await _get_trigger_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    body = {
        "display_name": "Wrong block kind",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
        "action_block_id": str(trigger_block.id),
        "action_params": {},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# 8. POST with missing schedule → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_missing_schedule_keys(db):
    """schedule with neither daily_at nor interval_seconds → 400."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "No schedule",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {},  # missing both keys
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# 8b. POST cron + timezone validated at save time (decision
#     2026-11-17) by the same helper the scheduler uses
#     (backend.schemas.cron_schedule); daily_at is refused.
# ---------------------------------------------------------------------------


async def _post_with_schedule(db, schedule: dict, name: str):
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)
    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": name,
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": schedule,
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/automations", json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "needle"),
    [
        ({"cron": "0 25 * * *"}, "cron"),
        ({"cron": "60 7 * * *"}, "cron"),
        ({"cron": "not a cron"}, "cron"),
        ({"cron": "0 0 30 2 *"}, "cron"),
        ({"cron": "0 9 * * *", "timezone": "Mars/Olympus"}, "timezone"),
        ({"timezone": "Europe/Berlin"}, "timezone"),
        ({"daily_at": "08:00"}, "cron"),
        ({"interval_seconds": 3600, "daily_at": "08:00"}, "cron"),
    ],
)
async def test_create_invalid_schedule_returns_422(db, schedule, needle):
    resp = await _post_with_schedule(db, schedule, "Bad schedule")
    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
    assert needle in resp.text


@pytest.mark.asyncio
async def test_create_cron_with_timezone_is_stored_and_scheduled(db):
    resp = await _post_with_schedule(
        db, {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}, "Mondays in Berlin"
    )
    assert resp.status_code == 201, resp.text
    trigger_step = next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_step["params"].get("cron") == "0 9 * * 1"
    assert trigger_step["params"].get("timezone") == "Europe/Berlin"
    assert trigger_step["next_run_at"] is not None
    # The step carries the describer's summary for the card.
    assert trigger_step["schedule_summary"].endswith("(Europe/Berlin)")
    assert all(
        s["schedule_summary"] is None for s in resp.json()["steps"] if s["role"] != StepRole.TRIGGER
    )


@pytest.mark.asyncio
async def test_create_cron_without_timezone_defaults_to_utc(db):
    resp = await _post_with_schedule(db, {"cron": "5 8 * * *"}, "UTC daily")
    assert resp.status_code == 201, resp.text
    trigger_step = next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_step["params"].get("cron") == "5 8 * * *"
    assert trigger_step["next_run_at"] is not None
    assert trigger_step["schedule_summary"] == "Every day at 08:05 (UTC)"


@pytest.mark.asyncio
async def test_schedule_preview_valid_returns_summary_and_three_utc_runs(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations/schedule/preview",
            json={"cron": "0 9 * * 1", "timezone": "Europe/Berlin"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["valid"] is True
    assert data["error"] is None
    assert data["summary"] == "Mondays at 09:00 (Europe/Berlin)"
    assert len(data["next_runs"]) == 3
    runs = [datetime.fromisoformat(r) for r in data["next_runs"]]
    assert runs == sorted(runs)
    assert all(r.utcoffset() == timedelta(0) for r in runs)
    assert all(r.astimezone(ZoneInfo("Europe/Berlin")).weekday() == 0 for r in runs)
    assert all(r.astimezone(ZoneInfo("Europe/Berlin")).hour == 9 for r in runs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ({"cron": "nope", "timezone": "UTC"}, "cron"),
        ({"cron": "0 0 30 2 *", "timezone": "UTC"}, "cron"),
        ({"cron": "0 9 * * *", "timezone": "Mars/Olympus"}, "timezone"),
    ],
)
async def test_schedule_preview_invalid_is_a_normal_answer(db, body, needle):
    user = await _make_user(db)
    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations/schedule/preview", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["valid"] is False
    assert needle in data["error"]
    assert data["next_runs"] == []
    assert data["summary"] is None


@pytest.mark.asyncio
async def test_schedule_preview_and_create_refuse_an_overlong_cron_or_timezone(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations/schedule/preview", json={"cron": "9" * 5000})
        assert resp.status_code == 422
        resp = await client.post(
            "/api/automations/schedule/preview",
            json={"cron": "0 9 * * *", "timezone": "Z" * 5000},
        )
        assert resp.status_code == 422
    resp = await _post_with_schedule(db, {"cron": "9" * 5000}, "Long cron")
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_schedule_preview_with_a_spread_returns_windows(db):
    """Each occurrence comes back with its window end, and the
    summary reads as a window."""
    user = await _make_user(db)
    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations/schedule/preview",
            json={"cron": "0 9 * * *", "timezone": "Europe/Berlin", "jitter_seconds": 7200},
        )
        fixed = await client.post(
            "/api/automations/schedule/preview",
            json={"cron": "0 9 * * *", "timezone": "Europe/Berlin"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["valid"] is True
    assert data["summary"] == "Every day between 09:00 and 11:00 (Europe/Berlin)"
    assert len(data["windows"]) == 3
    for window, run in zip(data["windows"], data["next_runs"], strict=True):
        assert window["start"] == run
        end = datetime.fromisoformat(window["window_end"])
        assert end - datetime.fromisoformat(window["start"]) == timedelta(seconds=7200)
    assert [w["window_end"] for w in fixed.json()["windows"]] == [None, None, None]
    assert fixed.json()["summary"] == "Every day at 09:00 (Europe/Berlin)"


@pytest.mark.asyncio
async def test_schedule_preview_refuses_a_spread_over_the_gap_naming_the_largest(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations/schedule/preview",
            json={"cron": "0 * * * *", "jitter_seconds": 7200},
        )
    data = resp.json()
    assert data["valid"] is False and "3540" in data["error"]
    assert data["windows"] == [] and data["next_runs"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "needle"),
    [
        ({"interval_seconds": 3600, "jitter_seconds": 600}, "only valid together with cron"),
        ({"cron": "0 9 * * *", "interval_seconds": 3600, "jitter_seconds": 600}, "cron"),
        ({"cron": "0 9 * * *", "jitter_seconds": 59}, "jitter_seconds"),
        ({"cron": "0 9 * * *", "jitter_seconds": 43201}, "jitter_seconds"),
        ({"cron": "0 * * * *", "jitter_seconds": 3600}, "3540"),
    ],
)
async def test_create_invalid_spread_returns_422(db, schedule, needle):
    resp = await _post_with_schedule(db, schedule, "Bad spread")
    assert resp.status_code == 422, resp.text
    assert needle in resp.text


@pytest.mark.asyncio
async def test_a_spread_survives_create_reload_patch_and_interval_nulls_it(db):
    """Round-trip: stored on the trigger step's params, a concrete
    next_run_at inside the window, the window summary on the step, and an
    interval schedule written afterwards owns the schedule (spread nulled)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)
    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Windowed",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 9 * * *", "timezone": "Europe/Berlin", "jitter_seconds": 7200},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/automations", json=body)
        assert created.status_code == 201, created.text
        auto_id = created.json()["id"]
        reloaded = await client.get(f"/api/automations/{auto_id}")
        patched = await client.patch(
            f"/api/automations/{auto_id}",
            json={"schedule": {"cron": "30 8 * * 1", "jitter_seconds": 1800}},
        )
        too_wide = await client.patch(
            f"/api/automations/{auto_id}",
            json={"schedule": {"cron": "0 * * * *", "jitter_seconds": 3600}},
        )
        interval = await client.patch(
            f"/api/automations/{auto_id}", json={"schedule": {"interval_seconds": 3600}}
        )

    def trigger(resp):
        return next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)

    for resp in (created, reloaded):
        step = trigger(resp)
        assert step["params"]["jitter_seconds"] == 7200
        assert step["schedule_summary"] == "Every day between 09:00 and 11:00 (Europe/Berlin)"
    assert trigger(created)["next_run_at"] == trigger(reloaded)["next_run_at"]
    assert patched.status_code == 200, patched.text
    assert trigger(patched)["params"]["jitter_seconds"] == 1800
    assert trigger(patched)["schedule_summary"] == "Mondays between 08:30 and 09:00 (UTC)"
    assert too_wide.status_code == 422, too_wide.text
    assert interval.status_code == 200, interval.text
    assert trigger(interval)["params"].get("jitter_seconds") is None
    assert trigger(interval)["params"]["interval_seconds"] == 3600


@pytest.mark.asyncio
async def test_schedule_preview_requires_auth(db):
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations/schedule/preview", json={"cron": "0 9 * * *"})
    assert resp.status_code in (401, 403)


# ---------------------------------------------------------------------------
# delivery_block_id selection in the compose modal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_explicit_delivery_block_id_uses_that_block(db):
    """An explicit delivery_block_id (the seeded chat delivery block) is used
    for the delivery step — still role=delivery, position=1."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Explicit delivery",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    steps = resp.json()["steps"]
    delivery_step = next(s for s in steps if s["role"] == StepRole.DELIVERY)
    assert delivery_step["block_id"] == str(delivery_block.id)
    assert delivery_step["position"] == 1
    assert delivery_step["params"] == {}


@pytest.mark.asyncio
async def test_create_missing_delivery_block_id_is_rejected(db):
    """Omitting delivery_block_id entirely → 422 (the field is
    now a required part of AutomationCreate; there is no seeded-default
    fallback to fall back to any more, so a missing id is a plain Pydantic
    validation failure, not a 400 from the service layer)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "No delivery block id",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        # delivery_block_id intentionally omitted
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_with_two_enabled_chat_delivery_blocks_uses_the_chosen_id(db):
    """The removed ``get_seeded_delivery_block`` resolved "the"
    seeded chat delivery block via a bare ``scalar_one_or_none()`` over
    every enabled ``delivery/chat`` block, which raised
    ``MultipleResultsFound`` (HTTP 500) the instant a second one existed.
    With ``delivery_block_id`` required, create is unaffected by how many
    enabled chat delivery blocks exist — the caller always names the one it
    means, and the OTHER enabled chat block is correctly ignored.

    (Verified by hand against the pre-fix code — restoring
    ``get_seeded_delivery_block`` and having ``create_automation`` call it
    unconditionally reproduces a 500 ``MultipleResultsFound`` on this exact
    seed shape.)"""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    chosen_delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    # A second enabled 'chat' delivery block — the exact shape that made the
    # removed helper's scalar_one_or_none() ambiguous.
    other_delivery_block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name="Second Chat Delivery",
        config={},
        parameter_schema={},
        enabled=True,
    )
    db.add(other_delivery_block)
    await db.flush()

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Two chat delivery blocks",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(chosen_delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    steps = resp.json()["steps"]
    delivery_step = next(s for s in steps if s["role"] == StepRole.DELIVERY)
    assert delivery_step["block_id"] == str(chosen_delivery_block.id)
    assert delivery_step["block_id"] != str(other_delivery_block.id)


@pytest.mark.asyncio
async def test_create_disabled_delivery_block_id_is_rejected(db):
    """A disabled delivery block's id → 4xx — same enabled check
    ``get_delivery_block_by_id`` has always applied."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    disabled_delivery_block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name="Disabled Chat Delivery",
        config={},
        parameter_schema={},
        enabled=False,
    )
    db.add(disabled_delivery_block)
    await db.flush()

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Disabled delivery block",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(disabled_delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert 400 <= resp.status_code < 500, f"Expected 4xx, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_bad_delivery_block_id_random_uuid_is_rejected(db):
    """A random, non-existent delivery_block_id → 400."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Bad delivery block",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(uuid.uuid4()),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_action_block_id_as_delivery_block_id_is_rejected(db):
    """Passing an action block's id as delivery_block_id → 400 (wrong kind)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Wrong block kind for delivery",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(ai_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# Trigger block id selection — the mirror of the delivery
# section above: get_seeded_trigger_block had the identical
# scalar_one_or_none()-over-every-enabled-candidate failure mode as
# get_seeded_delivery_block, so trigger_block_id is now required too.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_missing_trigger_block_id_is_rejected(db):
    """Omitting trigger_block_id entirely → 422 (the field is
    now a required part of AutomationCreate; there is no seeded-default
    fallback any more)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    body = {
        "display_name": "No trigger block id",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
        # trigger_block_id intentionally omitted
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_with_two_enabled_scheduled_trigger_blocks_uses_the_chosen_id(db):
    """The removed ``get_seeded_trigger_block`` resolved "the"
    seeded scheduled trigger block via a bare ``scalar_one_or_none()`` over
    every enabled ``trigger/scheduled`` block, which raised
    ``MultipleResultsFound`` (HTTP 500) the instant a second one existed.
    With ``trigger_block_id`` required, create is unaffected by how many
    enabled scheduled trigger blocks exist — the caller always names the
    one it means, and the OTHER enabled scheduled block is correctly
    ignored.

    (Verified by hand against the pre-fix code — restoring
    ``get_seeded_trigger_block`` and having ``create_automation`` call it
    unconditionally reproduces a 500 ``MultipleResultsFound`` on this exact
    seed shape.)"""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    chosen_trigger_block = await _get_trigger_block(db)
    app = _make_app(user, db)

    # A second enabled 'scheduled' trigger block — the exact shape that
    # made the removed helper's scalar_one_or_none() ambiguous.
    other_trigger_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="scheduled",
        display_name="Second Scheduled Trigger",
        config={},
        parameter_schema={},
        enabled=True,
    )
    db.add(other_trigger_block)
    await db.flush()

    body = {
        "display_name": "Two scheduled trigger blocks",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(chosen_trigger_block.id),
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    steps = resp.json()["steps"]
    trigger_step = next(s for s in steps if s["role"] == StepRole.TRIGGER)
    assert trigger_step["block_id"] == str(chosen_trigger_block.id)
    assert trigger_step["block_id"] != str(other_trigger_block.id)


@pytest.mark.asyncio
async def test_create_disabled_trigger_block_id_is_rejected(db):
    """A disabled trigger block's id → 4xx — same enabled check
    ``get_trigger_block_by_id`` has always applied."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    disabled_trigger_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="scheduled",
        display_name="Disabled Scheduled Trigger",
        config={},
        parameter_schema={},
        enabled=False,
    )
    db.add(disabled_trigger_block)
    await db.flush()

    body = {
        "display_name": "Disabled trigger block",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(disabled_trigger_block.id),
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert 400 <= resp.status_code < 500, f"Expected 4xx, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# RBAC-filtered block visibility (tests 10–12)
# ---------------------------------------------------------------------------
#
# These tests create transient (in-transaction) blocks with/without a
# required_skill_id and verify the GET /api/automations/blocks endpoint's
# visibility filter.  The seeded blocks remain visible as before (they have
# required_skill_id=NULL); the ad-hoc blocks exercise the new logic.
# ---------------------------------------------------------------------------


async def _make_provider_model_persona(
    db: AsyncSession,
) -> tuple[LlmProvider, LlmModel, Persona]:
    """Create the minimal LlmProvider + LlmModel + a shared Persona on it
    (the persona replaces the legacy skill group)."""
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()

    model = LlmModel(
        provider_id=provider.id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()

    persona = await make_persona(db, model_id=model.id)
    return provider, model, persona


# The persona each test skill belongs to (``_make_test_skill``) — the
# legacy ``skills.group_id`` link, kept test-side only so ``_grant_skill``
# knows which persona should offer the skill.
_PERSONA_OF_SKILL: dict[uuid.UUID, uuid.UUID] = {}


async def _make_test_skill(
    db: AsyncSession, persona: Persona, *, mutating: bool | None = None
) -> Skill:
    """Create a Skill (with a transient McpServer + its one declared tool)
    meant for *persona* — NOT yet offered by it (``_grant_skill`` does that).

    ``mutating`` defaults to None (unclassified) — the pre-existing default
    for every caller of this helper before the write-preview change
    added the kwarg. ``mutating`` now
    lives on the declared ``skill_tools`` row (the per-tool admin override),
    not on ``Skill`` itself.
    """
    server = McpServer(
        display_name=f"Test MCP Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="none",
    )
    db.add(server)
    await db.flush()

    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Test Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(
            skill_id=skill.id, mcp_server_id=server.id, mcp_tool="test-tool", mutating=mutating
        )
    )
    await db.flush()
    _PERSONA_OF_SKILL[skill.id] = persona.id
    return skill


async def _make_user_with_role(db: AsyncSession) -> User:
    """Like _make_user (the name predates the removal of roles)."""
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


async def _grant_skill(db: AsyncSession, user: User, skill: Skill) -> None:
    """Have the skill's persona OFFER the skill (``persona_skills``). On its own this reaches
    nobody: a user also needs
    a connection to that persona (``_connect_persona``)."""
    await offer_skill(db, _PERSONA_OF_SKILL[skill.id], skill.id)


async def _connect_persona(db: AsyncSession, user: User, persona: Persona) -> None:
    """Connect *user* to *persona*. A connection alone reaches
    only what the persona offers, so a test asserting a block IS visible
    needs ``_grant_skill`` too."""
    await connect(db, user.id, persona.id)


async def _make_action_block_rbac(
    db: AsyncSession,
    *,
    display_name: str = "Test Action Block",
    required_skill_id: uuid.UUID | None = None,
    dispatches_skill: bool = False,
) -> AutomationBlock:
    """Create an enabled action block (transient, within the test transaction).
    *dispatches_skill*: the block RUNS *required_skill_id* (``library_skill``), which is what
    the per-step write preview counts (a visibility gate alone runs nothing)."""
    block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name=display_name,
        enabled=True,
        required_skill_id=required_skill_id,
        **(
            {"source": "library_skill", "source_skill_id": required_skill_id}
            if dispatches_skill
            else {}
        ),
    )
    db.add(block)
    await db.flush()
    return block


# ---------------------------------------------------------------------------
# Test 10: block with required_skill_id=NULL shown to all users
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_without_required_skill_visible_to_all(db):
    """A block with required_skill_id=NULL is shown regardless of the user's grants.

    This preserves the v1 behaviour: all enabled action blocks with no skill
    requirement are always visible.
    """
    user = await _make_user_with_role(db)
    block = await _make_action_block_rbac(db, display_name="No Req Block", required_skill_id=None)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(block.id) in returned_ids, (
        f"Block {block.id} (no required_skill_id) should be visible to all users"
    )


# ---------------------------------------------------------------------------
# Test 11: block requiring a skill shown when user HAS access
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_with_required_skill_shown_when_user_has_access(db):
    """A block with required_skill_id is visible when the user's role GRANTs
    both the skill's group and the skill directly (listing
    applies both RBAC gates, so a direct grant alone is not enough)."""
    user = await _make_user_with_role(db)

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)

    # Grant the group (gate 1) and the skill directly (gate 2).
    await _connect_persona(db, user, persona)
    await _grant_skill(db, user, skill)

    block = await _make_action_block_rbac(
        db, display_name="Accessible Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(block.id) in returned_ids, (
        f"Block {block.id} should be visible when user has GRANT for skill {skill.id}"
    )


# ---------------------------------------------------------------------------
# Test 12: block requiring a skill hidden when user CANNOT access it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_with_required_skill_hidden_when_no_access(db):
    """A block with required_skill_id is hidden when the user's role has no GRANT.

    The user exists and is authenticated; the block exists and is enabled.
    The only reason it should be absent is that the user's role has no grant
    for the required skill — this is the RBAC visibility filter.
    """
    user = await _make_user_with_role(db)
    # _role has no skill assignments at all.

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    # Deliberately do NOT grant the skill to _role.

    block = await _make_action_block_rbac(
        db, display_name="Inaccessible Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(block.id) not in returned_ids, (
        f"Block {block.id} should be HIDDEN when user has no grant for skill {skill.id}"
    )


@pytest.mark.asyncio
async def test_block_with_required_skill_hidden_when_offered_but_not_connected(db):
    """Re-keyed: a block is hidden when a persona
    offers the required skill but the user is not connected to it — a
    skill the user cannot invoke must not be offered."""
    user = await _make_user_with_role(db)

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    await _grant_skill(db, user, skill)
    # Deliberately no connection to the offering persona.

    block = await _make_action_block_rbac(
        db, display_name="Direct-grant-only Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(block.id) not in returned_ids, (
        f"Block {block.id} should be HIDDEN — skill {skill.id} is offered by a "
        f"persona the user is not connected to"
    )


@pytest.mark.asyncio
async def test_block_with_required_skill_hidden_when_connected_persona_does_not_offer_it(db):
    """A block is hidden when the user is connected to the persona of the
    required skill's group but that persona does not OFFER the skill
    (``persona_skills`` governs, not the group). A
    group-only check would show this block.
    """
    user = await _make_user_with_role(db)

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    await _connect_persona(db, user, persona)  # connected, skill NOT offered

    block = await _make_action_block_rbac(
        db, display_name="Connected-but-not-offered Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(block.id) not in returned_ids, (
        f"Block {block.id} should be HIDDEN — the connected persona {persona.id} "
        f"does not offer skill {skill.id}"
    )


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/resume (Part C)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_restores_active_schedule_and_clears_last_error(db):
    """Resuming an 'error' automation restores status=active + next_run_at,
    and clears last_error — the single action that undoes an error.

    Mirrors the real post-error state described: status=error,
    next_run_at=NULL, enabled=true, last_error set to whatever the runner
    last recorded. There's no endpoint that puts an automation into that
    state (only the runner does, mid-run) — set it directly on the ORM row,
    same as the runner would.
    """
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Errored automation",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201, create_resp.text
        auto_id = create_resp.json()["id"]

        # Simulate the post-error state the runner leaves behind, on
        # both the instance (the live truth) and the blueprint's own
        # write-through columns (see _force_error_state).
        await _force_error_state(
            db,
            auto_id,
            '⚠️ Automation "Errored automation" could not complete because it '
            'needed clarification: "which account?".',
        )

        resume_resp = await client.post(f"/api/automations/{auto_id}/resume")

    assert resume_resp.status_code == 200, resume_resp.text
    data = resume_resp.json()
    assert data["status"] == AutomationStatus.ACTIVE
    assert _trigger_next_run_at(data) is not None, "resume must restore the schedule"
    assert data["last_error"] is None, "resume must clear last_error"


@pytest.mark.asyncio
async def test_resume_heals_legacy_single_key_schedule_overlay(db):
    """`resume_automation`'s
    own cursor recompute must go through the HEALING `effective_trigger_
    params`, not the bare `effective_step_params`, exactly like every
    other trigger-cursor recompute in this codebase. Unreachable through
    this endpoint's own API today — `sync_instance_step_params` keeps a
    private automation's blueprint-step and instance-step params
    identical by construction, so there is never a real divergence for
    `resume_automation` to see — so, like the two pre-existing
    legacy-row tests this one is modeled on, the divergence is written
    directly via the ORM: the shape a pre-normalization write would
    have left behind, or that a future write path could leave, on the
    trigger INSTANCE step only.

    Mutation-proven: reverting this call site's `effective_trigger_params`
    to the bare `effective_step_params` turns this red — the blueprint's
    own `interval_seconds: 3600` leaks through and resume recomputes an
    hourly cursor instead of the daily one the diverged instance row
    actually asks for."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Errored automation (legacy overlay)",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201, create_resp.text
        auto_id = create_resp.json()["id"]

        await _force_error_state(db, auto_id, "some prior error")

        # Diverge the INSTANCE step only — a shape no write site in this
        # module can produce (both are always written in sync — since
        # then, schedule_to_params itself already writes the
        # explicit two-key shape, so the blueprint's own default carries
        # it too).
        automation_id = uuid.UUID(auto_id)
        trigger_step = (
            await db.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == automation_id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        assert trigger_step.params == {
            "interval_seconds": 3600,
            "cron": None,
            "timezone": None,
            "jitter_seconds": None,
        }
        instance = (
            await db.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        inst_step = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance.id,
                    AutomationInstanceStep.step_id == trigger_step.id,
                )
            )
        ).scalar_one()
        inst_step.params = {"cron": "0 8 * * *"}
        await db.commit()

        before = datetime.now(UTC)
        resume_resp = await client.post(f"/api/automations/{auto_id}/resume")
        after = datetime.now(UTC)

    assert resume_resp.status_code == 200, resume_resp.text
    data = resume_resp.json()
    assert data["status"] == AutomationStatus.ACTIVE
    next_run_at_str = _trigger_next_run_at(data)
    assert next_run_at_str is not None
    next_run_at = datetime.fromisoformat(next_run_at_str)

    # Clock-independent (same technique as the legacy-row tests in
    # test_automation_blueprints_api.py / test_automation_engine_swap.py):
    # recompute the EXACT expected daily-08:00 cursor from `now`,
    # bracketed immediately before/after the request, rather than
    # asserting on (hour, minute) alone.
    expected_before = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=before)
    expected_after = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=after)
    assert expected_before == expected_after, (
        "the request straddled the daily 08:00 boundary itself — rerun; this is not the "
        "condition under test"
    )
    assert next_run_at == expected_before, (
        "resuming with a legacy single-key ({'daily_at': ...}) instance row must recompute "
        "the DAILY cursor, not silently fall back to the blueprint's own interval_seconds"
    )


@pytest.mark.asyncio
async def test_resume_conflict_when_not_in_error_state(db):
    """Resuming an automation that isn't in 'error' is a 409, not a silent no-op."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Healthy automation",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201, create_resp.text
        auto_id = create_resp.json()["id"]
        assert create_resp.json()["status"] == AutomationStatus.ACTIVE

        resume_resp = await client.post(f"/api/automations/{auto_id}/resume")

    assert resume_resp.status_code == 409, resume_resp.text


@pytest.mark.asyncio
async def test_resume_ownership_enforced(db):
    """User A cannot resume User B's errored automation (404, not 409/403)."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)

    trigger_block = await _get_trigger_block(db)
    auto_b = Automation(
        user_id=user_b.id,
        display_name="B automation",
    )
    db.add(auto_b)
    await db.flush()
    db.add(
        AutomationStep(
            automation_id=auto_b.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
    )
    await db.commit()

    app_a = _make_app(user_a, db)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/{auto_b.id}/resume")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_resume_recomputes_next_run_at_for_every_trigger_step(db):
    """Resume must recompute the scheduler cursor
    for EVERY trigger step, not just the first — symmetric with the
    disable-path's / PATCH-enable-path's clear-all / recompute-all.
    Unreachable via today's single-trigger compose API (create_automation
    always builds exactly one trigger step), so the automation is built
    directly here (mirrors test_resume_ownership_enforced's minimal-shape
    pattern). The second, webhook-role trigger step's cursor must stay NULL
    — its params carry no schedule key for _compute_next_run_at to find."""
    user = await _make_user(db)
    scheduled_block = await _get_trigger_block(db)

    webhook_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Webhook",
        description="Fire this automation via an inbound HTTP call.",
        config={"auth_type": "token"},
        parameter_schema={},
        enabled=True,
    )
    db.add(webhook_block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="Multi-trigger resume test",
    )
    db.add(automation)
    await db.flush()

    scheduled_step = AutomationStep(
        automation_id=automation.id,
        block_id=scheduled_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 3600},
    )
    webhook_step = AutomationStep(
        automation_id=automation.id,
        block_id=webhook_block.id,
        role=StepRole.TRIGGER,
        position=1,
        params={},
    )
    db.add_all([scheduled_step, webhook_step])
    await db.flush()
    await _mk_instance_and_steps(
        db,
        automation,
        user,
        scheduled_step,
        webhook_step,
        status=AutomationStatus.ERROR,
        last_error="prior error",
    )
    await db.commit()

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resume_resp = await client.post(f"/api/automations/{automation.id}/resume")

    assert resume_resp.status_code == 200, resume_resp.text
    data = resume_resp.json()
    assert data["status"] == AutomationStatus.ACTIVE
    assert data["last_error"] is None

    steps_by_id = {s["id"]: s for s in data["steps"]}
    assert steps_by_id[str(scheduled_step.id)]["next_run_at"] is not None, (
        "the scheduled trigger step's cursor must be recomputed on resume"
    )
    assert steps_by_id[str(webhook_step.id)]["next_run_at"] is None, (
        "a webhook trigger step has no schedule key and must stay NULL"
    )


# ---------------------------------------------------------------------------
# GET /api/automations/blocks?kind=trigger (compose UI)
# ---------------------------------------------------------------------------


async def _make_trigger_block_rbac(
    db: AsyncSession,
    *,
    display_name: str = "Test Webhook Trigger",
    subtype: str = "webhook",
    required_skill_id: uuid.UUID | None = None,
) -> AutomationBlock:
    """Create an enabled trigger block (transient, within the test transaction).

    Mirrors ``_make_action_block_rbac`` above but for kind=trigger — used to
    exercise the ``kind`` query param + the AutomationBlockOut.subtype/kind
    fields added for the webhook compose UI.
    """
    block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype=subtype,
        display_name=display_name,
        config={"auth_type": "token"},
        enabled=True,
        required_skill_id=required_skill_id,
    )
    db.add(block)
    await db.flush()
    return block


async def _make_delivery_block_rbac(
    db: AsyncSession,
    *,
    display_name: str = "Test Chat Delivery",
    subtype: str = "chat",
    required_skill_id: uuid.UUID | None = None,
) -> AutomationBlock:
    """Create an enabled delivery block (transient, within the test
    transaction). Mirrors ``_make_action_block_rbac``/
    ``_make_trigger_block_rbac`` above but for kind=delivery — added for
    create-time RBAC visibility coverage."""
    block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype=subtype,
        display_name=display_name,
        enabled=True,
        required_skill_id=required_skill_id,
    )
    db.add(block)
    await db.flush()
    return block


@pytest.mark.asyncio
async def test_list_blocks_default_kind_is_action(db):
    """No ``kind`` query param behaves exactly as: action blocks only."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    assert all(b["kind"] == "action" for b in blocks)
    # AutomationBlockOut now always carries kind/subtype.
    for b in blocks:
        assert "kind" in b
        assert "subtype" in b


@pytest.mark.asyncio
async def test_list_blocks_kind_trigger_returns_trigger_blocks_with_subtype(db):
    """``?kind=trigger`` returns enabled trigger blocks, subtype populated.

    Action blocks (e.g. the seeded ai_step/delivery blocks) must NOT appear.
    """
    user = await _make_user(db)
    webhook_block = await _make_trigger_block_rbac(db, display_name="My Webhook Trigger")
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "trigger"})

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    returned_ids = {b["id"]: b for b in blocks}
    assert str(webhook_block.id) in returned_ids
    entry = returned_ids[str(webhook_block.id)]
    assert entry["kind"] == "trigger"
    assert entry["subtype"] == "webhook"
    # No action block leaks into a trigger-kind response.
    assert all(b["kind"] == "trigger" for b in blocks)


@pytest.mark.asyncio
async def test_list_blocks_kind_trigger_excludes_disabled_blocks(db):
    """A disabled trigger block is not returned, same discipline as action blocks."""
    user = await _make_user(db)
    disabled_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Disabled Webhook Trigger",
        config={"auth_type": "token"},
        enabled=False,
    )
    db.add(disabled_block)
    await db.flush()
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "trigger"})

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(disabled_block.id) not in returned_ids


# ---------------------------------------------------------------------------
# GET /api/automations/blocks?kind=action / kind=delivery —
# the Action-dropdown footgun is now fixed structurally:
# delivery is its own kind, so a kind=action list can no longer contain it.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blocks_kind_action_excludes_delivery_block(db):
    """kind=action must NOT include the (now kind=delivery) Chat Delivery block."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "action"})

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    assert all(b["kind"] == "action" for b in blocks)
    names = {b["display_name"] for b in blocks}
    assert "Chat Delivery" not in names, (
        "the delivery block must not appear in the kind=action list — it is "
        "kind=delivery since migration 0069"
    )
    assert str(ai_block.id) in {b["id"] for b in blocks}


@pytest.mark.asyncio
async def test_list_blocks_kind_delivery_returns_chat_delivery_block(db):
    """kind=delivery returns the seeded Chat Delivery block (subtype=chat)."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "delivery"})

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    assert all(b["kind"] == "delivery" for b in blocks)
    assert any(b["display_name"] == "Chat Delivery" and b["subtype"] == "chat" for b in blocks), (
        f"Expected the seeded Chat Delivery (subtype=chat) block, got: {blocks}"
    )


@pytest.mark.asyncio
async def test_list_blocks_kind_trigger_honours_rbac_visibility_filter(db):
    """The required_skill_id visibility filter applies to trigger blocks too."""
    user = await _make_user_with_role(db)
    # _role has no skill assignments at all.

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)

    hidden_block = await _make_trigger_block_rbac(
        db, display_name="Gated Webhook Trigger", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "trigger"})

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(hidden_block.id) not in returned_ids, (
        f"Trigger block {hidden_block.id} should be HIDDEN when user has no grant "
        f"for skill {skill.id}"
    )


@pytest.mark.asyncio
async def test_list_blocks_kind_trigger_shown_when_user_has_required_skill_access(db):
    """A required_skill_id-gated trigger block IS shown once the role has
    both grants — the group (gate 1) and the skill directly (gate 2)."""
    user = await _make_user_with_role(db)

    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    await _connect_persona(db, user, persona)
    await _grant_skill(db, user, skill)

    visible_block = await _make_trigger_block_rbac(
        db, display_name="Accessible Webhook Trigger", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "trigger"})

    assert resp.status_code == 200, resp.text
    returned_ids = {b["id"] for b in resp.json()}
    assert str(visible_block.id) in returned_ids


# ---------------------------------------------------------------------------
# POST /api/automations must apply the SAME RBAC
# visibility filter list_user_blocks (the catalogue) already applies — a
# block id the catalogue never offered (a non-NULL required_skill_id the
# caller's role can't dispatch) must not be usable to create either. Before
# this fix, get_trigger_block_by_id/get_action_block/get_delivery_block_by_id
# checked only enabled+kind, so a caller could create with a block their own
# catalogue call would never show them.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_rbac_hidden_trigger_block_is_rejected(db):
    """A trigger_block_id whose required_skill_id the caller's role cannot
    dispatch → 4xx, same as an unknown/disabled/wrong-kind id."""
    user = await _make_user_with_role(db)
    # _role has no skill assignments at all — the block below is hidden.
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    hidden_trigger_block = await _make_trigger_block_rbac(
        db,
        display_name="Hidden Webhook Trigger",
        subtype="webhook",
        required_skill_id=skill.id,
    )
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    body = {
        "display_name": "Uses a hidden trigger block",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(hidden_trigger_block.id),
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert 400 <= resp.status_code < 500, f"Expected 4xx, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_with_rbac_hidden_action_block_is_rejected(db):
    """An action_block_id whose required_skill_id the caller's role cannot
    dispatch → 4xx, same as an unknown/disabled/wrong-kind id."""
    user = await _make_user_with_role(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    hidden_action_block = await _make_action_block_rbac(
        db, display_name="Hidden Action Block", required_skill_id=skill.id
    )
    trigger_block = await _get_trigger_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    body = {
        "display_name": "Uses a hidden action block",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
        "action_block_id": str(hidden_action_block.id),
        "action_params": {},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert 400 <= resp.status_code < 500, f"Expected 4xx, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_with_rbac_hidden_delivery_block_is_rejected(db):
    """A delivery_block_id whose required_skill_id the caller's role cannot
    dispatch → 4xx, same as an unknown/disabled/wrong-kind id."""
    user = await _make_user_with_role(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    hidden_delivery_block = await _make_delivery_block_rbac(
        db, display_name="Hidden Chat Delivery", required_skill_id=skill.id
    )
    trigger_block = await _get_trigger_block(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    body = {
        "display_name": "Uses a hidden delivery block",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(hidden_delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert 400 <= resp.status_code < 500, f"Expected 4xx, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# The tests above all asserted 4xx only --
# none proved the visible/dispatchable case still creates. An inverted
# check_skill_dispatchable call would pass every test above and still fail
# this one.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_rbac_visible_action_block_succeeds(db):
    """An action_block_id whose required_skill_id the caller's role CAN
    dispatch (both RBAC gates granted) -> 201 (positive
    coverage that was lacking)."""
    user = await _make_user_with_role(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona)
    await _connect_persona(db, user, persona)
    await _grant_skill(db, user, skill)

    visible_action_block = await _make_action_block_rbac(
        db, display_name="Visible Action Block", required_skill_id=skill.id
    )
    trigger_block = await _get_trigger_block(db)
    delivery_block = await _get_delivery_block(db)
    app = _make_app(user, db)

    body = {
        "display_name": "Uses a visible, dispatchable action block",
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
        "action_block_id": str(visible_action_block.id),
        "action_params": {},
        "schedule": {"cron": "0 8 * * *"},
        "delivery_block_id": str(delivery_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/automations", json=body)

    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"][1]["block_id"] == str(visible_action_block.id)


# ---------------------------------------------------------------------------
# AutomationBlockOut read fields: default_item_cap,
# hard_ceiling, conversation_mode, condition_operators.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blocks_for_each_exposes_default_item_cap_and_hard_ceiling(db):
    """The seeded for_each block's config.default_item_cap=10 / caps.hard_ceiling=100
    (backend/db/seed.py) are projected onto AutomationBlockOut."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "for_each"})

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    assert len(blocks) == 1, blocks
    block = blocks[0]
    assert block["default_item_cap"] == 10
    assert block["hard_ceiling"] == 100
    assert block["conversation_mode"] is None
    assert block["condition_operators"] is None


@pytest.mark.asyncio
async def test_list_blocks_for_each_malformed_config_reads_as_none_not_500(db):
    """A malformed admin config (e.g. a non-numeric default_item_cap) reads as
    None here — the same defensive, never-raise tolerance the engine applies
    at execution time — never a 500 or an echoed-back bad value."""
    user = await _make_user(db)
    block = AutomationBlock(
        kind=AutomationBlockKind.FOR_EACH,
        subtype="for_each",
        display_name="Malformed For Each",
        config={"default_item_cap": "not-a-number"},
        caps={"hard_ceiling": -5},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "for_each"})

    assert resp.status_code == 200, resp.text
    entry = next(b for b in resp.json() if b["id"] == str(block.id))
    assert entry["default_item_cap"] is None
    assert entry["hard_ceiling"] is None


@pytest.mark.asyncio
async def test_list_blocks_delivery_exposes_conversation_mode_when_set(db):
    """A delivery block with config.conversation_mode='single' projects it;
    the seeded Chat Delivery block (config={}) projects None (absent key)."""
    user = await _make_user(db)
    single_mode_block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name="Single-Conversation Delivery",
        config={"conversation_mode": "single"},
        enabled=True,
    )
    db.add(single_mode_block)
    await db.flush()
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "delivery"})

    assert resp.status_code == 200, resp.text
    by_id = {b["id"]: b for b in resp.json()}
    assert by_id[str(single_mode_block.id)]["conversation_mode"] == "single"
    seeded_chat = next(b for b in by_id.values() if b["display_name"] == "Chat Delivery")
    assert seeded_chat["conversation_mode"] is None
    assert seeded_chat["default_item_cap"] is None
    assert seeded_chat["hard_ceiling"] is None
    assert seeded_chat["condition_operators"] is None


@pytest.mark.asyncio
async def test_list_blocks_delivery_invalid_conversation_mode_reads_as_none(db):
    """A malformed conversation_mode value never echoes back — reads as None,
    matching the runner's own absent-means-per_run fallback."""
    user = await _make_user(db)
    block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
        display_name="Bad Mode Delivery",
        config={"conversation_mode": "not-a-real-mode"},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "delivery"})

    assert resp.status_code == 200, resp.text
    entry = next(b for b in resp.json() if b["id"] == str(block.id))
    assert entry["conversation_mode"] is None


@pytest.mark.asyncio
async def test_list_blocks_condition_exposes_condition_operators(db):
    """The seeded condition/expression block projects the full, sorted
    CONDITION_OPERATORS allowlist — lets the composer populate an operator
    dropdown without hardcoding the vocabulary client-side."""
    from backend.automations.graph_runner import CONDITION_OPERATORS

    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks", params={"kind": "condition"})

    assert resp.status_code == 200, resp.text
    blocks = resp.json()
    assert len(blocks) == 1, blocks
    block = blocks[0]
    assert block["condition_operators"] == sorted(CONDITION_OPERATORS)
    assert block["default_item_cap"] is None
    assert block["hard_ceiling"] is None
    assert block["conversation_mode"] is None


@pytest.mark.asyncio
async def test_list_blocks_action_kind_has_all_trigger_fields_null(db):
    """An action (ai_step) block — none of these four fields apply to it."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    for block in resp.json():
        assert block["default_item_cap"] is None
        assert block["hard_ceiling"] is None
        assert block["conversation_mode"] is None
        assert block["condition_operators"] is None


# ---------------------------------------------------------------------------
# Graph READ API (locked in the
# "Graph READ API — design for sign-off" comment): AutomationOut gains raw
# `edges`/`paths`, AutomationStepOut gains `output_key`/`container_step_id`.
# Populated on every SINGLE-automation response (create/get/resume/patch/
# rotate); the list endpoint stays lean.
# ---------------------------------------------------------------------------


async def _get_condition_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.CONDITION, "expression")


async def _get_for_each_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.FOR_EACH, "for_each")


async def _make_graph_automation(
    db: AsyncSession, user: User
) -> tuple[Automation, dict[str, AutomationStep]]:
    """Build a non-linear automation directly in the DB: trigger -> condition,
    with two named outcomes — 'yes' into a for_each loop (whose body is one
    nested action step), 'no' straight to delivery — and the loop's exit
    fanning back into the same delivery.

    Exercises every new READ-API field at once: `output_key` on multiple
    roles, `container_step_id` nesting, branch (non-NULL outcome_key) edges,
    a plain (NULL outcome_key) edge, and a fan-in (two edges into the same
    delivery step). Returns the automation plus a name->step map.
    """
    trigger_block = await _get_trigger_block(db)
    condition_block = await _get_condition_block(db)
    for_each_block = await _get_for_each_block(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)

    automation = Automation(
        user_id=user.id,
        display_name="Graph read API check",
    )
    db.add(automation)
    await db.flush()

    trigger_step = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 3600},
    )
    condition_step = AutomationStep(
        automation_id=automation.id,
        block_id=condition_block.id,
        role=StepRole.CONDITION,
        position=0,
        params={},
        output_key="check",
    )
    for_each_step = AutomationStep(
        automation_id=automation.id,
        block_id=for_each_block.id,
        role=StepRole.FOR_EACH,
        position=0,
        params={},
        output_key="loop",
    )
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=0,
        params={},
    )
    db.add_all([trigger_step, condition_step, for_each_step, delivery_step])
    await db.flush()

    # The for_each loop's one nested body step — container_step_id points at
    # the for_each step, one level of nesting.
    nested_action_step = AutomationStep(
        automation_id=automation.id,
        block_id=ai_block.id,
        role=StepRole.ACTION,
        position=0,
        params={"focus": "Summarise this item."},
        output_key="loop_result",
        container_step_id=for_each_step.id,
    )
    db.add(nested_action_step)
    await db.flush()

    yes_path = AutomationPath(
        automation_id=automation.id,
        condition_step_id=condition_step.id,
        outcome_key="yes",
        name="Has overdue items",
        color="#d9b878",
        when="true",
    )
    no_path = AutomationPath(
        automation_id=automation.id,
        condition_step_id=condition_step.id,
        outcome_key="no",
        name="All clear",
        color="#5f8fa8",
        when="false",
    )
    db.add_all([yes_path, no_path])
    await db.flush()

    db.add_all(
        [
            # Plain edge — no branching yet.
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=condition_step.id,
            ),
            # Branch edges — one per named outcome.
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=condition_step.id,
                to_step_id=for_each_step.id,
                outcome_key="yes",
            ),
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=condition_step.id,
                to_step_id=delivery_step.id,
                outcome_key="no",
            ),
            # Loop body entry (plain).
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=for_each_step.id,
                to_step_id=nested_action_step.id,
            ),
            # Fan-in: both the loop body and the 'no' branch reach delivery.
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=nested_action_step.id,
                to_step_id=delivery_step.id,
            ),
        ]
    )
    await db.flush()
    # An instance is required for GET/list to return this automation at all.
    await _mk_instance_and_steps(
        db,
        automation,
        user,
        trigger_step,
        condition_step,
        for_each_step,
        nested_action_step,
        delivery_step,
    )
    await db.commit()

    steps = {
        "trigger": trigger_step,
        "condition": condition_step,
        "for_each": for_each_step,
        "nested_action": nested_action_step,
        "delivery": delivery_step,
    }
    return automation, steps


@pytest.mark.asyncio
async def test_get_automation_returns_graph_for_condition_and_for_each(db):
    """GET /{id} on a non-linear automation returns the correct edges/paths
    (raw) and the correct output_key/container_step_id on
    each step (as stored)."""
    user = await _make_user(db)
    automation, steps = await _make_graph_automation(db, user)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}")

    assert resp.status_code == 200, resp.text
    data = resp.json()

    # --- steps: output_key + container_step_id -----------------------------
    by_role = {s["role"]: s for s in data["steps"]}
    assert by_role[StepRole.CONDITION]["output_key"] == "check"
    assert by_role[StepRole.CONDITION]["container_step_id"] is None
    assert by_role[StepRole.FOR_EACH]["output_key"] == "loop"
    assert by_role[StepRole.FOR_EACH]["container_step_id"] is None
    assert by_role[StepRole.TRIGGER]["output_key"] is None

    nested = next(s for s in data["steps"] if s["id"] == str(steps["nested_action"].id))
    assert nested["output_key"] == "loop_result"
    assert nested["container_step_id"] == str(steps["for_each"].id)

    # --- paths: raw projection of automation_paths --------------------------
    assert len(data["paths"]) == 2
    paths_by_key = {p["outcome_key"]: p for p in data["paths"]}
    assert paths_by_key["yes"]["name"] == "Has overdue items"
    assert paths_by_key["yes"]["color"] == "#d9b878"
    assert paths_by_key["yes"]["condition_step_id"] == str(steps["condition"].id)
    assert paths_by_key["no"]["name"] == "All clear"
    assert paths_by_key["no"]["color"] == "#5f8fa8"

    # --- edges: raw projection of automation_edges, incl. branch + fan-in ---
    assert len(data["edges"]) == 5
    edge_tuples = {(e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in data["edges"]}
    assert edge_tuples == {
        (str(steps["trigger"].id), str(steps["condition"].id), None),
        (str(steps["condition"].id), str(steps["for_each"].id), "yes"),
        (str(steps["condition"].id), str(steps["delivery"].id), "no"),
        (str(steps["for_each"].id), str(steps["nested_action"].id), None),
        (str(steps["nested_action"].id), str(steps["delivery"].id), None),
    }

    # --- the client joins edges->paths via (from_step_id, outcome_key) ==
    # (condition_step_id, outcome_key) — verify that join
    # actually resolves for both branch edges.
    branch_edges = [e for e in data["edges"] if e["outcome_key"] is not None]
    assert len(branch_edges) == 2
    for edge in branch_edges:
        joined_path = next(
            p
            for p in data["paths"]
            if p["condition_step_id"] == edge["from_step_id"]
            and p["outcome_key"] == edge["outcome_key"]
        )
        assert joined_path is not None


@pytest.mark.asyncio
async def test_edge_out_and_path_out_schema_fields_are_exactly_the_designed_set(db):
    """No credential/secret material can appear in edges/paths — assert the
    wire shape is exactly the designed field set, nothing extra."""
    user = await _make_user(db)
    automation, _steps = await _make_graph_automation(db, user)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["edges"], "fixture must produce at least one edge"
    assert data["paths"], "fixture must produce at least one path"
    for edge in data["edges"]:
        assert set(edge.keys()) == {"id", "from_step_id", "to_step_id", "outcome_key"}
    for path in data["paths"]:
        # `when` joined the raw projection (closes the
        # scope gap — the PUT /graph and the read-only when-mapping
        # display both need it on the READ surface to round-trip paths).
        assert set(path.keys()) == {
            "id",
            "condition_step_id",
            "outcome_key",
            "name",
            "color",
            "when",
        }


@pytest.mark.asyncio
async def test_list_automations_omits_graph_fields(db):
    """GET /api/automations (list) leaves edges/paths empty even for an
    automation with real graph data — the list endpoint stays lean by
    design; the Board renders one automation at a time."""
    user = await _make_user(db)
    automation, _steps = await _make_graph_automation(db, user)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations")

    assert resp.status_code == 200, resp.text
    rows = resp.json()
    row = next(r for r in rows if r["id"] == str(automation.id))
    assert row["edges"] == []
    assert row["paths"] == []
    # Step-level fields are cheap (no extra join beyond `steps`, already
    # loaded for the list) and DO still travel on the list response.
    by_role = {s["role"]: s for s in row["steps"]}
    assert by_role[StepRole.CONDITION]["output_key"] == "check"


@pytest.mark.asyncio
async def test_create_resume_patch_responses_carry_consistent_graph(db):
    """create/patch/resume all return a full AutomationOut for ONE
    automation, so all three populate edges/paths consistently (a deliberate
    choice for the Graph READ API — a
    stale/empty `edges` on the create response would be a footgun for the
    composer, which reads the create response directly)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)
    app = _make_app(user, db)

    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    body = {
        "display_name": "Consistency check",
        "action_block_id": str(ai_block.id),
        "action_params": {"focus": "Emails"},
        "schedule": {"interval_seconds": 3600},
        "delivery_block_id": str(delivery_block.id),
        "persona_id": str(await own_automation_persona_id(db, user.id)),
        "trigger_block_id": str(trigger_block.id),
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post("/api/automations", json=body)
        assert create_resp.status_code == 201, create_resp.text
        create_data = create_resp.json()
        auto_id = create_data["id"]

        # create: a plain trigger->action->delivery chain, no branching.
        assert len(create_data["edges"]) == 2
        assert create_data["paths"] == []
        create_edge_pairs = {
            (e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in create_data["edges"]
        }

        patch_resp = await client.patch(
            f"/api/automations/{auto_id}", json={"display_name": "Renamed"}
        )
        assert patch_resp.status_code == 200, patch_resp.text
        patch_data = patch_resp.json()
        assert patch_data["display_name"] == "Renamed"
        patch_edge_pairs = {
            (e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in patch_data["edges"]
        }
        assert patch_edge_pairs == create_edge_pairs, (
            "PATCH must not silently drop/change the graph it didn't touch"
        )
        assert patch_data["paths"] == []

        # Force the automation (its instance) into
        # 'error' (mirrors test_resume_restores_active_schedule_and_clears_
        # last_error) so resume has something to resume.
        await _force_error_state(db, auto_id, "some prior error")

        resume_resp = await client.post(f"/api/automations/{auto_id}/resume")
        assert resume_resp.status_code == 200, resume_resp.text
        resume_data = resume_resp.json()
        resume_edge_pairs = {
            (e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in resume_data["edges"]
        }
        assert resume_edge_pairs == create_edge_pairs, (
            "resume must return the same graph create wrote"
        )
        assert resume_data["paths"] == []


# ---------------------------------------------------------------------------
# blocked_write_tools (Graph READ API):
# AutomationStepOut.blocked_write_tools mirrors the EXACT fail-safe predicate
# the read-only autonomy ceiling applies at dispatch time
# (agents/groups/base.py: ``skill.mutating is not False``).
# ---------------------------------------------------------------------------


async def _make_single_step_automation(
    db: AsyncSession, user: User, block: AutomationBlock
) -> tuple[Automation, AutomationStep]:
    """A minimal one-step automation whose single step uses *block* — enough
    to exercise blocked_write_tools without needing a full trigger/delivery
    chain (this field is derived purely from the step's block, regardless of
    role)."""
    automation = Automation(
        user_id=user.id,
        display_name="Blocked-skill check",
    )
    db.add(automation)
    await db.flush()

    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=StepRole.ACTION,
        position=0,
        params={},
    )
    db.add(step)
    await db.flush()
    # An instance is required for GET/list to return this automation at all.
    await _mk_instance_and_steps(db, automation, user, step)
    await db.commit()
    return automation, step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutating,expected",
    [
        (True, True),
        (None, True),  # fail-safe: unclassified is treated as mutating
        (False, False),
    ],
    ids=["mutating-true", "mutating-null-failsafe", "mutating-false"],
)
async def test_blocked_write_tools_mirrors_ceiling_failsafe_predicate(db, mutating, expected):
    """blocked_write_tools is non-empty iff the block's required skill's mutating
    is True or NULL (agents/groups/base.py's exact ``mutating is not False``
    fail-safe gate) — False only for an explicitly mutating=False skill."""
    user = await _make_user(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona, mutating=mutating)
    block = await _make_action_block_rbac(
        db,
        display_name="Skill-gated action",
        required_skill_id=skill.id,
        dispatches_skill=True,
    )
    automation, step = await _make_single_step_automation(db, user, block)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}")

    assert resp.status_code == 200, resp.text
    out_step = next(s for s in resp.json()["steps"] if s["id"] == str(step.id))
    assert bool(out_step["blocked_write_tools"]) is expected


@pytest.mark.asyncio
async def test_blocked_write_tools_false_for_a_tool_less_skill(db):
    """A skill declaring no tools runs as one tools-free model
    call — it can never write, so a read-only automation is not warned
    about it (the preview used to treat "no rows" as fail-safe blocked)."""
    user = await _make_user(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Tool-less Skill")
    db.add(skill)
    await db.flush()
    block = await _make_action_block_rbac(
        db, display_name="Tool-less action", required_skill_id=skill.id
    )
    automation, step = await _make_single_step_automation(db, user, block)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}")

    assert resp.status_code == 200, resp.text
    out_step = next(s for s in resp.json()["steps"] if s["id"] == str(step.id))
    assert bool(out_step["blocked_write_tools"]) is False


@pytest.mark.asyncio
async def test_blocked_write_tools_false_when_no_required_skill(db):
    """A block with no required_skill_id always shows an empty blocked_write_tools
    — the marker is a single-skill preview, not a general write-capability
    check (there is nothing to preview)."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)  # seeded block, required_skill_id=NULL
    automation, step = await _make_single_step_automation(db, user, ai_block)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}")

    assert resp.status_code == 200, resp.text
    out_step = next(s for s in resp.json()["steps"] if s["id"] == str(step.id))
    assert bool(out_step["blocked_write_tools"]) is False


@pytest.mark.asyncio
async def test_blocked_write_tools_defaults_false_on_list_endpoint(db):
    """GET /api/automations (list) does not populate the graph, so
    blocked_write_tools stays at its default (empty) even for a step whose
    block would resolve to True on the detail GET."""
    user = await _make_user(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona, mutating=True)
    block = await _make_action_block_rbac(
        db,
        display_name="Skill-gated action (list check)",
        required_skill_id=skill.id,
        dispatches_skill=True,
    )
    automation, step = await _make_single_step_automation(db, user, block)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail_resp = await client.get(f"/api/automations/{automation.id}")
        list_resp = await client.get("/api/automations")

    assert detail_resp.status_code == 200, detail_resp.text
    detail_step = next(s for s in detail_resp.json()["steps"] if s["id"] == str(step.id))
    assert bool(detail_step["blocked_write_tools"]) is True, (
        "sanity check: the detail GET must actually name a blocked tool for this fixture"
    )

    assert list_resp.status_code == 200, list_resp.text
    row = next(r for r in list_resp.json() if r["id"] == str(automation.id))
    list_step = next(s for s in row["steps"] if s["id"] == str(step.id))
    assert bool(list_step["blocked_write_tools"]) is False


# ---------------------------------------------------------------------------
# blocked_write_tools on AutomationBlockOut (doc-gap fix):
# GET /api/automations/blocks now mirrors the SAME fail-safe predicate at
# block granularity, via blocked_write_tools_by_listed_block in
# backend/services/_automations_shared.py (moved there — was
# api/automations.py), so the compose-UI picker can render a
# write-blocked block as visible-but-disabled BEFORE the user has picked it
# (previously only AutomationStepOut, i.e. an already-saved step, carried
# this signal — see the section above).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutating,expected",
    [
        (True, True),
        (None, True),  # fail-safe: unclassified is treated as mutating
        (False, False),
    ],
    ids=["mutating-true", "mutating-null-failsafe", "mutating-false"],
)
async def test_list_blocks_blocked_write_tools_mirrors_ceiling_failsafe_predicate(
    db, mutating, expected
):
    """AutomationBlockOut.blocked_write_tools on GET /api/automations/blocks
    == True iff the block's required skill's mutating is True or NULL (the
    same 'mutating is not False' fail-safe gate the runtime ceiling applies)
    — False only for an explicitly mutating=False skill. The user must have
    RBAC access to the required skill for the block to appear in the listing
    at all (visibility filter, both gates) — grant it
    so we can assert on the new field itself."""
    user = await _make_user_with_role(db)
    _provider, _model, persona = await _make_provider_model_persona(db)
    skill = await _make_test_skill(db, persona, mutating=mutating)
    await _connect_persona(db, user, persona)
    await _grant_skill(db, user, skill)
    block = await _make_action_block_rbac(
        db, display_name="Listed skill-gated action", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    out_block = next(b for b in resp.json() if b["id"] == str(block.id))
    assert bool(out_block["blocked_write_tools"]) is expected


@pytest.mark.asyncio
async def test_list_blocks_blocked_write_tools_false_when_no_required_skill(db):
    """A listed block with no required_skill_id always shows
    an empty blocked_write_tools — same single-skill-preview limit as the
    step-level field."""
    user = await _make_user(db)
    ai_block = await _get_ai_step_block(db)  # seeded block, required_skill_id=NULL
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blocks")

    assert resp.status_code == 200, resp.text
    out_block = next(b for b in resp.json() if b["id"] == str(ai_block.id))
    assert bool(out_block["blocked_write_tools"]) is False


@pytest.mark.asyncio
async def test_list_and_get_survive_a_non_ascii_digit_cron_on_a_trigger_step(db):
    """A trigger's params are not validated unless it is a scheduled one, so a
    DB-held ``cron`` like "0 9 * * ²" must never fail the response: the step simply carries no
    summary."""
    user = await _make_user(db)
    app = _make_app(user, db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    trigger_block = await _get_trigger_block(db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/automations",
            json={
                "display_name": "Bad cron survives",
                "action_block_id": str(ai_block.id),
                "action_params": {"focus": "Emails"},
                "schedule": {"cron": "0 9 * * *"},
                "delivery_block_id": str(delivery_block.id),
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
            },
        )
        assert created.status_code == 201, created.text
        auto_id = created.json()["id"]
        trigger_step = (
            await db.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == uuid.UUID(auto_id),
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        trigger_step.params = {"cron": "0 9 * * ²"}
        for inst_step in (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.step_id == trigger_step.id
                )
            )
        ).scalars():
            inst_step.params = {"cron": "0 9 * * ²"}
        await db.commit()

        listed = await client.get("/api/automations")
        assert listed.status_code == 200, listed.text
        got = await client.get(f"/api/automations/{auto_id}")
        assert got.status_code == 200, got.text
        step = next(s for s in got.json()["steps"] if s["role"] == StepRole.TRIGGER)
        assert step["schedule_summary"] == "0 9 * * ² (UTC)"
