"""Integration tests for the automation graph model.

Covers the new-in-0076 graph primitives layered on top of the existing
linear automation model:
  - automation_paths / automation_edges CRUD + ORM relationships.
  - The composite FK (from_step_id, outcome_key) -> automation_paths
    (condition_step_id, outcome_key): a branch edge naming a real outcome is
    accepted; a branch edge naming an outcome that doesn't exist is
    REJECTED; a plain (outcome_key IS NULL) edge is NEVER constrained by
    this FK (Postgres FK MATCH SIMPLE — any NULL column skips the check).
  - automation_edges' other constraints: no self-loop, UNIQUE(from, to, outcome_key).
  - automation_steps.container_step_id ON DELETE CASCADE: deleting a
    for_each step deletes its body.
  - automation_steps.output_key UNIQUE(automation_id, output_key), with
    multiple NULLs permitted (plain UNIQUE semantics in Postgres).
  - The new (kind, subtype) pairs (condition/expression, for_each/for_each)
    are usable via the ORM.
  - Existing LINEAR automations (no edges/paths at all — the pre-graph
    shape) still load and behave exactly as before — the old role+position
    path is unaffected by this additive migration.
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import selectinload

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    MaxAutonomy,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationDeliveryWebhook,
    AutomationEdge,
    AutomationPath,
    AutomationStep,
    AutomationTriggerWebhook,
)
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
    await db.flush()
    user = User(
        email=f"graph-test-{uuid.uuid4()}@example.com",
        display_name="Graph Tester",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_automation(db: AsyncSession, user: User) -> Automation:
    automation = Automation(
        user_id=user.id,
        display_name="Graph automation",
    )
    db.add(automation)
    await db.flush()
    return automation


def _make_block(kind: str, subtype: str, **kwargs) -> AutomationBlock:
    return AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=f"{kind}/{subtype} test block",
        config={},
        parameter_schema={},
        caps={},
        max_autonomy=kwargs.pop("max_autonomy", None),
        **kwargs,
    )


async def _make_step(
    db: AsyncSession,
    automation: Automation,
    block: AutomationBlock,
    role: str,
    position: int = 0,
    **kwargs,
) -> AutomationStep:
    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role=role,
        position=position,
        params={},
        **kwargs,
    )
    db.add(step)
    await db.flush()
    return step


# ---------------------------------------------------------------------------
# automation_paths / automation_edges — CRUD + relationships
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_path_and_edge_crud_and_relationships(db: AsyncSession) -> None:
    """A condition step with two named outcomes, each branching to a different
    action step, resolves correctly via the ORM relationships."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    condition_block = _make_block(AutomationBlockKind.CONDITION, "expression")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([condition_block, action_block])
    await db.flush()

    condition_step = await _make_step(db, automation, condition_block, StepRole.CONDITION)
    yes_step = await _make_step(db, automation, action_block, StepRole.ACTION, position=0)
    no_step = await _make_step(db, automation, action_block, StepRole.ACTION, position=1)

    yes_path = AutomationPath(
        automation_id=automation.id,
        condition_step_id=condition_step.id,
        outcome_key="yes",
        name="Overdue",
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

    yes_edge = AutomationEdge(
        automation_id=automation.id,
        from_step_id=condition_step.id,
        to_step_id=yes_step.id,
        outcome_key="yes",
    )
    no_edge = AutomationEdge(
        automation_id=automation.id,
        from_step_id=condition_step.id,
        to_step_id=no_step.id,
        outcome_key="no",
    )
    db.add_all([yes_edge, no_edge])
    await db.flush()

    await db.refresh(yes_path)
    await db.refresh(yes_edge)

    assert yes_path.condition_step_id == condition_step.id
    assert yes_path.automation_id == automation.id
    assert yes_edge.from_step_id == condition_step.id
    assert yes_edge.to_step_id == yes_step.id
    assert yes_edge.outcome_key == "yes"

    # Relationships resolve.
    await db.refresh(condition_step, attribute_names=["paths", "outgoing_edges"])
    path_keys = {p.outcome_key for p in condition_step.paths}
    assert path_keys == {"yes", "no"}
    edge_targets = {e.to_step_id for e in condition_step.outgoing_edges}
    assert edge_targets == {yes_step.id, no_step.id}


@pytest.mark.asyncio
async def test_edge_composite_fk_rejects_unmatched_outcome_key(db: AsyncSession) -> None:
    """A branch edge naming an outcome_key with NO matching automation_paths row
    is rejected by the composite FK."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    condition_block = _make_block(AutomationBlockKind.CONDITION, "expression")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([condition_block, action_block])
    await db.flush()

    condition_step = await _make_step(db, automation, condition_block, StepRole.CONDITION)
    target_step = await _make_step(db, automation, action_block, StepRole.ACTION)

    # Deliberately do NOT create a matching automation_paths row for "maybe".
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_edges "
                "(id, automation_id, from_step_id, to_step_id, outcome_key) "
                "VALUES (gen_random_uuid(), :aid, :fid, :tid, 'maybe')"
            ),
            {"aid": str(automation.id), "fid": str(condition_step.id), "tid": str(target_step.id)},
        )
        await db.flush()


@pytest.mark.asyncio
async def test_edge_null_outcome_key_not_constrained_by_composite_fk(db: AsyncSession) -> None:
    """A plain edge (outcome_key IS NULL) is NEVER checked by the composite FK —
    it succeeds even though the 'from' step has no automation_paths row at all
    (Postgres FK MATCH SIMPLE: any NULL column in a composite FK skips the check)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    trigger_block = _make_block(AutomationBlockKind.TRIGGER, "scheduled")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([trigger_block, action_block])
    await db.flush()

    trigger_step = await _make_step(db, automation, trigger_block, StepRole.TRIGGER)
    action_step = await _make_step(db, automation, action_block, StepRole.ACTION)

    # trigger_step has NO automation_paths row (it isn't even a condition) —
    # a plain edge from it must still succeed.
    edge = AutomationEdge(
        automation_id=automation.id,
        from_step_id=trigger_step.id,
        to_step_id=action_step.id,
        outcome_key=None,
    )
    db.add(edge)
    await db.flush()  # Should not raise.
    assert edge.id is not None


@pytest.mark.asyncio
async def test_edge_no_self_loop_rejected(db: AsyncSession) -> None:
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()
    step = await _make_step(db, automation, block, StepRole.ACTION)

    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_edges "
                "(id, automation_id, from_step_id, to_step_id, outcome_key) "
                "VALUES (gen_random_uuid(), :aid, :sid, :sid, NULL)"
            ),
            {"aid": str(automation.id), "sid": str(step.id)},
        )
        await db.flush()


