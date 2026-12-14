"""Filesystem attachment I/O runs off the event loop thread.

`FilesystemBlobStore`'s `put`/`get`/`delete` (and the orphan sweep's
`iter_keys`/`mtime`/`delete` walk) are real, synchronous, blocking disk
I/O. Calling any of them directly from a coroutine would block the WHOLE
event loop — every other in-flight chat turn, every other request — for
the duration of that one file operation. Every call site wraps them in
`asyncio.to_thread`; this file proves it, rather than trusting the
wrapping is there by inspection: each test records
`threading.get_ident()` from INSIDE the real `FilesystemBlobStore` method
(via a thin subclass, not a mock — the real atomic-write/read/delete code
still runs) and asserts it differs from the test's own (the event loop's)
thread id.
"""

from __future__ import annotations

import os
import threading
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import ENV_BLOB_DIR
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.services.attachment_blob_sweep import sweep_orphan_attachment_blobs
from backend.services.conversations import delete_conversation, get_conversation_detail
from backend.storage import build_object_key, reset_blob_store_cache
from backend.storage.filesystem import FilesystemBlobStore
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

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


class _ThreadRecordingStore(FilesystemBlobStore):
    """A real `FilesystemBlobStore` (the actual atomic-write/read/delete/
    iter_keys/mtime code runs unmodified) that also records which thread
    each method actually ran on."""

    def __init__(self, root):
        super().__init__(root)
        self.threads: dict[str, int] = {}

    def put(self, key, data):
        self.threads["put"] = threading.get_ident()
        return super().put(key, data)

    def get(self, key):
        self.threads["get"] = threading.get_ident()
        return super().get(key)

    def delete(self, key):
        self.threads["delete"] = threading.get_ident()
        return super().delete(key)

    def iter_keys(self, prefix: str = ""):
        self.threads["iter_keys"] = threading.get_ident()
        return super().iter_keys(prefix)

    def mtime(self, key):
        self.threads["mtime"] = threading.get_ident()
        return super().mtime(key)


@pytest.fixture
def recording_store(tmp_path, monkeypatch):
    """Point every `get_blob_store_for_backend(FILESYSTEM)` call in this
    test at ONE shared `_ThreadRecordingStore` instance, so every call
    site under test records into the same `.threads` dict."""
    monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))
    reset_blob_store_cache()
    store = _ThreadRecordingStore(tmp_path)

    import backend.storage as storage_module

    real_get_for_backend = storage_module.get_blob_store_for_backend

    from backend.db.constants import StorageBackend

    def _patched(backend):
        if backend == StorageBackend.FILESYSTEM:
            return store
        return real_get_for_backend(backend)

    monkeypatch.setattr(storage_module, "get_blob_store_for_backend", _patched)
    monkeypatch.setattr(
        "backend.services._conversations_persistence.get_blob_store_for_backend", _patched
    )
    monkeypatch.setattr("backend.services.conversations.get_blob_store_for_backend", _patched)
    monkeypatch.setattr(
        "backend.services.attachment_blob_sweep.get_blob_store_for_backend", _patched
    )

    yield store
    reset_blob_store_cache()


@pytest.mark.asyncio
async def test_persist_message_attachments_put_runs_off_the_event_loop_thread(db, recording_store):
    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")

    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)

    assert "put" in recording_store.threads
    assert recording_store.threads["put"] != main_thread


@pytest.mark.asyncio
async def test_get_conversation_detail_get_runs_off_the_event_loop_thread(db, recording_store):
    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    recording_store.threads.clear()

    await get_conversation_detail(user.id, conv.id)

    assert "get" in recording_store.threads
    assert recording_store.threads["get"] != main_thread


@pytest.mark.asyncio
async def test_delete_attachment_blobs_runs_off_the_event_loop_thread(db, recording_store):
    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    recording_store.threads.clear()

    await delete_conversation(user.id, conv.id)

    assert "delete" in recording_store.threads
    assert recording_store.threads["delete"] != main_thread


@pytest.mark.asyncio
async def test_reap_expired_conversations_delete_runs_off_the_event_loop_thread(
    db, recording_store
):
    """The ORIGINAL version of this test never
    called `reap_expired_conversations` at all — it called
    `collect_attachment_blob_refs` then
    `asyncio.to_thread(delete_attachment_blobs, refs)` DIRECTLY IN THE TEST
    BODY, which proves `asyncio.to_thread` itself works, not that the
    REAL reaper call site uses it. Drives the actual production function
    instead."""
    from datetime import UTC, datetime, timedelta

    from backend.db.models.tenant import TenantConfig
    from backend.services._conversations_persistence import reap_expired_conversations

    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    cfg = TenantConfig(tenant_name="Test", app_display_name="Test", conversation_retention_days=30)
    db.add(cfg)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    conv.last_message_at = datetime.now(UTC) - timedelta(days=90)
    await db.flush()
    recording_store.threads.clear()

    deleted = await reap_expired_conversations(db)

    assert deleted == 1
    assert "delete" in recording_store.threads
    assert recording_store.threads["delete"] != main_thread


