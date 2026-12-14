"""Daily orphan-blob sweep — filesystem files with no owning row.

`FilesystemBlobStore.put()` and the delete-before-cascade wiring
(`_conversations_persistence.delete_attachment_blobs`) keep the filesystem
and `message_attachments` in sync in the common case, but "best-effort" on
the delete side (a backend failure there is logged at WARNING and never
blocks the row delete — see that function's own docstring) means a stray
file CAN outlive its row: the reaper/delete call succeeded at the DB layer
but the filesystem `delete()` itself failed. This sweep is the
reconciliation net for exactly that case — it never
runs on the read/write hot path, only once a day on the housekeeping leader
(`backend.housekeeping`).

**Filesystem-only, even though `iter_keys()` is part of the general
`BlobStore` Protocol.** This sweep only ever targets
`StorageBackend.FILESYSTEM` explicitly — `PostgresBlobStore` doesn't
implement the Protocol at all (it has no independent key->bytes location;
see `backend/storage/postgres.py`), and a future S3 backend, though it
WOULD implement `iter_keys()`, would need its own equivalent bucket-listing
sweep wired in separately, not silently swept by this one.

**Grace period.** A file just written by an in-flight upload may exist on
disk before its `message_attachments` row is visible to this sweep's own
read (the write is not atomic across "file on disk" and "row committed" —
see `persist_message_attachments`). `ORPHAN_BLOB_GRACE_SECONDS` (default
24h) means a file has to be untouched for that long, based on its own
mtime, before it is ever considered for deletion — comfortably longer than
any realistic upload-to-commit gap. Parsed with a fallback to the default
(logged at WARNING), not a bare `int()` that can raise — every other config value in this codebase
refuses to BOOT on a
bad value, but this one is read fresh on every sweep tick deep inside a
housekeeping loop, not at startup; raising there would silently disable
the sweep forever (swallowed by `_orphan_blob_sweep`'s own `except
Exception`) rather than fail loudly once.

**Known, accepted cost:** `known_keys` buffers
every filesystem-backed `object_key` into one Python `set` with no
chunking or streaming. At attachment counts in the low millions this is a
double-digit-MB, once-a-day, single-leader-process cost — flat, and cheap
relative to the walk it's compared against; revisit with `query.limit`/
`cursor` paging (the same shape `collect_attachment_blob_refs` already
uses on the delete side) only if that stops being true in practice.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Set as AbstractSet

from sqlalchemy import select

from backend.constants import (
    DEFAULT_ORPHAN_BLOB_GRACE_SECONDS,
    ENV_ORPHAN_BLOB_GRACE_SECONDS,
    env_str,
)
from backend.db.constants import StorageBackend
from backend.db.models.conversations import MessageAttachment
from backend.services._session import session
from backend.storage import BlobStore, get_blob_store_for_backend

logger = logging.getLogger(__name__)

__all__ = ["sweep_orphan_attachment_blobs"]


def _resolve_grace_seconds() -> int:
    """Parse `ORPHAN_BLOB_GRACE_SECONDS`, falling back to the default with
    a WARNING on a bad value — see this module's
    own docstring for why this reads fresh-per-tick rather than at boot."""
    raw = env_str(ENV_ORPHAN_BLOB_GRACE_SECONDS, None)
    if raw is None:
        return DEFAULT_ORPHAN_BLOB_GRACE_SECONDS
    try:
        return int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a valid integer — using the default (%d seconds) for this sweep.",
            ENV_ORPHAN_BLOB_GRACE_SECONDS,
            raw,
            DEFAULT_ORPHAN_BLOB_GRACE_SECONDS,
        )
        return DEFAULT_ORPHAN_BLOB_GRACE_SECONDS


def _reclaim_stale_tmp_files(store: BlobStore, grace_seconds: int, now: float) -> int:
    """Delete every leftover `.tmp` file older
    than `grace_seconds`, via `FilesystemBlobStore.iter_stale_tmp_files()`
    if the store has it (defensive — same posture as the `iter_keys`/
    `mtime` check below: nothing else implements this yet). Never raises
    for one file's own stat/unlink failure."""
    iter_stale_tmp_files = getattr(store, "iter_stale_tmp_files", None)
    if iter_stale_tmp_files is None:
        return 0
    reclaimed = 0
    for path in iter_stale_tmp_files():
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue  # removed concurrently
        if age < grace_seconds:
            continue
        try:
            path.unlink()
            reclaimed += 1
        except OSError:
            logger.warning("Orphan blob sweep: failed to reclaim tmp file %s", path, exc_info=True)
    return reclaimed