@pytest.mark.asyncio
async def test_edge_unique_from_to_outcome(db: AsyncSession) -> None:
    """A duplicate (from_step_id, to_step_id, outcome_key) branch edge (real,
    non-NULL outcome_key) is rejected. The plain-edge case (both outcome_key
    NULL) is ALSO rejected now via ``NULLS NOT DISTINCT`` — see
    test_edge_null_outcome_key_duplicates_rejected below."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    condition_block = _make_block(AutomationBlockKind.CONDITION, "expression")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([condition_block, action_block])
    await db.flush()
    condition_step = await _make_step(db, automation, condition_block, StepRole.CONDITION)
    target_step = await _make_step(db, automation, action_block, StepRole.ACTION)
    db.add(
        AutomationPath(
            automation_id=automation.id,
            condition_step_id=condition_step.id,
            outcome_key="yes",
            name="Yes",
            color="#000000",
            when="true",
        )
    )
    await db.flush()

    db.add(
        AutomationEdge(
            automation_id=automation.id,
            from_step_id=condition_step.id,
            to_step_id=target_step.id,
            outcome_key="yes",
        )
    )
    await db.flush()

    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_edges "
                "(id, automation_id, from_step_id, to_step_id, outcome_key) "
                "VALUES (gen_random_uuid(), :aid, :fid, :tid, 'yes')"
            ),
            {
                "aid": str(automation.id),
                "fid": str(condition_step.id),
                "tid": str(target_step.id),
            },
        )
        await db.flush()


@pytest.mark.asyncio
async def test_edge_null_outcome_key_duplicates_rejected(db: AsyncSession) -> None:
    """With ``NULLS NOT DISTINCT`` (PG15+) on the edge UNIQUE constraint, two
    edges with the SAME (from_step_id, to_step_id) and outcome_key IS NULL are
    REJECTED — the plain-edge duplicate loophole (Postgres's default treating
    NULL as distinct from itself) is closed at the DB, so a redundant A→B plain
    edge can't be inserted twice. DB-enforced, not left to app-layer."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()
    step_a = await _make_step(db, automation, block, StepRole.ACTION, position=0)
    step_b = await _make_step(db, automation, block, StepRole.ACTION, position=1)

    db.add(
        AutomationEdge(automation_id=automation.id, from_step_id=step_a.id, to_step_id=step_b.id)
    )
    await db.flush()

    # A second, identical plain edge is now rejected by the NULLS NOT DISTINCT
    # unique constraint (uq_automation_edges_from_to_outcome).
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_edges "
                "(id, automation_id, from_step_id, to_step_id, outcome_key) "
                "VALUES (gen_random_uuid(), :aid, :fid, :tid, NULL)"
            ),
            {"aid": str(automation.id), "fid": str(step_a.id), "tid": str(step_b.id)},
        )
        await db.flush()


