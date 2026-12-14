from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, computed_field, field_validator

from backend.db.constants import DetailedViewMode, TenantAuthSources


class OidcConfig(BaseModel):
    issuer: str
    client_id: str
    scopes: str


def oidc_login_configured(oidc_issuer: str | None, oidc_client_id: str | None) -> bool:
    """Whether these two fields are enough for the login pages to actually
    render the SSO button.

    The SAME predicate ``TenantConfigResponse.oidc``'s computed field below
    uses — extracted so ``backend.services.tenant_config.set_auth_sources``'s
    ``oidc`` guard can check the identical condition without a second,
    possibly-diverging definition of "OIDC is configured". Scopes/audience
    are not required here: they have working defaults
    (``"openid email profile"`` / the client id) on both the login-rendering
    side and the actual auth flow.
    """
    return bool(oidc_issuer and oidc_client_id)


class TenantConfigResponse(BaseModel):
    id: UUID
    tenant_name: str
    app_display_name: str
    logo_url: str | None
    primary_color: str | None
    welcome_message: str | None
    support_email: str | None
    min_app_version: str | None
    detailed_view_mode: DetailedViewMode
    # Whether the dev-auth bypass is enabled on this backend instance.
    # Populated at request time from the DEV_AUTH_BYPASS env var — never stored
    # in the DB.  Defaults to False so the type is safe for ORM construction;
    # the endpoint handler always overrides it via model_copy.
    dev_auth_enabled: bool = False
    # Which login method(s) this tenant accepts — drives
    # whether the login pages render the email/password form, the SSO
    # button, or both. No auth required to read this, same posture as
    # dev_auth_enabled: branding/login-affordance must load before sign-in.
    auth_sources: TenantAuthSources = TenantAuthSources.LOCAL

    # Read from ORM but excluded from the JSON response — surfaced via oidc computed_field.
    oidc_issuer: str | None = Field(default=None, exclude=True)
    oidc_client_id: str | None = Field(default=None, exclude=True)
    oidc_scopes: str | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def oidc(self) -> OidcConfig | None:
        if oidc_login_configured(self.oidc_issuer, self.oidc_client_id):
            return OidcConfig(
                issuer=self.oidc_issuer,
                client_id=self.oidc_client_id,
                scopes=self.oidc_scopes or "openid email profile",
            )
        return None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Admin schemas (Tenant Config domain)
# ---------------------------------------------------------------------------
#
# Moved out of ``backend/api/admin/tenant.py`` (behavior-preserving
# refactor) so the shared service layer (``backend.services.tenant_config``)
# and the REST adapter — and the Admin Control MCP
# tools (``backend/admin_agent/tools/tenant_config.py`` /
# ``tenant_config_write.py``) — can all import them without a circular
# import. Class names are preserved verbatim from the pre-refactor inline
# versions (``TenantConfigPatch``, ``TenantConfigAdminResponse``) so the
# OpenAPI component names — and therefore the generated TypeScript types —
# are byte-identical; this is a pure move, not a schema-shape change.
#
# NOTE: ``TenantConfigPatch``/``TenantConfigAdminResponse`` carry the OIDC
# and deployment (``public_url``/``frontend_url``) fields — those stay on
# the REST endpoint. The Admin Control *tool* (``tenant_config_write.py``)
# deliberately does NOT reuse ``TenantConfigPatch`` as its input schema —
# it declares its own narrower ``UpdateTenantConfigInput`` (branding +
# operational fields only) so the model can never touch auth/deployment
# install-time settings through chat.


class TenantConfigPatch(BaseModel):
    tenant_name: str | None = None
    app_display_name: str | None = None
    logo_url: str | None = None
    primary_color: str | None = None
    welcome_message: str | None = None
    support_email: str | None = None
    min_app_version: str | None = None
    detailed_view_mode: DetailedViewMode | None = None
    public_url: str | None = None
    frontend_url: str | None = None
    conversation_retention_days: int | None = None
    # OIDC fields — DB is the single source of truth for IdP configuration.
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_scopes: str | None = None
    oidc_audience: str | None = None

    @field_validator("conversation_retention_days")
    @classmethod
    def validate_retention(cls, v: int | None) -> int | None:
        if v is not None and v < 7:
            raise ValueError("conversation_retention_days must be >= 7 (or null for forever)")
        return v


class TenantConfigAdminResponse(BaseModel):
    id: UUID
    tenant_name: str
    app_display_name: str
    logo_url: str | None
    primary_color: str | None
    welcome_message: str | None
    support_email: str | None
    min_app_version: str | None
    min_version_updated_at: datetime | None
    detailed_view_mode: DetailedViewMode
    updated_at: datetime
    public_url: str | None
    frontend_url: str | None
    conversation_retention_days: int | None
    # OIDC fields
    oidc_issuer: str | None
    oidc_client_id: str | None
    oidc_scopes: str | None
    oidc_audience: str | None
    # Which login method(s) this tenant accepts (an
    # admin setting). Surfaced here (not on TenantConfigPatch — see
    # AuthSourcesPatch below) so the admin System page and the read-only
    # get_tenant_config Admin Control tool can both show the current value;
    # changing it goes through the dedicated PATCH /api/admin/tenant/auth-sources
    # endpoint / set_auth_sources tool, never through this generic PATCH, so
    # its guard rails (backend.services.tenant_config.set_auth_sources)
    # can never be bypassed by a caller patching this field directly.
    auth_sources: TenantAuthSources

    model_config = {"from_attributes": True}


class AuthSourcesPatch(BaseModel):
    """Body for ``PATCH /api/admin/tenant/auth-sources``.

    Deliberately its own tiny schema, not a field bolted onto
    ``TenantConfigPatch`` — changing ``auth_sources`` has its own guard
    rails (``backend.services.tenant_config.set_auth_sources``: refuse
    ``oidc`` with no OIDC issuer configured, refuse ``local`` with no
    active local admin able to sign in) that must run every time this value
    changes, regardless of entry path (REST or the ``set_auth_sources``
    Admin Control tool). Folding it into the generic tenant-config PATCH
    would make it possible to change it without those checks.
    """

    auth_sources: TenantAuthSources
