"""Internal helpers shared by the user-facing automations services.

Private to the service layer: ``backend/services/automations.py`` (definition
CRUD + run-state), ``backend/services/automation_graph.py`` (the whole-graph
save/validate), and ``backend/services/automation_webhooks.py`` (webhook
sidecar management) all import from here, which is what keeps the three
public modules cycle-free — none of them imports another.

Unlike public service functions, every helper here takes the calling
service's ``db`` session: these are building blocks that must run INSIDE a
caller's transaction (e.g. ``mint_trigger_webhook`` participates in
``create_automation``'s and ``save_automation_graph``'s single atomic
write), never functions a transport adapter calls directly.

All of this moved verbatim (HTTPException → domain errors aside) from
``backend/api/automations.py`` — see each helper's docstring for the
original design rationale, which is unchanged by the move.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.automations.graph_runner import (
    CONDITION_OPERATORS,
    effective_step_params,
    effective_trigger_params,
    normalize_trigger_schedule_override,
    try_coerce_positive_int,
)
from backend.automations.scheduler import _compute_next_run_at
from backend.automations.webhooks import hash_secret, mint_webhook
from backend.constants import WEBHOOK_SECRET_BYTES
from backend.db.constants import (
    AiStepSource,
    AutomationBlockKind,
    ConversationMode,
    StepRole,
    WebhookAuthType,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRunDelivery,
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.rbac.enforce import check_skill_dispatchable
from backend.schemas.automations import (
    AutomationEdgeOut,
    AutomationOut,
    AutomationPathOut,
    AutomationSchedule,
    AutomationStepOut,
    BlockedWriteTool,
    WebhookCredentialOut,
)
from backend.services._automations_persona_steps import (
    is_ai_step,
    personal_step_write_preview,
    write_preview_by_block,
)
from backend.services._own_automation_steps import approved_tools_by_step
from backend.services._persona_scope import (
    blueprint_run_persona,
    first_offering_personas,
    first_usable_persona,
    persona_reach,
)
from backend.services._tenant_config_urls import get_public_url
from backend.services.automation_names import effective_name
from backend.services.automation_writes import automations_allow_writes
from backend.services.credential_crypto import credential_key
from backend.services.errors import NotFoundError, ValidationError

__all__ = [
    "approval_preview",
    "automation_out",
    "blocked_write_tools_by_block",
    "blocked_write_tools_by_listed_block",
    "block_read_fields",
    "compute_next_run_at",
    "get_action_block",
    "get_delivery_block_by_id",
    "get_trigger_block_by_id",
    "integrity_error_constraint_name",
    "load_automation_owned_by",
    "load_automation_with_graph",
    "load_own_instance",
    "load_own_instance_steps",
    "load_own_instance_steps_by_instance_ids",
    "load_own_instances",
    "load_steps",
    "load_webhook_credentials",
    "mint_delivery_webhook",
    "mint_trigger_webhook",
    "replace_webhook_secret",
    "schedule_to_params",
    "sync_instance_step_params",
    "validate_schedule",
    "webhook_credentials_by_automation",
    "with_secrets",
]

# Re-exported so the sibling service modules share ONE import site for the
# scheduler's cursor computation (the poll-floor enforcement lives inside it).
compute_next_run_at = _compute_next_run_at


async def get_trigger_block_by_id(
    db: AsyncSession, trigger_block_id: UUID, user_id: UUID
) -> AutomationBlock:
    """Return an enabled trigger block by id THE CALLER MAY USE, or raise
    ``ValidationError`` (HTTP 400 — runtime slice).

    ``trigger_block_id`` is REQUIRED on ``AutomationCreate`` —
    there is no seeded-default fallback any more. The removed
    ``get_seeded_trigger_block`` resolved "the" seeded scheduled trigger
    block via a bare ``scalar_one_or_none()``, which had the identical
    ``MultipleResultsFound`` (HTTP 500) failure mode
    ``get_seeded_delivery_block`` had the moment a second enabled
    ``trigger/scheduled`` block existed; this function has no such failure
    mode because the caller always names the block it means.

    **RBAC visibility:** a block with a non-NULL
    ``required_skill_id`` is only a valid choice when ``user_id`` passes
    ``check_skill_dispatchable`` for that skill — the identical rule
    ``list_user_blocks`` (the catalogue this id is supposed to come from)
    already applies to decide what's OFFERED. Before this fix, create
    checked only ``enabled``/``kind``, so a caller could successfully
    create with a block id the catalogue never showed them (it
    answered 201) — the docstring's/schema's "the caller may use" was
    aspirational, not enforced. Same 400 (and the same message) as an
    unknown/disabled/wrong-kind id — never distinguished, so this never
    leaks which reason applied.
    """
    block = await db.get(AutomationBlock, trigger_block_id)
    if block is None or not block.enabled or block.kind != AutomationBlockKind.TRIGGER:
        raise ValidationError(
            f"trigger_block_id {trigger_block_id} is not a valid enabled trigger block.",
            status_code=400,
        )
    if block.required_skill_id is not None and not await check_skill_dispatchable(
        user_id, block.required_skill_id, db
    ):
        raise ValidationError(
            f"trigger_block_id {trigger_block_id} is not a valid enabled trigger block.",
            status_code=400,
        )
    return block


def integrity_error_constraint_name(exc: IntegrityError) -> str | None:
    """Resolve the violated DB constraint's name from a SQLAlchemy
    ``IntegrityError``, across the driver-wrapping layers a caller might be
    running under.

    ``exc.orig`` is SQLAlchemy's own DBAPI exception wrapper, not the raw
    driver exception — under **asyncpg** that wrapper
    (``AsyncAdapt_asyncpg_dbapi.IntegrityError``) carries NO
    ``constraint_name`` attribute at all; the real ``asyncpg.exceptions.
    UniqueViolationError`` (which DOES have one) is chained one level
    down, as ``exc.orig.__cause__``. Measured directly against this
    codebase's pinned asyncpg version (via a ``type()``/``dir()`` probe). A caller that reads
    ``getattr(exc.orig, "constraint_name", None)`` alone (the pre-fix
    shape here) therefore ALWAYS gets ``None`` under asyncpg — silently
    turning a would-be constraint-name dispatch into dead code.

    Checks ``exc.orig`` FIRST (covers a driver — e.g. psycopg2 — that puts
    the name directly on ``.orig``, so this helper isn't asyncpg-specific)
    and falls back to ``exc.orig.__cause__`` (asyncpg's actual shape).
    Returns ``None`` if neither carries one — an ``IntegrityError`` this
    codebase has no name to classify further, which every caller must
    treat as "re-raise", never as a guess."""
    orig = exc.orig
    name = getattr(orig, "constraint_name", None)
    if name is not None:
        return name
    return getattr(getattr(orig, "__cause__", None), "constraint_name", None)


async def get_delivery_block_by_id(
    db: AsyncSession, delivery_block_id: UUID, user_id: UUID
) -> AutomationBlock:
    """Return an enabled delivery block by id THE CALLER MAY USE, or raise
    ``ValidationError`` (HTTP 400).

    ``delivery_block_id`` is REQUIRED on ``AutomationCreate`` —
    there is no seeded-default fallback any more. The removed
    ``get_seeded_delivery_block`` resolved "the" seeded chat delivery block
    via a bare ``scalar_one_or_none()``, which raised ``MultipleResultsFound``
    (HTTP 500) the moment a second enabled ``delivery/chat`` block existed;
    this function has no such failure mode because the caller always names
    the block it means, and an ambiguous catalogue is no longer a way to
    pick one implicitly.

    **RBAC visibility:** see ``get_trigger_block_by_id``'s
    docstring — the identical fix, same rule (``check_skill_dispatchable``
    on a non-NULL ``required_skill_id``, mirroring ``list_user_blocks``),
    same reasoning, applied here for the delivery block id.
    """
    block = await db.get(AutomationBlock, delivery_block_id)
    if block is None or not block.enabled or block.kind != AutomationBlockKind.DELIVERY:
        raise ValidationError(
            f"delivery_block_id {delivery_block_id} is not a valid enabled delivery block.",
            status_code=400,
        )
    if block.required_skill_id is not None and not await check_skill_dispatchable(
        user_id, block.required_skill_id, db
    ):
        raise ValidationError(
            f"delivery_block_id {delivery_block_id} is not a valid enabled delivery block.",
            status_code=400,
        )
    return block


async def get_action_block(db: AsyncSession, block_id: UUID, user_id: UUID) -> AutomationBlock:
    """Return an enabled action block by id THE CALLER MAY USE, or raise
    ``ValidationError`` (HTTP 400).

    **RBAC visibility:** see ``get_trigger_block_by_id``'s
    docstring — the identical fix, same rule (``check_skill_dispatchable``
    on a non-NULL ``required_skill_id``, mirroring ``list_user_blocks``),
    same reasoning, applied here for the action block id.
    """
    block = await db.get(AutomationBlock, block_id)
    if (
        block is None
        or not block.enabled
        or block.kind != AutomationBlockKind.ACTION
        # The generic personal-skill system block is only ever reached
        # through the graph save's personal_skill_id.
        or block.source == AiStepSource.PERSONAL_SKILL
    ):
        raise ValidationError(
            f"action_block_id {block_id} is not a valid enabled action block.",
            status_code=400,
        )
    if block.required_skill_id is not None and not await check_skill_dispatchable(
        user_id, block.required_skill_id, db
    ):
        raise ValidationError(
            f"action_block_id {block_id} is not a valid enabled action block.",
            status_code=400,
        )
    return block


def validate_schedule(schedule: AutomationSchedule) -> None:
    """Raise ``ValidationError`` (HTTP 400) when neither schedule key is provided."""
    if schedule.cron is None and schedule.interval_seconds is None:
        raise ValidationError(
            "schedule must include either cron or interval_seconds.",
            status_code=400,
        )


def schedule_to_params(schedule: AutomationSchedule) -> dict:
    """Convert a schedule object to the trigger step params dict.

    The scheduler reads these exact keys (scheduler._compute_next_run_at):
      ``interval_seconds`` — int, takes precedence over cron.
      ``cron``             — 5-field cron expression.
      ``timezone``         — IANA zone the cron is read in (default UTC).
      ``jitter_seconds``   — cron only: the spread of each run.

    Routed through ``normalize_trigger_schedule_override``
    before returning — the SAME write-side mutual-exclusivity rule every
    OTHER TRIGGER-schedule write site in this codebase already uses
    (``enable_blueprint``'s merge, ``update_instance``'s ``params``/
    ``schedule`` branches). Both callers (``create_automation``,
    ``update_automation``'s schedule branch) only ever reach this after
    ``validate_schedule`` has confirmed at least one key is set, so this
    always takes the "explicitly null the other key" branch — never the
    "no override at all" one. Before this fix, the un-normalized single-key
    dict this function returned was written VERBATIM onto both the
    blueprint step's own ``params`` AND, via ``sync_instance_step_params``,
    the instance-step overlay — the one write path `effective_trigger_
    params`'s docstring warns about: every write site must route an
    override through ``normalize_trigger_schedule_override`` before
    storing it, "rather than hand-rolling the rule at each site." Fixing
    the write here makes ``effective_trigger_params``'s read-side heal a
    pure legacy-row heal again, as its own docstring already claims:
    the CURRENT write path no longer manufactures the un-normalized shape
    it exists to heal. The rendered output is unchanged (`automation_out`'s
    heal is idempotent on an already-two-key row) — this closes the
    structural gap, it does not change any response shape a caller was
    already relying on.
    """
    params: dict = {}
    if schedule.interval_seconds is not None:
        params["interval_seconds"] = schedule.interval_seconds
    if schedule.cron is not None:
        params["cron"] = schedule.cron
        if schedule.timezone is not None:
            params["timezone"] = schedule.timezone
        if schedule.jitter_seconds is not None:
            params["jitter_seconds"] = schedule.jitter_seconds
    return normalize_trigger_schedule_override(params)


def automation_out(
    automation: Automation,
    *,
    instance: AutomationInstance,
    instance_steps: dict[UUID, AutomationInstanceStep] | None = None,
    include_graph: bool = False,
    blocked_write_tools_by_block: dict[UUID, list[BlockedWriteTool]] | None = None,
    webhooks: list[WebhookCredentialOut] | None = None,
    delivery_webhook_secret: str | None = None,
    delivery_webhook_auth_type: str | None = None,
    delivery_webhook_signature_header: str | None = None,
    persona_info: tuple[str, bool] | None = None,
    needs_tool_approval: bool = False,
) -> AutomationOut:
    """Build an ``AutomationOut`` from an ORM ``Automation`` (with loaded
    steps) MERGED with the caller's own ``instance``/``instance_steps``
    — the instance is the ONLY source for
    ``enabled``/``status``/``last_run_at``/``last_error`` and each step's
    ``next_run_at``/``delivery_conversation_id`` since migration 0094
    dropped the blueprint's own now-superseded columns. ``instance`` MUST
    belong to *automation* (``instance.blueprint_id == automation.id``) —
    every caller resolves it via ``load_own_instance``/
    ``load_own_instances`` below, which enforce that by construction.

    ``webhooks`` (replaces the four singular
    ``webhook_url``/``webhook_secret``/``webhook_auth_type``/
    ``webhook_signature_header`` KEYWORD ARGUMENTS this function used to
    take, one call per trigger/webhook step instead of one call overall)
    is a list of already-built ``WebhookCredentialOut`` entries, one per
    ``automation_trigger_webhooks`` row the caller wants surfaced on this
    response — ``create_automation``/``enable_blueprint`` pass one entry
    per NEWLY MINTED row (``.secret`` populated on each), a rotate passes
    every row this automation/instance owns with ``.secret`` populated
    ONLY on the one it just rotated, and ``list_automations``/
    ``get_automation``/``update_automation``/``resume_automation`` and
    their instance-scoped twins (``update_instance``/``resume_instance``)
    all pass every existing row with ``.secret`` always None
    (``webhook_credentials_by_automation``/``load_webhook_credentials``
    below build that list). The last four of
    those used to leave this at its default ``None`` instead — a
    genuine correctness bug, not a deliberate scope gap: Pause/Resume/a
    params save collapsed the frontend's webhook credentials display to
    empty, reading as "the webhook trigger was deleted," the moment the
    first UI consumer of the list existed. Every writer that returns a
    full ``AutomationOut`` now populates it.

    **Webhook UI:** the compat singular
    ``AutomationOut.webhook_url``/``webhook_secret``/``webhook_auth_type``/
    ``webhook_signature_header`` fields this function used to ALSO derive
    from ``webhooks[0]`` (kept only until the UI moved onto the list) are
    retired now that nothing reads them — this function returns only the
    ``webhooks`` list.

    ``delivery_webhook_secret``/``delivery_webhook_auth_type``/
    ``delivery_webhook_signature_header`` are passed
    ONLY by ``create_automation`` (mint) — unlike the inbound webhook_*
    fields above, there is no rotation endpoint yet and no "non-secret
    display fields" read path, so ALL THREE stay None (NULL on the wire)
    for every other caller of this helper (get/list), not just the secret.

    ``persona_info`` — ``(persona name, reachable)`` of an own
    automation's persona, from ``persona_info_by_automation``/
    ``own_persona_info``; ``None`` for an admin-blueprint instance (no
    persona of its own, always reachable).

    ``include_graph`` (Graph READ API) — when True,
    reads ``automation.edges``/``automation.paths`` (the caller MUST have
    eagerly loaded both, e.g. via ``load_automation_with_graph`` below —
    accessing an un-loaded async relationship raises ``MissingGreenlet``)
    and populates ``AutomationOut.edges``/``.paths``. Passed by every
    caller that returns a full ``AutomationOut`` for ONE automation
    (create/get/resume/update/rotate). ``list_automations`` leaves this
    False (default) — the list response stays lean, ``edges``/``paths``
    are ``[]`` (the schema's own defaults), matching the design's "the list
    endpoint does not populate them."

    ``blocked_write_tools_by_block`` (Graph READ API) —
    ``{block_id: [BlockedWriteTool]}``, as computed by
    ``blocked_write_tools_by_block`` below (named tools). Only consulted when ``include_graph`` is
    True; ``None``/missing
    keys default each step's ``blocked_write_tools`` to ``[]``
    (``AutomationStepOut``'s own default).
    """
    blocked_map = blocked_write_tools_by_block or {}
    inst_steps = instance_steps or {}
    steps_out = [
        AutomationStepOut(
            id=s.id,
            block_id=s.block_id,
            personal_skill_id=s.personal_skill_id,
            personal_skill_deleted=bool(s.personal_skill_deleted),
            role=s.role,
            position=s.position,
            # A TRIGGER step's schedule renders through the HEALING
            # ``effective_trigger_params`` — the same
            # legacy-single-key-overlay heal every cursor recompute site
            # applies on read — rather than the generic, domain-unaware
            # ``effective_step_params`` every other step role uses.
            params=(
                effective_trigger_params(
                    s.params, inst_steps[s.id].params if s.id in inst_steps else None
                )
                if s.role == StepRole.TRIGGER
                else effective_step_params(
                    s.params, inst_steps[s.id].params if s.id in inst_steps else None
                )
            ),
            output_key=s.output_key,
            container_step_id=s.container_step_id,
            next_run_at=(inst_steps[s.id].next_run_at if s.id in inst_steps else None),
            delivery_conversation_id=(
                inst_steps[s.id].delivery_conversation_id if s.id in inst_steps else None
            ),
            blocked_write_tools=(
                list(blocked_map.get(s.id, blocked_map.get(s.block_id, [])))
                if include_graph
                else []
            ),
        )
        for s in (automation.steps or [])
    ]
    edges_out: list[AutomationEdgeOut] = []
    paths_out: list[AutomationPathOut] = []
    if include_graph:
        edges_out = [
            AutomationEdgeOut(
                id=e.id,
                from_step_id=e.from_step_id,
                to_step_id=e.to_step_id,
                outcome_key=e.outcome_key,
            )
            for e in (automation.edges or [])
        ]
        paths_out = [
            AutomationPathOut(
                id=p.id,
                condition_step_id=p.condition_step_id,
                outcome_key=p.outcome_key,
                name=p.name,
                color=p.color,
                when=p.when,
            )
            for p in (automation.paths or [])
        ]
    return AutomationOut(
        id=automation.id,
        instance_id=instance.id,
        blueprint_id=automation.id,
        # The effective name — the instance's own, else the blueprint's.
        display_name=effective_name(automation, instance),
        display_name_overridden=instance.display_name is not None,
        persona_id=automation.persona_id,
        persona_name=persona_info[0] if persona_info is not None else None,
        persona_reachable=persona_info[1] if persona_info is not None else True,
        needs_tool_approval=needs_tool_approval,
        broken_steps=any(s.personal_skill_deleted for s in (automation.steps or [])),
        enabled=instance.enabled,
        status=instance.status,
        run_log_conversation_id=instance.conversation_id,
        last_run_at=instance.last_run_at,
        last_error=instance.last_error,
        created_at=automation.created_at,
        updated_at=automation.updated_at,
        steps=steps_out,
        webhooks=webhooks or [],
        delivery_webhook_secret=delivery_webhook_secret,
        delivery_webhook_auth_type=delivery_webhook_auth_type,
        delivery_webhook_signature_header=delivery_webhook_signature_header,
        edges=edges_out,
        paths=paths_out,
    )


def _webhook_credential_select(
    *,
    automation_ids: list[UUID] | None = None,
    instance_id: UUID | None = None,
    step_ids: list[UUID] | None = None,
):
    """The ONE query (JOIN + ``ORDER BY``) every webhook-credential read
    site shares. Before this, three
    independent call sites each hand-rolled their own "order the rows,
    build ``WebhookCredentialOut``" logic — ``webhook_credentials_by_
    automation`` (below), the instance rotate
    (``automation_blueprints.py::rotate_instance_webhook_secret``), and
    the private rotate (``automation_webhooks.py::rotate_webhook_secret``)
    — and a FOURTH, ``save_automation_graph``'s minted-response builder,
    ordered by PAYLOAD order instead of position at all. The result: a
    save response's ``webhooks[0]`` could name a different step than the
    very next GET's ``webhooks[0]`` for the identical instance (reproduced
    live: two new trigger steps in one save, response named step B first,
    the following GET named step A first). Every read site now builds its
    ``WebhookCredentialOut`` list either directly from this query
    (``load_webhook_credentials``) or from the batched sibling that
    shares this exact ``ORDER BY`` (``webhook_credentials_by_automation``)
    — there is exactly one ordering rule left to get right.

    Order: the owning step's ``position`` (NULLS LAST, for a legacy
    ``step_id IS NULL`` row predating per-step credentials — see
    ``WebhookCredentialOut.step_id``'s own docstring), then
    ``created_at``, then ``id`` as the final tiebreak. The THIRD key
    matters on its own: two trigger steps saved at the SAME ``position``
    (a real, reachable shape — nothing requires distinct positions) tie on
    the first key, and two rows minted inside the same transaction can
    ALSO tie on ``created_at`` (a session-level ``now()`` under Postgres,
    identical for every statement in one transaction) — without ``id`` as
    a last resort, that shape's order would be whatever the database
    happens to return, not necessarily even stable across two identical
    queries. ``id`` is a random UUID (client-generated, so already known
    the moment a row is minted, not merely after the DB assigns something
    back) — not meaningful on its own, but fixed per row, which is what
    makes a position tie deterministic rather than merely "usually the
    same." Callers doing a batch (multiple ``automation_ids``) additionally
    order by ``automation_id`` first, to keep each automation's own rows
    contiguous — meaningless (and harmless) for a single-scope caller.
    """
    conditions = []
    if automation_ids is not None:
        conditions.append(AutomationTriggerWebhook.automation_id.in_(automation_ids))
    if instance_id is not None:
        conditions.append(AutomationTriggerWebhook.instance_id == instance_id)
    if step_ids is not None:
        conditions.append(AutomationTriggerWebhook.step_id.in_(step_ids))
    if not conditions:
        raise ValueError(
            "_webhook_credential_select requires at least one of "
            "automation_ids/instance_id/step_ids"
        )
    return (
        select(AutomationTriggerWebhook, AutomationStep.position, AutomationBlock.display_name)
        .outerjoin(AutomationStep, AutomationStep.id == AutomationTriggerWebhook.step_id)
        .outerjoin(AutomationBlock, AutomationBlock.id == AutomationStep.block_id)
        .where(*conditions)
        .order_by(
            AutomationTriggerWebhook.automation_id,
            AutomationStep.position.is_(None),
            AutomationStep.position,
            AutomationTriggerWebhook.created_at,
            AutomationTriggerWebhook.id,
        )
    )


async def webhook_credentials_by_automation(
    automation_ids: list[UUID], db: AsyncSession
) -> dict[UUID, list[WebhookCredentialOut]]:
    """Return ``{automation_id: [WebhookCredentialOut, ...]}`` for every
    ``automation_trigger_webhooks`` row belonging to an id in
    *automation_ids* (read-side; extended to a
    LIST, one entry per trigger/webhook step's credential, because a
    blueprint/automation may declare more than one such
    step; each mints its own row).

    Deliberately NEVER includes the secret — that field only ever appears
    on the response from the call that minted/rotated a given row (see
    ``automation_out``'s docstring). Used by both ``list_automations`` (one
    IN-query for the whole page, not N+1) and ``get_automation``
    (single-id list) — batched, so this is the one caller of
    ``_webhook_credential_select`` that can't use ``load_webhook_
    credentials`` below (that one is single-scope by design). ``get_public_
    url`` is called at most once, and only when at least one automation
    actually has a webhook.

    Ordering: see ``_webhook_credential_select``'s own docstring
    — this is what makes this list identical
    to what a mint/rotate response's own ``webhooks`` list would show for
    the same rows.
    """
    if not automation_ids:
        return {}
    result = await db.execute(_webhook_credential_select(automation_ids=automation_ids))
    rows = result.all()
    if not rows:
        return {}
    base_url = (await get_public_url(db)).rstrip("/")
    out: dict[UUID, list[WebhookCredentialOut]] = {}
    for webhook_row, _position, display_name in rows:
        out.setdefault(webhook_row.automation_id, []).append(
            WebhookCredentialOut(
                step_id=webhook_row.step_id,
                rotate_token=str(webhook_row.step_id or webhook_row.id),
                step_name=display_name or "Webhook Trigger",
                url=f"{base_url}/api/automations/webhooks/{webhook_row.webhook_id}",
                auth_mode=webhook_row.auth_type,
                signature_header=webhook_row.signature_header,
                secret=None,
            )
        )
    return out


async def load_webhook_credentials(
    db: AsyncSession,
    *,
    automation_id: UUID | None = None,
    instance_id: UUID | None = None,
    step_ids: list[UUID] | None = None,
) -> list[WebhookCredentialOut]:
    """Single-scope counterpart of ``webhook_credentials_by_automation``
    above — the ONE helper every mint/rotate site builds its response's
    ``webhooks`` list from, instead of
    each hand-rolling its own order. Filter by any combination of
    *automation_id*/*instance_id*/*step_ids* (ANDed); at least one is
    required. Never includes secrets — a caller that just minted or
    rotated one or more rows reveals them by calling ``with_secrets`` on
    this function's return value, keyed by URL (unique per row, and known
    to the caller from the mint/rotate call itself — unlike ``step_id``,
    never ``None``, so it works uniformly for a legacy ``step_id IS NULL``
    row too).
    """
    if automation_id is None and instance_id is None and step_ids is None:
        raise ValueError(
            "load_webhook_credentials requires at least one of automation_id/instance_id/step_ids"
        )
    result = await db.execute(
        _webhook_credential_select(
            automation_ids=[automation_id] if automation_id is not None else None,
            instance_id=instance_id,
            step_ids=step_ids,
        )
    )
    rows = result.all()
    if not rows:
        return []
    base_url = (await get_public_url(db)).rstrip("/")
    return [
        WebhookCredentialOut(
            step_id=webhook_row.step_id,
            rotate_token=str(webhook_row.step_id or webhook_row.id),
            step_name=display_name or "Webhook Trigger",
            url=f"{base_url}/api/automations/webhooks/{webhook_row.webhook_id}",
            auth_mode=webhook_row.auth_type,
            signature_header=webhook_row.signature_header,
            secret=None,
        )
        for webhook_row, _position, display_name in rows
    ]


def with_secrets(
    webhooks: list[WebhookCredentialOut], secrets_by_url: dict[str, str]
) -> list[WebhookCredentialOut]:
    """Return a NEW list with ``.secret`` set on every entry whose ``url``
    is a key of *secrets_by_url* — every other entry (and every other
    field of a matched one) is unchanged. Matches by URL, not ``step_id``
    (which can be ``None`` for a legacy row, and is otherwise just as
    unique) — the caller already has the URL from whichever
    ``mint_trigger_webhook``/``replace_webhook_secret`` call produced the
    secret, so this needs no extra lookup. Used by every mint/rotate call
    site to reveal exactly the secret(s) it just produced onto the
    canonically-ordered list ``load_webhook_credentials`` built
    — never by a plain get/list, which passes
    no secrets and gets every entry back unchanged.
    """
    if not secrets_by_url:
        return webhooks
    return [
        w.model_copy(update={"secret": secrets_by_url[w.url]}) if w.url in secrets_by_url else w
        for w in webhooks
    ]


async def load_automation_owned_by(
    automation_id: UUID,
    user_id: UUID | None,
    db: AsyncSession,
    *,
    with_for_update: bool = False,
) -> Automation:
    """Load an automation by id, scoped to the given user.

    Raises ``NotFoundError`` (HTTP 404) when not found OR when owned by a
    different user. This single helper is the ownership-enforcement point
    for all mutating service functions — never bypass it.

    ``user_id=None`` is a deliberate, second
    valid call shape. The mechanism is not SQLAlchemy
    compiling ``==``/``!=`` against ``None`` into a SQL ``IS [NOT] NULL``
    predicate (which a ``select(...).where(...)`` query would do):
    this function loads by primary key (``db.get(Automation,
    automation_id, ...)``) and then compares in PLAIN PYTHON, on the
    already-loaded ORM object's attribute: ``automation.user_id !=
    user_id``. Once loaded, ``automation.user_id`` is a real Python value
    (a ``UUID`` or ``None``), so ``None != None`` is ``False`` and
    ``UUID(...) != None`` is ``True`` by ordinary Python equality — no SQL
    predicate is compiled or evaluated for this comparison at all. The
    RESULT is identical to what a SQL ``IS [NOT] NULL`` would give, which
    is what let the wrong mechanism go unnoticed; a future reader must not
    "fix" this into a real SQL predicate. This correctly scopes to an ADMIN blueprint
    (``automations.user_id IS NULL``) rather than a real user's private one.
    Used only by ``backend.services.automation_graph.validate_automation_graph``
    when called from ``backend.services.automation_blueprints_admin`` for the
    admin authoring surface (which has no user to scope to). Every other
    caller in this domain passes a real user id and must keep doing so —
    this is not a default to fall back on, it is a distinct, intentional
    scope a caller opts into by explicitly passing ``None``.

    ``with_for_update``: issues
    ``SELECT ... FOR UPDATE`` on the automation row instead of a plain
    read. Only ``save_automation_graph`` passes this — see that service
    function's docstring for why the whole-graph save needs a row lock and
    no other caller of this helper does.

    ``populate_existing=with_for_update`` matters as much as
    the lock itself. ``save_automation_graph`` calls this helper TWICE in
    one transaction — first unlocked (to classify new-vs-existing steps
    before the SSRF DNS check), then locked (for the version compare and
    write). Without ``populate_existing``, that second ``db.get(...,
    with_for_update=True)`` still re-issues the query and re-acquires the
    row lock, but SQLAlchemy's identity map hands back the SAME Python
    object it returned from the first, unlocked read — with that object's
    ``updated_at`` still holding the PRE-LOCK value, not the value the
    locked ``SELECT`` just read. The caller's version check then compares
    against stale data even though the lock genuinely serialized the
    writers, silently defeating the whole point of the version check (verified: two
    overlapping saves both commit 200 and one edit vanishes with no 409).
    ``populate_existing=True`` forces SQLAlchemy to overwrite the cached
    instance's attributes from this query's result, so a locked reload
    always reflects what the lock actually protected. It is conditional on
    ``with_for_update`` (not unconditionally ``True``) so callers that pass
    an unlocked, cheap identity-map hit — such as this same helper's first,
    unlocked call above — keep that shortcut; only the locked reload pays
    the extra refresh.
    """
    automation = await db.get(
        Automation,
        automation_id,
        with_for_update=with_for_update,
        populate_existing=with_for_update,
    )
    if automation is None or automation.user_id != user_id:
        raise NotFoundError("Automation not found.")
    return automation


async def load_steps(automation: Automation, db: AsyncSession) -> None:
    """Eagerly load the steps relationship if not already populated.

    Deliberately loads ONLY ``steps`` — never ``contained_steps`` (the
    self-referential for_each-body reverse side, see ``AutomationStep`` in
    ``backend/db/models/automations.py``). ``save_automation_graph``'s step-
    deletion pass relies on that: with ``contained_steps`` unloaded,
    deleting a for_each step lets the DB's own ``ON DELETE CASCADE`` on
    ``container_step_id`` remove its body rows (``passive_deletes=True``
    skips the ORM's pre-delete SELECT of an unloaded collection). If some
    future caller eagerly loads ``contained_steps`` on an automation the
    graph save touches, deleting a for_each step would instead issue the
    ORM's own explicit per-row handling of that *already-loaded* collection
    — see ``AutomationStep.contained_steps``'s docstring for why that's
    "all" cascade, not "all, delete-orphan" — so verify the unwrap-the-loop
    behaviour (a body step surviving a save with its loop removed) still
    holds before adding such a load anywhere in that transaction's path.
    """
    await db.refresh(automation, attribute_names=["steps"])


async def load_automation_with_graph(
    automation_id: UUID,
    user_id: UUID,
    db: AsyncSession,
) -> Automation:
    """Load one automation with steps + edges + paths eagerly (selectinload),
    scoped to the given user (Graph READ API).

    One query per relationship via ``selectinload`` (not per-automation N+1 —
    this always loads exactly ONE automation's relationships). Raises
    ``NotFoundError`` (HTTP 404) when not found OR owned by a different user
    — same ownership contract as ``load_automation_owned_by``.

    Used everywhere a full ``AutomationOut`` for a SINGLE automation is
    returned: directly by ``get_automation``, and — after a mutating
    function's commit, to pick up freshly-written steps/edges/paths — by
    ``create_automation``/``resume_automation``/``update_automation``/
    ``rotate_webhook_secret``. ``list_automations`` deliberately does NOT
    use this helper (stays on the lean ``load_steps`` path — see
    ``automation_out``'s ``include_graph`` docstring).
    """
    result = await db.execute(
        select(Automation)
        .where(Automation.id == automation_id)
        .options(
            selectinload(Automation.steps),
            selectinload(Automation.edges),
            selectinload(Automation.paths),
        )
    )
    automation = result.scalar_one_or_none()
    if automation is None or automation.user_id != user_id:
        raise NotFoundError("Automation not found.")
    return automation


async def own_persona_info(
    db: AsyncSession, automation: Automation, user_id: UUID
) -> tuple[str, bool] | None:
    """``(persona name, reachable)`` for an own automation —
    ``None`` for an admin blueprint, which has no persona of its own."""
    if automation.persona_id is None:
        return None
    reach = await persona_reach(db, user_id, [automation.persona_id])
    return reach.get(automation.persona_id)


async def load_own_instance(
    db: AsyncSession, automation_id: UUID, user_id: UUID
) -> AutomationInstance | None:
    """The caller's own instance of *automation_id*
    — ``(blueprint_id, user_id)`` is UNIQUE, so at most one row
    can ever match. Every single-automation mutating/reading service function
    uses this to find the instance row ``automation_out`` builds the
    response from. Returns ``None`` rather than raising — every caller here
    already has the automation ownership-checked
    (``load_automation_owned_by``); a missing instance is a genuine
    data-integrity surprise (should not happen once ``create_automation``
    always creates one), handled defensively by the caller (an
    ``InternalStateError``, 500) rather than as a 404.
    """
    result = await db.execute(
        select(AutomationInstance).where(
            AutomationInstance.blueprint_id == automation_id,
            AutomationInstance.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def load_own_instances(
    db: AsyncSession, user_id: UUID, blueprint_ids: list[UUID]
) -> dict[UUID, AutomationInstance]:
    """Batched ``load_own_instance`` — one query for every id in
    *blueprint_ids* rather than N. Feeds
    ``list_automations``, which needs one ``AutomationOut`` per automation
    without an N+1. Keyed by ``blueprint_id`` (== each ``Automation.id``)."""
    if not blueprint_ids:
        return {}
    result = await db.execute(
        select(AutomationInstance).where(
            AutomationInstance.user_id == user_id,
            AutomationInstance.blueprint_id.in_(blueprint_ids),
        )
    )
    return {row.blueprint_id: row for row in result.scalars().all()}


async def load_own_instance_steps(
    db: AsyncSession, instance_id: UUID
) -> dict[UUID, AutomationInstanceStep]:
    """Every ``automation_instance_steps`` row for *instance_id*, keyed by
    ``step_id`` — feeds ``update_automation``'s write and
    ``save_automation_graph``'s reconciliation (surviving step ids keep
    their instance-step row; new step ids get one created; deleted step ids
    cascade automatically via ``automation_instance_steps.step_id``'s
    ``ON DELETE CASCADE`` — nothing to do on the delete side), as well as
    ``automation_out``'s per-step ``next_run_at``/``delivery_conversation_id``
    projection for a single automation."""
    result = await db.execute(
        select(AutomationInstanceStep).where(AutomationInstanceStep.instance_id == instance_id)
    )
    return {row.step_id: row for row in result.scalars().all()}


async def load_own_instance_steps_by_instance_ids(
    db: AsyncSession, instance_ids: list[UUID]
) -> dict[UUID, AutomationInstanceStep]:
    """Batched ``load_own_instance_steps`` — one query for every id in
    *instance_ids* rather than N, for ``list_automations``.
    Keyed by ``step_id`` alone (not ``(instance_id, step_id)``): a
    ``automation_steps`` row belongs to exactly one automation, so its id is
    globally unique across every instance in *instance_ids* — safe to
    flatten into one dict the same shape ``automation_out`` already expects
    from the single-automation ``load_own_instance_steps`` above."""
    if not instance_ids:
        return {}
    result = await db.execute(
        select(AutomationInstanceStep).where(AutomationInstanceStep.instance_id.in_(instance_ids))
    )
    return {row.step_id: row for row in result.scalars().all()}


async def latest_delivery_conversation_by_run(
    db: AsyncSession, run_ids: list[UUID]
) -> dict[UUID, UUID]:
    """The MOST RECENT ``automation_run_deliveries`` conversation for each
    run in *run_ids*, batched in ONE query — never N+1 across a page of
    runs. Shared by ``backend.services.automations.list_automation_runs``
    (``AutomationRunOut.conversation_id``) and
    ``backend.services.employee_personas.get_persona_history``
    (``EmployeePersonaHistoryRun.conversation_id``) —
    extracted here after the second call site copied
    this block verbatim from the first, so the lessons
    below live in exactly one place instead of two that can silently
    drift apart.

    Returns ``{}`` for an empty *run_ids* — no query at all.

    ``created_at`` alone is not a total order: two
    deliveries written inside the SAME transaction (e.g. two distinct
    ``delivery/chat`` steps in one graph, both dispatched before any
    commit) share an identical ``created_at``, since Postgres's ``now()``
    is ``transaction_timestamp()`` (constant for the whole transaction),
    not wall-clock time. ``id`` (a random UUIDv4) is not a MEANINGFUL
    tiebreak, but it IS a stable, deterministic one — every page load
    resolves the exact same row for a given tie, rather than an arbitrary
    one that can vary run to run.

    Rows are read ordered ascending by ``(created_at, id)`` and folded
    into the result dict in that order, so a LATER row for the same
    ``run_id`` overwrites an earlier one — "last write wins" — which is
    what makes the case (a run that delivered
    successfully and then failed later in the SAME graph, writing TWO
    ``automation_run_deliveries`` rows for that one run) resolve to the
    LATER, failure conversation: that is the thread carrying the run's own
    actual final status/reason, not the earlier one that looks like it
    succeeded.
    """
    if not run_ids:
        return {}
    delivery_rows = (
        await db.execute(
            select(
                AutomationRunDelivery.run_id,
                AutomationRunDelivery.conversation_id,
            )
            .where(AutomationRunDelivery.run_id.in_(run_ids))
            .order_by(AutomationRunDelivery.created_at.asc(), AutomationRunDelivery.id.asc())
        )
    ).all()
    conversation_by_run: dict[UUID, UUID] = {}
    for run_id, conversation_id in delivery_rows:
        conversation_by_run[run_id] = conversation_id
    return conversation_by_run


def sync_instance_step_params(instance_step: AutomationInstanceStep | None, params: dict) -> None:
    """Write *params* onto *instance_step* — the caller ALSO writes the same
    value onto the blueprint step's own ``params`` (unlike the columns
    migration 0094 dropped, ``automation_steps.params`` is still very much
    alive as the blueprint's own default; see each mutating function's own
    docstring). For a private blueprint (the only kind reachable through
    the simple, non-graph update path this feeds) the two stay identical by
    construction — there is only one owner, and this endpoint is the sole
    writer of both. A no-op when *instance_step* is ``None`` (defensive
    only — should not happen; every blueprint step gets a matching
    instance-step row from the moment it's created)."""
    if instance_step is not None:
        instance_step.params = params


async def approval_preview(
    db: AsyncSession,
    automation: Automation,
    owner_id: UUID,
    ai_blocks: list[AutomationBlock],
    persona_id: UUID,
    persona_name: str,
    *,
    memo: Any = None,
    approved: Mapping[UUID, frozenset[tuple[UUID, str]]] | None = None,
) -> dict[UUID, list[BlockedWriteTool]]:
    """``{step_id: [BlockedWriteTool]}`` with each write tool's approval state for the caller's
    own instance of *automation*, the steps run as *persona_id*. A step with no
    write tool is absent. A page of automations passes one shared *memo* and, when it already
    knows them (none for a blueprint not enabled), the *approved* tools per step."""
    from backend.services.automation_tool_approvals import (  # noqa: PLC0415 - cycle
        ClassifyMemo,
        approvable_tools,
    )

    if approved is None:
        approved = await approved_tools_by_step(db, automation.id, owner_id)
    memo = memo or ClassifyMemo()
    stepwise: dict[UUID, list[BlockedWriteTool]] = {}
    for st in automation.steps or []:
        if not any(b.id == st.block_id for b in ai_blocks):
            continue
        have = approved.get(st.id, frozenset())
        entries = [
            BlockedWriteTool(
                server=t.server,
                tool=t.mcp_tool,
                via=t.via,
                persona_name=persona_name if t.via == "persona" else None,
                mcp_server_id=t.mcp_server_id,
                approval="approved" if (t.mcp_server_id, t.mcp_tool) in have else "needs_approval",
            )
            for t in await approvable_tools(
                db, owner_id, automation, st, memo, persona_id=persona_id
            )
            if t.writes
        ]
        if entries:
            stepwise[st.id] = entries
    return stepwise


async def blocked_write_tools_by_block(
    automation: Automation,
    db: AsyncSession,
    *,
    owner_id: UUID,
) -> dict[UUID, list[BlockedWriteTool]]:
    """Compute ``{block_id: [BlockedWriteTool]}`` for every block used by
    *automation*'s steps (Graph READ API;
    named tools) — each step's
    ``blocked_write_tools``.

    The predicate is ``_automations_persona_steps.write_preview_by_block``'s:
    the step skill's declared tools whose ``mutating`` is not ``False`` —
    plus, for an AI step, the tools attached by the persona *owner_id* runs
    it as that ``infer_mutating`` does not classify read-only
    (every AI step runs as a persona): for an admin
    blueprint the persona through which they reach it
    (``blueprint_run_persona``); for their own automation, per step, the
    first connected, usable persona offering the step's skill
    (``first_offering_personas`` — the run's pick), or for a
    ``free_prompt`` step their first connected, usable persona
    (``first_usable_persona``). A block blocking nothing is absent (callers
    default to an empty list).

    Requires *automation.steps* to already be loaded (e.g. via
    ``load_automation_with_graph``) — reads only the plain ``block_id``
    column off each step, never an ORM relationship, so this never
    lazy-touches an async relationship (``MissingGreenlet``)."""
    block_ids = {s.block_id for s in (automation.steps or [])}
    if not block_ids:
        return {}
    result = await db.execute(select(AutomationBlock).where(AutomationBlock.id.in_(block_ids)))
    blocks = list(result.scalars().all())
    if automation.user_id is None:
        run_persona = await blueprint_run_persona(db, automation.id, owner_id)
        # An admin blueprint's AI step is approved per enabler too - while the
        # workspace lets automations write, each write tool of a step the caller runs as their
        # persona is "needs approval" or "approved" on THEIR instance (none yet on a blueprint
        # they have not enabled: all "needs approval").
        if run_persona is not None and await automations_allow_writes(db):
            return await approval_preview(
                db,
                automation,
                owner_id,
                [b for b in blocks if is_ai_step(b)],
                run_persona[0],
                run_persona[1],
            )
        return await write_preview_by_block(
            db, blocks, personas=[run_persona] if run_persona is not None else []
        )
    ai_blocks = [b for b in blocks if is_ai_step(b)]
    if automation.persona_id is not None:
        # An own automation runs EVERY AI step as its one persona.
        reach = await persona_reach(db, owner_id, [automation.persona_id])
        persona_name = reach[automation.persona_id][0] if automation.persona_id in reach else ""
        own_persona = (automation.persona_id, persona_name)
        # A personal-skill step runs unrestricted: the persona's
        # attached tools are not ceiling-blocked there, so the generic block
        # previews nothing; its steps are previewed per step below.
        preview = await write_preview_by_block(
            db,
            blocks,
            personas_by_block={
                b.id: [own_persona] for b in ai_blocks if b.source != AiStepSource.PERSONAL_SKILL
            },
        )
        # ... merged into the same map under the STEP's id (ids never collide).
        preview.update(
            await personal_step_write_preview(
                db,
                [
                    (st.id, st.personal_skill_id)
                    for st in (automation.steps or [])
                    if st.personal_skill_id is not None
                ],
                own_persona,
            )
        )
        # While the workspace lets automations write, each write tool of an own
        # AI step is "needs approval" or "approved" for THAT step, per step, from the SAME
        # function the approval dialog and the run use (``approvable_tools``: the owner's
        # profile applied, the run's classification), so the marker never asks for something the
        # owner cannot approve. With the switch off it stays the read-only block preview.
        if await automations_allow_writes(db):
            return await approval_preview(
                db, automation, owner_id, ai_blocks, own_persona[0], own_persona[1]
            )
        return preview
    by_skill = await first_offering_personas(
        db,
        owner_id,
        {
            b.source_skill_id
            for b in ai_blocks
            if b.source == AiStepSource.LIBRARY_SKILL.value and b.source_skill_id is not None
        },
    )
    free_prompt_persona = (
        await first_usable_persona(db, owner_id)
        if any(b.source == AiStepSource.FREE_PROMPT.value for b in ai_blocks)
        else None
    )
    personas_by_block: dict[UUID, list[tuple[UUID, str]]] = {}
    for b in ai_blocks:
        if b.source == AiStepSource.FREE_PROMPT.value:
            persona = free_prompt_persona
        else:
            persona = by_skill.get(b.source_skill_id) if b.source_skill_id else None
        personas_by_block[b.id] = [persona] if persona is not None else []
    return await write_preview_by_block(db, blocks, personas_by_block=personas_by_block)


async def blocked_write_tools_by_listed_block(
    blocks: list[AutomationBlock],
    db: AsyncSession,
) -> dict[UUID, list[BlockedWriteTool]]:
    """Compute ``{block_id: [BlockedWriteTool]}`` for a set of LISTED blocks
    (doc-gap fix — ``AutomationBlockOut.blocked_write_tools``)
    — the block picker's catalogue, with no automation (so no persona yet)
    around it: the declared half of ``write_preview_by_block`` only. A block
    blocking nothing is absent (callers default to an empty list).

    while the workspace lets automations write, each listed write tool carries
    ``approval: "needs_approval"`` - the block can be picked, its tools are approved per step;
    with the switch off ``approval`` stays NULL and the picker keeps the block blocked."""
    preview = await write_preview_by_block(db, blocks)
    if not await automations_allow_writes(db):
        return preview
    return {
        block_id: [t.model_copy(update={"approval": "needs_approval"}) for t in tools]
        for block_id, tools in preview.items()
    }


_VALID_CONVERSATION_MODES = {m.value for m in ConversationMode}


def block_read_fields(block: AutomationBlock) -> dict[str, Any]:
    """Project the read-only fields onto an ``AutomationBlockOut`` from
    the admin-authored ``config``/``caps`` JSONB — never the raw JSONB
    itself (minimal exposure; ``prompt_template`` etc. stay server-side; see
    ``AutomationBlockOut``'s field docstrings for the exact semantics of
    each). One field per relevant block kind; every other kind gets ``None``.

    ``default_item_cap``/``hard_ceiling`` reuse ``try_coerce_positive_int``
    — the SAME defensive, never-raise coercion
    ``graph_runner._run_for_each_loop`` applies at execution time, so a
    malformed admin value reads as absent here exactly as it silently falls
    back to a default there (no risk of this read path echoing back a value
    the engine would actually reject/ignore).
    """
    config = block.config or {}
    caps = block.caps or {}

    default_item_cap: int | None = None
    hard_ceiling: int | None = None
    if block.kind == AutomationBlockKind.FOR_EACH:
        default_item_cap = try_coerce_positive_int(config.get("default_item_cap"))
        hard_ceiling = try_coerce_positive_int(caps.get("hard_ceiling"))

    conversation_mode: str | None = None
    if block.kind == AutomationBlockKind.DELIVERY:
        mode = config.get("conversation_mode")
        if mode in _VALID_CONVERSATION_MODES:
            conversation_mode = mode

    condition_operators: list[str] | None = None
    if block.kind == AutomationBlockKind.CONDITION:
        # Sorted for a stable wire order — CONDITION_OPERATORS is a frozenset.
        condition_operators = sorted(CONDITION_OPERATORS)

    return {
        "default_item_cap": default_item_cap,
        "hard_ceiling": hard_ceiling,
        "conversation_mode": conversation_mode,
        "condition_operators": condition_operators,
    }


async def mint_trigger_webhook(
    db: AsyncSession,
    automation_id: UUID,
    step_id: UUID,
    trigger_block: AutomationBlock,
    *,
    instance_id: UUID | None = None,
) -> tuple[str, str, str, str | None]:
    """Mint a fresh inbound webhook credential for *step_id* (a role=trigger
    step whose resolved block is ``trigger/webhook``) and return
    ``(webhook_url, webhook_secret, webhook_auth_type, webhook_signature_header)``
    — the exact one-time-reveal shape ``create_automation`` has always
    returned.

    Shared so ``create_automation`` (compose) and ``save_automation_graph``
    (a graph save that ADDS a new
    webhook-trigger step mints its sidecar through the SAME path compose
    uses) can never drift apart. Branches on the block's declared
    ``config.auth_type`` exactly as before:
      token — only the secret's sha256 hash is persisted (ORM insert).
      hmac  — the secret is persisted reversibly ENCRYPTED (raw-SQL
              ``pgp_sym_encrypt`` insert — a single statement, not an
              ORM-insert-then-UPDATE, because
              ``ck_automation_trigger_webhooks_auth_shape`` requires
              ``encrypted_secret`` non-NULL for an hmac row from the moment
              it exists; Postgres CHECK constraints are evaluated
              per-statement, not deferred to commit).

    ``instance_id`` — the owning
    instance's id, stamped onto the minted row alongside ``automation_id``
    (kept, scope/cascade convenience) — "one blueprint enabled by N users =
    N minted secrets". ``None`` when the caller has no instance to stamp yet
    (should not happen for a real save/compose — both callers now
    always resolve one first). Since migration 0095 an
    ``instance_id IS NULL`` row does NOT fall back to a legacy
    step_id-only lookup, unlike what ``runner.py::_deliver_webhook``'s
    former three-tier resolution did on the DELIVERY-webhook
    side — that middle, step-only tier is DELETED in migration 0095:
    ``step_id`` is no longer globally unique (the real key is now
    ``(instance_id, step_id)``), so a bare ``step_id`` lookup could raise
    ``MultipleResultsFound`` the moment two instances share one. The
    resolution chain is two tiers now (the (instance, step)-keyed primary,
    and the legacy ``automation_id``-scoped legacy fallback for a
    ``step_id IS NULL`` row) — see that function's own docstring, which is
    the authoritative description; this trigger-webhook side has no
    equivalent tiered lookup at all (the INBOUND row is always found by its
    own globally-unique ``webhook_id``, never by ``step_id``).
    """
    block_config = trigger_block.config or {}
    webhook_auth_type = block_config.get("auth_type", WebhookAuthType.TOKEN.value)
    webhook_id, webhook_secret = mint_webhook()
    webhook_signature_header: str | None = None

    if webhook_auth_type == WebhookAuthType.HMAC.value:
        webhook_signature_header = block_config.get("signature_header")
        dek = credential_key()
        await db.execute(
            text(
                "INSERT INTO automation_trigger_webhooks"
                " (id, webhook_id, automation_id, step_id, instance_id, secret_hash,"
                "  encrypted_secret, signature_header, auth_type)"
                " VALUES (:id, :webhook_id, :automation_id, :step_id, :instance_id, NULL,"
                "  pgp_sym_encrypt(:secret, :dek), :signature_header, 'hmac')"
            ),
            {
                "id": str(uuid4()),
                "webhook_id": webhook_id,
                "automation_id": str(automation_id),
                "step_id": str(step_id),
                "instance_id": str(instance_id) if instance_id is not None else None,
                "secret": webhook_secret,
                "dek": dek,
                "signature_header": webhook_signature_header,
            },
        )
    else:
        webhook_auth_type = WebhookAuthType.TOKEN.value
        db.add(
            AutomationTriggerWebhook(
                webhook_id=webhook_id,
                automation_id=automation_id,
                step_id=step_id,
                instance_id=instance_id,
                secret_hash=hash_secret(webhook_secret),
                auth_type=WebhookAuthType.TOKEN.value,
            )
        )

    base_url = (await get_public_url(db)).rstrip("/")
    webhook_url = f"{base_url}/api/automations/webhooks/{webhook_id}"
    return webhook_url, webhook_secret, webhook_auth_type, webhook_signature_header


async def replace_webhook_secret(db: AsyncSession, webhook_row: AutomationTriggerWebhook) -> str:
    """Mint a fresh secret and replace *webhook_row*'s stored credential IN
    PLACE — the ROTATION half of the mint/rotate pair, extracted
    out of ``services/automation_webhooks.py::rotate_webhook_secret``
    (the private-automation rotate) so ``services/automation_blueprints.py::
    rotate_instance_webhook_secret`` (the shared-blueprint instance rotate)
    shares ONE implementation of the risky part — the auth-mode
    branch and its raw-SQL ``pgp_sym_encrypt`` — instead of a second,
    independently-maintained copy.

    Same ``webhook_id``/URL, same ``auth_type``/``signature_header`` — only
    the secret changes; caller is responsible for the **hard cutover**
    framing (this function does not commit). Stores via a SINGLE UPDATE
    statement per auth mode, touching only the secret column for that mode
    — ``ck_automation_trigger_webhooks_auth_shape`` is evaluated
    per-statement, so a single-column update can never leave the row in a
    shape that violates it:
      token — ``secret_hash`` replaced (hashed, never the plaintext).
      hmac  — ``encrypted_secret`` replaced via a raw-SQL
              ``pgp_sym_encrypt`` (mirrors ``mint_trigger_webhook``'s hmac
              branch — the ORM has no way to call a pgcrypto function).
    Neither branch touches ``encrypted_secret``/``secret_hash`` of the
    OTHER mode, ``auth_type``, or ``signature_header``.

    Returns the new PLAINTEXT secret — the caller's one and only chance to
    surface it; never logged here.
    """
    _new_webhook_id, new_secret = mint_webhook()

    if webhook_row.auth_type == WebhookAuthType.HMAC.value:
        dek = credential_key()
        await db.execute(
            text(
                "UPDATE automation_trigger_webhooks"
                " SET encrypted_secret = pgp_sym_encrypt(:secret, :dek)"
                " WHERE id = :id"
            ),
            {"secret": new_secret, "dek": dek, "id": str(webhook_row.id)},
        )
    else:
        await db.execute(
            text("UPDATE automation_trigger_webhooks SET secret_hash = :hash WHERE id = :id"),
            {"hash": hash_secret(new_secret), "id": str(webhook_row.id)},
        )

    return new_secret


async def mint_delivery_webhook(
    db: AsyncSession,
    automation_id: UUID,
    step_id: UUID,
    delivery_block: AutomationBlock,
    target_url: str,
    *,
    instance_id: UUID | None = None,
) -> tuple[str, str, str | None]:
    """Mint a fresh OUTBOUND delivery-webhook credential for *step_id* (a
    role=delivery step whose resolved block is ``delivery/webhook``) and
    return ``(delivery_webhook_secret, delivery_webhook_auth_type,
    delivery_webhook_signature_header)`` — the exact one-time-reveal shape
    ``create_automation`` has always returned.

    Shared so ``create_automation`` (compose)
    and ``save_automation_graph`` (a graph save that ADDS a new
    delivery/webhook step) mint the sidecar through the SAME path and can
    never drift apart — mirrors ``mint_trigger_webhook`` above, which the
    inbound side already does this for. CollHive GENERATES the signing
    secret; the caller supplies only the (already SSRF-validated) target
    URL. ``encrypted_secret`` is NEVER NULL for this
    table (unlike the inbound token mode's one-way hash) — CollHive must
    send/sign with it on every future delivery, for EITHER auth_type. Single
    raw-SQL INSERT (not ORM-insert-then-UPDATE) since ``pgp_sym_encrypt`` has
    no ORM-level spelling.

    ``instance_id`` mirrors
    ``mint_trigger_webhook``'s own new parameter — see that function's
    docstring.
    """
    block_config = delivery_block.config or {}
    delivery_webhook_auth_type = block_config.get("auth_type", WebhookAuthType.TOKEN.value)
    delivery_webhook_signature_header: str | None = None
    if delivery_webhook_auth_type == WebhookAuthType.HMAC.value:
        delivery_webhook_signature_header = block_config.get("signature_header")
    delivery_webhook_secret = secrets.token_urlsafe(WEBHOOK_SECRET_BYTES)

    dek = credential_key()
    await db.execute(
        text(
            "INSERT INTO automation_delivery_webhooks"
            " (id, automation_id, step_id, instance_id, target_url, auth_type,"
            "  encrypted_secret, signature_header)"
            " VALUES (:id, :automation_id, :step_id, :instance_id, :target_url, :auth_type,"
            "  pgp_sym_encrypt(:secret, :dek), :signature_header)"
        ),
        {
            "id": str(uuid4()),
            "automation_id": str(automation_id),
            "step_id": str(step_id),
            "instance_id": str(instance_id) if instance_id is not None else None,
            "target_url": target_url,
            "auth_type": delivery_webhook_auth_type,
            "secret": delivery_webhook_secret,
            "dek": dek,
            "signature_header": delivery_webhook_signature_header,
        },
    )
    return delivery_webhook_secret, delivery_webhook_auth_type, delivery_webhook_signature_header
