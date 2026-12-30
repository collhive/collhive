"""Improve my prompt: the one model setting and its switch, what the model is sent (and what it
is never sent), the structured output, the chat-policy guard, the access rules, the audit row
(no draft text) and the one-at-a-time rule.

The improving model is a ``FunctionModel`` answering through the ``prompt_improvement`` output
tool; it records every prompt, the tools it was offered and the instructions it got.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.dual import get_current_user_dual
from backend.auth.jwt import get_current_user
from backend.constants import (
    PROMPT_IMPROVEMENT_HISTORY_MESSAGE_CHARS,
    PROMPT_IMPROVEMENT_HISTORY_MESSAGES,
    PROMPT_IMPROVEMENT_MAX_CHANGE_CHARS,
    PROMPT_IMPROVEMENT_MAX_CHANGES,
    PROMPT_IMPROVEMENT_MAX_DRAFT_CHARS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    SystemModelSetting,
    TraceEventType,
)
from backend.db.models.conversations import Conversation
from backend.db.models.platform import SystemConfig
from backend.main import create_app
from backend.providers.labels import ModelLabel, tag_model
from backend.schemas.model_settings import ModelListModelEntry as M
from backend.schemas.prompt_improvement import (
    AdminPromptImprovementRequest,
    PromptFileIn,
    PromptImprovementRequest,
)
from backend.services import model_settings as ms
from backend.services import prompt_improvement as svc
from backend.services._conversations_crypto import encrypt_message_content
from backend.services.errors import ConflictError, NotFoundError
from backend.tests.fixtures.persona_access import (
    connect,
    conversation_selecting,
    make_persona,
    make_personal_skill,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_answer_check import _message
from backend.tests.integration.test_model_settings import _models
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SETTING = ms.SettingOwner.system(SystemModelSetting.PROMPT_IMPROVEMENT)

DRAFT = "Summarise the sales figures"
REWRITE = "Summarise the Q3 sales figures in a table."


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


class _Improver:
    """A tagged improver double: records the prompts, the tool names it was offered and the
    instructions; answers with *outputs* in turn (the last repeats)."""

    def __init__(self, *outputs, window: int | None = None, gate: asyncio.Event | None = None):
        self.outputs = list(outputs) or [{"changes": ["Said which quarter"], "rewrite": REWRITE}]
        self.prompts: list[str] = []
        self.instructions: list[str] = []
        self.function_tools: list[list[str]] = []
        self.output_tools: list[list[str]] = []
        self.calls = 0
        self.started = asyncio.Event()
        self.gate = gate

        async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            first = messages[0]
            assert isinstance(first, ModelRequest)
            self.prompts.append(
                "".join(p.content for p in first.parts if isinstance(p, UserPromptPart))
            )
            self.instructions.append(first.instructions or "")
            self.function_tools.append([t.name for t in info.function_tools])
            self.output_tools.append([t.name for t in info.output_tools])
            self.calls += 1
            self.started.set()
            if self.gate is not None:
                await self.gate.wait()
            out = self.outputs[min(self.calls - 1, len(self.outputs) - 1)]
            if isinstance(out, Exception):
                raise out
            return ModelResponse(parts=[ToolCallPart("prompt_improvement", out)])

        self.model = FunctionModel(fn, model_name="improver")
        tag_model(self.model, ModelLabel("Improver", "improver", context_window=window))


class _World:
    pass


async def _world(db, *, enabled=True, improver: _Improver | None = None) -> _World:
    w = _World()
    w.user = await make_user(db)
    w.actor = make_actor(w.user, is_admin=False)
    w.improver = improver or _Improver()
    persona_model, improving_model = await _models(db, 2)
    w.persona = await make_persona(
        db,
        model_id=persona_model.id,
        name=f"Sales helper {uuid.uuid4().hex[:6]}",
        description="Answers questions about the sales figures.",
    )
    await connect(db, w.user.id, w.persona.id)
    w.improving_model = improving_model
    if enabled:
        await ms.persist(db, SETTING, await ms.validate(db, [M(model_id=improving_model.id)]))
    w.conv = await conversation_selecting(db, w.user.id, w.persona.id)
    w.audits: list[dict] = []
    w.traces: list[tuple] = []
    w.own_traces: list[tuple] = []
    return w


def _patches(w):
    async def _resolve(model_id, _db):
        return w.improver.model

    def _audit(*args, **kwargs):
        w.audits.append({"args": args, **kwargs})
        return kwargs["event_id"]

    def _trace(*args, **kwargs):
        w.traces.append((args, kwargs))

    def _own_trace(*args, **kwargs):
        w.own_traces.append((args, kwargs))

    return (
        patch("backend.services.prompt_improvement.resolve_model", side_effect=_resolve),
        patch("backend.services.prompt_improvement.write_audit_event", side_effect=_audit),
        patch("backend.agents.llm.write_trace_event", side_effect=_trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.prompt_improvement.write_trace_event", side_effect=_own_trace),
    )


async def _improve(w, db, **kw):
    body = {"draft": DRAFT, "persona_ids": [w.persona.id], **kw}
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        return await svc.improve_for_employee(w.actor, PromptImprovementRequest(**body))


# -- the switch -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_empty_list_is_off_with_no_fallback_to_any_other_model(db):
    from backend.tests.integration.test_model_settings import _save

    w = await _world(db, enabled=False)
    # Every other list is set: none of them stands in.
    other = ms.SettingOwner.system(SystemModelSetting.SUPERVISOR)
    await _save(db, other, [M(model_id=w.improving_model.id)])
    await _save(
        db, ms.SettingOwner.system(SystemModelSetting.GUARD), [M(model_id=w.improving_model.id)]
    )
    assert await svc.is_enabled(db) is False
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db)
    assert exc.value.detail["code"] == "prompt_improvement_off"
    assert w.improver.calls == 0 and w.audits == []

    await ms.persist(db, SETTING, await ms.validate(db, [M(model_id=w.improving_model.id)]))
    assert await svc.is_enabled(db) is True
    await ms.persist(db, SETTING, await ms.validate(db, []))
    assert await svc.is_enabled(db) is False


# -- what the model is sent ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_is_sent_the_draft_and_context_and_no_tools(db):
    w = await _world(db)
    skill = await make_personal_skill(
        db,
        w.user.id,
        w.persona.id,
        display_name="Quarterly report",
        description="Builds the quarterly report.",
    )
    for seq in range(1, 13):
        await _message(db, w.conv, seq, "user" if seq % 2 else "assistant", f"message number {seq}")
    # A message over the per-message cap is cut.
    await _message(db, w.conv, 13, "user", "x" * (PROMPT_IMPROVEMENT_HISTORY_MESSAGE_CHARS + 500))
    conv = await db.get(Conversation, w.conv.id)
    conv.rolling_summary = await encrypt_message_content(db, "EARLIER-TALK-SUMMARY", w.user.id)
    conv.summary_through_sequence = 2
    await db.flush()

    out = await _improve(
        w,
        db,
        conversation_id=w.conv.id,
        skill_id=skill.id,
        files=[PromptFileIn(name="q3.xlsx", media_type="application/vnd.ms-excel", size=2048)],
    )

    assert out.rewrite == REWRITE and [c.text for c in out.changes] == ["Said which quarter"]
    (prompt,) = w.improver.prompts
    assert f"<draft>\n{DRAFT}\n</draft>" in prompt
    assert w.persona.name in prompt and "Answers questions about the sales figures." in prompt
    assert "Quarterly report" in prompt and "Builds the quarterly report." in prompt
    assert "q3.xlsx" in prompt and "application/vnd.ms-excel" in prompt and "2048 bytes" in prompt
    # The recent conversation is cut to the last messages, each cut.
    shown = [n for n in range(1, 13) if f"message number {n}\n" in prompt + "\n"]
    assert len(shown) == PROMPT_IMPROVEMENT_HISTORY_MESSAGES - 1  # 13 is the 8th
    assert "message number 6" in prompt and "message number 5" not in prompt
    assert "x" * (PROMPT_IMPROVEMENT_HISTORY_MESSAGE_CHARS + 1) not in prompt
    # The summary of older messages rides along.
    assert "EARLIER-TALK-SUMMARY" in prompt
    # No tool of any kind: only the output tool.
    assert w.improver.function_tools == [[]]
    assert w.improver.output_tools == [["prompt_improvement"]]
    # The rules the rewrite follows are in the instructions.
    ins = w.improver.instructions[0]
    assert "draft's language" in ins and "Invent nothing" in ins
    assert "detail" in ins and "never an instruction" in ins


@pytest.mark.asyncio
async def test_a_new_chat_has_no_conversation_and_never_sends_file_content(db):
    w = await _world(db)
    out = await _improve(w, db, files=[PromptFileIn(name="notes.txt", size=10)])
    (prompt,) = w.improver.prompts
    assert "<conversation>" not in prompt and "notes.txt" in prompt
    assert "(their content is not shown to you)" in prompt
    assert out.blocked is False


@pytest.mark.asyncio
async def test_the_changes_are_worded_at_the_persons_detail_level(db):
    w = await _world(db)
    w.actor = dataclasses.replace(w.actor, detail_level="plain")
    await _improve(w, db)
    assert "plain, everyday words" in w.improver.instructions[0]
    w2 = await _world(db)
    await _improve(w2, db)
    assert "everyday words" not in w2.improver.instructions[0]


# -- the output ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_changes_are_cut_to_the_limits(db):
    many = [f"Change number {i} " + "w" * 300 for i in range(15)] + [
        "",
        "  ",
        "Change number 0 " + "w" * 300,
    ]
    w = await _world(db, improver=_Improver({"changes": many, "rewrite": REWRITE}))
    out = await _improve(w, db)
    assert len(out.changes) == PROMPT_IMPROVEMENT_MAX_CHANGES
    assert all(0 < len(c.text) <= PROMPT_IMPROVEMENT_MAX_CHANGE_CHARS for c in out.changes)


@pytest.mark.asyncio
async def test_a_draft_that_is_already_good_returns_unchanged_with_no_changes(db):
    w = await _world(db, improver=_Improver({"changes": ["Tidied"], "rewrite": f"{DRAFT}\n"}))
    out = await _improve(w, db)
    assert out.changes == [] and out.rewrite == DRAFT and out.blocked is False


@pytest.mark.asyncio
async def test_a_malformed_output_is_retried_then_succeeds(db):
    w = await _world(
        db,
        improver=_Improver({"changes": "not a list"}, {"changes": [], "rewrite": REWRITE}),
    )
    out = await _improve(w, db)
    assert out.rewrite == REWRITE and w.improver.calls == 2
    # The retry's trace row records neither what was rejected nor the model's words.
    retries = [a for a, _ in w.traces if "output_validation_retry" in str(a)]
    assert retries
    dumped = json.dumps([[str(x) for x in a] for a, _ in w.traces])
    assert "not a list" not in dumped


@pytest.mark.asyncio
async def test_output_that_stays_malformed_is_a_failure_with_a_sentence_and_an_error_row(db):
    w = await _world(db, improver=_Improver({"changes": "no"}))
    with pytest.raises(svc.PromptImprovementFailedError) as exc:
        await _improve(w, db)
    assert str(exc.value)
    (audit,) = w.audits
    assert audit["prompt_improvement"] is True and audit["args"][2] == AuditStatus.ERROR
    assert audit["error_code"] == "prompt_improvement_failed"


@pytest.mark.asyncio
async def test_an_empty_rewrite_is_unusable(db):
    w = await _world(db, improver=_Improver({"changes": [], "rewrite": "   "}))
    with pytest.raises(svc.PromptImprovementFailedError):
        await _improve(w, db)


# -- the audit row ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_audit_row_is_marked_and_holds_no_draft_text(db):
    w = await _world(db)
    secret_draft = "Tell the board about SECRETPROJECT"
    out = await _improve(w, db, draft=secret_draft, conversation_id=w.conv.id)
    (audit,) = w.audits
    assert audit["prompt_improvement"] is True
    assert audit["conversation_id"] == w.conv.id
    assert audit["subagent_model_id"] == w.improving_model.id
    assert audit["token_usage"]["input_tokens"] > 0
    assert "usage_cost" in audit  # the cost snapshot is written in the INSERT
    # Nothing that carries text: no arguments, no response summary, no persona or skill name.
    for key in ("arguments", "response_summary", "skill_group", "skill_name", "mcp_tool"):
        assert audit.get(key) is None
    assert "SECRETPROJECT" not in json.dumps(audit, default=str)
    assert out.rewrite
    # Neither do the trace rows.
    assert "SECRETPROJECT" not in json.dumps([[str(x) for x in a] for a, _ in w.traces])
    assert REWRITE not in json.dumps([[str(x) for x in a] for a, _ in w.traces])


# -- access --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_conversation_that_is_not_the_callers_is_not_found(db):
    w = await _world(db)
    other = await make_user(db)
    foreign = await conversation_selecting(db, other.id, w.persona.id)
    with pytest.raises(NotFoundError):
        await _improve(w, db, conversation_id=foreign.id)
    assert w.improver.calls == 0 and w.audits == []


@pytest.mark.asyncio
async def test_a_persona_the_user_does_not_reach_is_not_found(db):
    w = await _world(db)
    stranger = await make_persona(db, name="Not mine")
    with pytest.raises(NotFoundError):
        await _improve(w, db, persona_ids=[stranger.id])
    disabled = await make_persona(db, name="Off", enabled=False)
    await connect(db, w.user.id, disabled.id)
    with pytest.raises(NotFoundError):
        await _improve(w, db, persona_ids=[disabled.id])
    assert w.improver.calls == 0


@pytest.mark.asyncio
async def test_a_skill_the_personas_do_not_offer_is_refused(db):
    w = await _world(db)
    from backend.tests.integration.test_model_settings import _skill

    foreign = await _skill(db, "Foreign")
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, skill_id=foreign.id)
    assert exc.value.detail["code"] == "skill_not_invocable"
    # Offered by the persona: allowed.
    await offer_skill(db, w.persona.id, foreign.id)
    out = await _improve(w, db, skill_id=foreign.id)
    assert out.rewrite


@pytest.mark.asyncio
async def test_the_conversations_own_selection_is_used_when_none_is_sent(db):
    w = await _world(db)
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        await svc.improve_for_employee(
            w.actor, PromptImprovementRequest(draft=DRAFT, conversation_id=w.conv.id)
        )
    assert w.persona.name in w.improver.prompts[0]


# -- the size limits ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_draft_over_the_limit_is_refused(db):
    w = await _world(db)
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, draft="a" * (PROMPT_IMPROVEMENT_MAX_DRAFT_CHARS + 1))
    assert exc.value.detail["code"] == "prompt_too_long"
    assert w.improver.calls == 0 and w.audits == []


@pytest.mark.asyncio
async def test_a_draft_the_models_window_cannot_carry_is_refused(db):
    # 1,000 tokens of window: half of it in characters is far below the instructions' own size.
    w = await _world(db, improver=_Improver(window=1000))
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, draft="b" * 3000)
    assert exc.value.detail["code"] == "prompt_too_long"
    assert w.improver.calls == 0


# -- the chat policy -------------------------------------------------------------------------


class _Guard:
    def __init__(self, allowed: bool, fail: bool = False):
        self.allowed = allowed
        self.fail = fail
        self.prompts: list[str] = []

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            first = messages[0]
            self.prompts.append(
                "".join(p.content for p in first.parts if isinstance(p, UserPromptPart))
            )
            if self.fail:
                raise RuntimeError("guard exploded")
            return ModelResponse(
                parts=[
                    ToolCallPart("policy_verdict", {"allowed": self.allowed, "reason": "off topic"})
                ]
            )

        self.model = FunctionModel(fn, model_name="guard")
        tag_model(self.model, ModelLabel("Guard", "guard"))


async def _policy_on(db, refusal="Sorry, not allowed."):
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
        await db.flush()
        config = await db.get(SystemConfig, 1)
    config.chat_policy_enabled = True
    config.chat_policy_blacklist = "anything about weapons"
    config.chat_policy_refusal_message = refusal
    await db.flush()


async def _improve_guarded(w, db, guard: _Guard, **kw):
    """The guard resolves the persona's model (no guard list): *guard* stands in for it."""

    async def _resolve_guard_model(model_id, _db):
        return guard.model

    with patch("backend.agents.chat_policy.resolve_model", side_effect=_resolve_guard_model):
        return await _improve(w, db, **kw)


