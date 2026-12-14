"""Service layer for admin-authored BLUEPRINTS a user may enable (and its instance-scoped surface).

The first user-side surface that reaches a shared (``automations.user_id IS
NULL``) blueprint at all — the schema and the engine already existed, but
every reachable automation until now was a user's own PRIVATE blueprint,
reached through ``backend/services/automations.py``. Admins author and
publish these blueprints through ``backend/services/automation_blueprints_admin.py``
(``/api/admin/automation-blueprints``); this module is the user side.

Capabilities:

  - ``list_available_blueprints`` — ``GET /api/automations/blueprints``:
    published admin blueprints a persona the caller is connected to offers
   plus any blueprint the caller already has an instance
    of, each flagged ``enabled_for_me``/``enableable``.
  - ``enable_blueprint`` — ``POST /api/automations/blueprints/{id}/enable``:
    create the CALLER's own ``AutomationInstance`` of a published blueprint.
    Validates the caller's params against each step's block
    ``parameter_schema``, refuses a blueprint using a disabled block, mints
    per-instance trigger/delivery webhook sidecars exactly as
    ``create_automation`` does, and runs the enable-time skill-access check
    on every pinned skill (now "a connected persona
        offers it"), after the persona-offers-the-blueprint check
    — see ``enable_blueprint``'s own docstring.
  - ``disable_blueprint`` — ``DELETE .../enable``: **SOFT** disable — sets the caller's instance
  ``enabled=False``,
    keeping the instance row (and its ``automation_runs`` history) intact.
  - ``delete_instance`` — ``DELETE .../instance``: **HARD** delete — the
    caller's instance row is removed outright (CASCADEs — see that
    function's own docstring). The one destructive, irreversible action on
    this surface.
  - ``update_instance`` — ``PATCH .../instance``: partial update of the
    caller's own instance/instance-steps only — never the shared blueprint.
  - ``precheck_instance_run`` / ``resume_instance`` — ownership-scoped
    twins of ``services/automations.py``'s ``precheck_manual_run``/
    ``resume_automation``, for the caller's own instance of a blueprint
    they may not have authored.

Domain errors only (``backend/services/errors.py``) — the REST router
translates: ``NotFoundError`` -> 404, ``ValidationError`` -> its
``status_code`` hint, ``ConflictError`` -> 409 (already enabled, a disabled
block, or a pinned skill no connected persona offers the caller).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_ as sa_and_
from sqlalchemy import or_ as sa_or_
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.automations.delivery_webhook import InvalidDeliveryUrlError, validate_delivery_url
from backend.automations.graph_runner import (
    effective_trigger_params,
    normalize_trigger_schedule_override,
)
from backend.automations.graph_validation import scheduled_trigger_params_problem
from backend.db.constants import (
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.db.models.configuration import Skill
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill
from backend.rbac.enforce import (
    check_persona_skill_dispatchable,
    check_skill_dispatchable,
    check_skills_dispatchable_batch,
    denied_tools,
)
from backend.schemas.automations import (
    AutomationOut,
    AutomationStepOut,
    BlockedWriteTool,
    BlueprintEnableRequest,
    BlueprintOut,
    InstanceUpdateRequest,
    WebhookCredentialOut,
)
from backend.services import automation_tool_approvals as approvals_svc
from backend.services._automations_persona_steps import write_preview_by_blueprint
from backend.services._automations_shared import (
    automation_out,
    blocked_write_tools_by_block,
    compute_next_run_at,
    integrity_error_constraint_name,
    load_own_instance,
    load_own_instance_steps,
    load_own_instances,
    load_webhook_credentials,
    mint_delivery_webhook,
    mint_trigger_webhook,
    replace_webhook_secret,
    schedule_to_params,
    with_secrets,
)
from backend.services._own_automation_steps import approved_tools_by_blueprint
from backend.services._persona_scope import (
    blueprint_run_persona,
    blueprint_run_personas,
    blueprints_offered_to,
)
from backend.services._session import session
from backend.services._tenant_config_urls import get_public_url
from backend.services.automation_names import (
    announce_renamed_conversations,
    effective_name,
    follow_rename,
    lock_names,
    name_key,
    refuse_clash,
    write_renamed_trace,
)
from backend.services.automation_writes import automations_allow_writes
from backend.services.effective_access import connected_persona_ids
from backend.services.errors import (
    ConflictError,
    InternalStateError,
    NotFoundError,
    ValidationError,
)

logger = logging.getLogger(__name__)


async def _load_blueprint_with_steps_and_block(db: AsyncSession, blueprint_id: UUID) -> Automation:
    """Load a blueprint by id, with its steps + each step's block eagerly
    loaded — NO ownership/publish check (that's ``_load_published_blueprint``
    below, which layers it on). Every instance-scoped function (``update_
    instance``/``resume_instance``) uses THIS one: the caller's authorization
    is already established by resolving their own instance via
    ``load_own_instance`` first — an instance can only exist for a blueprint
    that existed at enable time (``blueprint_id`` is ``ON DELETE RESTRICT``,
    so the blueprint row is guaranteed to still exist for as long as any
    instance of it does), and re-checking ``published``/``user_id IS NULL``
    here would incorrectly 404 a caller's OWN already-enabled instance the
    moment an admin unpublishes or edits the blueprint out from under them —
    exactly the failure mode ``_load_published_blueprint``'s stricter check
    exists to enforce only where it's the actual authorization boundary
    (``list_available_blueprints``/``enable_blueprint``, before any instance
    exists).
    """
    result = await db.execute(
        select(Automation)
        .where(Automation.id == blueprint_id)
        .options(selectinload(Automation.steps).selectinload(AutomationStep.block))
    )
    automation = result.scalar_one_or_none()
    if automation is None:
        raise NotFoundError("Blueprint not found.")
    return automation


async def _load_published_blueprint(db: AsyncSession, blueprint_id: UUID) -> Automation:
    """A published admin blueprint (``user_id IS NULL AND published``), with
    its steps + each step's block eagerly loaded (needed to validate params
    against ``block.parameter_schema`` and to resolve a ``library_skill``
    step's pinned skill). Raises ``NotFoundError`` for anything else — an
    unpublished blueprint, a private (``user_id`` NOT NULL) automation, or an
    unknown id are all indistinguishable from the caller's point of view,
    same posture as ``load_automation_owned_by``'s "unknown OR not yours".
    """
    automation = await _load_blueprint_with_steps_and_block(db, blueprint_id)
    if automation.user_id is not None or not automation.published:
        raise NotFoundError("Blueprint not found.")
    return automation


async def _require_shared_blueprint(db: AsyncSession, blueprint_id: UUID) -> None:
    """404 when *blueprint_id* names the caller's own PRIVATE automation
    (``user_id IS NOT NULL``) rather than a shared blueprint. Every route on this
    instance-scoped surface (``disable_blueprint``/``update_instance``/``delete_instance``/
    ``precheck_instance_run``/``resume_instance``) resolves its target
    purely via ``load_own_instance(db, blueprint_id, user_id)``, which
    finds an instance for ANY blueprint the caller has an instance of —
    including their OWN private one (a private automation is always
    exactly 1:1 blueprint:instance). Without this check, a caller's own
    private automation is a valid target on THIS surface too, which is a
    real hazard, not a cosmetic one:
    ``delete_instance`` would hard-delete a private automation's ONLY
    instance while leaving the blueprint row itself behind — orphaning it
    (invisible to ``GET /api/automations``, 500 on ``GET``/``PATCH /{id}``,
    unclaimable by the scheduler, and — per migration 0094's downgrade
    guard — blocking a downgrade for the WHOLE deployment) rather than
    deleting the whole automation the way the general-purpose
    ``DELETE /{id}`` surface does (see that route's own docstring). A
    private automation has its own general-purpose surface for exactly
    this (``GET/PATCH/DELETE /{id}``, ``POST /{id}/run``,
    ``POST /{id}/resume``) — this ``.../instance`` surface exists only to
    reach a SHARED blueprint the caller merely enabled.

    Checked on ``user_id IS NOT NULL``, deliberately **NOT** ``published``
    — an admin unpublishing a shared blueprint must not 404 an existing
    enabler's own instance route (mirrors ``_load_blueprint_with_steps_
    and_block``'s identical reasoning for why IT doesn't re-check
    ``published`` either). A single-column query — cheap, and correct even
    when the caller has raced a full blueprint delete (impossible today,
    ``ON DELETE RESTRICT``, but this function makes no assumption either
    way: a missing row is simply not private, so it falls through — the
    instance lookup that already ran is the actual existence check).
    """
    result = await db.execute(select(Automation.user_id).where(Automation.id == blueprint_id))
    owner_id = result.scalar_one_or_none()
    if owner_id is not None:
        raise NotFoundError("You have not enabled this automation.")


# The TRIGGER-schedule mutual-exclusivity
# write rule used to be hand-rolled independently at each of this module's
# three write sites (`enable_blueprint`'s merge, `update_instance`'s
# `params`/`schedule` branches) — two were fixed first and the third
# was found to have drifted into its OWN, unconditional variant that
# regressed an empty `{}` override into permanently clearing a live
# instance's cursor. `normalize_trigger_schedule_override`/
# `effective_trigger_params` (imported above from
# `backend.automations.graph_runner`, alongside the generic
# `effective_step_params` they wrap) are now the ONE write-side and ONE
# read-side implementation of that rule, shared with `scheduler.py`'s own
# post-run recompute — see each function's own
# docstring for the exact rule.


async def _reload_blueprint_with_graph(db: AsyncSession, blueprint_id: UUID) -> Automation:
    """Reload a blueprint with steps + edges + paths eagerly, after a write
    — mirrors ``_automations_shared.load_automation_with_graph``, but for a
    blueprint (``user_id IS NULL``), which that helper's ownership check
    would otherwise always reject (it compares against a real caller
    ``user_id``, never ``None``)."""
    result = await db.execute(
        select(Automation)
        .where(Automation.id == blueprint_id)
        .options(
            selectinload(Automation.steps),
            selectinload(Automation.edges),
            selectinload(Automation.paths),
        )
    )
    automation = result.scalar_one_or_none()
    if automation is None:
        raise NotFoundError("Blueprint not found.")
    return automation


# The persona rule, worded for the owner. Never names a skill or
# a persona the caller cannot see — only the rule itself.
NOT_OFFERED_REASON = "none of your personas offers this automation"
NOT_OFFERED_ENABLE_MESSAGE = (
    "None of your personas offers this automation. Ask your administrator to connect "
    "you to a persona that offers it, then try enabling it again."
)


def _refuse_invalid_schedule_override(
    step_id: UUID, override: dict, effective_params: dict
) -> None:
    """400 when a TRIGGER step's override touches the schedule and the
    EFFECTIVE schedule is invalid (a bad cron or zone, a timezone with no cron,
    a retired ``daily_at``) — checked at save time, never mid-run. An override that touches no
    schedule key is not re-judged."""
    touched = ("interval_seconds", "cron", "timezone", "jitter_seconds", "daily_at")
    if not any(override.get(key) is not None for key in touched):
        return
    problem = scheduled_trigger_params_problem(effective_params)
    if problem is not None and problem[0] == "invalid":
        raise ValidationError(f"step {step_id}: {problem[1]}", status_code=400)


def _pair_reason(persona_name: str) -> str:
    """The listing's ``enableable_reason`` for a blueprint whose steps run
    as the offering persona when that persona lacks a step's skill. Names the persona, never the
    skill (the
    employee-facing redaction rule — ARCHITECTURE.md's "Skill-name
    Redaction"; the admin tier's 422s are where the skill is named)."""
    return (
        f"runs as the {persona_name!r} persona, which does not offer one of the skills "
        "its steps use"
    )


def _pair_conflict(persona_name: str) -> ConflictError:
    """The enable/resume refusal (409) for the same miss — the rule and the
    persona, never the skill (same redaction rule)."""
    return ConflictError(
        f"This automation runs as the {persona_name!r} persona, which does not offer one "
        "of the skills its steps use. Ask your administrator to add it to that persona, "
        "then try again."
    )


async def _run_persona_pair_miss(
    db: AsyncSession,
    user_id: UUID,
    blueprint_id: UUID,
    blocks: Iterable[AutomationBlock | None],
) -> str | None:
    """For an admin blueprint, the name of the
    caller's RUN persona when it does not offer the skill of some
    ``library_skill`` step — the persona through which they reach the
    blueprint (``blueprint_run_persona``) — per
    ``check_persona_skill_dispatchable``, the pair ``run_graph`` checks at
    run start. ``None`` when the blueprint is private, the caller reaches it
    through no persona (the persona rule refuses that first), or every step
    passes. A disabled skill is left to the skill-level rule, which names it
    as disabled."""
    row = (
        await db.execute(select(Automation.user_id).where(Automation.id == blueprint_id))
    ).first()
    if row is None or row.user_id is not None:
        return None
    run_persona = await blueprint_run_persona(db, blueprint_id, user_id)
    if run_persona is None:
        return None
    persona_id, persona_name = run_persona
    for block in blocks:
        if (
            block is None
            or block.kind != AutomationBlockKind.ACTION
            or block.source != AiStepSource.LIBRARY_SKILL
            or block.source_skill_id is None
        ):
            continue
        skill_id = block.source_skill_id
        if await check_persona_skill_dispatchable(user_id, persona_id, skill_id, db):
            continue
        enabled = (
            await db.execute(select(Skill.enabled).where(Skill.id == skill_id))
        ).scalar_one_or_none()
        if not enabled:
            continue
        return persona_name
    return None


async def _is_offered_to(db: AsyncSession, user_id: UUID, blueprint_id: UUID) -> bool:
    """True when a persona *user_id* is connected to and may use offers
    *blueprint_id* (``blueprints_offered_to``)."""
    result = await db.execute(
        blueprints_offered_to(user_id).where(PersonaAutomation.automation_id == blueprint_id)
    )
    return result.first() is not None


async def _require_reachable_to_activate(
    db: AsyncSession, user_id: UUID, blueprint_id: UUID, steps: list[AutomationStep]
) -> None:
    """The two reachability rules ``enable_blueprint`` applies, for a path
    that sets an EXISTING instance active again — ``update_instance``'s
    ``enabled: true`` and ``resume_instance``.
    Without it an owner who no longer reaches the blueprint could flip the
    instance active, only for the next run to refuse it and put it back in
    error. Same order and same 409s as enable: the persona rule first, then each ``library_skill``
    step's pinned skill
    #    (naming the persona, never the skill)."""
    if not await _is_offered_to(db, user_id, blueprint_id):
        raise ConflictError(NOT_OFFERED_ENABLE_MESSAGE)
    for step in steps:
        block = step.block
        if (
            block is not None
            and block.kind == AutomationBlockKind.ACTION
            and block.source == AiStepSource.LIBRARY_SKILL
            and block.source_skill_id is not None
            and not await check_skill_dispatchable(user_id, block.source_skill_id, db)
        ):
            reasons = await _unreachable_reasons_for_skills(db, user_id, [block.source_skill_id])
            raise _unreachable_skill_conflict(reasons[block.source_skill_id])
    # The run persona itself must offer each step's skill —
    # the pair `run_graph` checks at run start.
    miss = await _run_persona_pair_miss(db, user_id, blueprint_id, [s.block for s in steps])
    if miss is not None:
        raise _pair_conflict(miss)


@dataclass(frozen=True)
class _UnreachableSkill:
    """Why a pinned skill is out of reach for the caller, for the
    owner-facing refusal:

    - ``skill_disabled`` — the skill itself is disabled (no persona to blame);
    - ``persona_disabled`` — the caller IS connected to a persona that offers
      it, but that persona is disabled (``persona_name`` set);
    - ``not_connected`` — offered only by personas the caller is not
      connected to (``persona_name`` = the first in picker order);
    - ``not_offered`` — no persona offers it at all.

    The security profile never makes a skill unreachable as such — it
    restricts servers and tools only (migration 0109); its tool denials
    apply per call when the automation runs.
    """

    kind: str
    persona_name: str | None = None


async def _unreachable_reasons_for_skills(
    db: AsyncSession, user_id: UUID, skill_ids: Collection[UUID]
) -> dict[UUID, _UnreachableSkill]:
    """Classify each unreachable pinned skill (see ``_UnreachableSkill``).
    Never names the skill itself (the skill-name redaction rule —
    ARCHITECTURE.md's "Skill-name Redaction" section). Two statements for
    the whole set (batched); a personal skill is
    never labelled with a persona (only its owner is ever offered it)."""
    reasons: dict[UUID, _UnreachableSkill] = {
        sid: _UnreachableSkill("not_offered") for sid in skill_ids
    }
    if not skill_ids:
        return reasons
    disabled = set(
        (
            await db.execute(
                select(Skill.id).where(Skill.id.in_(set(skill_ids)), Skill.enabled.is_(False))
            )
        )
        .scalars()
        .all()
    )
    connected = Persona.id.in_(connected_persona_ids(user_id))
    result = await db.execute(
        select(PersonaSkill.skill_id, Persona.name, connected)
        .join(Persona, Persona.id == PersonaSkill.persona_id)
        .join(Skill, Skill.id == PersonaSkill.skill_id)
        .where(PersonaSkill.skill_id.in_(set(skill_ids)))
        .order_by(connected.desc(), Persona.created_at, Persona.id)
    )
    for skill_id, persona_name, is_connected in result.all():
        if reasons[skill_id].kind != "not_offered":
            continue  # first row wins: a connected persona sorts first
        kind = "persona_disabled" if is_connected else "not_connected"
        reasons[skill_id] = _UnreachableSkill(kind, persona_name)
    for skill_id in disabled:
        reasons[skill_id] = _UnreachableSkill("skill_disabled")
    return reasons


def _unreachable_skill_reason(reason: _UnreachableSkill) -> str:
    """Short owner-facing reason for the blueprint listing — names the
    persona where one is to blame, never the skill."""
    if reason.kind == "skill_disabled":
        return "uses a skill that's been disabled"
    if reason.kind == "persona_disabled":
        return (
            f"uses a skill offered by the {reason.persona_name!r} persona, "
            "which is currently disabled"
        )
    if reason.kind == "not_connected":
        return (
            f"uses a skill offered by the {reason.persona_name!r} persona, "
            "which you're not connected to"
        )
    return "uses a skill that none of your personas offers"


def _unreachable_skill_conflict(reason: _UnreachableSkill) -> ConflictError:
    """The enable refusal (409) for the same classification."""
    if reason.kind == "skill_disabled":
        return ConflictError(
            "This automation uses a skill that has been disabled by an administrator. "
            "Ask them to re-enable it, then try enabling this automation again."
        )
    if reason.kind == "persona_disabled":
        return ConflictError(
            f"This automation uses a skill offered by the {reason.persona_name!r} persona, "
            "which is currently disabled. Ask your administrator to re-enable it, then "
            "try enabling this automation again."
        )
    if reason.kind == "not_connected":
        return ConflictError(
            f"This automation uses a skill offered by the {reason.persona_name!r} persona, "
            "which you're not connected to. Ask your administrator to connect you to that "
            "persona, then try enabling this automation again."
        )
    return ConflictError(
        "This automation uses a skill that none of your personas offers. Ask your "
        "administrator which persona to connect you to, then try enabling this "
        "automation again."
    )


def _blueprint_step_out(
    step: AutomationStep, blocked_map: dict[UUID, list[BlockedWriteTool]]
) -> AutomationStepOut:
    """A blueprint step with NO instance overlay — used only by
    ``list_available_blueprints``, where the caller may not have an instance
    of this blueprint yet. ``next_run_at``/``delivery_conversation_id`` are
    always NULL here (per-instance state — see ``AutomationStepOut``'s own
    docstring); ``params`` are the blueprint's own defaults, unresolved."""
    return AutomationStepOut(
        id=step.id,
        block_id=step.block_id,
        role=step.role,
        position=step.position,
        params=step.params or {},
        output_key=step.output_key,
        container_step_id=step.container_step_id,
        next_run_at=None,
        delivery_conversation_id=None,
        blocked_write_tools=list(blocked_map.get(step.id, blocked_map.get(step.block_id, []))),
    )


async def _blocks_used_by(db: AsyncSession, blueprints: list[Automation]) -> list[AutomationBlock]:
    """Every distinct ``AutomationBlock`` referenced by any of *blueprints*'
    steps, ONE query for the whole page (was an
    N+1). Feeds the per-blueprint ``enableable`` flag."""
    block_ids = {s.block_id for b in blueprints for s in (b.steps or [])}
    if not block_ids:
        return []
    result = await db.execute(select(AutomationBlock).where(AutomationBlock.id.in_(block_ids)))
    return list(result.scalars().all())


async def list_available_blueprints(user_id: UUID) -> list[BlueprintOut]:
    """Admin blueprints the caller can see — ``GET
    /api/automations/blueprints``.

    the persona link governs.** The listed set is: published
    admin blueprints offered (``persona_automations``) by at least one
    persona the caller is connected to and may use
    (``_persona_scope.blueprints_offered_to`` — an enabled persona; admin
    blueprints attach only to shared ones), plus every blueprint the caller already
    has an instance of. The second half keeps an instance manageable after
    its persona is disconnected, disabled or detached: that row reads
    ``enableable=False`` with ``enableable_reason`` = "none of your personas
    offers this automation" (checked right after ``published``), and its
    runs are refused by ``run_graph`` until the caller reaches it again.
    The caller's own PRIVATE automations are not blueprints on this surface
    — they list through ``GET /api/automations``.

    **Decision:** the predicate is
    ``published OR the caller already has an instance of it`` — NOT
    ``published`` alone any more. Previously, unpublishing a
    blueprint with live enablers silently dropped it from every employee
    listing while the instance kept running unattended (the scheduler has
    no ``published`` predicate — see ``_automations_engine.claim_due_
    instance_trigger_steps``) — undiscoverable and unmanageable by its own
    owner. Now: a caller with NO instance of an unpublished blueprint sees
    nothing new (correct — there is nothing to newly discover), but a
    caller who already enabled it keeps seeing the row, with
    ``published=False`` so the client can render "no longer offered"
    while Pause/Disable stay reachable. ``enable_blueprint`` is untouched
    — an unpublished blueprint still 404s a NEW enable attempt regardless
    of who else can still see it listed.

    ``enabled_for_me``/``instance_id`` are resolved with ONE batched query
    across every listed blueprint (``load_own_instances``); the per-blueprint
    ``enableable`` flag (now also gated on ``published``) reads ONE more
    batched pass over every block used by any listed blueprint
    (``_blocks_used_by``). The per-step ``blocked_write_tools`` preview
    counts the persona the caller would run each blueprint as: one statement resolves every
    blueprint's run persona
    (``blueprint_run_personas``), then ONE batched preview pass for the
    page (``write_preview_by_blueprint``), and the run-persona pair check
    behind ``enableable`` is two more statements for the page — never N+1.
    """
    async with session() as db:
        own_instance_blueprint_ids = (
            select(AutomationInstance.blueprint_id)
            .where(AutomationInstance.user_id == user_id)
            .scalar_subquery()
        )
        # The persona link governs — a published blueprint is
        # listed only when a persona the caller is connected to (and may
        # use) offers it. One statement for the whole page; the same set
        # drives each row's `enableable` below.
        offered_ids = set((await db.execute(blueprints_offered_to(user_id))).scalars().all())
        result = await db.execute(
            select(Automation)
            .where(
                Automation.user_id.is_(None),
                sa_or_(
                    sa_and_(
                        Automation.published == True,  # noqa: E712
                        Automation.id.in_(offered_ids),
                    ),
                    Automation.id.in_(own_instance_blueprint_ids),
                ),
            )
            .options(selectinload(Automation.steps))
        )
        blueprints = list(result.scalars().all())
        if not blueprints:
            return []

        instance_by_blueprint = await load_own_instances(db, user_id, [b.id for b in blueprints])

        all_blocks = await _blocks_used_by(db, blueprints)
        # Each blueprint's preview adds the tools of the persona the caller
        # would run it as (every blueprint):
        # One statement for every run persona, then one
        # batched preview pass for the whole page.
        run_personas = await blueprint_run_personas(db, [b.id for b in blueprints], user_id)
        block_by_id_all = {blk.id: blk for blk in all_blocks}
        preview_by_blueprint = await write_preview_by_blueprint(
            db,
            {
                b.id: [
                    block_by_id_all[s_.block_id]
                    for s_ in (b.steps or [])
                    if s_.block_id in block_by_id_all
                ]
                for b in blueprints
            },
            run_personas,
        )
        # While the workspace lets automations write, each write tool of a step
        # the caller runs is "needs approval" / "approved" for THIS caller (their own
        # instance's approvals), minus what their security profile denies - a fixed number of
        # statements whatever the number of blueprints (the page's one preview pass above, one
        # approvals query, one profile read). The instance page, which has one blueprint, uses
        # ``approvable_tools`` itself.
        needing_approval: set[UUID] = set()
        if await automations_allow_writes(db):
            approved_of = await approved_tools_by_blueprint(
                db, [b.id for b in blueprints if b.id in instance_by_blueprint], user_id
            )
            denied = await denied_tools(
                user_id,
                {
                    (t.mcp_server_id, t.tool)
                    for by_block in preview_by_blueprint.values()
                    for entries in by_block.values()
                    for t in entries
                    if t.mcp_server_id is not None
                },
                db,
            )
            for b in blueprints:
                by_block = preview_by_blueprint[b.id]
                have_steps = approved_of.get(b.id, {})
                stepwise: dict[UUID, list[BlockedWriteTool]] = {}
                for step in b.steps or []:
                    have = have_steps.get(step.id, frozenset())
                    entries = [
                        t.model_copy(
                            update={
                                "approval": "approved"
                                if (t.mcp_server_id, t.tool) in have
                                else "needs_approval"
                            }
                        )
                        for t in by_block.get(step.block_id, [])
                        if t.mcp_server_id is not None and (t.mcp_server_id, t.tool) not in denied
                    ]
                    if entries:
                        stepwise[step.id] = entries
                preview_by_blueprint[b.id] = stepwise
            # The pill uses the very function the page and the persona card use (it also counts
            # a read-only tool that asks, and applies the tool view), for the enabled rows only.
            needing_approval = await approvals_svc.automations_needing_approval(
                db, user_id, [b for b in blueprints if b.id in instance_by_blueprint]
            )
        enabled_by_block_id = {blk.id: blk.enabled for blk in all_blocks}

        # One batched query for the whole page's
        # persona attachments, never N+1 (same discipline as the two
        # batched passes above).
        persona_result = await db.execute(
            select(PersonaAutomation.automation_id, PersonaAutomation.persona_id).where(
                PersonaAutomation.automation_id.in_([b.id for b in blueprints])
            )
        )
        persona_ids_by_blueprint: dict[UUID, list[UUID]] = {}
        for automation_id, persona_id in persona_result.all():
            persona_ids_by_blueprint.setdefault(automation_id, []).append(persona_id)

        # The skill-access axis:
        # `enable_blueprint` also 409s when a `library_skill` ai_step's
        # pinned skill isn't dispatchable for the caller (the
        # enable-time skill rule), which `enableable` didn't previously reflect at all — a
        # caller could fill the whole enable form only to get a 409.
        # Batched per DISTINCT skill id referenced by any listed
        # blueprint's blocks (bounded by the page's own skill fan-out, not
        # per-blueprint or per-step). The original
        # version called `check_skill_dispatchable` — 5 statements EACH —
        # once per distinct skill id, so a page with K distinct pinned
        # skills issued 5K statements; `check_skills_dispatchable_batch`
        # (`backend/rbac/enforce.py`) computes the identical persona-offers
        # answer for the WHOLE set in one statement, regardless of K.
        grant_checked_skill_ids = {
            blk.source_skill_id
            for blk in all_blocks
            if blk.kind == AutomationBlockKind.ACTION
            and blk.source == AiStepSource.LIBRARY_SKILL
            and blk.source_skill_id is not None
        }
        dispatchable_by_skill_id = await check_skills_dispatchable_batch(
            user_id, grant_checked_skill_ids, db
        )
        # The DENIED half is
        # labelled in one statement for the whole set, never per skill.
        denied_skill_ids = {
            skill_id
            for skill_id, dispatchable in dispatchable_by_skill_id.items()
            if not dispatchable
        }
        reason_by_skill_id = await _unreachable_reasons_for_skills(db, user_id, denied_skill_ids)
        # The run-persona pair for the whole page in two
        # statements (every blueprint runs as its persona now,
        # so a per-blueprint check would scale with the page): which pinned
        # skills are enabled (a disabled one is left to the skill-level rule
        # above), and which (run persona, skill) pairs are offered.
        enabled_skill_by_id: dict[UUID, bool] = (
            dict(
                (
                    await db.execute(
                        select(Skill.id, Skill.enabled).where(Skill.id.in_(grant_checked_skill_ids))
                    )
                ).all()
            )
            if grant_checked_skill_ids
            else {}
        )
        run_persona_ids = {pid for pid, _name in run_personas.values()}
        run_persona_offers: set[tuple[UUID, UUID]] = (
            {
                (pid, sid)
                for pid, sid in (
                    await db.execute(
                        select(PersonaSkill.persona_id, PersonaSkill.skill_id).where(
                            PersonaSkill.persona_id.in_(run_persona_ids),
                            PersonaSkill.skill_id.in_(grant_checked_skill_ids),
                        )
                    )
                ).all()
            }
            if run_persona_ids and grant_checked_skill_ids
            else set()
        )

        out: list[BlueprintOut] = []
        for b in blueprints:
            inst = instance_by_blueprint.get(b.id)
            steps = list(b.steps or [])
            uses_disabled_block = not all(enabled_by_block_id.get(s.block_id, False) for s in steps)
            step_blocks = [(s, block_by_id_all.get(s.block_id)) for s in steps]
            unreachable_reason: str | None = None
            for _step, block in step_blocks:
                if (
                    block is not None
                    and block.kind == AutomationBlockKind.ACTION
                    and block.source == AiStepSource.LIBRARY_SKILL
                    and block.source_skill_id is not None
                    and not dispatchable_by_skill_id.get(block.source_skill_id, True)
                ):
                    unreachable_reason = _unreachable_skill_reason(
                        reason_by_skill_id[block.source_skill_id]
                    )
                    break
            offered = b.id in offered_ids
            run_persona = run_personas.get(b.id)
            if unreachable_reason is None and offered and run_persona is not None:
                # The pair enable_blueprint refuses on — the
                # caller's run persona must offer each step's (enabled)
                # skill; read from the page's one batched pass above.
                if any(
                    block is not None
                    and block.kind == AutomationBlockKind.ACTION
                    and block.source == AiStepSource.LIBRARY_SKILL
                    and block.source_skill_id is not None
                    and enabled_skill_by_id.get(block.source_skill_id, False)
                    and (run_persona[0], block.source_skill_id) not in run_persona_offers
                    for _step, block in step_blocks
                ):
                    unreachable_reason = _pair_reason(run_persona[1])
            enableable = (
                b.published and offered and not uses_disabled_block and unreachable_reason is None
            )
            # A short reason for the blueprint
            # strip to show when `enableable` is False. `published` is
            # checked first: an unpublished blueprint reads as "no longer
            # offered" regardless of its steps' block state, mirroring
            # `enable_blueprint`'s own check order (_load_published_blueprint
            # runs before any block-enabled check, which itself runs before
            # the skill-access check — same precedence here).
            enableable_reason: str | None = None
            if not b.published:
                enableable_reason = "no longer offered by your admin"
            elif not offered:
                # Listed only because the caller already has an
                # instance — the persona that offered it is gone for them.
                enableable_reason = NOT_OFFERED_REASON
            elif uses_disabled_block:
                enableable_reason = "uses a step that's been disabled"
            elif unreachable_reason is not None:
                enableable_reason = unreachable_reason
            out.append(
                BlueprintOut(
                    id=b.id,
                    # An enabler sees their own name for it.
                    display_name=effective_name(b, inst),
                    created_at=b.created_at,
                    updated_at=b.updated_at,
                    published=b.published,
                    enabled_for_me=inst is not None,
                    instance_id=inst.id if inst is not None else None,
                    enableable=enableable,
                    enableable_reason=enableable_reason,
                    steps=[_blueprint_step_out(s, preview_by_blueprint[b.id]) for s in steps],
                    persona_ids=sorted(persona_ids_by_blueprint.get(b.id, [])),
                    needs_tool_approval=b.id in needing_approval,
                )
            )
        # By the name the employee sees, not the blueprint's.
        out.sort(key=lambda b: (name_key(b.display_name), str(b.id)))
        return out


async def enable_blueprint(
    user_id: UUID, blueprint_id: UUID, body: BlueprintEnableRequest
) -> AutomationOut:
    """Create the caller's own ``AutomationInstance`` of a published
    blueprint — ``POST /api/automations/blueprints/{id}/enable``.

    Checks, in order, before anything is written:

    1. **Not already enabled.** ``UNIQUE(blueprint_id, user_id)`` makes a
       second enable impossible in storage — reported as ``ConflictError``
       (409) rather than a raw ``IntegrityError`` for the common (pre-check)
       case; a genuine TOCTOU race (two concurrent enables both passing this
       check) is caught via the same ``ConflictError`` at the actual INSERT
       — see the SAVEPOINT below.
    2. **Every block used by the blueprint is enabled.** (The twin of the private rule:
                private ``create_automation`` already refuses a
       disabled block; enable was the one write path that didn't.) A
       blueprint using a disabled block -> ``ValidationError`` (400) naming
       the block(s); ``list_available_blueprints`` flags the same condition
       as ``enableable=False`` so the UI never needs to round-trip to find
       out.
    3. **Every step's effective params satisfy its block's
       ``parameter_schema`` 'required' list, and carry no key the schema
       doesn't declare.** Effective = the blueprint step's own default
       (``automation_steps.params``) overlaid by *body.params* for that
       step id — the same overlay rule the engine applies at run time
       (``effective_step_params``), EXCEPT for a TRIGGER step's two
       schedule keys (``interval_seconds``/``cron``, with ``timezone``
       travelling with ``cron``): if *body.params* for that step sets
       ``interval_seconds`` or ``cron``, the OTHERS are explicitly nulled in
       the stored effective params rather
       than left visible from the blueprint's own default (without this,
       overriding an ``interval_seconds`` blueprint's trigger to ``cron`` at
       enable time silently kept the blueprint's ``interval_seconds`` too,
       and the scheduler gives it precedence whenever both are present). A missing required
       param, an unknown step id, or an undeclared param key ->
       ``ValidationError`` (400) naming the step/field (the unknown-key check is new — previously
       only MISSING keys were rejected).
    (Before 2-4, right after 1.) **A connected persona offers it.** A persona the caller is
    connected to and may use must
       offer the blueprint (``persona_automations``) — else
       ``ConflictError`` (409) naming the rule ("none of your personas
       offers this automation"), never a skill.
    4. **Enable-time skill-access validation.** Every
       ``action/ai_step`` step whose block's ``source == 'library_skill'``
       must have its pinned skill dispatchable for the caller
       (``check_skill_dispatchable`` — one of the caller's connected
       personas offers it) — else ``ConflictError`` (409)
       naming the PERSONA that offers the skill (the one the caller would
       need a connection to), never the skill itself (the skill-name
       redaction rule this codebase applies everywhere an access denial
       reaches an end user — see ARCHITECTURE.md's "Skill-name Redaction"
       section). An instance that later LOSES access is not re-validated
       here — that is handled at run time (``run_library_skill_step``'s
       own persona gate, ``RBACDeniedError``).

    Only once all of the above pass is the instance (+ one instance-step
    per blueprint step) created, in one transaction. A TRIGGER step's
    instance-step gets its own ``next_run_at`` computed from its effective
    params, exactly like ``create_automation``'s trigger step.

    **Webhook sidecars (extended to N trigger steps: a
    blueprint may declare several webhook triggers).** For EVERY one of the blueprint's TRIGGER
    steps that resolves to a ``trigger/webhook`` block (previously: only
    the FIRST trigger step, regardless of how many webhook triggers the
    blueprint declared — the earlier defect), an inbound
    credential is minted for THIS instance (``mint_trigger_webhook``,
    ``instance_id=`` the new instance) — without this, a webhook-triggered
    blueprint enabled to a dead instance with no way to ever fire it. Every
    minted credential is returned as one entry of ``AutomationOut.webhooks``
    (secret included on each — a one-time reveal for every new row this
    call mints, not just one). Symmetrically, when the blueprint's
    delivery step resolves to a
    ``delivery/webhook`` block, ``body.delivery_target_url`` is REQUIRED
    (400 if missing, SSRF-validated via ``validate_delivery_url``) and an
    outbound signing secret is minted for THIS instance
    (``mint_delivery_webhook``) and returned as ``delivery_webhook_secret``/
    ``delivery_webhook_auth_type``/``delivery_webhook_signature_header`` —
    exactly the one-time-reveal shape ``create_automation`` has always
    returned, now also reachable via enable (still at most one delivery
    step considered — the decision was scoped to inbound trigger webhooks
    only). Each of N enablers of the same shared blueprint mints their OWN
    credential(s), scoped to their OWN instance — "one blueprint enabled by
    N users = N minted secrets", now "...= N
    minted secrets PER webhook-trigger step".
    """
    async with session() as db:
        blueprint = await _load_published_blueprint(db, blueprint_id)

        existing = await load_own_instance(db, blueprint_id, user_id)
        if existing is not None:
            raise ConflictError("You have already enabled this automation.")

        # The persona link governs — only a blueprint one of the
        # caller's connected, usable personas offers may be enabled. Runs
        # before the block/param/pinned-skill checks so the refusal names
        # the rule, never a skill.
        if not await _is_offered_to(db, user_id, blueprint_id):
            raise ConflictError(NOT_OFFERED_ENABLE_MESSAGE)

        steps = list(blueprint.steps or [])

        disabled_block_names = sorted(
            {
                step.block.display_name
                for step in steps
                if step.block is not None and not step.block.enabled
            }
        )
        if disabled_block_names:
            raise ValidationError(
                "This automation cannot be enabled: it uses disabled block(s): "
                f"{', '.join(disabled_block_names)}.",
                status_code=400,
            )

        step_ids = {s.id for s in steps}
        unknown_step_ids = set(body.params) - step_ids
        if unknown_step_ids:
            raise ValidationError(
                f"params references unknown step id(s): {sorted(str(i) for i in unknown_step_ids)}",
                status_code=400,
            )

        # EVERY trigger step resolving to a
        # trigger/webhook block gets its own credential — not just the
        # first trigger step found, which silently starved every OTHER
        # webhook trigger of a working credential (the bug the per-step credentials
        # fix). `webhook_trigger_steps` preserves `steps`' own order
        # (Automation.steps loads order_by="AutomationStep.position"),
        # which is what makes the FIRST-minted one the deterministic
        # "first entry" AutomationOut's compat singular fields derive from.
        webhook_trigger_steps = [
            s
            for s in steps
            if s.role == StepRole.TRIGGER
            and s.block is not None
            and s.block.subtype == AutomationBlockSubtype.WEBHOOK
        ]
        delivery_step = next((s for s in steps if s.role == StepRole.DELIVERY), None)
        is_webhook_delivery = (
            delivery_step is not None
            and delivery_step.block is not None
            and delivery_step.block.subtype == AutomationBlockSubtype.WEBHOOK
        )
        if is_webhook_delivery:
            if not body.delivery_target_url:
                raise ValidationError(
                    "delivery_target_url is required to enable a webhook-delivering automation.",
                    status_code=400,
                )
            try:
                await validate_delivery_url(body.delivery_target_url)
            except InvalidDeliveryUrlError as exc:
                raise ValidationError(str(exc), status_code=400) from exc

        effective_params_by_step: dict[UUID, dict] = {}
        for step in steps:
            step_override = body.params.get(step.id, {})
            # A TRIGGER step's override is routed through the ONE shared
            # mutual-exclusivity rule (`normalize_trigger_schedule_
            # override`) before merging over the blueprint's own default
            # — an enable-time override that sets ONLY ONE of the two
            # mutually-exclusive schedule keys (interval_seconds/
            # cron) would otherwise leave the blueprint's OTHER key
            # visible through this shallow merge, and the scheduler gives
            # interval_seconds precedence whenever both are present. An
            # override that touches NEITHER schedule key (including no
            # override at all) is returned unchanged, so an enable with
            # no schedule override still falls through to the blueprint's
            # own default unchanged.
            if step.role == StepRole.TRIGGER:
                step_override = normalize_trigger_schedule_override(step_override)
            merged_params = {**(step.params or {}), **step_override}
            if step.role == StepRole.TRIGGER:
                _refuse_invalid_schedule_override(step.id, step_override, merged_params)
            effective_params_by_step[step.id] = merged_params
            block = step.block
            schema = (block.parameter_schema if block else None) or {}
            required = schema.get("required") or []
            missing = [
                name
                for name in required
                if effective_params_by_step[step.id].get(name) in (None, "")
            ]
            if missing:
                raise ValidationError(
                    f"step {step.id} is missing required param(s): {', '.join(sorted(missing))}",
                    status_code=400,
                )
            properties = schema.get("properties")
            if isinstance(properties, dict):
                unknown_keys = set(body.params.get(step.id, {})) - set(properties)
                if unknown_keys:
                    raise ValidationError(
                        f"step {step.id} params include unknown key(s): "
                        f"{', '.join(sorted(unknown_keys))}",
                        status_code=400,
                    )

            if (
                block is not None
                and block.kind == AutomationBlockKind.ACTION
                and block.source == AiStepSource.LIBRARY_SKILL
                and block.source_skill_id is not None
                and not await check_skill_dispatchable(user_id, block.source_skill_id, db)
            ):
                reasons = await _unreachable_reasons_for_skills(
                    db, user_id, [block.source_skill_id]
                )
                raise _unreachable_skill_conflict(reasons[block.source_skill_id])

        # Every run goes through ONE persona (the
        # one the caller reaches the blueprint through) — refuse an instance
        # whose every run would then fail with `persona_does_not_offer_skill`.
        miss = await _run_persona_pair_miss(db, user_id, blueprint.id, [s.block for s in steps])
        if miss is not None:
            raise _pair_conflict(miss)

        instance = AutomationInstance(
            blueprint_id=blueprint.id,
            user_id=user_id,
            enabled=True,
            status=AutomationStatus.ACTIVE,
        )
        db.add(instance)

        minted_webhook_secrets_by_url: dict[str, str] = {}
        delivery_webhook_secret: str | None = None
        delivery_webhook_auth_type: str | None = None
        delivery_webhook_signature_header: str | None = None

        try:
            async with db.begin_nested():
                # populate instance.id; also the UNIQUE(blueprint_id, user_id) race
                await db.flush()

                for step in steps:
                    params = effective_params_by_step[step.id]
                    next_run_at = None
                    if step.role == StepRole.TRIGGER:
                        block = step.block
                        caps = (block.caps if block else None) or {}
                        next_run_at = compute_next_run_at(params, caps)
                    db.add(
                        AutomationInstanceStep(
                            instance_id=instance.id,
                            step_id=step.id,
                            params=params,
                            next_run_at=next_run_at,
                        )
                    )

                # Mint ONE credential per webhook-trigger step
                # (previously: only the first trigger step, silently
                # starving every other webhook trigger of a credential).
                # The response's `webhooks` list itself is built AFTER
                # commit, via `load_webhook_credentials` — that is the ONE place every
                # read site orders these rows, so this loop only needs to
                # remember which URL got which freshly-minted secret.
                for webhook_trigger_step in webhook_trigger_steps:
                    (
                        w_url,
                        w_secret,
                        _w_auth_type,
                        _w_signature_header,
                    ) = await mint_trigger_webhook(
                        db,
                        blueprint.id,
                        webhook_trigger_step.id,
                        webhook_trigger_step.block,
                        instance_id=instance.id,
                    )
                    minted_webhook_secrets_by_url[w_url] = w_secret

                if is_webhook_delivery:
                    assert body.delivery_target_url is not None  # enforced above (400 if missing)
                    (
                        delivery_webhook_secret,
                        delivery_webhook_auth_type,
                        delivery_webhook_signature_header,
                    ) = await mint_delivery_webhook(
                        db,
                        blueprint.id,
                        delivery_step.id,
                        delivery_step.block,
                        body.delivery_target_url,
                        instance_id=instance.id,
                    )
        except IntegrityError as e:
            # The pre-check above closes the common
            # "already enabled" race window, but not the whole write — the
            # webhook sidecar tables' `step_id` is STILL globally UNIQUE
            # today (not yet `(instance_id, step_id)`-scoped; see
            # `AutomationTriggerWebhook`/`AutomationDeliveryWebhook`'s own
            # docstrings), so a SECOND user enabling a webhook-triggered/
            # delivering SHARED blueprint whose trigger/delivery step
            # already has a minted credential (from the first enabler)
            # would otherwise crash with a raw 500 instead of a clean,
            # actionable error. Whole write is one SAVEPOINT so any
            # failure here — this one or a genuine
            # UNIQUE(blueprint_id, user_id) race — rolls back cleanly
            # rather than leaving a half-written instance.
            # The result is matched EXPLICITLY against the
            # constraint names this branch actually knows how to explain —
            # an FK/NOT-NULL/CHECK violation from anywhere else inside this
            # SAVEPOINT (a genuine bug, not a known race) used to fall
            # through to the webhook-collision message below, which is
            # specific and actionable-sounding but WRONG for anything
            # other than those two UNIQUE violations. Re-raised instead:
            # an unrecognised IntegrityError becomes a plain 500
            # (`_translate_service_errors` doesn't catch it), the honest
            # answer for an unknown integrity failure.
            #
            # An earlier version of this handler read
            # `e.orig.constraint_name` directly, which is ALWAYS None under
            # asyncpg (the name lives one level down, on `e.orig.__cause__`
            # — see `integrity_error_constraint_name`'s own docstring) — so
            # that code turned every IntegrityError here, including the two
            # named races below, into a raw 500, making the "already
            # claimed by another enabler" 409 unreachable and the
            # `uq_automation_instances_blueprint_user` branch immediately
            # below dead code. Resolved via the shared helper instead of a
            # bare `getattr`, which checks both `e.orig` (covers a driver
            # that puts the name directly there) and `e.orig.__cause__`
            # (asyncpg's actual shape).
            #
            # Migration 0095 separately made the
            # webhook-collision branch's OWN two constraint names
            # structurally UNREACHABLE: those column-level constraints no
            # longer exist (relaxed to
            # `uq_automation_{trigger,delivery}_webhooks_instance_step`),
            # and `instance.id` is always freshly minted a few lines above,
            # so it cannot collide with any other instance's row. The
            # constraint-name fix above still matters regardless — `integrity_error_
            # constraint_name` is what correctly resolves
            # `uq_automation_instances_blueprint_user` for the race this
            # branch DOES still need to catch.
            constraint = integrity_error_constraint_name(e)
            if constraint == "uq_automation_instances_blueprint_user":
                raise ConflictError("You have already enabled this automation.") from e
            raise

        await db.commit()

        blueprint = await _reload_blueprint_with_graph(db, blueprint.id)
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(blueprint, db, owner_id=user_id)
        webhooks = with_secrets(
            await load_webhook_credentials(db, instance_id=instance.id),
            minted_webhook_secrets_by_url,
        )
        return automation_out(
            blueprint,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, blueprint),
            webhooks=webhooks,
            delivery_webhook_secret=delivery_webhook_secret,
            delivery_webhook_auth_type=delivery_webhook_auth_type,
            delivery_webhook_signature_header=delivery_webhook_signature_header,
        )


