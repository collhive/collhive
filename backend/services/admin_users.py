"""Service layer for the admin Users domain.

Backs both ``backend/api/admin/users.py`` (REST) and the Admin Control
tools (``backend/admin_agent/tools/users.py`` / ``users_write.py``) —
mirrors every other admin domain: HTTP-agnostic, raises only
``backend.services.errors.ServiceError`` subclasses, and every mutation
writes an ``audit_admin_actions`` row via ``write_admin_action`` so the two
entry paths produce identical rows regardless of which one was used.

Local accounts stay a minimal AUTHENTICATION source, not an identity
product (a framing decision) — this module owns exactly the six
operations decided on: create, reset credential, deactivate,
reactivate, change role, delete. No invites, no self-service signup, no
email delivery. One per-user setting beside them, the debug
grant (``set_debug_enabled``).

**One-time setup links.** ``create_user``/``reset_credential`` mint a fresh
one-time link via ``backend.services.auth_local.mint_setup_link`` — the
SAME helper (and therefore the same token shape/TTL/link format) the
bootstrap-admin mint uses. The link is returned in the function's result
ONLY — never written to a log line, an ``audit_trace_events`` payload, or
an ``audit_admin_actions`` payload on either entry path. See
``backend.schemas.users.SetupLinkResult``'s docstring for the one caveat: on the path the
assistant's own reply is
persisted as (encrypted) chat history, so "shown exactly once" is a
REST-path guarantee only.

Both ``create_user`` and ``reset_credential`` refuse (409) under
``tenant_config.auth_sources == 'oidc'`` — minting
a local account/credential on a workspace that has turned local sign-in
off would create (or resurrect) an account that can never sign in, and
the anti-enumeration fix makes that failure indistinguishable from a
typo'd password. See ``_refuse_if_local_sign_in_disabled``.

**Bootstrap-admin / self protection.** ``delete_user``/``deactivate_user``
refuse (``ConflictError``, 409) on the bootstrap admin (would destroy the
OIDC-lockout recovery path) or on the
caller's own account (an admin cannot delete/deactivate themselves through
this surface — avoids a self-inflicted lockout with no one else able to
undo it in the same breath). ``change_role`` refuses a self-demotion
(caller changing their OWN role to ``user``) outright, the same posture,
for the same reason.

**Zero-active-admin lockout guard.**
``change_role``, ``deactivate_user`` and ``delete_user`` all refuse (409)
when applying the change would leave the platform with zero active
``role = 'admin'`` users able to sign in — the ``is_bootstrap_admin`` flag
alone is not a sufficient invariant, because a deployment upgraded from a
pre-local-accounts SSO install may have no bootstrap admin at all (migration 0097
backfills every existing user to ``auth_source=oidc``,
``is_bootstrap_admin=false``). Since the roles table went this is the ONLY place a user can lose
admin status. See
``_would_remove_last_active_admin``.

**Delete vs. deactivate.** ``delete_user`` reuses the EXISTING ownership
cascades — ``skills.owner_user_id`` and ``automations.user_id`` (the
user's personal skills / private automation blueprints), plus
``conversations.user_id``,
``web_sessions.user_id``, ``user_setup_tokens.user_id``,
``native_auth_codes.user_id``, and ``oauth_consent_pending.user_id`` — all
declared ``ON DELETE CASCADE`` at the DB level already (see each model's
own FK), so a plain ``DELETE FROM users`` sweeps them with NO new cascade
code written here (the user's personal skills follow
``skills.owner_user_id``, so the same plain delete removes
them too). What it does NOT sweep —
append-only audit tables and connected-credential tables, none of which
carry ``ON DELETE CASCADE`` by design — is checked explicitly by
``_has_blocking_activity`` and turned into a clear 409 rather than a raw
``IntegrityError`` (mirrors ``backend.services.mcp_servers.delete_mcp_server``'s
skill-reference guard).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import LIST_USERS_DEFAULT_LIMIT, LIST_USERS_MAX_LIMIT
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AuthSource,
    TenantAuthSources,
    UserRole,
)
from backend.db.models.api_wrappers import ApiWrapperOperationTest
from backend.db.models.conversations import Conversation
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AdminAction, AuditEvent, AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.schemas.detail_level import DetailLevelRequest
from backend.schemas.tenant import oidc_login_configured
from backend.schemas.usage import UsageBoxesOut
from backend.schemas.users import (
    AccessSourceOut,
    EffectiveDetailLevelOut,
    EffectivePersonaOut,
    EffectiveProfileOut,
    SetupLinkResult,
    SortOrderLiteral,
    UsageSourcesOut,
    UserAdminResponse,
    UserChangeRoleRequest,
    UserCreateRequest,
    UserCreateResult,
    UserDebugRequest,
    UserEffectiveAccess,
    UserListItem,
    UserListResponse,
    UserListSortLiteral,
    UserUsageVisibilityRequest,
)
from backend.services import (
    _auth_shared,
    auth_local,
    push_notifications,
    service_forget,
    service_sessions,
)
from backend.services._automations_engine import activate_user_skipping_missed_slots
from backend.services._conversations_persistence import (
    collect_attachment_blob_refs,
    delete_attachment_blobs,
)
from backend.services._dev_seed import (
    DEV_SSO_SUBJECT,
    dev_auth_bypass_enabled,
    is_dev_seed_user,
)
from backend.services._session import session
from backend.services._tenant_config_urls import get_public_url
from backend.services.actor import Actor
from backend.services.detail_level import check_detail_level
from backend.services.effective_access import (
    AccessSource,
    EffectiveAccess,
    effective_access_batch,
)
from backend.services.errors import ConflictError, NotFoundError
from backend.services.security_profiles import profile_names, profile_warnings_by_user
from backend.services.usage_boxes import UsageBoxes
from backend.services.usage_totals import (
    MonthUsage,
    month_start,
    month_usage_for_users,
    month_usage_subquery,
)
from backend.telemetry.writer import write_admin_action

_LOCAL_SIGN_IN_DISABLED_MESSAGE = (
    "Local sign-in is disabled for this workspace. Set auth_sources to 'both' or 'local' first."
)
_ZERO_ACTIVE_ADMINS_MESSAGE_TEMPLATE = "Cannot {verb}: it would leave no active admin users."
# Refuse to reactivate the dev-auth-bypass seed while DEV_AUTH_BYPASS is off.
_DEV_SEED_USER_REACTIVATE_MESSAGE = (
    "Cannot reactivate the dev-auth-bypass seed user while DEV_AUTH_BYPASS is off for this backend."
)
# The "Sign in as dev admin" button promises an admin; a demoted seed user
# would silently break that promise the next time the bypass is used.
_DEV_SEED_USER_REROLE_MESSAGE = (
    "Cannot change the dev-auth-bypass seed user's role; it is always an admin."
)
# The seed user is hidden while DEV_AUTH_BYPASS is off,
# so its debug grant is not settable then either (the security-profile and
# persona setters' posture).
_DEV_SEED_USER_HIDDEN_DEBUG_MESSAGE = (
    "Cannot change the dev-auth-bypass seed user's debug access while "
    "DEV_AUTH_BYPASS is off for this backend."
)

_DEV_SEED_USER_HIDDEN_DETAIL_LEVEL_MESSAGE = (
    "Cannot change the dev-auth-bypass seed user's answer detail level while "
    "DEV_AUTH_BYPASS is off for this backend."
)

_DEV_SEED_USER_HIDDEN_USAGE_MESSAGE = (
    "Cannot change the dev-auth-bypass seed user's usage visibility while "
    "DEV_AUTH_BYPASS is off for this backend."
)


def _user_fields(user: User, profile_name: str | None) -> dict[str, object]:
    """The field mapping shared by ``_to_response``/``_to_list_item`` below —
    factored out so ``_to_list_item`` builds its
    ``UserListItem`` directly from THESE raw values rather than from an
    already-validated ``UserAdminResponse.model_dump()``, which validated
    every one of these fields a SECOND time for no reason (Pydantic
    validates on construction; the previous version constructed a
    ``UserAdminResponse`` — validation #1 — dumped it back to a plain
    dict, then fed that into ``UserListItem(...)`` — validation #2 of the
    identical values)."""
    return dict(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        auth_source=user.auth_source,
        active=user.active,
        is_bootstrap_admin=user.is_bootstrap_admin,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        last_seen_at=user.last_seen_at,
        security_profile_id=user.security_profile_id,
        security_profile_name=profile_name,
        debug_enabled=user.debug_enabled,
        detail_level=user.detail_level,
        usage=UsageBoxesOut(
            model=user.usage_show_model, tokens=user.usage_show_tokens, cost=user.usage_show_cost
        ),
    )


def _source_out(source: AccessSource) -> AccessSourceOut:
    return AccessSourceOut(
        kind=source.kind.value, group_id=source.group_id, group_name=source.group_name
    )


async def _effective_access_out(
    db: AsyncSession, users: list[User]
) -> dict[UUID, UserEffectiveAccess]:
    """The Users list's / detail's effective access with sources, for every user
    in a fixed number of statements: ``effective_access_batch`` plus one lookup each for the
    persona and profile names - never per row."""
    access: dict[UUID, EffectiveAccess] = await effective_access_batch(db, users)
    persona_ids = {p for a in access.values() for p in a.persona_ids}
    personas = {}
    if persona_ids:
        personas = {
            pid: (name, enabled)
            for pid, name, enabled in (
                await db.execute(
                    select(Persona.id, Persona.name, Persona.enabled).where(
                        Persona.id.in_(persona_ids)
                    )
                )
            ).all()
        }
    profiles = await profile_names(
        db,
        [a.profile_id for a in access.values()] + [a.group_profile_id for a in access.values()],
    )
    out: dict[UUID, UserEffectiveAccess] = {}
    for uid, a in access.items():
        ordered = sorted(a.persona_ids, key=lambda p: (personas[p][0].casefold(), str(p)))
        out[uid] = UserEffectiveAccess(
            personas=[
                EffectivePersonaOut(
                    persona_id=p,
                    name=personas[p][0],
                    enabled=personas[p][1],
                    sources=[_source_out(s) for s in a.persona_sources[p]],
                )
                for p in ordered
            ],
            security_profile=(
                EffectiveProfileOut(
                    profile_id=a.profile_id,
                    name=profiles.get(a.profile_id),
                    source=_source_out(a.profile_source),
                )
                if a.profile_id is not None and a.profile_source is not None
                else None
            ),
            debug=a.debug,
            debug_sources=[_source_out(s) for s in a.debug_sources],
            usage=_boxes_out(a.usage),
            usage_sources=_usage_sources_out(a.usage_sources),
            is_admin=a.is_admin,
            admin_sources=[_source_out(s) for s in a.admin_sources],
            group_security_profile=(
                EffectiveProfileOut(
                    profile_id=a.group_profile_id,
                    name=profiles.get(a.group_profile_id),
                    source=_source_out(a.group_profile_source),
                )
                if a.group_profile_id is not None and a.group_profile_source is not None
                else None
            ),
            group_usage=_boxes_out(a.group_usage),
            group_usage_sources=_usage_sources_out(a.group_usage_sources),
            detail_level=_level_out(a.detail_level, a.detail_level_source),
            group_detail_level=_level_out(a.group_detail_level, a.group_detail_level_source),
        )
    return out


def _level_out(level: str | None, source: AccessSource | None) -> EffectiveDetailLevelOut | None:
    if level is None or source is None:
        return None
    return EffectiveDetailLevelOut(level=level, source=_source_out(source))


def _boxes_out(boxes: UsageBoxes) -> UsageBoxesOut:
    return UsageBoxesOut(model=boxes.model, tokens=boxes.tokens, cost=boxes.cost)


def _usage_sources_out(sources: Mapping[str, tuple[AccessSource, ...]]) -> UsageSourcesOut:
    return UsageSourcesOut(
        **{box: [_source_out(s) for s in found] for box, found in sources.items()}
    )


async def _to_response(db: AsyncSession, user: User) -> UserAdminResponse:
    names = await profile_names(db, [user.security_profile_id])
    return UserAdminResponse(**_user_fields(user, names.get(user.security_profile_id)))


def _to_list_item(
    user: User,
    *,
    is_last_admin: bool,
    profile_name: str | None,
    profile_warnings: int,
    month: MonthUsage | None = None,
    effective_access: UserEffectiveAccess | None = None,
) -> UserListItem:
    month = month or MonthUsage()
    return UserListItem(
        **_user_fields(user, profile_name),
        effective_access=effective_access,
        is_last_admin=is_last_admin,
        profile_warnings=profile_warnings,
        month_tokens=month.tokens,
        month_cost_usd=format(month.cost_usd, "f"),
        month_cost_partial=month.partial,
    )


def _refuse_if_protected(user: User, actor: Actor, *, verb: str) -> None:
    """Shared guard for ``delete_user``/``deactivate_user`` — see module docstring."""
    if user.is_bootstrap_admin:
        raise ConflictError(f"Cannot {verb} the bootstrap admin account.")
    if user.id == actor.id:
        raise ConflictError(f"Cannot {verb} your own account.")


async def _refuse_if_local_sign_in_disabled(db: AsyncSession) -> None:
    """Shared guard for ``create_user``/``reset_credential`` — see module docstring."""
    tenant_cfg = await _auth_shared.get_tenant_config(db)
    if tenant_cfg is not None and tenant_cfg.auth_sources == TenantAuthSources.OIDC:
        raise ConflictError(_LOCAL_SIGN_IN_DISABLED_MESSAGE)


async def _would_remove_last_active_admin(
    db: AsyncSession, user: User, *, new_role: UserRole | None
) -> bool:
    """Whether the pending change to *user* would CAUSE zero ``admin``
    users who can ACTUALLY SIGN IN under the CURRENT ``auth_sources``
    setting to remain platform-wide (``auth_sources``-aware; a pure
    ``>=1 -> 0`` transition check — see the module docstring and
    ``backend.services._auth_shared.count_admins_able_to_sign_in``'s
    docstring for the full rationale).

    Before the ``auth_sources``-aware guard this counted every OTHER active admin-role user
    platform-wide, regardless of ``auth_source`` — which reported "an
    admin still exists" on a workspace whose only remaining admin-role
    user was, say, an SSO account nobody could use because
    ``auth_sources='local'``. The guard became ``auth_sources``-aware
    but kept asking "would zero remain" rather than "would this ACTION
    cause zero to remain" — so on a platform ALREADY at zero admins able
    to sign in (a reachable, if degraded, state — see the
    time-decaying setup-link credit, or an ``oidc`` tenant whose bootstrap
    admin was never minted), it refused deactivating/deleting/re-roling
    *any* user whatsoever, including a plain non-admin employee who has
    nothing to do with admin access — precisely when an admin might most
    urgently need to deactivate a compromised account. Now it FIRST checks
    whether *user* currently counts at all; if the platform was already at
    zero before this action, there is nothing left to protect and the
    action proceeds (the zero state itself is not this guard's problem to
    solve — see ``ARCHITECTURE.md``).

    Counts every OTHER eligible admin. If that alone is nonzero, the
    action is always safe (``False``) regardless of *user*. Otherwise
    *user* is the platform's ONLY remaining way in (if they currently
    count at all) — re-evaluates *user*'s OWN eligibility against their
    CURRENT role/active state (not the pending one) to answer "does the
    platform currently have zero, or exactly one, admin able to sign in":
      - Currently zero (``user`` themselves don't presently qualify
        either — wrong ``auth_source``, inactive, or no
        password/live-link/OIDC-config): this action cannot be the CAUSE,
        so it's allowed (``False``) no matter what it does.
      - Currently exactly one (``user`` themselves are it): refuse
        (``True``) unless *user* would STILL qualify (active AND admin,
        directly or through a ``members_are_admins`` group)
        after the pending change (``new_role`` is the direct role after it,
        ``None`` when the user stops being a user at all):
          - ``deactivate_user``/``delete_user`` (``new_role=None``): always refused — the
            user stops being an active user at all, admin or not.
          - ``change_role``: the new role with the user's unchanged
            ``active`` — re-checked against the
            SAME sign-in-eligibility rule via
            ``admin_would_be_able_to_sign_in``, since "still active and
            admin" alone is no longer sufficient (a local admin with no
            password and no live setup link is active and admin-role but
            still can't sign in).

    Takes ``_auth_shared.lock_tenant_config_row`` BEFORE counting — see that function's own
    docstring
    for why: it serializes this check-then-write against
    ``backend.services.tenant_config.set_auth_sources``'s own guards,
    which take the identical lock, closing a TOCTOU window between the
    two.
    """
    await _auth_shared.lock_tenant_config_row(db)
    tenant_cfg = await _auth_shared.get_tenant_config(db)
    auth_sources = tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
    oidc_configured = tenant_cfg is not None and oidc_login_configured(
        tenant_cfg.oidc_issuer, tenant_cfg.oidc_client_id
    )

    others = await _auth_shared.count_admins_able_to_sign_in(
        db,
        auth_sources=auth_sources,
        oidc_configured=oidc_configured,
        exclude_user_id=user.id,
    )
    if others > 0:
        return False

    user_currently_counts = await _auth_shared.admin_would_be_able_to_sign_in(
        db,
        user.id,
        auth_sources=auth_sources,
        oidc_configured=oidc_configured,
        role=user.role,
        active=user.active,
    )
    if not user_currently_counts:
        # The platform was ALREADY at zero admins able to sign in before
        # this action (this user included) — this action cannot be what
        # CAUSES that, so it is not this guard's place to refuse it.
        return False
    if new_role is None:
        return True
    # ``new_role`` is the DIRECT role after the change; a group that makes the user an admin
    # still counts, so demoting the last direct admin is fine while a group admin
    # able to sign in remains (or this user is in such a group).
    return not await _auth_shared.admin_would_be_able_to_sign_in(
        db,
        user.id,
        auth_sources=auth_sources,
        oidc_configured=oidc_configured,
        role=new_role,
        active=user.active,
    )


async def _has_blocking_activity(db: AsyncSession, user_id: UUID) -> bool:
    """Whether *user_id* is referenced by a table that does NOT cascade on
    user delete — audit history, a connected OAuth credential, or an admin
    action the user took.

    None of these carry ``ON DELETE CASCADE`` (append-only audit tables and
    credential tables are deliberately never pruned by a user's own
    deletion), so attempting the delete anyway would surface as a raw
    ``IntegrityError`` — this pre-check turns that into the same clear 409
    every other admin delete guard in this codebase gives instead. Does
    NOT check what ``delete_user`` removes anyway: the tables that DO
    cascade (private automation blueprints,
    conversations, sessions, setup tokens, native auth codes, pending OAuth
    consent, personal skills via ``skills.owner_user_id``); see the module
    docstring.

    ``oauth_consent_pending`` was checked here at first — removed because migration 0012 declares
    its
    ``user_id`` FK ``ON DELETE CASCADE`` (confirmed against the live DB),
    so it was never a real blocker; a pending-consent-only user was being
    refused deletion for a row that would have been swept automatically.
    """
    checks = (
        select(AuditEvent.id).where(AuditEvent.user_id == user_id),
        select(AdminAction.id).where(AdminAction.admin_user_id == user_id),
        select(AuditOauthEvent.id).where(AuditOauthEvent.user_id == user_id),
        select(OauthToken.user_id).where(OauthToken.user_id == user_id),
        select(ApiWrapperOperationTest.id).where(
            ApiWrapperOperationTest.tested_by_user_id == user_id
        ),
    )
    for stmt in checks:
        result = await db.execute(stmt.limit(1))
        if result.first() is not None:
            return True
    return False


async def list_users(
    *,
    search: str | None = None,
    auth_source: str | None = None,
    role: str | None = None,
    active: bool | None = None,
    limit: int = LIST_USERS_DEFAULT_LIMIT,
    offset: int = 0,
    sort: UserListSortLiteral = "name",
    order: SortOrderLiteral = "asc",
    include_effective_access: bool = True,
) -> UserListResponse:
    """List/search users for the admin Users page + the ``list_users`` tool.

    ``sort`` / ``order``: ``name`` (default; display name, then
    email) or ``month_tokens`` / ``month_cost`` - the WHOLE filtered list
    ordered by this calendar month's tokens or estimated cost (UTC), then
    paged. Every row carries ``month_tokens`` / ``month_cost_usd`` /
    ``month_cost_partial`` either way.

    Filters are ANDed together; every filter is optional. ``search`` matches
    email OR display name, case-insensitively, on a partial substring.

    ``limit``/``offset`` bound the page (both
    entry paths were unbounded before this); ``limit`` is clamped to
    ``[1, LIST_USERS_MAX_LIMIT]`` and ``offset`` to ``>= 0`` here, so a
    misbehaving/adversarial caller on EITHER entry path (REST query
    params, or a tool argument the model made up) can't force an
    unbounded result. ``UserListResponse.total`` is the count matching the
    filters BEFORE paging, so a caller can tell whether more rows exist.

    Each returned row's ``is_last_admin`` is computed from
    TWO extra statements total — ``_auth_shared.get_tenant_config`` (the
    current ``auth_sources``/OIDC config) and ``_auth_shared.
    admin_ids_able_to_sign_in`` (the platform-wide eligible-admin-id set,
    unaffected by this call's own filters/paging, since the invariant it
    answers is platform-wide, not page-wide) — rather than one query PER
    ROW (an earlier "one extra query" wording undercounted by one) — see ``UserListItem``'s
    docstring for what the flag means and why it can never drift from
    the real guard (``_would_remove_last_active_admin`` below).
    """
    clamped_limit = max(1, min(limit, LIST_USERS_MAX_LIMIT))
    clamped_offset = max(0, offset)

    conditions = []
    if search and search.strip():
        term = f"%{search.strip()}%"
        conditions.append(or_(User.email.ilike(term), User.display_name.ilike(term)))
    if auth_source:
        conditions.append(User.auth_source == auth_source)
    if role is not None:
        conditions.append(User.role == role)
    if active is not None:
        conditions.append(User.active == active)
    # Hide the dev-auth-bypass seed user from every list/search
    # (and so from the list_users tool, which calls this same function)
    # while DEV_AUTH_BYPASS is off — nothing can sign in as it any more.
    # `is_distinct_from` (not `!=`) so a NULL sso_subject (every local-
    # account row) is never spuriously excluded — see `count_admins_able_
    # to_sign_in`'s identical note.
    if not dev_auth_bypass_enabled():
        conditions.append(User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT))

    async with session() as db:
        count_stmt = select(func.count()).select_from(User).where(*conditions)
        total = int((await db.execute(count_stmt)).scalar_one())

        page_stmt = select(User).where(*conditions)
        if sort == "name":
            ordering = [User.display_name, User.email]
            if order == "desc":
                ordering = [User.display_name.desc(), User.email.desc()]
        else:
            # Ordering by usage needs every user's month, not only the page's.
            usage = month_usage_subquery(month_start())
            page_stmt = page_stmt.outerjoin(usage, usage.c.user_id == User.id)
            key = func.coalesce(usage.c.tokens if sort == "month_tokens" else usage.c.cost, 0)
            ordering = [
                key.desc() if order == "desc" else key.asc(),
                User.display_name,
                User.email,
            ]
        page_stmt = page_stmt.order_by(*ordering).limit(clamped_limit).offset(clamped_offset)
        rows = list((await db.execute(page_stmt)).scalars().all())
        month = await month_usage_for_users(db, [user.id for user in rows])

        tenant_cfg = await _auth_shared.get_tenant_config(db)
        auth_sources = (
            tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
        )
        oidc_configured = tenant_cfg is not None and oidc_login_configured(
            tenant_cfg.oidc_issuer, tenant_cfg.oidc_client_id
        )
        eligible_ids = await _auth_shared.admin_ids_able_to_sign_in(
            db, auth_sources=auth_sources, oidc_configured=oidc_configured
        )
        last_admin_id = next(iter(eligible_ids)) if len(eligible_ids) == 1 else None

        # The profile name and the warning count, batched for
        # the whole page (see `profile_warnings_by_user`).
        names = await profile_names(db, [user.security_profile_id for user in rows])
        # Each row's effective access with its sources, batched for the page.
        effective = await _effective_access_out(db, rows) if include_effective_access else {}
        # The warning pill follows the profile in force, so a profile a group gives warns too.
        warnings = await profile_warnings_by_user(
            db,
            [
                (
                    user.id,
                    effective[user.id].security_profile.profile_id
                    if user.id in effective and effective[user.id].security_profile
                    else user.security_profile_id,
                )
                for user in rows
            ],
        )
        items = [
            _to_list_item(
                user,
                is_last_admin=user.id == last_admin_id,
                profile_name=names.get(user.security_profile_id),
                profile_warnings=len(warnings.get(user.id, [])),
                month=month.get(user.id),
                effective_access=effective.get(user.id),
            )
            for user in rows
        ]
        return UserListResponse(items=items, total=total)


async def get_user(user_id: UUID) -> UserAdminResponse:
    """Fetch a single user by id.

    Backs the admin Users page's pinned-row fetch after create:
    ``list_users`` sorts by ``display_name, email`` (never creation
    order), so a freshly created user can land anywhere in the paginated
    result — this lets the page show that exact row regardless of where
    pagination would otherwise put it, so the one-time setup link's
    InlineRevealBand always has a row to attach to.

    Raises ``NotFoundError`` if the user doesn't exist.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        response = await _to_response(db, user)
        response.effective_access = (await _effective_access_out(db, [user]))[user.id]
        return response


