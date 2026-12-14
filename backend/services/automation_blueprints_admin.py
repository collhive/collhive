"""Service layer for the admin blueprint-AUTHORING domain — the first writer of
``automations.user_id IS NULL`` rows.

HTTP-agnostic (never imports or raises ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so it can be called by
both the REST handler (``backend/api/admin/automations.py``) and the Admin
Control MCP tools (``backend/admin_agent/tools/automation_blueprints.py`` /
``automation_blueprints_write.py``) — mirrors ``backend/services/personas.py``'s
and ``backend/services/automation_blocks.py``'s convention exactly.

**Why this is NOT a thin wrapper around ``backend/services/automation_graph.py``'s
``save_automation_graph``/``automation_out``, although it might look like it
should reuse "the same services the user composer uses" — read this before reaching
for either function here.** Both are fundamentally INSTANCE-coupled:
``automation_out`` builds an ``AutomationOut`` whose ``instance_id``/
``enabled``/``status``/``last_run_at`` fields are all non-optional, sourced
from the caller's own ``AutomationInstance`` row (see that function's
docstring); ``save_automation_graph`` raises ``InternalStateError`` outright
when ``load_own_instance`` finds none, and its reconciliation mints webhook
sidecars and recomputes the scheduler cursor keyed to that SAME instance.
An admin authoring a blueprint has NO instance of their own — a blueprint
can have zero, one, or many enablers, none of them the authoring admin — so
neither function has anything correct to return here. What IS genuinely
shared, and IS reused directly, without a second implementation:

  - ``AutomationGraphSave``/``GraphStepIn``/``GraphEdgeIn``/``GraphPathIn``/
    ``GraphValidationIssue``/``GraphValidateResponse`` (``backend/schemas/
    automations.py``) — the wire contract for "here is a candidate graph" has
    nothing instance-specific about it.
  - ``backend.services.automation_graph._compute_full_graph_issues`` — the
    FULL pre-write validation pipeline (identity/mint checks, PK-collision
    checks, the pure structural ``validate_graph``) both
    ``save_automation_graph`` and ``validate_automation_graph`` already
    share; a third caller here means a validation rule added to that one
    function still applies to all three, by construction.
  - ``backend.services.automation_graph.validate_automation_graph`` ITSELF —
    genuinely instance-free (it never touches ``AutomationInstance`` at
    all), so it is called here UNMODIFIED with ``user_id=None`` (that
    function's ownership check, ``automation.user_id != user_id``, already
    does the right thing for ``None == None``).
  - ``backend.services._automations_shared.load_steps`` — used unmodified.
    ``mint_trigger_webhook`` is ALSO used here now: a save that ADDS a new ``trigger/webhook`` step
    to a
    blueprint with live instances creates one credential ROW per existing
    instance through the SAME helper ``enable_blueprint`` uses for a
    brand-new enabler — the returned secret is discarded here at write
    time, but that instance's owner can now mint
    themselves a usable one via ``POST .../instance/webhook/rotate``
    — see ``save_blueprint_graph``'s own docstring and
    ``BlueprintGraphSave.confirm_trigger_webhook_addition`` for why this
    is gated the same way the removal direction already was.

``save_blueprint_graph`` below therefore re-implements the RECONCILIATION
half of ``save_automation_graph`` (steps 1-3/6/8-9 of that function's own
numbered comments: recreate edges/paths wholesale, detach then delete
missing steps, update surviving steps in place, insert new steps, insert
paths then edges) but OMITS its scheduler-cursor-recompute step (10) for
an EXISTING instance-step (an admin edit to the blueprint's own default
must never silently reset an enabler's own overlay). A webhook credential is
not only minted at ENABLE time: a NEW ``trigger/webhook`` step now DOES mint one credential
ROW per existing instance here too (see ``mint_trigger_webhook``'s call
site below) — the secret itself is discarded here, but that instance's
owner can retrieve a usable one via ``POST .../instance/webhook/rotate``.
A PUBLISHED blueprint (exactly the one an admin edits) has instances to
apply to: a save now DOES reconcile ``automation_instance_steps`` for every
existing ``AutomationInstance`` of the blueprint — a step ADDED gets a
fresh instance-step row per instance (seeded from the new step's own
blueprint-default params; a trigger step's ``next_run_at`` computed the
same way ``enable_blueprint`` computes it for a brand new enabler), a step
REMOVED takes its instance-step rows with it via the existing ``ON DELETE
CASCADE`` (nothing new to write for that side), and a SURVIVING step's
instance-step row is left completely untouched (still step 4's "no
instance-step sync" — an enabler's own param override must never be
clobbered by an admin's edit to the blueprint's default, per the overlay
rule). Removing a ``trigger/webhook`` step while any instance exists is
refused (409) unless the request sets
``BlueprintGraphSave.confirm_trigger_webhook_removal`` — see that field's
own docstring for why (the cascade silently revokes third-party inbound
URLs). No optimistic-concurrency row lock either: unlike a user's own
automation (reachable from multiple browser tabs, or a webhook firing
mid-edit), an admin blueprint's graph-save has no comparable concurrent-
AUTHORING-writer story yet (there is exactly one authoring surface) — the
``version`` field is still REQUIRED on the wire (same ``AutomationGraphSave``
shape, extended by ``BlueprintGraphSave``) and still CHECKED against
``automation.updated_at``, just without a ``SELECT ... FOR UPDATE`` row
lock backing the check. (The running ENGINE mutates instance-step rows
independently of this authoring surface — e.g. a scheduler tick advancing
a trigger's cursor — which is a real, if narrow, concurrent-writer gap
this function's lack of a row lock does not close; recorded here rather
than silently ignored.)

**No "description" field**: no
``description`` column exists on ``automations``
(``backend/db/models/automations.py``'s ``Automation`` model has ``id``,
``user_id``, ``persona_id``, ``display_name``, ``published``,
``created_at`` and ``updated_at``), and no migration adds
one — only ``display_name`` is authored here.

**``delivery/webhook`` is rejected outright in an admin graph (422) — a
deliberate deferral.** ``_reject_delivery_webhook_steps``
below runs BEFORE ``_compute_full_graph_issues`` and short-circuits with
its own ``GraphValidationIssue`` if any payload step resolves to a
``delivery/webhook`` block: there is no per-enabler ``delivery_target_url``
concept at authoring time (that's collected per-instance, at ENABLE time,
via ``BlueprintEnableRequest.delivery_target_url``) for the shared
validator's own ``_identity_and_mint_issues`` to check against, and
inventing an authoring-time URL would either be meaningless (nobody's
instance exists yet) or misleading (an admin-set URL would silently apply
to every future enabler, which is not what the enable-time field means
today). ``trigger/webhook`` is unrestricted in COUNT
(the shared validator's
former cap of one NEW webhook-trigger step per save,
``too_many_new_webhook_triggers``, is retired; see ``automation_graph.
_identity_and_mint_issues``'s own docstring): a save may add any number
of new ``trigger/webhook`` steps, and ``save_blueprint_graph`` (which loops over every one of them)
gates
adding one (or more) to a blueprint with live instances behind
``BlueprintGraphSave.confirm_trigger_webhook_addition`` — a brand-new
enabler still gets their own USABLE credential per webhook-trigger step at
enable time exactly like any other trigger; a PRE-EXISTING enabler now
gets a credential ROW created for EACH new one too, on the confirmed save
(each row's minted secret is discarded here, but the
#``POST .../instance/webhook/rotate`` — extended to a per-step
``step_id`` param — now lets that enabler mint themselves a usable
one for any one of those rows, rather than being left with no row and a
trigger that can never fire at all).

Domain errors only (``backend/services/errors.py``): ``NotFoundError`` ->
404, ``ConflictError`` -> 409 (delete-while-instances-exist, stale graph
version), ``GraphValidationFailedError`` -> 422 with the field-addressable
issue list (imported from ``backend.services.automation_graph`` — the SAME
exception class ``save_automation_graph``/``validate_automation_graph``
raise, so a REST adapter can translate all three call sites identically).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.constants import (
    AUTOMATION_PATH_COLOR_PALETTE,
    CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION,
    CONFIRM_FLAG_TRIGGER_WEBHOOK_REMOVAL,
    CONFIRM_REQUIRED_CODE,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AutomationBlockKind,
    AutomationBlockSubtype,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationPath,
    AutomationStep,
)
from backend.schemas.automation_blueprints_admin import (
    BlueprintAdminCreate,
    BlueprintAdminDetail,
    BlueprintAdminEdgeOut,
    BlueprintAdminListItem,
    BlueprintAdminPatch,
    BlueprintAdminPathOut,
    BlueprintAdminStepOut,
    BlueprintGraphSave,
    PersonaSkillReadiness,
)
from backend.schemas.automations import (
    AutomationGraphSave,
    BlockedWriteTool,
    GraphValidateResponse,
    GraphValidationIssue,
)
from backend.services import automation_approval_sync as approval_sync
from backend.services._automations_persona_steps import (
    StepRef,
    attached_personas,
    persona_skill_issues,
    persona_skill_readiness,
    persona_skill_readiness_batch,
)
from backend.services._automations_shared import (
    compute_next_run_at,
    load_steps,
    mint_trigger_webhook,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.automation_graph import (
    GraphValidationFailedError,
    _compute_full_graph_issues,
)
from backend.services.automation_graph import validate_automation_graph as _validate_graph_core
from backend.services.automation_names import announce_renamed_conversations, follow_rename
from backend.services.automation_tool_approvals import ClassifyMemo, approvable_tools
from backend.services.automation_writes import automations_allow_writes
from backend.services.errors import ConflictError, NotFoundError
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)


async def _load_admin_blueprint(db: AsyncSession, blueprint_id: UUID) -> Automation:
    """Load an admin-authored blueprint (``user_id IS NULL``) by id — never
    a user's own private blueprint, regardless of id collision (impossible
    in practice, but this scoping is what makes that structurally true
    rather than merely likely). Raises ``NotFoundError`` (404) for an
    unknown id OR a private (``user_id IS NOT NULL``) one — indistinguishable,
    mirroring ``load_automation_owned_by``'s own posture elsewhere in this
    domain.

    Always eager-loads ``.steps`` (``options=[selectinload(...)]`` on
    ``db.get`` — the same pattern ``backend/services/personas.py::
    attach_skill_to_persona`` uses) — every caller of this helper eventually
    passes the result to ``_blueprint_detail``, whose ``steps`` fallback
    reads ``blueprint.steps`` directly; a plain, un-eager-loaded access to an
    async-session-managed relationship raises ``MissingGreenlet`` (found by
    the integration tests exercising update/publish/unpublish)
    rather than transparently lazy-loading.
    """
    blueprint = await db.get(
        Automation,
        blueprint_id,
        options=[selectinload(Automation.steps)],
        # populate_existing=True: without it, AsyncSession.get() skips
        # re-querying (and so skips applying `options`) whenever the row is
        # already in the session's identity map — e.g. this same automation
        # was just `db.add()`ed and committed earlier in the SAME session/
        # request (every test in this file does exactly that) — which
        # leaves `.steps` unloaded and crashes on access (MissingGreenlet).
        # See backend/services/skills.py::get_skill /
        # backend/services/personas.py::attach_skill_to_persona for the
        # same fix, same reason.
        populate_existing=True,
    )
    if blueprint is None or blueprint.user_id is not None:
        raise NotFoundError("Automation blueprint not found")
    return blueprint


async def _instance_counts(
    db: AsyncSession, blueprint_ids: list[UUID]
) -> dict[UUID, tuple[int, int]]:
    """Returns ``{blueprint_id: (total_instance_count, enabled_instance_count)}``
    The second element is a
        Postgres ``COUNT(...) FILTER (WHERE ...)``, one query, not a second
        round-trip) because the admin Overview's "Active automations" metric
        needs "how many are actually enabled," not the raw total every OTHER caller
        uses."""
    if not blueprint_ids:
        return {}
    result = await db.execute(
        select(
            AutomationInstance.blueprint_id,
            func.count(AutomationInstance.id),
            func.count(AutomationInstance.id).filter(AutomationInstance.enabled.is_(True)),
        )
        .where(AutomationInstance.blueprint_id.in_(blueprint_ids))
        .group_by(AutomationInstance.blueprint_id)
    )
    return {bp_id: (total, enabled) for bp_id, total, enabled in result.all()}


def _blueprint_list_item(
    blueprint: Automation,
    instance_count: int,
    enabled_instance_count: int,
    *,
    readiness: PersonaSkillReadiness,
    writes: bool = False,
    writes_blocked: bool = False,
) -> BlueprintAdminListItem:
    return BlueprintAdminListItem(
        writes=writes,
        writes_blocked=writes_blocked,
        id=blueprint.id,
        display_name=blueprint.display_name,
        published=blueprint.published,
        persona_skill_readiness=readiness,
        instance_count=instance_count,
        enabled_instance_count=enabled_instance_count,
        created_at=blueprint.created_at,
        updated_at=blueprint.updated_at,
    )


async def _admin_preview(
    db: AsyncSession,
    blueprint: Automation,
    steps: list[AutomationStep],
    memo: ClassifyMemo | None = None,
) -> dict[UUID, list[BlockedWriteTool]]:
    """The "Writes" badge of an admin blueprint's steps: ``{step_id: [write tool]}`` for every AI
    step - each tool the step could call
    that WRITES, through each persona the blueprint is attached to (named in ``persona_name``,
    so the composer groups them by persona) plus the step skill's declared tools. A blueprint
    has no owner, so this is the worst case across personas; it is informational only - each
    employee who enables the blueprint approves the tools for their own instance. Computed by
    the same ``approvable_tools`` the approval dialog and the run use, with no employee (no
    profile or tool view applies), so the badge never disagrees with what an enabler is asked
    to approve. A step with no write tool is absent."""
    if not steps:
        return {}
    # With the workspace switch off every automation is read-only: `approval` stays NULL, so the
    # composer shows the blocked marker, not "each enabler approves".
    approval = "per_enabler" if await automations_allow_writes(db) else None
    personas = await attached_personas(db, blueprint.id)
    memo = memo or ClassifyMemo()
    out: dict[UUID, list[BlockedWriteTool]] = {}
    for step in steps:
        entries: list[BlockedWriteTool] = []
        seen: set[tuple[UUID, str, str | None]] = set()
        for persona_id, persona_name in personas or [(None, None)]:
            for tool in await approvable_tools(
                db, None, blueprint, step, memo, persona_id=persona_id
            ):
                if not tool.writes:
                    continue
                name = persona_name if tool.via == "persona" else None
                key = (tool.mcp_server_id, tool.mcp_tool, name)
                if key in seen:
                    continue
                seen.add(key)
                entries.append(
                    BlockedWriteTool(
                        server=tool.server,
                        tool=tool.mcp_tool,
                        via=tool.via,
                        persona_name=name,
                        mcp_server_id=tool.mcp_server_id,
                        approval=approval,
                    )
                )
        if entries:
            out[step.id] = entries
    return out


async def _persona_pair_issues(
    db: AsyncSession, blueprint_id: UUID, steps: list[StepRef]
) -> list[GraphValidationIssue]:
    """Every persona the blueprint is attached to must offer each
    ``library_skill`` step's skill — one
    ``persona_does_not_offer_skill`` issue per miss, naming the step and the
    skill."""
    return await persona_skill_issues(
        db, steps=steps, personas=await attached_personas(db, blueprint_id)
    )


def _stored_step_refs(blueprint: Automation) -> list[StepRef]:
    return [
        StepRef(step_id=s.id, block_id=s.block_id, position=s.position)
        for s in (blueprint.steps or [])
    ]


async def _readiness(
    db: AsyncSession, blueprint: Automation, steps: list[AutomationStep] | None = None
) -> PersonaSkillReadiness:
    """``persona_skill_readiness`` for one blueprint over its stored steps (or *steps*, when the
    caller holds the
    fresh list)."""
    refs = (
        [StepRef(step_id=s.id, block_id=s.block_id, position=s.position) for s in steps]
        if steps is not None
        else _stored_step_refs(blueprint)
    )
    return await persona_skill_readiness(db, blueprint_id=blueprint.id, steps=refs)


def _blueprint_detail(
    blueprint: Automation,
    instance_count: int,
    enabled_instance_count: int,
    *,
    preview: dict[UUID, list[BlockedWriteTool]],
    readiness: PersonaSkillReadiness,
    steps: list[AutomationStep] | None = None,
    edges: list[AutomationEdge] | None = None,
    paths: list[AutomationPath] | None = None,
) -> BlueprintAdminDetail:
    return BlueprintAdminDetail(
        writes=bool(preview),
        id=blueprint.id,
        display_name=blueprint.display_name,
        published=blueprint.published,
        persona_skill_readiness=readiness,
        instance_count=instance_count,
        enabled_instance_count=enabled_instance_count,
        created_at=blueprint.created_at,
        updated_at=blueprint.updated_at,
        steps=[
            BlueprintAdminStepOut(
                id=s.id,
                block_id=s.block_id,
                role=s.role,
                position=s.position,
                params=s.params,
                output_key=s.output_key,
                container_step_id=s.container_step_id,
                blocked_write_tools=list(preview.get(s.id, [])),
            )
            for s in (steps if steps is not None else (blueprint.steps or []))
        ],
        edges=[
            BlueprintAdminEdgeOut(
                id=e.id,
                from_step_id=e.from_step_id,
                to_step_id=e.to_step_id,
                outcome_key=e.outcome_key,
            )
            for e in (edges or [])
        ],
        paths=[
            BlueprintAdminPathOut(
                id=p.id,
                condition_step_id=p.condition_step_id,
                outcome_key=p.outcome_key,
                name=p.name,
                color=p.color,
                when=p.when,
            )
            for p in (paths or [])
        ],
    )


async def list_blueprints() -> list[BlueprintAdminListItem]:
    """Every blueprint (``automations.user_id IS NULL``), published or not —
    the admin author's own view, unlike ``GET /api/automations/blueprints``
    (the employee-facing surface, which shows a blueprint only if it is
    published OR the caller already has their own instance of it; it is NOT "published
    blueprints only")."""
    async with session() as db:
        result = await db.execute(
            select(Automation)
            .where(Automation.user_id.is_(None))
            .options(selectinload(Automation.steps))
            .order_by(Automation.display_name)
        )
        blueprints = list(result.scalars().all())
        counts = await _instance_counts(db, [b.id for b in blueprints])
        # One batched pass for every blueprint.
        readiness = await persona_skill_readiness_batch(
            db, [(b.id, _stored_step_refs(b)) for b in blueprints]
        )
        memo = ClassifyMemo()
        allowed = await automations_allow_writes(db)
        return [
            _blueprint_list_item(
                b,
                *counts.get(b.id, (0, 0)),
                readiness=readiness[b.id],
                writes=(writes := bool(await _admin_preview(db, b, list(b.steps or []), memo))),
                writes_blocked=writes and not allowed,
            )
            for b in blueprints
        ]


async def get_blueprint(blueprint_id: UUID) -> BlueprintAdminDetail:
    """Full detail of one admin blueprint, including its graph.

    Raises ``NotFoundError`` (404) if ``blueprint_id`` doesn't exist or is
    not an admin blueprint.
    """
    async with session() as db:
        result = await db.execute(
            select(Automation)
            .where(Automation.id == blueprint_id, Automation.user_id.is_(None))
            .options(
                selectinload(Automation.steps),
                selectinload(Automation.edges),
                selectinload(Automation.paths),
            )
        )
        blueprint = result.scalar_one_or_none()
        if blueprint is None:
            raise NotFoundError("Automation blueprint not found")
        counts = await _instance_counts(db, [blueprint.id])
        total, enabled = counts.get(blueprint.id, (0, 0))
        return _blueprint_detail(
            blueprint,
            total,
            enabled,
            preview=await _admin_preview(db, blueprint, list(blueprint.steps or [])),
            readiness=await _readiness(db, blueprint),
            edges=list(blueprint.edges or []),
            paths=list(blueprint.paths or []),
        )


async def create_blueprint(actor: Actor, body: BlueprintAdminCreate) -> BlueprintAdminDetail:
    """Create a new, EMPTY admin blueprint (``published=False``, zero
    steps). Raises ``ValidationError``-shaped 422 via pydantic if
    ``display_name`` is missing (schema-level); no further validation here —
    storing a blueprint with zero steps is a valid STATE (it's what every
    fresh blueprint starts as), it just isn't a SAVEABLE graph yet
    (``save_blueprint_graph`` rejects a payload with no trigger step,
    ``no_trigger_step`` — see that function's own docstring) until composed.
    """
    async with session() as db:
        blueprint = Automation(
            user_id=None,
            display_name=body.display_name,
            published=False,
        )
        db.add(blueprint)
        await db.commit()
        await db.refresh(blueprint)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.BLUEPRINT_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(blueprint.id),
                "display_name": body.display_name,
            },
            tables_written=["automations"],
        )
        # steps=[] explicitly — a freshly created blueprint has none, and
        # `db.refresh` above did not eager-load the relationship (a plain
        # access would MissingGreenlet, same reasoning as
        # `_load_admin_blueprint`'s own docstring).
        return _blueprint_detail(
            blueprint, 0, 0, preview={}, readiness=await _readiness(db, blueprint, []), steps=[]
        )


