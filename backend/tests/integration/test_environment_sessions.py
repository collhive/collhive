"""Execution-environment sessions in chat: the
dispatch (``backend/environments/dispatch.py``) and the session service
(``backend/services/environment_sessions.py``) against a real database, with
the runner faked (``backend/tests/fixtures/environment_sessions.py``).

Covers: auto-start on any tool and reuse (one sandbox), ``session_start`` /
``session_end``, the ceilings and their refusal row, the declared tool's
argument checks and ``render_argv`` refusals (nothing reaches the runner),
``exec``, the file tools and path confinement, the 410 restart, the
force-stopped sandbox, the ``environment_status`` frames, no owner / no
runner, the reconcile both ways, and the conversation / retention /
environment / run end paths. The concurrency races: ``..._concurrency.py``;
the persona run (prompt, repeat-call guard, no open transaction):
``test_environment_sessions_persona.py``; a real daemon:
``test_environment_sessions_docker.py``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.constants import (
    ENVIRONMENT_READ_FILE_MAX_BYTES,
    ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
    ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS,
    ENVIRONMENTS_UNAVAILABLE_MESSAGE,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    TraceEventType,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.environments import EnvironmentSession
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.platform import SystemConfig
from backend.db.models.tenant import TenantConfig
from backend.environments import dispatch
from backend.environments.context import (
    SessionOwner,
    environment_status_cb,
    session_owner,
)
from backend.sandbox_runner.schemas import ExecResponse
from backend.services import conversations as conversations_svc
from backend.services import environment_sessions as sessions
from backend.services import execution_environments as environments_svc
from backend.services._conversations_persistence import reap_expired_conversations
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import (
    SessionRunner,
    make_conversation,
    make_environment,
    use_runner,
)
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


class World:
    def __init__(self, runner: SessionRunner, env: Any, user: Any, conversation: Any) -> None:
        self.runner = runner
        self.env = env
        self.user = user
        self.conversation = conversation
        self.audit_event_id = uuid.uuid4()
        self.seq = [0]
        self.frames: list[dict] = []

    @property
    def owner(self) -> SessionOwner:
        return SessionOwner(conversation_id=self.conversation.id)

    async def call(self, tool: str, args: dict | None = None, *, owner=None) -> Any:
        async def send(frame: dict) -> None:
            self.frames.append(frame)

        token = environment_status_cb.set(send)
        try:
            with session_owner(owner or self.owner), use_runner(self.runner):
                return await dispatch.dispatch_environment_tool(
                    self.env.id,
                    tool,
                    args or {},
                    user_id=self.user.id,
                    audit_event_id=self.audit_event_id,
                    seq_ref=self.seq,
                )
        finally:
            environment_status_cb.reset(token)


async def _world(db: AsyncSession, **env_overrides: Any) -> World:
    runner = SessionRunner()
    env = await make_environment(db, runner, **env_overrides)
    user = await make_user(db)
    conversation = await make_conversation(db, user.id)
    return World(runner, env, user, conversation)


async def _sessions(db: AsyncSession, environment_id) -> list[EnvironmentSession]:
    rows = (
        (
            await db.execute(
                select(EnvironmentSession)
                .where(EnvironmentSession.environment_id == environment_id)
                .order_by(EnvironmentSession.started_at)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        await db.refresh(row)
    return list(rows)


async def _trace(db: AsyncSession, audit_event_id) -> list[tuple[str, dict]]:
    await drain_pending_writes()
    rows = await db.execute(
        select(AgentTraceEvent.event_type, AgentTraceEvent.payload)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [(t, p) for t, p in rows.all()]


# --- auto-start and reuse ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_first_call_to_any_tool_starts_the_session_and_later_calls_reuse_it(db):
    w = await _world(db)
    result = await w.call("convert", {"input": "a.png", "width": 800, "quality": 70})

    assert result["exit_code"] == 0
    assert result["timed_out"] is False and result["truncated"] is False
    assert "note" not in result  # the owner's first session: nothing was lost
    assert len(w.runner.created) == 1
    created = w.runner.created[0]
    assert created.idle_ttl == 900 and created.max_lifetime == 7200
    sandbox_id, argv, timeout = w.runner.execs[0]
    assert argv == ["convert", "a.png", "-resize", "800x", "-quality", "70"]
    assert timeout == 30.0

    # Reused: one sandbox, whatever tool comes next.
    await w.call("exec", {"command": "ls"})
    await w.call("write_file", {"path": "out/x.txt", "content": "hi"})
    assert (await w.call("read_file", {"path": "out/x.txt"}))["content"] == "hi"
    assert len(w.runner.created) == 1
    assert {sid for sid, _, _ in w.runner.execs} == {sandbox_id}
    assert w.runner.execs[1][1] == ["/bin/sh", "-c", "ls"]

    rows = await _sessions(db, w.env.id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.status, row.sandbox_id, row.conversation_id) == (
        "running",
        sandbox_id,
        w.conversation.id,
    )
    assert row.user_id == w.user.id and row.automation_run_id is None
    assert created.session_id == sessions.sandbox_label(await sessions.install_id(), str(row.id))
    assert row.definition_hash == w.env.image_hash
    assert row.last_used_at >= row.started_at

    # The start's frames, and one started trace row.
    assert w.frames == [
        {
            "type": "environment_status",
            "environment_id": str(w.env.id),
            "environment": w.env.display_name,
            "state": "starting",
        },
        {
            "type": "environment_status",
            "environment_id": str(w.env.id),
            "environment": w.env.display_name,
            "state": "ready",
        },
    ]
    trace = await _trace(db, w.audit_event_id)
    assert [t for t, _ in trace] == [TraceEventType.ENVIRONMENT_SESSION_STARTED.value]
    assert trace[0][1] == {
        "session_id": str(row.id),
        "environment_id": str(w.env.id),
        "environment": w.env.display_name,
        "owner": f"conversation:{w.conversation.id}",
    }


@pytest.mark.asyncio
async def test_session_start_reports_the_timeouts_and_is_reused_after(db):
    w = await _world(db, idle_timeout_seconds=600, max_lifetime_seconds=3600)
    first = await w.call("session_start")
    assert first["status"] == "started"
    assert first["environment"] == w.env.display_name
    assert (first["idle_timeout_seconds"], first["max_lifetime_seconds"]) == (600, 3600)

    second = await w.call("session_start")
    assert second["status"] == "reused"
    assert second["started_at"] == first["started_at"]
    assert len(w.runner.created) == 1
    # A reuse asks the runner whether the sandbox is still there.
    assert w.runner.heartbeats == [next(iter(w.runner.sandboxes))]


@pytest.mark.asyncio
async def test_another_conversation_gets_its_own_session(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    assert len(w.runner.created) == 2
    assert len({row.conversation_id for row in await _sessions(db, w.env.id)}) == 2


@pytest.mark.asyncio
async def test_session_end_erases_the_session_and_the_next_call_starts_a_new_one(db):
    w = await _world(db)
    await w.call("write_file", {"path": "a.txt", "content": "1"})
    sandbox_id = next(iter(w.runner.sandboxes))

    assert await w.call("session_end") == {"status": "ended", "environment": w.env.display_name}
    assert w.runner.removed == [sandbox_id]
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "session_end")
    assert row.ended_at is not None

    assert await w.call("session_end") == {
        "status": "not_running",
        "environment": w.env.display_name,
    }
    result = await w.call("exec", {"command": "true"})
    assert "earlier session are gone" in result["note"] or "earlier session" in result["note"]
    assert len(w.runner.created) == 2
    trace = [t for t, _ in await _trace(db, w.audit_event_id)]
    assert trace == [
        TraceEventType.ENVIRONMENT_SESSION_STARTED.value,
        TraceEventType.ENVIRONMENT_SESSION_ENDED.value,
        TraceEventType.ENVIRONMENT_SESSION_STARTED.value,
    ]


# --- a sandbox gone (the runner's 410) ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_gone_sandbox_ends_the_session_and_the_call_runs_in_a_new_one(db):
    w = await _world(db)
    await w.call("write_file", {"path": "a.txt", "content": "1"})
    [row] = await _sessions(db, w.env.id)
    w.runner.kill(row.sandbox_id)  # the runner's idle sweep
    # The row's own clock says it was idle past the timeout.
    await db.execute(
        update(EnvironmentSession)
        .where(EnvironmentSession.id == row.id)
        .values(last_used_at=datetime.now(UTC) - timedelta(seconds=901))
    )

    result = await w.call("exec", {"command": "ls"})

    assert result["exit_code"] == 0
    assert "had ended (it was idle too long)" in result["note"]
    assert "files from the earlier session are gone" in result["note"]
    rows = await _sessions(db, w.env.id)
    assert [(r.status, r.ended_reason) for r in rows] == [("ended", "idle"), ("running", None)]
    assert len(w.runner.created) == 2
    assert w.runner.execs[-1][0] == rows[1].sandbox_id


@pytest.mark.asyncio
async def test_session_start_on_a_gone_sandbox_starts_a_new_one(db):
    w = await _world(db)
    await w.call("session_start")
    [row] = await _sessions(db, w.env.id)
    w.runner.kill(row.sandbox_id)

    result = await w.call("session_start")

    assert result["status"] == "started"
    assert "earlier session" in result["note"]
    rows = await _sessions(db, w.env.id)
    assert [(r.status, r.ended_reason) for r in rows] == [("ended", "gone"), ("running", None)]


@pytest.mark.asyncio
async def test_a_destroyed_sandbox_ends_the_session_force_stopped(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    w.runner.exec_outcome = "sandbox_destroyed"
    result = await w.call("exec", {"command": ":(){ :|:& };:"})
    assert "session was destroyed" in result["note"]
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "force_stopped")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "flag", "why"),
    [("timeout", "timed_out", "past its timeout"), ("output_limit", "truncated", "more output")],
)
async def test_a_stopped_command_says_every_process_was_stopped(db, outcome, flag, why):
    w = await _world(db)
    w.runner.exec_outcome = outcome
    result = await w.call("exec", {"command": "sleep 999"})
    assert result[flag] is True
    assert why in result["note"]
    assert "every process your commands started in the sandbox" in result["note"]
    [row] = await _sessions(db, w.env.id)
    assert row.status == "running"  # a force-stop keeps the session


@pytest.mark.asyncio
async def test_long_output_is_clipped_and_marked_truncated(db):
    w = await _world(db)
    big = "HEAD-LINE\n" + "x" * (ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS + 10) + "\nTAIL-LINE"
    w.runner.exec_result = lambda argv: ExecResponse(
        outcome="completed", exit_code=3, stdout=big, stderr="e"
    )
    result = await w.call("exec", {"command": "yes"})
    out = result["stdout"]
    # The clip keeps the start AND the end around a marker, within the cap.
    assert len(out) <= ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS
    assert "KB cut from the middle of the output" in out
    assert out.startswith("HEAD-LINE\n") and out.endswith("\nTAIL-LINE")
    assert result["truncated"] is True and result["exit_code"] == 3 and result["stderr"] == "e"


# --- refusals before the runner ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({"input": "a.png"}, "'width' is needed"),  # render_argv: missing_value
        ({"input": "-rf", "width": 1}, "-"),  # render_argv: leading_dash
        ({"input": "a.png", "width": "800"}, "must be an integer"),  # render_argv: wrong_type
        ({"input": "a.png", "width": 0}, "at least 1"),
        ({"input": "a.png", "width": 5000}, "at most 4000"),
        ({"input": "a.png", "width": 8, "mode": "slow"}, "one of"),
        ({"input": "a" * 41, "width": 8}, "at most 40 characters"),
        ({"input": "a.png", "width": 8, "colour": "red"}, "Unknown argument 'colour'"),
    ],
)
async def test_a_call_that_cannot_render_is_a_model_retry_and_starts_nothing(db, args, says):
    w = await _world(db)
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("convert", args)
    assert says in str(exc_info.value)
    assert w.runner.created == [] and w.runner.execs == []
    assert await _sessions(db, w.env.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["../etc/passwd", "/etc/passwd", "a/../../x", "/work", "/workx/a", "", "a\x00b", "//work/a"],
)
async def test_file_paths_are_confined_to_work(db, path):
    w = await _world(db)
    with pytest.raises(ModelRetry):
        await w.call("read_file", {"path": path})
    with pytest.raises(ModelRetry):
        await w.call("write_file", {"path": path, "content": "x"})
    assert w.runner.runner_calls == 0


@pytest.mark.parametrize(
    ("path", "confined"),
    [
        ("a.txt", "/work/a.txt"),
        ("out/../b.txt", "/work/b.txt"),
        ("/work/c/d.txt", "/work/c/d.txt"),
        ("./e", "/work/e"),
    ],
)
def test_confine_path_normalises_under_work(path, confined):
    assert dispatch.confine_path(path) == confined


@pytest.mark.asyncio
async def test_read_file_caps_what_the_model_gets_and_reports_a_missing_file(db):
    w = await _world(db)
    await w.call("session_start")
    sandbox_id = next(iter(w.runner.sandboxes))
    w.runner.files[sandbox_id]["/work/big.bin"] = b"\xff" + b"a" * ENVIRONMENT_READ_FILE_MAX_BYTES
    result = await w.call("read_file", {"path": "big.bin"})
    assert result["truncated"] is True
    assert result["size_bytes"] == ENVIRONMENT_READ_FILE_MAX_BYTES + 1
    assert result["content"].startswith("�")  # invalid UTF-8 replaced, never a crash
    with pytest.raises(ModelRetry, match="No such file"):
        await w.call("read_file", {"path": "nope.txt"})


@pytest.mark.asyncio
async def test_write_file_refuses_oversized_content(db):
    w = await _world(db)
    with pytest.raises(ModelRetry, match="at most"):
        await w.call("write_file", {"path": "a", "content": "x" * (1024 * 1024 + 1)})
    assert w.runner.writes == []


@pytest.mark.asyncio
async def test_exec_is_refused_when_the_environment_has_none(db):
    w = await _world(db, exec_tool_enabled=False)
    with pytest.raises(ModelRetry, match="no exec tool"):
        await w.call("exec", {"command": "true"})
    assert w.runner.created == []


@pytest.mark.asyncio
async def test_no_owner_is_refused_with_a_clear_message(db):
    w = await _world(db)
    with use_runner(w.runner), pytest.raises(ModelRetry) as exc_info:
        await dispatch.dispatch_environment_tool(
            w.env.id, "exec", {"command": "true"}, user_id=w.user.id,
            audit_event_id=uuid.uuid4(), seq_ref=[0],
        )  # fmt: skip
    assert str(exc_info.value) == dispatch.NO_OWNER_MESSAGE
    assert w.runner.created == []


@pytest.mark.asyncio
async def test_no_runner_configured_is_the_unavailable_message(db, monkeypatch):
    w = await _world(db)

    with session_owner(w.owner), pytest.raises(ModelRetry) as exc_info:
        await dispatch.dispatch_environment_tool(
            w.env.id, "exec", {"command": "true"}, user_id=w.user.id,
            audit_event_id=uuid.uuid4(), seq_ref=[0],
        )  # fmt: skip
    assert str(exc_info.value) == ENVIRONMENTS_UNAVAILABLE_MESSAGE


# --- the ceilings -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_environment_ceiling_refuses_with_a_frame_and_a_trace_row(db):
    w = await _world(db, max_instances=1)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    w.frames.clear()
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    message = str(exc_info.value)
    assert "maximum of 1 running session" in message and "instance ceiling" in message
    assert w.frames == [
        {
            "type": "environment_status",
            "environment_id": str(w.env.id),
            "environment": w.env.display_name,
            "state": "failed",
            # The employee's copy, not the model's sentence above.
            "message": dispatch.EMPLOYEE_CEILING_MESSAGE.format(name=w.env.display_name),
        }
    ]
    assert len(w.runner.created) == 1
    refused = [
        p for t, p in await _trace(db, w.audit_event_id) if t == "environment_session_refused"
    ]
    assert refused == [
        {
            "environment_id": str(w.env.id),
            "environment": w.env.display_name,
            "owner": f"conversation:{other.id}",
            "ceiling": "environment",
            "limit": 1,
        }
    ]
    # An ended session frees its place.
    await w.call("session_end")
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    assert len(w.runner.created) == 2


@pytest.mark.asyncio
async def test_the_global_ceiling_counts_every_environment(db):
    await db.execute(
        text(
            "INSERT INTO system_config (id, platform_version, environment_max_sandboxes_total) "
            "VALUES (1, 't', 2) ON CONFLICT (id) DO UPDATE SET environment_max_sandboxes_total = 2"
        )
    )
    w = await _world(db)
    second = await make_environment(db, w.runner)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    w.env, first = second, w.env
    with pytest.raises(ModelRetry, match="maximum of 2 running sandboxes across all"):
        await w.call("exec", {"command": "true"})
    assert len(w.runner.created) == 2
    refused = [
        p for t, p in await _trace(db, w.audit_event_id) if t == "environment_session_refused"
    ]
    assert refused[-1]["ceiling"] == "global" and refused[-1]["limit"] == 2
    assert first.id != second.id


@pytest.mark.asyncio
async def test_the_global_ceiling_defaults_when_system_config_is_missing(db):
    await db.execute(text("DELETE FROM system_config"))
    assert await sessions.max_sandboxes_total() == 20
    db.add(SystemConfig(id=1, platform_version="t", environment_max_sandboxes_total=7))
    await db.flush()
    assert await sessions.max_sandboxes_total() == 7


# --- a failed start ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_start_that_fails_ends_the_row_start_failed_and_says_why(db):
    from backend.sandbox_runner.client import SandboxRunnerUnavailableError

    w = await _world(db)
    w.runner.create_error = SandboxRunnerUnavailableError(
        "The sandbox runner could not be reached."
    )
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("exec", {"command": "true"})
    assert "could not be started" in str(exc_info.value)
    assert "could not be reached" in str(exc_info.value)
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "start_failed")
    assert [f["state"] for f in w.frames] == ["starting", "failed"]
    trace = await _trace(db, w.audit_event_id)
    assert [(t, p["reason"]) for t, p in trace] == [("environment_session_ended", "start_failed")]


@pytest.mark.asyncio
async def test_an_image_that_failed_to_build_is_refused_without_building_in_the_turn(db):
    w = await _world(db)
    await db.execute(text("UPDATE environment_builds SET status = 'failed', error = 'apt: E'"))
    builds_before = len(w.runner.builds)
    with pytest.raises(ModelRetry, match="The image build failed: apt: E"):
        await w.call("exec", {"command": "true"})
    assert len(w.runner.builds) == builds_before  # nothing built inside the turn


# --- the reconcile ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_ends_rows_whose_sandbox_is_gone_and_deletes_orphans(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    gone_row, kept_row = await _sessions(db, w.env.id)
    w.runner.kill(gone_row.sandbox_id)
    install = await sessions.install_id()
    orphan = w.runner.add_orphan(sessions.sandbox_label(install, str(uuid.uuid4())))
    spared = [
        # a test run's sandbox (the test job deletes its own)
        w.runner.add_orphan(sessions.sandbox_label(install, f"test-{uuid.uuid4()}")),
        # another installation's session on a shared Docker daemon
        w.runner.add_orphan(sessions.sandbox_label(uuid.uuid4(), str(uuid.uuid4()))),
        # no install label at all (an older CollHive): the lease sweep's
        w.runner.add_orphan(str(uuid.uuid4())),
    ]
    w.runner.removed.clear()

    report = await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])

    assert report.missing == [gone_row.id]
    assert report.orphans_deleted == [orphan]
    assert w.runner.removed == [orphan]  # never a spared one, never a live one
    assert all(s in w.runner.sandboxes for s in spared)
    assert kept_row.sandbox_id in w.runner.sandboxes
    # Every session sandbox carries this install's label.
    assert {w.runner.sandboxes[kept_row.sandbox_id].session_id} == {
        sessions.sandbox_label(install, str(kept_row.id))
    }
    rows = {r.id: r for r in await _sessions(db, w.env.id)}
    assert (rows[gone_row.id].status, rows[gone_row.id].ended_reason) == ("ended", "gone")
    assert rows[kept_row.id].status == "running"
    await drain_pending_writes()
    ended = (
        await db.execute(
            select(AgentTraceEvent.payload).where(AgentTraceEvent.audit_event_id == gone_row.id)
        )
    ).scalar_one()
    assert ended["reason"] == "gone"


@pytest.mark.asyncio
async def test_reconcile_names_idle_and_lifetime_from_the_rows_own_clock(db):
    w = await _world(db, idle_timeout_seconds=60, max_lifetime_seconds=300)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    idle_row, old_row = await _sessions(db, w.env.id)
    await db.execute(
        update(EnvironmentSession)
        .where(EnvironmentSession.id == idle_row.id)
        .values(last_used_at=datetime.now(UTC) - timedelta(seconds=120))
    )
    await db.execute(
        update(EnvironmentSession)
        .where(EnvironmentSession.id == old_row.id)
        .values(started_at=datetime.now(UTC) - timedelta(seconds=400))
    )
    w.runner.kill(idle_row.sandbox_id)
    w.runner.kill(old_row.sandbox_id)

    await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])

    rows = {r.id: r.ended_reason for r in await _sessions(db, w.env.id)}
    assert rows == {idle_row.id: "idle", old_row.id: "lifetime"}


@pytest.mark.asyncio
async def test_reconcile_ends_a_start_that_died_and_its_sandbox_goes_as_an_orphan(db):
    w = await _world(db)
    reservation = await sessions.reserve(
        w.env.id, w.owner, user_id=w.user.id, definition_hash=w.env.image_hash
    )
    row = reservation.row
    # The runner made it; the process died before recording it.
    w.runner.add_orphan(sessions.sandbox_label(await sessions.install_id(), str(row.id)))
    await db.execute(
        update(EnvironmentSession)
        .where(EnvironmentSession.id == row.id)
        .values(
            started_at=datetime.now(UTC)
            - timedelta(seconds=ENVIRONMENT_SESSION_STARTING_STALE_SECONDS + 5)
        )
    )

    report = await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])

    assert report.stale_starts == [row.id]
    assert len(report.orphans_deleted) == 1
    [ended] = await _sessions(db, w.env.id)
    assert (ended.status, ended.ended_reason) == ("ended", "start_failed")


@pytest.mark.asyncio
async def test_reconcile_never_ends_a_session_started_while_it_listed(db):
    """The rows are read BEFORE the runner lists its sandboxes: a session
    that becomes running after the listing was taken (its sandbox not in it)
    is not judged by it."""
    w = await _world(db)
    other = await make_conversation(db, w.user.id)
    real_list = w.runner.list_sandboxes

    async def list_then_start():
        listed = await real_list()
        await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
        return listed

    w.runner.list_sandboxes = list_then_start  # type: ignore[method-assign]
    report = await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])

    assert report.missing == [] and report.orphans_deleted == []
    [row] = await _sessions(db, w.env.id)
    assert row.status == "running" and row.sandbox_id in w.runner.sandboxes


@pytest.mark.asyncio
async def test_reconcile_leaves_a_fresh_start_alone(db):
    w = await _world(db)
    reservation = await sessions.reserve(
        w.env.id, w.owner, user_id=w.user.id, definition_hash=w.env.image_hash
    )
    sandbox = w.runner.add_orphan(
        sessions.sandbox_label(await sessions.install_id(), str(reservation.row.id))
    )
    report = await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])
    assert report.stale_starts == [] and report.orphans_deleted == []
    assert sandbox in w.runner.sandboxes


# --- when the owner goes --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_the_conversation_deletes_its_sandbox_after_the_commit(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    with use_runner(w.runner):
        await conversations_svc.delete_conversation(w.user.id, w.conversation.id)
    assert w.runner.removed == [row.sandbox_id]
    assert await _sessions(db, w.env.id) == []  # cascaded with the conversation
    await drain_pending_writes()
    payload = (
        await db.execute(
            select(AgentTraceEvent.payload).where(AgentTraceEvent.audit_event_id == row.id)
        )
    ).scalar_one()
    assert payload["reason"] == "conversation_deleted"


@pytest.mark.asyncio
async def test_deleting_every_conversation_deletes_their_sandboxes(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    other = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    sandboxes = {r.sandbox_id for r in await _sessions(db, w.env.id)}
    with use_runner(w.runner):
        assert await conversations_svc.delete_all_conversations(w.user.id) == 2
    assert set(w.runner.removed) == sandboxes


@pytest.mark.asyncio
async def test_retention_reaping_deletes_the_reaped_conversations_sandboxes(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    fresh = await make_conversation(db, w.user.id)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=fresh.id))
    old_row, fresh_row = await _sessions(db, w.env.id)
    await db.execute(
        text("UPDATE conversations SET last_message_at = now() - interval '40 days' WHERE id = :c"),
        {"c": w.conversation.id},
    )
    cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        db.add(TenantConfig(tenant_name="T", app_display_name="T", conversation_retention_days=30))
    else:
        cfg.conversation_retention_days = 30
    await db.flush()
    with use_runner(w.runner):
        assert await reap_expired_conversations(db) >= 1
    assert w.runner.removed == [old_row.sandbox_id]
    assert [r.id for r in await _sessions(db, w.env.id)] == [fresh_row.id]


@pytest.mark.asyncio
async def test_deleting_the_environment_deletes_its_sandboxes(db):
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    admin = make_actor(await make_user(db, is_admin=True))
    with use_runner(w.runner):
        await environments_svc.delete_execution_environment(admin, w.env.id)
    assert w.runner.removed == [row.sandbox_id]
    await drain_pending_writes()
    payload = (
        await db.execute(
            select(AgentTraceEvent.payload).where(AgentTraceEvent.audit_event_id == row.id)
        )
    ).scalar_one()
    assert payload["reason"] == "environment_deleted"


async def _run(db: AsyncSession, user) -> AutomationRun:
    automation = Automation(user_id=user.id, display_name="Nightly")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add(instance)
    await db.flush()
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.RUNNING,
    )
    db.add(run)
    await db.flush()
    return run


@pytest.mark.asyncio
async def test_an_automation_run_gets_its_own_session_ended_when_the_run_ends(db):
    w = await _world(db)
    run = await _run(db, w.user)
    run_owner = SessionOwner(automation_run_id=run.id)
    await w.call("exec", {"command": "true"}, owner=run_owner)
    await w.call("exec", {"command": "true"}, owner=run_owner)
    [row] = await _sessions(db, w.env.id)
    assert (row.automation_run_id, row.conversation_id) == (run.id, None)

    from backend.automations.graph_runner import _end_run_sessions

    with use_runner(w.runner):
        await _end_run_sessions(run.id)
    await db.refresh(row)
    assert (row.status, row.ended_reason) == ("ended", "run_finished")
    assert w.runner.removed == [row.sandbox_id]


@pytest.mark.asyncio
async def test_run_graph_ends_the_runs_sessions_however_it_ends(db, monkeypatch):
    """`run_graph` mints the run id and ends its sessions in a `finally`,
    even when the graph raises."""
    from backend.automations import graph_runner

    ended: list[uuid.UUID] = []

    async def _boom(*args, automation_run_id, **kwargs):
        ended.append(automation_run_id)
        raise RuntimeError("the graph failed")

    async def _end(run_id):
        ended.append(run_id)

    monkeypatch.setattr(graph_runner, "_run_graph", _boom)
    monkeypatch.setattr(graph_runner, "_end_run_sessions", _end)
    with pytest.raises(RuntimeError):
        await graph_runner.run_graph(db, None, None, None)
    assert len(ended) == 2 and ended[0] == ended[1]


@pytest.mark.asyncio
async def test_reconcile_ends_the_sessions_of_a_run_that_is_no_longer_running(db):
    w = await _world(db)
    run = await _run(db, w.user)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(automation_run_id=run.id))
    run.status = AutomationRunStatus.ERROR
    run.finished_at = datetime.now(UTC)
    await db.flush()
    [row] = await _sessions(db, w.env.id)

    report = await orchestrator.reconcile_sessions(lambda *_: w.runner, runner_ids=[None])

    assert report.finished_runs == [row.id]
    await db.refresh(row)
    assert row.ended_reason == "run_finished"
    assert row.sandbox_id in w.runner.removed


# --- the schema ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_live_session_per_owner_and_environment_is_enforced_by_the_database(db):
    from sqlalchemy.exc import IntegrityError

    w = await _world(db)
    values = {
        "env": w.env.id,
        "conv": w.conversation.id,
        "user": w.user.id,
        "hash": "h",
    }
    insert = text(
        "INSERT INTO environment_sessions "
        "(id, environment_id, conversation_id, user_id, definition_hash) "
        "VALUES (gen_random_uuid(), :env, :conv, :user, :hash)"
    )
    await db.execute(insert, values)
    nested = await db.begin_nested()
    with pytest.raises(IntegrityError, match="uq_environment_sessions_live_conversation"):
        await db.execute(insert, values)
    await nested.rollback()
    # An ended one does not count.
    await db.execute(
        text(
            "UPDATE environment_sessions SET status = 'ended', ended_reason = 'gone', "
            "ended_at = now()"
        )
    )
    await db.execute(insert, values)


# --- dead starts, a cancelled start, a sandbox lost mid-command ----------------------


async def _age(db: AsyncSession, session_id, seconds: float) -> None:
    await db.execute(
        update(EnvironmentSession)
        .where(EnvironmentSession.id == session_id)
        .values(started_at=datetime.now(UTC) - timedelta(seconds=seconds))
    )


@pytest.mark.asyncio
async def test_a_dead_start_is_replaced_on_the_next_call_and_stops_counting(db):
    """A `starting` row older than the start bound plus the margin
    is dead — the owner's next call ends it `start_failed` (traced) and
    starts afresh, and it no longer holds a place under the ceiling."""
    w = await _world(db, max_instances=1)
    dead = (
        await sessions.reserve(
            w.env.id, w.owner, user_id=w.user.id, definition_hash=w.env.image_hash
        )
    ).row
    # Fresh, it blocks another owner at a ceiling of 1 ...
    other = await make_conversation(db, w.user.id)
    with pytest.raises(ModelRetry, match="maximum of 1"):
        await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    # ... dead, it does not.
    await _age(db, dead.id, ENVIRONMENT_SESSION_STARTING_STALE_SECONDS + 1)
    result = await w.call("exec", {"command": "true"})
    assert result["exit_code"] == 0
    rows = {r.id: r for r in await _sessions(db, w.env.id)}
    assert (rows[dead.id].status, rows[dead.id].ended_reason) == ("ended", "start_failed")
    assert [r.status for r in rows.values() if r.id != dead.id] == ["running"]
    await drain_pending_writes()
    payload = (
        await db.execute(
            select(AgentTraceEvent.payload).where(AgentTraceEvent.audit_event_id == dead.id)
        )
    ).scalar_one()
    assert payload["reason"] == "start_failed"


@pytest.mark.asyncio
async def test_a_dead_start_of_another_owner_frees_its_place(db):
    w = await _world(db, max_instances=1)
    other = await make_conversation(db, w.user.id)
    dead = (
        await sessions.reserve(
            w.env.id,
            SessionOwner(conversation_id=other.id),
            user_id=w.user.id,
            definition_hash=w.env.image_hash,
        )
    ).row
    await _age(db, dead.id, ENVIRONMENT_SESSION_STARTING_STALE_SECONDS + 1)
    assert (await w.call("exec", {"command": "true"}))["exit_code"] == 0


@pytest.mark.asyncio
async def test_a_turn_cancelled_mid_start_ends_its_row_and_frees_its_place(db):
    """The turn is cancelled while the runner creates the
    sandbox — the reservation ends `start_failed` and stops counting."""
    import asyncio

    w = await _world(db, max_instances=1)
    w.runner.create_gate = asyncio.Event()
    task = asyncio.create_task(w.call("exec", {"command": "true"}))
    while not w.runner.created:
        await asyncio.sleep(0.01)
    [starting] = await _sessions(db, w.env.id)
    assert starting.status == "starting"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "start_failed")
    # Its place is free again.
    w.runner.create_gate.set()
    other = await make_conversation(db, w.user.id)
    result = await w.call("exec", {"command": "true"}, owner=SessionOwner(conversation_id=other.id))
    assert result["exit_code"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("exec", {"command": "make install"}),
        ("convert", {"input": "a.png", "width": 8}),
        ("write_file", {"path": "a.txt", "content": "x"}),
    ],
)
async def test_a_sandbox_lost_mid_command_is_not_run_again(db, tool, args):
    """The sandbox went away after the call reached it — the call
    may have partly run, so it is never re-run in a new session."""
    w = await _world(db)
    await w.call("session_start")
    w.runner.lose_during_call = True
    calls_before = len(w.runner.execs) + len(w.runner.writes)
    with pytest.raises(ModelRetry) as exc_info:
        await w.call(tool, args)
    assert str(exc_info.value) == dispatch.LOST_MID_COMMAND_MESSAGE
    assert len(w.runner.execs) + len(w.runner.writes) == calls_before + 1  # ran once only
    assert len(w.runner.created) == 1  # no new session
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "gone")
    # The next call starts a new, empty session.
    await w.call("exec", {"command": "true"})
    assert len(w.runner.created) == 2


@pytest.mark.asyncio
async def test_a_sandbox_gone_before_the_command_runs_it_in_a_new_session(db):
    """The other half: the heartbeat a changing call sends first
    found the sandbox gone — the command had not started, so it runs once,
    in a fresh session."""
    w = await _world(db)
    await w.call("session_start")
    w.runner.kill(next(iter(w.runner.sandboxes)))
    result = await w.call("exec", {"command": "make install"})
    assert result["exit_code"] == 0
    assert [argv[2] for _, argv, _ in w.runner.execs] == ["make install"]
    assert len(w.runner.created) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("exec", {"command": "true", "shell": "bash"}),
        ("read_file", {"path": "a", "encoding": "latin-1"}),
        ("write_file", {"path": "a", "content": "x", "mode": "0777"}),
        ("session_start", {"image": "other"}),
        ("session_end", {"force": True}),
    ],
)
async def test_built_ins_refuse_unknown_arguments(db, tool, args):
    """Like a declared tool's."""
    w = await _world(db)
    with pytest.raises(ModelRetry, match="Unknown argument"):
        await w.call(tool, args)
    assert w.runner.created == []


