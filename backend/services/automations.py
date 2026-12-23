"""Service layer for user-facing automation DEFINITIONS and run-state.

The HTTP-agnostic core behind ``backend/api/automations.py`` (all endpoints
except the whole-graph save/validate — ``backend/services/automation_graph.py``
— and webhook-credential management — ``backend/services/automation_webhooks.py``).

Every function here is **user-scoped like ``services/conversations.py``**:
it takes a bare ``user_id`` (the id is genuinely all these functions should
know about the caller — nothing branches on role or email) and enforces
ownership per query via ``load_automation_owned_by``/
``load_automation_with_graph``. A user can ONLY see and modify their own
automations — this is a security boundary enforced by every function below.

Capability boundaries are kept deliberately distinct (for
the blueprint/instance split, which builds ON these services):

  - definition reads/writes  — ``create/list/get/update/delete_automation``
  - run-state                — ``resume_automation`` (error -> active) and
                               ``is_automation_active`` (the inbound
                               webhook's run gate); status/last_error travel
                               on the returned ``AutomationOut``
  - scheduling-cursor writes — ``next_run_at`` lives on the TRIGGER STEP
                              create/update/resume
                               write it there via the scheduler's own
                               ``compute_next_run_at`` (poll-floor enforced)
  - the graph save           — ``services/automation_graph.py``
  - webhook sidecars         — ``services/automation_webhooks.py``

Domain errors only (``backend/services/errors.py``) — the REST router
translates: ``NotFoundError`` -> 404, ``ValidationError`` -> its
``status_code`` hint, ``ConflictError`` -> 409, ``InternalStateError`` -> 500.

The runner/scheduler param-key contract (``interval_seconds``/``cron``/``timezone``
on the trigger step; ``prompt_template`` rendering; delivery dispatch by
``block.kind``) is documented on ``backend/api/automations.py`` and
unchanged by this extraction.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from backend.automations.delivery_webhook import InvalidDeliveryUrlError, validate_delivery_url
from backend.automations.graph_runner import effective_trigger_params
from backend.db.constants import (
    PERSONAL_SKILL_BLOCK_ID,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.configuration import Skill
from backend.db.models.identity import User
from backend.rbac.enforce import check_skill_dispatchable
from backend.schemas.automations import (
    AutomationBlockOut,
    AutomationCreate,
    AutomationOut,
    AutomationPersonalSkillOption,
    AutomationRunOut,
    AutomationUpdate,
)
from backend.services import automation_run_actions as run_actions_svc
from backend.services import automation_tool_approvals as approvals_svc
from backend.services._automations_shared import (
    automation_out,
    block_read_fields,
    blocked_write_tools_by_block,
    blocked_write_tools_by_listed_block,
    compute_next_run_at,
    get_action_block,
    get_delivery_block_by_id,
    get_trigger_block_by_id,
    latest_delivery_conversation_by_run,
    load_automation_owned_by,
    load_automation_with_graph,
    load_own_instance,
    load_own_instance_steps,
    load_own_instance_steps_by_instance_ids,
    load_own_instances,
    load_steps,
    load_webhook_credentials,
    mint_delivery_webhook,
    mint_trigger_webhook,
    own_persona_info,
    schedule_to_params,
    sync_instance_step_params,
    validate_schedule,
    webhook_credentials_by_automation,
    with_secrets,
)
from backend.services._own_automation_steps import (
    PERSONAL_SKILL_DELETED_MESSAGE,
    ensure_personal_skill_block,
    personal_skill_options,
)
from backend.services._persona_scope import own_automation_skill_offered, persona_reach
from backend.services._session import session
from backend.services.automation_names import (
    announce_renamed_conversations,
    effective_name,
    follow_rename,
    lock_names,
    next_free_name,
    refuse_clash,
    write_renamed_trace,
)
from backend.services.errors import (
    ConflictError,
    InternalStateError,
    NotFoundError,
    ValidationError,
)

logger = logging.getLogger(__name__)


async def _refuse_if_dormant(db, automation: Automation, user_id: UUID) -> None:
    """``ConflictError`` (409) when an own automation cannot be enabled,
    resumed or run right now: its persona is one its owner
    cannot reach (the message names the persona only, never a
    skill), or a personal-skill step lost its skill. A no-op
    for anything else."""
    if automation.persona_id is None:
        return
    reach = (await persona_reach(db, user_id, [automation.persona_id])).get(automation.persona_id)
    if reach is not None and not reach[1]:
        raise ConflictError(
            f"You can't reach the persona {reach[0]!r} this automation belongs to right now "
            "— ask your administrator to connect you to it (or enable it), then try again."
        )
    broken = await db.execute(
        select(AutomationStep.id)
        .where(
            AutomationStep.automation_id == automation.id,
            AutomationStep.personal_skill_deleted.is_(True),
        )
        .limit(1)
    )
    if broken.first() is not None:
        raise ConflictError(PERSONAL_SKILL_DELETED_MESSAGE)


async def list_user_blocks(
    user_id: UUID,
    kind: AutomationBlockKind,
    automation_id: UUID | None = None,
    persona_id: UUID | None = None,
) -> list[AutomationBlockOut]:
    """List enabled blocks of the given ``kind`` the user can compose from.

    Visibility filter (both-gates alignment): a block with
    ``required_skill_id IS NULL`` is always shown. A block with a non-NULL
    ``required_skill_id`` is only shown when the caller passes
    ``check_skill_dispatchable`` for that skill — one of their connected
    personas offers it, the same predicate a dispatch of that
    skill applies, so a
    block is never offered for a skill the user cannot actually invoke. This
    filter applies uniformly regardless of ``kind``.

    NOTE: this is a **visibility/UX filter**, not a security boundary.  The
    real security gates are the runtime access checks (the Supervisor's
    selected-persona gate + ``check_skill_access`` in ``agents/groups/base.py``) and the autonomy
    ceiling applied by the runner. Filtering here prevents users from being
    offered blocks they cannot actually use, reducing confusion from
    automations that would silently no-op.

    Each returned block's ``blocked_write_tools`` (extended to block
    granularity) previews which of its skill's declared tools the read-only autonomy
    ceiling would fail-safe-block at dispatch time — see
    ``blocked_write_tools_by_listed_block``.

    **Scoped to an automation's persona.** With
    *automation_id* — one of the caller's OWN automations (404 otherwise) —
    a block naming a skill (``source_skill_id`` / ``required_skill_id``) is
    listed only when that automation's persona offers every skill it names
    (``persona_skills``); a block with no skill is always listed. Without
    it, the caller's whole reachable catalogue as before. *persona_id* is the
    same scope for the create flow, before an automation exists: a persona
    the caller is connected to and may use (``NotFoundError`` otherwise, like
    an unknown *automation_id*); passing both is a 422. Scoped, a skill block
    is also listed only if every skill it names is enabled and its gate skill
    passes ``check_skill_dispatchable`` — consistent with graph save. The generic
    personal-skill system block is never listed here — the owner's personal
    skills come from ``list_personal_skill_options``.
    """
    async with session() as db:
        if automation_id is not None and persona_id is not None:
            raise ValidationError("Pass automation_id or persona_id, not both.", status_code=422)
        if automation_id is not None:
            scoped = await load_automation_owned_by(automation_id, user_id, db)
            persona_id = scoped.persona_id
        elif persona_id is not None:
            reach = (await persona_reach(db, user_id, [persona_id])).get(persona_id)
            if reach is None or not reach[1]:
                raise NotFoundError("Persona not found.")
        result = await db.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.enabled == True,  # noqa: E712
                # The generic personal-skill system block is not catalogue
                # content (by source — the DB pins that source to one id).
                or_(
                    AutomationBlock.source.is_(None),
                    AutomationBlock.source != AiStepSource.PERSONAL_SKILL,
                ),
            )
        )
        blocks = result.scalars().all()
        persona_offered: set[UUID] = set()
        skill_enabled: dict[UUID, bool] = {}
        if persona_id is not None:
            named = {
                sid
                for b in blocks
                for sid in (b.source_skill_id, b.required_skill_id)
                if sid is not None
            }
            persona_offered = await own_automation_skill_offered(db, persona_id, named)
            if named:
                skill_enabled = dict(
                    (
                        await db.execute(select(Skill.id, Skill.enabled).where(Skill.id.in_(named)))
                    ).all()
                )
        blocked_map = await blocked_write_tools_by_listed_block(list(blocks), db)

        visible: list[AutomationBlockOut] = []
        for b in blocks:
            if persona_id is not None:
                # Scoped to the automation's persona: its own
                # offer decides, for the dispatched skill and the gate alike.
                named_ids = {
                    sid for sid in (b.source_skill_id, b.required_skill_id) if sid is not None
                }
                accessible = named_ids <= persona_offered and all(
                    skill_enabled.get(sid) for sid in named_ids
                )
                if accessible and b.required_skill_id is not None:
                    accessible = await check_skill_dispatchable(user_id, b.required_skill_id, db)
            elif b.required_skill_id is None:
                # No skill requirement — always show (original v1 behaviour).
                accessible = True
            else:
                # Block requires skill access — check the caller's RBAC grants
                # under both gates (group + skill), matching dispatch.
                accessible = await check_skill_dispatchable(user_id, b.required_skill_id, db)

            if accessible:
                visible.append(
                    AutomationBlockOut(
                        id=b.id,
                        kind=b.kind,
                        subtype=b.subtype,
                        display_name=b.display_name,
                        description=b.description,
                        parameter_schema=b.parameter_schema or {},
                        max_autonomy=b.max_autonomy,
                        blocked_write_tools=list(blocked_map.get(b.id, [])),
                        **block_read_fields(b),
                    )
                )

        return visible


async def list_personal_skill_options(
    user_id: UUID, automation_id: UUID
) -> list[AutomationPersonalSkillOption]:
    """The builder's "Your skills" group for one of the caller's OWN
    automations: their enabled personal skills
    taught on the automation's persona, each with the generic block id the
    step is saved with. Never lists another user's skill. ``NotFoundError``
    (404) for an automation that is not the caller's own."""
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        if automation.persona_id is None:
            return []
        return await personal_skill_options(db, user_id, automation.persona_id)


