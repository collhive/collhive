"""Platform activity: the live view of who holds the
database's connections and which calls run, for the admin dashboard and the
Admin Assistant.

Reads only: ``pg_stat_activity`` (an explicit column list - NEVER ``query``,
which holds SQL text and with it user content, nor client addresses), the
processes' ``process_activity`` rows (written by each process) and the chat turn state on
prompt rows. Nothing is decrypted, and no title or message text is selected.

A few short reads in one session. The turn totals and the oldest queued wait come
from the same rows as the list (a true count query only when the list was cut).

Attribution: a connection is tied to a process by its ``application_name`` (or
the ``:listen`` form), and to its holder by the backend pid in that process's
snapshot. Behind a connection pooler in transaction mode neither ties to a
process; when live processes exist and none of their names appears in
``pg_stat_activity``, attribution is reported unavailable and no process, holder
or per-turn connection count is shown (a wrong match is never shown). A
connection whose name matches no process (psql, a migration) simply has no
``process_id``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError

from backend.activity.snapshot import (
    ConnectionSnapshot,
    HolderSnapshot,
    ModelCallSnapshot,
    ProcessSnapshot,
    ToolCallSnapshot,
)
from backend.constants import (
    BUS_LISTEN_APPLICATION_NAME_SUFFIX,
    PLATFORM_ACTIVITY_TURNS_LIMIT,
    PROCESS_ACTIVITY_STALE_SECONDS,
)
from backend.db.constants import TurnStatus
from backend.db.models.conversations import Conversation, ConversationPersona, Message
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import ChatRunnerRow, ProcessActivityRow
from backend.schemas.platform_activity import (
    AttributionOut,
    CallOut,
    ChatSlotsOut,
    ConnectionOut,
    ConnectionStates,
    CurrentStepOut,
    DatabaseActivity,
    HolderOut,
    OtherHolderOut,
    PlatformActivity,
    PoolOut,
    ProcessOut,
    TotalsOut,
    TurnOut,
)
from backend.services._session import session
from backend.services.turn_queue import live_clause, queued_wait_reasons, waiting_clause

NO_APPLICATION_NAMES = "no_application_names"
BACKEND_PIDS_UNMATCHED = "backend_pids_unmatched"

# An explicit column list: no ``query`` (SQL text), no client_addr/hostname.
PG_STAT_ACTIVITY_SQL = """
SELECT pid, application_name, state,
       EXTRACT(epoch FROM (clock_timestamp() - state_change)) AS state_seconds,
       wait_event_type, wait_event
