"""Security profiles — admin API shapes.

Shared by the REST adapter (``backend/api/admin/security_profiles.py``,
``backend/api/admin/users.py``) and the Admin Control tools
(``backend/admin_agent/tools/security_profiles*.py``) through
``backend.services.security_profiles``.

A profile restricts MCP servers and tools only, plus the chat policy
(maintainer, 2026-09-24, on migration 0109 dropped the skill list and
``restrict_skills``). Its two lists are written whole: a create or an update
that carries ``servers``/``tools`` REPLACES that list (an update that omits
one leaves it unchanged). One entry per target per list; ``effect``
is ``allow`` or ``deny`` (see ``backend.rbac.profile_rules`` for what they
mean together).

Whitelist mode for the server list is EXPLICIT (``restrict_servers``): on, only server allow
entries pass and an empty list denies every server. A server allow entry requires the flag: on
create/update the flag left unset turns on by itself when the resulting list has an allow
entry; explicitly turning it off while the list still has allow entries is
a 422.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

ProfileEffectLiteral = Literal["allow", "deny"]
ProfileWarningKind = Literal["unresolvable_deny", "allow_not_in_manifest", "allow_list_empty"]
UserProfileWarningKind = Literal["unresolvable_deny", "allow_list_empty"]
ListKind = Literal["servers"]


class SecurityProfileServerEntryIn(BaseModel):
    mcp_server_id: UUID
    effect: ProfileEffectLiteral


class SecurityProfileToolEntryIn(BaseModel):
    mcp_server_id: UUID
    # A tool name from the server's manifest, or free text for a tool not
    # listed yet (an allow entry for it allows nothing until it appears).
    mcp_tool: str = Field(min_length=1)
    effect: ProfileEffectLiteral

    @field_validator("mcp_tool")
    @classmethod
    def _strip_tool(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("mcp_tool must not be blank")
        return v


class _ChatPolicyFields(BaseModel):
    """The profile's chat policy. ``chat_policy_override = false`` inherits
    the workspace default; ``true`` replaces it for the profile's users."""

    chat_policy_override: bool = False
    chat_policy_enabled: bool = False
    chat_policy_whitelist: str | None = None
    chat_policy_blacklist: str | None = None
    chat_policy_refusal_message: str | None = None


class SecurityProfileCreate(_ChatPolicyFields):
    name: str = Field(min_length=1)
    description: str | None = None
    # None = on iff the list has an allow entry (see the module docstring).
    restrict_servers: bool | None = None
    # May the users this profile reaches choose "Approve and don't ask
    # again" on a tool card? Off: the card shows Approve / Decline only and their
    # existing grants are kept but ignored.
    allow_dont_ask_again: bool = True
    # May the model ask the users this profile reaches for a secret (a password, a one-time code)
    # that a tool of the turn uses and the model never sees? Off: the question is refused.
    allow_secret_questions: bool = True
    servers: list[SecurityProfileServerEntryIn] = []
    tools: list[SecurityProfileToolEntryIn] = []


class SecurityProfileUpdate(BaseModel):
    """Partial update — only the fields present change; a list present
    replaces that whole list."""

    name: str | None = Field(default=None, min_length=1)
    description: str | None = None
    restrict_servers: bool | None = None
    allow_dont_ask_again: bool | None = None
    allow_secret_questions: bool | None = None
    chat_policy_override: bool | None = None
    chat_policy_enabled: bool | None = None
    chat_policy_whitelist: str | None = None
    chat_policy_blacklist: str | None = None
    chat_policy_refusal_message: str | None = None
    servers: list[SecurityProfileServerEntryIn] | None = None
    tools: list[SecurityProfileToolEntryIn] | None = None


class SecurityProfileServerEntry(SecurityProfileServerEntryIn):
    server_name: str


class SecurityProfileToolEntry(SecurityProfileToolEntryIn):
    server_name: str
    # Whether the tool is in the server's CURRENT manifest (read time).
    in_manifest: bool


class SecurityProfileWarning(BaseModel):
    """A tool entry that does not resolve against its server's current
    manifest: ``unresolvable_deny`` (the deny entry is inert — the profile
    may be weaker than intended) or ``allow_not_in_manifest`` (the allow
    entry allows nothing until the tool appears) — ``mcp_server_id``,
    ``server_name`` and ``mcp_tool`` set; or ``allow_list_empty``: the
    server list is in whitelist mode and empty, so it denies every server
    (e.g. its last entry's target was deleted)."""

    kind: ProfileWarningKind
    mcp_server_id: UUID | None = None
    server_name: str | None = None
    mcp_tool: str | None = None
    list_kind: ListKind | None = None


class SecurityProfileResponse(_ChatPolicyFields):
    id: UUID
    name: str
    description: str | None
    restrict_servers: bool
    allow_dont_ask_again: bool
    allow_secret_questions: bool
    servers: list[SecurityProfileServerEntry]
    tools: list[SecurityProfileToolEntry]
    warnings: list[SecurityProfileWarning]
    user_count: int
    created_at: datetime
    updated_at: datetime


class SecurityProfileListItem(BaseModel):
    id: UUID
    name: str
    description: str | None
    chat_policy_override: bool
    restrict_servers: bool
    server_entry_count: int
    tool_entry_count: int
    user_count: int
    warning_count: int


class UserSecurityProfileRequest(BaseModel):
    """``PUT /api/admin/users/{id}/security-profile`` — ``null`` removes the
    user's profile (nothing narrowed)."""

    security_profile_id: UUID | None


class UserProfileWarning(BaseModel):
    """Why the users list flags a user (the skill-level
    ``persona_offers_denied_*`` kinds went with the profile skill list,
    migration 0109):

    - ``unresolvable_deny`` — the user's profile has a tool deny entry that
      no longer resolves against its server's manifest (``mcp_server_id``,
      ``server_name`` and ``mcp_tool`` set);
    - ``allow_list_empty`` — the profile's server list is in whitelist mode
      and empty, so the user reaches no server.

    ``message`` is the one-line text the users-list tooltip shows.
    """

    kind: UserProfileWarningKind
    message: str
    mcp_server_id: UUID | None = None
    server_name: str | None = None
    mcp_tool: str | None = None
    list_kind: ListKind | None = None
