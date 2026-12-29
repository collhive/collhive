"""Mutating Admin Control tools over security profiles — parity for ``POST``/``PATCH``/``DELETE
/api/admin/security-profiles[/{id}]`` and
``PUT /api/admin/users/{id}/security-profile``.

Thin adapters over ``backend.services.security_profiles``; every one is
``mutating=True``, so each call goes through ``wrapper.run_admin_tool``'s
confirm gate — blocked until the admin explicitly approves it. Service
errors (404/409/422) are mapped to a clean error result by the wrapper.

These are admin-control tools, not MCP tools: a security profile never
gates them (an admin's own profile narrows that admin's chat and
automations, never the admin portal or its assistant).
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import UiEffect, admin_tool
from backend.schemas.security_profiles import (
    SecurityProfileCreate,
    SecurityProfileResponse,
    SecurityProfileUpdate,
)
from backend.services.actor import Actor
from backend.services.security_profiles import create_security_profile as _create
from backend.services.security_profiles import delete_security_profile as _delete
from backend.services.security_profiles import set_user_security_profile as _assign
from backend.services.security_profiles import update_security_profile as _update

_PAGE = ADMIN_PAGE_ROUTES[AdminPage.SECURITY_PROFILES]

_LIST_RULES = (
    "A profile restricts MCP servers and tools only (never a skill as such). "
    "Lists: servers [{mcp_server_id, effect}], tools [{mcp_server_id, mcp_tool, "
    "effect}], effect 'allow' or 'deny'. Deny wins. restrict_servers puts the "
    "server list in whitelist mode (only its allow entries pass; an EMPTY list "
    "then denies every server) — left unset it turns on by itself when the list "
    "has an allow entry, and cannot be set false while allow entries remain. A tool allow entry "
    "whitelists the tools of ITS server only and matches only a tool in that "
    "server's current manifest. Chat policy: chat_policy_override (false = "
    "inherit the workspace default), chat_policy_enabled, chat_policy_whitelist, "
    "chat_policy_blacklist, chat_policy_refusal_message. allow_dont_ask_again "
    "(default true): whether the users this profile reaches may answer a tool's "
    "Approve / Decline card with 'Approve and don't ask again'; false hides that "
    "choice and makes their existing don't-ask-again grants inert (kept, not deleted). "
    "allow_secret_questions (default true): whether the assistant may ask the users this "
    "profile reaches for a secret (a password, a one-time code) that a tool uses and the "
    "assistant never sees; false makes the question refused."
)


class UpdateSecurityProfileInput(SecurityProfileUpdate):
    profile_id: UUID


class DeleteSecurityProfileInput(BaseModel):
    profile_id: UUID


class SetUserSecurityProfileInput(BaseModel):
    user_id: UUID
    # null removes the user's profile (nothing narrowed).
    security_profile_id: UUID | None


@admin_tool(
    name="create_security_profile",
    mutating=True,
    input_model=SecurityProfileCreate,
    on_success_ui=UiEffect(navigate=_PAGE),
    description=(
        "Create a security profile (name unique ignoring case, optional "
        "description, chat policy, and allow/deny lists). " + _LIST_RULES + " "
        "Assign it to users with set_user_security_profile. MUTATING — this call "
        "is blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is created."
    ),
)
async def create_security_profile(
    args: SecurityProfileCreate, *, actor: Actor
) -> SecurityProfileResponse:
    return await _create(actor, args)


@admin_tool(
    name="update_security_profile",
    mutating=True,
    input_model=UpdateSecurityProfileInput,
    on_success_ui=UiEffect(navigate=_PAGE),
    description=(
        "Update a security profile (by profile_id). Only the fields given "
        "change; a list given (servers or tools) REPLACES that whole "
        "list — read it with get_security_profile first to add or remove one "
        "entry. " + _LIST_RULES + " MUTATING — this call is blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def update_security_profile(
    args: UpdateSecurityProfileInput, *, actor: Actor
) -> SecurityProfileResponse:
    body = SecurityProfileUpdate.model_validate(
        args.model_dump(exclude={"profile_id"}, exclude_unset=True)
    )
    return await _update(actor, args.profile_id, body)


@admin_tool(
    name="delete_security_profile",
    mutating=True,
    input_model=DeleteSecurityProfileInput,
    on_success_ui=UiEffect(navigate=_PAGE),
    description=(
        "Delete a security profile (by profile_id). Its users are left with no "
        "profile — nothing narrowed — so they reach everything their personas "
        "offer. MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_security_profile(
    args: DeleteSecurityProfileInput, *, actor: Actor
) -> dict[str, object]:
    await _delete(actor, args.profile_id)
    return {"deleted": True, "profile_id": str(args.profile_id)}


@admin_tool(
    name="set_user_security_profile",
    mutating=True,
    input_model=SetUserSecurityProfileInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.USERS]),
    description=(
        "Assign a security profile (security_profile_id) to a user (user_id), "
        "or pass null to remove it. A user has at most one profile; it narrows "
        "their chat, tool calls and automations — admins included (never the "
        "Studio). MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def set_user_security_profile(
    args: SetUserSecurityProfileInput, *, actor: Actor
) -> dict[str, object]:
    profile_id = await _assign(actor, args.user_id, args.security_profile_id)
    return {
        "user_id": str(args.user_id),
        "security_profile_id": str(profile_id) if profile_id else None,
    }
