"""Admin groups - CRUD, members, personas and settings.

HTTP-agnostic, like every service here: raises only ``ServiceError`` subclasses and is called
by the REST adapter (``backend/api/admin/groups.py``) and the Admin Control
tools, so both entry paths write identical rows and identical audit rows. What a group MEANS
at runtime (the combining rules) lives in ``backend.services.effective_access``; this module
only stores groups and reports on them.

Rules decided here:

- **Names** are unique ignoring case and surrounding whitespace; the SELECT pre-check is the
  primary gate, ``uq_groups_name_lower`` the race backstop, both a ``ConflictError`` (409)
  naming the clash. A group has a display name only (no slug).
- **One audit row per change** (``audit_admin_actions``, a ``GROUP_*`` type), written after the
  commit. A bulk call (several members, several personas) is ONE change and ONE row listing
  every id it touched: the call is a single transaction, so "what the admin did" is one fact,
  and a row per member would let a partly written audit trail stand for an all-or-nothing
  write. A call that changes nothing (a member already in, the same value again) writes no row.
- **Last-admin guard, inside the write transaction.** Removing members of an admin group,
  unmarking the flag and deleting an admin group each call
  ``_auth_shared.would_leave_no_admin_after_group_change`` BEFORE the write and BEFORE the
  commit, on the same session: it takes the tenant-config row lock, so two concurrent changes
  that would each leave one admin serialise, and the second one sees the first one's committed
  result and is refused (409). Checking after the commit, or in a separate transaction, lets
  both through. The group row is locked first (``FOR UPDATE``) by every group write, then the
  tenant row, so the lock order is the same everywhere.
- **The dev-bypass seed user is never a member candidate** (422 when named in an add, never in
  the candidate listing), whether or not ``DEV_AUTH_BYPASS`` is on: it is a tooling account,
  not part of the workforce. A seed user already in a group can still be removed.
- **A deactivated user may be added and keeps their membership** (decision 2026-11-13): it has
  no effect while they are inactive and reactivation restores it. Members show ``active``.
- **Deleting a group with members is allowed.** ``delete_preview`` says what the members lose
  (personas they would no longer reach at all, a profile that changes or goes, DEBUG, a lower
  Show usage, the admin role), each judged against their direct assignments and their other
  groups; ``delete_group`` records the same numbers in its audit row.
- **Precedence** (``profile_precedence``, unique, lower = higher): a new group takes the next
  number, ``reorder_groups`` rewrites every group's number in one transaction (a swap needs
  the constraint to be deferrable). Both take an advisory transaction lock so two writers
  cannot pick the same numbers; a deferred-unique violation that still slips through at commit
  is a ``ConflictError``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from backend.constants import (
    GROUP_MEMBER_CANDIDATES_DEFAULT_LIMIT,
    GROUP_MEMBER_CANDIDATES_MAX_LIMIT,
    GROUP_PRECEDENCE_LOCK_KEY,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
)
from backend.db.models.groups import Group, GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.security_profiles import SecurityProfile
from backend.schemas.groups import (
    AdminGroupDeletePreview,
    AdminGroupListItem,
    AdminGroupMemberItem,
    AdminGroupMembersResult,
    AdminGroupPersonaItem,
    AdminGroupPersonasResult,
    AdminGroupResponse,
    MemberCandidate,
    PersonaLoss,
)
from backend.schemas.usage import UsageBoxesIn, UsageBoxesOut
from backend.services import _auth_shared
from backend.services._automations_shared import integrity_error_constraint_name
from backend.services._dev_seed import DEV_SSO_SUBJECT
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.detail_level import check_detail_level
from backend.services.effective_access import (
    EffectiveAccess,
    effective_access_batch,
    effective_admin_condition,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NAME_UNIQUE_INDEX = "uq_groups_name_lower"
PRECEDENCE_UNIQUE = "uq_groups_profile_precedence"
MEMBER_UNIQUE = "uq_group_members_group_user"
PERSONA_UNIQUE = "uq_group_personas_group_persona"

_DEV_SEED_MESSAGE = (
    "The dev-auth-bypass seed user is a tooling account and cannot be a group member."
)
_LAST_ADMIN_MESSAGE = (
    "Cannot {verb}: it would leave no active admin able to sign in. Make another user an "
    "admin first."
)
_OWN_ADMIN_MESSAGE = (
    "Cannot {verb}: it would remove your own admin rights. Another admin has to do it."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValidationError("name must not be blank")
    return name


def _name_conflict(name: str) -> ConflictError:
    return ConflictError(
        f"A group named {name!r} already exists - group names must be unique, regardless of "
        "letter case."
    )


async def _check_name_free(db: AsyncSession, name: str, *, exclude_id: UUID | None) -> None:
    stmt = sa.select(Group.name).where(sa.func.lower(Group.name) == sa.func.lower(name))
    if exclude_id is not None:
        stmt = stmt.where(Group.id != exclude_id)
    existing = (await db.execute(stmt)).scalars().first()
    if existing is not None:
        raise _name_conflict(existing)


async def _load(db: AsyncSession, group_id: UUID, *, lock: bool = False) -> Group:
    stmt = sa.select(Group).where(Group.id == group_id).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    group = (await db.execute(stmt)).scalar_one_or_none()
    if group is None:
        raise NotFoundError("Group not found")
    return group


async def _lock_precedence(db: AsyncSession) -> None:
    await db.execute(sa.select(sa.func.pg_advisory_xact_lock(GROUP_PRECEDENCE_LOCK_KEY)))


async def _commit(db: AsyncSession) -> None:
    """Commit; a deferred uniqueness violation surfaces here, at commit."""
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        constraint = integrity_error_constraint_name(e)
        if constraint == PRECEDENCE_UNIQUE:
            raise ConflictError("The group order changed under you; reload and try again.") from e
        if constraint == NAME_UNIQUE_INDEX:
            raise ConflictError("A group with that name already exists.") from e
        raise


def _audit(
    actor: Actor, action: AdminActionType, group: Group, tables: list[str], **payload: object
) -> None:
    write_admin_action(
        admin_user_id=actor.id,
        action_type=action,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"group_id": str(group.id), "group_name": group.name, **payload},
        tables_written=tables,
    )


async def _counts(db: AsyncSession, group_ids: list[UUID]) -> tuple[dict, dict]:
    members = dict(
        (
            await db.execute(
                sa.select(GroupMember.group_id, sa.func.count())
                .where(GroupMember.group_id.in_(group_ids))
                .group_by(GroupMember.group_id)
            )
        ).all()
    )
    personas = dict(
        (
            await db.execute(
                sa.select(GroupPersona.group_id, sa.func.count())
                .where(GroupPersona.group_id.in_(group_ids))
                .group_by(GroupPersona.group_id)
            )
        ).all()
    )
    return members, personas


async def _profile_names(db: AsyncSession, groups: Iterable[Group]) -> dict[UUID, str]:
    ids = {g.security_profile_id for g in groups if g.security_profile_id is not None}
    if not ids:
        return {}
    rows = await db.execute(
        sa.select(SecurityProfile.id, SecurityProfile.name).where(SecurityProfile.id.in_(ids))
    )
    return dict(rows.all())


def _list_item(
    g: Group, members: int, personas: int, profile_names: dict[UUID, str]
) -> AdminGroupListItem:
    return AdminGroupListItem(
        id=g.id,
        name=g.name,
        member_count=members,
        persona_count=personas,
        security_profile_id=g.security_profile_id,
        security_profile_name=profile_names.get(g.security_profile_id),
        profile_precedence=g.profile_precedence,
        debug_enabled=g.debug_enabled,
        usage=UsageBoxesOut(
            model=g.usage_show_model, tokens=g.usage_show_tokens, cost=g.usage_show_cost
        ),
        detail_level=g.detail_level,
        members_are_admins=g.members_are_admins,
        created_at=g.created_at,
        updated_at=g.updated_at,
    )


async def _response(db: AsyncSession, group: Group) -> AdminGroupResponse:
    members_n, personas_n = await _counts(db, [group.id])
    names = await _profile_names(db, [group])
    base = _list_item(group, members_n.get(group.id, 0), personas_n.get(group.id, 0), names)
    member_rows = (
        await db.execute(
            sa.select(User, GroupMember.created_at)
            .join(GroupMember, GroupMember.user_id == User.id)
            .where(GroupMember.group_id == group.id)
            .order_by(User.display_name, User.email)
        )
    ).all()
    persona_rows = (
        (
            await db.execute(
                sa.select(Persona)
                .join(GroupPersona, GroupPersona.persona_id == Persona.id)
                .where(GroupPersona.group_id == group.id)
                .order_by(Persona.name, Persona.id)
            )
        )
        .scalars()
        .all()
    )
    return AdminGroupResponse(
        **base.model_dump(),
        members=[
            AdminGroupMemberItem(
                user_id=u.id,
                email=u.email,
                display_name=u.display_name,
                role=u.role,
                active=u.active,
                added_at=added,
            )
            for u, added in member_rows
        ],
        personas=[
            AdminGroupPersonaItem(
                persona_id=p.id, name=p.name, enabled=p.enabled, icon_url=p.icon_url
            )
            for p in persona_rows
        ],
    )


async def _refuse_if_last_admin(db: AsyncSession, verb: str, **change: object) -> None:
    """The last-admin guard, on the caller's write transaction (see the module docstring)."""
    if await _auth_shared.would_leave_no_admin_after_group_change(db, **change):
        raise ConflictError(_LAST_ADMIN_MESSAGE.format(verb=verb))