async def disable_blueprint(user_id: UUID, blueprint_id: UUID) -> None:
    """**SOFT** disable — ``DELETE /api/automations/blueprints/{id}/enable``.

    Sets the caller's own instance ``enabled=False``/``status=disabled`` and
    clears every trigger instance-step's scheduler cursor (mirrors
    ``update_automation``'s own disable branch) — the instance row itself,
    its instance-steps, its ``automation_runs`` history, and any webhook
    sidecars all SURVIVE. Idempotent: disabling an already-disabled instance
    is a no-op 204, not an error.

    Previously this hard-deleted the instance outright (CASCADE-destroying
    run history and any delivered-message linkage); that destructive
    behaviour is now ``delete_instance`` (``DELETE .../instance``), a
    separate, explicit action. Re-enabling after a soft disable is
    ``update_instance`` (``PATCH .../instance``, ``enabled=True``) — NOT a
    second ``POST .../enable``, which 409s against the still-existing
    instance row (``UNIQUE(blueprint_id, user_id)``).

    Raises ``NotFoundError`` (404) when the caller has no instance to
    disable, or when the resolved instance belongs to the caller's OWN
    PRIVATE automation rather than a shared blueprint (the fifth and last route on this
    surface that resolves its target purely via ``load_own_instance``;
    ``_require_shared_blueprint`` already covers the other four) — same
    "unknown or not yours" shape as every other automations route.
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)
        if not instance.enabled:
            return  # already disabled — idempotent no-op

        instance.enabled = False
        instance.status = AutomationStatus.DISABLED
        instance.updated_at = datetime.now(UTC)

        instance_steps = await load_own_instance_steps(db, instance.id)
        trigger_step_ids = (
            (
                await db.execute(
                    select(AutomationStep.id).where(
                        AutomationStep.automation_id == blueprint_id,
                        AutomationStep.role == StepRole.TRIGGER,
                    )
                )
            )
            .scalars()
            .all()
        )
        for step_id in trigger_step_ids:
            inst_step = instance_steps.get(step_id)
            if inst_step is not None:
                inst_step.next_run_at = None

        await db.commit()


async def delete_instance(user_id: UUID, blueprint_id: UUID) -> None:
    """**HARD** delete — ``DELETE /api/automations/blueprints/{id}/instance``. The one
    irreversible action on this surface; ``disable_blueprint`` above
    (``DELETE .../enable``) is the soft, history-preserving one.

    Deletes the caller's own ``automation_instances`` row outright. CASCADEs
    (all ``ON DELETE CASCADE`` on ``instance_id``):
      - ``automation_instance_steps`` — every per-step runtime row.
      - ``automation_runs`` — this instance's ENTIRE run history, destroyed.
      - ``automation_trigger_webhooks`` / ``automation_delivery_webhooks`` —
        this instance's minted credentials, destroyed (a re-enable mints
        fresh ones).
    NOT cascaded (the FK runs the OTHER direction):
      - the monitoring conversation (``automation_instances.conversation_id
        -> conversations.id ON DELETE SET NULL``) — deleting the
        CONVERSATION clears this row, not the reverse; the conversation
        itself survives, just no longer joined into the sidebar's
        Automations grouping.
      - ``messages.automation_run_id -> automation_runs.id ON DELETE SET
        NULL`` — any message tagged by a now-deleted run keeps its content,
        only the run-provenance tag is cleared.
    Never touches the shared blueprint row, or any OTHER user's instance of
    it — mirrors the pre-existing (now-renamed) disable behaviour exactly.

    Raises ``NotFoundError`` (404) when the caller has no instance —
    same "unknown or not yours" shape as every other automations route.
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)
        await db.delete(instance)
        await db.commit()


