"""The server sends a turn's usage only to a user whose setting, or
DEBUG grant, allows it - on every channel. Driven through the real turn and the
real read handlers with the model side mocked; asserted on what leaves the
server, so the client can never receive what it should not show.

Channels pinned: the `response` frame of a turn, the conversation read
(`GET /api/conversations/{id}`, one `usage` per assistant message) and the
conversation usage endpoint (`GET /api/conversations/{id}/usage`), each for
every value of the setting and with the DEBUG grant; plus the conversation
total (an aggregate over `audit_tool_calls`, owner-scoped, old rows partial,
the title excluded)."""

from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import null as sa_null
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services.usage_boxes import ALL_USAGE, NO_USAGE, UsageBoxes
from backend.services.usage_view import effective_visibility
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Named combinations of the three Show-usage boxes.
LEVELS = {
    "none": NO_USAGE,
    "tokens": UsageBoxes(tokens=True),
    "tokens_and_cost": UsageBoxes(tokens=True, cost=True),
    "model": UsageBoxes(model=True),
    "cost": UsageBoxes(cost=True),
    "all": ALL_USAGE,
}

ALL_CASES = [
    ("none", False),
    ("tokens", False),
    ("tokens_and_cost", False),
    ("model", False),
    ("cost", False),
    ("all", False),
    ("none", True),
    ("tokens", True),
]


@pytest_asyncio.fixture
async def sf():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _make_user(sf, *, visibility="none", debug=False) -> User:
    async with sf() as s:
        user = User(
            email=f"u-{uuid.uuid4()}@test.com",
            display_name="U",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
            usage_show_model=LEVELS[visibility].model,
            usage_show_tokens=LEVELS[visibility].tokens,
            usage_show_cost=LEVELS[visibility].cost,
            debug_enabled=debug,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_model(sf, input_price="0.003", output_price="0.015") -> uuid.UUID:
    async with sf() as s:
        provider = LlmProvider(
            kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(
            provider_id=provider.id,
            model_identifier=f"m-{uuid.uuid4().hex[:8]}",
            display_name="Priced Model",
            cost_per_1k_input_tokens=Decimal(input_price) if input_price else None,
            cost_per_1k_output_tokens=Decimal(output_price) if output_price else None,
        )
        s.add(model)
        await s.commit()
        return model.id


async def _make_conversation(sf, user_id) -> uuid.UUID:
    async with sf() as s:
        conv = Conversation(user_id=user_id)
        s.add(conv)
        await s.commit()
        return conv.id


def _usage(model_id, *, i=2000, o=1000, extra_calls=()) -> dict:
    calls = [
        {
            "agent_purpose": "tool_loop",
            "model_id": str(model_id),
            "model": "Priced Model",
            "role": "primary",
            "input_tokens": i,
            "output_tokens": o,
            "requests": 1,
        },
        *extra_calls,
    ]
    return {
        "input_tokens": sum(c["input_tokens"] for c in calls),
        "output_tokens": sum(c["output_tokens"] for c in calls),
        "requests": len(calls),
        "calls": calls,
    }


async def _turn(sf, user: User, conversation_id, usage: dict) -> FakeWebSocket:
    from backend.api import chat as chat_module

    async def _run(**kwargs):
        return SupervisorResult(response="the answer", persona_name="p", usage=usage)

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = FakeWebSocket()
    async with sf() as db:
        db_user = await db.get(User, user.id)
        with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
            await chat_module._process_turn(
                ws, db_user, db, {"message": "hello", "conversation_id": str(conversation_id)}
            )
    await _drain_background_tasks()
    return ws


def _response(ws: FakeWebSocket) -> dict:
    (frame,) = ws.frames_of_type("response")
    return frame


def _no_cost_anywhere(payload) -> bool:
    text = json.dumps(payload)
    return "cost" not in text


# ---------------------------------------------------------------------------
# The turn's `response` frame
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "debug"), ALL_CASES)
async def test_the_response_frame_carries_usage_only_as_allowed(sf, setting, debug):
    user = await _make_user(sf, visibility=setting, debug=debug)
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)

    frame = _response(await _turn(sf, user, conv, _usage(model_id)))

    shown = effective_visibility(debug, LEVELS[setting])
    if not shown.any:
        assert "usage" not in frame
        assert "tokens" not in json.dumps(frame).lower().replace("the answer", "")
        return
    usage = frame["usage"]
    # Each box gates its own fields, independently of the others.
    assert (usage["total_tokens"] == 3000) is shown.tokens
    assert (usage["total_tokens"] is None) is not shown.tokens
    assert ("cost_usd" in usage) is shown.cost
    assert (usage["models"] == ["Priced Model"]) is shown.model
    assert (usage["models"] == []) is not shown.model
    assert "calls" not in usage  # no per-call detail is sent to anyone
    if shown.cost:
        assert usage["cost_usd"] == "0.02100000"
        assert usage["cost_partial"] is False
    else:
        assert _no_cost_anywhere(usage)
    if not shown.model:
        assert "Priced Model" not in json.dumps(frame)


