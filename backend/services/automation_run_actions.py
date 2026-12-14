"""↻ Retry and Continue of a failed automation run — the
user-facing half: what a run offers, and the plan a Retry or Continue starts a
new run with. The state itself is written by the engine
(``backend.services._automations_run_state``) when a run fails with a
retryable code, and kept encrypted for seven days.

**Rules:**

- Only the automation's OWNER may press either (``load_own_instance`` — the
  same scoping as Run now; anyone else gets 404).
- A run offers **Retry** while its stored state exists (a failed run with a
  retryable ``error_code`` — ``ERROR_CODE_RETRYABLE`` — from the last 7
  days). A Retry runs the automation as it is NOW with the run's original
  input (a webhook request comes from the store).
- A run offers **Continue** when, besides, the failed top-level AI step made
  at least one tool call (its stored ``ResumeState``) and the automation's
  graph — or the blueprint instance's — still hashes to the one the run
  executed (``graph_fingerprint``). After an edit only Retry shows.
- ``wrote`` / ``wrote_tools`` — the run already made a write (a delivery, a
  mutating tool): the client asks "This run already ran … — retry anyway?"
  before a Retry. Continue repeats nothing, so asks nothing.

Refusals are ``ConflictError`` with a structured ``detail``
``{"code": ..., "message": ...}`` (HTTP 409): ``rerun_not_allowed`` (not a
failed run, or no stored state), ``rerun_expired`` (older than the retention
window — the reaper purged it), ``rerun_graph_edited`` (Continue after an
edit), ``rerun_state_unreadable``. A run already going on the instance is the
start's own 409.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from backend.agents.resume import ResumeStateError
from backend.automations.rerun import RERUN_CONTINUE, RERUN_RETRY, RerunPlan
from backend.constants import AUTOMATION_RUN_STATE_RETENTION_DAYS, error_retryable
from backend.db.constants import AutomationRunStatus
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
    AutomationRunState,
)
from backend.db.models.conversations import MessageAttachment
from backend.services._automations_engine import (
    load_automation_edges,
    load_automation_paths,
    load_instance_steps_by_step_id,
    load_run_graph_steps,
    run_persona_for_blueprint,
)
from backend.services._automations_run_state import (
    OpenedRunState,
    get_run_state,
    get_run_states,
    graph_fingerprint,
    open_run_state,
    read_write_labels,
)
from backend.services._automations_shared import load_own_instance
from backend.services._session import session
from backend.services.errors import ConflictError, NotFoundError

logger = logging.getLogger(__name__)

RERUN_NOT_ALLOWED = "rerun_not_allowed"
RERUN_EXPIRED = "rerun_expired"
RERUN_GRAPH_EDITED = "rerun_graph_edited"
RERUN_STATE_UNREADABLE = "rerun_state_unreadable"

_NOT_FAILED = (AutomationRunStatus.RUNNING.value, AutomationRunStatus.SUCCESS.value)


@dataclass(frozen=True)
class RunActions:
    """What the client may offer on one failed run."""

    can_retry: bool = False
    can_continue: bool = False
    wrote: bool = False
    wrote_tools: list[str] = field(default_factory=list)


NO_ACTIONS = RunActions()


async def _current_fingerprint(db, instance: AutomationInstance) -> str:
    """The hash of the graph *instance* would run now (its blueprint's steps,
    edges and paths, and the instance's own overlay)."""
    blueprint_id = instance.blueprint_id
    steps = await load_run_graph_steps(db, blueprint_id)
    edges = await load_automation_edges(db, blueprint_id)
    paths = await load_automation_paths(db, blueprint_id)
    overlay = await load_instance_steps_by_step_id(db, instance.id)
    return graph_fingerprint(steps, edges, paths, overlay)


async def _current_persona_id(db, instance: AutomationInstance) -> UUID | None:
    """The persona the instance's AI steps would run as now: an admin
    blueprint's run persona (the one through which the owner reaches it), else
    the employee's own automation's persona."""
    blueprint = await db.get(Automation, instance.blueprint_id)
    if blueprint is None:
        return None
    if blueprint.user_id is None:
        found = await run_persona_for_blueprint(db, blueprint.id, instance.user_id)
        return found[0] if found else None
    return blueprint.persona_id


def _actions_of(
    run: AutomationRun,
    state: AutomationRunState | None,
    *,
    current_fingerprint: str | None,
    current_persona_id: UUID | None,
    wrote_tools: list[str],
) -> RunActions:
    if state is None or run.status in _NOT_FAILED:
        return NO_ACTIONS
    if run.error_code is None or not error_retryable(run.error_code):
        return NO_ACTIONS
    can_continue = (
        state.failed_step is not None
        and state.step_outputs is not None
        and current_fingerprint is not None
        and state.graph_fingerprint == current_fingerprint
        # The failed step would now run as another
        # persona, so its stored calls cannot be carried on.
        and state.failed_persona_id is not None
        and state.failed_persona_id == current_persona_id
    )
    return RunActions(
        can_retry=True,
        can_continue=can_continue,
        wrote=state.wrote,
        wrote_tools=wrote_tools,
    )


async def actions_for_runs(
    db, instance: AutomationInstance, runs: list[AutomationRun]
) -> dict[UUID, RunActions]:
    """The actions each failed run of *instance* offers, batched: one read of
    the states, and one graph load only when some run could Continue. The
    write labels are decrypted only for runs that wrote."""
    states = await get_run_states(db, [r.id for r in runs])
    if not states:
        return {}
    fingerprint: str | None = None
    persona_id: UUID | None = None
    if any(s.failed_step is not None for s in states.values()):
        fingerprint = await _current_fingerprint(db, instance)
        persona_id = await _current_persona_id(db, instance)
    out: dict[UUID, RunActions] = {}
    for run in runs:
        state = states.get(run.id)
        if state is None:
            continue
        labels = await read_write_labels(db, state, instance.user_id) if state.wrote else []
        out[run.id] = _actions_of(
            run,
            state,
            current_fingerprint=fingerprint,
            current_persona_id=persona_id,
            wrote_tools=labels,
        )
    return out


async def actions_for_thread_runs(
    db, user_id: UUID, conversation_id: UUID, run_ids: list[UUID]
) -> dict[UUID, tuple[UUID, RunActions]]:
    """For a delivery thread's messages: ``{run_id: (automation_id, actions)}``
    of the failed runs among *run_ids* that DELIVERED to *conversation_id* and
    that *user_id* owns. Runs of the monitoring thread are not offered here."""
    if not run_ids:
        return {}
    rows = (
        await db.execute(
            select(AutomationRun, AutomationInstance)
            .join(AutomationInstance, AutomationInstance.id == AutomationRun.instance_id)
            .join(AutomationRunDelivery, AutomationRunDelivery.run_id == AutomationRun.id)
            .where(
                AutomationRun.id.in_(run_ids),
                AutomationInstance.user_id == user_id,
                AutomationRunDelivery.conversation_id == conversation_id,
                AutomationRun.status.not_in(_NOT_FAILED),
            )
        )
    ).all()
    out: dict[UUID, tuple[UUID, RunActions]] = {}
    by_instance: dict[UUID, tuple[AutomationInstance, list[AutomationRun]]] = {}
    for run, instance in rows:
        by_instance.setdefault(instance.id, (instance, []))[1].append(run)
    for instance, runs in by_instance.values():
        for run_id, actions in (await actions_for_runs(db, instance, runs)).items():
            if actions.can_retry:
                out[run_id] = (instance.blueprint_id, actions)
    return out


def _refuse(code: str, message: str) -> ConflictError:
    return ConflictError(message, detail={"code": code, "message": message})


async def plan_rerun(user_id: UUID, automation_id: UUID, run_id: UUID, kind: str) -> RerunPlan:
    """Check that *kind* (``retry`` | ``continue``) of *run_id* is allowed for
    *user_id* now and build the plan its new run starts with. Raises
    ``NotFoundError`` (not the caller's automation or run) or ``ConflictError``
    with a structured detail (module docstring)."""
    async with session() as db:
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise NotFoundError("Automation not found.")
        run = (
            await db.execute(
                select(AutomationRun).where(
                    AutomationRun.id == run_id, AutomationRun.instance_id == instance.id
                )
            )
        ).scalar_one_or_none()
        if run is None:
            raise NotFoundError("Run not found.")
        if run.status in _NOT_FAILED:
            raise _refuse(RERUN_NOT_ALLOWED, "Only a failed run can be retried or continued.")
        state = await get_run_state(db, run.id)
        if state is None:
            stale = run.finished_at is not None and datetime.now(UTC) - run.finished_at > timedelta(
                days=AUTOMATION_RUN_STATE_RETENTION_DAYS
            )
            if stale:
                raise _refuse(
                    RERUN_EXPIRED,
                    f"This run is more than {AUTOMATION_RUN_STATE_RETENTION_DAYS} days old, "
                    "so it can no longer be retried or continued.",
                )
            raise _refuse(RERUN_NOT_ALLOWED, "This run cannot be retried or continued.")
        if run.error_code is None or not error_retryable(run.error_code):
            raise _refuse(RERUN_NOT_ALLOWED, "This run cannot be retried or continued.")

        if kind == RERUN_CONTINUE:
            if state.failed_step is None or state.step_outputs is None:
                raise _refuse(
                    RERUN_NOT_ALLOWED,
                    "This run made no tool call to continue from — use Retry.",
                )
            if state.graph_fingerprint != await _current_fingerprint(db, instance):
                raise _refuse(
                    RERUN_GRAPH_EDITED,
                    "The automation was edited since this run, so it can only be retried.",
                )
            if (
                state.failed_persona_id is None
                or state.failed_persona_id != await _current_persona_id(db, instance)
            ):
                raise _refuse(
                    RERUN_NOT_ALLOWED,
                    "The persona this step now runs as is not the one that made its tool "
                    "calls, so it can only be retried.",
                )

        try:
            opened: OpenedRunState = await open_run_state(db, state, user_id)
        except ResumeStateError as exc:
            logger.warning("Unreadable state of automation run %s: %s", run.id, exc)
            raise _refuse(
                RERUN_STATE_UNREADABLE, "The stored state of this run cannot be read."
            ) from exc

        # The root trigger step, unless it is gone (the graph was edited): the
        # run then resolves it implicitly, like Run now.
        trigger_step_id = state.trigger_step_id
        if trigger_step_id is not None:
            steps = await load_run_graph_steps(db, instance.blueprint_id)
            if all(s.id != trigger_step_id for s in steps):
                trigger_step_id = None

        if kind == RERUN_RETRY:
            return RerunPlan(
                kind=RERUN_RETRY,
                source_run_id=run.id,
                instance_id=instance.id,
                trigger=run.trigger,
                trigger_step_id=trigger_step_id,
                extra_context=opened.input_context,
            )
        assert opened.outputs is not None and opened.resume is not None
        # Files the finished steps delivered are re-registered from their
        # stored attachment rows; one that is gone cannot be carried on.
        if opened.files:
            wanted = {i for i, _ in opened.files}
            present = set(
                (
                    await db.execute(
                        select(MessageAttachment.id).where(MessageAttachment.id.in_(wanted))
                    )
                )
                .scalars()
                .all()
            )
            if present != wanted:
                raise _refuse(
                    RERUN_NOT_ALLOWED,
                    "A file an earlier step produced is no longer available, so it can only "
                    "be retried.",
                )
        return RerunPlan(
            kind=RERUN_CONTINUE,
            source_run_id=run.id,
            instance_id=instance.id,
            trigger=run.trigger,
            trigger_step_id=trigger_step_id,
            extra_context=opened.input_context,
            replay_outputs=opened.outputs,
            prior_writes=tuple(await read_write_labels(db, state, user_id)),
            graph_fingerprint=state.graph_fingerprint,
            replay_files=opened.files,
            resume_step_id=opened.failed_step_id,
            resume=opened.resume,
        )