async def _instance_response(
    db: AsyncSession,
    blueprint_id: UUID,
    instance: AutomationInstance,
    *,
    webhooks: list[WebhookCredentialOut] | None = None,
) -> AutomationOut:
    """Shared response-builder for ``update_instance``/``resume_instance``/
    ``rotate_instance_webhook_secret`` — reload the blueprint's graph +
    this instance's steps and build an ``AutomationOut``. Every caller
    now passes ``webhooks`` (``update_instance``/
    ``resume_instance`` used to leave it at its default ``None``,
    mirroring ``resume_automation``/``update_automation``'s own
    earlier scope gap in ``services/automations.py``; both surfaces
    were fixed together, since the frontend now stores
    these responses straight into long-lived state and an empty list
    reads as "the webhook trigger was deleted"). ``secret`` is always
    ``None`` on these three — only ``rotate_instance_webhook_secret``
    (extended to a list) populates one, on the
    entry it just rotated — this shared kwarg
    shape so its response-building isn't a re-typed inline copy of this
    function's own body."""
    blueprint = await _reload_blueprint_with_graph(db, blueprint_id)
    instance_steps = await load_own_instance_steps(db, instance.id)
    blocked_map = await blocked_write_tools_by_block(blueprint, db, owner_id=instance.user_id)
    return automation_out(
        blueprint,
        instance=instance,
        instance_steps=instance_steps,
        include_graph=True,
        blocked_write_tools_by_block=blocked_map,
        needs_tool_approval=await approvals_svc.needs_approval_for(db, instance.user_id, blueprint),
        webhooks=webhooks,
    )