async def _loses_own_admin(
    db: AsyncSession,
    actor: Actor,
    *,
    remove_members: Sequence[tuple[UUID, UUID]] = (),
    admin_group: UUID | None = None,
) -> bool:
    """Whether the pending group change would leave the acting admin themselves not an admin:
    they are one now (own role or a ``members_are_admins`` group) and would not be after."""
    before = effective_admin_condition()
    after = effective_admin_condition(
        ignore_memberships=list(remove_members), ignore_admin_group=admin_group
    )
    row = (
        await db.execute(
            sa.select(before.label("before"), after.label("after")).where(User.id == actor.id)
        )
    ).first()
    return row is not None and bool(row.before) and not row.after


async def _refuse_own_admin_loss(
    db: AsyncSession,
    actor: Actor,
    verb: str,
    *,
    remove_members: Sequence[tuple[UUID, UUID]] = (),
    admin_group: UUID | None = None,
) -> None:
    """Mirror the Users page's refusal to change your own role: an admin may not make a group
    change that leaves THEMSELVES not an admin (removing themselves from an admin group,
    unmarking or deleting one). They keep it if their direct role, or another admin group, still
    grants it. MUST run after ``_refuse_if_last_admin``: that call takes the tenant-config lock,
    and this read has to happen under it, or two concurrent self-removals from two different
    admin groups both pass and the admin loses their rights."""
    if await _loses_own_admin(db, actor, remove_members=remove_members, admin_group=admin_group):
        raise ConflictError(_OWN_ADMIN_MESSAGE.format(verb=verb))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


