import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, UUID

from backend.db.base import Base


class OauthToken(Base):
    """Per-user, per-MCP-server OAuth tokens stored encrypted via pgcrypto.

    access_token and refresh_token are BYTEA — never decrypted outside the backend.
    """

    __tablename__ = "oauth_tokens"

    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id"),
        primary_key=True,
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    access_token = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    refresh_token = sa.Column(sa.LargeBinary, nullable=True)  # pgcrypto BYTEA
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    scopes = sa.Column(ARRAY(sa.Text), nullable=True)
    last_refreshed_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)


class UserMcpToolView(Base):
    """The tool names one employee's own credential can see on one MCP server
    The result of a ``tools/list`` made with that credential.

    Names only: descriptions and input schemas keep coming from the server's
    shared catalogue (``mcp_servers.capability_manifest``). The view only
    narrows what a skill declares; it never adds a tool.

    The composite FK to ``oauth_tokens`` (``ON DELETE CASCADE``) ties the row
    to the credential it was fetched with: whatever deletes that credential
    row (disconnect, the admin's revoke-all, server delete) deletes the view.
    """

    __tablename__ = "user_mcp_tool_views"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["user_id", "mcp_server_id"],
            ["oauth_tokens.user_id", "oauth_tokens.mcp_server_id"],
            ondelete="CASCADE",
            name="fk_user_mcp_tool_views_oauth_token",
        ),
    )

    user_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    mcp_server_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    tool_names = sa.Column(ARRAY(sa.Text), nullable=False)
    checked_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)


class LlmProviderCredential(Base):
    """Encrypted LLM provider API key — decrypted server-side only, never returned to clients."""

    __tablename__ = "llm_provider_credentials"

    provider_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("llm_providers.id"), primary_key=True)
    api_key = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    rotated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
