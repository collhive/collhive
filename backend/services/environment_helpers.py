"""The helper library (decisions 2026-10-21): scripts the model
keeps for itself in an execution environment, private per **user x persona x
environment**.

This module is the only place ``environment_helpers`` (and
``environment_session_helper_syncs``) is read or written. Like the other
environment services every function opens its own session, commits and closes
before it returns: no transaction is open while a sandbox runner call runs.

**Limits** are the environment's: ``helper_max_count`` helpers per scope and
``helper_max_bytes`` per helper (admin-set, defaults 20 and 64 KB). A save
past either is *refused* with a sentence telling the model what to do; nothing
is ever dropped automatically. Replacing a helper by name never
counts against the count.

**Names** are plain file names (``backend.environments.helpers``), unique per
scope case-insensitively. A save of an existing name replaces it.

**Content** is stored encrypted with the owner's per-user key (pgcrypto, as
conversation content). Admins read it through ``get_helper_for_admin`` (the
service decrypts with the owner's key): admins see everything and
may delete, and the code is recorded in the trace like any ``write_file``
content (no redaction).

**Scope** comes from the run, never from an argument: the user is the run's
user, the persona the run's persona, the environment one the persona attaches
(``resolve_environment``).

**Sessions.** A live session's ``/work/helpers`` holds one persona's helpers
(read-only copies); ``environment_session_helper_syncs`` records which
persona's and the digest (``backend.environments.helpers.helpers_digest``), so
the dispatch (``backend/environments/helper_sync.py``) re-syncs when the
persona changes or a helper is saved, replaced or deleted.

**Last used** is best-effort (``mark_used``): see ``backend.environments.helpers``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, text

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    McpServerKind,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import (
    EnvironmentHelper,
    EnvironmentSessionHelperSync,
    EnvironmentTool,
    ExecutionEnvironment,
)
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaServer
from backend.environments.helpers import (
    HelperRuleError,
    ListedHelper,
    validate_helper_description,
    validate_helper_name,
)
from backend.environments.manifest import takes_secrets
from backend.schemas.execution_environments import (
    EnvironmentHelperDetail,
    EnvironmentHelperOwner,
    EnvironmentHelperPersona,
    EnvironmentHelperSummary,
)
from backend.services._conversations_crypto import (
    decrypt_attachment_data,
    encrypt_attachment_data,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ServiceError
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

_NOT_FOUND = "Helper not found"


class HelperRefusedError(ServiceError):
    """A save or delete the model is told to fix; the message is the sentence."""


@dataclass(frozen=True)
class HelperMeta:
    id: UUID
    name: str
    description: str
    byte_size: int
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None


@dataclass(frozen=True)
class HelperScope:
    """One environment the run's persona attaches, with its helper limits."""

    environment_id: UUID
    display_name: str
    helper_max_count: int
    helper_max_bytes: int


def _meta(row: EnvironmentHelper) -> HelperMeta:
    return HelperMeta(
        id=row.id,
        name=row.name,
        description=row.description,
        byte_size=row.byte_size,
        created_at=row.created_at,
        updated_at=row.updated_at,
        last_used_at=row.last_used_at,
    )


def _scope_where(user_id: UUID, persona_id: UUID, environment_id: UUID):
    return (
        EnvironmentHelper.user_id == user_id,
        EnvironmentHelper.persona_id == persona_id,
        EnvironmentHelper.environment_id == environment_id,
    )


# --- which environment ------------------------------------------------------------------


async def attached_environments(persona_id: UUID) -> list[HelperScope]:
    """The enabled environments *persona_id* attaches (``persona_servers``),
    by display name, with their helper limits."""
    async with session() as db:
        rows = (
            await db.execute(
                select(McpServer, ExecutionEnvironment)
                .join(PersonaServer, PersonaServer.mcp_server_id == McpServer.id)
                .join(ExecutionEnvironment, ExecutionEnvironment.id == McpServer.id)
                .where(
                    PersonaServer.persona_id == persona_id,
                    McpServer.kind == McpServerKind.ENVIRONMENT,
                    McpServer.enabled.is_(True),
                )
                .order_by(func.lower(McpServer.display_name))
            )
        ).all()
        return [
            HelperScope(
                environment_id=server.id,
                display_name=server.display_name,
                helper_max_count=env.helper_max_count,
                helper_max_bytes=env.helper_max_bytes,
            )
            for server, env in rows
        ]


