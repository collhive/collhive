"""Access enforcement — THE SINGLE GATE:

    a user reaches a skill (and one of its tools)  iff
      1. a persona the user is connected to (``user_personas``) offers it
         (``persona_skills``), the skill is enabled, and that persona is
         enabled (``personas.enabled``) — the persona-keyed predicate; a PERSONAL skill
         (``skills.owner_user_id``/``owner_persona_id``,
         it has no ``persona_skills`` row) is reached by its
         OWNER only, and only while they reach its home persona (connected
         and enabled) — otherwise it is dormant; AND
      2. for each (server, tool) being checked, the user's security
         profile, if any, denies neither the server nor the tool, with
         allow lists as whitelists and strict against manifest drift
         (``backend.rbac.profile_rules``). A profile never denies a skill
         as such (maintainer, 2026-09-24, on migration 0109 dropped
         the skill list): at the skill level (``tools=()``) only half 1
         applies.

A user with no profile gets (1) only — a profile only narrows. Deny wins.
There are no role grants (``roles`` and
``role_skill_assignments`` were dropped); there are no skill groups either (dropped,
with ``skills.role_grant_opt_in``).
Admins are users here: ``users.role = 'admin'`` opens the portal, it never
exempts its holder from their own profile.

``check_access`` is the gate with an explicit ``tools`` argument; the older
names keep their call sites and are defined in terms of it:

  - ``check_skill_access`` — skill level (``tools=()``); the access chokepoint
    (``backend/agents/groups/base.py``) calls ``check_access`` with the ONE
    tool being called, before every tool invocation;
  - the listings (``get_accessible_offers``/``get_accessible_skills``, and
    so ``GET /api/skills``, ``GET /api/personas``' counts, the Workforce
    panel, the routing choice set and the consult targets) are the persona
    half; ``denied_tools_by_skill`` gives the ``restricted`` marker and the
    tools the subagent omits, and ``unavailable_tools_by_skill``
    (the tools the user's own credential cannot see; not a gate) adds to
    both;
  - ``check_skill_dispatchable``(``_batch``) — automation enable-time and
    visibility, skill level: the pinned run's tool calls go through the
    chokepoint like chat's; ``check_persona_skill_dispatchable`` is its pair form — ONE persona
    offers the skill — for an
    admin blueprint, whose steps run as the persona offering it;
  - ``attached_tools_for_user`` — the tools the
    user's connected personas attach (``persona_servers``);
    ``attached_tools_for_persona`` is the one-persona form
    a persona's subagent registers;
  - ``check_tool_access`` — the gate for a tool a persona
    calls on its own: the persona is connected and usable, it attaches the
    tool (or the invoked skill it offers declares it), and the profile
    denies neither the server nor the tool. The access chokepoint calls it
    for persona-attached tools and ``check_access`` for a skill's declared
    ones.

This module stays db-taking on purpose: ``check_access`` runs before EVERY
tool dispatch on the turn's own session and may not open one of its own
(see docs/claude-roles/CLAUDE-CODER.md's no-own-session section). The queries live in
``backend/services/_rbac_enforce.py``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from backend.rbac.profile_rules import ProfileRules, ToolRef
from backend.services import _rbac_enforce

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import Skill
    from backend.db.models.personas import Persona


@dataclass(frozen=True)
class AccessDecision:
    """The gate's answer. ``denied_by`` says which half refused — ``persona``
    (no connected, enabled persona offers the enabled skill) or ``profile``
    (the user's security profile denies a server or a tool being checked);
    ``profile_name`` is set on a profile refusal so a caller may name it.
    Truthy iff allowed."""

    allowed: bool
    denied_by: Literal["persona", "profile"] | None = None
    profile_name: str | None = None

    def __bool__(self) -> bool:
        return self.allowed


_ALLOWED = AccessDecision(True)
_NO_PERSONA = AccessDecision(False, "persona")


def _profile_denied(rules: ProfileRules) -> AccessDecision:
    return AccessDecision(False, "profile", rules.profile_name)


async def _persona_offers(user_id: UUID, skill_id: UUID, db: AsyncSession) -> list[Persona]:
    """The half: connected, enabled personas offering the enabled skill —
    for a personal skill only its owner's home persona."""
    offers = await _rbac_enforce.connected_offers_for_skills(db, user_id, [skill_id])
    return [persona for _skill, persona in offers]


async def get_profile_rules(user_id: UUID, db: AsyncSession) -> ProfileRules | None:
    """*user_id*'s security profile, or ``None`` (no profile — nothing
    narrowed). Read fresh on every call."""
    return await _rbac_enforce.load_profile_rules(db, user_id)


async def check_access(
    user_id: UUID, skill_id: UUID, db: AsyncSession, *, tools: Collection[ToolRef]
) -> AccessDecision:
    """THE gate: the persona predicate AND, for each ``(mcp_server_id,
    mcp_tool)`` in *tools*, the profile denies neither the server nor the
    tool. *tools* is required so every caller states what it checks: ``()``
    for the skill alone (the persona half only — a profile has no skill
    list), the one tool being called at the access chokepoint."""
    if not await _persona_offers(user_id, skill_id, db):
        return _NO_PERSONA
    if not tools:
        return _ALLOWED
    rules = await get_profile_rules(user_id, db)
    if rules is not None and rules.denies_any(tools):
        return _profile_denied(rules)
    return _ALLOWED


async def check_skill_access(user_id: UUID, skill_id: UUID, db: AsyncSession) -> bool:
    """Skill-level gate: a connected, usable persona offers the enabled
    skill. The profile only ever narrows the tools (``check_access`` with
    the tool being called)."""
    return (await check_access(user_id, skill_id, db, tools=())).allowed


async def connected_personas_offering(
    user_id: UUID, skill_id: UUID, db: AsyncSession
) -> list[Persona]:
    """The connected, enabled personas of *user_id* that offer *skill_id*,
    in picker order — empty exactly when ``check_skill_access`` is False.

    Used where the caller needs to know WHICH persona grants the skill —
    the ``consult_persona`` guard runs the nested skill under one of them.
    """
    return await _persona_offers(user_id, skill_id, db)


# ---------------------------------------------------------------------------
# Bulk access helpers — used by employee-facing list endpoints
# ---------------------------------------------------------------------------


async def get_accessible_offers(user_id: UUID, db: AsyncSession) -> list[tuple[Skill, Persona]]:
    """Every ``(skill, persona)`` offer *user_id* can reach, persona-first
    — a skill offered by two connected personas appears once per persona.
    Backs
    ``EmployeeSkill.persona_ids``, the Workforce panel, the persona
    ``skill_count`` and the consult targets."""
    return await _rbac_enforce.connected_offers(db, user_id)


async def get_accessible_skills(user_id: UUID, db: AsyncSession) -> list[Skill]:
    """Every skill *user_id* can reach, each once — the listing twin of
    ``check_skill_access`` (listing is exactly the set dispatch
    passes). Already excludes a disabled skill, a skill offered only by a
    disabled persona, another user's personal skill and a personal skill whose
    home persona the user no longer reaches
    ("listing matches dispatch on the enabled axis")."""
    seen: set[UUID] = set()
    skills: list[Skill] = []
    for skill, _persona in await get_accessible_offers(user_id, db):
        if skill.id in seen:
            continue
        seen.add(skill.id)
        skills.append(skill)
    return skills


async def denied_tools_by_skill(
    user_id: UUID, skill_ids: Iterable[UUID], db: AsyncSession
) -> dict[UUID, frozenset[ToolRef]]:
    """For each skill, the declared ``(mcp_server_id, mcp_tool)`` pairs the
    user's profile denies (empty with no profile) — the listings'
    ``restricted`` marker and the tools a subagent does not offer the
    model. Says nothing about the persona half; pair it with a listing
    that already applied it."""
    ids = list(dict.fromkeys(skill_ids))
    empty: dict[UUID, frozenset[ToolRef]] = dict.fromkeys(ids, frozenset())
    if not ids:
        return empty
    rules = await get_profile_rules(user_id, db)
    if rules is None:
        return empty
    declared = await _rbac_enforce.declared_tool_pairs(db, ids)
    return {sid: rules.denied_tools(declared.get(sid, [])) for sid in ids}


async def unavailable_tools_by_skill(
    user_id: UUID, skill_ids: Iterable[UUID], db: AsyncSession
) -> dict[UUID, frozenset[ToolRef]]:
    """For each skill, the declared ``(mcp_server_id, mcp_tool)`` pairs the
    user's OWN credential cannot see: on a per-user static
    server for which the user has a tool view (``user_mcp_tool_views``), the
    declared tools not in that view. No view → nothing unavailable (the
    upstream decides, as before); a view on a server that is no longer
    per-user static is ignored.

    NOT part of the gate: the view is not a grant or a refusal by CollHive,
    only a reflection of what the upstream will accept, so ``check_access``
    never reads it. It narrows the offer — the subagent does not register
    these tools — and marks the skill ``restricted`` in listings, next to
    ``denied_tools_by_skill``. Two statements for the whole batch."""
    ids = list(dict.fromkeys(skill_ids))
    empty: dict[UUID, frozenset[ToolRef]] = dict.fromkeys(ids, frozenset())
    if not ids:
        return empty
    declared = await _rbac_enforce.declared_tool_pairs(db, ids)
    server_ids = {server_id for pairs in declared.values() for server_id, _tool in pairs}
    views = await _rbac_enforce.per_user_tool_views(db, user_id, server_ids)
    if not views:
        return empty
    return {
        sid: frozenset(
            (server_id, tool)
            for server_id, tool in declared.get(sid, [])
            if server_id in views and tool not in views[server_id]
        )
        for sid in ids
    }


async def check_skill_dispatchable(user_id: UUID, skill_id: UUID, db: AsyncSession) -> bool:
    """True iff *user_id* could actually invoke *skill_id* — the skill-level
    gate, under the name its visibility-filter and enable-time callers
    (``backend/services/automations.py``, ``automation_blueprints.py``,
    ``automation_graph.py``, ``_automations_shared.py``) already use. The
    per-tool half is enforced on each call at the chokepoint, exactly as in
    chat."""
    return await check_skill_access(user_id, skill_id, db)


async def check_persona_skill_dispatchable(
    user_id: UUID, persona_id: UUID, skill_id: UUID, db: AsyncSession
) -> bool:
    """The pair form of ``check_skill_dispatchable``: True iff *user_id* is connected to
    *persona_id* and may use it
    (enabled) AND that persona offers the enabled *skill_id* (a personal
    skill: its home persona, to its owner only) — "persona P
    invokes skill S" is something the user could do in chat. An automation
    step of an admin blueprint runs
    under exactly one persona (the one through which its owner reaches the
    blueprint), so the skill must be offered by THAT persona, not by any
    persona the owner is connected to. The
    per-tool half (``check_access`` for the skill's tools,
    ``check_tool_access`` for the persona's) is enforced on each call."""
    if await _rbac_enforce.connected_usable_persona(db, user_id, persona_id) is None:
        return False
    return await _rbac_enforce.persona_offers_enabled_skill(db, user_id, persona_id, skill_id)


async def check_skills_dispatchable_batch(
    user_id: UUID, skill_ids: Collection[UUID], db: AsyncSession
) -> dict[UUID, bool]:
    """Batched twin of ``check_skill_dispatchable`` — one offers statement
    for a whole set of skill ids. Covers every id in
    *skill_ids*; an unknown id reads False."""
    result: dict[UUID, bool] = dict.fromkeys(skill_ids, False)
    for skill, _persona in await _rbac_enforce.connected_offers_for_skills(db, user_id, skill_ids):
        result[skill.id] = True
    return result


async def attached_tools_for_user(user_id: UUID, db: AsyncSession) -> dict[UUID, set[str]]:
    """``{mcp_server_id: tool names}`` the personas *user_id* is connected
    to attach — the read the dispatch
    keys on. Connected, usable personas only (enabled), their ``persona_servers`` rows on
    ENABLED servers; ``tool_names`` NULL expands to the server's CURRENT
    manifest, a list is intersected with it (strict against drift — a name
    that left the manifest is not offered). Two personas attaching one
    server union. A server whose attachment reaches no tool today is absent.

    NOT the gate: the user's security profile is not applied here — the
    #access chokepoint applies it per call. Dispatch reads the persona-scoped
    ``attached_tools_for_persona``; this union is the user-wide view."""
    return await _expand_attachments(await _rbac_enforce.connected_persona_servers(db, user_id), db)


async def _expand_attachments(
    rows: list[tuple[UUID, list[str] | None]], db: AsyncSession
) -> dict[UUID, set[str]]:
    """``persona_servers`` rows -> ``{mcp_server_id: tool names}``: NULL
    expands to the server's CURRENT manifest, a list is intersected with it
    (strict against drift). A server whose attachment reaches no tool today
    is absent."""
    if not rows:
        return {}
    manifests = await _rbac_enforce.current_manifest_names(db, {sid for sid, _ in rows})
    out: dict[UUID, set[str]] = {}
    for server_id, names in rows:
        manifest = manifests.get(server_id, frozenset())
        tools = set(manifest) if names is None else set(names) & manifest
        if tools:
            out.setdefault(server_id, set()).update(tools)
    return out


async def attached_tools_for_persona(
    user_id: UUID, persona_id: UUID, db: AsyncSession
) -> dict[UUID, set[str]]:
    """``{mcp_server_id: tool names}`` that ONE persona attaches, for
    *user_id* — the persona-scoped sibling
    of ``attached_tools_for_user`` and what a persona's subagent registers.
    Empty unless *user_id* is connected to the persona and may use it
    (enabled). Enabled servers only;
    ``tool_names`` NULL follows the current manifest, a list is intersected
    with it.

    Not the gate and not narrowed: the user's security profile and their
    own per-user tool view are applied by the caller — the subagent
    omits what either removes, and the chokepoint re-checks the profile on
    every call (``check_tool_access``)."""
    if await _rbac_enforce.connected_usable_persona(db, user_id, persona_id) is None:
        return {}
    return await _expand_attachments(await _rbac_enforce.persona_server_rows(db, persona_id), db)


async def attached_tools_by_persona(
    persona_ids: Collection[UUID], db: AsyncSession
) -> dict[UUID, dict[UUID, set[str]]]:
    """``attached_tools_for_persona`` for several personas the CALLER has
    already found usable by the user (the Workforce listing passes the
    user's connected personas) — ``{persona_id: {mcp_server_id: tool
    names}}``; one statement for the rows plus one manifest read per
    server, whatever the number of personas."""
    rows_by_persona = await _rbac_enforce.persona_server_rows_for(db, persona_ids)
    all_rows = [row for rows in rows_by_persona.values() for row in rows]
    if not all_rows:
        return {pid: {} for pid in persona_ids}
    manifests = await _rbac_enforce.current_manifest_names(db, {sid for sid, _ in all_rows})
    out: dict[UUID, dict[UUID, set[str]]] = {}
    for persona_id, rows in rows_by_persona.items():
        attached: dict[UUID, set[str]] = {}
        for server_id, names in rows:
            manifest = manifests.get(server_id, frozenset())
            tools = set(manifest) if names is None else set(names) & manifest
            if tools:
                attached.setdefault(server_id, set()).update(tools)
        out[persona_id] = attached
    return out


async def check_tool_access(
    user_id: UUID,
    persona_id: UUID,
    tool: ToolRef,
    db: AsyncSession,
    *,
    skill_id: UUID | None = None,
) -> AccessDecision:
    """THE gate for a tool a persona's subagent calls on its own — the tool-level sibling of
    ``check_access``,
    sharing its profile half:

      1. *persona_id* is connected to *user_id*, enabled and usable by them; AND
      2. the persona attaches the tool (``persona_servers`` on an enabled
         server — ``tool_names`` NULL through the current manifest, or the
         list) — OR *skill_id* is given, the persona offers that enabled
         skill and the skill declares the tool (``skill_tools``); AND
      3. the user's security profile denies neither the server nor the tool.

    ``denied_by`` is ``persona`` when (1) or (2) fails, ``profile`` when (3)
    does. Read fresh on every call — the access chokepoint runs it before
    every persona-direct tool call."""
    if await _rbac_enforce.connected_usable_persona(db, user_id, persona_id) is None:
        return _NO_PERSONA
    server_id, mcp_tool = tool
    attached = await _expand_attachments(
        [
            (sid, names)
            for sid, names in await _rbac_enforce.persona_server_rows(db, persona_id)
            if sid == server_id
        ],
        db,
    )
    reached = mcp_tool in attached.get(server_id, set())
    if not reached and skill_id is not None:
        reached = await _rbac_enforce.persona_offers_enabled_skill(
            db, user_id, persona_id, skill_id
        ) and tool in (await _rbac_enforce.declared_tool_pairs(db, [skill_id])).get(skill_id, [])
    if not reached:
        return _NO_PERSONA
    rules = await get_profile_rules(user_id, db)
    if rules is not None and rules.denies_tool(server_id, mcp_tool):
        return _profile_denied(rules)
    return _ALLOWED


async def denied_tools(
    user_id: UUID, tools: Iterable[ToolRef], db: AsyncSession
) -> frozenset[ToolRef]:
    """The pairs of *tools* the user's security profile denies (empty with
    no profile) — ``denied_tools_by_skill`` for an arbitrary set, e.g. a
    persona's attached tools."""
    pairs = list(tools)
    if not pairs:
        return frozenset()
    rules = await get_profile_rules(user_id, db)
    if rules is None:
        return frozenset()
    return rules.denied_tools(pairs)


async def unavailable_tools(
    user_id: UUID, tools: Iterable[ToolRef], db: AsyncSession
) -> frozenset[ToolRef]:
    """The pairs of *tools* the user's OWN credential cannot see — ``unavailable_tools_by_skill``
    for an arbitrary set, e.g. a
    persona's attached tools (a per-user static server
    attached with ``tool_names`` NULL expands through the SHARED manifest;
    the user's own tool view narrows it). No view -> nothing unavailable.
    Not a gate."""
    pairs = list(tools)
    if not pairs:
        return frozenset()
    views = await _rbac_enforce.per_user_tool_views(db, user_id, {sid for sid, _ in pairs})
    if not views:
        return frozenset()
    return frozenset(
        (server_id, tool)
        for server_id, tool in pairs
        if server_id in views and tool not in views[server_id]
    )


async def get_connected_personas(user_id: UUID, db: AsyncSession) -> list[Persona]:
    """The usable personas *user_id* is connected to (enabled), in picker order."""
    return await _rbac_enforce.connected_enabled_personas(db, user_id)
