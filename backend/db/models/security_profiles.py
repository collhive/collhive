"""Security profiles (migration 0105).

A security profile narrows what a user reaches. A user has at most one
(``users.security_profile_id``, nullable, ``ON DELETE SET NULL``); a user
with none keeps everything their personas offer on every MCP server and
tool — a profile only ever narrows, there is no workspace default profile.

Two list tables, one per kind of target, each entry ``allow`` or ``deny``
(``ProfileEffect``):

  - ``security_profile_servers`` — an MCP server, by id;
  - ``security_profile_tools`` — one MCP tool, by (server id, tool name).

Profiles restrict MCP servers and tools only (maintainer, 2026-09-24;
migration 0109 dropped the skill list and ``restrict_skills``): what a
user reaches at the skill level is exactly what their personas offer.

A deny always wins. The server list is a whitelist exactly when the
profile's ``restrict_servers`` flag is on (then only listed allow entries
pass, and an empty list denies every server — migration 0106).
A tool allow entry on server S means
only the listed tools on S pass (tools on other servers are unaffected);
that one stays inferred per server, because its rows only cascade away
with S itself.
Tool entries name a tool by its manifest name, so they can drift: an allow
entry only matches a tool that is in the server's CURRENT manifest (strict
— a new or renamed tool is denied until added), and a deny entry whose
tool is no longer in the manifest matches nothing callable (inert) and is
flagged as a warning. Both are computed at read time
(``backend.rbac.profile_rules``); nothing is stored.

The profile also carries a chat policy (enabled, whitelist, blacklist,
refusal message). ``chat_policy_override = false`` means the profile
inherits the workspace default (``system_config.chat_policy_*``); ``true``
means these columns replace it for the profile's users (profile >
workspace default; the per-role tier was removed with roles).

Every FK CASCADEs from the profile and the server: deleting a server
silently drops the entries naming it.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from backend.db.base import Base
from backend.db.constants import NOW, ProfileEffect, sql_in


class SecurityProfile(Base):
    __tablename__ = "security_profiles"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Unique ignoring case and surrounding whitespace — the index below
    # mirrors migration 0105's `CREATE UNIQUE INDEX` verbatim, the same
    # shape as `personas.name` (migration 0099).
    name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=True)

    # Explicit whitelist mode for servers (migration
    # 0106): when true, only the server allow entries pass — an EMPTY list
    # denies every server (e.g. after its last allowed server was deleted
    # and the row cascaded away). Never inferred from the row count.
    restrict_servers = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )

    chat_policy_override = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    chat_policy_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    chat_policy_whitelist = sa.Column(sa.Text, nullable=True)
    chat_policy_blacklist = sa.Column(sa.Text, nullable=True)
    chat_policy_refusal_message = sa.Column(sa.Text, nullable=True)

    # Migration 0193: may the users this profile reaches choose
    # "approve and don't ask again" on a tool card? Off: the card shows only
    # Approve / Decline and their existing grants are kept but ignored.
    allow_dont_ask_again = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    # Migration 0220: may the users this profile reaches be asked for a secret (a password, a
    # one-time code) that a tool of the turn uses and the model never sees? Off: the model's
    # secret question is refused with a sentence.
    allow_secret_questions = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )

    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.Index(
            "ix_security_profiles_name_lower_unique",
            sa.text("lower(btrim(name))"),
            unique=True,
        ),
    )


class SecurityProfileServer(Base):
    __tablename__ = "security_profile_servers"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("security_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    )
    effect = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("effect", ProfileEffect), name="ck_security_profile_servers_effect"
        ),
        sa.UniqueConstraint(
            "profile_id", "mcp_server_id", name="uq_security_profile_servers_profile_server"
        ),
    )


class SecurityProfileTool(Base):
    __tablename__ = "security_profile_tools"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    profile_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("security_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    )
    mcp_tool = sa.Column(sa.Text, nullable=False)
    effect = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("effect", ProfileEffect), name="ck_security_profile_tools_effect"
        ),
        sa.UniqueConstraint(
            "profile_id",
            "mcp_server_id",
            "mcp_tool",
            name="uq_security_profile_tools_profile_server_tool",
        ),
    )
