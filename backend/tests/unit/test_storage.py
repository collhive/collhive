"""`backend/storage/` — the `BlobStore` interface.

Pure unit tests — nothing here touches a real database (`PostgresBlobStore`
never imports `sqlalchemy`; it mutates whatever `row` object it's handed,
which these tests fake). `FilesystemBlobStore` touches a real filesystem,
but only under a per-test `tmp_path` — never `/data/blobs`.

Groups:

  - `resolve_blob_store`/`get_blob_store`/`get_blob_store_for_backend`:
    parsing, validation, caching, and the "unknown/unimplemented value
    refuses to boot" behaviour (incl. the "`postgres` is no longer a valid
    WRITE backend") — mirrors `backend/tests/unit/test_process_role.py`'s
    shape for `resolve_process_roles`.
  - A **protocol conformance suite**, parametrized over
    `_BACKENDS_UNDER_TEST` — only `StorageBackend.FILESYSTEM` today.
    `PostgresBlobStore` does NOT implement the honest `BlobStore` Protocol
    (no `row=`) and is deliberately excluded from
    this generic loop; its own row-based behaviour has its own dedicated
    section below, unchanged in shape. A future S3 backend adds
    its own entry to `_BACKENDS_UNDER_TEST` (and, if it needs anything
    beyond a bare `FilesystemBlobStore`-style root, its own case in
    `_target_for`) rather than writing a parallel suite.
  - `FilesystemBlobStore`-specific: key validation (rejecting `..`,
    absolute paths, a non-UUID/non-two-hex-shard segment), permissions
    (`0600` files, `0700` dirs), atomic writes (a crash mid-`os.replace`
    leaves no corrupt file), and concurrent puts of different keys.
"""

from __future__ import annotations

import os
import stat
import uuid
from unittest.mock import patch

import pytest

from backend.constants import DEFAULT_BLOB_STORE, ENV_BLOB_DIR, ENV_BLOB_STORE
from backend.db.constants import StorageBackend
from backend.storage import (
    BlobStore,
    BlobStoreConfigError,
    BlobStoreUnimplementedError,
    build_object_key,
    get_blob_store,
    get_blob_store_for_backend,
    reset_blob_store_cache,
    resolve_blob_store,
)
from backend.storage.filesystem import FilesystemBlobStore, InvalidObjectKeyError
from backend.storage.postgres import PostgresBlobStore

# ---------------------------------------------------------------------------
# Always clear the memoized store cache, and point BLOB_DIR at a fresh
# tmp_path — resolve_blob_store/get_blob_store are process-lifetime caches
# by design, but each test wants a fresh read AND a fresh root (so no test
# in this file ever touches the real DEFAULT_BLOB_DIR, "/data/blobs").
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_cache_and_blob_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))
    reset_blob_store_cache()
    yield
    reset_blob_store_cache()


# ===========================================================================
# resolve_blob_store — pure parsing/validation
# ===========================================================================


def test_default_is_filesystem_with_no_args():
    assert resolve_blob_store(None) == StorageBackend.FILESYSTEM


def test_default_constant_is_filesystem():
    """The DEFAULT_BLOB_STORE constant itself must actually be 'filesystem'
    (flipped from the original 'postgres') — catches a drift
    between the constant and what resolve_blob_store falls back to if
    someone edits one but not the other."""
    assert DEFAULT_BLOB_STORE == "filesystem"


def test_explicit_value_wins():
    assert resolve_blob_store("s3") == StorageBackend.S3


def test_whitespace_and_case_insensitive():
    assert resolve_blob_store("  Filesystem \n") == StorageBackend.FILESYSTEM
    assert resolve_blob_store("S3") == StorageBackend.S3


def test_invalid_value_raises_clear_error():
    with pytest.raises(BlobStoreConfigError) as exc_info:
        resolve_blob_store("bogus")
    message = str(exc_info.value)
    assert ENV_BLOB_STORE in message
    assert "bogus" in message
    assert "postgres" in message and "filesystem" in message and "s3" in message


def test_env_reads_default_env_var(monkeypatch):
    monkeypatch.delenv(ENV_BLOB_STORE, raising=False)
    assert resolve_blob_store() == StorageBackend.FILESYSTEM


def test_env_reads_explicit_env_var(monkeypatch):
    monkeypatch.setenv(ENV_BLOB_STORE, "postgres")
    assert resolve_blob_store() == StorageBackend.POSTGRES


