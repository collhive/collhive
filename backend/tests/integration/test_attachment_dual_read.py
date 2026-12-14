"""``get_conversation_detail``'s attachment dual-read, and the write path's
"record what the store returned" contract.

``backend.services.conversations.get_conversation_detail`` resolves each
attachment's ``BlobStore`` from the ROW's own ``storage_backend`` column,
never the process-wide ``BLOB_STORE`` setting — see that module's inline
comment and ``backend/storage/__init__.py``'s ``get_blob_store_for_backend``
docstring for why. Because the `row=` seam moved out of
the `BlobStore` Protocol, a `postgres` row is the ONE exception: it is
read directly off `row.data`, with `get_blob_store_for_backend` never
consulted at all (`PostgresBlobStore` doesn't implement the honest,
row-less Protocol — it has no independent key->bytes location to call it
for). `test_a_postgres_row_is_read_directly_off_the_row_never_via_the_store`
below proves exactly that; `test_dual_read_still_resolves_filesystem_for_an_ordinary_row`
is the postgres control case, updated for the write-default flip
(a fresh write now lands on `filesystem`, not `postgres`).

**Both of the tests below were vacuous.**
Every row the original write path could produce was ``postgres`` (no
other backend existed then), so a dual-read test built only from real writes proves
nothing about whether the row's column is actually read: hardcoding
``StorageBackend.POSTGRES`` at either the read call site
(``conversations.py``) or the write call site
(``_conversations_persistence.py``) left the ORIGINAL versions of
these two tests green. Fixed the same way in both:

  - **Dual-read** (`test_dual_read_...`): insert a row directly with
    ``storage_backend='s3'`` — migration 0101's completed CHECK
    already accepts exactly that shape — and assert the spy is
    called with `StorageBackend.S3`, which a hardcoded `POSTGRES` call
    site cannot produce.
  - **Write path** (`test_write_path_...`): fake a `filesystem` backend
    whose `put()` returns a real key (unlike `PostgresBlobStore.put()`,
    which always returns `None`), and assert the row's `object_key`
    actually got that return value — dropping the `attachment.object_key
    = store.put(...)` assignment (replacing it with a bare `store.put(...)`)
    leaves this fake backend's key un-recorded and the assertion fails.
"""

import base64
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.services._conversations_persistence as persistence_module
import backend.services.conversations as conversations_module
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StorageBackend,
)
from backend.db.models.conversations import Conversation, MessageAttachment
from backend.db.models.identity import User
from backend.services._conversations_crypto import encrypt_attachment_data
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.services.conversations import get_conversation_detail
from backend.storage import build_object_key
from backend.storage.postgres import PostgresBlobStore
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


class _RaisingStore:
    """Every method raises — used where a test asserts a method must NOT
    be called at all."""

    def put(self, key, data, *, row=None):
        raise AssertionError("put() should not be called here")

    def get(self, key, *, row=None):
        raise AssertionError("get() should not be called here")

    def delete(self, key, *, row=None):
        raise AssertionError("delete() should not be called here")

    def exists(self, key, *, row=None):
        raise AssertionError("exists() should not be called here")


# ===========================================================================
# Plain round trip — still works end to end through the store, not just
# the lower-level persist_message_attachments/decrypt_attachment_data pair
# other files already cover.
# ===========================================================================


@pytest.mark.asyncio
async def test_get_conversation_detail_round_trips_the_image_through_the_store(db):
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)

    detail = await get_conversation_detail(user.id, conv.id)

    assert len(detail.messages) == 1
    images = detail.messages[0].images
    assert len(images) == 1
    assert base64.b64decode(images[0].data) == _PNG_HEADER
    assert images[0].media_type == "image/png"


# ===========================================================================
# Dual-read is non-vacuous: a genuinely
# non-postgres row, spied, must resolve THAT backend — not one a
# hardcoded call site could also satisfy.
# ===========================================================================