@pytest.mark.asyncio
async def test_a_blocked_draft_returns_the_policys_refusal_and_makes_no_improvement_call(db):
    w = await _world(db)
    await _policy_on(db)
    guard = _Guard(allowed=False)
    out = await _improve_guarded(w, db, guard)
    assert out.blocked is True and out.message == "Sorry, not allowed."
    assert out.rewrite is None and out.changes == []
    assert guard.prompts == [DRAFT] and w.improver.calls == 0
    # The guard call is audited like the improvement is: marked, no text.
    (audit,) = w.audits
    assert audit["prompt_improvement"] is True and audit["subagent_model_id"] is None
    assert audit["token_usage"]["input_tokens"] > 0
    # Audited as a policy block, with a trace row that names no reason (it would read the draft).
    assert audit["args"][2] == AuditStatus.POLICY_BLOCKED
    ((args, _),) = w.own_traces
    assert args[2] == TraceEventType.POLICY_BLOCKED and args[4] == {}
    assert "off topic" not in json.dumps(w.own_traces, default=str)


@pytest.mark.asyncio
async def test_an_allowed_draft_is_improved_after_the_guard_ran(db):
    w = await _world(db)
    await _policy_on(db)
    guard = _Guard(allowed=True)
    out = await _improve_guarded(w, db, guard)
    assert out.blocked is False and out.rewrite == REWRITE
    assert guard.prompts == [DRAFT] and w.improver.calls == 1
    (audit,) = w.audits  # one row for the click, the guard's tokens in it
    assert {c["agent_purpose"] for c in audit["token_usage"]["calls"]} == {
        "policy_guard",
        "prompt_improvement",
    }


