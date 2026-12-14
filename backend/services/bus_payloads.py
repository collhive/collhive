"""The bus's large-frame store (migration 0157).

A live frame whose sealed notification would not fit one bus payload is written
here (ciphertext only) and the notification carries the row's id; every process
that follows the conversation reads the row once. A row is transport, not a
record: ``purge_expired_bus_payloads`` (the housekeeping reaper) deletes rows
older than ``BUS_PAYLOAD_TTL_SECONDS``.

Each call opens a session of its own through the service-layer seam
(``backend.services._session`` - never a ``from backend.db.session import
AsyncSessionLocal`` bound at import, which a test's redirect then misses
depending on import order), committed at once: they run from the
bus's sender and receiver tasks, concurrently with the turn, and must never
share its session or hold a connection beyond their one statement.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa

from backend.constants import BUS_PAYLOAD_TTL_SECONDS
from backend.db.models.platform import BusPayload
from backend.services._session import session


async def store_bus_payload(payload: bytes) -> UUID:
    payload_id = uuid4()
    async with session() as db:
        db.add(BusPayload(id=payload_id, payload=payload))
        await db.commit()
    return payload_id


async def load_bus_payload(payload_id: UUID) -> bytes | None:
    async with session() as db:
        row = (
            await db.execute(sa.select(BusPayload.payload).where(BusPayload.id == payload_id))
        ).scalar_one_or_none()
    return bytes(row) if row is not None else None


async def purge_expired_bus_payloads(
    ttl: timedelta = timedelta(seconds=BUS_PAYLOAD_TTL_SECONDS),
) -> int:
    """Delete rows older than *ttl*; returns the count removed."""
    async with session() as db:
        result = await db.execute(
            sa.delete(BusPayload).where(BusPayload.created_at < sa.func.now() - ttl)
        )
        await db.commit()
        return result.rowcount or 0
