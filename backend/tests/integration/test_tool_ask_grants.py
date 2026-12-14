# ruff: noqa: F811 - the shared fixtures are imported by name
"""Approve and don't ask again.

An employee's answer to a tool card can record a grant (user, server, tool, any
arguments) that stops the card for that tool until revoked. These tests cover the
precedence in ``decide_ask``, the profile switch, the server's refusals, the card and
reply frames end to end (same turn, later turn, another conversation), "a grant never
widens access", automations being unaffected, the cascade, the me / admin APIs and the
audit records.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import delete, func, select, text

from backend.api.admin.deps import get_admin_user
from backend.auth.dual import get_current_user_dual
from backend.db.constants import (
    AdminActionType,
    ToolAskGrantSource,
    ToolAskMode,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, ToolAskSetting, UserToolAskGrant
from backend.db.models.groups import Group, GroupMember
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile, SecurityProfileTool
from backend.main import create_app
from backend.schemas.security_profiles import SecurityProfileCreate, SecurityProfileUpdate
from backend.services import security_profiles as profiles_service
from backend.services import tool_ask_grants as grants
from backend.services import tool_confirm
from backend.services.errors import NotFoundError
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    until,
)
from backend.tests.integration.test_paused_turns import start, streamed
from backend.tests.integration.test_repeat_call_guard import _world as _guard_world
from backend.tests.integration.test_tool_confirm import (
    TOOLS,
    TRANSFER,
    Dispatches,
    answer,
    trace_rows,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

OTHER = {"to": "checking", "amount": 5}


@pytest_asyncio.fixture(autouse=True)
async def _restore_default(session_factory):
    yield
    async with session_factory() as s:
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'write_tools'"))
        await s.commit()


class CallsInOrder:
    """A model that makes the planned calls in order, one per tool return so far (so the
    same tool may be called twice with different arguments), then answers."""

    def __init__(self, plan: list[tuple[str, dict]]) -> None:
        self.plan = plan

    def model(self):
        def fn(messages, info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            done = [
                p
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart) and p.outcome != "retried"
            ]
            if len(done) < len(self.plan):
                name, args = self.plan[len(done)]
                return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
            return ModelResponse(parts=[TextPart(content=f"Done: {len(done)}")])

        return streamed(fn)


async def _world(maker):
    async with maker() as s:
        w, persona = await _guard_world(s, TOOLS)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        return w, persona, conv


async def _grant(maker, user_id, server_id, tool="transfer") -> uuid.UUID:
    async with maker() as s:
        g = UserToolAskGrant(user_id=user_id, mcp_server_id=server_id, mcp_tool=tool)
        s.add(g)
        await s.commit()
        return g.id


async def _grant_rows(maker, user_id) -> list[tuple[str, str]]:
    async with maker() as s:
        rows = (
            await s.execute(
                select(UserToolAskGrant.mcp_server_id, UserToolAskGrant.mcp_tool).where(
                    UserToolAskGrant.user_id == user_id
                )
            )
        ).all()
        return [(str(r[0]), r[1]) for r in rows]


async def _profile_for(maker, user_id, *, allow: bool, deny_tool=None, server_id=None) -> uuid.UUID:
    async with maker() as s:
        profile = SecurityProfile(name=f"p-{uuid.uuid4().hex[:8]}", allow_dont_ask_again=allow)
        s.add(profile)
        await s.flush()
        if deny_tool is not None:
            s.add(
                SecurityProfileTool(
                    profile_id=profile.id,
                    mcp_server_id=server_id,
                    mcp_tool=deny_tool,
                    effect="deny",
                )
            )
        user = await s.get(User, user_id)
        user.security_profile_id = profile.id
        await s.commit()
        return profile.id


async def _set_admin_mode(maker, server_id, tool, mode) -> None:
    async with maker() as s:
        s.add(ToolAskSetting(mcp_server_id=server_id, mcp_tool=tool, mode=mode.value))
        await s.commit()


async def _decide(maker, user_id, server_id, tool="transfer", *, mutating=True):
    async with maker() as s:
        return await tool_confirm.decide_ask(s, server_id, tool, mutating=mutating, user_id=user_id)


def _dont_ask_reply(request_id: str) -> dict:
    return {
        "type": "tool_confirm_reply",
        "request_id": request_id,
        "approved": True,
        "dont_ask_again": True,
    }


# --- decide_ask: the order ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_decide_ask_order_admin_ask_then_admin_dont_ask_then_user_grant_then_default(
    session_factory,
):
    w, _p, _c = await _world(session_factory)
    uid, sid = w.user.id, w.server.id

    # 4. nothing: the workspace default (a write asks).
    assert (await _decide(session_factory, uid, sid)).source == "workspace"
    assert (await _decide(session_factory, uid, sid)).ask is True

    # 3. a grant: no card, source "user" (and only for THIS tool and THIS user).
    await _grant(session_factory, uid, sid)
    d = await _decide(session_factory, uid, sid)
    assert (d.ask, d.source) == (False, "user")
    assert (await _decide(session_factory, uid, sid, "note", mutating=None)).ask is True
    other = uuid.uuid4()
    assert (await _decide(session_factory, other, sid)).ask is True

    # 2. the admin's dont_ask: no card, source "tool" (it outranks the grant's label).
    await _set_admin_mode(session_factory, sid, "transfer", ToolAskMode.DONT_ASK)
    d = await _decide(session_factory, uid, sid)
    assert (d.ask, d.source) == (False, "tool")

    # 1. the admin's ask beats the grant.
    async with session_factory() as s:
        await s.execute(delete(ToolAskSetting))
        await s.commit()
    await _set_admin_mode(session_factory, sid, "transfer", ToolAskMode.ASK)
    d = await _decide(session_factory, uid, sid)
    assert (d.ask, d.source) == (True, "tool")


@pytest.mark.asyncio
async def test_no_user_means_no_user_layer(session_factory):
    w, _p, _c = await _world(session_factory)
    await _grant(session_factory, w.user.id, w.server.id)
    d = await _decide(session_factory, None, w.server.id)
    assert (d.ask, d.source) == (True, "workspace")


@pytest.mark.asyncio
async def test_profile_off_ignores_the_grants_and_keeps_them(session_factory):
    w, _p, _c = await _world(session_factory)
    uid, sid = w.user.id, w.server.id
    await _grant(session_factory, uid, sid)
    pid = await _profile_for(session_factory, uid, allow=False)
    d = await _decide(session_factory, uid, sid)
    assert (d.ask, d.source) == (True, "workspace")  # the card is back
    async with session_factory() as s:
        assert await grants.dont_ask_again_offered(s, uid, sid, "transfer") is False
    listed = await grants.list_grants(uid)
    assert len(listed) == 1 and listed[0].active is False  # kept, marked inert
    assert listed[0].inactive_reason == "profile"
    # Turned back on: it works again without the employee doing anything.
    async with session_factory() as s:
        await s.execute(
            text("UPDATE security_profiles SET allow_dont_ask_again = true WHERE id = :i"),
            {"i": pid},
        )
        await s.commit()
    assert (await _decide(session_factory, uid, sid)).source == "user"
    assert (await grants.list_grants(uid))[0].active is True


@pytest.mark.asyncio
async def test_a_grant_on_a_tool_the_admin_set_to_ask_lists_as_inactive(session_factory):
    w, _p, _c = await _world(session_factory)
    uid, sid = w.user.id, w.server.id
    await _grant(session_factory, uid, sid)
    assert (await grants.list_grants(uid))[0].active is True
    async with session_factory() as s:
        s.add(ToolAskSetting(mcp_server_id=sid, mcp_tool="transfer", mode=ToolAskMode.ASK.value))
        await s.commit()
    assert (await _decide(session_factory, uid, sid)).ask is True  # the card is back
    assert (await grants.list_grants(uid))[0].active is False  # employee list
    assert (await grants.list_grants(uid))[0].inactive_reason == "admin_ask"
    assert (await grants.list_user_grants(uid))[0].active is False  # admin list
    async with session_factory() as s:
        await s.execute(delete(ToolAskSetting).where(ToolAskSetting.mcp_server_id == sid))
        await s.commit()  # back to Default
    assert (await grants.list_grants(uid))[0].active is True
    assert (await grants.list_grants(uid))[0].inactive_reason is None
    # An admin Don't ask does not mute a grant: no card either way.
    await _set_admin_mode(session_factory, sid, "transfer", ToolAskMode.DONT_ASK)
    for listed in (await grants.list_grants(uid), await grants.list_user_grants(uid)):
        assert listed[0].active is True and listed[0].inactive_reason is None


@pytest.mark.asyncio
async def test_the_group_profile_applies_when_the_user_has_none_and_the_highest_wins(
    session_factory,
):
    w, _p, _c = await _world(session_factory)
    uid, sid = w.user.id, w.server.id
    await _grant(session_factory, uid, sid)
    async with session_factory() as s:
        deny = SecurityProfile(name=f"deny-{uuid.uuid4().hex[:6]}", allow_dont_ask_again=False)
        allow = SecurityProfile(name=f"allow-{uuid.uuid4().hex[:6]}", allow_dont_ask_again=True)
        s.add_all([deny, allow])
        await s.flush()
        high = Group(name=f"high-{uuid.uuid4().hex[:6]}", security_profile_id=deny.id)
        low = Group(name=f"low-{uuid.uuid4().hex[:6]}", security_profile_id=allow.id)
        high.profile_precedence, low.profile_precedence = 1, 2
        s.add_all([high, low])
        await s.flush()
        s.add_all(
            [GroupMember(group_id=high.id, user_id=uid), GroupMember(group_id=low.id, user_id=uid)]
        )
        await s.commit()
        high_id, allow_id = high.id, allow.id
    # The highest-precedence group's profile (it forbids) decides.
    assert (await _decide(session_factory, uid, sid)).ask is True
    # The user's own profile outranks any group's.
    async with session_factory() as s:
        (await s.get(User, uid)).security_profile_id = allow_id
        await s.commit()
    assert (await _decide(session_factory, uid, sid)).source == "user"
    assert high_id  # the groups stay as they were


# --- the card and the reply, end to end -------------------------------------------------


@pytest.mark.asyncio
async def test_the_card_carries_the_offer_and_the_destructive_flag(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    viewer, planner, dispatches = Viewer(), CallsInOrder([("transfer", TRANSFER)]), Dispatches()
    card = await _asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert card["dont_ask_again_offered"] is True and card["destructive"] is False
    await finish(runner)

    # A destructive tool says so (plain Approve leads on it).
    conv2 = await _second_conversation(session_factory, w.user.id, _p.id)
    viewer2 = Viewer()
    card2 = await _asked(
        runner, session_factory, w.user, conv2, viewer2, CallsInOrder([("wipe", {})]), Dispatches()
    )
    assert card2["destructive"] is True and card2["dont_ask_again_offered"] is True
    await finish(runner)


async def _asked(runner, maker, user, conv, viewer, planner, dispatches) -> dict:
    p1, p2 = _patched(planner, dispatches)
    with p1, p2:
        start(runner, maker, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_confirm_prompt") != [])
        from backend.tests.fixtures.waits import idle

        await idle(runner)
    return viewer.of_type("tool_confirm_prompt")[-1]


def _patched(planner, dispatches):
    async def _resolve(model_id, _db):
        return planner.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatches.call_tool),
    )


async def _resume(runner, user, frame, planner, dispatches, *, want="response") -> Viewer:
    resumed = Viewer()
    p1, p2 = _patched(planner, dispatches)
    with p1, p2:
        assert await answer(runner, user, frame, resumed)
        await until(lambda: resumed.of_type(want) != [])
        await finish(runner)
    return resumed


@pytest.mark.asyncio
async def test_dont_ask_again_records_the_grant_and_spares_the_next_card_in_the_same_turn(
    session_factory, runner
):
    w, _p, conv = await _world(session_factory)
    planner = CallsInOrder([("transfer", TRANSFER), ("transfer", OTHER)])
    dispatches, viewer = Dispatches(), Viewer()
    card = await _asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert dispatches.calls == []

    resumed = await _resume(
        runner, w.user, _dont_ask_reply(card["request_id"]), planner, dispatches
    )
    # Both calls ran, once each, and the second (other arguments) showed no card.
    assert dispatches.calls == [("transfer", TRANSFER), ("transfer", OTHER)]
    assert resumed.of_type("tool_confirm_prompt") == []
    assert await _grant_rows(session_factory, w.user.id) == [(str(w.server.id), "transfer")]

    rows = await trace_rows(session_factory, conv.id)
    [confirm] = [p for t, p in rows if t == "tool_confirm"]
    assert confirm["outcome"] == "approved_dont_ask_again"
    [granted] = [p for t, p in rows if t == TraceEventType.TOOL_ASK_GRANTED.value]
    assert granted == {
        "user_id": str(w.user.id),
        "mcp_server_id": str(w.server.id),
        "server": w.server.display_name,
        "tool": "transfer",
        "source": "card",
    }

    # A later turn of the same conversation, and another conversation: no card.
    for conversation in (conv, await _second_conversation(session_factory, w.user.id, _p.id)):
        later = Viewer()
        p1, p2 = _patched(CallsInOrder([("transfer", OTHER)]), dispatches)
        with p1, p2:
            start(runner, session_factory, w.user, conversation.id, later)
            await until(lambda later=later: later.of_type("response") != [])
            await finish(runner)
        assert later.of_type("tool_confirm_prompt") == []
    assert dispatches.calls.count(("transfer", OTHER)) == 3


async def _second_conversation(maker, user_id, persona_id):
    async with maker() as s:
        conv = await conversation_selecting(s, user_id, persona_id)
        await s.commit()
        return conv


@pytest.mark.asyncio
async def test_a_plain_approve_records_no_grant(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    planner, dispatches = CallsInOrder([("transfer", TRANSFER)]), Dispatches()
    card = await _asked(runner, session_factory, w.user, conv, Viewer(), planner, dispatches)
    frame = {"type": "tool_confirm_reply", "request_id": card["request_id"], "approved": True}
    await _resume(runner, w.user, frame, planner, dispatches)
    assert dispatches.calls == [("transfer", TRANSFER)]
    assert await _grant_rows(session_factory, w.user.id) == []
    [confirm] = [p for t, p in await trace_rows(session_factory, conv.id) if t == "tool_confirm"]
    assert confirm["outcome"] == "approved"


@pytest.mark.asyncio
async def test_dont_ask_again_with_a_decline_is_a_decline_and_records_nothing(
    session_factory, runner
):
    w, _p, conv = await _world(session_factory)
    planner, dispatches = CallsInOrder([("transfer", TRANSFER)]), Dispatches()
    card = await _asked(runner, session_factory, w.user, conv, Viewer(), planner, dispatches)
    frame = {
        "type": "tool_confirm_reply",
        "request_id": card["request_id"],
        "approved": False,
        "dont_ask_again": True,
    }
    await _resume(runner, w.user, frame, planner, dispatches)
    assert dispatches.calls == [] and await _grant_rows(session_factory, w.user.id) == []


@pytest.mark.asyncio
async def test_a_profile_that_forbids_it_makes_the_answer_a_plain_approve(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    await _profile_for(session_factory, w.user.id, allow=False)
    planner, dispatches, viewer = CallsInOrder([("transfer", TRANSFER)]), Dispatches(), Viewer()
    card = await _asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert card["dont_ask_again_offered"] is False
    # A client that sends the choice anyway is not told off: the call runs, no grant.
    await _resume(runner, w.user, _dont_ask_reply(card["request_id"]), planner, dispatches)
    assert dispatches.calls == [("transfer", TRANSFER)]
    assert await _grant_rows(session_factory, w.user.id) == []
    [confirm] = [p for t, p in await trace_rows(session_factory, conv.id) if t == "tool_confirm"]
    assert confirm["outcome"] == "approved"


@pytest.mark.asyncio
async def test_an_admin_ask_wins_over_a_grant_and_the_choice_is_not_offered(
    session_factory, runner
):
    w, _p, conv = await _world(session_factory)
    await _grant(session_factory, w.user.id, w.server.id)
    await _set_admin_mode(session_factory, w.server.id, "transfer", ToolAskMode.ASK)
    planner, dispatches = CallsInOrder([("transfer", TRANSFER)]), Dispatches()
    card = await _asked(runner, session_factory, w.user, conv, Viewer(), planner, dispatches)
    assert card["dont_ask_again_offered"] is False  # the grant did not skip the card
    await _resume(runner, w.user, _dont_ask_reply(card["request_id"]), planner, dispatches)
    assert dispatches.calls == [("transfer", TRANSFER)]
    [confirm] = [p for t, p in await trace_rows(session_factory, conv.id) if t == "tool_confirm"]
    assert confirm["outcome"] == "approved"  # refused, treated as a plain Approve


@pytest.mark.asyncio
async def test_a_grant_never_widens_access_a_denied_tool_is_still_refused(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    await _grant(session_factory, w.user.id, w.server.id)
    await _profile_for(
        session_factory, w.user.id, allow=True, deny_tool="transfer", server_id=w.server.id
    )
    planner, dispatches, viewer = CallsInOrder([("transfer", TRANSFER)]), Dispatches(), Viewer()
    p1, p2 = _patched(planner, dispatches)
    with p1, p2:
        start(runner, session_factory, w.user, conv.id, viewer)
        await finish(runner)
    assert dispatches.calls == []  # the profile's deny still applies
    assert viewer.of_type("tool_confirm_prompt") == []  # and no card was needed to stop it
    assert await _grant_rows(session_factory, w.user.id) == [(str(w.server.id), "transfer")]


# --- automations are not covered ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_chat_grant_does_not_let_an_automation_step_run_a_tool_that_asks(session_factory):
    from backend.services import automation_tool_approvals as approvals
    from backend.tests.integration.test_automation_tool_confirm import (
        _call_skill_tool,
    )
    from backend.tests.integration.test_automation_tool_confirm import (
        _world as automation_world,
    )
    from backend.tests.integration.test_own_automation_persona import _run

    ids = await automation_world(session_factory)
    await _grant(session_factory, ids["owner"], ids["server"], "t_skill")
    mcp_calls: list[str] = []
    await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert mcp_calls == []  # still refused: only the owner's per-step approval opens it

    asks = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [t.mcp_tool for t in asks.tools] == ["t_skill"]  # and the builder still lists it


# --- cascade -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_the_user_or_the_server_deletes_the_grants(session_factory):
    w, _p, _c = await _world(session_factory)
    async with session_factory() as s:
        extra = McpServer(
            display_name=f"Extra {uuid.uuid4().hex[:6]}",
            base_url="https://x.example.com",
            kind="native_mcp",
        )
        s.add(extra)
        await s.commit()
        extra_id = extra.id
    await _grant(session_factory, w.user.id, w.server.id)
    await _grant(session_factory, w.user.id, extra_id, "other")

    async def count(**where) -> int:
        async with session_factory() as s:
            stmt = select(func.count()).select_from(UserToolAskGrant)
            for k, v in where.items():
                stmt = stmt.where(getattr(UserToolAskGrant, k) == v)
            return (await s.execute(stmt)).scalar_one()

    async with session_factory() as s:
        await s.execute(text("DELETE FROM mcp_servers WHERE id = :i"), {"i": extra_id})
        await s.commit()
    assert await count(mcp_server_id=extra_id) == 0 and await count(user_id=w.user.id) == 1
    async with session_factory() as s:
        await s.execute(text("DELETE FROM users WHERE id = :i"), {"i": w.user.id})
        await s.commit()
    assert await count(user_id=w.user.id) == 0


@pytest.mark.asyncio
async def test_a_grant_is_unique_per_user_server_and_tool(session_factory):
    w, _p, _c = await _world(session_factory)
    await _grant(session_factory, w.user.id, w.server.id)
    with pytest.raises(Exception, match="uq_user_tool_ask_grants_user_tool"):
        await _grant(session_factory, w.user.id, w.server.id)


# --- the APIs and the audit records -----------------------------------------------------


def _client(actor_user, *, admin: bool = False) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(actor_user, is_admin=admin)

    app.dependency_overrides[get_current_user_dual] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_me_lists_revokes_one_and_revokes_all_and_never_touches_another_users(
    session_factory,
):
    w, _p, _c = await _world(session_factory)
    async with session_factory() as s:
        other = User(
            email=f"o-{uuid.uuid4()}@t.local",
            display_name="O",
            sso_subject=f"o-{uuid.uuid4()}",
            role="user",
        )
        s.add(other)
        await s.commit()
        other_id = other.id
    mine = await _grant(session_factory, w.user.id, w.server.id)
    mine2 = await _grant(session_factory, w.user.id, w.server.id, "note")
    theirs = await _grant(session_factory, other_id, w.server.id)

    with (
        patch("backend.services.tool_ask_grants.write_trace_event") as trace,
    ):
        async with _client(w.user) as c:
            listed = (await c.get("/api/me/tool-ask-grants")).json()
            assert [(g["mcp_tool"], g["server_name"], g["active"]) for g in listed] == [
                ("note", w.server.display_name, True),
                ("transfer", w.server.display_name, True),
            ]
            # Another user's grant: 404, and it is still there.
            assert (await c.delete(f"/api/me/tool-ask-grants/{theirs}")).status_code == 404
            assert (await c.delete(f"/api/me/tool-ask-grants/{uuid.uuid4()}")).status_code == 404
            assert (await c.delete(f"/api/me/tool-ask-grants/{mine}")).status_code == 204
            assert (await c.delete(f"/api/me/tool-ask-grants/{mine}")).status_code == 404
            assert [g["id"] for g in (await c.get("/api/me/tool-ask-grants")).json()] == [
                str(mine2)
            ]
            assert (await c.delete("/api/me/tool-ask-grants")).status_code == 204
            assert (await c.get("/api/me/tool-ask-grants")).json() == []
    assert await _grant_rows(session_factory, other_id) == [(str(w.server.id), "transfer")]
    # One trace row per revoke, source "settings".
    payloads = [call.args[4] for call in trace.call_args_list]
    assert [p["tool"] for p in payloads] == ["transfer", "note"]
    assert {p["source"] for p in payloads} == {ToolAskGrantSource.SETTINGS.value}
    assert all(call.args[2] == TraceEventType.TOOL_ASK_REVOKED for call in trace.call_args_list)


@pytest.mark.asyncio
async def test_admin_lists_and_revokes_a_users_grants_and_audits_it(session_factory):
    w, _p, _c = await _world(session_factory)
    async with session_factory() as s:
        admin = User(
            email=f"a-{uuid.uuid4()}@t.local",
            display_name="A",
            sso_subject=f"a-{uuid.uuid4()}",
            role="admin",
        )
        other = User(
            email=f"o-{uuid.uuid4()}@t.local",
            display_name="O",
            sso_subject=f"o-{uuid.uuid4()}",
            role="user",
        )
        s.add_all([admin, other])
        await s.commit()
        other_id = other.id
    gid = await _grant(session_factory, w.user.id, w.server.id)
    foreign = await _grant(session_factory, other_id, w.server.id)

    with (
        patch("backend.services.tool_ask_grants.write_trace_event") as trace,
        patch("backend.services.tool_ask_grants.write_admin_action") as action,
    ):
        async with _client(admin, admin=True) as c:
            url = f"/api/admin/users/{w.user.id}/tool-ask-grants"
            assert [g["id"] for g in (await c.get(url)).json()] == [str(gid)]
            # A grant that is another user's is not this user's: 404.
            assert (await c.delete(f"{url}/{foreign}")).status_code == 404
            assert (
                await c.get(f"/api/admin/users/{uuid.uuid4()}/tool-ask-grants")
            ).status_code == 404
            assert (await c.delete(f"{url}/{gid}")).status_code == 204
            assert (await c.get(url)).json() == []
    [call] = trace.call_args_list
    assert call.args[2] == TraceEventType.TOOL_ASK_REVOKED
    assert call.args[4]["source"] == "admin" and call.args[4]["user_id"] == str(w.user.id)
    [act] = [c.kwargs for c in action.call_args_list]
    assert act["action_type"] == AdminActionType.TOOL_ASK_GRANT_REVOKED
    assert act["admin_user_id"] == admin.id
    assert act["confirmed_payload"]["tool"] == "transfer"
    assert await _grant_rows(session_factory, other_id) == [(str(w.server.id), "transfer")]


@pytest.mark.asyncio
async def test_a_non_admin_cannot_use_the_admin_routes(session_factory):
    w, _p, _c = await _world(session_factory)
    app = create_app()

    async def _as_user():
        return make_actor(w.user, is_admin=None)

    app.dependency_overrides[get_current_user_dual] = _as_user
    from backend.auth.jwt import get_current_user

    app.dependency_overrides[get_current_user] = _as_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/api/admin/users/{w.user.id}/tool-ask-grants")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_the_revoke_of_a_user_that_does_not_exist_is_a_404(session_factory):
    with pytest.raises(NotFoundError):
        await grants.list_user_grants(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_granted_call_writes_one_trace_row_and_a_requeued_resume_none_more(
    session_factory,
):
    """The service is idempotent: a requeued resumed attempt finds the grant and
    writes no second trace row."""
    w, _p, _c = await _world(session_factory)
    event_id = uuid.uuid4()
    with patch("backend.services.tool_ask_grants.write_trace_event") as trace:
        first = await grants.grant_from_card(
            w.user.id, w.server.id, "transfer", audit_event_id=event_id, sequence=3
        )
        second = await grants.grant_from_card(
            w.user.id, w.server.id, "transfer", audit_event_id=event_id, sequence=4
        )
    assert (first, second) == (True, False)
    [call] = trace.call_args_list
    assert call.args[:3] == (event_id, 3, TraceEventType.TOOL_ASK_GRANTED)
    assert len(await _grant_rows(session_factory, w.user.id)) == 1


@pytest.mark.asyncio
async def test_grant_from_card_refuses_quietly_when_the_profile_or_an_admin_ask_says_no(
    session_factory,
):
    w, _p, _c = await _world(session_factory)
    await _set_admin_mode(session_factory, w.server.id, "transfer", ToolAskMode.ASK)
    assert not await grants.grant_from_card(
        w.user.id, w.server.id, "transfer", audit_event_id=uuid.uuid4(), sequence=0
    )
    async with session_factory() as s:
        await s.execute(delete(ToolAskSetting))
        await s.commit()
    await _profile_for(session_factory, w.user.id, allow=False)
    assert not await grants.grant_from_card(
        w.user.id, w.server.id, "transfer", audit_event_id=uuid.uuid4(), sequence=0
    )
    assert await _grant_rows(session_factory, w.user.id) == []


# --- the security profile field ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_profile_api_reads_creates_and_updates_allow_dont_ask_again(session_factory):
    async with session_factory() as s:
        admin = User(
            email=f"a-{uuid.uuid4()}@t.local",
            display_name="A",
            sso_subject=f"a-{uuid.uuid4()}",
            role="admin",
        )
        s.add(admin)
        await s.commit()
        actor = make_actor(admin)
    created = await profiles_service.create_security_profile(
        actor, SecurityProfileCreate(name=f"P {uuid.uuid4().hex[:6]}")
    )
    assert (
        created.allow_dont_ask_again is True
    )  # the default: nothing changes for existing profiles
    off = await profiles_service.update_security_profile(
        actor, created.id, SecurityProfileUpdate(allow_dont_ask_again=False)
    )
    assert off.allow_dont_ask_again is False
    untouched = await profiles_service.update_security_profile(
        actor, created.id, SecurityProfileUpdate(description="x")
    )
    assert untouched.allow_dont_ask_again is False  # an update that omits it leaves it
    explicit = await profiles_service.create_security_profile(
        actor, SecurityProfileCreate(name=f"Q {uuid.uuid4().hex[:6]}", allow_dont_ask_again=False)
    )
    assert explicit.allow_dont_ask_again is False
    from backend.services.errors import ValidationError

    with pytest.raises(ValidationError):
        await profiles_service.update_security_profile(
            actor, created.id, SecurityProfileUpdate.model_validate({"allow_dont_ask_again": None})
        )


@pytest.mark.asyncio
async def test_the_admin_assistants_profile_tools_carry_the_field():
    from backend.admin_agent.tools.registry import get_admin_tool

    for name in ("create_security_profile", "update_security_profile"):
        tool = get_admin_tool(name)
        assert "allow_dont_ask_again" in tool.input_model.model_fields
        assert "allow_dont_ask_again" in tool.description


# --- A revoke is not a tool call; the audit says why no card; the stored offer --


@pytest.mark.asyncio
async def test_a_revoke_writes_no_tool_call_audit_row_and_the_trace_row_shows_who_revoked(
    session_factory,
):
    """Against the REAL audit tables: a revoke adds no ``audit_tool_calls`` row (so the
    employee tool-call audit and its stats are untouched); its ``tool_ask_revoked`` trace
    row is parented on the grant's id, and an admin revoke shows the admin as the actor."""
    from backend.db.models.governance import AdminAction, AgentTraceEvent, AuditEvent
    from backend.telemetry.writer import drain_pending_writes

    w, _p, _c = await _world(session_factory)
    async with session_factory() as s:
        admin = User(
            email=f"a-{uuid.uuid4()}@t.local",
            display_name="A",
            sso_subject=f"a-{uuid.uuid4()}",
            role="admin",
        )
        s.add(admin)
        await s.commit()
    by_admin = await _grant(session_factory, w.user.id, w.server.id)
    by_user = await _grant(session_factory, w.user.id, w.server.id, "note")

    await grants.admin_revoke_grant(make_actor(admin), w.user.id, by_admin)
    await grants.revoke_grant(w.user.id, by_user)
    await drain_pending_writes()

    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(AuditEvent))).scalar_one() == 0
        rows = (
            (
                await s.execute(
                    select(AgentTraceEvent).where(
                        AgentTraceEvent.event_type == TraceEventType.TOOL_ASK_REVOKED.value
                    )
                )
            )
            .scalars()
            .all()
        )
        actions = (await s.execute(select(AdminAction))).scalars().all()
    by_parent = {r.audit_event_id: r for r in rows}
    assert set(by_parent) == {by_admin, by_user}
    assert by_parent[by_admin].actor == "admin"
    assert by_parent[by_admin].payload["actor_user_id"] == str(admin.id)
    assert by_parent[by_admin].payload["user_id"] == str(w.user.id)
    assert by_parent[by_admin].payload["source"] == "admin"
    assert by_parent[by_user].actor == "user"
    assert by_parent[by_user].payload["source"] == "settings"
    assert [a.action_type for a in actions] == ["tool_ask_grant_revoked"]


