"""The admin's running-sandboxes list and Stop:
``backend/services/environment_session_admin.py`` through its REST routes and
the Admin Assistant's tools, against a real database with the runner faked.

Covers: only live rows, no conversation content, the environment filter, the
per-environment count on the environment list, Stop (the row ends
``admin_stopped``, the sandbox is deleted AFTER the commit with no
transaction open, the audit row and the trace row), idempotency, the next
call starting a fresh session, the confirm gate and the migration's enums.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from pydantic_ai import ModelRetry
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend import orchestrator
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import AdminActionType
from backend.db.models.conversations import Conversation
from backend.db.models.environments import EnvironmentSession
from backend.db.models.governance import AdminAction
from backend.environments import dispatch
from backend.environments.context import SessionOwner, session_owner
from backend.main import create_app
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import environment_session_admin as admin_svc
from backend.services import execution_environments as environments_svc
from backend.services.errors import NotFoundError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import (
    SessionRunner,
    make_environment,
    render_tool,
    use_runner,
)
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import (  # noqa: F401
    ASYNC_URL,
    World,
    _run,
    _sessions,
    _trace,
    _world,
    db,
)
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.default_own_automation_persona

_BASE = "/api/admin/tools/environments"


def _app(user):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


def _client(user) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=_app(user)), base_url="http://test")


async def _committed_admin():
    """An admin that exists outside the test's transaction: the audit write
    is a fire-and-forget task on a connection of its own, and its
    ``admin_user_id`` foreign key must find the user."""
    engine = create_async_engine(ASYNC_URL)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            admin = await make_user(s, is_admin=True)
            await s.commit()
            return admin
    finally:
        await engine.dispose()


async def _admin_rows(action: AdminActionType, session_id: uuid.UUID) -> list[AdminAction]:
    """The audit rows for one session, read on a connection of its own (the
    write is committed outside the test's transaction)."""
    await drain_pending_writes()
    engine = create_async_engine(ASYNC_URL)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            result = await s.execute(
                select(AdminAction).where(AdminAction.action_type == action.value)
            )
            return [
                r
                for r in result.scalars().all()
                if r.confirmed_payload["session_id"] == str(session_id)
            ]
    finally:
        await engine.dispose()


# --- the list ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_has_only_live_rows_and_no_conversation_content(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    w.conversation.title = b"SECRET-TITLE-do-not-leak"
    await db.flush()
    await w.call("exec", {"command": "true"})
    run = await _run(db, w.user)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(automation_run_id=run.id))
    # A third, ended session: must not be listed.
    other = Conversation(user_id=w.user.id)
    db.add(other)
    await db.flush()
    await w.call("session_start", owner=SessionOwner(conversation_id=other.id))
    await w.call("session_end", owner=SessionOwner(conversation_id=other.id))
    # A fourth, still starting.
    await db.execute(
        sa.insert(EnvironmentSession).values(
            environment_id=w.env.id,
            conversation_id=(await _new_conversation(db, w.user.id)),
            user_id=w.user.id,
            definition_hash="h",
            status="starting",
        )
    )

    async with _client(admin) as client:
        response = await client.get(f"{_BASE}/sessions")
    assert response.status_code == 200
    body = response.json()
    assert "SECRET-TITLE" not in response.text
    assert len(body) == 3
    assert {r["status"] for r in body} == {"running", "starting"}
    by_kind = {r["owner_kind"]: r for r in body if r["status"] == "running"}
    assert set(by_kind) == {"conversation", "automation_run"}
    assert by_kind["conversation"]["owner_id"] == str(w.conversation.id)
    assert by_kind["automation_run"]["owner_id"] == str(run.id)
    row = by_kind["conversation"]
    assert set(row) == {
        "id",
        "environment",
        "user",
        "owner_kind",
        "owner_id",
        "status",
        "started_at",
        "last_used_at",
        "idle_timeout_seconds",
        "max_lifetime_seconds",
        "idle_expires_at",
        "has_daemons",
        "lifetime_expires_at",
    }
    assert row["environment"] == {"id": str(w.env.id), "display_name": w.env.display_name}
    assert row["user"] == {
        "id": str(w.user.id),
        "email": w.user.email,
        "display_name": w.user.display_name,
    }
    assert (row["idle_timeout_seconds"], row["max_lifetime_seconds"]) == (900, 7200)