async def list_personal_skill_options_on_persona(
    user_id: UUID, persona_id: UUID
) -> list[AutomationPersonalSkillOption]:
    """The caller's enabled personal skills taught on *persona_id* - the options an
    own automation of that persona can run (the chat tool's list, before
    an automation exists). Only the caller's own skills; ``NotFoundError`` for a persona
    the caller cannot use."""
    async with session() as db:
        reach = (await persona_reach(db, user_id, [persona_id])).get(persona_id)
        if reach is None or not reach[1]:
            raise NotFoundError("Persona not found.")
        return await personal_skill_options(db, user_id, persona_id)


async def count_automation_runs(user_id: UUID, automation_id: UUID) -> int:
    """How many runs the caller's own instance of *automation_id* has on record (what
    deleting it destroys). ``NotFoundError`` when it is not theirs."""
    async with session() as db:
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise NotFoundError("Automation not found.")
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(AutomationRun)
                    .where(AutomationRun.instance_id == instance.id)
                )
            ).scalar_one()
        )


async def create_automation(
    user_id: UUID, body: AutomationCreate, *, personal_skill_id: UUID | None = None
) -> AutomationOut:
    """Create a new automation owned by *user_id* — one atomic transaction.

    *personal_skill_id* (the chat tool; not on the REST body): the action
    step runs that PERSONAL skill of the caller's instead of a catalogue block - the
    step is saved on the generic personal-skill block with the skill named on it, as
    the graph save does. The skill must be the caller's own, enabled and taught on
    ``body.persona_id`` (else a 400 that names nothing); ``body.action_block_id`` is
    then ignored.

    Three steps are created atomically (trigger position 0, action position
    0, delivery position 1) **plus the matching ``automation_edges`` chain
    (trigger -> action -> delivery, outcome_key NULL) in the same
    transaction** (the load-bearing half: the DAG
    executor roots runs on this graph, so an automation created without its
    edge chain would be unrunnable). Any minted webhook sidecar (inbound
    trigger and/or outbound delivery) is created in the SAME transaction
    with ``step_id`` set to the step it authenticates.

    Trigger resolution, delivery resolution,
    the webhook-secret one-time reveal, and the outbound delivery/webhook
    SSRF validation all behave exactly as documented on the REST endpoint
    (``backend/api/automations.py::create_automation``); this function is
    that endpoint's whole former body behind the service boundary.

    Raises ``ValidationError`` (400) for a bad trigger/action/delivery block
    id (including one the caller's role cannot see per ``list_user_blocks``'s
    own RBAC visibility filter — all three block
    resolvers now check this the same way that catalogue does, so a block
    id the catalogue never offered can no longer be used to create anyway),
    a missing schedule, or a missing/invalid ``delivery_target_url``.
    ``trigger_block_id``/``delivery_block_id`` are REQUIRED —
    there is no seeded-default fallback, so a missing one is a 422
    (Pydantic) before this function is even called.
    """
    async with session() as db:
        # The automation belongs to ONE persona the caller is
        # connected to and may use. A persona that does not exist, is not
        # theirs or is disabled reads the same — the refusal names nothing.
        reach = (await persona_reach(db, user_id, [body.persona_id])).get(body.persona_id)
        if reach is None or not reach[1]:
            raise ValidationError(
                f"persona_id {body.persona_id} is not a persona you can use.",
                status_code=400,
            )

        # Resolve the trigger block first — everything else branches on its
        # subtype.
        trigger_block = await get_trigger_block_by_id(db, body.trigger_block_id, user_id)

        is_webhook_trigger = trigger_block.subtype == AutomationBlockSubtype.WEBHOOK

        # Resolve remaining blocks — ValidationError(400) on a bad
        # trigger/action/delivery block id.
        if personal_skill_id is not None:
            options = await personal_skill_options(db, user_id, body.persona_id)
            if personal_skill_id not in {o.skill_id for o in options}:
                raise ValidationError(
                    f"personal_skill_id {personal_skill_id} is not one of your skills "
                    "on this persona.",
                    status_code=400,
                )
            await ensure_personal_skill_block(db)
            action_block = await db.get(AutomationBlock, PERSONAL_SKILL_BLOCK_ID)
            assert action_block is not None
        else:
            action_block = await get_action_block(db, body.action_block_id, user_id)
        action_skill_ids = {
            sid for sid in (action_block.source_skill_id, action_block.required_skill_id) if sid
        }
        if action_skill_ids and not action_skill_ids <= await own_automation_skill_offered(
            db, body.persona_id, action_skill_ids
        ):
            # The persona must offer the step's skill — same answer as any block the caller may not
            # use.
            raise ValidationError(
                f"action_block_id {body.action_block_id} is not a valid enabled action block.",
                status_code=400,
            )
        delivery_block = await get_delivery_block_by_id(db, body.delivery_block_id, user_id)

        # A non-webhook delivery block (e.g. 'chat') ignores delivery_target_url
        # entirely — validated + minted only for delivery_block.subtype == 'webhook'.
        is_webhook_delivery = delivery_block.subtype == AutomationBlockSubtype.WEBHOOK
        if is_webhook_delivery:
            if not body.delivery_target_url:
                raise ValidationError(
                    "delivery_target_url is required for a delivery/webhook automation.",
                    status_code=400,
                )
            try:
                await validate_delivery_url(body.delivery_target_url)
            except InvalidDeliveryUrlError as exc:
                raise ValidationError(str(exc), status_code=400) from exc

        if is_webhook_trigger:
            # No schedule — the automation is fired by an inbound HTTP call,
            # not the scheduler. next_run_at stays NULL (mirrors any other
            # event-driven trigger — see AutomationStep's docstring; the
            # scheduler cursor lives on the trigger step).
            trigger_params: dict = {}
            next_run_at = None
        else:
            validate_schedule(body.schedule)
            trigger_params = schedule_to_params(body.schedule)
            next_run_at = compute_next_run_at(trigger_params, trigger_block.caps or {})

        # Create the automation row. enabled/status live on the INSTANCE
        # created below (migration 0094 dropped the
        # blueprint's own now-superseded columns).
        # Names are unique per employee. The lock serialises this create
        # against every other create/rename of the employee's automations until commit.
        await lock_names(db, user_id)
        if body.suffix_if_taken:
            display_name = await next_free_name(db, user_id, body.display_name)
        else:
            await refuse_clash(db, user_id, body.display_name)
            display_name = body.display_name
        automation = Automation(
            user_id=user_id,
            persona_id=body.persona_id,
            display_name=display_name,
        )
        db.add(automation)
        await db.flush()  # populate automation.id before creating steps

        # Step 1: trigger. next_run_at is the scheduler cursor — it lives on
        # the trigger INSTANCE step created below, not the
        # blueprint step itself.
        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params=trigger_params,
        )
        db.add(trigger_step)

        # Step 2: action (ai_step or any other action block)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=action_block.id,
            role=StepRole.ACTION,
            position=0,
            params=body.action_params,
            personal_skill_id=personal_skill_id,
        )
        db.add(action_step)

        # Step 3: delivery (role=delivery — runner identifies via block.kind)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        db.add(delivery_step)

        # Flush to populate the three steps' ids (client-side uuid4 defaults
        # are only assigned at flush/INSERT time) before wiring them into edges.
        await db.flush()

        # DAG edges: a plain (outcome_key=NULL — no
        # branching at compose time) trigger -> action -> delivery chain.
        # This is the ONLY place user-facing automations are composed, so
        # writing edges here is what keeps every automation created from this
        # function onward graph-true (see migration 0079's docstring for the
        # backfill half of this same fix). The DAG executor (run_graph) roots
        # every run on these edges.
        db.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        db.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )

        # --- create the caller's own INSTANCE of this fresh blueprint, plus
        # one automation_instance_steps row per blueprint step, in the SAME
        # transaction — this is what makes the blueprint
        # actually runnable/PATCHable: enabled/status/last_run_at/last_error
        # and each step's next_run_at/delivery_conversation_id all live here,
        # not on the blueprint (migration 0094 dropped those columns).
        # Params are copied VERBATIM from each blueprint step at creation
        # time — for a private blueprint (the only kind create_automation
        # ever makes), "the owner's own values" and "the blueprint's
        # defaults" start out identical; update_automation/
        # save_automation_graph keep both copies in sync on every later
        # write (see those functions' own docstrings), which is why the
        # overlay in effective_step_params is a no-op for every automation
        # reachable through this endpoint today.
        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user_id,
            enabled=True,
            status=AutomationStatus.ACTIVE,
        )
        db.add(instance)
        await db.flush()  # populate instance.id before the instance-step rows

        db.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=trigger_step.id,
                params=trigger_step.params,
                next_run_at=next_run_at,
            )
        )
        db.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=action_step.id,
                params=action_step.params,
            )
        )
        db.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=delivery_step.id,
                params=delivery_step.params,
            )
        )

        # `create_automation`'s three-step shape has exactly one trigger, so
        # at most one credential is minted here — still routed through the
        # SAME `load_webhook_credentials`/`with_secrets` pair every other
        # mint/rotate site uses, rather
        # than a hand-built single-entry list, so this site can never
        # independently drift from the canonical (position, created_at,
        # id) order the moment a LATER `save_automation_graph` call adds a
        # second webhook-trigger step to this same private automation.
        minted_webhook_secrets_by_url: dict[str, str] = {}
        if is_webhook_trigger:
            (
                webhook_url,
                webhook_secret,
                _webhook_auth_type,
                _webhook_signature_header,
            ) = await mint_trigger_webhook(
                db, automation.id, trigger_step.id, trigger_block, instance_id=instance.id
            )
            minted_webhook_secrets_by_url[webhook_url] = webhook_secret

        delivery_webhook_secret: str | None = None
        delivery_webhook_auth_type: str | None = None
        delivery_webhook_signature_header: str | None = None
        if is_webhook_delivery:
            assert body.delivery_target_url is not None  # enforced above (400 if missing)
            (
                delivery_webhook_secret,
                delivery_webhook_auth_type,
                delivery_webhook_signature_header,
            ) = await mint_delivery_webhook(
                db,
                automation.id,
                delivery_step.id,
                delivery_block,
                body.delivery_target_url,
                instance_id=instance.id,
            )

        await db.commit()
        automation = await load_automation_with_graph(automation.id, user_id, db)
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)
        webhooks = with_secrets(
            await load_webhook_credentials(db, instance_id=instance.id),
            minted_webhook_secrets_by_url,
        )

        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            delivery_webhook_secret=delivery_webhook_secret,
            delivery_webhook_auth_type=delivery_webhook_auth_type,
            delivery_webhook_signature_header=delivery_webhook_signature_header,
            persona_info=reach,
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