async def environment_takes_secrets(environment_id: UUID) -> bool:
    """Whether the environment takes secrets (``manifest.takes_secrets``): no helper is kept,
    saved or synced there, because no code written by the model may run where a secret goes."""
    async with session() as db:
        schemas = (
            (
                await db.execute(
                    select(EnvironmentTool.input_schema).where(
                        EnvironmentTool.environment_id == environment_id
                    )
                )
            )
            .scalars()
            .all()
        )
        declared = (
            await db.execute(
                select(ExecutionEnvironment.settings).where(
                    ExecutionEnvironment.id == environment_id
                )
            )
        ).scalar_one_or_none()
    return takes_secrets(schemas, declared)


async def resolve_environment(
    persona_id: UUID, requested: object, user_id: UUID | None = None
) -> HelperScope:
    """The environment a helper tool call is about: the one *requested* (its
    display name, or its id) among those the persona attaches, or the only
    one when none is named. ``HelperRefusedError`` (the model's sentence)
    when the persona attaches none, several without a name, or not that one.
    With *user_id*, an environment whose server the user's security profile
    denies is left out like one the persona does not attach."""
    environments = await attached_environments(persona_id)
    denied: list[HelperScope] = []
    if user_id is not None and environments:
        # Local import: backend.rbac.enforce reaches the built-in registry,
        # which imports this module.
        from backend.rbac.enforce import get_profile_rules

        async with session() as db:
            rules = await get_profile_rules(user_id, db)
        if rules is not None:
            denied = [e for e in environments if rules.denies_server(e.environment_id)]
            environments = [e for e in environments if e not in denied]
    if denied:
        wanted_denied = isinstance(requested, str) and any(
            str(e.environment_id) == requested.strip()
            or e.display_name.lower() == requested.strip().lower()
            for e in denied
        )
        if wanted_denied or not environments:
            raise HelperRefusedError(
                "Your security profile does not allow that environment, so helpers cannot "
                "be used there."
            )
    if not environments:
        raise HelperRefusedError(
            "Helpers need an execution environment, and this persona attaches none."
        )
    names = ", ".join(f"'{e.display_name}'" for e in environments)
    if requested is None or (isinstance(requested, str) and not requested.strip()):
        if len(environments) == 1:
            return environments[0]
        raise HelperRefusedError(
            f"This persona has several environments ({names}): say which one with 'environment'."
        )
    if not isinstance(requested, str):
        raise HelperRefusedError("environment must be the environment's name.")
    wanted = requested.strip()
    for env in environments:
        if str(env.environment_id) == wanted or env.display_name.lower() == wanted.lower():
            return env
    raise HelperRefusedError(
        f"This persona has no environment called '{wanted}'; its environments are {names}."
    )


# --- the model's own helpers -------------------------------------------------------------


async def list_helpers(user_id: UUID, persona_id: UUID, environment_id: UUID) -> list[HelperMeta]:
    """The scope's helpers, by name."""
    async with session() as db:
        rows = (
            await db.execute(
                select(EnvironmentHelper)
                .where(*_scope_where(user_id, persona_id, environment_id))
                .order_by(func.lower(EnvironmentHelper.name))
            )
        ).scalars()
        return [_meta(r) for r in rows]


async def listed_helpers(
    user_id: UUID, persona_id: UUID, environment_id: UUID, limit: int | None = None
) -> list[ListedHelper]:
    """The scope's helpers as the tool description lists them: at most *limit*
    (the environment's count limit when None), oldest first, so a scope that
    somehow holds more than its limit lists the earliest saved."""
    async with session() as db:
        if limit is None:
            limit = (
                await db.execute(
                    select(ExecutionEnvironment.helper_max_count).where(
                        ExecutionEnvironment.id == environment_id
                    )
                )
            ).scalar_one_or_none() or 0
        rows = (
            await db.execute(
                select(EnvironmentHelper.name, EnvironmentHelper.description)
                .where(*_scope_where(user_id, persona_id, environment_id))
                .order_by(EnvironmentHelper.created_at, EnvironmentHelper.id)
                .limit(limit)
            )
        ).all()
        return [ListedHelper(name=n, description=d) for n, d in rows]


async def helper_contents(
    user_id: UUID, persona_id: UUID, environment_id: UUID
) -> list[tuple[HelperMeta, bytes]]:
    """The scope's helpers with their decrypted code, by name."""
    async with session() as db:
        rows = (
            (
                await db.execute(
                    select(EnvironmentHelper)
                    .where(*_scope_where(user_id, persona_id, environment_id))
                    .order_by(func.lower(EnvironmentHelper.name))
                )
            )
            .scalars()
            .all()
        )
        return [
            (_meta(r), await decrypt_attachment_data(db, bytes(r.content), user_id)) for r in rows
        ]


