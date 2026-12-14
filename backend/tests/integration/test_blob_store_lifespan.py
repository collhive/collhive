"""`BLOB_STORE` boot-time validation in `backend/main.py`'s lifespan.

Mirrors `test_process_roles_lifespan.py`'s "invalid PROCESS_ROLE refuses to
start" test exactly, one env var over: `_check_blob_store()` runs
immediately after `_check_process_role()`, still before the startup DB
probe, so no `default_engine` fixture (DB engine patching) is needed here
either — same reasoning as that file's own comment on why its invalid-role
test skips it.
"""

from __future__ import annotations

import logging
import os

import pytest
from fastapi import FastAPI

import backend.main as main
import backend.worker as worker
from backend.constants import ENV_BLOB_DIR, ENV_BLOB_STORE
from backend.storage import reset_blob_store_cache


@pytest.fixture(autouse=True)
def _clear_blob_store_cache():
    """`get_blob_store()` memoizes its resolved instance for the process —
    without clearing it between tests, whichever test runs first would
    permanently decide what every later test in this file (or this whole
    suite run) observes."""
    reset_blob_store_cache()
    yield
    reset_blob_store_cache()


@pytest.fixture(autouse=True)
def _fake_hard_exit(monkeypatch):
    def _raise(code):
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", _raise)


@pytest.mark.asyncio
async def test_invalid_blob_store_refuses_to_start(monkeypatch, caplog):
    """One CRITICAL line, then a hard exit — runs BEFORE the DB probe (no
    `default_engine` fixture needed; using one would hide a regression
    that made this check run too late)."""
    monkeypatch.setenv(ENV_BLOB_STORE, "not-a-real-backend")

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert ENV_BLOB_STORE in critical_records[0].getMessage()
    assert "not-a-real-backend" in critical_records[0].getMessage()


@pytest.mark.asyncio
async def test_recognized_but_unimplemented_blob_store_refuses_to_start(monkeypatch, caplog):
    """`s3` is a real `StorageBackend` value (the migration's CHECK already
    accepts it) but has no `BlobStore` implementation yet (a future backend) —
    booting with it set must refuse just as loudly as a nonsense value,
    not silently fall back to `filesystem`."""
    monkeypatch.setenv(ENV_BLOB_STORE, "s3")

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert "s3" in critical_records[0].getMessage()


@pytest.mark.asyncio
async def test_postgres_blob_store_refuses_to_start(monkeypatch, caplog):
    """'postgres' is no longer a valid WRITE backend
    ('transition dropped': no migration CLI, no background mover). Booting
    with it set must refuse just as loudly, one CRITICAL line naming the
    change, not silently fall back to `filesystem`."""
    monkeypatch.setenv(ENV_BLOB_STORE, "postgres")

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    message = critical_records[0].getMessage()
    assert "postgres" in message
    assert "no longer a valid write backend" in message


@pytest.mark.asyncio
async def test_unwritable_blob_dir_refuses_to_start_with_the_chown_hint_not_the_wrong_message(
    monkeypatch, caplog, tmp_path
):
    """The boot boundary for the specific case
    that was broken: an unwritable (but recognized, real) `filesystem`
    backend used to have its own `BlobStoreConfigError` (path, uid/gid,
    `chown` hint) silently discarded and replaced by `get_blob_store()`'s
    "no BlobStore implementation yet" wording — which is not just unhelpful
    but ACTIVELY WRONG (the backend is `filesystem`, which is already
    implemented; the operator would be told to set `BLOB_STORE=filesystem`,
    which it already is). Drives the REAL `main.lifespan` boot boundary,
    not just the store constructor (`test_storage.py` already covers that
    half) — this is the only place the old bug actually manifested.
    """
    os.chmod(tmp_path, 0o500)
    try:
        monkeypatch.setenv(ENV_BLOB_STORE, "filesystem")
        monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))

        app = FastAPI()
        with caplog.at_level(logging.CRITICAL):
            with pytest.raises(SystemExit):
                async with main.lifespan(app):
                    pass  # pragma: no cover - must never be reached

        critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
        assert len(critical_records) == 1
        message = critical_records[0].getMessage()
        assert str(tmp_path) in message
        assert "chown" in message
        assert "not writable" in message
        assert "no BlobStore implementation" not in message
        assert "no longer a valid write backend" not in message
    finally:
        os.chmod(tmp_path, 0o700)


def test_worker_unwritable_blob_dir_refuses_to_start_with_the_chown_hint(
    monkeypatch, caplog, tmp_path
):
    """Same boundary, the OTHER entrypoint — `backend/worker.py`'s own `_check_blob_store()`, called
    unconditionally at module import time in production, called directly
    here (importing `backend.worker` a second time would be a no-op — the
    module is already loaded — so the function itself is the thing to
    drive, exactly like `main._check_blob_store()` above)."""
    os.chmod(tmp_path, 0o500)
    try:
        monkeypatch.setenv(ENV_BLOB_STORE, "filesystem")
        monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))

        def _raise(code):
            raise SystemExit(code)

        monkeypatch.setattr(worker.os, "_exit", _raise)

        with caplog.at_level(logging.CRITICAL):
            with pytest.raises(SystemExit):
                worker._check_blob_store()

        critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
        assert len(critical_records) == 1
        message = critical_records[0].getMessage()
        assert str(tmp_path) in message
        assert "chown" in message
        assert "not writable" in message
        assert "no BlobStore implementation" not in message
    finally:
        os.chmod(tmp_path, 0o700)


def test_filesystem_blob_store_with_a_writable_dir_passes_the_check(monkeypatch, caplog, tmp_path):
    """The positive case, at the same boundary the two refusal tests above
    exercise: `filesystem` (the default) with a writable `BLOB_DIR`
    must NOT trip `_check_blob_store()` at all. Calls the check function
    directly (it's synchronous, no DB, no app) rather than driving the
    whole `main.lifespan` — that full-boot path is covered end to end by
    `test_process_roles_lifespan.py`/`test_lifespan_shutdown_drain.py`
    against a real test database; this file's own job is just the
    BLOB_STORE boundary, and the two refusal tests above already drive it
    through the real `lifespan` context because a REFUSAL exits before any
    DB is ever touched — a SUCCESS keeps going into `seed_all()` and the DB
    probe, which would need the same heavy `default_engine`/`seed_all`
    stubbing those other files already carry, for no additional coverage
    of what this file actually tests.
    """
    from backend.storage.filesystem import FilesystemBlobStore

    monkeypatch.setenv(ENV_BLOB_STORE, "filesystem")
    monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))

    with caplog.at_level(logging.CRITICAL):
        store = main._check_blob_store()

    assert isinstance(store, FilesystemBlobStore)
    assert store.root == tmp_path
    assert [r for r in caplog.records if r.levelno == logging.CRITICAL] == []