# ---------------------------------------------------------------------------
# container_step_id — for_each nesting + CASCADE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_container_step_id_cascade_deletes_body(db: AsyncSession) -> None:
    """Deleting a for_each step CASCADE-deletes the steps nested inside it
    (container_step_id ON DELETE CASCADE — locked decision)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    for_each_block = _make_block(AutomationBlockKind.FOR_EACH, "for_each")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([for_each_block, action_block])
    await db.flush()

    for_each_step = await _make_step(db, automation, for_each_block, StepRole.FOR_EACH)
    body_step_1 = await _make_step(
        db,
        automation,
        action_block,
        StepRole.ACTION,
        position=0,
        container_step_id=for_each_step.id,
    )
    body_step_2 = await _make_step(
        db,
        automation,
        action_block,
        StepRole.ACTION,
        position=1,
        container_step_id=for_each_step.id,
    )
    body_ids = [body_step_1.id, body_step_2.id]

    await db.delete(for_each_step)
    await db.flush()

    result = await db.execute(
        text("SELECT id FROM automation_steps WHERE id = ANY(:ids)"),
        {"ids": [str(i) for i in body_ids]},
    )
    assert result.fetchall() == [], "for_each body steps should have been cascade-deleted"


@pytest.mark.asyncio
async def test_container_step_id_top_level_unaffected(db: AsyncSession) -> None:
    """A top-level step (container_step_id IS NULL) is unaffected by deleting an
    unrelated for_each step."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    for_each_block = _make_block(AutomationBlockKind.FOR_EACH, "for_each")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([for_each_block, action_block])
    await db.flush()

    for_each_step = await _make_step(db, automation, for_each_block, StepRole.FOR_EACH)
    top_level_step = await _make_step(db, automation, action_block, StepRole.ACTION)

    await db.delete(for_each_step)
    await db.flush()

    result = await db.execute(
        text("SELECT id FROM automation_steps WHERE id = :id"), {"id": str(top_level_step.id)}
    )
    assert result.fetchone() is not None


# ---------------------------------------------------------------------------
# output_key — UNIQUE(automation_id, output_key), multiple NULLs allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_output_key_unique_per_automation(db: AsyncSession) -> None:
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()

    await _make_step(db, automation, block, StepRole.ACTION, position=0, output_key="digest")

    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_steps "
                "(id, automation_id, block_id, role, position, params, output_key) "
                "VALUES (gen_random_uuid(), :aid, :bid, 'action', 1, '{}', 'digest')"
            ),
            {"aid": str(automation.id), "bid": str(block.id)},
        )
        await db.flush()


@pytest.mark.asyncio
async def test_output_key_multiple_nulls_allowed(db: AsyncSession) -> None:
    """A plain UNIQUE(automation_id, output_key) already permits many NULLs in
    Postgres — legacy/back-compat steps with no output_key coexist fine."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()

    step_1 = await _make_step(db, automation, block, StepRole.ACTION, position=0)
    step_2 = await _make_step(db, automation, block, StepRole.ACTION, position=1)

    assert step_1.output_key is None
    assert step_2.output_key is None
    assert step_1.id != step_2.id  # Both inserts succeeded — no IntegrityError.


# ---------------------------------------------------------------------------
# output_key slug CHECK (migration 0077) — must match the reference grammar
# [A-Za-z0-9_]+ and not collide with the reserved roots trigger/each, so the
# namespace handle can't diverge from what automations/variables.py can parse.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_output_key_valid_slug_accepted(db: AsyncSession) -> None:
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()
    step = await _make_step(
        db, automation, block, StepRole.ACTION, position=0, output_key="overdue_1"
    )
    assert step.output_key == "overdue_1"


@pytest.mark.parametrize("bad_key", ["my-fetch", "a.b", "has space", "trigger", "each", ""])
@pytest.mark.asyncio
async def test_output_key_non_slug_or_reserved_rejected(db: AsyncSession, bad_key: str) -> None:
    """A non-grammar (hyphen/dot/space/empty) or reserved (trigger/each)
    output_key is rejected by ck_automation_steps_output_key_slug — the
    grammar can't reference such a handle, so the DB refuses it."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)
    block = _make_block(AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY)
    db.add(block)
    await db.flush()
    with pytest.raises(IntegrityError):
        await _make_step(db, automation, block, StepRole.ACTION, position=0, output_key=bad_key)


