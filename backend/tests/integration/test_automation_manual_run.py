"""Integration tests for POST /api/automations/{id}/run — "Run now".

Two groups, mirroring the split already used in the test suite
(test_llm_call_hygiene.py's own note on the same tension):

  A. HTTP endpoint contract — ownership, status codes, response shape. Uses
     the same rolled-back transactional `db` fixture as test_automations_api.py,
     with `backend.api.automations.start_manual_run` mocked so these tests
     don't depend on real background execution or a live Postgres advisory
     lock. Covers: ownership (404), happy path (202 + correct call), lock
     already held (409), runnable regardless of enabled/status.

  B. Real end-to-end execution — committed (non-transactional) sessions
     against the same test database, exercising the REAL
     backend.automations.manual_run.start_manual_run: genuine PG advisory
     locks (including true cross-connection mutual exclusion), the real
     background asyncio task, and run_automation's real audit/status logic.
     Only backend.automations.runner.Supervisor is mocked (no live LLM).
     Covers: a manual run executes and does not reschedule; the
     read-only ceiling still applies / a mutating skill is still denied
     (the security-relevant case); true concurrency — a run
     already in flight on a SEPARATE connection → the manual trigger is
     refused; runnable regardless of status, clearing 'error'
     on success; the audit row is tagged automation_trigger
     ='manual'.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.automations.graph_runner as graph_runner_mod
from backend.auth.jwt import get_current_user
from backend.automations import manual_run as manual_run_module
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    AutomationRunStatus,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.conversations import Conversation, ConversationPersona, Message
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_RUNNER = "backend.automations.runner"


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


# ---------------------------------------------------------------------------
# Group A fixtures — rolled-back transactional session (endpoint contract only)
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


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _get_seeded_block(db: AsyncSession, kind: str, subtype: str) -> AutomationBlock:
    """Fresh engine so the (already committed) seeded rows are visible."""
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


async def _make_automation(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    status: str = AutomationStatus.ACTIVE,
    enabled: bool = True,
    next_run_at=None,
) -> Automation:
    """Used only by Group A (the HTTP-contract tests below, all of which
    mock ``start_manual_run`` entirely — the real engine never runs, so no
    test here actually reads the instance's state) — but an instance is
    still created, for the SAME reason ``create_automation`` always creates
    one: ``status``/``enabled``/``next_run_at`` live ONLY on
    the instance/instance-step now, migration 0094 having dropped
    ``Automation``'s own now-superseded columns."""
    trigger_block = await _get_seeded_block(db, AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(db, AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(db, AutomationBlockKind.DELIVERY, "chat")

    automation = Automation(
        user_id=user_id,
        display_name="Test automation",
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
    action_step = AutomationStep(
        automation_id=automation.id,
        block_id=ai_block.id,
        role=StepRole.ACTION,
        position=0,
        params={"focus": "Summarise my emails."},
    )
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    db.add_all([trigger_step, action_step, delivery_step])
    await db.flush()

    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user_id,
        status=status,
        enabled=enabled,
    )
    db.add(instance)
    await db.flush()
    db.add_all(
        [
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=trigger_step.id,
                params=trigger_step.params,
                next_run_at=next_run_at,
            ),
            AutomationInstanceStep(
                instance_id=instance.id, step_id=action_step.id, params=action_step.params
            ),
            AutomationInstanceStep(
                instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
            ),
        ]
    )
    await db.flush()
    return automation


# ===========================================================================
# Group A: HTTP endpoint contract (start_manual_run mocked)
# ===========================================================================


@pytest.mark.asyncio
async def test_run_now_ownership_enforced(db):
    """User A cannot trigger a run of User B's automation — 404, like every other endpoint here."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    auto_b = await _make_automation(db, user_b.id)

    app_a = _make_app(user_a, db)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(
            transport=ASGITransport(app=app_a), base_url="http://test"
        ) as client:
            resp = await client.post(f"/api/automations/{auto_b.id}/run")

    assert resp.status_code == 404, f"Expected 404, got {resp.status_code}: {resp.text}"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_now_happy_path_returns_202(db):
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["automation_id"] == str(automation.id)
    assert body["status"] == "started"
    mock_start.assert_awaited_once()
    assert mock_start.call_args.args[0] == automation.id


@pytest.mark.asyncio
async def test_run_now_already_running_returns_409(db):
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    with patch("backend.api.automations.start_manual_run", AsyncMock(return_value=False)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_run_now_missing_instance_returns_500_not_409(db):
    """A missing automation_instances row is a
    genuine server-side problem (InternalStateError), NOT the same
    "already running elsewhere" condition `False` signals above — it must
    map to 500 via `_translate_service_errors`, never the permanent-but-
    misleading 409 a caller would otherwise retry forever for no reason."""
    from backend.services.errors import InternalStateError

    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run",
        AsyncMock(side_effect=InternalStateError("no automation_instances row")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 500, f"Expected 500, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_run_now_disabled_automation_is_still_runnable(db):
    """A disabled automation can still be manually run."""
    user = await _make_user(db)
    automation = await _make_automation(
        db, user.id, status=AutomationStatus.DISABLED, enabled=False, next_run_at=None
    )
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_start.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_now_error_automation_is_still_runnable(db):
    """An 'error' automation can still be manually run (that's how you test a fix)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id, status=AutomationStatus.ERROR)
    app = _make_app(user, db)

    with patch("backend.api.automations.start_manual_run", AsyncMock(return_value=True)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# Group A: trigger_step_id disambiguation
# ---------------------------------------------------------------------------


async def _add_second_trigger_step(db: AsyncSession, automation: Automation) -> AutomationStep:
    """Give *automation* a second trigger step, making it ambiguous for a
    manual run with no explicit trigger_step_id (unreachable via any real UI
    today — create_automation always builds exactly one — but the backend
    must still handle it defensively)."""
    trigger_block = await _get_seeded_block(db, AutomationBlockKind.TRIGGER, "scheduled")
    second_trigger = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=1,
        params={"interval_seconds": 7200},
    )
    db.add(second_trigger)
    await db.flush()
    return second_trigger


@pytest.mark.asyncio
async def test_run_now_explicit_trigger_step_id_threads_through(db):
    """A valid trigger_step_id (belonging to this automation, role=trigger)
    is validated and threaded straight through to start_manual_run."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    trigger_step_result = await db.execute(
        select(AutomationStep).where(
            AutomationStep.automation_id == automation.id,
            AutomationStep.role == StepRole.TRIGGER,
        )
    )
    trigger_step = trigger_step_result.scalar_one()

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/{automation.id}/run",
                json={"trigger_step_id": str(trigger_step.id)},
            )

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_start.assert_awaited_once()
    assert mock_start.call_args.kwargs["trigger_step_id"] == trigger_step.id


@pytest.mark.asyncio
async def test_run_now_no_body_still_returns_202(db):
    """An omitted body (the pre-existing client contract — no JSON at all)
    still resolves the single trigger implicitly, unchanged."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    assert mock_start.call_args.kwargs["trigger_step_id"] is None


@pytest.mark.asyncio
async def test_run_now_trigger_step_id_not_a_trigger_returns_422(db):
    """A trigger_step_id pointing at a non-trigger step of the SAME automation is rejected."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    action_step_result = await db.execute(
        select(AutomationStep).where(
            AutomationStep.automation_id == automation.id,
            AutomationStep.role == StepRole.ACTION,
        )
    )
    action_step = action_step_result.scalar_one()

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/{automation.id}/run",
                json={"trigger_step_id": str(action_step.id)},
            )

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_now_trigger_step_id_from_another_automation_returns_422(db):
    """A trigger_step_id that belongs to a DIFFERENT automation (even one the
    same user owns) is rejected — cross-automation step ids never resolve."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    other_automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    other_trigger_result = await db.execute(
        select(AutomationStep).where(
            AutomationStep.automation_id == other_automation.id,
            AutomationStep.role == StepRole.TRIGGER,
        )
    )
    other_trigger = other_trigger_result.scalar_one()

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/{automation.id}/run",
                json={"trigger_step_id": str(other_trigger.id)},
            )

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_now_nonexistent_trigger_step_id_returns_422(db):
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    app = _make_app(user, db)

    with patch("backend.api.automations.start_manual_run", AsyncMock(return_value=True)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/{automation.id}/run",
                json={"trigger_step_id": str(uuid.uuid4())},
            )

    assert resp.status_code == 422, f"Expected 422, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_run_now_multi_trigger_without_trigger_step_id_still_400(db):
    """Unchanged pre-existing behaviour: a multi-trigger automation with no
    disambiguation is still a defensive 400, not an ambiguous silent pick."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    await _add_second_trigger_step(db, automation)
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_now_multi_trigger_with_explicit_trigger_step_id_returns_202(db):
    """The new escape hatch: a multi-trigger automation runs fine once the
    caller names which trigger fired."""
    user = await _make_user(db)
    automation = await _make_automation(db, user.id)
    second_trigger = await _add_second_trigger_step(db, automation)
    app = _make_app(user, db)

    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/{automation.id}/run",
                json={"trigger_step_id": str(second_trigger.id)},
            )

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_start.assert_awaited_once()
    assert mock_start.call_args.kwargs["trigger_step_id"] == second_trigger.id


# ===========================================================================
# Group B: real end-to-end execution (committed sessions, real advisory locks)
# ===========================================================================


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _make_committed_automation(
    maker: async_sessionmaker,
    *,
    status: str = AutomationStatus.ACTIVE,
    enabled: bool = True,
    next_run_at=None,
    delivery_block_override: AutomationBlock | None = None,
    shared: bool = False,
) -> tuple[User, Automation]:
    """``delivery_block_override``: use a caller-supplied
    delivery block (e.g. one with a specific ``config.conversation_mode``)
    instead of the seeded "Chat Delivery" block (``config={}`` — the
    default/per_run fail-safe case). See ``_make_delivery_block`` below.

    ``next_run_at`` sets the TRIGGER step's scheduler
    cursor — it is no longer a column on ``Automation`` itself.

    ``shared``: the blueprint is a published ADMIN blueprint
    (``user_id IS NULL``) the user holds an instance of, rather than their
    own private automation — it then runs only while a persona the user is
    connected to offers it (nothing offers it here; the caller wires that).
    """
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.flush()

        trigger_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                    AutomationBlock.subtype == "scheduled",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()
        ai_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.ACTION,
                    AutomationBlock.subtype == "ai_step",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()
        if delivery_block_override is not None:
            delivery_block = delivery_block_override
        else:
            delivery_block = (
                await session.execute(
                    select(AutomationBlock).where(
                        AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                        AutomationBlock.subtype == "chat",
                        AutomationBlock.enabled == True,  # noqa: E712
                    )
                )
            ).scalar_one()

        automation = Automation(
            user_id=None if shared else user.id,
            display_name="Daily Digest",
            published=shared,
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        session.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={"focus": "Summarise my emails."},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add(delivery_step)
        # Flush to populate the three steps' ids before wiring them into
        # edges — the DAG executor needs a real edge
        # chain to find anything reachable from the trigger; mirrors
        # create_automation's own trigger->action->delivery edge writing.
        await session.flush()
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )
        # start_manual_run now requires a real
        # automation_instances row (load_instance_for_blueprint) before it
        # will even acquire the run lock — mirror create_automation's own
        # instance + instance-steps creation.
        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user.id,
            status=status,
            enabled=enabled,
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=trigger_step.id,
                params=trigger_step.params,
                next_run_at=next_run_at,
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=action_step.id, params=action_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
            )
        )
        await session.commit()
        await session.refresh(user)
        await session.refresh(automation)
        return user, automation


async def _refresh_automation(maker: async_sessionmaker, automation_id: uuid.UUID) -> Automation:
    async with maker() as session:
        return await session.get(Automation, automation_id)


async def _fetch_instance(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AutomationInstance:
    """The automation's (today, sole) instance — ``status``/``enabled``/
    ``last_run_at``/``last_error``/``conversation_id`` live ONLY here since
    migration 0094 dropped ``Automation``'s own
    now-superseded columns."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
        )
        return result.scalar_one()