# --- replaced-session notes and the stale-start bound ---------------------------------------


@pytest.mark.asyncio
async def test_a_tool_error_after_a_restart_still_says_the_session_was_replaced(db):
    """The sandbox was gone (410), the call restarted its session, then
    failed (the file lived in the old session) — the tool error keeps the
    new-session note."""
    w = await _world(db)
    await w.call("write_file", {"path": "a.txt", "content": "1"})
    w.runner.kill(next(iter(w.runner.sandboxes)))
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("read_file", {"path": "a.txt"})
    message = str(exc_info.value)
    assert message.startswith("The earlier session of the «")
    assert "a new one was started: files from the earlier session are gone." in message
    assert message.endswith("No such file: '/work/a.txt'.")


@pytest.mark.asyncio
async def test_a_tool_error_in_a_first_new_session_keeps_its_note(db):
    """The first-start note: the owner's earlier session had ended; the
    call started a new one and then failed."""
    w = await _world(db)
    await w.call("write_file", {"path": "a.txt", "content": "1"})
    await w.call("session_end")
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("read_file", {"path": "a.txt"})
    message = str(exc_info.value)
    assert "files from any earlier session are gone." in message
    assert message.endswith("No such file: '/work/a.txt'.")


@pytest.mark.asyncio
async def test_a_tool_error_with_nothing_replaced_has_no_note(db):
    w = await _world(db)
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("read_file", {"path": "a.txt"})
    assert str(exc_info.value) == "No such file: '/work/a.txt'."