async def _new_conversation(session, user_id) -> uuid.UUID:
    conversation = Conversation(user_id=user_id)
    session.add(conversation)
    await session.flush()
    return conversation.id


@pytest.mark.asyncio
async def test_the_expiry_times_are_last_used_plus_idle_and_started_plus_lifetime(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [listed] = await admin_svc.list_live_sessions()
    [row] = await _sessions(db, w.env.id)
    assert listed.idle_expires_at == row.last_used_at + timedelta(seconds=900)
    assert listed.lifetime_expires_at == row.started_at + timedelta(seconds=7200)


@pytest.mark.asyncio
async def test_the_environment_filter_and_the_per_environment_count(db):  # noqa: F811
    w = await _world(db)
    other_env = await make_environment(db, w.runner)
    await w.call("exec", {"command": "true"})
    other_conv = await _new_conversation(db, w.user.id)
    with session_owner(SessionOwner(conversation_id=other_conv)), use_runner(w.runner):
        await dispatch.dispatch_environment_tool(
            other_env.id,
            "exec",
            {"command": "true"},
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            seq_ref=[0],
        )
    second_conv = await _new_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=second_conv))

    assert len(await admin_svc.list_live_sessions()) == 3
    mine = await admin_svc.list_live_sessions(w.env.id)
    assert {s.environment.id for s in mine} == {w.env.id} and len(mine) == 2
    assert len(await admin_svc.list_live_sessions(other_env.id)) == 1
    assert await admin_svc.list_live_sessions(uuid.uuid4()) == []

    admin = await make_user(db, is_admin=True)
    async with _client(admin) as client:
        filtered = await client.get(f"{_BASE}/sessions", params={"environment_id": str(w.env.id)})
        listing = await client.get(_BASE)
        one = await client.get(f"{_BASE}/{w.env.id}")
    assert len(filtered.json()) == 2
    counts = {e["id"]: e["running_sessions"] for e in listing.json()}
    assert counts[str(w.env.id)] == 2 and counts[str(other_env.id)] == 1
    assert one.json()["running_sessions"] == 2

    # An ended session stops counting.
    [first, *_] = await _sessions(db, w.env.id)
    await admin_svc.stop_session(make_actor(admin), first.id)
    async with _client(admin) as client:
        assert (await client.get(f"{_BASE}/{w.env.id}")).json()["running_sessions"] == 1


@pytest.mark.asyncio
async def test_sessions_routes_are_admin_only(db):  # noqa: F811
    user = await make_user(db)
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"{_BASE}/sessions")).status_code == 403
        assert (await client.post(f"{_BASE}/sessions/{uuid.uuid4()}/stop")).status_code == 403


# --- stop -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_ends_the_row_deletes_the_sandbox_and_writes_audit_and_trace(db):  # noqa: F811
    w = await _world(db)
    admin = await _committed_admin()
    await w.call("write_file", {"path": "a.txt", "content": "hi"})
    [row] = await _sessions(db, w.env.id)

    with use_runner(w.runner):
        async with _client(admin) as client:
            response = await client.post(f"{_BASE}/sessions/{row.id}/stop")
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["ended_reason"], body["stopped"]) == (
        "ended",
        "admin_stopped",
        True,
    )
    await db.refresh(row)
    assert (row.status, row.ended_reason) == ("ended", "admin_stopped")
    assert row.ended_at is not None
    assert w.runner.removed == [row.sandbox_id]
    assert row.sandbox_id not in w.runner.sandboxes

    [audit] = await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_STOPPED, row.id)
    assert audit.admin_user_id == admin.id
    assert audit.confirmed_payload["session_id"] == str(row.id)
    assert audit.confirmed_payload["environment_id"] == str(w.env.id)
    assert audit.confirmed_payload["user_id"] == str(w.user.id)
    assert audit.confirmed_payload["owner_kind"] == "conversation"
    assert audit.tables_written == ["environment_sessions"]

    ended = [(t, p) for t, p in await _trace(db, row.id) if t == "environment_session_ended"]
    assert [p["reason"] for _t, p in ended] == ["admin_stopped"]
    assert ended[0][1]["session_id"] == str(row.id)

    async with _client(admin) as client:
        assert (await client.get(f"{_BASE}/sessions")).json() == []