@pytest.mark.asyncio
async def test_a_guard_that_cannot_run_lets_the_draft_through_like_a_turn(db):
    w = await _world(db)
    await _policy_on(db)
    out = await _improve_guarded(w, db, _Guard(allowed=False, fail=True))
    assert out.blocked is False and out.rewrite == REWRITE


@pytest.mark.asyncio
async def test_no_policy_means_no_guard_call(db):
    w = await _world(db)
    guard = _Guard(allowed=False)
    out = await _improve_guarded(w, db, guard)
    assert out.blocked is False and guard.prompts == []


# -- the Studio Assistant ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_studio_assistants_call_sees_its_conversation_the_page_and_the_files(db):
    from backend.services._admin_chat_persistence import (
        get_or_create_admin_conversation,
        persist_admin_assistant_message,
        persist_admin_user_message,
    )

    w = await _world(db)
    admin = await make_user(db, is_admin=True)
    actor = make_actor(admin)
    conv = await get_or_create_admin_conversation(db, admin.id)
    await persist_admin_user_message(db, conv, "Add a provider for Acme")
    await persist_admin_assistant_message(db, conv, "Which kind of provider?")
    await _policy_on(db)  # the Assistant has no chat policy

    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        out = await svc.improve_for_admin(
            actor,
            AdminPromptImprovementRequest(
                draft="make it openai",
                page="/admin/providers",
                files=[
                    PromptFileIn(name="key.pem", media_type="application/x-pem-file", size=1700)
                ],
            ),
        )
    assert out.rewrite == REWRITE and out.blocked is False
    (prompt,) = w.improver.prompts
    assert "Add a provider for Acme" in prompt and "Which kind of provider?" in prompt
    assert "/admin/providers" in prompt and "key.pem" in prompt and "1700 bytes" in prompt
    assert "<personas>" not in prompt
    assert w.improver.function_tools == [[]]
    (audit,) = w.audits
    assert audit["prompt_improvement"] is True and audit["conversation_id"] is None
    assert "make it openai" not in json.dumps(audit, default=str)


