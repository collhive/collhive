"""Employee-facing accessible-persona reads.

Backs ``GET /api/personas`` (``backend/api/employee.py``), NOT admin-gated —
mirrors ``backend/services/rbac.py``'s own "Employee-facing accessible-skill
reads" section: HTTP-agnostic, takes a bare ``user_id`` (no admin audit row is
ever written from a read), delegates the actual precedence rule to
``backend.rbac.enforce`` rather than re-deriving it here.

Deliberately a SEPARATE module from ``backend/services/personas.py`` (the
admin Personas domain) rather than a new function appended to
it — that module's own docstring scopes itself to "admin authoring/display
only", and this read has a materially different accessibility rule (the
caller's own persona connections) and a
different transfer shape (``EmployeePersona``, not ``PersonaListItem``).

**Visible set — connections only.** The personas
an employee sees are exactly the ones they are CONNECTED to
(``user_personas``) and that are enabled (``personas.enabled``) —
``backend.rbac.enforce.get_connected_personas``, shared by the list and by
the history read so the Workforce panel can expand every card it shows. The
same set is what a conversation may select
(``resolve_validated_persona_selection``) and what routing reads; the
grant-derived half and its transitional ``selectable`` flag are gone.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy import true as sa_true
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import EMPLOYEE_PERSONA_HISTORY_PER_AUTOMATION
from backend.db.constants import StepRole
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.configuration import McpServer
from backend.db.models.personas import PersonaAutomation
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.rbac.enforce import (
    attached_tools_by_persona,
    denied_tools,
    get_accessible_offers,
    get_connected_personas,
    unavailable_tools,
)
from backend.schemas.employee import (
    EmployeePersona,
    EmployeePersonaAutomation,
    EmployeePersonaHistory,
    EmployeePersonaHistoryRun,
    EmployeePersonaServer,
    EmployeePersonaTool,
)
from backend.services._automations_shared import latest_delivery_conversation_by_run
from backend.services._session import session
from backend.services.automation_names import EFFECTIVE_NAME
from backend.services.automation_tool_approvals import automations_needing_approval
from backend.services.environment_sessions import (
    personas_attaching_environment,
    personas_attaching_file_tools,
)
from backend.services.errors import NotFoundError


async def list_accessible_personas(user_id: UUID) -> list[EmployeePersona]:
    """Personas the caller sees in the picker and the Workforce panel — the
    caller's connected, enabled personas, in picker order (see
    the module docstring).

    ``skill_count`` is the number of skills each persona offers the caller
    (``get_accessible_offers`` grouped by persona) — the exact set a
    conversation selecting it routes among, and the same predicate the
    per-call gate applies (the count must never
    disagree with ``GET /api/skills``). One extra query for the whole
    result, grouped in Python.

    ``automations`` is resolved from the CALLER'S OWN ``automation_instances`` —
    joined to ``persona_automations`` via each instance's ``blueprint_id`` —
    never from the author-scoped ``backend.services.automations.list_automations``
    (which only returns blueprints the caller *authored*, i.e.
    ``automations.user_id == caller``). ``persona_automations`` attaches a
    persona to a **blueprint**, and the only writer of that table (the
    future admin-authoring surface) targets an ADMIN blueprint
    (``automations.user_id IS NULL``, published or not) — a caller who has *enabled* one owns a live
    ``automation_instances`` row but no ``automations`` row of their own, so
    the author-scoped list always missed it. Resolving from the instance
    side (``AutomationInstance.user_id == user_id``) covers that case, an
    admin blueprint regardless of ``published``, AND the caller's own
    private blueprint (today's only other reachable shape) uniformly, with
    no per-automation ``load_steps()``/webhook N+1 — two batched queries
    total (the instance/blueprint join, then the per-instance earliest
    TRIGGER-step ``next_run_at``), regardless of how many personas or
    attachments are listed.
    """
    async with session() as db:
        personas = await get_connected_personas(user_id, db)
        if not personas:
            return []

        counts_by_persona: dict[UUID, int] = {}
        for _skill, offering in await get_accessible_offers(user_id, db):
            counts_by_persona[offering.id] = counts_by_persona.get(offering.id, 0) + 1

        attachments_result = await db.execute(
            select(PersonaAutomation.persona_id, PersonaAutomation.automation_id).where(
                PersonaAutomation.persona_id.in_([p.id for p in personas])
            )
        )
        blueprint_ids_by_persona: dict[UUID, list[UUID]] = {}
        all_blueprint_ids: set[UUID] = set()
        for persona_id, automation_id in attachments_result.all():
            blueprint_ids_by_persona.setdefault(persona_id, []).append(automation_id)
            all_blueprint_ids.add(automation_id)

        automations_by_persona: dict[UUID, list[EmployeePersonaAutomation]] = {}
        if all_blueprint_ids:
            # The caller's OWN instance of any attached blueprint — admin
            # (shared) or private, published or not. Ownership lives on
            # AutomationInstance, never on the blueprint.
            instances_result = await db.execute(
                select(AutomationInstance, EFFECTIVE_NAME)
                .join(Automation, Automation.id == AutomationInstance.blueprint_id)
                .where(
                    AutomationInstance.user_id == user_id,
                    AutomationInstance.blueprint_id.in_(all_blueprint_ids),
                )
            )
            instance_rows = instances_result.all()
            instance_by_blueprint: dict[UUID, tuple[AutomationInstance, str]] = {
                instance.blueprint_id: (instance, display_name)
                for instance, display_name in instance_rows
            }

            # The earliest non-null next_run_at across each instance's own
            # TRIGGER step(s) — one batched, grouped query for every
            # instance found above (mirrors AutomationRow.tsx's own
            # earliestTriggerNextRun on the frontend; today's automations
            # have exactly one trigger step, but the graph model allows N).
            next_run_by_instance: dict[UUID, datetime] = {}
            instance_ids = [instance.id for instance, _ in instance_rows]
            if instance_ids:
                next_run_result = await db.execute(
                    select(
                        AutomationInstanceStep.instance_id,
                        func.min(AutomationInstanceStep.next_run_at),
                    )
                    .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
                    .where(
                        AutomationInstanceStep.instance_id.in_(instance_ids),
                        AutomationStep.role == StepRole.TRIGGER,
                        AutomationInstanceStep.next_run_at.isnot(None),
                    )
                    .group_by(AutomationInstanceStep.instance_id)
                )
                next_run_by_instance = dict(next_run_result.all())

            # "Needs tool approval" for the caller's own instances of admin
            # blueprints, from the same batched check as an own automation's.
            shared = list(
                (
                    await db.execute(
                        select(Automation).where(
                            Automation.id.in_(instance_by_blueprint),
                            Automation.user_id.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            needing_blueprints = await automations_needing_approval(db, user_id, shared)
            for persona_id, blueprint_ids in blueprint_ids_by_persona.items():
                entries = []
                for blueprint_id in blueprint_ids:
                    hit = instance_by_blueprint.get(blueprint_id)
                    if hit is None:
                        continue  # caller has not enabled this attached blueprint themselves
                    instance, display_name = hit
                    entries.append(
                        EmployeePersonaAutomation(
                            id=instance.id,
                            blueprint_id=blueprint_id,
                            display_name=display_name,
                            next_run_at=next_run_by_instance.get(instance.id),
                            enabled=instance.enabled,
                            status=instance.status,
                            run_log_conversation_id=instance.conversation_id,
                            needs_tool_approval=blueprint_id in needing_blueprints,
                        )
                    )
                automations_by_persona[persona_id] = entries

        # The caller's OWN automations on each persona (they
        # belong to one) — the same row as an admin blueprint's instance. The
        # persona list is the caller's connected, enabled personas, so a
        # dormant automation (persona unreachable) is never on a card.
        own_rows = (
            await db.execute(
                select(Automation.persona_id, AutomationInstance, EFFECTIVE_NAME, Automation)
                .join(
                    AutomationInstance,
                    and_(
                        AutomationInstance.blueprint_id == Automation.id,
                        AutomationInstance.user_id == user_id,
                    ),
                )
                .where(
                    Automation.user_id == user_id,
                    Automation.persona_id.in_([p.id for p in personas]),
                )
                .order_by(Automation.created_at, Automation.id)
            )
        ).all()
        if own_rows:
            own_next_run: dict[UUID, datetime] = dict(
                (
                    await db.execute(
                        select(
                            AutomationInstanceStep.instance_id,
                            func.min(AutomationInstanceStep.next_run_at),
                        )
                        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
                        .where(
                            AutomationInstanceStep.instance_id.in_(
                                [inst.id for _pid, inst, _name, _auto in own_rows]
                            ),
                            AutomationStep.role == StepRole.TRIGGER,
                            AutomationInstanceStep.next_run_at.isnot(None),
                        )
                        .group_by(AutomationInstanceStep.instance_id)
                    )
                ).all()
            )
            needing = await automations_needing_approval(
                db, user_id, [automation for *_rest, automation in own_rows]
            )
            for persona_id, instance, display_name, own_automation in own_rows:
                listed = automations_by_persona.setdefault(persona_id, [])
                if any(e.id == instance.id for e in listed):
                    continue
                listed.append(
                    EmployeePersonaAutomation(
                        id=instance.id,
                        blueprint_id=instance.blueprint_id,
                        display_name=display_name,
                        next_run_at=own_next_run.get(instance.id),
                        enabled=instance.enabled,
                        status=instance.status,
                        run_log_conversation_id=instance.conversation_id,
                        needs_tool_approval=own_automation.id in needing,
                    )
                )

        servers_by_persona = await _attached_servers(db, user_id, [p.id for p in personas])
        with_environment = await personas_attaching_environment(
            db, user_id, [p.id for p in personas]
        )
        with_file_tools = await personas_attaching_file_tools(db, user_id, [p.id for p in personas])

    return [
        EmployeePersona(
            id=p.id,
            name=p.name,
            description=p.description,
            icon_url=p.icon_url,
            skill_count=counts_by_persona.get(p.id, 0),
            automations=automations_by_persona.get(p.id, []),
            servers=servers_by_persona.get(p.id, []),
            attaches_environment=p.id in with_environment,
            attaches_file_tools=p.id in with_file_tools,
        )
        for p in personas
    ]


async def _attached_servers(
    db: AsyncSession, user_id: UUID, persona_ids: list[UUID]
) -> dict[UUID, list[EmployeePersonaServer]]:
    """Each persona's attached tools, grouped by server — what its own run is offered, before the
    per-user
    narrowing: a tool the caller's security profile denies, or their own
    per-user tool view does not show, is listed ``restricted`` (it
    is not offered to the model). Servers by display name, tools by name.
    A constant number of statements plus one manifest read per server."""
    attached = await attached_tools_by_persona(persona_ids, db)
    pairs = {
        (server_id, tool)
        for by_server in attached.values()
        for server_id, tools in by_server.items()
        for tool in tools
    }
    if not pairs:
        return {}
    restricted = await denied_tools(user_id, pairs, db) | await unavailable_tools(
        user_id, pairs, db
    )
    server_ids = {server_id for server_id, _tool in pairs}
    servers: dict[UUID, McpServer] = {
        server.id: server
        for server in (await db.execute(select(McpServer).where(McpServer.id.in_(server_ids))))
        .scalars()
        .all()
    }
    meta = {sid: await resolve_server_tools(db, servers[sid]) for sid in servers}
    out: dict[UUID, list[EmployeePersonaServer]] = {}
    for persona_id, by_server in attached.items():
        out[persona_id] = [
            EmployeePersonaServer(
                mcp_server_id=server_id,
                display_name=servers[server_id].display_name,
                tools=[
                    EmployeePersonaTool(
                        name=tool,
                        description=(meta[server_id].get(tool) or {}).get("description"),
                        restricted=(server_id, tool) in restricted,
                    )
                    for tool in sorted(tools)
                ],
            )
            for server_id, tools in sorted(
                by_server.items(), key=lambda kv: servers[kv[0]].display_name.lower()
            )
        ]
    return out


async def get_persona_history(
    user_id: UUID, persona_id: UUID, *, limit: int
) -> EmployeePersonaHistory:
    """The persona track record — ``GET /api/personas/{id}/history``. Backs the "Recent runs" list
    on the
    expanded Workforce persona card. (decision 2026-10-20)
    the card's "Recent conversations" are the sidebar's conversation groups
    (``backend.services.conversation_groups``), no longer a field here.

    ``runs`` — the caller's OWN ``automation_runs``,
    newest first across every one of the caller's OWN instances of a blueprint
    attached to this persona via ``persona_automations`` — the same "attached blueprint -> caller's
    own instance"
    resolution ``list_accessible_personas``'s ``automations`` field
    uses above, reused here rather than re-derived. ``conversation_id``
    is resolved exactly like ``list_automation_runs``'s own
    (``backend/services/automations.py``): the MOST RECENT
    ``automation_run_deliveries`` row per run, batched over every
    listed run in one follow-up query — never N+1.

    Raises ``NotFoundError`` (404) when *persona_id* does not exist OR is
    not one the caller can see — the SAME set ``list_accessible_personas``
    shows (connected + enabled), deliberately indistinguishable
    (a persona the caller can't see is a 404, like the other
    persona routes), never a 403: an id outside
    the caller's reachable set carries no information about whether it
    exists at all.
    """
    async with session() as db:
        visible = await get_connected_personas(user_id, db)
        if persona_id not in {p.id for p in visible}:
            raise NotFoundError("Persona not found")

        # --- Recent automation runs (bounded query) ---
        # The caller's automations on this persona: the admin blueprints it
        # attaches (``persona_automations``) AND the caller's OWN automations
        # that belong to it (``automations.persona_id``) - the
        # same two sources the card's ``automations`` list is built from.
        attached_ids = list(
            (
                await db.execute(
                    select(PersonaAutomation.automation_id).where(
                        PersonaAutomation.persona_id == persona_id
                    )
                )
            )
            .scalars()
            .all()
        )
        own_ids = list(
            (
                await db.execute(
                    select(Automation.id).where(
                        Automation.user_id == user_id, Automation.persona_id == persona_id
                    )
                )
            )
            .scalars()
            .all()
        )
        blueprint_ids = list({*attached_ids, *own_ids})

        runs: list[EmployeePersonaHistoryRun] = []
        if blueprint_ids:
            # The caller's own instance of any blueprint attached to this
            # persona — mirrors list_accessible_personas' identical join
            # above (never the author-scoped list_automations, which would
            # miss the caller's own instance of an ADMIN blueprint).
            instance_rows = (
                await db.execute(
                    select(
                        AutomationInstance.id,
                        AutomationInstance.blueprint_id,
                        EFFECTIVE_NAME,
                    )
                    .join(Automation, Automation.id == AutomationInstance.blueprint_id)
                    .where(
                        AutomationInstance.user_id == user_id,
                        AutomationInstance.blueprint_id.in_(blueprint_ids),
                    )
                )
            ).all()
            instance_info: dict[UUID, tuple[UUID, str]] = {
                instance_id: (blueprint_id, display_name)
                for instance_id, blueprint_id, display_name in instance_rows
            }

            if instance_info:
                # At most this many runs of EACH automation are read
                # (then reduced to `limit` distinct rows each, below), so a busy
                # automation cannot crowd the others out.
                # A per-instance LATERAL subquery (ORDER BY started_at DESC
                # LIMIT n) walks ix_automation_runs_instance_started and stops
                # after n rows of each instance, whatever its run count (a
                # row_number() window numbered every run an instance ever made).
                newest = (
                    select(AutomationRun.id.label("run_id"))
                    .where(AutomationRun.instance_id == AutomationInstance.id)
                    .order_by(AutomationRun.started_at.desc())
                    .limit(max(limit, EMPLOYEE_PERSONA_HISTORY_PER_AUTOMATION))
                    .correlate(AutomationInstance)
                    .lateral()
                )
                run_rows = (
                    (
                        await db.execute(
                            select(AutomationRun)
                            .select_from(AutomationInstance)
                            .join(newest, sa_true())
                            .join(AutomationRun, AutomationRun.id == newest.c.run_id)
                            .where(AutomationInstance.id.in_(instance_info.keys()))
                            .order_by(AutomationRun.started_at.desc())
                        )
                    )
                    .scalars()
                    .all()
                )

                if run_rows:
                    # The batched "most recent
                    # delivery per run" lookup (incl. the
                    # tiebreak/last-write-wins rationale) now lives in ONE
                    # place, shared with automations.py::list_automation_runs
                    # — see that helper's own docstring.
                    conversation_by_run = await latest_delivery_conversation_by_run(
                        db, [r.id for r in run_rows]
                    )

                    # *limit* is the rows listed PER AUTOMATION (a
                    # distinct delivery thread, or a run that left none), not a
                    # total, so a busy automation never hides the others'. A
                    # "single"-mode thread delivered to by many runs is one row,
                    # labelled by its latest run.
                    seen_threads: dict[UUID, set[UUID]] = {}
                    rows_per_instance: dict[UUID, int] = {}
                    for r in run_rows:
                        if rows_per_instance.get(r.instance_id, 0) >= limit:
                            continue
                        conversation_id = conversation_by_run.get(r.id)
                        if conversation_id is not None:
                            seen = seen_threads.setdefault(r.instance_id, set())
                            if conversation_id in seen:
                                continue
                            seen.add(conversation_id)
                        rows_per_instance[r.instance_id] = (
                            rows_per_instance.get(r.instance_id, 0) + 1
                        )
                        blueprint_id, display_name = instance_info[r.instance_id]
                        runs.append(
                            EmployeePersonaHistoryRun(
                                id=r.id,
                                automation_id=blueprint_id,
                                display_name=display_name,
                                status=r.status,
                                started_at=r.started_at,
                                finished_at=r.finished_at,
                                conversation_id=conversation_id,
                                cut_off_steps=r.cut_off_steps,
                            )
                        )

    return EmployeePersonaHistory(runs=runs)