@pytest.mark.asyncio
async def test_the_frame_and_the_stored_row_carry_the_same_snapshot(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    ws = await _turn(sf, user, conv, _usage(model_id))
    async with sf() as s:
        (row,) = (
            (
                await s.execute(
                    AuditEvent.__table__.select().where(AuditEvent.conversation_id == conv)
                )
            )
            .mappings()
            .all()
        )
    assert _response(ws)["usage"]["cost_usd"] == format(row["cost_usd"], "f")


@pytest.mark.asyncio
async def test_a_turn_without_usage_sends_none_whatever_the_setting(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    conv = await _make_conversation(sf, user.id)
    ws = await _turn(sf, user, conv, None)  # type: ignore[arg-type]
    assert "usage" not in _response(ws)


@pytest.mark.asyncio
async def test_the_setting_is_read_every_turn(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    assert "usage" in _response(await _turn(sf, user, conv, _usage(model_id)))

    async with sf() as s:
        await s.execute(
            update(User)
            .where(User.id == user.id)
            .values(usage_show_tokens=False, usage_show_cost=False)
        )
        await s.commit()
    ws = await _turn(sf, user, conv, _usage(model_id))
    assert "usage" not in _response(ws)


# ---------------------------------------------------------------------------
# The conversation read
# ---------------------------------------------------------------------------


async def _read(user: User, conv, setting, debug):
    from backend.api.conversations import get_conversation

    return await get_conversation(conv, user.id, effective_visibility(debug, LEVELS[setting]))


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "debug"), ALL_CASES)
async def test_the_conversation_read_attaches_usage_to_assistant_messages_as_allowed(
    sf, setting, debug
):
    user = await _make_user(sf, visibility=setting, debug=debug)
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(model_id))

    detail = await _read(user, conv, setting, debug)

    by_role = {m.role: m for m in detail.messages}
    assert by_role["user"].usage is None
    shown = effective_visibility(debug, LEVELS[setting])
    dumped = detail.model_dump(mode="json")
    if not shown.any:
        assert by_role["assistant"].usage is None
        assert dumped["messages"][-1]["usage"] is None
        return
    usage = by_role["assistant"].usage
    wire = dumped["messages"][-1]["usage"]
    assert (usage.total_tokens == 3000) is shown.tokens
    assert (wire["total_tokens"] is None) is not shown.tokens
    assert (usage.models == ["Priced Model"]) is shown.model
    assert (wire["models"] == []) is not shown.model
    assert "calls" not in wire
    if shown.cost:
        assert usage.cost_usd == "0.02100000"
    else:
        # On the wire no cost value reaches a viewer without the Cost box.
        assert usage.cost_usd is None and usage.cost_partial is None
        assert wire["cost_usd"] is None and wire["cost_partial"] is None


@pytest.mark.asyncio
async def test_a_message_from_before_the_snapshot_shows_tokens_and_a_partial_cost(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(model_id))
    # Make the row look like one written before migration 0169.
    async with sf() as s:
        await s.execute(
            update(AuditEvent)
            .where(AuditEvent.conversation_id == conv)
            .values(cost_usd=None, cost_partial=None, cost_details=sa_null())
        )
        await s.commit()

    detail = await _read(user, conv, "tokens_and_cost", False)
    usage = next(m for m in detail.messages if m.role == "assistant").usage
    assert usage.total_tokens == 3000
    assert usage.cost_usd is None
    assert usage.cost_partial is True


# ---------------------------------------------------------------------------
# The conversation usage endpoint
# ---------------------------------------------------------------------------


async def _usage_of(user: User, conv, setting, debug):
    from backend.api.conversations import get_conversation_usage

    return await get_conversation_usage(conv, user.id, effective_visibility(debug, LEVELS[setting]))