async def create_user(actor: Actor, body: UserCreateRequest) -> UserCreateResult:
    """Create a new local user and mint its one-time setup link.

    Raises ``ConflictError`` (409) if the email is already in use, or if
    ``tenant_config.auth_sources == 'oidc'`` (local sign-in is disabled).
    """
    normalized_email = body.email.strip().lower()

    async with session() as db:
        await _refuse_if_local_sign_in_disabled(db)

        existing = await _auth_shared.get_user_by_email(db, normalized_email)
        if existing is not None:
            raise ConflictError(f"A user with email {normalized_email!r} already exists.")

        user = await _auth_shared.create_local_user(
            db,
            email=normalized_email,
            display_name=body.display_name.strip(),
            role=UserRole(body.role),
            auth_source=AuthSource.LOCAL,
            active=True,
        )
        await db.flush()

        public_url = await get_public_url(db)
        setup_link = await auth_local.mint_setup_link(db, user, public_url=public_url)

        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user.id),
                "email": user.email,
                "role": user.role,
            },
            tables_written=["users", "user_setup_tokens"],
        )
        return UserCreateResult(
            id=user.id, user=await _to_response(db, user), setup_link=setup_link
        )


async def reset_credential(actor: Actor, user_id: UUID) -> SetupLinkResult:
    """Mint a fresh one-time setup link, clear the current password, and bump
    ``credential_version`` — every outstanding session for this user is
    revoked immediately (the old password stops working too, not just old
    sessions: the account is credential-less again until the new link is
    used, same as a freshly created account).

    Raises ``NotFoundError`` if the user doesn't exist. Raises
    ``ConflictError`` (409) if the account isn't a local account (nothing
    to reset), or if ``tenant_config.auth_sources == 'oidc'`` (local
    sign-in is disabled).
    """
    async with session() as db:
        await _refuse_if_local_sign_in_disabled(db)

        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if user.auth_source != AuthSource.LOCAL:
            raise ConflictError("Only local accounts have a credential to reset.")

        user.password_hash = None
        user.credential_version = user.credential_version + 1

        public_url = await get_public_url(db)
        setup_link = await auth_local.mint_setup_link(db, user, public_url=public_url)

        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_CREDENTIAL_RESET,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"user_id": str(user_id), "email": user.email},
            tables_written=["users", "user_setup_tokens"],
        )
        return SetupLinkResult(setup_link=setup_link)


