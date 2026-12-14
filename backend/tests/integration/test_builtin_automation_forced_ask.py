# ruff: noqa: F811 - the shared fixtures are imported by name
"""The forced ask rule.

A call to ``create_my_automation`` / ``update_my_automation`` that carries a non-empty
``approve_tools`` lets tools run unattended, so the employee must see it every time: the
card is shown whatever the employee's "don't ask again" grant, an admin's
``dont_ask`` on the tool or a ``never`` workspace default say; the card never offers
"don't ask again"; and it names the tools being approved. The same tool WITHOUT
``approve_tools`` keeps following the normal rules (control cases below).
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import text

from backend.db.constants import ToolAskMode
from backend.db.models.configuration import ToolAskSetting, UserToolAskGrant
from backend.services import builtin_tools as builtin_svc
from backend.tests.fixtures.persona_access import attach_server, conversation_selecting
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,
    finish,
    runner,
    session_factory,
    until,
)
from backend.tests.integration.test_paused_turns import start, streamed
from backend.tests.integration.test_repeat_call_guard import _world as _guard_world
from backend.tests.integration.test_tool_ask_grants import _resume
from backend.tests.integration.test_tool_confirm import TOOLS, Dispatches

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

UPDATE = "update_my_automation"


class OneCall:
    """A model that makes one call, then answers whatever came back (a result, a decline or
    a refusal the model is told to retry)."""

    def __init__(self, name: str, args: dict) -> None:
        self.name, self.args = name, args

    def model(self):
        def fn(messages, info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            answered = any(
                isinstance(p, ToolReturnPart | RetryPromptPart)
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
            )
            if answered:
                return ModelResponse(parts=[TextPart(content="Done.")])
            return ModelResponse(parts=[ToolCallPart(tool_name=self.name, args=self.args)])

        return streamed(fn)


async def _world(maker):
    async with maker() as s:
        w, persona = await _guard_world(s, TOOLS)
        w.builtin = await builtin_svc.ensure_builtin_server(s)
        await attach_server(s, persona.id, w.builtin.id, None)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return w, persona, conv


def _approving(w) -> dict:
    return {
        "automation_id": str(uuid.uuid4()),
        "approve_tools": [{"server_id": str(w.server.id), "tool": "transfer"}],
    }


def _plain(w) -> dict:
    return {"automation_id": str(uuid.uuid4()), "enabled": False}


async def _grant(maker, w) -> None:
    async with maker() as s:
        s.add(UserToolAskGrant(user_id=w.user.id, mcp_server_id=w.builtin.id, mcp_tool=UPDATE))
        await s.commit()


async def _admin_dont_ask(maker, w) -> None:
    async with maker() as s:
        s.add(
            ToolAskSetting(
                mcp_server_id=w.builtin.id, mcp_tool=UPDATE, mode=ToolAskMode.DONT_ASK.value
            )
        )
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'never'"))
        await s.commit()


@pytest_asyncio.fixture(autouse=True)
async def _restore_default(session_factory):
    yield
    async with session_factory() as s:
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'write_tools'"))
        await s.commit()


async def _calls(runner, maker, w, conv, args, tool=UPDATE) -> tuple[Viewer, dict | None]:
    viewer, dispatches = Viewer(), Dispatches()
    planner = OneCall(tool, args)
    from backend.tests.integration.test_tool_ask_grants import _patched

    p1, p2 = _patched(planner, dispatches)
    with p1, p2:
        start(runner, maker, w.user, conv.id, viewer)
        await until(
            lambda: viewer.of_type("tool_confirm_prompt") != [] or viewer.of_type("response") != []
        )
        from backend.tests.fixtures.waits import idle

        await idle(runner)
    cards = viewer.of_type("tool_confirm_prompt")
    return viewer, (cards[-1] if cards else None)


@pytest.mark.asyncio
async def test_approve_tools_always_asks_even_with_a_dont_ask_again_grant(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    await _grant(session_factory, w)
    # Control: the grant spares the card for a call with no approvals.
    _viewer, card = await _calls(runner, session_factory, w, conv, _plain(w))
    assert card is None
    await finish(runner)

    conv2 = await _second(session_factory, w, _p)
    _viewer, card = await _calls(runner, session_factory, w, conv2, _approving(w))
    assert card is not None, "the grant must not spare the card of a call that approves tools"
    assert card["dont_ask_again_offered"] is False
    # The card names the tool being approved (server and label), not an id.
    rows = {r["name"]: r["value"] for r in card["arguments"]}
    assert "transfer" in rows["approve_tools"] and w.server.display_name in rows["approve_tools"]
    assert str(w.server.id) not in rows["approve_tools"]
    await finish(runner)


@pytest.mark.asyncio
async def test_approve_tools_always_asks_even_with_an_admin_dont_ask_and_a_never_default(
    session_factory, runner
):
    w, _p, conv = await _world(session_factory)
    await _admin_dont_ask(session_factory, w)
    _viewer, card = await _calls(runner, session_factory, w, conv, _plain(w))
    assert card is None  # control: without approvals the admin setting still decides
    await finish(runner)

    conv2 = await _second(session_factory, w, _p)
    _viewer, card = await _calls(runner, session_factory, w, conv2, _approving(w))
    assert card is not None and card["dont_ask_again_offered"] is False
    await finish(runner)


@pytest.mark.asyncio
async def test_a_dont_ask_again_reply_to_a_forced_card_records_no_grant(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    _viewer, card = await _calls(runner, session_factory, w, conv, _approving(w))
    assert card is not None and card["dont_ask_again_offered"] is False
    # A client that sends the choice anyway is not told off: no grant is recorded.
    frame = {
        "type": "tool_confirm_reply",
        "request_id": card["request_id"],
        "approved": True,
        "dont_ask_again": True,
    }
    await _resume(runner, w.user, frame, OneCall(UPDATE, _approving(w)), Dispatches())
    async with session_factory() as s:
        n = (await s.execute(text("SELECT count(*) FROM user_tool_ask_grants"))).scalar_one()
    assert n == 0


async def _second(maker, w, persona):
    async with maker() as s:
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return conv


@pytest.mark.asyncio
async def test_a_forced_call_where_nobody_can_be_asked_is_refused_not_run(session_factory):
    from backend.agents.tool_confirm import GateCall, confirm_gate
    from backend.constants import TOOL_CONFIRM_FORCED_UNASKABLE_MESSAGE
    from backend.db.constants import McpServerKind

    w, _p, _conv = await _world(session_factory)

    def call(args: dict) -> GateCall:
        return GateCall(
            mcp_server_id=w.builtin.id,
            user_id=w.user.id,
            server_name="Built-in tools",
            server_kind=McpServerKind.BUILTIN,
            mcp_tool=UPDATE,
            tool_name=UPDATE,
            tool_call_id="c1",
            position=0,
            skill_name=None,
            persona_name="P",
            arguments=args,
            raw_arguments=args,
            digest="d",
        )

    async def classify() -> bool:
        return True

    async def gate(args: dict):
        async with session_factory() as s:
            return await confirm_gate(
                call(args),
                db=s,
                audit_event_id=uuid.uuid4(),
                seq_ref=[0],
                latency_ms=lambda: 0,
                classify=classify,
            )

    # No turn record at all (nobody can be asked): a plain call goes on as before, a forced
    # one is refused with the sentence the model reads.
    assert await gate(_plain(w)) is None
    assert await gate(_approving(w)) == TOOL_CONFIRM_FORCED_UNASKABLE_MESSAGE


def _approving_two(w) -> dict:
    return {
        "name": "x",
        "schedule": {"cron": "0 9 * * 1"},
        "personal_skill_id": str(uuid.uuid4()),
        "prompt": "do it",
        "approve_tools": [
            {"server_id": str(w.server.id), "tool": "transfer"},
            {"server_id": str(w.server.id), "tool": "wipe"},
        ],
    }


@pytest.mark.asyncio
async def test_create_with_two_approved_tools_always_asks_despite_grant_and_admin_dont_ask(
    session_factory, runner
):
    w, _p, conv = await _world(session_factory)
    async with session_factory() as s:
        s.add(
            UserToolAskGrant(
                user_id=w.user.id, mcp_server_id=w.builtin.id, mcp_tool="create_my_automation"
            )
        )
        await s.commit()
    await _admin_dont_ask_tool(session_factory, w, "create_my_automation")
    _viewer, card = await _calls(
        runner, session_factory, w, conv, _approving_two(w), tool="create_my_automation"
    )
    assert card is not None and card["dont_ask_again_offered"] is False
    rows = {r["name"]: r["value"] for r in card["arguments"]}
    assert "transfer" in rows["approve_tools"] and "wipe" in rows["approve_tools"]
    await finish(runner)


async def _admin_dont_ask_tool(maker, w, tool) -> None:
    async with maker() as s:
        s.add(
            ToolAskSetting(
                mcp_server_id=w.builtin.id, mcp_tool=tool, mode=ToolAskMode.DONT_ASK.value
            )
        )
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'never'"))
        await s.commit()
