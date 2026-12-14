"""An automation's AI steps under the persona they run as — the db-layer reads every
surface shares:

- **The pair check** (``persona_skill_misses``, rendered as 422 issues by
  ``persona_skill_issues``): an instance of an admin blueprint runs each AI
  step as the persona through which its owner reaches the blueprint, so
  EVERY persona the blueprint is attached to (``persona_automations``) must
  offer each ``library_skill`` step's skill (``persona_skills``). Read by
  the graph save/validate and the publish (``automation_blueprints_admin``)
  and by the attach (``personas.attach_automation_to_persona``) — one
  predicate, so they can never disagree. The run itself re-checks the pair
  for the owner's persona (``backend.rbac.enforce.
  check_persona_skill_dispatchable``).

- **The readiness** (``persona_skill_readiness``;
  a permanent health marker): the same pair check over a stored
  blueprint — the admin's "Needs attention" band. Migration 0118 switched
  every admin blueprint to persona runs without checking, and a skill can
  leave a persona after the fact, so a blueprint can still miss it; a run
  reaching it through a missing persona refuses at run start.

- **The write preview** (``write_preview_by_block``): which tools an AI step
  could call that the read-only autonomy ceiling blocks —
  ``AutomationStepOut.blocked_write_tools``. The step's skill's declared
  tools (``source_skill_id`` and ``required_skill_id``: a declared row
  whose ``mutating`` is not ``False``), plus — for an ``action/ai_step``
  block — the tools the persona(s) it runs as attach (``persona_servers``;
  NULL through the current manifest, a list intersected with it) that
  ``infer_mutating`` does not classify read-only (``is not False`` — the
  ceiling's own fail-safe rule). The caller picks the personas per block:
  the run persona for an employee, every attached persona for the admin
  composer (the worst case, each named).

A preview, never a gate: the per-call chokepoint and the ceiling are the
boundary. Nothing here opens a session.
"""

from __future__ import annotations

