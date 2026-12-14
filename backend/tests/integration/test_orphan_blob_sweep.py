"""The daily orphan-blob sweep.

Target: ``backend.services.attachment_blob_sweep.sweep_orphan_attachment_blobs()``
— the loop that calls it once a day
(``backend.housekeeping._orphan_blob_sweep``) is a thin
``while True: sleep; call`` wrapper with no branching of its own, same
posture ``test_conversation_reaper.py`` documents for its own loop.

Every test here uses a REAL ``FilesystemBlobStore`` rooted at a fake,
per-test ``tmp_path`` (never the real ``BLOB_DIR``/``/data/blobs``). Ages are
simulated with ``os.utime`` on the real file, not by sleeping.

Covers:
  1. A file with no owning row, older than the grace period -> deleted,
     counted.
  2. A file with no owning row, YOUNGER than the grace period -> survives
     (the race this grace period exists to avoid).
  3. A file WITH an owning row (even ancient) -> survives regardless of age.
  4. A ``postgres``-backend row's key (never actually on this filesystem,
     but exercising the "known key" set correctly) doesn't interfere.
  5. A per-file delete failure is logged at WARNING and does not stop the
     sweep from removing every OTHER eligible orphan, nor from returning
     the correct count of what it actually removed.
  6. The grace period is configurable via ``ORPHAN_BLOB_GRACE_SECONDS``.
  7. Nothing to sweep (empty root, or a root that doesn't exist yet)
     returns 0 without raising.
"""

from __future__ import annotations

import os
import time
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import DEFAULT_ORPHAN_BLOB_GRACE_SECONDS, ENV_ORPHAN_BLOB_GRACE_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StorageBackend,
)
from backend.db.models.conversations import Conversation, MessageAttachment
from backend.db.models.identity import User
from backend.services._conversations_persistence import persist_user_message
from backend.services.attachment_blob_sweep import sweep_orphan_attachment_blobs
from backend.storage import build_object_key, get_blob_store_for_backend
from backend.tests.integration.conftest import _current_test_session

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


async def _make_attachment_row(
    db: AsyncSession,
    user: User,
    *,
    object_key: str | None,
    storage_backend: str = "filesystem",
) -> MessageAttachment:
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = await persist_user_message(db, conv, "hello")
    # Migration 0101's completed row contract:
    # a postgres row must have real bytes AND object_key=NULL; every other
    # backend must have data=NULL and a real, non-empty object_key.
    if storage_backend == "postgres":
        data, object_key = b"some-ciphertext", None
    else:
        data = None
    att = MessageAttachment(
        message_id=msg.id,
        media_type="image/png",
        data=data,
        byte_size=1,
        storage_backend=storage_backend,
        object_key=object_key,
    )
    db.add(att)
    await db.flush()
    return att


def _age_file(store, key: str, age_seconds: float) -> None:
    """Set the file at `key`'s mtime to `age_seconds` in the past."""
    path = store._path_for_key(key)  # noqa: SLF001 - test reaching into the real path
    target = time.time() - age_seconds
    os.utime(path, (target, target))


@pytest.fixture(autouse=True)
def _blob_dir(tmp_path, monkeypatch):
    from backend.constants import ENV_BLOB_DIR
    from backend.storage import reset_blob_store_cache

    monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))
    reset_blob_store_cache()
    yield tmp_path
    reset_blob_store_cache()