async def _fetch_step(
    maker: async_sessionmaker, automation_id: uuid.UUID, role: str
) -> AutomationStep:
    """Fetch the (first, by position) BLUEPRINT step of *role* for an
    automation — definition-level fields only (``role``/``position``/
    ``params``/``block_id``/``output_key``/``container_step_id``). For
    ``next_run_at``/``delivery_conversation_id`` (per-owner runtime state
    ), use ``_fetch_instance_step`` below instead."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationStep)
            .where(AutomationStep.automation_id == automation_id, AutomationStep.role == role)
            .order_by(AutomationStep.position)
        )
        return result.scalars().first()


async def _fetch_instance_step(
    maker: async_sessionmaker, automation_id: uuid.UUID, role: str
) -> AutomationInstanceStep:
    """Fetch the (first, by position) INSTANCE step of *role* — used to
    assert on ``next_run_at``/``delivery_conversation_id``, which moved from
    ``AutomationStep`` onto ``AutomationInstanceStep`` (migration 0094 — the ``AutomationStep``
    columns these replaced no longer
    exist)."""
    async with maker() as session:
        blueprint_step = (
            (
                await session.execute(
                    select(AutomationStep)
                    .where(
                        AutomationStep.automation_id == automation_id, AutomationStep.role == role
                    )
                    .order_by(AutomationStep.position)
                )
            )
            .scalars()
            .first()
        )
        instance = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        result = await session.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance.id,
                AutomationInstanceStep.step_id == blueprint_step.id,
            )
        )
        return result.scalar_one()


async def _fetch_manual_audit_row(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AuditEvent | None:
    async with maker() as session:
        result = await session.execute(
            select(AuditEvent)
            .where(AuditEvent.automation_id == automation_id)
            .order_by(AuditEvent.timestamp.desc())
        )
        return result.scalars().first()


async def _drain_background_tasks() -> None:
    """Let manual_run's detached task (and any audit-writer fire-and-forget task
    it triggers) run to completion before asserting on committed state."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = list(manual_run_module._in_flight)
    if pending:
        await asyncio.gather(*pending)
    # write_audit_event also fires its own asyncio.create_task — drain those too.
    other = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if other:
        await asyncio.gather(*other, return_exceptions=True)


def _patched_supervisor(result_response: str = "Here is the summary."):
    """Patches the ai_step dispatch call (was
    ``runner.Supervisor`` before ai_step stopped calling ``Supervisor.run``
    directly). The seeded "Daily Digest" ai_step block used by
    ``_make_committed_automation`` is ``source=free_prompt`` (see
    ``backend/db/seed.py``), so ``run_free_prompt_step`` is the function the
    real runner actually calls — patch it where it's IMPORTED
    (``backend.automations.runner``), not where it's defined."""
    from backend.agents.supervisor import SupervisorResult

    result = SupervisorResult(response=result_response, persona_name="email")
    return patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(return_value=result))


def _patched_supervisor_result(**kwargs):
    """Like _patched_supervisor but lets the caller set arbitrary SupervisorResult
    fields (clarification_request / policy_blocked)."""
    from backend.agents.supervisor import SupervisorResult

    kwargs.setdefault("persona_name", "email")
    result = SupervisorResult(**kwargs)
    return patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(return_value=result))


async def _fetch_conversation_messages(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> list[tuple[str, str]]:
    """Real, decrypted (role, content) messages in the automation's own
    MONITORING conversation (``AutomationInstance.conversation_id`` since
        the monitoring conversation was decoupled from delivery)."""
    async with maker() as session:
        instance = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()
        assert instance.conversation_id is not None, (
            "the automation must have resolved/created its own conversation by now"
        )
        result = await session.execute(
            select(Message)
            .where(Message.conversation_id == instance.conversation_id)
            .order_by(Message.sequence)
        )
        messages = list(result.scalars().all())
        decrypted = []
        for m in messages:
            plaintext = await decrypt_message_content(session, m.content, instance.user_id)
            decrypted.append((m.role, plaintext))
        return decrypted


async def _fetch_messages_by_conversation_id(
    maker: async_sessionmaker, conversation_id: uuid.UUID, user_id: uuid.UUID
) -> list[tuple[str, str]]:
    """Real, decrypted (role, content) messages in an ARBITRARY conversation —
    used to inspect a resolved delivery conversation, which
    is not necessarily the automation's monitoring conversation."""
    async with maker() as session:
        result = await session.execute(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence)
        )
        messages = list(result.scalars().all())
        decrypted = []
        for m in messages:
            plaintext = await decrypt_message_content(session, m.content, user_id)
            decrypted.append((m.role, plaintext))
        return decrypted


async def _fetch_user_conversation_ids(maker: async_sessionmaker, user_id: uuid.UUID) -> set:
    """All conversation ids owned by *user_id* — used to
    count/identify delivery conversations distinct from monitoring."""
    async with maker() as session:
        result = await session.execute(
            select(Conversation.id).where(Conversation.user_id == user_id)
        )
        return set(result.scalars().all())


