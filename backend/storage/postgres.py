"""``PostgresBlobStore`` — ciphertext lives directly in the owning row.

Every other ``BlobStore`` backend (filesystem, s3) is a real,
independent object store addressed purely by ``key``: bytes go somewhere
else, and the ``message_attachments`` row just remembers the key
(``object_key``). Postgres is the odd one out — there IS no "somewhere
else"; the row's own ``data`` BYTEA column *is* the storage. So this
backend cannot do anything with ``key`` alone: it needs the specific ORM
row whose ``data`` column it's reading or writing, handed to it by its
caller as the ``row=`` keyword every :class:`backend.storage.BlobStore`
method accepts for exactly this reason.

``row`` is typed here as a small, LOCAL, duck-typed ``Protocol``
(``_AttachmentRow``) rather than importing the real
``backend.db.models.conversations.MessageAttachment`` — this package is a
leaf (``backend/storage/__init__.py``'s own docstring) and is deliberately
outside the DB-access allowlist (``backend/services/``, ``backend/db/``,
``backend/tests/``), so it may not import ``sqlalchemy`` or
``backend.db.models`` at all. A structural Protocol needs no such import —
any object with a ``data: bytes | None`` attribute satisfies it, and the
real ORM row does, with zero coupling. The only caller that ever passes
``row=`` a real ``MessageAttachment`` is
``backend.services._conversations_persistence`` (which already imports the
ORM model directly, per the DB-access rule) and
``backend.services.conversations`` (the read path) — see
ARCHITECTURE.md's "Attachment storage" section for the full read/write
wiring.
"""

from __future__ import annotations

from typing import Protocol


class _AttachmentRow(Protocol):
    """Structural shape ``PostgresBlobStore`` needs from ``row=`` — the
    ``message_attachments`` ORM row's ``data`` column, and nothing else."""

    data: bytes | None


class PostgresBlobStore:
    """``BlobStore`` backend that keeps ciphertext in the row itself.

    ``key`` is accepted on every method for :class:`backend.storage.BlobStore`
    conformance but is never actually used to locate anything — there is
    nothing to look up BY; the caller already has the row. Every method
    requires ``row=`` except ``delete``, which is a genuine no-op regardless
    (see below).
    """

    def put(self, key: str, data: bytes, *, row: object | None = None) -> str | None:
        """Write ``data`` directly onto ``row.data``. Returns ``None`` — a
        Postgres row has no ``object_key`` independent of itself; the
        caller (``persist_message_attachments``) leaves that column NULL.
        """
        if row is None:
            raise ValueError("PostgresBlobStore.put() requires row=<the MessageAttachment row>")
        row.data = data  # type: ignore[attr-defined]
        return None

    def get(self, key: str, *, row: object | None = None) -> bytes:
        """Read ``row.data`` back. Raises ``FileNotFoundError`` if the row
        has no data — a row whose own CHECK constraint (migration 0101)
        guarantees ``storage_backend='postgres'`` implies ``data IS NOT
        NULL``, so this should never actually happen for a row correctly
        marked ``postgres``; it is still checked rather than returning
        ``None`` silently, mirroring every other backend's "missing key is
        an error, not an empty blob" contract."""
        if row is None:
            raise ValueError("PostgresBlobStore.get() requires row=<the MessageAttachment row>")
        data = row.data  # type: ignore[attr-defined]
        if data is None:
            raise FileNotFoundError(f"PostgresBlobStore: no data for key {key!r}")
        return data

    def delete(self, key: str, *, row: object | None = None) -> None:
        """No-op. The bytes live in the row itself — removing them means
        removing the row, which is always the CALLER's job (the ordinary
        cascade/DELETE this backend is a no-op ahead of). Idempotent by
        construction: there is nothing here that can fail or need
        retrying."""
        return None

    def exists(self, key: str, *, row: object | None = None) -> bool:
        """Whether ``row.data`` is populated. A missing ``row`` is treated
        as "does not exist" rather than raising, since callers may probe
        speculatively (unlike ``get``, where a caller expecting bytes back
        and getting none is a real error)."""
        if row is None:
            return False
        return row.data is not None  # type: ignore[attr-defined]
