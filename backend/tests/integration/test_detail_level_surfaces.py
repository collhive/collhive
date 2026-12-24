"""The answer detail level reaches every prompt that writes an answer - exactly once, right
before the Markdown rule - and nothing else: the tool loop, a consulted persona's nested run,
a tools-free run, the tools-free answer after the loop ended (and its regeneration), the
step-limit summary, a Continue and an automation step (the OWNER's level); with no level every
prompt is as it was. The Studio Assistant never gets it.

Drives the real ``PersonaSubagent`` / ``Supervisor`` with pydantic-ai ``FunctionModel``s that
record the prompt (``instructions``) each call was sent."""

from __future__ import annotations

import uuid
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from backend.agents.groups.base import (
    FinalTextStreamer,
    PersonaSubagent,
    SubagentToolCall,
)
from backend.agents.supervisor import Supervisor, synthesise_tool_calls
from backend.automations.ai_step_dispatch import run_free_prompt_step, run_library_skill_step
from backend.constants import DETAIL_LEVEL_INSTRUCTIONS, MARKDOWN_FORMAT_INSTRUCTION
from backend.tests.fixtures.persona_access import attach_server, connect, conversation_selecting
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _make_mcp_server,
    _make_model,
    _make_provider,
    _make_role_user,
    _manifest,
    _mcp_ok,
    _set_supervisor_model,
    db,  # noqa: F401 - pytest fixture
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

LEVELS = tuple(DETAIL_LEVEL_INSTRUCTIONS)


def assert_carries(prompt: str, level: str | None) -> None:
    """*prompt* carries *level*'s sentence exactly once, before the Markdown rule - or, with
    no level, none of the three sentences."""
    if level is None:
        assert not any(s in prompt for s in DETAIL_LEVEL_INSTRUCTIONS.values()), prompt
        return
    sentence = DETAIL_LEVEL_INSTRUCTIONS[level]
    assert prompt.count(sentence) == 1, prompt
    assert prompt.count(MARKDOWN_FORMAT_INSTRUCTION) == 1
    assert prompt.index(sentence) < prompt.index(MARKDOWN_FORMAT_INSTRUCTION)
    assert not any(s in prompt for lv, s in DETAIL_LEVEL_INSTRUCTIONS.items() if lv != level)


class Recorder:
    """A ``FunctionModel`` that answers ``text`` and keeps the prompt of every call."""

    def __init__(self, text: str = "done") -> None:
        self.prompts: list[str] = []
        self._text = text

    def model(self) -> FunctionModel:
        async def stream(messages, info):
            self.prompts.append(prompt_of(messages))
            yield self._text

        def non_stream(messages, info):
            self.prompts.append(prompt_of(messages))
            return ModelResponse(parts=[TextPart(content=self._text)])

        return FunctionModel(non_stream, stream_function=stream)


def _resolve(model):
    async def resolve(model_id, _db):
        return model

    return resolve


# ---------------------------------------------------------------------------
# A chat turn: the persona's tool loop and a consulted persona's nested run
# ---------------------------------------------------------------------------