async def _fetch_delivery_rows_for_conversation(
    maker: async_sessionmaker, conversation_id: uuid.UUID
) -> list[AutomationRunDelivery]:
    """Reads ``automation_run_deliveries`` for *conversation_id* on a FRESH
    session from *maker* — the conversation and its
    message are each independently committed by ``create_conversation``/
    ``persist_assistant_message``, which is exactly why a same-run read of
    THOSE alone could not have caught the bug: the delivery row inserted via
    ``insert_automation_run_delivery``'s own SAVEPOINT sat in a still-open
    ambient transaction with no commit of its own, and this is the read
    that proves whether it landed."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationRunDelivery).where(
                AutomationRunDelivery.conversation_id == conversation_id
            )
        )
        return list(result.scalars().all())


async def _make_delivery_block(
    maker: async_sessionmaker, *, conversation_mode: str | None
) -> AutomationBlock:
    """Insert a standalone delivery/chat block with an explicit
    ``config.conversation_mode`` — used instead of the
    seeded "Chat Delivery" block (shared/session-scoped, config={}) so tests
    can exercise 'single' mode without mutating shared state. ``None`` mints
    a block with an empty config (behaves as the default/per_run, same shape
    as the seeded block).

    ``enabled=False`` deliberately: this suite's other helpers
    (``_make_committed_automation``'s default lookup, Group A's
    ``_get_seeded_block``) resolve "the" delivery/chat block via a
    ``(kind, subtype, enabled=True)`` query expecting exactly one row — a
    real, committed, session-scoped DB, so an enabled duplicate here would
    make those `.scalar_one()` calls raise `MultipleResultsFound` for every
    OTHER test in this file. The runner itself never checks `block.enabled`
    at run time (only the admin listing / compose-time picker do), so a
    disabled block referenced directly by id via `delivery_block_override`
    still runs exactly like an enabled one.
    """
    config = {} if conversation_mode is None else {"conversation_mode": conversation_mode}
    async with maker() as session:
        block = AutomationBlock(
            kind=AutomationBlockKind.DELIVERY,
            subtype="chat",
            display_name=f"Test Chat Delivery ({conversation_mode or 'default'}) {uuid.uuid4()}",
            description=None,
            config=config,
            parameter_schema={"type": "object", "properties": {}},
            max_autonomy=None,
            caps={},
            enabled=False,
        )
        session.add(block)
        await session.commit()
        await session.refresh(block)
        return block


@pytest.mark.asyncio
async def test_manual_run_executes_and_does_not_reschedule(session_factory):
    """last_run_at moves, next_run_at is left exactly as it was."""
    original_next_run_at = None
    user, automation = await _make_committed_automation(
        session_factory, next_run_at=original_next_run_at
    )
    initial_instance = await _fetch_instance(session_factory, automation.id)
    assert initial_instance.last_run_at is None

    with _patched_supervisor():
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True

        # The run itself happens in a detached background task — it only actually calls Supervisor
        # AFTER start_manual_run
        # returns, so the drain (and thus the patch) must still be active here.
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.last_run_at is not None, "last_run_at must be set — it did run"
    trigger_step = await _fetch_instance_step(session_factory, automation.id, StepRole.TRIGGER)
    assert trigger_step.next_run_at == original_next_run_at, (
        "a manual run must not touch the trigger step's next_run_at — the schedule is untouched"
    )
    assert refreshed.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_manual_run_audit_row_tagged_manual(session_factory):
    """The audit_tool_calls row is tagged automation_trigger='manual'."""
    user, automation = await _make_committed_automation(session_factory)

    with _patched_supervisor():
        await manual_run_module.start_manual_run(automation.id, session_factory=session_factory)
        await _drain_background_tasks()

    audit = await _fetch_manual_audit_row(session_factory, automation.id)
    assert audit is not None, "expected an audit_tool_calls row tagged with this automation"
    assert audit.automation_trigger == "manual"


@pytest.mark.asyncio
async def test_manual_run_of_error_automation_clears_error_on_success(session_factory):
    """A successful manual run of an 'error' automation clears the error status."""
    user, automation = await _make_committed_automation(
        session_factory, status=AutomationStatus.ERROR
    )

    with _patched_supervisor():
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True, "an 'error' automation must still be runnable"
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None


@pytest.mark.asyncio
async def test_manual_run_of_disabled_automation_runs_but_leaves_status(session_factory):
    """A disabled automation can still be manually run."""
    user, automation = await _make_committed_automation(
        session_factory, status=AutomationStatus.DISABLED, enabled=False, next_run_at=None
    )

    with _patched_supervisor():
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.last_run_at is not None, "it did run"
    assert refreshed.status == AutomationStatus.DISABLED, (
        "manually testing a disabled automation must not silently re-enable it"
    )
    trigger_step = await _fetch_instance_step(session_factory, automation.id, StepRole.TRIGGER)
    assert trigger_step.next_run_at is None


@pytest.mark.asyncio
async def test_manual_run_concurrent_with_in_flight_run_is_refused(session_factory):
    """Never double-run — a run already in flight (a DIFFERENT connection
    holding the same advisory lock, simulating a live scheduler tick) → the manual
    trigger is refused (the caller turns this into 409), not queued."""
    user, automation = await _make_committed_automation(session_factory)

    # The lock is now keyed on the INSTANCE's
    # id, not the blueprint's — resolve it the same way start_manual_run
    # does, so this test contends for the SAME lock key.
    async with session_factory() as instance_session:
        instance_row = (
            await instance_session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation.id)
            )
        ).scalar_one()
        instance_id = instance_row.id

    # Simulate an in-flight run on a completely separate connection — this is
    # exactly what the scheduler holds for the duration of a real run (see
    # backend/automations/scheduler.py + backend/services/_automations_lock.py's
    # docstring on why the lock must be session/connection-scoped).
    lock_engine = create_async_engine(ASYNC_URL)
    lock_conn = await lock_engine.connect()
    lock_session = AsyncSession(bind=lock_conn, expire_on_commit=False)
    try:
        acquired = await try_acquire_run_lock(lock_session, instance_id)
        assert acquired is True

        with _patched_supervisor():
            started = await manual_run_module.start_manual_run(
                automation.id, session_factory=session_factory
            )

            assert started is False, "a run already in flight must refuse a second one"
            await _drain_background_tasks()

        # Confirm nothing actually ran — last_run_at must still be unset.
        refreshed = await _fetch_instance(session_factory, automation.id)
        assert refreshed.last_run_at is None
    finally:
        await release_run_lock(lock_session, instance_id)
        await lock_session.close()
        await lock_conn.close()
        await lock_engine.dispose()

    # Now that the lock is free, a manual run succeeds normally.
    with _patched_supervisor():
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.last_run_at is not None


@pytest.mark.asyncio
async def test_manual_run_ceiling_stays_read_only_and_denies_mutating_skill(session_factory):
    """The security-relevant case: the ceiling is NOT relaxed for a
    manual run. This is a plumbing-level proof — the ai_step dispatch call
    (mocked here, on the seeded free_prompt block) raising AutonomyCeilingError
    (what agents/groups/base.py's gate raises when the LLM attempts a mutating
    skill under a read_only ceiling) must still be handled the same way as a
    scheduled run — the automation stays active with a graceful notification,
    not a silently-permitted mutating call. The end-to-end, REAL per-call
    ceiling/RBAC gate on a pinned library_skill dispatch (not mocked) is
    covered separately in test_ai_step_dispatch.py."""
    from backend.agents.automation_ctx import automation_ceiling_ctx
    from backend.agents.groups.base import AutonomyCeilingError

    user, automation = await _make_committed_automation(session_factory)

    ceiling_during_call: list[str | None] = []

    async def fake_run(*args, **kwargs):
        ceiling_during_call.append(automation_ceiling_ctx.get())
        raise AutonomyCeilingError("Skill 'send-email' blocked by read_only ceiling")

    with patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=fake_run)):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    # An own automation's step runs unrestricted and a write needs its owner's
    # approval for that step (test_write_automations.py); a manual run is no different from a
    # scheduled one - the click approves nothing.
    assert ceiling_during_call == ["unrestricted"], (
        "a manual run takes the same gate as a scheduled one"
    )

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        "a denied mutating skill must not error out the automation"
    )


# ===========================================================================
# Group C — an unattended run must not take the clarification
# branch and record success. Real DB, real audit writer, real conversation
# persistence — only Supervisor is mocked (same discipline as Group B).
# ===========================================================================


@pytest.mark.asyncio
async def test_manual_run_clarification_records_correct_status_and_notifies(session_factory):
    """A clarification result: real audit_tool_calls row is
    'clarification_requested' (not success), the automation lands in
    'error', and exactly one explanatory message (not the raw question) is
    delivered to the owner's conversation."""
    original_next_run_at = None
    user, automation = await _make_committed_automation(
        session_factory, next_run_at=original_next_run_at
    )

    question = "Which email account would you like me to summarize?"
    with _patched_supervisor_result(response=question, clarification_request=question):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    audit = await _fetch_manual_audit_row(session_factory, automation.id)
    assert audit is not None
    assert audit.status == "clarification_requested", (
        f"Expected clarification_requested, got {audit.status!r}"
    )

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR, (
        f"Expected 'error' (needs the owner's attention), got {refreshed.status!r}"
    )
    trigger_step = await _fetch_instance_step(session_factory, automation.id, StepRole.TRIGGER)
    assert trigger_step.next_run_at == original_next_run_at, (
        "a manual run must not touch the trigger step's next_run_at, clarification path included"
    )

    messages = await _fetch_conversation_messages(session_factory, automation.id)
    # One user prompt + one assistant notification — NOT the delivery step
    # re-delivering the raw question as a second assistant message.
    assistant_messages = [content for role, content in messages if role == "assistant"]
    assert len(assistant_messages) == 1, (
        f"Expected exactly one assistant message (no double delivery), got "
        f"{len(assistant_messages)}: {assistant_messages}"
    )
    notice = assistant_messages[0]
    assert "clarification" in notice.lower()
    assert question in notice, "The delivered message must include the actual question"
    assert notice != question, (
        "The delivered message must not be the raw clarifying question dressed up as an answer"
    )