async def update_blueprint(
    actor: Actor, blueprint_id: UUID, patch: BlueprintAdminPatch
) -> BlueprintAdminDetail:
    """Partially update a blueprint's ``display_name``. Raises
    ``NotFoundError`` (404) if ``blueprint_id`` doesn't exist or isn't an
    admin blueprint."""
    async with session() as db:
        blueprint = await _load_admin_blueprint(db, blueprint_id)
        updates = patch.model_dump(exclude_unset=True)
        old_name = blueprint.display_name
        for field, value in updates.items():
            setattr(blueprint, field, value)
        blueprint.updated_at = datetime.now(UTC)
        # The conversations the blueprint made follow the new name for every
        # enabler who did not give the automation a name of their own (in this same
        # transaction; never refused over any employee's names).
        followed: list = []
        if blueprint.display_name != old_name:
            no_override = (
                (
                    await db.execute(
                        select(AutomationInstance.id).where(
                            AutomationInstance.blueprint_id == blueprint_id,
                            AutomationInstance.display_name.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            followed = await follow_rename(
                db,
                instance_ids=list(no_override),
                old_name=old_name,
                new_name=blueprint.display_name,
            )
        await db.commit()
        announce_renamed_conversations(followed)
        # No db.refresh() here (found by the integration tests):
        # the session has expire_on_commit=False, so blueprint's in-memory
        # attributes (set above, right before commit) are already accurate
        # — a refresh would only EXPIRE the `.steps` relationship
        # `_load_admin_blueprint` eager-loaded, forcing an async lazy-load
        # on the `_blueprint_detail` access below, which raises
        # MissingGreenlet outside an awaited context.

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.BLUEPRINT_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"id": str(blueprint_id), **updates},
            tables_written=["automations"],
        )
        counts = await _instance_counts(db, [blueprint.id])
        return _blueprint_detail(
            blueprint,
            *counts.get(blueprint.id, (0, 0)),
            preview=await _admin_preview(db, blueprint, list(blueprint.steps or [])),
            readiness=await _readiness(db, blueprint),
        )


async def delete_blueprint(actor: Actor, blueprint_id: UUID) -> None:
    """Delete an admin blueprint (and its steps/edges/paths, CASCADE).

    Raises ``NotFoundError`` (404) if ``blueprint_id`` doesn't exist or
    isn't an admin blueprint. Raises ``ConflictError`` (409) if ANY
    ``AutomationInstance`` still references it — mirrors
    ``backend.services.automations.delete_automation``'s posture: a
    blueprint with live enablers cannot be deleted out from under them
    (``AutomationInstance.blueprint_id`` is ``ON DELETE RESTRICT``, so this
    is a pre-check for a clean 409 rather than relying on a raw
    ``IntegrityError``).
    """
    async with session() as db:
        blueprint = await _load_admin_blueprint(db, blueprint_id)

        instance_count = (
            await db.execute(
                select(func.count(AutomationInstance.id)).where(
                    AutomationInstance.blueprint_id == blueprint_id
                )
            )
        ).scalar_one()
        if instance_count:
            raise ConflictError(
                f"Cannot delete this blueprint: {instance_count} user(s) currently have it "
                "enabled. Ask them to disable it first, or wait for them to."
            )

        await db.delete(blueprint)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.BLUEPRINT_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"deleted_id": str(blueprint_id)},
            tables_written=[
                "automations",
                "automation_steps",
                "automation_edges",
                "automation_paths",
                # The delete also CASCADEs these two
                # (confirmed live: attach a persona, delete the blueprint,
                # the persona_automations row is gone and the persona's
                # detail view goes back to automations=[]) — named
                # explicitly, since audit_admin_actions is the append-only
                # record of what actually changed.
                "persona_automations",
                "automation_trigger_webhooks",
                "automation_delivery_webhooks",
            ],
        )


