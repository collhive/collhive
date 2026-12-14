"""Shared identity markers for the seeded dev-bypass admin
(role half removed with roles).

``backend.auth.dev.get_or_create_dev_admin`` seeds exactly one
``dev:bypass``-subject ``User`` row (``role = 'admin'``) on first use of
``DEV_AUTH_BYPASS``. Once the bypass is turned off again, the row stays in
the table (nothing deletes a seeded row just because the flag flipped);
without the helpers below it would keep showing up in the users list and
in ``count_admins_able_to_sign_in`` even though nothing can ever sign in as
it again.

**Why this lives in ``backend/services/`` and not on ``backend.auth.dev``
itself:** ``backend.services._auth_shared`` is a LOWER layer that
``backend.auth.dev`` itself depends on, and it needs ``DEV_SSO_SUBJECT`` to
exclude the seed user from every "admins able to sign in" count — importing it back from
``backend.auth.dev`` would be an
import cycle. One dependency-light module lets ``_auth_shared.py``,
``admin_users.py``, ``actor.py``, ``backend/db/seed.py`` and
``backend/auth/dev.py`` share the SAME constant and predicate, so "is this
row the dev-bypass seed" has one answer everywhere.

The seed user is identified by ``users.sso_subject`` alone — no
admin-facing API, tool or migration ever writes that column (SSO writes it
from the IdP's ``sub`` claim, which never has this shape; local accounts
never have one). The seed ROLE and every role-side refusal went with the
``roles`` table: what remains is the user half — hidden from the
users list and refused reactivation while the bypass is off, deactivated
at boot while it is off, never counted as an admin able to sign in, and
never re-roled (the bypass promises an admin).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from backend.constants import DEFAULT_DEV_AUTH_BYPASS, ENV_DEV_AUTH_BYPASS, env_bool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# The literal sso_subject ``get_or_create_dev_admin`` upserts on/looks up
# by — the one identity marker no admin-facing API can write, and therefore
# the sole basis for "is this row the dev-bypass seed".
DEV_SSO_SUBJECT = "dev:bypass"


def dev_auth_bypass_enabled() -> bool:
    """Whether ``DEV_AUTH_BYPASS`` is currently on, read fresh from the
    environment through ``env_bool`` — the same read every other
    dev-bypass call site performs (``backend/main.py``, ``backend/api/
    tenant.py``; the default is a bool and empty means unset),
    centralized here so the filter/refusal/boot call sites
    don't each re-type it."""
    return env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)


def is_dev_seed_user(user: User) -> bool:
    """True iff *user* is the dev-bypass seed user.

    Identified by the literal ``sso_subject`` marker — the SAME lookup key
    ``get_or_create_dev_admin`` already uses to find this row — never by
    email, which is cosmetic and can change across a reboot via
    ``DEV_AUTH_EMAIL``.
    """
    return user.sso_subject == DEV_SSO_SUBJECT


async def connect_dev_seed_user_to_all_personas(db: AsyncSession, user_id: UUID) -> int:
    """Connect the dev-bypass seed user to every SHARED persona that exists
    (access is persona connections only, so a
    dev admin with none could not chat at all). Dev tooling only: called
    when the seed user is created and at every boot with the bypass on
    (``backend.db.seed.seed_dev_admin_persona_connections``), so personas
    created or re-seeded since are picked up on the next restart.

    Idempotent (``ON CONFLICT DO NOTHING`` on the connection's unique
    pair); writes no audit row — this is a dev seed, not an admin action.
    Flushes on the caller's session; the caller commits. Returns how many
    connections it added.
    """
    persona_ids = (await db.execute(select(Persona.id))).scalars().all()
    if not persona_ids:
        return 0
    result = await db.execute(
        pg_insert(UserPersona)
        .values([{"user_id": user_id, "persona_id": pid} for pid in persona_ids])
        .on_conflict_do_nothing(index_elements=["user_id", "persona_id"])
        .returning(UserPersona.id)
    )
    return len(result.all())