def _sweep_filesystem_orphans(
    store: BlobStore, known_keys: AbstractSet[str], grace_seconds: int
) -> tuple[int, int]:
    """The actual, synchronous file-touching work — every `iter_keys()`/
    `mtime()`/`delete()`/`iter_stale_tmp_files()` call is real blocking
    disk I/O. Run this via `asyncio.to_thread`, never directly from the async caller: a directory
    with many
    stale files would otherwise block the whole event loop, one syscall
    at a time, for as long as the sweep takes — on the SAME
    housekeeping-leader process that also runs every other reaper and the
    manifest refresher.

    Never raises for an individual file's delete failure — logged at
    WARNING and the sweep continues, same posture as
    `delete_attachment_blobs`: a stray object outliving its row for one
    more day is not worth aborting the whole sweep over. Returns
    `(orphans_removed, tmp_files_reclaimed)`.
    """
    iter_keys = getattr(store, "iter_keys", None)
    mtime = getattr(store, "mtime", None)
    if iter_keys is None or mtime is None:
        # Defensive only — FilesystemBlobStore always has both. Guards
        # against this sweep ever being pointed at a backend (a future S3
        # store, say) that doesn't implement the listing operations it
        # needs, rather than crashing the housekeeping group over it.
        logger.warning(
            "Orphan blob sweep: %r has no iter_keys()/mtime() — skipping this run",
            type(store).__name__,
        )
        return 0, 0

    now = time.time()
    removed = 0
    for key in iter_keys():
        if key in known_keys:
            continue
        try:
            age = now - mtime(key)
        except FileNotFoundError:
            continue  # deleted concurrently between iter_keys() and mtime()
        except Exception:
            # A key that FAILS to resolve (e.g. a
            # symlinked directory `iter_keys` yielded contents from, which
            # then resolves outside the root) must be skipped, logged, and
            # counted — NOT allowed to propagate out of this loop. Before
            # this fix, only `FileNotFoundError` was caught here; anything
            # else (an `InvalidObjectKeyError` from `_path_for_key`'s own
            # resolve check, a `ValueError`) escaped this function,
            # escaped `sweep_orphan_attachment_blobs`, and was swallowed
            # by `_orphan_blob_sweep`'s own `except Exception` as ONE
            # "Orphan blob sweep error" line — silently aborting the
            # ENTIRE sweep, every day, for as long as the one bad entry
            # existed, with nothing else ever reclaiming any orphan again.
            logger.warning("Orphan blob sweep: skipping unresolvable key %s", key, exc_info=True)
            continue
        if age < grace_seconds:
            continue
        try:
            store.delete(key)
            removed += 1
        except Exception:
            logger.warning("Orphan blob sweep: failed to delete %s", key, exc_info=True)
    reclaimed = _reclaim_stale_tmp_files(store, grace_seconds, now)
    return removed, reclaimed


async def sweep_orphan_attachment_blobs() -> int:
    """Delete every file under the filesystem `BlobStore`'s root that has no
    `message_attachments` row referencing its key AND is older than the
    grace period, and reclaim leftover `.tmp` files past the same grace
    period. Returns the count of orphaned KEYS removed (not counting
    reclaimed tmp files — logged separately, see below) for backward
    compatibility with existing callers/tests that only care about that
    number.
    """
    store = get_blob_store_for_backend(StorageBackend.FILESYSTEM)

    async with session() as db:
        rows = (
            await db.execute(
                select(MessageAttachment.object_key).where(
                    MessageAttachment.storage_backend == StorageBackend.FILESYSTEM.value,
                    MessageAttachment.object_key.is_not(None),
                )
            )
        ).scalars()
        known_keys = set(rows)

    grace_seconds = _resolve_grace_seconds()
    removed, reclaimed = await asyncio.to_thread(
        _sweep_filesystem_orphans, store, known_keys, grace_seconds
    )
    # Raised to WARNING (from INFO) specifically
    # when this sweep actually DELETES anything — a visible trace for the
    # "restored the database from an older dump than the blob directory"
    # case DEPLOYMENT.md now documents, where this is the first and only
    # signal that data was destroyed.
    if removed:
        logger.warning("Orphan blob sweep: removed %d orphaned file(s)", removed)
    if reclaimed:
        logger.info("Orphan blob sweep: reclaimed %d stale .tmp file(s)", reclaimed)
    return removed
