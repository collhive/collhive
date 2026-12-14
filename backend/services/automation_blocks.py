"""Service layer for the admin automation-block library.

Convention (establishes the pattern future domains — skills, RBAC, ... —
follow): service functions have the signature ``(actor, input) ->
output``. They are HTTP-agnostic — never import or raise
``fastapi.HTTPException``, only ``backend.services.errors.ServiceError``
subclasses — so they can be called directly by either a REST handler
(``backend/api/admin/automation_blocks.py``) or an Admin
Control MCP tool (``backend/admin_agent/tools/``). Each caller is
responsible for translating a raised ``ServiceError`` into its own
transport's error shape (HTTP status code, MCP tool error, ...).

``actor`` is the acting admin ``Actor``. It is unused by the read functions
in this module (an admin-wide catalog read needs no per-actor scoping) but
is part of the standard signature so every service function has a
consistent shape — the mutating writes below need ``actor`` for the audit
trail (``write_admin_action(admin_user_id=actor.id, ...)``).

The read side is (``list_automation_blocks`` / ``get_automation_block``,
moved verbatim out of the REST handlers). The WRITE side
(``create_automation_block`` / ``update_automation_block`` /
``delete_automation_block``) — moved out of the REST handlers the same way,
**including the ``write_admin_action`` audit write**, which now lives here
rather than in the REST handler. This is the point of the extraction: the
REST path and the mutating MCP tools both call these same
functions, so they produce IDENTICAL ``automation_blocks`` rows AND
IDENTICAL ``audit_admin_actions`` rows regardless of entry path. There is no
cache over ``automation_blocks`` today (verified — nothing reads it through
a cache layer, unlike e.g. ``resolve_model``'s per-process cache), so there
is nothing to invalidate here; if one is added later it belongs in these
functions, next to the audit write.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT
from backend.db.constants import PERSONAL_SKILL_BLOCK_ID, AdminActionStatus, AdminActionType
from backend.db.models.automations import Automation, AutomationBlock, AutomationStep
from backend.db.models.configuration import Skill
from backend.schemas.automations import (
    BlockCreate,
    BlockResponse,
    BlockUpdate,
    is_chat_delivery,
    is_webhook_delivery,
    is_webhook_trigger,
    validate_ai_step_source_pairing,
    validate_chat_delivery_config,
    validate_kind_subtype_pair,
    validate_webhook_config,
    validate_webhook_delivery_config,
)
from backend.services import automation_approval_sync as approval_sync
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action


def block_to_response(
    block: AutomationBlock,
    *,
    used_in_names: list[str] | None = None,
) -> BlockResponse:
    """Serialize an ``AutomationBlock`` ORM row to its API response shape.

    ``used_in_names`` is the list of distinct automation
    display names composing a step from this block — computed by the
    caller (one query for the whole list, never per-block; see
    ``_usage_by_block`` below) and passed in rather than queried here, so
    this function stays a pure, DB-free mapper.

    ``used_in`` is always the TRUE total distinct-automation count (``len``
    of the full, uncapped list this function receives). ``used_in_names`` on
    the RESPONSE is capped to ``AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT``; the
    list was unbounded before, and it also reaches the
    admin assistant's prompt via the ``list_automation_blocks`` tool, which
    returns this same ``BlockResponse`` directly), ordered by automation
    display name (``_usage_by_block``'s own ``ORDER BY``) so the cap always
    keeps the alphabetically-first names rather than an arbitrary subset.
    """
    names = used_in_names or []
    return BlockResponse(
        id=block.id,
        kind=block.kind,
        subtype=block.subtype,
        display_name=block.display_name,
        description=block.description,
        config=block.config or {},
        parameter_schema=block.parameter_schema or {},
        max_autonomy=block.max_autonomy,
        caps=block.caps or {},
        enabled=block.enabled,
        required_skill_id=block.required_skill_id,
        source=block.source,
        source_skill_id=block.source_skill_id,
        used_in=len(names),
        used_in_names=names[:AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT],
        created_at=block.created_at,
        updated_at=block.updated_at,
    )


async def _usage_by_block(
    db: AsyncSession, block_ids: list[UUID] | None = None
) -> dict[UUID, list[str]]:
    """Return ``{block_id: [distinct automation display_name, ...]}``.

    ONE query regardless of how many blocks are being resolved (the
    discipline: never scale statement count with row
    count) — a single join of ``automation_steps`` to ``automations``,
    aggregated in Python. ``block_ids`` narrows the join for the
    single-block caller (``get_automation_block``); ``None`` (the
    ``list_automation_blocks`` caller) covers every block in one pass.

    ``ORDER BY`` on the automation's display name makes each block's name list deterministic —
    without it, Postgres
    is free to return the join in any order, so ``used_in_names`` (and,
    since the cap was added, which names survive the ``AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT``
    cap) could vary between two otherwise-identical requests. ``display_name``
    is already in the ``SELECT DISTINCT`` list, so this is a valid ORDER BY
    under Postgres's "ORDER BY expressions must appear in the select list
    with SELECT DISTINCT" rule.
    """
    stmt = (
        select(
            AutomationStep.block_id,
            AutomationStep.automation_id,
            Automation.display_name,
        )
        .join(Automation, AutomationStep.automation_id == Automation.id)
        .distinct()
        .order_by(Automation.display_name)
    )
    if block_ids is not None:
        stmt = stmt.where(AutomationStep.block_id.in_(block_ids))
    rows = (await db.execute(stmt)).all()

    seen: dict[UUID, set[UUID]] = {}
    names_by_block: dict[UUID, list[str]] = {}
    for block_id, automation_id, display_name in rows:
        automation_ids_seen = seen.setdefault(block_id, set())
        if automation_id in automation_ids_seen:
            continue
        automation_ids_seen.add(automation_id)
        names_by_block.setdefault(block_id, []).append(display_name)
    return names_by_block


async def list_automation_blocks(actor: Actor) -> list[BlockResponse]:
    """List ALL automation blocks (enabled and disabled), ordered by (kind, display_name).

    ``actor`` is unused (admin-wide read, no per-actor scoping) — kept for
    signature consistency with the rest of the service layer.
    """
    async with session() as db:
        result = await db.execute(
            select(AutomationBlock)
            # The generic personal-skill system block is not admin content.
            .where(AutomationBlock.id != PERSONAL_SKILL_BLOCK_ID)
            .order_by(AutomationBlock.kind, AutomationBlock.display_name)
        )
        blocks = result.scalars().all()
        usage = await _usage_by_block(db)
        return [block_to_response(b, used_in_names=usage.get(b.id)) for b in blocks]


async def get_automation_block(actor: Actor, block_id: UUID) -> BlockResponse:
    """Return a single block by id.

    Raises ``NotFoundError`` if no block with ``block_id`` exists — never
    ``HTTPException``; the REST caller translates that into a 404.
    """
    async with session() as db:
        block = await db.get(AutomationBlock, block_id)
        if block is None or block.id == PERSONAL_SKILL_BLOCK_ID:
            raise NotFoundError("Automation block not found.")
        usage = await _usage_by_block(db, [block_id])
        return block_to_response(block, used_in_names=usage.get(block_id))


# ---------------------------------------------------------------------------
# Write operations
# ---------------------------------------------------------------------------


async def _validate_required_skill(skill_id: UUID, db: AsyncSession) -> None:
    """Raise ``ValidationError`` (HTTP 400, matching the pre-refactor code)
    unless ``skill_id`` references a known ``skills`` row."""
    skill = await db.get(Skill, skill_id)
    # A personal skill reads as unknown: an admin block can
    # never pin one.
    if skill is None or skill.owner_user_id is not None:
        raise ValidationError(
            f"required_skill_id {skill_id} does not reference a known skill.",
            status_code=400,
        )


async def _validate_source_skill(skill_id: UUID, db: AsyncSession) -> None:
    """Raise ``ValidationError`` (HTTP 400) unless ``skill_id`` references a
    known ``skills`` row. Mirrors ``_validate_required_skill`` — a distinct
    column with a distinct meaning (this is what the
    RUNNER dispatches, not the picker-visibility gate), so a distinct check,
    not a shared one."""
    skill = await db.get(Skill, skill_id)
    if skill is None or skill.owner_user_id is not None:
        raise ValidationError(
            f"source_skill_id {skill_id} does not reference a known skill.",
            status_code=400,
        )


async def create_automation_block(actor: Actor, body: BlockCreate) -> BlockResponse:
    """Create a new automation block, write its audit row, and return it.

    ``body`` (``backend.schemas.automations.BlockCreate``) is already
    validated at the Pydantic layer — ``kind``/``max_autonomy`` enum
    membership, the (kind, subtype) pair, and any subtype-specific config
    shape (webhook trigger / chat delivery / webhook delivery) are all
    enforced by ``BlockCreate`` itself before this function is ever called,
    since none of that needs DB access. The only validation left to do here
    is DB-dependent: ``required_skill_id`` must reference an existing skill
    (raises ``ValidationError``, HTTP 400 — mirrors the pre-refactor
    handler exactly, unlike the 422s above).

    ``config``, ``parameter_schema``, and ``caps`` default to ``{}`` when
    not supplied on ``body``.
    """
    async with session() as db:
        if body.required_skill_id is not None:
            await _validate_required_skill(body.required_skill_id, db)
        if body.source_skill_id is not None:
            await _validate_source_skill(body.source_skill_id, db)

        block = AutomationBlock(
            kind=body.kind,
            subtype=body.subtype,
            display_name=body.display_name,
            description=body.description,
            config=body.config or {},
            parameter_schema=body.parameter_schema or {},
            max_autonomy=body.max_autonomy,
            caps=body.caps or {},
            enabled=body.enabled,
            required_skill_id=body.required_skill_id,
            source=body.source,
            source_skill_id=body.source_skill_id,
        )
        db.add(block)
        await db.commit()
        await db.refresh(block)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.AUTOMATION_BLOCK_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "block_id": str(block.id),
                "kind": block.kind,
                "subtype": block.subtype,
                "display_name": block.display_name,
            },
            tables_written=["automation_blocks"],
        )
        return block_to_response(block)


async def update_automation_block(
    actor: Actor, block_id: UUID, patch: BlockUpdate
) -> BlockResponse:
    """Partially update an automation block, write its audit row, and return it.

    Only fields present on ``patch`` are applied (``exclude_unset``).
    ``kind``/``max_autonomy`` enum membership is already validated at the
    Pydantic layer (``BlockUpdate``'s field validators).

    Unlike create, the (kind, subtype) pair and subtype-specific config
    shape must be validated against the EFFECTIVE value — the patch merged
    onto the block's current row — which needs the fetched row and so
    cannot happen at the Pydantic layer. Raises ``ValidationError`` (HTTP
    422) for an invalid effective pair/config, or (HTTP 400) for a
    ``required_skill_id`` that doesn't reference a known skill. Raises
    ``NotFoundError`` (HTTP 404) if ``block_id`` doesn't exist.
    """
    async with session() as db:
        block = await db.get(AutomationBlock, block_id)
        if block is None or block.id == PERSONAL_SKILL_BLOCK_ID:
            raise NotFoundError("Automation block not found.")

        data = patch.model_dump(exclude_unset=True)

        # Validate the EFFECTIVE (kind, subtype) pair — i.e. after applying
        # whichever of the two fields this patch actually touches, layered onto
        # the block's current values. Untouched fields are guaranteed already
        # valid (the row satisfies the DB CHECK), so this is a no-op when neither
        # is patched, and catches e.g. patching only `subtype` to a value invalid
        # for the block's existing `kind` (or vice versa).
        effective_kind = data.get("kind", block.kind)
        effective_subtype = data.get("subtype", block.subtype)
        try:
            validate_kind_subtype_pair(effective_kind, effective_subtype)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        if is_webhook_trigger(effective_kind, effective_subtype):
            effective_config = data.get("config", block.config)
            try:
                validate_webhook_config(effective_config)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        if is_chat_delivery(effective_kind, effective_subtype):
            effective_config = data.get("config", block.config)
            try:
                validate_chat_delivery_config(effective_config)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        if is_webhook_delivery(effective_kind, effective_subtype):
            effective_config = data.get("config", block.config)
            try:
                validate_webhook_delivery_config(effective_config)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        # Validate the EFFECTIVE (source, source_skill_id) pairing against the
        # EFFECTIVE (kind, subtype) — same discipline as the pair check above:
        # a patch touching only one of the two fields must still be checked
        # against what the row will actually look like afterwards (e.g.
        # patching subtype away from ai_step on a block that still carries a
        # source; or patching source without also clearing source_skill_id).
        effective_source = data.get("source", block.source)
        effective_source_skill_id = data.get("source_skill_id", block.source_skill_id)
        try:
            validate_ai_step_source_pairing(
                effective_kind, effective_subtype, effective_source, effective_source_skill_id
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        # Validate required_skill_id when it is being set to a non-null value.
        if "required_skill_id" in data and data["required_skill_id"] is not None:
            await _validate_required_skill(data["required_skill_id"], db)

        # Validate source_skill_id when it is being set to a non-null value.
        if "source_skill_id" in data and data["source_skill_id"] is not None:
            await _validate_source_skill(data["source_skill_id"], db)

        # A change to what the block DOES (its prompt/config, skill, kind or subtype)
        # ends the tool approvals of every step using it; a rename or description edit does not.
        behaviour_changed = any(
            key in data and data[key] != getattr(block, key)
            for key in ("config", "source", "source_skill_id", "kind", "subtype")
        )

        for key, value in data.items():
            setattr(block, key, value)

        block.updated_at = datetime.now(UTC)
        await db.flush()
        cleared = await approval_sync.clear_for_block(db, block_id) if behaviour_changed else []
        await db.commit()
        await db.refresh(block)
        approval_sync.audit(cleared, reason=approval_sync.REASON_BLOCK_EDITED)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.AUTOMATION_BLOCK_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"block_id": str(block_id), "changes": data},
            tables_written=["automation_blocks"],
        )
        usage = await _usage_by_block(db, [block_id])
        return block_to_response(block, used_in_names=usage.get(block_id))


async def delete_automation_block(actor: Actor, block_id: UUID) -> None:
    """Delete an automation block and write its audit row.

    Raises ``NotFoundError`` (HTTP 404) when the block does not exist.
    Raises ``ConflictError`` (HTTP 409) when the block is referenced by one
    or more ``automation_steps`` rows (``ON DELETE RESTRICT``) — the caller
    must delete or reassign those steps first. This pre-check prevents the
    DB from raising an ``IntegrityError``.
    """
    async with session() as db:
        block = await db.get(AutomationBlock, block_id)
        if block is None or block.id == PERSONAL_SKILL_BLOCK_ID:
            raise NotFoundError("Automation block not found.")

        # Guard: refuse deletion if any automation_step references this block.
        step_count_result = await db.execute(
            select(func.count())
            .select_from(AutomationStep)
            .where(AutomationStep.block_id == block_id)
        )
        step_count = step_count_result.scalar_one()
        if step_count > 0:
            raise ConflictError(
                f"Block is referenced by {step_count} automation step(s); "
                "delete or reassign those steps before deleting this block."
            )

        display_name = block.display_name
        await db.delete(block)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.AUTOMATION_BLOCK_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "block_id": str(block_id),
                "display_name": display_name,
            },
            tables_written=["automation_blocks"],
        )
