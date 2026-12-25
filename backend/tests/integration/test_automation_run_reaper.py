"""Integration tests for the automation_runs reaper.

Target: ``backend.services.automation_runs_reaper.reap_stale_automation_runs()``,
called from ``backend/main.py``'s ``_automation_run_reaper`` background
loop (untested here — a thin ``while True: sleep; call`` wrapper with no
branching of its own, same posture the conversation-retention reaper's own
test file (``test_conversation_reaper.py``) takes toward its loop).

Covers:
  1. A ``running`` row older than ``AUTOMATION_RUN_STALE_AFTER_SECONDS`` is
     closed: ``status='error'``, the fixed error text, ``finished_at`` set.
  2. A ``running`` row younger than the threshold is left untouched.
  3. An already-closed row (``status='success'``, old ``started_at``) is
     left untouched — the reaper only ever touches ``running`` rows.
  4. The reaper never touches the owning ``automation_instances`` row's
     ``status``/``next_run_at`` — a stuck run says nothing about the
     instance's schedule (per the reaper's own docstring).

The harness mirrors ``test_branch_from_run.py``/``test_conversation_reaper.py``
(session-scoped migrated schema + per-test rolled-back transactional
session, via the ``_current_test_session`` seam).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import AUTOMATION_RUN_STALE_AFTER_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.identity import User
from backend.services.automation_runs_reaper import (
    STALE_AUTOMATION_RUN_ERROR,
    reap_stale_automation_runs,
)
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional session — rolled back after each test.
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


async def _make_instance(db: AsyncSession, user: User) -> AutomationInstance:
    automation = Automation(user_id=user.id, display_name="Daily Digest")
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
    return instance


async def _make_run(
    db: AsyncSession,
    instance: AutomationInstance,
    *,
    status: AutomationRunStatus,
    started_at: datetime,
) -> AutomationRun:
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=status,
        started_at=started_at,
    )
    db.add(run)
    await db.flush()
    return run


def _stale_started_at() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=AUTOMATION_RUN_STALE_AFTER_SECONDS + 60)


def _fresh_started_at() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=60)


# ===========================================================================
# 1. A stale `running` row is closed
# ===========================================================================


@pytest.mark.asyncio
async def test_stale_running_run_is_closed_as_error(db: AsyncSession):
    user = await _make_role_user(db)
    instance = await _make_instance(db, user)
    run = await _make_run(
        db, instance, status=AutomationRunStatus.RUNNING, started_at=_stale_started_at()
    )
    await db.commit()

    closed = await reap_stale_automation_runs()
    assert closed == 1

    await db.refresh(run)
    assert run.status == AutomationRunStatus.ERROR
    assert run.error == STALE_AUTOMATION_RUN_ERROR
    assert run.finished_at is not None


# ===========================================================================
# 2. A fresh `running` row is left untouched
# ===========================================================================


@pytest.mark.asyncio
async def test_fresh_running_run_is_untouched(db: AsyncSession):
    user = await _make_role_user(db)
    instance = await _make_instance(db, user)
    run = await _make_run(
        db, instance, status=AutomationRunStatus.RUNNING, started_at=_fresh_started_at()
    )
    await db.commit()

    closed = await reap_stale_automation_runs()
    assert closed == 0

    await db.refresh(run)
    assert run.status == AutomationRunStatus.RUNNING
    assert run.error is None
    assert run.finished_at is None


# ===========================================================================
# 3. An already-closed row (old started_at, non-`running` status) is left alone
# ===========================================================================


@pytest.mark.asyncio
async def test_already_closed_stale_run_is_untouched(db: AsyncSession):
    user = await _make_role_user(db)
    instance = await _make_instance(db, user)
    run = await _make_run(
        db, instance, status=AutomationRunStatus.SUCCESS, started_at=_stale_started_at()
    )
    await db.commit()

    closed = await reap_stale_automation_runs()
    assert closed == 0

    await db.refresh(run)
    assert run.status == AutomationRunStatus.SUCCESS
    assert run.error is None
    assert run.finished_at is None


# ===========================================================================
# 4. The owning instance's status/next_run_at are never touched
# ===========================================================================


@pytest.mark.asyncio
async def test_reaper_never_touches_the_owning_instance(db: AsyncSession):
    user = await _make_role_user(db)
    instance = await _make_instance(db, user)
    await _make_run(
        db, instance, status=AutomationRunStatus.RUNNING, started_at=_stale_started_at()
    )
    await db.commit()

    closed = await reap_stale_automation_runs()
    assert closed == 1

    result = await db.execute(
        select(AutomationInstance).where(AutomationInstance.id == instance.id)
    )
    reloaded = result.scalar_one()
    assert reloaded.status == AutomationStatus.ACTIVE
    assert reloaded.enabled is True


# ===========================================================================
# 5. Each reaped run is announced to its owner
# ===========================================================================


@pytest.mark.asyncio
async def test_each_reaped_run_is_announced_to_its_owner_after_the_commit(db: AsyncSession):
    from backend.turns import get_turn_runner, set_turn_runner

    class Spy:
        def __init__(self) -> None:
            self.published: list[tuple[uuid.UUID, dict]] = []

        def publish_user(self, user_id, frame, *, exclude=None) -> None:
            self.published.append((user_id, frame))

    user = await _make_role_user(db)
    instance = await _make_instance(db, user)
    stale = await _make_run(
        db, instance, status=AutomationRunStatus.RUNNING, started_at=_stale_started_at()
    )
    await _make_run(
        db, instance, status=AutomationRunStatus.RUNNING, started_at=_fresh_started_at()
    )
    await db.commit()

    spy = Spy()
    previous = get_turn_runner()
    set_turn_runner(spy)
    try:
        assert await reap_stale_automation_runs() == 1
    finally:
        set_turn_runner(previous)

    assert spy.published == [
        (
            user.id,
            {
                "type": "automation_run_state",
                "instance_id": str(instance.id),
                "run_id": str(stale.id),
                "status": "error",
            },
        )
    ]