async def list_groups() -> list[AdminGroupListItem]:
    """Every group in precedence order, with member and persona counts."""
    async with session() as db:
        groups = list(
            (await db.execute(sa.select(Group).order_by(Group.profile_precedence))).scalars().all()
        )
        if not groups:
            return []
        members, personas = await _counts(db, [g.id for g in groups])
        names = await _profile_names(db, groups)
        return [_list_item(g, members.get(g.id, 0), personas.get(g.id, 0), names) for g in groups]


async def get_group(group_id: UUID) -> AdminGroupResponse:
    """One group with its members, personas and settings. ``NotFoundError`` (404)."""
    async with session() as db:
        return await _response(db, await _load(db, group_id))


async def member_candidates(
    group_id: UUID, *, search: str | None = None, limit: int = GROUP_MEMBER_CANDIDATES_DEFAULT_LIMIT
) -> list[MemberCandidate]:
    """Users who could be added to the group: not already members, never the dev-bypass seed
    user. Deactivated users are listed (``active=False``): they may be added. ``search``
    matches email or display name. ``NotFoundError`` (404) for an unknown group."""
    async with session() as db:
        await _load(db, group_id)
        stmt = (
            sa.select(User)
            .where(
                User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT),
                ~sa.exists().where(
                    GroupMember.group_id == group_id, GroupMember.user_id == User.id
                ),
            )
            .order_by(User.display_name, User.email)
            .limit(max(1, min(limit, GROUP_MEMBER_CANDIDATES_MAX_LIMIT)))
        )
        if search and search.strip():
            term = f"%{search.strip()}%"
            stmt = stmt.where(sa.or_(User.email.ilike(term), User.display_name.ilike(term)))
        return [
            MemberCandidate(
                user_id=u.id,
                email=u.email,
                display_name=u.display_name,
                role=u.role,
                active=u.active,
            )
            for u in (await db.execute(stmt)).scalars().all()
        ]