@pytest.mark.asyncio
async def test_the_usage_endpoint_refuses_a_user_who_may_see_none(sf):
    user = await _make_user(sf)
    conv = await _make_conversation(sf, user.id)
    for setting, debug in (("none", False), ("model", False)):
        with pytest.raises(HTTPException) as err:
            await _usage_of(user, conv, setting, debug)
        assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_the_usage_endpoint_is_owner_scoped(sf):
    owner = await _make_user(sf, visibility="tokens_and_cost")
    other = await _make_user(sf, visibility="tokens_and_cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, owner.id)
    await _turn(sf, owner, conv, _usage(model_id))

    with pytest.raises(HTTPException) as err:
        await _usage_of(other, conv, "tokens_and_cost", False)
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_the_usage_endpoint_totals_the_conversation_by_model(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    m1 = await _make_model(sf, "0.003", "0.015")
    m2 = await _make_model(sf, "0.001", "0.002")
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(m1, i=2000, o=1000))
    second = _usage(
        m2,
        i=1000,
        o=500,
        extra_calls=[
            {
                "agent_purpose": "route",
                "model_id": str(m1),
                "model": "Priced Model",
                "role": "primary",
                "input_tokens": 1000,
                "output_tokens": 0,
                "requests": 1,
            },
            {  # the title is not part of the answer
                "agent_purpose": "title_generation",
                "model_id": str(m1),
                "model": "Priced Model",
                "role": "primary",
                "input_tokens": 9999,
                "output_tokens": 9999,
                "requests": 1,
            },
        ],
    )
    await _turn(sf, user, conv, second)

    out = await _usage_of(user, conv, "tokens_and_cost", False)

    assert out.input_tokens == 2000 + 1000 + 1000
    assert out.output_tokens == 1000 + 500
    assert out.total_tokens == 5500
    # 0.021 + (0.001 + 0.001) + 0.003
    assert Decimal(out.cost_usd) == Decimal("0.026")
    assert out.cost_partial is False
    by_model = {m.model_id: m for m in out.models}
    assert by_model[str(m1)].input_tokens == 3000
    assert Decimal(by_model[str(m1)].cost_usd) == Decimal("0.024")
    assert by_model[str(m2)].output_tokens == 500
    assert by_model[str(m2)].calls == 1


@pytest.mark.asyncio
async def test_old_rows_count_tokens_and_make_the_total_partial(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(model_id))
    await _turn(sf, user, conv, _usage(model_id))
    async with sf() as s:  # one of the two turns predates the cost snapshot
        old = (
            (
                await s.execute(
                    AuditEvent.__table__.select().where(AuditEvent.conversation_id == conv).limit(1)
                )
            )
            .mappings()
            .first()
        )
        await s.execute(
            update(AuditEvent)
            .where(AuditEvent.id == old["id"])
            .values(cost_usd=None, cost_partial=None, cost_details=sa_null())
        )
        await s.commit()

    out = await _usage_of(user, conv, "tokens_and_cost", False)

    assert out.total_tokens == 6000
    assert Decimal(out.cost_usd) == Decimal("0.021")
    assert out.cost_partial is True
    unknown = [m for m in out.models if m.model_id is None]
    assert len(unknown) == 1 and unknown[0].input_tokens == 2000
    assert unknown[0].cost_partial is True


@pytest.mark.asyncio
async def test_the_tokens_only_usage_endpoint_carries_no_cost(sf):
    user = await _make_user(sf, visibility="tokens")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(model_id))

    out = await _usage_of(user, conv, "tokens", False)

    assert out.total_tokens == 3000
    assert out.cost_usd is None and out.cost_partial is None
    assert all(m.cost_usd is None and m.cost_partial is None for m in out.models)
    wire = out.model_dump(mode="json")
    assert wire["cost_usd"] is None and wire["cost_partial"] is None
    assert all(m["cost_usd"] is None and m["cost_partial"] is None for m in wire["models"])
    assert out.models[0].model == "Priced Model"


@pytest.mark.asyncio
async def test_an_empty_conversation_has_zero_usage(sf):
    user = await _make_user(sf, visibility="tokens_and_cost")
    conv = await _make_conversation(sf, user.id)
    out = await _usage_of(user, conv, "tokens_and_cost", False)
    assert out.total_tokens == 0
    assert out.models == []
    assert Decimal(out.cost_usd) == 0
    assert out.cost_partial is False


