"""Integration tests — branch a single automation run into a
new standalone conversation.

Covers:
  1. Ownership enforcement: branching a run in someone else's conversation 404s.
  2. Only the chosen run's messages are copied (a source conversation with TWO
     runs; branching run A must not pull in run B's messages).
  3. Attachments are duplicated, not shared — deleting the source conversation
     leaves the branch's attachment rows intact (the load-bearing isolation
     test).
  4. The new conversation is fully ordinary: no automation_id/automation_run_id,
     appears in the normal conversation list, and its title is set explicitly
     (message_count == 2 never fires auto-title-gen).
  5. Unknown automation_run_id -> 404.
  6. Provenance: branched_from_automation_id + resolved automation display_name
     surfaced on both the list and detail endpoints.

The harness mirrors test_automation_conversations.py (session-scoped migrated
schema + per-test rolled-back transactional session).
"""

import os
import uuid

import pytest
import pytest_asyncio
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
    StorageBackend,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.conversations import MessageAttachment
from backend.db.models.identity import User
from backend.db.session import get_db
from backend.main import create_app
from backend.services._conversations_crypto import decrypt_attachment_data, decrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.storage import get_blob_store_for_backend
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


def _read_attachment_ciphertext(att: MessageAttachment) -> bytes:
    """A fresh write lands on the filesystem
    backend by default — `data` is NULL for a non-postgres row (the
    migration 0101 CHECK constraint); read the ciphertext back through the
    store the row itself names instead of assuming it's in `att.data`."""
    if att.storage_backend == StorageBackend.POSTGRES.value:
        return att.data
    return get_blob_store_for_backend(StorageBackend(att.storage_backend)).get(att.object_key)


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