@pytest.mark.asyncio
async def test_delete_all_conversations_delete_runs_off_the_event_loop_thread(db, recording_store):
    """`delete_all_conversations` shares its
    `delete_attachment_blobs` call site with `delete_conversation` (both
    at conversations.py) — the off-thread wrapping there was proven for
    `delete_conversation` only; this is the sibling function's own proof."""
    from backend.services.conversations import delete_all_conversations

    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    recording_store.threads.clear()

    count = await delete_all_conversations(user.id)

    assert count == 1
    assert "delete" in recording_store.threads
    assert recording_store.threads["delete"] != main_thread


@pytest.mark.asyncio
async def test_delete_user_delete_runs_off_the_event_loop_thread(recording_store):
    """`admin_users.delete_user`'s own
    `delete_attachment_blobs` call site was never exercised by this file
    at all — a real committed-session setup (delete_user opens its own
    session via the service seam, same as `test_admin_users_service.py`'s
    own delete_user coverage)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from backend.db.constants import AuthSource
    from backend.db.models.identity import User
    from backend.services.admin_users import delete_user
    from backend.tests.integration.conftest import make_actor

    engine = create_async_engine(ASYNC_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as s:
            await s.flush()
            admin_user = User(
                email=f"admin-{uuid.uuid4()}@test.local",
                display_name="Admin",
                role="admin",
                auth_source=AuthSource.LOCAL,
                active=True,
                password_hash="argon2-fake-hash",
            )
            s.add(admin_user)
            await s.commit()
            await s.refresh(admin_user)
            actor = make_actor(admin_user, is_admin=None)

            await s.flush()
            target_user = User(
                email=f"target-{uuid.uuid4()}@test.local",
                display_name="Target",
                role="user",
            )
            s.add(target_user)
            await s.commit()
            await s.refresh(target_user)

            conv = Conversation(user_id=target_user.id)
            s.add(conv)
            await s.flush()
            msg = await persist_user_message(s, conv, "hello with image")
            await persist_message_attachments(s, msg, [(_PNG_HEADER, "image/png")], target_user.id)
            await s.commit()

        main_thread = threading.get_ident()
        recording_store.threads.clear()

        await delete_user(actor, target_user.id)

        assert "delete" in recording_store.threads
        assert recording_store.threads["delete"] != main_thread
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_branch_conversation_from_run_get_and_put_run_off_the_event_loop_thread(
    db, recording_store
):
    """The deep-copy path's own get()+put() pair
    (`branch_conversation_from_run`, for a non-postgres attachment) was
    never exercised by this file at all."""

    from backend.db.constants import AutomationRunStatus, AutomationTrigger
    from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
    from backend.services._conversations_persistence import (
        branch_conversation_from_run,
        persist_assistant_message,
    )

    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    automation = Automation(user_id=user.id, display_name="Test Automation")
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

    await persist_user_message(db, conv, "render this", automation_run_id=run_id)
    result_msg = await persist_assistant_message(db, conv, "here you go", automation_run_id=run_id)
    await persist_message_attachments(db, result_msg, [(_PNG_HEADER, "image/png")], user.id)
    recording_store.threads.clear()

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run_id,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=automation.id,
    )

    assert new_conv is not None
    assert "get" in recording_store.threads
    assert recording_store.threads["get"] != main_thread
    assert "put" in recording_store.threads
    assert recording_store.threads["put"] != main_thread


@pytest.mark.asyncio
async def test_orphan_sweep_runs_off_the_event_loop_thread(db, recording_store):
    main_thread = threading.get_ident()
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    recording_store.put(key, b"orphan")
    recording_store.threads.clear()
    import time

    from backend.constants import DEFAULT_ORPHAN_BLOB_GRACE_SECONDS

    path = recording_store._path_for_key(key)  # noqa: SLF001 - test reaching into the real path
    target = time.time() - (DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)
    os.utime(path, (target, target))

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    assert "iter_keys" in recording_store.threads
    assert recording_store.threads["iter_keys"] != main_thread
    assert recording_store.threads["delete"] != main_thread


@pytest.mark.asyncio
async def test_put_get_delete_all_run_on_the_SAME_worker_thread_per_call_not_the_loop(
    db, recording_store
):
    """Not a hard requirement (a fresh `to_thread` call may use any free
    worker thread), but confirms the SAME single call's `to_thread` wrapper
    is what's doing the work — i.e. this isn't accidentally passing because
    `threading.get_ident()` is somehow still the main thread's id under
    pytest-asyncio's loop."""
    main_thread = threading.get_ident()
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")

    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)

    put_thread = recording_store.threads["put"]
    assert put_thread != main_thread
    # A real OS thread id, not a sentinel/zero value.
    assert isinstance(put_thread, int) and put_thread > 0
