"""Reaper for abandoned ``automation_runs`` rows.

``graph_runner.run_graph`` opens an ``automation_runs`` row at
``status='running'`` the moment it knows enough to (owner + root step
resolved) and closes it — status/error/token_usage/``finished_at`` — at
every one of its own return points. A worker killed
mid-run (SIGKILL, OOM, a deploy) never reaches any of those return points,
leaving the row at ``status='running'`` with ``finished_at IS NULL``
forever — the run-history UI would show a dead run as still in flight
indefinitely.

``reap_stale_automation_runs`` (called from ``backend/main.py``'s lifespan,
mirroring ``_oauth_consent_reaper``/``_native_auth_codes_reaper``) is the
periodic backstop: any row still ``running`` older than
``AUTOMATION_RUN_STALE_AFTER_SECONDS`` (``backend/constants.py``) is marked
``error`` with a fixed, generic error text — the reaper has no way to know
what actually happened to the worker that died, so it doesn't guess — and
``finished_at = now()``.

``AUTOMATION_RUN_STALE_AFTER_SECONDS`` (six hours) is a heuristic, not a
derived bound: nothing in the runner enforces an actual wall-clock cap on
how long a healthy run may take (``AUTOMATION_MAX_TOKENS`` only logs a
WARNING per ai_step call; ``LLM_REQUEST_LIMIT`` bounds round-trips per
agent call, not per run), so a long-running ``for_each`` can genuinely
still be executing past this threshold and get closed here as ``error``
while healthy — see that constant's own comment. This is a transient
mismark, not data loss: ``close_automation_run``'s upsert is unconditional,
so the run's real completion — whenever it finishes — overwrites this
row with the correct terminal status regardless of what the reaper wrote
in the meantime.

Deliberately touches ONLY the run row, never the owning
``automation_instance``'s ``status``/``next_run_at``: a stuck RUN says
nothing about whether the INSTANCE's schedule is still healthy — the
scheduler's own ``FOR UPDATE SKIP LOCKED`` claim on the instance already
governs that independently, and re-deriving instance health from a reaped
run here would duplicate (and could disagree with) that logic.
"""

from __future__ import annotations

from sqlalchemy import text

from backend.constants import AUTOMATION_RUN_STALE_AFTER_SECONDS
from backend.db.constants import AutomationRunStatus
from backend.services._automations_engine import announce_run_states
from backend.services._automations_run_state import purge_expired_run_states
from backend.services._session import session

# Persisted verbatim to `automation_runs.error` on every row this reaper
# closes — deliberately generic (see module docstring: the reaper can't
# know the worker's actual cause of death).
STALE_AUTOMATION_RUN_ERROR = "run abandoned — worker stopped before it closed"


async def reap_stale_automation_runs() -> int:
    """Mark every ``automation_runs`` row stuck at ``running`` past the
    staleness threshold as ``error``. Returns the number of rows closed."""
    async with session() as db:
        result = await db.execute(
            text(
                "UPDATE automation_runs "
                "SET status = :error_status, error = :error_text, finished_at = NOW() "
                "WHERE status = :running_status "
                "AND started_at < NOW() - (:stale_after_seconds * INTERVAL '1 second') "
                "RETURNING id, instance_id"
            ),
            {
                "error_status": AutomationRunStatus.ERROR.value,
                "error_text": STALE_AUTOMATION_RUN_ERROR,
                "running_status": AutomationRunStatus.RUNNING.value,
                "stale_after_seconds": AUTOMATION_RUN_STALE_AFTER_SECONDS,
            },
        )
        reaped = result.all()
        # Each owner's Dashboard is told the run ended (after the commit below).
        await announce_run_states(
            db,
            [(row.id, row.instance_id, AutomationRunStatus.ERROR.value) for row in reaped],
        )
        await db.commit()
        return len(reaped)


async def purge_expired_automations_run_states() -> int:
    """Delete the retry/continue state of every failed automation run older
    than ``AUTOMATION_RUN_STATE_RETENTION_DAYS`` —
    the webhook input, finished steps' outputs, tool calls and write record.
    The run row stays; its Retry and Continue go away. Returns how many."""
    async with session() as db:
        return await purge_expired_run_states(db)