async def _consulting_turn(db, level):  # noqa: F811
    """Both personas selected: the Supervisor routes to Sales Ops, which attaches a tool, calls
    it, consults Finance (whose own run calls its tool) and relays. Returns the prompts the
    outer persona, the consulted persona and the Supervisor's router were sent."""
    w = await _build_world(db)
    supervisor_model = await _make_model(db, w.provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)
    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)

    outer, nested, router = [], [], []
    n = {"outer": 0, "nested": 0}

    def outer_fn(messages, info):
        outer.append(prompt_of(messages))
        n["outer"] += 1
        if n["outer"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="sales_tool", args={})])
        if n["outer"] == 2:
            return _consult(_b(w), "what did we spend on ads?")
        return ModelResponse(parts=[TextPart(content="We spent $4,200.")])

    def nested_fn(messages, info):
        nested.append(prompt_of(messages))
        n["nested"] += 1
        if n["nested"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])
        return ModelResponse(parts=[TextPart(content="$4,200 on ads.")])

    def supervisor_fn(messages, info):
        router.append(prompt_of(messages))
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(w.persona_a.id)})]
        )

    async def resolve_model(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        if model_id == w.model_b.id:
            return FunctionModel(nested_fn)
        return FunctionModel(supervisor_fn)

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=resolve_model),
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=1,
            message="what did marketing spend?",
            db=db,
            conversation_id=conversation.id,
            detail_level=level,
        )
    assert result.response == "We spent $4,200."
    return outer, nested, router


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [*LEVELS, None])
async def test_the_tool_loop_and_the_nested_consult_run_carry_the_askers_level(db, level):  # noqa: F811
    outer, nested, router = await _consulting_turn(db, level)
    assert len(outer) == 3 and len(nested) == 2  # every model call of both runs
    for prompt in (*outer, *nested):
        assert_carries(prompt, level)
    # The Supervisor's routing call never writes an answer: it carries no level.
    assert router and all(
        not any(s in p for s in DETAIL_LEVEL_INSTRUCTIONS.values()) for p in router
    )


# ---------------------------------------------------------------------------
# A persona's other answering prompts
# ---------------------------------------------------------------------------


async def _persona_world(db):  # noqa: F811
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    user = await _make_role_user(db)
    from backend.tests.fixtures.persona_access import make_persona

    persona = await make_persona(db, model_id=model.id, prompt="You are the finance analyst.")
    await connect(db, user.id, persona.id)
    return user, persona, model


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [*LEVELS, None])
async def test_a_tools_free_run_carries_the_level(db, level):  # noqa: F811
    user, persona, _model = await _persona_world(db)  # no tool attached: `_run_tool_less`
    rec = Recorder("an answer")
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve(rec.model())):
        await PersonaSubagent(persona.id, None, level).run(
            user_id=user.id, audit_event_id=uuid4(), sequence=0, message="hi", db=db
        )
    [prompt] = rec.prompts
    assert_carries(prompt, level)
    assert "You are the finance analyst." in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [*LEVELS, None])
async def test_a_continue_carries_the_level_before_the_markdown_rule(db, level):  # noqa: F811
    user, persona, _model = await _persona_world(db)
    rec = Recorder(" the rest.")
    history = [
        {"role": "user", "content": "Summarise."},
        {"role": "assistant", "content": "The report covers"},
    ]
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve(rec.model())):
        await PersonaSubagent(persona.id, None, level).continue_answer(
            user_id=user.id, audit_event_id=uuid4(), sequence=0, db=db, message_history=history
        )
    [prompt] = rec.prompts
    assert_carries(prompt, level)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [*LEVELS, None])
async def test_the_tools_free_answer_after_the_loop_ended_and_its_regeneration_carry_it(
    db,  # noqa: F811
    level,
):
    """``_answer_from_gathered`` writes the answer after a cut-off, the step limit or a
    repeat-call end, and again as the regeneration after a ``stream_reset``."""
    user, persona, _model = await _persona_world(db)
    rec = Recorder("the answer")
    call = SubagentToolCall(
        skill_name=None,
        mcp_server_name="S",
        mcp_tool="t",
        arguments={},
        tool_result="r",
    )
    base = dict(
        persona=persona,
        skill=None,
        model=rec.model(),
        backups=[],
        attachments=[],
        message="what happened?",
        calls=[call],
        failed_calls=[],
        audit_event_id=uuid4(),
        seq_ref=[0],
        message_history=[],
        usage_out=[],
        hard_limit=None,
    )
    subagent = PersonaSubagent(persona.id, None, level)
    await subagent._answer_from_gathered(streamer=FinalTextStreamer.for_turn(), **base)
    await subagent._answer_from_gathered(
        streamer=FinalTextStreamer.for_turn(), history_kind="regenerate", **base
    )
    assert len(rec.prompts) == 2
    for prompt in rec.prompts:
        assert_carries(prompt, level)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [*LEVELS, None])