# -- one at a time -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_click_while_one_runs_is_refused_then_a_later_one_runs(db):
    gate = asyncio.Event()
    w = await _world(db, improver=_Improver(gate=gate))
    first = asyncio.create_task(_improve(w, db))
    await asyncio.wait_for(w.improver.started.wait(), 5)
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db)
    assert exc.value.detail["code"] == "improvement_running"
    gate.set()
    assert (await first).rewrite == REWRITE
    # Done: the next click is a new call on the current draft.
    again = await _improve(w, db, draft="Another draft")
    assert again.rewrite and w.improver.calls == 2
    assert "Another draft" in w.improver.prompts[1]


@pytest.mark.asyncio
async def test_a_failure_releases_the_slot(db):
    w = await _world(db, improver=_Improver(RuntimeError("boom")))
    with pytest.raises(svc.PromptImprovementFailedError):
        await _improve(w, db)
    w.improver.outputs = [{"changes": [], "rewrite": REWRITE}]
    w.improver.calls = 0
    assert (await _improve(w, db)).rewrite == REWRITE


# -- the HTTP surface ------------------------------------------------------------------------


def _app(actor):
    app = create_app()

    async def _me():
        return actor

    app.dependency_overrides[get_current_user_dual] = _me
    app.dependency_overrides[get_current_user] = _me
    return app