@pytest.mark.asyncio
async def test_the_usage_endpoint_is_served_over_http_with_the_users_setting(sf):
    """End to end through the router and the auth dependency: the visibility
    comes from the caller's own account, not from anything the client sends."""
    from httpx import ASGITransport, AsyncClient

    from backend.auth.jwt import get_current_user
    from backend.main import create_app
    from backend.tests.integration.conftest import make_actor

    user = await _make_user(sf, visibility="tokens")
    conv = await _make_conversation(sf, user.id)
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/api/conversations/{conv}/usage", params={"visibility": "tokens_and_cost"}
        )
        assert resp.status_code == 200, resp.text
        assert "cost_usd" not in resp.json() or resp.json()["cost_usd"] is None

        none_user = await _make_user(sf)
        none_conv = await _make_conversation(sf, none_user.id)

        async def _override_none():
            return make_actor(none_user, is_admin=None)

        app.dependency_overrides[get_current_user] = _override_none
        assert (await client.get(f"/api/conversations/{none_conv}/usage")).status_code == 403
        detail = await client.get(f"/api/conversations/{none_conv}")
        assert detail.status_code == 200
        assert all(m["usage"] is None for m in detail.json()["messages"])


@pytest.mark.asyncio
async def test_a_call_both_unpriced_and_unmeasured_makes_the_tokens_partial_everywhere(sf):
    """The conversation total's tokens_partial must agree
    with the per-answer line when a call is unpriced AND unmeasured."""
    user = await _make_user(sf, visibility="tokens_and_cost")
    unpriced = await _make_model(sf, None, None)
    conv = await _make_conversation(sf, user.id)
    usage = _usage(unpriced, extra_calls=[])
    usage["calls"][0]["unmeasured_requests"] = 1
    await _turn(sf, user, conv, usage)

    detail = await _read(user, conv, "tokens_and_cost", False)
    line = next(m for m in detail.messages if m.role == "assistant").usage
    total = await _usage_of(user, conv, "tokens_and_cost", False)
    assert line.tokens_partial is True
    assert total.tokens_partial is True


@pytest.mark.asyncio
async def test_another_users_audit_row_on_the_conversation_is_not_counted(sf):
    owner = await _make_user(sf, visibility="tokens_and_cost")
    stranger = await _make_user(sf)
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, owner.id)
    await _turn(sf, owner, conv, _usage(model_id))
    async with sf() as s:
        s.add(
            AuditEvent(
                user_id=stranger.id,
                user_role="user",
                status="success",
                conversation_id=conv,
                token_usage=_usage(model_id, i=9000, o=9000),
                cost_usd=Decimal("99"),
                cost_partial=False,
                cost_details=[
                    {
                        "purpose": "tool_loop",
                        "model_id": str(model_id),
                        "model": "Priced Model",
                        "role": "primary",
                        "input_tokens": 9000,
                        "output_tokens": 9000,
                        "cost": "99",
                        "partial_reason": None,
                    }
                ],
            )
        )
        await s.commit()
    total = await _usage_of(owner, conv, "tokens_and_cost", False)
    assert total.total_tokens == 3000
    assert Decimal(total.cost_usd) == Decimal("0.021")

    # and the same for a row without a snapshot (the legacy statement)
    async with sf() as s:
        s.add(
            AuditEvent(
                user_id=stranger.id,
                user_role="user",
                status="success",
                conversation_id=conv,
                token_usage=_usage(model_id, i=7000, o=7000),
            )
        )
        await s.commit()
    total = await _usage_of(owner, conv, "tokens_and_cost", False)
    assert total.total_tokens == 3000


@pytest.mark.asyncio
async def test_the_usage_endpoint_gates_tokens_and_cost_each_on_its_own_box(sf):
    """Cost without Tokens sends the cost and no token counts, and
    Tokens without Cost the opposite - on the total and on each model's share."""
    user = await _make_user(sf, visibility="cost")
    model_id = await _make_model(sf)
    conv = await _make_conversation(sf, user.id)
    await _turn(sf, user, conv, _usage(model_id))

    out = await _usage_of(user, conv, "cost", False)
    assert out.input_tokens is None and out.output_tokens is None and out.total_tokens is None
    assert out.cost_usd == "0.02100000"
    assert all(m.input_tokens is None and m.output_tokens is None for m in out.models)
    assert out.models[0].cost_usd == "0.02100000"

    out = await _usage_of(user, conv, "tokens", False)
    assert out.total_tokens == 3000 and out.cost_usd is None
    assert all(m.cost_usd is None for m in out.models)
