import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from backend.db.base import Base
from backend.db.constants import NOW, DetailedViewMode, TenantAuthSources, sql_in


class TenantConfig(Base):
    """White-label branding config. Single row per installation."""

    __tablename__ = "tenant_config"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("detailed_view_mode", DetailedViewMode),
            name="ck_tenant_config_detailed_view_mode",
        ),
        sa.CheckConstraint(
            sql_in("auth_sources", TenantAuthSources),
            name="ck_tenant_config_auth_sources",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_name = sa.Column(sa.Text, nullable=False)
    app_display_name = sa.Column(sa.Text, nullable=False)
    logo_url = sa.Column(sa.Text, nullable=True)
    primary_color = sa.Column(sa.Text, nullable=True)
    welcome_message = sa.Column(sa.Text, nullable=True)
    support_email = sa.Column(sa.Text, nullable=True)
    min_app_version = sa.Column(sa.Text, nullable=True)
    min_version_updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    detailed_view_mode = sa.Column(
        sa.Text,
        nullable=False,
        default=DetailedViewMode.DEFAULT_OFF,
        server_default=sa.text(f"'{DetailedViewMode.DEFAULT_OFF}'"),
    )
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # OIDC discovery fields — used by web admin and CLI to initiate the PKCE flow.
    # oidc_audience is the access-token audience for Bearer JWT validation; falls
    # back to oidc_client_id when NULL (standard single-audience OIDC deployments).
    oidc_issuer = sa.Column(sa.Text, nullable=True)
    oidc_client_id = sa.Column(sa.Text, nullable=True)
    oidc_scopes = sa.Column(
        sa.Text, nullable=True, server_default=sa.text("'openid email profile'")
    )
    oidc_audience = sa.Column(sa.Text, nullable=True)

    # Externally-visible URL of this deployment. Seeded from PUBLIC_URL env var on
    # first boot; admin-editable via Branding page; sole runtime source for OAuth
    # callback URL construction and any other absolute-URL needs.
    public_url = sa.Column(sa.Text, nullable=True)

    # Externally-visible URL of the employee web app (apps/web). Optional: when
    # set, used as the redirect origin for post-login and post-logout redirects
    # instead of public_url. Seeded from WEB_ALLOWED_ORIGIN env on first boot
    # (one-time backfill); admin-editable via Branding page; NULL
    # means same-origin deployment (falls back to public_url).
    frontend_url = sa.Column(sa.Text, nullable=True)

    # How many days before a wrapper operation test result is considered stale.
    test_staleness_days = sa.Column(sa.Integer, nullable=False, server_default="14")

    # Conversation retention: null = keep forever; positive int N = delete conversations
    # where last_message_at < NOW() - INTERVAL 'N days'. Enforced by the daily reaper.
    conversation_retention_days = sa.Column(sa.Integer, nullable=True)

    # Which login method(s) this tenant accepts. Defaults to
    # 'local' on a fresh install (a brand-new deployment has no IdP wired up
    # yet, so local accounts are the only way in); migration 0097 backfills
    # existing deployments to 'oidc' when oidc_issuer was already set at
    # migration time, else 'local' — see that migration's docstring. See
    # backend.db.constants.TenantAuthSources for the value semantics and how
    # this differs from the per-user users.auth_source column.
    auth_sources = sa.Column(
        sa.Text,
        nullable=False,
        default=TenantAuthSources.LOCAL,
        server_default=sa.text(f"'{TenantAuthSources.LOCAL}'"),
    )
