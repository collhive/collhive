"""Integration tests for the user-facing automations SERVICE layer.

Proves the extraction out of ``backend/api/automations.py`` /
``backend/api/automation_webhooks.py`` is directly callable and
HTTP-agnostic — mirrors ``test_automation_blocks_service.py``'s pattern for
the admin block library. The full HTTP contract stays pinned by the
untouched characterization suites (``test_automations_api.py``,
``test_automation_graph_save.py``, ``test_automation_webhooks.py``, ...);
this file covers the service seam itself:

  services/automations.py
    1. list_user_blocks() returns AutomationBlockOut values for enabled
       action blocks (no HTTP anywhere).
    2. create_automation() persists the automation + 3 steps + the
       trigger->action->delivery edge chain atomically, owned by the caller,
       with the scheduler cursor on the trigger step.
    3. create_automation() with a bad action_block_id raises
       ValidationError(status_code=400) — a plain domain exception.
    4. create_automation() with an empty schedule raises
       ValidationError(status_code=400).
    5. get_automation() for another user's automation raises NotFoundError
       (indistinguishable from "does not exist" — the ownership boundary).
    6. update_automation(enabled=False) clears the trigger step's
       next_run_at; re-enabling recomputes it.
    7. resume_automation() on a non-'error' automation raises ConflictError.
    8. delete_automation() removes the automation AND its steps (cascade);
       another user's automation raises NotFoundError and deletes nothing.
    9. precheck_manual_run(): NotFoundError for a foreign automation;
       ValidationError(422) for a trigger_step_id that isn't a trigger step
       of the automation; ValidationError(400) for an omitted
       trigger_step_id on a multi-trigger automation.
   10. is_automation_active(): True for enabled+active, False for disabled,
       False for an unknown id.

  services/automation_webhooks.py
   11. rotate_webhook_secret() on a scheduled automation raises
       ConflictError; on a webhook automation it replaces the stored hash
       (hard cutover) and reveals the new plaintext exactly once.
   12. get_trigger_webhook_auth() returns a frozen TriggerWebhookAuth (not
       an ORM row) for a real webhook_id and None for an unknown one.

  services/automation_graph.py
   13. save_automation_graph() with a stale version raises ConflictError
       and writes nothing.
   14. save_automation_graph() with an in-place block_id swap raises
       GraphValidationFailedError carrying the field-addressable
       'block_id_changed' issue.
   15. save_automation_graph() resaving the automation's own graph with the
       correct version succeeds and advances updated_at (one transaction:
       lock -> validate -> reconcile -> commit).
   16. validate_automation_graph() returns the same issue list without
       writing anything and ignores the (stale) version.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.automations.webhooks import hash_secret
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
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.db.models.identity import User
from backend.schemas.automations import (
    AutomationCreate,
    AutomationGraphSave,
    AutomationOut,
    AutomationSchedule,
    AutomationUpdate,
    GraphEdgeIn,
    GraphStepIn,
)
from backend.services import automation_graph as graph_svc
from backend.services import automation_webhooks as webhooks_svc
from backend.services import automations as svc
from backend.services.automation_graph import GraphValidationFailedError
from backend.services.automation_webhooks import TriggerWebhookAuth
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.tests.fixtures.persona_access import own_automation_persona_id
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    """Run seed_automation_blocks() once against the test DB so tests can use
    the seeded trigger / ai_step / delivery blocks."""
    from unittest.mock import patch

    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(
        create_async_engine(ASYNC_URL),
        expire_on_commit=False,
    )

    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for webhook-url building (get_public_url
    raises RuntimeError otherwise) — mirrors test_automations_api.py's
    fixture of the same name."""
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


@pytest.fixture(scope="module")
def webhook_trigger_block_id(seeded_blocks) -> uuid.UUID:
    """A committed 'trigger/webhook' (token auth) block — not seeded by
    default (mirrors test_automation_webhooks.py's fixture)."""

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.TRIGGER,
                subtype="webhook",
                display_name="Webhook",
                description="Fire this automation via an inbound HTTP call.",
                config={"auth_type": "token"},
                parameter_schema={},
                enabled=True,
            )
            session.add(block)
            await session.commit()
            await session.refresh(block)
            block_id = block.id
            await session.close()
        await engine.dispose()
        return block_id

    return asyncio.run(_create())


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test). Publishing
# it via _current_test_session is what routes the service seam's session()
# into this same transaction (see conftest.patch_app_db_session).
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