def test_env_invalid_value_raises(monkeypatch):
    monkeypatch.setenv(ENV_BLOB_STORE, "not-a-real-backend")
    with pytest.raises(BlobStoreConfigError, match="not-a-real-backend"):
        resolve_blob_store()


# ===========================================================================
# build_object_key — the shared, sharded key layout every backend uses
# ===========================================================================


def test_build_object_key_shape():
    user_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    attachment_id = uuid.UUID("abcdef12-3456-7890-abcd-ef1234567890")

    key = build_object_key(user_id, attachment_id)

    assert key == f"{user_id}/ab/{attachment_id}"


def test_build_object_key_shard_is_first_two_hex_chars_of_attachment_id():
    user_id = uuid.uuid4()
    attachment_id = uuid.uuid4()

    key = build_object_key(user_id, attachment_id)
    parts = key.split("/")

    assert len(parts) == 3
    assert parts[0] == str(user_id)
    assert parts[1] == attachment_id.hex[:2]
    assert parts[2] == str(attachment_id)


def test_build_object_key_shard_is_lowercase():
    """UUID string/hex representations are always lowercase already, but
    pin it explicitly since the whole point of the shard is a predictable,
    case-consistent directory name on a real filesystem/object-store
    backend."""
    for _ in range(20):
        key = build_object_key(uuid.uuid4(), uuid.uuid4())
        shard = key.split("/")[1]
        assert shard == shard.lower()
        assert len(shard) == 2


def test_build_object_key_different_attachments_same_user_can_land_in_different_shards():
    """Not a hard guarantee for any two specific UUIDs (a real collision is
    possible and fine — that's what the shard directory is FOR), but with
    enough random attachment ids for one user, more than one shard value
    must appear, or the sharding isn't doing anything."""
    user_id = uuid.uuid4()
    shards = {build_object_key(user_id, uuid.uuid4()).split("/")[1] for _ in range(200)}
    assert len(shards) > 1


def test_build_object_key_rejects_a_non_uuid_user_id():
    """A bare string interpolation would let
    ``"../../etc"`` produce a path-traversal-shaped key with no error at
    all — the exact string."""
    with pytest.raises(TypeError):
        build_object_key("../../etc", uuid.uuid4())


def test_build_object_key_rejects_a_non_uuid_attachment_id():
    with pytest.raises(TypeError):
        build_object_key(uuid.uuid4(), "../../etc")


def test_build_object_key_rejects_a_uuid_shaped_string_not_a_real_uuid_instance():
    """A string that LOOKS like a UUID is still rejected — the check is
    `isinstance(x, UUID)`, not "does this parse as one", so a caller that
    forgot to convert a stringified id gets a loud TypeError rather than a
    silently-working key that happens to look right today."""
    real = uuid.uuid4()
    with pytest.raises(TypeError):
        build_object_key(str(real), real)


# ===========================================================================
# get_blob_store_for_backend — per-backend resolution + caching
# ===========================================================================


def test_get_blob_store_for_backend_postgres_returns_postgres_store():
    store = get_blob_store_for_backend(StorageBackend.POSTGRES)
    assert isinstance(store, PostgresBlobStore)


def test_get_blob_store_for_backend_filesystem_returns_filesystem_store(tmp_path):
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    assert isinstance(store, FilesystemBlobStore)
    assert store.root == tmp_path


def test_get_blob_store_for_backend_caches_the_same_instance():
    first = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    second = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    assert first is second


def test_get_blob_store_for_backend_unimplemented_refuses():
    """`s3` is a valid `StorageBackend` value (the migration's CHECK
    constraint already accepts it) but has no real implementation
    yet — resolving it must raise, not silently hand back something that
    looks like a working store. Specifically `BlobStoreUnimplementedError`
    — `get_blob_store()` narrows its catch to
    exactly this subclass, so a real backend's own `BlobStoreConfigError`
    (the base class) is never mistaken for this case."""
    with pytest.raises(BlobStoreUnimplementedError, match="s3"):
        get_blob_store_for_backend(StorageBackend.S3)


def test_reset_blob_store_cache_forces_re_resolution():
    first = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    reset_blob_store_cache()
    second = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
    assert first is not second


# ===========================================================================
# get_blob_store — the process-wide store for BLOB_STORE
# ===========================================================================


def test_get_blob_store_default_is_filesystem(monkeypatch):
    monkeypatch.delenv(ENV_BLOB_STORE, raising=False)
    assert isinstance(get_blob_store(), FilesystemBlobStore)


