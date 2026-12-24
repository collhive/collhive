"""Read-only Admin Control tools over groups — parity for ``GET /api/admin/groups``,
``GET /api/admin/groups/{id}``, ``GET /api/admin/groups/{id}/delete-preview`` and
``GET /api/admin/groups/{id}/member-candidates``.

Thin adapters over ``backend.services.groups``; ``mutating=False``. A group is referenced
by its id: ``list_groups`` (or ``get_group``) is how the model finds one.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.groups import (
    AdminGroupDeletePreview,
    AdminGroupListItem,
    AdminGroupResponse,
    MemberCandidate,
)
from backend.services.actor import Actor
from backend.services.groups import delete_preview as _delete_preview
from backend.services.groups import get_group as _get
from backend.services.groups import list_groups as _list
from backend.services.groups import member_candidates as _candidates

# The candidate list's page bounds mirror ``GET .../member-candidates``.
MEMBER_CANDIDATES_DEFAULT_LIMIT = 50
MEMBER_CANDIDATES_MAX_LIMIT = 200


class ListGroupsInput(BaseModel):
    pass


class GroupIdInput(BaseModel):
    group_id: UUID


class ListGroupMemberCandidatesInput(BaseModel):
    group_id: UUID
    search: str | None = None
    limit: int = Field(
        default=MEMBER_CANDIDATES_DEFAULT_LIMIT, ge=1, le=MEMBER_CANDIDATES_MAX_LIMIT
    )


@admin_tool(
    name="list_groups",
    mutating=False,
    input_model=ListGroupsInput,
    description=(
        "(Groups page.) List every group, in security-profile precedence order (position 1 "
        "= highest): id, name, member_count, persona_count, the group's security profile "
        "(security_profile_id/security_profile_name, or none) and its profile_precedence, "
        "debug_enabled, usage (the three Show-usage boxes model/tokens/cost members are "
        "shown) and members_are_admins. A group is a named set of users given the same "
        "access; a user's own settings always count too, and a group's profile applies only "
        "when the user has no direct profile. Use the ids it returns in the other group tools. "
        "Read-only."
    ),
)
async def list_groups(args: ListGroupsInput, *, actor: Actor) -> list[AdminGroupListItem]:
    return await _list()


@admin_tool(
    name="get_group",
    mutating=False,
    input_model=GroupIdInput,
    description=(
        "(Groups page.) Get one group (by group_id): its settings as in list_groups plus its "
        "members (user_id, email, display_name, role, active — a deactivated user keeps the "
        "membership, with no effect while inactive) and the personas it connects its members "
        "to (persona_id, name, enabled). Read-only."
    ),
)
async def get_group(args: GroupIdInput, *, actor: Actor) -> AdminGroupResponse:
    return await _get(args.group_id)


@admin_tool(
    name="get_group_delete_preview",
    mutating=False,
    input_model=GroupIdInput,
    description=(
        "(Groups page.) What deleting a group (by group_id) would take away from its members, "
        "judged against each member's direct assignments and other groups: the personas no "
        "member would reach any more (per persona, with how many members lose it), members "
        "whose security profile changes or goes, who lose DEBUG, a Show-usage box or the admin "
        "role; would_leave_no_admin / would_remove_own_admin say the delete would be refused. "
        "Writes nothing. Read-only."
    ),
)
async def get_group_delete_preview(args: GroupIdInput, *, actor: Actor) -> AdminGroupDeletePreview:
    return await _delete_preview(actor, args.group_id)


@admin_tool(
    name="list_group_member_candidates",
    mutating=False,
    input_model=ListGroupMemberCandidatesInput,
    description=(
        "(Groups page.) The users who can be added to a group (group_id): not already members, "
        "never the dev-bypass seed user. search matches email or display name (partial, "
        f"case-insensitive); limit default {MEMBER_CANDIDATES_DEFAULT_LIMIT}, max "
        f"{MEMBER_CANDIDATES_MAX_LIMIT}. Gives the user_ids add_group_members takes. "
        "Read-only."
    ),
)
async def list_group_member_candidates(
    args: ListGroupMemberCandidatesInput, *, actor: Actor
) -> list[MemberCandidate]:
    return await _candidates(args.group_id, search=args.search, limit=args.limit)
