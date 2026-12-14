"""PostgreSQL advisory-lock helpers for automation run concurrency.

Moved here verbatim from ``backend/automations/locking.py`` — pure
relocation, no behaviour change. It lives under ``backend/services/`` (rather
than staying a plain ``backend.automations`` module) purely so its ``text()``
import satisfies the service-layer boundary; every function here still
takes the CALLER's already-open ``db`` session exactly as before and never
opens one of its own — see the "Session ownership" note below, which is the
load-bearing constraint this move must never violate.

An automation must never run twice concurrently — a scheduler tick racing a
manual "Run now" click, or (in a multi-worker deployment) two manual clicks
racing each other. Both the scheduler (backend/automations/scheduler.py) and
the manual-run trigger (backend/automations/manual_run.py) acquire the SAME
lock, keyed on the owning ``AutomationInstance``'s id (see
``try_acquire_run_lock``'s docstring for the parameter-name history), before
calling backend.automations.runner.run_automation.

Why a *session-level* advisory lock (``pg_try_advisory_lock`` /
``pg_advisory_unlock``) and not the transaction-scoped ``_xact_`` variant, and
not the scheduler's existing ``SELECT ... FOR UPDATE SKIP LOCKED`` row lock:

  ``run_automation`` commits its own session multiple times mid-run (message
  persistence, status transitions) — see runner.py. A ``FOR UPDATE`` row lock
  or an ``_xact_`` advisory lock is released on the FIRST of those commits,
  long before the run actually finishes; either would let a manual click race
  in immediately after. A *session-level* lock is INTENDED to stay held
  across commits on the same connection, released only by an explicit
  ``pg_advisory_unlock`` call (or if the connection itself is dropped) — see
  "Session/connection guarantee" below for how that intention is now
  actually kept.

✅ Session/connection guarantee — RESOLVED
--------------------------------------------------------------------------
This module's design (and its "Session ownership" section below) has always
assumed that as long as the SAME ``AsyncSession`` Python object is threaded
through acquire → run → release, the lock is held on one Postgres connection
the whole time. Until the connection-per-run change, that assumption was FALSE: a SQLAlchemy
``AsyncSession`` bound to an *engine* (rather than one held ``Connection``)
checks its DBAPI connection back into the pool at every ``commit()``, and the
NEXT statement transparently checks out whatever connection the pool hands
it next — possibly a physically DIFFERENT one. ``run_automation`` commits
several times mid-run (see above), so a run genuinely spanning multiple
commits could acquire the advisory lock on connection A, do later work on
connection B, and call ``release_run_lock`` on connection C — silently and
permanently stranding the lock on A, with every later scheduler tick for
that automation refused forever.

** both call sites bind the run's session to ONE held
``AsyncConnection`` for the run's entire duration**, so this module's own
design assumption now holds for real:

  - ``backend.automations.scheduler._claim_and_run_batch``'s ``db_factory``
    defaults to ``backend.services._session.held_connection_session`` — one
    ``AsyncConnection`` (via ``engine.connect()``) held for the whole
    scheduler batch, with the batch's ``AsyncSession`` bound to it
    (``AsyncSession(bind=conn, ...)``).
  - ``backend.automations.manual_run.start_manual_run`` opens its session via
    ``backend.services._session.open_held_connection_session()`` (the
    production default path — see that function's docstring), which does
    the same ``engine.connect()`` + ``AsyncSession(bind=conn)`` binding, held
    across the acquire → run → release lifecycle and closed explicitly by
    ``_execute_manual_run``.

Binding to a held connection is the WHOLE fix — neither call site converts
the run's intermediate ``commit()``s to savepoints/nested transactions: those
commits are exactly what gives the multi-commit design its crash-safety (the
clear-cursor-before-run pattern, a persisted user message surviving an
``OAuthConsentRequired``, failed-run persistence), and making them
non-durable until one outer commit would trade a stranded-lock bug for a
lost-durability one. A session bound to an explicit ``Connection`` (rather
than an ``Engine``) commits that connection's current transaction and begins
a new one on the SAME connection — it does not check the connection back
into the pool the way an engine-bound session's commit does — so plain
``commit()``s already keep that SAME connection regardless of pool churn; no
further change to the commit structure was needed. "The lock spans the whole
run" is now a guarantee call sites can depend on, not an aspiration — see
``backend/services/_session.py``'s ``held_connection_session`` and
``open_held_connection_session`` docstrings for the full mechanism, and
``backend/tests/integration/test_automation_run_lock_held_connection.py``
for the pid-stability proof under real pool churn. A caller that bypasses
these defaults (every test's own ``db_factory``/``session_factory``
override) does NOT get this guarantee — see each call site's own docstring.

Session ownership (do not "fix" this by opening a session here)
------------------------------------------------------------------
This module's OWN contract stays the same as before that change and must never be
"fixed" by opening a session here: acquiring on one connection and releasing
on another INSIDE this module would be a silent no-op (Postgres advisory
locks are connection-scoped, not transaction-scoped, for the non-``_xact_``
functions), and this module has no way to guarantee which physical
connection either call lands on regardless — it is the CALLER's job (see
above), not this module's. Callers must also explicitly release before
returning the session to a pool: pool "close" often just checks the physical
connection back in for reuse rather than terminating it, so a forgotten
unlock would leak the lock across unrelated future work on that same pooled
connection. Neither function below may be rewritten to
``async with backend.services._session.session() as db: ...`` — that would
open a session this module does not control at all, guaranteeing (rather
than merely risking) that acquire/release land on different connections. The
caller (scheduler.py / manual_run.py) owns the ``AsyncSession`` for the run's
entire duration and passes it in here — and owns the held
``AsyncConnection`` that session is bound to as well.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def _advisory_lock_key(instance_id: UUID) -> int:
    """Map a UUID to a value in range for ``pg_try_advisory_lock(bigint)``.

    Masking to 63 bits keeps the value within PostgreSQL's signed-bigint
    range. Collisions across different instance ids are possible in theory
    (a 63-bit hash space) but inconsequential here: a false-positive "already
    running" would only ever cause a spurious 409 that clears on the next
    tick/click, never a missed lock.
    """
    return instance_id.int & 0x7FFFFFFFFFFFFFFF


async def try_acquire_run_lock(db: AsyncSession, instance_id: UUID) -> bool:
    """Attempt to take the run lock for *instance_id* on *db*'s connection.

    ``instance_id`` (renamed from
    ``automation_id``; every call site was already re-keyed every call site onto
    an ``AutomationInstance.id``, see ``scheduler.py``/``manual_run.py``,
    but this module's own parameter name never caught up, silently
    implying the lock still keys on the blueprint's id). No behaviour
    change — a rename only.

    Returns True if acquired — the caller now owns the lock and MUST call
    ``release_run_lock`` with this exact same session when the run is done
    (success or failure). Returns False if another session already holds it
    (a scheduler tick or another manual run in flight).
    """
    key = _advisory_lock_key(instance_id)
    result = await db.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
    return bool(result.scalar())


async def release_run_lock(db: AsyncSession, instance_id: UUID) -> None:
    """Release the run lock for *instance_id* on *db*'s connection (see
    ``try_acquire_run_lock``'s docstring for the ``instance_id`` rename).

    Best-effort: logs and swallows errors rather than raising, since this is
    always called from a ``finally`` block where a raised exception would mask
    the run's real outcome. Callers should only call this after a successful
    ``try_acquire_run_lock`` on the same session.

    ``pg_advisory_unlock`` returns ``False`` (not an error — no exception is
    raised) when *this* connection does not currently hold the lock. Before
    the connection-per-run change this was the EXPECTED failure mode in
    production — the caller's ``AsyncSession`` could silently migrate to a
    different physical connection across a multi-commit run, so a run's lock
    routinely stranded on an EARLIER connection while this call landed on a
    different one and (before this check existed) said nothing.
    both call sites bind the run's session to one held connection for its
    whole duration (see this module's own docstring), so in production this
    branch should no longer fire at all — it now stands as a loud backstop
    for anything that still bypasses that guarantee (a caller-supplied
    ``db_factory``/``session_factory`` override that does not hold its
    connection, or a future regression), rather than the normal failure
    path. Either way, a silent ``False`` here is a SILENT, PERMANENT
    failure — the lock never gets released, so the automation never runs
    again — which is exactly why this stays checked and logged at ERROR
    rather than only discovered as "this automation silently stopped
    running".
    """
    key = _advisory_lock_key(instance_id)
    try:
        result = await db.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        released = bool(result.scalar())
        if not released:
            logger.error(
                "Automation instance %s: pg_advisory_unlock(%d) returned False — "
                "this connection did not hold the run lock. The lock has likely "
                "stranded on a DIFFERENT connection (the session "
                "backing a multi-commit run is not guaranteed to stay on one "
                "physical connection) and will never be released, permanently "
                "blocking every future run of this automation until that "
                "connection is dropped.",
                instance_id,
                key,
            )
    except Exception:
        logger.exception("Failed to release automation run lock for instance %s", instance_id)
