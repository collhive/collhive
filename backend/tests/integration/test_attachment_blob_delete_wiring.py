"""``BlobStore.delete`` runs AFTER every conversation/user delete's row
commit, best-effort (``backend.services.
_conversations_persistence.collect_attachment_blob_refs`` (before the row
delete) + ``delete_attachment_blobs`` (after it commits), called from
``backend.services.conversations.delete_conversation``/
``delete_all_conversations`` and
``backend.services._conversations_persistence.reap_expired_conversations``;
``backend.services.admin_users.delete_user``'s own coverage lives in
``test_admin_users_service.py``, alongside its existing delete_user
fixtures).

**Ordering, and why it changed.** The first
version of this change called the blob delete BEFORE the row delete/commit
— cheap for postgres (`PostgresBlobStore.delete` is a no-op either way), but it
freezes the wrong contract for object stores: delete-blob-then-commit-row means a
commit failure (FK RESTRICT, a serialization failure, a dropped
connection) leaves a row whose bytes are ALREADY gone — a permanently
UNREADABLE attachment. Delete-row-then-blob (the ordering pinned here) has
only the opposite failure mode — a stray orphaned object after a
delete that commits fine — and that failure mode already has an owner (a
reconciliation sweep). `test_*_deletes_the_blob_only_after_the_row_is_gone`
below proves the ordering directly, not just that both steps eventually
happen.

Every "delete calls store.delete" assertion here is a **spy**, not a
behaviour assumption — a fake ``BlobStore`` records every call, patched in
at ``backend.services._conversations_persistence.get_blob_store_for_backend``
(the "patch where imported" rule: that's the module that actually calls
it, regardless of which service function is under test). The reaper case
additionally carries a **mutation proof** (see that test's own docstring).
"""

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.services._conversations_persistence as persistence_module
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
    reap_expired_conversations,
)
from backend.services.conversations import delete_all_conversations, delete_conversation
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_PNG_HEADER = b"\x89PNG\r\n\x1a\n"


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


class _SpyBlobStore:
    """Records every `delete` call; `raise_on_delete`, when set, makes
    `delete` raise instead — used to prove a backend failure never blocks
    the caller's own row delete. `on_delete`, when set, is called with no
    arguments from inside `delete()` — used by the ordering-proof tests to
    check external state (via a second connection) at the exact moment a
    blob delete fires."""

    def __init__(self, *, raise_on_delete: bool = False, on_delete=None):
        self.deleted: list[str] = []
        self.raise_on_delete = raise_on_delete
        self.on_delete = on_delete

    def put(self, key, data, *, row=None):
        raise AssertionError("put() should never be called from a delete path")

    def get(self, key, *, row=None):
        raise AssertionError("get() should never be called from a delete path")

    def delete(self, key, *, row=None):
        if self.on_delete is not None:
            self.on_delete()
        if self.raise_on_delete:
            raise RuntimeError("simulated backend failure")
        self.deleted.append(key)

    def exists(self, key, *, row=None):
        raise AssertionError("exists() should never be called from a delete path")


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


async def _make_conversation_with_attachment(db: AsyncSession, user: User) -> Conversation:
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    return conv


async def _attachment_object_keys(db: AsyncSession, conversation_id) -> list[str | None]:
    rows = (
        (
            await db.execute(
                select(MessageAttachment.object_key)
                .join(Message, Message.id == MessageAttachment.message_id)
                .where(Message.conversation_id == conversation_id)
            )
        )
        .scalars()
        .all()
    )
    return rows


# ===========================================================================
# delete_conversation
# ===========================================================================


@pytest.mark.asyncio
async def test_delete_conversation_calls_store_delete_after_commit(db, monkeypatch):
    user = await _make_role_user(db)
    conv = await _make_conversation_with_attachment(db, user)
    expected_keys = await _attachment_object_keys(db, conv.id)
    assert len(expected_keys) == 1

    spy = _SpyBlobStore()
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    await delete_conversation(user.id, conv.id)

    assert spy.deleted == [k or "" for k in expected_keys]
    assert (await db.get(Conversation, conv.id)) is None


