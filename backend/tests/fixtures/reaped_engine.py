"""Terminate a test engine's leftover connections; tell stranded sessions from cleanup.

``AsyncEngine.dispose()`` closes only connections sitting in the pool, and a
task cancelled while it holds a session (a fire-and-forget write, or a loop the
test's lifespan started, cancelled as the test's event loop closes) can be
cancelled again while it unwinds, so the dispose never runs. (SQLAlchemy's
``AsyncSession.__aexit__`` shields its own ``close()``; it is the engine's
dispose that is skipped.) The connection then stays open on a closed loop, and
if it was inside a transaction its server backend lingers "idle in a
transaction" in the worker's test database, where the next integration file's
setup fails on it.

``EngineReaper`` records every raw connection an engine opens and, from a
``finally`` a cancellation may be unwinding through, ends the still-open ones
synchronously. A connection that is merely un-disposed (not in a transaction)
is silent cleanup. One still IN a transaction is a stranded session: it is
terminated too, but recorded in ``STRANDED`` (pid, where its session was opened,
the test running) and the integration suite fails on a non-empty record, so a
code path that strands a session is seen instead of masked by the cleanup.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import NamedTuple

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


class Stranded(NamedTuple):
    pid: int
    opened_at: str  # innermost ``backend/`` frames where the session was opened (information only)
    root: str  # the qualname of the root coroutine of the task that opened it
    opened_in_test: str  # the test running when the session was opened
    ended_in_test: str  # the test running when it was found in a transaction


# Every connection found inside a transaction when its session ended, that is not
# excused below. The integration suite fails on a non-empty record (``take_stranded``).
STRANDED: list[Stranded] = []

# Sessions opened by one of the app's own background loops, which the app cancels at
# shutdown: such a loop is cancelled mid-query when a test shuts the app (or its chat
# runner) down, and the read-only transaction it had open is stranded until the
# process exits - which in production it does. The key is the root coroutine of the
# TASK that opened the session, as ``Task.get_coro().__qualname__``; nothing else is
# excused, so a chat turn or an ordinary handler stranding a session still fails.
# Counted in ``EXPECTED_STRANDED`` and reported in the run's terminal summary.
_SHUTDOWN_CANCELLED_ROOTS = frozenset(
    {
        "run_orchestrator_loop",  # backend/orchestrator.py
        "_sandbox_runner_health_loop",  # backend/housekeeping.py (the group's loops)
        "_manifest_refresher",
        "_oauth_consent_reaper",
        "run_conversation_reaper_loop",
        "_native_auth_codes_reaper",
        "_automation_run_reaper",
        "_orphan_blob_sweep",
        "ChatRunner._claim_loop",  # backend/turns/chat_runner.py
        "ChatRunner._presence_loop",
        "InProcessTurnRunner._announce_from_database",  # backend/turns/in_process.py
        "chat_websocket.<locals>._send_state_frames",  # backend/api/chat.py
        # Backend/activity/publisher.py. ``stop()`` cancels the loop and
        # awaits it before the engine goes, so a cancel can land inside the upsert's BEGIN.
        # Test-harness only: ``_PerCallSessionFactory`` builds a COLD engine per
        # session, and a cancel during BEGIN on a cold engine's first connection is not
        # invalidated; the app's engine is always warm (the startup probe connects first), where
        # the same cancel invalidates the connection and nothing is left in a transaction
        # (``test_process_roles_lifespan.py`` forces both shapes).
        "ActivityPublisher._loop",
    }
)
EXPECTED_STRANDED: list[Stranded] = []


def take_stranded() -> list[Stranded]:
    """Return and clear the unexpected stranded sessions recorded so far."""
    taken = STRANDED[:]
    STRANDED.clear()
    return taken


def expected_stranded_counts(entries: list[Stranded] | None = None) -> dict[str, int]:
    """How many excused strands each root coroutine had."""
    counts: dict[str, int] = {}
    for entry in EXPECTED_STRANDED if entries is None else entries:
        counts[entry.root] = counts.get(entry.root, 0) + 1
    return counts


def _root_coroutine() -> str:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return "no running loop"
    if task is None:
        return "no task"
    coro = task.get_coro()
    return getattr(coro, "__qualname__", None) or type(coro).__name__


def _opener(depth: int = 8) -> str:
    frames = []
    frame = sys._getframe(2)
    while frame is not None and len(frames) < depth:
        path = frame.f_code.co_filename
        if "/backend/" in path and "/tests/" not in path:
            frames.append(
                f"{path.rsplit('/backend/', 1)[1]}:{frame.f_lineno}:{frame.f_code.co_name}"
            )
        frame = frame.f_back
    return " < ".join(frames[:6]) or "unknown"


def _current_test() -> str:
    return os.environ.get("PYTEST_CURRENT_TEST", "unknown")


class EngineReaper:
    def __init__(self, engine: AsyncEngine) -> None:
        self._opened: list = []
        self._opener = _opener()
        self._root = _root_coroutine()
        self._opened_in_test = _current_test()
        # insert=True: ahead of the dialect's own first-connect initialisation
        # (``select version()`` ...), which a cancellation can interrupt.
        event.listen(
            engine.sync_engine,
            "connect",
            lambda conn, _record: self._opened.append(conn),
            insert=True,
        )

    def terminate_open_connections(self) -> None:
        for dbapi_conn in self._opened:
            raw = dbapi_conn.driver_connection
            if raw.is_closed():
                continue
            if raw.is_in_transaction():
                entry = Stranded(
                    raw.get_server_pid(),
                    self._opener,
                    self._root,
                    self._opened_in_test,
                    _current_test(),
                )
                excused = self._root in _SHUTDOWN_CANCELLED_ROOTS
                (EXPECTED_STRANDED if excused else STRANDED).append(entry)
            raw.terminate()
