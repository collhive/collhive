"""Housekeeping leader election via a session-level PG advisory lock.

The manifest refresher + the four reapers (oauth-consent, native-auth-codes,
conversation-retention, automation-run — collectively "the housekeeping
loop group", see `backend/housekeeping.py::_run_housekeeping_group`) are NOT
multi-instance-safe: two processes running them concurrently would double
every sweep. Exactly one process may run them at a time, elected by
`pg_try_advisory_lock`/`pg_advisory_unlock` on the fixed
`HOUSEKEEPING_LEADER_LOCK_KEY` — a SESSION-level (not `_xact_`) advisory
lock, same choice and for the same reason as
`backend/services/_automations_lock.py`'s per-automation run lock: it must
stay held across an arbitrarily long process lifetime, released only by an
explicit unlock or the holding connection dropping (a crashed/killed
instance releases automatically — Postgres ties a session-level advisory
lock to the connection, not to any transaction inside it).

**The lock must be held with NO open transaction.**
`AsyncConnection.execute()` begins a transaction implicitly on its first
call; if the caller never commits, the connection sits `idle in
transaction` — pinning its `backend_xmin` — for as long as it is the
leader, i.e. FOREVER in production. That freezes the cluster-wide VACUUM
horizon (autovacuum cannot remove any dead tuple newer than the moment the
leader was elected, in EVERY table, not just the housekeeping ones) and,
on any deployment with `idle_in_transaction_session_timeout` set (routine
on RDS/Aurora/Cloud SQL and most PgBouncer-fronted setups), gets the
leader's own connection killed on a timer — which is exactly the
split-brain trigger of the liveness watchdog below. Session-level advisory locks survive `COMMIT`
(confirmed empirically — this is the whole point of them being
session-scoped rather than transaction-scoped), so `acquire_leader_lock`
commits immediately after a successful acquire: the lock stays held, the
transaction closes, `backend_xmin` stops advancing FROM this connection's
perspective (it no longer holds one open at all). This is the exact
inverse of the lesson this module's design otherwise mirrors: that one
needed the *connection* held across commits (so a per-automation advisory
lock wouldn't strand on a pool-recycled connection); here the opposite
problem applies — the *transaction* must be closed while the *connection*
stays held, or the lock's own liveness benefit is bought at the cost of
poisoning the whole database's vacuum horizon.

**The leader must know when it has lost the lock (liveness watchdog).**
A dropped connection (a Postgres restart/failover, a network blip, an
admin `pg_terminate_backend`, or `idle_in_transaction_session_
timeout` on a connection left idle in transaction) is the design's ADVERTISED takeover path — but
nothing re-verified the connection was still alive, so a drop that didn't
kill the whole PROCESS produced a genuine split brain: a second instance
takes over while the first's inner loops keep ticking, unaware. Fixed with
a liveness watchdog (`watch_leader_lock` below) that `_run_housekeeping_
group` runs alongside the inner loops, re-verifying via `pg_locks` (not
just "the connection answers a query" — see `is_still_leader`'s own
docstring for why a bare `SELECT 1` is not enough) every
`HOUSEKEEPING_LEADER_POLL_SECONDS`; on any failure it returns (never
raises for this — see its own docstring), and the caller cancels the
inner loops and re-enters the acquire/wait state.

This module lives under `backend/services/` (the DB-access rule) even
though it holds no ORM session — the lock check IS a database access
(`pg_try_advisory_lock`/`pg_advisory_unlock` are plain SQL functions), so it
still goes through the service layer via a raw `AsyncConnection`
(`backend.db.session.engine`) rather than an `AsyncSession` — there is no
ORM row to model here, only a lock primitive, so borrowing a full `Session`
would buy nothing. `backend/main.py`/`backend/worker.py`/`backend/housekeeping.py`
(the callers) may not import `sqlalchemy`/`backend.db.session` directly
 — this module is its seam, mirroring
`backend/services/_session.py::dispose_engine`'s own "the one place
outside backend/db/ that talks about session/engine lifecycle" precedent.

Ownership contract (mirrors `_automations_lock.py`'s own "do not fix this
by opening a session here" section): a caller that acquires via
`acquire_leader_lock` on connection X MUST release via `release_leader_lock`
on THAT SAME connection — advisory locks are connection-scoped. This module
never opens its own persistent connection; `hold_housekeeping_leader_lock`
opens ONE via `engine.connect()` and returns it to the caller, who owns
closing it (mirroring `backend.services._session.open_held_connection_session`'s
shape for the same reason: the connection must outlive whatever coroutine
opened it, for as long as this process is the leader).
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import BigInteger, bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import HOUSEKEEPING_LEADER_LOCK_KEY, HOUSEKEEPING_LEADER_POLL_SECONDS
from backend.db.session import engine as _default_engine

logger = logging.getLogger(__name__)

# The classid/objid pair Postgres actually stores in `pg_locks` for a
# single-bigint `pg_advisory_lock(bigint)` call — verified empirically
# against this repo's pinned asyncpg/SQLAlchemy (a 64-bit key splits into
# its high 32 bits as `classid` and low 32 bits as `objid`, with
# `objsubid = 1` marking the single-bigint form, as opposed to `objsubid =
# 2` for the two-int `pg_advisory_lock(int, int)` form). Computed once,
# in Python (arbitrary-precision ints — no risk of the int4/int8 bind
# overflow a naive `key >> 32` expressed directly in SQL hits, since
# `objid` can exceed the signed int32 range: confirmed live, an inline
# `(:k >> 32)::int` raised `asyncpg.exceptions.DataError: value out of
# int32 range` for this exact constant).
_LOCK_CLASSID = HOUSEKEEPING_LEADER_LOCK_KEY >> 32
_LOCK_OBJID = HOUSEKEEPING_LEADER_LOCK_KEY & 0xFFFFFFFF

_IS_STILL_LEADER_SQL = text(
    """
    SELECT count(*) FROM pg_locks
    WHERE locktype = 'advisory'
      AND pid = pg_backend_pid()
      AND granted
      AND classid = :classid
      AND objid::bigint = :objid
      AND objsubid = 1
    """
).bindparams(bindparam("classid", type_=BigInteger), bindparam("objid", type_=BigInteger))


async def acquire_leader_lock(conn: AsyncConnection) -> bool:
    """Attempt to take the housekeeping leader lock on *conn*.

    Returns True if acquired (the caller now holds it and MUST release it on
    this SAME connection when done), False if another connection currently
    holds it.

    Commits immediately on a successful acquire — see the module docstring's "no open transaction"
    section for why this is not optional: the session-level lock survives the commit, but the
    transaction must close or the connection sits `idle in transaction`,
    pinning the cluster's VACUUM horizon, for as long as this process
    remains the leader. Every caller of this function (`probe_leader_present`
    included) gets this for free rather than needing to remember it at each
    call site.
    """
    result = await conn.execute(
        text("SELECT pg_try_advisory_lock(:key)"), {"key": HOUSEKEEPING_LEADER_LOCK_KEY}
    )
    acquired = bool(result.scalar())
    if acquired:
        await conn.commit()
    return acquired


async def release_leader_lock(conn: AsyncConnection) -> None:
    """Release the housekeeping leader lock on *conn*.

    Best-effort: logs and swallows errors rather than raising, since this is
    always called while unwinding (a cancelled task's `finally`, an
    exception path, a lost-lock re-election) where a raised exception would
    mask the real error — including the routine case where *conn* is
    already dead (the watchdog detected a drop), in which case this is
    a no-op the connection's own drop already achieved for real.
    """
    try:
        await conn.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": HOUSEKEEPING_LEADER_LOCK_KEY}
        )
        await conn.commit()
    except Exception:  # noqa: BLE001 - best-effort unwind, see docstring
        logger.exception("Failed to release the housekeeping leader lock")


async def is_still_leader(conn: AsyncConnection) -> bool:
    """True if *conn*'s own Postgres backend still demonstrably holds the
    housekeeping leader lock.

    Deliberately more than "the connection answers a query": a bare
    `SELECT 1` would confirm the SOCKET is alive but not that THIS backend
    still holds the specific lock (SQLAlchemy's connection pool does not
    silently swap the underlying DBAPI connection out from under an
    already-checked-out `AsyncConnection`, so a dead connection reliably
    raises on the next `execute()` rather than reconnecting transparently
    — but a passing `SELECT 1` alone still doesn't prove that no OTHER
    event stole the lock from this exact session, however unlikely).
    Queries `pg_locks` directly for a GRANTED advisory lock matching this
    exact key, held by `pg_backend_pid()` — i.e. by *conn*'s own backend,
    not merely "somebody's". Raises on a genuinely dead connection (the
    caller, `watch_leader_lock` below, treats any exception here the same
    as a confirmed "no longer leader" — never a busy-retry).
    """
    result = await conn.execute(
        _IS_STILL_LEADER_SQL, {"classid": _LOCK_CLASSID, "objid": _LOCK_OBJID}
    )
    return bool(result.scalar())


async def watch_leader_lock(conn: AsyncConnection) -> None:
    """Liveness watchdog — runs until *conn*
    no longer demonstrably holds the housekeeping leader lock, THEN
    RETURNS (never raises, except `asyncio.CancelledError` on shutdown —
    the normal return is the signal, not an exception, since losing the
    lock is an expected, handled event, not a bug).

    Polls `is_still_leader` every `HOUSEKEEPING_LEADER_POLL_SECONDS`. A
    connection failure (the DB restarted, `pg_terminate_backend`, the
    `idle_in_transaction_session_timeout` case that committing after acquire fixes at the root but
    this still catches defensively) or a query that succeeds but reports
    the lock is gone both end this function the same way: return
    normally, so the caller (`backend.housekeeping._lead_until_lock_lost`)
    can cancel the inner loops and re-enter the acquire/wait state without
    ever mistaking "lost the lock" for "crashed".
    """
    while True:
        await asyncio.sleep(HOUSEKEEPING_LEADER_POLL_SECONDS)
        try:
            still_leader = await is_still_leader(conn)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Housekeeping leader-lock liveness check failed (connection likely "
                "dead) — treating this as lock loss.",
                exc_info=True,
            )
            still_leader = False
        if not still_leader:
            return


async def probe_leader_present(engine: AsyncEngine | None = None) -> bool:
    """True if some OTHER connection currently holds the leader lock.

    Opens a short-lived connection dedicated to the probe, attempts the
    lock itself, and immediately releases it if acquired — this function
    NEVER holds the lock past its own return, so it is safe to call
    speculatively (the `web`-mode warning below) without ever contending
    for real leadership. If the probe itself acquires (i.e. nobody else
    holds it), that means there is no leader, so it correctly returns
    False right after handing the lock back.

    *engine* defaults to the production singleton
    (`backend.db.session.engine`); tests pass a dedicated engine so two
    "instances" in one process can be simulated against the same database
    without sharing a connection pool.
    """
    if engine is None:
        engine = _default_engine
    async with engine.connect() as conn:
        acquired = await acquire_leader_lock(conn)
        if not acquired:
            return True
        await release_leader_lock(conn)
        return False


async def hold_housekeeping_leader_lock(engine: AsyncEngine | None = None) -> AsyncConnection:
    """Block until the housekeeping leader lock is acquired, then return the
    held connection.

    Opens ONE connection via `engine.connect()` and polls
    `acquire_leader_lock` on it every `HOUSEKEEPING_LEADER_POLL_SECONDS`
    until it succeeds, logging exactly ONE INFO line the first time it has
    to wait (not once per poll — a housekeeping loop can wait for hours
    behind a long-lived leader) and one more when it actually wins the
    lock. The caller owns the returned connection: release the lock via
    `release_leader_lock` and then `.close()` it when this process is done
    being the leader (typically "never, until shutdown or a lost-lock
    re-election" — see `backend/housekeeping.py::_run_housekeeping_group`).

    Cancelling the awaiting task while this is polling closes the
    connection it opened (nothing to unlock — it never acquired) before
    re-raising, so a cancelled non-leader instance leaks nothing. Any OTHER
    exception (a transient DB failure while polling) is NOT retried here —
    it propagates to the caller, which owns the retry-with-backoff policy
    (see
    `backend.housekeeping._run_housekeeping_group`'s own docstring for why
    that responsibility lives one level up rather than in this primitive).

    *engine* defaults to the production singleton
    (`backend.db.session.engine`); tests pass a dedicated engine — see
    `probe_leader_present`'s docstring for why.
    """
    if engine is None:
        engine = _default_engine
    conn = await engine.connect()
    logged_waiting = False
    try:
        while True:
            if await acquire_leader_lock(conn):
                logger.info(
                    "Housekeeping leader lock acquired — this instance now runs the "
                    "housekeeping loop group (manifest refresher + reapers)."
                )
                return conn
            if not logged_waiting:
                logger.info(
                    "Housekeeping leader lock is held by another instance — waiting "
                    "to take over (polling every %.0fs).",
                    HOUSEKEEPING_LEADER_POLL_SECONDS,
                )
                logged_waiting = True
            await asyncio.sleep(HOUSEKEEPING_LEADER_POLL_SECONDS)
    except asyncio.CancelledError:
        await conn.close()
        raise
    except Exception:
        await conn.close()
        raise
