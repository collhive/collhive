"""Read-only Admin Control tools over the admin Users domain.

Mirrors ``backend/admin_agent/tools/skills.py`` — calls the shared service
layer (``backend/services/admin_users.py``) directly, never reimplements
admin logic. ``mutating=False``, so the confirm-gate in
``wrapper.run_admin_tool`` is a no-op for it in practice.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from backend.admin_agent.tools.registry import admin_tool
from backend.constants import LIST_USERS_DEFAULT_LIMIT, LIST_USERS_MAX_LIMIT
from backend.schemas.users import (
    SortOrderLiteral,
    UserAdminResponse,
    UserListResponse,
    UserListSortLiteral,
    UserRoleLiteral,
)
from backend.services.actor import Actor
from backend.services.admin_users import get_user as _get_user_service
from backend.services.admin_users import list_users as _list_users_service


class ListUsersInput(BaseModel):
    """Every field is optional and ANDed — mirrors ``GET /api/admin/users``'s
     query parameters exactly, including the ``limit``/``offset`` page bound
    ."""

    search: str | None = None
    auth_source: str | None = None
    role: UserRoleLiteral | None = None
    active: bool | None = None
    limit: int = Field(default=LIST_USERS_DEFAULT_LIMIT, ge=1, le=LIST_USERS_MAX_LIMIT)
    offset: int = Field(default=0, ge=0)
    sort: UserListSortLiteral = "name"
    order: SortOrderLiteral = "asc"


@admin_tool(
    name="list_users",
    mutating=False,
    input_model=ListUsersInput,
    description=(
        "List/search users (id, email, display name, role, auth source "
        "[local|oidc], active status, bootstrap-admin flag, last login, "
        "last seen). Filters: search (matches email or display name, "
        "partial/case-insensitive), auth_source, role ('admin' or 'user'), active. All "
        "filters are optional and ANDed. Paginated: limit (default "
        f"{LIST_USERS_DEFAULT_LIMIT}, max {LIST_USERS_MAX_LIMIT}) and offset; "
        "the response's `total` is the full matching count before paging, "
        "so ask again with a higher offset if there's more to see. "
        "Each row carries this calendar month's (UTC) tokens and estimated "
        "cost in dollars (month_tokens, month_cost_usd, month_cost_partial); "
        "sort 'month_tokens' or 'month_cost' (with order 'asc'/'desc') ranks "
        "the whole list by them, default sort 'name'. "
        "Read-only."
    ),
)
async def list_users(args: ListUsersInput, *, actor: Actor) -> UserListResponse:
    return await _list_users_service(
        search=args.search,
        auth_source=args.auth_source,
        role=args.role,
        active=args.active,
        limit=args.limit,
        offset=args.offset,
        sort=args.sort,
        order=args.order,
        # The list stays as it was: effective access, with its sources, is
        # one user at a time through get_user_effective_access.
        include_effective_access=False,
    )


class GetUserEffectiveAccessInput(BaseModel):
    user_id: UUID


@admin_tool(
    name="get_user_effective_access",
    mutating=False,
    input_model=GetUserEffectiveAccessInput,
    description=(
        "A user's effective access (by user_id, from list_users), computed live from their "
        "own direct assignments plus every group they belong to, each part with its sources "
        "(`direct`, or a group's id and name): the personas they reach, the security profile "
        "in force (their own wins, else the highest-precedence group's) with "
        "group_security_profile — what would apply if the direct one were cleared — DEBUG, "
        "the Show-usage boxes (usage, per box in usage_sources), the answer detail level "
        "(detail_level, with group_detail_level — what the groups alone give) and whether "
        "they are an admin (admin_sources). Also returns the user's row (role, active, direct "
        "profile and settings). Use it to answer 'why can this user…' and to see what a group "
        "change does for them. Read-only."
    ),
)
async def get_user_effective_access(
    args: GetUserEffectiveAccessInput, *, actor: Actor
) -> UserAdminResponse:
    return await _get_user_service(args.user_id)
