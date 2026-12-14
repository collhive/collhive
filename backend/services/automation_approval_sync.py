"""Approvals follow what a step can call (an own automation and an enabled blueprint).

"Editing a step's prompt, skill, persona or tool set clears that step's approvals." Editing
the step itself is ``save_automation_graph`` / ``update_automation`` (an own automation) or the
admin's blueprint edit (``clear_for_blueprint_steps``: every enabler's approvals of an
edited step go). This module covers the edits made elsewhere that change what a step does or
can call, for own automations and for the enablers' instances of admin blueprints alike, each
one set-based (one ``DELETE ... RETURNING`` plus one read for the audit, whatever the number of
steps) and in the caller's transaction:

* ``clear_for_skill_edit`` - the skill a step uses was edited (its instructions or declared
  tools): every approval of every step using it goes, an own automation's or an enabler's
  instance of a blueprint (a personal skill the owner edited, or a shared skill an admin
  edited). The skill is the step's personal skill, or the shared skill its block dispatches
  (``automation_blocks.source_skill_id``).
* ``clear_unreachable`` - a tool left a step's reachable set (a ``persona_servers`` detach or
  ``tool_names`` change): the approval of a tool the step's persona no longer attaches AND the
  step's skill no longer declares goes. For a blueprint's instance steps a tool is unreachable
  when NO persona the blueprint is attached to (``persona_automations``) attaches it and the
  step's skill does not declare it. A tool added back later needs approval again. A server
  deleted cascades by its foreign key.
* ``clear_unreachable_for_blueprint`` - the same test for one blueprint, after a persona was
  detached from it.
* ``clear_for_block`` - an admin edited a block's prompt/config, skill, kind or subtype: every
  approval of every step using it goes (own automations and blueprint instances).
* ``clear_for_blueprint_steps`` - an admin edited these steps of a blueprint (prompt, params,
  skill or block): every enabler's approvals of them go.

Both return the cleared rows; the caller audits them after its commit with ``audit``
(``automation_step_tools_approved`` with ``cleared`` and a ``reason``), one row per automation.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ColumnElement, and_, any_, exists, func, or_, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.configuration import SkillTool
from backend.db.models.personas import PersonaAutomation, PersonaServer
from backend.services.automation_tool_approvals import audit_cleared

REASON_SKILL_EDITED = "skill_edited"
REASON_TOOL_REMOVED = "tool_removed"
REASON_BLUEPRINT_EDITED = "blueprint_edited"
REASON_BLOCK_EDITED = "block_edited"


@dataclass(frozen=True)
class Cleared:
    user_id: UUID
    automation_id: UUID
    step_id: UUID
    mcp_server_id: UUID
    mcp_tool: str


def _step_skill() -> ColumnElement:
    """The skill a step runs: its personal skill, else the shared skill its block dispatches."""
    return func.coalesce(AutomationStep.personal_skill_id, AutomationBlock.source_skill_id)


def _instance_step_ids(*where: ColumnElement):
    """Instance steps (of an own automation or of an enabler's instance of a blueprint)
    matching *where*."""
    return (
        select(AutomationInstanceStep.id)
        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
        .join(AutomationBlock, AutomationBlock.id == AutomationStep.block_id)
        .join(Automation, Automation.id == AutomationStep.automation_id)
        .where(*where)
    )


async def _delete(db: AsyncSession, condition: ColumnElement) -> list[Cleared]:
    rows = (
        await db.execute(
            sa_delete(AutomationStepToolApproval)
            .where(condition)
            .returning(
                AutomationStepToolApproval.instance_step_id,
                AutomationStepToolApproval.mcp_server_id,
                AutomationStepToolApproval.mcp_tool,
            )
        )
    ).all()
    if not rows:
        return []
    ids = {r.instance_step_id for r in rows}
    owners = {
        r.id: r
        for r in (
            await db.execute(
                select(
                    AutomationInstanceStep.id,
                    AutomationStep.id.label("step_id"),
                    Automation.id.label("automation_id"),
                    # The instance's user: the owner of an own automation, the enabler of a
                    # blueprint (``automations.user_id`` is NULL there).
                    AutomationInstance.user_id,
                )
                .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
                .join(Automation, Automation.id == AutomationStep.automation_id)
                .join(
                    AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id
                )
                .where(AutomationInstanceStep.id.in_(ids))
            )
        ).all()
    }
    return [
        Cleared(
            owners[r.instance_step_id].user_id,
            owners[r.instance_step_id].automation_id,
            owners[r.instance_step_id].step_id,
            r.mcp_server_id,
            r.mcp_tool,
        )
        for r in rows
    ]


async def clear_for_skill_edit(db: AsyncSession, skill_id: UUID) -> list[Cleared]:
    """Clear every approval of every step that runs *skill_id* (own automations and
    blueprint instances)."""
    return await _delete(
        db,
        AutomationStepToolApproval.instance_step_id.in_(
            _instance_step_ids(_step_skill() == skill_id)
        ),
    )


async def clear_unreachable(db: AsyncSession, persona_id: UUID) -> list[Cleared]:
    """Clear the approvals of *persona_id*'s own automations for tools no longer reachable:
    neither attached to the persona nor declared by the step's skill. Call after the
    attachment change is flushed (the same transaction)."""
    attached = exists().where(
        PersonaServer.persona_id == persona_id,
        PersonaServer.mcp_server_id == AutomationStepToolApproval.mcp_server_id,
        or_(
            PersonaServer.tool_names.is_(None),
            AutomationStepToolApproval.mcp_tool == any_(PersonaServer.tool_names),
        ),
    )
    step_skill = (
        select(_step_skill())
        .select_from(AutomationInstanceStep)
        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
        .join(AutomationBlock, AutomationBlock.id == AutomationStep.block_id)
        .where(AutomationInstanceStep.id == AutomationStepToolApproval.instance_step_id)
        .correlate(AutomationStepToolApproval)
        .scalar_subquery()
    )
    declared = exists().where(
        SkillTool.skill_id == step_skill,
        SkillTool.mcp_server_id == AutomationStepToolApproval.mcp_server_id,
        SkillTool.mcp_tool == AutomationStepToolApproval.mcp_tool,
    )
    steps_of_persona = _instance_step_ids(Automation.persona_id == persona_id)
    cleared = await _delete(
        db,
        and_(
            AutomationStepToolApproval.instance_step_id.in_(steps_of_persona),
            ~attached,
            ~declared,
        ),
    )
    # A blueprint's instance steps: unreachable only when NO persona the blueprint is attached
    # to still reaches the tool, so this persona losing it matters only for blueprints attached
    # to it.
    blueprints_of_persona = select(PersonaAutomation.automation_id).where(
        PersonaAutomation.persona_id == persona_id
    )
    return cleared + await _clear_unreachable_blueprint_steps(
        db, Automation.id.in_(blueprints_of_persona)
    )


async def clear_unreachable_for_blueprint(db: AsyncSession, blueprint_id: UUID) -> list[Cleared]:
    """Clear the approvals of the enablers' instances of *blueprint_id* for tools no persona
    the blueprint is attached to reaches any more and the step's skill does not declare: call
    after a persona was detached from it (``persona_automations``), once the delete is
    flushed."""
    return await _clear_unreachable_blueprint_steps(db, Automation.id == blueprint_id)


async def _clear_unreachable_blueprint_steps(
    db: AsyncSession, blueprint_filter: ColumnElement
) -> list[Cleared]:
    step_automation = (
        select(AutomationStep.automation_id)
        .select_from(AutomationInstanceStep)
        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
        .where(AutomationInstanceStep.id == AutomationStepToolApproval.instance_step_id)
        .correlate(AutomationStepToolApproval)
        .scalar_subquery()
    )
    attached_any = exists().where(
        PersonaAutomation.automation_id == step_automation,
        PersonaServer.persona_id == PersonaAutomation.persona_id,
        PersonaServer.mcp_server_id == AutomationStepToolApproval.mcp_server_id,
        or_(
            PersonaServer.tool_names.is_(None),
            AutomationStepToolApproval.mcp_tool == any_(PersonaServer.tool_names),
        ),
    )
    step_skill = (
        select(_step_skill())
        .select_from(AutomationInstanceStep)
        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
        .join(AutomationBlock, AutomationBlock.id == AutomationStep.block_id)
        .where(AutomationInstanceStep.id == AutomationStepToolApproval.instance_step_id)
        .correlate(AutomationStepToolApproval)
        .scalar_subquery()
    )
    declared = exists().where(
        SkillTool.skill_id == step_skill,
        SkillTool.mcp_server_id == AutomationStepToolApproval.mcp_server_id,
        SkillTool.mcp_tool == AutomationStepToolApproval.mcp_tool,
    )
    blueprint_steps = _instance_step_ids(Automation.user_id.is_(None), blueprint_filter)
    return await _delete(
        db,
        and_(
            AutomationStepToolApproval.instance_step_id.in_(blueprint_steps),
            ~attached_any,
            ~declared,
        ),
    )


async def clear_for_block(db: AsyncSession, block_id: UUID) -> list[Cleared]:
    """Clear every approval of every step that uses the block *block_id* (an admin changed what
    the block does - its prompt/config, skill, kind or subtype): own automations and
    blueprint instances alike. Set-based, in the caller's transaction; audit with
    ``audit(..., reason=REASON_BLOCK_EDITED)``."""
    return await _delete(
        db,
        AutomationStepToolApproval.instance_step_id.in_(
            _instance_step_ids(AutomationStep.block_id == block_id)
        ),
    )


async def clear_for_blueprint_steps(db: AsyncSession, step_ids: Collection[UUID]) -> list[Cleared]:
    """Clear EVERY enabler's approvals of the given blueprint steps: an admin
    edited them. Set-based, in the caller's transaction; the caller audits after its commit
    (``audit(..., reason=REASON_BLUEPRINT_EDITED)``: one row per affected instance). Steps not
    listed keep theirs."""
    if not step_ids:
        return []
    return await _delete(
        db,
        AutomationStepToolApproval.instance_step_id.in_(
            _instance_step_ids(AutomationStep.id.in_(set(step_ids)))
        ),
    )


def audit(cleared: list[Cleared], *, reason: str) -> None:
    """One ``automation_step_tools_approved`` audit row per affected automation, after the
    caller's commit."""
    grouped: dict[tuple[UUID, UUID], dict[UUID, list[tuple[UUID, str]]]] = {}
    for c in cleared:
        grouped.setdefault((c.user_id, c.automation_id), {}).setdefault(c.step_id, []).append(
            (c.mcp_server_id, c.mcp_tool)
        )
    for (user_id, automation_id), by_step in grouped.items():
        audit_cleared(user_id, automation_id, by_step, reason=reason)
