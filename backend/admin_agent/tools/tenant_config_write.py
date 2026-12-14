"""Mutating Admin Control tool over the Tenant Config domain.

One ``mutating=True`` tool, a thin adapter over the write service
(``backend.services.tenant_config``) — this module reimplements NO write
logic itself. Routed through ``wrapper.run_admin_tool``'s confirm gate
(never invoked directly): the call is BLOCKED until an explicit admin
``approved=True`` decision, whether that comes from a ``confirm_cb``
round-trip (the WS transport, ``backend.api.admin.agent_ws``) or
(non-interactive callers only) ``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ValidationError``) are NOT caught here — the wrapper's step 3 already
maps any ``ServiceError`` to a clean ``error`` ``AdminToolResult``, so
catching it again here would be redundant.

Input model — SCOPED, unlike every other write tool
------------------------------------------------------------------
Every other domain's write tool reuses (or thinly extends) its REST body
schema directly. This one deliberately does NOT: ``TenantConfigPatch`` (the
REST body) also carries ``tenant_name``/``min_app_version``/
``oidc_issuer``/``oidc_client_id``/``oidc_scopes``/``oidc_audience``/
``public_url``/``frontend_url`` — auth/deployment install-time settings,
not something a chat assistant should ever be able to change (a bad OIDC
issuer locks out every admin; a bad public/frontend URL breaks every
redirect). ``UpdateTenantConfigInput`` is a STANDALONE ``BaseModel`` (NOT a
``TenantConfigPatch`` subclass — a subclass would still carry the excluded
fields' NAMES in its generated JSON schema, even if their type were
narrowed to reject a value) declaring only the branding + operational
fields (``app_display_name``, ``logo_url``, ``primary_color``,
``welcome_message``, ``support_email``, ``conversation_retention_days``,
``detailed_view_mode``) — those seven fields are the tool's ENTIRE input
schema, so the model has no way to even reference an excluded field
(closed-set safety, same principle as the ``AdminPage`` enum). The REST
endpoint (``backend/api/admin/tenant.py``) is unaffected and keeps the full
``TenantConfigPatch`` shape.

``validate_retention`` duplicates ``TenantConfigPatch.validate_retention``
(deliberately — see above, no inheritance) so a bad
``conversation_retention_days`` value fails cleanly at step 2 of
``run_admin_tool`` (input validation) rather than falling through to the
generic "internal error" safety net when ``TenantConfigPatch`` is
constructed inside the handler.

``set_auth_sources``
-------------------------------------
A second, SEPARATE mutating tool in this module — not a field added to
``UpdateTenantConfigInput`` above. Which login method(s) the tenant accepts
(``local | oidc | both``) has its own lockout-shaped guard rails
(``backend.services.tenant_config.set_auth_sources``: refuse ``oidc`` with
no OIDC issuer configured, refuse ``local`` with no active local admin able
to sign in, always allow ``both``) that must run on every change; giving it
its own tiny input schema keeps those guards reachable from chat without
smuggling ``auth_sources`` through the broader branding/operational tool
above. Both this tool and ``PATCH /api/admin/tenant/auth-sources`` (REST)
call the same service function, so the guard rails can never diverge by
entry path.
"""

from __future__ import annotations

from pydantic import BaseModel, field_validator

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import UiEffect, admin_tool
from backend.db.constants import DetailedViewMode, TenantAuthSources
from backend.schemas.tenant import TenantConfigAdminResponse, TenantConfigPatch
from backend.services.actor import Actor
from backend.services.tenant_config import set_auth_sources as _set_auth_sources
from backend.services.tenant_config import update_tenant_config as _update_tenant_config


class UpdateTenantConfigInput(BaseModel):
    """Branding + operational fields only — see the module docstring."""

    app_display_name: str | None = None
    logo_url: str | None = None
    primary_color: str | None = None
    welcome_message: str | None = None
    support_email: str | None = None
    conversation_retention_days: int | None = None
    detailed_view_mode: DetailedViewMode | None = None

    @field_validator("conversation_retention_days")
    @classmethod
    def validate_retention(cls, v: int | None) -> int | None:
        if v is not None and v < 7:
            raise ValueError("conversation_retention_days must be >= 7 (or null for forever)")
        return v


@admin_tool(
    name="update_tenant_config",
    mutating=True,
    input_model=UpdateTenantConfigInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.BRANDING]),
    description=(
        "Update the tenant's branding + operational configuration: "
        "app display name, logo URL, primary color, welcome message, "
        "support email, conversation retention days, detailed-view mode. "
        "Only the fields you provide are changed; omitted fields are left "
        "as-is. Does NOT support OIDC/deployment settings (issuer, client "
        "id, scopes, audience, public URL, frontend URL) — those are "
        "install-time auth settings and must be changed from the System "
        "page directly, never through chat. Also does NOT support "
        "auth_sources (which login method(s) the tenant accepts) — use the "
        "separate set_auth_sources tool for that. MUTATING — this call is "
        "blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is changed."
    ),
)
async def update_tenant_config(
    args: UpdateTenantConfigInput, *, actor: Actor
) -> TenantConfigAdminResponse:
    patch = TenantConfigPatch(
        **{field_name: getattr(args, field_name) for field_name in args.model_fields_set}
    )
    return await _update_tenant_config(actor, patch)


class SetAuthSourcesInput(BaseModel):
    """The tool's ENTIRE input schema — one field, closed-set safety (same
    principle as ``UpdateTenantConfigInput`` above and the ``AdminPage``
    enum): the model has no way to even reference any other tenant_config
    field through this tool."""

    auth_sources: TenantAuthSources


@admin_tool(
    name="set_auth_sources",
    mutating=True,
    input_model=SetAuthSourcesInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.SYSTEM]),
    description=(
        "Change which login method(s) this tenant accepts: 'local' "
        "(email/password only — SSO sign-in is actually refused server-side, "
        "not just hidden), 'oidc' (SSO only, except the bootstrap admin who "
        "can still sign in locally as a recovery path), or 'both'. Refused "
        "(with a clear error naming what's missing) if it would lock "
        "everyone out: setting 'oidc' unless BOTH a full OIDC config "
        "(issuer + client ID) AND an active bootstrap admin who has set a "
        "password already exist; setting 'local' unless an active local "
        "admin who has actually set a password exists (the bootstrap admin "
        "counts). 'both' is always allowed. MUTATING — this call is "
        "blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is changed."
    ),
)
async def set_auth_sources(args: SetAuthSourcesInput, *, actor: Actor) -> TenantConfigAdminResponse:
    return await _set_auth_sources(actor, args.auth_sources)
