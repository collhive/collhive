# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""The admin view of the chat runners: the dashboard's
"Chat runners" REST route and the Admin Assistant's read tool, over the same
service. Counts, ages and ids only - never a prompt."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, update

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.models.platform import ChatRunnerRow
from backend.main import create_app
from backend.services import chat_runners as presence
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_chat_runner_queue import queued_row
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    _truncate_after,
    session_factory,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def _client(user, *, admin: bool = True) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _world(maker):
    admin = await _make_user(maker)
    runner_a, runner_b, dead = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await presence.register_runner(runner_a, "chat-runner-1:41", 32)
    await presence.register_runner(runner_b, "chat-runner-2:7", 16)
    await presence.beat_runner(runner_a, 5, 32, "chat-runner-1:41")
    await presence.register_runner(dead, "gone:1", 8)
    async with maker() as s:
        await s.execute(
            update(ChatRunnerRow)
            .where(ChatRunnerRow.id == dead)
            .values(heartbeat_at=func.clock_timestamp() - timedelta(minutes=3))
        )
        await s.commit()
    users = [await _make_user(maker) for _ in range(2)]
    queued = []
    for age, user in zip((90, 20), users, strict=True):
        conv = await _make_conversation(maker, user.id)
        queued.append(await queued_row(maker, user.id, conv.id, age_seconds=age))
    return admin, (runner_a, runner_b, dead), queued


@pytest.mark.asyncio
async def test_the_dashboard_route_lists_runners_slots_queue_and_oldest_wait(session_factory):
    admin, (a, b, dead), queued = await _world(session_factory)
    async with _client(admin) as client:
        r = await client.get("/api/admin/chat-runners")
    assert r.status_code == 200
    body = r.json()
    by_id = {x["id"]: x for x in body["runners"]}
    assert by_id[str(a)]["label"] == "chat-runner-1:41" and by_id[str(a)]["slots_in_use"] == 5
    assert (by_id[str(a)]["cap"], by_id[str(b)]["cap"]) == (32, 16)
    assert by_id[str(a)]["alive"] and by_id[str(b)]["alive"] and not by_id[str(dead)]["alive"]
    assert by_id[str(dead)]["seconds_since_beat"] >= 170
    assert (body["alive_runners"], body["slots_in_use"], body["capacity"]) == (2, 5, 48)
    assert body["queued_turns"] == 2 and body["running_turns"] == 0
    assert body["oldest_wait_seconds"] >= 90
    assert [q["message_id"] for q in body["queued"]] == [str(queued[0].id), str(queued[1].id)]
    assert body["stalled"] is True and body["healthy"] is False  # 90 s > the 60 s default
    # Never any content.
    assert "hello" not in r.text


@pytest.mark.asyncio
async def test_the_route_is_admin_only_and_empty_without_runners(session_factory):
    admin = await _make_user(session_factory)
    async with _client(admin) as client:
        body = (await client.get("/api/admin/chat-runners")).json()
    assert body["runners"] == [] and body["alive_runners"] == 0 and body["healthy"] is False
    assert body["oldest_wait_seconds"] is None and body["queued"] == []

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        assert (await anon.get("/api/admin/chat-runners")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_a_healthy_fleet_is_reported_healthy(session_factory):
    admin = await _make_user(session_factory)
    await presence.register_runner(uuid.uuid4(), "r:1", 4)
    async with _client(admin) as client:
        body = (await client.get("/api/admin/chat-runners")).json()
    assert body["healthy"] is True and body["stalled"] is False


@pytest.mark.asyncio
async def test_the_assistant_tool_reads_the_same_data_and_is_read_only(session_factory):
    admin, (a, _b, _dead), queued = await _world(session_factory)
    tool = get_admin_tool("get_chat_runners")
    assert tool is not None and tool.mutating is False
    result = await run_admin_tool(
        tool,
        {},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "success"
    payload = result.payload
    assert payload.alive_runners == 2 and payload.queued_turns == 2 and payload.stalled
    assert {str(r.id) for r in payload.runners if r.alive} >= {str(a)}
    with patch("backend.services.chat_runners.CHAT_QUEUE_STALL_SECONDS", 600.0):
        calm = (
            await run_admin_tool(
                tool,
                {},
                actor=make_actor(admin),
                audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            )
        ).payload
    assert calm.stalled is False and calm.healthy is True