@pytest.mark.asyncio
async def test_the_tool_called_row_says_why_no_card_appeared(session_factory, runner):
    w, _p, conv = await _world(session_factory)
    await _grant(session_factory, w.user.id, w.server.id)
    dispatches = Dispatches()

    async def run_turn(conversation, plan):
        viewer = Viewer()
        p1, p2 = _patched(CallsInOrder(plan), dispatches)
        with p1, p2:
            start(runner, session_factory, w.user, conversation.id, viewer)
            await until(lambda: viewer.of_type("response") != [])
            await finish(runner)

    def skipped(rows, tool):
        return [p.get("ask_skipped") for t, p in rows if t == "tool_called" and p["tool"] == tool]

    # The employee's grant: "user".
    await run_turn(conv, [("transfer", TRANSFER)])
    assert skipped(await trace_rows(session_factory, conv.id), "transfer") == ["user"]
    # An admin dont_ask on another tool: "tool"; a read-only tool under the default: "workspace".
    await _set_admin_mode(session_factory, w.server.id, "note", ToolAskMode.DONT_ASK)
    conv2 = await _second_conversation(session_factory, w.user.id, _p.id)
    await run_turn(conv2, [("note", {"text": "hi"}), ("get_balance", {})])
    rows = await trace_rows(session_factory, conv2.id)
    assert skipped(rows, "note") == ["tool"]
    assert skipped(rows, "get_balance") == ["workspace"]