async def _get_seeded_block(kind: str, subtype: str) -> AutomationBlock:
    """Fetch a seeded block via a fresh engine (the seed committed it)."""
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


async def _create_scheduled(
    user_id: uuid.UUID, name: str = "Svc automation", *, db: AsyncSession
) -> AutomationOut:
    persona_id = await own_automation_persona_id(db, user_id)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    return await svc.create_automation(
        user_id,
        AutomationCreate(
            display_name=name,
            persona_id=persona_id,
            trigger_block_id=trigger_block.id,
            action_block_id=ai_block.id,
            action_params={"prompt_template": "hi"},
            schedule=AutomationSchedule(interval_seconds=3600),
            delivery_block_id=delivery_block.id,
        ),
    )


def _trigger_step(out: AutomationOut):
    return next(s for s in out.steps if s.role == StepRole.TRIGGER)


# ===========================================================================
# services/automations.py
# ===========================================================================


@pytest.mark.asyncio
async def test_list_user_blocks_returns_action_blocks(db):
    user = await _make_user(db)
    blocks = await svc.list_user_blocks(user.id, AutomationBlockKind.ACTION)
    subtypes = {b.subtype for b in blocks}
    assert "ai_step" in subtypes
    # Every returned value is the API schema, never an ORM row.
    assert all(not isinstance(b, AutomationBlock) for b in blocks)


@pytest.mark.asyncio
async def test_create_automation_persists_steps_and_edge_chain(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)

    assert isinstance(out, AutomationOut)
    assert len(out.steps) == 3
    assert len(out.edges) == 2, "the trigger->action->delivery edge chain is written on create"
    assert _trigger_step(out).next_run_at is not None, "the scheduler cursor lives on the trigger"

    row = await db.get(Automation, out.id)
    assert row is not None and row.user_id == user.id
    step_count = len(
        (await db.execute(select(AutomationStep).where(AutomationStep.automation_id == out.id)))
        .scalars()
        .all()
    )
    assert step_count == 3