@pytest.mark.asyncio
async def test_dual_read_resolves_the_store_from_a_genuinely_non_postgres_row(db, monkeypatch):
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with a non-postgres attachment")

    # Migration 0101's completed row contract accepts
    # exactly this shape: non-postgres backend, NULL data, non-empty
    # object_key. Not reachable through this module's own write path (it
    # only writes postgres rows) — inserted directly to exercise the read
    # path against a row no hardcoded-POSTGRES call site could satisfy.
    ciphertext = await encrypt_attachment_data(db, _PNG_HEADER, user.id)
    fake_key = "fake/s3/key"
    att = MessageAttachment(
        message_id=msg.id,
        media_type="image/png",
        data=None,
        byte_size=len(_PNG_HEADER),
        storage_backend="s3",
        object_key=fake_key,
    )
    db.add(att)
    await db.flush()

    calls: list[StorageBackend] = []

    class _FakeS3Store(_RaisingStore):
        def get(self, key, *, row=None):
            assert key == fake_key
            return ciphertext

    def _spy(backend: StorageBackend):
        calls.append(backend)
        return _FakeS3Store()

    monkeypatch.setattr(conversations_module, "get_blob_store_for_backend", _spy)

    detail = await get_conversation_detail(user.id, conv.id)

    assert calls == [StorageBackend.S3], (
        f"expected the dual-read to resolve StorageBackend.S3 (the ROW's own value), "
        f"got {calls} — a hardcoded POSTGRES call site cannot reach this row at all"
    )
    assert base64.b64decode(detail.messages[0].images[0].data) == _PNG_HEADER


@pytest.mark.asyncio
async def test_dual_read_still_resolves_filesystem_for_an_ordinary_row(db, monkeypatch):
    """The control case: an ordinary (real, freshly-written) row still
    resolves `StorageBackend.FILESYSTEM` — the write default
    the dual-read isn't ALWAYS returning whatever the spy
    was last called with, it's genuinely per-row. Delegates to the real
    `get_blob_store_for_backend` so the store it returns still works."""
    from backend.storage import get_blob_store_for_backend as real_get_blob_store_for_backend

    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)

    calls: list[StorageBackend] = []

    def _spy(backend: StorageBackend):
        calls.append(backend)
        return real_get_blob_store_for_backend(backend)

    monkeypatch.setattr(conversations_module, "get_blob_store_for_backend", _spy)

    detail = await get_conversation_detail(user.id, conv.id)

    assert calls == [StorageBackend.FILESYSTEM]
    assert base64.b64decode(detail.messages[0].images[0].data) == _PNG_HEADER


@pytest.mark.asyncio
async def test_a_postgres_row_is_read_directly_off_the_row_never_via_the_store(db, monkeypatch):
    """`PostgresBlobStore`
    does not implement the honest, row-less `BlobStore` Protocol at all —
    a row still marked `storage_backend='postgres'` (exactly what every
    attachment written before this release looks like) is read directly
    off `row.data`, and `get_blob_store_for_backend` must NEVER be called
    for it."""
    from backend.services._conversations_crypto import encrypt_attachment_data

    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")
    encrypted = await encrypt_attachment_data(db, _PNG_HEADER, user.id)
    att = MessageAttachment(
        message_id=msg.id,
        media_type="image/png",
        data=encrypted,
        byte_size=len(_PNG_HEADER),
        storage_backend="postgres",
        object_key=None,
    )
    db.add(att)
    await db.flush()

    calls: list[StorageBackend] = []
    real_store = PostgresBlobStore()

    def _spy(backend: StorageBackend):
        calls.append(backend)
        return real_store

    monkeypatch.setattr(conversations_module, "get_blob_store_for_backend", _spy)

    detail = await get_conversation_detail(user.id, conv.id)

    assert calls == [], "a postgres row must be read directly off row.data, never via the store"
    assert base64.b64decode(detail.messages[0].images[0].data) == _PNG_HEADER