@pytest.mark.asyncio
async def test_orphan_older_than_grace_period_is_deleted(db, _blob_dir):
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(key, b"orphan")
    _age_file(store, key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    assert store.exists(key) is False


@pytest.mark.asyncio
async def test_orphan_younger_than_grace_period_survives(db, _blob_dir):
    """The race this grace period exists to avoid: a file written moments
    ago (e.g. mid-upload, row not committed/visible yet) must not be swept."""
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(key, b"just-written")
    # No _age_file call — mtime is "now", well inside the grace window.

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 0
    assert store.exists(key) is True


@pytest.mark.asyncio
async def test_file_with_an_owning_row_survives_regardless_of_age(db, _blob_dir):
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    user = await _make_role_user(db)
    user_id = user.id
    attachment_id = uuid.uuid4()
    key = build_object_key(user_id, attachment_id)
    store.put(key, b"payload")
    await _make_attachment_row(db, user, object_key=key)
    await db.commit()  # the sweep reads through its OWN session/connection
    _age_file(store, key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS * 10)  # ancient

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 0
    assert store.exists(key) is True


@pytest.mark.asyncio
async def test_postgres_backend_rows_do_not_interfere(db, _blob_dir):
    """A `postgres`-backend row's `object_key` (real production rows before
    this release carry `object_key=None`, but this proves the sweep's own
    "known keys" query is correctly scoped to `storage_backend='filesystem'`
    even if a stray non-NULL value ever showed up on a postgres row) must
    never suppress deleting an actual filesystem orphan that happens to
    share... nothing, since keys are UUID-unique — this is really just
    proving the sweep still runs correctly with unrelated rows present."""
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    user = await _make_role_user(db)
    await _make_attachment_row(db, user, object_key="not-a-real-key", storage_backend="postgres")
    await db.commit()

    orphan_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(orphan_key, b"orphan")
    _age_file(store, orphan_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    assert store.exists(orphan_key) is False


@pytest.mark.asyncio
async def test_a_delete_failure_is_logged_and_does_not_stop_the_sweep(db, _blob_dir, caplog):
    import logging

    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    bad_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    good_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(bad_key, b"orphan-bad")
    store.put(good_key, b"orphan-good")
    _age_file(store, bad_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)
    _age_file(store, good_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    real_delete = store.delete

    def _flaky_delete(key: str) -> None:
        if key == bad_key:
            raise OSError("simulated delete failure")
        real_delete(key)

    store.delete = _flaky_delete  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        removed = await sweep_orphan_attachment_blobs()

    assert removed == 1  # only good_key
    assert store.exists(good_key) is False
    # bad_key's file is untouched (delete failed) — still there.
    assert store._path_for_key(bad_key).exists()  # noqa: SLF001
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("failed to delete" in r.getMessage() for r in warnings)


@pytest.mark.asyncio
async def test_grace_period_is_configurable(db, _blob_dir, monkeypatch):
    monkeypatch.setenv(ENV_ORPHAN_BLOB_GRACE_SECONDS, "5")
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(key, b"orphan")
    _age_file(store, key, 10)  # older than the shortened 5s grace period

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    assert store.exists(key) is False


@pytest.mark.asyncio
async def test_empty_root_returns_zero(db, _blob_dir):
    removed = await sweep_orphan_attachment_blobs()
    assert removed == 0


@pytest.mark.asyncio
async def test_returns_count_matching_multiple_orphans(db, _blob_dir):
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    keys = [build_object_key(uuid.uuid4(), uuid.uuid4()) for _ in range(4)]
    for key in keys:
        store.put(key, b"orphan")
        _age_file(store, key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 100)

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 4
    for key in keys:
        assert store.exists(key) is False


# ===========================================================================
# Symlink resilience.tmp reclaim, bad grace value
# ===========================================================================


@pytest.mark.asyncio
async def test_a_symlinked_directory_does_not_abort_the_whole_sweep(db, _blob_dir):
    """A symlinked `{user_id}/` planted
    inside the root used to make `iter_keys` yield keys that
    `_path_for_key` then rejected as resolving outside the root, raising
    `InvalidObjectKeyError` (not `FileNotFoundError`) from INSIDE the
    sweep's per-key loop — which escaped this function entirely and
    aborted the whole sweep, every day, for as long as the symlink
    existed. A genuine orphan alongside the symlink must still be swept."""
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    orphan_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(orphan_key, b"orphan")
    _age_file(store, orphan_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    outside = _blob_dir.parent / f"outside-{uuid.uuid4()}"
    outside.mkdir()
    (outside / "ab").mkdir()
    (outside / "ab" / str(uuid.uuid4())).write_bytes(b"victim")
    (_blob_dir / str(uuid.uuid4())).symlink_to(outside, target_is_directory=True)

    removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    assert store.exists(orphan_key) is False


@pytest.mark.asyncio
async def test_reclaims_a_stale_tmp_file_past_the_grace_period(db, _blob_dir):
    """A `.tmp` file left behind by a hard-killed `put()` is
    reclaimed once it's older than the grace period, rather than being
    warned about on every single sweep forever."""
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    user_id, attachment_id = uuid.uuid4(), uuid.uuid4()
    key = build_object_key(user_id, attachment_id)
    path = store._path_for_key(key)  # noqa: SLF001 - test setup only
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.parent / f".{attachment_id}.abcd.tmp"
    tmp_file.write_bytes(b"partial")
    target = time.time() - (DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)
    os.utime(tmp_file, (target, target))

    await sweep_orphan_attachment_blobs()

    assert not tmp_file.exists()


@pytest.mark.asyncio
async def test_does_not_reclaim_a_tmp_file_younger_than_the_grace_period(db, _blob_dir):
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    user_id, attachment_id = uuid.uuid4(), uuid.uuid4()
    key = build_object_key(user_id, attachment_id)
    path = store._path_for_key(key)  # noqa: SLF001 - test setup only
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.parent / f".{attachment_id}.abcd.tmp"
    tmp_file.write_bytes(b"partial")
    # No os.utime call — mtime is "now", well inside the grace window.

    await sweep_orphan_attachment_blobs()

    assert tmp_file.exists()


@pytest.mark.asyncio
async def test_a_bad_grace_period_value_falls_back_to_the_default_with_a_warning(
    db, _blob_dir, monkeypatch, caplog
):
    """A typo'd ORPHAN_BLOB_GRACE_SECONDS (e.g. '24h') must not
    crash the sweep coroutine — every prior sweep tick a bare `int()` would
    have raised ValueError, silently disabling the sweep forever (swallowed
    by `_orphan_blob_sweep`'s own `except Exception`)."""
    import logging

    monkeypatch.setenv(ENV_ORPHAN_BLOB_GRACE_SECONDS, "24h")
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(key, b"orphan")
    _age_file(store, key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    with caplog.at_level(logging.WARNING):
        removed = await sweep_orphan_attachment_blobs()

    assert removed == 1  # fell back to the real default, which this file is older than
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("24h" in r.getMessage() and "default" in r.getMessage() for r in warnings)


@pytest.mark.asyncio
async def test_a_deleted_orphan_is_logged_at_warning_with_the_count(db, _blob_dir, caplog):
    """Raised from INFO to WARNING specifically when the sweep
    deletes anything — the only visible trace of an otherwise-silent
    destructive sweep (e.g. following a DB restore older than the blob
    directory — see DEPLOYMENT.md's restore-section warning)."""
    import logging

    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(key, b"orphan")
    _age_file(store, key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    with caplog.at_level(logging.WARNING):
        removed = await sweep_orphan_attachment_blobs()

    assert removed == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("removed 1" in r.getMessage() for r in warnings)


@pytest.mark.asyncio
async def test_an_unexpected_error_on_one_key_does_not_abort_the_rest_of_the_sweep(
    db, _blob_dir, caplog
):
    """The per-key `except Exception` guard was
    otherwise only exercised via the symlink repro test above, which
    couples it to `_path_for_key`'s own resolve check — this isolates the
    guard directly and makes it non-vacuous. One key's `mtime()` call
    raises a totally unrelated, unexpected error (neither
    `FileNotFoundError` nor anything a symlink would ever produce); the
    sweep must still remove every OTHER eligible orphan rather than
    aborting, and must never even reach `delete()` for the bad key
    (`mtime()` raised first)."""
    import logging

    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    bad_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    good_key = build_object_key(uuid.uuid4(), uuid.uuid4())
    store.put(bad_key, b"orphan-bad")
    store.put(good_key, b"orphan-good")
    _age_file(store, bad_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)
    _age_file(store, good_key, DEFAULT_ORPHAN_BLOB_GRACE_SECONDS + 3600)

    real_mtime = store.mtime

    def _flaky_mtime(key: str) -> float:
        if key == bad_key:
            raise RuntimeError("simulated unexpected corruption")
        return real_mtime(key)

    store.mtime = _flaky_mtime

    with caplog.at_level(logging.WARNING):
        removed = await sweep_orphan_attachment_blobs()

    assert removed == 1, "only the GOOD key should be removed"
    assert store.exists(good_key) is False
    assert store.exists(bad_key) is True, "delete() must never be reached for the bad key"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "skipping unresolvable key" in r.getMessage() and bad_key in r.getMessage()
        for r in warnings
    )
