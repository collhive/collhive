# ruff: noqa: F811 - the shared fixtures are imported by name
"""The ``progress`` frame: what the compact bubble says while a
turn runs - "Using Gmail...", "Reading the results...".

Real ``PersonaSubagent`` runs over ``FunctionModel``s record what the engine
asks the turn to say (``emit_progress``); the chat-turn tests then pin the frame
itself: sent whatever the Detailed view setting, once per change, naming only a
display name, and nothing for a denied call.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete

from backend.agents.backups import ResolvedModels
from backend.agents.exceptions import RBACDeniedError
from backend.agents.groups.base import PersonaSubagent
from backend.agents.llm import BackupList
from backend.agents.supervisor import Supervisor, SupervisorResult
from backend.db.models.personas import PersonaServer
from backend.telemetry.progress import ProgressKind, _progress_cb, emit_progress
from backend.tests.fixtures.cut_off_wire import Reply, wire_model
from backend.tests.fixtures.persona_access import attach_server
from backend.tests.integration.test_check_tool_access import (  # noqa: F401 - fixture
    _run_with_side_effect,
    _world,
    db,
)
from backend.tests.integration.test_cut_off_answer_chat import (
    REST,
    _Continue,
    _continue,
    _cut_off_conversation,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
    _run_turn,
    _set_detailed_view_mode,
    session_factory,  # noqa: F401 - fixture
)
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _target,
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles", "persona_selection_held_live")


class Recorder:
    """Stands in for the chat turn's progress callback."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, str | None]] = []
        self._token = None

    async def __call__(self, kind, server_name, persona_name) -> None:
        self.calls.append((kind.value, server_name, persona_name))

    def __enter__(self) -> Recorder:
        self._token = _progress_cb.set(self)
        return self

    def __exit__(self, *exc) -> None:
        _progress_cb.reset(self._token)


def _tool_then_text(tool: str = "t1"):
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool, args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    return _resolve


async def _mcp_ok(*args: Any, **kwargs: Any) -> str:
    return "SECRET-TOOL-RESULT"


@pytest.mark.asyncio
async def test_a_tool_turn_goes_thinking_using_tool_reading_results(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])
    with (
        Recorder() as rec,
        patch("backend.agents.groups.base.resolve_model", side_effect=_tool_then_text()),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
        )
    assert rec.calls == [
        ("thinking", None, None),
        # The server's DISPLAY name; never the tool ("t1") or the result.
        ("using_tool", w.server.display_name, None),
        ("reading_results", None, None),
    ]


def _calls_the_tool_twice_then_text():
    n = [0]

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        if n[0] <= 2:
            return ModelResponse(parts=[ToolCallPart(tool_name="t1", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    return _resolve


@pytest.mark.asyncio
async def test_a_replayed_repeat_call_says_nothing_new(db):
    """An identical second call is replayed, never dispatched: it names no
    server again (the line stays on the first call's results)."""
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])
    with (
        Recorder() as rec,
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_calls_the_tool_twice_then_text(),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
        )
    assert rec.calls == [
        ("thinking", None, None),
        ("using_tool", w.server.display_name, None),
        ("reading_results", None, None),
    ]


@pytest.mark.asyncio
async def test_a_failed_tool_call_still_ends_on_reading_results(db):
    """The call raised (and the model is about to read the error): the line must
    not stay on 'Using ...'."""
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])

    async def _boom(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("tool failed")

    with (
        Recorder() as rec,
        patch("backend.agents.groups.base.resolve_model", side_effect=_tool_then_text()),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_boom),
        pytest.raises(Exception),  # noqa: B017 - the failure itself is not under test
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=w.user.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
        )
    assert rec.calls[:3] == [
        ("thinking", None, None),
        ("using_tool", w.server.display_name, None),
        ("reading_results", None, None),
    ]


@pytest.mark.asyncio
async def test_a_continue_says_thinking(db):
    w, persona = await _world(db)

    async def _resolve(model_id, _db):
        return wire_model("cutter", [Reply("more text", "stop", 30)], [])

    async def _chunks(chunk: str) -> None:
        pass

    from backend.agents.llm import _text_chunk_cb

    token = _text_chunk_cb.set(_chunks)
    try:
        with (
            Recorder() as rec,
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        ):
            await PersonaSubagent(persona.id).continue_answer(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=[
                    {"role": "user", "content": "Summarise."},
                    {"role": "assistant", "content": "It covers"},
                ],
            )
    finally:
        _text_chunk_cb.reset(token)
    assert rec.calls == [("thinking", None, None)]


@pytest.mark.asyncio
async def test_a_continue_turn_sends_the_progress_frame(session_factory):
    """`_process_continue` installs the turn's progress callback too."""
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)

    class _Thinking(_Continue):
        async def continue_answer(self, **kwargs):
            await emit_progress(ProgressKind.THINKING)
            return await super().continue_answer(**kwargs)

    ws = await _continue(session_factory, user, conv.id, msgs[1].id, _Thinking((REST, None)))
    assert [f["kind"] for f in ws.frames_of_type("progress")] == ["thinking"]


