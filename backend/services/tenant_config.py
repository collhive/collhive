"""Service layer for the admin Tenant Config domain.

Moved verbatim (behavior-preserving) out of ``backend/api/admin/tenant.py``
— mirrors ``backend/services/llm_models.py``'s convention: service functions
are HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/tenant.py``) or an
Admin Control MCP tool (``backend/admin_agent/tools/tenant_config.py`` /
``tenant_config_write.py``). Each caller translates a raised
``ServiceError`` into its own transport's error shape.

Named ``backend/services/tenant_config.py`` deliberately distinct from
``backend/services/_tenant_config_urls.py`` (``get_public_url``/
``get_frontend_url``, a small caller-owns-the-session helper module used
outside the admin surface for absolute-URL construction — moved here from
the former root-level ``backend/tenant_config.py``) — no
collision, no import ambiguity. This module also gains
``get_version_config()`` in the same slice: a session-owning read for
``backend/middleware/version.py``, which — being middleware, not a
request-scoped service caller — holds no session of its own.

``tenant_config`` is a singleton row (one row per installation) — there is
no id parameter anywhere in this module. The pre-refactor 404 ("Tenant not
configured") is preserved exactly as ``NotFoundError`` on both read and
write. The pre-refactor 422s (bad ``public_url``/``frontend_url`` scheme,
http-in-production, and OIDC discovery failures) are preserved exactly as
``ValidationError`` (default ``status_code=422``). The OIDC-discovery
validation-before-commit ordering and the post-commit ``clear_oidc_cache()``
side effect (fired whenever ``oidc_issuer`` is present in
``model_fields_set``, even when being cleared to null — matches the
pre-refactor handler exactly) are both preserved.

``set_auth_sources()`` is a separate function from
``update_tenant_config()`` above, deliberately not a field on
``TenantConfigPatch`` — see its own docstring for the lockout guard rails
(``ConflictError`` -> HTTP 409) it runs on every change, from either the
REST endpoint (``PATCH /api/admin/tenant/auth-sources``) or the
``set_auth_sources`` Admin Control tool.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.auth.oidc import clear_oidc_cache
from backend.constants import ENV_ENVIRONMENT, env_str
from backend.db.constants import AdminActionStatus, AdminActionType, TenantAuthSources
from backend.db.models.tenant import TenantConfig
from backend.schemas.tenant import (
    TenantConfigAdminResponse,
    TenantConfigPatch,
    TenantConfigResponse,
    oidc_login_configured,
)
from backend.services import _auth_shared
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action


async def _get_config_or_404(db: AsyncSession, *, for_update: bool = False) -> TenantConfig:
    query = select(TenantConfig).limit(1)
    if for_update:
        # See set_auth_sources's own
        # docstring and _auth_shared.lock_tenant_config_row for why this
        # lock exists and what it serializes against.
        query = query.with_for_update()
    result = await db.execute(query)
    config = result.scalar_one_or_none()
    if config is None:
        raise NotFoundError("Tenant not configured")
    return config


async def _validate_oidc_discovery(issuer: str) -> None:
    """Fetch the OIDC discovery document for *issuer* and validate required keys.

    Raises ``ValidationError`` (HTTP 422) if the issuer is unreachable,
    returns a non-200 response, or the discovery document is missing
    required endpoints.
    """
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.get(url)
    except Exception as exc:
        raise ValidationError(
            f"OIDC discovery request failed for issuer '{issuer}': {exc}"
        ) from exc

    if resp.status_code != 200:
        raise ValidationError(
            f"OIDC discovery returned HTTP {resp.status_code} for issuer '{issuer}'. "
            "Verify the issuer URL is correct and the IdP is reachable."
        )

    doc = resp.json()
    missing = [k for k in ("authorization_endpoint", "jwks_uri") if not doc.get(k)]
    if missing:
        raise ValidationError(
            f"OIDC discovery document for issuer '{issuer}' is missing required fields: {missing}"
        )


async def get_public_tenant_config() -> TenantConfigResponse:
    """Return the singleton tenant_config row as the PUBLIC response shape.

    Backs the unauthenticated ``GET /api/tenant/config`` —
    branding must load before the SSO prompt, so this carries no secrets and
    requires no actor. The router layers the env-computed
    ``dev_auth_enabled`` on top; this function only owns the query. Raises
    ``NotFoundError`` (HTTP 404) if the row doesn't exist (seed never ran).
    """
    async with session() as db:
        config = await _get_config_or_404(db)
        return TenantConfigResponse.model_validate(config)


async def get_version_config() -> tuple[str | None, str | None]:
    """Return ``(min_app_version, support_email)`` for the version-enforcement
    middleware.

    Session-owning: unlike the request-scoped callers of the rest of this
    module, ``backend.middleware.VersionEnforcementMiddleware`` holds no
    session of its own to pass in.

    Deliberately does NOT raise ``NotFoundError`` when the row is missing —
    unlike ``_get_config_or_404`` — because the two "no row" and "row exists
    but min_app_version is unset" cases mean the SAME thing to this one
    caller: no minimum is enforced, so the pre-refactor behaviour of
    ``(None, None)`` in both cases is preserved rather than routed through
    the admin-domain 404. A raised exception on a genuine DB/connection
    failure (a session that can't be opened, a query that errors) is left to
    PROPAGATE — the fail-open ``try/except Exception`` stays in the
    middleware, which is the caller that knows "allow the request" is the
    correct response to a broken database here, and is also the natural
    place to log it as a version-check failure rather than a generic
    service error.

    Returns plain domain values only — no ORM object crosses the boundary.
    """
    async with session() as db:
        result = await db.execute(
            select(TenantConfig.min_app_version, TenantConfig.support_email).limit(1)
        )
        row = result.first()
        if row is None:
            return None, None
        return row[0], row[1]


async def get_tenant_config() -> TenantConfigAdminResponse:
    """Return the singleton tenant_config row.

    Raises ``NotFoundError`` (HTTP 404) if the row doesn't exist (seed never
    ran).
    """
    async with session() as db:
        config = await _get_config_or_404(db)
        return TenantConfigAdminResponse.model_validate(config)


async def update_tenant_config(actor: Actor, body: TenantConfigPatch) -> TenantConfigAdminResponse:
    """Partially update the singleton tenant_config row, write its audit row,
    and return it.

    Only fields present on ``body`` are applied (``exclude_unset``). Raises
    ``NotFoundError`` (HTTP 404) if the row doesn't exist. Raises
    ``ValidationError`` (HTTP 422) for a scheme-less/http-in-production
    ``public_url``/``frontend_url``, or a failed OIDC discovery validation
    when ``oidc_issuer`` is being set to a non-empty value. Raises
    ``ConflictError`` (HTTP 409) when changing ``oidc_issuer``/
    ``oidc_client_id`` would leave zero admins able to sign in under the
    CURRENT ``auth_sources`` setting (see
    the guard below for why this endpoint,
    not just ``set_auth_sources``, needed one).

    Locks the ``tenant_config`` row (``for_update=True``) for the same
    reason ``set_auth_sources`` does — this function now also runs a
    check-then-write against the same "is anyone still able to sign in"
    invariant, and must serialize against every other guard that takes
    the identical lock (``_auth_shared.lock_tenant_config_row``,
    ``set_auth_sources`` itself, and ``admin_users.py``'s
    ``_would_remove_last_active_admin``).
    """
    async with session() as db:
        config = await _get_config_or_404(db, for_update=True)

        if body.public_url is not None:
            url = body.public_url.strip().rstrip("/")
            if not (url.startswith("http://") or url.startswith("https://")):
                raise ValidationError("public_url must include scheme (https:// or http://)")
            env = env_str(ENV_ENVIRONMENT, "").lower()
            if env in ("production", "prod") and not url.startswith("https://"):
                raise ValidationError("public_url must be https:// in production")
            body = body.model_copy(update={"public_url": url})

        if body.frontend_url is not None:
            furl = body.frontend_url.strip().rstrip("/")
            if not (furl.startswith("http://") or furl.startswith("https://")):
                raise ValidationError("frontend_url must include scheme (https:// or http://)")
            env = env_str(ENV_ENVIRONMENT, "").lower()
            if env in ("production", "prod") and not furl.startswith("https://"):
                raise ValidationError("frontend_url must be https:// in production")
            body = body.model_copy(update={"frontend_url": furl})

        # Validate the OIDC issuer (if being set/changed) BEFORE committing any changes.
        # This surfaces a bad issuer URL to the admin immediately with a 422.
        new_issuer = "oidc_issuer" in body.model_fields_set
        if new_issuer and body.oidc_issuer:
            await _validate_oidc_discovery(body.oidc_issuer)

        # This
        # endpoint is a SECOND way to break the "someone can sign in"
        # invariant that ``set_auth_sources`` alone can't guard against —
        # an admin already on ``auth_sources='oidc'`` (or 'both') can clear
        # ``oidc_client_id``/``oidc_issuer`` right here, with no
        # cross-field requirement of its own, leaving the login pages with
        # no SSO button and (under 'oidc') nothing else to sign in with
        # either. Checked against the HYPOTHETICAL post-update OIDC config
        # (whichever of the two fields ``body`` doesn't touch stays at its
        # CURRENT value) using the SAME shared predicate
        # ``set_auth_sources``/``admin_users.py`` use — see
        # ``_auth_shared.count_admins_able_to_sign_in``. A no-op under
        # ``auth_sources='local'`` (the OIDC fields don't factor into that
        # branch at all), by design — clearing them there was never a
        # lockout risk.
        oidc_field_changing = (
            "oidc_issuer" in body.model_fields_set or "oidc_client_id" in body.model_fields_set
        ) and config.auth_sources != TenantAuthSources.LOCAL
        if oidc_field_changing:
            hypothetical_issuer = (
                body.oidc_issuer if "oidc_issuer" in body.model_fields_set else config.oidc_issuer
            )
            hypothetical_client_id = (
                body.oidc_client_id
                if "oidc_client_id" in body.model_fields_set
                else config.oidc_client_id
            )
            hypothetical_oidc_configured = oidc_login_configured(
                hypothetical_issuer, hypothetical_client_id
            )
            remaining_admins = await _auth_shared.count_admins_able_to_sign_in(
                db,
                auth_sources=config.auth_sources,
                oidc_configured=hypothetical_oidc_configured,
            )
            if remaining_admins == 0:
                raise ConflictError(
                    "Cannot update the OIDC configuration: this would leave no admin able "
                    f"to sign in under the current auth_sources ({config.auth_sources!r}) "
                    "setting. Set auth_sources to 'local'/'both' first, or ensure an active "
                    "bootstrap admin with a password exists, before removing OIDC config."
                )

        # Switch to exclude_unset=True so an explicit null clears a field.
        updates = body.model_dump(exclude_unset=True)
        if "min_app_version" in updates:
            config.min_version_updated_at = datetime.now(UTC)
        for field, value in updates.items():
            setattr(config, field, value)
        config.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(config)

        # Clear the shared OIDC cache so the new config takes effect immediately.
        if new_issuer:
            clear_oidc_cache()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload=body.model_dump(exclude_unset=True, mode="json"),
            tables_written=["tenant_config"],
        )
        return TenantConfigAdminResponse.model_validate(config)


async def set_auth_sources(
    actor: Actor, auth_sources: TenantAuthSources
) -> TenantConfigAdminResponse:
    """Change which login method(s) this tenant accepts.

    Deliberately a separate function from ``update_tenant_config`` above,
    not a field folded into ``TenantConfigPatch`` — this value has its own
    lockout-shaped guard rails that must run on EVERY change, from EITHER
    entry path (``PATCH /api/admin/tenant/auth-sources`` and the
    ``set_auth_sources`` Admin Control tool both call this one function, so
    the guards can never diverge by caller):

      - ``oidc`` is refused (``ConflictError`` -> HTTP 409, naming
        whichever is missing) unless BOTH:

          (a) the login pages can actually render SSO — the SAME
              predicate ``TenantConfigResponse.oidc``'s computed field
              uses (``backend.schemas.tenant.oidc_login_configured``:
              ``oidc_issuer`` AND ``oidc_client_id`` both set), not a
              second, independently-drifting check; and
          (b) at least one ACTIVE bootstrap admin who has actually set a
              password exists (``is_bootstrap_admin``, ``active``,
              ``password_hash IS NOT NULL``) — the OIDC-lockout recovery
              path is only real if someone can actually walk it.

        Condition (b) is evaluated via ``_auth_shared.count_recovery_admins``
        — a thin wrapper over the SAME
        shared predicate ``update_tenant_config`` and ``admin_users.py``'s
        ``_would_remove_last_active_admin`` use elsewhere
        (``count_admins_able_to_sign_in(db, auth_sources=OIDC,
        oidc_configured=False)``), forcing ``oidc_configured=False`` so it
        evaluates ONLY that function's bootstrap-admin OR-term, not its
        SSO-admin-if-configured one: the recovery path this guard exists
        to protect must hold up even when the IdP itself is unreachable or
        misconfigured, so it is checked independent of whether any OTHER
        (SSO) admin could currently sign in via condition (a)'s own OIDC
        config — an already-active SSO admin is never a substitute for the
        bootstrap admin here, by design, unchanged from before this
        predicate was unified with the other two call sites.

        A deployment that is ALREADY on ``oidc`` with no bootstrap admin
        (e.g. upgraded from a pre-local-accounts SSO install, or a fresh
        ``OIDC_ISSUER`` install with no ``BOOTSTRAP_ADMIN_EMAIL``) is not
        retroactively affected by this guard — it only runs on a call to
        THIS function. That deployment's recovery is still the existing
        CLI, ``python -m backend.cli bootstrap-admin --email <email>``
        (see ARCHITECTURE.md).
      - ``local`` is refused (409) when zero admin-role users who can
        ACTUALLY sign in under ``local`` exist — evaluated via the SAME
        ``count_admins_able_to_sign_in(db, auth_sources=LOCAL,
        oidc_configured=...)`` (previously
        a dedicated ``count_active_local_admins(db,
        require_password=True)`` call, now folded into the shared
        predicate) — an active, local-auth-source admin with a password
        OR an unexpired, unused setup link (a reset/setup link is itself
        a way in — an admin mid-setup should not be treated as "nobody can
        sign in"), which is a strict superset of the old check. The
        bootstrap admin counts like any other qualifying active local
        admin — no special-casing needed. Switching away from
        ``oidc``/``both`` to ``local`` removes SSO as a fallback, so this
        is the runtime analogue of the production boot-time invariant.
      - ``both`` is ALWAYS allowed unconditionally — it never removes a
        way in, regardless of OIDC configuration or local-admin state.

    **The same predicate, maintained after entry too:** this function and
    ``update_tenant_config``'s own OIDC-field guard (see that function's
    docstring) both call ``_auth_shared.count_admins_able_to_sign_in``
    evaluated for the CURRENT/target ``auth_sources``; ``admin_users.py``'s
    ``deactivate_user``/``delete_user``/``change_role`` call the identical
    function evaluated for whatever ``auth_sources`` IS right now. One
    shared predicate everywhere means the invariant this function enforces
    at the moment ``auth_sources`` changes can no longer be silently
    undone a moment later by a completely different mutation this function
    never sees.

    **TOCTOU:** both guard checks run inside the same transaction as the
    write, but that alone does NOT close the race against
    ``deactivate_user`` — under
    READ COMMITTED, two transactions that neither read nor write anything
    the other locks simply commit independently. The actual fix is a
    ``SELECT ... FOR UPDATE`` on the singleton ``tenant_config`` row
    (``_get_config_or_404(db, for_update=True)`` below) — the
    ``_would_remove_last_active_admin`` (called from
    ``deactivate_user``/``delete_user``/``change_role``) takes the
    IDENTICAL lock (``_auth_shared.lock_tenant_config_row``) before ITS
    own count, so the two writers now serialize on that one row: whichever
    gets there first runs its whole count-then-write atomically with
    respect to the other, which blocks until the first commits or rolls
    back.

    **Session revocation on switch to `oidc`:** every active,
    non-bootstrap local user's ``credential_version`` is bumped
    (``_auth_shared.bump_credential_version_for_active_local_non_bootstrap_users``),
    ending their live sessions immediately — the same mechanism
    ``reset_user_credential``/``deactivate_user`` already use per-user. Only fires on an actual
    transition INTO ``oidc`` (the row's auth_sources wasn't already
    ``oidc``), not on a redundant re-submission of the same value. The
    bootstrap admin is excluded — revoking the one session that's
    supposed to still work under ``oidc`` would defeat the guard above.

    Audited under the same ``CONFIG_FIX_APPLIED`` action type every other
    tenant_config field change uses (not a new action type — the CHECK
    constraint on ``audit_admin_actions.action_type`` already covers it,
    so no migration is needed for this change).

    Raises ``NotFoundError`` (HTTP 404) if the tenant_config row doesn't
    exist.
    """
    async with session() as db:
        config = await _get_config_or_404(db, for_update=True)

        if auth_sources == TenantAuthSources.OIDC:
            problems: list[str] = []
            if not oidc_login_configured(config.oidc_issuer, config.oidc_client_id):
                problems.append(
                    "no OIDC issuer and client ID are configured (both are required "
                    "before the SSO button will render)"
                )
            # count_recovery_admins (not count_admins_able_to_sign_in with
            # oidc_configured=False inline) — see this function's own
            # docstring on condition (b): the bootstrap recovery path must
            # hold up independent of whether SSO itself currently works.
            recovery_admins = await _auth_shared.count_recovery_admins(db)
            if recovery_admins == 0:
                problems.append(
                    "no active bootstrap admin with a password set exists (the "
                    "OIDC-lockout recovery path)"
                )
            if problems:
                raise ConflictError(
                    "Cannot set auth_sources to 'oidc': " + "; and ".join(problems) + ". "
                    "Configure OIDC and the bootstrap admin first, or choose 'both'."
                )

        if auth_sources == TenantAuthSources.LOCAL:
            oidc_configured = oidc_login_configured(config.oidc_issuer, config.oidc_client_id)
            local_admins = await _auth_shared.count_admins_able_to_sign_in(
                db, auth_sources=TenantAuthSources.LOCAL, oidc_configured=oidc_configured
            )
            if local_admins == 0:
                raise ConflictError(
                    "Cannot set auth_sources to 'local': no active local admin who has "
                    "set a password (or has an unexpired, unused setup link) exists to "
                    "sign in (the bootstrap admin counts). Create or activate a local "
                    "admin user first, or choose 'both'."
                )

        switching_to_oidc = (
            auth_sources == TenantAuthSources.OIDC and config.auth_sources != TenantAuthSources.OIDC
        )

        config.auth_sources = auth_sources
        config.updated_at = datetime.now(UTC)

        revoked_sessions = 0
        if switching_to_oidc:
            revoked_sessions = (
                await _auth_shared.bump_credential_version_for_active_local_non_bootstrap_users(db)
            )

        await db.commit()
        await db.refresh(config)

        payload: dict[str, object] = {"auth_sources": auth_sources.value}
        if switching_to_oidc:
            payload["revoked_local_sessions"] = revoked_sessions

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload=payload,
            tables_written=["tenant_config"],
        )
        return TenantConfigAdminResponse.model_validate(config)


async def check_public_url_safety() -> None:
    """Refuse startup if ``tenant_config.public_url`` is missing or http in production.

    Moved verbatim (behavior-preserving) out of ``backend/main.py``'s
    ``_check_public_url_safety`` — the app lifespan's startup
    gate, called once from ``backend/main.py::lifespan`` before the app
    starts serving. Raises ``RuntimeError`` directly rather than a
    ``ServiceError`` subclass: unlike every other function in this module,
    this one has no HTTP or Admin Control MCP tool caller to translate an
    error for — its only caller is the lifespan, which lets the exception
    propagate and abort startup, exactly as before the move.
    """
    async with session() as db:
        result = await db.execute(select(TenantConfig.public_url).limit(1))
        url = result.scalar_one_or_none()

    if not url:
        raise RuntimeError(
            "tenant_config.public_url is NULL on backend startup. "
            "Set PUBLIC_URL env var on first boot, or insert into tenant_config directly."
        )

    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env in ("production", "prod") and not url.startswith("https://"):
        raise RuntimeError(
            f"tenant_config.public_url={url!r} but ENVIRONMENT={env!r}. "
            "Production deployments must use https://. "
            "Fix the Branding page value or your deployment config."
        )