def _usage_dropped(before: EffectiveAccess, after: EffectiveAccess) -> bool:
    return before.usage.lost_by(after.usage)


async def _delete_preview(
    db: AsyncSession, group: Group, *, lock: bool = True, actor: Actor | None = None
) -> AdminGroupDeletePreview:
    member_users = list(
        (
            await db.execute(
                sa.select(User)
                .join(GroupMember, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == group.id)
            )
        )
        .scalars()
        .all()
    )
    before = await effective_access_batch(db, member_users)
    after = await effective_access_batch(db, member_users, exclude_group_id=group.id)

    lost: Counter[UUID] = Counter()
    profile_changed = profile_removed = debug_lost = usage_lost = admin_lost = level_changed = 0
    for u in member_users:
        b, a = before[u.id], after[u.id]
        lost.update(b.persona_ids - a.persona_ids)
        if b.profile_id != a.profile_id:
            profile_changed += 1
            profile_removed += a.profile_id is None
        debug_lost += b.debug and not a.debug
        usage_lost += _usage_dropped(b, a)
        admin_lost += b.is_admin and not a.is_admin
        level_changed += b.detail_level != a.detail_level
    names = {}
    if lost:
        names = dict(
            (
                await db.execute(sa.select(Persona.id, Persona.name).where(Persona.id.in_(lost)))
            ).all()
        )
    return AdminGroupDeletePreview(
        group_id=group.id,
        name=group.name,
        member_count=len(member_users),
        inactive_member_count=sum(1 for u in member_users if not u.active),
        personas_lost=sorted(
            (
                PersonaLoss(persona_id=p, name=names.get(p, str(p)), members_losing=n)
                for p, n in lost.items()
            ),
            key=lambda x: x.name.casefold(),
        ),
        profile_changed_members=profile_changed,
        profile_removed_members=profile_removed,
        debug_lost_members=debug_lost,
        usage_visibility_reduced_members=usage_lost,
        admin_lost_members=admin_lost,
        detail_level_changed_members=level_changed,
        would_leave_no_admin=(
            group.members_are_admins
            and await _auth_shared.would_leave_no_admin_after_group_change(
                db, delete_group=group.id, lock=lock
            )
        ),
        would_remove_own_admin=(
            actor is not None
            and group.members_are_admins
            and await _loses_own_admin(db, actor, admin_group=group.id)
        ),
    )


async def delete_preview(actor: Actor, group_id: UUID) -> AdminGroupDeletePreview:
    """What deleting the group would take away, for the confirm; ``would_remove_own_admin``
    says the acting admin would lose their own admin rights. Writes nothing.
    ``NotFoundError`` (404)."""
    async with session() as db:
        return await _delete_preview(db, await _load(db, group_id), lock=False, actor=actor)