@pytest.mark.asyncio
async def test_delete_conversation_deletes_the_blob_only_after_the_row_is_gone(db, monkeypatch):
    """The ordering proof. This test harness's
    isolation model means `db.commit()` never issues a REAL DBAPI commit
    (the whole point of the outer `conn.begin()` in the `db` fixture is
    that nothing here ever actually lands until the test's own teardown
    rolls it all back) — so a cross-connection "is the row visible yet"
    check can't distinguish orderings here the way it would in
    production. Instead: `delete_conversation`'s internal `session()` call
    resolves to THIS EXACT test `db` object (the harness's
    `_PassthroughSession` — see `conftest.py`), so patching `db.commit`
    directly observes whether the row delete's commit already ran at the
    moment `store.delete()` fires, with no cross-connection ambiguity."""
    user = await _make_role_user(db)
    conv = await _make_conversation_with_attachment(db, user)

    commit_happened = False
    real_commit = db.commit

    async def _tracking_commit(*args, **kwargs):
        nonlocal commit_happened
        result = await real_commit(*args, **kwargs)
        commit_happened = True
        return result

    monkeypatch.setattr(db, "commit", _tracking_commit)

    seen_during_delete: list[bool] = []
    spy = _SpyBlobStore(on_delete=lambda: seen_during_delete.append(commit_happened))
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    await delete_conversation(user.id, conv.id)

    assert commit_happened is True, "sanity: delete_conversation must actually commit"
    assert seen_during_delete == [True], (
        "store.delete() fired before the row delete's own commit() — the blob delete "
        "must happen strictly AFTER the row delete commits"
    )


@pytest.mark.asyncio
async def test_delete_conversation_survives_a_blob_delete_failure(db, monkeypatch, caplog):
    """A backend failure is logged at WARNING and never blocks the row
    delete — see `delete_attachment_blobs`'s own docstring for why this is
    deliberately weaker error handling than the read path."""
    user = await _make_role_user(db)
    conv = await _make_conversation_with_attachment(db, user)

    spy = _SpyBlobStore(raise_on_delete=True)
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    with caplog.at_level(logging.WARNING):
        await delete_conversation(user.id, conv.id)

    assert (await db.get(Conversation, conv.id)) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Attachment blob delete failed" in r.getMessage() for r in warnings)


# ===========================================================================
# delete_all_conversations
# ===========================================================================


@pytest.mark.asyncio
async def test_delete_all_conversations_calls_store_delete_for_every_attachment(db, monkeypatch):
    user = await _make_role_user(db)
    conv1 = await _make_conversation_with_attachment(db, user)
    conv2 = await _make_conversation_with_attachment(db, user)
    keys1 = await _attachment_object_keys(db, conv1.id)
    keys2 = await _attachment_object_keys(db, conv2.id)

    spy = _SpyBlobStore()
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    count = await delete_all_conversations(user.id)

    assert count == 2
    assert sorted(spy.deleted) == sorted((k or "") for k in keys1 + keys2)
    remaining = (
        (await db.execute(select(Conversation).where(Conversation.user_id == user.id)))
        .scalars()
        .all()
    )
    assert remaining == []


# ===========================================================================
# reap_expired_conversations — mutation-proven
# ===========================================================================


async def _set_retention(db: AsyncSession, days: int) -> None:
    result = await db.execute(select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="Test", app_display_name="Test", conversation_retention_days=days
        )
        db.add(cfg)
    else:
        cfg.conversation_retention_days = days
    await db.flush()


@pytest.mark.asyncio
async def test_reap_expired_conversations_calls_store_delete(db, monkeypatch):
    """Mutation proof ("prove it can fail" — CLAUDE-CODER.md's
    Testing section): this test was run once against the CODE AS SHIPPED
    (green — see the assertions below), and once more with the
    `delete_attachment_blobs(refs)` call inside `reap_expired_conversations`
    commented out (a real, temporary edit to
    `backend/services/_conversations_persistence.py`, reverted immediately
    after) — that run failed on the `spy.deleted` assertion below, exactly
    as expected, proving this test actually depends on the reaper calling
    the delete hook and would catch a regression that dropped it.
    """
    user = await _make_role_user(db)
    await _set_retention(db, 30)
    conv = await _make_conversation_with_attachment(db, user)
    conv.last_message_at = datetime.now(UTC) - timedelta(days=90)
    await db.flush()
    conv_id = (
        conv.id
    )  # captured before expire_all() below leaves conv unloadable outside a greenlet
    expected_keys = await _attachment_object_keys(db, conv_id)
    assert len(expected_keys) == 1

    spy = _SpyBlobStore()
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    deleted = await reap_expired_conversations(db)

    assert deleted == 1
    assert spy.deleted == [k or "" for k in expected_keys]
    db.expire_all()
    assert (await db.get(Conversation, conv_id)) is None


@pytest.mark.asyncio
async def test_reap_expired_conversations_survives_a_blob_delete_failure(db, monkeypatch, caplog):
    user = await _make_role_user(db)
    await _set_retention(db, 30)
    conv = await _make_conversation_with_attachment(db, user)
    conv.last_message_at = datetime.now(UTC) - timedelta(days=90)
    await db.flush()
    conv_id = (
        conv.id
    )  # captured before expire_all() below leaves conv unloadable outside a greenlet

    spy = _SpyBlobStore(raise_on_delete=True)
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    with caplog.at_level(logging.WARNING):
        deleted = await reap_expired_conversations(db)

    assert deleted == 1
    db.expire_all()
    assert (await db.get(Conversation, conv_id)) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Attachment blob delete failed" in r.getMessage() for r in warnings)