@pytest.mark.asyncio
async def test_manual_run_policy_blocked_records_correct_status_and_notifies(session_factory):
    """A policy-blocked result: real audit_tool_calls row is 'policy_blocked'
    (not success), the automation lands in 'error', owner is notified once."""
    user, automation = await _make_committed_automation(session_factory)

    with _patched_supervisor_result(response="I can't help with that.", policy_blocked=True):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    audit = await _fetch_manual_audit_row(session_factory, automation.id)
    assert audit is not None
    assert audit.status == "policy_blocked", f"Expected policy_blocked, got {audit.status!r}"

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR

    messages = await _fetch_conversation_messages(session_factory, automation.id)
    assistant_messages = [content for role, content in messages if role == "assistant"]
    assert len(assistant_messages) == 1, "Expected exactly one delivery (no double message)"
    assert "policy" in assistant_messages[0].lower()


@pytest.mark.asyncio
async def test_manual_run_normal_result_still_success_active_and_delivered_once(session_factory):
    """Control: an ordinary actioned result is unaffected —
    still 'success', automation stays 'active'.

    Also the primary "exactly once, not zero" regression guard.
    The automation uses the seeded "Chat Delivery" block
    (config={}, i.e. the default/per_run/fail-safe conversation_mode) — this
    asserts the MONITORING conversation (``automations.conversation_id``,
    via ``_fetch_conversation_messages``) holds the result EXACTLY ONCE,
    proving the ai_step branch's unconditional monitoring write is neither
    skipped (regression: monitoring loses the result) nor duplicated by the
    delivery step (which — asserted separately below — now writes to a
    SEPARATE, distinct delivery conversation instead of monitoring).
    """
    user, automation = await _make_committed_automation(session_factory)

    with _patched_supervisor(result_response="You have 3 unread emails."):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    audit = await _fetch_manual_audit_row(session_factory, automation.id)
    assert audit is not None
    assert audit.status == "success"

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None

    # --- monitoring: result exactly once (not zero, not twice) -----------------
    messages = await _fetch_conversation_messages(session_factory, automation.id)
    assistant_messages = [content for role, content in messages if role == "assistant"]
    assert len(assistant_messages) == 1, (
        f"Expected the result in monitoring EXACTLY ONCE, got {len(assistant_messages)}: "
        f"{assistant_messages}"
    )
    assert assistant_messages[0] == "You have 3 unread emails."

    # --- delivery: a SEPARATE conversation (default conversation_mode=per_run) -
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    assert refreshed.conversation_id in all_conv_ids
    delivery_conv_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_conv_ids) == 1, (
        f"Expected exactly one delivery conversation distinct from monitoring, "
        f"got {delivery_conv_ids}"
    )
    delivery_conv_id = next(iter(delivery_conv_ids))
    delivery_messages = await _fetch_messages_by_conversation_id(
        session_factory, delivery_conv_id, user.id
    )
    delivery_assistant_messages = [c for r, c in delivery_messages if r == "assistant"]
    assert delivery_assistant_messages == ["You have 3 unread emails."], (
        "the delivery conversation must ALSO hold the result exactly once "
        "(monitoring and delivery are independent — the same result reaches both)"
    )
    delivery_step = await _fetch_instance_step(session_factory, automation.id, StepRole.DELIVERY)
    assert delivery_step.delivery_conversation_id is None, (
        "per_run mode must never set the delivery step's delivery_conversation_id"
    )


# ===========================================================================
# Group D — monitoring/delivery conversation split.
#
# Errors already proved monitoring-only above (OAuth/clarification/policy-
# blocked tests never spawn a second conversation — those branches never
# reach the delivery step at all, and are re-asserted explicitly below for
# clarity). This group covers the delivery side: per_run vs. single
# conversation_mode, and the default-when-omitted fail-safe.
# ===========================================================================