FROM pg_stat_activity
WHERE datname = current_database() AND backend_type = 'client backend'
ORDER BY pid
"""

_STATE_FIELDS = {
    "active": "active",
    "idle": "idle",
    "idle in transaction": "idle_in_transaction",
    "idle in transaction (aborted)": "idle_in_transaction_aborted",
}

_TURN_STATES = (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value, TurnStatus.PAUSED.value)


def _parse_snapshot(raw: Any) -> ProcessSnapshot:
    try:
        return ProcessSnapshot.model_validate(raw)
    except ValidationError:
        return ProcessSnapshot(
            pool=None,
            listen_connected=None,
            chat_slots=None,
            connections=[],
            model_calls=[],
            tool_calls=[],
        )


def _seconds(now: datetime, then: datetime) -> float:
    return round(max((now - then).total_seconds(), 0.0), 1)


def _holder_out(h: HolderSnapshot, held_seconds: float) -> HolderOut:
    return HolderOut(
        kind=h.kind,
        user_id=h.user_id,
        conversation_id=h.conversation_id,
        turn_id=h.turn_id,
        run_id=h.run_id,
        label=h.label,
        held_seconds=held_seconds,
    )


def _call_out(call: ModelCallSnapshot | ToolCallSnapshot, now: datetime) -> CallOut:
    if isinstance(call, ModelCallSnapshot):
        return CallOut(
            kind="model",
            name=call.model_display_name,
            provider_name=call.provider_name,
            server_display_name=None,
            holder_kind=call.holder.kind,
            holder_label=call.holder.label,
            seconds=_seconds(now, call.started_at),
        )
    return CallOut(
        kind="tool",
        name=call.tool_name,
        provider_name=None,
        server_display_name=call.server_display_name,
        holder_kind=call.holder.kind,
        holder_label=call.holder.label,
        seconds=_seconds(now, call.started_at),
    )


def _waited():
    queued_since = sa.func.coalesce(Message.turn_queued_at, Message.created_at)
    return sa.func.extract("epoch", sa.func.clock_timestamp() - queued_since)


def _turns_stmt(*, paused: bool, limit: int):
    """Chat turns as rows: no title, no message text. ``paused`` selects the
    paused ones, otherwise queued/running prompts whose attempt has not ended."""
    waited = _waited()
    if paused:
        where = Message.turn_status == TurnStatus.PAUSED.value
        live = sa.true()
        beat = sa.null()
    else:
        where = sa.and_(
            Message.turn_status.in_((TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)),
            Message.heartbeat_ended.is_(False),
        )
        live = live_clause()
        beat = sa.func.extract("epoch", sa.func.clock_timestamp() - Message.heartbeat_at)
    return (
        sa.select(
            Message.id,
            Message.conversation_id,
            Message.turn_status,
            Message.turn_wait_reason,
            Message.turn_queued_at.label("queued_at"),
            Message.created_at,
            Message.turn_runner_id,
            Conversation.user_id,
            User.display_name,
            User.email,
            ChatRunnerRow.label.label("runner_label"),
            live.label("live"),
            waiting_clause().label("waiting"),
            beat.label("heartbeat_seconds"),
            waited.label("waited"),
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .join(User, User.id == Conversation.user_id)
        .outerjoin(ChatRunnerRow, ChatRunnerRow.id == Message.turn_runner_id)
        .where(Message.role == "user", Message.automation_run_id.is_(None), where)
        .order_by(sa.func.coalesce(Message.turn_queued_at, Message.created_at), Message.id)
        .limit(limit)
    )


async def _turn_totals(db) -> tuple[dict[str, int], float | None]:
    """The true per-state counts and the oldest wait, for a list that was cut."""
    waited = _waited()
    rows = (
        await db.execute(
            sa.select(
                Message.turn_status,
                sa.func.count(),
                sa.func.max(waited).filter(waiting_clause()),
            )
            .where(
                Message.role == "user",
                Message.automation_run_id.is_(None),
                sa.or_(
                    sa.and_(
                        Message.turn_status.in_(
                            (TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)
                        ),
                        Message.heartbeat_ended.is_(False),
                    ),
                    Message.turn_status == TurnStatus.PAUSED.value,
                ),
            )
            .group_by(Message.turn_status)
        )
    ).all()
    counts = dict.fromkeys(_TURN_STATES, 0)
    oldest = None
    for status, n, wait in rows:
        counts[status] = n
        if status == TurnStatus.QUEUED.value:
            oldest = wait
    return counts, oldest


async def platform_activity() -> PlatformActivity:
    """The platform's live activity. The turn's ``persona_names`` are the
    conversation's selected personas (the answering persona is not stored per
    turn). ``started_at`` is when the prompt was stored, ``queued_at`` when the
    attempt entered the queue."""
    async with session() as db:
        now: datetime = (await db.execute(sa.select(sa.func.clock_timestamp()))).scalar_one()
        max_connections = int((await db.execute(sa.text("SHOW max_connections"))).scalar_one())
        pg_rows = (await db.execute(sa.text(PG_STAT_ACTIVITY_SQL))).all()
        process_rows = (
            await db.execute(
                sa.select(ProcessActivityRow)
                .where(
                    ProcessActivityRow.updated_at
                    >= sa.func.clock_timestamp() - timedelta(seconds=PROCESS_ACTIVITY_STALE_SECONDS)
                )
                .order_by(ProcessActivityRow.started_at, ProcessActivityRow.id)
            )
        ).scalars()
        processes = list(process_rows)
        limit = PLATFORM_ACTIVITY_TURNS_LIMIT
        # Two statements, each on its own partial index: queued/running prompts
        # (ix_messages_turn_active / _queue), paused ones (ix_messages_turn_paused).
        fetched = [
            *(await db.execute(_turns_stmt(paused=False, limit=limit + 1))).all(),
            *(await db.execute(_turns_stmt(paused=True, limit=limit + 1))).all(),
        ]
        fetched.sort(key=lambda t: (t.queued_at or t.created_at, t.id))
        turns_truncated = len(fetched) > limit
        turn_rows = fetched[:limit]
        if turns_truncated:
            counts, oldest_wait = await _turn_totals(db)
        else:
            counts = {st: sum(1 for t in turn_rows if t.turn_status == st) for st in _TURN_STATES}
            waits = [
                t.waited
                for t in turn_rows
                if t.waiting and t.turn_status == TurnStatus.QUEUED.value
            ]
            oldest_wait = max(waits) if waits else None
        conv_ids = {t.conversation_id for t in turn_rows}
        personas_by_conv: dict[UUID, list[str]] = defaultdict(list)
        if conv_ids:
            for conv_id, name in (
                await db.execute(
                    sa.select(ConversationPersona.conversation_id, Persona.name)
                    .join(Persona, Persona.id == ConversationPersona.persona_id)
                    .where(ConversationPersona.conversation_id.in_(conv_ids))
                    .order_by(ConversationPersona.position, Persona.name)
                )
            ).all():
                personas_by_conv[conv_id].append(name)

    # A queued turn's reason is never stored: ask the queue, once for all
    # queued users (its own logic, not repeated here), outside the session above.
    queued_reasons = await queued_wait_reasons(
        {t.user_id for t in turn_rows if t.turn_status == TurnStatus.QUEUED.value}
    )

    # ---- by state / database totals -------------------------------------
    states = dict.fromkeys(
        ("active", "idle", "idle_in_transaction", "idle_in_transaction_aborted", "other"), 0
    )
    for r in pg_rows:
        states[_STATE_FIELDS.get(r.state or "", "other")] += 1
    database = DatabaseActivity(
        max_connections=max_connections,
        total=len(pg_rows),
        by_state=ConnectionStates(**states),
    )

    # ---- attribution -----------------------------------------------------
    snapshots = {p.id: _parse_snapshot(p.snapshot) for p in processes}
    name_to_process: dict[str, UUID] = {}
    for p in processes:
        name_to_process[p.application_name] = p.id
        name_to_process[p.application_name + BUS_LISTEN_APPLICATION_NAME_SUFFIX] = p.id
    seen_names = {r.application_name for r in pg_rows}
    reason = None
    if processes and not any(n in seen_names for n in name_to_process):
        reason = NO_APPLICATION_NAMES
    else:
        # A pooler that restores application_name keeps the names visible while the
        # backend pids no longer belong to a process: when the snapshots hold
        # connections and none of their pids is a connection carrying the same
        # process's name, no holder can be trusted.
        pg_pairs = {(r.pid, r.application_name) for r in pg_rows}
        claimed = [(p, c.backend_pid) for p in processes for c in snapshots[p.id].connections]
        if claimed and not any(
            (pid, p.application_name) in pg_pairs
            or (pid, p.application_name + BUS_LISTEN_APPLICATION_NAME_SUFFIX) in pg_pairs
            for p, pid in claimed
        ):
            reason = BACKEND_PIDS_UNMATCHED
    available = reason is None
    attribution = AttributionOut(available=available, reason=reason)

    # ---- connections -----------------------------------------------------
    held_by_pid: dict[tuple[UUID, int], ConnectionSnapshot] = {
        (pid_, c.backend_pid): c for pid_, s in snapshots.items() for c in s.connections
    }
    matched_count: dict[UUID, int] = defaultdict(int)
    connections: list[ConnectionOut] = []
    for r in pg_rows:
        process_id = name_to_process.get(r.application_name) if available else None
        holder = None
        if process_id is not None:
            matched_count[process_id] += 1
            held = held_by_pid.get((process_id, r.pid))
            if held is not None:
                holder = _holder_out(held.holder, _seconds(now, held.checked_out_at))
        connections.append(
            ConnectionOut(
                pid=r.pid,
                application_name=r.application_name,
                state=r.state,
                state_seconds=(
                    round(float(r.state_seconds), 1) if r.state_seconds is not None else None
                ),
                wait_event_type=r.wait_event_type,
                wait_event=r.wait_event,
                process_id=process_id,
                listen=r.application_name.endswith(BUS_LISTEN_APPLICATION_NAME_SUFFIX),
                holder=holder,
            )
        )

    # ---- processes -------------------------------------------------------
    processes_out: list[ProcessOut] = []
    for p in processes:
        s = snapshots[p.id]
        processes_out.append(
            ProcessOut(
                id=p.id,
                role=p.role,
                label=p.label,
                application_name=p.application_name,
                started_at=p.started_at,
                updated_at=p.updated_at,
                pool=PoolOut(**s.pool.model_dump()) if s.pool else None,
                listen_connected=s.listen_connected,
                chat_slots=ChatSlotsOut(**s.chat_slots.model_dump()) if s.chat_slots else None,
                model_calls=[_call_out(c, now) for c in s.model_calls],
                tool_calls=[_call_out(c, now) for c in s.tool_calls],
                connections_matched=matched_count.get(p.id, 0) if available else 0,
            )
        )

    # ---- turns -----------------------------------------------------------
    all_model_calls = [c for s in snapshots.values() for c in s.model_calls]
    all_tool_calls = [c for s in snapshots.values() for c in s.tool_calls]
    all_connections = [c for s in snapshots.values() for c in s.connections]

    def _step(turn_id: UUID) -> CurrentStepOut | None:
        calls: list[ModelCallSnapshot | ToolCallSnapshot] = [
            c for c in (*all_model_calls, *all_tool_calls) if c.holder.turn_id == turn_id
        ]
        if not calls:
            return None
        latest = max(calls, key=lambda c: c.started_at)
        out = _call_out(latest, now)
        return CurrentStepOut(
            kind=out.kind,
            name=out.name,
            provider_name=out.provider_name,
            server_display_name=out.server_display_name,
            seconds=out.seconds,
        )

    turns = [
        TurnOut(
            user_id=t.user_id,
            user_display_name=t.display_name,
            user_email=t.email,
            conversation_id=t.conversation_id,
            conversation_short=t.conversation_id.hex[:8],
            persona_names=personas_by_conv.get(t.conversation_id, []),
            state=t.turn_status,
            wait_reason=queued_reasons.get(t.user_id)
            if t.turn_status == TurnStatus.QUEUED.value
            else t.turn_wait_reason,
            queued_at=t.queued_at,
            started_at=t.created_at,
            runner_label=t.runner_label if t.turn_status == TurnStatus.RUNNING.value else None,
            live=bool(t.live),
            heartbeat_seconds=(
                round(float(t.heartbeat_seconds), 1) if t.heartbeat_seconds is not None else None
            ),
            current_step=_step(t.id) if t.live else None,
            connections_held=(
                sum(1 for c in all_connections if c.holder.turn_id == t.id) if available else None
            ),
        )
        for t in turn_rows
    ]

    # ---- other holders ---------------------------------------------------
    groups: dict[tuple[str, str, UUID | None], list[int]] = defaultdict(lambda: [0, 0, 0])
    for index, items in enumerate((all_connections, all_model_calls, all_tool_calls)):
        for item in items:
            h = item.holder
            if h.kind != "turn":
                groups[(h.kind, h.label, h.run_id)][index] += 1
    other_holders = [
        OtherHolderOut(
            kind=kind,
            label=label,
            run_id=run_id,
            connections=counts[0],
            model_calls=counts[1],
            tool_calls=counts[2],
        )
        for (kind, label, run_id), counts in sorted(
            groups.items(), key=lambda kv: (kv[0][0], kv[0][1], str(kv[0][2]))
        )
    ]

    totals = TotalsOut(
        connections_in_use=database.total,
        max_connections=max_connections,
        turns_running=counts[TurnStatus.RUNNING.value],
        turns_queued=counts[TurnStatus.QUEUED.value],
        turns_paused=counts[TurnStatus.PAUSED.value],
        oldest_queue_wait_seconds=round(float(oldest_wait), 1) if oldest_wait is not None else None,
        model_calls=len(all_model_calls),
        tool_calls=len(all_tool_calls),
    )
    return PlatformActivity(
        generated_at=now,
        database=database,
        connections=connections,
        processes=processes_out,
        turns=turns,
        turns_truncated=turns_truncated,
        other_holders=other_holders,
        totals=totals,
        attribution=attribution,
    )
