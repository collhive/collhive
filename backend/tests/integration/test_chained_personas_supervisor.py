"""Chained personas, the Supervisor's half: the later steps of one chat turn.

Drives the real ``Supervisor.run`` and the real ``PersonaSubagent`` against the test database;
only the LLMs (``FunctionModel``s) and the MCP transport are faked. A later step is asked
for with ``chain=ChainRun(step >= 1, answers=...)`` exactly as ``chat.py`` does.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.chain import ChainRun
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.services.chain_steps import ChainAnswer
from backend.tests.fixtures.persona_access import connect, conversation_selecting
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_routing import (
    _forbidden_supervisor,
    _make_persona,
    _one_shot,
    _RoutingCapture,
    _run,
    _trace_events,
    _world,
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


class _NextRouter:
    """The router's own model for the "next persona" call: records what it was offered and
    answers ``route(target)`` or ``done``."""

    def __init__(self, target: uuid.UUID | None) -> None:
        self.target = target
        self.enum: list[str] | None = None
        self.output_tools: list[str] | None = None
        self.last_request = ""
        self.calls = 0

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            self.output_tools = sorted(t.name for t in info.output_tools)
            route = [t for t in info.output_tools if t.name == "route"][0]
            prop = route.parameters_json_schema["properties"]["persona_id"]
            self.enum = list(prop["enum"]) if "enum" in prop else [prop["const"]]
            last = next(m for m in reversed(messages) if isinstance(m, ModelRequest))
            self.last_request = " ".join(
                str(p.content) for p in last.parts if isinstance(p, UserPromptPart)
            )
            if self.target is None:
                return ModelResponse(parts=[ToolCallPart(tool_name="done", args={})])
            return ModelResponse(
                parts=[ToolCallPart(tool_name="route", args={"persona_id": str(self.target)})]
            )

        return FunctionModel(fn)


async def _two_personas(db, w, *, third: bool = False):
    a = await _make_persona(db, w.model.id, f"alpha-{uuid.uuid4().hex[:6]}", description="A work")
    b = await _make_persona(db, w.model.id, f"beta-{uuid.uuid4().hex[:6]}", description="B work")
    personas = [a, b]
    if third:
        personas.append(
            await _make_persona(db, w.model.id, f"gamma-{uuid.uuid4().hex[:6]}", description="G")
        )
    for p in personas:
        await connect(db, w.user.id, p.id)
    conversation = await conversation_selecting(db, w.user.id, *[p.id for p in personas])
    return personas, conversation


def _answer(persona, text: str = "alpha says hi") -> ChainAnswer:
    return ChainAnswer(
        step=0, persona_id=persona.id, persona_name=persona.name, text=text, sequence=2
    )


async def _step(db, w, conversation, chain, *, router: _NextRouter | None, seen=None, **kwargs):
    """Run one later step; *router* is the Supervisor's model, *seen* collects the persona
    model's prompts."""

    async def _supervisor_resolve(model_id, _db):
        assert router is not None, "the router's model was resolved on a path that must not"
        return router.model()

    async def _persona_resolve(model_id, _db):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if seen is not None:
                seen.append(messages)
            return ModelResponse(parts=[TextPart(content="beta says hi")])

        return FunctionModel(fn)

    audit = uuid.uuid4()
    with (
        patch(
            "backend.agents.supervisor.resolve_model",
            side_effect=_supervisor_resolve if router is not None else _forbidden_supervisor,
        ),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona_resolve),
    ):
        result = await _run(
            db,
            w,
            conversation.id,
            audit_event_id=audit,
            message="plan the launch and cost it",
            chain_cap=chain.cap,
            chain=chain,
            prompt_sequence=1,
            **kwargs,
        )
    return result, audit


@pytest.mark.asyncio
async def test_the_first_step_offers_another_step_only_while_the_cap_and_personas_allow(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)

    async def _go(cap: int, router_target):
        router = _RoutingCapture(router_target)

        async def _sup(model_id, _db):
            return router.model()

        async def _persona(model_id, _db):
            return FunctionModel(_one_shot(None, answer="a answer"))

        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_sup),
            patch("backend.agents.groups.base.resolve_model", side_effect=_persona),
        ):
            return await _run(db, w, conversation.id, chain_cap=cap)

    first = await _go(3, a.id)
    assert first.persona_id == a.id and first.chain_more is True
    # Cap 1 (chaining off) and the default: one persona answers, as before.
    assert (await _go(1, a.id)).chain_more is False