async def instances_on_persona(user_id: UUID, persona_id: UUID) -> list[AutomationOut]:
    """The caller's own instances of admin blueprints that run as *persona_id* (the persona
    through which they reach each, ``blueprint_run_persona``), newest enabled first - what the
    chat automation tools show of the templates on a persona. Read-only
    views: each carries ``needs_tool_approval`` for the caller's own instance."""
    async with session() as db:
        rows = (
            await db.execute(
                select(AutomationInstance)
                .join(Automation, Automation.id == AutomationInstance.blueprint_id)
                .where(AutomationInstance.user_id == user_id, Automation.user_id.is_(None))
                .order_by(AutomationInstance.created_at.desc(), AutomationInstance.id)
            )
        ).scalars()
        instances = list(rows)
        run_personas = await blueprint_run_personas(
            db, [i.blueprint_id for i in instances], user_id
        )
        out: list[AutomationOut] = []
        for instance in instances:
            found = run_personas.get(instance.blueprint_id)
            if found is None or found[0] != persona_id:
                continue
            webhooks = await load_webhook_credentials(db, instance_id=instance.id)
            out.append(
                await _instance_response(db, instance.blueprint_id, instance, webhooks=webhooks)
            )
        return out


async def get_instance(user_id: UUID, blueprint_id: UUID) -> AutomationOut:
    """The caller's own instance detail for *blueprint_id* — ``GET
    /api/automations/blueprints/{id}/instance``.

    The general ``GET /api/automations/{id}`` route (``services/
    automations.py::get_automation``) 404s here on purpose — it scopes via
    ``load_automation_with_graph``'s ``automation.user_id == user_id``
    check, which a shared blueprint (``user_id IS NULL``) can never
    satisfy for ANY enabler, no matter how legitimately they own an
    instance of it. This is the instance-scoped twin that was missing: the
    other instance-scoped routes (PATCH/DELETE/run/resume/webhook-rotate)
    all resolve via ``load_own_instance`` and return an ``AutomationOut``
    already, but none of them is a plain read — the automation instance view
    needs one to (re)load a blueprint instance's detail (e.g. on open, or
    after a refresh) without first mutating it.

    Raises ``NotFoundError`` (404) when the caller has no instance of
    *blueprint_id* — same "unknown or not yours" posture as every other
    route on this surface. Deliberately does NOT call
    ``_require_shared_blueprint``: unlike the mutating routes (where a
    private automation on this surface is a genuine hazard — see that
    function's own docstring), a plain read has no such risk, so this
    works for the caller's own private automation too — though the
    general ``GET /{id}`` already covers that case; frontend callers that
    don't know in advance which kind they have can safely call this one
    uniformly for a blueprint instance.

    **Follow-up:** this is the read surface the
    UI half needs for a shared blueprint's per-credential display — before
    this, ONLY the enable/rotate mint responses ever carried
    ``AutomationOut.webhooks`` for an instance; a caller re-opening this
    instance's detail (the common case, not right after enabling) had
    nowhere to read the list back from. Populated via the same
    ``load_webhook_credentials`` every mint/rotate site uses — ``secret``
    is always ``None`` here (a plain read never reveals one).
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        webhooks = await load_webhook_credentials(db, instance_id=instance.id)
        return await _instance_response(db, blueprint_id, instance, webhooks=webhooks)


async def update_instance(
    user_id: UUID, blueprint_id: UUID, body: InstanceUpdateRequest
) -> AutomationOut:
    """``PATCH /api/automations/blueprints/{id}/instance`` — partial update of the CALLER's own
    instance/instance-steps. NEVER writes ``automations``/``automation_steps`` (the
    shared blueprint definition) — unlike ``update_automation`` (reachable
    only for a blueprint the caller themselves authored), a shared
    blueprint may have N other enablers whose instances this call must not
    be able to affect.

    See ``InstanceUpdateRequest`` for the field semantics. Processing order:
    ``params`` (per named step, validated against that step's own block
    schema exactly like ``enable_blueprint`` — for a TRIGGER step, stored
    and recomputed exactly like ``schedule`` below), then ``schedule``
    (replaces every TRIGGER step's instance params
    + recomputes its cursor — wins over ``params`` for a step named in
    both), then ``enabled`` (recomputes every trigger cursor from the
    now-current effective params when transitioning to active and
    ``schedule``/``params`` didn't already do it; clears every trigger
    cursor when transitioning to inactive).

    Raises ``NotFoundError`` (404) when the caller has no instance,
    ``ValidationError`` (400) for an unknown step id, a missing required
    param, an undeclared param key, or an empty schedule, and
    ``ConflictError`` (409) when ``enabled: true`` re-activates an instance
    the caller no longer reaches — no connected persona offers the
    blueprint, or a pinned skill is out of reach (``_require_reachable_to_
    activate``).
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)

        blueprint = await _load_blueprint_with_steps_and_block(db, blueprint_id)
        steps = list(blueprint.steps or [])
        step_by_id = {s.id: s for s in steps}
        instance_steps = await load_own_instance_steps(db, instance.id)

        schedule_touched_step_ids: set[UUID] = set()
        changed_instance_steps: dict[UUID, UUID] = {}

        # The employee's own name for this blueprint, on the INSTANCE row
        # only (never ``blueprint.display_name``, which every other enabler sees). Absent
        # leaves it; null / blank clears it so the blueprint's name returns.
        renamed_from: str | None = None
        followed: list = []
        wanted_name = body.display_name
        if wanted_name == blueprint.display_name:
            # The shared name itself is "follow the blueprint", never a pinned copy of it
            # (an admin rename must still reach this employee).
            wanted_name = None
        if "display_name" in body.model_fields_set and wanted_name != instance.display_name:
            new_effective = wanted_name if wanted_name is not None else blueprint.display_name
            old_effective = effective_name(blueprint, instance)
            if new_effective != old_effective:
                await lock_names(db, user_id)
                await refuse_clash(db, user_id, new_effective, own_blueprint_id=blueprint.id)
                renamed_from = old_effective
                followed = await follow_rename(
                    db,
                    instance_ids=[instance.id],
                    old_name=old_effective,
                    new_name=new_effective,
                )
            instance.display_name = wanted_name

        if body.params is not None:
            unknown_step_ids = set(body.params) - set(step_by_id)
            if unknown_step_ids:
                raise ValidationError(
                    "params references unknown step id(s): "
                    f"{sorted(str(i) for i in unknown_step_ids)}",
                    status_code=400,
                )
            for step_id, new_params in body.params.items():
                step = step_by_id[step_id]
                block = step.block
                schema = (block.parameter_schema if block else None) or {}
                required = schema.get("required") or []
                missing = [name for name in required if new_params.get(name) in (None, "")]
                if missing:
                    raise ValidationError(
                        f"step {step_id} is missing required param(s): "
                        f"{', '.join(sorted(missing))}",
                        status_code=400,
                    )
                properties = schema.get("properties")
                if isinstance(properties, dict):
                    unknown_keys = set(new_params) - set(properties)
                    if unknown_keys:
                        raise ValidationError(
                            f"step {step_id} params include unknown key(s): "
                            f"{', '.join(sorted(unknown_keys))}",
                            status_code=400,
                        )
                # This branch had the defect the `schedule` branch had: writing
                # ONE schedule key left the blueprint's other key in place, and
                # the scheduler prefers that one. It is not masked by the
                # required-key check above: the
                # REAL seeded trigger/scheduled block has no `required` list
                # at all; only this file's own test FIXTURE block declares
                # one). A step id role check, not a schema check: only a
                # TRIGGER step's params carry the two mutually-exclusive
                # schedule keys, so writing THIS step's params through the
                # SAME shared rule (`normalize_trigger_schedule_override`)
                # the `schedule` branch below and `enable_blueprint` also
                # use — stops the blueprint's other schedule key from
                # silently winning on the next recompute, exactly as the `schedule`
                # branch below now does. Also fixes a SEPARATE defect in
                # the same branch: this write never recomputed the
                # trigger cursor at all (even in the same-key case) —
                # `inst_step.next_run_at` was left pointing at the
                # PRE-PATCH schedule, contradicting the freshly-stored
                # params in the very same response. The recompute stays
                # UNCONDITIONAL even when *new_params* touches neither
                # schedule key (an earlier,
                # unconditional two-key-null-fill version of this branch
                # regressed an EMPTY `{"params": {step_id: {}}}` PATCH
                # into permanently clearing a still-enabled instance's
                # cursor forever; `normalize_trigger_schedule_override`
                # leaves such an override UNCHANGED, and
                # `effective_trigger_params` correctly declines to heal
                # an overlay that sets neither key — so the recompute
                # here falls through to, and RESTORES, the blueprint's
                # own cursor instead of nulling it).
                if step.role == StepRole.TRIGGER:
                    new_params = normalize_trigger_schedule_override(new_params)
                    _refuse_invalid_schedule_override(
                        step_id, new_params, effective_trigger_params(step.params, new_params)
                    )
                inst_step = instance_steps.get(step_id)
                if inst_step is not None:
                    if (inst_step.params or {}) != new_params:
                        # The enabler changed what this step is
                        # told to do, so its tool approvals end (their own instance only).
                        changed_instance_steps[step_id] = inst_step.id
                    inst_step.params = new_params
                    inst_step.updated_at = datetime.now(UTC)
                    if step.role == StepRole.TRIGGER:
                        caps = (step.block.caps if step.block else None) or {}
                        inst_step.next_run_at = compute_next_run_at(
                            effective_trigger_params(step.params, inst_step.params), caps or {}
                        )
                        schedule_touched_step_ids.add(step_id)

        cleared_approvals = await approvals_svc.clear_step_approvals(db, changed_instance_steps)

        if body.schedule is not None:
            if body.schedule.cron is None and body.schedule.interval_seconds is None:
                raise ValidationError(
                    "schedule must include either cron or interval_seconds.",
                    status_code=400,
                )
            # `body.schedule` always sets at least one key (the
            # ValidationError above refuses an empty schedule), so this
            # always takes `normalize_trigger_schedule_override`'s "touches
            # a schedule key" branch, exactly like `schedule_to_params`
            # (`_automations_shared.py`) already builds THE SAME dict from
            # an `AutomationSchedule` for the private-automation path.
            # Calling that shared helper directly here instead of hand-rolling
            # an identical, character-for-character copy of it is exactly the
            # "one write-side rule, not N hand-rolled ones" principle — this
            # was the last surviving copy.
            new_trigger_params = schedule_to_params(body.schedule)

            for step in steps:
                if step.role != StepRole.TRIGGER:
                    continue
                inst_step = instance_steps.get(step.id)
                if inst_step is None:
                    continue
                inst_step.params = new_trigger_params
                inst_step.updated_at = datetime.now(UTC)
                caps = (step.block.caps if step.block else None) or {}
                # Computed from the SAME overlay the scheduler's post-run
                # recompute uses (`effective_trigger_params`) — not from
                # `new_trigger_params` alone — so the cursor this response
                # returns can never disagree with what the scheduler
                # recomputes moments later. A no-op today for THIS branch
                # specifically (the instance dict above already carries
                # both keys explicitly, so overlaying it onto the
                # blueprint's own params changes nothing) — kept for
                # symmetry with the `enabled` branch below and so this
                # stays correct if the overlay's shape ever changes again.
                inst_step.next_run_at = compute_next_run_at(
                    effective_trigger_params(step.params, inst_step.params), caps or {}
                )
                schedule_touched_step_ids.add(step.id)

        if body.enabled is not None:
            if body.enabled and not instance.enabled:
                await _require_reachable_to_activate(db, user_id, blueprint_id, steps)
                instance.enabled = True
                instance.status = AutomationStatus.ACTIVE
                for step in steps:
                    if step.role != StepRole.TRIGGER or step.id in schedule_touched_step_ids:
                        continue
                    inst_step = instance_steps.get(step.id)
                    if inst_step is None:
                        continue
                    caps = (step.block.caps if step.block else None) or {}
                    # heals a pre-existing
                    # single-key instance overlay row on READ (see
                    # `effective_trigger_params`'s own docstring) — this
                    # is the one recompute site that must also heal it.
                    inst_step.next_run_at = compute_next_run_at(
                        effective_trigger_params(step.params, inst_step.params), caps or {}
                    )
            elif not body.enabled and instance.enabled:
                instance.enabled = False
                instance.status = AutomationStatus.DISABLED
                for step in steps:
                    if step.role != StepRole.TRIGGER:
                        continue
                    inst_step = instance_steps.get(step.id)
                    if inst_step is not None:
                        inst_step.next_run_at = None

        instance.updated_at = datetime.now(UTC)
        await db.commit()
        approvals_svc.audit_cleared(user_id, blueprint_id, cleared_approvals, reason="step_changed")
        if renamed_from is not None:
            write_renamed_trace(
                kind="instance",
                user_id=user_id,
                automation_id=blueprint_id,
                instance_id=instance.id,
                old_name=renamed_from,
                new_name=effective_name(blueprint, instance),
                conversations_renamed=len(followed),
            )
            announce_renamed_conversations(followed)
        # See get_instance's own webhooks= call above
        # — PATCH must not silently wipe the webhook credentials list.
        webhooks = await load_webhook_credentials(db, instance_id=instance.id)
        return await _instance_response(db, blueprint_id, instance, webhooks=webhooks)


