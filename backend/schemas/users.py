"""Response schemas for the admin user endpoints (extended).

Moved by name from ``backend/api/admin/users.py`` so the service layer
(``backend/services/users.py``) can build them without importing from the API
package. ``UserAdmin*``/``UserCreate``/``UserChangeRole``/``SetupLinkResult``
 back the admin Users page + the Admin Control tools
(``backend/admin_agent/tools/users.py`` / ``users_write.py``) — the shared
service layer (``backend.services.admin_users``) builds/accepts them so the
REST adapter and the tool adapters produce identical shapes regardless of
entry path.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, field_validator, model_serializer

from backend.schemas.detail_level import DetailLevelLiteral
from backend.schemas.usage import UsageBoxesIn, UsageBoxesOut

# ``users.role`` — the Literal twin of
# ``backend.db.constants.UserRole`` so OpenAPI/TypeScript get a closed
# enum; ``test_user_role_literal_matches_enum`` pins the two together.
UserRoleLiteral = Literal["admin", "user"]

# How the admin Users list is ordered. ``name`` (the default) is
# the display name; the two month sorts order the WHOLE filtered list by this
# month's tokens or estimated cost, then page it.
UserListSortLiteral = Literal["name", "month_tokens", "month_cost"]
SortOrderLiteral = Literal["asc", "desc"]


class StaleClientResponse(BaseModel):
    id: UUID
    email: str
    display_name: str
    last_seen_at: datetime | None

    model_config = {"from_attributes": True}


AccessSourceKindLiteral = Literal["direct", "group"]


class AccessSourceOut(BaseModel):
    """Where part of a user's access comes from: assigned to them directly, or
    through the group ``group_id`` / ``group_name``."""

    kind: AccessSourceKindLiteral
    group_id: UUID | None = None
    group_name: str | None = None


class EffectivePersonaOut(BaseModel):
    persona_id: UUID
    name: str
    enabled: bool
    sources: list[AccessSourceOut]


class EffectiveProfileOut(BaseModel):
    """The security profile in force and the source it comes from (the direct profile wins,
    else the highest-precedence group that has one)."""

    profile_id: UUID
    name: str | None = None
    source: AccessSourceOut


class UsageSourcesOut(BaseModel):
    """Per Show-usage box, what turns it on: direct first, then groups by name."""

    model: list[AccessSourceOut]
    tokens: list[AccessSourceOut]
    cost: list[AccessSourceOut]


class EffectiveDetailLevelOut(BaseModel):
    """The answer detail level in force and the source it comes from (the user's own wins,
    else the highest-precedence group that has one)."""

    level: DetailLevelLiteral
    source: AccessSourceOut


class UserEffectiveAccess(BaseModel):
    """A user's access computed live from their direct assignments plus every group they
    belong to, each part with its sources. Empty ``*_sources`` = nothing grants
    it (DEBUG off, a Show-usage box off, not an admin)."""

    personas: list[EffectivePersonaOut]
    security_profile: EffectiveProfileOut | None = None
    debug: bool
    debug_sources: list[AccessSourceOut]
    # Show usage: the effective boxes, and per box what turns it on.
    usage: UsageBoxesOut
    usage_sources: UsageSourcesOut
    is_admin: bool
    admin_sources: list[AccessSourceOut]
    # What the groups alone give, ignoring the direct settings: the profile that would apply
    # if the direct one were cleared, and the Show-usage boxes the groups give, each with its
    # groups. Lets the admin see what a direct change leaves in force.
    group_security_profile: EffectiveProfileOut | None = None
    group_usage: UsageBoxesOut
    group_usage_sources: UsageSourcesOut
    # The answer detail level in force (``None`` = not set anywhere), and what the groups alone
    # give - the level that would apply if the user's own were cleared.
    detail_level: EffectiveDetailLevelOut | None = None
    group_detail_level: EffectiveDetailLevelOut | None = None


class UserAdminResponse(BaseModel):
    """One row of the admin Users list/detail.

    ``role`` is the user's fixed role, ``admin`` or ``user``
    (it replaced ``role_id``/``role_name``).
    ``last_login_at`` is distinct from the pre-existing, unrelated
    ``last_seen_at`` — see ``backend.db.models.identity.User``'s docstring.
    """

    id: UUID
    email: str
    display_name: str
    role: UserRoleLiteral
    auth_source: str
    active: bool
    is_bootstrap_admin: bool
    created_at: datetime
    last_login_at: datetime | None
    last_seen_at: datetime | None
    # The user's security profile, if any (at
    # most one; None = nothing narrowed).
    security_profile_id: UUID | None = None
    security_profile_name: str | None = None
    # The user's debug grant (``users.debug_enabled``) — the only
    # gate on the stream-only debug payloads. Set with
    # ``PATCH /api/admin/users/{id}/debug``.
    debug_enabled: bool
    # What the user is shown of the model names, tokens and
    # estimated cost of their answers - the user's OWN three boxes (a DEBUG user
    # always sees all three; groups add more, see ``effective_access``). Set with
    # ``PATCH /api/admin/users/{id}/usage-visibility``.
    usage: UsageBoxesOut
    # The user's OWN answer detail level (``users.detail_level``; ``None`` = not set; groups
    # may still give one, see ``effective_access``). Set with
    # ``PATCH /api/admin/users/{id}/detail-level``.
    detail_level: DetailLevelLiteral | None = None
    # The user's effective access with its sources (direct and through groups).
    # Filled by the Users list and ``GET /api/admin/users/{id}``; ``None`` on the
    # responses of the mutating endpoints, which do not recompute it.
    effective_access: UserEffectiveAccess | None = None

    model_config = {"from_attributes": True}

    @model_serializer(mode="wrap")
    def _omit_unset_effective_access(self, handler):
        """Leave ``effective_access`` out when it was not computed, so the responses and the
        Admin Assistant's tool output that never carried it stay exactly as they were."""
        data = handler(self)
        if data.get("effective_access") is None:
            data.pop("effective_access", None)
        return data


