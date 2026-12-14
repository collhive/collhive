"""Read-only Admin Control tools over security profiles
— parity for ``GET /api/admin/security-profiles``,
``GET /api/admin/security-profiles/{id}`` and
``GET /api/admin/users/{id}/profile-warnings``.

Thin adapters over ``backend.services.security_profiles``; ``mutating=False``.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.security_profiles import (
    SecurityProfileListItem,
    SecurityProfileResponse,
    UserProfileWarning,
)
from backend.services.actor import Actor
from backend.services.security_profiles import get_security_profile as _get
from backend.services.security_profiles import list_security_profiles as _list
from backend.services.security_profiles import list_user_profile_warnings as _user_warnings


class ListSecurityProfilesInput(BaseModel):
    pass


class GetSecurityProfileInput(BaseModel):
    profile_id: UUID


class ListUserProfileWarningsInput(BaseModel):
    user_id: UUID


@admin_tool(
    name="list_security_profiles",
    mutating=False,
    input_model=ListSecurityProfilesInput,
    description=(
        "List every security profile: id, name, description, whether it "
        "overrides the workspace chat policy, how many server/tool "
        "entries it has, how many users it is assigned to, and how many drift "
        "warnings it has. A security profile narrows what its users reach "
        "(allow/deny lists over MCP servers and tools; deny wins, an "
        "allow list is a whitelist); a user with no profile is not narrowed. "
        "Read-only."
    ),
)
async def list_security_profiles(
    args: ListSecurityProfilesInput, *, actor: Actor
) -> list[SecurityProfileListItem]:
    return await _list()


@admin_tool(
    name="get_security_profile",
    mutating=False,
    input_model=GetSecurityProfileInput,
    description=(
        "Get one security profile (by profile_id): its chat policy, its server "
        "and tool entries (each allow or deny; a tool entry says whether "
        "the tool is in its server's current manifest), its user count and its "
        "warnings — a deny entry whose tool is no longer in the manifest "
        "(unresolvable_deny: it has no effect) or an allow entry whose tool is "
        "not in the manifest (allow_not_in_manifest: it allows nothing yet). "
        "Read-only."
    ),
)
async def get_security_profile(
    args: GetSecurityProfileInput, *, actor: Actor
) -> SecurityProfileResponse:
    return await _get(args.profile_id)


@admin_tool(
    name="list_user_profile_warnings",
    mutating=False,
    input_model=ListUserProfileWarningsInput,
    description=(
        "List a user's security-profile warnings (by user_id): their profile "
        "allows only listed servers and the list is empty, or it has a tool "
        "deny entry that no longer resolves. Read-only."
    ),
)
async def list_user_profile_warnings(
    args: ListUserProfileWarningsInput, *, actor: Actor
) -> list[UserProfileWarning]:
    return await _user_warnings(args.user_id)