async def test_the_step_limit_summary_carries_the_level(level):
    rec = Recorder("a summary")
    with (
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        await synthesise_tool_calls(
            rec.model(),
            "what happened?",
            [],
            stopped_early=True,
            message_history=[],
            audit_event_id=uuid4(),
            seq=[0],
            detail_level=level,
        )
    [prompt] = rec.prompts
    assert_carries(prompt, level)


# ---------------------------------------------------------------------------
# A run stopped at its tool-call limit is summarised: the summary prompt carries the level
# ---------------------------------------------------------------------------

SUMMARY_MARKER = "Write a clear and concise answer to the user's question"


def _runaway(prompts: list[str], tool_name: str, final: str = "relayed"):
    """A model that keeps calling *tool_name* (new arguments every time, so the repeat-call
    guard never ends the loop) while tools are offered, and writes text when none is - which is
    the summary call. Records every prompt it is sent."""
    n = [0]

    def fn(messages, info):
        prompts.append(prompt_of(messages))
        if info.function_tools:
            n[0] += 1
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"page": n[0]})])
        return ModelResponse(parts=[TextPart(content=final)])

    async def stream(messages, info):
        prompts.append(prompt_of(messages))
        yield final

    return FunctionModel(fn, stream_function=stream)


def assert_one_summary_with(prompts: list[str], level: str) -> None:
    [summary] = [p for p in prompts if SUMMARY_MARKER in p]
    assert_carries(summary, level)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_the_chat_turns_step_limit_summary_carries_the_level(db, level):  # noqa: F811
    w = await _build_world(db)
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id)
    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)
    w.persona_a.tool_call_hard_limit = 3
    await db.flush()
    prompts: list[str] = []
    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve(_runaway(prompts, "sales_tool")),
        ),
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve(_runaway([], "x"))),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=1,
            message="keep going",
            db=db,
            conversation_id=conversation.id,
            detail_level=level,
        )
    assert result.response == "relayed"
    assert_one_summary_with(prompts, level)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_a_consults_stopped_early_summary_carries_the_level(db, level):  # noqa: F811
    w = await _build_world(db)
    supervisor_model = await _make_model(db, w.provider.id)
    await _set_supervisor_model(db, supervisor_model.id)
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)
    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)
    w.persona_b.tool_call_hard_limit = 3
    await db.flush()
    outer_n = [0]
    nested: list[str] = []

    def outer_fn(messages, info):
        outer_n[0] += 1
        if outer_n[0] == 1:
            return _consult(_b(w), "what did we spend?")
        return ModelResponse(parts=[TextPart(content="relayed")])

    def router_fn(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(w.persona_a.id)})]
        )

    async def resolve(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        if model_id == w.model_b.id:
            return _runaway(nested, "finance_tool")
        return FunctionModel(router_fn)

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=uuid4(),
            sequence=1,
            message="what did marketing spend?",
            db=db,
            conversation_id=conversation.id,
            detail_level=level,
        )
    assert result.response == "relayed"
    assert_one_summary_with(nested, level)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_an_automation_steps_step_limit_summary_carries_the_owners_level(db, level):  # noqa: F811
    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)
    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)
    w.user.detail_level = level
    w.persona_a.automation_tool_call_hard_limit = 3
    await db.flush()
    prompts: list[str] = []
    with (
        patch(
            "backend.agents.groups.base.resolve_model",
            side_effect=_resolve(_runaway(prompts, "sales_tool")),
        ),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await run_free_prompt_step(
            db=db,
            owner_id=w.user.id,
            persona_id=w.persona_a.id,
            audit_event_id=uuid4(),
            prompt="keep going",
        )
    assert result.response == "relayed"
    assert_one_summary_with(prompts, level)


# ---------------------------------------------------------------------------
# The debug trace shows the instruction that was sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_debug_request_payload_carries_the_instruction_that_was_sent(db):  # noqa: F811
    from backend.activity.tracked_model import TrackedModel
    from backend.agents.llm import debug_mode_ctx
    from backend.db.constants import TraceEventType

    user, persona, _model = await _persona_world(db)
    rec = Recorder("an answer")
    emitted: list[dict] = []

    def capture(audit_id, seq, event_type, actor, payload=None, *_rest):
        emitted.append({"event_type": event_type, "payload": payload})

    token = debug_mode_ctx.set(True)
    try:
        with (
            patch(
                "backend.agents.groups.base.resolve_model",
                side_effect=_resolve(TrackedModel(rec.model())),
            ),
            patch("backend.agents.debug_payload.write_trace_event", side_effect=capture),
            patch("backend.agents.llm.write_trace_event", side_effect=capture),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=capture),
        ):
            await PersonaSubagent(persona.id, None, "balanced").run(
                user_id=user.id, audit_event_id=uuid4(), sequence=0, message="hi", db=db
            )
    finally:
        debug_mode_ctx.reset(token)

    payloads = [
        e["payload"] for e in emitted if e["event_type"] == TraceEventType.LLM_REQUEST_PAYLOAD
    ]
    assert payloads
    for payload in payloads:
        assert_carries(payload["system_prompt"], "balanced")
        assert payload["system_prompt"] == rec.prompts[0]