class UserCreateRequest(BaseModel):
    """Body for ``POST /api/admin/users`` — an admin-created local account.

    No password is collected here — the account is credential-less until
    the admin hands the returned one-time setup link to the user (the "credential hand-over =
    one-time link" decision).
    """

    email: str
    display_name: str
    role: UserRoleLiteral = "user"

    # Plain `str`, not `EmailStr` — mirrors ``LocalLoginRequest.email``
    # (``backend/api/auth_local.py``): normalization
    # (strip + lowercase) and the real "is this usable" check both happen
    # in the service layer against DB state, matching the SSO upsert
    # path's own bare "non-blank" gate (``backend.services.auth_web.
    # upsert_sso_user``) rather than a second, differently-strict format
    # validator living only on this one entry point.
    @field_validator("email")
    @classmethod
    def email_looks_like_an_email(cls, v: str) -> str:
        v = v.strip()
        if not v or "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("email must be a valid email address")
        return v

    @field_validator("display_name")
    @classmethod
    def display_name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("display_name must not be empty")
        return v


class SetupLinkResult(BaseModel):
    """A freshly minted one-time setup link.

    Returned ONCE by ``create_user``/``reset_credential`` — never
    re-derivable from a later read of the DATABASE (the raw token is never
    stored, only its hash), and never written to a log line, an
    ``audit_trace_events`` payload, or an ``audit_admin_actions`` payload
    on EITHER entry path (see ``backend.services.auth_local.
    mint_setup_link``'s "never logged" posture, and
    ``backend/admin_agent/tools/wrapper.py``'s success-audit write, which
    records only a tool call's ``args``, never its return payload).

    Caveat specific to the (Admin Control tool) path: the assistant's own reply — link included
    — IS persisted as
    part of that admin's chat history (``admin_chat_messages.content``,
    encrypted per-user) and is replayed into the model's own context on
    later turns in the same conversation until it ages out of the
    replayed window; see ``backend/services/_admin_chat_persistence.py``.
    Not a plaintext-at-rest leak (nobody but that admin can decrypt it)
    and not a re-derivation from THIS schema's own data, but it means
    "shown exactly once" is a REST-path guarantee only — the path's
    tool descriptions and ARCHITECTURE.md say so explicitly.
    """

    setup_link: str