async def save_helper(
    user_id: UUID,
    persona_id: UUID,
    scope: HelperScope,
    *,
    name: object,
    description: object,
    content: object,
) -> tuple[HelperMeta, bool]:
    """Create or replace the helper called *name* in the scope. Returns
    ``(helper, replaced)``. ``HelperRefusedError`` carries the sentence the
    model reads: a rule broken by name/description/content, content over the
    environment's size limit, or a NEW helper past its count limit (replace or
    delete one first; nothing is dropped)."""
    try:
        clean_name = validate_helper_name(name)
        clean_description = validate_helper_description(description)
    except HelperRuleError as exc:
        raise HelperRefusedError(str(exc)) from exc
    if not isinstance(content, str) or not content:
        raise HelperRefusedError("content is required: the helper's full text.")
    if "\x00" in content:
        raise HelperRefusedError("content must be text: it contains a NUL character.")
    data = content.encode("utf-8")
    if len(data) > scope.helper_max_bytes:
        raise HelperRefusedError(
            f"The helper is {len(data)} bytes; this environment keeps helpers of at most "
            f"{scope.helper_max_bytes} bytes. Split it into smaller helpers or trim it."
        )
    async with session() as db:
        # One writer per scope at a time, so the count check cannot be raced
        # past by two saves of two new names.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"environment_helpers:{user_id}:{persona_id}:{scope.environment_id}"},
        )
        existing = (
            await db.execute(
                select(EnvironmentHelper).where(
                    *_scope_where(user_id, persona_id, scope.environment_id),
                    func.lower(EnvironmentHelper.name) == clean_name.lower(),
                )
            )
        ).scalar_one_or_none()
        encrypted = await encrypt_attachment_data(db, data, user_id)
        if existing is not None:
            existing.name = clean_name
            existing.description = clean_description
            existing.content = encrypted
            existing.byte_size = len(data)
            existing.updated_at = func.clock_timestamp()
            row = existing
        else:
            count = (
                await db.execute(
                    select(func.count())
                    .select_from(EnvironmentHelper)
                    .where(*_scope_where(user_id, persona_id, scope.environment_id))
                )
            ).scalar_one()
            if count >= scope.helper_max_count:
                raise HelperRefusedError(
                    f"The helper library of this persona in «{scope.display_name}» is full "
                    f"({count} of {scope.helper_max_count}). Nothing was saved: replace one "
                    "by saving under its name, or delete one with delete_helper first."
                )
            row = EnvironmentHelper(
                user_id=user_id,
                persona_id=persona_id,
                environment_id=scope.environment_id,
                name=clean_name,
                description=clean_description,
                content=encrypted,
                byte_size=len(data),
                created_at=func.clock_timestamp(),
                updated_at=func.clock_timestamp(),
            )
            db.add(row)
        await db.commit()
        await db.refresh(row)
        return _meta(row), existing is not None