async def precheck_instance_run(user_id: UUID, blueprint_id: UUID) -> UUID:
    """Ownership precheck for ``POST /api/automations/blueprints/{id}/
    instance/run`` — mirrors ``services/
    automations.py``'s ``precheck_manual_run``, scoped to the caller's own
    instance of a blueprint they may not have authored. Returns the
    resolved instance's id, which the transport layer passes straight into
    ``start_manual_run(blueprint_id, instance_id=..., ...)`` (mirrors the
    webhook receiver's instance-scoped run — for a shared blueprint with N enablers,
    *blueprint_id* alone no longer identifies which instance to run; the
    caller's OWN instance, resolved HERE, is what must actually execute).

    Raises ``NotFoundError`` (404) when the caller has no instance to run.
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)
        return instance.id


async def resume_instance(user_id: UUID, blueprint_id: UUID) -> AutomationOut:
    """``POST /api/automations/blueprints/{id}/instance/resume`` —
    resume the CALLER's own instance from
    ``status='error'``. Mirrors ``services/automations.py``'s
    ``resume_automation`` exactly, scoped to the instance only — never
    writes the shared blueprint row (same boundary ``update_instance``
    enforces).

    Raises ``NotFoundError`` (404) when the caller has no instance,
    ``ConflictError`` (409) when status is not 'error' or when the caller
    no longer reaches the blueprint (no connected persona offers it, or a
    pinned skill is out of reach — ``_require_reachable_to_activate``; the instance stays in
    error), and
    ``InternalStateError`` (500) when the blueprint has no trigger step at
    all (data integrity error).
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)
        if instance.status != AutomationStatus.ERROR:
            raise ConflictError(
                f"Automation is not in an error state (status={instance.status!r}) "
                "— nothing to resume."
            )

        blueprint = await _load_blueprint_with_steps_and_block(db, blueprint_id)
        steps = list(blueprint.steps or [])
        instance_steps = await load_own_instance_steps(db, instance.id)

        trigger_steps = [s for s in steps if s.role == StepRole.TRIGGER]
        if not trigger_steps:
            raise InternalStateError("Automation has no trigger step — data integrity error.")
        await _require_reachable_to_activate(db, user_id, blueprint_id, steps)

        instance.status = AutomationStatus.ACTIVE
        for trigger_step in trigger_steps:
            caps = (trigger_step.block.caps if trigger_step.block else None) or {}
            inst_step = instance_steps.get(trigger_step.id)
            if inst_step is None:
                continue
            next_run = compute_next_run_at(
                effective_trigger_params(trigger_step.params, inst_step.params), caps or {}
            )
            inst_step.next_run_at = next_run
        instance.last_error = None
        instance.updated_at = datetime.now(UTC)
        await db.commit()
        # See get_instance's own webhooks= call above
        # — resume must not silently wipe the webhook credentials list.
        webhooks = await load_webhook_credentials(db, instance_id=instance.id)
        return await _instance_response(db, blueprint_id, instance, webhooks=webhooks)


