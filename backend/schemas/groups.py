"""Schemas for the admin groups API.

A group is named by its display name only (unique case-insensitively, no slug) and
carries what a user can be assigned directly: persona connections, a security profile (with an
admin-set precedence among the groups' profiles), DEBUG, Show usage and "members are admins".
Serialised to OpenAPI / TypeScript by the codegen pipeline - never hand-edit the output.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from backend.schemas.detail_level import DetailLevelLiteral
from backend.schemas.usage import UsageBoxesIn, UsageBoxesOut
from backend.schemas.users import UserRoleLiteral

# One request may add or remove this many members at once.
MAX_GROUP_BATCH = 500


class AdminGroupCreateRequest(BaseModel):
    name: str


class AdminGroupRenameRequest(BaseModel):
    name: str


class AdminGroupMembersRequest(BaseModel):
    user_ids: list[UUID] = Field(min_length=1, max_length=MAX_GROUP_BATCH)


class AdminGroupPersonasRequest(BaseModel):
    persona_ids: list[UUID] = Field(min_length=1, max_length=MAX_GROUP_BATCH)


class AdminGroupSecurityProfileRequest(BaseModel):
    """``null`` removes the group's profile."""

    security_profile_id: UUID | None = None


class AdminGroupPrecedenceRequest(BaseModel):
    """Every group id exactly once, highest precedence first. Only the groups that carry a
    security profile are ordered against each other at runtime, but the order is kept for all."""

    group_ids: list[UUID]


class AdminGroupDebugRequest(BaseModel):
    debug_enabled: bool


class AdminGroupUsageVisibilityRequest(UsageBoxesIn):
    """The three Show-usage boxes members are shown."""


class AdminGroupAdminFlagRequest(BaseModel):
    members_are_admins: bool


class AdminGroupListItem(BaseModel):
    id: UUID
    name: str
    member_count: int
    persona_count: int
    security_profile_id: UUID | None = None
    security_profile_name: str | None = None
    # 1 = highest precedence. Listed groups come in this order.
    profile_precedence: int
    debug_enabled: bool
    usage: UsageBoxesOut
    # The answer detail level members get (None = not set).
    detail_level: DetailLevelLiteral | None = None
    members_are_admins: bool
    created_at: datetime
    updated_at: datetime


class AdminGroupMemberItem(BaseModel):
    user_id: UUID
    email: str
    display_name: str
    role: UserRoleLiteral
    # A deactivated user keeps the membership; it has no effect while they are inactive.
    active: bool
    added_at: datetime


class AdminGroupPersonaItem(BaseModel):
    persona_id: UUID
    name: str
    enabled: bool
    icon_url: str | None = None


class AdminGroupResponse(AdminGroupListItem):
    members: list[AdminGroupMemberItem]
    personas: list[AdminGroupPersonaItem]


class AdminGroupMembersResult(BaseModel):
    """What a bulk add/remove changed: ``changed`` is the ids actually added (or removed);
    ids already in (or not in) the group are skipped silently."""

    group: AdminGroupResponse
    changed: list[UUID]


class AdminGroupPersonasResult(BaseModel):
    group: AdminGroupResponse
    changed: list[UUID]


class MemberCandidate(BaseModel):
    user_id: UUID
    email: str
    display_name: str
    role: UserRoleLiteral
    active: bool


class PersonaLoss(BaseModel):
    persona_id: UUID
    name: str
    # Members who would no longer reach it at all (not directly, not through another group).
    members_losing: int


class AdminGroupDeletePreview(BaseModel):
    """What deleting the group would take away from its members, computed against everything
    else they have (direct assignments and their other groups). Nothing is written."""

    group_id: UUID
    name: str
    member_count: int
    inactive_member_count: int
    personas_lost: list[PersonaLoss]
    # Members whose security profile in force changes, and of those, the ones left with none.
    profile_changed_members: int
    profile_removed_members: int
    debug_lost_members: int
    # Members who would lose a Show-usage box.
    usage_visibility_reduced_members: int
    admin_lost_members: int
    # Members whose effective answer detail level would change (a level replaced by another,
    # or lost altogether).
    detail_level_changed_members: int = 0
    # True when the delete would be refused: it would leave no active admin able to sign in.
    would_leave_no_admin: bool
    # True when the delete would be refused for the acting admin: it would remove their own
    # admin rights (they are an admin only through this group). Always False outside the
    # preview endpoint.
    would_remove_own_admin: bool = False