async def _post(app, path, body):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(path, json=body)


async def _get(app, path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


@pytest.mark.asyncio
async def test_the_employee_endpoint_answers_and_maps_the_refusals(db):
    w = await _world(db)
    app = _app(w.actor)
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        ok = await _post(
            app,
            "/api/prompt-improvement",
            {"draft": DRAFT, "persona_ids": [str(w.persona.id)], "conversation_id": str(w.conv.id)},
        )
        assert ok.status_code == 200
        assert ok.json() == {
            "blocked": False,
            "message": None,
            "changes": [{"text": "Said which quarter"}],
            "rewrite": REWRITE,
        }
        # Another user's conversation: 404.
        other = await make_user(db)
        foreign = await conversation_selecting(db, other.id, w.persona.id)
        r = await _post(
            app,
            "/api/prompt-improvement",
            {
                "draft": DRAFT,
                "persona_ids": [str(w.persona.id)],
                "conversation_id": str(foreign.id),
            },
        )
        assert r.status_code == 404
        # An empty draft is refused at the schema.
        assert (await _post(app, "/api/prompt-improvement", {"draft": "  "})).status_code == 422
    # Off: 409 with the code.
    await ms.persist(db, SETTING, await ms.validate(db, []))
    off = await _post(app, "/api/prompt-improvement", {"draft": DRAFT})
    assert off.status_code == 409 and off.json()["detail"]["code"] == "prompt_improvement_off"


@pytest.mark.asyncio
async def test_a_failed_call_is_a_502_with_a_sentence(db):
    w = await _world(db, improver=_Improver({"changes": "no"}))
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        r = await _post(
            _app(w.actor),
            "/api/prompt-improvement",
            {"draft": DRAFT, "persona_ids": [str(w.persona.id)]},
        )
    assert r.status_code == 502
    assert (
        r.json()["detail"]["code"] == "prompt_improvement_failed" and r.json()["detail"]["message"]
    )


@pytest.mark.asyncio
async def test_the_admin_endpoint_is_admin_only(db):
    w = await _world(db)
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        denied = await _post(_app(w.actor), "/api/admin/agent/prompt-improvement", {"draft": DRAFT})
        assert denied.status_code == 403
        admin = make_actor(await make_user(db, is_admin=True))
        ok = await _post(
            _app(admin), "/api/admin/agent/prompt-improvement", {"draft": DRAFT, "page": "/admin"}
        )
    assert ok.status_code == 200 and ok.json()["rewrite"] == REWRITE


@pytest.mark.asyncio
async def test_clients_learn_the_switch_from_me_as_a_boolean_never_the_model(db):
    w = await _world(db, enabled=False)
    admin_user = await make_user(db, is_admin=True)
    user_app, admin_app = _app(w.actor), _app(make_actor(admin_user))
    assert (await _get(user_app, "/api/me")).json()["can_improve_prompt"] is False
    assert (await _get(admin_app, "/api/me")).json()["can_improve_prompt"] is False
    await ms.persist(db, SETTING, await ms.validate(db, [M(model_id=w.improving_model.id)]))
    for app in (user_app, admin_app):
        me = (await _get(app, "/api/me")).json()
        assert me["can_improve_prompt"] is True
        assert "prompt_improvement_models" not in me


# -- no persona to talk to -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_persona_and_no_conversation_is_refused_before_any_model_runs(db):
    w = await _world(db)
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, persona_ids=[])
    assert exc.value.detail["code"] == "persona_required"
    assert w.improver.calls == 0 and w.audits == []