# ---------------------------------------------------------------------------
# New (kind, subtype) pairs usable via the ORM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_condition_expression_and_for_each_blocks_insertable(db: AsyncSession) -> None:
    condition_block = _make_block(AutomationBlockKind.CONDITION, "expression")
    for_each_block = _make_block(AutomationBlockKind.FOR_EACH, "for_each")
    db.add_all([condition_block, for_each_block])
    await db.flush()  # Should not raise.

    assert condition_block.id is not None
    assert for_each_block.id is not None


@pytest.mark.asyncio
async def test_bogus_kind_subtype_pair_still_rejected(db: AsyncSession) -> None:
    """A (kind, subtype) pair outside the widened closed set is still rejected."""
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO automation_blocks "
                "(id, kind, subtype, display_name, config, parameter_schema, caps, enabled) "
                "VALUES (gen_random_uuid(), 'for_each', 'bogus', 'X', '{}', '{}', '{}', true)"
            )
        )
        await db.flush()


# ---------------------------------------------------------------------------
# Backward compatibility — existing LINEAR automations (no edges/paths at
# all) still load and work exactly as before this additive migration.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_linear_automation_loads_unaffected(db: AsyncSession) -> None:
    """A pre-graph-shape automation (role+position chain, no edges, no paths,
    no container_step_id, no output_key) still loads and its steps resolve
    in the old (role, position) order — the old runner's exact read
    pattern. (The step-level ``next_run_at`` is not checked: it moved OFF
    ``AutomationStep`` entirely, onto ``AutomationInstanceStep``, by migration
    0094.)"""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    trigger_block = _make_block(AutomationBlockKind.TRIGGER, "scheduled")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    delivery_block = _make_block(AutomationBlockKind.DELIVERY, "chat")
    db.add_all([trigger_block, action_block, delivery_block])
    await db.flush()

    trigger_step = await _make_step(db, automation, trigger_block, StepRole.TRIGGER, position=0)
    action_step = await _make_step(db, automation, action_block, StepRole.ACTION, position=0)
    delivery_step = await _make_step(db, automation, delivery_block, StepRole.DELIVERY, position=1)

    # None of the new graph-model columns were set — confirm the defaults.
    for step in (trigger_step, action_step, delivery_step):
        assert step.container_step_id is None
        assert step.output_key is None

    # The old runner's query shape: order by (role, position). Alphabetically
    # role sorts action < delivery < trigger.
    result = await db.execute(
        select(AutomationStep)
        .where(AutomationStep.automation_id == automation.id)
        .order_by(AutomationStep.role, AutomationStep.position)
    )
    steps = result.scalars().all()
    assert [s.id for s in steps] == [action_step.id, delivery_step.id, trigger_step.id]
    assert len(steps) == 3
    # No automation_paths/automation_edges rows exist for this automation.
    paths = (
        (
            await db.execute(
                select(AutomationPath).where(AutomationPath.automation_id == automation.id)
            )
        )
        .scalars()
        .all()
    )
    edges = (
        (
            await db.execute(
                select(AutomationEdge).where(AutomationEdge.automation_id == automation.id)
            )
        )
        .scalars()
        .all()
    )
    assert paths == []
    assert edges == []


