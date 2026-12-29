"""What the client sends a runner about daemons: nothing at all when there are none, so a runner
that predates them (it refuses an unknown field) still serves every workspace without."""

from __future__ import annotations

import json

import httpx2
import pytest

from backend.constants import (
    SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS,
    WORKSPACE_DAEMON_FILE_WAIT_SECONDS,
)
from backend.environments.image import image_hash
from backend.sandbox_runner.client import (
    SandboxDaemonNotReadyClientError,
    SandboxRunnerClient,
    _create_body,
)
from backend.sandbox_runner.schemas import BuildImageRequest, CreateSandboxRequest, ServiceDaemon

ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"


def _create(**fields) -> CreateSandboxRequest:
    return CreateSandboxRequest(
        environment_id=ENV_ID,
        definition_hash="deadbeefcafe0123",
        session_id="s-1",
        idle_ttl=900,
        max_lifetime=3600,
        **fields,
    )


def _build(daemons: list[ServiceDaemon]) -> BuildImageRequest:
    hash_ = image_hash(
        "python:3.12-slim",
        [],
        daemons=[d.model_dump(mode="json", exclude_none=True) for d in daemons],
    )
    return BuildImageRequest(
        environment_id=ENV_ID,
        image_hash=hash_,
        base_image="python:3.12-slim",
        packages=[],
        daemons=daemons,
    )


def test_a_create_without_daemons_has_no_daemons_key():
    assert "daemons" not in _create_body(_create())


def test_a_create_with_daemons_sends_them():
    daemon = ServiceDaemon.model_validate({"name": "browser", "command": ["run"]})
    assert _create_body(_create(daemons=[daemon]))["daemons"][0]["name"] == "browser"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_daemons", [False, True])
async def test_a_build_sends_daemons_only_when_there_are_some(with_daemons):
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json={"outcome": "built", "image": "x", "log": ""})

    client = SandboxRunnerClient("http://runner", "t", transport=httpx2.MockTransport(handler))
    daemons = (
        [ServiceDaemon.model_validate({"name": "browser", "command": ["run"]})]
        if with_daemons
        else []
    )
    try:
        await client.build_image(_build(daemons))
    except Exception:  # noqa: BLE001 - only the request matters here
        pass
    assert ("daemons" in seen[0]) is with_daemons


def _not_ready_client(timeouts: list) -> SandboxRunnerClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx2.Response(
            409,
            json={
                "detail": {
                    "code": "daemon_not_ready",
                    "message": "browser is not ready",
                    "daemon": "browser",
                    "state": "starting",
                    "log_tail": "",
                    "daemons": [{"name": "browser", "state": "starting"}],
                }
            },
        )

    return SandboxRunnerClient("http://runner", "t", transport=httpx2.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["read", "write", "list"])
async def test_a_file_tool_the_runner_holds_for_a_daemon_is_given_time_and_refused_by_name(call):
    timeouts: list = []
    client = _not_ready_client(timeouts)
    with pytest.raises(SandboxDaemonNotReadyClientError) as caught:
        if call == "read":
            await client.read_file("sb", "a.txt")
        elif call == "write":
            await client.write_file("sb", "a.txt", b"x")
        else:
            await client.list_files("sb", ".")
    assert caught.value.daemon == "browser"
    # The runner may wait up to this long for the daemons before it does the operation.
    assert timeouts[0] > WORKSPACE_DAEMON_FILE_WAIT_SECONDS + SANDBOX_RUNNER_CALL_TIMEOUT_SECONDS


# --- the real client's Stop path -----------------------------------------------------------------


async def _cancelled_exec(wanted: bool, answer_restarted: bool = True):
    """Cancel a real `client.exec(..., stop=...)` while the runner holds the request open."""
    import asyncio

    from backend.sandbox_runner.client import ExecStop

    log: list[str] = []
    release = asyncio.Event()

    class Transport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/cancel"):
                log.append("cancel-post")
                return httpx2.Response(
                    200, json={"stopped": True, "daemons_restarted": answer_restarted}
                )
            log.append("exec-open")
            try:
                await release.wait()
            except asyncio.CancelledError:
                log.append("exec-closed")
                raise
            return httpx2.Response(200, json={})

    client = SandboxRunnerClient("http://runner", "t", transport=Transport())
    stop = ExecStop(wanted=lambda: wanted)
    task = asyncio.ensure_future(client.exec("sb", ["true"], 5, stop=stop, daemons=True))
    while "exec-open" not in log:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return log, stop


@pytest.mark.asyncio
async def test_a_cancelled_exec_that_is_the_employees_stop_tells_the_runner_before_closing():
    log, stop = await _cancelled_exec(wanted=True)
    assert log == ["exec-open", "cancel-post", "exec-closed"]
    assert stop.daemons_restarted is True


@pytest.mark.asyncio
async def test_the_runners_answer_is_what_is_recorded():
    _log, stop = await _cancelled_exec(wanted=True, answer_restarted=False)
    assert stop.daemons_restarted is False


@pytest.mark.asyncio
async def test_a_cancelled_exec_that_is_not_the_employees_stop_sends_nothing():
    log, stop = await _cancelled_exec(wanted=False)
    assert log == ["exec-open", "exec-closed"]
    assert stop.daemons_restarted is False
