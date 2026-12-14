"""Approving the write tools of a step of an employee's own automation.

An unattended run cannot click Approve, so its OWNER approves, once per step, every tool
the step may call although it WRITES (``mutating`` or unclassified, the ceiling's fail-safe
classification) or ASKS before running (its own "Ask before running", else the workspace
default). ``automation_step_tool_approvals`` holds ``(instance step, server, tool)``. At run
time the chokepoint (``backend.agents.groups.base`` for a write, ``backend.agents.tool_confirm``
for a tool that asks) lets such a tool run in a step only if it is in that step's approved set
(``approved_tools_for_instance_step``, loaded by the graph runner into ``automation_step_ctx``);
otherwise the call is refused and says why. An approval never widens access: RBAC, the
security profile and the user's tool view still apply per call.

Every AI step of an own automation (free prompt, shared skill, personal skill) and of an
enabler's instance of an admin blueprint can hold approvals - a blueprint's are the
enabler's own, on their own instance steps, never shared between enablers - while the
workspace allows automations to write (``system_config.automations_allow_writes``; off keeps
the approvals but they do nothing). A step's tools are the run persona's attached tools plus
the skill's declared ones, minus what the owner's security profile denies - what the step's
run could call. Approving, and clearing on a step
change, are audited (``automation_step_tools_approved``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.configuration import McpServer, Skill
from backend.db.models.personas import PersonaServer
from backend.rbac.enforce import attached_tools_for_persona, denied_tools
from backend.schemas.automations import (
    StepToolApprovalsIn,
    StepToolAsk,
    StepToolAsksOut,
)
from backend.services import _group_subagent, _rbac_enforce, tool_confirm
from backend.services._automations_persona_steps import is_ai_step
from backend.services._automations_shared import (
    load_automation_owned_by,
    load_own_instance,
    load_steps,
)
from backend.services._own_automation_steps import approved_tools_for_instance_step
from backend.services._persona_scope import blueprint_run_persona, blueprint_run_personas
from backend.services._session import session
from backend.services.automation_writes import automations_allow_writes
from backend.services.errors import NotFoundError, ValidationError
from backend.services.tool_classification import mutating_for_call
from backend.telemetry.writer import write_admin_action


@dataclass
class ClassifyMemo:
    """What one request already worked out, so a page of automations classifies each
    ``(skill, server, tool)`` once: the ``mutating`` classification, whether it asks, and the
    server's label."""

    mutating: dict[tuple[UUID | None, UUID, str, bool], bool | None] = field(default_factory=dict)
    asks: dict[tuple[UUID, str, bool | None], tuple[bool, str]] = field(default_factory=dict)
    servers: dict[UUID, McpServer | None] = field(default_factory=dict)
    attached: dict[tuple[UUID | None, UUID, bool], dict[UUID, set[str]]] = field(
        default_factory=dict
    )