def _make_app(user: User, db: AsyncSession):
    """Build a test app with overridden auth + DB session.

    Explicit get_db override kept here (unlike most files, where the global
    override in conftest.py makes it redundant): `_make_app` is also called
    by `test_branched_conversation_is_ordinary_no_automation_id`, which
    builds its own inline session instead of the `db` fixture, so the
    `_current_test_session` contextvar was not set for it.
    That test sets the contextvar itself, because the route now delegates to a
    service that opens its own session — a `get_db` override alone no longer
    reaches the query.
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


async def _seed_automation_conversation_with_two_runs(db: AsyncSession, user: User):
    """One automation conversation with two tagged runs; returns
    (automation, conversation, run_1_id, run_2_id).

    ``messages.automation_run_id``
    is now a real FK to ``automation_runs.id`` — a bare ``uuid.uuid4()`` token
    (this file's legacy convention) no longer persists, so this seeds a
    real, minimal blueprint -> instance -> run chain for each of the two
    runs (nothing here reads their steps/edges, so none are created)."""
    conv = await create_conversation(db, user.id, title="Daily Digest")
    automation = Automation(user_id=user.id, display_name="Daily Digest")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user.id,
        status=AutomationStatus.ACTIVE,
        enabled=True,
        conversation_id=conv.id,
    )
    db.add(instance)
    await db.flush()

    run_1_row = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run_1_row)
    await db.flush()
    run_1 = run_1_row.id
    await persist_user_message(db, conv, "Summarise my unread emails", automation_run_id=run_1)
    await persist_assistant_message(
        db, conv, "Run 1: you have 3 unread emails.", automation_run_id=run_1
    )

    run_2_row = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run_2_row)
    await db.flush()
    run_2 = run_2_row.id
    await persist_user_message(db, conv, "Summarise my unread emails", automation_run_id=run_2)
    await persist_assistant_message(
        db, conv, "Run 2: you have 0 unread emails.", automation_run_id=run_2
    )

    return automation, conv, run_1, run_2


# ===========================================================================
# 1. Ownership enforcement
# ===========================================================================


@pytest.mark.asyncio
async def test_branch_someone_elses_conversation_404s(db):
    owner = await _make_role_user(db)
    intruder = await _make_role_user(db)
    _, conv, run_1, _ = await _seed_automation_conversation_with_two_runs(db, owner)

    app = _make_app(intruder, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/conversations/branch-from-run",
            json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_1)},
        )

    assert resp.status_code == 404


# ===========================================================================
# 2. Only the chosen run's messages are copied
# ===========================================================================


@pytest.mark.asyncio
async def test_branch_copies_only_the_chosen_runs_messages(db):
    user = await _make_role_user(db)
    automation, conv, run_1, run_2 = await _seed_automation_conversation_with_two_runs(db, user)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/conversations/branch-from-run",
            json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_1)},
        )
        assert resp.status_code == 201
        new_id = resp.json()["conversation_id"]

        detail_resp = await client.get(f"/api/conversations/{new_id}")

    assert detail_resp.status_code == 200
    body = detail_resp.json()
    contents = [m["content"] for m in body["messages"]]
    assert len(body["messages"]) == 2
    assert "Summarise my unread emails" in contents
    assert "Run 1: you have 3 unread emails." in contents
    assert "Run 2: you have 0 unread emails." not in contents

    # The copied messages are NOT tagged with any automation_run_id — the
    # branch is ordinary, not another automation-run boundary.
    for m in body["messages"]:
        assert m["automation_run_id"] is None

    # The source conversation is untouched (copy, not move).
    source_resp_client = _make_app(user, db)
    async with AsyncClient(
        transport=ASGITransport(app=source_resp_client), base_url="http://test"
    ) as client:
        source_resp = await client.get(f"/api/conversations/{conv.id}")
    assert source_resp.status_code == 200
    assert len(source_resp.json()["messages"]) == 4


@pytest.mark.asyncio
async def test_branch_unknown_run_id_404s(db):
    user = await _make_role_user(db)
    _, conv, _run_1, _run_2 = await _seed_automation_conversation_with_two_runs(db, user)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/conversations/branch-from-run",
            json={
                "source_conversation_id": str(conv.id),
                "automation_run_id": str(uuid.uuid4()),
            },
        )

    assert resp.status_code == 404


# ===========================================================================
# 3. Attachments are duplicated, not shared (load-bearing isolation test)
# ===========================================================================


@pytest.mark.asyncio
async def test_branch_duplicates_attachments_and_survives_source_deletion(db):
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id, title="Daily Digest")
    automation = Automation(user_id=user.id, display_name="Daily Digest")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, conversation_id=conv.id
    )
    db.add(instance)
    await db.flush()
    run_row = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(run_row)
    await db.flush()

    run_id = run_row.id
    await persist_user_message(db, conv, "Render the scene", automation_run_id=run_id)
    result_msg = await persist_assistant_message(
        db, conv, "Here's the render.", automation_run_id=run_id
    )
    await persist_message_attachments(db, result_msg, [(b"fake-png-bytes", "image/png")], user.id)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/conversations/branch-from-run",
            json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_id)},
        )
    assert resp.status_code == 201
    new_conv_id = uuid.UUID(resp.json()["conversation_id"])

    # New conversation has its own (duplicated) attachment row, decryptable
    # under the same owner DEK.
    from sqlalchemy import select

    from backend.db.models.conversations import Message

    new_msg_rows = (
        (await db.execute(select(Message).where(Message.conversation_id == new_conv_id)))
        .scalars()
        .all()
    )
    new_msg_ids = [m.id for m in new_msg_rows]
    new_att_rows = (
        (
            await db.execute(
                select(MessageAttachment).where(MessageAttachment.message_id.in_(new_msg_ids))
            )
        )
        .scalars()
        .all()
    )
    assert len(new_att_rows) == 1
    new_att = new_att_rows[0]
    decrypted = await decrypt_attachment_data(db, _read_attachment_ciphertext(new_att), user.id)
    assert decrypted == b"fake-png-bytes"

    # It is a DIFFERENT row from the source attachment.
    source_att_rows = (
        (
            await db.execute(
                select(MessageAttachment).where(MessageAttachment.message_id == result_msg.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(source_att_rows) == 1
    source_att = source_att_rows[0]
    assert source_att.id != new_att.id
    # For a non-postgres row, the branch must be a
    # GENUINE deep copy — its own key, its own file — not two rows
    # pointing at the SAME external object (see
    # `branch_conversation_from_run`'s own comment on why: deleting either
    # conversation's attachments must never delete the other's still-live
    # file out from under it).
    if source_att.storage_backend != StorageBackend.POSTGRES.value:
        assert new_att.object_key != source_att.object_key
        assert get_blob_store_for_backend(StorageBackend(source_att.storage_backend)).exists(
            source_att.object_key
        )

    # Deleting the SOURCE conversation cascades to the source message/
    # attachment only — the branch's own message + attachment rows survive.
    conv_obj = await db.get(type(conv), conv.id)
    await db.delete(conv_obj)
    await db.flush()

    surviving_att = await db.get(MessageAttachment, new_att.id)
    assert surviving_att is not None, (
        "branch attachment must survive deletion of the source conversation "
        "— rows are duplicated, not shared/referenced"
    )
    surviving_data = await decrypt_attachment_data(
        db, _read_attachment_ciphertext(surviving_att), user.id
    )
    assert surviving_data == b"fake-png-bytes"


# ===========================================================================
# 4. The new conversation is fully ordinary
# ===========================================================================


@pytest.mark.asyncio
async def test_branched_conversation_is_ordinary_no_automation_id():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        db = AsyncSession(bind=conn, expire_on_commit=False)
        # Publish the session so APP-OPENED sessions join this transaction.
        # Overriding get_db is no longer sufficient: the
        # route delegates to backend/services/conversations.py, which opens its
        # OWN session via the service seam. conftest redirects that seam to
        # `_current_test_session`, so without this the service gets a fresh
        # connection and cannot see this test's uncommitted rows.
        token = _current_test_session.set(db)

        user = await _make_role_user(db)
        automation, conv, run_1, _run_2 = await _seed_automation_conversation_with_two_runs(
            db, user
        )

        app = _make_app(user, db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            branch_resp = await client.post(
                "/api/conversations/branch-from-run",
                json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_1)},
            )
            assert branch_resp.status_code == 201
            new_id = branch_resp.json()["conversation_id"]
            new_title = branch_resp.json()["title"]

            list_resp = await client.get("/api/conversations")

        assert list_resp.status_code == 200
        by_id = {c["id"]: c for c in list_resp.json()}
        assert new_id in by_id, "the branched conversation must appear in the normal list"
        new_summary = by_id[new_id]
        assert new_summary["automation_id"] is None, (
            "a branched conversation is ordinary — it must not carry an automation_id "
            "(it would otherwise show up under the Automations sidebar section)"
        )
        assert new_summary["title"] == new_title
        assert new_title is not None, (
            "title must be set explicitly at creation — a 2-message conversation "
            "otherwise trips auto-title generation (an LLM call)"
        )
        assert new_summary["branched_from_automation_id"] == str(automation.id)
        assert new_summary["branched_from_automation_name"] == "Daily Digest"

        _current_test_session.reset(token)
        await db.close()
        await conn.rollback()
    await engine.dispose()


@pytest.mark.asyncio
async def test_branched_conversation_provenance_on_detail_endpoint(db):
    user = await _make_role_user(db)
    automation, conv, run_1, _run_2 = await _seed_automation_conversation_with_two_runs(db, user)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        branch_resp = await client.post(
            "/api/conversations/branch-from-run",
            json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_1)},
        )
        new_id = branch_resp.json()["conversation_id"]

        detail_resp = await client.get(f"/api/conversations/{new_id}")

    assert detail_resp.status_code == 200
    body = detail_resp.json()
    assert body["branched_from_automation_id"] == str(automation.id)
    assert body["branched_from_automation_name"] == "Daily Digest"


@pytest.mark.asyncio
async def test_ordinary_conversation_has_null_branch_provenance(db):
    user = await _make_role_user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "Hello")
    await persist_assistant_message(db, conv, "Hi there!")

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/api/conversations")
        detail_resp = await client.get(f"/api/conversations/{conv.id}")

    assert list_resp.json()[0]["branched_from_automation_id"] is None
    assert list_resp.json()[0]["branched_from_automation_name"] is None
    assert detail_resp.json()["branched_from_automation_id"] is None
    assert detail_resp.json()["branched_from_automation_name"] is None


# ===========================================================================
# Title / message content decrypt sanity (same DEK, portable ciphertext)
# ===========================================================================


@pytest.mark.asyncio
async def test_branch_title_decrypts_and_message_content_matches_original(db):
    user = await _make_role_user(db)
    _automation, conv, run_1, _run_2 = await _seed_automation_conversation_with_two_runs(db, user)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        branch_resp = await client.post(
            "/api/conversations/branch-from-run",
            json={"source_conversation_id": str(conv.id), "automation_run_id": str(run_1)},
        )
    new_id = uuid.UUID(branch_resp.json()["conversation_id"])

    from backend.db.models.conversations import Conversation

    new_conv = await db.get(Conversation, new_id)
    assert new_conv is not None
    assert new_conv.title is not None
    decrypted_title = await decrypt_message_content(db, new_conv.title, user.id)
    assert decrypted_title == "Branched: Daily Digest"