class UserCreateResult(BaseModel):
    """``id`` duplicates ``user.id`` at the top level — every other admin
    ``create_*`` tool's response carries its new row's id at the TOP level
    (``PersonaResponse.id``, ``SecurityProfileResponse.id``, ...), which is what the
    generic ``on_success_ui=UiEffect(focus=Ref("result.id"))`` convention
    (and its registry-wide regression test,
    ``test_all_registered_focus_effects_resolve_alongside_navigate``)
    assumes for every tool that sets ``focus``. This result nests the new
    user under ``user`` (alongside the one-time ``setup_link``, which has
    nowhere else to live), so ``id`` is duplicated here rather than special-
    casing the focus convention for one tool.
    """

    id: UUID
    user: UserAdminResponse
    setup_link: str


class UserChangeRoleRequest(BaseModel):
    role: UserRoleLiteral


class UserDebugRequest(BaseModel):
    """Body for ``PATCH /api/admin/users/{id}/debug`` — grant or
    revoke the user's "Show debug" access to the raw model requests and
    responses of their own turns."""

    debug_enabled: bool


class UserUsageVisibilityRequest(UsageBoxesIn):
    """Body for ``PATCH /api/admin/users/{id}/usage-visibility``: the three boxes (``model``,
    ``tokens``, ``cost``) the user is shown of
    their own answers' usage - any combination, all three required."""


class UserListItem(UserAdminResponse):
    """One row of the admin Users LIST specifically — adds
    ``is_last_admin`` on top of every ``UserAdminResponse`` field.

    ``True`` for AT MOST one row across a whole ``list_users`` call: the
    one active ``role = 'admin'`` user who can actually authenticate right now,
    when they are the ONLY such user platform-wide. Computed ONCE per
    ``list_users`` call, from TWO extra statements total (``_auth_shared.
    get_tenant_config`` plus ``_auth_shared.admin_ids_able_to_sign_in``,
    the latter one query over the platform's full admin population;
    #an earlier "one extra query" wording undercounted by one) — NOT per row, so a page of N
    users costs that same fixed two-statement overhead, not N times it.
    Reuses the IDENTICAL eligibility conditions
    (``_auth_shared._eligible_admin_conditions``) that
    ``backend.services.admin_users._would_remove_last_active_admin`` — the
    real, authoritative guard behind ``delete_user``/``deactivate_user``/
    ``change_role`` — evaluates at mutation time, so the two can never
    silently drift apart the way two independently-hand-rolled predicates
    could.

    **This "can never drift" claim held only for the base sign-in rule,
    not for the dev-bypass-seed exclusion layered on top of it — and it
    DID drift once**: when
    ``admin_ids_able_to_sign_in`` (this flag's own data source) arrived
    from master, it called the shared ``_admin_sign_in_condition``
    correctly but was written before the seed exclusion existed, so it
    was the one function of three missing it — a real, live bug (the
    dev-seed user padded the eligible SET this flag reads without moving
    the COUNT the mutation-time guard reads, so with exactly one real
    admin plus the seed, neither row got flagged). Fixed by moving the
    exclusion INTO ``_eligible_admin_conditions`` itself, alongside the
    base rule, so every current and future caller gets both terms
    together or neither — see that function's own docstring.

    **This field is a UI hint only.** It tells the admin Users page which
    row to disable Delete/Deactivate/"Change role away from admin" for,
    with a reason, BEFORE the admin discovers the same refusal as a 409 at
    confirm time — it is never itself the source of truth. The service
    guard remains authoritative and is re-evaluated, independently, on
    every mutating call regardless of what this flag said on the read
    that preceded it (e.g. a concurrent admin could have changed the
    picture in between).
    """

    is_last_admin: bool
    # This calendar month's (UTC) tokens and estimated cost for the
    # user - the "This month" column. `month_cost_usd` is a decimal string;
    # `month_cost_partial` is true when something is left out of it (an
    # unpriced model, unmeasured usage, or a row from before the cost snapshot).
    month_tokens: int = 0
    month_cost_usd: str = "0"
    month_cost_partial: bool = False
    # How many security-profile warnings this
    # user has — a persona they are connected to offers a skill their own
    # profile denies, or their profile has a tool deny entry that no longer
    # resolves against its server's manifest. Computed at read time;
    # ``GET /api/admin/users/{id}/profile-warnings`` lists them.
    profile_warnings: int = 0


class UserListResponse(BaseModel):
    """Paginated ``list_users`` result (the endpoint and the tool were both unbounded before
    this). ``total`` is the count matching the filters BEFORE `limit`/
    `offset` are applied, so a caller (the admin page, or the assistant)
    can tell whether there is more to page through.
    """

    items: list[UserListItem]
    total: int