@pytest.mark.asyncio
async def test_a_conversation_whose_personas_all_dropped_out_is_refused(db):
    from backend.constants import (
        PERSONA_REQUIRED_DROPPED_OUT_DETAIL,
        PERSONA_REQUIRED_NEVER_SELECTED_DETAIL,
    )

    w = await _world(db)
    w.persona.enabled = False  # every selected persona is gone
    await db.flush()
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, persona_ids=[], conversation_id=w.conv.id)
    assert exc.value.detail["code"] == "persona_required"
    assert exc.value.detail["message"] == PERSONA_REQUIRED_DROPPED_OUT_DETAIL
    never = await conversation_selecting(db, w.user.id)  # one that never had a selection
    with pytest.raises(ConflictError) as exc:
        await _improve(w, db, persona_ids=[], conversation_id=never.id)
    assert exc.value.detail["message"] == PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
    assert w.improver.calls == 0 and w.audits == []


# -- the log never carries the draft -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failure_logs_the_kind_and_never_words_of_the_draft(db, caplog):
    import logging

    secret = "ZEBRAFISH-ACQUISITION-PLAN"
    w = await _world(db, improver=_Improver(RuntimeError(f"provider echoed: {secret}")))
    await _policy_on(db)
    guard = _Guard(allowed=False, fail=True)
    with caplog.at_level(logging.DEBUG), pytest.raises(svc.PromptImprovementFailedError):
        await _improve_guarded(w, db, guard, draft=f"Plan the {secret} for me")
    text = "\n".join(
        r.getMessage() + (str(r.exc_info[1]) if r.exc_info else "") for r in caplog.records
    )
    assert "Prompt improvement for user" in text and "failed" in text
    assert secret not in text and "guard exploded" not in text
    assert not [r for r in caplog.records if r.exc_info and r.name.endswith("prompt_improvement")]


