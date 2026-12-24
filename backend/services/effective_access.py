"""Effective access: what a user may do, from their direct assignments plus every group they
belong to.

This module is the single owner of the combining rules (decisions, 2026-10-30):

- **Personas**: the union of the user's direct ``user_personas`` and the ``group_personas`` of
  every group they are a member of.
- **Security profile**: the direct profile wins; without one, the profile of the member group
  with the lowest ``profile_precedence`` among those that have a profile; else none. Groups
  without a profile are skipped.
- **DEBUG**: on when set directly or by any group.
- **Show usage**: three boxes (Model, Tokens, Cost), each on if the direct setting or any group
  has it on.
- **Detail level**: the user's own ``detail_level`` wins; without one, the level of the member
  group with the lowest ``profile_precedence`` among those that have a level; else none (the
  same shape as the security profile). Groups without a level are skipped.
- **Admin**: ``users.role == 'admin'``, or membership of any group with ``members_are_admins``.
- Direct settings only add; there are no per-user exclusions.

It offers the rules in two forms built on the same member-group selects so they cannot drift:
SQL expressions for composed queries (``connected_persona_ids``, ``effective_admin_condition``,
``effective_profile_id``) and ``effective_access``, the async resolver that reports each
value together with its sources (direct and/or which groups) for the admin UI.

Nothing is ever copied onto the user row: leaving a group takes effect on the next read.

A deactivated user keeps their memberships and the resolver still computes for them; callers
already refuse inactive users before they get here, so this module adds no behaviour for that.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy import ColumnElement, Select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import UserRole
from backend.db.models.groups import Group, GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import UserPersona
from backend.services.usage_boxes import NO_USAGE, USAGE_BOXES, UsageBoxes


class SourceKind(StrEnum):
    DIRECT = "direct"
    GROUP = "group"


@dataclass(frozen=True)
class AccessSource:
    """Where part of a user's access comes from: assigned to them directly, or through a
    group (``group_id`` / ``group_name`` set)."""

    kind: SourceKind
    group_id: uuid.UUID | None = None
    group_name: str | None = None


_DIRECT = AccessSource(SourceKind.DIRECT)


@dataclass(frozen=True)
class EffectiveAccess:
    """A user's access with its sources. Each ``*_sources`` tuple lists what grants the
    effective value (direct first, then groups by name); empty when nothing grants it (DEBUG
    off, no Show-usage box on, not an admin)."""

    persona_ids: frozenset[uuid.UUID]
    persona_sources: Mapping[uuid.UUID, tuple[AccessSource, ...]]
    profile_id: uuid.UUID | None
    profile_source: AccessSource | None
    debug: bool
    debug_sources: tuple[AccessSource, ...]
    usage: UsageBoxes
    # Per box (``model`` / ``tokens`` / ``cost``): what turns it on, direct first.
    usage_sources: Mapping[str, tuple[AccessSource, ...]]
    is_admin: bool
    admin_sources: tuple[AccessSource, ...]
    # What the groups alone give, ignoring the direct settings - what would apply if the direct
    # one were lowered or cleared (the Users page's "Still ... through ..." notes).
    group_profile_id: uuid.UUID | None = None
    group_profile_source: AccessSource | None = None
    group_usage: UsageBoxes = NO_USAGE
    group_usage_sources: Mapping[str, tuple[AccessSource, ...]] = field(default_factory=dict)
    # The answer detail level (``plain | balanced | technical``; None = not set) and where it
    # comes from (None when unset), plus what the groups alone give.
    detail_level: str | None = None
    detail_level_source: AccessSource | None = None
    group_detail_level: str | None = None
    group_detail_level_source: AccessSource | None = None


# ---------------------------------------------------------------------------
# SQL forms
# ---------------------------------------------------------------------------


def _group_persona_rows(user_id) -> Select:
    """``(persona_id, group_id)`` for every persona connected through a group the user is in."""
    return (
        sa.select(GroupPersona.persona_id, GroupPersona.group_id)
        .join(GroupMember, GroupMember.group_id == GroupPersona.group_id)
        .where(GroupMember.user_id == user_id)
    )


def connected_persona_ids(user_id) -> Select:
    """A ``SELECT persona_id`` of every persona the user is connected to, directly or through
    a group (a persona reachable several ways appears once). ``user_id`` is a value or a
    column; use it as ``Persona.id.in_(connected_persona_ids(uid))``."""
    direct = sa.select(UserPersona.persona_id).where(UserPersona.user_id == user_id)
    via_groups = sa.select(_group_persona_rows(user_id).subquery().c.persona_id)
    return direct.union(via_groups)


def effective_admin_condition(
    *,
    ignore_membership: tuple[uuid.UUID, uuid.UUID] | None = None,
    ignore_memberships: Sequence[tuple[uuid.UUID, uuid.UUID]] = (),
    ignore_admin_group: uuid.UUID | None = None,
    include_role: bool = True,
) -> ColumnElement[bool]:
    """A boolean expression over ``User``: the admin role, or membership of any group with
    ``members_are_admins``. Use it in a ``WHERE`` of a query that selects from ``User``.

    The keyword arguments evaluate the rule under a hypothetical change without writing it
    (the last-admin guards): ``ignore_membership=(group_id, user_id)`` treats that one
    membership as gone; ``ignore_admin_group=group_id`` treats that group as not granting
    admin (unmarked or deleted); ``ignore_memberships`` is the same for several
    ``(group_id, user_id)`` memberships at once (a bulk removal is judged as a whole, not one
    member at a time); ``include_role=False`` leaves the stored role out, for a
    caller that supplies its own (hypothetical) role. A group change never touches the direct
    ``role``, so the bootstrap admin, who keeps ``role='admin'``, always stays an admin."""
    group_conditions = [GroupMember.user_id == User.id, Group.members_are_admins.is_(True)]
    gone = [*([ignore_membership] if ignore_membership is not None else []), *ignore_memberships]
    for gid, uid in gone:
        group_conditions.append(
            sa.not_(sa.and_(GroupMember.group_id == gid, GroupMember.user_id == uid))
        )
    if ignore_admin_group is not None:
        group_conditions.append(Group.id != ignore_admin_group)
    via_group = sa.exists(
        sa.select(sa.literal(1))
        .select_from(GroupMember)
        .join(Group, Group.id == GroupMember.group_id)
        .where(*group_conditions)
    )
    if not include_role:
        return via_group
    return sa.or_(User.role == UserRole.ADMIN.value, via_group)


def _member_group_profiles(user_id) -> Select:
    """``(id, security_profile_id)`` of the user's groups that have a profile, highest
    precedence (lowest number) first."""
    return (
        sa.select(Group.id, Group.security_profile_id)
        .join(GroupMember, GroupMember.group_id == Group.id)
        .where(GroupMember.user_id == user_id, Group.security_profile_id.is_not(None))
        .order_by(Group.profile_precedence)
    )


def effective_profile_id(user_id) -> ColumnElement:
    """A scalar expression: the user's direct ``security_profile_id`` if set, else the profile
    of their highest-precedence group that has one, else NULL."""
    direct = sa.select(User.security_profile_id).where(User.id == user_id).scalar_subquery()
    via_groups = (
        _member_group_profiles(user_id)
        .with_only_columns(Group.security_profile_id)
        .limit(1)
        .scalar_subquery()
    )
    return sa.func.coalesce(direct, via_groups)


def _member_groups(user_id) -> Select:
    """The user's groups with the settings that combine across groups (DEBUG, Show usage,
    admin) - the one select the resolver and ``effective_flags`` both read."""
    return (
        sa.select(
            Group.id,
            Group.name,
            Group.debug_enabled,
            Group.usage_show_model,
            Group.usage_show_tokens,
            Group.usage_show_cost,
            Group.members_are_admins,
            Group.detail_level,
            Group.profile_precedence,
        )
        .join(GroupMember, GroupMember.group_id == Group.id)
        .where(GroupMember.user_id == user_id)
    )


def _top_group_with_level(groups):
    """The member group whose detail level applies - the one with the lowest
    ``profile_precedence`` among those that have a level - or None."""
    with_level = [g for g in groups if g.detail_level is not None]
    return min(with_level, key=lambda g: g.profile_precedence) if with_level else None


def _detail_level(
    user: User, groups, source_of
) -> tuple[str | None, AccessSource | None, str | None, AccessSource | None]:
    """``(level, source, group_level, group_source)``: the user's own level wins, else the
    top group's; the last two are what the groups alone give."""
    top = _top_group_with_level(groups)
    group_level = top.detail_level if top else None
    group_source = source_of[top.id] if top else None
    if user.detail_level is not None:
        return user.detail_level, _DIRECT, group_level, group_source
    return group_level, group_source, group_level, group_source