@pytest.mark.asyncio
async def test_a_reply_is_honoured_only_when_the_card_offered_the_choice(session_factory, runner):
    """The card is raised while the profile forbids the choice (offered: false); the
    profile is then turned back on and a stale client replies with the choice anyway: a
    plain Approve, no grant."""
    w, _p, conv = await _world(session_factory)
    pid = await _profile_for(session_factory, w.user.id, allow=False)
    planner, dispatches = CallsInOrder([("transfer", TRANSFER)]), Dispatches()
    card = await _asked(runner, session_factory, w.user, conv, Viewer(), planner, dispatches)
    assert card["dont_ask_again_offered"] is False
    async with session_factory() as s:
        await s.execute(
            text("UPDATE security_profiles SET allow_dont_ask_again = true WHERE id = :i"),
            {"i": pid},
        )
        await s.commit()
    await _resume(runner, w.user, _dont_ask_reply(card["request_id"]), planner, dispatches)
    assert dispatches.calls == [("transfer", TRANSFER)]
    assert await _grant_rows(session_factory, w.user.id) == []
    [confirm] = [p for t, p in await trace_rows(session_factory, conv.id) if t == "tool_confirm"]
    assert confirm["outcome"] == "approved"


@pytest.mark.asyncio
async def test_the_gate_resets_ask_skipped_on_every_call(session_factory):
    """Two gate calls in one context: the first ends with a "no card" decision (source
    set); the second returns early (a turn that cannot pause). Its value must be None,
    not the first call's leftover - ``confirm_gate`` resets it on entry."""
    from backend.agents.resume import TurnGathered, turn_gathered
    from backend.agents.tool_confirm import GateCall, ask_skipped_ctx, confirm_gate

    w, _p, _c = await _world(session_factory)

    def call(tool: str) -> GateCall:
        return GateCall(
            mcp_server_id=w.server.id,
            user_id=w.user.id,
            server_name="s",
            server_kind="native_mcp",
            mcp_tool=tool,
            tool_name=tool,
            tool_call_id="c",
            position=0,
            skill_name=None,
            persona_name="p",
            arguments={},
            raw_arguments={},
            digest="d",
        )

    async def classify() -> bool | None:
        return False  # read-only: the workspace default does not ask

    async def run(record: TurnGathered, tool: str) -> str | None:
        token = turn_gathered.set(record)
        try:
            async with session_factory() as s:
                assert (
                    await confirm_gate(
                        call(tool),
                        db=s,
                        audit_event_id=uuid.uuid4(),
                        seq_ref=[0],
                        latency_ms=lambda: 0,
                        classify=classify,
                    )
                    is None
                )
        finally:
            turn_gathered.reset(token)
        return ask_skipped_ctx.get()

    async def noop() -> None:
        return None

    assert await run(TurnGathered(can_pause=True, checkpoint_cb=noop), "get_balance") == "workspace"
    assert await run(TurnGathered(can_pause=False), "get_balance") is None
