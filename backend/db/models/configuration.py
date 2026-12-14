import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import relationship

from backend.db.base import Base
from backend.db.constants import (
    DEFAULT_MCP_CREDENTIAL_HEADER,
    NOW,
    BuiltinTool,
    McpAuthType,
    McpCredentialScheme,
    McpCredentialScope,
    McpOauthClientAuthMethod,
    McpServerKind,
    ToolAskMode,
    sql_in,
)


class Skill(Base):
    __tablename__ = "skills"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = sa.Column(sa.Text, unique=True, nullable=False)
    display_name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    # The per-skill model override is its ordered model list
    # (``skill_model_entries``): an EMPTY list means the offering
    # persona's list (backend.agents.backups.resolve_persona_skill_models).
    subagent_model_updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    # the coarse input hint ("a file", "a date range"). Free text, no
    # validation (additive only, nothing reads this yet).
    expects = sa.Column(sa.Text, nullable=True)
    # Skills v2 (migration 0103). NOT NULL
    # DEFAULT '': empty is the "not set" state. The skill's task-only system
    # prompt (what to do when it is invoked, no persona framing) — appended
    # to the persona subagent's system prompt by
    # backend.agents.groups.base.PersonaSubagent.run when non-empty. (Its
    # sibling routing_description was dropped by migration 0117
    # nothing routes to a skill.)
    instructions = sa.Column(sa.Text, nullable=False, default="", server_default="")
    # Declared tool set. AUTHORITATIVE — a skill's
    # dispatchable tools are exactly its skill_tools rows; there is no
    # legacy single-tool fallback any more (see
    # backend/agents/groups/base.py). A skill with zero rows is
    # non-dispatchable by construction.
    declared_tools = relationship(
        "SkillTool",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="[SkillTool.created_at, SkillTool.id]",
    )
    # Personal skills (migration 0139): both NULL for a shared
    # (admin-library) skill; both set for an employee's PERSONAL skill — the
    # user who taught it and the shared persona it was taught on (its HOME
    # persona). A personal skill never has a ``persona_skills`` row, so no
    # reader of ``persona_skills`` can leak it. Reached only by its owner
    # while they reach the home persona; dormant otherwise. Both FKs CASCADE:
    # deleting the owner or the persona deletes the skill.
    owner_user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE", name="fk_skills_owner_user_id"),
        nullable=True,
    )
    owner_persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE", name="fk_skills_owner_persona_id"),
        nullable=True,
    )

    __table_args__ = (
        sa.CheckConstraint(
            "(owner_user_id IS NULL) = (owner_persona_id IS NULL)",
            name="ck_skills_owner_pair",
        ),
        sa.Index(
            "ix_skills_owner_user_id_personal",
            "owner_user_id",
            postgresql_where=sa.text("owner_user_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_skills_owner_persona_id_personal",
            "owner_persona_id",
            postgresql_where=sa.text("owner_persona_id IS NOT NULL"),
        ),
    )


class SkillTool(Base):
    """A single MCP tool declared as part of a skill's tool set.

    The server binds PER TOOL, not per skill — ``mcp_server_id`` lives here,
    not just inherited from the parent ``Skill`` — so one skill's declared
    tools may span multiple MCP servers. AUTHORITATIVE: dispatch
    (``backend/agents/groups/base.py``) reads only this table; ``skills`` no
    longer carries any tool binding of its own.
    """

    __tablename__ = "skill_tools"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
    )
    # ON DELETE RESTRICT mirrors the posture historically on
    # skills.mcp_server_id — a server referenced by a declared tool cannot
    # be deleted out from under it.
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    mcp_tool = sa.Column(sa.Text, nullable=False)
    # Per-(server, tool) admin override (moved off
    # skills.mutating, see migration 0083's docstring for why: the flag is
    # an explicit admin override, not a cache, so it must be scoped to the
    # exact declared pair it classifies, not to whichever skill happens to
    # declare it first).
    # false = read-only; true = mutating; null = no override — the pair's
    # classification is then inferred LIVE via
    # backend.mcp_client.mutating.infer_mutating at dispatch time (a GET wrapper
    # operation or a readOnlyHint tool infers read-only), never read as
    # "mutating" on its own. Only the RESOLVED value is fail-safe: a true OR
    # still-unknown (None) resolution is treated as mutating wherever it
    # gates (the read_only autonomy ceiling, retry_read_only).
    mutating = sa.Column(sa.Boolean, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        # A skill must not declare the same (server, tool) twice. All three
        # columns are NOT NULL, so a plain UNIQUE genuinely dedupes here —
        # the same (server, tool) pair may still appear under DIFFERENT
        # skills; only a duplicate on the SAME skill is rejected.
        sa.UniqueConstraint(
            "skill_id", "mcp_server_id", "mcp_tool", name="uq_skill_tools_skill_server_tool"
        ),
    )


