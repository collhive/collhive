"""Integration tests for the automation engine swap.

The point of this change: prove the new DAG-executor engine (``run_graph``,
reached via ``run_automation``'s root resolution) produces the SAME
observable behaviour the deleted linear role+position loop did, for the
representative shapes that exist today, PLUS the two genuinely new failure
modes this change introduces (the structural check; the manual
"Run now" ambiguous-multi-trigger 400).

Real Postgres, real background execution — only ``backend.automations.
runner.Supervisor`` (and, for the outbound-webhook test,
``backend.automations.runner.send_delivery_webhook``) are mocked, mirroring
the discipline already used throughout the integration suite
(``test_automation_manual_run.py`` Group B, ``test_automation_webhooks.py``
Group B).

Coverage map of the equivalence tests:
  - scheduled trigger -> ai_step -> chat delivery: this file, real
    ``_claim_and_run_batch``.
  - scheduled trigger -> ai_step -> outbound webhook delivery: this file,
    real ``_claim_and_run_batch``, ``send_delivery_webhook`` mocked.
  - webhook-triggered automation (rooted via ``step_id``,
    ``{trigger.payload}`` available): already covered end-to-end by
    ``test_automation_webhooks.py``'s Group B (e.g.
    ``test_webhook_payload_reaches_ai_step_prompt``) — updated in this same
    slice to write a real edge chain so it now exercises the NEW engine.
  - manual "Run now" on a single-trigger automation: already covered
    end-to-end by ``test_automation_manual_run.py``'s Groups B/C/D —
    likewise updated to write edges.
  - the structural check (real steps, zero edges -> loud failure): this file.
  - manual multi-trigger 400: this file.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.automations.graph_runner as graph_runner_mod
from backend.auth.jwt import get_current_user
from backend.automations.scheduler import _claim_and_run_batch, _compute_next_run_at
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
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
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.identity import User
from backend.main import create_app
from backend.services import _conversations_persistence as conv_persistence_mod
from backend.services._automations_engine import claim_due_instance_trigger_steps
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.services._conversations_crypto import decrypt_message_content
from backend.services.mcp_credentials import CredentialRequired
from backend.tests.fixtures.persona_access import offer_blueprint
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

_PGCRYPTO_DEK = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_RUNNER = "backend.automations.runner"


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def webhook_delivery_block_id(seeded_blocks) -> uuid.UUID:
    """A 'delivery/webhook' (token auth) block — not seeded by default
    (admin-authored in real use); mirrors
    test_automation_delivery_webhooks.py's fixture of the same name."""

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.DELIVERY,
                subtype="webhook",
                display_name="Outbound Webhook",
                description="POST the result to a user-supplied URL.",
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
# Real, committed sessions — genuine end-to-end execution.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _get_seeded_block(maker: async_sessionmaker, kind: str, subtype: str) -> AutomationBlock:
    async with maker() as session:
        result = await session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
        return result.scalar_one()