# ===========================================================================
# Write path's "record what the store returned" contract is non-vacuous
#: a fake backend whose put() returns a REAL key
# (unlike PostgresBlobStore, which always returns None) must have that key
# actually land in object_key.
# ===========================================================================


@pytest.mark.asyncio
async def test_write_path_records_the_stores_returned_object_key(db, monkeypatch):
    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello with image")

    class _FakeFilesystemStore(_RaisingStore):
        """Simulates a REAL object-store backend: put() does NOT touch
        `row.data` (unlike PostgresBlobStore) and returns the key it was
        given, exactly like a filesystem/S3 backend's put() would."""

        def put(self, key, data, *, row=None):
            return key

    monkeypatch.setattr(persistence_module, "resolve_blob_store", lambda: StorageBackend.FILESYSTEM)
    monkeypatch.setattr(
        persistence_module,
        "get_blob_store_for_backend",
        lambda backend: _FakeFilesystemStore(),
    )

    attachments = await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)

    assert len(attachments) == 1
    att = attachments[0]
    assert att.storage_backend == "filesystem"
    assert att.data is None
    assert att.object_key == build_object_key(user.id, att.id), (
        "dropping the `attachment.object_key = store.put(...)` assignment (replacing it "
        "with a bare `store.put(...)`) would leave object_key None here, not the key this "
        "fake backend actually returned"
    )

    # The CHECK constraint itself validates the result for free: a
    # filesystem row with data=None and a real, non-empty object_key is
    # exactly the shape migration 0101 requires.
    await db.flush()


# ===========================================================================
# A missing blob file must not 500 the whole conversation
# ===========================================================================


@pytest.mark.asyncio
async def test_a_missing_attachment_file_is_skipped_not_a_500_for_the_whole_conversation(
    db, caplog
):
    """Before this fix, `FilesystemBlobStore.get`'s `FileNotFoundError` for
    ONE missing attachment (a partial restore, a mount that never came up,
    a file the orphan sweep removed after a mismatched restore) propagated
    straight out of `get_conversation_detail`'s per-attachment loop with no
    guard — taking the WHOLE conversation down, every message's TEXT
    included, even though nothing is wrong with the text. Two messages,
    two attachments: delete only the SECOND attachment's file directly
    (bypassing the store, simulating an operator-visible on-disk gap) and
    assert the conversation still comes back with both messages' text and
    the FIRST attachment intact — only the missing one is silently
    dropped, with one WARNING naming it."""
    import logging

    user = await _make_role_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()

    msg1 = await persist_user_message(db, conv, "first message with an image")
    await persist_message_attachments(db, msg1, [(_PNG_HEADER, "image/png")], user.id)
    msg2 = await persist_user_message(db, conv, "second message with an image")
    atts2 = await persist_message_attachments(db, msg2, [(_PNG_HEADER, "image/webp")], user.id)

    # Delete the SECOND attachment's file directly off disk (not through
    # the store's own delete() — this simulates the gap being a missing
    # file the row doesn't know about yet, not a normal delete).
    from backend.db.constants import StorageBackend as _SB
    from backend.storage import get_blob_store_for_backend as _get_store

    missing_att = atts2[0]
    store = _get_store(_SB(missing_att.storage_backend))
    store.delete(missing_att.object_key)

    with caplog.at_level(logging.WARNING):
        detail = await get_conversation_detail(user.id, conv.id)

    assert len(detail.messages) == 2, "both messages' TEXT must still come back"
    assert detail.messages[0].content == "first message with an image"
    assert detail.messages[1].content == "second message with an image"
    assert len(detail.messages[0].images) == 1, "the FIRST (still-present) attachment survives"
    assert base64.b64decode(detail.messages[0].images[0].data) == _PNG_HEADER
    assert detail.messages[1].images == [], "the missing attachment is dropped, not a crash"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "Attachment read failed" in r.getMessage() and str(missing_att.id) in r.getMessage()
        for r in warnings
    )
