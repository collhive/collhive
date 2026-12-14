# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""Platform activity, the read side: the service against a real
database (pg_stat_activity, process_activity rows, turn state), attribution,
the no-content guarantee, the admin route and the Admin Assistant tool."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine

from backend.activity.snapshot import (
    ChatSlotsSnapshot,
    ConnectionSnapshot,
    HolderSnapshot,
    ModelCallSnapshot,
    PoolSnapshot,
    ProcessSnapshot,
    ToolCallSnapshot,
)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.auth.jwt import get_current_user
from backend.db.models.conversations import ConversationPersona, Message
from backend.db.models.personas import Persona
from backend.db.models.platform import ProcessActivityRow
from backend.main import create_app
from backend.schemas.platform_activity import PlatformActivity
from backend.services import chat_runners as presence
from backend.services import platform_activity as service
from backend.services import process_activity
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_chat_runner_queue import queued_row
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    ASYNC_URL,
    _truncate_after,
    session_factory,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

SECRET = "TOP-SECRET-7f3a91"
APP_A = "collhive-all-host-a-101"
APP_B = "collhive-chat-host-b-202"


@pytest_asyncio.fixture
async def named_connection():
    """A real held connection whose application_name is APP_A and whose last
    query text contains SECRET."""
    engine = create_async_engine(
        ASYNC_URL, connect_args={"server_settings": {"application_name": APP_A}}
    )
    conn = await engine.connect()
    pid = (await conn.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
    await conn.execute(sa.text(f"SELECT '{SECRET}' AS s"))
    try:
        yield pid
    finally:
        await conn.close()
        await engine.dispose()


def _holder(kind="turn", **kw) -> HolderSnapshot:
    base = dict(kind=kind, user_id=None, conversation_id=None, turn_id=None, run_id=None, label="")
    base.update(kw)
    return HolderSnapshot(**base)


async def _put_process(pid_: uuid.UUID, app: str, snapshot: ProcessSnapshot, *, role="all"):
    await process_activity.upsert_process_activity(
        pid_,
        role=role,
        label=f"{app}:1",
        application_name=app,
        started_at=datetime.now(UTC) - timedelta(minutes=5),
        snapshot=snapshot.model_dump(mode="json"),
    )


def _snap(**kw) -> ProcessSnapshot:
    base = dict(
        pool=PoolSnapshot(size=5, checked_out=1, overflow=0, max_overflow=10),
        listen_connected=True,
        chat_slots=ChatSlotsSnapshot(in_use=1, cap=32),
        connections=[],
        model_calls=[],
        tool_calls=[],
    )
    base.update(kw)
    return ProcessSnapshot(**base)


async def _persona(maker, name: str, conv_id: uuid.UUID, position: int):
    async with maker() as s:
        p = Persona(name=name)
        s.add(p)
        await s.flush()
        s.add(ConversationPersona(conversation_id=conv_id, persona_id=p.id, position=position))
        await s.commit()


async def _world(maker, backend_pid: int):
    """Two live processes (one owning a real connection), one stale, a queued and
    a running turn with snapshot-held connections and calls, an automation run
    and a request holder."""
    user_q = await _make_user(maker)
    user_r = await _make_user(maker)
    conv_q = await _make_conversation(maker, user_q.id)
    conv_r = await _make_conversation(maker, user_r.id)
    await _persona(maker, "Support", conv_r.id, 0)
    await _persona(maker, "Finance", conv_r.id, 1)
    queued = await queued_row(maker, user_q.id, conv_q.id, age_seconds=30)
    running = await queued_row(maker, user_r.id, conv_r.id, status="running")
    runner_id = uuid.uuid4()
    await presence.register_runner(runner_id, "chat-runner-1:41", 32)
    async with maker() as s:
        await s.execute(
            sa.update(Message).where(Message.id == running.id).values(turn_runner_id=runner_id)
        )
        await s.commit()

    now = datetime.now(UTC)
    run_id = uuid.uuid4()
    p1, p2, stale = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    turn_holder = _holder(user_id=user_r.id, conversation_id=conv_r.id, turn_id=running.id)
    await _put_process(
        p1,
        APP_A,
        _snap(
            connections=[
                ConnectionSnapshot(
                    backend_pid=backend_pid,
                    holder=turn_holder,
                    checked_out_at=now - timedelta(seconds=4),
                ),
                ConnectionSnapshot(
                    backend_pid=999001,
                    holder=turn_holder,
                    checked_out_at=now - timedelta(seconds=2),
                ),
                ConnectionSnapshot(
                    backend_pid=999002,
                    holder=_holder("automation_run", run_id=run_id, label="run"),
                    checked_out_at=now,
                ),
            ],
            model_calls=[
                ModelCallSnapshot(
                    model_id=None,
                    model_display_name="Old model",
                    provider_name="P",
                    holder=turn_holder,
                    started_at=now - timedelta(seconds=50),
                ),
            ],
            tool_calls=[
                ToolCallSnapshot(
                    tool_name="search_docs",
                    mcp_server_id=None,
                    server_display_name="Docs",
                    holder=turn_holder,
                    started_at=now - timedelta(seconds=7),
                ),
            ],
        ),
    )
    await _put_process(
        p2,
        APP_B,
        _snap(
            connections=[
                ConnectionSnapshot(
                    backend_pid=999003,
                    holder=_holder("request", label="GET /api/x/{id}"),
                    checked_out_at=now,
                ),
                ConnectionSnapshot(
                    backend_pid=999004,
                    holder=_holder("request", label="GET /api/x/{id}"),
                    checked_out_at=now,
                ),
            ],
            model_calls=[
                ModelCallSnapshot(
                    model_id=None,
                    model_display_name="Auto model",
                    provider_name=None,
                    holder=_holder("automation_run", run_id=run_id, label="run"),
                    started_at=now,
                )
            ],
        ),
        role="chat",
    )
    await _put_process(stale, "collhive-all-stale-1", _snap())
    async with maker() as s:
        await s.execute(
            sa.update(ProcessActivityRow)
            .where(ProcessActivityRow.id == stale)
            .values(updated_at=sa.func.clock_timestamp() - timedelta(minutes=5))
        )
        await s.commit()
    return dict(
        p1=p1, p2=p2, stale=stale, queued=queued, running=running, user_q=user_q, user_r=user_r,
        conv_q=conv_q, conv_r=conv_r, run_id=run_id,
    )  # fmt: skip


@pytest.mark.asyncio
async def test_the_service_reports_processes_turns_holders_and_totals(
    session_factory, named_connection
):
    w = await _world(session_factory, named_connection)
    out = await service.platform_activity()

    assert out.attribution.available is True and out.attribution.reason is None
    # The stale process is left out.
    assert {p.id for p in out.processes} == {w["p1"], w["p2"]}
    p1 = next(p for p in out.processes if p.id == w["p1"])
    assert p1.connections_matched == 1 and p1.role == "all"
    assert p1.chat_slots.cap == 32 and p1.pool.size == 5
    assert [c.name for c in p1.tool_calls] == ["search_docs"]
    assert p1.tool_calls[0].seconds >= 7 and p1.tool_calls[0].server_display_name == "Docs"

    # The real connection is matched to its process and its holder.
    conn = next(c for c in out.connections if c.pid == named_connection)
    assert conn.application_name == APP_A and conn.process_id == w["p1"]
    assert conn.listen is False
    assert conn.holder.kind == "turn" and conn.holder.turn_id == w["running"].id
    assert conn.holder.held_seconds >= 4
    assert conn.state in ("idle", "idle in transaction")
    assert out.database.total == len(out.connections) >= 1
    assert out.database.max_connections >= out.database.total

    turns = {t.conversation_id: t for t in out.turns}
    q, r = turns[w["conv_q"].id], turns[w["conv_r"].id]
    assert q.state == "queued" and q.current_step is None and q.queued_at is not None
    assert q.user_email == w["user_q"].email and q.conversation_short == w["conv_q"].id.hex[:8]
    assert q.runner_label is None
    assert r.state == "running" and r.runner_label == "chat-runner-1:41"
    assert r.persona_names == ["Support", "Finance"]  # the selection order
    # Latest call in flight for that turn: the tool, not the older model call.
    assert r.current_step.kind == "tool" and r.current_step.name == "search_docs"
    assert r.current_step.server_display_name == "Docs" and r.current_step.seconds >= 7
    assert r.connections_held == 2 and q.connections_held == 0

    groups = {(o.kind, o.label): o for o in out.other_holders}
    req = groups[("request", "GET /api/x/{id}")]
    assert (req.connections, req.model_calls, req.tool_calls) == (2, 0, 0)
    run = groups[("automation_run", "run")]
    assert run.run_id == w["run_id"] and (run.connections, run.model_calls) == (1, 1)
    assert all(o.kind != "turn" for o in out.other_holders)

    t = out.totals
    assert (t.turns_running, t.turns_queued) == (1, 1)
    assert t.oldest_queue_wait_seconds >= 30
    assert (t.model_calls, t.tool_calls) == (2, 1)
    assert t.connections_in_use == out.database.total


@pytest.mark.asyncio
async def test_attribution_unavailable_hides_process_holder_and_connections_held(
    session_factory, named_connection
):
    w = await _world(session_factory, named_connection)
    # Every process now carries a name no connection has (a pooler hides them).
    async with session_factory() as s:
        await s.execute(
            sa.update(ProcessActivityRow).values(
                application_name=sa.func.concat("pooled-", ProcessActivityRow.id)
            )
        )
        await s.commit()
    out = await service.platform_activity()
    assert out.attribution.available is False
    assert out.attribution.reason == "no_application_names"
    assert all(c.process_id is None and c.holder is None for c in out.connections)
    assert all(p.connections_matched == 0 for p in out.processes)
    assert all(t.connections_held is None for t in out.turns)
    # Calls come from the snapshot, which needs no attribution.
    r = next(t for t in out.turns if t.conversation_id == w["conv_r"].id)
    assert r.current_step is not None


@pytest.mark.asyncio
async def test_no_processes_means_attribution_is_not_in_question(session_factory):
    out = await service.platform_activity()
    assert out.attribution.available is True and out.processes == []
    assert out.turns == []


@pytest.mark.asyncio
async def test_the_listen_connection_matches_its_process(session_factory):
    engine = create_async_engine(
        ASYNC_URL, connect_args={"server_settings": {"application_name": APP_A + ":listen"}}
    )
    async with engine.connect() as conn:
        pid = (await conn.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
        pa = uuid.uuid4()
        await _put_process(pa, APP_A, _snap())
        out = await service.platform_activity()
    await engine.dispose()
    c = next(c for c in out.connections if c.pid == pid)
    assert c.listen is True and c.process_id == pa


def test_the_pg_stat_activity_sql_never_names_query_or_client_addresses():
    sql = service.PG_STAT_ACTIVITY_SQL.lower()
    assert not re.search(r"\bquery\b", sql)
    assert "client_addr" not in sql and "client_hostname" not in sql
    assert "*" not in sql


@pytest.mark.asyncio
async def test_nothing_with_content_reaches_the_response(session_factory, named_connection):
    w = await _world(session_factory, named_connection)
    from backend.db.models.conversations import Conversation
    from backend.services._conversations_crypto import encrypt_message_content

    # The conversation's title and the prompt hold the secret (encrypted at rest).
    async with session_factory() as s:
        content = await encrypt_message_content(s, SECRET, w["user_r"].id)
        await s.execute(
            sa.update(Conversation).where(Conversation.id == w["conv_r"].id).values(title=content)
        )
        await s.execute(
            sa.update(Message).where(Message.id == w["running"].id).values(content=content)
        )
        await s.commit()
    # And a session is running a query whose text contains the secret.
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as busy:
        import asyncio

        task = asyncio.create_task(busy.execute(sa.text(f"SELECT pg_sleep(2), '{SECRET}'")))
        await asyncio.sleep(0.4)
        out = await service.platform_activity()
        await task
    await engine.dispose()
    assert any(c.state == "active" for c in out.connections)
    dumped = out.model_dump_json()
    assert SECRET not in dumped and SECRET.lower() not in dumped.lower()
    assert "pg_sleep" not in dumped


def _client(user, *, admin: bool) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    # Only get_current_user is overridden: the REAL get_admin_user gate decides.
    app.dependency_overrides[get_current_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_the_route_is_admin_only_and_matches_the_schema(session_factory, named_connection):
    user = await _make_user(session_factory)
    w = await _world(session_factory, named_connection)
    async with _client(user, admin=False) as client:
        assert (await client.get("/api/admin/platform/activity")).status_code == 403
    async with _client(user, admin=True) as client:
        r = await client.get("/api/admin/platform/activity")
    assert r.status_code == 200
    body = r.json()
    PlatformActivity.model_validate(body)
    assert set(body) == {
        "generated_at",
        "database",
        "connections",
        "processes",
        "turns",
        "turns_truncated",
        "other_holders",
        "totals",
        "attribution",
    }
    assert {t["state"] for t in body["turns"]} == {"queued", "running"}
    assert str(w["p1"]) in {p["id"] for p in body["processes"]}
    assert SECRET not in r.text


@pytest.mark.asyncio
async def test_the_assistant_tool_is_read_only_and_returns_the_route_model(
    session_factory, named_connection
):
    admin = await _make_user(session_factory)
    w = await _world(session_factory, named_connection)
    tool = get_admin_tool("get_platform_activity")
    assert tool is not None and tool.mutating is False
    result = await run_admin_tool(
        tool,
        {},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "success"
    assert isinstance(result.payload, PlatformActivity)
    assert {p.id for p in result.payload.processes} == {w["p1"], w["p2"]}
    json.dumps(result.payload.model_dump(mode="json"))


# --- stale and paused turns, connection attribution ----------------


async def _stale_running_turn(maker, user_id, conv_id, *, minutes=10):
    row = await queued_row(maker, user_id, conv_id, status="running")
    async with maker() as s:
        await s.execute(
            sa.update(Message)
            .where(Message.id == row.id)
            .values(heartbeat_at=sa.func.clock_timestamp() - timedelta(minutes=minutes))
        )
        await s.commit()
    return row


@pytest.mark.asyncio
async def test_a_paused_turn_is_listed_and_counted(session_factory):
    from backend.db.constants import TurnWaitReason
    from backend.services.turn_heartbeat import pause_turn_attempt

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id, status="running")
    async with session_factory() as s:
        claim = (
            await s.execute(sa.select(Message.heartbeat_claim).where(Message.id == row.id))
        ).scalar_one()
    assert await pause_turn_attempt(row.id, claim, user.id, "{}", TurnWaitReason.TOOL_LIMIT)

    out = await service.platform_activity()
    (t,) = out.turns
    assert (t.state, t.wait_reason, t.live) == ("paused", "tool_limit", True)
    assert t.runner_label is None and t.current_step is None
    assert (out.totals.turns_paused, out.totals.turns_running, out.totals.turns_queued) == (1, 0, 0)

    async with _client(user, admin=True) as client:
        body = (await client.get("/api/admin/platform/activity")).json()
    assert [x["state"] for x in body["turns"]] == ["paused"]
    assert body["totals"]["turns_paused"] == 1


@pytest.mark.asyncio
async def test_a_running_turn_with_a_dead_heartbeat_is_listed_not_live_and_has_no_step(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    dead = await _stale_running_turn(session_factory, user.id, conv.id)
    now = datetime.now(UTC)
    holder = _holder(user_id=user.id, conversation_id=conv.id, turn_id=dead.id)
    await _put_process(
        uuid.uuid4(),
        APP_A,
        _snap(
            tool_calls=[
                ToolCallSnapshot(
                    tool_name="t",
                    mcp_server_id=None,
                    server_display_name=None,
                    holder=holder,
                    started_at=now,
                )
            ]
        ),
    )
    out = await service.platform_activity()
    (t,) = out.turns
    assert t.state == "running" and t.live is False
    assert t.heartbeat_seconds >= 590
    assert t.current_step is None


@pytest.mark.asyncio
async def test_a_fresh_running_turn_is_live_with_its_heartbeat_age(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await queued_row(session_factory, user.id, conv.id, status="running")
    (t,) = (await service.platform_activity()).turns
    assert t.live is True and 0 <= t.heartbeat_seconds < 30


@pytest.mark.asyncio
async def test_snapshot_pids_that_no_connection_carries_make_attribution_unavailable(
    session_factory, named_connection
):
    # The name matches a real connection (a pooler restores application_name), but
    # none of the snapshot's backend pids is that process's connection.
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    turn = await queued_row(session_factory, user.id, conv.id, status="running")
    h = _holder(user_id=user.id, conversation_id=conv.id, turn_id=turn.id)
    await _put_process(
        uuid.uuid4(),
        APP_A,
        _snap(
            connections=[
                ConnectionSnapshot(backend_pid=999111, holder=h, checked_out_at=datetime.now(UTC))
            ]
        ),
    )
    out = await service.platform_activity()
    assert out.attribution.available is False
    assert out.attribution.reason == "backend_pids_unmatched"
    assert all(c.holder is None and c.process_id is None for c in out.connections)
    assert out.turns[0].connections_held is None


@pytest.mark.asyncio
async def test_one_matching_pid_keeps_attribution_available(session_factory, named_connection):
    h = _holder("request", label="GET /x")
    now = datetime.now(UTC)
    await _put_process(
        uuid.uuid4(),
        APP_A,
        _snap(
            connections=[
                ConnectionSnapshot(backend_pid=named_connection, holder=h, checked_out_at=now),
                ConnectionSnapshot(backend_pid=999112, holder=h, checked_out_at=now),
            ]
        ),
    )
    out = await service.platform_activity()
    assert out.attribution.available is True


@pytest.mark.asyncio
async def test_totals_match_the_list_and_the_list_is_capped(session_factory):
    from unittest.mock import patch

    user = await _make_user(session_factory)
    for status in ("queued", "queued", "running"):
        conv = await _make_conversation(session_factory, user.id)
        await queued_row(session_factory, user.id, conv.id, status=status, age_seconds=40)
    out = await service.platform_activity()
    states = [t.state for t in out.turns]
    assert out.totals.turns_queued == states.count("queued") == 2
    assert out.totals.turns_running == states.count("running") == 1
    assert out.totals.oldest_queue_wait_seconds >= 40
    assert out.turns_truncated is False

    with patch("backend.services.platform_activity.PLATFORM_ACTIVITY_TURNS_LIMIT", 1):
        cut = await service.platform_activity()
    assert len(cut.turns) == 1 and cut.turns_truncated is True
    # The totals still count every turn.
    assert (cut.totals.turns_queued, cut.totals.turns_running) == (2, 1)
    assert cut.totals.oldest_queue_wait_seconds >= 40


@pytest.mark.asyncio
async def test_the_service_never_selects_a_title_message_content_or_query_text(session_factory):
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    seen: list[str] = []
    real = service.session

    @asynccontextmanager
    async def spy():
        async with real() as db:
            orig = db.execute

            async def execute(stmt, *a, **kw):
                seen.append(str(stmt.compile(dialect=sa.dialects.postgresql.dialect())))
                return await orig(stmt, *a, **kw)

            db.execute = execute
            yield db

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await queued_row(session_factory, user.id, conv.id, status="running")
    with patch("backend.services.platform_activity.session", spy):
        await service.platform_activity()
    assert seen
    joined = "\n".join(seen).lower()
    assert "conversations.title" not in joined
    assert "messages.content" not in joined
    assert "messages.turn_checkpoint" not in joined and "turn_request," not in joined
    assert "pg_stat_activity" in joined and not re.search(r"\bquery\b", joined)


@pytest.mark.asyncio
async def test_a_queued_turn_carries_the_reason_the_queue_gives_one_lookup_per_user(
    session_factory, monkeypatch
):
    """The reason is never stored on the row: no runner alive -> no_runner; a runner
    alive -> capacity; the user's running turns at their limit -> user_limit. One
    ``queued_wait_reasons`` call per poll."""
    from backend.services.chat_turn import get_user_running_turns_limit

    user = await _make_user(session_factory)
    other = await _make_user(session_factory)
    for u in (user, user, other):
        conv = await _make_conversation(session_factory, u.id)
        await queued_row(session_factory, u.id, conv.id, age_seconds=5)

    calls: list[set[uuid.UUID]] = []
    real = service.queued_wait_reasons

    async def counting(user_ids):
        user_ids = set(user_ids)
        calls.append(user_ids)
        return await real(user_ids)

    monkeypatch.setattr(service, "queued_wait_reasons", counting)

    out = await service.platform_activity()
    assert {t.wait_reason for t in out.turns} == {"no_runner"}
    assert calls == [{user.id, other.id}]  # one batch, each user once

    await presence.register_runner(uuid.uuid4(), "chat-runner-1:41", 32)
    out = await service.platform_activity()
    assert {t.wait_reason for t in out.turns} == {"capacity"}

    limit = await get_user_running_turns_limit()
    for _ in range(limit):
        conv = await _make_conversation(session_factory, user.id)
        await queued_row(session_factory, user.id, conv.id, status="running")
    out = await service.platform_activity()
    by_user = {t.user_id: t.wait_reason for t in out.turns if t.state == "queued"}
    assert by_user == {user.id: "user_limit", other.id: "capacity"}


@pytest.mark.asyncio
async def test_the_batch_matches_the_single_reason_and_opens_a_fixed_number_of_sessions(
    session_factory, monkeypatch
):
    from backend.services import chat_runners, chat_turn, turn_queue

    await presence.register_runner(uuid.uuid4(), "chat-runner-1:41", 32)
    limit = await chat_turn.get_user_running_turns_limit()
    full = await _make_user(session_factory)
    for _ in range(limit):
        conv = await _make_conversation(session_factory, full.id)
        await queued_row(session_factory, full.id, conv.id, status="running")
    some = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, some.id)
    await queued_row(session_factory, some.id, conv.id, status="running")
    idle = await _make_user(session_factory)

    users = [full.id, some.id, idle.id]
    batch = await turn_queue.queued_wait_reasons(users)
    assert batch == {full.id: "user_limit", some.id: "capacity", idle.id: "capacity"}
    for u in users:
        assert await turn_queue.queued_wait_reason(u) == batch[u]

    opened = 0
    real = turn_queue.session

    def counting():
        nonlocal opened
        opened += 1
        return real()

    for mod in (turn_queue, chat_runners, chat_turn):
        monkeypatch.setattr(mod, "session", counting)
    await turn_queue.queued_wait_reasons(users[:1])
    few = opened
    opened = 0
    extra = [(await _make_user(session_factory)).id for _ in range(6)]
    await turn_queue.queued_wait_reasons(users + extra)
    assert opened == few <= 3