async def own_instance_step(
    db: AsyncSession, automation_id: UUID, user_id: UUID, step_id: UUID
) -> AutomationInstanceStep:
    """The caller's own instance-step row of *step_id* - the key approvals hang on. 404 when
    the automation has none (another user's, or a step it does not have)."""
    row = (
        await db.execute(
            select(AutomationInstanceStep)
            .join(AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id)
            .where(
                AutomationInstance.blueprint_id == automation_id,
                AutomationInstance.user_id == user_id,
                AutomationInstanceStep.step_id == step_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("Automation step not found")
    return row


async def load_approvable(
    db: AsyncSession, automation_id: UUID, user_id: UUID
) -> tuple[Automation, UUID | None]:
    """The automation the caller may approve tools on, and the persona its steps run as for
    them: their OWN automation (its ``persona_id``), or - an admin blueprint
    they have enabled, i.e. their own instance of it (the persona through which they reach it,
    ``None`` when they no longer reach it: nothing to approve). 404 for anything else -
    another user's automation, a blueprint they have not enabled - so one enabler never
    reaches another's instance, and never the blueprint itself."""
    automation = await db.get(Automation, automation_id)
    if automation is None:
        raise NotFoundError("Automation not found")
    if automation.user_id is None:
        if await load_own_instance(db, automation_id, user_id) is None:
            raise NotFoundError("Automation not found")
        found = await blueprint_run_persona(db, automation_id, user_id)
        return automation, found[0] if found is not None else None
    automation = await load_automation_owned_by(automation_id, user_id, db)
    return automation, automation.persona_id


async def _load_step(db: AsyncSession, automation_id: UUID, step_id: UUID) -> AutomationStep:
    step = (
        await db.execute(
            select(AutomationStep).where(
                AutomationStep.id == step_id, AutomationStep.automation_id == automation_id
            )
        )
    ).scalar_one_or_none()
    if step is None:
        raise NotFoundError("Automation step not found")
    return step


async def _webhook_triggered(db: AsyncSession, automation_id: UUID) -> bool:
    found = (
        await db.execute(
            select(AutomationStep.id)
            .join(AutomationBlock, AutomationBlock.id == AutomationStep.block_id)
            .where(
                AutomationStep.automation_id == automation_id,
                AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                AutomationBlock.subtype == AutomationBlockSubtype.WEBHOOK,
            )
            .limit(1)
        )
    ).first()
    return found is not None


async def _attached_at_upgrade(db: AsyncSession, persona_id: UUID) -> dict[UUID, set[str]]:
    """What the persona is CONFIGURED to attach: every ``persona_servers`` row, a disabled server
    included, ``tool_names`` NULL through the server's current manifest (the upgrade backfill's
    view - no enabled or connected filter)."""
    rows = (
        await db.execute(
            select(PersonaServer.mcp_server_id, PersonaServer.tool_names).where(
                PersonaServer.persona_id == persona_id
            )
        )
    ).all()
    manifests = await _rbac_enforce.current_manifest_names(db, {r[0] for r in rows})
    out: dict[UUID, set[str]] = {}
    for server_id, names in rows:
        manifest = manifests.get(server_id, frozenset())
        tools = set(manifest) if names is None else set(names) & set(manifest)
        if tools:
            out.setdefault(server_id, set()).update(tools)
    return out


async def approvable_tools(
    db: AsyncSession,
    user_id: UUID | None,
    automation: Automation,
    step: AutomationStep,
    memo: ClassifyMemo | None = None,
    *,
    at_upgrade: bool = False,
    persona_id: UUID | None = None,
) -> list[StepToolAsk]:
    """The tools of *step* its owner can approve: those the step's run could call that WRITE
    or ASK before running, classified exactly as the run-time chokepoints do (approved flags
    not filled in). Empty for a step that is not an AI step, or of an automation with no persona
    (an admin blueprint). *at_upgrade* (the one-time backfill) classifies what the step is
    configured to call, without today's reachability filters (a server disabled, an owner
    disconnected from the persona): access is checked per call at run time anyway."""
    memo = memo or ClassifyMemo()
    persona_id = automation.persona_id if automation.persona_id is not None else persona_id
    configured_view = at_upgrade or user_id is None
    block = await db.get(AutomationBlock, step.block_id)
    admin_view = user_id is None
    if block is None or not is_ai_step(block) or (persona_id is None and not admin_view):
        return []
    # The skill's declared pairs are classified exactly as the run-time gate does (strictest
    # across the shared skills declaring the pair, plus a personal skill's own override -
    # `mutating_for_call(personal=True)`); the persona's own attached tools are classified
    # live. A pair both declare is the skill's.
    skill: Skill | None = None
    if step.personal_skill_id is not None and not step.personal_skill_deleted:
        skill = await _group_subagent.get_skill(db, step.personal_skill_id)
    elif block.source == AiStepSource.LIBRARY_SKILL and block.source_skill_id is not None:
        skill = await _group_subagent.get_skill(db, block.source_skill_id)
    declared: set[tuple[UUID, str]] = set()
    if skill is not None:
        declared = {
            (row.mcp_server_id, row.mcp_tool)
            for row in await _group_subagent.declared_tools_for_skill(db, skill.id)
        }
    pairs: set[tuple[UUID, str]] = set(declared)
    if persona_id is not None:
        akey = (user_id, persona_id, configured_view)
        if akey not in memo.attached:
            memo.attached[akey] = (
                await _attached_at_upgrade(db, persona_id)
                if configured_view or user_id is None
                else await attached_tools_for_persona(user_id, persona_id, db)
            )
        for server_id, names in memo.attached[akey].items():
            pairs.update((server_id, name) for name in names)
    if user_id is not None:
        pairs -= set(await denied_tools(user_id, pairs, db))
    out: list[StepToolAsk] = []
    for server_id, tool in sorted(pairs, key=lambda p: (str(p[0]), p[1])):
        if server_id not in memo.servers:
            memo.servers[server_id] = await db.get(McpServer, server_id)
        server = memo.servers[server_id]
        if server is None or (not server.enabled and not at_upgrade):
            continue
        via_skill = skill is not None and (server_id, tool) in declared
        personal = via_skill and skill is not None and skill.owner_user_id is not None
        mkey = (skill.id if via_skill and skill is not None else None, server_id, tool, personal)
        if mkey not in memo.mutating:
            memo.mutating[mkey] = await mutating_for_call(
                db, skill if via_skill else None, server_id, tool, user_id, personal=personal
            )
        mutating = memo.mutating[mkey]
        akey = (server_id, tool, mutating)
        if akey not in memo.asks:
            decision = await tool_confirm.decide_ask(
                db, server_id, tool, mutating=mutating, user_id=None
            )
            memo.asks[akey] = (decision.ask, decision.source)
        asks, source = memo.asks[akey]
        writes = mutating is not False
        if not asks and not writes:
            continue
        out.append(
            StepToolAsk(
                mcp_server_id=server_id,
                server=server.display_name,
                mcp_tool=tool,
                label=await tool_confirm.tool_label(db, server_id, tool),
                approved=False,
                reason=source if asks else "write",
                writes=writes,
                via="skill" if via_skill else "persona",
            )
        )
    return out


async def step_tool_asks(user_id: UUID, automation_id: UUID, step_id: UUID) -> StepToolAsksOut:
    """The tools of one step of the caller's OWN automation that need their approval (they
    write, or ask before running), with what they approved so far. 404 for another user's
    automation or a step it does not have."""
    async with session() as db:
        automation, persona_id = await load_approvable(db, automation_id, user_id)
        step = await _load_step(db, automation_id, step_id)
        instance_step = await own_instance_step(db, automation_id, user_id, step_id)
        approved = await approved_tools_for_instance_step(db, instance_step.id)
        tools = await approvable_tools(db, user_id, automation, step, persona_id=persona_id)
        return await _out(db, automation_id, step_id, tools, approved)


async def unapproved_tools(user_id: UUID, automation_id: UUID) -> list[StepToolAsk]:
    """Every tool of every AI step of the caller's own automation or enabled blueprint that
    needs their approval and has none (``approved`` False), step order - what the chat tools
    tell the user. 404 as ``step_tool_asks``."""
    async with session() as db:
        automation, persona_id = await load_approvable(db, automation_id, user_id)
        await load_steps(automation, db)
        memo = ClassifyMemo()
        out: list[StepToolAsk] = []
        for step in automation.steps or []:
            instance_step = await own_instance_step(db, automation_id, user_id, step.id)
            approved = await approved_tools_for_instance_step(db, instance_step.id)
            for tool in await approvable_tools(
                db, user_id, automation, step, memo, persona_id=persona_id
            ):
                if (tool.mcp_server_id, tool.mcp_tool) not in approved:
                    out.append(tool)
        return out


async def _out(
    db: AsyncSession,
    automation_id: UUID,
    step_id: UUID,
    tools: list[StepToolAsk],
    approved: frozenset[tuple[UUID, str]],
) -> StepToolAsksOut:
    listed = [
        t.model_copy(update={"approved": (t.mcp_server_id, t.mcp_tool) in approved}) for t in tools
    ]
    writes_allowed = await automations_allow_writes(db)
    return StepToolAsksOut(
        step_id=step_id,
        tools=listed,
        webhook_triggered=await _webhook_triggered(db, automation_id),
        # With the workspace switch off every run is read-only: an approval changes nothing.
        needs_approval=writes_allowed and any(not t.approved for t in listed),
        writes_allowed=writes_allowed,
    )


async def automations_needing_approval(
    db: AsyncSession, user_id: UUID, automations: list[Automation]
) -> set[UUID]:
    """The ids of the caller's own *automations* (and the admin blueprints they have
    enabled) with an AI step that has a tool needing
    approval that is not approved - what "Needs tool approval" on the page and on the persona
    card is made from. Always empty while the workspace does not allow automations to write.
    Their steps are loaded here if they are not already. One query reads every instance step and
    one every approval of the page, whatever the number of automations."""
    # Own automations (a persona of their own) and - admin blueprints the
    # caller has enabled (their own instance, run as the persona they reach it through).
    candidates = [
        a
        for a in automations
        if (a.persona_id is not None and a.user_id == user_id) or a.user_id is None
    ]
    if not candidates or not await automations_allow_writes(db):
        return set()
    for automation in candidates:
        if "steps" in sa_inspect(automation).unloaded:
            await load_steps(automation, db)
    instance_step_of = {
        step_id: inst_id
        for step_id, inst_id in (
            await db.execute(
                select(AutomationInstanceStep.step_id, AutomationInstanceStep.id)
                .join(
                    AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id
                )
                .where(
                    AutomationInstance.user_id == user_id,
                    AutomationInstance.blueprint_id.in_([a.id for a in candidates]),
                )
            )
        ).all()
    }
    own = [
        a
        for a in candidates
        if a.user_id is not None or any(st.id in instance_step_of for st in a.steps or [])
    ]
    if not own:
        return set()
    approved_by_instance: dict[UUID, set[tuple[UUID, str]]] = {}
    if instance_step_of:
        for inst_id, server_id, tool in (
            await db.execute(
                select(
                    AutomationStepToolApproval.instance_step_id,
                    AutomationStepToolApproval.mcp_server_id,
                    AutomationStepToolApproval.mcp_tool,
                ).where(
                    AutomationStepToolApproval.instance_step_id.in_(set(instance_step_of.values()))
                )
            )
        ).all():
            approved_by_instance.setdefault(inst_id, set()).add((server_id, tool))
    run_personas = await blueprint_run_personas(
        db, [a.id for a in own if a.user_id is None], user_id
    )
    memo = ClassifyMemo()
    needing: set[UUID] = set()
    for automation in own:
        persona_id = run_personas[automation.id][0] if automation.id in run_personas else None
        for step in automation.steps or []:
            tools = await approvable_tools(
                db, user_id, automation, step, memo, persona_id=persona_id
            )
            approved = approved_by_instance.get(instance_step_of.get(step.id), set())
            if any((t.mcp_server_id, t.mcp_tool) not in approved for t in tools):
                needing.add(automation.id)
                break
    return needing


async def needs_approval_for(db: AsyncSession, user_id: UUID, automation: Automation) -> bool:
    """Whether one own automation, or the caller's instance of an admin blueprint, has a tool
    needing approval that is not approved (the page's "Needs tool approval")."""
    return automation.id in await automations_needing_approval(db, user_id, [automation])


async def set_step_tool_approvals(
    user_id: UUID, automation_id: UUID, step_id: UUID, body: StepToolApprovalsIn
) -> StepToolAsksOut:
    """Set exactly the tools the owner approves for *step_id* (replacing the set).
    Each must be one of the step's tools that need approval now (``ValidationError`` 422
    otherwise, nothing written). One ``automation_step_tools_approved`` audit row
    when the set changed. Approvals of a tool that is no longer approvable or reachable are
    dropped by the replace."""
    async with session() as db:
        automation, persona_id = await load_approvable(db, automation_id, user_id)
        step = await _load_step(db, automation_id, step_id)
        instance_step = await own_instance_step(db, automation_id, user_id, step_id)
        asking = await approvable_tools(db, user_id, automation, step, persona_id=persona_id)
        allowed = {(t.mcp_server_id, t.mcp_tool): t for t in asking}
        wanted: set[tuple[UUID, str]] = set()
        for ref in body.tools:
            key = (ref.mcp_server_id, ref.mcp_tool)
            if key not in allowed:
                raise ValidationError(
                    f"{ref.mcp_tool!r} is not a tool of this step that needs approval."
                )
            wanted.add(key)
        before = await approved_tools_for_instance_step(db, instance_step.id)
        if wanted != before:
            await db.execute(
                delete(AutomationStepToolApproval).where(
                    AutomationStepToolApproval.instance_step_id == instance_step.id
                )
            )
            for server_id, tool in sorted(wanted, key=lambda p: (str(p[0]), p[1])):
                db.add(
                    AutomationStepToolApproval(
                        instance_step_id=instance_step.id,
                        mcp_server_id=server_id,
                        mcp_tool=tool,
                        approved_by=user_id,
                    )
                )
            await db.commit()
            webhook = await _webhook_triggered(db, automation_id)
            write_admin_action(
                admin_user_id=user_id,
                action_type=AdminActionType.AUTOMATION_STEP_TOOLS_APPROVED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={
                    "automation_id": str(automation_id),
                    "step_id": str(step_id),
                    "approved": [
                        {
                            "mcp_server_id": str(s),
                            "server": allowed[(s, t)].server,
                            "tool": t,
                            "writes": allowed[(s, t)].writes,
                        }
                        for s, t in sorted(wanted, key=lambda p: (str(p[0]), p[1]))
                    ],
                    "removed": [
                        {"mcp_server_id": str(s), "tool": t}
                        for s, t in sorted(before - wanted, key=lambda p: (str(p[0]), p[1]))
                    ],
                    "webhook_triggered": webhook,
                },
                tables_written=["automation_step_tool_approvals"],
            )
        return await _out(db, automation_id, step_id, asking, frozenset(wanted))


async def clear_step_approvals(
    db: AsyncSession, instance_step_ids: dict[UUID, UUID]
) -> dict[UUID, list[tuple[UUID, str]]]:
    """Delete every approval of the given instance steps (``{step_id: instance_step_id}``) and
    return what was cleared, ``{step_id: [(server, tool)]}`` (steps with none are absent). The
    caller commits, then audits with ``audit_cleared``."""
    if not instance_step_ids:
        return {}
    by_instance = {inst: sid for sid, inst in instance_step_ids.items()}
    rows = (
        await db.execute(
            delete(AutomationStepToolApproval)
            .where(AutomationStepToolApproval.instance_step_id.in_(set(by_instance)))
            .returning(
                AutomationStepToolApproval.instance_step_id,
                AutomationStepToolApproval.mcp_server_id,
                AutomationStepToolApproval.mcp_tool,
            )
        )
    ).all()
    cleared: dict[UUID, list[tuple[UUID, str]]] = {}
    for inst, server_id, tool in rows:
        cleared.setdefault(by_instance[inst], []).append((server_id, tool))
    return cleared


def audit_cleared(
    user_id: UUID,
    automation_id: UUID,
    cleared: dict[UUID, list[tuple[UUID, str]]],
    *,
    reason: str,
) -> None:
    """One ``automation_step_tools_approved`` audit row for approvals cleared because their
    step changed: ``cleared`` per step, and the reason."""
    if not cleared:
        return
    write_admin_action(
        admin_user_id=user_id,
        action_type=AdminActionType.AUTOMATION_STEP_TOOLS_APPROVED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "automation_id": str(automation_id),
            "cleared": [
                {
                    "step_id": str(step_id),
                    "tools": [
                        {"mcp_server_id": str(s), "tool": t}
                        for s, t in sorted(tools, key=lambda p: (str(p[0]), p[1]))
                    ],
                }
                for step_id, tools in sorted(cleared.items(), key=lambda kv: str(kv[0]))
            ],
            "reason": reason,
        },
        tables_written=["automation_step_tool_approvals"],
    )
