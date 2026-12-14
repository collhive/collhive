"""Read-only Admin Control tool over the admin Users domain.

Mirrors ``backend/admin_agent/tools/skills.py`` — calls the shared service
layer (``backend/services/admin_users.py``) directly, never reimplements
admin logic. ``mutating=False``, so the confirm-gate in
``wrapper.run_admin_tool`` is a no-op for it in practice.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from backend.admin_agent.tools.registry import admin_tool
from backend.constants import LIST_USERS_DEFAULT_LIMIT, LIST_USERS_MAX_LIMIT
from backend.schemas.users import (
    SortOrderLiteral,
    UserListResponse,
    UserListSortLiteral,
    UserRoleLiteral,
)
from backend.services.actor import Actor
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
        # The assistant's list stays as it was; its own groups tools report
        # effective access.
        include_effective_access=False,
    )