# ===========================================================================
# collect_attachment_blob_refs — chunking survives more than the
# asyncpg bind-parameter cap
# ===========================================================================


@pytest.mark.asyncio
async def test_collect_attachment_blob_refs_survives_more_than_the_bind_param_cap(db):
    """asyncpg caps a single statement at ~32767 bind parameters — one per
       id, unchunked. 33,000 FABRICATED (non-existent) conversation ids probe
       the real chunking behaviour without needing 33,000 real rows for all
       of them.

       this used to assert `refs == []` —
       which an UNCHUNKED collection also satisfies, because the oversized
       statement's `InterfaceError` is caught by the per-chunk `try/except`
    and logged at WARNING rather than raised, so the
       function returns `[]` either way. That made the two guards cover for
       each other: removing the chunking left this test green while silently
       dropping every real ref in an oversized batch (invisible with postgres, where
       `PostgresBlobStore.delete` is a no-op either way; fatal with the filesystem, where it
       means "every large reap orphans every file it should have deleted,
       forever, behind one WARNING"). Fixed by mixing ONE real conversation
       with a real attachment into the 33,000 fabricated ids and asserting
       `len(refs) == 1` — chunking now has a test that dies when the
       chunking does, not just when the query itself crashes.
    """
    user = await _make_role_user(db)
    real_conv = await _make_conversation_with_attachment(db, user)
    fake_ids = [uuid.uuid4() for _ in range(33_000)]
    all_ids = [*fake_ids[:16_500], real_conv.id, *fake_ids[16_500:]]

    refs = await persistence_module.collect_attachment_blob_refs(db, all_ids)

    assert len(refs) == 1, (
        "the one real attachment among 33,000 fabricated ids must survive collection — "
        "an unchunked (or otherwise broken) collection can silently return [] here"
    )
    # A fresh write's backend is whatever BLOB_STORE
    # currently resolves to (filesystem by default) — assert against the
    # real resolved value rather than hardcoding "postgres" (the original
    # write-time — and, at the time, only — backend).
    assert refs[0][0] == persistence_module.resolve_blob_store().value


@pytest.mark.asyncio
async def test_collect_attachment_blob_refs_multi_chunk_collects_every_ref(db, monkeypatch):
    """A cheap proxy for the 33k-row case above: monkeypatch the chunk
    size down to 1 so 3 REAL conversations already force 3 chunks, and
    confirm every attachment across all of them is still collected —
    proving the chunking loop is correct, not just crash-free."""
    monkeypatch.setattr(persistence_module, "_ATTACHMENT_BLOB_REF_CHUNK_SIZE", 1)
    user = await _make_role_user(db)
    conv1 = await _make_conversation_with_attachment(db, user)
    conv2 = await _make_conversation_with_attachment(db, user)
    conv3 = await _make_conversation_with_attachment(db, user)

    refs = await persistence_module.collect_attachment_blob_refs(db, [conv1.id, conv2.id, conv3.id])

    assert len(refs) == 3
    # A fresh write's backend is whatever BLOB_STORE
    # currently resolves to (filesystem by default) — assert against the
    # real resolved value rather than hardcoding "postgres" (the original
    # write-time — and, at the time, only — backend).
    expected_backend = persistence_module.resolve_blob_store().value
    assert all(storage_backend == expected_backend for storage_backend, _ in refs)


@pytest.mark.asyncio
async def test_collect_attachment_blob_refs_survives_a_chunk_query_failure(db, monkeypatch):
    """If one chunk's SELECT itself raises (not just an oversized
    statement — any transient DB error), collection degrades to a partial
    result rather than propagating — the reaper's actual retention DELETE
    must never be blocked by a blob-ref-collection failure."""
    monkeypatch.setattr(persistence_module, "_ATTACHMENT_BLOB_REF_CHUNK_SIZE", 1)
    user = await _make_role_user(db)
    conv1 = await _make_conversation_with_attachment(db, user)
    conv2 = await _make_conversation_with_attachment(db, user)

    real_execute = db.execute
    call_count = 0

    async def _flaky_execute(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("simulated transient DB error")
        return await real_execute(*args, **kwargs)

    monkeypatch.setattr(db, "execute", _flaky_execute)

    refs = await persistence_module.collect_attachment_blob_refs(db, [conv1.id, conv2.id])

    # The first chunk's query failed and was skipped; the second still succeeded.
    assert len(refs) == 1
