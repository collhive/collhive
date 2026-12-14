"""Security-profile rules as a pure value object.

``ProfileRules`` is one user's security profile, loaded once
(``backend.services._rbac_enforce.load_profile_rules``) with the current
manifest of every server its tool entries name, and evaluated here with no
database access — so the gate (``backend.rbac.enforce``), the listings'
``restricted`` marker and the admin warnings all read the same rules.

A profile restricts MCP servers and tools only (maintainer, 2026-09-24, on
the skill lists were removed by migration 0109): it never denies
a skill as such, only the tools a skill's calls reach.

The rules (``docs/architecture/domain-model.md``):

  - **Deny wins.** A server or (server, tool) deny entry denies.
  - **Whitelist mode is explicit for servers**: with
    ``restrict_servers`` on, only listed server allow entries pass — and an
    EMPTY list denies every server. Never inferred from the row count: allow rows CASCADE away with
    their target, and an inferred whitelist that lost its last row would
    fail open. A tool allow entry on server S: only the listed tools ON S
    pass — tools on other servers are untouched by it, so a profile can
    combine an allow list for one server with deny entries elsewhere. This
    one stays inferred per server: its rows only cascade when S itself is
    deleted, which removes every tool they could allow too (and a server a
    skill still declares tools on cannot be deleted at all).
  - **Allow lists are strict against manifest drift.** A tool allow entry
    only matches a tool that is in S's CURRENT manifest; a tool that is
    new or renamed after a refresh is not on the list, and an entry whose
    tool left the manifest allows nothing — both denied until an admin
    edits the list.
  - **Deny entries match by name.** One whose tool is no longer in the
    manifest matches nothing the server offers — inert — and is reported
    as an ``unresolvable_deny`` warning, since the profile may now be
    weaker than intended. It is still applied by name (so if the tool
    comes back, or a live refresh at dispatch time finds it, it is denied
    again) — "inert" never widens a stale manifest into an allow.

Manifests are read at load time, never stored: every warning and every
strict-allow decision is computed from the manifest as it is now.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

ToolRef = tuple[UUID, str]

ProfileWarningKind = Literal["unresolvable_deny", "allow_not_in_manifest", "allow_list_empty"]


@dataclass(frozen=True)
class ProfileWarning:
    """A tool entry that does not resolve against its server's manifest
    (``mcp_server_id``/``mcp_tool`` set), or a whitelist-mode server list
    that is empty (``allow_list_empty``, ``list_kind`` set) — it denies
    every server."""

    kind: ProfileWarningKind
    mcp_server_id: UUID | None = None
    mcp_tool: str | None = None
    list_kind: Literal["servers"] | None = None


@dataclass(frozen=True)
class ProfileRules:
    profile_id: UUID
    profile_name: str
    restrict_servers: bool = False
    server_allow: frozenset[UUID] = frozenset()
    server_deny: frozenset[UUID] = frozenset()
    # Per server: the tool names an allow entry lists on that server.
    tool_allow: Mapping[UUID, frozenset[str]] = field(default_factory=dict)
    tool_deny: frozenset[ToolRef] = frozenset()
    # Per server named by any tool entry: the tool names in its CURRENT
    # manifest. A server absent here (deleted, no manifest yet) has none.
    manifests: Mapping[UUID, frozenset[str]] = field(default_factory=dict)

    # --- the gate --------------------------------------------------------

    def denies_server(self, server_id: UUID) -> bool:
        if server_id in self.server_deny:
            return True
        return self.restrict_servers and server_id not in self.server_allow

    def denies_tool(self, server_id: UUID, mcp_tool: str) -> bool:
        """The (server, tool) is denied: its server is denied, the tool has
        a deny entry, or the server has a tool allow list that does not
        name it or names it but the tool is not in the current manifest
        (strict)."""
        if self.denies_server(server_id):
            return True
        if (server_id, mcp_tool) in self.tool_deny:
            return True
        allowed = self.tool_allow.get(server_id)
        if allowed is not None:
            if mcp_tool not in allowed:
                return True
            if mcp_tool not in self.manifests.get(server_id, frozenset()):
                return True
        return False

    def denied_tools(self, tools: Iterable[ToolRef]) -> frozenset[ToolRef]:
        return frozenset(t for t in tools if self.denies_tool(*t))

    def denies_any(self, tools: Collection[ToolRef]) -> bool:
        """The gate's profile half: any of *tools* is denied. Never the
        skill as such — a profile has no skill list (migration 0109)."""
        return any(self.denies_tool(s, t) for s, t in tools)

    # --- drift warnings --------------------------------------------------

    def warnings(self) -> list[ProfileWarning]:
        """An empty whitelist-mode server list, then tool
        entries that do not resolve against the current manifest (deny
        entries first, then allow entries; each by server id then tool
        name)."""
        out: list[ProfileWarning] = []
        if self.restrict_servers and not self.server_allow:
            out.append(ProfileWarning("allow_list_empty", list_kind="servers"))
        for server_id, tool in sorted(self.tool_deny, key=lambda r: (str(r[0]), r[1])):
            if tool not in self.manifests.get(server_id, frozenset()):
                out.append(ProfileWarning("unresolvable_deny", server_id, tool))
        for server_id in sorted(self.tool_allow, key=str):
            manifest = self.manifests.get(server_id, frozenset())
            for tool in sorted(self.tool_allow[server_id]):
                if tool not in manifest:
                    out.append(ProfileWarning("allow_not_in_manifest", server_id, tool))
        return out