def test_get_blob_store_matches_get_blob_store_for_backend(monkeypatch):
    monkeypatch.delenv(ENV_BLOB_STORE, raising=False)
    assert get_blob_store() is get_blob_store_for_backend(StorageBackend.FILESYSTEM)


def test_get_blob_store_postgres_refuses_to_boot(monkeypatch):
    """'postgres' is no longer a valid WRITE backend
    ('transition dropped': no migration CLI, no background mover). The
    error must name the env var and point at the change, not just say
    'invalid'."""
    monkeypatch.setenv(ENV_BLOB_STORE, "postgres")
    with pytest.raises(BlobStoreConfigError, match="postgres") as exc_info:
        get_blob_store()
    message = str(exc_info.value)
    assert ENV_BLOB_STORE in message
    assert "no longer a valid write backend" in message


def test_get_blob_store_postgres_refuses_even_though_get_blob_store_for_backend_still_works(
    monkeypatch,
):
    """The refusal is specific to `get_blob_store()` (the WRITE-path
    resolver) — `get_blob_store_for_backend(POSTGRES)` (the dual-READ path)
    must keep working regardless, or every legacy attachment row becomes
    unreadable the moment an operator sets BLOB_STORE=postgres by mistake
    (which itself refuses to boot — but a stale cached store from before
    that misconfiguration, or a direct call, must not break reads)."""
    monkeypatch.setenv(ENV_BLOB_STORE, "postgres")
    with pytest.raises(BlobStoreConfigError):
        get_blob_store()
    assert isinstance(get_blob_store_for_backend(StorageBackend.POSTGRES), PostgresBlobStore)


def test_a_filesystem_backends_own_error_is_not_the_unimplemented_type(monkeypatch, tmp_path):
    """The whole point of the subclass: a REAL
    backend (`filesystem`) whose own constructor refuses (unwritable root)
    must surface a plain `BlobStoreConfigError`, never
    `BlobStoreUnimplementedError` — a caller that only catches the narrower
    subclass (exactly what `get_blob_store()` now does) must NOT catch
    this and rewrite it into "no implementation yet" wording."""
    import os

    os.chmod(tmp_path, 0o500)
    try:
        monkeypatch.setenv(ENV_BLOB_STORE, "filesystem")
        monkeypatch.setenv(ENV_BLOB_DIR, str(tmp_path))
        with pytest.raises(BlobStoreConfigError) as exc_info:
            get_blob_store()
        assert not isinstance(exc_info.value, BlobStoreUnimplementedError)
        assert "not writable" in str(exc_info.value)
        assert "chown" in str(exc_info.value)
    finally:
        os.chmod(tmp_path, 0o700)


def test_get_blob_store_unimplemented_backend_refuses_to_boot(monkeypatch):
    monkeypatch.setenv(ENV_BLOB_STORE, "s3")
    with pytest.raises(BlobStoreUnimplementedError, match="s3"):
        get_blob_store()


def test_get_blob_store_unimplemented_backend_error_names_the_env_var(monkeypatch):
    """The process-wide path's error must name
    BLOB_STORE — get_blob_store_for_backend's own message (used by the
    dual-read path too, where there IS no env var to name) says only
    `storage_backend=...`."""
    monkeypatch.setenv(ENV_BLOB_STORE, "s3")
    with pytest.raises(BlobStoreConfigError, match=ENV_BLOB_STORE):
        get_blob_store()


def test_get_blob_store_invalid_value_refuses_to_boot(monkeypatch):
    monkeypatch.setenv(ENV_BLOB_STORE, "bogus")
    with pytest.raises(BlobStoreConfigError, match="bogus"):
        get_blob_store()


# ===========================================================================
# Protocol conformance suite — parametrized over backends.
#
# Only StorageBackend.FILESYSTEM today — PostgresBlobStore does not
# implement the honest (no row=) BlobStore Protocol at all (see its own
# module docstring); its row-based behaviour is tested separately below,
# unchanged in shape. A future S3 backend adds itself here.
# ===========================================================================