async def publish_blueprint(actor: Actor, blueprint_id: UUID) -> BlueprintAdminDetail:
    """Publish a blueprint — makes it visible on ``GET
    /api/automations/blueprints`` to a caller with no instance of it yet.
    An unpublished blueprint with no caller instance IS invisible there —
    but one with a live ``AutomationInstance`` stays listed regardless of
    ``published`` (with ``published: false``, see ``BlueprintOut``'s own
    docstring and the publish-state note in this module's docstring) — publish state is
    NOT the sole visibility gate once an instance exists. Idempotent —
    publishing an already-published blueprint is a no-op 200, not a 409
    (same idempotency posture as ``attach_skill_to_persona``: nothing about
    "make this visible" is destructive or surprising to repeat).
    """
    async with session() as db:
        blueprint = await _load_admin_blueprint(db, blueprint_id)
        # Publish re-validates the pair — every
        # attached persona offers each step's skill.
        issues = await _persona_pair_issues(db, blueprint.id, _stored_step_refs(blueprint))
        if issues:
            raise GraphValidationFailedError(issues)
        if not blueprint.published:
            blueprint.published = True
            blueprint.updated_at = datetime.now(UTC)
            await db.commit()
            # No db.refresh() — see update_blueprint's own comment on why.
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.BLUEPRINT_PUBLISHED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={"id": str(blueprint_id)},
                tables_written=["automations"],
            )
        counts = await _instance_counts(db, [blueprint.id])
        return _blueprint_detail(
            blueprint,
            *counts.get(blueprint.id, (0, 0)),
            preview=await _admin_preview(db, blueprint, list(blueprint.steps or [])),
            readiness=await _readiness(db, blueprint),
        )