# ---------------------------------------------------------------------------
# Group lifecycle
# ---------------------------------------------------------------------------


async def create_group(actor: Actor, name: str) -> AdminGroupResponse:
    """Create an empty group with the lowest precedence. ``ConflictError`` (409) on a taken
    name, ``ValidationError`` (422) on a blank one."""
    name = _clean_name(name)
    async with session() as db:
        await _lock_precedence(db)
        await _check_name_free(db, name, exclude_id=None)
        next_precedence = (
            await db.execute(sa.select(sa.func.coalesce(sa.func.max(Group.profile_precedence), 0)))
        ).scalar_one() + 1
        group = Group(name=name, profile_precedence=next_precedence)
        try:
            async with db.begin_nested():
                db.add(group)
                await db.flush()
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(name) from e
            raise
        await _commit(db)
        _audit(actor, AdminActionType.GROUP_CREATED, group, ["groups"])
        return await _response(db, group)


async def rename_group(actor: Actor, group_id: UUID, name: str) -> AdminGroupResponse:
    """Rename. ``NotFoundError``, ``ConflictError`` on a taken name, ``ValidationError`` on a
    blank one. The same name again writes no audit row."""
    name = _clean_name(name)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        previous = group.name
        if previous == name:
            return await _response(db, group)
        await _check_name_free(db, name, exclude_id=group_id)
        try:
            async with db.begin_nested():
                await db.execute(
                    sa.update(Group)
                    .where(Group.id == group_id)
                    .values(name=name, updated_at=sa.func.now())
                )
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(name) from e
            raise
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_RENAMED,
            group,
            ["groups"],
            previous_name=previous,
        )
        return await _response(db, group)


async def delete_group(actor: Actor, group_id: UUID) -> AdminGroupDeletePreview:
    """Delete the group, its memberships and persona links (CASCADE). Allowed with members;
    returns the same numbers ``delete_preview`` gives, computed in this transaction and
    recorded in the audit row. ``ConflictError`` (409) when it would leave no active admin
    able to sign in; ``NotFoundError`` (404)."""
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        preview = await _delete_preview(db, group)
        # Before the write, before the commit, on this transaction (module docstring).
        await _refuse_if_last_admin(db, f"delete group {group.name!r}", delete_group=group_id)
        # After the guard: it holds the tenant-config lock this read must happen under.
        await _refuse_own_admin_loss(
            db, actor, f"delete group {group.name!r}", admin_group=group_id
        )
        await db.execute(sa.delete(Group).where(Group.id == group_id))
        await _commit(db)
        _audit(
            actor,
            AdminActionType.GROUP_DELETED,
            group,
            ["groups", "group_members", "group_personas"],
            members_affected=preview.model_dump(mode="json", exclude={"group_id", "name"}),
        )
        return preview


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


def _unique(ids: Iterable[UUID]) -> list[UUID]:
    return list(dict.fromkeys(ids))


