"""Model calls and tool calls in flight in this process.

An in-memory registry: an entry exists from the start of a call to its end, and
is removed in ``finally``, so an exception or a cancellation removes it too.
Entries record names and ids only - never a prompt, an argument or a result.
Registering never raises into the call it observes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from backend.activity.holder import Holder, current_holder

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelCall:
    token: UUID
    model_id: UUID | None
    model_display_name: str
    provider_name: str | None
    holder: Holder
    started_at: datetime


@dataclass(frozen=True)
class ToolCall:
    token: UUID
    tool_name: str
    mcp_server_id: UUID | None
    server_display_name: str | None
    holder: Holder
    started_at: datetime


_lock = threading.Lock()
_model_calls: dict[UUID, ModelCall] = {}
_tool_calls: dict[UUID, ToolCall] = {}
_logged: set[str] = set()


def _log_once(exc: BaseException) -> None:
    name = type(exc).__name__
    if name not in _logged:
        _logged.add(name)
        logger.warning("Activity tracking error (%s), call not tracked", name, exc_info=True)


def _add(registry: dict, entry) -> bool:
    try:
        with _lock:
            registry[entry.token] = entry
        return True
    except Exception as exc:  # noqa: BLE001 - observing must not break the call
        _log_once(exc)
        return False


def _remove(registry: dict, token: UUID) -> None:
    try:
        with _lock:
            registry.pop(token, None)
    except Exception as exc:  # noqa: BLE001
        _log_once(exc)


@asynccontextmanager
async def track_model_call(
    *, model_id: UUID | None, model_display_name: str, provider_name: str | None
) -> AsyncIterator[None]:
    token = uuid4()
    try:
        entry = ModelCall(
            token=token,
            model_id=model_id,
            model_display_name=model_display_name,
            provider_name=provider_name,
            holder=current_holder(),
            started_at=datetime.now(UTC),
        )
        registered = _add(_model_calls, entry)
    except Exception as exc:  # noqa: BLE001
        _log_once(exc)
        registered = False
    try:
        yield
    finally:
        if registered:
            _remove(_model_calls, token)


@asynccontextmanager
async def track_tool_call(
    *, tool_name: str, mcp_server_id: UUID | None, server_display_name: str | None
) -> AsyncIterator[None]:
    token = uuid4()
    try:
        entry = ToolCall(
            token=token,
            tool_name=tool_name,
            mcp_server_id=mcp_server_id,
            server_display_name=server_display_name,
            holder=current_holder(),
            started_at=datetime.now(UTC),
        )
        registered = _add(_tool_calls, entry)
    except Exception as exc:  # noqa: BLE001
        _log_once(exc)
        registered = False
    try:
        yield
    finally:
        if registered:
            _remove(_tool_calls, token)


def model_calls_in_flight() -> list[ModelCall]:
    with _lock:
        return list(_model_calls.values())


def tool_calls_in_flight() -> list[ToolCall]:
    with _lock:
        return list(_tool_calls.values())
