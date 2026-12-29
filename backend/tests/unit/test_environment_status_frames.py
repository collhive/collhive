"""The ``environment_status`` frames' employee copy: a ``failed`` frame carries fixed employee text
and never the
model's tool error (runner, Docker, egress and configuration text), names
the environment by id, and every ``starting`` ends in ``ready`` or
``failed``. No database: the sandbox start and the session store are faked."""

from __future__ import annotations

import asyncio
import types
import uuid
from unittest import mock

import pytest
from pydantic_ai import ModelRetry

from backend.environments import dispatch
from backend.environments.context import environment_status_cb
from backend.orchestrator import EnvironmentUnavailableError
from backend.sandbox_runner.client import (
    SandboxEgressUnavailableClientError,
    SandboxGpuBusyClientError,
    SandboxRunnerAuthError,
    SandboxRunnerUnavailableError,
)
from backend.services.environment_sessions import Reservation

ENV_ID = uuid.uuid4()
ENV = types.SimpleNamespace(
    display_name="Python",
    environment_id=ENV_ID,
    idle_timeout_seconds=1,
    max_lifetime_seconds=1,
    internet_access=True,
    network_allowlist=None,
    image_hash="h",
    gpu="none",
)
FAILED = (
    "The «Python» environment couldn't start. If this keeps happening, contact your administrator."
)
BUSY = (
    "The «Python» environment is busy right now: too many sandboxes are running. "
    "Try again in a few minutes."
)
# Operator detail that must never reach an employee.
INTERNALS = (
    "Docker",
    "CVE",
    "SANDBOX_RUNNER",
    "TLS",
    "runner",
    "egress",
    "Tell the user",
)


@pytest.fixture
def frames():
    out: list[dict] = []

    async def send(frame):
        out.append(frame)

    token = environment_status_cb.set(send)
    yield out
    environment_status_cb.reset(token)


async def _failing_start(exc: BaseException) -> str:
    async def boom(*a, **k):
        raise exc

    with (
        mock.patch("backend.orchestrator.start_sandbox", boom),
        mock.patch.object(dispatch.sessions, "sandbox_label", lambda *a: "l"),
        mock.patch.object(dispatch.sessions, "install_id", mock.AsyncMock(return_value="i")),
        mock.patch.object(dispatch, "_end", mock.AsyncMock()),
    ):
        with pytest.raises(ModelRetry) as exc_info:
            await dispatch._start(
                ENV,
                types.SimpleNamespace(
                    id="r", runner_id=None, cpus=None, memory_mib=None, work_mib=None
                ),
                None,
                None,
                asyncio.get_running_loop().time() + 100,
            )
    return str(exc_info.value)


@pytest.mark.asyncio
async def test_a_busy_gpu_tells_the_employee_what_to_do_and_the_model_the_same_line(frames):
    """The one start refusal whose own line reaches the employee, since it says what
    to do (wait for a session to end); every other refusal stays the fixed copy."""
    busy = SandboxGpuBusyClientError("RUNNER TEXT that must never be forwarded")
    unavailable = EnvironmentUnavailableError(f"The sandbox could not start: {busy}")
    unavailable.__cause__ = busy
    line = "The only GPU on «Render box» is in use; try again when a session ends."

    with mock.patch.object(
        dispatch.sandbox_gpus, "busy_message", mock.AsyncMock(return_value=line)
    ):
        model_sentence = await _failing_start(unavailable)
    assert [f["state"] for f in frames] == ["starting", "failed"]
    assert frames[-1]["message"] == line
    assert line in model_sentence and "Tell the user" in model_sentence
    assert "RUNNER TEXT" not in model_sentence and "RUNNER TEXT" not in str(frames)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        EnvironmentUnavailableError(
            "The sandbox could not start: "
            + str(
                SandboxEgressUnavailableClientError(
                    "Docker Engine 25.0 or newer is required for internet access "
                    "(CVE-2024-29018); this daemon reports '24.0.7'."
                )
            )
        ),
        EnvironmentUnavailableError(
            str(
                SandboxRunnerAuthError(
                    "The sandbox runner refused this caller's credentials "
                    "(SANDBOX_RUNNER_TOKEN mismatch)."
                )
            )
        ),
        EnvironmentUnavailableError(
            str(
                SandboxRunnerUnavailableError(
                    "The sandbox runner's TLS certificate could not be verified "
                    "(check SANDBOX_RUNNER_TLS_CA)."
                )
            )
        ),
        TimeoutError(),
    ],
)
async def test_a_failed_start_tells_the_employee_fixed_copy_not_the_models_sentence(frames, exc):
    model_sentence = await _failing_start(exc)
    assert [f["state"] for f in frames] == ["starting", "failed"]
    failed = frames[-1]
    assert failed["message"] == FAILED
    assert failed["environment_id"] == str(ENV_ID) and failed["environment"] == "Python"
    for word in INTERNALS:
        assert word not in failed["message"]
    # The model keeps its own, fuller sentence.
    assert failed["message"] != model_sentence and "Tell the user" in model_sentence


