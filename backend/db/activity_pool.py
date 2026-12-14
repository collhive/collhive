"""Who holds each pooled database connection.

SQLAlchemy pool events on the engine keep a process-local map of the connections
currently checked out: ``backend_pid -> (holder, checked_out_at)``. The holder is
resolved at checkout from ``backend.activity.holder``. What the connection is
doing (active, idle in transaction) is Postgres's to say (``pg_stat_activity``).

The bookkeeping NEVER raises into SQLAlchemy: any internal error is logged once
per error class and the pool carries on.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event

from backend.activity.holder import Holder, current_holder

logger = logging.getLogger(__name__)

_PID_KEY = "collhive_backend_pid"


@dataclass(frozen=True)
class HeldConnection:
    backend_pid: int
    holder: Holder
    checked_out_at: datetime


@dataclass(frozen=True)
class PoolStats:
    size: int
    checked_out: int
    overflow: int
    max_overflow: int


_lock = threading.Lock()
_held: dict[int, HeldConnection] = {}
_logged: set[str] = set()
_engine: Any = None
_max_overflow = 0


def _log_once(exc: BaseException) -> None:
    name = type(exc).__name__
    if name not in _logged:
        _logged.add(name)
        logger.warning("Connection holder bookkeeping error (%s); carrying on", name, exc_info=True)


def _server_pid(dbapi_connection: Any) -> int | None:
    driver = getattr(dbapi_connection, "driver_connection", None)
    getter = getattr(driver, "get_server_pid", None)
    return getter() if callable(getter) else None


def _on_connect(dbapi_connection: Any, connection_record: Any) -> None:
    try:
        pid = _server_pid(dbapi_connection)
        if pid is not None:
            connection_record.info[_PID_KEY] = pid
    except Exception as exc:  # noqa: BLE001 - never raise into SQLAlchemy
        _log_once(exc)


def _on_checkout(dbapi_connection: Any, connection_record: Any, connection_proxy: Any) -> None:
    try:
        pid = connection_record.info.get(_PID_KEY)
        if pid is None:
            return
        entry = HeldConnection(
            backend_pid=pid, holder=current_holder(), checked_out_at=datetime.now(UTC)
        )
        with _lock:
            _held[pid] = entry
    except Exception as exc:  # noqa: BLE001
        _log_once(exc)


def _release(connection_record: Any) -> None:
    try:
        pid = connection_record.info.get(_PID_KEY)
        if pid is not None:
            with _lock:
                _held.pop(pid, None)
    except Exception as exc:  # noqa: BLE001
        _log_once(exc)


def _on_checkin(dbapi_connection: Any, connection_record: Any) -> None:
    _release(connection_record)


def _on_close(dbapi_connection: Any, connection_record: Any) -> None:
    _release(connection_record)


def _on_invalidate(dbapi_connection: Any, connection_record: Any, exception: Any) -> None:
    _release(connection_record)


def _on_detach(dbapi_connection: Any, connection_record: Any) -> None:
    _release(connection_record)


def install(engine: Any, *, max_overflow: int) -> None:
    """Attach the bookkeeping to an ``AsyncEngine``'s pool (idempotent per engine
    object; called once, by ``backend.db.session``)."""
    global _engine, _max_overflow
    sync_engine = engine.sync_engine
    event.listen(sync_engine, "connect", _on_connect)
    event.listen(sync_engine, "checkout", _on_checkout)
    event.listen(sync_engine, "checkin", _on_checkin)
    event.listen(sync_engine, "close", _on_close)
    # No "close_detached" listener: SQLAlchemy calls it with the DBAPI connection
    # alone (no record), and "detach" already released the entry.
    event.listen(sync_engine, "invalidate", _on_invalidate)
    event.listen(sync_engine, "detach", _on_detach)
    _engine = engine
    _max_overflow = max_overflow


def held_connections() -> list[HeldConnection]:
    with _lock:
        return list(_held.values())


def pool_stats() -> PoolStats | None:
    """The engine's pool figures, or ``None`` when the pool has no such counters."""
    try:
        # Read per call: engine.dispose() replaces the pool object.
        pool = _engine.sync_engine.pool
        return PoolStats(
            size=pool.size(),
            checked_out=pool.checkedout(),
            overflow=max(pool.overflow(), 0),
            max_overflow=getattr(pool, "_max_overflow", _max_overflow),
        )
    except Exception:  # noqa: BLE001 - a pool class without QueuePool counters
        return None