async def list_automations(user_id: UUID) -> list[AutomationOut]:
    """Return the user's automations, newest first (lean shape — no graph).

    each response is built from the caller's OWN instance
    (there is exactly one per automation, by construction — every automation
    returned here is one this user created) — batched across the whole page
    (``load_own_instances``/``load_own_instance_steps_by_instance_ids``),
    never per-automation N+1. An automation somehow missing its instance
    (should not happen — see ``create_automation``) is skipped, with a
    logged warning, rather than 500ing the entire list for one broken row.
    """
    async with session() as db:
        result = await db.execute(
            select(Automation)
            .where(Automation.user_id == user_id)
            .order_by(Automation.created_at.desc())
        )
        automations = result.scalars().all()

        instance_by_blueprint = await load_own_instances(db, user_id, [a.id for a in automations])
        instance_steps = await load_own_instance_steps_by_instance_ids(
            db, [inst.id for inst in instance_by_blueprint.values()]
        )

        webhooks_by_automation = await webhook_credentials_by_automation(
            [a.id for a in automations], db
        )
        persona_info = await persona_reach(
            db, user_id, {a.persona_id for a in automations if a.persona_id is not None}
        )
        out = []
        # One batched read for the whole page, not one per automation.
        listed = [a for a in automations if a.id in instance_by_blueprint]
        for automation in listed:
            await load_steps(automation, db)
        needing = await approvals_svc.automations_needing_approval(db, user_id, listed)
        for automation in automations:
            instance = instance_by_blueprint.get(automation.id)
            if instance is None:
                logger.warning(
                    "Automation %s has no instance for its own owner %s — data integrity "
                    "error, skipped from the list.",
                    automation.id,
                    user_id,
                )
                continue
            out.append(
                automation_out(
                    automation,
                    instance=instance,
                    instance_steps=instance_steps,
                    needs_tool_approval=automation.id in needing,
                    webhooks=webhooks_by_automation.get(automation.id),
                    persona_info=(
                        persona_info.get(automation.persona_id)
                        if automation.persona_id is not None
                        else None
                    ),
                )
            )
        return out


