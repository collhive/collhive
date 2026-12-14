"""Service layer for the employee-facing Deliveries read.

Backs ``GET /api/automations/deliveries`` (``backend/api/automations.py``) —
the chat's delivery-thread strip (the sidebar's Deliveries section was
removed), one entry per chat-bound
``automation_run_deliveries`` row, newest first. A deliberately separate
module from ``backend/services/automations.py`` (definition CRUD/run-state)
and the other three capability-scoped automations service modules named on
that file's own docstring — this is a single, narrow, read-only query over a
join those modules have no other reason to open.

Ownership boundary: every row returned is scoped to the caller's OWN
``automation_instances.user_id`` — enforced in the query itself (the join
below), the same "a 404/empty result is indistinguishable from another
user's data" posture as every other automations read in this codebase.

bounded per-instance, not O(the caller's lifetime
deliveries).** A plain ``ORDER BY automation_runs.started_at DESC LIMIT
:limit`` over every delivery the caller's instances have EVER produced
cannot use ``ix_automation_runs_instance_started`` (that index is scoped
per-instance; the filter here is per-*user*, i.e. across N instances) — the
planner materializes and top-N heapsorts the caller's ENTIRE delivery
history on every sidebar load (confirmed by ``EXPLAIN (ANALYZE, BUFFERS)``:
~200k buffer hits / 211ms at 50k lifetime deliveries for a 20-row page).
Rewritten as a ``LATERAL`` join: for each
of the caller's own instances (typically a handful), pull that instance's
own most-recent-``limit`` (delivery, run) rows using
``ix_automation_runs_instance_started``'s existing ``(instance_id,
started_at DESC)`` ordering to drive the scan — no new index needed — then
merge and re-``LIMIT`` across instances at the top level. Bounding by
DELIVERIES (not runs) inside the lateral subquery, rather than the simpler
"top-`limit` runs, then join to deliveries", is deliberate: a run whose
graph never reaches a ``delivery/chat`` step produces no delivery row at
all, so bounding by runs first could silently drop an older run's
delivery behind more recent, delivery-less runs from the same instance.
Bounding by the (run ⋈ delivery) join itself cannot under-count for that
reason — it only ever discards rows once ``limit`` real deliveries have
already been found for that instance.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select, true

from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
)
from backend.db.models.conversations import Message
from backend.db.models.personas import PersonaAutomation
from backend.schemas.automations import AutomationDeliveryOut
from backend.services._session import session
from backend.services.automation_names import EFFECTIVE_NAME


async def list_recent_deliveries(user_id: UUID, *, limit: int) -> list[AutomationDeliveryOut]:
    """The caller's own chat-bound run deliveries, newest first.

     See the module docstring for the ``LATERAL`` shape this compiles to.
    A per-row correlated subquery computes
     ``message_count`` — bounded to exactly the returned page, never a
     separate round trip per row — and one batched follow-up query resolves
     each delivered blueprint's first attached persona (``persona_automations``,
     ordered by attachment recency) — never one persona lookup per row.
    """
    recent_deliveries_for_instance = (
        select(
            AutomationRunDelivery.id,
            AutomationRunDelivery.conversation_id,
            AutomationRunDelivery.run_id,
            AutomationRun.started_at,
            AutomationRun.status,
            AutomationRun.token_usage,
        )
        .select_from(AutomationRunDelivery)
        .join(AutomationRun, AutomationRun.id == AutomationRunDelivery.run_id)
        .where(AutomationRun.instance_id == AutomationInstance.id)
        .order_by(AutomationRun.started_at.desc())
        .limit(limit)
        .lateral("recent_deliveries")
    )

    message_count = (
        select(func.count(Message.id))
        .where(
            Message.conversation_id == recent_deliveries_for_instance.c.conversation_id,
            Message.automation_run_id == recent_deliveries_for_instance.c.run_id,
        )
        .correlate(recent_deliveries_for_instance)
        .scalar_subquery()
    )

    async with session() as db:
        rows = (
            await db.execute(
                select(
                    recent_deliveries_for_instance.c.id,
                    recent_deliveries_for_instance.c.conversation_id,
                    recent_deliveries_for_instance.c.run_id,
                    recent_deliveries_for_instance.c.started_at,
                    recent_deliveries_for_instance.c.status,
                    recent_deliveries_for_instance.c.token_usage,
                    AutomationInstance.id.label("instance_id"),
                    AutomationInstance.blueprint_id,
                    EFFECTIVE_NAME.label("display_name"),  # the owner's own name
                    Automation.persona_id.label("own_persona_id"),
                    message_count.label("message_count"),
                )
                .select_from(AutomationInstance)
                .join(Automation, Automation.id == AutomationInstance.blueprint_id)
                .join(recent_deliveries_for_instance, true())
                .where(AutomationInstance.user_id == user_id)
                .order_by(recent_deliveries_for_instance.c.started_at.desc())
                .limit(limit)
            )
        ).all()
        if not rows:
            return []

        blueprint_ids = {r.blueprint_id for r in rows}
        persona_rows = (
            await db.execute(
                select(PersonaAutomation.automation_id, PersonaAutomation.persona_id)
                .where(PersonaAutomation.automation_id.in_(blueprint_ids))
                .order_by(PersonaAutomation.created_at)
            )
        ).all()
        # First attachment wins (query already ordered by created_at) — a
        # blueprint attached to more than one persona surfaces only one.
        persona_by_blueprint: dict[UUID, UUID] = {}
        for blueprint_id, persona_id in persona_rows:
            persona_by_blueprint.setdefault(blueprint_id, persona_id)

        return [
            AutomationDeliveryOut(
                id=r.id,
                conversation_id=r.conversation_id,
                run_id=r.run_id,
                automation_id=r.blueprint_id,
                instance_id=r.instance_id,
                # An employee's OWN automation belongs to one
                # persona itself (no persona_automations row) — its delivery
                # thread is pinned to that persona, so the row shows it.
                persona_id=r.own_persona_id or persona_by_blueprint.get(r.blueprint_id),
                display_name=r.display_name,
                run_at=r.started_at,
                message_count=r.message_count,
                status=r.status,
                token_usage=r.token_usage,
            )
            for r in rows
        ]