# ---------------------------------------------------------------------------
# Automation steps use the OWNER's level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_automation_step_uses_the_owners_own_level(db):  # noqa: F811
    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)
    w.user.detail_level = "technical"
    await db.flush()
    rec = Recorder("step output")
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve(rec.model())):
        await run_free_prompt_step(
            db=db, owner_id=w.user.id, persona_id=w.persona_a.id, audit_event_id=uuid4(),
            prompt="do the thing",
        )  # fmt: skip
    assert rec.prompts
    for prompt in rec.prompts:
        assert_carries(prompt, "technical")


@pytest.mark.asyncio
async def test_a_library_skill_step_uses_the_level_of_the_owners_group(db):  # noqa: F811
    from backend.db.models.groups import Group, GroupMember

    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)
    group = Group(name=f"Plain readers {uuid.uuid4()}", profile_precedence=9_000_001)
    group.detail_level = "plain"
    db.add(group)
    await db.flush()
    db.add(GroupMember(group_id=group.id, user_id=w.user.id))
    await db.flush()

    n = [0]
    prompts: list[str] = []

    def fn(messages, info):
        prompts.append(prompt_of(messages))
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="sales-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve(FunctionModel(fn))),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await run_library_skill_step(
            db=db, owner_id=w.user.id, persona_id=None, audit_event_id=uuid4(),
            skill_id=w.skill_a.id, prompt="do the thing",
        )  # fmt: skip
    assert len(prompts) == 2
    for prompt in prompts:
        assert_carries(prompt, "plain")


@pytest.mark.asyncio
async def test_an_owner_with_no_level_gets_the_unchanged_automation_prompt(db):  # noqa: F811
    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)
    rec = Recorder("step output")
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve(rec.model())):
        await run_free_prompt_step(
            db=db, owner_id=w.user.id, persona_id=w.persona_a.id, audit_event_id=uuid4(),
            prompt="do the thing",
        )  # fmt: skip
    assert rec.prompts and all(
        not any(s in p for s in DETAIL_LEVEL_INSTRUCTIONS.values()) for p in rec.prompts
    )


# ---------------------------------------------------------------------------
# The Studio Assistant never gets it
# ---------------------------------------------------------------------------


def test_the_studio_assistant_prompt_has_no_detail_level():
    """The assistant's prompt and agent never carry the level. Only its tools (which let it set
    the level for others) under ``admin_agent/tools`` may name it."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "admin_agent"
    tools = root / "tools"
    for path in root.rglob("*.py"):
        if tools in path.parents:
            continue
        text = path.read_text()
        assert "detail_level" not in text, path
        assert "DETAIL_LEVEL" not in text, path
