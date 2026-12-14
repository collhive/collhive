"""Query helpers for the Chat Policy guard's policy resolution.

Private to ``backend/agents/chat_policy.py`` — the module
``resolve_effective_policy`` lives in. It runs pre-flight, before routing, on
the Supervisor turn's own already-open session (see
``backend/services/_supervisor.py``'s docstring for why that session must
not be duplicated). Every function here takes the CALLER's ``db`` and never
opens one of its own.

No precedence logic lives here — every function is a thin, literal wrapper
around one query, unchanged from what used to live inline in
``backend/agents/chat_policy.py``. The resolution precedence (a profile
override replaces the workspace default; ``enabled=false`` exempts — see
that module's docstring) stays there;
this module only stops that file from having to import ``sqlalchemy``/``backend.db.models`` itself.

Do NOT add a function here that opens its own session — that would be a
DIFFERENT connection from the one the turn is holding.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.platform import SystemConfig
from backend.db.models.security_profiles import SecurityProfile
from backend.services.effective_access import effective_profile_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_system_config(db: AsyncSession) -> SystemConfig | None:
    """Wraps the original ``resolve_effective_policy``'s ``db.get(SystemConfig, 1)``."""
    return await db.get(SystemConfig, 1)


async def get_user_security_profile(db: AsyncSession, user_id: UUID) -> SecurityProfile | None:
    """*user_id*'s security profile, whose chat policy (when
    ``chat_policy_override``) replaces the workspace default's.
    Read fresh (a join on the user's column,
    ``populate_existing``) so a long-lived session — the scheduler's —
    never resolves an assignment from a stale identity map."""
    result = await db.execute(
        select(SecurityProfile)
        .where(SecurityProfile.id == effective_profile_id(user_id))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()