@pytest.mark.asyncio
async def test_a_start_just_inside_the_stale_bound_is_left_alone(db):
    """The boundary: a `starting` row aged STALE - 5 s is still a live (slow)
    start — another owner's call does not end it, and it still counts."""
    w = await _world(db, max_instances=1)
    other = await make_conversation(db, w.user.id)
    slow = (
        await sessions.reserve(
            w.env.id,
            SessionOwner(conversation_id=other.id),
            user_id=w.user.id,
            definition_hash=w.env.image_hash,
        )
    ).row
    await _age(db, slow.id, ENVIRONMENT_SESSION_STARTING_STALE_SECONDS - 5)
    with pytest.raises(ModelRetry, match="maximum of 1"):
        await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    assert (row.id, row.status) == (slow.id, "starting")


@pytest.mark.asyncio
async def test_a_slow_sandbox_delete_after_an_owner_went_logs_one_warning(db, caplog, monkeypatch):
    """The cleanup bound's branch logs its warning (it used to pass one
    argument too many, so the log call itself failed)."""
    import asyncio
    import logging

    class Slow:
        async def remove_sandbox(self, sandbox_id):
            await asyncio.sleep(5)

    monkeypatch.setattr(sessions, "ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS", 0.05)
    use_fake_runner_monkeypatch(monkeypatch, Slow())
    caplog.set_level(logging.WARNING, logger=sessions.logger.name)
    await sessions.remove_sandboxes(
        [sessions.LiveSandbox(uuid.uuid4(), uuid.uuid4(), "a" * 64)],
        sessions.EnvironmentSessionEndReason.CONVERSATION_DELETED,
    )
    messages = [r.getMessage() for r in caplog.records if r.name == sessions.logger.name]
    assert messages == [
        "deleting 1 sandbox(es) (conversation_deleted) took longer than 0s; "
        "their leases remove them"
    ]