async def deactivate_user(actor: Actor, user_id: UUID) -> UserAdminResponse:
    """Deactivate a user: blocks login and revokes every outstanding session.

    Raises ``NotFoundError`` if the user doesn't exist. Raises
    ``ConflictError`` (409) for the bootstrap admin, the caller's own
    account, or when deactivating this user would leave zero active admin
    users platform-wide.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        _refuse_if_protected(user, actor, verb="deactivate")

        if await _would_remove_last_active_admin(db, user, new_role=None):
            raise ConflictError(
                _ZERO_ACTIVE_ADMINS_MESSAGE_TEMPLATE.format(verb="deactivate this user")
            )

        user.active = False
        user.credential_version = user.credential_version + 1
        # A deactivated account gets no notification on any device.
        await push_notifications.delete_for_user(db, user_id)
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_DEACTIVATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"user_id": str(user_id), "email": user.email},
            tables_written=["users"],
        )
        response = await _to_response(db, user)
    # Whatever the account kept running for a service ends with it.
    await service_sessions.end_user_sessions(user_id)
    return response


async def reactivate_user(actor: Actor, user_id: UUID) -> UserAdminResponse:
    """Reactivate a previously deactivated user. Does not touch
    ``credential_version`` — reactivating doesn't need to revoke anything
    (deactivation already did), and the account remains credential-less
    exactly as it was when it was deactivated.

    Raises ``NotFoundError`` if the user doesn't exist.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
            raise ConflictError(_DEV_SEED_USER_REACTIVATE_MESSAGE)

        # An automation runs only while its owner is active, so the owner's schedules
        # did not fire while deactivated; slots missed meanwhile are skipped.
        await activate_user_skipping_missed_slots(db, user)
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_REACTIVATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"user_id": str(user_id), "email": user.email},
            tables_written=["users"],
        )
        return await _to_response(db, user)


