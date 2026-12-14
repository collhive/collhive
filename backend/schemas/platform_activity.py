"""Platform activity, as the admin dashboard and the Admin Assistant read it
who holds the database's connections and which calls
run right now. Live only. Ids, names, counts and ages - never a prompt, an
answer, a conversation title or a tool argument."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectionStates(_Strict):
    active: int
    idle: int
    idle_in_transaction: int
    idle_in_transaction_aborted: int
    other: int


class DatabaseActivity(_Strict):
    max_connections: int
    total: int
    by_state: ConnectionStates


class HolderOut(_Strict):
    """Whose work holds a connection; ``kind`` is turn, automation_run, request
    or system. No content."""

    kind: str
    user_id: UUID | None
    conversation_id: UUID | None
    turn_id: UUID | None
    run_id: UUID | None
    label: str
    held_seconds: float


class ConnectionOut(_Strict):
    pid: int
    application_name: str
    state: str | None
    state_seconds: float | None
    wait_event_type: str | None
    wait_event: str | None
    # The process whose application_name this connection carries; null when
    # unmatched or when attribution is unavailable.
    process_id: UUID | None
    listen: bool
    holder: HolderOut | None


class PoolOut(_Strict):
    size: int
    checked_out: int
    overflow: int
    max_overflow: int


class ChatSlotsOut(_Strict):
    in_use: int
    cap: int


class CallOut(_Strict):
    """A model or tool call in flight. ``name`` is the model's display name or
    the tool's name; ``provider_name`` (model) / ``server_display_name`` (tool)."""

    kind: str
    name: str
    provider_name: str | None
    server_display_name: str | None
    holder_kind: str
    holder_label: str
    seconds: float


class ProcessOut(_Strict):
    id: UUID
    role: str
    label: str
    application_name: str
    started_at: datetime
    updated_at: datetime
    pool: PoolOut | None
    listen_connected: bool | None
    chat_slots: ChatSlotsOut | None
    model_calls: list[CallOut]
    tool_calls: list[CallOut]
    # pg_stat_activity rows carrying this process's application_name (or its
    # ``:listen`` form).
    connections_matched: int


class CurrentStepOut(_Strict):
    kind: str  # model | tool
    name: str
    provider_name: str | None
    server_display_name: str | None
    seconds: float


class TurnOut(_Strict):
    user_id: UUID
    user_display_name: str
    user_email: str
    conversation_id: UUID
    # First 8 hex characters of the conversation id.
    conversation_short: str
    # The conversation's selected personas: the answering persona is not
    # stored per turn.
    persona_names: list[str]
    state: str  # queued | running | paused
    wait_reason: str | None
    queued_at: datetime | None
    # When the prompt was stored.
    started_at: datetime
    runner_label: str | None
    # False for a queued/running turn whose heartbeat is older than the dead-after
    # bound (its process died; the sweep will requeue or end it). A paused turn is
    # judged by its status and is live.
    live: bool
    heartbeat_seconds: float | None
    current_step: CurrentStepOut | None
    # Null when attribution is unavailable (a wrong count is never shown).
    connections_held: int | None


class OtherHolderOut(_Strict):
    kind: str
    label: str
    run_id: UUID | None
    connections: int
    model_calls: int
    tool_calls: int


class TotalsOut(_Strict):
    connections_in_use: int
    max_connections: int
    turns_running: int
    turns_queued: int
    turns_paused: int
    oldest_queue_wait_seconds: float | None
    model_calls: int
    tool_calls: int


class AttributionOut(_Strict):
    available: bool
    # ``no_application_names``: live processes exist and none of their
    # application_names is in pg_stat_activity. ``backend_pids_unmatched``: names
    # appear but none of the snapshots' backend pids is a connection carrying its
    # process's name (a pooler that restores application_name).
    reason: str | None


class PlatformActivity(_Strict):
    generated_at: datetime
    database: DatabaseActivity
    connections: list[ConnectionOut]
    processes: list[ProcessOut]
    turns: list[TurnOut]
    # True when more turns exist than PLATFORM_ACTIVITY_TURNS_LIMIT; the totals
    # still count all of them.
    turns_truncated: bool
    other_holders: list[OtherHolderOut]
    totals: TotalsOut
    attribution: AttributionOut