def boxes_of(row) -> UsageBoxes:
    """The three Show-usage boxes of a user or group row (or a select row carrying them)."""
    return UsageBoxes(
        model=bool(row.usage_show_model),
        tokens=bool(row.usage_show_tokens),
        cost=bool(row.usage_show_cost),
    )


def _combine_usage(direct: UsageBoxes, groups) -> UsageBoxes:
    """Per box, on if the direct setting or any group has it on (the most permissive)."""
    out = direct
    for g in groups:
        out = out | boxes_of(g)
    return out


def _usage_sources(
    user_boxes: UsageBoxes | None, groups, source_of
) -> dict[str, tuple[AccessSource, ...]]:
    """Per box, what turns it on: the user's own setting (when *user_boxes* is given) first,
    then the groups by name. An empty tuple when nothing does."""
    out: dict[str, tuple[AccessSource, ...]] = {}
    for box in USAGE_BOXES:
        found: list[AccessSource] = (
            [_DIRECT] if user_boxes is not None and user_boxes.get(box) else []
        )
        found += [
            source_of[g.id]
            for g in sorted(groups, key=lambda g: g.name.casefold())
            if boxes_of(g).get(box)
        ]
        out[box] = tuple(found)
    return out


def _group_usage(groups, source_of) -> tuple[UsageBoxes, dict[str, tuple[AccessSource, ...]]]:
    """What the groups alone give for Show usage - ignoring the direct setting: the boxes
    any group has on, each with its groups (by name)."""
    return _combine_usage(NO_USAGE, groups), _usage_sources(None, groups, source_of)