_BACKENDS_UNDER_TEST = (StorageBackend.FILESYSTEM,)


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_put_then_get_round_trips(backend):
    store = get_blob_store_for_backend(backend)
    key = "11111111-1111-1111-1111-111111111111/ab/22222222-2222-2222-2222-222222222222"

    store.put(key, b"some-ciphertext-bytes")

    assert store.get(key) == b"some-ciphertext-bytes"


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_put_returns_the_key(backend):
    store = get_blob_store_for_backend(backend)
    key = "11111111-1111-1111-1111-111111111111/ab/33333333-3333-3333-3333-333333333333"

    assert store.put(key, b"payload") == key


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_exists_false_before_put_true_after(backend):
    store = get_blob_store_for_backend(backend)
    key = "22222222-2222-2222-2222-222222222222/ab/33333333-3333-3333-3333-333333333333"

    assert store.exists(key) is False

    store.put(key, b"payload")

    assert store.exists(key) is True


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_delete_is_idempotent(backend):
    """The delete-before-cascade call sites rely on this: deleting a key
    that was never written, or that has already been deleted, must never
    raise."""
    store = get_blob_store_for_backend(backend)
    key = "33333333-3333-3333-3333-333333333333/ab/44444444-4444-4444-4444-444444444444"

    store.delete(key)  # never written — must not raise
    store.put(key, b"payload")
    store.delete(key)  # first delete
    store.delete(key)  # second delete on the same key — still fine


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_get_missing_key_raises(backend):
    store = get_blob_store_for_backend(backend)
    key = "44444444-4444-4444-4444-444444444444/ab/55555555-5555-5555-5555-555555555555"

    with pytest.raises(Exception):  # noqa: B017, PT011 - backend-specific error type
        store.get(key)


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_iter_keys_lists_everything_put(backend):
    store = get_blob_store_for_backend(backend)
    keys = {build_object_key(uuid.uuid4(), uuid.uuid4()) for _ in range(5)}
    for key in keys:
        store.put(key, b"x")

    assert set(store.iter_keys()) == keys


@pytest.mark.parametrize("backend", _BACKENDS_UNDER_TEST)
def test_iter_keys_prefix_filters_to_one_user(backend):
    store = get_blob_store_for_backend(backend)
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    key_a = build_object_key(user_a, uuid.uuid4())
    key_b = build_object_key(user_b, uuid.uuid4())
    store.put(key_a, b"a")
    store.put(key_b, b"b")

    assert list(store.iter_keys(prefix=str(user_a))) == [key_a]


def test_blob_store_protocol_has_no_row_parameter():
    """Pins the correction itself — `BlobStore` is an
    honest key->bytes Protocol with no `row` anywhere, so a future backend
    copy-pasting from an old reference never reintroduces the leak."""
    import inspect

    for name in ("put", "get", "delete", "exists", "iter_keys"):
        params = inspect.signature(getattr(BlobStore, name)).parameters
        assert "row" not in params, f"BlobStore.{name} must not have a 'row' parameter"


# ===========================================================================
# FilesystemBlobStore — key validation, permissions, atomicity, concurrency
# ===========================================================================


def _uuid_pair() -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4()


