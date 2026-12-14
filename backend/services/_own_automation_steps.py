"""An employee's own automation and its persona — the db-layer
rules the create, builder, graph-save and personal-skill-delete paths share.

- **The generic personal-skill block** (``ensure_personal_skill_block``): the
  ONE system ``automation_blocks`` row (fixed id ``PERSONAL_SKILL_BLOCK_ID``,
  ``source='personal_skill'``) every personal-skill step points at, with the
  skill named on the STEP (``automation_steps.personal_skill_id``). It is
  created on first use (``INSERT … ON CONFLICT DO NOTHING``) and filtered out
  of every admin block list, so no personal row can ever appear there.
- **The builder's "Your skills"** (``personal_skill_options``): the owner's
  enabled personal skills taught on the automation's persona.
- **The step issues** (``own_step_issues``): what a graph save/validate
  refuses on top of the structural rules — a skill step the automation's
  persona does not offer, a personal-skill reference the caller does not own
  or that is not homed on the persona (the same answer as "not found"), a
  broken (deleted-skill) step, and any personal-skill use on an admin
  blueprint.
- **The delete side** (``pause_automations_using_skill``,
  ``automation_counts_by_skill``): deleting a personal skill pauses the
  automations whose steps use it and tells the owner how many.

Nothing here opens a session.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    PERSONAL_SKILL_BLOCK_ID,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    MaxAutonomy,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.configuration import Skill
from backend.schemas.automations import (
    AutomationPersonalSkillOption,
    GraphStepIn,
    GraphValidationIssue,
)
from backend.services._persona_scope import own_automation_skill_offered, persona_reach

#: ``GraphValidationIssue`` codes this module reports.
PERSONAL_SKILL_NOT_FOUND = "personal_skill_not_found"
PERSONAL_SKILL_DELETED = "personal_skill_deleted"
PERSONAL_SKILL_ID_CHANGED = "personal_skill_id_changed"
PERSONAL_SKILL_NOT_ALLOWED = "personal_skill_not_allowed"
SKILL_NOT_OFFERED_BY_PERSONA = "skill_not_offered_by_persona"

PERSONAL_SKILL_DELETED_MESSAGE = "This skill was deleted. Replace or remove this step."

#: The generic block's step-params schema: the prompt the step runs.
PERSONAL_SKILL_PARAMETER_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "description": "What to ask your skill to do in this step.",
        }
    },
    "required": ["prompt"],
}


def paused_for_deleted_skill_message(display_name: str) -> str:
    """The owner-facing ``last_error`` of an automation paused because a
    personal skill one of its steps uses was deleted — names the automation
    and the remedy, never the skill (it is gone)."""
    return (
        f'⚠️ Automation "{display_name}" has been paused because a skill one of its '
        "steps uses was deleted — replace or remove that step, then resume the automation."
    )


async def ensure_personal_skill_block(db: AsyncSession) -> None:
    """Create the generic personal-skill system block if it is not there yet
    (idempotent, concurrency-safe). Does not commit — the caller's
    transaction does."""
    await db.execute(
        pg_insert(AutomationBlock)
        .values(
            id=PERSONAL_SKILL_BLOCK_ID,
            kind=AutomationBlockKind.ACTION,
            subtype=AutomationBlockSubtype.AI_STEP,
            display_name="Personal skill",
            description=(
                "System block: runs one of your own personal skills, as the persona "
                "this automation belongs to."
            ),
            config={"prompt_template": "{prompt}"},
            parameter_schema=PERSONAL_SKILL_PARAMETER_SCHEMA,
            max_autonomy=MaxAutonomy.UNRESTRICTED,
            caps={},
            enabled=True,
            source=AiStepSource.PERSONAL_SKILL,
            source_skill_id=None,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )


async def personal_skill_options(
    db: AsyncSession, user_id: UUID, persona_id: UUID
) -> list[AutomationPersonalSkillOption]:
    """The owner's enabled personal skills taught on *persona_id* — the
    builder's "Your skills" group — newest-name order. Only the caller's own
    skills ever appear (``owner_user_id == user_id``)."""
    result = await db.execute(
        select(Skill)
        .where(
            Skill.owner_user_id == user_id,
            Skill.owner_persona_id == persona_id,
            Skill.enabled.is_(True),
        )
        .order_by(func.lower(Skill.display_name), Skill.id)
    )
    return [
        AutomationPersonalSkillOption(
            skill_id=s.id,
            display_name=s.display_name,
            description=s.description,
            block_id=PERSONAL_SKILL_BLOCK_ID,
            parameter_schema=PERSONAL_SKILL_PARAMETER_SCHEMA,
            persona_id=persona_id,
        )
        for s in result.scalars().all()
    ]


def _issue(code: str, message: str, step_id: UUID) -> GraphValidationIssue:
    return GraphValidationIssue(code=code, message=message, step_id=step_id)


async def own_step_issues(
    db: AsyncSession,
    *,
    user_id: UUID | None,
    persona_id: UUID | None,
    payload_steps: list[GraphStepIn],
    existing_steps: Mapping[UUID, AutomationStep],
    blocks_by_id: Mapping[UUID, AutomationBlock],
    report_stored: bool = True,
) -> list[GraphValidationIssue]:
    """The persona/personal-skill rules of a candidate graph.

    ``user_id is None`` is the admin-blueprint call shape: no step may use a
    personal skill (the generic block or a ``personal_skill_id``). Otherwise
    *persona_id* is the own automation's persona and every skill step is
    held to it — new steps and stored ones alike, so validate and save
    cannot disagree and a skill the persona stopped offering is reported on
    its step.

    *report_stored*: True for graph VALIDATE — a
    STORED step whose skill the persona stopped offering, or whose personal
    skill was deleted, carries its issue so the composer can mark it. False
    for SAVE — those stored steps do not block an unrelated edit (the same
    "existing steps stay re-saveable" rule); only NEW steps and a
    changed reference are refused. Run start still refuses them."""
    issues: list[GraphValidationIssue] = []

    if user_id is None:
        for step in payload_steps:
            block = blocks_by_id.get(step.block_id)
            if step.personal_skill_id is not None or (
                block is not None and block.source == AiStepSource.PERSONAL_SKILL
            ):
                issues.append(
                    _issue(
                        PERSONAL_SKILL_NOT_ALLOWED,
                        "A shared automation can only use shared skills.",
                        step.id,
                    )
                )
        return issues

    if persona_id is None:  # pragma: no cover — CHECK ck_automations_persona_owner
        return issues

    reach = await persona_reach(db, user_id, [persona_id])
    persona_name = reach[persona_id][0] if persona_id in reach else "its persona"

    # Shared skills each skill step needs (the block's dispatched skill and
    # its picker gate) against what the persona offers.
    needed: dict[UUID, set[UUID]] = {}
    for step in payload_steps:
        block = blocks_by_id.get(step.block_id)
        if block is None:
            continue
        ids = {sid for sid in (block.source_skill_id, block.required_skill_id) if sid is not None}
        if step.id in existing_steps and not report_stored:
            continue
        if ids:
            needed[step.id] = ids
    offered = await own_automation_skill_offered(
        db, persona_id, {sid for ids in needed.values() for sid in ids}
    )
    for step_id, ids in needed.items():
        if not ids <= offered:
            issues.append(
                _issue(
                    SKILL_NOT_OFFERED_BY_PERSONA,
                    f"The persona {persona_name!r} this automation belongs to does not "
                    "offer this step's skill — remove the step.",
                    step_id,
                )
            )

    # Personal-skill steps.
    new_skill_ids = {
        s.personal_skill_id
        for s in payload_steps
        if s.personal_skill_id is not None and s.id not in existing_steps
    }
    valid_new: set[UUID] = set()
    if new_skill_ids:
        result = await db.execute(
            select(Skill.id).where(
                Skill.id.in_(new_skill_ids),
                Skill.owner_user_id == user_id,
                Skill.owner_persona_id == persona_id,
                Skill.enabled.is_(True),
            )
        )
        valid_new = set(result.scalars().all())

    for step in payload_steps:
        block = blocks_by_id.get(step.block_id)
        is_personal_block = block is not None and block.source == AiStepSource.PERSONAL_SKILL
        existing = existing_steps.get(step.id)
        if existing is not None:
            if existing.personal_skill_deleted:
                if report_stored:
                    issues.append(
                        _issue(PERSONAL_SKILL_DELETED, PERSONAL_SKILL_DELETED_MESSAGE, step.id)
                    )
            elif (
                "personal_skill_id" in step.model_fields_set
                and step.personal_skill_id != existing.personal_skill_id
            ):
                issues.append(
                    _issue(
                        PERSONAL_SKILL_ID_CHANGED,
                        "An existing step's skill cannot change in place — delete this "
                        "step and add a new one instead.",
                        step.id,
                    )
                )
            continue
        if step.personal_skill_id is None:
            if is_personal_block:
                issues.append(
                    _issue(
                        PERSONAL_SKILL_NOT_FOUND,
                        "Choose one of your skills for this step.",
                        step.id,
                    )
                )
            continue
        # A personal_skill_id: the block must be the generic one, the skill
        # the caller's own, enabled, and taught on this persona. Anything
        # else — another user's skill included — reads the same.
        if not is_personal_block or step.personal_skill_id not in valid_new:
            issues.append(
                _issue(
                    PERSONAL_SKILL_NOT_FOUND,
                    "That skill isn't available on this automation's persona.",
                    step.id,
                )
            )
    return issues


async def automation_counts_by_skill(
    db: AsyncSession, user_id: UUID, skill_ids: Collection[UUID]
) -> dict[UUID, int]:
    """``{personal_skill_id: N}`` — how many of *user_id*'s own automations
    have a step running each skill (a skill used by several steps of one
    automation counts once). A skill no automation uses is absent."""
    if not skill_ids:
        return {}
    result = await db.execute(
        select(
            AutomationStep.personal_skill_id,
            func.count(func.distinct(AutomationStep.automation_id)),
        )
        .join(Automation, Automation.id == AutomationStep.automation_id)
        .where(
            Automation.user_id == user_id,
            AutomationStep.personal_skill_id.in_(set(skill_ids)),
        )
        .group_by(AutomationStep.personal_skill_id)
    )
    return {sid: n for sid, n in result.all()}


async def pause_automations_using_skill(db: AsyncSession, user_id: UUID, skill_id: UUID) -> int:
    """Pause every own automation of *user_id* with a step running
    *skill_id* — called just BEFORE the skill is deleted: the instance goes to ``status='error'``
    with a message
    naming the remedy, and every trigger cursor is cleared so nothing fires.
    The step itself is marked broken by the database when the skill row goes
    (``trg_skills_mark_steps_deleted``). Returns how many automations were
    paused. Does not commit."""
    result = await db.execute(
        select(Automation.id, Automation.display_name)
        .join(AutomationStep, AutomationStep.automation_id == Automation.id)
        .where(Automation.user_id == user_id, AutomationStep.personal_skill_id == skill_id)
        .distinct()
    )
    rows = result.all()
    if not rows:
        return 0
    now = datetime.now(UTC)
    for automation_id, display_name in rows:
        instance_ids = list(
            (
                await db.execute(
                    select(AutomationInstance.id).where(
                        AutomationInstance.blueprint_id == automation_id,
                        AutomationInstance.user_id == user_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.execute(
            update(AutomationInstance)
            .where(AutomationInstance.id.in_(instance_ids))
            .values(
                status=AutomationStatus.ERROR,
                last_error=paused_for_deleted_skill_message(display_name),
                updated_at=now,
            )
        )
        trigger_step_ids = select(AutomationStep.id).where(
            AutomationStep.automation_id == automation_id, AutomationStep.role == StepRole.TRIGGER
        )
        await db.execute(
            update(AutomationInstanceStep)
            .where(
                AutomationInstanceStep.instance_id.in_(instance_ids),
                AutomationInstanceStep.step_id.in_(trigger_step_ids),
            )
            .values(next_run_at=None)
        )
    return len(rows)


async def approved_tools_for_instance_step(
    db: AsyncSession, instance_step_id: UUID
) -> frozenset[tuple[UUID, str]]:
    """The tools the owner approved for *instance_step_id*, as
    ``(mcp_server_id, mcp_tool)`` - what an unattended run lets through the write gate and the
    "ask before running" gate."""
    rows = (
        await db.execute(
            select(
                AutomationStepToolApproval.mcp_server_id, AutomationStepToolApproval.mcp_tool
            ).where(AutomationStepToolApproval.instance_step_id == instance_step_id)
        )
    ).all()
    return frozenset((r.mcp_server_id, r.mcp_tool) for r in rows)


async def approved_tools_by_blueprint(
    db: AsyncSession, blueprint_ids: Collection[UUID], user_id: UUID
) -> dict[UUID, dict[UUID, frozenset[tuple[UUID, str]]]]:
    """``{automation_id: {step_id: approved (server, tool) pairs}}`` for the caller's own
    instances of *blueprint_ids* (an own automation or an enabled admin blueprint),
    one query for the whole page. A step with none, and an automation with none, is absent."""
    if not blueprint_ids:
        return {}
    rows = (
        await db.execute(
            select(
                AutomationInstance.blueprint_id,
                AutomationInstanceStep.step_id,
                AutomationStepToolApproval.mcp_server_id,
                AutomationStepToolApproval.mcp_tool,
            )
            .join(
                AutomationStepToolApproval,
                AutomationStepToolApproval.instance_step_id == AutomationInstanceStep.id,
            )
            .join(AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id)
            .where(
                AutomationInstance.blueprint_id.in_(set(blueprint_ids)),
                AutomationInstance.user_id == user_id,
            )
        )
    ).all()
    grouped: dict[UUID, dict[UUID, set[tuple[UUID, str]]]] = {}
    for blueprint_id, step_id, server_id, tool in rows:
        grouped.setdefault(blueprint_id, {}).setdefault(step_id, set()).add((server_id, tool))
    return {
        bid: {sid: frozenset(pairs) for sid, pairs in steps.items()}
        for bid, steps in grouped.items()
    }


async def approved_tools_by_step(
    db: AsyncSession, automation_id: UUID, user_id: UUID
) -> dict[UUID, frozenset[tuple[UUID, str]]]:
    """``{step_id: approved (server, tool) pairs}`` for the caller's own instance of
    *automation_id* - what the editor and the page mark "approved". A step with
    none is absent."""
    return (await approved_tools_by_blueprint(db, [automation_id], user_id)).get(automation_id, {})
