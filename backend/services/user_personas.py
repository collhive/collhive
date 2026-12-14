"""User <-> persona connections (``user_personas``).

HTTP-agnostic, like every service here: raises only ``ServiceError``
subclasses and is called by both the REST adapter
(``backend/api/admin/users.py``'s ``/{user_id}/personas`` routes) and the
Admin Control tools (``backend/admin_agent/tools/user_personas.py`` /
``user_personas_write.py``), so both entry paths write identical rows.

What a connection means: it IS the access model.
A user reaches exactly the skills and automations the personas they are
connected to offer (``backend.rbac.enforce``), the employee persona list
(``GET /api/personas``) is their connected, enabled personas, and a
conversation may only select those. The security profile is layered on top.

Rules decided here:

- **The dev-bypass seed user.** While ``DEV_AUTH_BYPASS`` is
  off the seed user is hidden from every admin surface; all three endpoints
  refuse it with ``ConflictError`` (409), mirroring ``reactivate_user``'s
  refusal of the same user. With the bypass on it is an ordinary user.
- **Connect is idempotent.** Connecting an already-connected pair returns
  the existing connection and writes no audit row (nothing changed) —
  same posture as ``attach_skill_to_persona``. The UNIQUE constraint is the
  DB-level backstop for two concurrent connects; the loser reads back the
  winner's row instead of surfacing an ``IntegrityError``.
- **Disconnect of a pair that isn't connected** is a ``NotFoundError`` (404),
  like ``detach_skill_from_persona``.
- **Disconnecting keeps the user's personal skills** taught on that persona
 they go dormant — unlisted, not invocable — and
  come back unchanged on reconnect.
- **Deletes cascade, never refuse.** Deleting a persona disconnects every
  user; deleting a user drops their connections — both via the FKs'
  ``ON DELETE CASCADE`` (migration 0104), nothing in this module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.schemas.personas import UserPersonaConnection
from backend.services._automations_shared import integrity_error_constraint_name
from backend.services._dev_seed import dev_auth_bypass_enabled, is_dev_seed_user
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

UNIQUE_CONSTRAINT = "uq_user_personas_user_persona"
# Postgres' default names for migration 0104's two unnamed FKs.
_FK_CONSTRAINTS = ("user_personas_user_id_fkey", "user_personas_persona_id_fkey")

_DEV_SEED_USER_HIDDEN_MESSAGE = (
    "The dev-auth-bypass seed user is hidden while DEV_AUTH_BYPASS is off for this "
    "backend; its persona connections can't be viewed or changed."
)


async def _load_user(db: AsyncSession, user_id: UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("User not found")
    if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
        raise ConflictError(_DEV_SEED_USER_HIDDEN_MESSAGE)
    return user


async def _connections(
    db: AsyncSession, user_id: UUID, persona_id: UUID | None = None
) -> list[UserPersonaConnection]:
    stmt = (
        select(UserPersona, Persona)
        .join(Persona, Persona.id == UserPersona.persona_id)
        .where(UserPersona.user_id == user_id)
        .order_by(Persona.name, Persona.id)
    )
    if persona_id is not None:
        stmt = stmt.where(UserPersona.persona_id == persona_id)
    return [
        UserPersonaConnection(
            persona_id=persona.id,
            name=persona.name,
            description=persona.description,
            icon_url=persona.icon_url,
            enabled=persona.enabled,
            connected_at=link.created_at,
        )
        for link, persona in (await db.execute(stmt)).all()
    ]


async def list_user_personas(user_id: UUID) -> list[UserPersonaConnection]:
    """The personas *user_id* is connected to, by persona name.

    Raises ``NotFoundError`` (404) for an unknown user, ``ConflictError``
    (409) for the hidden dev-bypass seed user.
    """
    async with session() as db:
        await _load_user(db, user_id)
        return await _connections(db, user_id)


async def connect_user_persona(
    actor: Actor, user_id: UUID, persona_id: UUID
) -> UserPersonaConnection:
    """Connect *user_id* to *persona_id*. Idempotent — see the module
    docstring.

    Raises ``NotFoundError`` (404) for an unknown user or persona,
    ``ConflictError`` (409) for the hidden dev-bypass seed user.
    """
    async with session() as db:
        user = await _load_user(db, user_id)
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        existing = await _connections(db, user_id, persona_id)
        if existing:
            return existing[0]

        try:
            async with db.begin_nested():
                db.add(UserPersona(user_id=user_id, persona_id=persona_id))
                await db.flush()
        except IntegrityError as e:
            constraint = integrity_error_constraint_name(e)
            if constraint == UNIQUE_CONSTRAINT:
                # A concurrent connect of the same pair won the race: its row
                # is the answer, and it wrote the audit row.
                return (await _connections(db, user_id, persona_id))[0]
            if constraint in _FK_CONSTRAINTS:
                # The user or persona was deleted between the checks above
                # and this insert.
                raise NotFoundError("User or persona not found") from e
            raise
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_PERSONA_CONNECTED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "persona_id": str(persona_id),
                "persona_name": persona.name,
            },
            tables_written=["user_personas"],
        )
        return (await _connections(db, user_id, persona_id))[0]


async def disconnect_user_persona(actor: Actor, user_id: UUID, persona_id: UUID) -> None:
    """Remove *user_id*'s connection to *persona_id*.

    Raises ``NotFoundError`` (404) for an unknown user or when the pair is
    not connected (including an unknown persona), ``ConflictError`` (409)
    for the hidden dev-bypass seed user.
    """
    async with session() as db:
        user = await _load_user(db, user_id)
        # One DELETE ... RETURNING, not read-then-delete: a persona deleted between a read and the
        # delete would
        # CASCADE the row away first, and the ORM delete would then match
        # nothing yet still report success and write an audit row for a
        # disconnect this call never performed.
        deleted = (
            await db.execute(
                delete(UserPersona)
                .where(UserPersona.user_id == user_id, UserPersona.persona_id == persona_id)
                .returning(UserPersona.id)
            )
        ).scalar_one_or_none()
        if deleted is None:
            raise NotFoundError("This user is not connected to this persona")
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_PERSONA_DISCONNECTED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "persona_id": str(persona_id),
            },
            tables_written=["user_personas"],
        )
