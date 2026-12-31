# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""A real turn, run by the real runner, asks for its notification: an answer that is ready, a turn
that failed, and nothing for a Stop. The push service is a ``MockTransport``; what is asserted is
what the device receives (the push is sent off the turn's path, so each test waits for it)."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import httpx
import pytest

from backend.agents.llm import LLMTransientError, _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.services import push_notifications as push
from backend.services.webpush import b64url_encode
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    runner,
    session_factory,
    start,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
    _patched_supervisor,
)
from backend.tests.integration.test_push_notifications import Device, PushServices
from backend.turns import TurnAddress

pytestmark = [
    pytest.mark.push_hooks,
    pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles"),
]


async def _device_for(user) -> tuple[Device, PushServices]:
    services = PushServices()
    device = services.add(Device())
    await push.subscribe(
        user.id,
        endpoint=device.endpoint,
        p256dh=b64url_encode(device.public),
        auth=b64url_encode(device.auth),
        label=None,
    )
    return device, services


async def _settle(runner) -> None:
    from backend.telemetry.writer import drain_pending_writes
    from backend.tests.fixtures.waits import idle

    await idle(runner)
    await drain_pending_writes()
    for _ in range(10):
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_turn_that_ends_with_an_answer_notifies_the_device(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    device, services = await _device_for(user)

    async def supervisor(**kwargs):
        return SupervisorResult(
            response="an answer nobody sees in the notification", persona_name="p"
        )

    with services.patch(), _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await _settle(runner)
        await until(lambda: bool(device.received))
    (payload,) = device.received
    assert payload["title"].lower().endswith("your answer is ready")
    assert payload["tag"] == str(conv.id)
    assert "nobody sees" not in str(payload)


@pytest.mark.asyncio
async def test_a_failed_turn_notifies_and_a_stopped_one_does_not(session_factory, runner):
    user = await _make_user(session_factory)
    failing = await _make_conversation(session_factory, user.id)
    stopped = await _make_conversation(session_factory, user.id)
    device, services = await _device_for(user)
    wrote = asyncio.Event()

    async def fails(**kwargs):
        raise LLMTransientError("gpt-x", status_code=503, attempts=2)

    async def writes(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with services.patch():
        with _patched_supervisor(fails):
            start(runner, session_factory, user, failing.id, Viewer())
            await _settle(runner)
            await until(lambda: bool(device.received))
        assert "could not be completed" in device.received[0]["title"] or (
            "failed" in device.received[0]["title"]
        )
        assert device.received[0]["tag"] == str(failing.id)

        with _patched_supervisor(writes):
            start(runner, session_factory, user, stopped.id, Viewer())
            await wrote.wait()
            await runner.stop(TurnAddress(stopped.id), requested_by=user.id)
            await _settle(runner)
    assert [p["tag"] for p in device.received] == [str(failing.id)]


@pytest.mark.asyncio
async def test_a_slow_push_service_never_holds_the_turn_up(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    device, services = await _device_for(user)
    release = asyncio.Event()

    async def supervisor(**kwargs):
        return SupervisorResult(response="done", persona_name="p")

    async def slow(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return httpx.Response(201)

    with (
        patch.object(
            push, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(slow))
        ),
        _patched_supervisor(supervisor),
    ):
        start(runner, session_factory, user, conv.id, Viewer())
        await asyncio.wait_for(_settle(runner), timeout=10)
        assert runner.snapshot(user.id, conv.id).status == "idle"
        release.set()
    del device, services