@pytest.mark.asyncio
async def test_manual_run_per_run_delivery_creates_distinct_conversation_each_run(session_factory):
    """conversation_mode=per_run (the default — seeded block, config={}):
    two successive runs create TWO DISTINCT new delivery conversations,
    neither of which is the monitoring conversation; each holds its own
    run's result exactly once. Monitoring records BOTH runs' results."""
    user, automation = await _make_committed_automation(session_factory)

    with _patched_supervisor(result_response="Run 1 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    monitoring_id = refreshed.conversation_id
    delivery_step = await _fetch_instance_step(session_factory, automation.id, StepRole.DELIVERY)
    assert delivery_step.delivery_conversation_id is None, (
        "per_run mode must never set delivery_conversation_id"
    )

    convs_after_run1 = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_after_run1 = convs_after_run1 - {monitoring_id}
    assert len(delivery_after_run1) == 1, (
        f"expected exactly one delivery conversation after run 1, got {delivery_after_run1}"
    )
    run1_delivery_id = next(iter(delivery_after_run1))
    run1_delivery_messages = await _fetch_messages_by_conversation_id(
        session_factory, run1_delivery_id, user.id
    )
    assert [c for r, c in run1_delivery_messages if r == "assistant"] == ["Run 1 result"]

    with _patched_supervisor(result_response="Run 2 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    convs_after_run2 = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_after_run2 = convs_after_run2 - {monitoring_id}
    assert len(delivery_after_run2) == 2, (
        f"expected TWO distinct delivery conversations after 2 per_run runs, "
        f"got {delivery_after_run2}"
    )
    assert run1_delivery_id in delivery_after_run2, "run 1's delivery conversation must still exist"
    run2_delivery_id = next(iter(delivery_after_run2 - {run1_delivery_id}))
    run2_delivery_messages = await _fetch_messages_by_conversation_id(
        session_factory, run2_delivery_id, user.id
    )
    assert [c for r, c in run2_delivery_messages if r == "assistant"] == ["Run 2 result"]

    delivery_step_again = await _fetch_instance_step(
        session_factory, automation.id, StepRole.DELIVERY
    )
    assert delivery_step_again.delivery_conversation_id is None

    # Monitoring recorded BOTH runs' results, once each, regardless of the
    # two separate per_run delivery conversations.
    monitoring_messages = await _fetch_conversation_messages(session_factory, automation.id)
    assert [c for r, c in monitoring_messages if r == "assistant"] == [
        "Run 1 result",
        "Run 2 result",
    ]


@pytest.mark.asyncio
async def test_manual_run_single_mode_delivery_reuses_one_conversation(session_factory):
    """conversation_mode=single: the delivery step's delivery_conversation_id
    (moved off ``automations``) is created on the first
    run and REUSED on the second — both results land in that one
    conversation. Monitoring still records both runs independently."""
    delivery_block = await _make_delivery_block(session_factory, conversation_mode="single")
    user, automation = await _make_committed_automation(
        session_factory, delivery_block_override=delivery_block
    )

    with _patched_supervisor(result_response="Run 1 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    delivery_step = await _fetch_instance_step(session_factory, automation.id, StepRole.DELIVERY)
    assert delivery_step.delivery_conversation_id is not None, (
        "single mode must set delivery_conversation_id on first delivery"
    )
    delivery_conv_id = delivery_step.delivery_conversation_id
    assert delivery_conv_id != refreshed.conversation_id, (
        "the delivery conversation must be SEPARATE from monitoring"
    )

    with _patched_supervisor(result_response="Run 2 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    delivery_step_again = await _fetch_instance_step(
        session_factory, automation.id, StepRole.DELIVERY
    )
    assert delivery_step_again.delivery_conversation_id == delivery_conv_id, (
        "single mode must REUSE the same delivery conversation across runs"
    )

    # Exactly one delivery conversation exists across both runs (reused, not
    # a second one created).
    refreshed_again = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_conv_ids = all_conv_ids - {refreshed_again.conversation_id}
    assert delivery_conv_ids == {delivery_conv_id}, (
        f"expected exactly one (reused) delivery conversation, got {delivery_conv_ids}"
    )

    delivery_messages = await _fetch_messages_by_conversation_id(
        session_factory, delivery_conv_id, user.id
    )
    assert [c for r, c in delivery_messages if r == "assistant"] == [
        "Run 1 result",
        "Run 2 result",
    ], "both results must land in the SAME reused delivery conversation, in order"

    # Monitoring still independently records both runs.
    monitoring_messages = await _fetch_conversation_messages(session_factory, automation.id)
    assert [c for r, c in monitoring_messages if r == "assistant"] == [
        "Run 1 result",
        "Run 2 result",
    ]


@pytest.mark.asyncio
async def test_manual_run_missing_conversation_mode_defaults_to_per_run(session_factory):
    """A delivery block with NO conversation_mode key (explicitly minted here,
    same shape as the pre-existing seeded block) behaves as per_run: two runs
    → two distinct delivery conversations, delivery_conversation_id never set."""
    delivery_block = await _make_delivery_block(session_factory, conversation_mode=None)
    assert "conversation_mode" not in (delivery_block.config or {})
    user, automation = await _make_committed_automation(
        session_factory, delivery_block_override=delivery_block
    )

    with _patched_supervisor(result_response="Run 1 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    with _patched_supervisor(result_response="Run 2 result"):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    delivery_step = await _fetch_instance_step(session_factory, automation.id, StepRole.DELIVERY)
    assert delivery_step.delivery_conversation_id is None, (
        "a missing conversation_mode must default to per_run, never setting "
        "delivery_conversation_id"
    )
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_conv_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_conv_ids) == 2, (
        f"expected two distinct per_run delivery conversations, got {delivery_conv_ids}"
    )


@pytest.mark.asyncio
async def test_manual_run_clarification_does_not_spawn_delivery_conversation(session_factory):
    """The locked rule still holds for the delivery STEP
    itself: a clarification result never reaches it (the ai_step branch
    raises before the for-loop continues), so the step's own
    ``delivery_conversation_id`` (the "single"-mode reused thread) is never
    set.

    **Updated:** a clarification failure now
    ALSO gets its own per-run FAILURE delivery thread — a brand-new
    conversation, separate from both the monitoring thread and the (never
    reached) "single"-mode delivery-step thread — stating the clarification
    reason, exactly mirroring what a real ``delivery/chat`` dispatch would
    have created had the run succeeded. Before this change this test asserted
    the OLD behaviour (monitoring-only, no delivery conversation of any kind
    on ANY failure); the assertion was replaced."""
    user, automation = await _make_committed_automation(session_factory)

    with _patched_supervisor_result(
        response="Which account?", clarification_request="Which account?"
    ):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    delivery_step = await _fetch_instance_step(session_factory, automation.id, StepRole.DELIVERY)
    assert delivery_step.delivery_conversation_id is None, (
        "the delivery STEP's own single-mode thread is still never set — the "
        "step itself was never actually dispatched"
    )

    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    failure_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(failure_thread_ids) == 1, (
        f"expected exactly ONE new failure delivery thread alongside the monitoring "
        f"conversation, got {all_conv_ids}"
    )
    (failure_thread_id,) = failure_thread_ids

    # The delivery row itself must be
    # COMMITTED, not merely inserted into a transaction the caller's own
    # post-run cleanup (`release_run_lock` + `db.close()`, no intervening
    # commit) then implicitly rolled back. Read on a session that never
    # touched the run's own session object.
    delivery_rows = await _fetch_delivery_rows_for_conversation(session_factory, failure_thread_id)
    assert len(delivery_rows) == 1, (
        f"expected exactly one COMMITTED automation_run_deliveries row for the failure "
        f"thread, got {len(delivery_rows)}"
    )

    failure_messages = await _fetch_messages_by_conversation_id(
        session_factory, failure_thread_id, user.id
    )
    assert len(failure_messages) == 1
    role, content = failure_messages[0]
    assert role == "assistant"
    assert "Which account?" in content, (
        "the failure thread must state the clarification reason, the same "
        "text already delivered to the monitoring conversation"
    )

    monitoring_messages = await _fetch_messages_by_conversation_id(
        session_factory, refreshed.conversation_id, user.id
    )
    monitoring_failure = [c for _, c in monitoring_messages if "Which account?" in c]
    assert monitoring_failure == [content], (
        "the monitoring thread must still carry the identical text (the "
        "monitoring-always-gets-it rule is unchanged by this change)"
    )


@pytest.mark.asyncio
async def test_manual_run_failure_delivery_thread_is_per_run_not_per_automation(session_factory):
    """TWO manual runs that both fail with a
    clarification produce TWO DISTINCT failure delivery threads — "one
    delivery thread per RUN, not per automation" holds for the failure case
    exactly as ``test_manual_run_per_run_delivery_creates_distinct_
    conversation_each_run`` already proves for the success case."""
    user, automation = await _make_committed_automation(session_factory)

    async def _run_once(question: str):
        with _patched_supervisor_result(response=question, clarification_request=question):
            started = await manual_run_module.start_manual_run(
                automation.id, session_factory=session_factory
            )
            assert started is True
            await _drain_background_tasks()

    await _run_once("Which account for run 1?")
    convs_after_run1 = await _fetch_user_conversation_ids(session_factory, user.id)

    await _run_once("Which account for run 2?")
    convs_after_run2 = await _fetch_user_conversation_ids(session_factory, user.id)

    refreshed = await _fetch_instance(session_factory, automation.id)
    failure_threads_after_run1 = convs_after_run1 - {refreshed.conversation_id}
    failure_threads_after_run2 = convs_after_run2 - {refreshed.conversation_id}

    assert len(failure_threads_after_run1) == 1, (
        f"expected exactly one failure thread after run 1, got {failure_threads_after_run1}"
    )
    assert len(failure_threads_after_run2) == 2, (
        "a second failing run must create a SECOND, distinct failure thread — not reuse "
        f"the first run's thread; got {failure_threads_after_run2}"
    )
    assert failure_threads_after_run1 < failure_threads_after_run2, (
        "the first run's failure thread must still exist untouched after the second run"
    )

    # BOTH failure threads' automation_run_deliveries
    # rows must be committed, not just their conversations/messages.
    for thread_id in failure_threads_after_run2:
        rows = await _fetch_delivery_rows_for_conversation(session_factory, thread_id)
        assert len(rows) == 1, (
            f"expected a committed automation_run_deliveries row for failure thread "
            f"{thread_id}, got {len(rows)}"
        )


@pytest.mark.asyncio
async def test_failure_delivery_thread_ownership_enforced(session_factory, db):
    """Another user can never read a failure delivery thread that isn't
    theirs — the same 404-not-403, ownership-scoped posture as every other
    conversation (``_owned_or_404`` in ``backend.services.conversations``)."""
    user, automation = await _make_committed_automation(session_factory)
    other_user = await _make_user(db)

    with _patched_supervisor_result(
        response="Which account?", clarification_request="Which account?"
    ):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    failure_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(failure_thread_ids) == 1
    (failure_thread_id,) = failure_thread_ids

    # The owner CAN read it.
    app_owner = _make_app(user, db)
    async with AsyncClient(
        transport=ASGITransport(app=app_owner), base_url="http://test"
    ) as client:
        resp_owner = await client.get(f"/api/conversations/{failure_thread_id}")
    assert resp_owner.status_code == 200, (
        f"the owner must be able to read their own failure thread: {resp_owner.text}"
    )

    # A different user CANNOT.
    app_other = _make_app(other_user, db)
    async with AsyncClient(
        transport=ASGITransport(app=app_other), base_url="http://test"
    ) as client:
        resp_other = await client.get(f"/api/conversations/{failure_thread_id}")
    assert resp_other.status_code == 404, (
        f"another user's failure thread must never be readable, got {resp_other.status_code}"
    )


# ===========================================================================
# Re-keyed; first-in-order — the persona pin is chosen among
# the run owner's CONNECTED, enabled personas that offer the automation:
# the first of them in the owner's persona-picker order (created_at, id)
# is pinned; none pins nothing. Never patched out: every test below
# exercises the REAL `_pin_delivery_persona`/`get_pinnable_persona`
# through a real manual run. This picker-order rule is the
# ADMIN-blueprint instance's (``shared=True``): an employee's own automation
# pins its one persona (``test_own_automation_*`` in
# ``test_own_automation_persona.py``).
# ===========================================================================


async def _make_model_committed(maker: async_sessionmaker) -> LlmModel:
    async with maker() as session:
        uid = uuid.uuid4()
        provider = LlmProvider(
            kind="openai_compatible", name=f"provider-{uid}", base_url="https://api.example.com"
        )
        session.add(provider)
        await session.flush()
        model = LlmModel(provider_id=provider.id, model_identifier=f"model-{uid}", display_name="M")
        session.add(model)
        await session.commit()
        await session.refresh(model)
        return model


async def _make_persona_committed(
    maker: async_sessionmaker, model_id: uuid.UUID, *, name: str = "Persona"
) -> Persona:
    # Uniquely suffixed: every persona here is committed and
    # never deleted, and the case-insensitive uniqueness index
    # on `personas.name` means a repeated literal name (several call sites
    # below reuse "Granted Persona") would collide with itself across
    # tests in this file.
    name = f"{name}-{uuid.uuid4().hex[:8]}"
    async with maker() as session:
        persona = Persona(name=name)
        session.add(persona)
        await session.flush()
        await set_persona_models(session, persona.id, model_id)
        await session.commit()
        await session.refresh(persona)
        return persona


async def _attach_persona_to_automation(
    maker: async_sessionmaker, persona_id: uuid.UUID, automation_id: uuid.UUID
) -> None:
    async with maker() as session:
        session.add(PersonaAutomation(persona_id=persona_id, automation_id=automation_id))
        await session.commit()


async def _connect(maker: async_sessionmaker, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    async with maker() as session:
        session.add(UserPersona(user_id=user_id, persona_id=persona_id))
        await session.commit()


async def _fetch_conversation_personas(
    maker: async_sessionmaker, conversation_id: uuid.UUID
) -> list[uuid.UUID]:
    async with maker() as session:
        result = await session.execute(
            select(ConversationPersona.persona_id).where(
                ConversationPersona.conversation_id == conversation_id
            )
        )
        return list(result.scalars().all())


async def _run_and_fetch_delivery_pin(maker, automation, user) -> list[uuid.UUID]:
    with _patched_supervisor(result_response="Here is the digest."):
        started = await manual_run_module.start_manual_run(automation.id, session_factory=maker)
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(maker, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(maker, user.id)
    delivery_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_thread_ids) == 1
    (delivery_thread_id,) = delivery_thread_ids
    return await _fetch_conversation_personas(maker, delivery_thread_id)


@pytest.mark.asyncio
async def test_pin_several_connected_offering_personas_pins_the_first_in_picker_order(
    session_factory,
):
    """With several connected personas offering the automation, the FIRST in
    the owner's persona-picker order (``Persona.created_at, Persona.id`` —
    ``get_connected_personas``) is pinned. Attached and connected in the
    REVERSE of creation order, so neither attach order nor connect order
    could produce the same answer by accident."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    first = await _make_persona_committed(session_factory, model.id, name="Persona First")
    second = await _make_persona_committed(session_factory, model.id, name="Persona Second")
    third = await _make_persona_committed(session_factory, model.id, name="Persona Third")
    for p in (third, second, first):
        await _attach_persona_to_automation(session_factory, p.id, automation.id)
        await _connect(session_factory, user.id, p.id)

    pinned = await _run_and_fetch_delivery_pin(session_factory, automation, user)
    assert pinned == [first.id], (
        f"the first offering persona in picker order must be pinned, got {pinned}"
    )


@pytest.mark.asyncio
async def test_pin_skips_a_disabled_offering_persona(session_factory):
    """The picker order only counts usable personas — a
    disabled persona earlier in created_at order is skipped, not pinned."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    disabled = await _make_persona_committed(session_factory, model.id, name="Persona Off")
    usable = await _make_persona_committed(session_factory, model.id, name="Persona On")
    for p in (disabled, usable):
        await _attach_persona_to_automation(session_factory, p.id, automation.id)
        await _connect(session_factory, user.id, p.id)
    async with session_factory() as session:
        row = await session.get(Persona, disabled.id)
        row.enabled = False
        await session.commit()

    pinned = await _run_and_fetch_delivery_pin(session_factory, automation, user)
    assert pinned == [usable.id]


@pytest.mark.asyncio
async def test_pin_two_attached_one_connected_pins_the_connected_one(session_factory):
    """The pin is chosen AMONG THE OWNER'S CONNECTED personas —
    two attached personas of which the owner is connected to exactly one
    pins that one (this was "two attached → pin nothing")."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona_a = await _make_persona_committed(session_factory, model.id, name="Persona A")
    persona_b = await _make_persona_committed(session_factory, model.id, name="Persona B")
    await _attach_persona_to_automation(session_factory, persona_a.id, automation.id)
    await _attach_persona_to_automation(session_factory, persona_b.id, automation.id)
    await _connect(session_factory, user.id, persona_b.id)

    with _patched_supervisor(result_response="Here is the digest."):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    (delivery_thread_id,) = all_conv_ids - {refreshed.conversation_id}
    assert await _fetch_conversation_personas(session_factory, delivery_thread_id) == [persona_b.id]


@pytest.mark.asyncio
async def test_pin_one_attached_but_unconnected_pins_nothing(session_factory):
    """Exactly one persona attached, but the run OWNER
    is not connected to it — nothing is pinned (a pin would name a persona
    the owner can never route to). The concrete scenario: an
    admin-attached persona the specific enabler of a shared blueprint was
    never connected to."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona = await _make_persona_committed(session_factory, model.id, name="Other Persona")
    await _attach_persona_to_automation(session_factory, persona.id, automation.id)
    # Deliberately NOT connecting `user` to `persona`.

    with _patched_supervisor(result_response="Here is the digest."):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_thread_ids) == 1
    (delivery_thread_id,) = delivery_thread_ids

    pinned = await _fetch_conversation_personas(session_factory, delivery_thread_id)
    assert pinned == [], f"an unconnected persona must never be pinned, got {pinned}"


@pytest.mark.asyncio
async def test_pin_one_attached_and_connected_pins_the_thread(session_factory):
    """Exactly one persona attached, and the run
    owner IS connected to it — the thread is pinned to it. The positive
    control for the negative tests above."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona = await _make_persona_committed(session_factory, model.id, name="Connected Persona")
    await _attach_persona_to_automation(session_factory, persona.id, automation.id)
    await _connect(session_factory, user.id, persona.id)

    with _patched_supervisor(result_response="Here is the digest."):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_thread_ids) == 1
    (delivery_thread_id,) = delivery_thread_ids

    pinned = await _fetch_conversation_personas(session_factory, delivery_thread_id)
    assert pinned == [persona.id], (
        f"exactly one attached AND connected persona must be pinned, got {pinned}"
    )


@pytest.mark.asyncio
async def test_pin_one_attached_and_connected_pins_the_failure_thread_too(session_factory):
    """The same exactly-one-connected rule applies
    to a FAILURE delivery thread, not just a successful one — the pin
    happens at the same `_pin_delivery_persona` call site regardless of
    which branch created the conversation."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona = await _make_persona_committed(session_factory, model.id, name="Connected Persona")
    await _attach_persona_to_automation(session_factory, persona.id, automation.id)
    await _connect(session_factory, user.id, persona.id)

    with _patched_supervisor_result(
        response="Which account?", clarification_request="Which account?"
    ):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    (failure_thread_id,) = all_conv_ids - {refreshed.conversation_id}

    pinned = await _fetch_conversation_personas(session_factory, failure_thread_id)
    assert pinned == [persona.id]


# ===========================================================================
# Group G — the lock-release path must not read `instance.id`
# off a possibly-expired ORM object.
# ===========================================================================


async def _fetch_run_row_for_instance(
    maker: async_sessionmaker, instance_id: uuid.UUID
) -> AutomationRun | None:
    async with maker() as session:
        result = await session.execute(
            select(AutomationRun)
            .where(AutomationRun.instance_id == instance_id)
            .order_by(AutomationRun.started_at.desc())
        )
        return result.scalars().first()


@pytest.mark.asyncio
async def test_manual_run_commit_failure_releases_lock_and_finalises_run(session_factory):
    """A genuine, unrecoverable failure closing out a run must
    not strand the advisory lock. ``_execute_manual_run``'s ``finally`` used
    to read ``instance.id`` (the SAME ORM object ``run_automation`` operates
    on, on the SAME session) to release the lock and to log a release
    failure.

    Forced the exact same way ``test_automation_engine_swap.py::
    test_scheduler_survives_a_run_that_fails_to_close_at_all`` forces the
    analogous scheduler-side bug: ``graph_runner.close_automation_run`` is
    patched (patch-where-imported — ``run_graph`` calls it as a bare
    module-level name) to ALWAYS raise. This is a genuine double failure:
    ``run_graph``'s success path sets ``instance.last_run_at`` (dirtying
    ``instance``) BEFORE its own ``close_automation_run``/``commit`` pair —
    call #1 fails, so the success-path recovery guard runs: ``await db.rollback()`` while
    ``instance``
    is still dirty, which — per this codebase's own empirically-confirmed
    rule (ARCHITECTURE.md's "Automations engine invariants" section) —
    expires EVERY column of ``instance``, primary key included (verified
    directly against this repo's pinned SQLAlchemy: a `db.rollback()` on a
    clean object leaves its id readable; on a DIRTY one, reading `.id`
    afterward raises `MissingGreenlet`). The recovery then SETS fresh
    ``status``/``last_error`` values (safe — no reload triggered) and calls
    ``close_automation_run`` AGAIN to retry closing as ``error`` — call #2,
    which ALSO fails (still patched) — escaping ``run_graph``'s own except
    block entirely (nothing wraps the retry), propagating through
    ``run_automation`` uncaught into ``_execute_manual_run``'s own
    ``except Exception:`` and then its ``finally``. Critically, because call
    #2 never reaches a DB statement (the mock raises before any SQL), this
    scenario's own rollback (whether the one inside ``run_graph``,
        or the one added to ``_execute_manual_run``'s
        own ``except``) never has anything ABORTED at the Postgres level to
    clear — it is a clean rollback of in-memory pending changes only. That
    distinguishes this test from ``test_manual_run_poisoned_transaction_
    still_releases_lock`` below, which forces a
    GENUINE DB-level error instead — this test's own docstring originally
    (incorrectly) claimed this shape alone
    already proved the poisoned-transaction case; it does not, which is why
    that second test exists.

    The lock-freed
    assertion MUST check from a genuinely SEPARATE connection/engine, never
    the same ``session_factory`` the run itself used. Postgres advisory
    locks are connection-scoped AND RE-ENTRANT: ``db.close()`` returns the
    run's physical connection to the pool WITHOUT releasing a stranded
    lock, and a check reusing the SAME engine/pool can get that exact same
    physical connection back — at which point ``pg_try_advisory_lock``
    returns ``True`` purely by re-entrancy, even though the lock was never
    actually released. An earlier version of this test checked via
    ``session_factory`` (the SAME engine as the run) and the assertion was
    THEREFORE VACUOUS — reverting only the fix's release-site line
    (``release_run_lock(db, instance.id)`` instead of ``instance_id``, per
    the mutation below) stayed green, because the leaked/never-explicitly-
    unlocked connection sat in the SAME pool the check itself drew from.
    Checking from a separate ``create_async_engine(ASYNC_URL)`` (the same
    pattern already used above by
    ``test_manual_run_concurrent_with_in_flight_run_is_refused``'s
    ``lock_engine``) makes the assertion load-bearing: a genuinely separate
    physical connection can only acquire the lock if it was ACTUALLY
    released, not merely returned to a pool that happens to still be
    holding it.

    Asserts the advisory lock is genuinely free afterward, checked from a
    separate engine — the load-bearing proof. The second part below (a
    second manual run of the same automation succeeding once the patch is
    lifted) is an end-to-end SMOKE check, not an independent lock proof —
    it reuses ``session_factory``, the SAME engine/pool as the check above,
    so on its own it would be exactly as vacuous as the original assertion;
    it stays only because it is real, additional behavioural evidence once
    the separate-engine check above has already done the load-bearing work.

    Mutation-proven (one site at a time per
    docs/claude-roles/CLAUDE-REVIEWER.md): reverting ONLY the release call —
    ``release_run_lock(db, instance_id)`` → ``release_run_lock(db,
    instance.id)``, leaving the fallback log line on the local — turns the
    SEPARATE-engine lock assertion below RED (``assert False``); the SAME
    mutation checked via ``session_factory`` instead stays GREEN (that is
    the vacuousness described above, left as the reasoning
    here rather than a second committed test, since committing a
    deliberately-wrong assertion would be its own hazard). Restoring the
    fix and keeping the separate-engine check → green.
    """
    user, automation = await _make_committed_automation(session_factory)
    instance = await _fetch_instance(session_factory, automation.id)
    instance_id = instance.id

    async def _always_fail_close(*args, **kwargs):
        raise RuntimeError("simulated double failure closing out the run (test)")

    with (
        _patched_supervisor(result_response="ok"),
        patch.object(graph_runner_mod, "close_automation_run", _always_fail_close),
    ):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        # Must not raise out here — `_execute_manual_run` swallows every
        # exception (that is its own documented contract); a raise
        # escaping to this test would itself be a (different) regression.
        await _drain_background_tasks()

    # --- the advisory lock was released, not stranded — checked from a
    # SEPARATE engine; see the docstring above
    # for why re-checking via `session_factory` (the run's own engine) is
    # vacuous. -------------------------------------------------------------
    check_engine = create_async_engine(ASYNC_URL)
    try:
        check_factory = async_sessionmaker(check_engine, expire_on_commit=False)
        async with check_factory() as check_session:
            reacquired = await try_acquire_run_lock(check_session, instance_id)
            assert reacquired, (
                "the advisory lock for this instance must have been released — a "
                "stranded lock would 409 every future manual 'Run now' forever"
            )
            await release_run_lock(check_session, instance_id)
            await check_session.commit()
    finally:
        await check_engine.dispose()

    # --- end-to-end SMOKE, not an independent lock proof (see docstring):
    # a second manual run of the SAME automation actually succeeds and
    # finalises its own run row, once the patch above is lifted. Reuses
    # `session_factory` deliberately (that IS how a real caller would
    # retry), so this alone would not have caught it -----------------------
    with _patched_supervisor(result_response="ok"):
        started_again = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started_again is True, (
            "a stranded lock from the first run would refuse this second run forever"
        )
        await _drain_background_tasks()

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None

    run_row = await _fetch_run_row_for_instance(session_factory, instance_id)
    assert run_row is not None, "expected the second run's row to have been recorded"
    assert run_row.status == AutomationRunStatus.SUCCESS
    assert run_row.finished_at is not None


@pytest.mark.asyncio
async def test_manual_run_poisoned_transaction_still_releases_lock(session_factory):
    """A run that escapes with the session's underlying Postgres transaction
    genuinely ABORTED — not merely some ORM objects expired, an actual
    failed-SQL transaction state — still strands the advisory lock, because
    ``_execute_manual_run``'s ``except`` never rolled back before its
    ``finally`` tried to release. ``scheduler.py``'s own ``except``/
    ``finally`` (~lines 388-401) already does ``await db.rollback()`` first
    for exactly this reason; ``manual_run.py`` adopted only the "locals
    only" half of that pattern, not the rollback half.

    Forced like this: ``close_automation_run``'s
    first call raises a plain Python exception (forcing ``graph_runner.py``'s
    success-path recovery, same as the sibling test above), but the SECOND
    call — the recovery's own retry — issues a GENUINE, unrecoverable
    Postgres error (``SELECT 1/0``, a real division-by-zero raised BY THE
    DATABASE) instead of another plain Python raise. Unlike the sibling
    test above (a clean, in-memory-only failure), this leaves the session's
    ACTUAL transaction aborted at the Postgres level — precisely "a fresh
    error from the upsert/commit itself" that ``graph_runner.py``'s own
    rollback-first comment names as the case its
    rollback-first guard exists for, except here it escapes ``run_graph``
    entirely (the same double-failure shape as the sibling test) rather
    than being caught by that guard.

    Without ``_execute_manual_run``'s own rollback, ``release_run_lock``'s
    ``db.execute(pg_advisory_unlock(...))``
    hits the still-aborted transaction and raises
    ``asyncpg.exceptions.InFailedSQLTransactionError`` (wrapped in a
    SQLAlchemy ``DBAPIError``); ``release_run_lock`` swallows it (by
    design — a best-effort ``finally`` helper) and logs at ERROR, so the
    unlock statement never actually reaches Postgres and the lock strands
    silently — exactly the symptom the run lock exists to prevent, on a path it
        did not otherwise close.

    Checked from a SEPARATE engine (see the
    sibling test's docstring for why re-checking via `session_factory`,
    the run's own engine, would be vacuous here too).

    Mutation-proven: removing ONLY the ``await db.rollback()`` added to
    ``_execute_manual_run``'s ``except`` block (restoring the earlier shape
    that only logs) turns the lock assertion below RED — the separate-
    engine `try_acquire_run_lock` finds the lock still held. Restoring the
    rollback → green.
    """
    user, automation = await _make_committed_automation(session_factory)
    instance = await _fetch_instance(session_factory, automation.id)
    instance_id = instance.id

    call_count = {"n": 0}

    async def _fail_once_then_bad_sql(db, *args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated close_automation_run failure (test)")
        # A GENUINE Postgres-level error (not a Python-only raise) — leaves
        # the session's actual transaction aborted, unlike the sibling
        # test's always-Python-side double failure.
        await db.execute(text("SELECT 1/0"))

    with (
        _patched_supervisor(result_response="ok"),
        patch.object(graph_runner_mod, "close_automation_run", _fail_once_then_bad_sql),
    ):
        started = await manual_run_module.start_manual_run(
            automation.id, session_factory=session_factory
        )
        assert started is True
        # Must not raise out here — `_execute_manual_run` swallows every
        # exception; a raise escaping to this test would itself be a
        # (different) regression.
        await _drain_background_tasks()

    assert call_count["n"] == 2, (
        "expected the recovery retry to have called close_automation_run again"
    )

    # --- the advisory lock was released, not stranded on a poisoned
    # transaction — checked from a SEPARATE engine.
    # ------------------------------------------------------------------
    check_engine = create_async_engine(ASYNC_URL)
    try:
        check_factory = async_sessionmaker(check_engine, expire_on_commit=False)
        async with check_factory() as check_session:
            reacquired = await try_acquire_run_lock(check_session, instance_id)
            assert reacquired, (
                "the advisory lock for this instance must have been released — a "
                "stranded lock (from a poisoned transaction) would 409 every future "
                "manual 'Run now' forever"
            )
            await release_run_lock(check_session, instance_id)
            await check_session.commit()
    finally:
        await check_engine.dispose()


# ===========================================================================
# Personas govern automations: an instance of an ADMIN
# blueprint runs only while a persona its owner is connected to offers it.
# ===========================================================================


async def _disconnect(maker: async_sessionmaker, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    async with maker() as session:
        await session.execute(
            UserPersona.__table__.delete().where(
                UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
            )
        )
        await session.commit()


async def _latest_run_status(maker: async_sessionmaker, instance_id: uuid.UUID) -> str | None:
    async with maker() as session:
        result = await session.execute(
            select(AutomationRun.status)
            .where(AutomationRun.instance_id == instance_id)
            .order_by(AutomationRun.started_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


async def _run_now(
    maker: async_sessionmaker, automation_id: uuid.UUID, dispatch: AsyncMock
) -> None:
    with patch(f"{_RUNNER}.run_free_prompt_step", dispatch):
        started = await manual_run_module.start_manual_run(automation_id, session_factory=maker)
        assert started is True
        await _drain_background_tasks()


def _ok_dispatch() -> AsyncMock:
    from backend.agents.supervisor import SupervisorResult

    return AsyncMock(return_value=SupervisorResult(response="Digest.", persona_name="email"))


@pytest.mark.asyncio
async def test_shared_instance_refused_after_disconnect_runs_again_after_reconnect(
    session_factory,
):
    """The pinned-skill rule applied to the blueprint itself.
    Connected: the run succeeds. Disconnected from the only offering
    persona: the next run is refused before any model call — run row
    ``rbac_denied``, instance ``status='error'`` with a ``last_error``
    naming the rule (never a skill). Reconnected: the owner's own resume
    makes it runnable again, no admin action on the instance."""
    from backend.services.automation_blueprints import (
        list_available_blueprints,
        resume_instance,
    )

    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona = await _make_persona_committed(session_factory, model.id, name="Reporter")
    await _attach_persona_to_automation(session_factory, persona.id, automation.id)
    await _connect(session_factory, user.id, persona.id)

    dispatch = _ok_dispatch()
    await _run_now(session_factory, automation.id, dispatch)
    instance = await _fetch_instance(session_factory, automation.id)
    assert instance.status == AutomationStatus.ACTIVE
    assert await _latest_run_status(session_factory, instance.id) == AutomationRunStatus.SUCCESS
    assert dispatch.await_count == 1

    await _disconnect(session_factory, user.id, persona.id)
    dispatch = _ok_dispatch()
    await _run_now(session_factory, automation.id, dispatch)
    instance = await _fetch_instance(session_factory, automation.id)
    assert dispatch.await_count == 0, "a refused run must not reach the model"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "none of your personas offers this automation" in instance.last_error
    assert "resume this automation" in instance.last_error
    assert "skill" not in instance.last_error
    assert await _latest_run_status(session_factory, instance.id) == AutomationRunStatus.RBAC_DENIED

    # Still listed for its owner (manageable), but not enableable.
    [row] = [b for b in await list_available_blueprints(user.id) if b.id == automation.id]
    assert row.enabled_for_me is True
    assert row.enableable is False
    assert row.enableable_reason == "none of your personas offers this automation"

    await _connect(session_factory, user.id, persona.id)
    resumed = await resume_instance(user.id, automation.id)
    assert resumed.status == AutomationStatus.ACTIVE
    dispatch = _ok_dispatch()
    await _run_now(session_factory, automation.id, dispatch)
    instance = await _fetch_instance(session_factory, automation.id)
    assert dispatch.await_count == 1
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None
    assert await _latest_run_status(session_factory, instance.id) == AutomationRunStatus.SUCCESS


@pytest.mark.asyncio
async def test_shared_instance_refused_when_the_offering_persona_is_disabled(session_factory):
    """ "usable" includes enabled — a connection to a disabled
    persona offers nothing, so the run is refused the same way."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    persona = await _make_persona_committed(session_factory, model.id, name="Paused")
    await _attach_persona_to_automation(session_factory, persona.id, automation.id)
    await _connect(session_factory, user.id, persona.id)
    async with session_factory() as session:
        row = await session.get(Persona, persona.id)
        row.enabled = False
        await session.commit()

    dispatch = _ok_dispatch()
    await _run_now(session_factory, automation.id, dispatch)
    instance = await _fetch_instance(session_factory, automation.id)
    assert dispatch.await_count == 0
    assert instance.status == AutomationStatus.ERROR
    assert "none of your personas offers this automation" in (instance.last_error or "")


@pytest.mark.asyncio
async def test_private_automation_needs_no_persona_to_run(session_factory):
    """The persona link governs ADMIN blueprints only — the owner's own private
    automation has no persona link and still runs (the positive control
    for the gate's ``user_id IS NULL`` scope)."""
    _user, automation = await _make_committed_automation(session_factory)
    dispatch = _ok_dispatch()
    await _run_now(session_factory, automation.id, dispatch)
    instance = await _fetch_instance(session_factory, automation.id)
    assert dispatch.await_count == 1
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_pin_shared_blueprint_pins_the_one_usable_offering_persona(session_factory):
    """The delivery-thread pin is chosen among the
    offering personas the owner is connected to AND may use. Three
    personas offer the blueprint: one connected and enabled, one connected
    but disabled, one not connected — the run goes through (the first one
    offers it) and the thread is pinned to exactly that one."""
    user, automation = await _make_committed_automation(session_factory, shared=True)
    model = await _make_model_committed(session_factory)
    usable = await _make_persona_committed(session_factory, model.id, name="Usable")
    disabled = await _make_persona_committed(session_factory, model.id, name="Disabled")
    stranger = await _make_persona_committed(session_factory, model.id, name="Stranger")
    for p in (usable, disabled, stranger):
        await _attach_persona_to_automation(session_factory, p.id, automation.id)
    await _connect(session_factory, user.id, usable.id)
    await _connect(session_factory, user.id, disabled.id)
    async with session_factory() as session:
        row = await session.get(Persona, disabled.id)
        row.enabled = False
        await session.commit()

    await _run_now(session_factory, automation.id, _ok_dispatch())

    refreshed = await _fetch_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    (delivery_thread_id,) = await _fetch_user_conversation_ids(session_factory, user.id) - {
        refreshed.conversation_id
    }
    assert await _fetch_conversation_personas(session_factory, delivery_thread_id) == [usable.id]