@pytest.mark.asyncio
async def test_a_single_selected_persona_never_chains(db):
    w = await _world(db)
    a = await _make_persona(db, w.model.id, f"solo-{uuid.uuid4().hex[:6]}")
    await connect(db, w.user.id, a.id)
    conversation = await conversation_selecting(db, w.user.id, a.id)

    async def _persona(model_id, _db):
        return FunctionModel(_one_shot(None, answer="solo"))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona),
    ):
        result = await _run(db, w, conversation.id, chain_cap=3)
    assert result.response == "solo" and result.chain_more is False


@pytest.mark.asyncio
async def test_a_later_step_asks_the_router_only_about_personas_that_have_not_answered(db):
    w = await _world(db)
    (a, b, c), conversation = await _two_personas(db, w, third=True)
    router = _NextRouter(b.id)
    seen: list = []
    chain = ChainRun(step=1, cap=3, answers=[_answer(a)])
    result, audit = await _step(db, w, conversation, chain, router=router, seen=seen)

    # The router was offered b and c (not a), with `route` and `done`.
    assert sorted(router.enum) == sorted([str(b.id), str(c.id)])
    assert router.output_tools == ["done", "route"]
    assert "plan the launch and cost it" in router.last_request
    assert "alpha says hi" in router.last_request and a.name in router.last_request
    # b answered as its own run, with the request, a's answer and one instruction.
    assert result.persona_id == b.id and result.response == "beta says hi"
    history_text = " ".join(
        str(p.content)
        for m in seen[0]
        if isinstance(m, ModelRequest | ModelResponse)
        for p in m.parts
        if hasattr(p, "content")
    )
    assert "plan the launch and cost it" in history_text
    assert f"[{a.name}]\nalpha says hi" in history_text
    assert "already been answered in part by" in history_text
    # c is still unused, the cap (3) is not reached: another step may follow.
    assert result.chain_more is True
    routed = [
        e
        for e in await _trace_events(db, audit)
        if e.event_type == TraceEventType.GROUP_ROUTED.value
    ]
    assert routed[0].payload["reason"] == "chained"
    assert routed[0].payload["chain_step"] == 1
    assert routed[0].payload["persona_id"] == str(b.id)


@pytest.mark.asyncio
async def test_the_last_unused_persona_and_the_cap_end_the_chain(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    # b is the last unused persona: no further step.
    result, _ = await _step(
        db, w, conversation, ChainRun(step=1, cap=3, answers=[_answer(a)]), router=_NextRouter(b.id)
    )
    assert result.persona_id == b.id and result.chain_more is False

    # The admin's cap of 2 is reached by the second persona even with a third available.
    (a2, b2, c2), conversation2 = await _two_personas(db, w, third=True)
    result, _ = await _step(
        db,
        w,
        conversation2,
        ChainRun(step=1, cap=2, answers=[_answer(a2)]),
        router=_NextRouter(b2.id),
    )
    assert result.persona_id == b2.id and result.chain_more is False


@pytest.mark.asyncio
async def test_the_router_saying_done_ends_the_turn_without_an_answer(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    seen: list = []
    result, audit = await _step(
        db,
        w,
        conversation,
        ChainRun(step=1, cap=3, answers=[_answer(a)]),
        router=_NextRouter(None),
        seen=seen,
    )
    assert result.chain_done is True and result.chain_more is False
    assert seen == []  # no persona ran
    types = [e.event_type for e in await _trace_events(db, audit)]
    assert TraceEventType.GROUP_ROUTED.value not in types


@pytest.mark.asyncio
async def test_a_persona_disconnected_while_the_router_ran_does_not_run(db):
    from backend.tests.integration.test_persona_routing import _disconnect

    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    router = _NextRouter(b.id)
    seen: list = []

    async def _supervisor_resolve(model_id, _db):
        await _disconnect(db, w.user.id, b.id)
        return router.model()

    async def _persona_resolve(model_id, _db):
        seen.append(1)
        return FunctionModel(_one_shot(None))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_supervisor_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona_resolve),
    ):
        audit = uuid.uuid4()
        result = await _run(
            db,
            w,
            conversation.id,
            audit_event_id=audit,
            chain_cap=3,
            chain=ChainRun(step=1, cap=3, answers=[_answer(a)]),
            prompt_sequence=1,
        )
    assert result.chain_done is True
    assert seen == []
    types = [e.event_type for e in await _trace_events(db, audit)]
    assert TraceEventType.RBAC_DENIED.value in types


