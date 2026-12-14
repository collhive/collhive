"""Integration tests — automation runs as first-class conversations.

Covers the persistence-layer behaviour the automation runner and the chat
history loader depend on:

  1. ``create_conversation(..., title=...)`` sets an explicit, encrypted title
     at creation time (so ``message_count == 2`` never trips auto-title-gen for
     an automation conversation).
  2. ``persist_user_message``/``persist_assistant_message`` accept and store
     ``automation_run_id`` on the ``messages`` row.
  3. ``load_history_for_llm`` — the load-bearing run-boundary rule: a
     conversation with automation-tagged messages returns history starting at
     the most recent run's first message (inclusive), never earlier; a
     conversation with no automation-tagged messages is unaffected (bounded
     by ``system_config.history_max_tokens``).
  4. ``GET /api/conversations/{id}`` exposes ``automation_run_id`` on
     ``MessageOut`` so the frontend can draw the run divider.
  5. ``automations.conversation_id`` is ``ON DELETE SET NULL`` — deleting the
     conversation does not take the automation down with it.
  6. ``GET /api/conversations`` exposes ``automation_id`` on
     ``ConversationSummary`` (follow) so the client can group
     automation conversations into their own sidebar section.

The harness mirrors test_tool_image_persist_read.py (session-scoped migrated
schema + per-test rolled-back transactional session).
"""

import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.identity import User
from backend.db.session import get_db
from backend.main import create_app
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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


async def _mk_run(db: AsyncSession, user: User) -> uuid.UUID:
    """Migration 0092: a minimal, real
    ``automation_runs`` row for *user* — ``messages.automation_run_id`` is
    now a real FK to it, so a bare ``uuid.uuid4()`` token (this file's
    legacy convention) no longer persists. Builds the smallest possible
    blueprint -> instance -> run chain; nothing here reads its steps/edges,
    so none are created."""
    automation = Automation(
        user_id=user.id,
        display_name=f"test-automation-{uuid.uuid4()}",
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
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run)
    await db.flush()
    return run.id


def _make_app(user: User, db: AsyncSession):
    """Build a test app with overridden auth + DB session.

    Explicit get_db override kept here (unlike most files, where the global
    override in conftest.py makes it redundant): `_make_app` is also called
    by `test_list_conversations_exposes_automation_id_via_single_query`,
    which builds its own inline session instead of the `db` fixture, so the
    `_current_test_session` contextvar isn't set for it — the global override
    would fall back to an unrelated fresh session and miss this test's
    uncommitted rows.
    """
    app = create_app()

    async def override_user():
        return make_actor(user)

    async def override_db():
        yield db

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    app.dependency_overrides[get_db] = override_db
    return app


# ===========================================================================
# 1. create_conversation(title=...) sets an explicit, encrypted title
# ===========================================================================


@pytest.mark.asyncio
async def test_create_conversation_with_title_is_encrypted_and_decrypts(db):
    user = await _make_role_user(db)

    conv = await create_conversation(db, user.id, title="Daily Digest")

    assert conv.title is not None
    assert conv.title != b"Daily Digest"  # not stored as plaintext

    decrypted = await decrypt_message_content(db, conv.title, user.id)
    assert decrypted == "Daily Digest"


@pytest.mark.asyncio
async def test_create_conversation_without_title_leaves_title_none(db):
    user = await _make_role_user(db)

    conv = await create_conversation(db, user.id)

    assert conv.title is None


# ===========================================================================
# 2. persist_user_message / persist_assistant_message store automation_run_id
# ===========================================================================


@pytest.mark.asyncio
async def test_persist_messages_store_automation_run_id(db):
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id, title="Daily Digest")
    run_id = await _mk_run(db, user)

    user_msg = await persist_user_message(
        db, conv, "Summarise my unread emails", automation_run_id=run_id
    )
    asst_msg = await persist_assistant_message(
        db, conv, "You have 3 unread emails.", automation_run_id=run_id
    )

    assert user_msg.automation_run_id == run_id
    assert asst_msg.automation_run_id == run_id


@pytest.mark.asyncio
async def test_persist_messages_default_automation_run_id_is_none(db):
    """Ordinary chat.py-style persistence (no automation_run_id passed) is unaffected."""
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id)

    user_msg = await persist_user_message(db, conv, "Hello")
    asst_msg = await persist_assistant_message(db, conv, "Hi there!")

    assert user_msg.automation_run_id is None
    assert asst_msg.automation_run_id is None


# ===========================================================================
# 3. load_history_for_llm — the run-boundary-is-context-boundary rule
# ===========================================================================


