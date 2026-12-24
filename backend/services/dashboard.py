"""The reads behind ``GET /api/dashboard`` (the employee chat's overview).

Ownership: every query is scoped to the caller's own conversations
(``Conversation.user_id``) and automation instances (``AutomationInstance.user_id``),
the posture of every other conversations / automations read.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from backend.constants import (
    DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT,
    DASHBOARD_PAUSES_LIMIT,
    DASHBOARD_RECENT_CONVERSATIONS_LIMIT,
    DASHBOARD_RECENT_RUNS_LIMIT,
    DASHBOARD_RUNNING_RUNS_LIMIT,
)
from backend.db.constants import AutomationRunStatus, ConversationActivity
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
)
from backend.db.models.conversations import Conversation
from backend.schemas.dashboard import DashboardConversation, DashboardPause, DashboardRun
from backend.services._persona_scope import blueprint_run_personas
from backend.services._session import session
from backend.services.automation_names import EFFECTIVE_NAME
from backend.services.conversation_activity import activities_for, with_runner
from backend.services.conversations import summaries_query
from backend.services.paused_turns import active_confirm, read_paused_turns


async def dashboard_conversations(user_id: UUID) -> list[DashboardConversation]:
    """Every conversation of the caller with a dot (newest first, up to
    ``DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT``) plus their newest few for
    "Recently", newest first. A conversation paused for input carries its pause
    (the reason of up to ``DASHBOARD_PAUSES_LIMIT`` of them, and the stored tool
    card of a tool confirm), read in one batch."""
    async with session() as db:
        ids = list(
            (
                await db.execute(
                    select(Conversation.id)
                    .where(Conversation.user_id == user_id)
                    .order_by(Conversation.last_message_at.desc(), Conversation.id)
                )
            )
            .scalars()
            .all()
        )
        # An automation's own run log is no conversation of the employee's.
        run_logs = set(
            (
                await db.execute(
                    select(AutomationInstance.conversation_id).where(
                        AutomationInstance.user_id == user_id,
                        AutomationInstance.conversation_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        activities = with_runner(user_id, await activities_for(db, user_id, ids))
        active = [i for i in ids if activities.get(i) is not None][
            :DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT
        ]
        recent = [i for i in ids if i not in run_logs][:DASHBOARD_RECENT_CONVERSATIONS_LIMIT]
        wanted = set(active) | set(recent)
        summaries = await summaries_query(db, user_id, ids=list(wanted)) if wanted else []

    summaries.sort(key=lambda c: c.last_message_at, reverse=True)
    waiting = [c.id for c in summaries if c.activity == ConversationActivity.NEEDS_INPUT][
        :DASHBOARD_PAUSES_LIMIT
    ]
    paused = await read_paused_turns(user_id, waiting)
    rows: list[DashboardConversation] = []
    for summary in summaries:
        turn = paused.get(summary.id)
        pause = (
            DashboardPause(reason=turn.reason.value, confirm=active_confirm(turn))
            if turn is not None
            else None
        )
        rows.append(DashboardConversation(conversation=summary, pause=pause))
    return rows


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
        .limit(DASHBOARD_RUNNING_RUNS_LIMIT)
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
        # An admin blueprint runs as the persona through which the caller reaches
        # it (connected and usable) - the same rule the run itself uses.
        run_personas = await blueprint_run_personas(
            db, {r.blueprint_id for r in rows if r.own_persona_id is None}, user_id
        )
        conversation_by_run: dict[UUID, UUID] = {}
        for run_id, conversation_id in (
            await db.execute(
                select(AutomationRunDelivery.run_id, AutomationRunDelivery.conversation_id)
                .where(AutomationRunDelivery.run_id.in_([r.AutomationRun.id for r in rows]))
                .order_by(AutomationRunDelivery.created_at)
            )
        ).all():
            conversation_by_run[run_id] = conversation_id  # the latest wins

    def persona_of(r) -> UUID | None:
        if r.own_persona_id is not None:
            return r.own_persona_id
        found = run_personas.get(r.blueprint_id)
        return found[0] if found is not None else None

    def to_out(r) -> DashboardRun:
        run = r.AutomationRun
        return DashboardRun(
            run_id=run.id,
            automation_id=r.blueprint_id,
            display_name=r.display_name,
            persona_id=persona_of(r),
            status=run.status,
            trigger=run.trigger,
            started_at=run.started_at,
            finished_at=run.finished_at,
            conversation_id=conversation_by_run.get(run.id),
            token_usage=run.token_usage if show_tokens else None,
        )

    return [to_out(r) for r in running], [to_out(r) for r in recent]