async def rotate_instance_webhook_secret(
    user_id: UUID, blueprint_id: UUID, step_id: UUID | None = None
) -> AutomationOut:
    """``POST /api/automations/blueprints/{id}/instance/webhook/rotate``
    (extended to a per-step ``step_id`` param) — replace ONE of the CALLER's own instance's inbound
    webhook secrets IN PLACE. The instance-scoped twin of ``services/
    automations.py``'s ``services/automation_webhooks.py::
    rotate_webhook_secret`` (which is reachable only for a blueprint the
    caller themselves authored, via ``load_automation_owned_by`` — always
    false for a shared blueprint, since its ``user_id IS NULL``): an
    enabler of a SHARED blueprint had no way to ever re-read or rotate a
    credential ``enable_blueprint`` minted for their own instance — the one-time ``POST
    .../enable`` response was the
    ONLY time they ever saw it, and losing it forced the destructive
    ``DELETE .../instance`` + a fresh ``POST .../enable`` just to mint a
    new one. It is also what makes a credential ROW ``save_blueprint_
    graph``'s ``confirm_trigger_webhook_addition`` path mints for a
    PRE-EXISTING enabler actually
    usable: that row's own minted secret is discarded on write (nowhere to
    return it to at admin-save time), so this route is the only way that
    enabler ever gets a working secret for it, without deleting and
    re-enabling.

    Ownership resolved purely via ``load_own_instance`` + ``_require_
    shared_blueprint`` — the same two-step chokepoint every other route on
    this instance-scoped surface uses (``update_instance``/
    ``resume_instance``/``precheck_instance_run``): 404 when the caller has
    no instance of *blueprint_id* at all, and 404 (NOT the private
    ``PATCH``/``POST /{id}/webhook/rotate`` surface's ownership check) when
    *blueprint_id* names the caller's OWN private automation rather than a
    shared blueprint — a private automation always has its own general-
    purpose ``POST /{id}/webhook/rotate`` for exactly this.

    Same **hard cutover**, same URL-stable, same auth-mode-preserving,
    same-mode-only-column UPDATE, and same one-time-reveal response
    contract as the private rotate — the mint + auth-mode UPDATE is the
    SAME ``replace_webhook_secret`` helper
          (``_automations_shared.py``) the private rotate now also calls, so
    there is exactly one implementation of the risky part (the raw-SQL
    ``pgp_sym_encrypt`` hmac branch), not two independently-maintained
    copies.

    The credential row's *lookup* differs from the private rotate's own:
    keyed on ``(instance_id, step_id)`` — the REAL 1:1 key
    since migration 0095 (``uq_automation_trigger_webhooks_instance_
    step``), not ``instance_id`` alone. Every row for THIS instance is
    loaded by ``instance_id`` alone (a simplification:
    an ``automation_trigger_webhooks`` row is only ever minted for a
    ``trigger/webhook`` step, so filtering additionally by "this
    blueprint's own webhook-trigger step ids" was always redundant); the
    ``step_id`` QUERY PARAM is then matched against each candidate row's
    own ``step_id`` (or its own ``id`` for a legacy
    row with none).

    **Disambiguation (``enable_blueprint`` mints ONE row per webhook-
    trigger step, so a two-webhook-trigger blueprint's enabler genuinely
    has TWO rows, not the "ordinarily one" an earlier reading assumed).**
    Every row for THIS instance is loaded first:
      - **zero rows** -> ``ConflictError`` (409) — this instance isn't
        webhook-triggered at all.
      - **the *step_id* param is given** -> rotates the ONE row whose OWN
        ``step_id`` matches it, or whose OWN ``id``
        matches it (see the next bullet for why a row's id is ever an
        accepted token here), or ``ValidationError`` (400) if neither
        matches any row of this instance.
      - **exactly one row overall, *step_id* omitted** -> rotates it (the
                  earlier single-row behaviour, preserved verbatim for the common
        case).
      - **more than one row, *step_id* omitted** -> ``ConflictError``
        (409) naming every candidate in ``.detail["step_ids"]``
        (``_translate_service_errors`` surfaces ``.detail`` on this
        router — see that function's own docstring) so the caller can
        retry with one of them. This list has
        EXACTLY ``len(rows)`` entries, never fewer — a legacy ``step_id
        IS NULL`` row (pre- , predates per-step credentials) has no
        step id to contribute, so its OWN row ``id`` stands in instead
        (and the ``step_id`` param above accepts it). The earlier version
        filtered null-step_id rows out of this list entirely, which
        silently undercounted it (e.g. "2 webhook credentials" naming
        only 1 candidate) and left a legacy row permanently unreachable
        via ``step_id``.

    Raises ``NotFoundError`` (404) when the caller has no instance, or when
    *blueprint_id* names a private automation; ``ConflictError`` (409) as
    above; ``ValidationError`` (400) for a *step_id* that doesn't name one
    of this instance's own webhook credentials.
    """
    async with session() as db:
        instance = await load_own_instance(db, blueprint_id, user_id)
        if instance is None:
            raise NotFoundError("You have not enabled this automation.")
        await _require_shared_blueprint(db, blueprint_id)

        rows = (
            (
                await db.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.instance_id == instance.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            raise ConflictError("This automation instance is not webhook-triggered.")

        if step_id is not None:
            # Matches either the row's OWN
            # step_id, or (for a legacy step_id IS NULL row — see
            # WebhookCredentialOut.step_id's own docstring) the row's OWN
            # id — see the disambiguation branch below for why a legacy
            # row's candidate token is its row id, not a step id it
            # doesn't have.
            matched = [r for r in rows if step_id in (r.step_id, r.id)]
            if not matched:
                raise ValidationError(
                    f"step_id {step_id} does not name a webhook-trigger credential "
                    "of this automation instance.",
                    status_code=400,
                )
            webhook_row = matched[0]
        elif len(rows) > 1:
            # EVERY row gets a candidate
            # token here, even a legacy step_id IS NULL row (predates per-step
            # credentials) — using ITS OWN id in place
            # of a step id it doesn't have. Filtering those out entirely
            # (the earlier behaviour) silently made a legacy row
            # unreachable via step_id AND left `step_ids` shorter than
            # `len(rows)` with no explanation, e.g. "2 webhook credentials"
            # naming only 1 candidate. Sorted by plain string value here
            # (not position — that needs a second query this error path
            # doesn't otherwise need) — any stable order is fine for an
            # error payload; nothing depends on it matching the display
            # order `load_webhook_credentials` builds for the actual
            # response below.
            candidate_tokens = sorted(
                (r.step_id if r.step_id is not None else r.id for r in rows), key=str
            )
            message = (
                f"This automation instance has {len(rows)} webhook credentials — "
                "pass step_id to name which one to rotate."
            )
            raise ConflictError(
                message,
                detail={
                    "code": "webhook_step_id_required",
                    "message": message,
                    "step_ids": [str(token) for token in candidate_tokens],
                },
            )
        else:
            webhook_row = rows[0]

        new_secret = await replace_webhook_secret(db, webhook_row)
        await db.commit()

        logger.info(
            "webhook secret rotated for step %s of instance %s of blueprint %s (user %s)",
            webhook_row.step_id,
            instance.id,
            blueprint_id,
            user_id,
        )

        # The response's webhooks list is
        # built through the SAME canonically-ordered helper every other
        # read site uses, not a hand-rolled sort — see
        # load_webhook_credentials's own docstring.
        base_url = (await get_public_url(db)).rstrip("/")
        webhook_url = f"{base_url}/api/automations/webhooks/{webhook_row.webhook_id}"
        webhooks = with_secrets(
            await load_webhook_credentials(db, instance_id=instance.id),
            {webhook_url: new_secret},
        )

        return await _instance_response(db, blueprint_id, instance, webhooks=webhooks)