@pytest.mark.asyncio
async def test_stopping_an_ended_session_is_idempotent_and_unknown_is_404(db):  # noqa: F811
    w = await _world(db)
    admin = await _committed_admin()
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    actor = make_actor(admin)
    with use_runner(w.runner):
        first = await admin_svc.stop_session(actor, row.id)
        again = await admin_svc.stop_session(actor, row.id)
    assert first.stopped is True and again.stopped is False
    assert (again.status, again.ended_reason) == ("ended", "admin_stopped")
    # One sandbox delete, one audit row: the repeat did nothing.
    assert w.runner.removed == [row.sandbox_id]
    assert len(await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_STOPPED, row.id)) == 1

    # A session that ended some other way is returned as it is.
    await w.call("session_start")
    await w.call("session_end")
    [_, ended_by_model] = await _sessions(db, w.env.id)
    other = await admin_svc.stop_session(actor, ended_by_model.id)
    assert (other.stopped, other.ended_reason) == (False, "session_end")

    with pytest.raises(NotFoundError):
        await admin_svc.stop_session(actor, uuid.uuid4())
    async with _client(admin) as client:
        assert (await client.post(f"{_BASE}/sessions/{uuid.uuid4()}/stop")).status_code == 404
        repeat = await client.post(f"{_BASE}/sessions/{row.id}/stop")
    assert repeat.status_code == 200 and repeat.json()["stopped"] is False


