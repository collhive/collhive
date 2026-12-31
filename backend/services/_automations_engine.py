"""Query helpers for the automations ENGINE.

Private to the engine's own three modules — ``backend/automations/
scheduler.py`` (the claim loop), ``backend/automations/runner.py`` (root
resolution + delivery), and ``backend/automations/graph_runner.py`` (the DAG
executor) — plus ``backend/automations/manual_run.py``. Every function here
takes the CALLER's already-open ``db`` session and never opens one of its
own — this is the load-bearing difference from an ordinary service (see
``docs/claude-roles/CLAUDE-CODER.md``'s "All database access goes through backend/services/"):
these call sites hold their session across a claim transaction, a
session-level PG advisory lock (``backend.services._automations_lock``), and
a run's several commits. Moving a query's SQL text to live under
``backend/services/`` does not change which connection or transaction it
runs on: that is decided entirely by which ``db`` object the caller passes
in, never by which file defines the function — this relocation is therefore
connection-preserving by construction. Mirrors
``backend/services/_automations_shared.py``'s established shape (private,
``db``-taking, no session ownership) for the user-facing automations
services — same pattern, different domain.

⚠️ What this module's relocation does NOT fix: "the caller
holds one ``db`` session across the whole run" is not the same claim as "the
caller holds one Postgres CONNECTION across the whole run" — a SQLAlchemy
``AsyncSession`` can check its connection back into the pool at every
``commit()`` and pick up a different one on the next statement. The advisory
lock in ``backend.services._automations_lock`` is scoped to the connection,
not the session, so it can silently strand on an earlier connection while
the session (and this module's helpers, correctly, on whichever connection
the session currently holds) carries on regardless — see that module's
"KNOWN GAP" section for the full mechanism and the tracked fix.
That gap is orthogonal to this module's own correctness: every helper here
still runs on exactly the connection its caller's session currently holds,
which is all a plain query-relocation can promise.

Do NOT add a function here that opens its own session (``async with
backend.services._session.session() as db: ...``) — that is a DIFFERENT
connection from the one the engine is holding, and using it for anything
inside a claim/lock/run transaction would silently break the invariants
above (making the gap strictly worse, not better). If you have a read
that is genuinely independent of the caller's transaction, it belongs in a
real (session-owning) service instead.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import event, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import selectinload

from backend.constants import AUTOMATION_SCHEDULER_BATCH
from backend.db.constants import AutomationRunStatus, AutomationStatus, StepRole
from backend.db.models.automations import (
    Automation,
    AutomationDeliveryWebhook,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationPath,
    AutomationRun,
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.configuration import Skill
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation
from backend.rbac.enforce import get_connected_personas
from backend.services._persona_scope import (
    blueprint_run_persona,
    blueprints_offered_to,
    persona_reach,
)
from backend.telemetry.writer import track_background_write

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def claim_due_instance_trigger_steps(
    db: AsyncSession, now: datetime, limit: int = AUTOMATION_SCHEDULER_BATCH
) -> list[AutomationInstanceStep]:
    """Claim up to *limit* due TRIGGER steps via ``FOR UPDATE SKIP LOCKED``
    (multi-worker safe — see ``backend/automations/scheduler.py``'s module
    docstring, "Claim grain"/"Multi-worker safety") — the
    claim grain is now ``automation_instance_steps`` (one row per (instance,
    step)), not the blueprint's own ``automation_steps`` (superseded by the
    reference model). The row lock is scoped to
    ``AutomationInstanceStep`` only (``of=AutomationInstanceStep``) so it
    never contends with ``backend.services._automations_lock``'s advisory
    lock model. Caller (the scheduler) owns the transaction this lock lives
    in — it is released on the caller's first commit, which is exactly why
    the advisory lock exists for anything longer-lived than that.

    Eager-loads ``.step`` (the blueprint's own ``AutomationStep`` — role,
    params, block) and ``.instance`` (for the lock key + owner resolution)
    via ``selectinload`` — both are read by every caller of this function
    immediately after claiming, and neither participates in the row lock
    itself (``of=`` scopes only the lock, not the load options).

    **No ``Automation.user_id.is_not(None)`` predicate here (removed; previously added for a
    different reason, see below).** The claim JOINS through
    ``automation_instances``, whose own ``user_id`` is ``NOT NULL`` by
    construction (``AutomationInstance.user_id`` has no nullable column and
    is always a real user who called ``enable_blueprint`` — see
    ``backend/services/automation_blueprints.py``) — an instance existing
    at all already proves a real owner claimed it, regardless of whether
    the BLUEPRINT it was enabled from has its own owner (a private
    blueprint, ``user_id`` NOT NULL) or is a shared admin blueprint
    (``user_id IS NULL``). Filtering on the blueprint's own
    ``user_id`` was therefore never a correctness requirement — it was a
    correctness BUG once ``enable_blueprint`` shipped: a shared
    blueprint's instance has a real owning user on ITS OWN row, but the
    predicate filtered on the BLUEPRINT's `user_id` (always NULL for a
    shared blueprint) and excluded it from the claim forever, silently
    making every enabled shared blueprint permanently unrunnable by the
    scheduler. The original motivation — "nothing writes a NULL-owner
    blueprint's instance yet, so a due trigger step on one must never be
    claimed" — is still true in effect, but for the RIGHT reason: no
    instance means nothing for the join to match, not a blueprint-level
    filter that would have also excluded the RIGHT case once one existed.
    ``test_claim_excludes_null_owner_blueprint_trigger_step``
    still passes unchanged after this removal — a NULL-owner blueprint with
    no instance is unclaimable by construction (the join finds nothing),
    exactly as documented there.

    ``AutomationInstance.enabled``/``.status`` (not the blueprint's own,
    now-superseded columns — see ``Automation``'s docstring) are the live
    gate: a claimed instance step's OWNING INSTANCE must be enabled and
    active for the step to be due, mirroring the legacy query's
    ``Automation.enabled``/``.status`` filter one level down.
    """
    result = await db.execute(
        select(AutomationInstanceStep)
        .join(AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id)
        .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
        .join(User, User.id == AutomationInstance.user_id)
        .where(
            AutomationStep.role == StepRole.TRIGGER,
            AutomationInstanceStep.next_run_at.is_not(None),
            AutomationInstanceStep.next_run_at <= now,
            # An automation runs only while its owner is active. A deactivated
            # owner's due steps are left untouched here; reactivation moves them
            # to their next slot (``skip_missed_trigger_steps``).
            User.active == True,  # noqa: E712
            AutomationInstance.enabled == True,  # noqa: E712
            AutomationInstance.status == AutomationStatus.ACTIVE,
        )
        .order_by(AutomationInstanceStep.next_run_at)
        .limit(limit)
        .with_for_update(skip_locked=True, of=AutomationInstanceStep)
        .options(
            selectinload(AutomationInstanceStep.step),
            selectinload(AutomationInstanceStep.instance),
        )
    )
    return list(result.scalars().all())


async def skip_missed_trigger_steps(db: AsyncSession, user_id: UUID, now: datetime) -> int:
    """Move every trigger step of *user_id*'s automations that came due while the
    owner was deactivated on to its next scheduled slot, and return how many moved.

    The claim query never claims a deactivated owner's step, so its ``next_run_at``
    stays in the past; left alone, the first tick after reactivation would run it
    once for the missed slot. Missed slots are skipped instead (maintainer decision):
    the next slot is computed from *now*, the same way a run's own recompute does.
    The caller commits. Steps that are not yet due, or event-driven, are untouched.
    """
    # Lazy: the scheduler imports this module.
    from backend.automations.graph_runner import effective_trigger_params
    from backend.automations.scheduler import _compute_next_run_at

    rows = (
        await db.execute(
            select(AutomationInstanceStep, AutomationStep)
            .join(AutomationInstance, AutomationInstance.id == AutomationInstanceStep.instance_id)
            .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
            .where(
                AutomationStep.role == StepRole.TRIGGER,
                AutomationInstance.user_id == user_id,
                AutomationInstanceStep.next_run_at.is_not(None),
                AutomationInstanceStep.next_run_at <= now,
            )
        )
    ).all()
    moved = 0
    for inst_step, step in rows:
        await db.refresh(step, attribute_names=["block"])
        caps = step.block.caps if step.block else {}
        next_run = _compute_next_run_at(
            effective_trigger_params(step.params, inst_step.params),
            caps or {},
            from_time=now,
            log_context=f"instance {inst_step.instance_id} trigger step {step.id}",
        )
        # An unusable schedule (no next slot) is cleared rather than left due.
        inst_step.next_run_at = next_run
        if next_run is not None:
            moved += 1
    return moved


async def activate_user_skipping_missed_slots(db: AsyncSession, user: User) -> bool:
    """Make *user* active; when they were inactive, skip the schedule slots that came
    due meanwhile (``skip_missed_trigger_steps``). Returns whether they were inactive.
    Every path that reactivates an account goes through here, so none runs a missed
    slot once on return. An already-active user is left alone: their due steps are
    only waiting for the next scheduler tick. The caller commits."""
    if user.active:
        return False
    user.active = True
    await skip_missed_trigger_steps(db, user.id, datetime.now(UTC))
    return True


async def get_automation_by_id(db: AsyncSession, automation_id: UUID) -> Automation | None:
    """Plain ``db.get`` lookup — no ownership/existence enforcement (unlike
    ``backend.services._automations_shared.load_automation_owned_by``, the
    user-facing REST equivalent). Used by the scheduler's per-step loop and
    by ``manual_run.py``'s detached background task, both of which handle a
    ``None`` result themselves (log + skip)."""
    return await db.get(Automation, automation_id)


async def get_user_by_id(db: AsyncSession, user_id: UUID) -> User | None:
    """``db.get`` lookup for an automation's owner, read fresh from the database: a run
    entry checks ``active`` on it, and a session that already holds the user (one
    scheduler batch) must not answer from a stale copy."""
    return await db.get(User, user_id, populate_existing=True)


async def load_automation_steps(db: AsyncSession, automation_id: UUID) -> list[AutomationStep]:
    """Every step of *automation_id*, unordered, WITHOUT eager-loading
    ``.block`` — feeds ``runner.run_automation``'s root resolution and
    structural check, neither of which reads a step's block."""
    result = await db.execute(
        select(AutomationStep).where(AutomationStep.automation_id == automation_id)
    )
    return list(result.scalars().all())


async def automation_has_edges(db: AsyncSession, automation_id: UUID) -> bool:
    """True iff *automation_id* has at least one ``automation_edges`` row —
    the structural check (``runner.run_automation``)."""
    result = await db.execute(
        select(AutomationEdge.id).where(AutomationEdge.automation_id == automation_id).limit(1)
    )
    return result.first() is not None


async def get_conversation_by_id(
    db: AsyncSession, conversation_id: UUID | None
) -> Conversation | None:
    """Plain ``db.get`` lookup, tolerating ``None`` (the "not resolved yet"
    case both of ``runner.py``'s get-or-create helpers pass through)."""
    if conversation_id is None:
        return None
    return await db.get(Conversation, conversation_id)


async def get_delivery_webhook_legacy(
    db: AsyncSession, automation_id: UUID
) -> AutomationDeliveryWebhook | None:
    """Legacy fallback (pre-migration-0076 rows with ``step_id IS NULL``) —
    ``runner._deliver_webhook``'s secondary ( its only
    remaining) fallback lookup, behind the primary (instance, step)-keyed
    ``get_delivery_webhook_by_instance_step``. See that function's
    docstring for why this is restricted to ``step_id IS NULL``.

    The middle, step-only fallback tier (``get_delivery_webhook_by_step``)
    that used to sit between the two was DELETED in migration 0095 — ``step_id`` stopped being
    globally unique (the
    real key is now ``(instance_id, step_id)``), so a bare ``step_id``
    lookup could raise ``MultipleResultsFound`` the moment two instances of
    a shared blueprint both hold a delivery-webhook row for the "same"
    step_id, which is now a normal, expected shape rather than a bug.
    """
    result = await db.execute(
        select(AutomationDeliveryWebhook).where(
            AutomationDeliveryWebhook.automation_id == automation_id,
            AutomationDeliveryWebhook.step_id.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def load_run_graph_steps(db: AsyncSession, automation_id: UUID) -> list[AutomationStep]:
    """Every step of *automation_id*, eager-loading ``.block`` — feeds
    ``graph_runner.run_graph``'s dispatch (every step's block is read during
    the walk). A DIFFERENT query from ``load_automation_steps`` above
    (that one deliberately skips the eager load — it never reads
    ``.block``); kept as two functions rather than one shared one so
    neither caller's query shape/cost changes."""
    result = await db.execute(
        select(AutomationStep)
        .where(AutomationStep.automation_id == automation_id)
        .options(selectinload(AutomationStep.block))
    )
    return list(result.scalars().all())


async def load_automation_edges(db: AsyncSession, automation_id: UUID) -> list[AutomationEdge]:
    """Every ``automation_edges`` row for *automation_id* — feeds
    ``graph_runner.run_graph``'s reachability/topological-sort pass."""
    result = await db.execute(
        select(AutomationEdge).where(AutomationEdge.automation_id == automation_id)
    )
    return list(result.scalars().all())


async def load_automation_paths(db: AsyncSession, automation_id: UUID) -> list[AutomationPath]:
    """Every ``automation_paths`` row for *automation_id*, ordered by
    ``(created_at, id)`` for stable iteration — the caller
    (``graph_runner.run_graph``) groups these by ``condition_step_id`` itself
    (a plain attribute read, needing no further import here)."""
    result = await db.execute(
        select(AutomationPath)
        .where(AutomationPath.automation_id == automation_id)
        .order_by(AutomationPath.created_at, AutomationPath.id)
    )
    return list(result.scalars().all())


# --- instance-scoped engine helpers ---------------------------
#
# Everything below — the engine runs on
# ``AutomationInstance``/``AutomationInstanceStep`` (the reference model,
# migration 0090) rather than the blueprint's own (now write-through-only)
# columns. See ``backend/automations/runner.py`` and ``graph_runner.py``'s
# module docstrings for how these are used.


async def load_instance_for_blueprint(
    db: AsyncSession, blueprint_id: UUID
) -> AutomationInstance | None:
    """The (today, always exactly one) instance of *blueprint_id* — the
    private-blueprint shape every reachable automation has (no admin
    blueprint-authoring surface exists yet, so a blueprint can only be
    enabled by its own owner). ``.limit(1)`` rather than ``scalar_one``: a
    future blueprint shared by N users would have N
    instances, and this helper's callers (the scheduler's per-automation
    fallback resolution, ``manual_run.py``, the inbound webhook path) all
    pre-date that shape and are documented as private-blueprint-only — see
    each caller's own docstring for why picking an arbitrary one is safe
    *today* and what a later slice must change.
    """
    result = await db.execute(
        select(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint_id).limit(1)
    )
    return result.scalars().first()


async def get_instance_by_id(db: AsyncSession, instance_id: UUID) -> AutomationInstance | None:
    """Plain ``db.get`` lookup for an ``automation_instances`` row."""
    return await db.get(AutomationInstance, instance_id)


async def get_instance_status_and_error(
    db: AsyncSession, instance_id: UUID
) -> tuple[str, str | None] | None:
    """The stored ``(status, last_error)`` of an instance, or None if it is gone.

    A fresh column read: the run's in-memory instance is stale
    (``expire_on_commit=False``), and a step can pause the instance from
    another session mid-run.
    """
    row = (
        await db.execute(
            select(AutomationInstance.status, AutomationInstance.last_error).where(
                AutomationInstance.id == instance_id
            )
        )
    ).one_or_none()
    return None if row is None else (row.status, row.last_error)


async def load_instance_steps_by_step_id(
    db: AsyncSession, instance_id: UUID
) -> dict[UUID, AutomationInstanceStep]:
    """Every ``automation_instance_steps`` row for *instance_id*, keyed by
    ``step_id`` — feeds ``graph_runner.run_graph``'s effective-params overlay
    (blueprint step ``params`` overlaid by the matching instance-step's own
    ``params``, instance wins key-by-key — see that module's docstring for
    the overlay rule) and the delivery-conversation / scheduler-cursor
    resolution that used to read straight off ``automation_steps``."""
    result = await db.execute(
        select(AutomationInstanceStep).where(AutomationInstanceStep.instance_id == instance_id)
    )
    return {row.step_id: row for row in result.scalars().all()}


async def get_delivery_webhook_by_instance_step(
    db: AsyncSession, instance_id: UUID, step_id: UUID
) -> AutomationDeliveryWebhook | None:
    """The (instance, step)-keyed outbound delivery-webhook sidecar row ("one blueprint enabled by N
    users =
    N minted secrets") — ``runner._deliver_webhook``'s primary lookup. As of
    migration 0095 this is genuinely the ROW's real identity key
    (``UNIQUE(instance_id, step_id)``, replacing the old ``UNIQUE(step_id)``
    alone) rather than a lookup that merely happened to be more specific
    than the step-only fallback that used to sit behind it (since deleted
    — see ``get_delivery_webhook_legacy``'s docstring)."""
    result = await db.execute(
        select(AutomationDeliveryWebhook).where(
            AutomationDeliveryWebhook.instance_id == instance_id,
            AutomationDeliveryWebhook.step_id == step_id,
        )
    )
    return result.scalar_one_or_none()


async def open_automation_run(
    db: AsyncSession,
    *,
    run_id: UUID,
    instance_id: UUID,
    trigger: str,
    retry_of_run_id: UUID | None = None,
    continue_of_run_id: UUID | None = None,
) -> None:
    """Insert a new ``automation_runs`` row, ``status='running'``, and flush
    it — flushed, not committed, so the row
    physically exists in THIS transaction before any message/audit write
    that references *run_id* (``messages.automation_run_id`` is a real FK to
    ``automation_runs.id`` as of migration 0092; Postgres checks a
    non-deferred FK at the referencing statement's flush, not at commit, so
    the referenced row merely needs to have been INSERTed earlier in the
    SAME transaction — it need not already be committed). *run_id* is
    pre-generated by the caller (``graph_runner.run_graph``) and reused,
    unchanged, as the pre-existing per-run message-tagging token
    (``automation_run_id`` — see ``runner.py``'s module docstring) — the two
    were previously unrelated UUIDs they are the SAME value by
    construction, which is what makes the FK meaningful rather than a
    coincidence.
    """
    db.add(
        AutomationRun(
            id=run_id,
            instance_id=instance_id,
            trigger=trigger,
            status=AutomationRunStatus.RUNNING,
            retry_of_run_id=retry_of_run_id,
            continue_of_run_id=continue_of_run_id,
        )
    )
    await db.flush()
    await _announce_run_state(db, run_id, instance_id, AutomationRunStatus.RUNNING.value)


async def _announce_run_state(
    db: AsyncSession, run_id: UUID, instance_id: UUID, status: str
) -> None:
    await announce_run_states(db, [(run_id, instance_id, status)])


def _spawn_run_notification(run_id: UUID, status: str) -> None:
    """Start the run's notification (``push_notifications.notify_automation_run`` decides whether
    this status sends one) without waiting for it."""
    if status == AutomationRunStatus.RUNNING.value:
        return
    from backend.services import push_notifications

    try:
        task = asyncio.get_running_loop().create_task(
            push_notifications.notify_automation_run(run_id, status)
        )
    except RuntimeError:  # pragma: no cover - a commit with no loop (a sync test)
        return
    track_background_write(task)


async def announce_run_states(db: AsyncSession, runs: list[tuple[UUID, UUID, str]]) -> None:
    """Tell each run owner's chat sockets (the user channel) that a run started or
    finished: ``(run_id, instance_id, status)`` each - ids and status only.

    Published AFTER the commit of *db*'s transaction (a SQLAlchemy ``after_commit``
    listener, ``once=True``), so a client that reads on the frame sees the row. A
    rollback does NOT remove the listener: it fires at the NEXT commit of the same
    session, if that session lives on (a session closed after its rollback never
    fires it), so a caller that rolls back and keeps committing on the session
    announces a state that was rolled back. It goes through the process's runner (the frame
    bus, in order, one sequence per stream); a worker process installs a send-only
    bus for it (``backend.bus.start_send_only_bus``). Where no bus exists at all
    nobody is told - the Dashboard then shows the run at its next read."""
    if not runs:
        return
    owners = dict(
        (
            await db.execute(
                select(AutomationInstance.id, AutomationInstance.user_id).where(
                    AutomationInstance.id.in_({instance_id for _r, instance_id, _s in runs})
                )
            )
        ).all()
    )
    from backend.turns import get_turn_runner
    from backend.turns.frames import run_state_frame

    frames = [
        (owners[instance_id], run_state_frame(instance_id, run_id, status))
        for run_id, instance_id, status in runs
        if instance_id in owners
    ]
    if not frames:
        return

    def publish(_session) -> None:
        try:
            runner = get_turn_runner()
            for owner, frame in frames:
                runner.publish_user(owner, frame)
        except Exception:
            logger.debug("automation_run_state not published", exc_info=True)
        # A phone or desktop notification for a run that delivered or failed, from a task of its
        # own once the rows are committed (never delays the run).
        for run_id, _instance_id, status in runs:
            _spawn_run_notification(run_id, status)

    event.listen(db.sync_session, "after_commit", publish, once=True)


async def close_automation_run(
    db: AsyncSession,
    run_id: UUID,
    *,
    instance_id: UUID,
    trigger: str,
    status: str,
    error: str | None,
    token_usage: dict | None,
) -> None:
    """Close out *run_id*'s ``automation_runs`` row: ``status``,
    ``finished_at=now()``, ``error``, ``token_usage``. The caller's own
    subsequent ``db.commit()`` (already happening at every ``run_graph``
    return point, mirroring ``_execute_ai_step``'s own audit-row
    ``finally``) durably persists it — this function deliberately does not
    commit on its own, so it composes with whatever commit the caller was
    already about to do rather than adding a second one.

    ``token_usage`` — the run's aggregated ``{input_tokens, output_tokens,
    requests}`` (see ``GraphRunContext.token_usage`` / ``run_graph``'s
    module docstring for why this is accumulated live during the run rather
    than re-queried from ``audit_tool_calls`` afterwards). ``None`` when the
    run dispatched no ai_step at all (e.g. every branch was pruned, or the
    run failed before any ai_step was reached).

    **Upserts** (``INSERT ... ON CONFLICT (id) DO UPDATE``) rather than a
    plain ``db.get`` + mutate. Why: an
    ``except`` branch in ``run_graph`` now does ``await db.rollback()``
    before calling this, to clear a transaction an IntegrityError raised
    anywhere INSIDE the run may have poisoned (Postgres aborts the whole
    transaction on any statement error, and every subsequent statement then
    raises ``PendingRollbackError`` until a rollback happens). **The
    UPDATE branch is the common one, not the INSERT
    branch**: ``open_automation_run``'s own INSERT is flushed but not
    committed by itself (see its own docstring) — but every ai_step-
    originated failure (the overwhelming majority of runs that ever reach
    an ``except`` branch at all) has, by the time it fails, already called
    ``_execute_ai_step``'s ``persist_user_message`` at least once,
    which commits (see ``_conversations_persistence.py``), durably
    committing the still-open run row along with it — so a subsequent
    rollback in an except branch leaves the row exactly where it is, and
    the ``ON CONFLICT`` branch simply updates it in place, byte-identical
    to the old get-and-mutate. The INSERT-reconstruction branch is the
    UNCOMMON path: it exists for a run that fails before any step ever
    commits anything after ``open_automation_run`` — e.g. a structural
    failure inside ``_run_reachable_subgraph`` before the first ai_step
    dispatch, or a delivery step whose own bookkeeping
    write was rolled back to its savepoint rather than committed. A plain
    ``db.get`` would find nothing on that path and silently no-op (the old
    defensive ``if run is None: return`` branch) — the run would stay
    ``running`` forever and the instance would never be reconsidered,
    exactly the failure mode this fix exists to close. Either way the
    upsert closes the row: the common UPDATE case updates the committed
    row in place; the uncommon INSERT case reconstructs it directly in its
    final, closed state (``started_at`` then reads a few milliseconds
    late — the row's true start time — an acceptable degradation on this
    already-exceptional, already-uncommon path). ``instance_id``/
    ``trigger`` are therefore now required (previously only needed by
    ``open_automation_run``) — the INSERT branch needs them to rebuild a
    full row from scratch.
    """
    insert_stmt = pg_insert(AutomationRun).values(
        id=run_id,
        instance_id=instance_id,
        trigger=trigger,
        status=status,
        error=error,
        token_usage=token_usage,
        finished_at=datetime.now(UTC),
    )
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[AutomationRun.id],
        set_={
            "status": insert_stmt.excluded.status,
            "error": insert_stmt.excluded.error,
            "token_usage": insert_stmt.excluded.token_usage,
            "finished_at": insert_stmt.excluded.finished_at,
        },
    )
    await db.execute(stmt)
    await db.flush()
    await _announce_run_state(db, run_id, instance_id, status)


async def record_cut_off_step(db: AsyncSession, run_id: UUID) -> None:
    """Count one ai_step of *run_id* that ended on the model's output limit
    ``automation_runs.cut_off_steps`` + 1. A plain
     increment, so a run with several cut-off steps counts each; the caller's
     next commit persists it (``close_automation_run``'s upsert never touches
     the column). A run row that is not there yet is left alone."""
    await db.execute(
        update(AutomationRun)
        .where(AutomationRun.id == run_id)
        .values(cut_off_steps=AutomationRun.cut_off_steps + 1)
    )
    await db.flush()


async def insert_automation_run_delivery(
    db: AsyncSession, *, run_id: UUID, step_id: UUID, conversation_id: UUID
) -> None:
    """Record that *run_id* posted a delivery to *conversation_id* via
    *step_id* (backs the sidebar's per-run
    "Deliveries" list, ``backend.services.conversations``). Called for every
    ``delivery/chat`` dispatch (``per_run`` AND ``single`` conversation
    modes) — never for ``delivery/webhook`` (no conversation to record;
    outbound-webhook delivery has no chat thread of its own — see
    ``AutomationRunDelivery``'s docstring).

    **Idempotent and non-fatal**. A
    ``single``-mode ``delivery/chat`` step INSIDE a ``for_each`` loop body
    resolves the SAME (run, step, conversation) triple on every iteration
    (the delivery conversation is get-or-created once per (instance, step)
    then reused — see ``runner.py::_get_or_create_delivery_conversation`` —
    while ``run_id``/``step_id`` are fixed for the whole run) — so a second
    and later iteration's insert would otherwise violate
    ``uq_automation_run_deliveries_run_step_conversation`` and poison the
    WHOLE run's transaction with an IntegrityError (a `PendingRollbackError`
    on every statement after it, including the run's own closing UPDATE).
    ``INSERT ... ON CONFLICT ... DO NOTHING`` makes a repeat insert a silent
    no-op instead — this bookkeeping table only ever needs ONE row per
    (run, step, conversation); see the model's own docstring. Wrapped in a
    SAVEPOINT (``db.begin_nested()``) as belt-and-suspenders: even an
    unanticipated integrity failure here (any constraint OTHER than the one
    the ``ON CONFLICT`` clause targets, e.g. a dangling FK) rolls back only
    this one insert, never the run's own transaction — a bookkeeping write
    must never be able to poison the run that produced it.
    """
    stmt = (
        pg_insert(AutomationRunDelivery)
        .values(run_id=run_id, step_id=step_id, conversation_id=conversation_id)
        .on_conflict_do_nothing(
            index_elements=["run_id", "step_id", "conversation_id"],
        )
    )
    async with db.begin_nested():
        await db.execute(stmt)


async def owner_reaches_blueprint(db: AsyncSession, blueprint_id: UUID, owner_id: UUID) -> bool:
    """True when a persona *owner_id* is connected to and may use offers the
    admin blueprint *blueprint_id* (``persona_automations``) — the run-time
    half of the governing persona link; the listing and the
    enable check read the same predicate (``blueprints_offered_to``).
    Selects a column, never an ORM object, so it is fresh on a long-lived
    scheduler session."""
    result = await db.execute(
        blueprints_offered_to(owner_id).where(PersonaAutomation.automation_id == blueprint_id)
    )
    return result.first() is not None


async def get_pinnable_persona(
    db: AsyncSession, automation_id: UUID, owner_id: UUID
) -> Persona | None:
    """The persona to PIN onto a freshly-created delivery/failure
    conversation for *automation_id* (a BLUEPRINT id), owned by *owner_id*
    — or ``None`` (re-keyed onto persona
    connections; first-in-order pin).

    Chosen among the owner's CONNECTED, enabled personas that offer the
    automation (``persona_automations``): the FIRST of them in the owner's
    persona-picker order (``get_connected_personas`` —
    ``Persona.created_at, Persona.id``, the order ``GET /api/personas``
    lists them) is pinned, so several offering personas no longer leave the
    thread unpinned. A persona the owner is not connected to is never
    pinned: every follow-up turn in the thread would be refused, since a
    conversation's routing set is its selected personas the user can still
    reach (``Supervisor.run``). When none qualifies the thread is left
    with no selection; its follow-up turns are refused until the owner
    picks a persona in it (``PUT /api/conversations/{id}/personas``) or starts a new conversation.
    """
    # An employee's OWN automation belongs to one persona — its
    # delivery thread is pinned to it (when the owner still reaches it).
    own_persona_id = (
        await db.execute(select(Automation.persona_id).where(Automation.id == automation_id))
    ).scalar_one_or_none()
    if own_persona_id is not None:
        for persona in await get_connected_personas(owner_id, db):
            if persona.id == own_persona_id:
                return persona
        return None

    result = await db.execute(
        select(PersonaAutomation.persona_id).where(PersonaAutomation.automation_id == automation_id)
    )
    offering_ids = set(result.scalars().all())
    for persona in await get_connected_personas(owner_id, db):
        if persona.id in offering_ids:
            return persona
    return None


async def automation_has_broken_step(db: AsyncSession, automation_id: UUID) -> bool:
    """True when a personal-skill step of *automation_id* lost its skill.
    A column read, fresh on a long-lived session."""
    result = await db.execute(
        select(AutomationStep.id)
        .where(
            AutomationStep.automation_id == automation_id,
            AutomationStep.personal_skill_deleted.is_(True),
        )
        .limit(1)
    )
    return result.first() is not None


async def own_automation_persona(
    db: AsyncSession, persona_id: UUID, owner_id: UUID
) -> tuple[str, bool] | None:
    """``(name, reachable)`` of an own automation's persona for *owner_id*
    — ``None`` if the persona no longer exists. Columns only,
    fresh on a long-lived scheduler session."""
    return (await persona_reach(db, owner_id, [persona_id])).get(persona_id)


async def run_persona_for_blueprint(
    db: AsyncSession, blueprint_id: UUID, owner_id: UUID
) -> tuple[UUID, str] | None:
    """``(id, name)`` of the persona an instance of *blueprint_id* runs
    under (every admin blueprint) — the first persona, in *owner_id*'s picker order, that offers the
    blueprint among those they are connected to and may use
    (``_persona_scope.blueprint_run_persona``)."""
    return await blueprint_run_persona(db, blueprint_id, owner_id)


async def skill_labels_and_enabled(
    db: AsyncSession, skill_ids: list[UUID]
) -> dict[UUID, tuple[str, bool]]:
    """``{skill_id: (display_name, enabled)}`` — column reads, fresh on a
    long-lived scheduler session; a missing skill is absent."""
    if not skill_ids:
        return {}
    result = await db.execute(
        select(Skill.id, Skill.display_name, Skill.enabled).where(Skill.id.in_(set(skill_ids)))
    )
    return {sid: (name, bool(enabled)) for sid, name, enabled in result.all()}
