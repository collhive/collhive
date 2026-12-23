"""Service layer for local (email + password) accounts.

Backs ``backend/api/auth_local.py`` (login / setup / change-password) and
``backend/db/seed.py::seed_bootstrap_admin`` / ``backend/cli.py`` (the
bootstrap-admin mint, shared by both callers so first-boot seeding and the
manual CLI stay byte-identical).

Local login reuses the EXACT SAME ``web_sessions`` mechanism the SSO flows
use — ``backend/services/auth_web.py``'s cookie-transport rows for the
employee web app, ``backend/services/auth_native.py``'s bearer-transport
rows for the admin portal / Electron / mobile — never a second session
type. The caller chooses which shape via ``transport`` ("cookie" |
"bearer"); this module does not decide that on its own.

Security notes (see each function's
own docstring for the specifics):
  - Every failure path that could otherwise reveal "this email exists" vs
    "this email doesn't" — unknown email, no password set yet, inactive
    account, wrong password, or blocked by ``auth_sources`` — collapses to
    the SAME generic 401 ("Invalid email or password"), AND spends
    comparable Argon2 time on every path (``backend.auth.password``'s dummy
    hash) so the response time itself isn't a second oracle.
  - Rate limiting (in-process; see ``backend/auth/rate_limit.py``) only
    counts FAILED attempts, and a successful login clears the per-email
    bucket.
  - Nothing here ever logs a raw password, setup token, or password hash —
    every log line names only ``user.email``/ids, mirroring the SSO login
    logging.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from backend.auth.password import (
    hash_password_async,
    verify_dummy_password_async,
    verify_password_async,
)
from backend.auth.rate_limit import is_blocked, record_failure, record_success
from backend.auth.session import build_bearer_token
from backend.constants import (
    BEARER_SESSION_ABSOLUTE_DAYS,
    BEARER_SESSION_SLIDING_DAYS,
    DEFAULT_SETUP_TOKEN_TTL_HOURS,
    ENV_BOOTSTRAP_ADMIN_EMAIL,
    ENV_ENVIRONMENT,
    ENV_SETUP_TOKEN_TTL_HOURS,
    LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS,
    LOGIN_RATE_LIMIT_PER_EMAIL_WINDOW_SECONDS,
    LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS,
    LOGIN_RATE_LIMIT_PER_IP_WINDOW_SECONDS,
    SETUP_TOKEN_BYTES,
    env_int,
    env_str,
)
from backend.db.constants import AuthSource, SessionTransport, TenantAuthSources, UserRole
from backend.services import _auth_shared
from backend.services._automations_engine import activate_user_skipping_missed_slots
from backend.services._session import session
from backend.services.errors import ConflictError, InternalStateError, ValidationError

logger = logging.getLogger(__name__)

_SESSION_ABSOLUTE_TTL = timedelta(hours=24)  # matches auth_web's cookie-session absolute TTL

_LOGIN_RATE_LIMIT_EMAIL_BUCKET = "local-login-email"
_LOGIN_RATE_LIMIT_IP_BUCKET = "local-login-ip"

_GENERIC_LOGIN_FAILURE = "Invalid email or password"
_GENERIC_SETUP_FAILURE = "Invalid or expired setup link"


@dataclass(frozen=True)
class LocalLoginResult:
    """What ``local_login`` hands back — exactly one of the two transports."""

    email: str
    transport: str
    session_id: UUID | None = None
    csrf_token: UUID | None = None
    token: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class BootstrapResult:
    email: str
    setup_link: str
    setup_token: str
    created: bool  # False when this was an idempotent re-run of an existing bootstrap admin
    # What the caller asked for — may differ from `email`; see mint_bootstrap_admin.
    requested_email: str


def _setup_token_ttl() -> timedelta:
    hours = env_int(ENV_SETUP_TOKEN_TTL_HOURS, DEFAULT_SETUP_TOKEN_TTL_HOURS)
    return timedelta(hours=hours)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()


async def mint_setup_link(db, user, *, public_url: str) -> str:  # noqa: ANN001
    """Invalidate any still-unused setup token for *user* and mint a fresh one.

    Extracted from ``mint_bootstrap_admin`` so every caller
    that produces a one-time setup link — the first-boot/CLI bootstrap mint
    AND the admin Users service's create/reset-credential operations
    (``backend.services.admin_users``) — uses the IDENTICAL token shape,
    TTL, and link format. Takes the CALLER's already-open session (mirrors
    ``backend/services/_auth_shared.py``'s convention) and does NOT commit —
    the caller decides, since it's typically composed with other writes
    (creating the user row, writing the audit row) in the same transaction.

    The returned link is root-anchored at *public_url* (the employee web
    app's origin) — see ``mint_bootstrap_admin``'s docstring for why ``/setup/{token}``, never an
    ``/admin/...`` path.
    """
    await _auth_shared.invalidate_unused_setup_tokens_for_user(db, user.id)
    raw_token = secrets.token_urlsafe(SETUP_TOKEN_BYTES)
    await _auth_shared.create_setup_token(
        db,
        user_id=user.id,
        token_hash=_hash_token(raw_token),
        expires_at=datetime.now(UTC) + _setup_token_ttl(),
    )
    return f"{public_url.rstrip('/')}/setup/{raw_token}"


async def local_login(
    *,
    email: str,
    password: str,
    transport: str,
    platform: str | None,
    client_ip: str,
) -> LocalLoginResult:
    """Authenticate an email/password pair and mint a session.

    ``transport`` must be ``"cookie"`` (employee web app) or ``"bearer"``
    (admin portal / Electron / mobile) — the router validates this before
    calling in, so an invalid value here is a programming error, not a 4xx.

    Every rejection reason — unknown email, wrong auth_source, no password
    set yet, inactive account, ``auth_sources`` blocking this user, or a
    genuinely wrong password — raises the SAME ``ValidationError`` (401,
    the same generic message), and Argon2 verification always runs (against
    a real hash when one exists, against a fixed dummy hash otherwise) so
    the response time doesn't distinguish them either (previously inactive accounts got a distinct
    403, an
    ``auth_sources``-blocked user got a distinct 403, and an unknown email
    returned ~5.6x faster than a known one).

    Raises ``ValidationError`` with a status-code hint:
      401 — every credential/account/auth_sources failure above, collapsed.
      429 — rate limited (per email or per IP; only failed attempts count
            toward either bucket, and a success clears the email bucket).
    """
    normalized_email = email.strip().lower()

    if is_blocked(
        _LOGIN_RATE_LIMIT_IP_BUCKET,
        client_ip,
        max_attempts=LOGIN_RATE_LIMIT_PER_IP_MAX_ATTEMPTS,
        window_seconds=LOGIN_RATE_LIMIT_PER_IP_WINDOW_SECONDS,
    ):
        raise ValidationError(
            "Too many login attempts from this network. Try again later.", status_code=429
        )
    if is_blocked(
        _LOGIN_RATE_LIMIT_EMAIL_BUCKET,
        normalized_email,
        max_attempts=LOGIN_RATE_LIMIT_PER_EMAIL_MAX_ATTEMPTS,
        window_seconds=LOGIN_RATE_LIMIT_PER_EMAIL_WINDOW_SECONDS,
    ):
        raise ValidationError(
            "Too many login attempts for this account. Try again later.", status_code=429
        )

    def _record_failure() -> None:
        record_failure(
            _LOGIN_RATE_LIMIT_IP_BUCKET,
            client_ip,
            window_seconds=LOGIN_RATE_LIMIT_PER_IP_WINDOW_SECONDS,
        )
        record_failure(
            _LOGIN_RATE_LIMIT_EMAIL_BUCKET,
            normalized_email,
            window_seconds=LOGIN_RATE_LIMIT_PER_EMAIL_WINDOW_SECONDS,
        )

    async with session() as db:
        user = await _auth_shared.get_user_by_email(db, normalized_email)

        if user is None:
            # No such account — verify against the dummy hash anyway, so
            # this path costs the same as a real wrong-password attempt.
            await verify_dummy_password_async(password)
            _record_failure()
            raise ValidationError(_GENERIC_LOGIN_FAILURE, status_code=401)

        tenant_cfg = await _auth_shared.get_tenant_config(db)
        auth_sources = (
            tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
        )

        # An account this tenant's auth_sources doesn't allow to log in
        # locally right now — every local user EXCEPT the bootstrap admin
        # under auth_sources=oidc (the OIDC-lockout recovery path; gated on
        # the schema-enforced `is_bootstrap_admin` flag, not "any admin
        # role").
        auth_source_blocked = auth_sources == TenantAuthSources.OIDC and not user.is_bootstrap_admin

        account_usable = (
            user.auth_source == AuthSource.LOCAL
            and bool(user.password_hash)
            and user.active
            and not auth_source_blocked
        )

        hash_to_check = user.password_hash if (account_usable and user.password_hash) else None
        if hash_to_check is not None:
            password_ok = await verify_password_async(hash_to_check, password)
        else:
            await verify_dummy_password_async(password)
            password_ok = False

        if not (account_usable and password_ok):
            _record_failure()
            raise ValidationError(_GENERIC_LOGIN_FAILURE, status_code=401)

        record_success(_LOGIN_RATE_LIMIT_EMAIL_BUCKET, normalized_email)

        now = datetime.now(UTC)
        user.last_seen_at = now
        user.last_login_at = now

        if transport == SessionTransport.BEARER:
            session_id = uuid4()
            await _auth_shared.create_web_session(
                db,
                id=session_id,
                user_id=user.id,
                csrf_token=uuid4(),
                transport=SessionTransport.BEARER,
                platform=platform,
                created_at=now,
                last_active_at=now,
                absolute_expires_at=now + timedelta(days=BEARER_SESSION_ABSOLUTE_DAYS),
                credential_version=user.credential_version,
            )
            await db.commit()
            logger.info("Local login: user=%s transport=bearer session=%s", user.email, session_id)
            return LocalLoginResult(
                email=user.email,
                transport=SessionTransport.BEARER,
                token=build_bearer_token(session_id),
                expires_at=now + timedelta(days=BEARER_SESSION_SLIDING_DAYS),
            )

        session_id = uuid4()
        csrf_token = uuid4()
        await _auth_shared.create_web_session(
            db,
            id=session_id,
            user_id=user.id,
            csrf_token=csrf_token,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + _SESSION_ABSOLUTE_TTL,
            credential_version=user.credential_version,
        )
        await db.commit()
        logger.info("Local login: user=%s transport=cookie session=%s", user.email, session_id)
        return LocalLoginResult(
            email=user.email,
            transport=SessionTransport.COOKIE,
            session_id=session_id,
            csrf_token=csrf_token,
        )


async def check_sso_login_allowed() -> None:
    """Refuse the OIDC/SSO flow outright when ``auth_sources == 'local'``.

    Before this, ``auth_sources`` only ever hid the SSO button client-side
    (``isOidcEnabled``/``isLocalEnabled`` in ``apps/admin``/``apps/web``)
    — nothing server-side stopped a direct navigation to the OIDC start
    endpoint (``GET /api/auth/web/login``), the shared callback
    (``GET /api/auth/web/callback``), or the native code-exchange endpoint
    (``POST /api/auth/native/exchange``) from completing a real SSO login
    while the admin UI said "Local only". Each of those three call sites
    calls this function first and lets a raised ``ConflictError`` (HTTP 409)
    propagate; a no-op for ``oidc``/``both``, where SSO is meant to work.

    Deliberately does NOT gate ``GET /api/auth/native/login`` (the native
    login START, distinct from the shared callback and from
    ``/exchange`` above) — the callback it redirects toward already blocks,
    and the native shell only ever calls ``/exchange`` after a completed
    IdP round-trip, so gating the callback + exchange closes the same gap
    without a fourth call site.

    Reads the SAME ``tenant_config.auth_sources`` column ``local_login``
    already reads — no separate source of truth. The dev-bypass login
    endpoints (``GET /api/auth/web/dev-login``, the Electron/mobile dev
    bypass) are UNTOUCHED by design: dev bypass has always been independent
    of ``auth_sources``, gated only on ``DEV_AUTH_BYPASS``.
    """
    async with session() as db:
        allowed = await _auth_shared.sso_login_allowed(db)
    if not allowed:
        raise ConflictError(
            "SSO sign-in is disabled for this workspace (auth_sources is 'local'). "
            "Sign in with a local account, or ask an admin to set auth_sources to "
            "'oidc' or 'both' first."
        )


async def setup_password(*, token: str, password: str) -> None:
    """Consume a one-time setup link and set the account's first password.

     Raises ``ValidationError`` (400) for an unknown/already-used/expired
     token, OR for a token whose account is currently inactive — ONE generic
     message, collapsed for the same anti-oracle reason as ``local_login`` —
     or (422) when *password* is too short.

     The inactive-account case is checked via a non-consuming read BEFORE
     the atomic single-use consume, so a deactivated account's link is left
     untouched — not permanently burned by an attempt made while inactive.
    This doesn't reintroduce a replay risk: the
     final single-use guarantee is still exactly the atomic ``UPDATE …
     WHERE used_at IS NULL … RETURNING`` in ``consume_setup_token`` below;
     the pre-check can only ever cause an EXTRA rejection, never an extra
     success.
    """
    token_hash = _hash_token(token)
    now = datetime.now(UTC)

    async with session() as db:
        peek = await _auth_shared.get_setup_token_by_hash(db, token_hash)
        if peek is None or peek.used_at is not None:
            raise ValidationError(_GENERIC_SETUP_FAILURE, status_code=400)

        expires_at = peek.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now >= expires_at:
            raise ValidationError(_GENERIC_SETUP_FAILURE, status_code=400)

        user = await _auth_shared.get_user(db, peek.user_id)
        if user is None or not user.active:
            raise ValidationError(_GENERIC_SETUP_FAILURE, status_code=400)

        row = await _auth_shared.consume_setup_token(db, token_hash, now)
        if row is None:
            # Lost a race with a concurrent setup attempt on the same token.
            await db.commit()
            raise ValidationError(_GENERIC_SETUP_FAILURE, status_code=400)

        try:
            password_hash = await hash_password_async(password)
        except ValueError as exc:
            await db.commit()
            raise ValidationError(str(exc), status_code=422) from exc

        await _auth_shared.set_password_and_bump_credential_version(db, user, password_hash)
        await db.commit()
        logger.info("Local account setup completed: user=%s", user.email)


async def change_own_password(*, user_id: UUID, current_password: str, new_password: str) -> None:
    """Change the caller's own password. Requires the current one.

    Raises ``ValidationError``: 400 if the account isn't local / has no
    password set, 401 if ``current_password`` doesn't match, 422 if
    ``new_password`` is too short.
    """
    async with session() as db:
        user = await _auth_shared.get_user(db, user_id)
        if user is None or user.auth_source != AuthSource.LOCAL or not user.password_hash:
            raise ValidationError(
                "Password changes are only available for local accounts.", status_code=400
            )
        if not await verify_password_async(user.password_hash, current_password):
            raise ValidationError("Current password is incorrect", status_code=401)

        try:
            new_hash = await hash_password_async(new_password)
        except ValueError as exc:
            raise ValidationError(str(exc), status_code=422) from exc

        await _auth_shared.set_password_and_bump_credential_version(db, user, new_hash)
        await db.commit()
        logger.info("Password changed: user=%s", user.email)


# ---------------------------------------------------------------------------
# Bootstrap admin — shared by backend/db/seed.py (first boot) and
# backend/cli.py (manual re-run)
# ---------------------------------------------------------------------------


async def mint_bootstrap_admin(email: str, *, public_url: str) -> BootstrapResult:
    """Idempotently create (or reuse) THE bootstrap admin and mint a fresh setup link.

    Exactly one bootstrap admin can ever exist — enforced in schema
    (``users.is_bootstrap_admin``, a partial unique index over ``TRUE``
    rows; migration 0097), not by convention (the old "any local admin" check let ``bootstrap-admin
    --email
    someone-else`` mint an UNLIMITED number of accounts that each bypassed
    ``auth_sources=oidc``'s lockout gate).

    First call ever: creates the ``User`` row (``role='admin'``,
    ``auth_source=local``, active, ``is_bootstrap_admin=True``, no password
    yet).

    A LATER call, once a bootstrap admin already exists:
      - same *email* as the existing bootstrap admin: idempotent — reuses
        that row, invalidates any still-unused setup token for it, mints a
        fresh one. ``created=False``.
      - a DIFFERENT *email*: the existing bootstrap admin is NOT replaced
        and no second one is created — this re-issues a fresh setup link
        for the EXISTING account instead (``created=False``,
        ``result.email`` is the EXISTING account's email, which the caller
        should compare against ``result.requested_email`` to know this
        happened and say so — see ``backend/cli.py``).

    Raises ``InternalStateError`` if no bootstrap admin exists yet and
    *email* already belongs to a user that is NOT a local admin (refuses to
    silently repurpose an unrelated account, e.g. an SSO user who happens
    to share the address).
    """
    normalized_email = email.strip().lower()

    async with session() as db:
        existing_bootstrap = await _auth_shared.get_bootstrap_admin(db)
        created = False

        if existing_bootstrap is not None:
            user = existing_bootstrap
            if user.email != normalized_email:
                logger.info(
                    "Bootstrap admin already exists (%s) — re-issuing a setup link for "
                    "that account instead of minting a second one for %s (schema allows "
                    "exactly one bootstrap admin).",
                    user.email,
                    normalized_email,
                )
            await activate_user_skipping_missed_slots(db, user)
        else:
            user = await _auth_shared.get_user_by_email(db, normalized_email)

            if user is None:
                user = await _auth_shared.create_local_user(
                    db,
                    email=normalized_email,
                    display_name="Admin",
                    role=UserRole.ADMIN,
                    auth_source=AuthSource.LOCAL,
                    active=True,
                    is_bootstrap_admin=True,
                )
                await db.flush()
                created = True
            else:
                if user.auth_source != AuthSource.LOCAL or user.role != UserRole.ADMIN:
                    raise InternalStateError(
                        f"Cannot bootstrap admin: a user with email {normalized_email!r} already "
                        "exists and is not a local admin account."
                    )
                await activate_user_skipping_missed_slots(db, user)
                # Adopts a pre-existing local admin (e.g. one created before
                # migration 0097's is_bootstrap_admin column existed) as THE
                # bootstrap admin — safe because get_bootstrap_admin above
                # already confirmed no row currently holds the flag.
                user.is_bootstrap_admin = True

        # The employee web app's setup page's own origin (`public_url`),
        # root-anchored — NOT `{public_url}/admin/setup/{token}`. In the shipped compose topology
        # `PUBLIC_URL` is
        # the employee web app's host (see Caddyfile / .env.example) and the
        # backend has no way to know the admin portal's origin, so a link
        # built against the admin path 404s (or, behind the admin proxy
        # guard, redirects to /login) in production. The employee web app's
        # `/setup/{token}` page is proxy-exempt and password setup is
        # surface-independent, so this is the one link shape that always
        # resolves regardless of which surface(s) are deployed.
        setup_link = await mint_setup_link(db, user, public_url=public_url)
        await db.commit()
        result_email = user.email

    return BootstrapResult(
        email=result_email,
        setup_link=setup_link,
        setup_token=setup_link.rsplit("/", 1)[-1],
        created=created,
        requested_email=normalized_email,
    )


async def has_active_local_admin() -> bool:
    """Whether at least one active, local-auth-source admin user exists.

    Backs the production boot guard — an install that accepts local logins
    must have a working recovery admin.
    """
    async with session() as db:
        count = await _auth_shared.count_active_local_admins(db)
        return count > 0


async def check_local_admin_boot_safety() -> None:
    """Refuse startup ONLY when there is truly no way to sign in at all.

    Mirrors ``backend.services.tenant_config.check_public_url_safety``'s
    shape (raises ``RuntimeError`` directly — its only caller is
    ``backend/main.py::lifespan``, which lets the exception abort startup;
    no ``ServiceError`` translation needed).

    the previous version raised whenever
    ``auth_sources`` included ``local`` (``local`` OR ``both``) with zero
    active local admins — but ``both``/``oidc`` always has a second way in
    (SSO), so that composed with a fresh OIDC-configured install (which,
    previously incorrectly seeded ``auth_sources =
    'local'`` regardless of whether OIDC was configured — see
    ``backend/db/seed.py::seed_tenant_config``) into a crash loop on the
    exact deployment shape this fix is for.

    Current rule:
      - ``auth_sources == 'local'`` (email/password is the ONLY way in) and
        zero active local admins and ``BOOTSTRAP_ADMIN_EMAIL`` unset: raise
        — there is genuinely no way to sign in.
      - ``auth_sources`` includes ``oidc`` (``oidc`` or ``both``): SSO is
        always a way in, so NEVER raise here — if there's also no active
        local admin, log one WARNING (the OIDC-lockout recovery path is
        unavailable until one is minted) rather than crash the boot.
    """
    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env not in ("production", "prod"):
        return

    async with session() as db:
        tenant_cfg = await _auth_shared.get_tenant_config(db)
        auth_sources = (
            tenant_cfg.auth_sources if tenant_cfg is not None else TenantAuthSources.LOCAL
        )
        count = await _auth_shared.count_active_local_admins(db)

    if count > 0:
        return

    if auth_sources == TenantAuthSources.LOCAL:
        if env_str(ENV_BOOTSTRAP_ADMIN_EMAIL, "").strip():
            return
        raise RuntimeError(
            "tenant_config.auth_sources is 'local' but no active local admin user exists "
            "and BOOTSTRAP_ADMIN_EMAIL is not set — there is no way to sign in. Set "
            "BOOTSTRAP_ADMIN_EMAIL and restart, or run `python -m backend.cli "
            "bootstrap-admin --email <email>` before starting in production."
        )

    # auth_sources includes oidc ('oidc' or 'both') — SSO is a working way
    # in even with zero local admins, so don't crash the boot; just make
    # the gap loud, since it also means the OIDC-lockout recovery path
    # (logging in as the bootstrap admin) is currently unavailable.
    logger.warning(
        "No active local admin exists (tenant_config.auth_sources=%s). SSO sign-in still "
        "works, but the OIDC-lockout recovery path does not until one is minted. Set "
        "BOOTSTRAP_ADMIN_EMAIL and restart, or run `python -m backend.cli bootstrap-admin "
        "--email <email>`.",
        auth_sources,
    )