async def change_role(
    actor: Actor, user_id: UUID, body: UserChangeRoleRequest
) -> UserAdminResponse:
    """Set a user's role to ``admin`` or ``user``.

    Raises ``NotFoundError`` if the user doesn't exist.
    Raises ``ConflictError`` (409):
      - for the dev-auth-bypass seed user, which is always an admin;
      - when the target is the bootstrap admin and the new role is
        ``user`` — the bootstrap admin must stay an admin, or the
        ``auth_sources=oidc`` lockout-recovery path silently stops working the next time someone
        needs it;
      - when the caller targets their OWN account with ``user``
        (self-demotion) — the same posture as delete/deactivate refusing
        the caller's own account;
      - when the change would leave zero active admin users able to sign
          in (``_would_remove_last_active_admin``,
        the same guard and wording as delete/deactivate) — the general
        case the two guards above are specific instances of;
        ``is_bootstrap_admin`` alone is not sufficient because an upgraded
        SSO deployment may have no bootstrap admin at all.
    """
    new_role = UserRole(body.role)
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if is_dev_seed_user(user):
            raise ConflictError(_DEV_SEED_USER_REROLE_MESSAGE)
        if user.is_bootstrap_admin and new_role != UserRole.ADMIN:
            raise ConflictError("Cannot change the bootstrap admin's role to a non-admin role.")
        if user.id == actor.id and new_role != UserRole.ADMIN:
            raise ConflictError("Cannot change your own role to a non-admin role.")

        if await _would_remove_last_active_admin(
            db,
            user,
            new_role=new_role,
        ):
            raise ConflictError(
                _ZERO_ACTIVE_ADMINS_MESSAGE_TEMPLATE.format(verb="change this user's role")
            )

        user.role = new_role
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_ROLE_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "role": new_role.value,
            },
            tables_written=["users"],
        )
        return await _to_response(db, user)


