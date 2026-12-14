"""``PersonaSubagent.continue_answer`` over a real persona: one tools-free call on the persona's
own model, the conversation
as stored with the cut-off answer as the model's own last turn, then the
carry-on request; the continuation streams through the turn's chunk callback;
a second cut-off is reported; the persona's backup takes over when the model
fails before writing."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,  # noqa: F401
    FunctionModel,
)

from backend.agents.groups.base import PersonaSubagent
from backend.agents.llm import _text_chunk_cb
from backend.constants import (
    CONTINUE_ANSWER_INSTRUCTION,
    CONTINUE_ANSWER_USER_TURN,
    MARKDOWN_FORMAT_INSTRUCTION,
)
from backend.db.constants import TraceEventType
from backend.tests.fixtures.cut_off_wire import Reply, wire_model
from backend.tests.fixtures.persona_access import connect, make_persona, set_persona_backups
from backend.tests.integration.test_persona_model_resolution import (
    _make_model,
    _make_provider,
    _make_role_user,
    db,  # noqa: F401 — pytest fixture
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

HISTORY = [
    {"role": "user", "content": "Summarise the report."},
    {"role": "assistant", "content": "The report covers three things: revenue, costs and"},
]


def _writer(seen: list[list[ModelMessage]], infos: list[AgentInfo], *pieces: str, length=False):
    async def stream(messages: list[ModelMessage], info: AgentInfo):
        seen.append(messages)
        infos.append(info)
        for piece in pieces:
            yield piece

    def non_stream(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(messages)
        infos.append(info)
        return ModelResponse(
            parts=[TextPart("".join(pieces))], finish_reason="length" if length else "stop"
        )

    return FunctionModel(non_stream, stream_function=stream, model_name="writer")


@pytest.mark.asyncio
async def test_the_model_gets_the_partial_as_its_own_turn_then_the_carry_on_request(db):  # noqa: F811
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=model.id, prompt="You are the finance analyst.")
    await connect(db, user.id, persona.id)

    seen: list[list[ModelMessage]] = []
    infos: list[AgentInfo] = []
    chunks: list[str] = []

    async def cb(chunk: str) -> None:
        chunks.append(chunk)

    async def _resolve(model_id, _db):
        return _writer(seen, infos, " the outlook", " for next year.")

    rows: list[tuple] = []

    def _trace(audit_event_id, sequence, event_type, actor, payload=None, *_rest):
        rows.append((event_type, payload))

    token = _text_chunk_cb.set(cb)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event", side_effect=_trace),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_trace),
        ):
            result = await PersonaSubagent(persona.id).continue_answer(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=HISTORY,
            )
    finally:
        _text_chunk_cb.reset(token)

    assert result.text == " the outlook for next year."
    assert result.cut_off is None
    assert result.persona_name == persona.name
    assert "".join(chunks) == result.text  # streamed

    [messages] = seen
    system = infos[0].instructions or ""
    assert "You are the finance analyst." in system
    assert CONTINUE_ANSWER_INSTRUCTION in system
    assert MARKDOWN_FORMAT_INSTRUCTION in system
    assert system.index("finance analyst") < system.index(CONTINUE_ANSWER_INSTRUCTION)
    # The conversation, the partial answer as the model's own, then the request.
    shape = [
        (type(m).__name__, [p.content for p in m.parts if hasattr(p, "content")]) for m in messages
    ]
    assert shape[-3:] == [
        ("ModelRequest", [HISTORY[0]["content"]]),
        ("ModelResponse", [HISTORY[1]["content"]]),
        ("ModelRequest", [CONTINUE_ANSWER_USER_TURN]),
    ]
    assert isinstance(messages[-1], ModelRequest) and isinstance(
        messages[-1].parts[-1], UserPromptPart
    )
    # A text-only call: not one tool was offered.
    assert infos[0].function_tools == [] and infos[0].output_tools == []
    assert not any(t == TraceEventType.ANSWER_CUT_OFF for t, _ in rows)


@pytest.mark.asyncio
async def test_a_continuation_that_hits_the_limit_again_is_reported(db):  # noqa: F811
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=model.id)
    await connect(db, user.id, persona.id)

    async def _resolve(model_id, _db):
        # A real OpenAI-compatible model over a scripted transport: its streamed
        # reply ends with `finish_reason: length`.
        return wire_model("cutter", [Reply("more text", "length", 30)], [])

    rows: list[tuple] = []

    def _trace(audit_event_id, sequence, event_type, actor, payload=None, *_rest):
        rows.append((event_type, payload))

    async def cb(chunk: str) -> None:
        pass

    token = _text_chunk_cb.set(cb)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event", side_effect=_trace),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_trace),
        ):
            result = await PersonaSubagent(persona.id).continue_answer(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=HISTORY,
            )
    finally:
        _text_chunk_cb.reset(token)
    assert result.text == "more text"
    assert result.cut_off is not None
    assert (result.cut_off.model_name, result.cut_off.output_tokens) == ("cutter", 30)
    [row] = [p for t, p in rows if t == TraceEventType.ANSWER_CUT_OFF]
    assert row["purpose"] == "tool_loop"


@pytest.mark.asyncio
async def test_the_personas_backup_writes_the_continuation_when_its_model_fails(db):  # noqa: F811
    provider = await _make_provider(db)
    primary = await _make_model(db, provider.id)
    backup = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=primary.id)
    await set_persona_backups(db, persona.id, [backup.id])
    await connect(db, user.id, persona.id)

    seen: list = []
    infos: list = []

    async def failing_stream(messages, info):
        raise ModelHTTPError(status_code=503, model_name="primary", body="busy")
        yield ""  # pragma: no cover

    def failing(messages, info):
        raise ModelHTTPError(status_code=503, model_name="primary", body="busy")

    async def _resolve(model_id, _db):
        if model_id == primary.id:
            return FunctionModel(failing, stream_function=failing_stream, model_name="primary")
        return _writer(seen, infos, " from the backup.")

    async def cb(chunk: str) -> None:
        pass

    token = _text_chunk_cb.set(cb)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event"),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
            patch("backend.agents.llm.random.uniform", return_value=0.001),
        ):
            result = await PersonaSubagent(persona.id).continue_answer(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=HISTORY,
            )
    finally:
        _text_chunk_cb.reset(token)
    assert result.text == " from the backup."
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_persona_the_user_lost_cannot_be_continued_as(db):  # noqa: F811
    from backend.agents.exceptions import RBACDeniedError

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=model.id)  # never connected
    with pytest.raises(RBACDeniedError):
        await PersonaSubagent(persona.id).continue_answer(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            db=db,
            message_history=HISTORY,
        )


async def _continue_with_attachments(db, *, modalities, attachments):  # noqa: F811
    from pydantic_ai.messages import BinaryContent

    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    model.modalities = modalities
    await db.flush()
    user = await _make_role_user(db)
    persona = await make_persona(db, model_id=model.id, prompt="You are the analyst.")
    await connect(db, user.id, persona.id)
    seen: list[list[ModelMessage]] = []
    infos: list[AgentInfo] = []

    async def _resolve(model_id, _db):
        return _writer(seen, infos, " the rest.")

    async def cb(chunk: str) -> None:
        pass

    token = _text_chunk_cb.set(cb)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event"),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
        ):
            await PersonaSubagent(persona.id).continue_answer(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=HISTORY,
                attachments=[BinaryContent(data=b, media_type=mt) for b, mt in attachments],
            )
    finally:
        _text_chunk_cb.reset(token)
    [messages] = seen
    return messages, infos[0]


@pytest.mark.asyncio
async def test_the_prompts_attachments_are_re_sent_when_the_model_reads_them(db):  # noqa: F811
    from pydantic_ai.messages import BinaryContent

    messages, info = await _continue_with_attachments(
        db, modalities=["image"], attachments=[(b"\x89PNGdata", "image/png")]
    )
    last = messages[-1]
    assert isinstance(last, ModelRequest)
    contents = last.parts[-1].content
    assert contents[0] == CONTINUE_ANSWER_USER_TURN
    assert [(c.data, c.media_type) for c in contents[1:] if isinstance(c, BinaryContent)] == [
        (b"\x89PNGdata", "image/png")
    ]
    # The instructions tell the model the files are in front of it.
    assert "attach" in (info.instructions or "").lower()


@pytest.mark.asyncio
async def test_attachments_the_model_cannot_read_are_left_out(db):  # noqa: F811
    messages, info = await _continue_with_attachments(
        db, modalities=[], attachments=[(b"\x89PNGdata", "image/png")]
    )
    last = messages[-1]
    assert isinstance(last, ModelRequest)
    assert last.parts[-1].content == CONTINUE_ANSWER_USER_TURN


def test_the_instruction_forbids_inventing_and_asks_for_the_exact_next_characters():
    text = CONTINUE_ANSWER_INSTRUCTION
    assert "Never invent facts, figures" in text
    assert "ask again" in text and "Retry" in text
    assert "exact next characters" in text and "mid-word" in text