class TestFilesystemKeyValidation:
    def test_rejects_dotdot(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        with pytest.raises(InvalidObjectKeyError, match=r"\.\."):
            store.get("../../etc/passwd")

    def test_rejects_absolute_path(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        with pytest.raises(InvalidObjectKeyError):
            store.get("/etc/passwd")

    def test_rejects_backslash(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        with pytest.raises(InvalidObjectKeyError):
            store.get("a\\b/cd/e")

    def test_rejects_wrong_segment_count(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError, match="3 segments"):
            store.get(f"{user_id}/{attachment_id}")

    def test_rejects_non_hex_shard(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError, match="shard"):
            store.get(f"{user_id}/zz/{attachment_id}")

    def test_rejects_uppercase_shard(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError, match="shard"):
            store.get(f"{user_id}/AB/{attachment_id}")

    def test_rejects_non_uuid_user_id(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        _, attachment_id = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError, match="user_id"):
            store.get(f"not-a-uuid/ab/{attachment_id}")

    def test_rejects_non_uuid_attachment_id(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, _ = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError, match="attachment_id"):
            store.get(f"{user_id}/ab/not-a-uuid")

    def test_rejects_uppercase_uuid(self):
        """A UUID that parses but isn't the canonical lowercase spelling
        `build_object_key` always writes must still be rejected — accepting
        it would let two different-looking keys address the same path."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        with pytest.raises(InvalidObjectKeyError):
            store.get(f"{str(user_id).upper()}/ab/{attachment_id}")

    def test_valid_key_is_accepted(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        # Does not raise — round-trips through put/get.
        store.put(key, b"ok")
        assert store.get(key) == b"ok"

    def test_a_bad_key_can_never_escape_the_root(self, tmp_path):
        """End-to-end: no matter what a caller passes, nothing is ever
        written outside `store.root`."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        for bad_key in (
            "../escaped",
            "../../../../../../tmp/evil",
            "/tmp/evil",
            f"{uuid.uuid4()}/ab/../../../evil",
        ):
            with pytest.raises(InvalidObjectKeyError):
                store.put(bad_key, b"evil")
        # Nothing escaped upward from tmp_path's parent.
        assert not (tmp_path.parent / "evil").exists()

    def test_the_textual_dotdot_guard_produces_its_own_specific_message(self):
        """Replacing the
        textual `'..'`/backslash/leading-`/` check with `if False:`
        (disabling it entirely) left the whole suite green, because the
        STRUCTURAL checks below it (segment count, shard format, UUID
        parsing) independently reject every case it was probing — the
        line is genuinely useful defence in depth, but had no test that
        actually depended on IT firing rather than something downstream.
        This key contains `..` but ALSO happens to split into exactly 3
        segments — if the textual guard didn't run first, the error would
        instead complain about the shard segment `outside` not being two
        hex characters, a materially different (and less specific) message
        for what is actually a path-traversal attempt."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        with pytest.raises(InvalidObjectKeyError, match=r"\.\."):
            store.get("../outside/secret")


class TestFilesystemPermissions:
    def test_file_is_0600(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"secret")

        path = tmp_path / str(user_id) / attachment_id.hex[:2] / str(attachment_id)
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600

    def test_user_dir_is_0700(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"secret")

        mode = stat.S_IMODE((tmp_path / str(user_id)).stat().st_mode)
        assert mode == 0o700

    def test_shard_dir_is_0700(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"secret")

        mode = stat.S_IMODE((tmp_path / str(user_id) / attachment_id.hex[:2]).stat().st_mode)
        assert mode == 0o700


class TestFilesystemAtomicWrite:
    def test_crash_mid_replace_leaves_no_corrupt_file_and_cleans_up_the_tmp_file(self, tmp_path):
        """Mutation proof of the atomic-write design: monkeypatch
        `os.replace` (the rename that makes the write atomic) to raise
        mid-`put()`, simulating a crash between "temp file written" and
        "renamed onto the real path". Without the atomic design (e.g.
        writing straight to the real path), this would leave a
        zero-byte/truncated "real" file behind; with it, the real path
        never exists at all, and the temp file is cleaned up too."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)

        with patch(
            "backend.storage.filesystem.os.replace",
            side_effect=OSError("simulated crash mid-replace"),
        ):
            with pytest.raises(OSError, match="simulated crash mid-replace"):
                store.put(key, b"ciphertext")

        assert store.exists(key) is False
        shard_dir = tmp_path / str(user_id) / attachment_id.hex[:2]
        leftover = list(shard_dir.iterdir())
        assert leftover == [], f"temp file(s) left behind: {leftover}"

    def test_crash_mid_write_leaves_no_corrupt_file(self, tmp_path):
        """Same proof, one step earlier — the write to the temp file itself
        fails (disk full, permission revoked mid-write, …). The real path
        must still never exist."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)

        real_fdopen = os.fdopen

        def _boom(*args, **kwargs):
            f = real_fdopen(*args, **kwargs)
            real_write = f.write

            def _raising_write(_data):
                raise OSError("simulated disk-full mid-write")

            f.write = real_write  # keep the real write for cleanup's sake
            raise OSError("simulated disk-full mid-write")

        with patch("backend.storage.filesystem.os.fdopen", side_effect=_boom):
            with pytest.raises(OSError, match="simulated disk-full mid-write"):
                store.put(key, b"ciphertext")

        assert store.exists(key) is False

    def test_successful_put_leaves_no_leftover_tmp_file(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"ciphertext")

        shard_dir = tmp_path / str(user_id) / attachment_id.hex[:2]
        names = [p.name for p in shard_dir.iterdir()]
        assert names == [str(attachment_id)]


class TestFilesystemConcurrency:
    def test_concurrent_puts_of_different_keys_in_the_same_shard_both_land(self, tmp_path):
        """Two attachments for the SAME user landing in the SAME shard
        directory (same first-two-hex-chars) must not clobber each other's
        directory-creation step — `_ensure_parent_dirs`'s `exist_ok=True`
        mkdir is what makes this safe."""
        import threading

        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id = uuid.uuid4()
        # Force both attachment ids into the SAME shard by construction.
        shard = "ab"
        att_a = uuid.UUID(shard + uuid.uuid4().hex[2:])
        att_b = uuid.UUID(shard + uuid.uuid4().hex[2:])
        key_a = build_object_key(user_id, att_a)
        key_b = build_object_key(user_id, att_b)
        assert key_a.split("/")[1] == key_b.split("/")[1] == shard

        errors: list[BaseException] = []

        def _put(key: str, data: bytes) -> None:
            try:
                store.put(key, data)
            except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
                errors.append(exc)

        t1 = threading.Thread(target=_put, args=(key_a, b"payload-a"))
        t2 = threading.Thread(target=_put, args=(key_b, b"payload-b"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert errors == []
        assert store.get(key_a) == b"payload-a"
        assert store.get(key_b) == b"payload-b"

    def test_concurrent_puts_of_different_users_both_land(self, tmp_path):
        import threading

        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        keys_and_data = [
            (build_object_key(uuid.uuid4(), uuid.uuid4()), f"payload-{i}".encode())
            for i in range(8)
        ]
        errors: list[BaseException] = []

        def _put(key: str, data: bytes) -> None:
            try:
                store.put(key, data)
            except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=_put, args=kd) for kd in keys_and_data]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        for key, data in keys_and_data:
            assert store.get(key) == data


class TestFilesystemMtime:
    def test_mtime_reflects_write_time(self, tmp_path):
        import time

        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        before = time.time()
        store.put(key, b"x")
        after = time.time()

        assert before - 1 <= store.mtime(key) <= after + 1

    def test_mtime_missing_key_raises(self):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        with pytest.raises(FileNotFoundError):
            store.mtime(key)


class TestFilesystemStartupCheck:
    def test_root_created_if_missing(self, tmp_path):
        root = tmp_path / "nested" / "blobs"
        assert not root.exists()
        FilesystemBlobStore(root)
        assert root.is_dir()

    def test_root_mode_is_0700(self, tmp_path):
        root = tmp_path / "blobs"
        FilesystemBlobStore(root)
        assert stat.S_IMODE(root.stat().st_mode) == 0o700

    def test_unwritable_existing_root_refuses_with_chown_hint(self, tmp_path):
        root = tmp_path / "blobs"
        root.mkdir(mode=0o700)
        os.chmod(root, 0o500)  # read+execute only, no write
        try:
            with pytest.raises(BlobStoreConfigError, match="chown") as exc_info:
                FilesystemBlobStore(root)
            assert "not writable" in str(exc_info.value)
        finally:
            os.chmod(root, 0o700)

    def test_uncreatable_root_refuses_with_chown_hint(self, tmp_path):
        parent = tmp_path / "locked"
        parent.mkdir(mode=0o500)  # no write — child dir can't be created
        try:
            with pytest.raises(BlobStoreConfigError, match="chown") as exc_info:
                FilesystemBlobStore(parent / "blobs")
            # The real uid/gid, not literal
            # `<uid>:<gid>` placeholders — an operator must be able to
            # copy-paste the printed command verbatim.
            message = str(exc_info.value)
            real_uid, real_gid = os.getuid(), os.getgid()
            assert f"chown -R {real_uid}:{real_gid}" in message
            assert "<uid>" not in message and "<gid>" not in message
        finally:
            os.chmod(parent, 0o700)

    def test_write_probe_is_cleaned_up(self, tmp_path):
        root = tmp_path / "blobs"
        FilesystemBlobStore(root)
        leftovers = [p for p in root.iterdir() if "write-probe" in p.name]
        assert leftovers == []


# ===========================================================================
# PostgresBlobStore — the row= seam specifically (unchanged; this
# backend does NOT implement the honest BlobStore Protocol — see its own
# module docstring — so it keeps its bespoke, row-based methods and tests).
# ===========================================================================


class _FakeAttachmentRow:
    """Stands in for the real `MessageAttachment` ORM row — the only thing
    `PostgresBlobStore` needs is a mutable `.data` attribute (see
    `backend/storage/postgres.py`'s `_AttachmentRow` structural Protocol)."""

    def __init__(self) -> None:
        self.data: bytes | None = None


def test_postgres_put_writes_directly_onto_the_row():
    store = PostgresBlobStore()
    row = _FakeAttachmentRow()

    object_key = store.put("some-key", b"ciphertext", row=row)

    assert row.data == b"ciphertext"
    assert object_key is None, "a postgres row has no object_key independent of itself"


def test_postgres_put_without_row_raises():
    store = PostgresBlobStore()
    with pytest.raises(ValueError, match="row"):
        store.put("some-key", b"ciphertext")


def test_postgres_get_without_row_raises():
    store = PostgresBlobStore()
    with pytest.raises(ValueError, match="row"):
        store.get("some-key")


def test_postgres_get_row_with_no_data_raises_file_not_found():
    store = PostgresBlobStore()
    row = _FakeAttachmentRow()  # .data is None
    with pytest.raises(FileNotFoundError):
        store.get("some-key", row=row)


def test_postgres_exists_with_no_row_returns_false():
    store = PostgresBlobStore()
    assert store.exists("some-key", row=None) is False


def test_postgres_delete_never_raises_regardless_of_row():
    store = PostgresBlobStore()
    store.delete("some-key")  # row=None, the default
    store.delete("some-key", row=_FakeAttachmentRow())


# ===========================================================================
# Symlink handling — iter_keys must never
# descend into a symlinked directory or yield a symlinked file; get() must
# never follow a symlink planted AT a valid key.
# ===========================================================================


class TestFilesystemSymlinks:
    def test_iter_keys_skips_a_symlinked_user_directory(self, tmp_path):
        """An operator symlinking one
        heavy user's directory to a bigger disk must not make iter_keys
        walk into it and yield keys `_path_for_key` will then reject as
        resolving outside the root — that mismatch is exactly what used to
        abort the entire daily sweep."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        real_user_id, attachment_id = _uuid_pair()
        real_key = build_object_key(real_user_id, attachment_id)
        store.put(real_key, b"real")

        outside = tmp_path.parent / f"outside-{uuid.uuid4()}"
        outside.mkdir()
        (outside / "ab").mkdir()
        (outside / "ab" / str(uuid.uuid4())).write_bytes(b"victim")

        linked_user_id = uuid.uuid4()
        (tmp_path / str(linked_user_id)).symlink_to(outside, target_is_directory=True)

        keys = list(store.iter_keys())
        assert keys == [real_key]

    def test_iter_keys_skips_a_symlinked_shard_directory(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        # The shard is the attachment id's first two hex characters, so a random
        # id lands in "cc" (the name symlinked below) about 1 time in 256 and the
        # symlink then finds a real directory there. Pin an id in
        # shard "00" instead.
        real_user_id, attachment_id = uuid.uuid4(), uuid.UUID(int=1)
        real_key = build_object_key(real_user_id, attachment_id)
        store.put(real_key, b"real")

        outside = tmp_path.parent / f"outside-shard-{uuid.uuid4()}"
        outside.mkdir()
        (outside / str(uuid.uuid4())).write_bytes(b"victim")

        user_dir = tmp_path / str(real_user_id)
        # A VALID-looking hex shard name ("cc") -- if it were something
        # `_SHARD_RE` itself would reject (e.g. "zz"), this test could
        # pass even with the symlink filter removed, since the shard
        # regex check downstream would independently reject the resulting
        # key and mask the bug this test exists to catch.
        (user_dir / "cc").symlink_to(outside, target_is_directory=True)

        keys = list(store.iter_keys())
        assert keys == [real_key]

    def test_iter_keys_skips_a_symlinked_file(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        real_user_id, attachment_id = _uuid_pair()
        real_key = build_object_key(real_user_id, attachment_id)
        store.put(real_key, b"real")

        victim = tmp_path.parent / f"victim-{uuid.uuid4()}"
        victim.write_bytes(b"VICTIM")
        linked_attachment_id = uuid.uuid4()
        shard_dir = tmp_path / str(real_user_id) / linked_attachment_id.hex[:2]
        shard_dir.mkdir(parents=True, exist_ok=True)
        (shard_dir / str(linked_attachment_id)).symlink_to(victim)

        keys = list(store.iter_keys())
        assert keys == [real_key]

    def test_get_does_not_follow_a_symlinked_file_at_a_valid_key(self, tmp_path):
        """A symlink planted AT a key's own path (requires write
        access to the root as the backend's own user already — not a
        privilege boundary, but cheap to close) must not have its target's
        bytes returned."""
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        path = store._path_for_key(key)  # noqa: SLF001 - test setup only
        path.parent.mkdir(parents=True, exist_ok=True)

        victim = tmp_path.parent / f"victim-{uuid.uuid4()}"
        victim.write_bytes(b"VICTIM")
        path.symlink_to(victim)

        with pytest.raises(OSError):
            store.get(key)


# ===========================================================================
# Stale .tmp file reclamation
# ===========================================================================


class TestFilesystemStaleTmpFiles:
    def test_iter_stale_tmp_files_finds_a_leftover_tmp_file(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        path = store._path_for_key(key)  # noqa: SLF001 - test setup only
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = path.parent / f".{attachment_id}.abcd.tmp"
        tmp_file.write_bytes(b"partial")

        found = list(store.iter_stale_tmp_files())
        assert found == [tmp_file]

    def test_iter_stale_tmp_files_ignores_ordinary_attachment_files(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"real")

        assert list(store.iter_stale_tmp_files()) == []

    def test_iter_keys_never_yields_a_stale_tmp_file(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        path = store._path_for_key(key)  # noqa: SLF001 - test setup only
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / f".{attachment_id}.abcd.tmp").write_bytes(b"partial")

        assert list(store.iter_keys()) == []

    def test_iter_stale_tmp_files_skips_symlinked_directories(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        outside = tmp_path.parent / f"outside-tmp-{uuid.uuid4()}"
        outside.mkdir()
        (outside / ".x.tmp").write_bytes(b"x")
        linked_user_id = uuid.uuid4()
        (tmp_path / str(linked_user_id)).symlink_to(outside, target_is_directory=True)

        assert list(store.iter_stale_tmp_files()) == []


# ===========================================================================
# Fsync before rename
# ===========================================================================


class TestFilesystemFsync:
    def test_put_calls_fsync_before_replace(self, tmp_path, monkeypatch):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)

        calls: list[str] = []
        real_fsync = os.fsync
        real_replace = os.replace

        def _fsync(fd):
            calls.append("fsync")
            return real_fsync(fd)

        def _replace(src, dst):
            calls.append("replace")
            return real_replace(src, dst)

        monkeypatch.setattr("backend.storage.filesystem.os.fsync", _fsync)
        monkeypatch.setattr("backend.storage.filesystem.os.replace", _replace)

        store.put(key, b"data")

        assert calls == ["fsync", "replace"], "fsync must run BEFORE the rename, not after"


# ===========================================================================
# Empty directory pruning on delete
# ===========================================================================


class TestFilesystemDirectoryPruning:
    def test_delete_prunes_the_now_empty_shard_and_user_directories(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.put(key, b"data")
        user_dir = tmp_path / str(user_id)
        shard_dir = user_dir / attachment_id.hex[:2]
        assert user_dir.is_dir()
        assert shard_dir.is_dir()

        store.delete(key)

        assert not user_dir.exists(), (
            "the key-layout's own rationale: user deletion = directory removal"
        )

    def test_delete_leaves_the_shard_directory_when_a_sibling_attachment_remains(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id = uuid.uuid4()
        shard = "ab"
        att_a = uuid.UUID(shard + uuid.uuid4().hex[2:])
        att_b = uuid.UUID(shard + uuid.uuid4().hex[2:])
        key_a = build_object_key(user_id, att_a)
        key_b = build_object_key(user_id, att_b)
        store.put(key_a, b"a")
        store.put(key_b, b"b")

        store.delete(key_a)

        assert (tmp_path / str(user_id) / shard).is_dir(), "sibling attachment still lives here"
        assert store.exists(key_b) is True

    def test_delete_leaves_the_user_directory_when_a_different_shard_remains(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id = uuid.uuid4()
        att_a, att_b = uuid.uuid4(), uuid.uuid4()
        while att_b.hex[:2] == att_a.hex[:2]:
            att_b = uuid.uuid4()
        key_a = build_object_key(user_id, att_a)
        key_b = build_object_key(user_id, att_b)
        store.put(key_a, b"a")
        store.put(key_b, b"b")

        store.delete(key_a)

        assert (tmp_path / str(user_id)).is_dir()
        assert store.exists(key_b) is True

    def test_delete_of_an_already_missing_key_never_raises_even_with_pruning(self, tmp_path):
        store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)
        user_id, attachment_id = _uuid_pair()
        key = build_object_key(user_id, attachment_id)
        store.delete(key)  # never written — must not raise, and no dirs exist to prune