# ---------------------------------------------------------------------------
# Delete cascades
#
# AutomationTriggerWebhook.automation/.step and
# AutomationDeliveryWebhook.automation/.step were bare `backref`s with NO
# passive_deletes at all — deleting ANY webhook-triggered automation (or one
# with an outbound delivery webhook) raised IntegrityError (SQLAlchemy tried
# to UPDATE-null the sidecar row's NOT NULL automation_id before the DB's ON
# DELETE CASCADE could fire). AutomationPath.automation/.condition_step had
# the exact same bare-backref shape (inert until now — nothing wrote
# automation_paths rows before this change).
#
# passive_deletes=True alone only skips the *load* of an unloaded
# collection — if the collection is already loaded (e.g. a graph-aware
# selectinload), SQLAlchemy still nulls the loaded children's FKs. The fix
# is cascade="all, delete-orphan" alongside passive_deletes=True, which
# makes already-loaded children get an explicit DELETE instead.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_webhook_triggered_automation_cascades(db: AsyncSession) -> None:
    """Deleting an automation with an inbound trigger-webhook credential
    (automation_trigger_webhooks) must NOT raise IntegrityError — the sidecar
    row must be gone afterward (a live production 500)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    trigger_block = _make_block(AutomationBlockKind.TRIGGER, "webhook")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    delivery_block = _make_block(AutomationBlockKind.DELIVERY, "chat")
    db.add_all([trigger_block, action_block, delivery_block])
    await db.flush()

    trigger_step = await _make_step(db, automation, trigger_block, StepRole.TRIGGER, position=0)
    await _make_step(db, automation, action_block, StepRole.ACTION, position=0)
    await _make_step(db, automation, delivery_block, StepRole.DELIVERY, position=1)

    webhook = AutomationTriggerWebhook(
        webhook_id=f"wh-{uuid.uuid4()}",
        automation_id=automation.id,
        step_id=trigger_step.id,
        secret_hash="deadbeef",
        auth_type="token",
    )
    db.add(webhook)
    await db.flush()

    automation_id = automation.id
    await db.delete(automation)
    await db.flush()  # must not raise IntegrityError

    remaining = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == automation_id
            )
        )
    ).scalar_one_or_none()
    assert remaining is None


@pytest.mark.asyncio
async def test_delete_automation_with_delivery_webhook_cascades(db: AsyncSession) -> None:
    """Deleting an automation with an outbound delivery-webhook credential
    (automation_delivery_webhooks) must NOT raise IntegrityError."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    trigger_block = _make_block(AutomationBlockKind.TRIGGER, "scheduled")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    delivery_block = _make_block(AutomationBlockKind.DELIVERY, "webhook")
    db.add_all([trigger_block, action_block, delivery_block])
    await db.flush()

    await _make_step(db, automation, trigger_block, StepRole.TRIGGER, position=0)
    await _make_step(db, automation, action_block, StepRole.ACTION, position=0)
    delivery_step = await _make_step(db, automation, delivery_block, StepRole.DELIVERY, position=1)

    delivery_webhook = AutomationDeliveryWebhook(
        automation_id=automation.id,
        step_id=delivery_step.id,
        target_url="https://example.com/hook",
        auth_type="token",
        encrypted_secret=b"not-really-encrypted-for-this-test",
    )
    db.add(delivery_webhook)
    await db.flush()

    automation_id = automation.id
    await db.delete(automation)
    await db.flush()  # must not raise IntegrityError

    remaining = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == automation_id
            )
        )
    ).scalar_one_or_none()
    assert remaining is None


@pytest.mark.asyncio
async def test_delete_automation_with_condition_paths_cascades(db: AsyncSession) -> None:
    """Deleting an automation with condition-step paths + branch edges must
    NOT raise IntegrityError — AutomationPath.automation/.condition_step had
    the same bare-backref gap as the webhook sidecars (previously
    inert since nothing wrote automation_paths rows before this change)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    condition_block = _make_block(AutomationBlockKind.CONDITION, "expression")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([condition_block, action_block])
    await db.flush()

    condition_step = await _make_step(db, automation, condition_block, StepRole.CONDITION)
    yes_step = await _make_step(db, automation, action_block, StepRole.ACTION, position=0)

    yes_path = AutomationPath(
        automation_id=automation.id,
        condition_step_id=condition_step.id,
        outcome_key="yes",
        name="Overdue",
        color="#d9b878",
        when="true",
    )
    db.add(yes_path)
    await db.flush()

    yes_edge = AutomationEdge(
        automation_id=automation.id,
        from_step_id=condition_step.id,
        to_step_id=yes_step.id,
        outcome_key="yes",
    )
    db.add(yes_edge)
    await db.flush()

    automation_id = automation.id
    await db.delete(automation)
    await db.flush()  # must not raise IntegrityError

    remaining_paths = (
        await db.execute(
            select(AutomationPath).where(AutomationPath.automation_id == automation_id)
        )
    ).scalar_one_or_none()
    assert remaining_paths is None


@pytest.mark.asyncio
async def test_delete_automation_with_edges_eagerly_loaded(db: AsyncSession) -> None:
    """passive_deletes=True alone only skips the load of an
    UNLOADED collection. When Automation.edges is already loaded into the
    session (e.g. via a future graph-aware ``selectinload``), SQLAlchemy's
    default disposal for a NOT NULL FK with no delete cascade is to UPDATE
    it to NULL first — racing the DB's ON DELETE CASCADE and raising
    IntegrityError. cascade="all, delete-orphan" fixes this: loaded rows get
    an explicit DELETE instead. This test reproduces the exact eager-load
    shape."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    trigger_block = _make_block(AutomationBlockKind.TRIGGER, "scheduled")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    delivery_block = _make_block(AutomationBlockKind.DELIVERY, "chat")
    db.add_all([trigger_block, action_block, delivery_block])
    await db.flush()

    trigger_step = await _make_step(db, automation, trigger_block, StepRole.TRIGGER, position=0)
    action_step = await _make_step(db, automation, action_block, StepRole.ACTION, position=0)
    delivery_step = await _make_step(db, automation, delivery_block, StepRole.DELIVERY, position=1)

    db.add_all(
        [
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            ),
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            ),
        ]
    )
    await db.commit()

    automation_id = automation.id

    # Reload via a FRESH query with edges eagerly loaded (selectinload), the
    # exact shape of the failure.
    loaded = (
        await db.execute(
            select(Automation)
            .options(selectinload(Automation.edges))
            .where(Automation.id == automation_id)
        )
    ).scalar_one()
    assert len(loaded.edges) == 2, "edges must actually be loaded for this test to be meaningful"

    await db.delete(loaded)
    await db.flush()  # must not raise IntegrityError even though edges was pre-loaded

    remaining_edges = (
        await db.execute(
            select(AutomationEdge).where(AutomationEdge.automation_id == automation_id)
        )
    ).scalar_one_or_none()
    assert remaining_edges is None