@pytest.mark.asyncio
async def test_after_a_stop_the_next_call_starts_a_fresh_session_and_says_so(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    await w.call("write_file", {"path": "keep.txt", "content": "precious"})
    [row] = await _sessions(db, w.env.id)
    with use_runner(w.runner):
        await admin_svc.stop_session(make_actor(admin), row.id)

    result = await w.call("exec", {"command": "true"})
    assert "files from any earlier session are gone" in result["note"]
    rows = await _sessions(db, w.env.id)
    assert [r.status for r in rows] == ["ended", "running"]
    assert rows[1].sandbox_id != row.sandbox_id
    assert len(w.runner.created) == 2


@pytest.mark.asyncio
async def test_stopping_a_starting_session_ends_it_and_the_late_start_deletes_its_sandbox(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    inserted = (
        await db.execute(
            sa.insert(EnvironmentSession)
            .values(
                environment_id=w.env.id,
                conversation_id=w.conversation.id,
                user_id=w.user.id,
                definition_hash="h",
                status="starting",
            )
            .returning(EnvironmentSession.id)
        )
    ).scalar_one()
    with use_runner(w.runner):
        stopped = await admin_svc.stop_session(make_actor(admin), inserted)
    assert (stopped.stopped, stopped.ended_reason) == (True, "admin_stopped")
    assert w.runner.removed == []  # it had no sandbox yet
    from backend.services import environment_sessions as sessions

    assert await sessions.mark_running(inserted, "late-sandbox") is False


# --- the order: the delete comes after the commit ----------------------------------------------


@pytest.mark.asyncio
async def test_the_sandbox_is_deleted_after_the_commit_with_no_transaction_open():
    runner = SessionRunner()
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    seen: list[tuple[str, str, int]] = []
    try:
        async with maker() as s:
            admin = await make_user(s, is_admin=True)
            user = await make_user(s)
            await s.commit()
        env = await environments_svc.create_execution_environment(
            make_actor(admin),
            ExecutionEnvironmentCreate(
                display_name=f"Env {uuid.uuid4().hex[:6]}",
                exec_tool_enabled=True,
                tools=[render_tool()],
            ),
        )
        while await orchestrator.run_once(lambda *_: runner):
            pass
        conv_id = uuid.uuid4()
        async with maker() as s:
            await s.execute(
                text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                {"id": conv_id, "u": user.id},
            )
            await s.commit()
        with use_runner(runner), session_owner(SessionOwner(conversation_id=conv_id)):
            await dispatch.dispatch_environment_tool(
                env.id,
                "exec",
                {"command": "true"},
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                seq_ref=[0],
            )
        [live] = await admin_svc.list_live_sessions()

        async def observe(call: str) -> None:
            await drain_pending_writes()
            async with observer.connect() as conn:
                state = (
                    await conn.execute(
                        text("SELECT status FROM environment_sessions WHERE id = :i"),
                        {"i": live.id},
                    )
                ).scalar_one()
                idle_tx = (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                            "current_database() AND state LIKE 'idle in transaction%' "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                ).scalar_one()
            seen.append((call, state, idle_tx))

        runner.observe = observe
        with use_runner(runner):
            await admin_svc.stop_session(make_actor(admin), live.id)
        removes = [entry for entry in seen if entry[0] == "remove_sandbox"]
        assert len(removes) == 1, seen
        assert removes[0][1:] == ("ended", 0), seen
    finally:
        await observer.dispose()
        await engine.dispose()
        await clean_committed_world()


# --- stop during a start, through _start (committed worlds) ------------------------------------


async def _committed_world(runner: SessionRunner):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        admin = await make_user(s, is_admin=True)
        user = await make_user(s)
        await s.commit()
    env = await environments_svc.create_execution_environment(
        make_actor(admin),
        ExecutionEnvironmentCreate(
            display_name=f"Env {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=True,
            tools=[render_tool()],
        ),
    )
    while await orchestrator.run_once(lambda *_: runner):
        pass
    conv_id = uuid.uuid4()
    async with maker() as s:
        await s.execute(
            text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
            {"id": conv_id, "u": user.id},
        )
        await s.commit()
    return engine, admin, user, env, conv_id


_WAIT_SECONDS = 30


@pytest.mark.asyncio
async def test_stopping_a_session_while_its_sandbox_is_being_created_deletes_that_sandbox():
    """The call is inside ``_start`` (the runner's create is gated) when the
    admin stops the ``starting`` row; once the create returns, ``mark_running``
    fails and ``_start`` deletes the sandbox it just made, and the model is
    told the start failed."""
    runner = SessionRunner()
    engine, admin, user, env, conv_id = await _committed_world(runner)
    call: asyncio.Task | None = None
    try:
        runner.create_gate = asyncio.Event()
        with use_runner(runner), session_owner(SessionOwner(conversation_id=conv_id)):
            call = asyncio.create_task(
                dispatch.dispatch_environment_tool(
                    env.id,
                    "exec",
                    {"command": "true"},
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    seq_ref=[0],
                )
            )
            # Wait for the condition, not a count of sleeps: a loaded host is
            # slow, not wrong. A finished call means it failed
            # before the sandbox was created, so say so instead of waiting.
            rows: list = []
            deadline = asyncio.get_running_loop().time() + _WAIT_SECONDS
            while True:
                rows = await admin_svc.list_live_sessions()
                if rows and runner.created:
                    break
                assert not call.done(), f"the call ended before its sandbox was created: {call!r}"
                assert asyncio.get_running_loop().time() < deadline, (
                    f"no starting session with a created sandbox after {_WAIT_SECONDS}s "
                    f"(rows={rows!r}, created={runner.created!r})"
                )
                await asyncio.sleep(0.02)
            [live] = rows
            assert live.status == "starting" and runner.created
            stopped = await admin_svc.stop_session(make_actor(admin), live.id)
            assert (stopped.stopped, stopped.ended_reason) == (True, "admin_stopped")
            runner.create_gate.set()
            with pytest.raises(ModelRetry):
                await asyncio.wait_for(call, 30)
        # Nothing is left running, and the sandbox _start made was deleted.
        assert runner.sandboxes == {}
        assert len(runner.removed) == 1
        assert await admin_svc.list_live_sessions() == []
    finally:
        # Whatever failed above, the call task must be finished BEFORE the
        # cleanup: its open transaction holds a lock the drain and the TRUNCATE
        # below would otherwise wait on, and nothing else would ever end it.
        if call is not None:
            call.cancel()
            await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 30)
        await engine.dispose()
        await clean_committed_world()


@pytest.mark.asyncio
async def test_a_slow_audit_write_is_drained_before_the_cleanup_truncate(monkeypatch):
    """The audit write ``create_execution_environment`` schedules
    holds a row lock until it commits; the cleanup must wait for it (drain)
    and must not block the loop (thread), or the TRUNCATE hangs or times out."""
    import threading
    import time

    import backend.telemetry.writer as writer
    from backend.services import audit
    from backend.tests.integration import conftest as it_conftest

    events: dict[str, list] = {"insert_commit": [], "truncate_start": [], "truncate_thread": []}

    async def slow_insert(action_id, admin_user_id, action_type, status, **kwargs):
        async with audit.AsyncSessionLocal() as audit_db:
            audit_db.add(
                audit.AdminAction(
                    id=action_id,
                    admin_user_id=admin_user_id,
                    action_type=action_type.value,
                    status=status.value,
                    **kwargs,
                )
            )
            await audit_db.flush()
            await asyncio.sleep(2)
            await audit_db.commit()
            events["insert_commit"].append(time.monotonic())

    real_truncate = it_conftest.truncate_test_data

    def recording_truncate():
        events["truncate_start"].append(time.monotonic())
        events["truncate_thread"].append(threading.current_thread() is threading.main_thread())
        real_truncate()

    monkeypatch.setattr(writer, "_insert_admin_action", slow_insert)
    monkeypatch.setattr(it_conftest, "truncate_test_data", recording_truncate)
    engine, *_ = await _committed_world(SessionRunner())
    try:
        pass
    finally:
        await engine.dispose()
        await clean_committed_world()
    # The patch is live (the write happened, once), the drain made the TRUNCATE
    # wait for its commit, and the TRUNCATE ran off the event-loop thread.
    assert len(events["insert_commit"]) == 1, events
    assert len(events["truncate_start"]) == 1, events
    assert events["insert_commit"][0] <= events["truncate_start"][0], events
    assert events["truncate_thread"] == [False], events


# --- the Admin Assistant ----------------------------------------------------------------------


async def _tool(name: str, args: dict, actor, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        get_admin_tool(name),
        args,
        actor=actor,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        **kwargs,
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


@pytest.mark.asyncio
async def test_the_assistant_lists_read_only_and_stop_waits_for_the_confirm(db):  # noqa: F811
    w = await _world(db)
    admin = await _committed_admin()
    actor = make_actor(admin)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)

    assert get_admin_tool("list_environment_sessions").mutating is False
    assert get_admin_tool("stop_environment_session").mutating is True

    listed = await _tool("list_environment_sessions", {}, actor)
    assert listed.status == "success"
    assert [str(s.id) for s in listed.payload] == [str(row.id)]
    filtered = await _tool(
        "list_environment_sessions", {"environment_id": str(uuid.uuid4())}, actor
    )
    assert filtered.payload == []

    args = {"session_id": str(row.id)}
    asked: list[str] = []

    async def decline(tool, a):
        asked.append(tool.name)
        return False

    async def approve(tool, a):
        asked.append(tool.name)
        return True

    with use_runner(w.runner):
        declined = await _tool("stop_environment_session", args, actor, confirm_cb=decline)
        blocked = await _tool("stop_environment_session", args, actor)
    assert declined.status == "declined" and blocked.status != "success"
    await db.refresh(row)
    assert row.status == "running" and w.runner.removed == []
    assert await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_STOPPED, row.id) == []

    with use_runner(w.runner):
        done = await _tool("stop_environment_session", args, actor, confirm_cb=approve)
    assert done.status == "success", done.error
    assert done.payload.stopped is True and done.payload.ended_reason == "admin_stopped"
    assert asked == ["stop_environment_session", "stop_environment_session"]
    await db.refresh(row)
    assert (row.status, row.ended_reason) == ("ended", "admin_stopped")
    assert w.runner.removed == [row.sandbox_id]
    assert len(await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_STOPPED, row.id)) == 1

    missing = await _tool(
        "stop_environment_session", {"session_id": str(uuid.uuid4())}, actor, confirm_cb=approve
    )
    assert missing.status != "success"
