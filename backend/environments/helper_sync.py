"""Putting a user's helpers into a live sandbox.

A session's ``/work/helpers`` holds the helpers of ONE persona (a session is
per conversation and environment; helpers are per user x persona x
environment, and a conversation can reach one environment through several
personas: a consulted one, a later turn's). ``sync_helpers`` makes the
directory current for the persona making the call:

1. read the scope's helper list and its digest (``helpers_digest``);
2. when the session already holds exactly that (same persona, same digest) it
   is done: one cheap read, no runner call. A scope with no helpers that was
   never synced has nothing to do either;
3. otherwise clear the session's sync row (the directory is about to be in an
   unknown state), wipe ``/work/helpers`` (made writable first), write every
   helper through the runner's file route (the path), make the directory
   read-only (``chmod -R a-w``), and only then record the persona and digest.
   A sync that fails partway therefore leaves no row claiming anything: the
   next call re-syncs.

"Read-only" is a convenience, not a boundary: the sandbox user owns the
files and could ``chmod`` them back, but the saved copy is the database's, so
an edit in the sandbox changes nothing that persists (only ``save_helper``
does). A save, replace or delete during a session calls the same function
(``sync_live_session``), so the helper is usable at once; an admin's delete
shows at the owner's next call.

Towards the runner: an unreachable runner or a gone sandbox fails the call
the way a failed copy-in does (``SandboxRunnerError`` -> tool error). A
directory that cannot be prepared (``HelperSyncError``) never blocks the
user's own command: the dispatch runs it and tells the model why the helpers
are missing. A save's immediate sync only reports that the helper will be
there next call.
"""

from __future__ import annotations

import logging
from uuid import UUID

from backend.constants import ENVIRONMENT_HELPERS_DIR
from backend.environments.context import SessionOwner
from backend.environments.helpers import helper_path, helpers_digest
from backend.sandbox_runner.client import (
    SandboxGoneClientError,
    SandboxRunnerAuthError,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerUnavailableError,
)
from backend.services import environment_helpers as helpers_service
from backend.services import environment_sessions as sessions
from backend.services import sandbox_runners as runners
from backend.services.environment_sessions import SessionRow

logger = logging.getLogger(__name__)

_SYNC_TIMEOUT_SECONDS = 30.0
_DIR = ENVIRONMENT_HELPERS_DIR

# $1 is the directory. A previous sync (or the model's own ``chmod a-w``) may
# have left it, or /work, read-only: make both writable, then remove it. A
# symlinked /work/helpers is removed itself, never followed (so neither
# ``chmod -R`` nor ``rm -rf`` can touch what it points at).
_WIPE_SCRIPT = (
    'p=$(dirname -- "$1"); chmod u+w -- "$p" 2>/dev/null; '
    'if [ -L "$1" ]; then rm -f -- "$1"; '
    'elif [ -e "$1" ]; then chmod -R u+w -- "$1" 2>/dev/null; rm -rf -- "$1"; fi; '
    'mkdir -p -- "$1" && chmod u+w -- "$1"'
)
_SEAL_SCRIPT = 'chmod -R a-w -- "$1"'
_STDERR_SUMMARY_CHARS = 200


class HelperSyncError(Exception):
    """The helpers could not be put into a reachable sandbox (a command or a
    file write failed there). ``str()`` is a short, model-safe sentence. The
    session's sync row has been cleared, so the next call tries again; the
    caller lets the user's own call run and adds ``note`` for the model."""

    @property
    def note(self) -> str:
        return f"helpers could not be prepared: {self}"


def _summary(stderr: str, fallback: str) -> str:
    one = " ".join(stderr.split())
    return one[:_STDERR_SUMMARY_CHARS] if one else fallback


async def _run_script(client, sandbox_id: str, script: str, what: str) -> None:
    result = await client.exec(
        sandbox_id, ["/bin/sh", "-c", script, "sh", _DIR], _SYNC_TIMEOUT_SECONDS
    )
    if result.outcome != "completed" or result.exit_code != 0:
        raise HelperSyncError(_summary(result.stderr, f"{what} failed ({result.outcome})"))


async def sync_helpers(row: SessionRow, user_id: UUID, persona_id: UUID | None) -> list[str]:
    """Make the running session *row*'s ``/work/helpers`` hold *persona_id*'s
    helpers of its environment (module docstring). Returns the names of the
    helpers there (empty when nothing changed or there are none) for the
    caller's last-used check. Raises ``SandboxRunnerError`` (``Gone`` for a
    sandbox that is not there; ``Unavailable`` etc. when the runner cannot be
    reached) or ``HelperSyncError`` (the sandbox answered but the directory
    could not be prepared)."""
    if persona_id is None or row.sandbox_id is None:
        return []
    helpers = await helpers_service.list_helpers(user_id, persona_id, row.environment_id)
    digest = helpers_digest(helpers)
    current = await helpers_service.get_sync(row.id)
    names = [h.name for h in helpers]
    if current == (persona_id, digest):
        return names
    if current is None and not helpers:
        return []
    contents = await helpers_service.helper_contents(user_id, persona_id, row.environment_id)
    # The runner the session is recorded on, never the environment's current one.
    client = await runners.client_for_recorded(row.runner_id, allow_disabled=False)
    # The directory is about to be in an unknown state: until a complete write
    # records the new (persona, digest), no row may claim it holds anything.
    await helpers_service.clear_sync(row.id)
    try:
        await _run_script(client, row.sandbox_id, _WIPE_SCRIPT, "clearing the directory")
        for meta, data in contents:
            await client.write_file(row.sandbox_id, helper_path(meta.name), data)
        if contents:
            await _run_script(client, row.sandbox_id, _SEAL_SCRIPT, "making it read-only")
    except (
        SandboxGoneClientError,
        SandboxRunnerUnavailableError,
        SandboxRunnerAuthError,
        SandboxRunnerNotConfiguredError,
    ):
        raise
    except SandboxRunnerError as exc:
        raise HelperSyncError(_summary(str(exc), "a file could not be written")) from exc
    await helpers_service.record_sync(row.id, persona_id, digest)
    return names


async def sync_live_session(
    environment_id: UUID, owner: SessionOwner | None, user_id: UUID, persona_id: UUID
) -> bool:
    """After a save or delete: bring the owner's RUNNING session of the
    environment up to date at once. Never starts a session. Returns whether
    the live sandbox now holds the current helpers (False: no session, or the
    runner could not be reached: the next session or call syncs)."""
    if owner is None:
        return False
    row = await sessions.live_session(environment_id, owner)
    if row is None or row.sandbox_id is None or row.status != "running":
        return False
    try:
        await sync_helpers(row, user_id, persona_id)
    except SandboxGoneClientError:
        return False
    except (SandboxRunnerError, HelperSyncError):
        logger.warning("could not write helpers into a live sandbox", exc_info=True)
        return False
    return True
