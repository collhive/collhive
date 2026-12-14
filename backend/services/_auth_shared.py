"""Private query/construction helpers for the AUTH domain.

Private to the auth boundary's own modules — ``backend/auth/session.py``,
``backend/auth/jwt.py``, ``backend/auth/dev.py``, ``backend/auth/oidc.py`` —
plus the session-owning services ``backend/services/auth_web.py``,
``backend/services/auth_native.py``, ``backend/services/me.py``,
``backend/services/auth_local.py``,
``backend/services/admin_users.py`` (the admin Users
CRUD surface reuses these same user/setup-token query helpers rather
than re-implementing them a second time), and
``backend/services/tenant_config.py`` (``set_auth_sources``
and ``update_tenant_config``
too reuse ``count_admins_able_to_sign_in``/``_admin_sign_in_condition`` for
their lockout guards, in the SAME transaction as the write, rather than a
second, separately committed query). Every
function here takes the CALLER's already-open ``db`` session and never opens
one of its own — this is the load-bearing difference from an ordinary
service (see ``docs/claude-roles/CLAUDE-CODER.md``'s "All database access goes through
backend/services/"): several auth call sites (``load_and_renew_session`` in
particular) must run more than one statement in a specific order inside ONE
transaction — see the ordering note on ``renew_session_and_load_user`` below.
Mirrors ``backend/services/_automations_shared.py``/``_automations_engine.py``'s
established shape (private, ``db``-taking, no session ownership) for a
different domain.

No business logic and no exception raising lives here — every function is a
thin, literal wrapper around one ``db`` operation (a lookup, an insert-and-add,
or the one genuinely atomic delete-returning). The 401/403/400/500 decisions
that used to sit next to these queries stay exactly where they were, in
``backend/auth/*.py`` and the session-owning services — this module only stops
those files from having to import ``sqlalchemy``/``backend.db.models``
themselves.

Do NOT add a function here that opens its own session (``async with
backend.services._session.session() as db: ...``) — that would be a DIFFERENT
connection from the one the caller (often ``get_current_user``, which
owns exactly one connection per request) is holding.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy import func as sa_func
from sqlalchemy import true as sa_true
from sqlalchemy import update as sa_update

from backend.db.constants import AuthSource, TenantAuthSources, UserRole
from backend.db.models.configuration import McpServer
from backend.db.models.credentials import OauthToken
from backend.db.models.identity import (
    NativeAuthCode,
    OidcPendingWeb,
    User,
    UserSetupToken,
    WebSession,
)
from backend.db.models.tenant import TenantConfig
from backend.schemas.tenant import oidc_login_configured
from backend.services._dev_seed import DEV_SSO_SUBJECT
from backend.services.effective_access import effective_admin_condition

if TYPE_CHECKING:
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession

# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def get_user(db: AsyncSession, user_id: UUID) -> User | None:
    return await db.get(User, user_id)


async def get_user_by_sso_subject(db: AsyncSession, subject: str) -> User | None:
    result = await db.execute(select(User).where(User.sso_subject == subject))
    return result.scalar_one_or_none()


async def get_user_by_email_excluding_subject(
    db: AsyncSession, email: str, exclude_subject: str
) -> User | None:
    """Used by the SSO-bootstrap email-collision guard: does *email* already
    belong to a DIFFERENT user than the one currently signing in?"""
    result = await db.execute(
        select(User).where(User.email == email, User.sso_subject != exclude_subject)
    )
    return result.scalar_one_or_none()


async def create_user(
    db: AsyncSession,
    *,
    email: str,
    display_name: str,
    sso_subject: str,
    role: UserRole,
    active: bool = True,
) -> User:
    """Construct + ``db.add`` a new ``User`` row. Does NOT flush/commit — the
    caller decides (some flush-only, some commit-and-refresh)."""
    user = User(
        email=email,
        display_name=display_name,
        sso_subject=sso_subject,
        role=role,
        active=active,
    )
    db.add(user)
    return user


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def create_local_user(
    db: AsyncSession,
    *,
    email: str,
    display_name: str,
    role: UserRole,
    auth_source: str,
    active: bool = True,
    is_bootstrap_admin: bool = False,
) -> User:
    """Construct + ``db.add`` a new LOCAL ``User`` row (``sso_subject`` NULL).

    Does NOT flush/commit — the caller decides. Distinct from ``create_user``
    above, which is the SSO-upsert constructor and always sets
    ``sso_subject`` — a local row has none.

    ``is_bootstrap_admin`` must be
    ``True`` for at most one row across the whole table — enforced by a
    partial unique index (migration 0097) — callers only ever pass
    ``True`` from ``backend.services.auth_local.mint_bootstrap_admin``,
    which has already confirmed no other row holds the flag.
    """
    user = User(
        email=email,
        display_name=display_name,
        role=role,
        auth_source=auth_source,
        active=active,
        is_bootstrap_admin=is_bootstrap_admin,
    )
    db.add(user)
    return user


async def get_bootstrap_admin(db: AsyncSession) -> User | None:
    """The one ``users`` row with ``is_bootstrap_admin = true``, if any.

    At most one can ever exist (partial unique index, migration 0097) —
    backs ``mint_bootstrap_admin``'s idempotence and the ``auth_sources =
    oidc`` local-login gate.
    """
    result = await db.execute(select(User).where(User.is_bootstrap_admin == True))  # noqa: E712
    return result.scalar_one_or_none()


async def count_active_local_admins(db: AsyncSession, *, require_password: bool = False) -> int:
    """Count active, local-auth-source users with ``role = 'admin'``.

    Backs the production boot guard (an install with ``auth_sources``
    including ``local`` must have at least one working local admin — the
    lockout-recovery invariant) and the bootstrap idempotence check, BOTH
    with the default ``require_password=False`` — an admin who hasn't
    finished their setup link yet still counts for those two purposes
    (unchanged semantics).

    ``require_password=True`` additionally requires ``password_hash IS NOT
    NULL``. Originally the exclusive
    implementation of ``set_auth_sources``'s ``local`` guard; that guard now
    calls ``count_admins_able_to_sign_in`` below instead — a superset check that also
    credits an unexpired, unused setup link as a way in. This function and
    its ``require_password`` parameter stay, unchanged, for the two callers
    that still want the plain default-``False`` reading (the production
    boot guard, the bootstrap idempotence check).
    """
    conditions = [
        User.auth_source == "local",
        User.active == True,  # noqa: E712
        effective_admin_condition(),
    ]
    if require_password:
        conditions.append(User.password_hash.isnot(None))
    result = await db.execute(select(sa_func.count()).select_from(User).where(*conditions))
    return int(result.scalar_one())


def _admin_sign_in_condition(auth_sources: TenantAuthSources, *, oidc_configured: bool):
    """Build the SQLAlchemy boolean expression for "this ``users`` row, if
    active and ``role = 'admin'``, can actually authenticate under
    ``auth_sources``".

    The ONE place this eligibility rule is spelled out — both
    ``count_admins_able_to_sign_in`` (the aggregate count) and
    ``admin_would_be_able_to_sign_in`` (the single-row, hypothetical-role
    check ``change_role`` needs) evaluate this SAME expression, so the two
    can never drift apart the way ``_would_remove_last_active_admin``'s old,
    auth-agnostic count did.

    Does NOT filter on ``User.active``/``User.role`` — callers add those
    themselves (the aggregate queries as columns; the single-row check takes
    ``active``/``role`` as plain Python values instead, since a pending
    ``change_role`` hasn't written the new ``role`` yet).

      local — ``auth_source == 'local'`` AND (``password_hash IS NOT NULL``
              OR an unexpired, unused setup link exists — a reset/setup
              link is itself a way in, not just a completed signup).
      oidc  — (``auth_source == 'oidc'`` AND ``oidc_configured``) OR
              (``is_bootstrap_admin`` AND ``password_hash IS NOT NULL``) —
              an SSO admin counts only while SSO can actually render/work;
              the bootstrap admin's local password path counts
              unconditionally (it doesn't depend on ``oidc_configured`` at
              all — that is the whole point of the recovery path).
      both  — the union (``local`` OR ``oidc``) of the two above.
    """
    has_unexpired_unused_setup_link = exists(
        select(UserSetupToken.id).where(
            UserSetupToken.user_id == User.id,
            UserSetupToken.used_at.is_(None),
            UserSetupToken.expires_at > datetime.now(UTC),
        )
    )
    local_ok = and_(
        User.auth_source == AuthSource.LOCAL,
        or_(User.password_hash.isnot(None), has_unexpired_unused_setup_link),
    )
    oidc_ok = or_(
        and_(User.auth_source == AuthSource.OIDC, oidc_configured),
        and_(User.is_bootstrap_admin == True, User.password_hash.isnot(None)),  # noqa: E712
    )
    if auth_sources == TenantAuthSources.LOCAL:
        return local_ok
    if auth_sources == TenantAuthSources.OIDC:
        return oidc_ok
    return or_(local_ok, oidc_ok)


def _eligible_admin_conditions(auth_sources: TenantAuthSources, *, oidc_configured: bool) -> list:
    """The two conditions EVERY "which admin users can actually sign
    in" query must AND in, beyond its own ``active``/``role``
    filtering — extracted after
    ``admin_ids_able_to_sign_in`` arrived from master carrying its
    own copy of ``_admin_sign_in_condition`` with NO dev-seed exclusion,
    while its two siblings (``count_admins_able_to_sign_in``,
    ``admin_would_be_able_to_sign_in``) already had one — a real,
    invisible-to-review drift: neither side's diff touched the other's
    code, so no conflict marker could have caught it, and it silently
    padded ``admin_ids_able_to_sign_in``'s returned SET without moving
    ``count_admins_able_to_sign_in``'s COUNT, breaking `list_users`'s
    `is_last_admin` flag (see ``UserListItem``'s docstring) whenever the
    dev-bypass seed user was active and OIDC was configured.

    Returns ``[sign_in_condition, dev_seed_exclusion]`` — a list, not one
    ANDed expression, so a caller building an aggregate query can splice
    it into a longer ``.where(*conditions)`` list alongside its own
    ``User.active``/``User.role`` terms (``count_admins_able_to_sign_in``,
    ``admin_ids_able_to_sign_in``), while a single-row caller that takes
    ``active``/``role`` as plain Python values instead
    (``admin_would_be_able_to_sign_in``) ANDs the two together itself.
    Having ONE function return BOTH terms together is what makes it
    impossible to add the sign-in rule somewhere new without also
    getting the dev-seed exclusion — the exact drift this fixes.

    The exclusion itself uses ``is_distinct_from`` (not ``!=``) because
    plain ``!=`` against a NULL ``sso_subject`` (every local-account row)
    evaluates to SQL NULL/unknown and would silently drop every local
    admin from the result instead of only the one dev-seed row.
    """
    return [
        _admin_sign_in_condition(auth_sources, oidc_configured=oidc_configured),
        User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT),
    ]


async def count_admins_able_to_sign_in(
    db: AsyncSession,
    *,
    auth_sources: TenantAuthSources,
    oidc_configured: bool,
    exclude_user_id: UUID | None = None,
    hypothetical: dict | None = None,
) -> int:
    """Count active admin users (the role, or a ``members_are_admins`` group) who can ACTUALLY
    authenticate under ``auth_sources`` — see ``_admin_sign_in_condition`` above for the
    per-user eligibility rule this aggregates.

    Replaces the predicate ``backend.services.admin_users.
    _would_remove_last_active_admin`` used to run itself (every active
    admin-role user, platform-wide, regardless of ``auth_source`` or
    whether they could actually sign in) — that old predicate is exactly
    what let ``deactivate_user``/``change_role`` report "an admin still
    exists" on a workspace where the only remaining admin-role user was an
    SSO account nobody could use because ``auth_sources='local'`` (or vice
    versa), a total lockout once the SSO/local
    gates actually refuse sign-in rather than merely hide the button.

    ``exclude_user_id``, when given, excludes that one user from the count
    entirely — used by ``deactivate_user``/``delete_user``/``change_role``
    to count every OTHER admin before conditionally re-adding the target
    back in via ``admin_would_be_able_to_sign_in`` below (the target's own
    post-change state isn't yet reflected in ``role``/``active`` at read
    time, so it can't be folded into this single aggregate query).

    **Always excludes the dev-bypass seed user, unconditionally** — NOT gated on ``exclude_user_id``
    or on whether ``DEV_AUTH_BYPASS`` is currently on. That user's
    ``auth_source`` defaults to ``oidc`` (never overridden by the seed),
    so on a tenant with real OIDC configured it would otherwise satisfy
    ``oidc_ok`` above and get counted as a genuine way in — a phantom
    admin nobody can actually sign in as (its ``sso_subject`` is the
    literal string ``dev:bypass``, never a real IdP's ``sub`` claim). Uses
    ``is_distinct_from`` (not ``!=``) specifically because plain ``!=``
    against a NULL ``sso_subject`` (every local-account row) evaluates to
    SQL NULL/unknown and would silently drop every local admin from the
    count instead of only the one dev-seed row.
    """
    conditions = [
        User.active == True,  # noqa: E712
        effective_admin_condition(**(hypothetical or {})),
        *_eligible_admin_conditions(auth_sources, oidc_configured=oidc_configured),
    ]
    if exclude_user_id is not None:
        conditions.append(User.id != exclude_user_id)
    result = await db.execute(select(sa_func.count()).select_from(User).where(*conditions))
    return int(result.scalar_one())


async def admin_ids_able_to_sign_in(
    db: AsyncSession, *, auth_sources: TenantAuthSources, oidc_configured: bool
) -> set[UUID]:
    """The full set of active ``role = 'admin'`` user ids who can ACTUALLY
    authenticate under ``auth_sources`` — the same eligibility rule
    ``count_admins_able_to_sign_in`` aggregates (via the shared
    ``_eligible_admin_conditions`` — see that function's own docstring),
    returned as ids rather than a count.

    Exists so a caller that needs to know WHICH users qualify — not just
    how many — can answer that for a whole PAGE of users with ONE query,
    rather than one per candidate row (an N+1 pattern). The one caller
    today is ``backend.services.admin_users.list_users``, which computes
    each row's ``is_last_admin`` (``backend.schemas.users.UserListItem``)
    from this set once per call: the set has exactly one member iff the
    platform currently has exactly one admin able to sign in, and that
    member is the one row the admin Users page must disable Delete/
    Deactivate/"Change role away from admin" for for. Deliberately NOT
    filtered by the caller's own page/offset — the invariant is
    platform-wide, so a user on a LATER page can be the reason a user on
    THIS page is safe to remove, and vice versa.

    **Excludes the dev-bypass seed user unconditionally, same as its two
    siblings** (this function arrived from
    master without that exclusion, the one member of the
    ``_admin_sign_in_condition`` family that drifted; see
    ``_eligible_admin_conditions``'s own docstring for the full story and
    why a shared helper, not three independent copies, is what closes it
    for good).
    """
    result = await db.execute(
        select(User.id).where(
            User.active == True,  # noqa: E712
            effective_admin_condition(),
            *_eligible_admin_conditions(auth_sources, oidc_configured=oidc_configured),
        )
    )
    return set(result.scalars().all())


async def count_recovery_admins(db: AsyncSession) -> int:
    """Count active bootstrap admins with a password set — a named wrapper over
    ``count_admins_able_to_sign_in(db, auth_sources=TenantAuthSources.OIDC,
    oidc_configured=False)`` so the caller's intent reads directly instead
    of through the ``oidc_configured=False`` idiom.

    Forcing ``oidc_configured=False`` is what isolates
    ``_admin_sign_in_condition``'s ``oidc`` branch down to ONLY its
    bootstrap-admin-with-password OR-term, never its SSO-admin-if-
    configured one — the recovery path this counts must hold up
    independent of whether SSO itself currently works (that is the whole
    point of a recovery path: it survives the thing it is recovering
    from). ``backend.services.tenant_config.set_auth_sources``'s ``oidc``
    guard is the one caller — see that guard's own docstring for why an
    already-active SSO admin must never be treated as a substitute for
    the bootstrap admin there.
    """
    return await count_admins_able_to_sign_in(
        db, auth_sources=TenantAuthSources.OIDC, oidc_configured=False
    )


async def would_leave_no_admin_after_group_change(
    db: AsyncSession,
    *,
    remove_member: tuple[UUID, UUID] | None = None,
    remove_members: Sequence[tuple[UUID, UUID]] | None = None,
    unmark_group: UUID | None = None,
    delete_group: UUID | None = None,
    lock: bool = True,
) -> bool:
    """Whether the pending group change would CAUSE zero active admins able to sign in
    - the group-side twin of
    ``admin_users._would_remove_last_active_admin``, with the same pure ``>=1 -> 0``
    transition rule: a platform already at zero is not this change's doing, so it is allowed.

    Pass exactly one of ``remove_member=(group_id, user_id)`` (a user leaves a group),
    ``unmark_group=group_id`` (a group stops being "members are admins") or
    ``delete_group=group_id`` (its memberships go with it, so for admin purposes the same as
    unmarking), or ``remove_members=[(group_id, user_id), ...]`` (several leave at once,
    judged together). Evaluated as the admin-able-to-sign-in count under the hypothetical change
    (``effective_admin_condition``'s ``ignore_*``), nothing is written. A group change never
    touches the direct ``role``, so the bootstrap admin is never affected.

    ``lock=False`` skips the lock for a read-only preview (the delete preview); every write
    path keeps the default.

    Takes the tenant-config lock first, like ``_would_remove_last_active_admin``, so this
    check-then-write serialises against it and ``set_auth_sources``.
    """
    given = [
        x for x in (remove_member, remove_members, unmark_group, delete_group) if x is not None
    ]
    if len(given) != 1:
        raise ValueError(
            "pass exactly one of remove_member, remove_members, unmark_group, delete_group"
        )
    if remove_member is not None:
        hypothetical = {"ignore_membership": remove_member}
    elif remove_members is not None:
        hypothetical = {"ignore_memberships": list(remove_members)}
    else:
        hypothetical = {"ignore_admin_group": unmark_group or delete_group}
    if lock:
        await lock_tenant_config_row(db)
    tenant_cfg = await get_tenant_config(db)
    auth_sources = tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
    oidc_configured = tenant_cfg is not None and oidc_login_configured(
        tenant_cfg.oidc_issuer, tenant_cfg.oidc_client_id
    )
    before = await count_admins_able_to_sign_in(
        db, auth_sources=auth_sources, oidc_configured=oidc_configured
    )
    if before == 0:
        return False
    after = await count_admins_able_to_sign_in(
        db,
        auth_sources=auth_sources,
        oidc_configured=oidc_configured,
        hypothetical=hypothetical,
    )
    return after == 0


async def admin_would_be_able_to_sign_in(
    db: AsyncSession,
    user_id: UUID,
    *,
    auth_sources: TenantAuthSources,
    oidc_configured: bool,
    role: str,
    active: bool,
) -> bool:
    """Whether ONE user — evaluated against a caller-supplied
    ``role`` and ``active`` — would satisfy
    ``_admin_sign_in_condition``.

    Used by ``backend.services.admin_users._would_remove_last_active_admin``
    twice, for two different questions, both passing the SAME user's row
    but different ``role``/``active`` values:
      1. **Currently counts?** — pass the user's CURRENT ``role``/CURRENT
         ``active``, before any pending change, to
         answer "is this user part of why the platform's count is
         nonzero right now" — the check that stops the guard from firing
         when the platform was ALREADY at zero before this action (an
         unrelated action cannot be blamed for a pre-existing lockout).
      2. **Would still count after?** — pass the HYPOTHETICAL post-change
         ``role``/``active`` (only ``change_role`` can leave the
         target active, so it's the only caller that ever reaches this
         second call) to answer "does the pending change preserve this
         user's own eligibility".
    Either way, ``auth_source``/``password_hash``/``is_bootstrap_admin``
    are read straight off the CURRENT row — none of the three writers
    (``deactivate_user``/``delete_user``/``change_role``) ever touch them.

    **Excludes the dev-bypass seed user unconditionally, same as its
    aggregate twin** — ``count_admins_able_to_
    sign_in`` already forces this user out of the count; before this fix
    THIS function did not, so the two could disagree about the SAME user:
    the aggregate would report the platform already at zero admins able
    to sign in while this single-row check said the seed user WAS one —
    defeating ``_would_remove_last_active_admin``'s "the platform was
    already at zero, this action cannot be the cause" escape hatch for that user specifically, and
    refusing an
    unrelated action instead. AND'd into the selected boolean itself,
    not the WHERE clause — the WHERE must keep matching exactly the one
    row for ``user_id`` (``scalar_one()`` below expects exactly one row;
    excluding the row via WHERE would make a dev-seed user's call raise
    ``NoResultFound`` instead of returning ``False``).
    """
    if not active:
        return False
    # ``role`` is the caller's (possibly hypothetical) DIRECT role; a user whose direct role
    # is not admin still counts when a members_are_admins group makes them one.
    admin = sa_true() if role == UserRole.ADMIN else effective_admin_condition(include_role=False)
    condition = and_(
        admin, *_eligible_admin_conditions(auth_sources, oidc_configured=oidc_configured)
    )
    result = await db.execute(select(condition).where(User.id == user_id))
    return bool(result.scalar_one())


# ---------------------------------------------------------------------------
# Web sessions (``web_sessions`` — cookie AND bearer transport)
# ---------------------------------------------------------------------------


async def get_web_session(db: AsyncSession, session_id: UUID) -> WebSession | None:
    return await db.get(WebSession, session_id)


async def create_web_session(
    db: AsyncSession,
    *,
    id: UUID,
    user_id: UUID,
    csrf_token: UUID,
    created_at: datetime,
    last_active_at: datetime,
    absolute_expires_at: datetime,
    transport: str | None = None,
    platform: str | None = None,
    credential_version: int | None = None,
) -> WebSession:
    """Construct + ``db.add`` a new ``WebSession`` row. Does NOT commit.

    ``transport``/``platform``/``credential_version`` are omitted from the
    constructor call (not passed as ``None``) when not given, so the
    column's ``server_default`` applies exactly as it did before this
    row-construction moved here — the cookie-session call site never set
    them explicitly either. A caller minting a session for a LOCAL user
    must pass ``credential_version=user.credential_version``
    explicitly — see ``backend/auth/session.py::load_and_renew_session``'s
    staleness check, which this snapshot feeds.
    """
    kwargs: dict[str, object] = dict(
        id=id,
        user_id=user_id,
        csrf_token=csrf_token,
        created_at=created_at,
        last_active_at=last_active_at,
        absolute_expires_at=absolute_expires_at,
    )
    if transport is not None:
        kwargs["transport"] = transport
    if platform is not None:
        kwargs["platform"] = platform
    if credential_version is not None:
        kwargs["credential_version"] = credential_version
    web_session = WebSession(**kwargs)
    db.add(web_session)
    return web_session


async def renew_session_and_load_user(
    db: AsyncSession, web_session: WebSession, now: datetime
) -> User | None:
    """Slide ``last_active_at``, load the owning user, THEN commit.

    Ordering is load-bearing: the ``db.get(User...)`` MUST
    happen before ``db.commit()`` so the commit is this function's LAST
    database operation — see ``backend/auth/session.py::load_and_renew_session``
    for the full connection-pool-hazard writeup this ordering fixes.
    ``expire_on_commit=False`` on every session in this app keeps the returned
    row's attributes readable after the commit.
    """
    web_session.last_active_at = now
    user = await db.get(User, web_session.user_id)
    await db.commit()
    return user


async def delete_web_session(db: AsyncSession, web_session: WebSession) -> None:
    await db.delete(web_session)
    await db.commit()


async def delete_web_session_by_id(db: AsyncSession, session_id: UUID) -> bool:
    """Best-effort delete by id — used at logout. Returns True iff a row existed."""
    web_session = await db.get(WebSession, session_id)
    if web_session is None:
        return False
    await db.delete(web_session)
    await db.commit()
    return True


# ---------------------------------------------------------------------------
# OIDC PKCE pending state (``oidc_pending_web``)
# ---------------------------------------------------------------------------


async def get_oidc_pending(db: AsyncSession, state: UUID) -> OidcPendingWeb | None:
    return await db.get(OidcPendingWeb, state)


async def create_oidc_pending(
    db: AsyncSession,
    *,
    state: UUID,
    code_verifier: str,
    expires_at: datetime,
    return_url: str | None = None,
    platform: str | None = None,
) -> OidcPendingWeb:
    """Construct + ``db.add`` a new ``OidcPendingWeb`` row. Does NOT commit."""
    pending = OidcPendingWeb(
        state=state,
        code_verifier=code_verifier,
        expires_at=expires_at,
        return_url=return_url,
        platform=platform,
    )
    db.add(pending)
    return pending


async def delete_oidc_pending(db: AsyncSession, state: UUID) -> None:
    """Unconditional delete-by-id — no prior read needed by the caller."""
    await db.execute(delete(OidcPendingWeb).where(OidcPendingWeb.state == state))


# ---------------------------------------------------------------------------
# Native auth codes (``native_auth_codes``)
# ---------------------------------------------------------------------------


async def create_native_auth_code(
    db: AsyncSession, *, user_id: UUID, platform: str | None, expires_at: datetime
) -> NativeAuthCode:
    """Construct + ``db.add`` a new ``NativeAuthCode`` row. Does NOT commit."""
    auth_code = NativeAuthCode(user_id=user_id, platform=platform, expires_at=expires_at)
    db.add(auth_code)
    return auth_code


async def consume_native_auth_code(db: AsyncSession, code: UUID) -> Row | None:
    """Atomically consume (delete-returning) a single-use native auth code.

    ONE statement — this is the security property pinned by a sharp
    edge: a caller presenting the same code twice can never see it consumed
    twice, because there is no read-then-write window between "does this code
    exist" and "delete it". Does NOT commit — the caller decides when (it may
    need to reject and commit-the-deletion-anyway on an expired/inactive-user
    code, or proceed to mint a session first).
    """
    result = await db.execute(
        delete(NativeAuthCode)
        .where(NativeAuthCode.code == code)
        .returning(NativeAuthCode.user_id, NativeAuthCode.platform, NativeAuthCode.expires_at)
    )
    return result.one_or_none()


# ---------------------------------------------------------------------------
# Tenant config (OIDC settings)
# ---------------------------------------------------------------------------


async def get_tenant_config(db: AsyncSession) -> TenantConfig | None:
    result = await db.execute(select(TenantConfig).limit(1))
    return result.scalar_one_or_none()


async def sso_login_allowed(db: AsyncSession) -> bool:
    """False when ``tenant_config.auth_sources`` is ``local`` (no row counts as ``local``).

    The one read behind ``auth_local.check_sso_login_allowed`` (the OIDC entry
    points) and the IdP-JWT bearer resolver (``backend.auth.jwt.resolve_idp_user``,
    HTTP and both WebSockets), so the rule cannot drift between them.
    """
    tenant_cfg = await get_tenant_config(db)
    auth_sources = tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
    return auth_sources != TenantAuthSources.LOCAL


async def lock_tenant_config_row(db: AsyncSession) -> None:
    """Acquire a ``FOR UPDATE`` lock on the singleton ``tenant_config`` row
    without reading its columns.

    Used purely as a serialization point, not to read anything:
    ``backend.services.tenant_config.set_auth_sources``'s own ``local``
    guard and ``backend.services.admin_users._would_remove_last_active_admin``
    (called from ``deactivate_user``/``delete_user``/``change_role``) both
    take this lock before counting active admins, so a
    ``set_auth_sources('local')`` and a concurrent ``deactivate_user`` on
    the platform's last local admin can no longer interleave — whichever
    transaction acquires the lock first runs its count-then-write
    atomically with respect to the other, which now blocks until the first
    commits or rolls back. This closes the TOCTOU window
    between the guard's count and
    its write — "same transaction" alone did NOT close it, since neither writer took a lock
    on anything the other one read.

    ``_would_remove_last_active_admin`` never writes ``tenant_config``
    itself — this lock is a deliberate, advisory-by-convention use of a
    row neither caller's own domain would otherwise touch, chosen because
    it is the one row every "does an admin still have a way in" check in
    the codebase can agree to serialize on.
    """
    await db.execute(select(TenantConfig.id).with_for_update())


async def bump_credential_version_for_active_local_non_bootstrap_users(db: AsyncSession) -> int:
    """Bump ``credential_version`` for every active, non-bootstrap local
    user — ends their live sessions
    immediately, the same mechanism ``admin_users.py``'s
    ``deactivate_user``/``reset_credential`` already use per-user
    (``load_and_renew_session`` rejects a session whose
    ``credential_version`` snapshot goes stale).

    Used by ``backend.services.tenant_config.set_auth_sources`` when
    switching TO ``oidc``: an admin flipping to SSO-only reasonably
    expects existing local sessions to end, not silently keep working.
    Excludes the bootstrap admin deliberately — they are the one account
    still allowed to sign in locally under ``oidc`` (the lockout-recovery
    exception), so revoking their session on this same action would be
    self-defeating.

    Returns the number of rows updated (for tests/logging).
    """
    result = await db.execute(
        sa_update(User)
        .where(
            User.auth_source == "local",
            User.active == True,  # noqa: E712
            User.is_bootstrap_admin == False,  # noqa: E712
        )
        .values(credential_version=User.credential_version + 1)
    )
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# OAuth tokens (``/api/me/tokens``)
# ---------------------------------------------------------------------------


async def list_oauth_tokens_for_user(db: AsyncSession, user_id: UUID) -> list[Row]:
    """Explicit column selection — deliberately excludes access_token/refresh_token.

    ``auth_type``/``credential_scheme`` let
    the caller tell a real OAuth token apart from a per-user static
    credential stored in this same row shape, and — for the latter — which
    CredentialForm shape (bearer/header vs basic) a "replace" action needs.
    """
    result = await db.execute(
        select(
            OauthToken.mcp_server_id,
            OauthToken.scopes,
            OauthToken.expires_at,
            OauthToken.last_refreshed_at,
            McpServer.display_name,
            McpServer.auth_type,
            McpServer.credential_scheme,
        )
        .join(McpServer, McpServer.id == OauthToken.mcp_server_id)
        .where(OauthToken.user_id == user_id)
        .order_by(McpServer.display_name)
    )
    return list(result.all())


async def get_oauth_token(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID
) -> OauthToken | None:
    result = await db.execute(
        select(OauthToken).where(
            OauthToken.user_id == user_id,
            OauthToken.mcp_server_id == mcp_server_id,
        )
    )
    return result.scalar_one_or_none()


async def delete_oauth_token(db: AsyncSession, user_id: UUID, mcp_server_id: UUID) -> None:
    await db.execute(
        delete(OauthToken).where(
            OauthToken.user_id == user_id,
            OauthToken.mcp_server_id == mcp_server_id,
        )
    )


# ---------------------------------------------------------------------------
# Per-user static credentials (``PUT /api/me/tokens/{id}``)
# ---------------------------------------------------------------------------
#
# A per-user static credential is stored in this SAME oauth_tokens row shape
# (access_token = the credential, refresh_token/expires_at always NULL) —
# see backend.services.mcp_credentials's module docstring for why: it lets
# injection, encryption, and key rotation reuse OAuth's existing machinery
# with no second credential table.


async def get_mcp_server_for_credential(db: AsyncSession, mcp_server_id: UUID) -> McpServer | None:
    return await db.get(McpServer, mcp_server_id)


async def upsert_static_credential(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
    encrypted_credential: bytes,
) -> None:
    """Insert or replace *user_id*'s stored credential for *mcp_server_id*.

    ``encrypted_credential`` is already pgcrypto-encrypted (the caller, a
    session-owning service, produces it via
    ``backend.services.credential_crypto.encrypt_value`` before calling
    this) — this function does no encryption of its own, only the
    insert-or-replace. Always clears ``refresh_token``/``expires_at``/
    ``scopes`` — a static credential has none of those, and a row that
    previously held a REAL OAuth token for this exact (user, server) pair
    (e.g. the server was reconfigured from ``oauth`` to
    ``static_api_key``/``per_user``) must not keep stale refresh/expiry
    state around.
    """
    existing = await get_oauth_token(db, user_id, mcp_server_id)
    if existing is not None:
        existing.access_token = encrypted_credential
        existing.refresh_token = None
        existing.expires_at = None
        existing.scopes = []
        existing.last_refreshed_at = None
    else:
        db.add(
            OauthToken(
                user_id=user_id,
                mcp_server_id=mcp_server_id,
                access_token=encrypted_credential,
                refresh_token=None,
                expires_at=None,
                scopes=[],
            )
        )


# ---------------------------------------------------------------------------
# Local accounts (``users.password_hash``/``credential_version``,
# ``user_setup_tokens``)
# ---------------------------------------------------------------------------


async def invalidate_unused_setup_tokens_for_user(db: AsyncSession, user_id: UUID) -> None:
    """Mark every still-unused setup token for *user_id* as used (now).

    Called before minting a fresh one so at most one token per user is ever
    usable at a time (bootstrap CLI re-run idempotence) — never deletes a
    row, per ``UserSetupToken``'s single-use/no-delete posture.
    """
    from datetime import UTC, datetime

    await db.execute(
        sa_update(UserSetupToken)
        .where(UserSetupToken.user_id == user_id, UserSetupToken.used_at.is_(None))
        .values(used_at=datetime.now(UTC))
    )


async def create_setup_token(
    db: AsyncSession, *, user_id: UUID, token_hash: str, expires_at: datetime
) -> UserSetupToken:
    """Construct + ``db.add`` a new ``UserSetupToken`` row. Does NOT commit."""
    setup_token = UserSetupToken(user_id=user_id, token_hash=token_hash, expires_at=expires_at)
    db.add(setup_token)
    return setup_token


async def get_setup_token_by_hash(db: AsyncSession, token_hash: str) -> UserSetupToken | None:
    """Read-only lookup — used by tests to inspect state, never by the login/setup path
    itself (which must use the atomic ``consume_setup_token`` below to avoid a
    read-then-write race on the single-use guarantee)."""
    result = await db.execute(select(UserSetupToken).where(UserSetupToken.token_hash == token_hash))
    return result.scalar_one_or_none()


async def consume_setup_token(db: AsyncSession, token_hash: str, now: datetime) -> Row | None:
    """Atomically consume (update-returning) a single-use setup token.

    ONE statement, guarded by ``used_at IS NULL`` in the WHERE clause — the
    same single-use property ``consume_native_auth_code`` documents above:
    two concurrent callers presenting the same token can never both
    succeed, because there is no read-then-write window. Returns
    ``(user_id, expires_at)`` on success, or ``None`` when the token does
    not exist OR was already used. Does NOT commit — the caller decides
    (it still needs to reject-but-commit-the-consumption on an expired
    token, or proceed to hash+store the new password first).
    """
    result = await db.execute(
        sa_update(UserSetupToken)
        .where(UserSetupToken.token_hash == token_hash, UserSetupToken.used_at.is_(None))
        .values(used_at=now)
        .returning(UserSetupToken.user_id, UserSetupToken.expires_at)
    )
    return result.one_or_none()


async def set_password_and_bump_credential_version(
    db: AsyncSession, user: User, password_hash: str
) -> None:
    """Set a user's password hash and bump ``credential_version`` by 1.

    The bump is what makes every outstanding session for this user stale on
    its next request (see ``backend/auth/session.py::
    load_and_renew_session``) — a password change (setup or self-service)
    revokes EVERY session, INCLUDING the one making this exact request (the
    caller's own bearer/cookie session is not special-cased or renewed
    around this call) — the caller must re-authenticate to get a fresh
    session just like anyone else. (``test_session_rejected_after_password_change`` pins this.)
    """
    user.password_hash = password_hash
    user.credential_version = user.credential_version + 1
