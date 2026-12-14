"""The admin's sandbox View page and "Recently ended" list:
``GET /sessions/{id}`` and ``GET /sessions/ended`` of
``backend/services/environment_session_admin.py``, against a real database
with the runner faked.

Covers: admin only (403), 404, the overview (older-version flag, expiry
times, no content), the live part and each of its states (starting, gone,
unavailable, not configured, one half missing), an ended session (no runner
call), how a tool call is attributed to a session (conversation and
automation run, the window, other servers and owners), files in and out from
the trace events, no arguments/results/contents anywhere, the "Recently
ended" window and its paging, and the Admin Assistant's read-only tool.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient

from backend.admin_agent.tools.registry import get_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS,
    ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS,
)
from backend.db.constants import AuditStatus, AuditStepStatus, TraceEventType
from backend.db.models.automations import AutomationRun
from backend.db.models.environments import EnvironmentSession
from backend.db.models.governance import AgentTraceEvent, AuditEvent, AuditToolCallStep
from backend.environments.context import SessionOwner
from backend.main import create_app
from backend.sandbox_runner.client import (
    SandboxGoneClientError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerUnavailableError,
)
from backend.services import environment_session_admin as admin_svc
from backend.services.errors import NotFoundError
from backend.tests.fixtures.environment_sessions import make_conversation, use_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_session_admin import _tool
from backend.tests.integration.test_environment_sessions import (  # noqa: F401
    _run,
    _sessions,
    _world,
    db,
)
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.default_own_automation_persona

_BASE = "/api/admin/tools/environments"
T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _client(user) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _get(user, path: str, **params):
    async with _client(user) as client:
        return await client.get(f"{_BASE}{path}", params=params)


async def _set(session, row, **values) -> None:
    await session.execute(
        sa.update(EnvironmentSession).where(EnvironmentSession.id == row.id).values(**values)
    )
    await session.refresh(row)


async def _turn(session, user, *, conversation=None, instance_id=None, at=T0) -> AuditEvent:
    """The turn's ``audit_tool_calls`` row (the steps' parent)."""
    event = AuditEvent(
        id=uuid.uuid4(),
        user_id=user.id,
        user_role="user",
        status=AuditStatus.SUCCESS.value,
        conversation_id=conversation.id if conversation is not None else None,
        automation_instance_id=instance_id,
        timestamp=at,
    )
    session.add(event)
    await session.flush()
    return event


async def _step(
    session,
    turn,
    server_id,
    tool,
    at,
    *,
    position=0,
    status=AuditStepStatus.SUCCESS,
    ms=25,
    session_id=None,
) -> None:
    session.add(
        AuditToolCallStep(
            environment_session_id=session_id,
            audit_tool_call_id=turn.id,
            position=position,
            skill_group="",
            mcp_server="Env",
            mcp_server_id=server_id,
            mcp_tool=tool,
            arguments={"command": "cat /secret/payroll.csv"},
            status=status.value,
            response_summary="SECRET-RESULT-ROWS",
            latency_ms=ms,
            timestamp=at,
        )
    )
    await session.flush()


async def _trace(session, event_type, session_id, at, **payload) -> None:
    session.add(
        AgentTraceEvent(
            audit_event_id=uuid.uuid4(),
            sequence=0,
            event_type=event_type.value,
            actor="environment",
            payload={"session_id": str(session_id), **payload},
            timestamp=at,
        )
    )
    await session.flush()


# --- access ---


@pytest.mark.asyncio
async def test_the_view_routes_are_admin_only(db):  # noqa: F811
    user = await make_user(db)
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"{_BASE}/sessions/{uuid.uuid4()}")).status_code == 403
        assert (await client.get(f"{_BASE}/sessions/ended")).status_code == 403


@pytest.mark.asyncio
async def test_an_unknown_session_is_404(db):  # noqa: F811
    admin = await make_user(db, is_admin=True)
    assert (await _get(admin, f"/sessions/{uuid.uuid4()}")).status_code == 404
    with pytest.raises(NotFoundError):
        await admin_svc.get_session_detail(uuid.uuid4())


# --- the overview and the live part ---


@pytest.mark.asyncio
async def test_a_running_sandbox_shows_its_overview_and_live_reading(db):  # noqa: F811
    w = await _world(db, internet_access=True)
    admin = await make_user(db, is_admin=True)
    w.conversation.title = b"SECRET-TITLE-do-not-leak"
    await db.flush()
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)

    with use_runner(w.runner):
        response = await _get(admin, f"/sessions/{row.id}")
    assert response.status_code == 200, response.text
    assert "SECRET-TITLE" not in response.text
    body = response.json()
    assert body["id"] == str(row.id)
    assert body["environment"] == {"id": str(w.env.id), "display_name": w.env.display_name}
    assert body["user"]["email"] == w.user.email
    assert (body["owner_kind"], body["owner_id"]) == ("conversation", str(w.conversation.id))
    assert body["status"] == "running"
    assert body["internet_access"] is True
    assert (body["idle_timeout_seconds"], body["max_lifetime_seconds"]) == (900, 7200)
    assert body["on_older_version"] is False
    assert body["definition_hash"] == body["current_definition_hash"]
    assert body["ended_at"] is None and body["ended_reason"] is None
    assert body["idle_expires_at"] is not None and body["lifetime_expires_at"] is not None
    live = body["live"]
    assert live["state"] == "available" and live["message"] is None
    assert live["resources"]["cpu_percent"] == 12.5
    assert live["resources"]["disk_limit_bytes"] == 1024**3
    assert live["processes"] == [
        {
            "pid": 7,
            "name": "python3",
            "running_seconds": 42.0,
            "cpu_percent": 3.5,
            "memory_bytes": 4096,
        }
    ]
    assert w.runner.calls.count("sandbox_stats") == 1
    assert w.runner.calls.count("sandbox_processes") == 1


@pytest.mark.asyncio
async def test_the_two_inspections_run_one_after_the_other(db):  # noqa: F811
    """The disk `df` the stats read runs must never overlap
    the process listing."""
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    active = 0
    overlapped = False

    async def observe(call: str) -> None:
        nonlocal active, overlapped
        if call not in ("sandbox_stats", "sandbox_processes"):
            return
        active += 1
        overlapped = overlapped or active > 1
        await asyncio.sleep(0.05)
        active -= 1

    w.runner.observe = observe
    with use_runner(w.runner):
        await admin_svc.get_session_detail(row.id)
    assert overlapped is False
    inspections = [c for c in w.runner.calls if c in ("sandbox_stats", "sandbox_processes")]
    assert inspections == ["sandbox_processes", "sandbox_stats"]


@pytest.mark.asyncio
async def test_a_running_sandboxes_own_lease_and_network_come_from_the_runner(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    # Without the runner's figures: the page falls back (settings is None).
    with use_runner(w.runner):
        detail = await admin_svc.get_session_detail(row.id)
    assert detail.live.settings is None
    expires = detail.idle_expires_at
    # With them: the sandbox's own values, and the expiry times follow them.
    info = w.runner.sandboxes[row.sandbox_id]
    w.runner.sandboxes[row.sandbox_id] = info.model_copy(
        update={"idle_ttl": 60, "max_lifetime": 600, "internet_access": True}
    )
    with use_runner(w.runner):
        detail = await admin_svc.get_session_detail(row.id)
    settings = detail.live.settings
    assert (settings.idle_timeout_seconds, settings.max_lifetime_seconds) == (60, 600)
    assert settings.internet_access is True
    assert detail.internet_access is False  # the environment's current setting
    assert detail.idle_expires_at < expires

    # An unreachable list is not an error: the fallback.
    async def failing() -> list:
        raise SandboxRunnerUnavailableError("down")

    w.runner.list_sandboxes = failing
    with use_runner(w.runner):
        detail = await admin_svc.get_session_detail(row.id)
    assert detail.live.state == "available" and detail.live.settings is None


@pytest.mark.asyncio
async def test_a_sandbox_on_an_older_definition_is_flagged(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    await _set(db, row, definition_hash="0" * 64)
    with use_runner(w.runner):
        detail = await admin_svc.get_session_detail(row.id)
    assert detail.on_older_version is True
    assert detail.definition_hash == "0" * 64 and detail.current_definition_hash != "0" * 64


@pytest.mark.asyncio
async def test_each_live_state_is_a_state_not_an_error(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)

    w.runner.stats_error = SandboxRunnerUnavailableError("The sandbox runner could not be reached.")
    w.runner.processes_error = SandboxRunnerUnavailableError(
        "The sandbox runner could not be reached."
    )
    with use_runner(w.runner):
        live = (await admin_svc.get_session_detail(row.id)).live
    assert live.state == "unavailable" and "could not be reached" in live.message
    assert live.resources is None and live.processes is None

    # One half only: the other still shows, the message says which is missing.
    w.runner.stats_error = None
    with use_runner(w.runner):
        live = (await admin_svc.get_session_detail(row.id)).live
    assert live.state == "available" and live.resources is not None and live.processes is None
    assert "Processes could not be read" in live.message

    w.runner.stats_error = SandboxGoneClientError("sandbox gone")
    w.runner.processes_error = SandboxGoneClientError("sandbox gone")
    with use_runner(w.runner):
        live = (await admin_svc.get_session_detail(row.id)).live
    assert live.state == "gone" and live.resources is None

    with patch(
        "backend.services.sandbox_runners.client_for_recorded",
        side_effect=SandboxRunnerNotConfiguredError(),
    ):
        live = (await admin_svc.get_session_detail(row.id)).live
    assert live.state == "not_configured"

    await _set(db, row, sandbox_id=None, status="starting")
    before = list(w.runner.calls)
    with use_runner(w.runner):
        live = (await admin_svc.get_session_detail(row.id)).live
    assert live.state == "starting" and w.runner.calls == before


@pytest.mark.asyncio
async def test_an_ended_sandbox_keeps_its_page_without_asking_the_runner(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    await w.call("session_end")
    [row] = await _sessions(db, w.env.id)
    assert row.status == "ended"
    w.runner.calls.clear()

    with use_runner(w.runner):
        detail = await admin_svc.get_session_detail(row.id)
    assert detail.status == "ended" and detail.ended_reason == "session_end"
    assert detail.ended_at is not None and detail.live is None
    assert detail.idle_expires_at is None and detail.lifetime_expires_at is None
    assert w.runner.calls == []


# --- activity ---


@pytest.mark.asyncio
async def test_activity_is_the_owners_calls_of_this_environment_in_the_sessions_window(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    other = await w.call("exec", {"command": "true"})  # starts session 1
    [first] = await _sessions(db, w.env.id)
    await _set(
        db,
        first,
        started_at=T0,
        status="ended",
        ended_reason="gone",
        ended_at=T0 + timedelta(minutes=10),
    )
    # Session 2 of the same owner and environment.
    await w.call("exec", {"command": "true"})
    second = [s for s in await _sessions(db, w.env.id) if s.id != first.id][0]
    await _set(db, second, started_at=T0 + timedelta(minutes=30))

    turn = await _turn(db, w.user, conversation=w.conversation)
    elsewhere = await _turn(db, w.user, conversation=await make_conversation(db, w.user.id))
    env_id = w.env.id
    await _step(db, turn, env_id, "before", T0 - timedelta(seconds=1))  # before session 1
    await _step(db, turn, env_id, "convert", T0 + timedelta(minutes=1), position=1, ms=40)
    await _step(
        db,
        turn,
        env_id,
        "exec",
        T0 + timedelta(minutes=2),
        position=2,
        status=AuditStepStatus.ERROR,
    )
    await _step(db, turn, env_id, "session_end", T0 + timedelta(minutes=10, seconds=1), position=3)
    await _step(db, turn, env_id, "second", T0 + timedelta(minutes=31), position=4)
    await _step(db, turn, None, "other_server", T0 + timedelta(minutes=2), position=5)
    await _step(db, elsewhere, env_id, "other_conversation", T0 + timedelta(minutes=2))

    first_detail = await admin_svc.get_session_detail(first.id)
    assert [(c.tool, c.duration_ms, c.ok) for c in first_detail.activity] == [
        ("session_end", 25, True),
        ("exec", 25, False),
        ("convert", 40, True),
    ]
    assert first_detail.activity[1].status == "error"
    second_detail = await admin_svc.get_session_detail(second.id)
    assert [c.tool for c in second_detail.activity] == ["second"]

    response = await _get(admin, f"/sessions/{first.id}")
    assert "SECRET-RESULT" not in response.text and "payroll" not in response.text
    assert set(response.json()["activity"][0]) == {"at", "tool", "duration_ms", "status", "ok"}
    assert other is not None


@pytest.mark.asyncio
async def test_activity_after_the_end_counts_only_within_the_grace(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    end = T0 + timedelta(hours=1)
    await _set(db, row, started_at=T0, status="ended", ended_reason="idle", ended_at=end)
    turn = await _turn(db, w.user, conversation=w.conversation)
    grace = timedelta(seconds=ENVIRONMENT_SESSION_ACTIVITY_GRACE_SECONDS)
    await _step(db, turn, w.env.id, "inside", end + grace - timedelta(seconds=1))
    await _step(db, turn, w.env.id, "outside", end + grace + timedelta(seconds=1), position=1)
    detail = await admin_svc.get_session_detail(row.id)
    assert [c.tool for c in detail.activity] == ["inside"]


@pytest.mark.asyncio
async def test_an_automation_runs_activity_is_its_instances_calls_for_its_user(db):  # noqa: F811
    w = await _world(db)
    run = await _run(db, w.user)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(automation_run_id=run.id))
    [row] = [s for s in await _sessions(db, w.env.id) if s.automation_run_id == run.id]
    await _set(db, row, started_at=T0)
    mine = await _turn(db, w.user, instance_id=run.instance_id)
    someone_else = await _turn(db, await make_user(db), instance_id=run.instance_id)
    chat = await _turn(db, w.user, conversation=w.conversation)
    await _step(db, mine, w.env.id, "run_tool", T0 + timedelta(seconds=5))
    await _step(db, someone_else, w.env.id, "wrong_user", T0 + timedelta(seconds=5))
    await _step(db, chat, w.env.id, "a_chat_call", T0 + timedelta(seconds=5))
    detail = await admin_svc.get_session_detail(row.id)
    assert detail.owner_kind == "automation_run"
    assert [c.tool for c in detail.activity] == ["run_tool"]


@pytest.mark.asyncio
async def test_consecutive_runs_of_one_instance_each_show_only_their_own_call(db):  # noqa: F811
    """Two runs of one automation instance within the grace window
    — by the session column, and on the pre-migration fallback."""
    w = await _world(db)
    run_a = await _run(db, w.user)
    await w.call("exec", {"command": "true"}, owner=SessionOwner(automation_run_id=run_a.id))
    run_b = AutomationRun(instance_id=run_a.instance_id, trigger=run_a.trigger, status=run_a.status)
    db.add(run_b)
    await db.flush()
    await w.call("exec", {"command": "true"}, owner=SessionOwner(automation_run_id=run_b.id))
    first = [s for s in await _sessions(db, w.env.id) if s.automation_run_id == run_a.id][0]
    second = [s for s in await _sessions(db, w.env.id) if s.automation_run_id == run_b.id][0]
    await _set(
        db,
        first,
        started_at=T0,
        status="ended",
        ended_reason="run_finished",
        ended_at=T0 + timedelta(seconds=20),
    )
    await _set(
        db,
        second,
        started_at=T0 + timedelta(seconds=40),
        status="ended",
        ended_reason="run_finished",
        ended_at=T0 + timedelta(seconds=60),
    )
    turn = await _turn(db, w.user, instance_id=run_a.instance_id)
    # Pre-migration rows (no session id): the window fallback.
    await _step(db, turn, w.env.id, "legacy_a", T0 + timedelta(seconds=5))
    await _step(db, turn, w.env.id, "legacy_b", T0 + timedelta(seconds=45), position=1)
    # New rows, attributed by column (even outside any window, and with no parent row).
    orphan = AuditToolCallStep(
        audit_tool_call_id=uuid.uuid4(),
        position=0,
        skill_group="",
        mcp_server="Env",
        mcp_server_id=w.env.id,
        mcp_tool="in_progress",
        status=AuditStepStatus.SUCCESS.value,
        response_summary="x",
        latency_ms=1,
        timestamp=T0 + timedelta(days=3),
        environment_session_id=second.id,
    )
    db.add(orphan)
    await db.flush()
    await _step(
        db, turn, w.env.id, "col_a", T0 + timedelta(seconds=50), position=2, session_id=first.id
    )
    assert [c.tool for c in (await admin_svc.get_session_detail(first.id)).activity] == [
        "col_a",
        "legacy_a",
    ]
    assert [c.tool for c in (await admin_svc.get_session_detail(second.id)).activity] == [
        "in_progress",
        "legacy_b",
    ]


@pytest.mark.asyncio
async def test_a_conversations_new_rows_are_attributed_by_the_session_column(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    await _set(db, row, started_at=T0)
    turn = await _turn(db, w.user, conversation=w.conversation)
    await _step(db, turn, w.env.id, "mine", T0 + timedelta(seconds=1), session_id=row.id)
    await _step(db, turn, w.env.id, "unstamped", T0 + timedelta(seconds=2), position=1)
    detail = await admin_svc.get_session_detail(row.id)
    # `unstamped` has no session id, so the (legacy) window claims it.
    assert [c.tool for c in detail.activity] == ["unstamped", "mine"]


@pytest.mark.asyncio
async def test_the_dispatch_stamps_the_step_row_with_its_session(db):  # noqa: F811
    """The chokepoint writes the session id the dispatch used."""
    from backend.environments.context import environment_call_session

    w = await _world(db)
    environment_call_session.set(None)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    assert environment_call_session.get() == row.id


@pytest.mark.asyncio
async def test_activity_is_bounded(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(admin_svc, "ENVIRONMENT_SESSION_VIEW_LIST_MAX", 2)
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    await _set(db, row, started_at=T0)
    turn = await _turn(db, w.user, conversation=w.conversation)
    for i in range(3):
        await _step(db, turn, w.env.id, f"t{i}", T0 + timedelta(seconds=i + 1), position=i)
    detail = await admin_svc.get_session_detail(row.id)
    assert [c.tool for c in detail.activity] == ["t2", "t1"] and detail.activity_truncated is True


# --- files in and out ---


@pytest.mark.asyncio
async def test_files_in_and_out_come_from_this_sessions_trace_events(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    await w.call("exec", {"command": "true"})
    await w.call(
        "exec",
        {"command": "true"},
        owner=SessionOwner(conversation_id=(await make_conversation(db, w.user.id)).id),
    )
    [mine, theirs] = await _sessions(db, w.env.id)
    await _trace(
        db,
        TraceEventType.ENVIRONMENT_FILE_IN,
        mine.id,
        T0,
        name="plan.dxf",
        size=2048,
        media_type="x",
        source="turn",
    )
    await _trace(
        db,
        TraceEventType.ENVIRONMENT_FILE_IN,
        mine.id,
        T0 + timedelta(minutes=1),
        name="data.csv",
        size=10,
        media_type="x",
        source="import",
    )
    await _trace(
        db,
        TraceEventType.ENVIRONMENT_FILE_OUT,
        mine.id,
        T0 + timedelta(minutes=2),
        name="plan.svg",
        size=512,
        media_type="image/svg+xml",
        source="turn",
    )
    await _trace(
        db,
        TraceEventType.ENVIRONMENT_FILE_IN,
        theirs.id,
        T0,
        name="not-mine.txt",
        size=1,
        media_type="x",
        source="turn",
    )

    with use_runner(w.runner):
        response = await _get(admin, f"/sessions/{mine.id}")
    body = response.json()
    assert [(f["name"], f["size"], f["via"]) for f in body["files_in"]] == [
        ("data.csv", 10, "import_attachment"),
        ("plan.dxf", 2048, "message"),
    ]
    assert [(f["name"], f["size"]) for f in body["files_out"]] == [("plan.svg", 512)]
    assert "not-mine" not in response.text and "media_type" not in response.text
    assert set(body["files_out"][0]) == {"at", "name", "size"}


# --- recently ended ---


@pytest.mark.asyncio
async def test_recently_ended_is_the_last_seven_days_newest_first_and_paged(db):  # noqa: F811
    w = await _world(db, max_instances=10)
    admin = await make_user(db, is_admin=True)
    owners = [await make_conversation(db, w.user.id) for _ in range(5)]
    now = datetime.now(UTC)
    ids = []
    for conversation in owners:
        await w.call(
            "exec", {"command": "true"}, owner=SessionOwner(conversation_id=conversation.id)
        )
    rows = await _sessions(db, w.env.id)
    assert len(rows) == 5
    ages = [
        timedelta(hours=1),
        timedelta(hours=3),
        timedelta(days=ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS, hours=1),
        timedelta(days=2),
    ]
    # Three ended inside the window, one outside, one still running.
    for row, age in zip(rows[:4], ages, strict=True):
        await _set(db, row, status="ended", ended_reason="idle", ended_at=now - age)
        ids.append((row.id, age))
    w.conversation.title = b"SECRET-TITLE-do-not-leak"
    await db.flush()

    page = await admin_svc.list_ended_sessions()
    assert page.total == 3 and page.window_days == ENVIRONMENT_SESSION_ENDED_WINDOW_DAYS
    expected = [i for i, age in sorted(ids, key=lambda p: p[1]) if age < timedelta(days=7)]
    assert [item.id for item in page.items] == expected
    item = page.items[0]
    assert item.ended_reason == "idle" and item.owner_kind == "conversation"
    assert item.user.email == w.user.email and item.environment.id == w.env.id

    first = await admin_svc.list_ended_sessions(limit=2, offset=0)
    second = await admin_svc.list_ended_sessions(limit=2, offset=2)
    assert [i.id for i in first.items] + [i.id for i in second.items] == expected
    assert (first.total, second.total) == (3, 3) and len(second.items) == 1

    response = await _get(admin, "/sessions/ended", limit=2, offset=2)
    assert response.status_code == 200 and "SECRET-TITLE" not in response.text
    assert response.json()["offset"] == 2 and len(response.json()["items"]) == 1
    assert (await _get(admin, "/sessions/ended", limit=0)).status_code == 422
    assert (await _get(admin, "/sessions/ended", limit=1000)).status_code == 422

    # Older ended rows are kept and their View page still works.
    old = next(r for r in rows if r.id == [i for i, a in ids if a > timedelta(days=7)][0])
    detail = await admin_svc.get_session_detail(old.id)
    assert detail.status == "ended"


@pytest.mark.asyncio
async def test_the_ended_window_is_exactly_seven_days_across_a_dst_change(db):  # noqa: F811
    """The cutoff is absolute hours, whatever the session TimeZone."""
    for zone in ("Europe/London", "America/New_York", "UTC"):
        await db.execute(sa.text(f"SET LOCAL TimeZone = '{zone}'"))
        # Windows ending 28 Oct (spans the UK change on 25 Oct) and 4 Nov
        # (spans the US change on 1 Nov).
        for instant in ("2026-10-28 12:00:00+00", "2026-11-04 12:00:00+00"):
            now = sa.cast(sa.literal(instant), sa.DateTime(timezone=True))
            gap = await db.scalar(
                sa.select(sa.func.extract("epoch", now - admin_svc.ended_window_cutoff(now)))
            )
            assert gap == 7 * 24 * 3600, (zone, instant)


# --- the Admin Assistant ---


@pytest.mark.asyncio
async def test_the_assistant_can_read_one_sandbox(db):  # noqa: F811
    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    assert get_admin_tool("get_environment_session").mutating is False
    with use_runner(w.runner):
        result = await _tool(
            "get_environment_session", {"session_id": str(row.id)}, make_actor(admin)
        )
    assert result.status == "success", result.error
    assert result.payload.id == row.id and result.payload.live.state == "available"
    missing = await _tool(
        "get_environment_session", {"session_id": str(uuid.uuid4())}, make_actor(admin)
    )
    assert missing.status != "success"