@pytest.mark.asyncio
async def test_a_retry_runs_the_persona_the_failed_step_had_routed_to_without_the_router(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    chain = ChainRun(step=1, cap=3, answers=[_answer(a)], forced_persona_id=b.id)
    result, audit = await _step(db, w, conversation, chain, router=None)
    assert result.persona_id == b.id
    routed = [
        e
        for e in await _trace_events(db, audit)
        if e.event_type == TraceEventType.GROUP_ROUTED.value
    ]
    assert routed[0].payload["reason"] == "chained"


@pytest.mark.asyncio
async def test_a_retried_step_whose_persona_left_asks_the_router_again(db):
    from backend.tests.integration.test_persona_routing import _disconnect

    w = await _world(db)
    (a, b, c), conversation = await _two_personas(db, w, third=True)
    await _disconnect(db, w.user.id, b.id)
    router = _NextRouter(c.id)
    chain = ChainRun(step=1, cap=3, answers=[_answer(a)], forced_persona_id=b.id)
    result, _ = await _step(db, w, conversation, chain, router=router)
    assert router.calls == 1 and router.enum == [str(c.id)]
    assert result.persona_id == c.id


@pytest.mark.asyncio
async def test_an_invoked_skill_never_chains(db):
    from backend.tests.integration.test_persona_routing import _make_skill

    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    skill = await _make_skill(db, a, w.server, f"skill-{uuid.uuid4().hex[:6]}", tool="t_alpha")

    async def _persona(model_id, _db):
        return FunctionModel(_one_shot(None, answer="skill answer"))

    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona),
    ):
        result = await _run(db, w, conversation.id, chain_cap=3, skill_id=skill.id)
    assert result.persona_id == a.id and result.chain_more is False


@pytest.mark.asyncio
async def test_each_persona_is_held_to_its_own_tool_call_limits_when_chained(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    a.tool_call_hard_limit = 40
    b.tool_call_hard_limit = 7
    await db.flush()
    limits: list = []

    from backend.agents import supervisor as sup_module

    real = sup_module.effective_tool_call_limits

    def _spy(items):
        listed = list(items)
        limits.append([i.hard for i in listed])
        return real(listed)

    async def _persona(model_id, _db):
        return FunctionModel(_one_shot(None, answer="answer"))

    with (
        patch("backend.agents.supervisor.effective_tool_call_limits", side_effect=_spy),
        patch("backend.agents.supervisor.resolve_model", side_effect=lambda *_a: None),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona),
    ):
        # A chained step: the persona's own limit.
        await _step_without_router_patch(db, w, conversation, b, a)
        # Chaining off: the lowest across the selection, as it always was.
        router = _RoutingCapture(a.id)

        async def _sup(model_id, _db):
            return router.model()

        with patch("backend.agents.supervisor.resolve_model", side_effect=_sup):
            await _run(db, w, conversation.id, chain_cap=1)
    assert limits[0] == [7]
    assert sorted(limits[1]) == [7, 40]


async def _step_without_router_patch(db, w, conversation, persona, earlier):
    chain = ChainRun(step=1, cap=3, answers=[_answer(earlier)], forced_persona_id=persona.id)
    return await _run(
        db, w, conversation.id, chain_cap=3, chain=chain, prompt_sequence=1, message="go"
    )


async def _single_persona_run(db, w, persona, conversation, chain):
    """One selected persona answering with *chain* given: what its model is sent, and the
    tool-call limits its run is held to."""
    seen: list = []
    limits: list = []
    from backend.agents import supervisor as sup_module

    real = sup_module.effective_tool_call_limits

    def _spy(items):
        listed = list(items)
        limits.append(sorted(i.hard or 0 for i in listed))
        return real(listed)

    async def _persona_resolve(model_id, _db):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            seen.append(messages)
            return ModelResponse(parts=[TextPart(content="solo answer")])

        return FunctionModel(fn)

    with (
        patch("backend.agents.supervisor.effective_tool_call_limits", side_effect=_spy),
        patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
        patch("backend.agents.groups.base.resolve_model", side_effect=_persona_resolve),
    ):
        result = await _run(
            db,
            w,
            conversation.id,
            chain_cap=3,
            chain=chain,
            prompt_sequence=1,
            message="what is my balance?",
        )
    return result, seen, limits