async def unpublish_blueprint(actor: Actor, blueprint_id: UUID) -> BlueprintAdminDetail:
    """Unpublish a blueprint — hidden from ``GET
    /api/automations/blueprints`` for anyone who does not already have an
    instance of it; an existing enabler keeps seeing their own row there,
    now with ``published: false`` (see this module's docstring).
    **unpublishing does NOT touch any existing ``AutomationInstance``** —
    an enabler who already has the blueprint enabled keeps running it
    exactly as before; only NEW enablement (``enable_blueprint`` still
    404s an unpublished blueprint regardless of who else can see it
    listed) is prevented. Idempotent, mirroring ``publish_blueprint``.
    """
    async with session() as db:
        blueprint = await _load_admin_blueprint(db, blueprint_id)
        if blueprint.published:
            blueprint.published = False
            blueprint.updated_at = datetime.now(UTC)
            await db.commit()
            # No db.refresh() — see update_blueprint's own comment on why.
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.BLUEPRINT_UNPUBLISHED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={"id": str(blueprint_id)},
                tables_written=["automations"],
            )
        counts = await _instance_counts(db, [blueprint.id])
        return _blueprint_detail(
            blueprint,
            *counts.get(blueprint.id, (0, 0)),
            preview=await _admin_preview(db, blueprint, list(blueprint.steps or [])),
            readiness=await _readiness(db, blueprint),
        )


