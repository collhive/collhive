"""Integration tests for GET /api/automations/{id}/runs — the caller's own run history for an
automation's instance,
newest first, backing the automation instance view's "Recent runs" table.

Works identically for the caller's own PRIVATE automation and their own
instance of a shared (admin-authored) blueprint — see
``backend.services.automations.list_automation_runs``'s own docstring for
why this read is not restricted to one or the other the way the mutating
``/blueprints/{id}/instance*`` routes are.

Harness mirrors ``test_automation_deliveries_api.py`` verbatim (session-
scoped migrated schema via the global conftest, a per-test rolled-back
transactional session, an ``_authed_app`` overriding only
``get_current_user``).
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
from backend.main import create_app
from backend.services._conversations_persistence import create_conversation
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


async def _make_automation_with_instance(
    db: AsyncSession, owner: User, *, blueprint_owner: User | None = None
) -> tuple[Automation, AutomationInstance]:
    """A minimal automation + the given *owner*'s own instance of it.

    ``blueprint_owner`` (defaults to *owner*) lets a caller build a SHARED
    blueprint (``user_id=None``... not modeled here since there is no admin
    authoring surface — every Automation row in this test file is owned by
    SOME user) enabled by a second, different ``owner`` — mirrors the shape
    ``test_automation_blueprints_api.py`` uses for its own "not the
    authoring user" cases.
    """
    automation_owner = blueprint_owner if blueprint_owner is not None else owner
    automation = Automation(
        user_id=automation_owner.id,
        display_name="Test Automation",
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


async def _make_run(
    db: AsyncSession,
    instance: AutomationInstance,
    *,
    status: str = AutomationRunStatus.SUCCESS,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    error: str | None = None,
    token_usage: dict | None = None,
) -> AutomationRun:
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=status,
        started_at=started_at or datetime.now(UTC),
        finished_at=finished_at,
        error=error,
        token_usage=token_usage,
    )
    db.add(run)
    await db.flush()
    return run


async def _add_delivery_conversation(
    db: AsyncSession,
    user: User,
    run: AutomationRun,
    step: AutomationStep,
    *,
    created_at: datetime | None = None,
) -> uuid.UUID:
    """*created_at* lets a test set an EXPLICIT, distinct timestamp — the column's server default
    is ``now()``, and
    Postgres's ``now()`` is ``transaction_timestamp()`` (constant for the
    whole transaction), so two rows inserted without an explicit value
    inside the same transaction/session are NOT distinguishable by
    ``created_at`` at all — a test relying on insertion order to prove an
    ordering assertion is vacuous unless it forces the values apart."""
    conversation = await create_conversation(db, user.id, title="delivery")
    delivery = AutomationRunDelivery(
        run_id=run.id, step_id=step.id, conversation_id=conversation.id
    )
    if created_at is not None:
        delivery.created_at = created_at
    db.add(delivery)
    await db.flush()
    return conversation.id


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


@pytest.mark.asyncio
async def test_run_history_unknown_automation_404(db):
    user = await _make_role_user(db)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{uuid.uuid4()}/runs")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_run_history_another_users_automation_404(db):
    """Ownership boundary — a user with no instance of this
    automation gets 404, indistinguishable from an unknown id."""
    owner = await _make_role_user(db)
    other = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, owner)
    await _make_run(db, instance)
    await db.commit()

    app = _authed_app(other)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_run_history_empty_when_never_run(db):
    user = await _make_role_user(db)
    automation, _instance = await _make_automation_with_instance(db, user)
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_run_history_newest_first_and_bounded_by_limit(db):
    user = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, user)
    now = datetime.now(UTC)
    r1 = await _make_run(db, instance, started_at=now - timedelta(minutes=30))
    r2 = await _make_run(db, instance, started_at=now - timedelta(minutes=20))
    r3 = await _make_run(db, instance, started_at=now - timedelta(minutes=10))
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs", params={"limit": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert [row["id"] for row in body] == [str(r3.id), str(r2.id)]
    assert str(r1.id) not in [row["id"] for row in body]


@pytest.mark.asyncio
async def test_run_history_fields_and_no_delivery_conversation_id_is_null(db):
    user = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, user)
    run = await _make_run(
        db,
        instance,
        status=AutomationRunStatus.ERROR,
        finished_at=datetime.now(UTC),
        error="a mutating skill was refused under the read-only ceiling — nothing was changed",
        token_usage={"input_tokens": 100, "output_tokens": 50},
    )
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp.status_code == 200
    row = resp.json()[0]
    assert row["id"] == str(run.id)
    assert row["status"] == "error"
    assert row["error"] == (
        "a mutating skill was refused under the read-only ceiling — nothing was changed"
    )
    assert row["token_usage"] == {"input_tokens": 100, "output_tokens": 50}
    assert row["conversation_id"] is None


@pytest.mark.asyncio
async def test_run_history_conversation_id_is_most_recent_delivery_for_double_delivery_run(db):
    """A run that delivered successfully
    and then failed later in the same graph writes TWO
    ``automation_run_deliveries`` rows for the SAME run (different
    conversations). ``conversation_id`` must resolve to the LATER
    (failure) thread — the one that matches the run's own final status —
    never the earlier success thread.

    the two rows are given EXPLICIT, distinct
    ``created_at`` values two minutes apart, rather than relying on
    insertion order within one transaction — Postgres's ``now()`` is
    ``transaction_timestamp()`` (constant for the whole transaction), so
    two server-defaulted inserts in the same transaction/session are NOT
    distinguishable by ``created_at`` at all, making an ordering
    assertion built on them vacuous (it cannot go red for the bug it
    names: flipping the service's ``.asc()`` to
    ``.desc()`` left the pre-fix version of this test GREEN)."""
    user = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, user)
    step = await _make_delivery_step(db, automation)
    run = await _make_run(db, instance, status=AutomationRunStatus.ERROR)
    now = datetime.now(UTC)

    success_conversation_id = await _add_delivery_conversation(
        db, user, run, step, created_at=now - timedelta(minutes=2)
    )
    # A second delivery row for the SAME run, written later (mirrors
    # graph_runner.py's failure-delivery path running strictly after any
    # earlier success delivery within the same run).
    failure_conversation_id = await _add_delivery_conversation(
        db, user, run, step, created_at=now - timedelta(minutes=1)
    )
    await db.commit()

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp.status_code == 200
    row = resp.json()[0]
    assert row["conversation_id"] == str(failure_conversation_id)
    assert row["conversation_id"] != str(success_conversation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("insert_order", ["greater_id_first", "smaller_id_first"])
async def test_run_history_conversation_id_is_deterministic_for_tied_created_at(db, insert_order):
    """Two DIFFERENT
    delivery/chat steps in one graph can both write their
    ``automation_run_deliveries`` row inside the SAME transaction (nothing
    in the graph model restricts a blueprint to one delivery step — see
    ``graph_runner.py``'s own module docstring), so their ``created_at``
    values tie. The resolution must be a DETERMINISTIC tiebreak (`id`
    ascending) — not "whichever order Postgres happens to return a tie
    in," which for a bare ``created_at`` order (no id tiebreak) empirically
    agrees with physical/heap insertion order roughly as often as it
    disagrees (6 runs of the ORIGINAL random-id version of this test
    against the mutated service went 3 green / 3 red — a coin flip, not a
    guard).

    Fixed by assigning EXPLICIT, fixed ids to the two rows — a "greater"
    and a "smaller" one by construction, not by comparing randomly
    generated UUIDs after the fact — and parametrizing over BOTH insertion
    orders. The correct code (`created_at.asc(), id.asc()`, last-write-wins)
    must resolve to the GREATER id's conversation EITHER way, since the id
    tiebreak makes the result insertion-order-independent; a version with
    the tiebreak dropped resolves to whatever a bare ``created_at.asc()``
    tie returns, which correlates with heap/insertion order — inserting
    the GREATER id FIRST is the parametrized case most likely to disagree
    with "greater id always wins," since a heap scan then tends to return
    it first (i.e. iterated FIRST, so overwritten by the "last write wins"
    loop) rather than last."""
    user = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, user)
    step_a = await _make_delivery_step(db, automation)
    step_b = await _make_delivery_step(db, automation)
    run = await _make_run(db, instance)
    tied_at = datetime.now(UTC)

    # Fixed, explicit ids — not compared after the fact, chosen so the
    # ordering is known BEFORE either row is created.
    smaller_id = uuid.UUID(int=1)
    greater_id = uuid.UUID(int=2)

    conv_greater = await create_conversation(db, user.id, title="greater")
    conv_smaller = await create_conversation(db, user.id, title="smaller")
    delivery_greater = AutomationRunDelivery(
        id=greater_id,
        run_id=run.id,
        step_id=step_a.id,
        conversation_id=conv_greater.id,
        created_at=tied_at,
    )
    delivery_smaller = AutomationRunDelivery(
        id=smaller_id,
        run_id=run.id,
        step_id=step_b.id,
        conversation_id=conv_smaller.id,
        created_at=tied_at,
    )

    if insert_order == "greater_id_first":
        db.add(delivery_greater)
        await db.flush()
        db.add(delivery_smaller)
        await db.flush()
    else:
        db.add(delivery_smaller)
        await db.flush()
        db.add(delivery_greater)
        await db.flush()
    await db.commit()

    # The correct (created_at, id) tiebreak always resolves to the
    # GREATER id's conversation, regardless of which row was physically
    # inserted first.
    expected_conversation_id = conv_greater.id

    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp1 = await client.get(f"/api/automations/{automation.id}/runs")
        resp2 = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp1.status_code == 200
    assert resp2.status_code == 200
    conv1 = resp1.json()[0]["conversation_id"]
    conv2 = resp2.json()[0]["conversation_id"]
    assert conv1 == conv2, "the tied resolution must be stable across repeated reads"
    assert conv1 == str(expected_conversation_id)


@pytest.mark.asyncio
async def test_run_history_works_for_shared_blueprint_instance_not_just_private(db):
    """Unlike the mutating ``/blueprints/{id}/instance*`` surface (guarded
    by ``_require_shared_blueprint`` against a private automation), this
    READ works uniformly regardless of who authored the blueprint — here
    the automation is authored by a DIFFERENT user than the one enabling
    it, exactly like a real shared-blueprint enabler."""
    author = await _make_role_user(db)
    enabler = await _make_role_user(db)
    automation, instance = await _make_automation_with_instance(db, enabler, blueprint_owner=author)
    run = await _make_run(db, instance)
    await db.commit()

    app = _authed_app(enabler)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp.status_code == 200
    assert [row["id"] for row in resp.json()] == [str(run.id)]

    # The AUTHOR (who never enabled it themselves) has no instance and gets 404.
    app2 = _authed_app(author)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
        resp2 = await client.get(f"/api/automations/{automation.id}/runs")
    assert resp2.status_code == 404
