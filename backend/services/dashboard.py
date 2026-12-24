"""The reads behind ``GET /api/dashboard`` (the employee chat's overview).

Ownership: every query is scoped to the caller's own ``automation_instances``
(and, for conversations, ``summaries_query``'s ``Conversation.user_id`` filter),
the posture of every other automations / conversations read.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from backend.db.constants import AutomationRunStatus
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
)
from backend.db.models.personas import PersonaAutomation
from backend.schemas.conversations import ConversationSummary
from backend.schemas.dashboard import DashboardRun
from backend.services._session import session
from backend.services.automation_names import EFFECTIVE_NAME
from backend.services.conversations import summaries_query

# How many of the caller's newest conversations the dashboard looks at.
DASHBOARD_CONVERSATION_WINDOW = 100
DASHBOARD_RUNNING_LIMIT = 50
DASHBOARD_RECENT_RUNS_LIMIT = 5


async def dashboard_conversations(user_id: UUID) -> list[ConversationSummary]:
    """The caller's newest conversations, newest first (pinned order dropped)."""
    async with session() as db:
        rows = await summaries_query(db, user_id, limit=DASHBOARD_CONVERSATION_WINDOW)
    return sorted(rows, key=lambda c: c.last_message_at, reverse=True)


async def dashboard_runs(
    user_id: UUID, *, show_tokens: bool
) -> tuple[list[DashboardRun], list[DashboardRun]]:
    """(running runs, the newest finished runs) of the caller's own instances."""
    base = (
        select(
            AutomationRun,
            AutomationInstance.blueprint_id,
            EFFECTIVE_NAME.label("display_name"),
            Automation.persona_id.label("own_persona_id"),
        )
        .join(AutomationInstance, AutomationInstance.id == AutomationRun.instance_id)
        .join(Automation, Automation.id == AutomationInstance.blueprint_id)
        .where(AutomationInstance.user_id == user_id)
    )
    running_q = (
        base.where(AutomationRun.status == AutomationRunStatus.RUNNING.value)
        .order_by(AutomationRun.started_at.desc())
        .limit(DASHBOARD_RUNNING_LIMIT)
    )
    recent_q = (
        base.where(AutomationRun.status != AutomationRunStatus.RUNNING.value)
        .order_by(AutomationRun.started_at.desc())
        .limit(DASHBOARD_RECENT_RUNS_LIMIT)
    )
    async with session() as db:
        running = (await db.execute(running_q)).all()
        recent = (await db.execute(recent_q)).all()
        rows = [*running, *recent]
        if not rows:
            return [], []
        blueprint_ids = {r.blueprint_id for r in rows}
        persona_by_blueprint: dict[UUID, UUID] = {}
        for blueprint_id, persona_id in (
            await db.execute(
                select(PersonaAutomation.automation_id, PersonaAutomation.persona_id)
                .where(PersonaAutomation.automation_id.in_(blueprint_ids))
                .order_by(PersonaAutomation.created_at)
            )
        ).all():
            persona_by_blueprint.setdefault(blueprint_id, persona_id)
        conversation_by_run: dict[UUID, UUID] = {}
        for run_id, conversation_id in (
            await db.execute(
                select(AutomationRunDelivery.run_id, AutomationRunDelivery.conversation_id)
                .where(AutomationRunDelivery.run_id.in_([r.AutomationRun.id for r in rows]))
                .order_by(AutomationRunDelivery.created_at)
            )
        ).all():
            conversation_by_run[run_id] = conversation_id  # the latest wins

    def to_out(r) -> DashboardRun:
        run = r.AutomationRun
        return DashboardRun(
            run_id=run.id,
            automation_id=r.blueprint_id,
            display_name=r.display_name,
            persona_id=r.own_persona_id or persona_by_blueprint.get(r.blueprint_id),
            status=run.status,
            trigger=run.trigger,
            started_at=run.started_at,
            finished_at=run.finished_at,
            conversation_id=conversation_by_run.get(run.id),
            token_usage=run.token_usage if show_tokens else None,
        )

    return [to_out(r) for r in running], [to_out(r) for r in recent]