async def delete_helper(
    user_id: UUID, persona_id: UUID, environment_id: UUID, name: object
) -> HelperMeta:
    """Delete the helper called *name* from the scope. ``HelperRefusedError``
    when there is none (the same sentence whoever else has one)."""
    try:
        clean_name = validate_helper_name(name)
    except HelperRuleError as exc:
        raise HelperRefusedError(str(exc)) from exc
    async with session() as db:
        row = (
            await db.execute(
                select(EnvironmentHelper).where(
                    *_scope_where(user_id, persona_id, environment_id),
                    func.lower(EnvironmentHelper.name) == clean_name.lower(),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HelperRefusedError(
                f"You have no helper called '{clean_name}' here; it may already be deleted."
            )
        meta = _meta(row)
        await db.delete(row)
        await db.commit()
        return meta


async def mark_used(
    user_id: UUID, persona_id: UUID, environment_id: UUID, names: Iterable[str]
) -> None:
    """Stamp ``last_used_at`` on the scope's helpers called *names*
    (best-effort: a failure is logged, never raised)."""
    wanted = [n.lower() for n in names]
    if not wanted:
        return
    try:
        async with session() as db:
            await db.execute(
                EnvironmentHelper.__table__.update()
                .where(
                    *_scope_where(user_id, persona_id, environment_id),
                    func.lower(EnvironmentHelper.name).in_(wanted),
                )
                .values(last_used_at=func.clock_timestamp())
            )
            await db.commit()
    except Exception:
        logger.warning("could not record helper use", exc_info=True)


# --- the session's copy ------------------------------------------------------------------


async def get_sync(session_id: UUID) -> tuple[UUID, str] | None:
    """``(persona id, digest)`` of what the session's ``/work/helpers`` holds,
    None when nothing was ever synced."""
    async with session() as db:
        row = await db.get(EnvironmentSessionHelperSync, session_id)
        return (row.persona_id, row.digest) if row is not None else None


async def clear_sync(session_id: UUID) -> None:
    """Forget what the session's ``/work/helpers`` holds (a sync is about to
    rewrite it, or just failed): the next call syncs again."""
    async with session() as db:
        await db.execute(
            text("DELETE FROM environment_session_helper_syncs WHERE session_id = :s"),
            {"s": session_id},
        )
        await db.commit()


async def record_sync(session_id: UUID, persona_id: UUID, digest: str) -> None:
    async with session() as db:
        await db.execute(
            text(
                "INSERT INTO environment_session_helper_syncs (session_id, persona_id, digest) "
                "VALUES (:s, :p, :d) ON CONFLICT (session_id) DO UPDATE "
                "SET persona_id = :p, digest = :d, synced_at = now()"
            ),
            {"s": session_id, "p": persona_id, "d": digest},
        )
        await db.commit()


# --- the admin's view --------------------------------------------------------------------


def _summary(h: EnvironmentHelper, u: User, p: Persona) -> dict:
    return {
        "id": h.id,
        "user": EnvironmentHelperOwner(id=u.id, email=u.email, display_name=u.display_name),
        "persona": EnvironmentHelperPersona(id=p.id, name=p.name),
        "name": h.name,
        "description": h.description,
        "byte_size": h.byte_size,
        "created_at": h.created_at,
        "updated_at": h.updated_at,
        "last_used_at": h.last_used_at,
    }


async def list_for_environment(environment_id: UUID) -> list[EnvironmentHelperSummary]:
    """Every user's helpers of one environment (no code), newest change first.
    ``NotFoundError`` for an unknown environment."""
    async with session() as db:
        if await db.get(ExecutionEnvironment, environment_id) is None:
            raise NotFoundError("Execution environment not found")
        rows = (
            await db.execute(
                select(EnvironmentHelper, User, Persona)
                .join(User, User.id == EnvironmentHelper.user_id)
                .join(Persona, Persona.id == EnvironmentHelper.persona_id)
                .where(EnvironmentHelper.environment_id == environment_id)
                .order_by(EnvironmentHelper.updated_at.desc(), EnvironmentHelper.id)
            )
        ).all()
        return [EnvironmentHelperSummary(**_summary(h, u, p)) for h, u, p in rows]


async def get_helper_for_admin(environment_id: UUID, helper_id: UUID) -> EnvironmentHelperDetail:
    """One helper with its code (decrypted with the owner's key).
    ``NotFoundError`` when it is not this environment's."""
    async with session() as db:
        found = (
            await db.execute(
                select(EnvironmentHelper, User, Persona)
                .join(User, User.id == EnvironmentHelper.user_id)
                .join(Persona, Persona.id == EnvironmentHelper.persona_id)
                .where(
                    EnvironmentHelper.id == helper_id,
                    EnvironmentHelper.environment_id == environment_id,
                )
            )
        ).first()
        if found is None:
            raise NotFoundError(_NOT_FOUND)
        h, u, p = found
        code = (await decrypt_attachment_data(db, bytes(h.content), u.id)).decode(
            "utf-8", errors="replace"
        )
        return EnvironmentHelperDetail(**_summary(h, u, p), content=code)


async def admin_delete_helper(actor: Actor, environment_id: UUID, helper_id: UUID) -> None:
    """Delete one user's helper and write the ``audit_admin_actions`` row
    (``environment_helper_deleted``). ``NotFoundError`` (404) when it is not
    this environment's. A running session keeps its copy until its next sync
    (the owner's next call, which sees the digest changed)."""
    async with session() as db:
        row = (
            await db.execute(
                select(EnvironmentHelper).where(
                    EnvironmentHelper.id == helper_id,
                    EnvironmentHelper.environment_id == environment_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError(_NOT_FOUND)
        payload = {
            "helper_id": str(row.id),
            "environment_id": str(environment_id),
            "user_id": str(row.user_id),
            "persona_id": str(row.persona_id),
            "name": row.name,
            "byte_size": row.byte_size,
        }
        await db.delete(row)
        await db.commit()
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.ENVIRONMENT_HELPER_DELETED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload=payload,
        tables_written=["environment_helpers"],
    )
