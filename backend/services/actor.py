"""The caller identity the service layer accepts, in place of an ORM ``User``.

Services take an ``Actor``, never a ``backend.db.models.identity.User``. Two
reasons, one structural and one security:

**Structural.** Consumers may not import ``backend.db.models`` (see
``docs/claude-roles/CLAUDE-CODER.md`` § "All database access goes through backend/services/"), so
they cannot even *name* ``User`` to pass one. Removing the ``db`` parameter from
service signatures without also removing ``User`` would leave the rule
unsatisfiable — every one of the 19 ``backend/admin_agent/tools`` modules
imports ``User`` solely to type its ``actor`` parameter.

**Security.** A service handed a whole ``User`` row can read anything on it,
including lazy-loading relationships it was never meant to traverse. An
``Actor`` states exactly what a service is allowed to know about its caller.

Deliberately a value object, not a row: it is built once at the auth boundary
where the ``User`` is already loaded, so it costs no extra query, and it carries
no session, no identity map, and nothing lazily loadable. It is equally
constructible from an HTTP caller that never had a ``User`` row at all — which
is what lets a future out-of-process scheduler call the same service
functions unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import UUID

from backend.db.constants import UserRole
from backend.services._dev_seed import is_dev_seed_user
from backend.services.effective_access import boxes_of, effective_flags
from backend.services.usage_boxes import NO_USAGE, UsageBoxes

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.identity import User


@dataclass(frozen=True, slots=True)
class Actor:
    """Who is asking. Frozen: a service must not mutate its caller's identity.

    ``role`` is the user's fixed role (``backend.db.constants.UserRole``:
    ``admin`` or ``user``). ``is_dev_seed`` marks the dev-auth-bypass
    seed user (``sso_subject = 'dev:bypass'``); it no longer gates debug.
    ``debug_enabled`` is the user's debug grant (``users.debug_enabled``) — the only debug gate,
    read through ``backend.services.debug_gate.debug_payloads_allowed``. Both WebSockets
    rebuild the ``Actor`` from a freshly loaded row every turn, so a revoked
    grant stops debug on the next turn.
    """

    id: UUID
    email: str
    display_name: str
    role: str
    is_dev_seed: bool = False
    debug_enabled: bool = False
    # What the user is shown of their answers' tokens and estimated cost
    # (``users.usage_show_*``) - read through
    # ``backend.services.usage_view.visibility_of``, which lets the DEBUG
    # grant override it. Rebuilt with the Actor every turn, like the grant.
    usage: UsageBoxes = NO_USAGE
    # The effective answer detail level (``plain | balanced | technical``; None = not set),
    # resolved with the other flags and carried down to every prompt the turn writes.
    detail_level: str | None = None

    @classmethod
    def from_user(cls, user: User) -> Actor:
        """Build from the loaded ORM row at the auth boundary. Reads only
        plain columns, so it never triggers a lazy load."""
        return cls(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=user.role,
            is_dev_seed=is_dev_seed_user(user),
            debug_enabled=bool(user.debug_enabled),
            usage=boxes_of(user),
            detail_level=user.detail_level,
        )

    @classmethod
    async def for_user(cls, db: AsyncSession, user: User) -> Actor:
        """``from_user`` with the EFFECTIVE DEBUG grant and Show-usage value (direct or
        through a group): one cheap query, so it is built per request/turn and a
        group change takes effect on the next one. ``role`` is the EFFECTIVE role: ``admin`` when
        the user is one directly or through a members-are-admins group, else their own."""
        base = cls.from_user(user)
        flags = await effective_flags(db, user)
        return replace(
            base,
            role=UserRole.ADMIN.value if flags.is_admin else base.role,
            debug_enabled=flags.debug,
            usage=flags.usage,
            detail_level=flags.detail_level,
        )