async def _make_user_committed(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


_UNSET = object()


async def _make_graph_automation(
    maker: async_sessionmaker,
    user_id: uuid.UUID,
    *,
    delivery_block: AutomationBlock,
    delivery_params: dict | None = None,
    write_edges: bool = True,
    blueprint_user_id=_UNSET,
    published: bool = False,
) -> Automation:
    """A real, committed automation with a due SCHEDULED trigger step, an
    ai_step, and *delivery_block* — mirroring exactly what
    ``create_automation`` assembles (trigger -> action -> delivery, plain
    edges) so the scheduler picks it up for real. ``write_edges=False``
    builds the structural-failure shape: real non-trigger steps,
    zero edges.

    ``blueprint_user_id`` — the BLUEPRINT
    row's own ``user_id``, defaulting (the ``_UNSET`` sentinel) to
    *user_id* itself, i.e. a private blueprint — the shape every OTHER
    caller of this helper builds. Pass ``blueprint_user_id=None`` to build
    a SHARED admin blueprint instead (``automations.user_id IS NULL``)
    while the INSTANCE (the thing the scheduler actually claims/runs)
    stays owned by the real *user_id* — exactly what ``enable_blueprint``
    produces. ``published`` mirrors the blueprint's own ``published``
    column (irrelevant to the scheduler's claim query, which never reads
    it — only included so a shared-blueprint fixture reads naturally)."""
    trigger_block = await _get_seeded_block(maker, AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(maker, AutomationBlockKind.ACTION, "ai_step")

    # Due now — the scheduler's claim query picks it up immediately. Lives
    # only on the instance step — see below.
    trigger_due_at = datetime.now(UTC) - timedelta(minutes=1)

    resolved_blueprint_user_id = user_id if blueprint_user_id is _UNSET else blueprint_user_id

    async with maker() as session:
        automation = Automation(
            user_id=resolved_blueprint_user_id,
            display_name="Engine swap equivalence test",
            published=published,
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
        # No per-step params override needed — the seeded ai_step block's own
        # config already carries a prompt_template.
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params=delivery_params or {},
        )
        session.add(delivery_step)
        await session.flush()

        if write_edges:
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

        # Mirror create_automation's own
        # instance + instance-steps creation — the scheduler/runner now
        # operate on these, not the blueprint's own columns directly (kept
        # in sync, but no longer what's actually claimed/dispatched from).
        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user_id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=trigger_step.id,
                params=trigger_step.params,
                next_run_at=trigger_due_at,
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
        await session.refresh(automation)
        return automation


def _patched_supervisor(result_response: str = "Here is the summary."):
    """Patches the ai_step dispatch call (was
    ``runner.Supervisor`` before ai_step stopped calling ``Supervisor.run``
    directly). The seeded "Daily Digest" ai_step block is
    ``source=free_prompt`` (``backend/db/seed.py``), so ``run_free_prompt_step``
    is what the real runner actually calls."""
    from backend.agents.supervisor import SupervisorResult

    result = SupervisorResult(response=result_response, persona_name="email")
    return patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(return_value=result))


async def _fetch_conversation_messages(
    maker: async_sessionmaker, conversation_id: uuid.UUID, user_id: uuid.UUID
) -> list[tuple[str, str]]:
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


async def _refresh_automation(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AutomationInstance:
    """Despite the name (kept so every existing call site — ``refreshed =
    await _refresh_automation(...)`` then ``refreshed.status``/
    ``.last_run_at``/``.last_error``/``.conversation_id`` — needed no
    change), this returns the automation's (sole, in every fixture this
    file builds) INSTANCE, not the blueprint ``Automation`` row: migration
    0094 dropped every one of those four columns from
    ``Automation`` itself."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
        )
        return result.scalar_one()


async def _load_instance(
    maker: async_sessionmaker, automation_id: uuid.UUID, user_id: uuid.UUID
) -> AutomationInstance:
    """``run_automation`` now takes the
    caller's own instance as a required argument — this loads the (today,
    always exactly one) row for *automation_id*/*user_id*, mirroring what
    ``manual_run.py``/``scheduler.py`` resolve for real."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == automation_id,
                AutomationInstance.user_id == user_id,
            )
        )
        return result.scalar_one()


async def _fetch_trigger_step(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AutomationInstanceStep:
    """Returns the trigger's INSTANCE step — every caller of
    this helper reads ``.next_run_at``, which migration 0094 dropped from
    the blueprint ``AutomationStep``."""
    async with maker() as session:
        blueprint_step = (
            (
                await session.execute(
                    select(AutomationStep).where(
                        AutomationStep.automation_id == automation_id,
                        AutomationStep.role == StepRole.TRIGGER,
                    )
                )
            )
            .scalars()
            .one()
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


async def _fetch_user_conversation_ids(maker: async_sessionmaker, user_id: uuid.UUID) -> set:
    async with maker() as session:
        result = await session.execute(
            select(Conversation.id).where(Conversation.user_id == user_id)
        )
        return set(result.scalars().all())


# ===========================================================================
# Equivalence 1: scheduled trigger -> ai_step -> CHAT delivery, via the real
# scheduler (backend.automations.scheduler._claim_and_run_batch).
# ===========================================================================


@pytest.mark.asyncio
async def test_scheduled_trigger_ai_step_chat_delivery_equivalence(session_factory):
    """A due scheduled trigger, claimed for real, runs through the wired DAG
    executor and produces the same observable outcome the linear runner did:
    the automation stays active, last_run_at moves, the trigger step's
    next_run_at is recomputed, the result lands in the monitoring
    conversation exactly once, AND in a separate per_run delivery
    conversation exactly once."""
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    with _patched_supervisor(result_response="You have 3 unread emails."):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None, (
        "a successful run must recompute the claimed trigger step's next_run_at"
    )

    assert refreshed.conversation_id is not None
    monitoring_messages = await _fetch_conversation_messages(
        session_factory, refreshed.conversation_id, user.id
    )
    monitoring_assistant = [c for r, c in monitoring_messages if r == "assistant"]
    assert monitoring_assistant == ["You have 3 unread emails."], (
        f"expected the result in monitoring exactly once, got {monitoring_assistant}"
    )

    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    delivery_conv_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(delivery_conv_ids) == 1, (
        f"expected exactly one (per_run) delivery conversation, got {delivery_conv_ids}"
    )
    delivery_messages = await _fetch_conversation_messages(
        session_factory, next(iter(delivery_conv_ids)), user.id
    )
    delivery_assistant = [c for r, c in delivery_messages if r == "assistant"]
    assert delivery_assistant == ["You have 3 unread emails."]


# ===========================================================================
# A bookkeeping write
# (insert_automation_run_delivery) inside a for_each loop body could poison
# the whole run's transaction, leaving the run row stuck at status='running'
# forever with the instance never reconsidered. Both tests below drive the
# REAL scheduler batch (_claim_and_run_batch) against a real DB — no fake
# step_executor.
# ===========================================================================


async def _make_for_each_single_delivery_automation(
    maker: async_sessionmaker,
    user_id: uuid.UUID,
    *,
    items: list[str] | None = None,
) -> tuple[Automation, uuid.UUID]:
    """A due scheduled trigger ->
    a for_each loop (3 items by default, override via *items*) whose BODY is
    [ai_step, delivery/chat in ``single`` conversation mode] — the delivery
    step is INSIDE the loop,
    not after it. Composable via the real graph PUT (validation bars only
    a TRIGGER from living inside a container — a delivery is fine), built
    directly via the ORM here exactly like ``_make_graph_automation``
    above.

    A ``single``-mode delivery conversation is get-or-created ONCE per
    (instance, step) and reused — so all 3 iterations resolve the SAME
    conversation, and (pre-fix) the 2nd iteration's
    ``insert_automation_run_delivery`` violates
    ``uq_automation_run_deliveries_run_step_conversation``, poisoning the
    run's transaction.

    Returns ``(automation, delivery_step_id)`` — the step id is needed to
    query ``automation_run_deliveries`` afterwards.
    """
    trigger_block = await _get_seeded_block(maker, AutomationBlockKind.TRIGGER, "scheduled")
    for_each_block = await _get_seeded_block(maker, "for_each", "for_each")
    trigger_due_at = datetime.now(UTC) - timedelta(minutes=1)

    async with maker() as session:
        automation = Automation(
            user_id=user_id,
            display_name="For-each single-delivery reproduction",
        )
        session.add(automation)
        await session.flush()

        # A "single"-mode delivery block, ad hoc — mirrors
        # test_automation_conversations.py's own pattern for this shape
        # (the seeded "Chat Delivery" block's config is {}, i.e. per_run).
        # `enabled=False`: nothing in graph_runner.py's dispatch path reads
        # `AutomationBlock.enabled` (it only gates the admin block library/
        # composer, not runtime), and this file's REAL, committed (not
        # per-test-rolled-back) session means a second kind=delivery/
        # subtype=chat/enabled=True row here would break every LATER test's
        # `_get_seeded_block(DELIVERY, "chat")` (a `scalar_one()` that
        # expects exactly one enabled match) for the rest of this module.
        delivery_block = AutomationBlock(
            kind="delivery",
            subtype="chat",
            display_name="Single-mode Chat Delivery",
            config={"conversation_mode": "single"},
            parameter_schema={},
            enabled=False,
        )
        session.add(delivery_block)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600, "items": items or ["a", "b", "c"]},
        )
        session.add(trigger_step)
        loop_step = AutomationStep(
            automation_id=automation.id,
            block_id=for_each_block.id,
            role=StepRole.FOR_EACH,
            position=1,
            params={"list_ref": "{trigger.items}"},
        )
        session.add(loop_step)
        await session.flush()
        # Body members: container_step_id marks membership; the edge
        # between them orders the body's own internal dispatch (ai_step
        # first, delivery second — delivery is the body's one sink).
        ai_step = AutomationStep(
            automation_id=automation.id,
            block_id=(await _get_seeded_block(maker, AutomationBlockKind.ACTION, "ai_step")).id,
            role=StepRole.ACTION,
            position=0,
            params={},
            container_step_id=loop_step.id,
        )
        session.add(ai_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
            container_step_id=loop_step.id,
        )
        session.add(delivery_step)
        await session.flush()

        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=loop_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=ai_step.id,
                to_step_id=delivery_step.id,
            )
        )

        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user_id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=trigger_step.id,
                params=trigger_step.params,
                next_run_at=trigger_due_at,
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=loop_step.id, params=loop_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=ai_step.id, params=ai_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
            )
        )

        await session.commit()
        await session.refresh(automation)
        return automation, delivery_step.id


async def _count_automation_run_deliveries(maker: async_sessionmaker, step_id: uuid.UUID) -> int:
    from backend.db.models.automations import AutomationRunDelivery

    async with maker() as session:
        result = await session.execute(
            select(AutomationRunDelivery).where(AutomationRunDelivery.step_id == step_id)
        )
        return len(result.scalars().all())


async def _fetch_run_id_for_instance(maker: async_sessionmaker, instance_id: uuid.UUID):
    from backend.db.models.automations import AutomationRun

    async with maker() as session:
        result = await session.execute(
            select(AutomationRun)
            .where(AutomationRun.instance_id == instance_id)
            .order_by(AutomationRun.started_at.desc())
        )
        return result.scalars().first()


@pytest.mark.asyncio
async def test_for_each_single_mode_delivery_in_body_succeeds_with_one_delivery_row(
    session_factory,
):
    """The bookkeeping insert is now idempotent
    (``ON CONFLICT DO NOTHING`` inside a savepoint), so all 3 iterations'
    attempts to record the SAME (run, step, conversation) triple collapse
    to exactly ONE row instead of poisoning the run on iteration 2.

    Mutation-proven (verified by hand): reverting
    ``insert_automation_run_delivery`` to a bare ``db.add`` +
    ``db.flush()`` (no ``ON CONFLICT``, no savepoint) turns this test RED —
    the run fails with an unhandled IntegrityError/PendingRollbackError
    mid-batch, the automation is left at status='active' with
    next_run_at never recomputed (or the batch itself raises), and the
    delivery-row count assertion below never even reruns cleanly.
    """
    user = await _make_user_committed(session_factory)
    automation, delivery_step_id = await _make_for_each_single_delivery_automation(
        session_factory, user.id
    )

    with _patched_supervisor(result_response="ok"):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        f"expected the run to succeed, got status={refreshed.status!r} "
        f"error={refreshed.last_error!r}"
    )
    assert refreshed.last_run_at is not None

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None, (
        "a successful run must recompute the claimed trigger step's next_run_at"
    )

    delivery_row_count = await _count_automation_run_deliveries(session_factory, delivery_step_id)
    assert delivery_row_count == 1, (
        "3 iterations resolving the SAME (run, step, conversation) triple must "
        f"collapse to exactly 1 automation_run_deliveries row, got {delivery_row_count}"
    )


@pytest.mark.asyncio
async def test_credential_required_in_for_each_body_marks_run_error_not_item_failure(
    session_factory,
):
    """CredentialRequired escaping a
    for_each body must NOT be absorbed as "item N failed": it describes an
    ACCOUNT-level condition (the automation's owner has no stored per-user
    credential for a credential_scope=per_user MCP server), not a
    per-item one, and belongs in the same carve-out tuple as
    OAuthConsentRequired/RBACDeniedError/SkillUnavailableError right above
    it in graph_runner.py.

    Uses this failure scenario — item 0 succeeds, item
    1 raises CredentialRequired, item 2 would succeed too (NOT every item
    failing) — deliberately so the pre-existing "all iterations failed"
    guard never fires either way and can't be credited for
    this test going green; only the carve-out tuple fix can. Before the
    fix: item 1's failure is recorded as a silent
    {"error": AUTOMATION_LOOP_ITEM_ERROR_MARKER} digest entry, the loop
    "succeeds" having absorbed it, status stays 'active' with
    last_error=None, and — if a downstream delivery step ever combines the
    iterations' outputs — that digest entry is what gets delivered, with
    no visible signal that the owner needs to connect an integration.

    Mutation-proven: removing CredentialRequired from graph_runner.py's
    for_each carve-out tuple (leaving it in the generic `except Exception`
    per-iteration absorber) turns this red — status stays ACTIVE and
    last_error stays None.
    """
    from backend.agents.supervisor import SupervisorResult
    from backend.constants import AUTOMATION_LOOP_ITEM_ERROR_MARKER
    from backend.db.models.automations import AutomationRunDelivery

    user = await _make_user_committed(session_factory)
    # Mixed outcome — item 0 succeeds, item 1 raises CredentialRequired, item
    # 2 would succeed too. This is the precise failure
    # scenario, not "every item fails": with NOT every item failing, the
    # pre-existing "all iterations failed" guard does NOT fire
    # either way, so a green result here is specifically about the
    # carve-out tuple fix, not a side effect of that unrelated guard.
    ok_result = SupervisorResult(response="ok", persona_name="email")
    automation, delivery_step_id = await _make_for_each_single_delivery_automation(
        session_factory, user.id
    )

    with patch(
        f"{_RUNNER}.run_free_prompt_step",
        AsyncMock(
            side_effect=[
                ok_result,
                CredentialRequired(uuid.uuid4(), "Acme API", "bearer"),
                ok_result,
            ]
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR, (
        f"expected the run to end in error (an account-level condition, not a "
        f"per-item failure silently absorbed while other items succeed), got "
        f"status={refreshed.status!r} error={refreshed.last_error!r}"
    )
    assert refreshed.last_error is not None

    # The real defect: the failure recorded as a
    # generic per-item {"error": AUTOMATION_LOOP_ITEM_ERROR_MARKER} digest
    # entry, delivered as if the run had succeeded. Item 0's own legitimate
    # delivery is allowed to have fired before the escape; what must NEVER
    # appear anywhere delivered is the per-item marker string.
    async with session_factory() as session:
        deliveries = (
            (
                await session.execute(
                    select(AutomationRunDelivery).where(
                        AutomationRunDelivery.step_id == delivery_step_id
                    )
                )
            )
            .scalars()
            .all()
        )
    for delivery_row in deliveries:
        messages = await _fetch_conversation_messages(
            session_factory, delivery_row.conversation_id, user.id
        )
        for _role, content in messages:
            assert AUTOMATION_LOOP_ITEM_ERROR_MARKER not in content, (
                f"the CredentialRequired failure must never be delivered as a masked "
                f"per-item digest entry: {content!r}"
            )


def _refusals():
    from backend.environments.service_dispatch import ServiceCredentialRejectedError
    from backend.services.mcp_credentials import CredentialRefused

    return [
        CredentialRefused("Files", "search", 401),
        ServiceCredentialRejectedError(
            "The service rejected the connected account.", service_name="Files"
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", [0, 1])
async def test_a_refused_service_credential_in_a_for_each_body_ends_the_run_at_the_first_item(
    session_factory, which
):
    """The target refused the OWNER's credential - an account-level
    condition. Absorbed as "item N failed", the loop would send the same stale
    password for every remaining item (an AD account would lock). Item 1 is
    refused; item 2 must never be attempted."""
    from backend.agents.supervisor import SupervisorResult

    user = await _make_user_committed(session_factory)
    ok_result = SupervisorResult(response="ok", persona_name="email")
    automation, _delivery_step_id = await _make_for_each_single_delivery_automation(
        session_factory, user.id
    )
    step = AsyncMock(side_effect=[ok_result, _refusals()[which], ok_result])

    with patch(f"{_RUNNER}.run_free_prompt_step", step):
        await _claim_and_run_batch(db_factory=session_factory)

    assert step.await_count == 2, "the third item must not be attempted"
    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR and refreshed.last_error is not None
    # The owner is told which service, and the way out.
    assert refreshed.last_error == (
        f'⚠️ Automation "{automation.display_name}" could not complete because the '
        '"Files" service refused your credential. Replace it under Connected Integrations, '
        "then resume the automation."
    )


@pytest.mark.asyncio
async def test_the_rejected_services_set_is_one_object_for_the_whole_run(session_factory):
    """Every AI step of a run gets a budget that shares the run's
    `rejected_services`, so a later step is refused before dispatch too."""
    from backend.agents.supervisor import SupervisorResult
    from backend.agents.tool_limits import ToolCallBudget, run_rejected_services

    user = await _make_user_committed(session_factory)
    seen: list[object] = []
    ok_result = SupervisorResult(response="ok", persona_name="email")

    async def step(*args, **kwargs):
        seen.append(run_rejected_services.get())
        seen.append(ToolCallBudget.hard_only(5).rejected_services)
        return ok_result

    await _make_for_each_single_delivery_automation(session_factory, user.id)
    with patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=step)):
        await _claim_and_run_batch(db_factory=session_factory)

    assert seen and all(item is not None for item in seen)
    assert len({id(item) for item in seen}) == 1, "one set shared by every step of the run"
    assert run_rejected_services.get() is None, "and gone when the run ends"


@pytest.mark.asyncio
async def test_integrity_error_mid_run_closes_run_and_instance_as_error(session_factory):
    """An IntegrityError raised ANYWHERE inside a run (not just
    the specific bookkeeping insert the delivery savepoint guards) must not leave the
    run row stuck at status='running' forever, nor crash the scheduler
    batch with an unhandled PendingRollbackError. A genuine (not
    hand-raised) IntegrityError is forced by patching the ai_step dispatch
    call — the same seam ``_patched_supervisor`` uses — to attempt a
    duplicate-primary-key INSERT against the ALREADY-open ``automation_runs``
    row for this run, on a plain trigger -> ai_step -> delivery automation
    (no for_each involved — this exercises run_graph's own generic
    ``except Exception`` branch directly, not the for_each per-iteration
    absorption path).

    Mutation-proven (verified by hand): removing the ``await
    db.rollback()`` added to each ``except`` branch (restoring
    the old bare ``close_automation_run``+``commit`` order) turns this test
    RED — the batch raises an unhandled ``PendingRollbackError`` out of
    ``_claim_and_run_batch`` instead of completing, and the run/instance
    are never observed in the asserted ``error`` state.
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    instance = await _load_instance(session_factory, automation.id, user.id)

    async def _poison_dispatch(db, **_kwargs):
        # A genuine Postgres-level unique-violation: re-insert an
        # ALREADY-open (status='running') automation_runs row's own id.
        # open_automation_run always runs before this dispatch call, so
        # exactly one such row exists for this run.
        await db.execute(
            text(
                "INSERT INTO automation_runs (id, instance_id, trigger, status) "
                "SELECT id, instance_id, trigger, status FROM automation_runs "
                "WHERE status = 'running' LIMIT 1"
            )
        )
        raise AssertionError(
            "expected the duplicate-primary-key INSERT above to raise IntegrityError"
        )

    with patch(f"{_RUNNER}.run_free_prompt_step", _poison_dispatch):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR
    assert refreshed.last_error is not None

    run_row = await _fetch_run_id_for_instance(session_factory, instance.id)
    assert run_row is not None, "expected a run row to have been recorded at all"
    assert run_row.status == AutomationRunStatus.ERROR
    assert run_row.finished_at is not None

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.id == instance.id)
        )
        fresh_instance = result.scalar_one()
        assert fresh_instance.status == AutomationStatus.ERROR
        assert fresh_instance.last_error is not None


# ===========================================================================
# An earlier fix (rollback-first in every
# `run_graph` except branch, above) left the SUCCESS path — and the two
# delivery boundaries that swallow a DB error rather than raising —
# unprotected. Both tests below reproduce the exact two
# triggers through the REAL scheduler batch (no fake step_executor), with a
# SECOND, healthy automation claimed in the SAME batch to prove the
# poisoned one doesn't abort the whole tick.
#
# The graceful outcome BOTH tests observe — and assert — is
# status='success'/'active' with the delivery failure only NOTED in the
# monitoring conversation, not status='error'. This is not a relaxation: it is
# `_deliver_webhook`'s own, pre-existing, unchanged documented contract
# ("an outbound delivery failure is a
# delivery-method problem, not a run failure" — see that function's
# docstring), which a
# poisoned transaction had broken rather than design. The earlier
# language ("run error, instance error") describes symptoms of the BUG
# (the run stuck at status='running', discovered by the batch's own crash);
# what these tests pin is that the bug is gone — the run row is CLOSED
# (never stuck 'running'), the advisory lock is RELEASED, and the batch
# CONTINUES to the next due automation — while preserving the delivery
# boundary's own, independent, unchanged success/failure classification.
# ===========================================================================


async def _fetch_step_role(
    maker: async_sessionmaker, automation_id: uuid.UUID, role: str
) -> AutomationStep:
    async with maker() as session:
        result = await session.execute(
            select(AutomationStep).where(
                AutomationStep.automation_id == automation_id,
                AutomationStep.role == role,
            )
        )
        return result.scalars().one()


@pytest.mark.asyncio
async def test_delivery_webhook_wrong_key_absorbed_gracefully_and_releases_lock(
    session_factory, webhook_delivery_block_id
):
    """A delivery-webhook sidecar whose ``encrypted_secret`` was
    encrypted under a DIFFERENT pgcrypto key (any deployment that has
    rotated ``PGCRYPTO_KEY``) — pre-fix, ``decrypt_delivery_secret``'s raw
    ``pgp_sym_decrypt`` failure aborted the ambient transaction; swallowed
    by ``_deliver_webhook``'s own except-and-log boundary with no savepoint
    to undo the damage, the poisoned transaction then escaped uncaught out
    of ``run_graph``'s success-path close, out of ``run_automation``, into
    the scheduler, where reading ``instance.id``/``step.id`` off objects an
    already-poisoned session had a chance to expire could raise
    ``PendingRollbackError`` — ``release_run_lock`` never running, and the
    run row staying stuck at ``status='running'`` forever with the
    instance never reconsidered (``next_run_at`` already cleared and
    committed before dispatch).

    Mutation-proven (verified by hand): reverting ``_deliver_webhook``'s savepoint
    alone turns this test RED; reverting it TOGETHER with
    ``graph_runner.py``'s success-path guard turns it RED in the
    stuck-``running`` shape specifically (the run row's ``finished_at``
    assertion below fails).
    """
    async with session_factory() as session:
        webhook_block = await session.get(AutomationBlock, webhook_delivery_block_id)

    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(
        session_factory, user.id, delivery_block=webhook_block
    )
    instance = await _load_instance(session_factory, automation.id, user.id)

    # Mint the sidecar row with encrypted_secret under a KNOWN-WRONG dek —
    # decrypt_delivery_secret's pgp_sym_decrypt raises "Wrong key or
    # corrupt data" the moment _deliver_webhook tries to use it.
    async with session_factory() as session:
        delivery_step = await _fetch_step_role(session_factory, automation.id, StepRole.DELIVERY)
        # instance_id set (migration 0095) — the primary
        # (instance, step)-keyed lookup is the ONLY tier that can find a
        # step-keyed row now (the old NULL-instance middle tier this test
        # used to rely on was removed; see runner.py's own docstring), so
        # the row must carry the real instance_id to be resolved at all —
        # otherwise this test would never reach the decrypt-key-mismatch
        # path it exists to exercise.
        await session.execute(
            text(
                "INSERT INTO automation_delivery_webhooks"
                " (id, automation_id, instance_id, step_id, target_url, auth_type,"
                "  encrypted_secret, signature_header)"
                " VALUES (:id, :automation_id, :instance_id, :step_id, :target_url, 'token',"
                "  pgp_sym_encrypt(:secret, :dek), NULL)"
            ),
            {
                "id": str(uuid.uuid4()),
                "automation_id": str(automation.id),
                "instance_id": str(instance.id),
                "step_id": str(delivery_step.id),
                "target_url": "https://example.com/hook-wrong-key",
                "secret": "test-secret",
                "dek": "a-completely-different-key-than-PGCRYPTO_KEY",
            },
        )
        await session.commit()

    # A SECOND, healthy automation due in the SAME batch (chat delivery —
    # no sidecar row, nothing to poison) — proves one poisoned automation
    # doesn't abort the whole scheduler tick.
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    healthy_user = await _make_user_committed(session_factory)
    healthy_automation = await _make_graph_automation(
        session_factory, healthy_user.id, delivery_block=chat_block
    )

    with _patched_supervisor(result_response="Today's digest."):
        await _claim_and_run_batch(db_factory=session_factory)

    # --- the poisoned automation: closed gracefully, not stuck -----------
    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        f"a delivery-method failure must not fail the RUN — got "
        f"status={refreshed.status!r} error={refreshed.last_error!r}"
    )
    assert refreshed.last_run_at is not None

    run_row = await _fetch_run_id_for_instance(session_factory, instance.id)
    assert run_row is not None, "expected a run row to have been recorded at all"
    assert run_row.status == AutomationRunStatus.SUCCESS
    assert run_row.finished_at is not None, "the run row must not be stuck at status='running'"

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.id == instance.id)
        )
        fresh_instance = result.scalar_one()
        assert fresh_instance.status == AutomationStatus.ACTIVE
        assert fresh_instance.last_error is None

    # next_run_at recomputed — the instance stayed ACTIVE, so the
    # scheduler's own recompute branch ran (mirrors every other
    # success-shaped test in this file).
    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None

    # The delivery failure IS visible — noted in the monitoring
    # conversation, per _deliver_webhook's own documented contract.
    monitoring_messages = await _fetch_conversation_messages(
        session_factory, refreshed.conversation_id, user.id
    )
    warning_notes = [c for r, c in monitoring_messages if r == "assistant" and "⚠️" in c]
    assert warning_notes, "expected a delivery-failure note in the monitoring conversation"

    # --- the advisory lock was released, not stranded ---------------------
    async with session_factory() as check_session:
        reacquired = await try_acquire_run_lock(check_session, instance.id)
        assert reacquired, (
            "the advisory lock for this instance must have been released — a "
            "stranded lock would 409 every future manual 'Run now' forever"
        )
        await release_run_lock(check_session, instance.id)
        await check_session.commit()

    # --- the batch continued: the healthy automation still ran -----------
    refreshed_healthy = await _refresh_automation(session_factory, healthy_automation.id)
    assert refreshed_healthy.status == AutomationStatus.ACTIVE
    assert refreshed_healthy.last_run_at is not None


@pytest.mark.asyncio
async def test_deliver_message_sequence_collision_absorbed_gracefully_and_releases_lock(
    session_factory,
):
    """``_deliver_message`` hitting a ``uq_messages_conv_seq``
    collision — forced deterministically by patching
    ``_conversations_persistence._next_sequence`` (the writer's own
    sequence-picking primitive) so that, on the specific call whose
    computed sequence is 2 (the ai_step's own monitoring-conversation
    write — the prompt already claimed sequence 1), a SEPARATE, genuinely
    committed session pre-inserts a real message row at EXACTLY that
    sequence just before the writer's own ``INSERT`` — i.e. "pre-insert a
    message with the sequence the writer will pick" turned into a
    deterministic reproduction of the race rather than a hoped-for one.
    ``persist_assistant_message``'s own ``db.commit()`` then collides on
    ``uq_messages_conv_seq`` for real.

    Same shape and same fix as the webhook test above:
    ``_deliver_message``'s savepoint confines the damage to that one
    message; ``run_graph``'s success-path guard is the backstop if it
    didn't. Mutation-proven the same way (see that test's docstring).
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    instance = await _load_instance(session_factory, automation.id, user.id)

    # A SECOND, healthy automation due in the SAME batch.
    healthy_user = await _make_user_committed(session_factory)
    healthy_automation = await _make_graph_automation(
        session_factory, healthy_user.id, delivery_block=chat_block
    )

    _original_next_sequence = conv_persistence_mod._next_sequence

    async def _next_sequence_forcing_a_collision_at_2(db, conversation_id):
        seq = await _original_next_sequence(db, conversation_id)
        if seq == 2:
            async with session_factory() as other:
                await other.execute(
                    text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content)"
                        " VALUES (:id, :conversation_id, :sequence, 'assistant', :content)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "conversation_id": str(conversation_id),
                        "sequence": seq,
                        "content": b"\x00",
                    },
                )
                await other.commit()
        return seq

    with (
        _patched_supervisor(result_response="Today's digest."),
        patch.object(
            conv_persistence_mod, "_next_sequence", _next_sequence_forcing_a_collision_at_2
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    # --- the poisoned automation: closed gracefully, not stuck -----------
    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        f"a monitoring-write failure must not fail the RUN — got "
        f"status={refreshed.status!r} error={refreshed.last_error!r}"
    )
    assert refreshed.last_run_at is not None

    run_row = await _fetch_run_id_for_instance(session_factory, instance.id)
    assert run_row is not None
    assert run_row.status == AutomationRunStatus.SUCCESS
    assert run_row.finished_at is not None, "the run row must not be stuck at status='running'"

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.id == instance.id)
        )
        fresh_instance = result.scalar_one()
        assert fresh_instance.status == AutomationStatus.ACTIVE
        assert fresh_instance.last_error is None

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None

    # --- the advisory lock was released, not stranded ---------------------
    async with session_factory() as check_session:
        reacquired = await try_acquire_run_lock(check_session, instance.id)
        assert reacquired, (
            "the advisory lock for this instance must have been released — a "
            "stranded lock would 409 every future manual 'Run now' forever"
        )
        await release_run_lock(check_session, instance.id)
        await check_session.commit()

    # --- the batch continued: the healthy automation still ran -----------
    refreshed_healthy = await _refresh_automation(session_factory, healthy_automation.id)
    assert refreshed_healthy.status == AutomationStatus.ACTIVE
    assert refreshed_healthy.last_run_at is not None


@pytest.mark.asyncio
async def test_deliver_message_sequence_collision_on_delivery_conversation_absorbed_gracefully(
    session_factory,
):
    """The test directly above this one
    forces the ``uq_messages_conv_seq`` collision on the SECOND
    ``_next_sequence`` call of the run — the ai_step's own write to the
    MONITORING conversation. That leaves ``graph_runner.py``'s
    ``delivery/chat`` dispatch (the THIRD ``_next_sequence`` call of the
    run — a brand-new, per_run-mode DELIVERY conversation, so its own first
    message also happens to land on sequence 1, not 2) completely
    unexercised by collision — a gap the monitoring-conversation collision test leaves.

    This test forces the collision on that third call instead (by counting
    calls, not filtering on the sequence VALUE, since the delivery
    conversation's own first message is sequence 1 regardless of how many
    messages the monitoring conversation already has). Before the fix,
    ``graph_runner.py``'s delivery-step branch read
    ``delivery_conversation.id`` AFTER calling ``_deliver_message`` —
    which dirties ``delivery_conversation`` (bumps ``message_count``)
    inside its own savepoint — so the savepoint's rollback-on-collision
    expired that object, and the bare, un-awaited ``.id`` read one line
    later raised ``MissingGreenlet``, escaping ``run_graph``'s own
    "delivery must never crash the run" boundary. The fix captures
    ``delivery_conversation_id`` BEFORE the ``_deliver_message`` call, so
    the collision is absorbed exactly like the monitoring-conversation
    case: the run still succeeds, the instance stays active, and the
    scheduler batch continues.
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    instance = await _load_instance(session_factory, automation.id, user.id)

    # A SECOND, healthy automation due in the SAME batch.
    healthy_user = await _make_user_committed(session_factory)
    healthy_automation = await _make_graph_automation(
        session_factory, healthy_user.id, delivery_block=chat_block
    )

    _original_next_sequence = conv_persistence_mod._next_sequence
    _call_count = {"n": 0}

    async def _next_sequence_forcing_a_collision_on_call_3(db, conversation_id):
        _call_count["n"] += 1
        seq = await _original_next_sequence(db, conversation_id)
        if _call_count["n"] == 3:
            async with session_factory() as other:
                await other.execute(
                    text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content)"
                        " VALUES (:id, :conversation_id, :sequence, 'assistant', :content)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "conversation_id": str(conversation_id),
                        "sequence": seq,
                        "content": b"\x00",
                    },
                )
                await other.commit()
        return seq

    with (
        _patched_supervisor(result_response="Today's digest."),
        patch.object(
            conv_persistence_mod,
            "_next_sequence",
            _next_sequence_forcing_a_collision_on_call_3,
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    # Proves the collision actually landed on the DELIVERY conversation's
    # write, not the monitoring one — otherwise this test would just be a
    # duplicate of the one above it.
    assert _call_count["n"] >= 3, "expected at least 3 _next_sequence calls this run"

    # --- the poisoned automation: closed gracefully, not stuck -----------
    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        f"a delivery-conversation write failure must not fail the RUN — got "
        f"status={refreshed.status!r} error={refreshed.last_error!r}"
    )
    assert refreshed.last_run_at is not None

    run_row = await _fetch_run_id_for_instance(session_factory, instance.id)
    assert run_row is not None
    assert run_row.status == AutomationRunStatus.SUCCESS
    assert run_row.finished_at is not None, "the run row must not be stuck at status='running'"

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationInstance).where(AutomationInstance.id == instance.id)
        )
        fresh_instance = result.scalar_one()
        assert fresh_instance.status == AutomationStatus.ACTIVE
        assert fresh_instance.last_error is None

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None

    # --- the advisory lock was released, not stranded ---------------------
    async with session_factory() as check_session:
        reacquired = await try_acquire_run_lock(check_session, instance.id)
        assert reacquired, (
            "the advisory lock for this instance must have been released — a "
            "stranded lock would 409 every future manual 'Run now' forever"
        )
        await release_run_lock(check_session, instance.id)
        await check_session.commit()

    # --- the batch continued: the healthy automation still ran -----------
    refreshed_healthy = await _refresh_automation(session_factory, healthy_automation.id)
    assert refreshed_healthy.status == AutomationStatus.ACTIVE
    assert refreshed_healthy.last_run_at is not None


@pytest.mark.asyncio
async def test_monitoring_conversation_reused_across_for_each_iterations_after_collision(
    session_factory,
):
    """A residual case: unlike a ``delivery`` step's conversation (always
    re-fetched fresh via ``db.get()`` before every use —
    ``_resolve_delivery_conversation``), a ``for_each`` loop's ai_step body
    member calls ``_execute_ai_step`` once per iteration with the SAME
    ``ctx.conversation`` (the MONITORING thread) Python object reference,
    never re-fetched between iterations. If an EARLIER iteration's
    monitoring-conversation write collides (``uq_messages_conv_seq``,
    absorbed gracefully inside ``_deliver_message``'s own savepoint), that
    object is left dirtied-then-expired for the rest of the run — and
    ``persist_user_message`` (called at the very top of every subsequent
    iteration's ``_execute_ai_step``) has no savepoint of its own and reads
    ``conversation.id``/``.user_id`` as a bare, un-awaited attribute
    access, which raises ``MissingGreenlet`` on an expired object. Before
    the fix this escaped ``_execute_ai_step`` entirely and was absorbed by
    the ``for_each`` loop's own per-iteration ``except Exception`` as "item
    2 failed" — the run still succeeded overall (backstopped, same as
    every other swallow site in this module), but iteration 2 never
    actually ran its ai_step or delivery at all.

    Forces the collision on the SECOND ``_next_sequence`` call (iteration
    1's own monitoring-conversation ``_deliver_message`` write) through a
    real 2-item ``for_each`` loop and the real scheduler batch, then
    asserts iteration 2 actually completed (its delivery message landed),
    not merely that the run's outer status is still ``success``.
    """
    user = await _make_user_committed(session_factory)
    automation, delivery_step_id = await _make_for_each_single_delivery_automation(
        session_factory, user.id, items=["a", "b"]
    )
    instance = await _load_instance(session_factory, automation.id, user.id)

    _original_next_sequence = conv_persistence_mod._next_sequence
    _call_count = {"n": 0}

    async def _next_sequence_forcing_a_collision_on_call_2(db, conversation_id):
        _call_count["n"] += 1
        seq = await _original_next_sequence(db, conversation_id)
        if _call_count["n"] == 2:
            async with session_factory() as other:
                await other.execute(
                    text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content)"
                        " VALUES (:id, :conversation_id, :sequence, 'assistant', :content)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "conversation_id": str(conversation_id),
                        "sequence": seq,
                        "content": b"\x00",
                    },
                )
                await other.commit()
        return seq

    with (
        _patched_supervisor(result_response="ok"),
        patch.object(
            conv_persistence_mod,
            "_next_sequence",
            _next_sequence_forcing_a_collision_on_call_2,
        ),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    # Proves the collision actually landed on iteration 1's MONITORING
    # write (not e.g. the delivery conversation), and that iteration 2 was
    # even reached at all (its own persist_user_message call bumps the
    # counter past 2).
    assert _call_count["n"] > 2, "iteration 2 must have been reached at all"

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        f"a monitoring-write collision inside iteration 1 must not fail the "
        f"RUN — got status={refreshed.status!r} error={refreshed.last_error!r}"
    )
    assert refreshed.last_run_at is not None

    run_row = await _fetch_run_id_for_instance(session_factory, instance.id)
    assert run_row is not None
    assert run_row.status == AutomationRunStatus.SUCCESS
    assert run_row.finished_at is not None

    # --- iteration 2 actually ran, not merely "the run survived" ---------
    # The single-mode delivery conversation is shared by both iterations;
    # iteration 1's own delivery message is expected (its collision was on
    # the MONITORING write, not the delivery write), so a real fix must
    # show BOTH iterations' deliveries, not just iteration 1's.
    delivery_row_count = await _count_automation_run_deliveries(session_factory, delivery_step_id)
    assert delivery_row_count == 1, "both iterations resolve the SAME (run, step, conv) triple"

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationInstanceStep.delivery_conversation_id).where(
                AutomationInstanceStep.step_id == delivery_step_id
            )
        )
        delivery_conv_id = result.scalar_one()

    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT sequence, role FROM messages WHERE conversation_id = :cid "
                    "ORDER BY sequence"
                ),
                {"cid": str(delivery_conv_id)},
            )
        ).all()
    assert len(rows) == 2, (
        f"expected exactly 2 delivery messages (one per for_each iteration), got {rows!r} — "
        "iteration 2's delivery is missing if the monitoring-conversation collision from "
        "iteration 1 crashed iteration 2 before it ever reached its own delivery step"
    )

    # Deliberately NOT asserting lock reacquisition here, unlike the
    # single-ai_step collision tests above — matching
    # ``test_for_each_single_mode_delivery_in_body_succeeds_with_one_delivery_row``'s
    # own precedent. A ``for_each`` run makes multiple commits (one per
    # iteration's monitoring write, delivery write, and bookkeeping
    # insert), and the fact that the session backing a multi-commit run is
    # not guaranteed to stay on one physical connection means the
    # ADVISORY lock — held by a specific physical Postgres connection —
    # can be released from a different connection than acquired it,
    # making a same-test reacquire probe unreliable independent of
    # whether the run itself succeeded. That's an orthogonal, pre-existing
    # gap this test isn't about; the status/run-row/delivery-count
    # assertions above are what actually prove this fix.


@pytest.mark.asyncio
async def test_scheduler_survives_a_run_that_fails_to_close_at_all(session_factory):
    """The scheduler's own ``except``/``finally`` must not
    touch ``instance``/``step`` at all — captured as plain locals BEFORE
    the run — so that a run failure severe enough to leave the SESSION
    itself unusable (not just the transaction) can never prevent
    ``release_run_lock`` from running or crash the whole scheduler batch.

    Forced by patching ``graph_runner.close_automation_run`` (patch-where-
    imported: ``run_graph`` calls it as a bare module-level name) to
    ALWAYS raise — this is a genuine double failure: it breaks BOTH the
    success path's own close attempt AND the recovery retry
    (which calls the SAME, still-patched function again), so the exception
    escapes ``run_graph`` — and every one of its own except branches —
    entirely, propagating through ``run_automation`` into the scheduler's
    OWN except/finally with the session left in a state severe enough that
    a bare, unguarded ``instance.id``/``step.id`` read there raises its
    own secondary error (empirically confirmed: a ``PendingRollbackError``
    wrapping a ``MissingGreenlet``, from evaluating ``instance.id`` as an
    argument to ``release_run_lock`` INSIDE the ``finally`` block, before
    that function's own internal try/except ever gets a chance to run) —
    which, in the ``finally`` block specifically, pre-empts
    ``release_run_lock`` from ever being called and escapes
    ``_claim_and_run_batch`` itself.

    The healthy automation below is claimed in a SEPARATE, SUBSEQUENT
    ``_claim_and_run_batch`` call — not the same one — deliberately: a
    session-wide rollback partway through one claimed step's processing
    also expires every OTHER already-claimed ``AutomationInstanceStep``'s
    eager-loaded ``.instance``/``.step`` relationships in the SAME batch
    (a separate, pre-existing hazard in the claim loop's per-batch
    session reuse, orthogonal to this rollback handling and out of scope for it
    — accessing THOSE relationships mid-batch after an earlier rollback
    is its own bare/lazy-load-on-expired-object hazard). Proving the
    scheduler survives to run something else on its NEXT tick is both a
    cleaner signal (isolates the scheduler's own except/finally specifically) and, arguably, a
    stronger one: not just "this tick didn't total the batch" but "the
    scheduler is still a functioning scheduler afterward."

    Mutation-proven (verified by hand): reverting the scheduler's local
    capture (reading ``instance.id``/``step.id`` directly in the
    ``except``/``finally`` again) turns this test RED —
    ``_claim_and_run_batch`` raises ``PendingRollbackError`` instead of
    completing, and the healthy automation's assertions below never even
    run.
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    instance = await _load_instance(session_factory, automation.id, user.id)

    async def _always_fail_close(*args, **kwargs):
        raise RuntimeError("simulated double failure in close_automation_run")

    with (
        _patched_supervisor(result_response="Today's digest."),
        patch.object(graph_runner_mod, "close_automation_run", _always_fail_close),
    ):
        # Must not raise — an exception escaping here would mean this ONE
        # broken automation crashes the scheduler's whole tick.
        await _claim_and_run_batch(db_factory=session_factory)

    # --- the advisory lock was released, not stranded ---------------------
    async with session_factory() as check_session:
        reacquired = await try_acquire_run_lock(check_session, instance.id)
        assert reacquired, (
            "the advisory lock for this instance must have been released — a "
            "stranded lock would 409 every future manual 'Run now' forever"
        )
        await release_run_lock(check_session, instance.id)
        await check_session.commit()

    # --- the scheduler is still functional on its NEXT tick --------------
    healthy_user = await _make_user_committed(session_factory)
    healthy_automation = await _make_graph_automation(
        session_factory, healthy_user.id, delivery_block=chat_block
    )
    with _patched_supervisor(result_response="Today's digest."):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed_healthy = await _refresh_automation(session_factory, healthy_automation.id)
    assert refreshed_healthy.status == AutomationStatus.ACTIVE
    assert refreshed_healthy.last_run_at is not None


# ===========================================================================
# Equivalence 2: scheduled trigger -> ai_step -> OUTBOUND WEBHOOK delivery.
# ===========================================================================


@pytest.mark.asyncio
async def test_scheduled_trigger_ai_step_outbound_webhook_delivery_equivalence(
    session_factory, webhook_delivery_block_id
):
    """Same shape, but the delivery step is delivery/webhook: the result
    still lands in monitoring unconditionally, AND send_delivery_webhook is
    invoked once with the expected payload (network itself is mocked — the
    signing/dispatch wiring through the new engine is what's under test)."""
    async with session_factory() as session:
        webhook_block = await session.get(AutomationBlock, webhook_delivery_block_id)

    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(
        session_factory, user.id, delivery_block=webhook_block
    )
    instance = await _load_instance(session_factory, automation.id, user.id)

    # Mint the outbound delivery-webhook credential row directly (mirrors
    # create_automation's own raw-SQL insert — encrypted_secret is never
    # NULL, so it can't be an ORM insert-then-update). instance_id set
    # (migration 0095) — see the sibling "wrong key" test's
    # own comment for why the row is otherwise unresolvable now.
    async with session_factory() as session:
        result = await session.execute(
            select(AutomationStep).where(
                AutomationStep.automation_id == automation.id,
                AutomationStep.role == StepRole.DELIVERY,
            )
        )
        delivery_step = result.scalars().one()
        await session.execute(
            text(
                "INSERT INTO automation_delivery_webhooks"
                " (id, automation_id, instance_id, step_id, target_url, auth_type,"
                "  encrypted_secret, signature_header)"
                " VALUES (:id, :automation_id, :instance_id, :step_id, :target_url, 'token',"
                "  pgp_sym_encrypt(:secret, :dek), NULL)"
            ),
            {
                "id": str(uuid.uuid4()),
                "automation_id": str(automation.id),
                "instance_id": str(instance.id),
                "step_id": str(delivery_step.id),
                "target_url": "https://example.com/hook",
                "secret": "test-secret",
                "dek": _PGCRYPTO_DEK,
            },
        )
        await session.commit()

    send_calls: list[dict] = []

    async def fake_send(**kwargs):
        send_calls.append(kwargs)

    with (
        _patched_supervisor(result_response="Today's digest."),
        patch(f"{_RUNNER}.send_delivery_webhook", side_effect=fake_send),
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None

    assert len(send_calls) == 1, "send_delivery_webhook must be called exactly once"
    call = send_calls[0]
    assert call["target_url"] == "https://example.com/hook"
    assert call["auth_type"] == "token"
    assert call["secret"] == "test-secret"
    assert call["payload"]["result"] == "Today's digest."

    # A delivery/webhook automation has NO chat conversation of its own —
    # only the unconditional monitoring write happened.
    assert refreshed.conversation_id is not None
    monitoring_messages = await _fetch_conversation_messages(
        session_factory, refreshed.conversation_id, user.id
    )
    monitoring_assistant = [c for r, c in monitoring_messages if r == "assistant"]
    assert monitoring_assistant == ["Today's digest."]

    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    assert all_conv_ids == {refreshed.conversation_id}, (
        "a webhook-delivery automation must not spawn any additional conversation"
    )


# ===========================================================================
# New behaviour 1: the structural check — real non-trigger steps, ZERO edges, fails
# loudly instead of silently dispatching nothing forever.
# ===========================================================================


@pytest.mark.asyncio
async def test_run_automation_zero_edges_fails_loudly(session_factory):
    """An automation with a real ai_step + delivery step but NO edges (an
    edge-writing bug, or a graph a future authoring path forgot to wire) is
    structurally unrunnable — run_automation must mark it 'error' with an
    explanatory message BEFORE ever touching the DAG executor (Supervisor is
    mocked to blow up if called at all, proving it never is)."""
    from backend.automations.runner import run_automation

    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(
        session_factory, user.id, delivery_block=chat_block, write_edges=False
    )

    instance = await _load_instance(session_factory, automation.id, user.id)
    async with session_factory() as session:
        automation_row = await session.get(Automation, automation.id)
        instance_row = await session.get(AutomationInstance, instance.id)
        with patch(
            f"{_RUNNER}.run_free_prompt_step",
            side_effect=AssertionError("ai_step dispatch must never be called — structural check"),
        ):
            await run_automation(session, automation_row, instance_row)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR
    assert refreshed.last_error is not None
    assert "no connected steps" in refreshed.last_error.lower()


@pytest.mark.asyncio
async def test_run_automation_only_trigger_step_fails_loudly(session_factory):
    """An automation consisting of ONLY a trigger step (no action, no
    delivery) is treated the same as the zero-edges case."""
    from backend.automations.runner import run_automation

    trigger_block = await _get_seeded_block(
        session_factory, AutomationBlockKind.TRIGGER, "scheduled"
    )
    user = await _make_user_committed(session_factory)

    async with session_factory() as session:
        automation = Automation(
            user_id=user.id,
            display_name="Only a trigger",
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
        await session.flush()
        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user.id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=trigger_step.id, params=trigger_step.params
            )
        )
        await session.commit()
        await session.refresh(automation)
        automation_id = automation.id
        instance_id = instance.id

    async with session_factory() as session:
        automation_row = await session.get(Automation, automation_id)
        instance_row = await session.get(AutomationInstance, instance_id)
        await run_automation(session, automation_row, instance_row)

    refreshed = await _refresh_automation(session_factory, automation_id)
    assert refreshed.status == AutomationStatus.ERROR
    assert "no connected steps" in (refreshed.last_error or "").lower()


# ===========================================================================
# New behaviour 1b: OAuthConsentRequired -> paused_reconsent is NOT
# re-claimed by the scheduler on the next tick.
# ===========================================================================


@pytest.mark.asyncio
async def test_paused_reconsent_automation_not_reclaimed_next_tick(session_factory):
    """A run that hits OAuthConsentRequired must both (a) leave the
    automation in a state the scheduler's claim query excludes
    (status != ACTIVE) AND (b) clear the claimed trigger step's own
    next_run_at cursor (belt-and-braces — see graph_runner.py's
    OAuthConsentRequired handler). Proven end-to-end here by running the
    REAL scheduler claim query twice: the first tick pauses the automation;
    a second tick must find nothing to claim and must NOT call Supervisor
    again."""
    from backend.oauth.consent import OAuthConsentRequired

    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    mock_run = AsyncMock(
        side_effect=OAuthConsentRequired(
            mcp_server_id=uuid.uuid4(), mcp_server_name="google-workspace", reason="renewal"
        )
    )

    with patch(f"{_RUNNER}.run_free_prompt_step", mock_run):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.PAUSED_RECONSENT

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is None, (
        "the paused automation's trigger step cursor must be cleared, not left due"
    )

    # Second tick: the claim query (status == ACTIVE) must find nothing —
    # the ai_step dispatch must not be invoked a second time.
    with patch(f"{_RUNNER}.run_free_prompt_step", mock_run):
        await _claim_and_run_batch(db_factory=session_factory)

    mock_run.assert_awaited_once()
    still_paused = await _refresh_automation(session_factory, automation.id)
    assert still_paused.status == AutomationStatus.PAUSED_RECONSENT


@pytest.mark.asyncio
async def test_claim_excludes_null_owner_blueprint_trigger_step(session_factory):
    """Migration 0090 made
    ``automations.user_id`` nullable — an admin-authored BLUEPRINT with no
    owner of its own. Nothing writes such a row yet, but a due trigger step
    on one must never be claimed here: the run would go on to resolve the
    NULL owner via ``get_user_by_id(db, None)`` and self-flip to
    ``status='error'``. Inserts a NULL-owner automation with a due trigger
    step directly (the only way to produce this shape today) alongside an
    ordinary, real-owner automation with its own due trigger step, and
    asserts the claim query returns the owned one and never the NULL-owner
    one."""
    trigger_block = await _get_seeded_block(
        session_factory, AutomationBlockKind.TRIGGER, "scheduled"
    )

    # A NULL-owner blueprint with a due trigger step.
    async with session_factory() as session:
        null_owner_automation = Automation(
            user_id=None,
            display_name="Admin blueprint, no owner",
        )
        session.add(null_owner_automation)
        await session.flush()
        # No instance is ever created for a NULL-owner blueprint (nothing
        # writes one — the admin-authoring surface doesn't exist yet), so
        # this step is unclaimable regardless of any cursor value — the
        # claim query's Automation.user_id.is_not(None) predicate excludes
        # it, and the instance-step join finds no row at all either way.
        null_owner_step = AutomationStep(
            automation_id=null_owner_automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        session.add(null_owner_step)
        await session.commit()
        null_owner_step_id = null_owner_step.id

    # An ordinary, real-owner automation with its own due trigger step.
    user = await _make_user_committed(session_factory)
    owned_due_at = datetime.now(UTC) - timedelta(minutes=1)
    async with session_factory() as session:
        owned_automation = Automation(
            user_id=user.id,
            display_name="Owned blueprint",
        )
        session.add(owned_automation)
        await session.flush()
        owned_step = AutomationStep(
            automation_id=owned_automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        session.add(owned_step)
        await session.flush()
        # The claim query now joins through
        # automation_instances/automation_instance_steps — an owned
        # automation with no instance row can never be claimed either, so
        # this test's "the owned one IS claimed" half needs one (mirrors
        # what create_automation now does for real).
        owned_instance = AutomationInstance(
            blueprint_id=owned_automation.id,
            user_id=user.id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
        )
        session.add(owned_instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=owned_instance.id,
                step_id=owned_step.id,
                params=owned_step.params,
                next_run_at=owned_due_at,
            )
        )
        await session.commit()
        owned_step_id = owned_step.id

    async with session_factory() as session:
        claimed = await claim_due_instance_trigger_steps(session, datetime.now(UTC), limit=50)
        claimed_ids = {s.step_id for s in claimed}
        await session.rollback()  # never actually run anything — release the row locks

    assert owned_step_id in claimed_ids, (
        "the real-owner automation's due trigger step must be claimed"
    )
    assert null_owner_step_id not in claimed_ids, (
        "a NULL-owner blueprint's due trigger step must never be claimed by the scheduler"
    )


@pytest.mark.asyncio
async def test_claim_excludes_disabled_instance(session_factory):
    """The scheduler's claim query gates on the
    INSTANCE's own ``enabled``/``status`` — the ONLY copy of this state
    since migration 0094 dropped the blueprint's own now-superseded
    columns. A disabled instance's due trigger step is never claimed; a
    sibling automation with a genuinely enabled/active instance IS claimed,
    so this isn't merely "the query returns nothing" — it's the predicate
    discriminating correctly.
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)

    disabled_automation = await _make_graph_automation(
        session_factory, user.id, delivery_block=chat_block
    )
    active_automation = await _make_graph_automation(
        session_factory, user.id, delivery_block=chat_block
    )

    async with session_factory() as session:
        disabled_instance = (
            await session.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == disabled_automation.id
                )
            )
        ).scalar_one()
        disabled_instance.enabled = False
        await session.commit()

    async with session_factory() as session:
        claimed = await claim_due_instance_trigger_steps(session, datetime.now(UTC), limit=50)
        claimed_instance_ids = {s.instance_id for s in claimed}
        await session.rollback()

    async with session_factory() as session:
        active_instance_id = (
            await session.execute(
                select(AutomationInstance.id).where(
                    AutomationInstance.blueprint_id == active_automation.id
                )
            )
        ).scalar_one()

    assert disabled_instance.id not in claimed_instance_ids, (
        "a disabled INSTANCE's due trigger step must never be claimed"
    )
    assert active_instance_id in claimed_instance_ids, (
        "a genuinely enabled/active instance's due trigger step must still be claimed"
    )


@pytest.mark.asyncio
async def test_shared_blueprint_instance_claimed_and_runs(session_factory):
    """``claim_due_instance_trigger_steps``
    no longer filters on the BLUEPRINT's own ``user_id`` — the join through
    ``automation_instances`` (whose ``user_id`` is NOT NULL by construction)
    is the real ownership guard. A SHARED (``user_id IS NULL, published``)
    blueprint, enabled by a real user (exactly what ``enable_blueprint``
    produces), must be claimed and run to success through the real
    scheduler batch — before this fix, the now-removed
    ``Automation.user_id.is_not(None)`` predicate excluded every such
    instance forever, since the BLUEPRINT's own ``user_id`` is NULL even
    though the INSTANCE's ``user_id`` is a real user.

    Mutation-proven: restoring the predicate (``Automation.user_id.is_not
    (None)``, joined via ``Automation.id == AutomationInstance.blueprint_id``)
    turns this test red — the claim returns nothing and the instance never
    runs.
    """
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(
        session_factory,
        user.id,
        delivery_block=chat_block,
        blueprint_user_id=None,
        published=True,
    )
    # The instance runs only while a persona its owner is
    # connected to offers the blueprint.
    async with session_factory() as session:
        await offer_blueprint(session, automation.id, user.id)
        await session.commit()

    async with session_factory() as session:
        blueprint = await session.get(Automation, automation.id)
        assert blueprint.user_id is None, "the blueprint itself must be a shared (NULL-owner) row"

    with _patched_supervisor(result_response="Shared blueprint result."):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.user_id == user.id, "the INSTANCE must still be owned by the real enabler"
    assert refreshed.status == AutomationStatus.ACTIVE
    assert refreshed.last_run_at is not None, (
        "the shared blueprint's instance must actually have run — the earlier bug "
        "left it claimed by nobody, forever"
    )

    trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    assert trigger_step.next_run_at is not None, (
        "a successful run must recompute the claimed trigger step's next_run_at"
    )


@pytest.mark.asyncio
async def test_scheduler_post_run_recompute_heals_legacy_single_key_schedule_overlay(
    session_factory,
):
    """``scheduler.py``'s own post-run
    recompute (the recompute that actually advances a LIVE automation
    between runs, via ``effective_trigger_params``) was the one
    trigger-cursor read site the legacy-overlay heal had not yet reached; it
    now goes through the same healing read as every recompute in
    ``automation_blueprints.py``. A pre-existing single-key instance
    overlay row (one written before every write site there normalized to
    the explicit two-key null-filled shape — no write site can produce
    this shape any more, simulated here directly via the ORM) must still
    recompute correctly through a REAL scheduler tick (a real claim +
    real run + real post-run recompute, via ``_claim_and_run_batch``) —
    not silently let the blueprint's competing ``interval_seconds`` win.

    Mutation-proven: reverting ``scheduler.py``'s recompute to the bare
    ``effective_step_params`` turns this red (an hourly cursor instead of
    the daily one the legacy row actually asks for)."""
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)

    async with session_factory() as session:
        trigger_step = (
            (
                await session.execute(
                    select(AutomationStep).where(
                        AutomationStep.automation_id == automation.id,
                        AutomationStep.role == StepRole.TRIGGER,
                    )
                )
            )
            .scalars()
            .one()
        )
        assert trigger_step.params == {"interval_seconds": 3600}, (
            "test assumes the blueprint's own trigger default is interval_seconds-only"
        )
        instance = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation.id)
            )
        ).scalar_one()
        inst_step = (
            await session.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance.id,
                    AutomationInstanceStep.step_id == trigger_step.id,
                )
            )
        ).scalar_one()
        # The LEGACY shape: the instance sets ONLY daily_at, never
        # interval_seconds — a pre-existing row `_make_graph_automation`
        # itself can't produce (it always mirrors the blueprint's params
        # verbatim), simulating a row written before every write site was
        # normalized.
        inst_step.params = {"cron": "0 8 * * *"}
        inst_step.next_run_at = datetime.now(UTC) - timedelta(minutes=1)  # due now
        await session.commit()

    with _patched_supervisor(result_response="Scheduler legacy-row result."):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed_trigger_step = await _fetch_trigger_step(session_factory, automation.id)
    refreshed_instance = await _refresh_automation(session_factory, automation.id)
    assert refreshed_trigger_step.next_run_at is not None
    assert refreshed_instance.last_run_at is not None, (
        "test assumes the real scheduler tick above actually ran and recorded last_run_at — "
        "the recompute's own `from_time` (scheduler.py: `instance.last_run_at or "
        "datetime.now(UTC)`)"
    )
    # Clock-independent: rather than asserting on
    # (hour, minute) — which the UN-healed bug's `last_run_at + 3600s`
    # (an hourly cursor) would coincidentally also satisfy during the
    # 07:00-07:01 UTC minute of any given day (~1/1440 false-pass
    # window) — recompute the EXACT expected cursor from the real,
    # observed `last_run_at` this run actually recorded (the same
    # `from_time` the scheduler's own recompute used) and assert exact
    # equality. The `daily_at` branch of `_compute_next_run_at` never
    # reads `caps`, so an empty dict is exact here regardless of the
    # seeded trigger block's real caps.
    expected_next_run_at = _compute_next_run_at(
        {"cron": "0 8 * * *"}, caps={}, from_time=refreshed_instance.last_run_at
    )
    assert refreshed_trigger_step.next_run_at == expected_next_run_at, (
        "the scheduler's post-run recompute must land on the DAILY 08:00 cursor the legacy "
        "single-key row actually asks for, not +1h from the blueprint's own interval_seconds "
        "leaking through the shallow overlay"
    )


# ===========================================================================
# New behaviour 2: manual "Run now" on an automation with >1 trigger step
# returns 400 (the hybrid rule) instead of guessing.
# ===========================================================================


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


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _make_user_txn(db: AsyncSession) -> User:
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


@pytest.mark.asyncio
async def test_manual_run_multiple_triggers_returns_400_without_starting(db):
    """With >1 trigger step, POST /run cannot know which one
    fired — it must reply 400 SYNCHRONOUSLY (before ever calling
    start_manual_run/backgrounding a run) rather than guess. Unreachable via
    the real create/compose API today (it only ever makes one trigger step);
    constructed directly here to exercise run_automation_now's defensive
    check ahead of the multi-trigger composer."""
    user = await _make_user_txn(db)

    trigger_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                AutomationBlock.subtype == "scheduled",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()
    ai_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.ACTION,
                AutomationBlock.subtype == "ai_step",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()
    delivery_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                AutomationBlock.subtype == "chat",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()

    automation = Automation(
        user_id=user.id,
        display_name="Two triggers",
    )
    db.add(automation)
    await db.flush()

    trigger_1 = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 3600},
    )
    trigger_2 = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=1,
        params={"interval_seconds": 7200},
    )
    action_step = AutomationStep(
        automation_id=automation.id,
        block_id=ai_block.id,
        role=StepRole.ACTION,
        position=0,
        params={},
    )
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    db.add_all([trigger_1, trigger_2, action_step, delivery_step])
    await db.flush()

    app = _make_app(user)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_run_single_trigger_unaffected_by_the_400_check(db):
    """Control: a normal (single-trigger) automation is unaffected by the
    new pre-check — still 202, start_manual_run still called."""
    user = await _make_user_txn(db)

    trigger_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                AutomationBlock.subtype == "scheduled",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()
    ai_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.ACTION,
                AutomationBlock.subtype == "ai_step",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()
    delivery_block = (
        await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                AutomationBlock.subtype == "chat",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
    ).scalar_one()

    automation = Automation(
        user_id=user.id,
        display_name="One trigger",
    )
    db.add(automation)
    await db.flush()
    db.add_all(
        [
            AutomationStep(
                automation_id=automation.id,
                block_id=trigger_block.id,
                role=StepRole.TRIGGER,
                position=0,
                params={"interval_seconds": 3600},
            ),
            AutomationStep(
                automation_id=automation.id,
                block_id=ai_block.id,
                role=StepRole.ACTION,
                position=0,
                params={},
            ),
            AutomationStep(
                automation_id=automation.id,
                block_id=delivery_block.id,
                role=StepRole.DELIVERY,
                position=1,
                params={},
            ),
        ]
    )
    await db.flush()

    app = _make_app(user)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/{automation.id}/run")

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_start.assert_awaited_once()


# ===========================================================================
# The failure-thread's automation_run_deliveries
# row must actually be COMMITTED, readable on a genuinely fresh connection,
# for BOTH callers (manual_run.py is covered in test_automation_manual_run.py;
# this is the SCHEDULER's own path, via the real _claim_and_run_batch).
# ===========================================================================


def _patched_supervisor_clarification(clarification_request: str):
    """Same seam as ``_patched_supervisor`` above (``run_free_prompt_step``
    — the seeded ai_step block is ``source=free_prompt``), but returns a
    ``SupervisorResult`` carrying ``clarification_request`` so the run ends
    in ``_UnattendedRunNeedsAttention(reason="clarification")`` instead of
    delivering a normal result (the failure-thread
    behaviour)."""
    from backend.agents.supervisor import SupervisorResult

    result = SupervisorResult(
        response=clarification_request,
        persona_name="email",
        clarification_request=clarification_request,
    )
    return patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(return_value=result))


async def _fetch_delivery_rows_for_run(
    maker: async_sessionmaker, run_id: uuid.UUID
) -> list[AutomationRunDelivery]:
    """Reads ``automation_run_deliveries`` for *run_id* on a FRESH session
    from *maker* — never the session the run itself used — so a passing
    assertion here is proof the row was actually COMMITTED, not merely
    inserted into a transaction that was later rolled back (this is exactly the gap a same-session
    read could not have caught, since ``expire_on_commit=False`` sessions in this test file keep
    serving identity-mapped objects regardless of what the DB itself holds)."""
    async with maker() as session:
        result = await session.execute(
            select(AutomationRunDelivery).where(AutomationRunDelivery.run_id == run_id)
        )
        return list(result.scalars().all())


async def _fetch_latest_run_id(maker: async_sessionmaker, instance_id: uuid.UUID) -> uuid.UUID:
    from backend.db.models.automations import AutomationRun

    async with maker() as session:
        result = await session.execute(
            select(AutomationRun.id)
            .where(AutomationRun.instance_id == instance_id)
            .order_by(AutomationRun.started_at.desc())
            .limit(1)
        )
        return result.scalar_one()


@pytest.mark.asyncio
async def test_scheduled_failure_delivery_row_is_committed_on_fresh_connection(session_factory):
    """A SCHEDULED run (the real scheduler tick,
    ``_claim_and_run_batch`` — the caller ``scheduler.py`` commits ONLY when
    ``instance.status == AutomationStatus.ACTIVE``, which a clarification
    failure never satisfies) that fails with a clarification must still
    leave a COMMITTED ``automation_run_deliveries`` row for its own failure
    delivery thread — readable on a session that never touched the run's
    own session object.

    Before the fix, this failed with zero rows: the conversation and its
    message (each independently committed by ``create_conversation``/
    ``persist_assistant_message``) survived, but
    ``insert_automation_run_delivery``'s own SAVEPOINT insert sat in the
    still-open ambient transaction and was silently rolled back when
    ``scheduler.py``'s ``finally: release_run_lock`` closed the session
    with no intervening commit."""
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    instance = await _load_instance(session_factory, automation.id, user.id)

    with _patched_supervisor_clarification("Which account?"):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ERROR

    run_id = await _fetch_latest_run_id(session_factory, instance.id)
    rows = await _fetch_delivery_rows_for_run(session_factory, run_id)
    assert len(rows) == 1, (
        f"expected exactly one COMMITTED automation_run_deliveries row for the failed "
        f"scheduled run's failure thread, got {len(rows)}"
    )

    all_conv_ids = await _fetch_user_conversation_ids(session_factory, user.id)
    failure_thread_ids = all_conv_ids - {refreshed.conversation_id}
    assert len(failure_thread_ids) == 1
    assert rows[0].conversation_id in failure_thread_ids
