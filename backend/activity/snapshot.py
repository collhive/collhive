"""The shape of one process's activity snapshot.

Pinned with Pydantic models and serialised only through them, so nothing else
can slip into the ``process_activity.snapshot`` column: ids, names of
models/tools/servers, counts and timestamps - no prompt, answer, tool argument,
result or conversation title.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from backend.activity import inflight
from backend.activity.holder import Holder
from backend.db import activity_pool


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HolderSnapshot(_Strict):
    kind: str
    user_id: UUID | None
    conversation_id: UUID | None
    turn_id: UUID | None
    run_id: UUID | None
    label: str

    @classmethod
    def of(cls, holder: Holder) -> HolderSnapshot:
        return cls(
            kind=str(holder.kind),
            user_id=holder.user_id,
            conversation_id=holder.conversation_id,
            turn_id=holder.turn_id,
            run_id=holder.run_id,
            label=holder.label,
        )


class PoolSnapshot(_Strict):
    size: int
    checked_out: int
    overflow: int
    max_overflow: int


class ChatSlotsSnapshot(_Strict):
    in_use: int
    cap: int


class ConnectionSnapshot(_Strict):
    backend_pid: int
    holder: HolderSnapshot
    checked_out_at: datetime


class ModelCallSnapshot(_Strict):
    model_id: UUID | None
    model_display_name: str
    provider_name: str | None
    holder: HolderSnapshot
    started_at: datetime


class ToolCallSnapshot(_Strict):
    tool_name: str
    mcp_server_id: UUID | None
    server_display_name: str | None
    holder: HolderSnapshot
    started_at: datetime


class ProcessSnapshot(_Strict):
    pool: PoolSnapshot | None
    listen_connected: bool | None
    chat_slots: ChatSlotsSnapshot | None
    connections: list[ConnectionSnapshot]
    model_calls: list[ModelCallSnapshot]
    tool_calls: list[ToolCallSnapshot]


def build_snapshot(
    *,
    listen_connected: Callable[[], bool | None] = lambda: None,
    chat_slots: Callable[[], tuple[int, int] | None] = lambda: None,
) -> dict[str, Any]:
    """This process's snapshot as JSON-ready data."""
    stats = activity_pool.pool_stats()
    slots = chat_slots()
    snapshot = ProcessSnapshot(
        pool=PoolSnapshot(**vars(stats)) if stats is not None else None,
        listen_connected=listen_connected(),
        chat_slots=ChatSlotsSnapshot(in_use=slots[0], cap=slots[1]) if slots else None,
        connections=[
            ConnectionSnapshot(
                backend_pid=c.backend_pid,
                holder=HolderSnapshot.of(c.holder),
                checked_out_at=c.checked_out_at,
            )
            for c in activity_pool.held_connections()
        ],
        model_calls=[
            ModelCallSnapshot(
                model_id=m.model_id,
                model_display_name=m.model_display_name,
                provider_name=m.provider_name,
                holder=HolderSnapshot.of(m.holder),
                started_at=m.started_at,
            )
            for m in inflight.model_calls_in_flight()
        ],
        tool_calls=[
            ToolCallSnapshot(
                tool_name=t.tool_name,
                mcp_server_id=t.mcp_server_id,
                server_display_name=t.server_display_name,
                holder=HolderSnapshot.of(t.holder),
                started_at=t.started_at,
            )
            for t in inflight.tool_calls_in_flight()
        ],
    )
    return snapshot.model_dump(mode="json")