async def add_members(
    actor: Actor, group_id: UUID, user_ids: list[UUID]
) -> AdminGroupMembersResult:
    """Add users to the group. Idempotent: ids already in it are skipped. ``NotFoundError``
    (404) for an unknown group or user, ``ValidationError`` (422) when the dev-bypass seed
    user is named. A deactivated user may be added. One audit row for the call."""
    ids = _unique(user_ids)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        users = {
            u.id: u
            for u in (await db.execute(sa.select(User).where(User.id.in_(ids)))).scalars().all()
        }
        missing = [i for i in ids if i not in users]
        if missing:
            raise NotFoundError(f"User not found: {', '.join(str(m) for m in missing)}")
        if any(u.sso_subject == DEV_SSO_SUBJECT for u in users.values()):
            raise ValidationError(_DEV_SEED_MESSAGE)
        already = set(
            (
                await db.execute(
                    sa.select(GroupMember.user_id).where(
                        GroupMember.group_id == group_id, GroupMember.user_id.in_(ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        added = [i for i in ids if i not in already]
        if added:
            try:
                async with db.begin_nested():
                    db.add_all(GroupMember(group_id=group_id, user_id=i) for i in added)
                    await db.flush()
            except IntegrityError as e:
                if integrity_error_constraint_name(e) == MEMBER_UNIQUE:
                    raise ConflictError("A member was added concurrently; try again.") from e
                raise
            await _commit(db)
            _audit(
                actor,
                AdminActionType.GROUP_MEMBER_ADDED,
                group,
                ["group_members"],
                members=[{"user_id": str(i), "email": users[i].email} for i in added],
            )
        return AdminGroupMembersResult(group=await _response(db, group), changed=added)


async def remove_members(
    actor: Actor, group_id: UUID, user_ids: list[UUID], *, strict: bool = False
) -> AdminGroupMembersResult:
    """Remove users from the group; ids not in it are skipped (``strict=True``: a 404 when
    none of them is a member - the single-member DELETE). ``ConflictError`` (409) when it
    would leave no active admin able to sign in (the guard runs on this transaction, before
    the write). One audit row for the call."""
    ids = _unique(user_ids)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        rows = (
            await db.execute(
                sa.select(User.id, User.email)
                .join(GroupMember, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == group_id, GroupMember.user_id.in_(ids))
            )
        ).all()
        emails = {uid: email for uid, email in rows}
        removed = [i for i in ids if i in emails]
        if not removed:
            if strict:
                raise NotFoundError("This user is not a member of the group")
            return AdminGroupMembersResult(group=await _response(db, group), changed=[])
        await _refuse_if_last_admin(
            db,
            f"remove from group {group.name!r}",
            remove_members=[(group_id, i) for i in removed],
        )
        await _refuse_own_admin_loss(
            db,
            actor,
            f"remove from group {group.name!r}",
            remove_members=[(group_id, i) for i in removed],
        )
        await db.execute(
            sa.delete(GroupMember).where(
                GroupMember.group_id == group_id, GroupMember.user_id.in_(removed)
            )
        )
        await _commit(db)
        _audit(
            actor,
            AdminActionType.GROUP_MEMBER_REMOVED,
            group,
            ["group_members"],
            members=[{"user_id": str(i), "email": emails[i]} for i in removed],
        )
        return AdminGroupMembersResult(group=await _response(db, group), changed=removed)


# ---------------------------------------------------------------------------
# Personas
# ---------------------------------------------------------------------------


async def add_personas(
    actor: Actor, group_id: UUID, persona_ids: list[UUID]
) -> AdminGroupPersonasResult:
    """Connect the group's members to personas. Idempotent. ``NotFoundError`` (404) for an
    unknown group or persona. One audit row for the call."""
    ids = _unique(persona_ids)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        personas = {
            p.id: p
            for p in (await db.execute(sa.select(Persona).where(Persona.id.in_(ids))))
            .scalars()
            .all()
        }
        missing = [i for i in ids if i not in personas]
        if missing:
            raise NotFoundError(f"Persona not found: {', '.join(str(m) for m in missing)}")
        already = set(
            (
                await db.execute(
                    sa.select(GroupPersona.persona_id).where(
                        GroupPersona.group_id == group_id, GroupPersona.persona_id.in_(ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        added = [i for i in ids if i not in already]
        if added:
            try:
                async with db.begin_nested():
                    db.add_all(GroupPersona(group_id=group_id, persona_id=i) for i in added)
                    await db.flush()
            except IntegrityError as e:
                if integrity_error_constraint_name(e) == PERSONA_UNIQUE:
                    raise ConflictError("A persona was added concurrently; try again.") from e
                raise
            await _commit(db)
            _audit(
                actor,
                AdminActionType.GROUP_PERSONA_CONNECTED,
                group,
                ["group_personas"],
                personas=[{"persona_id": str(i), "name": personas[i].name} for i in added],
            )
        return AdminGroupPersonasResult(group=await _response(db, group), changed=added)


async def remove_personas(
    actor: Actor, group_id: UUID, persona_ids: list[UUID], *, strict: bool = False
) -> AdminGroupPersonasResult:
    """Disconnect personas from the group; ids not connected are skipped (``strict=True``: a
    404 when none was - the single-persona DELETE). One audit row for the call."""
    ids = _unique(persona_ids)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        rows = (
            await db.execute(
                sa.select(Persona.id, Persona.name)
                .join(GroupPersona, GroupPersona.persona_id == Persona.id)
                .where(GroupPersona.group_id == group_id, GroupPersona.persona_id.in_(ids))
            )
        ).all()
        names = dict(rows)
        removed = [i for i in ids if i in names]
        if not removed:
            if strict:
                raise NotFoundError("This persona is not connected to the group")
            return AdminGroupPersonasResult(group=await _response(db, group), changed=[])
        await db.execute(
            sa.delete(GroupPersona).where(
                GroupPersona.group_id == group_id, GroupPersona.persona_id.in_(removed)
            )
        )
        await _commit(db)
        _audit(
            actor,
            AdminActionType.GROUP_PERSONA_DISCONNECTED,
            group,
            ["group_personas"],
            personas=[{"persona_id": str(i), "name": names[i]} for i in removed],
        )
        return AdminGroupPersonasResult(group=await _response(db, group), changed=removed)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def set_security_profile(
    actor: Actor, group_id: UUID, profile_id: UUID | None
) -> AdminGroupResponse:
    """Set (or, with ``None``, clear) the group's security profile. ``NotFoundError`` (404)
    for an unknown group or profile. The same value writes no audit row."""
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        new_name: str | None = None
        if profile_id is not None:
            profile = await db.get(SecurityProfile, profile_id)
            if profile is None:
                raise NotFoundError("Security profile not found")
            new_name = profile.name
        previous = group.security_profile_id
        if previous == profile_id:
            return await _response(db, group)
        await db.execute(
            sa.update(Group)
            .where(Group.id == group_id)
            .values(security_profile_id=profile_id, updated_at=sa.func.now())
        )
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_SECURITY_PROFILE_CHANGED,
            group,
            ["groups"],
            previous_profile_id=str(previous) if previous else None,
            security_profile_id=str(profile_id) if profile_id else None,
            security_profile_name=new_name,
        )
        return await _response(db, group)


async def reorder_groups(actor: Actor, group_ids: list[UUID]) -> list[AdminGroupListItem]:
    """Set the groups' profile precedence: ``group_ids`` is EVERY group exactly once, highest
    precedence first. Rewrites the numbers 1..n in one transaction (a swap passes through
    duplicates, which the deferrable constraint allows until commit). ``ValidationError``
    (422) when the list is not exactly the set of groups. An unchanged order writes no audit
    row."""
    async with session() as db:
        await _lock_precedence(db)
        current = list(
            (await db.execute(sa.select(Group).order_by(Group.profile_precedence))).scalars().all()
        )
        wanted = set(group_ids)
        if len(wanted) != len(group_ids):
            raise ValidationError("A group may appear only once in the order.")
        if wanted != {g.id for g in current}:
            raise ValidationError("The order must list every group exactly once.")
        if [g.id for g in current] == list(group_ids):
            return await _list_items(db, current)
        previous = [str(g.id) for g in current]
        for position, gid in enumerate(group_ids, start=1):
            await db.execute(
                sa.update(Group)
                .where(Group.id == gid)
                .values(profile_precedence=position, updated_at=sa.func.now())
            )
        await _commit(db)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.GROUP_PRECEDENCE_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "previous_order": previous,
                "order": [str(g) for g in group_ids],
            },
            tables_written=["groups"],
        )
        fresh = list(
            (
                await db.execute(
                    sa.select(Group)
                    .order_by(Group.profile_precedence)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        return await _list_items(db, fresh)


async def _list_items(db: AsyncSession, groups: list[Group]) -> list[AdminGroupListItem]:
    if not groups:
        return []
    members, personas = await _counts(db, [g.id for g in groups])
    names = await _profile_names(db, groups)
    return [_list_item(g, members.get(g.id, 0), personas.get(g.id, 0), names) for g in groups]


async def set_debug_enabled(actor: Actor, group_id: UUID, enabled: bool) -> AdminGroupResponse:
    """Grant or revoke DEBUG for every member (on if direct or any group grants it). The same
    value writes no audit row."""
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        previous = bool(group.debug_enabled)
        if previous == enabled:
            return await _response(db, group)
        await db.execute(
            sa.update(Group)
            .where(Group.id == group_id)
            .values(debug_enabled=enabled, updated_at=sa.func.now())
        )
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_DEBUG_ENABLED_CHANGED,
            group,
            ["groups"],
            previous=previous,
            debug_enabled=enabled,
        )
        return await _response(db, group)


async def set_usage_boxes(actor: Actor, group_id: UUID, body: UsageBoxesIn) -> AdminGroupResponse:
    """Set the Show-usage boxes members are shown: per box, on for a member if
    their own setting or any group has it on. The same boxes write no audit row."""
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        previous = _boxes_payload(
            group.usage_show_model, group.usage_show_tokens, group.usage_show_cost
        )
        value = _boxes_payload(body.model, body.tokens, body.cost)
        if previous == value:
            return await _response(db, group)
        await db.execute(
            sa.update(Group)
            .where(Group.id == group_id)
            .values(
                usage_show_model=body.model,
                usage_show_tokens=body.tokens,
                usage_show_cost=body.cost,
                updated_at=sa.func.now(),
            )
        )
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_USAGE_VISIBILITY_CHANGED,
            group,
            ["groups"],
            previous_usage=previous,
            usage=value,
        )
        return await _response(db, group)


def _boxes_payload(model: bool, tokens: bool, cost: bool) -> dict[str, bool]:
    return {"model": bool(model), "tokens": bool(tokens), "cost": bool(cost)}


async def set_detail_level(actor: Actor, group_id: UUID, level: str | None) -> AdminGroupResponse:
    """Set (or clear, ``None``) the answer detail level members get: a member's own level
    wins, else the level of their highest-precedence group that has one. The same value
    writes no audit row. ``ValidationError`` (422) for a value that is not a level."""
    value = check_detail_level(level)
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        previous = group.detail_level
        if previous == value:
            return await _response(db, group)
        await db.execute(
            sa.update(Group)
            .where(Group.id == group_id)
            .values(detail_level=value, updated_at=sa.func.now())
        )
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_DETAIL_LEVEL_CHANGED,
            group,
            ["groups"],
            previous_detail_level=previous,
            detail_level=value,
        )
        return await _response(db, group)


async def set_members_are_admins(actor: Actor, group_id: UUID, flag: bool) -> AdminGroupResponse:
    """Mark or unmark the group "members are admins". Unmarking runs the last-admin guard on
    this transaction (409 when it would leave no active admin able to sign in). The same
    value writes no audit row."""
    async with session() as db:
        group = await _load(db, group_id, lock=True)
        previous = bool(group.members_are_admins)
        if previous == flag:
            return await _response(db, group)
        if previous and not flag:
            await _refuse_if_last_admin(
                db, f"unmark group {group.name!r} as admins", unmark_group=group_id
            )
            await _refuse_own_admin_loss(
                db, actor, f"unmark group {group.name!r} as admins", admin_group=group_id
            )
        await db.execute(
            sa.update(Group)
            .where(Group.id == group_id)
            .values(members_are_admins=flag, updated_at=sa.func.now())
        )
        await _commit(db)
        group = await _load(db, group_id)
        _audit(
            actor,
            AdminActionType.GROUP_ADMIN_FLAG_CHANGED,
            group,
            ["groups"],
            previous=previous,
            members_are_admins=flag,
        )
        return await _response(db, group)