@dataclass(frozen=True)
class EffectiveFlags:
    """The per-request subset of effective access: DEBUG, Show usage, admin and the answer
    detail level."""

    debug: bool
    usage: UsageBoxes
    is_admin: bool = False
    detail_level: str | None = None


async def effective_flags(db: AsyncSession, user: User) -> EffectiveFlags:
    """``user``'s effective DEBUG, Show usage (direct or any group; usage the most
    permissive) and admin role (direct, or any ``members_are_admins`` group) in one round
    trip - cheap enough for every request. Reads the same member-group select as
    ``effective_access`` and combines with the same rules."""
    groups = (await db.execute(_member_groups(user.id))).all()
    top_level_group = _top_group_with_level(groups)
    return EffectiveFlags(
        debug=bool(user.debug_enabled) or any(g.debug_enabled for g in groups),
        usage=_combine_usage(boxes_of(user), groups),
        is_admin=user.role == UserRole.ADMIN.value or any(g.members_are_admins for g in groups),
        detail_level=user.detail_level
        or (top_level_group.detail_level if top_level_group else None),
    )


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


async def effective_access(db: AsyncSession, user: User) -> EffectiveAccess:
    """Resolve ``user``'s effective access with its sources. The direct values are read from
    ``user``; everything else comes from the database through the SQL forms above."""
    uid = user.id

    groups = (await db.execute(_member_groups(uid))).all()
    source_of = {g.id: AccessSource(SourceKind.GROUP, g.id, g.name) for g in groups}

    # Personas: the set from the combined form, the sources from its two halves.
    persona_ids = frozenset(
        (await db.execute(sa.select(connected_persona_ids(uid).subquery().c.persona_id)))
        .scalars()
        .all()
    )
    sources: dict[uuid.UUID, list[AccessSource]] = {p: [] for p in persona_ids}
    direct_rows = (
        await db.execute(sa.select(UserPersona.persona_id).where(UserPersona.user_id == uid))
    ).scalars()
    for pid in direct_rows:
        sources[pid].append(_DIRECT)
    group_rows = (await db.execute(_group_persona_rows(uid))).all()
    via_groups = sorted(group_rows, key=lambda r: source_of[r.group_id].group_name.casefold())
    for pid, gid in via_groups:
        sources[pid].append(source_of[gid])
    persona_sources = {p: tuple(s) for p, s in sources.items()}

    # Security profile: the value from the SQL form, its source from the same ordering.
    profile_id = (await db.execute(sa.select(effective_profile_id(uid)))).scalar_one()
    profile_source: AccessSource | None = None
    top_group_profile = (await db.execute(_member_group_profiles(uid).limit(1))).first()
    group_profile_id = top_group_profile.security_profile_id if top_group_profile else None
    group_profile_source = source_of[top_group_profile.id] if top_group_profile else None
    if profile_id is not None:
        if user.security_profile_id is not None:
            profile_source = _DIRECT
        else:
            profile_source = group_profile_source

    # DEBUG: direct or any group.
    debug_sources = ([_DIRECT] if user.debug_enabled else []) + [
        source_of[g.id] for g in sorted(groups, key=lambda g: g.name.casefold()) if g.debug_enabled
    ]

    # Show usage: per box, on if the direct setting or any group has it on.
    usage = _combine_usage(boxes_of(user), groups)
    usage_sources = _usage_sources(boxes_of(user), groups, source_of)

    group_usage, group_usage_sources = _group_usage(groups, source_of)

    # Detail level: the user's own, else the top group's.
    level, level_source, group_level, group_level_source = _detail_level(user, groups, source_of)

    # Admin: the SQL condition decides; the sources explain it.
    is_admin = bool(
        (
            await db.execute(sa.select(effective_admin_condition()).where(User.id == uid))
        ).scalar_one_or_none()
    )
    admin_sources = ([_DIRECT] if user.role == UserRole.ADMIN.value else []) + [
        source_of[g.id]
        for g in sorted(groups, key=lambda g: g.name.casefold())
        if g.members_are_admins
    ]

    return EffectiveAccess(
        persona_ids=persona_ids,
        persona_sources=persona_sources,
        profile_id=profile_id,
        profile_source=profile_source,
        debug=bool(debug_sources),
        debug_sources=tuple(debug_sources),
        usage=usage,
        usage_sources=usage_sources,
        is_admin=is_admin,
        admin_sources=tuple(admin_sources),
        group_profile_id=group_profile_id,
        group_profile_source=group_profile_source,
        group_usage=group_usage,
        group_usage_sources=group_usage_sources,
        detail_level=level,
        detail_level_source=level_source,
        group_detail_level=group_level,
        group_detail_level_source=group_level_source,
    )


