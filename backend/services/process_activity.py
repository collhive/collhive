"""Per-process activity rows.

Each process owns one ``process_activity`` row, overwritten in place every few
seconds (live only - never appended), deleted on a clean stop and by
housekeeping when stale. Every function opens a session of its own and commits at
once: a write never holds a connection past its statement.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from backend.constants import PROCESS_ACTIVITY_STALE_SECONDS
from backend.db.models.platform import ProcessActivityRow
from backend.services._session import session


async def upsert_process_activity(
    process_id: UUID,
    *,
    role: str,
    label: str,
    application_name: str,
    started_at: datetime,
    snapshot: dict[str, Any],
) -> None:
    """Write this process's row, creating it or overwriting it in place."""
    stmt = insert(ProcessActivityRow).values(
        id=process_id,
        role=role,
        label=label,
        application_name=application_name,
        started_at=started_at,
        updated_at=sa.func.clock_timestamp(),
        snapshot=snapshot,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[ProcessActivityRow.id],
        set_={
            "role": stmt.excluded.role,
            "label": stmt.excluded.label,
            "application_name": stmt.excluded.application_name,
            "updated_at": sa.func.clock_timestamp(),
            "snapshot": stmt.excluded.snapshot,
        },
    )
    async with session() as db:
        await db.execute(stmt)
        await db.commit()


async def delete_process_activity(process_id: UUID) -> None:
    async with session() as db:
        await db.execute(sa.delete(ProcessActivityRow).where(ProcessActivityRow.id == process_id))
        await db.commit()


async def reap_stale_process_activity() -> int:
    """Delete rows not refreshed for ``PROCESS_ACTIVITY_STALE_SECONDS`` (a
    crashed process never deletes its own). Returns how many."""
    async with session() as db:
        result = await db.execute(
            sa.delete(ProcessActivityRow).where(
                ProcessActivityRow.updated_at
                < sa.func.clock_timestamp() - timedelta(seconds=PROCESS_ACTIVITY_STALE_SECONDS)
            )
        )
        await db.commit()
        return result.rowcount or 0
