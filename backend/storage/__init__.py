"""``BlobStore`` interface — where attachment ciphertext actually lives.

The interface started with a single backend (``PostgresBlobStore`` —
today's BYTEA column, wrapped). **``FilesystemBlobStore`` is the default**
(the compose/process default) — see ``backend/storage/filesystem.py``. A
future backend could add S3. See ARCHITECTURE.md's "Attachment storage"
section for the full design (the filesystem default, the `BLOB_DATA_PATH`
decision, and why the transition off postgres was dropped).

**This package is a leaf.** It must never import ``backend.api`` (or
``backend.main``/``backend.worker`` — see ``.importlinter``'s contract for
this package, mirroring the existing ``backend.automations`` one) — nothing
here reaches up into the web tier or either process entrypoint. It also
never imports ``sqlalchemy`` or ``backend.db.models``/``backend.db.session``
— the DB-access rule restricts those to ``backend/services/``,
``backend/db/``, ``backend/tests/``, and this package is deliberately
outside that list (``scripts/check-db-access.py``'s ``ALLOWED_PREFIXES``).
``backend.db.constants`` (plain Python enums/helpers, not the ORM) is fine
and is exactly where ``StorageBackend`` lives, per the DB-layer/app-layer
constants split in CLAUDE.md.

**Encryption never crosses this boundary.** ``put``/``get`` are BYTE stores
for CIPHERTEXT only — callers encrypt under the per-user DEK (see
``backend.services._conversations_crypto``) *before* calling ``put`` and
decrypt *after* ``get``. No backend under this package derives a key,
touches ``MESSAGE_ENCRYPTION_KEY``, or ever sees plaintext. Key custody is
completely unchanged by this change.

**The ``BlobStore`` Protocol itself is an honest key→bytes store — no
``row=`` (correcting the original design).**
The first design threaded an optional ``row`` keyword through every method as
a seam for ``PostgresBlobStore``, which has no location for a blob
independent of the ``message_attachments`` row itself. That was a leak: it
made every OTHER backend's methods (filesystem, a future S3) advertise a
parameter they never use, just to accommodate the one backend that
structurally can't be a real key→bytes store. The fix moves the special
case to where it actually belongs — the two call sites that already own
the ORM row (``backend.services._conversations_persistence.
persist_message_attachments`` for writes, ``backend.services.conversations``'s
attachment read for reads): each branches on the row's own
``storage_backend`` and, for ``postgres`` specifically, reads/writes
``row.data`` directly rather than going through this Protocol at all; for
every other backend, it calls ``get_blob_store_for_backend(backend)`` and
the plain ``put(key, data)``/``get(key)`` this Protocol declares.
``PostgresBlobStore`` (``backend/storage/postgres.py``) still exists and is
still what ``get_blob_store_for_backend(StorageBackend.POSTGRES)`` returns
— its own ``row=`` keyword is real (row-based) API, exercised directly by
those two call sites, not a Protocol requirement any other backend has to
carry.

``get_blob_store()`` resolves ``BLOB_STORE`` **once** per process and caches
the result — same posture as ``backend.process_role.resolve_process_roles``
(resolved once at startup; an unrecognized value refuses to boot rather than
failing later, on first use, deep in a request). ``backend/main.py``'s
``_check_blob_store()`` (and ``backend/worker.py``'s mirror of it, since the
housekeeping loop group that runs the conversation reaper can run there too)
call it during startup for exactly that reason.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Protocol
from uuid import UUID

from backend.constants import DEFAULT_BLOB_STORE, ENV_BLOB_STORE
from backend.db.constants import StorageBackend

__all__ = [
    "BlobStore",
    "BlobStoreConfigError",
    "BlobStoreUnimplementedError",
    "build_object_key",
    "get_blob_store",
    "get_blob_store_for_backend",
    "resolve_blob_store",
    "reset_blob_store_cache",
]


class BlobStoreConfigError(RuntimeError):
    """Raised when ``BLOB_STORE`` names a backend that cannot serve writes
    right now — an unrecognized value, or a recognized backend whose OWN
    constructor refused (e.g. ``FilesystemBlobStore``'s root missing/
    unwritable).

    Mirrors ``backend.process_role.ProcessRoleConfigError`` — the caller
    (``backend/main.py``'s ``_check_blob_store``, ``backend/worker.py``'s
    mirror) catches this and refuses to start with one clear line rather
    than a traceback. **Catch this base class, not
    :class:`BlobStoreUnimplementedError`, at that boundary** — the whole
    point of the subclass below is that a NARROWER catch is what keeps a
    real backend failure (a bad ``BLOB_DIR``, with the path/uid/gid/chown
    hint already in ``str(exc)``) from being silently replaced by a
    "no implementation yet" message that describes a different backend
    entirely.
    """


class BlobStoreUnimplementedError(BlobStoreConfigError):
    """Raised ONLY when a value is a recognized :class:`StorageBackend`
    member with no real implementation at all (``s3``) — never
    for a real backend (``filesystem``, ``postgres``) that failed to
    construct for its own reason. :func:`get_blob_store` narrows its catch
    to exactly this type so it can safely add its own "set BLOB_STORE=…"
    wording without ever discarding a real backend's own error message
    (the bug this type exists to make structurally
    impossible to reintroduce: a blanket ``except BlobStoreConfigError``
    there previously caught ``FilesystemBlobStore.__init__``'s own
    ``BlobStoreConfigError`` too, discarding the path/uid/gid/chown hint
    and replacing it with a message that told the operator to set the
    value to what it already was)."""


class BlobStore(Protocol):
    """Backend for attachment ciphertext, addressed purely by an opaque
    object key — no ORM row, no session (``row=`` was
    dropped from this Protocol — see this module's docstring for why, and
    where the one backend that genuinely needs a row, ``PostgresBlobStore``,
    is called instead).

    Every real object-store backend (``filesystem``; a future
    ``s3``) implements all five methods:

    - ``put`` — persist ``data`` (already-encrypted ciphertext; never
      plaintext) under ``key``. Returns the ``object_key`` the caller
      should record on the row (a real object-store backend echoes ``key``
      back).
    - ``get`` — the ciphertext previously stored under ``key``.
    - ``delete`` — **must be idempotent**: deleting a key that was never
      written, or was already deleted, is a no-op, not an error. This is
      load-bearing — every delete-before-cascade call site in
      ``backend.services._conversations_persistence`` (the retention
      reaper, single/bulk conversation delete, user delete) calls this for
      every attachment row it is about to remove, wrapped in its own
      try/except that logs a WARNING and never blocks the delete; a
      backend that raised on a missing key would make an already-partial
      cleanup (e.g. a previous failed delete attempt) permanently noisy
      without ever blocking anything worse.
    - ``exists`` — whether ``key`` currently has data.
    - ``iter_keys`` — yield every key currently stored, optionally
      restricted to a ``prefix`` (e.g. a user id) — used by the daily
      orphan-blob sweep (``backend.housekeeping``, via
      ``backend.services.attachment_blob_sweep``) to enumerate what is
      actually on disk/in the bucket and reconcile it against
      ``message_attachments`` rows.

    ``PostgresBlobStore`` does not implement this Protocol — it cannot: it
    has no location for a blob independent of the owning
    ``message_attachments`` row, so nothing here (a plain ``key``) is
    sufficient to read or write it. It keeps its own ``row=``-based methods
    (``backend/storage/postgres.py``) for the two call sites that already
    hold the row and branch to it explicitly.
    """

    def put(self, key: str, data: bytes) -> str: ...

    def get(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def exists(self, key: str) -> bool: ...

    def iter_keys(self, prefix: str = "") -> Iterator[str]: ...


def resolve_blob_store(raw: str | None = None) -> StorageBackend:
    """Parse+validate ``BLOB_STORE`` into a :class:`StorageBackend`.

    Pure — does no I/O and raises no SDK/network error, mirroring
    ``backend.process_role.resolve_process_roles``'s shape exactly (a bare
    function taking an optional explicit value so tests don't need to
    monkeypatch ``os.environ``, reading it only when ``raw`` is ``None``).

    Raises :class:`BlobStoreConfigError` for a value outside
    :class:`StorageBackend`'s three names. Does NOT check whether the
    resolved backend has a real implementation yet — that's
    :func:`get_blob_store`'s job, so this function stays a pure parser
    other callers (a future admin diagnostics surface, tests) can use
    without pulling in ``PostgresBlobStore``.
    """
    # Deliberately NOT routed through env_str — same
    # exception as backend.process_role.resolve_process_roles: BLOB_STORE is
    # a validated closed-set enum, and an explicit empty string is
    # validated (and rejected, below) with a clear, actionable message
    # naming every valid option, rather than silently swapped for
    # DEFAULT_BLOB_STORE. Allowlisted in
    # backend/tests/unit/test_no_bare_env_reads.py.
    if raw is None:
        raw = os.environ.get(ENV_BLOB_STORE, DEFAULT_BLOB_STORE)
    value = raw.strip().lower()
    try:
        return StorageBackend(value)
    except ValueError:
        raise BlobStoreConfigError(
            f"{ENV_BLOB_STORE}={raw!r} is not valid — must be one of "
            f"{sorted(b.value for b in StorageBackend)} (unset defaults to "
            f"{DEFAULT_BLOB_STORE!r})."
        ) from None


def build_object_key(user_id: UUID, attachment_id: UUID) -> str:
    """The opaque object key every backend's ``put()`` is called with.

    Shape: ``{user_id}/{aa}/{attachment_id}`` where ``aa`` is the first two
    lowercase hex characters of ``attachment_id`` — a 256-way shard per
    user, so a real object-store/filesystem backend never puts
    every one of a heavy user's attachments in a single flat directory.
    ``str(uuid.UUID(...))`` (and therefore ``.hex``) is always lowercase, so
    no extra normalization is needed.

    **Both arguments must be real ``uuid.UUID`` instances — raises
    ``TypeError`` otherwise**. Every real caller
    already passes ``user.id``/an attachment's own ``id`` (both genuine
    UUIDs), so this is a defensive floor, not a currently-reachable bug —
    but the filesystem and S3 backends turn this key into an actual filesystem path/S3 object key,
    at which point a bare string interpolation would let a caller that
    (by whatever future mistake) hands this a string like ``"../../etc"``
    produce a path-traversal-shaped key with no error at all. Validating
    here, once, at the one function that "decides the key format", means
    every backend's ``put()``/``get()``/``delete()`` receives an
    already-safe key with no repeated validation of its own.

    One function, used by every backend — including ``PostgresBlobStore``,
    which computes and passes this key like everyone else even though it
    never actually uses it (see ``backend/storage/postgres.py``'s
    docstring: a Postgres row has no location independent of itself). This
    is deliberate: the key format is decided ONCE, here, so those backends need no
    change to how their `key` argument is built — only their own `put()`
    needs implementing. ``backend.services._conversations_persistence.
    persist_message_attachments`` writes the resulting key to
    ``message_attachments.object_key`` ONLY for a non-``postgres`` row
    (``store.put()``'s return value is already ``None`` for
    ``PostgresBlobStore`` — see that backend's own docstring — so a
    ``postgres`` row's ``object_key`` stays ``NULL`` with no special-casing
    needed at the call site).
    """
    if not isinstance(user_id, UUID):
        raise TypeError(f"build_object_key(user_id=...) must be a uuid.UUID, got {type(user_id)!r}")
    if not isinstance(attachment_id, UUID):
        raise TypeError(
            f"build_object_key(attachment_id=...) must be a uuid.UUID, got {type(attachment_id)!r}"
        )
    shard = attachment_id.hex[:2]
    return f"{user_id}/{shard}/{attachment_id}"


_store_cache: dict[StorageBackend, BlobStore] = {}


def get_blob_store_for_backend(backend: StorageBackend) -> BlobStore:
    """The singleton ``BlobStore`` for a SPECIFIC backend, regardless of the
    process-wide ``BLOB_STORE`` setting.

    This is what the **dual-read** path uses (``backend.services.
    conversations``'s attachment read, and every delete-before-cascade call
    site) — a row's own ``storage_backend`` column decides which backend
    reads/deletes it, never the process's current ``BLOB_STORE``, because a
    fleet can carry rows written under a backend that is no longer the
    configured default (a past ``BLOB_STORE`` change, or a future
    migration-CLI run that only migrated some rows). Each backend's
    instance is still resolved once and cached — calling this twice for the
    same backend returns the same object — just keyed by backend rather
    than by "whatever the process happens to be configured as" the way
    :func:`get_blob_store` is.

    Raises :class:`BlobStoreUnimplementedError` for a backend with no
    implementation yet (``s3``); raises whatever
    :class:`BlobStoreConfigError` a REAL backend's own constructor raises
    (e.g. ``FilesystemBlobStore``'s root missing/unwritable) untouched —
    callers must not conflate the two (see :func:`get_blob_store`'s own
    docstring).
    """
    if backend not in _store_cache:
        if backend == StorageBackend.POSTGRES:
            from backend.storage.postgres import PostgresBlobStore

            _store_cache[backend] = PostgresBlobStore()
        elif backend == StorageBackend.FILESYSTEM:
            from backend.constants import DEFAULT_BLOB_DIR, ENV_BLOB_DIR, env_str
            from backend.storage.filesystem import FilesystemBlobStore

            # `FilesystemBlobStore.__init__` does
            # three synchronous syscalls (mkdir + write probe + unlink) —
            # this first construction (and ONLY this first one; every
            # later call just returns the cached instance below) runs on
            # whatever thread calls `get_blob_store_for_backend` for the
            # first time. In practice that is always `_check_blob_store()`
            # at process startup (both entrypoints resolve `BLOB_STORE` —
            # necessarily `filesystem`, since `postgres` refuses to boot —
            # eagerly, before serving anything), so the real cost here is
            # paid once, at boot, never on a request's own event loop.
            root = env_str(ENV_BLOB_DIR, DEFAULT_BLOB_DIR)
            _store_cache[backend] = FilesystemBlobStore(root)
        else:
            raise BlobStoreUnimplementedError(
                f"storage_backend={backend.value!r} is recognized but has no "
                "BlobStore implementation yet (a future backend would add s3)."
            )
    return _store_cache[backend]


def get_blob_store() -> BlobStore:
    """The process-wide ``BlobStore`` for the configured ``BLOB_STORE`` — what
    every NEW attachment write uses (``backend.services.
    _conversations_persistence.persist_message_attachments``).

    Resolving is cheap and re-checked per call (a plain ``os.environ.get`` —
    ``BLOB_STORE`` cannot meaningfully change mid-process anyway), but the
    resolved *instance* is memoized (see :func:`get_blob_store_for_backend`)
    — same "resolve once, refuse to boot on an unknown value" posture as
    ``backend.process_role.resolve_process_roles``, enforced by
    ``backend/main.py``'s ``_check_blob_store`` (and ``backend/worker.py``'s
    mirror) calling this eagerly at startup so a misconfigured value is
    refused before anything else runs, not on first use deep in a request.

    **``postgres`` refuses here** ("transition
    dropped": no migration CLI, no background mover) even though
    :func:`get_blob_store_for_backend` still returns a working
    ``PostgresBlobStore`` for it — that function is what the dual-READ path
    uses (a row's own ``storage_backend``, never this process-wide setting),
    and a legacy row must stay readable forever. This function is only ever
    used to pick the backend for a NEW write (and by this module's own
    startup check), so refusing ``postgres`` here — rather than in
    :func:`resolve_blob_store` or :func:`get_blob_store_for_backend`, both of
    which the read path also uses — is what makes "no longer a valid write
    backend" true without breaking a single existing read.

    On a recognized-but-unimplemented backend (``s3``), re-raises
    with the env var NAMED — :func:`get_blob_store_for_backend`'s
    own message says only ``storage_backend=...``, which reads fine for the
    dual-read path (there IS no env var to name — the value came off a
    row), but would send an operator debugging a boot refusal hunting for
    a config key that was never mentioned.
    """
    backend = resolve_blob_store()
    if backend == StorageBackend.POSTGRES:
        raise BlobStoreConfigError(
            f"{ENV_BLOB_STORE}=postgres is no longer a valid write backend ("
            "filesystem is now the default; see ARCHITECTURE.md's "
            '"Attachment storage" section). Existing postgres-backed attachment '
            "rows remain readable — this only affects where NEW attachments are "
            "written. Set BLOB_STORE=filesystem (or leave it unset) instead."
        )
    try:
        return get_blob_store_for_backend(backend)
    except BlobStoreUnimplementedError:
        # Narrowed to ONLY this subclass — a real
        # backend's OWN BlobStoreConfigError (e.g. FilesystemBlobStore's
        # root missing/unwritable, chown hint and all) must propagate
        # untouched, not be discarded and replaced with wording that
        # describes a completely different problem.
        raise BlobStoreUnimplementedError(
            f"{ENV_BLOB_STORE}={backend.value!r} is recognized but has no BlobStore "
            "implementation yet (a future backend would add s3) — set "
            f"{ENV_BLOB_STORE}=filesystem, or unset it."
        ) from None


def reset_blob_store_cache() -> None:
    """Test-only: clear every memoized store so a test can re-resolve
    ``BLOB_STORE``/exercise a different backend. Never called by production
    code."""
    _store_cache.clear()