@pytest.mark.asyncio
async def test_a_later_step_on_a_selection_that_stopped_being_chainable_ends_quietly(db):
    """The chat layer and the Supervisor each read the selection: when the first saw two
    personas and the second sees one (a persona disconnected in between), the step is closed -
    never run as an answer to the whole request, and no model is called."""
    from backend.agents.chain import CHAIN_DONE_SUMMARY

    w = await _world(db)
    persona = await _make_persona(db, w.model.id, f"solo-{uuid.uuid4().hex[:6]}")
    await connect(db, w.user.id, persona.id)
    await db.flush()
    conversation = await conversation_selecting(db, w.user.id, persona.id)

    plain, _seen, _limits = await _single_persona_run(db, w, persona, conversation, chain=None)
    assert plain.response == "solo answer" and plain.chain_done is False

    for closing in (False, True):
        stale = ChainRun(step=1, cap=3, answers=[_answer(persona)], closing=closing)
        with (
            patch("backend.agents.supervisor.resolve_model", side_effect=_forbidden_supervisor),
            patch("backend.agents.groups.base.resolve_model", side_effect=_forbidden_supervisor),
        ):
            again = await _run(
                db,
                w,
                conversation.id,
                chain_cap=3,
                chain=stale,
                prompt_sequence=1,
                message="what is my balance?",
            )
        assert again.chain_done is True and again.response == CHAIN_DONE_SUMMARY


def _texts(messages) -> list[str]:
    return [
        str(p.content)
        for m in messages
        if isinstance(m, ModelRequest | ModelResponse)
        for p in m.parts
        if hasattr(p, "content")
    ]


@pytest.mark.asyncio
async def test_the_policy_guard_screens_a_retried_step_but_not_a_fresh_one(db):
    from unittest.mock import AsyncMock

    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    for fresh, screened in ((True, 0), (False, 1)):
        policy = AsyncMock(return_value=None)
        with patch("backend.agents.supervisor.resolve_effective_policy", policy):
            await _step(
                db,
                w,
                conversation,
                ChainRun(
                    step=1,
                    cap=3,
                    answers=[_answer(a)],
                    forced_persona_id=b.id,
                    fresh=fresh,
                ),
                router=None,
            )
        assert policy.await_count == screened, f"fresh={fresh}"


@pytest.mark.asyncio
async def test_the_supervisor_reports_the_persona_it_picked_for_the_steps_own_writers(db):
    w = await _world(db)
    (a, b), conversation = await _two_personas(db, w)
    chain = ChainRun(step=1, cap=3, answers=[_answer(a)], forced_persona_id=b.id)
    await _step(db, w, conversation, chain, router=None)
    assert chain.picked_persona_id == b.id


@pytest.mark.asyncio
async def test_the_empty_reply_that_closes_a_step_never_reaches_the_model_history(db):
    from backend.agents._history import to_pydantic_ai_history
    from backend.db.models.identity import User
    from backend.services._conversations_persistence import (
        create_conversation,
        load_history_for_llm,
        persist_assistant_message,
        persist_user_message,
    )

    user = User(
        email=f"u-{uuid.uuid4()}@test.com",
        display_name="U",
        sso_subject=f"s-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    conv = await create_conversation(db, user.id, title="Chained")
    await persist_user_message(db, conv, "plan it and cost it")
    await persist_assistant_message(db, conv, "the plan")
    await persist_assistant_message(db, conv, "", chain_step=1)  # a step the router ended
    await persist_user_message(db, conv, "and tomorrow?")
    await db.commit()

    history = await load_history_for_llm(db, conv.id, user.id)
    assert [(m["role"], m["content"]) for m in history] == [
        ("user", "plan it and cost it"),
        ("assistant", "the plan"),
        ("user", "and tomorrow?"),
    ]
    for message in to_pydantic_ai_history(history):
        for part in message.parts:
            assert str(getattr(part, "content", "x")).strip() != ""