@pytest.mark.asyncio
async def test_the_timeout_sentence_the_model_gets_ends_with_a_full_stop(frames):
    sentence = await _failing_start(TimeoutError())
    assert "seconds. Tell the user" in sentence


@pytest.mark.asyncio
async def test_the_ceiling_and_every_other_refusal_use_the_two_employee_strings(frames):
    await dispatch._status(ENV, "failed", busy=True)
    await dispatch._status(ENV, "failed")
    assert [f["message"] for f in frames] == [BUSY, FAILED]
    assert dispatch.EMPLOYEE_CEILING_MESSAGE.format(name="X") == (
        "The «X» environment is busy right now: too many sandboxes are running. "
        "Try again in a few minutes."
    )


@pytest.mark.asyncio
async def test_a_ceiling_refusal_sends_the_busy_copy_not_the_ceiling_text(frames):
    reservation = Reservation(kind="refused", ceiling="global", limit=20)
    trace = mock.Mock()
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        pytest.raises(ModelRetry) as exc_info,
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=trace)
    assert frames[-1]["message"] == BUSY
    assert "20" not in frames[-1]["message"] and "ceiling" not in frames[-1]["message"]
    assert "global ceiling" in str(exc_info.value)  # the model's sentence is unchanged


@pytest.mark.asyncio
async def test_giving_up_after_the_reserve_attempts_ends_the_starting_in_failed(frames):
    row = types.SimpleNamespace(id=uuid.uuid4(), status="starting")
    reservation = Reservation(kind="existing", row=row)
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        mock.patch.object(dispatch, "_wait_for_start", mock.AsyncMock(return_value=None)),
        pytest.raises(ModelRetry),
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock())
    assert frames[0]["state"] == "starting"
    assert frames[-1]["state"] == "failed" and frames[-1]["message"] == FAILED


@pytest.mark.asyncio
async def test_a_reused_session_that_gives_up_sends_no_frame(frames):
    reservation = Reservation(kind="gone")
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        pytest.raises(ModelRetry),
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock())
    assert frames == []


def _existing(status: str, **row) -> Reservation:
    return Reservation(
        kind="existing", row=types.SimpleNamespace(id=uuid.uuid4(), status=status, **row)
    )


@pytest.mark.asyncio
async def test_a_reserve_that_finds_a_running_row_after_a_stale_wait_still_sends_ready(frames):
    from backend.db.constants import EnvironmentSessionStatus

    reservations = [
        _existing(EnvironmentSessionStatus.STARTING),
        _existing(EnvironmentSessionStatus.RUNNING, sandbox_id="s"),
    ]
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(side_effect=reservations)),
        mock.patch.object(dispatch, "_wait_for_start", mock.AsyncMock(return_value=None)),
    ):
        row, started_here = await dispatch._ensure_session(
            ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock()
        )
    assert started_here is False and row.status == EnvironmentSessionStatus.RUNNING
    assert [f["state"] for f in frames] == ["starting", "ready"]


@pytest.mark.asyncio
async def test_an_unexpected_error_after_starting_sends_failed_and_propagates(frames):
    from backend.db.constants import EnvironmentSessionStatus

    reservation = _existing(EnvironmentSessionStatus.STARTING)
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        mock.patch.object(
            dispatch, "_wait_for_start", mock.AsyncMock(side_effect=RuntimeError("db is down"))
        ),
        pytest.raises(RuntimeError, match="db is down"),
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock())
    assert [f["state"] for f in frames] == ["starting", "failed"]
    assert frames[-1]["message"] == FAILED and "db is down" not in frames[-1]["message"]


@pytest.mark.asyncio
async def test_a_cancelled_turn_sends_no_closing_frame(frames):
    from backend.db.constants import EnvironmentSessionStatus

    reservation = _existing(EnvironmentSessionStatus.STARTING)
    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        mock.patch.object(
            dispatch, "_wait_for_start", mock.AsyncMock(side_effect=asyncio.CancelledError)
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock())
    assert [f["state"] for f in frames] == ["starting"]


@pytest.mark.asyncio
async def test_a_closed_start_is_not_closed_twice(frames):
    from backend.db.constants import EnvironmentSessionStatus

    reservation = _existing(EnvironmentSessionStatus.STARTING)
    running = types.SimpleNamespace(id=uuid.uuid4(), status=EnvironmentSessionStatus.RUNNING)

    async def wait(env, row, deadline):
        await dispatch._status(env, "ready")  # a closing frame already went out
        return running

    with (
        mock.patch.object(dispatch.sessions, "reserve", mock.AsyncMock(return_value=reservation)),
        mock.patch.object(dispatch, "_wait_for_start", wait),
    ):
        await dispatch._ensure_session(ENV, mock.Mock(), user_id=uuid.uuid4(), trace=mock.Mock())
    assert [f["state"] for f in frames] == ["starting", "ready"]