@pytest.mark.asyncio
async def test_delete_for_each_step_with_contained_steps_eagerly_loaded(
    db: AsyncSession,
) -> None:
    """The last open passive_deletes-without-cascade instance:
    AutomationStep.contained_steps previously carried
    passive_deletes=True with no cascade="all, delete-orphan" — the exact
    gap test_delete_automation_with_edges_eagerly_loaded above
    demonstrates for Automation.edges. When a for_each step's
    contained_steps collection is already loaded into the session (e.g. a
    future graph-aware selectinload), deleting the for_each step must still
    CASCADE-delete its body via an explicit DELETE. Without
    cascade="all, delete-orphan", SQLAlchemy's default disposal for already-
    loaded children would instead UPDATE their (nullable) container_step_id
    to NULL first — racing ahead of, and defeating, the DB's own ON DELETE
    CASCADE, and leaving orphaned top-level body steps behind instead of
    deleting them (silent data-shape corruption, not even an IntegrityError,
    since the FK itself IS nullable)."""
    user = await _make_user(db)
    automation = await _make_automation(db, user)

    for_each_block = _make_block(AutomationBlockKind.FOR_EACH, "for_each")
    action_block = _make_block(
        AutomationBlockKind.ACTION, "ai_step", max_autonomy=MaxAutonomy.READ_ONLY
    )
    db.add_all([for_each_block, action_block])
    await db.flush()

    for_each_step = await _make_step(db, automation, for_each_block, StepRole.FOR_EACH)
    body_step_1 = await _make_step(
        db,
        automation,
        action_block,
        StepRole.ACTION,
        position=0,
        container_step_id=for_each_step.id,
    )
    body_step_2 = await _make_step(
        db,
        automation,
        action_block,
        StepRole.ACTION,
        position=1,
        container_step_id=for_each_step.id,
    )
    body_ids = [body_step_1.id, body_step_2.id]
    for_each_step_id = for_each_step.id
    await db.commit()

    # Reload via a FRESH query with contained_steps eagerly loaded
    # (selectinload), the exact shape the edges test reproduces above.
    loaded = (
        await db.execute(
            select(AutomationStep)
            .options(selectinload(AutomationStep.contained_steps))
            .where(AutomationStep.id == for_each_step_id)
        )
    ).scalar_one()
    assert len(loaded.contained_steps) == 2, (
        "contained_steps must actually be loaded for this test to be meaningful"
    )

    await db.delete(loaded)
    await db.flush()  # must not raise IntegrityError even though contained_steps was pre-loaded

    result = await db.execute(
        text("SELECT id FROM automation_steps WHERE id = ANY(:ids)"),
        {"ids": [str(i) for i in body_ids]},
    )
    assert result.fetchall() == [], "for_each body steps should have been cascade-deleted"
