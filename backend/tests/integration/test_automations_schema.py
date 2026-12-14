"""Integration tests for the Automations schema.

Covers:
  - Insert a block, an automation, and steps; assert ORM relationships load.
  - FK cascade: deleting an automation cascades to its steps.
  - FK restrict: deleting a block referenced by a step raises IntegrityError.
  - CHECK constraints: invalid kind / status / role / max_autonomy are rejected.

NOTE: these tests were written correct-by-construction; pytest was NOT run in
the sandbox.  Run ``pytest backend/tests/integration/test_automations_schema.py``
to verify.
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    MaxAutonomy,
    StepRole,
)
from backend.db.models.automations import Automation, AutomationBlock, AutomationStep
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    """Per-test async session that always rolls back, so tests are isolated."""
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


async def _make_user(db: AsyncSession) -> User:
    """Seed a role + user and return the user (prerequisite for automations)."""
    await db.flush()
    user = User(
        email=f"auto-test-{uuid.uuid4()}@example.com",
        display_name="Automation Tester",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


def _make_block(kind: str = AutomationBlockKind.TRIGGER, **kwargs) -> AutomationBlock:
    return AutomationBlock(
        kind=kind,
        subtype="scheduled",
        display_name="Every morning",
        config={"cron": "0 9 * * *"},
        parameter_schema={"timezone": {"type": "string"}},
        caps={"max_runs_per_day": 5},
        max_autonomy=None,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Happy-path: relationships load correctly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_automation_step_relationships(db: AsyncSession) -> None:
    """Insert a block, an automation with two steps, assert relationships resolve."""
    user = await _make_user(db)

    block = _make_block(kind=AutomationBlockKind.TRIGGER)
    db.add(block)
    await db.flush()

    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Summarise inbox",
        config={},
        parameter_schema={"prompt": {"type": "string"}},
        caps={},
        max_autonomy=MaxAutonomy.READ_ONLY,
    )
    db.add(action_block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="Morning briefing",
    )
    db.add(automation)
    await db.flush()

    step_trigger = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"timezone": "UTC"},
    )
    step_action = AutomationStep(
        automation_id=automation.id,
        block_id=action_block.id,
        role=StepRole.ACTION,
        position=0,
        params={"prompt": "Summarise my unread emails"},
    )
    db.add_all([step_trigger, step_action])
    await db.flush()

    # Expire and reload to verify DB state + relationships.
    await db.refresh(automation)
    await db.refresh(step_trigger)
    await db.refresh(step_action)

    assert step_trigger.automation_id == automation.id
    assert step_trigger.block_id == block.id
    assert step_trigger.role == StepRole.TRIGGER
    assert step_action.role == StepRole.ACTION
    assert step_action.params == {"prompt": "Summarise my unread emails"}

    # block → steps reverse relationship (eager-load the relationship inside the
    # async context — a bare refresh doesn't load relationships, and iterating a
    # lazy one outside greenlet raises MissingGreenlet).
    await db.refresh(block, attribute_names=["steps"])
    step_ids = {s.id for s in block.steps}
    assert step_trigger.id in step_ids


# ---------------------------------------------------------------------------
# FK CASCADE: deleting the automation removes its steps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cascade_delete_automation_removes_steps(db: AsyncSession) -> None:
    user = await _make_user(db)

    block = _make_block()
    db.add(block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="To be deleted",
    )
    db.add(automation)
    await db.flush()

    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={},
    )
    db.add(step)
    await db.flush()
    step_id = step.id

    await db.delete(automation)
    await db.flush()

    # Step should be gone via CASCADE.
    result = await db.execute(
        text("SELECT id FROM automation_steps WHERE id = :id"),
        {"id": str(step_id)},
    )
    assert result.fetchone() is None, "Step should have been cascade-deleted"


# ---------------------------------------------------------------------------
# FK RESTRICT: deleting a block in use raises IntegrityError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restrict_delete_block_in_use(db: AsyncSession) -> None:
    user = await _make_user(db)

    block = _make_block()
    db.add(block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="Uses block",
    )
    db.add(automation)
    await db.flush()

    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={},
    )
    db.add(step)
    await db.flush()

    # Attempting to delete the referenced block should be RESTRICTED.
    with pytest.raises(IntegrityError):
        await db.execute(
            text("DELETE FROM automation_blocks WHERE id = :id"),
            {"id": str(block.id)},
        )
        await db.flush()


# ---------------------------------------------------------------------------
# CHECK constraints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_block_kind_rejected(db: AsyncSession) -> None:
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_blocks "
                "(id, kind, subtype, display_name, config, parameter_schema, caps, enabled) "
                "VALUES (gen_random_uuid(), 'bad_kind', 'x', 'X', '{}', '{}', '{}', true)"
            )
        )
        await db.flush()


@pytest.mark.asyncio
async def test_invalid_automation_instance_status_rejected(db: AsyncSession) -> None:
    """``automations.status`` was dropped (migration 0094) —
    the CHECK constraint that used to live on the blueprint now lives on
    ``automation_instances.status`` (``ck_automation_instances_status``),
    the sole source of an automation's lifecycle state ."""
    user = await _make_user(db)
    automation = Automation(user_id=user.id, display_name="bad")
    db.add(automation)
    await db.flush()
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_instances "
                "(id, blueprint_id, user_id, enabled, status) "
                "VALUES (gen_random_uuid(), :bid, :uid, true, 'running')"
            ),
            {"bid": str(automation.id), "uid": str(user.id)},
        )
        await db.flush()


@pytest.mark.asyncio
async def test_invalid_step_role_rejected(db: AsyncSession) -> None:
    user = await _make_user(db)

    block = _make_block()
    db.add(block)
    await db.flush()

    automation = Automation(
        user_id=user.id,
        display_name="X",
    )
    db.add(automation)
    await db.flush()

    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_steps "
                "(id, automation_id, block_id, role, position, params) "
                "VALUES (gen_random_uuid(), :aid, :bid, 'bad_role', 0, '{}')"
            ),
            {"aid": str(automation.id), "bid": str(block.id)},
        )
        await db.flush()


@pytest.mark.asyncio
async def test_invalid_max_autonomy_rejected(db: AsyncSession) -> None:
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_blocks "
                "(id, kind, subtype, display_name, config, parameter_schema, caps, "
                " enabled, max_autonomy) "
                "VALUES (gen_random_uuid(), 'action', 'ai_step', 'X', '{}', '{}', '{}', "
                "        true, 'full_auto')"
            )
        )
        await db.flush()


@pytest.mark.asyncio
async def test_null_max_autonomy_accepted(db: AsyncSession) -> None:
    """NULL max_autonomy is valid for trigger/condition blocks."""
    block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="scheduled",
        display_name="Trigger block",
        config={},
        parameter_schema={},
        caps={},
        max_autonomy=None,
    )
    db.add(block)
    await db.flush()  # Should not raise.
    assert block.id is not None