from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.constants import AiStepSource, AutomationBlockKind, AutomationBlockSubtype
from backend.db.models.automations import AutomationBlock
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.personas import Persona, PersonaAutomation, PersonaServer, PersonaSkill
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.schemas.automation_blueprints_admin import (
    PersonaSkillReadiness,
    PersonaSkillReadinessIssue,
)
from backend.schemas.automations import BlockedWriteTool, GraphValidationIssue

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: Stable machine code of the pair-check refusal (a ``GraphValidationIssue``
#: code, and the run-time refusal reason — ``PersonaDoesNotOfferSkillError``).
PERSONA_DOES_NOT_OFFER_SKILL = "persona_does_not_offer_skill"


@dataclass(frozen=True)
class StepRef:
    """The three facts the pair check needs about a step."""

    step_id: UUID
    block_id: UUID
    position: int


def is_ai_step(block: AutomationBlock) -> bool:
    return (
        block.kind == AutomationBlockKind.ACTION.value
        and block.subtype == AutomationBlockSubtype.AI_STEP.value
    )


async def attached_personas(db: AsyncSession, blueprint_id: UUID) -> list[tuple[UUID, str]]:
    """``(id, name)`` of every persona *blueprint_id* is attached to
    (``persona_automations``), in picker order (``created_at, id``) —
    enabled or not: an admin's attachment is a standing offer. One
    blueprint's form of ``attached_personas_batch``."""
    return (await attached_personas_batch(db, [blueprint_id]))[blueprint_id]


async def attached_personas_batch(
    db: AsyncSession, blueprint_ids: Collection[UUID]
) -> dict[UUID, list[tuple[UUID, str]]]:
    """``attached_personas`` for many blueprints in one statement — every
    id in *blueprint_ids* is a key (an empty list when attached to no
    persona)."""
    out: dict[UUID, list[tuple[UUID, str]]] = {bid: [] for bid in blueprint_ids}
    if not out:
        return out
    result = await db.execute(
        select(PersonaAutomation.automation_id, Persona.id, Persona.name)
        .join(PersonaAutomation, PersonaAutomation.persona_id == Persona.id)
        .where(PersonaAutomation.automation_id.in_(list(out)))
        .order_by(Persona.created_at, Persona.id)
    )
    for bid, pid, name in result.all():
        out[bid].append((pid, name))
    return out


@dataclass(frozen=True)
class PersonaSkillMiss:
    """One (persona, step) pair the pair check refuses: a ``library_skill``
    AI step whose skill the persona does not offer."""

    persona_id: UUID
    persona_name: str
    step: StepRef
    block_name: str
    skill_id: UUID
    skill_name: str


async def persona_skill_misses(
    db: AsyncSession,
    *,
    steps: Sequence[StepRef],
    personas: Sequence[tuple[UUID, str]],
) -> list[PersonaSkillMiss]:
    """The pair check's misses, persona by persona (picker order), step by
    step (position) — empty when every persona offers every ``library_skill``
    step's skill, or there is nothing to check. ``persona_skill_issues`` (the
    422s) and ``persona_skill_readiness`` (the "Needs attention" band) both
    read this, so the two can never disagree. One blueprint's form of
    ``persona_skill_misses_batch``."""
    return (await persona_skill_misses_batch(db, [(None, steps, personas)]))[None]


async def persona_skill_misses_batch(
    db: AsyncSession,
    items: Sequence[tuple[Hashable, Sequence[StepRef], Sequence[tuple[UUID, str]]]],
) -> dict[Hashable, list[PersonaSkillMiss]]:
    """``persona_skill_misses`` for several (key, steps, personas) at once —
    three statements at most, whatever the number of items (the blueprint
    list's readiness)."""
    out: dict[Hashable, list[PersonaSkillMiss]] = {key: [] for key, _, _ in items}
    live = [(key, steps, personas) for key, steps, personas in items if steps and personas]
    if not live:
        return out
    blocks = await _blocks(db, {s.block_id for _, steps, _ in live for s in steps})
    pinned_by_key: dict[Hashable, list[tuple[StepRef, AutomationBlock]]] = {
        key: [
            (s, blocks[s.block_id])
            for s in sorted(steps, key=lambda s: (s.position, str(s.step_id)))
            if s.block_id in blocks
            and is_ai_step(blocks[s.block_id])
            and blocks[s.block_id].source == AiStepSource.LIBRARY_SKILL.value
            and blocks[s.block_id].source_skill_id is not None
        ]
        for key, steps, _ in live
    }
    skill_ids = {b.source_skill_id for pinned in pinned_by_key.values() for _, b in pinned}
    if not skill_ids:
        return out
    persona_ids = {pid for _, _, personas in live for pid, _ in personas}
    offered = {
        (pid, sid)
        for pid, sid in (
            await db.execute(
                select(PersonaSkill.persona_id, PersonaSkill.skill_id).where(
                    PersonaSkill.persona_id.in_(persona_ids), PersonaSkill.skill_id.in_(skill_ids)
                )
            )
        ).all()
    }
    labels = dict(
        (
            await db.execute(select(Skill.id, Skill.display_name).where(Skill.id.in_(skill_ids)))
        ).all()
    )
    for key, _steps, personas in live:
        out[key] = [
            PersonaSkillMiss(
                persona_id=persona_id,
                persona_name=persona_name,
                step=step,
                block_name=block.display_name,
                skill_id=block.source_skill_id,
                skill_name=labels.get(block.source_skill_id, str(block.source_skill_id)),
            )
            for persona_id, persona_name in personas
            for step, block in pinned_by_key[key]
            if (persona_id, block.source_skill_id) not in offered
        ]
    return out


async def persona_skill_issues(
    db: AsyncSession,
    *,
    steps: Sequence[StepRef],
    personas: Sequence[tuple[UUID, str]],
) -> list[GraphValidationIssue]:
    """One ``persona_does_not_offer_skill`` issue per (persona, step) pair
    where a ``library_skill`` AI step's skill is not offered by the persona
    — naming the step (position and block) and the skill. Empty when every
    persona offers every step's skill, or there is nothing to check."""
    return [
        GraphValidationIssue(
            code=PERSONA_DOES_NOT_OFFER_SKILL,
            message=(
                f"Step {miss.step.position + 1} ({miss.block_name!r}) runs the skill "
                f"{miss.skill_name!r}, which the persona {miss.persona_name!r} does not offer. "
                "Every step runs as the persona through which its user reaches this "
                "blueprint, so every persona it is attached to must offer each step's "
                "skill — add the skill to the persona, or detach the blueprint from it."
            ),
            step_id=miss.step.step_id,
        )
        for miss in await persona_skill_misses(db, steps=steps, personas=personas)
    ]


async def persona_skill_readiness(
    db: AsyncSession, *, blueprint_id: UUID, steps: Sequence[StepRef]
) -> PersonaSkillReadiness:
    """Whether every persona *blueprint_id* is attached to offers every
    ``library_skill`` step's skill (the permanent
    health marker) — the predicate that refuses an
    attach, graph save or publish (``persona_skill_misses``), and the one a
    run re-checks at start for the owner's persona. A blueprint attached to
    no persona, or with no ``library_skill`` step, is ready. One
    blueprint's form of ``persona_skill_readiness_batch``."""
    return (await persona_skill_readiness_batch(db, [(blueprint_id, steps)]))[blueprint_id]


async def persona_skill_readiness_batch(
    db: AsyncSession, blueprints: Sequence[tuple[UUID, Sequence[StepRef]]]
) -> dict[UUID, PersonaSkillReadiness]:
    """``persona_skill_readiness`` for many ``(blueprint_id, steps)`` at
    once — the admin blueprint list's — in four statements at most,
    whatever the number of blueprints: ``attached_personas_batch`` (the
    same query ``attached_personas`` runs), then
    ``persona_skill_misses_batch``."""
    personas_by_blueprint = await attached_personas_batch(db, [bid for bid, _ in blueprints])
    misses = await persona_skill_misses_batch(
        db, [(bid, steps, personas_by_blueprint[bid]) for bid, steps in blueprints]
    )
    return {
        bid: PersonaSkillReadiness(
            ready=not misses[bid],
            issues=[
                PersonaSkillReadinessIssue(
                    persona_id=miss.persona_id,
                    persona_name=miss.persona_name,
                    step_id=miss.step.step_id,
                    step_position=miss.step.position,
                    block_name=miss.block_name,
                    skill_id=miss.skill_id,
                    skill_name=miss.skill_name,
                    message=(
                        f"{miss.persona_name} does not offer {miss.skill_name} "
                        f"(step {miss.step.position + 1}, {miss.block_name})"
                    ),
                )
                for miss in misses[bid]
            ],
        )
        for bid, _steps in blueprints
    }


async def _blocks(db: AsyncSession, block_ids: Collection[UUID]) -> dict[UUID, AutomationBlock]:
    if not block_ids:
        return {}
    result = await db.execute(select(AutomationBlock).where(AutomationBlock.id.in_(block_ids)))
    return {b.id: b for b in result.scalars().all()}


async def _declared_by_skill(
    db: AsyncSession, skill_ids: Collection[UUID]
) -> dict[UUID, list[tuple[UUID, str, str, bool]]]:
    """``{skill_id: [(server_id, server_name, tool, blocked)]}`` — every
    declared row; ``blocked`` when its ``mutating`` is not ``False`` (an
    override of True, or none): exactly the rows the ceiling refuses under
    ``read_only``. One statement."""
    out: dict[UUID, list[tuple[UUID, str, str, bool]]] = {sid: [] for sid in skill_ids}
    if not skill_ids:
        return out
    result = await db.execute(
        select(
            SkillTool.skill_id,
            SkillTool.mcp_server_id,
            McpServer.display_name,
            SkillTool.mcp_tool,
            SkillTool.mutating,
        )
        .join(McpServer, McpServer.id == SkillTool.mcp_server_id)
        .where(SkillTool.skill_id.in_(set(skill_ids)))
        .order_by(SkillTool.created_at, SkillTool.id)
    )
    for skill_id, server_id, server_name, tool, mutating in result.all():
        out[skill_id].append((server_id, server_name, tool, mutating is not False))
    return out


async def _attached_blocked_by_persona(
    db: AsyncSession, persona_ids: Collection[UUID]
) -> dict[UUID, list[tuple[UUID, str, str]]]:
    """``{persona_id: [(server_id, server_name, tool)]}`` — the tools each
    persona attaches on an ENABLED server (``tool_names`` NULL through the
    current manifest, a list intersected with it — what its subagent would
    register) that ``infer_mutating`` does not classify read-only. Sorted
    by server display name, then tool."""
    out: dict[UUID, list[tuple[UUID, str, str]]] = {pid: [] for pid in persona_ids}
    if not persona_ids:
        return out
    rows = (
        await db.execute(
            select(PersonaServer.persona_id, McpServer, PersonaServer.tool_names)
            .join(McpServer, McpServer.id == PersonaServer.mcp_server_id)
            .where(PersonaServer.persona_id.in_(set(persona_ids)), McpServer.enabled.is_(True))
        )
    ).all()
    manifests: dict[UUID, frozenset[str]] = {}
    mutating: dict[tuple[UUID, str], bool | None] = {}
    for persona_id, server, names in rows:
        if server.id not in manifests:
            manifests[server.id] = frozenset(await resolve_server_tools(db, server))
        tools = manifests[server.id] if names is None else frozenset(names) & manifests[server.id]
        for tool in sorted(tools):
            if (server.id, tool) not in mutating:
                mutating[(server.id, tool)] = await infer_mutating(db, server.id, tool)
            if mutating[(server.id, tool)] is not False:
                out[persona_id].append((server.id, server.display_name, tool))
    for blocked in out.values():
        blocked.sort(key=lambda t: (t[1], t[2]))
    return out


def _preview_skill_ids(block: AutomationBlock) -> list[UUID]:
    """The skills whose declared tools a block's step counts: the skill a
    ``library_skill`` AI step DISPATCHES (``source_skill_id`` — what the
    run registers and the ceiling checks), then ``required_skill_id`` (the
    legacy predicate's column, kept so a visibility-gated block reads as
    before). Usually one and the same skill."""
    ids: list[UUID] = []
    if (
        is_ai_step(block)
        and block.source == AiStepSource.LIBRARY_SKILL.value
        and block.source_skill_id is not None
    ):
        ids.append(block.source_skill_id)
    if block.required_skill_id is not None and block.required_skill_id not in ids:
        ids.append(block.required_skill_id)
    return ids


async def write_preview_by_block(
    db: AsyncSession,
    blocks: Iterable[AutomationBlock],
    *,
    personas: Sequence[tuple[UUID, str]] = (),
    personas_by_block: Mapping[UUID, Sequence[tuple[UUID, str]]] | None = None,
) -> dict[UUID, list[BlockedWriteTool]]:
    """``{block_id: [BlockedWriteTool]}`` for *blocks* — the tools each
    block's step could call that the read-only ceiling blocks (module
    docstring). The declared side reads the dispatched skill
    (``source_skill_id``) and ``required_skill_id`` (``_preview_skill_ids``).
    The persona(s) an ``action/ai_step`` block's step runs as — *personas*
    for every block (an admin blueprint's), or *personas_by_block* per
    block (an employee's own automation, whose step runs as the first
    persona offering ITS skill), empty when unknown (the block catalogue) —
    add their attached tools (``via=persona``, named) after the declared
    ones (``via=skill``); a pair the skill also declares is the skill's —
    its own row decides, as at dispatch. A block blocking nothing is absent
    — callers default to an empty list."""
    block_list = list(blocks)
    per_block = personas_by_block or {}
    declared, attached = await _preview_inputs(
        db,
        block_list,
        {pid for pid, _ in personas} | {pid for ps in per_block.values() for pid, _ in ps},
    )
    out: dict[UUID, list[BlockedWriteTool]] = {}
    for block in block_list:
        entries = _block_preview(block, declared, attached, per_block.get(block.id, personas))
        if entries:
            out[block.id] = entries
    return out


async def write_preview_by_blueprint(
    db: AsyncSession,
    blocks_by_blueprint: Mapping[UUID, Sequence[AutomationBlock]],
    persona_by_blueprint: Mapping[UUID, tuple[UUID, str]],
) -> dict[UUID, dict[UUID, list[BlockedWriteTool]]]:
    """``write_preview_by_block`` for a page of blueprints at once (the
    employee blueprint listing): each blueprint's blocks under
    ITS run persona (*persona_by_blueprint*; absent — the caller reaches it
    through no persona — the declared side only). The same statements as
    one ``write_preview_by_block`` call, whatever the number of blueprints
    or of distinct run personas."""
    unique_blocks = {b.id: b for blocks in blocks_by_blueprint.values() for b in blocks}
    declared, attached = await _preview_inputs(
        db, list(unique_blocks.values()), {pid for pid, _ in persona_by_blueprint.values()}
    )
    out: dict[UUID, dict[UUID, list[BlockedWriteTool]]] = {}
    for bid, blocks in blocks_by_blueprint.items():
        personas = [persona_by_blueprint[bid]] if bid in persona_by_blueprint else []
        out[bid] = {}
        for block in blocks:
            entries = _block_preview(block, declared, attached, personas)
            if entries:
                out[bid][block.id] = entries
    return out


async def _preview_inputs(
    db: AsyncSession, blocks: Sequence[AutomationBlock], persona_ids: Collection[UUID]
) -> tuple[dict[UUID, list[tuple[UUID, str, str, bool]]], dict[UUID, list[tuple[UUID, str, str]]]]:
    """The two reads every preview composes from: each block skill's
    declared rows and each persona's attached blocked tools."""
    declared = await _declared_by_skill(db, {sid for b in blocks for sid in _preview_skill_ids(b)})
    attached = await _attached_blocked_by_persona(db, persona_ids)
    return declared, attached


def _block_preview(
    block: AutomationBlock,
    declared: Mapping[UUID, list[tuple[UUID, str, str, bool]]],
    attached: Mapping[UUID, list[tuple[UUID, str, str]]],
    personas: Sequence[tuple[UUID, str]],
) -> list[BlockedWriteTool]:
    entries: list[BlockedWriteTool] = []
    seen: set[tuple[UUID, str]] = set()
    for skill_id in _preview_skill_ids(block):
        for server_id, server_name, tool, blocked in declared.get(skill_id, []):
            # A pair the skill declares runs as the skill's (its own
            # override decides), never as the persona's.
            if (server_id, tool) in seen:
                continue
            seen.add((server_id, tool))
            if blocked:
                entries.append(
                    BlockedWriteTool(
                        server=server_name, tool=tool, via="skill", mcp_server_id=server_id
                    )
                )
    if is_ai_step(block):
        for persona_id, persona_name in personas:
            for server_id, server_name, tool in attached.get(persona_id, []):
                if (server_id, tool) in seen:
                    continue
                entries.append(
                    BlockedWriteTool(
                        server=server_name,
                        tool=tool,
                        via="persona",
                        persona_name=persona_name,
                        mcp_server_id=server_id,
                    )
                )
    return entries


async def personal_step_write_preview(
    db: AsyncSession, steps: Iterable[tuple[UUID, UUID]], persona: tuple[UUID, str]
) -> dict[UUID, list[BlockedWriteTool]]:
    """``{step_id: [BlockedWriteTool]}`` for personal-skill steps — *steps*
    is ``(step_id, personal_skill_id)`` pairs, *persona* the automation's own
    ``(id, name)``. A personal-skill step runs UNRESTRICTED (no
    read-only ceiling: chat's write rules, narrowed by the owner's security
    profile and the per-call gate) with the persona's attached tools ∪ the
    skill's declared tools, so these are not tools a ceiling will block but
    everything the step may use to change things: the step's own skill's
    declared tools that can write (``mutating`` not ``False``, ``via=skill``)
    and the persona's attached tools ``infer_mutating`` does not classify
    read-only (``via=persona``, named; a pair the skill also declares is the
    skill's). Keyed per step because every personal step shares one generic
    block. A step with no write-capable tool is absent."""
    pairs = list(steps)
    declared = await _declared_by_skill(db, {skill_id for _step, skill_id in pairs})
    attached = (await _attached_blocked_by_persona(db, {persona[0]})).get(persona[0], [])
    out: dict[UUID, list[BlockedWriteTool]] = {}
    for step_id, skill_id in pairs:
        entries: list[BlockedWriteTool] = []
        seen: set[tuple[UUID, str]] = set()
        for server_id, server_name, tool, writes in declared.get(skill_id, []):
            seen.add((server_id, tool))
            if writes:
                entries.append(
                    BlockedWriteTool(
                        server=server_name, tool=tool, via="skill", mcp_server_id=server_id
                    )
                )
        for server_id, server_name, tool in attached:
            if (server_id, tool) in seen:
                continue
            entries.append(
                BlockedWriteTool(
                    server=server_name,
                    tool=tool,
                    via="persona",
                    persona_name=persona[1],
                    mcp_server_id=server_id,
                )
            )
        if entries:
            out[step_id] = entries
    return out