@pytest.mark.asyncio
async def test_create_automation_bad_action_block_raises_validation_400(db):
    user = await _make_user(db)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    with pytest.raises(ValidationError) as exc_info:
        await svc.create_automation(
            user.id,
            AutomationCreate(
                display_name="Bad",
                persona_id=await own_automation_persona_id(db, user.id),
                trigger_block_id=trigger_block.id,
                action_block_id=uuid.uuid4(),
                action_params={},
                schedule=AutomationSchedule(interval_seconds=3600),
                delivery_block_id=delivery_block.id,
            ),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_create_automation_empty_schedule_raises_validation_400(db):
    user = await _make_user(db)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    with pytest.raises(ValidationError) as exc_info:
        await svc.create_automation(
            user.id,
            AutomationCreate(
                display_name="No schedule",
                persona_id=await own_automation_persona_id(db, user.id),
                trigger_block_id=trigger_block.id,
                action_block_id=ai_block.id,
                action_params={},
                schedule=AutomationSchedule(),
                delivery_block_id=delivery_block.id,
            ),
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_get_automation_other_user_raises_not_found(db):
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    out = await _create_scheduled(user_a.id, db=db)

    mine = await svc.get_automation(user_a.id, out.id)
    assert mine.id == out.id

    with pytest.raises(NotFoundError):
        await svc.get_automation(user_b.id, out.id)


@pytest.mark.asyncio
async def test_update_disable_clears_and_enable_recomputes_trigger_cursor(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)

    disabled = await svc.update_automation(user.id, out.id, AutomationUpdate(enabled=False))
    assert disabled.enabled is False
    assert disabled.status == AutomationStatus.DISABLED
    assert _trigger_step(disabled).next_run_at is None

    enabled = await svc.update_automation(user.id, out.id, AutomationUpdate(enabled=True))
    assert enabled.enabled is True
    assert enabled.status == AutomationStatus.ACTIVE
    assert _trigger_step(enabled).next_run_at is not None


@pytest.mark.asyncio
async def test_resume_non_error_raises_conflict(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    with pytest.raises(ConflictError):
        await svc.resume_automation(user.id, out.id)


@pytest.mark.asyncio
async def test_delete_automation_cascades_steps_and_enforces_ownership(db):
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    out = await _create_scheduled(user_a.id, db=db)

    with pytest.raises(NotFoundError):
        await svc.delete_automation(user_b.id, out.id)
    assert await db.get(Automation, out.id) is not None

    await svc.delete_automation(user_a.id, out.id)
    assert await db.get(Automation, out.id) is None
    remaining = (
        (await db.execute(select(AutomationStep).where(AutomationStep.automation_id == out.id)))
        .scalars()
        .all()
    )
    assert remaining == []


@pytest.mark.asyncio
async def test_precheck_manual_run_domain_errors(db):
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    out = await _create_scheduled(user_a.id, db=db)

    # Ownership: another user gets NotFoundError.
    with pytest.raises(NotFoundError):
        await svc.precheck_manual_run(user_b.id, out.id, None)

    # A non-trigger step id (the action step) is a 422-hinted ValidationError.
    action_step = next(s for s in out.steps if s.role == StepRole.ACTION)
    with pytest.raises(ValidationError) as exc_info:
        await svc.precheck_manual_run(user_a.id, out.id, action_step.id)
    assert exc_info.value.status_code == 422

    # Single-trigger, no disambiguation needed — passes.
    await svc.precheck_manual_run(user_a.id, out.id, None)

    # Add a second trigger step: omitting trigger_step_id is now ambiguous.
    trigger = _trigger_step(out)
    db.add(
        AutomationStep(
            automation_id=out.id,
            block_id=trigger.block_id,
            role=StepRole.TRIGGER,
            position=1,
            params={"interval_seconds": 3600},
        )
    )
    await db.flush()
    with pytest.raises(ValidationError) as exc_info:
        await svc.precheck_manual_run(user_a.id, out.id, None)
    assert exc_info.value.status_code == 400
    # Naming one explicitly still passes.
    await svc.precheck_manual_run(user_a.id, out.id, trigger.id)


@pytest.mark.asyncio
async def test_is_automation_active(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)

    assert await svc.is_automation_active(out.id) is True
    await svc.update_automation(user.id, out.id, AutomationUpdate(enabled=False))
    assert await svc.is_automation_active(out.id) is False
    assert await svc.is_automation_active(uuid.uuid4()) is False


# ===========================================================================
# services/automation_webhooks.py
# ===========================================================================


@pytest.mark.asyncio
async def test_rotate_webhook_secret_scheduled_raises_conflict(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    with pytest.raises(ConflictError):
        await webhooks_svc.rotate_webhook_secret(user.id, out.id)


@pytest.mark.asyncio
async def test_rotate_webhook_secret_hard_cutover(db, webhook_trigger_block_id):
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    created = await svc.create_automation(
        user.id,
        AutomationCreate(
            display_name="Webhook automation",
            persona_id=await own_automation_persona_id(db, user.id),
            trigger_block_id=webhook_trigger_block_id,
            action_block_id=ai_block.id,
            action_params={},
            delivery_block_id=delivery_block.id,
        ),
    )
    assert created.webhooks[0].secret is not None

    rotated = await webhooks_svc.rotate_webhook_secret(user.id, created.id)
    assert rotated.webhooks[0].secret is not None
    assert rotated.webhooks[0].secret != created.webhooks[0].secret
    assert rotated.webhooks[0].url == created.webhooks[0].url, (
        "same webhook_id/URL, only the secret moves"
    )

    row = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == created.id
            )
        )
    ).scalar_one()
    assert row.secret_hash == hash_secret(rotated.webhooks[0].secret), (
        "old secret is dead on commit"
    )


@pytest.mark.asyncio
async def test_get_trigger_webhook_auth_value_object_and_none(db, webhook_trigger_block_id):
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    created = await svc.create_automation(
        user.id,
        AutomationCreate(
            display_name="Webhook automation",
            persona_id=await own_automation_persona_id(db, user.id),
            trigger_block_id=webhook_trigger_block_id,
            action_block_id=ai_block.id,
            action_params={},
            delivery_block_id=delivery_block.id,
        ),
    )
    webhook_id = created.webhooks[0].url.rsplit("/", 1)[-1]

    auth = await webhooks_svc.get_trigger_webhook_auth(webhook_id)
    assert isinstance(auth, TriggerWebhookAuth)
    assert auth.automation_id == created.id
    assert auth.step_id == _trigger_step(created).id, "the sidecar is keyed to the trigger step"
    assert auth.auth_type == "token"
    assert auth.secret_hash == hash_secret(created.webhooks[0].secret)
    assert auth.hmac_secret is None

    assert await webhooks_svc.get_trigger_webhook_auth("no-such-webhook") is None


# ===========================================================================
# services/automation_graph.py
# ===========================================================================


def _graph_payload_from(out: AutomationOut) -> AutomationGraphSave:
    """The automation's own current graph, resubmitted unchanged."""
    return AutomationGraphSave(
        steps=[
            GraphStepIn(
                id=s.id,
                block_id=s.block_id,
                role=s.role,
                position=s.position,
                params=s.params,
                output_key=s.output_key,
                container_step_id=s.container_step_id,
            )
            for s in out.steps
        ],
        edges=[
            GraphEdgeIn(
                from_step_id=e.from_step_id,
                to_step_id=e.to_step_id,
                outcome_key=e.outcome_key,
            )
            for e in out.edges
        ],
        paths=[],
        version=out.updated_at,
    )


@pytest.mark.asyncio
async def test_save_graph_stale_version_raises_conflict(db):
    """A stale-version save raises ConflictError AND writes nothing: re-reads the automation after
    the raise and asserts its
    state matches the post-rename state exactly, not some partially-applied
    write from the rejected payload.

    Includes an edges assertion: save_automation_graph's
    reconcile deletes ALL automation_edges (and automation_paths) as its
    FIRST write step, before any step mutation — so a regression that moved
    the version check even one statement later would delete the edge chain
    and leave updated_at/display_name/step-ids untouched, and this test
    would stay green while silently missing exactly that write. Comparing
    the edge (and path) sets closes that gap.
    """
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    payload = _graph_payload_from(out)
    # Advance updated_at via a rename — the payload's version is now stale.
    renamed = await svc.update_automation(
        user.id, out.id, AutomationUpdate(display_name="Renamed", enabled=False)
    )

    with pytest.raises(ConflictError):
        await graph_svc.save_automation_graph(user.id, out.id, payload)

    # Nothing was written: re-read matches the post-rename state exactly —
    # same version (no further commit advanced it), same display_name (the
    # rejected payload's implicit old name never landed), same step ids,
    # same edges/paths (the reconcile's first write step never ran).
    reread = await svc.get_automation(user.id, out.id)
    assert reread.updated_at == renamed.updated_at, "the rejected save must not advance updated_at"
    assert reread.display_name == "Renamed", "the rejected save must not touch other fields"
    assert {s.id for s in reread.steps} == {s.id for s in out.steps}, (
        "the rejected save must not touch steps"
    )
    assert {(e.from_step_id, e.to_step_id) for e in reread.edges} == {
        (e.from_step_id, e.to_step_id) for e in out.edges
    }, "the rejected save must not touch edges — the reconcile's first write step"
    assert len(reread.edges) == 2, "the trigger->action->delivery edge chain must survive intact"
    assert reread.paths == out.paths, "the rejected save must not touch paths"


@pytest.mark.asyncio
async def test_save_graph_block_id_swap_raises_graph_validation_failed(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    payload = _graph_payload_from(out)
    # Identity abuse: repoint the action step's id at a different block.
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    action = next(s for s in payload.steps if s.role == StepRole.ACTION)
    action.block_id = delivery_block.id

    with pytest.raises(GraphValidationFailedError) as exc_info:
        await graph_svc.save_automation_graph(user.id, out.id, payload)
    codes = {i.code for i in exc_info.value.issues}
    assert "block_id_changed" in codes


@pytest.mark.asyncio
async def test_save_graph_resave_succeeds_and_advances_version(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    payload = _graph_payload_from(out)

    saved = await graph_svc.save_automation_graph(user.id, out.id, payload)
    assert isinstance(saved, AutomationOut)
    assert saved.updated_at != out.updated_at, "a successful save advances the version"
    assert {s.id for s in saved.steps} == {s.id for s in out.steps}, "step identity survives"
    assert len(saved.edges) == 2
    assert _trigger_step(saved).next_run_at is not None, "cursor recomputed post-save"


@pytest.mark.asyncio
async def test_validate_graph_reports_issues_without_writing(db):
    user = await _make_user(db)
    out = await _create_scheduled(user.id, db=db)
    payload = _graph_payload_from(out)
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    action = next(s for s in payload.steps if s.role == StepRole.ACTION)
    action.block_id = delivery_block.id
    # A stale version must NOT matter for validate (read-only, no 409 path).
    await svc.update_automation(user.id, out.id, AutomationUpdate(display_name="Renamed"))

    result = await graph_svc.validate_automation_graph(user.id, out.id, payload)
    assert "block_id_changed" in {i.code for i in result.issues}

    # Nothing was written: the stored action step still points at its block.
    stored = await svc.get_automation(user.id, out.id)
    stored_action = next(s for s in stored.steps if s.role == StepRole.ACTION)
    assert (
        stored_action.block_id == next(s for s in out.steps if s.role == StepRole.ACTION).block_id
    )