# ---------------------------------------------------------------------------
# Batch resolver (admin lists - no N+1)
# ---------------------------------------------------------------------------


async def effective_access_batch(
    db: AsyncSession, users: Sequence[User], *, exclude_group_id: uuid.UUID | None = None
) -> dict[uuid.UUID, EffectiveAccess]:
    """``effective_access`` for many users in three queries (member groups, direct personas,
    group personas), for the admin Users list and a group's delete preview.

    Combines with the same rules as ``effective_access`` (a test pins the two equal over the
    same data). ``exclude_group_id`` evaluates the access as if that group did not exist or
    had no members - what deleting it would leave - without writing anything."""
    if not users:
        return {}
    ids = [u.id for u in users]

    member_filter = [GroupMember.user_id.in_(ids)]
    if exclude_group_id is not None:
        member_filter.append(Group.id != exclude_group_id)
    group_rows = (
        await db.execute(
            sa.select(
                GroupMember.user_id,
                Group.id,
                Group.name,
                Group.debug_enabled,
                Group.usage_show_model,
                Group.usage_show_tokens,
                Group.usage_show_cost,
                Group.members_are_admins,
                Group.security_profile_id,
                Group.profile_precedence,
                Group.detail_level,
            )
            .join(Group, Group.id == GroupMember.group_id)
            .where(*member_filter)
        )
    ).all()
    groups_by_user: dict[uuid.UUID, list] = {i: [] for i in ids}
    for row in group_rows:
        groups_by_user[row.user_id].append(row)

    direct_by_user: dict[uuid.UUID, list[uuid.UUID]] = {i: [] for i in ids}
    for uid, pid in (
        await db.execute(
            sa.select(UserPersona.user_id, UserPersona.persona_id).where(
                UserPersona.user_id.in_(ids)
            )
        )
    ).all():
        direct_by_user[uid].append(pid)

    via_by_user: dict[uuid.UUID, list] = {i: [] for i in ids}
    gp_filter = [GroupMember.user_id.in_(ids)]
    if exclude_group_id is not None:
        gp_filter.append(GroupPersona.group_id != exclude_group_id)
    for uid, pid, gid in (
        await db.execute(
            sa.select(GroupMember.user_id, GroupPersona.persona_id, GroupPersona.group_id)
            .join(GroupPersona, GroupPersona.group_id == GroupMember.group_id)
            .where(*gp_filter)
        )
    ).all():
        via_by_user[uid].append((pid, gid))

    out: dict[uuid.UUID, EffectiveAccess] = {}
    for user in users:
        groups = sorted(groups_by_user[user.id], key=lambda g: g.name.casefold())
        source_of = {g.id: AccessSource(SourceKind.GROUP, g.id, g.name) for g in groups}

        sources: dict[uuid.UUID, list[AccessSource]] = {}
        for pid in direct_by_user[user.id]:
            sources.setdefault(pid, []).append(_DIRECT)
        for pid, gid in sorted(
            via_by_user[user.id], key=lambda r: source_of[r[1]].group_name.casefold()
        ):
            sources.setdefault(pid, []).append(source_of[gid])

        group_profile_id: uuid.UUID | None = None
        group_profile_source: AccessSource | None = None
        with_profile = [g for g in groups if g.security_profile_id is not None]
        if with_profile:
            top = min(with_profile, key=lambda g: g.profile_precedence)
            group_profile_id, group_profile_source = top.security_profile_id, source_of[top.id]
        profile_id: uuid.UUID | None = user.security_profile_id
        profile_source: AccessSource | None = _DIRECT if profile_id is not None else None
        if profile_id is None:
            profile_id, profile_source = group_profile_id, group_profile_source
        group_usage, group_usage_sources = _group_usage(groups, source_of)
        level, level_source, group_level, group_level_source = _detail_level(
            user, groups, source_of
        )

        debug_sources = ([_DIRECT] if user.debug_enabled else []) + [
            source_of[g.id] for g in groups if g.debug_enabled
        ]
        usage = _combine_usage(boxes_of(user), groups)
        usage_sources = _usage_sources(boxes_of(user), groups, source_of)
        admin_sources = ([_DIRECT] if user.role == UserRole.ADMIN.value else []) + [
            source_of[g.id] for g in groups if g.members_are_admins
        ]
        out[user.id] = EffectiveAccess(
            persona_ids=frozenset(sources),
            persona_sources={p: tuple(s) for p, s in sources.items()},
            profile_id=profile_id,
            profile_source=profile_source,
            debug=bool(debug_sources),
            debug_sources=tuple(debug_sources),
            usage=usage,
            usage_sources=usage_sources,
            is_admin=bool(admin_sources),
            admin_sources=tuple(admin_sources),
            group_profile_id=group_profile_id,
            group_profile_source=group_profile_source,
            group_usage=group_usage,
            group_usage_sources=group_usage_sources,
            detail_level=level,
            detail_level_source=level_source,
            group_detail_level=group_level,
            group_detail_level_source=group_level_source,
        )
    return out