def _reject_delivery_webhook_steps(
    body: AutomationGraphSave, blocks_by_id: dict[UUID, AutomationBlock]
) -> list[GraphValidationIssue]:
    """A deliberate deferral — see this
    module's own docstring for the full rationale. Scoped to steps whose
    RESOLVED block is ``delivery/webhook``; a step referencing an unknown
    block_id is left to the shared validator's own ``unknown_block`` issue."""
    issues: list[GraphValidationIssue] = []
    for step in body.steps:
        block = blocks_by_id.get(step.block_id)
        if (
            block is not None
            and block.kind == AutomationBlockKind.DELIVERY.value
            and block.subtype == AutomationBlockSubtype.WEBHOOK.value
        ):
            issues.append(
                GraphValidationIssue(
                    code="admin_blueprint_delivery_webhook_unsupported",
                    message=(
                        "Admin-authored blueprints can only use a 'delivery/chat' "
                        "block today — 'delivery/webhook' is not yet supported for "
                        "shared blueprints."
                    ),
                    step_id=step.id,
                )
            )
    return issues


def _payload_step_refs(body: AutomationGraphSave) -> list[StepRef]:
    return [StepRef(step_id=s.id, block_id=s.block_id, position=s.position) for s in body.steps]


async def _blocks_by_id_for_payload(
    db: AsyncSession, body: AutomationGraphSave
) -> dict[UUID, AutomationBlock]:
    block_ids = {s.block_id for s in body.steps}
    if not block_ids:
        return {}
    result = await db.execute(select(AutomationBlock).where(AutomationBlock.id.in_(block_ids)))
    return {b.id: b for b in result.scalars().all()}