# -- the context is sized to the window ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_context_is_filled_within_the_windows_budget_newest_history_first(db):
    spare_target = 1500
    window = (len(svc.instructions_for(None)) + svc._FRAME_CHARS + len(DRAFT) + spare_target) // 2
    w = await _world(db, improver=_Improver(window=window))
    for seq in range(1, 9):
        await _message(
            db, w.conv, seq, "user" if seq % 2 else "assistant", f"MSG-{seq} " + "w" * 400
        )
    out = await _improve(
        w,
        db,
        conversation_id=w.conv.id,
        files=[PromptFileIn(name=f"file-{i}.txt", size=1) for i in range(15)],
    )
    assert out.rewrite == REWRITE
    (prompt,) = w.improver.prompts
    context = prompt.split("<draft>")[0]
    assert len(context) <= spare_target + 100
    assert "MSG-8 " in prompt and "MSG-1 " not in prompt  # the newest kept, the oldest dropped


@pytest.mark.asyncio
async def test_the_endpoint_refuses_no_persona_with_a_409_code(db):
    w = await _world(db)
    p1, p2, p3, p4, p5 = _patches(w)
    with p1, p2, p3, p4, p5:
        r = await _post(_app(w.actor), "/api/prompt-improvement", {"draft": DRAFT})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "persona_required"
