"""``FilesystemBlobStore`` — ciphertext on a local/bind-mounted directory.

The compose default as of this change (`DEFAULT_BLOB_STORE = "filesystem"`,
`backend/constants.py`) — a real, independent object store addressed purely
by `key` (unlike `PostgresBlobStore`, which needs the owning ORM `row`; see
`backend/storage/postgres.py`'s own docstring for why). `key` is always the
one shape `backend.storage.build_object_key` produces —
`{user_id}/{aa}/{attachment_id}` — and every method here rejects anything
else via `_validate_key` before it ever touches the filesystem, so a
malformed/malicious key (`..`, an absolute path, a non-UUID segment) can
never resolve outside `self.root`.

**Encryption boundary unchanged.** `put`/`get` move ciphertext only — see
`backend/storage/__init__.py`'s module docstring. This module never derives
a key or touches plaintext.

**Atomicity.** `put()` writes to a temp file *in the same shard directory*
(so `os.replace` is a same-filesystem rename, which POSIX guarantees is
atomic — no reader ever observes a partially-written file) and only then
renames it onto the real path. A crash or exception between the write and
the rename leaves the temp file behind, never a corrupt "real" file; the
`.tmp` name is cleaned up in that case too.

**Permissions.** Ciphertext files are written `0600` (owner read/write
only); the two directory levels a `put()` creates (`{user_id}/`,
`{user_id}/{aa}/`) are `0700`. Defense in depth alongside the container's
own non-root `USER collhive` and the bind-mounted host directory's
ownership — see `backend/docker-entrypoint.sh` and DEPLOYMENT.md.

**Startup check.** The constructor itself checks `root` exists (creating it
if missing — matching the "zero extra operator steps" decision for a first
install; the *container* path is fixed by convention, `docker-compose.prod.yml`
bind-mounts the operator's `BLOB_DATA_PATH` onto it, and
`backend/docker-entrypoint.sh` also creates + checks it at the shell level,
before Python even starts) and is writable, raising
`backend.storage.BlobStoreConfigError` with a `chown` hint otherwise — never
degrading. `backend/main.py`'s `_check_blob_store` (and
`backend/worker.py`'s mirror) call this at process startup, before the DB
probe, exactly like `PostgresBlobStore`'s own boot-time posture.

**`iter_keys()`** is part of the general `BlobStore` Protocol —
used by the daily orphan-blob sweep (`backend.housekeeping`, via
`backend.services.attachment_blob_sweep`) to enumerate what is actually on
disk and reconcile it against `message_attachments` rows. `mtime()` is
this backend's own addition beyond the Protocol — the sweep's grace-period
check.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

logger = logging.getLogger(__name__)

__all__ = ["FilesystemBlobStore", "InvalidObjectKeyError"]

_SHARD_RE = re.compile(r"^[0-9a-f]{2}$")

# The exact shape `put()`'s `tempfile.mkstemp(dir=path.parent,
# prefix=f".{path.name}.", suffix=".tmp")` produces: a dot, the target
# filename (a canonical-lowercase UUID — but this pattern deliberately
# does not care what's between the dots, since a leftover temp file from
# a crash is recognized by ITS OWN NAMING CONVENTION alone, not by
# whether the middle segment still looks like a valid attachment id),
# then a random suffix, then `.tmp`. Anchored so it can never match an
# ordinary attachment file (a bare UUID has no leading dot).
_STALE_TMP_RE = re.compile(r"^\..+\.tmp$")


def _is_stale_tmp_name(name: str) -> bool:
    return bool(_STALE_TMP_RE.match(name))


class InvalidObjectKeyError(ValueError):
    """Raised by every method when ``key`` does not match the
    ``{user_id}/{aa}/{attachment_id}`` shape ``build_object_key`` produces.

    A ``ValueError`` subclass (not a bespoke unrelated type) so existing
    ``except ValueError`` call sites keep working; named separately so a
    caller/test can catch it specifically when it matters."""


def _validate_key(key: str) -> tuple[str, str, str]:
    """Parse+validate an object key into ``(user_id, shard, attachment_id)``.

    This is the ONLY thing standing between a caller-supplied ``key`` and a
    real filesystem path — every one of this backend's methods calls it
    before touching disk. Rejects, with a clear message naming the exact
    problem:

    - a key containing ``..`` or a backslash, or starting with ``/`` (an
      absolute path) — checked textually, up front, even though the
      structural checks below would also reject any such key indirectly;
    - a key that does not split into exactly three ``/``-separated segments;
    - a ``shard`` segment that is not exactly two lowercase hex characters;
    - a ``user_id``/``attachment_id`` segment that does not round-trip
      through ``uuid.UUID(...)`` back to the SAME lowercase canonical
      string — rejects uppercase, braces, URNs, and any other UUID
      spelling ``str(uuid.UUID(...))`` itself would never produce (which is
      exactly what ``build_object_key`` always writes).
    """
    if ".." in key or "\\" in key or key.startswith("/"):
        raise InvalidObjectKeyError(
            f"invalid object key {key!r}: must not contain '..' or a backslash, or start with '/'"
        )
    parts = key.split("/")
    if len(parts) != 3:
        raise InvalidObjectKeyError(
            f"invalid object key {key!r}: expected exactly "
            f"'{{user_id}}/{{shard}}/{{attachment_id}}' (3 segments), got {len(parts)}"
        )
    user_id, shard, attachment_id = parts
    if not _SHARD_RE.fullmatch(shard):
        raise InvalidObjectKeyError(
            f"invalid object key {key!r}: shard {shard!r} is not two lowercase hex characters"
        )
    for label, value in (("user_id", user_id), ("attachment_id", attachment_id)):
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError):
            raise InvalidObjectKeyError(
                f"invalid object key {key!r}: {label} {value!r} is not a UUID"
            ) from None
        if str(parsed) != value:
            raise InvalidObjectKeyError(
                f"invalid object key {key!r}: {label} {value!r} is not a canonical "
                "lowercase UUID string"
            )
    return user_id, shard, attachment_id


class FilesystemBlobStore:
    """``BlobStore`` backend that writes ciphertext under a fixed root
    directory — a real, independent object store addressed purely by
    ``key``, conforming to :class:`backend.storage.BlobStore` exactly (no
    ORM row involved anywhere, unlike ``PostgresBlobStore``)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._check_root()

    # ------------------------------------------------------------------
    # Startup check
    # ------------------------------------------------------------------

    def _check_root(self) -> None:
        """Ensure ``self.root`` exists and is writable by this process,
        refusing to boot with a ``chown`` hint otherwise — see this
        module's own docstring."""
        from backend.storage import BlobStoreConfigError

        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise BlobStoreConfigError(
                f"BLOB_DIR={self.root} does not exist and could not be created "
                f"({exc.__class__.__name__}: {exc}) for this process's own uid/gid "
                f"(uid={os.getuid()}, gid={os.getgid()}). Fix: on the HOST, "
                f"`mkdir -p <the bind-mounted BLOB_DATA_PATH directory> && "
                f"chown -R {os.getuid()}:{os.getgid()} <that directory>` — see "
                f"DEPLOYMENT.md's Backups section."
            ) from exc

        probe = self.root / f".collhive-write-probe-{os.getpid()}"
        try:
            probe.write_bytes(b"")
        except OSError as exc:
            raise BlobStoreConfigError(
                f"BLOB_DIR={self.root} exists but is not writable by this process "
                f"(uid={os.getuid()}, gid={os.getgid()}): {exc}. Fix: on the HOST, "
                f"`chown -R {os.getuid()}:{os.getgid()} <the bind-mounted "
                f"BLOB_DATA_PATH directory>` — see DEPLOYMENT.md's Backups section."
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                probe.unlink()

    # ------------------------------------------------------------------
    # Path resolution
    # ------------------------------------------------------------------

    def _path_for_key(self, key: str) -> Path:
        user_id, shard, attachment_id = _validate_key(key)
        path = self.root / user_id / shard / attachment_id
        # Defense in depth: `_validate_key` already makes escaping the root
        # impossible by construction (every segment is a plain UUID/hex
        # string with no `/`, `..`, or symlink-following character in it),
        # but confirm the joined path still resolves under the root anyway
        # — cheap, and it means a bug in `_validate_key` fails CLOSED here
        # rather than writing/reading outside `self.root`.
        resolved_root = self.root.resolve()
        resolved = path.parent.resolve() / path.name
        if resolved != resolved_root and resolved_root not in resolved.parents:
            raise InvalidObjectKeyError(
                f"invalid object key {key!r}: resolves outside the store root"
            )
        return path

    def _ensure_parent_dirs(self, path: Path) -> None:
        """Create the two directory levels a key needs (``{user_id}/``,
        ``{user_id}/{aa}/``), each ``0700`` — dirs are created idempotently
        (safe under concurrent ``put`` calls for sibling keys sharing a
        directory: the underlying ``mkdir`` syscall is atomic, and
        ``exist_ok=True`` swallows the loser's ``FileExistsError``) and the
        mode is enforced with an explicit ``chmod`` afterward regardless of
        whether the directory was just created or already existed, so the
        umask (or a pre-existing directory made some other way) can never
        leave it more permissive than intended."""
        for d in (path.parent.parent, path.parent):
            d.mkdir(mode=0o700, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(d, 0o700)

    # ------------------------------------------------------------------
    # BlobStore protocol
    # ------------------------------------------------------------------

    def put(self, key: str, data: bytes) -> str:
        """Write ``data`` atomically under ``key`` — a temp file in the
        SAME shard directory, then ``os.replace`` onto the real path (a
        same-filesystem rename, atomic per POSIX; a reader never observes a
        partially-written file, and a crash mid-write leaves only the temp
        file, never a truncated "real" one). Returns ``key`` itself — the
        caller (``persist_message_attachments``) records this as
        ``object_key`` on the row.

        ``f.flush()`` + ``os.fsync(f.fileno())`` before the ``chmod``/
        ``rename``: ``os.replace`` is atomic with
        respect to READERS — no reader ever observes a half-written file —
        but that is not the same claim as durability. Without an explicit
        fsync, a power loss between the rename returning and the DB commit
        landing can, on some filesystems/mount options, leave a committed
        row pointing at a zero-length or missing file. Two syscalls, paid
        once per attachment, closes that window.
        """
        path = self._path_for_key(key)
        self._ensure_parent_dirs(path)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return key

    def get(self, key: str) -> bytes:
        """Read the ciphertext at ``key``. Opens with ``O_NOFOLLOW`` so a symlink planted AT a valid
        key (requires
        write access to the blob root as the backend's own user — not a
        privilege boundary, but cheap to close anyway) is refused with
        ``OSError``/``ELOOP`` rather than silently followed and returning
        whatever bytes the link's target happens to hold."""
        path = self._path_for_key(key)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise FileNotFoundError(f"FilesystemBlobStore: no object at key {key!r}") from None
        try:
            with os.fdopen(fd, "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise FileNotFoundError(f"FilesystemBlobStore: no object at key {key!r}") from None

    def delete(self, key: str) -> None:
        """Idempotent: deleting a key that was never written, or was
        already deleted, is a no-op — see ``BlobStore.delete``'s own
        contract in ``backend/storage/__init__.py``.

        Also prunes the now-possibly-empty shard (``{aa}/``) and user
        (``{user_id}/``) directories — the
        key-layout decision's own rationale is explicit that "user
        deletion = directory removal", which the original
        ``unlink``-only implementation never actually delivered: a deleted
        user's directory (up to 256 shard subdirectories) stayed on disk
        forever, growing inode usage without bound and slowing every
        future ``iter_keys`` walk. ``ENOTEMPTY`` (another attachment still
        lives in the same shard/user, the overwhelmingly common case) is
        the expected, silent outcome of ``rmdir`` here — suppressed like
        any other "someone else already got there" race, not an error.
        """
        path = self._path_for_key(key)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        for d in (path.parent, path.parent.parent):
            with contextlib.suppress(OSError):
                d.rmdir()

    def exists(self, key: str) -> bool:
        return self._path_for_key(key).is_file()

    # ------------------------------------------------------------------
    # Orphan sweep support
    # ------------------------------------------------------------------

    def iter_keys(self, prefix: str = "") -> Iterator[str]:
        """Yield every object key currently present on disk under ``root``,
        optionally restricted to keys starting with ``prefix`` (e.g. one
        user's own ``{user_id}/`` — cheap to skip whole subtrees for,
        unlike a suffix/substring filter, since the walk below is already
        ordered by ``user_id`` first).

        **``prefix`` has no in-repo production caller yet** — the orphan sweep calls this bare.
        Kept as part of
        the ``BlobStore`` Protocol's contract (a future per-user-scoped
        tool, or a backend's own sweep, is the anticipated first real
        caller) and exercised directly by tests; the logic below is
        deliberately simple rather than optimized for a feature nothing
        uses in anger yet.

        Walks the fixed three-level shape (``{user_id}/{aa}/{attachment_id}``)
        this backend itself always writes. Anything that doesn't match —
        a stray file/directory some other process dropped onto the mount,
        a leftover ``.tmp`` file from an interrupted ``put()`` (reclaimed
        separately — see :meth:`iter_stale_tmp_files`) — is skipped with a
        WARNING rather than yielded or raised: the sweep that consumes
        this must never mistake an unrecognized path for an attachment key
        it's entitled to delete as an "orphan", and must never crash
        because ONE stray file confused it.

        **Never follows symlinks**: both
        directory levels and the leaf file are filtered with
        ``not p.is_symlink()`` in addition to ``is_dir()``/``is_file()``
        (which themselves follow symlinks — the reason this filter has to
        be explicit). A symlinked ``{user_id}/`` or ``{user_id}/{aa}/``
        planted inside the root (a plausible ops move — "point this one
        heavy user's directory at a bigger disk") used to have its
        contents walked and yielded as real keys; ``mtime()``'s call into
        ``_path_for_key`` then correctly rejected the resulting path as
        resolving outside the root, but that raised ``InvalidObjectKeyError``
        — NOT ``FileNotFoundError`` — which escaped the sweep's own
        per-key guard entirely and aborted the ENTIRE daily sweep, every
        day, for as long as the symlink existed (see
        ``backend.services.attachment_blob_sweep``'s own per-key try/except,
        also catches this class of failure
        even if a future caller reintroduces it here).
        """
        if not self.root.is_dir():
            return
        for user_dir in sorted(p for p in self.root.iterdir() if p.is_dir() and not p.is_symlink()):
            if (
                prefix
                and not (user_dir.name + "/").startswith(prefix)
                and not prefix.startswith(user_dir.name + "/")
            ):
                continue
            for shard_dir in sorted(
                p for p in user_dir.iterdir() if p.is_dir() and not p.is_symlink()
            ):
                for att_path in sorted(
                    p for p in shard_dir.iterdir() if p.is_file() and not p.is_symlink()
                ):
                    key = f"{user_dir.name}/{shard_dir.name}/{att_path.name}"
                    if prefix and not key.startswith(prefix):
                        continue
                    if _is_stale_tmp_name(att_path.name):
                        continue  # reclaimed by iter_stale_tmp_files, not warned about here
                    try:
                        _validate_key(key)
                    except InvalidObjectKeyError:
                        logger.warning(
                            "FilesystemBlobStore.iter_keys: skipping unrecognized path %s",
                            att_path,
                        )
                        continue
                    yield key

    def iter_stale_tmp_files(self) -> Iterator[Path]:
        """Yield every leftover ``.<name>.<random>.tmp`` temp file
        directly inside a shard directory (``{user_id}/{aa}/``) — the ONLY
        shape ``put()`` ever creates one under, and the ONLY place one can
        legitimately be found.

        A ``.tmp`` file survives here only when a process was killed
        (``SIGKILL``, OOM, power loss) between ``tempfile.mkstemp`` and
        ``put()``'s own ``except BaseException`` cleanup, which only runs
        when Python gets to run at all. `iter_keys` already had to skip
        these (they are never a valid key), but skipping is not the same
        as reclaiming — nothing else on this backend deletes one, so a
        deployment that has ever crashed mid-write accumulates them
        forever and (before this method existed) re-logged a WARNING for
        the SAME file on every single sweep. The caller
        (``backend.services.attachment_blob_sweep``) applies the same
        grace period an orphaned key gets before actually unlinking one —
        this method itself makes no age decision, it just enumerates
        candidates. Also skips symlinks, for the same reason
        :meth:`iter_keys` does.
        """
        if not self.root.is_dir():
            return
        for user_dir in sorted(p for p in self.root.iterdir() if p.is_dir() and not p.is_symlink()):
            for shard_dir in sorted(
                p for p in user_dir.iterdir() if p.is_dir() and not p.is_symlink()
            ):
                for entry in sorted(shard_dir.iterdir()):
                    if (
                        entry.is_file()
                        and not entry.is_symlink()
                        and _is_stale_tmp_name(entry.name)
                    ):
                        yield entry

    def mtime(self, key: str) -> float:
        """Last-modified time (epoch seconds) of the file at ``key`` — what
        the orphan sweep compares against its grace period. Raises
        ``FileNotFoundError`` if the key is not actually present (mirrors
        ``get``'s "missing key is an error" contract)."""
        path = self._path_for_key(key)
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            raise FileNotFoundError(f"FilesystemBlobStore: no object at key {key!r}") from None