@pytest.mark.asyncio
async def test_load_history_starts_at_most_recent_run_boundary(db):
    """A conversation with two automation runs: load_history_for_llm — called
    exactly as chat.py calls it, right before persisting a new user turn —
    returns history starting at the most recent run's first message, not run 1.
    """
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id, title="Daily Digest")

    run_1 = await _mk_run(db, user)
    await persist_user_message(db, conv, "Summarise my unread emails", automation_run_id=run_1)
    await persist_assistant_message(
        db, conv, "Run 1: you have 3 unread emails.", automation_run_id=run_1
    )

    run_2 = await _mk_run(db, user)
    await persist_user_message(db, conv, "Summarise my unread emails", automation_run_id=run_2)
    await persist_assistant_message(
        db, conv, "Run 2: you have 0 unread emails.", automation_run_id=run_2
    )

    # The owner continues the conversation with a follow-up (not itself tagged
    # with an automation_run_id — it's a live user turn).
    history = await load_history_for_llm(db, conv.id, user.id)

    contents = [h["content"] for h in history]
    assert "Run 1: you have 3 unread emails." not in contents, (
        "history must not bleed in the previous run's messages"
    )
    assert "Run 2: you have 0 unread emails." in contents
    assert any(h["role"] == "user" and "Summarise" in h["content"] for h in history)
    assert len(history) == 2, "boundary should include exactly run 2's prompt + result"


@pytest.mark.asyncio
async def test_load_history_normal_conversation_is_bounded_by_the_token_cap(db):
    """A conversation with no automation-tagged messages is unaffected — still
    the token-capped behaviour."""
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id)

    await persist_user_message(db, conv, "first question")
    await persist_assistant_message(db, conv, "first answer")
    await persist_user_message(db, conv, "second question")
    await persist_assistant_message(db, conv, "second answer")

    history = await load_history_for_llm(db, conv.id, user.id)

    assert len(history) == 4
    assert history[0]["content"] == "first question"
    assert history[-1]["content"] == "second answer"


# ===========================================================================
# 4. GET /api/conversations/{id} exposes automation_run_id on MessageOut
# ===========================================================================


@pytest.mark.asyncio
async def test_read_endpoint_exposes_automation_run_id(db):
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id, title="Daily Digest")
    run_id = await _mk_run(db, user)

    await persist_user_message(db, conv, "Summarise my unread emails", automation_run_id=run_id)
    await persist_assistant_message(db, conv, "You have 3 unread emails.", automation_run_id=run_id)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "Daily Digest"

    messages = body["messages"]
    assert len(messages) == 2
    for m in messages:
        assert m["automation_run_id"] == str(run_id)


@pytest.mark.asyncio
async def test_read_endpoint_automation_run_id_null_for_ordinary_messages(db):
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id)

    await persist_user_message(db, conv, "Hello")
    await persist_assistant_message(db, conv, "Hi there!")

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 200
    messages = resp.json()["messages"]
    assert len(messages) == 2
    for m in messages:
        assert m["automation_run_id"] is None


# ===========================================================================
# 5. automations.conversation_id is ON DELETE SET NULL
# ===========================================================================


@pytest.mark.asyncio
async def test_deleting_conversation_sets_automation_conversation_id_null(db):
    """Migration 0094: the monitoring conversation link
    lives on ``AutomationInstance.conversation_id`` — the blueprint's own
    ``conversation_id`` column this replaced no longer exists."""
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id, title="Daily Digest")

    automation = Automation(user_id=user.id, display_name="Daily Digest")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        conversation_id=conv.id,
    )
    db.add(instance)
    await db.flush()

    await db.delete(conv)
    await db.flush()

    await db.refresh(instance)
    assert instance.conversation_id is None, (
        "deleting the conversation must not cascade-delete the instance — "
        "ON DELETE SET NULL, not CASCADE"
    )


# ===========================================================================
# 6. GET /api/conversations exposes automation_id (sidebar grouping follow-on)
# ===========================================================================


@pytest.mark.asyncio
async def test_list_conversations_exposes_automation_id_via_single_query():
    """automation_id is populated for an automation's conversation and null for
    a normal one, and the join is a single query (no N+1 per conversation)."""
    engine = create_async_engine(ASYNC_URL)
    query_log: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        query_log.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with engine.connect() as conn:
            await conn.begin()
            db = AsyncSession(bind=conn, expire_on_commit=False)
            # Publish the session so APP-OPENED sessions join this transaction.
            # Overriding get_db is no longer enough: the route
            # delegates to backend/services/conversations.py, which opens its OWN
            # session via the service seam. conftest redirects that seam to
            # `_current_test_session`, so without this the service gets a fresh
            # connection and cannot see this test's uncommitted rows.
            token = _current_test_session.set(db)

            user = await _make_role_user(db)
            conv_automation = await create_conversation(db, user.id, title="Daily Digest")
            conv_normal = await create_conversation(db, user.id, title="Chat about cats")
            automation = Automation(
                user_id=user.id,
                display_name="Daily Digest",
            )
            db.add(automation)
            await db.flush()
            instance = AutomationInstance(
                blueprint_id=automation.id,
                user_id=user.id,
                conversation_id=conv_automation.id,
            )
            db.add(instance)
            await db.flush()

            app = _make_app(user, db)
            query_log.clear()  # only count queries issued by the endpoint call below
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/api/conversations")

            assert resp.status_code == 200
            body = resp.json()
            by_id = {c["id"]: c for c in body}
            assert by_id[str(conv_automation.id)]["automation_id"] == str(automation.id)
            assert by_id[str(conv_normal.id)]["automation_id"] is None

            # The conversations<->automations join must be a single statement,
            # not one automations lookup per conversation row. Title decryption
            # issues its own per-row pgcrypto SELECTs (pre-existing, unrelated)
            # so filter to statements that actually reference both tables.
            joined_queries = [
                s for s in query_log if "conversations" in s.lower() and "automations" in s.lower()
            ]
            assert len(joined_queries) == 1, (
                f"expected exactly one joined query, got {len(joined_queries)}: {query_log}"
            )

            await db.close()
            _current_test_session.reset(token)
            await conn.rollback()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await engine.dispose()


