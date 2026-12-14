# ruff: noqa: F811 - the shared fixtures are imported by name
"""The ``suggest_save_as`` built-in tool (decisions 2026-11-23).

Covered: registry and classification (read-only, bookkeeping); the argument rules; last call
wins; the refusal when the persona cannot call the matching create tool (no dead end), also
when a security profile denies it; not offered in an automation step or a nested consult run;
the tool's own records hold the kind and the request's length, never its text; the answer
stores the chip encrypted, the closing frame carries it, a reload returns it on the latest
message only; the owner-only PATCH clears it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select, text, update

from backend.agents.automation_ctx import ceiling_context, consult_nested_ctx
from backend.builtin_tools.registry import REGISTRY, builtin_manifest
from backend.constants import BUILTIN_SAVE_AS_REQUEST_MAX_CHARS
from backend.db.constants import BuiltinTool, MaxAutonomy
from backend.db.models.conversations import ConversationPersona, Message
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.personas import PersonaServer
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    output_collector,
    turn_session_owner,
)
from backend.mcp_client.mutating import infer_mutating
from backend.services import conversations as conv_svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import (
    append_to_assistant_message,
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.telemetry import writer
from backend.tests.integration.test_builtin_skill_tools import (  # noqa: F401 - fixtures
    _retry_text,
    _run,
    _turn,
    _world,
    db,
)
from backend.tests.integration.test_environment_sessions_persona import _call, _script
from backend.tests.integration.test_message_secrets import _client

pytestmark = pytest.mark.asyncio

TOOL = "suggest_save_as"
_MARKER = "SECRET-SAVE-AS-77d2"


def _names(seen) -> set[str]:
    return {t.name for t in seen[0][1].function_tools}


async def _attach_only(db, w, persona, *tools: str) -> None:
    """The persona attaches the built-in server with exactly *tools*."""
    await db.execute(
        update(PersonaServer)
        .where(PersonaServer.persona_id == persona.id, PersonaServer.mcp_server_id == w.builtin.id)
        .values(tool_names=list(tools))
    )
    await db.flush()


async def _suggest(db, w, kind="skill", request="Save this as a skill"):
    collector = OutputCollector()
    with output_collector(collector):
        result = await _run(db, w, TOOL, {"kind": kind, "request": request})
    return result, collector


# --- registry ----------


async def test_registered_read_only_and_bookkeeping(db):
    assert BuiltinTool.SUGGEST_SAVE_AS in REGISTRY
    entry = {t["name"]: t for t in builtin_manifest()["tools"]}[TOOL]
    assert entry["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert "at most once" in entry["description"]
    w = await _world(db)
    assert await infer_mutating(db, w.builtin.id, TOOL) is False


# --- arguments ----------


async def test_the_request_is_one_trimmed_line_and_the_kind_is_checked(db):
    w = await _world(db)
    result, collector = await _suggest(db, w, "automation", "  Run this\n every   Monday \t")
    assert result["status"] == "suggested" and result["kind"] == "automation"
    assert collector.save_as_suggestion == {
        "kind": "automation",
        "request": "Run this every Monday",
    }
    with output_collector(OutputCollector()) as _:
        for args, needle in (
            ({"kind": "skill", "request": "  "}, "request must not be empty"),
            ({"kind": "skill", "request": 5}, "request must be a string"),
            (
                {"kind": "skill", "request": "x" * (BUILTIN_SAVE_AS_REQUEST_MAX_CHARS + 1)},
                "too long",
            ),
            ({"kind": "persona", "request": "hi"}, "kind must be"),
            ({"request": "hi"}, "kind must be"),
        ):
            assert needle in await _retry_text(db, w, TOOL, args)


async def test_outside_a_turn_there_is_nowhere_to_deliver_it(db):
    w = await _world(db)
    with pytest.raises(ModelRetry):
        await _run(db, w, TOOL, {"kind": "skill", "request": "hi"})


# --- no dead end ----------


async def test_a_kind_whose_create_tool_is_not_attached_is_refused(db):
    w = await _world(db)
    await _attach_only(db, w, w.p, "create_my_skill", TOOL)  # no create_my_automation
    result, collector = await _suggest(db, w, "skill")
    assert result["status"] == "suggested"
    assert collector.save_as_suggestion["kind"] == "skill"

    collector = OutputCollector()
    with output_collector(collector):
        msg = await _retry_text(db, w, TOOL, {"kind": "automation", "request": "Run weekly"})
    assert "create_my_automation" in msg and "Do not offer it" in msg
    assert collector.save_as_suggestion is None  # a refusal sets nothing

    await _attach_only(db, w, w.p, "create_my_automation", TOOL)  # no create_my_skill
    with output_collector(OutputCollector()):
        assert "create_my_skill" in await _retry_text(
            db, w, TOOL, {"kind": "skill", "request": "Save it"}
        )


async def test_a_denying_security_profile_is_a_dead_end_too(db):
    from backend.db.models.security_profiles import SecurityProfile, SecurityProfileTool

    w = await _world(db)
    profile = SecurityProfile(name=f"p-{uuid.uuid4().hex[:6]}")
    db.add(profile)
    await db.flush()
    db.add(
        SecurityProfileTool(
            profile_id=profile.id,
            mcp_server_id=w.builtin.id,
            mcp_tool="create_my_skill",
            effect="deny",
        )
    )
    w.owner.security_profile_id = profile.id
    await db.flush()
    with output_collector(OutputCollector()):
        assert "create_my_skill" in await _retry_text(
            db, w, TOOL, {"kind": "skill", "request": "Save it"}
        )


# --- in a turn ----------


async def test_the_last_call_wins_and_it_is_not_the_turns_last_call(db):
    w = await _world(db)
    model, seen = _script(
        _call("peek"),
        _call(TOOL, kind="skill", request="first idea"),
        _call(TOOL, kind="automation", request="second\nidea"),
        ModelResponse(parts=[TextPart("answer")]),
    )

    async def _mcp(*args: Any, **kwargs: Any) -> Any:
        return {"content": [{"type": "text", "text": "peeked"}]}

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp):
        result, _audit, collector = await _turn(db, w, model)
    assert TOOL in _names(seen)
    assert collector.save_as_suggestion == {"kind": "automation", "request": "second idea"}
    assert [c.mcp_tool for c in result.calls] == ["peek", TOOL, TOOL]
    assert result.mcp_tool == "peek"


# --- records hold the kind and the length, never the text ----------


async def test_no_record_holds_the_request_text(db):
    w = await _world(db)
    request = f"{_MARKER} save this please"
    model, _ = _script(
        _call(TOOL, kind="skill", request=request),
        ModelResponse(parts=[TextPart("Here is your answer.")]),
    )
    frames: list[Any] = []

    async def stream_cb(event_type, sequence, actor, payload, ts=None):
        frames.append(payload)

    token = writer._trace_stream_cb.set(stream_cb)
    try:
        result, audit_id, collector = await _turn(db, w, model)
        await asyncio.sleep(0)
    finally:
        writer._trace_stream_cb.reset(token)
    assert collector.save_as_suggestion == {"kind": "skill", "request": request}
    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(steps) == 1
    for record in (
        str(frames),
        str([e.payload for e in events]),
        str([(s.arguments, s.response_summary) for s in steps]),
        str([c.arguments for c in result.calls]),
    ):
        assert _MARKER not in record
    assert steps[0].arguments == {"kind": "skill", "request_chars": len(request)}
    assert "suggested" in str(steps[0].response_summary)


# --- exclusions ----------


async def test_an_automation_step_is_not_offered_the_tool(db):
    w = await _world(db)
    for ceiling in (MaxAutonomy.READ_ONLY, MaxAutonomy.UNRESTRICTED):
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        _result, _audit, collector = await _turn(db, w, model, ceiling=ceiling)
        assert TOOL not in _names(seen), ceiling
        assert collector.save_as_suggestion is None
    model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
    await _turn(db, w, model)
    assert TOOL in _names(seen)  # control: chat is offered it


async def test_the_handler_itself_refuses_under_a_ceiling_and_in_a_nested_consult(db):
    w = await _world(db)
    with output_collector(OutputCollector()):
        async with ceiling_context(MaxAutonomy.READ_ONLY):
            assert "nobody to click" in await _retry_text(
                db, w, TOOL, {"kind": "skill", "request": "hi"}
            )
    token = consult_nested_ctx.set(True)
    try:
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        _result, _audit, collector = await _turn(db, w, model)
        assert TOOL not in _names(seen)
        assert collector.save_as_suggestion is None
        c = OutputCollector()
        with output_collector(c):
            assert "nobody to click" in await _retry_text(
                db, w, TOOL, {"kind": "skill", "request": "hi"}
            )
        assert c.save_as_suggestion is None
    finally:
        consult_nested_ctx.reset(token)


# --- stored encrypted, returned on the latest message only ----------


async def test_the_answer_stores_it_encrypted_and_a_reload_returns_it_on_the_latest_only(db):
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    w = await _world(db)
    conv = await create_conversation(db, w.owner.id)
    first = await persist_assistant_message(
        db, conv, "first answer", save_as_suggestion={"kind": "skill", "request": _MARKER}
    )
    raw = (
        await db.execute(
            text("SELECT save_as_suggestion FROM messages WHERE id = :i"), {"i": first.id}
        )
    ).scalar_one()
    assert _MARKER.encode() not in bytes(raw)
    assert '"kind":"skill"' in await decrypt_message_content(db, raw, w.owner.id)
    assert (await persist_assistant_message(db, conv, "plain")).save_as_suggestion is None

    @asynccontextmanager
    async def _s():
        yield db

    with patch("backend.services.conversations.session", _s):
        detail = await conv_svc.get_conversation_detail(w.owner.id, conv.id)
    # The first answer is no longer the latest message: no chip on it.
    assert [m.save_as_suggestion for m in detail.messages] == [None, None]

    await persist_assistant_message(
        db, conv, "third", save_as_suggestion={"kind": "automation", "request": "Run weekly"}
    )
    with patch("backend.services.conversations.session", _s):
        detail = await conv_svc.get_conversation_detail(w.owner.id, conv.id)
    chips = [m.save_as_suggestion for m in detail.messages]
    assert chips[:2] == [None, None]
    assert chips[2].kind == "automation" and chips[2].request == "Run weekly"


# --- the x: PATCH clears it, owner only ----------


async def _stored_chip(db):
    w = await _world(db)
    conv = await create_conversation(db, w.owner.id)
    await persist_user_message(db, conv, "do the thing")
    reply = await persist_assistant_message(
        db, conv, "done", save_as_suggestion={"kind": "skill", "request": "Save it"}
    )
    return w, conv, reply


def _url(conv, reply) -> str:
    return f"/api/conversations/{conv.id}/messages/{reply.id}"


async def test_the_owner_clears_the_chip_with_a_patch_and_a_reload_does_not_bring_it_back(db):
    w, conv, reply = await _stored_chip(db)
    async with _client(w.owner) as client:
        before = (await client.get(f"/api/conversations/{conv.id}")).json()
        assert before["messages"][-1]["save_as_suggestion"] == {
            "kind": "skill",
            "request": "Save it",
        }
        res = await client.patch(_url(conv, reply), json={"dismiss_save_as_suggestion": True})
        assert res.status_code == 204
        # Idempotent.
        res = await client.patch(_url(conv, reply), json={"dismiss_save_as_suggestion": True})
        assert res.status_code == 204
        after = (await client.get(f"/api/conversations/{conv.id}")).json()
        assert after["messages"][-1]["save_as_suggestion"] is None
        # Nothing but the dismissal is accepted.
        res = await client.patch(_url(conv, reply), json={"dismiss_save_as_suggestion": False})
        assert res.status_code == 422
    stored = (
        await db.execute(select(Message.save_as_suggestion).where(Message.id == reply.id))
    ).scalar_one()
    assert stored is None


async def test_another_user_gets_a_404_and_the_chip_stays(db):
    w, conv, reply = await _stored_chip(db)
    async with _client(w.other) as client:
        res = await client.patch(_url(conv, reply), json={"dismiss_save_as_suggestion": True})
        assert res.status_code == 404
    async with _client(w.owner) as client:
        # An unknown message and a wrong conversation are the same 404.
        res = await client.patch(
            f"/api/conversations/{conv.id}/messages/{uuid.uuid4()}",
            json={"dismiss_save_as_suggestion": True},
        )
        assert res.status_code == 404
        other = await create_conversation(db, w.owner.id)
        res = await client.patch(
            f"/api/conversations/{other.id}/messages/{reply.id}",
            json={"dismiss_save_as_suggestion": True},
        )
        assert res.status_code == 404
        detail = (await client.get(f"/api/conversations/{conv.id}")).json()
        assert detail["messages"][-1]["save_as_suggestion"]["request"] == "Save it"


# --- no dead end whichever persona the Supervisor picks (two or more selected) ----------


async def _select(db, w, *personas):
    conv = await create_conversation(db, w.owner.id)
    for i, persona in enumerate(personas):
        db.add(ConversationPersona(conversation_id=conv.id, persona_id=persona.id, position=i))
    await db.flush()
    return conv


async def test_with_two_personas_selected_every_one_must_offer_the_create_tool(db):
    w = await _world(db)
    conv = await _select(db, w, w.p, w.q)
    await _attach_only(db, w, w.p, "create_my_skill", TOOL)
    await _attach_only(db, w, w.q, TOOL)  # the router could pick q: no create_my_skill

    token = turn_session_owner.set(SessionOwner(conversation_id=conv.id))
    try:
        with output_collector(OutputCollector()):
            msg = await _retry_text(db, w, TOOL, {"kind": "skill", "request": "Save it"})
        assert "every persona in this conversation" in msg and "create_my_skill" in msg

        await _attach_only(db, w, w.q, "create_my_skill", TOOL)  # now both can
        result, collector = await _suggest(db, w, "skill")
        assert result["status"] == "suggested"
        assert collector.save_as_suggestion["kind"] == "skill"
    finally:
        turn_session_owner.reset(token)


async def test_with_one_persona_selected_only_that_persona_counts(db):
    w = await _world(db)
    conv = await _select(db, w, w.p)
    await _attach_only(db, w, w.p, "create_my_skill", TOOL)
    await _attach_only(db, w, w.q, TOOL)  # not selected: irrelevant
    token = turn_session_owner.set(SessionOwner(conversation_id=conv.id))
    try:
        result, _ = await _suggest(db, w, "skill")
        assert result["status"] == "suggested"
    finally:
        turn_session_owner.reset(token)


# --- a Continue clears the stored chip ----------


async def test_a_continue_of_the_answer_clears_the_stored_chip(db):
    w = await _world(db)
    conv = await create_conversation(db, w.owner.id)
    reply = await persist_assistant_message(
        db, conv, "cut", save_as_suggestion={"kind": "skill", "request": "Save it"}
    )
    assert reply.save_as_suggestion is not None
    await append_to_assistant_message(
        db,
        reply,
        user_id=w.owner.id,
        current_text="cut",
        continuation=" off",
        cut_off_reason=None,
    )
    stored = (
        await db.execute(select(Message.save_as_suggestion).where(Message.id == reply.id))
    ).scalar_one()
    assert stored is None
