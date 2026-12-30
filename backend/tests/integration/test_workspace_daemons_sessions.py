"""A workspace's daemons in a running session: what the session's sandbox is created with, the
note a result starts with after a restart, the error a daemon that is not ready gives the model,
and the admin's side - the sandbox's View page, the Running sandboxes list, the restart action
(REST and the Studio Assistant) with its audit row. The database, the services and the dispatch
are real; the runner is the in-memory fake."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai import ModelRetry

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import WORKSPACE_DAEMONS_RESTARTED_NOTE
from backend.db.constants import AdminActionType
from backend.main import create_app
from backend.sandbox_runner.client import SandboxDaemonNotReadyClientError, _create_body
from backend.sandbox_runner.schemas import DaemonInfo, ExecResponse
from backend.services import definition_settings as settings_svc
from backend.tests.fixtures.environment_sessions import (
    make_environment,
    use_runner,
)
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_session_admin import (
    _admin_rows,
    _committed_admin,
)
from backend.tests.integration.test_environment_sessions import (  # noqa: F401
    SessionRunner,
    World,
    _sessions,
    _world,
    db,
    make_conversation,
    make_user,
)

pytestmark = pytest.mark.default_own_automation_persona

_BASE = "/api/admin/tools/environments"
DAEMONS = [
    {
        "name": "browser",
        "command": ["chromium", "--headless"],
        "ready": {"port": 9222},
        "memory_mib": 512,
        "max_processes": 100,
    },
    {"name": "sidecar", "command": ["sleep", "infinity"], "restart": "never"},
]


def _info(name="browser", state="ready", generation=1, restarts=0, log="started\n") -> DaemonInfo:
    return DaemonInfo(
        name=name,
        state=state,
        generation=generation,
        restart_count=restarts,
        last_exit_code=None,
        log_tail=log,
    )


def _app(user):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


def _client(user) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=_app(user)), base_url="http://test")


async def _tool(name: str, args: dict, actor, **kwargs):
    import asyncio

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
async def test_a_session_of_a_workspace_with_daemons_creates_its_sandbox_with_them(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    [request] = w.runner.created
    assert [d.name for d in request.daemons] == ["browser", "sidecar"]
    assert request.daemons[0].ready.port == 9222 and request.daemons[0].memory_mib == 512
    assert request.daemons[1].restart == "never"


@pytest.mark.asyncio
async def test_a_workspace_without_daemons_sends_no_daemons_field(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [request] = w.runner.created
    assert request.daemons is None
    # What goes over the wire: no `daemons` key at all (a runner that predates them refuses it).
    assert "daemons" not in _create_body(request)


@pytest.mark.asyncio
async def test_a_declared_tool_is_sent_as_declared_and_exec_is_not(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    await w.call("convert", {"input": "a.png", "width": 10})
    assert w.runner.declared == [False, True]


@pytest.mark.asyncio
async def test_a_result_after_a_restart_starts_with_the_note_naming_the_daemons(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    w.runner.exec_result = lambda argv: ExecResponse(
        outcome="completed",
        exit_code=0,
        stdout="ok",
        stderr="",
        daemons_restarted=["browser", "sidecar"],
    )
    result, _destroyed = (await w.call("exec", {"command": "true"}), None)
    payload = result if isinstance(result, dict) else result[0]
    assert next(iter(payload)) == "note"
    assert payload["note"] == WORKSPACE_DAEMONS_RESTARTED_NOTE.format(names="«browser», «sidecar»")
    assert payload["stdout"] == "ok"
    w.runner.exec_result = None
    again = await w.call("exec", {"command": "true"})
    assert "note" not in (again if isinstance(again, dict) else again[0])


@pytest.mark.asyncio
async def test_a_daemon_that_is_not_ready_is_an_error_naming_it_with_the_end_of_its_log(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    w.runner.exec_error = SandboxDaemonNotReadyClientError(
        "daemon browser not ready: not ready after 30 seconds",
        daemon="browser",
        state="starting",
        log_tail="Traceback: cannot bind 9222\n",
        states={"browser": "starting"},
    )
    with pytest.raises(ModelRetry) as raised:
        await w.call("convert", {"input": "a.png", "width": 10})
    message = str(raised.value)
    assert "«browser»" in message and "starting" in message
    assert "Traceback: cannot bind 9222" in message


@pytest.mark.asyncio
async def test_the_view_page_shows_each_daemon_and_scrubs_control_characters(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    sandbox_id = row.sandbox_id
    w.runner.daemon_list = [
        _info(log="line one\n\x1b[31mred\x1b[0m\x00\n"),
        _info("sidecar", "exhausted", 5, 4),
    ]
    admin = await _committed_admin()
    with use_runner(w.runner):
        async with _client(admin) as client:
            detail = (await client.get(f"{_BASE}/sessions/{row.id}")).json()
            listing = (await client.get(f"{_BASE}/sessions")).json()
            read = await client.get(f"{_BASE}/sessions/{row.id}/daemons")
    daemons = detail["live"]["daemons"]
    assert [(d["name"], d["state"], d["generation"]) for d in daemons] == [
        ("browser", "ready", 1),
        ("sidecar", "exhausted", 5),
    ]
    assert daemons[1]["restart_count"] == 4
    assert "\x1b" not in daemons[0]["log_tail"] and "\x00" not in daemons[0]["log_tail"]
    assert "line one" in daemons[0]["log_tail"] and "red" in daemons[0]["log_tail"]
    assert [s["has_daemons"] for s in listing] == [True]
    assert read.status_code == 200 and read.json()["id"] == str(row.id)
    assert sandbox_id in w.runner.sandboxes


@pytest.mark.asyncio
async def test_a_secret_setting_a_daemon_printed_is_scrubbed_from_the_view_page(db):  # noqa: F811
    secret = "daemon-secret-value-5521"
    w = await _world(
        db,
        daemons=DAEMONS,
        exec_tool_enabled=False,
        settings=[{"name": "API_KEY", "label": "API key", "type": "secret"}],
    )
    with patch("backend.services.environment_secrets.write_admin_action"):
        await settings_svc.set_secret(
            make_actor(w.user, is_admin=True), w.env.id, "API_KEY", secret, kind="environment"
        )
    await w.call("convert", {"input": "a.png", "width": 10})
    [row] = await _sessions(db, w.env.id)
    w.runner.daemon_list = [_info(log=f"key={secret}\nlistening\n")]
    admin = await _committed_admin()
    with use_runner(w.runner):
        async with _client(admin) as client:
            detail = (await client.get(f"{_BASE}/sessions/{row.id}")).json()
            read = (await client.get(f"{_BASE}/sessions/{row.id}/daemons")).json()
    shown = [detail["live"]["daemons"][0]["log_tail"], read["daemons"][0]["log_tail"]]
    for tail in shown:
        assert secret not in tail and "[secret API_KEY]" in tail and "listening" in tail


@pytest.mark.asyncio
async def test_a_sandbox_without_daemons_shows_none_and_offers_no_restart(db):  # noqa: F811
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    admin = await _committed_admin()
    with use_runner(w.runner):
        async with _client(admin) as client:
            detail = (await client.get(f"{_BASE}/sessions/{row.id}")).json()
            listing = (await client.get(f"{_BASE}/sessions")).json()
            refused = await client.post(f"{_BASE}/sessions/{row.id}/daemons/restart")
    assert detail["live"]["daemons"] is None
    assert [s["has_daemons"] for s in listing] == [False]
    assert refused.status_code == 409
    assert w.runner.restarted_daemons == []


@pytest.mark.asyncio
async def test_a_session_on_an_older_image_without_daemons_does_not_offer_the_restart(db):  # noqa: F811
    """What a sandbox has is what its own image froze, not what the workspace declares now."""
    w = await _world(db)
    await w.call("exec", {"command": "true"})
    from backend.schemas.execution_environments import ExecutionEnvironmentPatch
    from backend.services import execution_environments as environments_svc

    admin_user = await _committed_admin()
    await environments_svc.update_execution_environment(
        make_actor(admin_user),
        w.env.id,
        ExecutionEnvironmentPatch.model_validate({"daemons": DAEMONS}),
    )
    with use_runner(w.runner):
        async with _client(admin_user) as client:
            listing = (await client.get(f"{_BASE}/sessions")).json()
    assert [s["has_daemons"] for s in listing] == [False]


@pytest.mark.asyncio
async def test_the_restart_goes_to_the_runner_keeps_the_sandbox_and_is_audited(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    w.runner.daemon_list = [_info(), _info("sidecar")]
    admin = await _committed_admin()
    with use_runner(w.runner):
        async with _client(admin) as client:
            response = await client.post(f"{_BASE}/sessions/{row.id}/daemons/restart")
    assert response.status_code == 200, response.text
    assert [d["name"] for d in response.json()["daemons"]] == ["browser", "sidecar"]
    assert w.runner.restarted_daemons == [row.sandbox_id]
    await db.refresh(row)
    assert row.status == "running" and row.sandbox_id in w.runner.sandboxes
    assert w.runner.removed == []
    [audit] = await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_DAEMONS_RESTARTED, row.id)
    assert audit.admin_user_id == admin.id
    assert audit.confirmed_payload["daemons"] == ["browser", "sidecar"]
    assert audit.confirmed_payload["environment_id"] == str(w.env.id)


@pytest.mark.asyncio
async def test_the_restart_of_an_unknown_or_ended_session_is_refused(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    w.runner.daemon_list = [_info()]
    admin = await _committed_admin()
    with use_runner(w.runner):
        async with _client(admin) as client:
            missing = await client.post(f"{_BASE}/sessions/{uuid.uuid4()}/daemons/restart")
            await client.post(f"{_BASE}/sessions/{row.id}/stop")
            ended = await client.post(f"{_BASE}/sessions/{row.id}/daemons/restart")
            read = await client.get(f"{_BASE}/sessions/{row.id}/daemons")
    assert missing.status_code == 404
    assert ended.status_code == 409 and read.status_code == 409
    assert w.runner.restarted_daemons == []
    assert await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_DAEMONS_RESTARTED, row.id) == []


@pytest.mark.asyncio
async def test_the_routes_are_admin_only(db):  # noqa: F811
    user = await make_user(db)
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        some = uuid.uuid4()
        assert (await client.get(f"{_BASE}/sessions/{some}/daemons")).status_code == 403
        assert (await client.post(f"{_BASE}/sessions/{some}/daemons/restart")).status_code == 403


@pytest.mark.asyncio
async def test_the_assistant_reads_the_daemons_and_changes_them_only_after_the_confirm(db):  # noqa: F811
    runner = SessionRunner()
    env = await make_environment(db, runner, daemons=[DAEMONS[1]])
    admin = await _committed_admin()
    actor = make_actor(admin)
    assert get_admin_tool("get_environment_daemons").mutating is False
    assert get_admin_tool("update_environment_daemons").mutating is True
    assert get_admin_tool("restart_environment_session_daemons").mutating is True

    read = await _tool("get_environment_daemons", {"environment_id": str(env.id)}, actor)
    assert read.status == "success"
    assert [d["name"] for d in read.payload["daemons"]] == ["sidecar"]

    args = {"environment_id": str(env.id), "daemons": DAEMONS}
    asked: list[str] = []

    async def decline(tool, a):
        asked.append(tool.name)
        return False

    async def approve(tool, a):
        asked.append(tool.name)
        return True

    declined = await _tool("update_environment_daemons", args, actor, confirm_cb=decline)
    blocked = await _tool("update_environment_daemons", args, actor)
    assert declined.status == "declined" and blocked.status != "success"
    unchanged = await _tool("get_environment_daemons", {"environment_id": str(env.id)}, actor)
    assert [d["name"] for d in unchanged.payload["daemons"]] == ["sidecar"]

    done = await _tool("update_environment_daemons", args, actor, confirm_cb=approve)
    assert done.status == "success", done.error
    changed = await _tool("get_environment_daemons", {"environment_id": str(env.id)}, actor)
    assert [d["name"] for d in changed.payload["daemons"]] == ["browser", "sidecar"]

    refused = await _tool(
        "update_environment_daemons",
        {"environment_id": str(env.id), "daemons": [{**DAEMONS[0], "memory_mib": 200000}]},
        actor,
        confirm_cb=approve,
    )
    assert refused.status != "success"


@pytest.mark.asyncio
async def test_the_assistants_restart_waits_for_the_confirm_and_is_audited(db):  # noqa: F811
    w = await _world(db, daemons=DAEMONS)
    await w.call("exec", {"command": "true"})
    [row] = await _sessions(db, w.env.id)
    w.runner.daemon_list = [_info()]
    admin = await _committed_admin()
    actor = make_actor(admin)
    args = {"session_id": str(row.id)}

    async def decline(tool, a):
        return False

    async def approve(tool, a):
        return True

    with use_runner(w.runner):
        declined = await _tool(
            "restart_environment_session_daemons", args, actor, confirm_cb=decline
        )
        assert declined.status == "declined" and w.runner.restarted_daemons == []
        done = await _tool("restart_environment_session_daemons", args, actor, confirm_cb=approve)
    assert done.status == "success", done.error
    assert w.runner.restarted_daemons == [row.sandbox_id]
    assert (
        len(await _admin_rows(AdminActionType.ENVIRONMENT_SESSION_DAEMONS_RESTARTED, row.id)) == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_daemons", "employee_stop", "runner_restarted", "noted"),
    [
        (True, True, True, True),
        # A cancellation that is not the employee's Stop (a shutdown's drain, an automation):
        # the runner is not told anything, so nothing is claimed.
        (True, False, True, False),
        # The runner says it did not restart them: the line is not shown.
        (True, True, False, False),
        (False, True, True, False),
    ],
)
async def test_a_stopped_call_notes_the_restart_only_when_the_runner_confirms_it(
    db,  # noqa: F811
    with_daemons,
    employee_stop,
    runner_restarted,
    noted,
):
    import asyncio

    from backend.environments.context import turn_daemons_restarted, turn_stop_requested

    w = await _world(db, **({"daemons": DAEMONS} if with_daemons else {}))
    await w.call("exec", {"command": "true"})
    entered = asyncio.Event()
    hold = asyncio.Event()

    async def observe(call: str) -> None:
        if call == "exec":
            entered.set()
            await hold.wait()

    cell = [False]
    token = turn_daemons_restarted.set(cell)
    stop_token = turn_stop_requested.set(lambda: employee_stop)
    w.runner.restart_on_stop = runner_restarted
    try:
        w.runner.observe = observe
        task = asyncio.ensure_future(w.call("exec", {"command": "sleep 100"}))
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        turn_daemons_restarted.reset(token)
        turn_stop_requested.reset(stop_token)
    assert cell == [noted]
    assert bool(w.runner.stops_sent) is (with_daemons and employee_stop)


@pytest.mark.asyncio
async def test_the_size_check_counts_the_daemons_of_the_image_the_session_starts_on(db):  # noqa: F811
    """The environment's daemons may have been edited since its image was built: a session
    starts on the image, so the check must count the image's daemons, not the current ones."""
    from sqlalchemy import null, update

    from backend.db.models.environments import ExecutionEnvironment
    from backend.services import environment_sessions as sessions
    from backend.services import sandbox_sizes

    w = await _world(db, daemons=DAEMONS)
    # The saved definition now declares none; the built image still has the two.
    await db.execute(
        update(ExecutionEnvironment)
        .where(ExecutionEnvironment.id == w.env.id)
        .values(daemons=null())
    )
    await db.commit()
    real = sandbox_sizes.environment_start_size

    async def spy(db, *, name, runner_id, asked: sandbox_sizes.Asked):
        seen.append([d["name"] for d in asked.daemons])
        return await real(db, name=name, runner_id=runner_id, asked=asked)

    seen: list[list[str]] = []
    with patch.object(sandbox_sizes, "environment_start_size", spy):
        await sessions.start_size(w.env.id, None)
    assert seen == [["browser", "sidecar"]]