# --- egress ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("internet", [True, False])
async def test_a_session_passes_the_environments_internet_access(db, internet):
    w = await _world(db, internet_access=internet)
    await w.call("exec", {"command": "true"})
    [created] = w.runner.created
    assert created.internet_access is internet


@pytest.mark.asyncio
async def test_a_session_sends_the_sites_list_and_only_when_there_is_one(db):
    listed = await _world(
        db, internet_access=True, network_allowlist=["*.Portal.test", "api.portal.test"]
    )
    await listed.call("exec", {"command": "true"})
    [created] = listed.runner.created
    assert created.internet_access is True
    assert created.egress is not None
    assert created.egress.model_dump() == {
        "kind": "allowlist",
        "entries": ["*.portal.test", "api.portal.test"],
    }

    # Without a list: no `egress` field at all (the runner reads public web, as it always did).
    open_web = await _world(db, internet_access=True)
    await open_web.call("exec", {"command": "true"})
    assert open_web.runner.created[0].egress is None
    assert "egress" not in open_web.runner.created[0].model_dump(exclude_none=True)
    # No internet: nothing about egress.
    offline = await _world(db)
    await offline.call("exec", {"command": "true"})
    [plain] = offline.runner.created
    assert plain.egress is None and not plain.internet_access


@pytest.mark.asyncio
async def test_a_live_session_keeps_its_rule_and_the_next_session_takes_the_new_list(db):
    from backend.schemas.execution_environments import ExecutionEnvironmentPatch
    from backend.services import execution_environments as environments_svc

    w = await _world(db, internet_access=True, network_allowlist=["a.portal.test"])
    await w.call("exec", {"command": "true"})
    admin = make_actor(await make_user(db, is_admin=True))
    await environments_svc.update_execution_environment(
        admin, w.env.id, ExecutionEnvironmentPatch(network_allowlist=["b.portal.test"])
    )
    await w.call("exec", {"command": "true"})
    assert len(w.runner.created) == 1  # the same sandbox, with the rule it was created with
    assert w.runner.created[0].egress.entries == ["a.portal.test"]
    # A new conversation's session starts with the list as it is now.
    other = await make_conversation(db, w.user.id)
    w2 = World(w.runner, w.env, w.user, other)
    await w2.call("exec", {"command": "true"})
    assert [c.egress.entries for c in w.runner.created] == [["a.portal.test"], ["b.portal.test"]]


@pytest.mark.asyncio
async def test_no_egress_proxy_is_a_tool_error_and_the_start_fails(db):
    """An internet-enabled environment on a runner with no egress proxy: the
    runner refuses the create (409 `egress_unavailable`) — a tool error
    naming it, the row `start_failed`, never an open network."""
    from backend.sandbox_runner.client import SandboxEgressUnavailableClientError

    w = await _world(db, internet_access=True)
    w.runner.create_error = SandboxEgressUnavailableClientError(
        "Internet access needs the egress proxy: none is configured."
    )
    with pytest.raises(ModelRetry) as exc_info:
        await w.call("exec", {"command": "curl https://example.com"})
    assert "Internet access needs the egress proxy: none is configured." in str(exc_info.value)
    assert "could not be started" in str(exc_info.value)
    [row] = await _sessions(db, w.env.id)
    assert (row.status, row.ended_reason) == ("ended", "start_failed")
    assert w.frames[-1]["state"] == "failed"
