"""Mutating Admin Control tools over groups — parity for the write endpoints of
``/api/admin/groups`` (create, rename, delete, members, personas, security profile,
precedence, DEBUG, Show usage, members-are-admins).

Thin adapters over ``backend.services.groups``, which holds the guards (the last-admin and
own-admin-loss refusals, the name rule) and writes one ``audit_admin_actions`` row per
change; nothing here re-checks or bypasses them. Every tool is ``mutating=True``, so each
call goes through ``wrapper.run_admin_tool``'s confirm gate — blocked until the admin
approves it. Service errors (404/409/422) become a clean error result.

A group, user, persona or security profile is referenced by id; the read tools
(``list_groups``, ``list_users``, ``list_personas``, ``list_security_profiles``) are how the
model finds one. There is no name lookup, so a name cannot be ambiguous.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from backend.admin_agent.tools.navigation import (
    ADMIN_PAGE_ROUTES,
    GROUP_ROUTE_TEMPLATE,
    AdminPage,
)
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.detail_level import DetailLevelRequest
from backend.schemas.groups import (
    MAX_GROUP_BATCH,
    AdminGroupDeletePreview,
    AdminGroupListItem,
    AdminGroupMembersResult,
    AdminGroupPersonasResult,
    AdminGroupResponse,
)
from backend.schemas.usage import UsageBoxesIn
from backend.services import groups as svc
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails

_LIST = ADMIN_PAGE_ROUTES[AdminPage.GROUPS]
# Opens the changed group's editor; the result is a group or a result carrying one.
_OPEN_GROUP = UiEffect(navigate=Ref("result.id", template=GROUP_ROUTE_TEMPLATE))
_OPEN_RESULT_GROUP = UiEffect(navigate=Ref("result.group.id", template=GROUP_ROUTE_TEMPLATE))
_OPEN_LIST = UiEffect(navigate=_LIST)

_MUTATING = (
    " MUTATING — this call is blocked until the admin explicitly confirms it in the panel; "
    "if declined, nothing changes."
)


class CreateGroupInput(BaseModel):
    name: str


class RenameGroupInput(BaseModel):
    group_id: UUID
    name: str


class GroupIdInput(BaseModel):
    group_id: UUID


class GroupMembersInput(BaseModel):
    group_id: UUID
    user_ids: list[UUID] = Field(min_length=1, max_length=MAX_GROUP_BATCH)


class GroupPersonasInput(BaseModel):
    group_id: UUID
    persona_ids: list[UUID] = Field(min_length=1, max_length=MAX_GROUP_BATCH)


class SetGroupSecurityProfileInput(BaseModel):
    group_id: UUID
    # null removes the group's profile.
    security_profile_id: UUID | None


class ReorderGroupsInput(BaseModel):
    group_ids: list[UUID]


class SetGroupDebugInput(BaseModel):
    group_id: UUID
    debug_enabled: bool


class SetGroupDetailLevelInput(DetailLevelRequest):
    group_id: UUID


class SetGroupUsageVisibilityInput(UsageBoxesIn):
    group_id: UUID


class SetGroupMembersAreAdminsInput(BaseModel):
    group_id: UUID
    members_are_admins: bool


# ---------------------------------------------------------------------------
# Confirm cards
# ---------------------------------------------------------------------------


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


async def _delete_confirm_details(args: GroupIdInput, *, actor: Actor) -> ConfirmDetails:
    """What deleting the group takes away from its members (the delete preview)."""
    p = await svc.delete_preview(actor, args.group_id)
    rows = [
        ["Group", p.name],
        [
            "Members",
            f"{p.member_count} ({p.inactive_member_count} inactive)"
            if p.inactive_member_count
            else str(p.member_count),
        ],
    ]
    for loss in p.personas_lost:
        rows.append(
            [f"Persona {loss.name}", f"{_plural(loss.members_losing, 'member', 'members')} lose it"]
        )
    if p.profile_changed_members:
        rows.append(
            [
                "Security profile",
                f"changes for {_plural(p.profile_changed_members, 'member', 'members')}"
                f", {p.profile_removed_members} left with none",
            ]
        )
    if p.debug_lost_members:
        rows.append(["DEBUG", f"{_plural(p.debug_lost_members, 'member', 'members')} lose it"])
    if p.usage_visibility_reduced_members:
        rows.append(
            [
                "Show usage",
                f"{_plural(p.usage_visibility_reduced_members, 'member', 'members')} lose a box",
            ]
        )
    if p.detail_level_changed_members:
        rows.append(
            [
                "Answer detail level",
                f"changes for {_plural(p.detail_level_changed_members, 'member', 'members')}",
            ]
        )
    if p.admin_lost_members:
        rows.append(["Admin role", f"{_plural(p.admin_lost_members, 'member', 'members')} lose it"])
    notes = ["Deletes the group. Members keep their own direct settings and other groups."]
    if p.would_leave_no_admin:
        notes.append(
            "This delete would be REFUSED: it would leave no active admin able to sign in."
        )
    if p.would_remove_own_admin:
        notes.append("This delete would be REFUSED: it would remove your own admin rights.")
    return ConfirmDetails(columns=["", "Effect"], rows=rows, notes=notes, payload=p)


async def _admin_flag_confirm_details(
    args: SetGroupMembersAreAdminsInput, *, actor: Actor
) -> ConfirmDetails:
    group = await svc.get_group(args.group_id)
    total = len(group.members)
    active = sum(1 for m in group.members if m.active)
    rows = [
        ["Group", group.name],
        [
            "Members are admins",
            f"{'on' if group.members_are_admins else 'off'} → "
            f"{'on' if args.members_are_admins else 'off'}",
        ],
        ["Members", f"{total} ({active} active)"],
    ]
    notes: list[str] = []
    if args.members_are_admins and not group.members_are_admins:
        notes.append(
            f"WARNING: this opens the admin portal to every member of {group.name!r} — "
            f"{_plural(total, 'member', 'members')} ({active} active) become admins and can "
            "change anything an admin can, including other users' access. Members added later "
            "become admins too."
        )
    elif args.members_are_admins:
        notes.append("Already on: nothing changes.")
    elif group.members_are_admins:
        notes.append(
            f"The {_plural(total, 'member', 'members')} stop being admins through this group "
            "(unless they are admins another way)."
        )
        # Unmarking takes the admin role away exactly as deleting the group does, so the delete
        # preview already says whether the service would refuse it.
        preview = await svc.delete_preview(actor, args.group_id)
        if preview.would_leave_no_admin:
            notes.append(
                "This change would be REFUSED: it would leave no active admin able to sign in."
            )
        if preview.would_remove_own_admin:
            notes.append("This change would be REFUSED: it would remove your own admin rights.")
    else:
        notes.append("Already off: nothing changes.")
    return ConfirmDetails(columns=["", "Effect"], rows=rows, notes=notes)


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------


@admin_tool(
    name="create_group",
    mutating=True,
    input_model=CreateGroupInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Create an empty group (display name only; unique ignoring letter "
        "case and surrounding spaces). Then add members, personas and settings with the "
        "other group tools." + _MUTATING
    ),
)
async def create_group(args: CreateGroupInput, *, actor: Actor) -> AdminGroupResponse:
    return await svc.create_group(actor, args.name)


@admin_tool(
    name="rename_group",
    mutating=True,
    input_model=RenameGroupInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Rename a group (group_id from list_groups) to name (unique ignoring "
        "letter case)." + _MUTATING
    ),
)
async def rename_group(args: RenameGroupInput, *, actor: Actor) -> AdminGroupResponse:
    return await svc.rename_group(actor, args.group_id, args.name)


@admin_tool(
    name="delete_group",
    mutating=True,
    input_model=GroupIdInput,
    confirm_details=_delete_confirm_details,
    on_success_ui=_OPEN_LIST,
    description=(
        "(Groups page.) Delete a group (group_id from list_groups), members included — they "
        "keep their direct settings and other groups. The confirm card shows what the members "
        "lose (get_group_delete_preview shows the same beforehand). Refused when it would "
        "leave no active admin able to sign in, or remove your own admin rights." + _MUTATING
    ),
)
async def delete_group(args: GroupIdInput, *, actor: Actor) -> AdminGroupDeletePreview:
    return await svc.delete_group(actor, args.group_id)


# ---------------------------------------------------------------------------
# Members and personas
# ---------------------------------------------------------------------------


@admin_tool(
    name="add_group_members",
    mutating=True,
    input_model=GroupMembersInput,
    on_success_ui=_OPEN_RESULT_GROUP,
    description=(
        "(Groups page.) Add users (user_ids, from list_users or list_group_member_candidates) "
        f"to a group (group_id), at most {MAX_GROUP_BATCH} per call. Idempotent: users already "
        "in are skipped; `changed` lists those actually added. A deactivated user may be "
        "added. The dev-bypass seed user is refused." + _MUTATING
    ),
)
async def add_group_members(args: GroupMembersInput, *, actor: Actor) -> AdminGroupMembersResult:
    return await svc.add_members(actor, args.group_id, args.user_ids)


@admin_tool(
    name="remove_group_members",
    mutating=True,
    input_model=GroupMembersInput,
    on_success_ui=_OPEN_RESULT_GROUP,
    description=(
        "(Groups page.) Remove users (user_ids) from a group (group_id), at most "
        f"{MAX_GROUP_BATCH} per call; users who are not members are skipped and `changed` "
        "lists those actually removed. Refused when it would leave no active admin able to "
        "sign in (a members-are-admins group), or remove your own admin rights." + _MUTATING
    ),
)
async def remove_group_members(args: GroupMembersInput, *, actor: Actor) -> AdminGroupMembersResult:
    return await svc.remove_members(actor, args.group_id, args.user_ids)


@admin_tool(
    name="add_group_personas",
    mutating=True,
    input_model=GroupPersonasInput,
    on_success_ui=_OPEN_RESULT_GROUP,
    description=(
        "(Groups page.) Connect every member of a group (group_id) to personas "
        f"(persona_ids, from list_personas), at most {MAX_GROUP_BATCH} per call. "
        "Idempotent; `changed` lists those actually connected." + _MUTATING
    ),
)
async def add_group_personas(args: GroupPersonasInput, *, actor: Actor) -> AdminGroupPersonasResult:
    return await svc.add_personas(actor, args.group_id, args.persona_ids)


@admin_tool(
    name="remove_group_personas",
    mutating=True,
    input_model=GroupPersonasInput,
    on_success_ui=_OPEN_RESULT_GROUP,
    description=(
        "(Groups page.) Disconnect a group's (group_id) members from personas (persona_ids) "
        "through this group; a member who is connected another way (directly or through "
        "another group) keeps it. Personas not connected are skipped; `changed` lists those "
        "actually removed." + _MUTATING
    ),
)
async def remove_group_personas(
    args: GroupPersonasInput, *, actor: Actor
) -> AdminGroupPersonasResult:
    return await svc.remove_personas(actor, args.group_id, args.persona_ids)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@admin_tool(
    name="set_group_security_profile",
    mutating=True,
    input_model=SetGroupSecurityProfileInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Set a group's (group_id) security profile (security_profile_id, from "
        "list_security_profiles), or pass null to remove it. It narrows its members' chat, "
        "tool calls and automations — only for a member with no profile of their own, and "
        "only if no group above this one in the precedence order has a profile "
        "(reorder_groups changes the order)." + _MUTATING
    ),
)
async def set_group_security_profile(
    args: SetGroupSecurityProfileInput, *, actor: Actor
) -> AdminGroupResponse:
    return await svc.set_security_profile(actor, args.group_id, args.security_profile_id)


@admin_tool(
    name="reorder_groups",
    mutating=True,
    input_model=ReorderGroupsInput,
    on_success_ui=_OPEN_LIST,
    description=(
        "(Groups page.) Set the security-profile precedence of the groups: group_ids is EVERY "
        "group id (from list_groups) exactly once, highest precedence first. When a user is "
        "in several groups that have a profile, the topmost group's profile applies. "
        "Refused (422) when the list is not every group exactly once." + _MUTATING
    ),
)
async def reorder_groups(args: ReorderGroupsInput, *, actor: Actor) -> list[AdminGroupListItem]:
    return await svc.reorder_groups(actor, args.group_ids)


@admin_tool(
    name="set_group_debug",
    mutating=True,
    input_model=SetGroupDebugInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Grant or revoke DEBUG (debug_enabled) for every member of a group "
        "(group_id). A member has DEBUG if their own setting or any of their groups grants "
        "it, so revoking it here does not remove it where another source grants it." + _MUTATING
    ),
)
async def set_group_debug(args: SetGroupDebugInput, *, actor: Actor) -> AdminGroupResponse:
    return await svc.set_debug_enabled(actor, args.group_id, args.debug_enabled)


@admin_tool(
    name="set_group_detail_level",
    mutating=True,
    input_model=SetGroupDetailLevelInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Set how technical the answers read for every member of a group "
        "(group_id): detail_level is plain, balanced or technical, or null to clear it "
        "(the field is required). A member's own level wins over their groups'; between "
        "groups, the highest-precedence group that has a level applies. Failed tool calls "
        "are always reported, whatever the level." + _MUTATING
    ),
)
async def set_group_detail_level(
    args: SetGroupDetailLevelInput, *, actor: Actor
) -> AdminGroupResponse:
    return await svc.set_detail_level(actor, args.group_id, args.detail_level)


@admin_tool(
    name="set_group_usage_visibility",
    mutating=True,
    input_model=SetGroupUsageVisibilityInput,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Set which of the three Show-usage boxes the members of a group "
        "(group_id) are shown under their answers: model (model names), tokens, cost "
        "(estimated cost) — all three required, replacing the previous setting. A box is on "
        "for a member if their own setting or any of their groups has it on." + _MUTATING
    ),
)
async def set_group_usage_visibility(
    args: SetGroupUsageVisibilityInput, *, actor: Actor
) -> AdminGroupResponse:
    return await svc.set_usage_boxes(
        actor,
        args.group_id,
        UsageBoxesIn(model=args.model, tokens=args.tokens, cost=args.cost),
    )


@admin_tool(
    name="set_group_members_are_admins",
    mutating=True,
    input_model=SetGroupMembersAreAdminsInput,
    confirm_details=_admin_flag_confirm_details,
    on_success_ui=_OPEN_GROUP,
    description=(
        "(Groups page.) Mark (true) or unmark (false) a group (group_id) as 'members are "
        "admins'. Turning it ON opens the admin portal to EVERY member of the group, present "
        "and future — the confirm card warns and gives the member count; only do it when the "
        "admin asked for exactly that. Turning it off is refused when it would leave no "
        "active admin able to sign in, or remove your own admin rights." + _MUTATING
    ),
)
async def set_group_members_are_admins(
    args: SetGroupMembersAreAdminsInput, *, actor: Actor
) -> AdminGroupResponse:
    return await svc.set_members_are_admins(actor, args.group_id, args.members_are_admins)