async def validate_blueprint_graph(
    blueprint_id: UUID, body: AutomationGraphSave
) -> GraphValidateResponse:
    """Read-only "would this save?" check for a candidate admin-blueprint
    graph — mirrors ``backend.services.automation_graph.validate_automation_graph``
    exactly (same shared validation pipeline), PLUS the delivery/webhook
    rejection ``save_blueprint_graph`` also enforces, so Validate and Save
    can never disagree about what would be accepted.

    Raises ``NotFoundError`` (404) if ``blueprint_id`` doesn't exist or
    isn't an admin blueprint (checked here rather than delegated, so this
    function never accidentally validates against a user's private
    blueprint of the same id).
    """
    async with session() as db:
        await _load_admin_blueprint(db, blueprint_id)

    core = await _validate_graph_core(None, blueprint_id, body)

    async with session() as db:
        blocks_by_id = await _blocks_by_id_for_payload(db, body)
        extra_issues = _reject_delivery_webhook_steps(body, blocks_by_id)
        extra_issues += await _persona_pair_issues(db, blueprint_id, _payload_step_refs(body))
    if extra_issues:
        return GraphValidateResponse(issues=[*extra_issues, *core.issues])
    return core


async def save_blueprint_graph(
    actor: Actor, blueprint_id: UUID, body: BlueprintGraphSave
) -> BlueprintAdminDetail:
    """Whole-graph save for an admin blueprint — see this module's docstring
    for why this is a trimmed reconciliation, not a call to
    ``save_automation_graph``, and for the instance-step reconciliation
    this function now performs.

    Raises ``NotFoundError`` (404), ``ConflictError`` (409 — a stale
    ``version``; an unconfirmed ``trigger/webhook`` step REMOVAL while
    instances exist, see ``BlueprintGraphSave.confirm_trigger_webhook_
    removal``; or an unconfirmed ``trigger/webhook`` step ADDITION while
    instances exist, see ``BlueprintGraphSave.confirm_trigger_webhook_
    addition``), or
    ``GraphValidationFailedError`` (422, the field-addressable issue list —
    incl. a rejected ``delivery/webhook`` step).
    """
    async with session() as db:
        blueprint = await _load_admin_blueprint(db, blueprint_id)
        await load_steps(blueprint, db)
        existing_steps: dict[UUID, AutomationStep] = {s.id: s for s in (blueprint.steps or [])}

        if blueprint.updated_at != body.version:
            raise ConflictError(
                "This blueprint changed since it was last loaded — reload and retry."
            )

        blocks_by_id = await _blocks_by_id_for_payload(db, body)

        reject_issues = _reject_delivery_webhook_steps(body, blocks_by_id)
        if reject_issues:
            raise GraphValidationFailedError(reject_issues)

        # user_id=None: the catalogue-visibility check
        # `_identity_and_mint_issues` applies to a NEW step's block is a
        # deliberate no-op for admin blueprint authoring — an admin's
        # catalogue is every block, mirroring `validate_blueprint_graph`'s
        # own `user_id=None` call into `validate_automation_graph`. See
        # test_admin_save_blueprint_graph_skill_gated_
        # block_is_a_noop in test_automation_blueprints_admin_api.py.
        issues, new_webhook_trigger_ids, _new_delivery_ids = await _compute_full_graph_issues(
            body, existing_steps, blocks_by_id, blueprint.id, None, db
        )
        if issues:
            raise GraphValidationFailedError(issues)
        # The saved graph's library_skill steps
        # must each be offered by every attached persona.
        pair_issues = await _persona_pair_issues(db, blueprint.id, _payload_step_refs(body))
        if pair_issues:
            raise GraphValidationFailedError(pair_issues)

        payload_by_id = {s.id: s for s in body.steps}
        ids_to_delete = set(existing_steps) - set(payload_by_id)

        # Mint (and audit-log) new webhook
        # triggers in POSITION order, not `_compute_full_graph_issues`'s
        # own payload-iteration order — the same ordering discipline every
        # other webhook-credential site now shares (see
        # `_automations_shared._webhook_credential_select`'s own
        # docstring for the full history). This surface has no per-
        # credential response list to get wrong (an admin save mints for
        # existing INSTANCES, never returns a secret — see this
        # function's own docstring), but the audit trail's
        # `trigger_webhook_steps_added` should still read in a stable,
        # meaningful order rather than whatever the client happened to
        # submit steps in. The payload's own `position` field is already
        # known here, before any DB flush.
        new_webhook_trigger_ids = sorted(
            new_webhook_trigger_ids, key=lambda sid: (payload_by_id[sid].position, str(sid))
        )

        # Every EXISTING AutomationInstance of
        # this blueprint, loaded once, up front — used both by the
        # trigger/webhook-removal guard below and by step 5's instance-step
        # seeding for newly-inserted steps.
        instances = list(
            (
                await db.execute(
                    select(AutomationInstance).where(
                        AutomationInstance.blueprint_id == blueprint.id
                    )
                )
            )
            .scalars()
            .all()
        )

        # Removal guard: deleting a trigger/webhook step cascades every existing
        # instance's inbound automation_trigger_webhooks row away
        # (step_id is ON DELETE CASCADE) — silently revoking a URL a third
        # party may be actively posting to. Refused unless the caller
        # explicitly confirms it on THIS save. Looked up against the block
        # each DELETED step resolved to at the time it was stored — NOT
        # `blocks_by_id` (which only covers payload steps; a deleted step's
        # block may not be in the payload at all).
        removed_trigger_webhook_step_ids: list[UUID] = []
        if ids_to_delete and instances:
            deleted_block_ids = {existing_steps[sid].block_id for sid in ids_to_delete}
            deleted_blocks_result = await db.execute(
                select(AutomationBlock).where(AutomationBlock.id.in_(deleted_block_ids))
            )
            deleted_blocks_by_id = {b.id: b for b in deleted_blocks_result.scalars().all()}
            for sid in ids_to_delete:
                block = deleted_blocks_by_id.get(existing_steps[sid].block_id)
                if (
                    block is not None
                    and block.kind == AutomationBlockKind.TRIGGER.value
                    and block.subtype == AutomationBlockSubtype.WEBHOOK.value
                ):
                    removed_trigger_webhook_step_ids.append(sid)

            if removed_trigger_webhook_step_ids and not body.confirm_trigger_webhook_removal:
                removal_message = (
                    f"This save removes {len(removed_trigger_webhook_step_ids)} webhook "
                    f"trigger step(s) that {len(instances)} user(s) currently have enabled — "
                    "doing so revokes their inbound webhook URL(s). Resubmit with "
                    f"{CONFIRM_FLAG_TRIGGER_WEBHOOK_REMOVAL}: true to proceed."
                )
                raise ConflictError(
                    removal_message,
                    detail={
                        "code": CONFIRM_REQUIRED_CODE,
                        "flag": CONFIRM_FLAG_TRIGGER_WEBHOOK_REMOVAL,
                        "affected_instances": len(instances),
                        "message": removal_message,
                    },
                )

        # Addition guard — the SYMMETRIC gap the
        # removal guard above left open. Adding a trigger/webhook step
        # mints no credential for any PRE-EXISTING instance by default
        # (only a brand-new enabler, enabling from this point on, would
        # ever get one via `enable_blueprint`) — every pre-existing
        # enabler is left with a trigger that can never fire, silently and
        # permanently, no error, no audit row. The shared validator's former
        # one-new-webhook-trigger-per-save cap was retired
        # (`too_many_new_webhook_triggers`), so `new_webhook_trigger_ids`
        # may now hold more than one id — this guard (and the mint loop
        # below) covers ALL of them in one confirm, exactly mirroring the
        # removal guard's shape.
        if new_webhook_trigger_ids and instances and not body.confirm_trigger_webhook_addition:
            addition_message = (
                f"This save adds {len(new_webhook_trigger_ids)} webhook trigger step(s) "
                f"that {len(instances)} existing user(s) would not receive a usable "
                "credential for — they would still not be able to trigger it. Resubmit "
                f"with {CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION}: true to mint each of them "
                "a credential row now — each can then get a usable secret for it via "
                "POST .../instance/webhook/rotate."
            )
            raise ConflictError(
                addition_message,
                detail={
                    "code": CONFIRM_REQUIRED_CODE,
                    "flag": CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION,
                    "affected_instances": len(instances),
                    "message": addition_message,
                },
            )

        # 1. Edges + paths recreated wholesale — child (edges) before parent
        #    (paths), mirrors save_automation_graph step 1.
        await db.execute(
            sa_delete(AutomationEdge).where(AutomationEdge.automation_id == blueprint.id)
        )
        await db.execute(
            sa_delete(AutomationPath).where(AutomationPath.automation_id == blueprint.id)
        )

        # 2. Detach every existing step's container_step_id/output_key up
        #    front — mirrors save_automation_graph step 2 (see that
        #    function's own comment for why this makes deletion/output_key
        #    swaps safe).
        for step in existing_steps.values():
            step.container_step_id = None
            step.output_key = None
        await db.flush()

        # 3. Delete stored steps absent from the payload — sidecars/
        #    contained-body-steps cascade via the DB's own ON DELETE
        #    CASCADE (mirrors save_automation_graph step 3); this is also
        #    what cascades each removed step's automation_instance_steps
        #    rows away — nothing to write explicitly for that side.
        for step_id in ids_to_delete:
            await db.delete(existing_steps[step_id])
        if ids_to_delete:
            await db.flush()

        # 4. Update surviving existing steps' role/position/params — no
        #    instance-step sync: a surviving step's instance-step row (and
        #    whatever param override an enabler has already made to it)
        #    is left COMPLETELY untouched, per the overlay rule (an admin
        #    edit to the blueprint's own default must never clobber what
        #    an enabler already customized).
        steps_by_id: dict[UUID, AutomationStep] = {}
        # An admin edit to a step (its prompt or params; its block
        # and skill cannot change in place - that is a new step) clears EVERY enabler's tool
        # approvals for it. A step the save leaves alone keeps theirs.
        edited_step_ids: set[UUID] = set()
        for step_id, payload_step in payload_by_id.items():
            existing = existing_steps.get(step_id)
            if existing is None:
                continue
            if existing.params != payload_step.params:
                edited_step_ids.add(step_id)
            existing.role = payload_step.role
            existing.position = payload_step.position
            existing.params = payload_step.params
            existing.updated_at = datetime.now(UTC)
            steps_by_id[step_id] = existing
        cleared_approvals = await approval_sync.clear_for_blueprint_steps(db, edited_step_ids)

        # 5. Insert new steps — client-supplied id becomes the real primary
        #    key. Also seed ONE automation_instance_steps
        #    row per EXISTING instance for each NEW step —
        #    invariant (`graph_runner.py`: "the write paths keep an
        #    instance-step row for every blueprint step") applies to a
        #    published blueprint's later edits too, not just its initial
        #    save. Params start out identical to the blueprint's own new
        #    default (the enabler has never seen this step before, so there
        #    is no override to preserve); a NEW trigger step's next_run_at
        #    is computed the same way `enable_blueprint` computes it for a
        #    brand new enabler.
        new_step_ids: list[UUID] = []
        for step_id, payload_step in payload_by_id.items():
            if step_id in existing_steps:
                continue
            new_step = AutomationStep(
                id=step_id,
                automation_id=blueprint.id,
                block_id=payload_step.block_id,
                role=payload_step.role,
                position=payload_step.position,
                params=payload_step.params,
            )
            db.add(new_step)
            steps_by_id[step_id] = new_step
            new_step_ids.append(step_id)
        await db.flush()

        for step_id in new_step_ids:
            payload_step = payload_by_id[step_id]
            next_run_at = None
            if payload_step.role == StepRole.TRIGGER.value:
                block = blocks_by_id.get(payload_step.block_id)
                caps = (block.caps if block else None) or {}
                next_run_at = compute_next_run_at(payload_step.params, caps)
            for instance in instances:
                db.add(
                    AutomationInstanceStep(
                        instance_id=instance.id,
                        step_id=step_id,
                        params=payload_step.params,
                        next_run_at=next_run_at,
                    )
                )
        if new_step_ids and instances:
            await db.flush()

        # For every NEW webhook-trigger step: mint ONE
        # automation_trigger_webhooks credential per EXISTING instance for
        # EACH new webhook-trigger step, through the SAME `mint_trigger_
        # webhook` helper `enable_blueprint` uses for a brand-new enabler
        # (one implementation, not a copy) — only reached when the guard
        # above didn't already raise, i.e. `instances` is empty (nothing
        # to mint for) or the caller explicitly confirmed. A later
        # enabler still gets their own credential from `enable_blueprint`
        # at enable time exactly as before — this only creates a ROW for
        # each PRE-EXISTING instance the guard would otherwise leave
        # stranded. That row's own minted secret is
        # discarded here — `mint_trigger_webhook`'s return value goes
        # nowhere, since neither `AutomationOut.webhooks` (only ever
        # returned by `enable_blueprint`'s OWN response) nor the private
        # `rotate_webhook_secret` (requires `automation.user_id ==
        # caller`, always false for a shared blueprint) can surface it
        # from inside a blueprint-authoring save. The instance-
        # scoped `POST .../instance/webhook/rotate` closes that gap: the
        # pre-existing enabler mints themselves a usable secret for THIS
        # row directly, no delete-instance + re-enable needed — this fix
        # itself only stops them being stranded with NO row at all (the
        # "permanently unfireable" defect); the instance-scoped rotate is what makes the row
        # actually usable.
        minted_webhook_instance_count = 0
        for step_id in new_webhook_trigger_ids:
            payload_step = payload_by_id[step_id]
            trigger_block = blocks_by_id[payload_step.block_id]
            for instance in instances:
                await mint_trigger_webhook(
                    db, blueprint.id, step_id, trigger_block, instance_id=instance.id
                )
                minted_webhook_instance_count += 1

        # 6. Set final output_key/container_step_id now that every row
        #    physically exists.
        for step_id, payload_step in payload_by_id.items():
            step = steps_by_id[step_id]
            step.output_key = payload_step.output_key
            step.container_step_id = payload_step.container_step_id
        await db.flush()

        # 7. Insert paths — auto-assigns a color from the handoff palette
        #    for any blank one, deterministic by position within its own
        #    condition's path list (mirrors save_automation_graph step 8).
        path_index_by_condition: dict[UUID, int] = defaultdict(int)
        inserted_paths: list[AutomationPath] = []
        for path_in in body.paths:
            idx = path_index_by_condition[path_in.condition_step_id]
            path_index_by_condition[path_in.condition_step_id] += 1
            color = path_in.color
            if not color:
                color = AUTOMATION_PATH_COLOR_PALETTE[idx % len(AUTOMATION_PATH_COLOR_PALETTE)]
            new_path = AutomationPath(
                id=path_in.id or uuid4(),
                automation_id=blueprint.id,
                condition_step_id=path_in.condition_step_id,
                outcome_key=path_in.outcome_key,
                name=path_in.name,
                color=color,
                when=path_in.when,
            )
            db.add(new_path)
            inserted_paths.append(new_path)
        await db.flush()  # paths exist before edges reference them (composite FK)

        # 8. Insert edges.
        inserted_edges: list[AutomationEdge] = []
        for edge_in in body.edges:
            new_edge = AutomationEdge(
                automation_id=blueprint.id,
                from_step_id=edge_in.from_step_id,
                to_step_id=edge_in.to_step_id,
                outcome_key=edge_in.outcome_key,
            )
            db.add(new_edge)
            inserted_edges.append(new_edge)

        blueprint.updated_at = datetime.now(UTC)
        await db.commit()
        approval_sync.audit(cleared_approvals, reason=approval_sync.REASON_BLUEPRINT_EDITED)

        audit_payload: dict[str, object] = {
            "id": str(blueprint_id),
            "step_count": len(payload_by_id),
            "edge_count": len(body.edges),
            "path_count": len(body.paths),
        }
        audit_tables = [
            "automation_steps",
            "automation_edges",
            "automation_paths",
            "automations",
        ]
        if cleared_approvals:
            audit_payload["tool_approvals_cleared"] = len(cleared_approvals)
        if new_step_ids and instances:
            audit_payload["new_instance_steps_seeded"] = len(new_step_ids) * len(instances)
            audit_tables.append("automation_instance_steps")
        if removed_trigger_webhook_step_ids:
            # Named explicitly — this is the audit trail
            # for a cascade the DB performed silently otherwise.
            audit_payload["trigger_webhook_steps_removed"] = [
                str(sid) for sid in removed_trigger_webhook_step_ids
            ]
            audit_payload["affected_instance_count"] = len(instances)
        if minted_webhook_instance_count:
            # Named explicitly, the mirror-image
            # audit trail for a credential ROW created for existing
            # enablers that would otherwise have no trace anywhere.
            # Distinct keys from the removal case above — a single save
            # could in principle both remove one webhook trigger and add
            # another. "minted" here means a row
            # now exists, not that this save itself hands the enabler a
            # usable secret — the secret is discarded here (see the mint
            # loop's own comment); the enabler retrieves a usable one
            # afterwards via POST .../instance/webhook/rotate.
            audit_payload["trigger_webhook_steps_added"] = [
                str(sid) for sid in new_webhook_trigger_ids
            ]
            audit_payload["new_webhook_credentials_minted"] = minted_webhook_instance_count
            audit_tables.append("automation_trigger_webhooks")

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.BLUEPRINT_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload=audit_payload,
            tables_written=audit_tables,
        )

        # Reload with the fresh graph (the pre-write `blueprint.steps` load
        # above is now stale — same reasoning as save_automation_graph's own
        # post-commit reload). `blueprint_id` is captured as a plain local
        # BEFORE `db.expire` — reading `blueprint.id` (or any other
        # attribute) AFTER expiring the object triggers an implicit lazy
        # reload, which raises MissingGreenlet outside an awaited context
        # (the same "locals only" rule ARCHITECTURE.md's automations
        # section documents for graph_runner.py's post-rollback reads).
        db.expire(blueprint)
        result = await db.execute(
            select(Automation)
            .where(Automation.id == blueprint_id)
            .options(
                selectinload(Automation.steps),
                selectinload(Automation.edges),
                selectinload(Automation.paths),
            )
        )
        blueprint = result.scalar_one()
        counts = await _instance_counts(db, [blueprint_id])
        total, enabled = counts.get(blueprint.id, (0, 0))
        return _blueprint_detail(
            blueprint,
            total,
            enabled,
            preview=await _admin_preview(db, blueprint, list(blueprint.steps or [])),
            readiness=await _readiness(db, blueprint),
            edges=list(blueprint.edges or []),
            paths=list(blueprint.paths or []),
        )
