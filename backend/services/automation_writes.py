"""The workspace switch "Allow automations to write".

``system_config.automations_allow_writes`` (default on). Off: every AI step of every
automation runs read-only, as before the owners' approvals are kept but do
nothing. Read here by the run (to pick a step's ceiling), by the per-call chokepoint (so a
switch turned off mid-run stops the next write) and by the approval service.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.platform import SystemConfig


async def automations_allow_writes(db: AsyncSession) -> bool:
    """The switch's current value. A missing config row (nothing seeded) reads as the
    default, on."""
    value = (await db.execute(select(SystemConfig.automations_allow_writes).limit(1))).scalar()
    return True if value is None else bool(value)
