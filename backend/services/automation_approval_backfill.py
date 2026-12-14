"""The one-time upgrade backfill of write-tool approvals.

Before this change a personal-skill step of an employee's own automation ran ``unrestricted``: a
write tool that did not ask ran with no approval. Every write needs an approval for
its step, so on upgrade each such step gets an approval for every write tool it could call at
that moment and that ran unasked before - nothing that ran stops. Free-prompt and shared-skill
steps ran read-only, so they get nothing; a write that asked and was not approved was refused
before and still is (the owner never said yes).

Computed with the real classification code (``approvable_tools``: the persona's attached
tools plus the skill's declared ones, minus the owner's profile denials, classified by the
manifest) - SQL cannot, so it is a boot step rather than part of migration 0198. It runs once,
guarded by ``system_config.automation_approvals_backfilled_at`` taken under a row lock, so the
backend and every worker can all call it at boot and exactly one does the work; the inserts are
idempotent (``ON CONFLICT DO NOTHING``) anyway. One ``automation_step_tools_approved`` audit row
per automation, ``reason: "upgrade"``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.platform import SystemConfig
from backend.services._session import session
from backend.services.automation_tool_approvals import ClassifyMemo, approvable_tools
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

#: The audit row's reason.
BACKFILL_REASON = "upgrade"


async def backfill_personal_skill_approvals() -> int:
    """Run the backfill if it has not run on this installation; return how many approval rows
    it wrote (0 when it had already run). Safe to call from every process at boot."""
    async with session() as db:
        config = (
            await db.execute(select(SystemConfig).limit(1).with_for_update())
        ).scalar_one_or_none()
        if config is None or config.automation_approvals_backfilled_at is not None:
            return 0
        memo = ClassifyMemo()
        rows = (
            await db.execute(
                select(AutomationStep, Automation, AutomationInstanceStep.id)
                .join(Automation, Automation.id == AutomationStep.automation_id)
                .join(AutomationInstance, AutomationInstance.blueprint_id == Automation.id)
                .join(
                    AutomationInstanceStep,
                    (AutomationInstanceStep.instance_id == AutomationInstance.id)
                    & (AutomationInstanceStep.step_id == AutomationStep.id),
                )
                .where(
                    Automation.user_id.is_not(None),
                    Automation.persona_id.is_not(None),
                    AutomationInstance.user_id == Automation.user_id,
                    AutomationStep.personal_skill_id.is_not(None),
                    AutomationStep.personal_skill_deleted.is_(False),
                )
                .order_by(Automation.id, AutomationStep.position, AutomationStep.id)
            )
        ).all()
        written = 0
        approved_by_automation: dict[UUID, tuple[UUID, list[dict]]] = {}
        for step, automation, instance_step_id in rows:
            owner_id = automation.user_id
            for tool in await approvable_tools(
                db, owner_id, automation, step, memo, at_upgrade=True
            ):
                # Only what ran unasked before; an asking write was refused unless approved.
                if not tool.writes or tool.reason != "write":
                    continue
                inserted = await db.execute(
                    pg_insert(AutomationStepToolApproval)
                    .values(
                        instance_step_id=instance_step_id,
                        mcp_server_id=tool.mcp_server_id,
                        mcp_tool=tool.mcp_tool,
                        approved_by=owner_id,
                    )
                    .on_conflict_do_nothing()
                )
                if inserted.rowcount:
                    written += 1
                    approved_by_automation.setdefault(automation.id, (owner_id, []))[1].append(
                        {
                            "step_id": str(step.id),
                            "mcp_server_id": str(tool.mcp_server_id),
                            "server": tool.server,
                            "tool": tool.mcp_tool,
                        }
                    )
        config.automation_approvals_backfilled_at = datetime.now(UTC)
        await db.commit()
    for automation_id, (owner_id, approved) in approved_by_automation.items():
        write_admin_action(
            admin_user_id=owner_id,
            action_type=AdminActionType.AUTOMATION_STEP_TOOLS_APPROVED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "automation_id": str(automation_id),
                "approved": approved,
                "reason": BACKFILL_REASON,
            },
            tables_written=["automation_step_tool_approvals"],
        )
    if written:
        logger.info(
            "Automation write approvals: upgrade backfill approved %d write tool(s) across %d "
            "automation(s) so personal-skill steps keep running.",
            written,
            len(approved_by_automation),
        )
    return written


async def run_backfill_at_boot() -> None:
    """The boot hook: never lets a failure stop the process. A failed backfill leaves the
    marker unset (the transaction rolled back), so the next boot tries again; until then the
    affected steps refuse their writes - the safe side."""
    try:
        await backfill_personal_skill_approvals()
    except Exception:
        logger.exception(
            "Automation write approvals: the upgrade backfill failed; personal-skill steps "
            "need their write tools approved by hand until the next boot retries it."
        )