async def get_automation(user_id: UUID, automation_id: UUID) -> AutomationOut:
    """Return one automation with its full graph.

    Raises ``NotFoundError`` when it does not exist or is owned by another
    user (indistinguishable, deliberately). ``InternalStateError`` (500) when
    the automation has no instance at all (data integrity error — should not
    happen, see ``create_automation``).
    """
    async with session() as db:
        automation = await load_automation_with_graph(automation_id, user_id, db)
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise InternalStateError("Automation has no instance — data integrity error.")
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)
        webhooks = (await webhook_credentials_by_automation([automation.id], db)).get(automation.id)
        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            persona_info=await own_persona_info(db, automation, user_id),
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


async def list_automation_runs(
    user_id: UUID, automation_id: UUID, *, limit: int
) -> list[AutomationRunOut]:
    """The caller's own run history for *automation_id*'s instance, newest
    first — ``GET /api/automations/{id}/runs``,
    backing the automation instance view's "Recent runs" table.

    Deliberately keyed by the general ``automation_id`` (not a
    blueprint-only surface) — unlike the mutating instance-scoped routes
    under ``/blueprints/{id}/instance*`` (which guard against a private
    automation via ``_require_shared_blueprint``, since a mutation there
    could orphan a private blueprint's only instance), a READ has no such
    hazard: this works identically for the caller's own private automation
    or their own instance of a shared blueprint, resolved purely via
    ``load_own_instance`` exactly like ``get_automation`` above.

    Raises ``NotFoundError`` when the automation does not exist or the
    caller has no instance of it (indistinguishable, same posture as every
    other read here).

    ``AutomationRunOut.conversation_id`` is the MOST RECENT (by
    ``automation_run_deliveries.created_at``) delivery thread each run
    produced, resolved in one batched follow-up query — never N+1 across
    the returned page. See that field's own docstring for why "most
    recent" (not "first") is the right choice for the double-delivery case (a run that
    delivered, then failed).
    """
    async with session() as db:
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise NotFoundError("Automation not found.")

        runs = list(
            (
                await db.execute(
                    select(AutomationRun)
                    .where(AutomationRun.instance_id == instance.id)
                    .order_by(AutomationRun.started_at.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        if not runs:
            return []

        # The batched "most recent delivery per run"
        # lookup (incl. the tiebreak/last-write-wins rationale)
        # now lives in ONE place — see that helper's own docstring.
        conversation_by_run = await latest_delivery_conversation_by_run(db, [r.id for r in runs])
        # What ↻ Retry / Continue each failed run offers.
        actions = await run_actions_svc.actions_for_runs(db, instance, runs)

        return [
            AutomationRunOut(
                id=r.id,
                trigger=r.trigger,
                started_at=r.started_at,
                finished_at=r.finished_at,
                status=r.status,
                error=r.error,
                token_usage=r.token_usage,
                conversation_id=conversation_by_run.get(r.id),
                cut_off_steps=r.cut_off_steps,
                can_retry=actions.get(r.id, run_actions_svc.NO_ACTIONS).can_retry,
                can_continue=actions.get(r.id, run_actions_svc.NO_ACTIONS).can_continue,
                wrote=actions.get(r.id, run_actions_svc.NO_ACTIONS).wrote,
                wrote_tools=actions.get(r.id, run_actions_svc.NO_ACTIONS).wrote_tools,
                retry_of_run_id=r.retry_of_run_id,
                continue_of_run_id=r.continue_of_run_id,
            )
            for r in runs
        ]


async def precheck_manual_run(
    user_id: UUID, automation_id: UUID, trigger_step_id: UUID | None
) -> None:
    """The SYNCHRONOUS pre-flight for a manual "Run now".

    The actual run executes in a detached background task (202 is on the
    wire by the time it runs), so every validation that must surface as a
    response happens HERE, before the run is ever started:

      - ownership — ``NotFoundError`` (404) for another user's automation;
      - an explicit ``trigger_step_id`` must belong to this automation AND
        be a trigger step — else ``ValidationError`` (422);
      - omitted ``trigger_step_id`` on a MULTI-trigger automation is a
        deliberate ``ValidationError`` (400) — ambiguous, no disambiguation
        supplied — rather than a silent pick of one.

    Deliberately does NOT gate on ``enabled``/``status`` — explicit user
    intent beats stored state (a disabled/error automation can still be run
    manually; that's how you test a fix) — and does NOT touch ``next_run_at``.
    Starting the run itself (advisory lock, background task) stays with the
    engine's ``start_manual_run``, invoked by the transport layer.
    """
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        # An own automation whose persona the owner cannot reach
        # (or with a broken personal-skill step) is refused before anything
        # starts — 409 naming the persona only.
        await _refuse_if_dormant(db, automation, user_id)

        if trigger_step_id is not None:
            # Explicit disambiguation — validate it belongs to this automation
            # and is a trigger step, then skip the ambiguity check entirely
            # (the caller has already resolved it).
            step_role_result = await db.execute(
                select(AutomationStep.role).where(
                    AutomationStep.id == trigger_step_id,
                    AutomationStep.automation_id == automation.id,
                )
            )
            step_role = step_role_result.scalar_one_or_none()
            if step_role is None or step_role != StepRole.TRIGGER:
                raise ValidationError(
                    f"trigger_step_id {trigger_step_id} is not a trigger step of this automation.",
                    status_code=422,
                )
        else:
            trigger_count_result = await db.execute(
                select(func.count())
                .select_from(AutomationStep)
                .where(
                    AutomationStep.automation_id == automation.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
            if trigger_count_result.scalar_one() > 1:
                raise ValidationError(
                    "This automation has multiple triggers; running it manually requires "
                    "specifying which one fired via trigger_step_id.",
                    status_code=400,
                )


async def resume_automation(user_id: UUID, automation_id: UUID) -> AutomationOut:
    """Explicitly resume an automation stuck in ``status='error'``.

    Sets ``status=active``, recomputes EVERY trigger step's ``next_run_at``
    from its own EFFECTIVE params/caps (symmetric with
    the disable-path's clear-all and the PATCH enable-path's recompute-all; a
    webhook trigger's params carry no schedule key, so
    ``compute_next_run_at`` naturally returns None for it), and clears
    ``last_error`` — one transaction.

    writes the caller's OWN instance — the ONLY
    place this state lives (migration 0094 dropped the blueprint's own
    now-superseded columns). The cursor recompute uses
    ``effective_trigger_params`` (``effective_step_params``'s schedule-
    healing sibling) — the blueprint step's params overlaid by
    the matching instance-step's own, with a legacy single-key schedule
    overlay healed to the instance's full two-key shape — a no-op today
    (both are always written in sync by every mutation), real once a
    shared blueprint lets an owner's instance diverge.

    Raises ``NotFoundError`` (404) for another user's automation,
    ``ConflictError`` (409) when status is not 'error' ('active' is already
    running, 'paused_reconsent' needs re-consent, 'disabled' needs an
    explicit re-enable), and ``InternalStateError`` (500) when the
    automation has no trigger step, or no instance, at all.
    """
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        await load_steps(automation, db)
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise InternalStateError("Automation has no instance — data integrity error.")
        instance_steps = await load_own_instance_steps(db, instance.id)

        if instance.status != AutomationStatus.ERROR:
            raise ConflictError(
                f"Automation is not in an error state (status={instance.status!r}) "
                "— nothing to resume."
            )
        await _refuse_if_dormant(db, automation, user_id)

        trigger_steps = [s for s in (automation.steps or []) if s.role == StepRole.TRIGGER]
        if not trigger_steps:
            raise InternalStateError("Automation has no trigger step — data integrity error.")

        instance.status = AutomationStatus.ACTIVE
        # The scheduler cursor lives ONLY on the trigger INSTANCE step
        # — the blueprint step's own column no longer exists.
        for trigger_step in trigger_steps:
            await db.refresh(trigger_step, attribute_names=["block"])
            caps = trigger_step.block.caps if trigger_step.block else {}
            inst_step = instance_steps.get(trigger_step.id)
            if inst_step is None:
                continue
            next_run = compute_next_run_at(
                effective_trigger_params(trigger_step.params, inst_step.params),
                caps or {},
            )
            inst_step.next_run_at = next_run
        instance.last_error = None
        instance.updated_at = datetime.now(UTC)
        await db.commit()
        automation = await load_automation_with_graph(automation.id, user_id, db)
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)
        # Every response that returns a full
        # AutomationOut must include `webhooks` — the frontend now treats
        # the list as authoritative (`AutomationInstanceScreen` stores
        # this response straight into its own long-lived state), and an
        # empty list here reads as "the webhook trigger was deleted."
        webhooks = (await webhook_credentials_by_automation([automation.id], db)).get(automation.id)

        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            persona_info=await own_persona_info(db, automation, user_id),
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


async def update_automation(
    user_id: UUID, automation_id: UUID, body: AutomationUpdate
) -> AutomationOut:
    """Partially update an automation owned by *user_id* — one transaction.

    - ``enabled=True``  on a paused/disabled automation → sets status=active
                         and recomputes every trigger step's next_run_at.
    - ``enabled=False`` → sets status=disabled, clears every trigger step's
                         next_run_at (the scheduler cursor).
    - ``schedule``      → updates the trigger step's params and recomputes
                         its next_run_at (poll-floor enforced).
    - ``action_params`` → updates the first action step's params.
    - ``display_name``  → renames.

    writes the caller's OWN instance — the ONLY
    place this state lives (migration 0094 dropped the blueprint's own
    now-superseded columns) — for every one of the above.
    ``action_params``/schedule params are also written onto the matching
    ``automation_instance_steps`` row (``sync_instance_step_params``) AND
    onto the blueprint step's own ``params`` (still a real column — the
    blueprint's default; see that helper's docstring); the re-enable
    branch's cursor recompute uses ``effective_trigger_params`` (a no-op
    today — see ``resume_automation``'s own docstring for why).

    Raises ``NotFoundError`` (404) for another user's automation,
    ``ValidationError`` (400) for an empty schedule, and
    ``InternalStateError`` (500) when a schedule update finds no trigger
    step, or the automation has no instance at all.
    """
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        await load_steps(automation, db)
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise InternalStateError("Automation has no instance — data integrity error.")
        instance_steps = await load_own_instance_steps(db, instance.id)

        renamed_from: str | None = None
        followed: list = []
        cleared_approvals: dict[UUID, list[tuple[UUID, str]]] = {}
        if body.display_name is not None and body.display_name != automation.display_name:
            # Unique per employee (the lock serialises the check with every
            # other create/rename of theirs), and the conversations the automation made
            # follow the new name in this same transaction.
            await lock_names(db, user_id)
            await refuse_clash(db, user_id, body.display_name, own_blueprint_id=automation.id)
            renamed_from = effective_name(automation, instance)
            automation.display_name = body.display_name
            followed = await follow_rename(
                db,
                instance_ids=[instance.id],
                old_name=renamed_from,
                new_name=body.display_name,
            )

        # --- schedule update -------------------------------------------------
        schedule_changed = body.schedule is not None
        if schedule_changed:
            validate_schedule(body.schedule)  # type: ignore[arg-type]

            # Update the trigger step's params.
            trigger_step = next(
                (s for s in (automation.steps or []) if s.role == StepRole.TRIGGER), None
            )
            if trigger_step is None:
                raise InternalStateError("Automation has no trigger step — data integrity error.")

            new_trigger_params = schedule_to_params(body.schedule)  # type: ignore[arg-type]
            trigger_step.params = new_trigger_params
            trigger_step.updated_at = datetime.now(UTC)
            trigger_inst_step = instance_steps.get(trigger_step.id)
            sync_instance_step_params(trigger_inst_step, new_trigger_params)

            # Recompute next_run_at — the scheduler cursor lives ONLY on the
            # trigger INSTANCE step — the blueprint step's
            # own column no longer exists.
            await db.refresh(trigger_step, attribute_names=["block"])
            caps = trigger_step.block.caps if trigger_step.block else {}
            next_run = compute_next_run_at(new_trigger_params, caps or {})
            if trigger_inst_step is not None:
                trigger_inst_step.next_run_at = next_run

        # --- action_params update --------------------------------------------
        if body.action_params is not None:
            # The first action step (position=0) is the user-chosen action
            # block. The delivery step is role=delivery (migration 0069), so
            # this role==ACTION filter naturally excludes it.
            action_step = next(
                (
                    s
                    for s in (automation.steps or [])
                    if s.role == StepRole.ACTION and s.position == 0
                ),
                None,
            )
            if action_step is not None:
                if action_step.params != body.action_params:
                    # An edited step loses its approvals.
                    action_instance_step = instance_steps.get(action_step.id)
                    if action_instance_step is not None:
                        cleared_approvals = await approvals_svc.clear_step_approvals(
                            db, {action_step.id: action_instance_step.id}
                        )
                action_step.params = body.action_params
                action_step.updated_at = datetime.now(UTC)
                sync_instance_step_params(instance_steps.get(action_step.id), body.action_params)

        # --- enabled / status update -----------------------------------------
        if body.enabled is not None:
            if body.enabled and not instance.enabled:
                # Re-enabling a paused or disabled automation — refused while
                # the persona is unreachable or a step is broken.
                await _refuse_if_dormant(db, automation, user_id)
                instance.enabled = True
                instance.status = AutomationStatus.ACTIVE

                # Recompute next_run_at from the existing (effective) trigger
                # params (if not already updated by a schedule change in this
                # same request). Recompute EVERY trigger step's own cursor
                # from its own params/caps —
                # symmetric with the disable-path's clear-all below and
                # resume_automation's recompute-all. A webhook trigger's
                # params carry no schedule key, so compute_next_run_at
                # naturally returns None for it.
                if not schedule_changed:
                    trigger_steps = [
                        s for s in (automation.steps or []) if s.role == StepRole.TRIGGER
                    ]
                    for trigger_step in trigger_steps:
                        await db.refresh(trigger_step, attribute_names=["block"])
                        caps = trigger_step.block.caps if trigger_step.block else {}
                        inst_step = instance_steps.get(trigger_step.id)
                        if inst_step is None:
                            continue
                        next_run = compute_next_run_at(
                            effective_trigger_params(trigger_step.params, inst_step.params),
                            caps or {},
                        )
                        inst_step.next_run_at = next_run

            elif not body.enabled and instance.enabled:
                # Disabling. Clear the scheduler cursor on every trigger
                # instance step (mirrors the runner's
                # OAuthConsentRequired handling; the only
                # copy of this cursor left).
                instance.enabled = False
                instance.status = AutomationStatus.DISABLED
                for ts in automation.steps or []:
                    if ts.role == StepRole.TRIGGER:
                        inst_step = instance_steps.get(ts.id)
                        if inst_step is not None:
                            inst_step.next_run_at = None

        instance.updated_at = datetime.now(UTC)
        if body.enabled is not None or body.schedule is not None or body.action_params is not None:
            # ``automations.updated_at`` is the graph save's version token: a pure rename
            # leaves it, so a composer open on the old name can still save.
            automation.updated_at = datetime.now(UTC)
        await db.commit()
        approvals_svc.audit_cleared(
            user_id, automation.id, cleared_approvals, reason="step_changed"
        )
        if renamed_from is not None:
            write_renamed_trace(
                kind="own",
                user_id=user_id,
                automation_id=automation.id,
                instance_id=instance.id,
                old_name=renamed_from,
                new_name=automation.display_name,
                conversations_renamed=len(followed),
            )
            announce_renamed_conversations(followed)
        automation = await load_automation_with_graph(automation.id, user_id, db)
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)
        # See resume_automation's own comment above —
        # PATCH must not silently wipe the webhook credentials list either.
        webhooks = (await webhook_credentials_by_automation([automation.id], db)).get(automation.id)

        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            persona_info=await own_persona_info(db, automation, user_id),
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


async def ensure_name_free(user_id: UUID, automation_id: UUID, name: str) -> None:
    """Raise ``ConflictError`` when *name* is already another of *user_id*'s automations'
    — a read-only look for callers that want to refuse before they change
    anything else. ``update_automation`` still checks again under the employee's lock."""
    async with session() as db:
        await refuse_clash(db, user_id, name.strip(), own_blueprint_id=automation_id)


async def delete_automation(user_id: UUID, automation_id: UUID) -> None:
    """Delete an automation and all its steps/edges/paths/sidecars (CASCADE).

    Raises ``NotFoundError`` when the automation does not exist or is not
    owned by *user_id*. Steps are deleted via the ORM cascade
    (``all, delete-orphan`` + ``passive_deletes`` — see the model layer;
    webhook sidecars follow via the DB's own ON DELETE CASCADE).

    Migration 0090 made every automation ALSO a blueprint,
    backfilling exactly one ``automation_instances`` row per pre-existing
    automation with ``blueprint_id`` **ON DELETE RESTRICT** (a blueprint
    with live instances cannot be deleted out from under them). A plain
    ``db.delete(automation)`` therefore now raises an ``IntegrityError`` for
    every backfilled — i.e. every real — automation, a regression that no test saw because a
    test-created automation gets no instance row (nothing writes them yet
    ). Fixed here by deleting the CALLER's own instance row first
    (``blueprint_id = automation_id AND user_id = user_id``) — restoring
    today's delete behaviour exactly for the private-blueprint shape this
    endpoint has ever been able to reach (one owner, one instance). No
    write path today lets a SECOND user's instance reference this
    blueprint (``load_automation_owned_by`` above only ever resolves a
    blueprint the caller OWNS — i.e. always a private blueprint, never the
    ``user_id IS NULL`` shared kind the ``enable_blueprint`` can attach a
    second user to), so the RESTRICT should never fire in practice; the
    resulting ``IntegrityError``, if it ever somehow did, is translated to
    ``ConflictError`` (409) rather than escaping as an unhandled 500 — this
    is only a safety net, not this endpoint's real "N users share this
    blueprint" guard (that guard is ``disable_blueprint``, which deletes
    only the caller's own instance and never touches the shared blueprint
    row at all — see ``backend/services/automation_blueprints.py``).

    The instance-delete + automation-delete run inside a SAVEPOINT
    (``db.begin_nested()``) so a caught ``IntegrityError`` rolls back only
    THIS operation, not the caller's whole transaction — load-bearing under
    the integration suite's shared-connection transactional test fixture
    (``db.rollback()`` there would discard everything the test committed
    earlier in the same session, not just this failed delete), and no
    different from a plain ``db.commit()``/``rollback()`` pair in
    production, where each service call already owns its own top-level
    session.
    """
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        try:
            async with db.begin_nested():
                await db.execute(
                    delete(AutomationInstance).where(
                        AutomationInstance.blueprint_id == automation.id,
                        AutomationInstance.user_id == user_id,
                    )
                )
                await db.delete(automation)
                await db.flush()
        except IntegrityError as e:
            raise ConflictError(
                "Cannot delete this automation: it is still enabled by another user."
            ) from e
        await db.commit()


async def is_automation_active(automation_id: UUID, instance_id: UUID | None = None) -> bool:
    """Run-gate read for the inbound webhook endpoint: True iff
    the INSTANCE exists, is ``enabled``, has ``status='active'`` AND its owner is an active
    user (migration 0094 dropped the
    blueprint's own now-superseded
    columns, so there is no automation-level flag left to read).

    ``instance_id`` — when given, resolves that
    EXACT instance directly; this is
    ``AutomationTriggerWebhook.instance_id``, wired by the caller
    (``backend/api/automation_webhooks.py``) as of this change.  ``None``
    (a legacy sidecar row that predates the column being stamped) falls
    back to resolving *automation_id*'s sole instance — correct under
    today's one-instance-per-private-blueprint invariant, the same fallback
    shape ``backend.services._automations_engine.load_instance_for_blueprint``
    uses elsewhere in the engine.

    ``instance.blueprint_id == automation_id`` is asserted whenever *instance_id* is given: a
    mismatch would mean the
    credential's stamped ``instance_id`` and its own ``automation_id``
    column disagree about which blueprint owns it — a data-integrity
    surprise, not something this run-gate should silently paper over by
    trusting *instance_id* alone. Treated the same as "not found" (returns
    False, logged at ERROR) rather than raising — an anonymous,
    secret-bearing webhook caller must still get the uniform 401, never an
    unhandled 500.

    Unlike a manual "Run now" click (explicit logged-in human intent
    overrides stored state), an external secret-bearing-but-anonymous caller
    does NOT get that override — see runner.py's "Webhook runs" docstring
    section. The transport layer keeps its no-enumeration-leak contract by
    mapping False onto the same 401 body as a bad credential.
    """
    async with session() as db:
        if instance_id is not None:
            instance = await db.get(AutomationInstance, instance_id)
            if instance is not None and instance.blueprint_id != automation_id:
                logger.error(
                    "is_automation_active: instance %s belongs to blueprint %s, not %s — "
                    "treating as inactive (webhook credential/automation mismatch).",
                    instance_id,
                    instance.blueprint_id,
                    automation_id,
                )
                return False
        else:
            result = await db.execute(
                select(AutomationInstance)
                .where(AutomationInstance.blueprint_id == automation_id)
                .limit(1)
            )
            instance = result.scalars().first()
        if instance is None or not instance.enabled or instance.status != AutomationStatus.ACTIVE:
            return False
        # An automation runs only while its owner is active; a missing or
        # deactivated owner reads as inactive (the endpoint answers the same
        # uniform 401 as for a bad credential).
        owner = await db.get(User, instance.user_id)
        return owner is not None and owner.active
