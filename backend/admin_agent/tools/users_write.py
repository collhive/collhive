"""Mutating Admin Control tools over the admin Users domain.

Seven ``mutating=True`` tools (``set_user_debug``),
each a thin adapter over the write service
(``backend.services.admin_users``) — mirrors
``backend/admin_agent/tools/skills_write.py`` exactly. Every call to any of
these tools is routed through ``wrapper.run_admin_tool``'s confirm
gate (never invoked directly): blocked until an explicit admin
``approved=True`` decision.

**The one-time setup link.** ``create_user``/``reset_user_credential``
return a ``setup_link`` — shown to the admin in the assistant's reply.
``wrapper.run_admin_tool``'s success-path audit write
(``_audit(..., {"tool": tool.name, "status": "success", "args": args})``)
logs only the CALL's ARGUMENTS, never the handler's return payload — so
the link never reaches ``audit_trace_events`` or ``audit_admin_actions``
or any log line by construction, mirroring
``backend.services.auth_local``'s own "never logged" posture for the
identical link. Do not add any ``logger.*`` call to either handler that
includes the link/token. **Caveat:** the
assistant's own REPLY (link included) IS persisted as this admin's
(encrypted) chat history and replayed into later turns of the same
conversation — see ``backend.schemas.users.SetupLinkResult``'s docstring.
"Shown once" is therefore a property of THIS module's audit trail, not a
guarantee that the link is gone from the admin's own conversation.

**Local sign-in disabled.** ``create_user``/
``reset_user_credential`` refuse (409) when ``tenant_config.auth_sources
== 'oidc'`` — minting a local account/credential nobody can use it to
sign in with is worse than doing nothing.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.detail_level import DetailLevelRequest
from backend.schemas.users import (
    SetupLinkResult,
    UserAdminResponse,
    UserChangeRoleRequest,
    UserCreateRequest,
    UserCreateResult,
    UserDebugRequest,
    UserRoleLiteral,
    UserUsageVisibilityRequest,
)
from backend.services.actor import Actor
from backend.services.admin_users import change_role as _change_role
from backend.services.admin_users import create_user as _create_user
from backend.services.admin_users import deactivate_user as _deactivate_user
from backend.services.admin_users import delete_user as _delete_user
from backend.services.admin_users import reactivate_user as _reactivate_user
from backend.services.admin_users import reset_credential as _reset_credential
from backend.services.admin_users import set_debug_enabled as _set_debug_enabled
from backend.services.admin_users import set_detail_level as _set_detail_level
from backend.services.admin_users import set_usage_boxes as _set_usage_visibility


class ResetUserCredentialInput(BaseModel):
    user_id: UUID


class DeactivateUserInput(BaseModel):
    user_id: UUID


class ReactivateUserInput(BaseModel):
    user_id: UUID


class ChangeUserRoleInput(BaseModel):
    user_id: UUID
    role: UserRoleLiteral


class SetUserUsageVisibilityInput(BaseModel):
    user_id: UUID
    show_model: bool
    show_tokens: bool
    show_cost: bool


class DeleteUserInput(BaseModel):
    user_id: UUID


class SetUserDetailLevelInput(DetailLevelRequest):
    user_id: UUID


class SetUserDebugInput(BaseModel):
    user_id: UUID
    debug_enabled: bool


@admin_tool(
    name="create_user",
    mutating=True,
    input_model=UserCreateRequest,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.USERS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a new local user (email, display name, role: 'admin' or "
        "'user', default 'user'). Returns the "
        "new user AND a one-time setup link the admin must hand to the "
        "user directly — use reset_user_credential to mint a new one if "
        "it's lost. Fails (409) if the email is already in use, or if "
        "this workspace's auth_sources is 'oidc' (local sign-in is "
        "disabled — the new account could never sign in). MUTATING — "
        "this call is blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing is created."
    ),
)
async def create_user(args: UserCreateRequest, *, actor: Actor) -> UserCreateResult:
    return await _create_user(actor, args)


@admin_tool(
    name="reset_user_credential",
    mutating=True,
    input_model=ResetUserCredentialInput,
    description=(
        "Reset a local user's credential: clears their current password and "
        "mints a fresh one-time setup link. Immediately revokes every one "
        "of the user's outstanding sessions (they must sign in again via "
        "the new link). Fails (409) on a non-local (oidc) account — there "
        "is no password to reset — or if this workspace's auth_sources is "
        "'oidc' (local sign-in is disabled). MUTATING — this call is "
        "blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is changed."
    ),
)
async def reset_user_credential(args: ResetUserCredentialInput, *, actor: Actor) -> SetupLinkResult:
    return await _reset_credential(actor, args.user_id)


@admin_tool(
    name="deactivate_user",
    mutating=True,
    input_model=DeactivateUserInput,
    description=(
        "Deactivate a user by id: blocks their login and immediately "
        "revokes every outstanding session. The user row is kept (not "
        "deleted) and can be reactivated later. Refuses (409) on the "
        "bootstrap admin, the caller's own account, or when it would "
        "leave zero active admin users platform-wide. MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def deactivate_user(args: DeactivateUserInput, *, actor: Actor) -> UserAdminResponse:
    return await _deactivate_user(actor, args.user_id)


@admin_tool(
    name="reactivate_user",
    mutating=True,
    input_model=ReactivateUserInput,
    description=(
        "Reactivate a previously deactivated user by id, restoring their "
        "ability to log in. MUTATING — this call is blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing "
        "is changed."
    ),
)
async def reactivate_user(args: ReactivateUserInput, *, actor: Actor) -> UserAdminResponse:
    return await _reactivate_user(actor, args.user_id)


@admin_tool(
    name="change_user_role",
    mutating=True,
    input_model=ChangeUserRoleInput,
    description=(
        "Set a user's role, by user id, to 'admin' (Studio + chat) "
        "or 'user' (chat only). The role grants no skills or personas. "
        "Refuses (409) if the target is the bootstrap admin or the "
        "dev-bypass admin and the new role is 'user', if the caller "
        "targets their OWN account with 'user' (self-demotion), or if the "
        "change would leave no active admin able to sign in. MUTATING — this call "
        "is blocked until the admin explicitly confirms it in the panel; "
        "if declined, nothing is changed."
    ),
)
async def change_user_role(args: ChangeUserRoleInput, *, actor: Actor) -> UserAdminResponse:
    return await _change_role(actor, args.user_id, UserChangeRoleRequest(role=args.role))


@admin_tool(
    name="set_user_debug",
    mutating=True,
    input_model=SetUserDebugInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.USERS]),
    description=(
        "Grant (debug_enabled=true) or revoke (false) a user's debug access, "
        "by user id: lets that user see the raw model requests and responses "
        "for their OWN turns, including persona and skill instructions and "
        "tool definitions, and the trace even when Detailed View is locked "
        "off. Off for everyone by default; the caller's own "
        "account may be set too. Takes effect on the user's next turn. "
        "MUTATING — this call is blocked until the admin explicitly confirms "
        "it in the panel; if declined, nothing is changed."
    ),
)
async def set_user_debug(args: SetUserDebugInput, *, actor: Actor) -> UserAdminResponse:
    return await _set_debug_enabled(
        actor, args.user_id, UserDebugRequest(debug_enabled=args.debug_enabled)
    )


@admin_tool(
    name="set_user_detail_level",
    mutating=True,
    input_model=SetUserDetailLevelInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.USERS]),
    description=(
        "Set how technical a user's answers read, by user id: detail_level is plain, "
        "balanced or technical, or null to clear it (the field is required). The user's own "
        "level wins over their groups'. Failed tool calls are always reported, whatever the "
        "level. Takes effect on the user's next turn. "
        "MUTATING — this call is blocked until the admin explicitly confirms "
        "it in the panel; if declined, nothing is changed."
    ),
)
async def set_user_detail_level(
    args: SetUserDetailLevelInput, *, actor: Actor
) -> UserAdminResponse:
    return await _set_detail_level(
        actor, args.user_id, DetailLevelRequest(detail_level=args.detail_level)
    )


@admin_tool(
    name="set_user_usage_visibility",
    mutating=True,
    input_model=SetUserUsageVisibilityInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.USERS]),
    description=(
        "Set what a user is shown of their own answers' usage, by user id: "
        "three independent checkboxes, show_model (the names of the models "
        "the answer used), show_tokens (the token count) and show_cost (the "
        "estimated cost in dollars) - any combination, all three required "
        "(false for everything the user should not see). A user holding the "
        "debug grant always sees all three. Takes effect on the user's next turn. "
        "MUTATING — this call is blocked until the admin explicitly confirms "
        "it in the panel; if declined, nothing is changed."
    ),
)
async def set_user_usage_visibility(
    args: SetUserUsageVisibilityInput, *, actor: Actor
) -> UserAdminResponse:
    return await _set_usage_visibility(
        actor,
        args.user_id,
        UserUsageVisibilityRequest(
            model=args.show_model, tokens=args.show_tokens, cost=args.show_cost
        ),
    )


@admin_tool(
    name="delete_user",
    mutating=True,
    input_model=DeleteUserInput,
    description=(
        "Delete a user by id. Only succeeds when the user has no recorded "
        "activity elsewhere (audit history, connected credentials, admin "
        "actions taken) — use deactivate_user instead when this refuses "
        "(409). Any personal skills or private automation blueprints the "
        "user owns are deleted along with them. Refuses (409) on the "
        "bootstrap admin, the caller's own account, or when it would "
        "leave zero active admin users platform-wide. MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is deleted."
    ),
)
async def delete_user(args: DeleteUserInput, *, actor: Actor) -> dict[str, object]:
    await _delete_user(actor, args.user_id)
    return {"deleted": True, "user_id": str(args.user_id)}