@pytest.mark.asyncio
async def test_list_conversations_automation_id_null_when_no_automation(db):
    user = await _make_role_user(db)
    await create_conversation(db, user.id, title="Just a chat")

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations")

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["automation_id"] is None


@pytest.mark.asyncio
async def test_list_conversations_flags_delivery_thread_with_automation_and_run_id(db):
    """A per_run/single delivery
    conversation — previously invisible to the sidebar (only the always-on
    monitoring thread ever carried ``automation_id``) — is now flagged via
    ``automation_run_deliveries``: ``automation_id`` set (which automation
    delivered to it) AND ``automation_run_id`` set (the delivering run) on
    THAT conversation, distinct from the ordinary monitoring conversation
    (``automation_id`` set, ``automation_run_id`` NOT set) and from a plain
    chat (neither set)."""
    from backend.db.constants import (
        AutomationRunStatus,
        AutomationStatus,
        AutomationTrigger,
        StepRole,
    )
    from backend.db.models.automations import (
        AutomationBlock,
        AutomationInstance,
        AutomationRun,
        AutomationRunDelivery,
        AutomationStep,
    )

    user = await _make_role_user(db)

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

    monitoring_conv = await create_conversation(db, user.id, title="Monitoring")
    instance.conversation_id = monitoring_conv.id
    delivery_conv = await create_conversation(db, user.id, title="Delivery thread")
    plain_conv = await create_conversation(db, user.id, title="Just a chat")

    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run)
    await db.flush()
    db.add(
        AutomationRunDelivery(
            run_id=run.id, step_id=delivery_step.id, conversation_id=delivery_conv.id
        )
    )
    await db.commit()

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations")

    assert resp.status_code == 200
    by_id = {c["id"]: c for c in resp.json()}

    monitoring = by_id[str(monitoring_conv.id)]
    assert monitoring["automation_id"] == str(automation.id)
    assert monitoring["automation_run_id"] is None, (
        "the monitoring conversation is not tied to one specific run"
    )

    delivery = by_id[str(delivery_conv.id)]
    assert delivery["automation_id"] == str(automation.id)
    assert delivery["automation_run_id"] == str(run.id), (
        "the delivery conversation must be flagged with the run that delivered to it"
    )

    plain = by_id[str(plain_conv.id)]
    assert plain["automation_id"] is None
    assert plain["automation_run_id"] is None


@pytest.mark.asyncio
async def test_list_conversations_single_mode_delivery_thread_shows_most_recent_run(db):
    """A 'single'-mode delivery conversation is reused across MANY runs — the
    sidebar must surface the MOST RECENT run's id, not an arbitrary one (the
    ranked-subquery shape in list_conversations, kept to rn == 1)."""
    from backend.db.constants import (
        AutomationRunStatus,
        AutomationStatus,
        AutomationTrigger,
        StepRole,
    )
    from backend.db.models.automations import (
        AutomationBlock,
        AutomationInstance,
        AutomationRun,
        AutomationRunDelivery,
        AutomationStep,
    )

    user = await _make_role_user(db)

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
    delivery_block = AutomationBlock(
        kind="delivery",
        subtype="chat",
        display_name="Chat Delivery",
        config={"conversation_mode": "single"},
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

    delivery_conv = await create_conversation(db, user.id, title="Single-mode delivery")

    from datetime import UTC, datetime, timedelta

    older_run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
        started_at=datetime.now(UTC) - timedelta(hours=1),
    )
    db.add(older_run)
    await db.flush()
    db.add(
        AutomationRunDelivery(
            run_id=older_run.id, step_id=delivery_step.id, conversation_id=delivery_conv.id
        )
    )
    await db.commit()

    newer_run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
        started_at=datetime.now(UTC),
    )
    db.add(newer_run)
    await db.flush()
    db.add(
        AutomationRunDelivery(
            run_id=newer_run.id, step_id=delivery_step.id, conversation_id=delivery_conv.id
        )
    )
    await db.commit()

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations")

    assert resp.status_code == 200
    by_id = {c["id"]: c for c in resp.json()}
    assert by_id[str(delivery_conv.id)]["automation_run_id"] == str(newer_run.id), (
        "a reused single-mode delivery thread must surface the MOST RECENT run, not the first"
    )