@pytest.mark.asyncio
async def test_a_denied_call_emits_no_using_tool_and_leaks_no_name(db):
    w, persona = await _world(db)
    await attach_server(db, persona.id, w.server.id, ["t1"])

    async def _detach():
        await db.execute(delete(PersonaServer).where(PersonaServer.persona_id == persona.id))
        await db.flush()

    with Recorder() as rec, pytest.raises(RBACDeniedError):
        await _run_with_side_effect(db, w, persona, _detach)
    assert rec.calls == [("thinking", None, None)]
    wire = json.dumps(rec.calls)
    assert w.server.display_name not in wire and "t1" not in wire


@pytest.mark.asyncio
async def test_a_consult_says_consulting_with_the_persona_name(db):
    w = await _build_world(db)
    n = [0]

    def outer_fn(messages, info):
        n[0] += 1
        if n[0] == 1:
            return _consult(_b(w), "margins?")
        return ModelResponse(parts=[TextPart("ok")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[TextPart("12%")])

    async def _resolve(model_id, _db):
        return FunctionModel(outer_fn if model_id == w.model_a.id else nested_fn)

    with Recorder() as rec, patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="margins?",
            db=db,
            consultable=(_target(w.persona_b),),
        )
    # The nested run's own start says nothing: "Asking Finance..." stays.
    assert rec.calls == [
        ("thinking", None, None),
        ("consulting", None, "Finance"),
        ("reading_results", None, None),
    ]


@pytest.mark.asyncio
async def test_choosing_between_personas_says_routing():
    persona = SimpleNamespace(id=uuid.uuid4(), name="Sales", description="Sales questions")
    other = SimpleNamespace(id=uuid.uuid4(), name="Finance", description="Money")

    def fn(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(persona.id)})]
        )

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    async def _supervisor_models(db, setting, *, resolve):
        # The Supervisor's list: its one model, no backups.
        return ResolvedModels(await resolve(uuid.uuid4(), db), BackupList(), uuid.uuid4())

    with (
        Recorder() as rec,
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve),
        patch("backend.agents.supervisor.resolve_system_models", side_effect=_supervisor_models),
    ):
        picked, _seq = await Supervisor()._pick_persona(
            [persona, other],
            "hello",
            db=None,
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=0,
            usage_out=[],
        )
    assert picked is persona
    assert rec.calls == [("routing", None, None)]


@pytest.mark.asyncio
async def test_emit_progress_outside_a_chat_turn_does_nothing():
    await emit_progress(ProgressKind.THINKING)  # no callback set: no error


# --- the frame, through a real chat turn --------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["locked_off", "default_off"])
async def test_the_progress_frame_streams_with_detailed_view_off_once_per_change(
    session_factory, mode
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _set_detailed_view_mode(session_factory, mode)

    async def _impl(**kwargs):
        await emit_progress(ProgressKind.THINKING)
        await emit_progress(ProgressKind.THINKING)  # unchanged: no frame
        await emit_progress(ProgressKind.USING_TOOL, server_name="Gmail")
        await emit_progress(ProgressKind.USING_TOOL, server_name="Gmail")  # unchanged
        await emit_progress(ProgressKind.USING_TOOL, server_name="Calendar")  # name changed
        await emit_progress(ProgressKind.READING_RESULTS)
        await emit_progress(ProgressKind.CONSULTING, persona_name="Finance")
        return SupervisorResult(response="done")

    ws, _audit = await _run_turn(session_factory, user, conv, _impl)

    frames = ws.frames_of_type("progress")
    assert [(f["kind"], f.get("server_name"), f.get("persona_name")) for f in frames] == [
        ("thinking", None, None),
        ("using_tool", "Gmail", None),
        ("using_tool", "Calendar", None),
        ("reading_results", None, None),
        ("consulting", None, "Finance"),
    ]
    assert all(set(f) <= {"type", "turn_id", "kind", "server_name", "persona_name"} for f in frames)
    assert all(f["turn_id"] for f in frames)
    if mode == "locked_off":
        # Progress is not a trace event: nothing reached the gated channel.
        assert ws.frames_of_type("trace_event") == []


@pytest.mark.asyncio
async def test_the_same_kind_after_answer_text_is_sent_again(session_factory):
    """Answer text clears the client's line, so an identical kind afterwards is
    news: the dedupe forgets once text (or a stream reset) went out."""
    from backend.agents.llm import _text_chunk_cb

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _impl(**kwargs):
        await emit_progress(ProgressKind.READING_RESULTS)
        await _text_chunk_cb.get()("x" * 200)
        await emit_progress(ProgressKind.READING_RESULTS)
        return SupervisorResult(response="done")

    ws, _audit = await _run_turn(session_factory, user, conv, _impl)
    kinds = [f["type"] if f["type"] != "progress" else f["kind"] for f in ws.sent]
    assert kinds[:3] == ["reading_results", "text_chunk", "reading_results"]


@pytest.mark.asyncio
async def test_the_same_kind_after_a_stream_reset_is_sent_again(session_factory):
    """A stream_reset clears the client's line too, so an identical kind after
    it is news (the turn's `_reset` forgets the dedupe key)."""
    from backend.agents.llm import _stream_reset_cb

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _impl(**kwargs):
        await emit_progress(ProgressKind.READING_RESULTS)
        await _stream_reset_cb.get()("model_error", "same")
        await emit_progress(ProgressKind.READING_RESULTS)
        return SupervisorResult(response="done")

    ws, _audit = await _run_turn(session_factory, user, conv, _impl)
    kinds = [f["type"] if f["type"] != "progress" else f["kind"] for f in ws.sent]
    assert kinds[:3] == ["reading_results", "stream_reset", "reading_results"]