async def set_debug_enabled(
    actor: Actor, user_id: UUID, body: UserDebugRequest
) -> UserAdminResponse:
    """Grant or revoke a user's debug access (``users.debug_enabled``)
    — the only gate on the stream-only debug payloads (see
    ``backend.services.debug_gate``). Shared by ``PATCH /api/admin/users/
    {id}/debug`` and the ``set_user_debug`` tool.

    Any user may be granted it, the caller's OWN account included — it is
    not a protected action like a role change. Writes one
    ``user_debug_enabled_changed`` audit row (who, which user, old -> new);
    setting the value the user already has is a no-op and writes none (the
    ``set_user_security_profile`` precedent). Takes effect on the user's
    next turn: both WebSockets re-read the flag every turn.

    Raises ``NotFoundError`` if the user doesn't exist, ``ConflictError``
    (409) for the dev-bypass seed user while ``DEV_AUTH_BYPASS`` is off (it
    is hidden then). With the bypass on it is settable, but
    ``get_or_create_dev_admin`` turns it back on at the seed's next bypass
    sign-in.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
            raise ConflictError(_DEV_SEED_USER_HIDDEN_DEBUG_MESSAGE)

        previous = bool(user.debug_enabled)
        if previous == body.debug_enabled:
            return await _to_response(db, user)

        user.debug_enabled = body.debug_enabled
        user.updated_at = func.now()
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_DEBUG_ENABLED_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "previous_debug_enabled": previous,
                "debug_enabled": body.debug_enabled,
            },
            tables_written=["users"],
        )
        return await _to_response(db, user)


async def set_usage_boxes(
    actor: Actor, user_id: UUID, body: UserUsageVisibilityRequest
) -> UserAdminResponse:
    """Set what a user is shown of their own answers' usage (``users.usage_show_*``): the Model,
    Tokens and Cost boxes, any combination. A user holding the
    DEBUG grant sees all three whatever they say. Shared by
    ``PATCH /api/admin/users/{id}/usage-visibility`` and the ``set_user_usage_visibility``
    tool.

    Any user may be set, the caller's OWN account included. Writes one
    ``user_usage_visibility_changed`` audit row (who, which user, old -> new boxes);
    setting the boxes the user already has is a no-op and writes none. Takes effect on the
    user's next turn and next read (the chat re-reads it every turn, like the debug grant).

    Raises ``NotFoundError`` if the user doesn't exist, ``ConflictError``
    (409) for the dev-bypass seed user while ``DEV_AUTH_BYPASS`` is off (it
    is hidden then)."""
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
            raise ConflictError(_DEV_SEED_USER_HIDDEN_USAGE_MESSAGE)

        previous = _boxes_payload(
            user.usage_show_model, user.usage_show_tokens, user.usage_show_cost
        )
        value = _boxes_payload(body.model, body.tokens, body.cost)
        if previous == value:
            return await _to_response(db, user)

        user.usage_show_model = body.model
        user.usage_show_tokens = body.tokens
        user.usage_show_cost = body.cost
        user.updated_at = func.now()
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_USAGE_VISIBILITY_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "previous_usage": previous,
                "usage": value,
            },
            tables_written=["users"],
        )
        return await _to_response(db, user)


def _boxes_payload(model: bool, tokens: bool, cost: bool) -> dict[str, bool]:
    return {"model": bool(model), "tokens": bool(tokens), "cost": bool(cost)}


async def set_detail_level(
    actor: Actor, user_id: UUID, body: DetailLevelRequest
) -> UserAdminResponse:
    """Set (or clear, ``null``) a user's own answer detail level (``users.detail_level``):
    ``plain``, ``balanced`` or ``technical``. The user's own level wins over their groups'.
    Shared by ``PATCH /api/admin/users/{id}/detail-level``.

    Any user may be set, the caller's OWN account included. Writes one
    ``user_detail_level_changed`` audit row (who, which user, old -> new); the same value
    writes none. Takes effect on the user's next turn (the chat resolves it every turn, like
    the debug grant).

    Raises ``NotFoundError`` if the user doesn't exist, ``ConflictError`` (409) for the
    dev-bypass seed user while ``DEV_AUTH_BYPASS`` is off (it is hidden then),
    ``ValidationError`` (422) for a value that is not a level."""
    value = check_detail_level(body.detail_level)
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        if is_dev_seed_user(user) and not dev_auth_bypass_enabled():
            raise ConflictError(_DEV_SEED_USER_HIDDEN_DETAIL_LEVEL_MESSAGE)

        previous = user.detail_level
        if previous == value:
            return await _to_response(db, user)

        user.detail_level = value
        user.updated_at = func.now()
        await db.commit()
        await db.refresh(user)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_DETAIL_LEVEL_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": user.email,
                "previous_detail_level": previous,
                "detail_level": value,
            },
            tables_written=["users"],
        )
        return await _to_response(db, user)


async def delete_user(actor: Actor, user_id: UUID) -> None:
    """Delete a user outright — only when they own nothing that would be lost.

    Raises ``NotFoundError`` if the user doesn't exist. Raises
    ``ConflictError`` (409) for the bootstrap admin, the caller's own
    account, when deleting this user would leave zero active admin users
    platform-wide, or for a user with recorded
    activity elsewhere (see ``_has_blocking_activity``) — deactivate
    instead in that case. Private automation
    blueprints / conversations / sessions / pending OAuth consent /
    personal skills (``skills.owner_user_id``) are swept
    automatically via the existing ``ON DELETE CASCADE`` FKs. See the
    module docstring.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None:
            raise NotFoundError("User not found")
        _refuse_if_protected(user, actor, verb="delete")

        if await _would_remove_last_active_admin(db, user, new_role=None):
            raise ConflictError(
                _ZERO_ACTIVE_ADMINS_MESSAGE_TEMPLATE.format(verb="delete this user")
            )

        if await _has_blocking_activity(db, user_id):
            raise ConflictError(
                "This user has recorded activity (audit history, connected credentials, "
                "or admin actions) and cannot be deleted — deactivate instead."
            )

        # Collect this user's
        # attachment blob refs BEFORE the cascade below sweeps their
        # conversations (and, through them, their messages/attachments) —
        # the actual best-effort BlobStore.delete calls happen only AFTER
        # that cascade has committed, so a failed commit never leaves an
        # unreadable attachment. See `delete_attachment_blobs`'s own
        # docstring for the full ordering rationale.
        conv_ids = (
            (await db.execute(select(Conversation.id).where(Conversation.user_id == user_id)))
            .scalars()
            .all()
        )
        refs = await collect_attachment_blob_refs(db, conv_ids)

        email = user.email
        await db.delete(user)
        # The services that keep data of their own are told to forget this employee (the
        # durable jobs commit with the deletion, or not at all).
        await service_forget.enqueue_for_deleted_user(db, user_id)
        await db.commit()
        await asyncio.to_thread(delete_attachment_blobs, refs)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.USER_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"user_id": str(user_id), "email": email},
            tables_written=["users"],
        )
    await service_sessions.end_user_sessions(user_id)