class McpServer(Base):
    __tablename__ = "mcp_servers"
    __table_args__ = (
        # Migration 0140: at most one built-in tools server.
        sa.Index(
            "ix_mcp_servers_one_builtin",
            "kind",
            unique=True,
            postgresql_where=sa.text("kind = 'builtin'"),
        ),
        # Migration 0142, decision 2026-10-20: the display name is
        # the only name a tool source has, unique case-insensitively across
        # every kind. There is no stored slug.
        sa.Index("ux_mcp_servers_display_name_lower", sa.text("lower(display_name)"), unique=True),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    display_name = sa.Column(sa.Text, nullable=False)
    base_url = sa.Column(sa.Text, nullable=True)  # NULL for kind='local'
    kind = sa.Column(
        sa.Text, nullable=False, default=McpServerKind.NATIVE_MCP, server_default="native_mcp"
    )
    # Closed set McpAuthType (migration 0110); NULL means 'none'.
    auth_type = sa.Column(sa.Text, nullable=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    capability_manifest = sa.Column(JSONB, nullable=True)
    manifest_refreshed_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Auth credentials — encrypted BYTEA via pgcrypto; never returned to clients.
    oauth_client_id = sa.Column(sa.Text, nullable=True)
    oauth_client_secret = sa.Column(sa.LargeBinary, nullable=True)
    static_api_key = sa.Column(sa.LargeBinary, nullable=True)

    # OAuth provider endpoints and requested scopes.
    oauth_authorize_url = sa.Column(sa.Text, nullable=True)
    oauth_token_url = sa.Column(sa.Text, nullable=True)
    oauth_scopes = sa.Column(ARRAY(sa.Text), nullable=True)

    # OAuth discovery / dynamic client registration provenance
    # (migration 0126) — see McpOauthDiscoveredField / McpOauthClientAuthMethod
    # and backend/services/_mcp_oauth_setup.py.
    oauth_issuer = sa.Column(sa.Text, nullable=True)
    # RFC 8707 resource indicator, sent only for a discovered server.
    oauth_resource = sa.Column(sa.Text, nullable=True)
    oauth_discovered_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    oauth_discovered_fields = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    oauth_token_endpoint_auth_method = sa.Column(
        sa.Text,
        nullable=False,
        default=McpOauthClientAuthMethod.CLIENT_SECRET_POST,
        server_default="client_secret_post",
    )
    oauth_pkce_s256 = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )

    # static_api_key auth shape (migration 0102). Only
    # meaningful when auth_type='static_api_key'; see McpCredentialScope /
    # McpCredentialScheme (backend/db/constants.py) for the closed sets and
    # backend.mcp_client.client.build_static_auth_header for how a scheme turns a
    # credential into a header.
    credential_scope = sa.Column(
        sa.Text, nullable=False, default=McpCredentialScope.SHARED, server_default="shared"
    )
    credential_scheme = sa.Column(
        sa.Text, nullable=False, default=McpCredentialScheme.BEARER, server_default="bearer"
    )
    credential_header = sa.Column(
        sa.Text,
        nullable=False,
        default=DEFAULT_MCP_CREDENTIAL_HEADER,
        server_default="Authorization",
    )

    @property
    def has_oauth_client_secret(self) -> bool:
        return self.oauth_client_secret is not None

    @property
    def has_static_api_key(self) -> bool:
        return self.static_api_key is not None

    # 1:1 sidecar for kind='local' servers.
    local_config = relationship(
        "LocalMcpServer",
        back_populates="server",
        uselist=False,
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        sa.CheckConstraint(sql_in("auth_type", McpAuthType), name="ck_mcp_servers_auth_type"),
        sa.CheckConstraint(
            sql_in("credential_scope", McpCredentialScope), name="ck_mcp_servers_credential_scope"
        ),
        sa.CheckConstraint(
            sql_in("credential_scheme", McpCredentialScheme),
            name="ck_mcp_servers_credential_scheme",
        ),
        sa.CheckConstraint(
            sql_in("oauth_token_endpoint_auth_method", McpOauthClientAuthMethod),
            name="ck_mcp_servers_oauth_token_endpoint_auth_method",
        ),
        sa.CheckConstraint(
            "oauth_discovered_fields <@ '{authorize_url,token_url,scopes,client_id}'::text[]",
            name="ck_mcp_servers_oauth_discovered_fields",
        ),
    )


class LocalMcpServer(Base):
    """1:1 sidecar holding kind='local'-specific configuration.

    Mirrors the ``api_wrappers`` ↔ ``mcp_servers`` pattern: per-kind config lives
    in a dedicated table so ``mcp_servers`` stays free of per-kind nullable columns.
    The ``id`` column is both PK and FK — the same UUID as the parent
    ``mcp_servers.id``.
    """

    __tablename__ = "local_mcp_servers"

    id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Executable + arguments to spawn the local stdio MCP process.
    command = sa.Column(sa.Text, nullable=False)
    args = sa.Column(ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]"))
    # Extra env vars for the spawned process (non-secret in v1).
    env = sa.Column(JSONB, nullable=True)
    # Admin-declared tool manifest (MCP tools/list shape).
    # This is the AUTHORITATIVE manifest read by tool_resolver.py.
    declared_manifest = sa.Column(JSONB, nullable=False)
    # Client-reported (relay-discovered) manifest — a proposal pending admin promotion.
    # Does NOT affect tool resolution until promoted to declared_manifest.
    discovered_manifest = sa.Column(JSONB, nullable=True)
    discovered_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    discovered_by_user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    server = relationship("McpServer", back_populates="local_config")


class BuiltinToolSetting(Base):
    """One built-in tool's admin settings (migration 0140).

    Keyed by the ``BuiltinTool`` enum (``ck_builtin_tool_settings_tool``
    mirrors it); ``settings`` is validated in code against the tool's own
    Pydantic model (``backend/builtin_tools/registry.py``). A tool with no
    row runs on its defaults, so a row exists only once an admin has saved
    something.
    """

    __tablename__ = "builtin_tool_settings"
    __table_args__ = (
        sa.CheckConstraint(sql_in("tool", BuiltinTool), name="ck_builtin_tool_settings_tool"),
    )

    tool = sa.Column(sa.Text, primary_key=True)
    settings = sa.Column(JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb"))
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ToolAskSetting(Base):
    """One tool's own "Ask before running" setting (migration 0177).

    Keyed by ``(mcp_server_id, mcp_tool)`` - every kind of tool (MCP, local,
    wrapper, environment, service, built-in) is a tool of an ``mcp_servers``
    row, so one table covers them all (the ``security_profile_tools``
    precedent). ``mode`` is ``ask`` or ``dont_ask``; a tool with no row is on
    **Default** and follows ``system_config.ask_before_tool``. Tool names are
    manifest names and can drift: a row is never pruned when its tool leaves
    the manifest - it is inert while the tool is gone and applies again if the
    tool comes back. The row goes with its server (``ON DELETE CASCADE``).
    """

    __tablename__ = "tool_ask_settings"
    __table_args__ = (sa.CheckConstraint(sql_in("mode", ToolAskMode), name="ck_tool_ask_mode"),)

    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    mcp_tool = sa.Column(sa.Text, primary_key=True)
    mode = sa.Column(sa.Text, nullable=False)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class UserToolAskGrant(Base):
    """An employee's "approve and don't ask again" for one tool
    (migration 0193): while it exists, and their effective security profile allows it
    (``security_profiles.allow_dont_ask_again``), the tool's "ask before running" card
    is not shown to THIS user in chat - unless an admin's own ``tool_ask_settings``
    row says ``ask``. Keyed by ``(user, server, tool)``, any arguments, until revoked.
    It changes only whether a card appears: access (RBAC, profile allow/deny, the
    user's tool view) is still checked on every call, and an automation never reads it.
    A row is never pruned when its tool leaves the manifest (the ``tool_ask_settings``
    precedent). The row goes with its user or its server (``ON DELETE CASCADE``)."""

    __tablename__ = "user_tool_ask_grants"
    __table_args__ = (
        sa.UniqueConstraint(
            "user_id", "mcp_server_id", "mcp_tool", name="uq_user_tool_ask_grants_user_tool"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    mcp_tool = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
