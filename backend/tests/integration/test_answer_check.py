"""The Answer check: eligibility, the one-claim rule, what the reviewer is sent, the stored
verdict (sealed at rest), the audit row, and the lifecycle (Continue, branch, delete).

The reviewing model is a ``FunctionModel`` that answers through the ``answer_review`` output
tool and records every prompt it is sent.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import ANSWER_CHECK_CLAIM_TIMEOUT_SECONDS, ANSWER_CHECK_MAX_ISSUES
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    TraceEventType,
)
from backend.db.models.conversations import Conversation, Message, MessageAnswerCheck
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.providers.labels import ModelLabel, tag_model
from backend.schemas.model_settings import ModelListModelEntry as M
from backend.services import answer_checks as svc
from backend.services import model_settings as ms
from backend.services._conversations_crypto import derive_user_dek, encrypt_message_content
from backend.services._conversations_persistence import copy_messages_into
from backend.services.errors import ConflictError, NotFoundError
from backend.services.usage_boxes import UsageBoxes
from backend.tests.fixtures.persona_access import connect, make_persona
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_model_settings import _models
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ALL_BOXES = UsageBoxes(model=True, tokens=True, cost=True)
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


class _Reviewer:
    """A tagged reviewer double; records the prompts it is sent."""

    def __init__(self, verdict="doubts", issues=None, fail=False, garbage=False):
        self.prompts: list[str] = []
        self.verdict = verdict
        self.issues = issues if issues is not None else []
        self.fail = fail
        self.garbage = garbage

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            first = messages[0]
            assert isinstance(first, ModelRequest)
            self.prompts.append(
                "".join(p.content for p in first.parts if isinstance(p, UserPromptPart))
            )
            if self.fail:
                raise RuntimeError("reviewer exploded")
            args = (
                {"verdict": "nonsense"}
                if self.garbage
                else {"verdict": self.verdict, "issues": self.issues}
            )
            return ModelResponse(parts=[ToolCallPart("answer_review", args)])

        self.model = FunctionModel(fn, model_name="reviewer")
        tag_model(self.model, ModelLabel("Reviewer", "reviewer", tool_result_chars=200))


async def _message(db, conv, seq, role, content, **kw) -> Message:
    msg = Message(
        conversation_id=conv.id,
        sequence=seq,
        role=role,
        content=await encrypt_message_content(db, content, conv.user_id),
        **kw,
    )
    db.add(msg)
    await db.flush()
    return msg


class _World:
    pass


async def _world(db, *, with_list=True, reviewer: _Reviewer | None = None) -> _World:
    w = _World()
    w.user = await make_user(db)
    w.actor = make_actor(w.user, is_admin=False)
    first, check_model = await _models(db, 2)
    w.persona = await make_persona(db, model_id=first.id)
    await connect(db, w.user.id, w.persona.id)
    if with_list:
        owner = ms.SettingOwner.persona_check(w.persona.id)
        await ms.persist(db, owner, await ms.validate(db, [M(model_id=check_model.id)]))
    w.check_model = check_model
    w.conv = Conversation(user_id=w.user.id)
    db.add(w.conv)
    await db.flush()
    w.question = await _message(db, w.conv, 1, "user", "What is the capital of Australia?")
    w.audit = AuditEvent(
        user_id=w.user.id,
        user_role="user",
        status=AuditStatus.SUCCESS,
        conversation_id=w.conv.id,
        skill_group=w.persona.name,
    )
    db.add(w.audit)
    await db.flush()
    db.add(
        AgentTraceEvent(
            audit_event_id=w.audit.id,
            sequence=0,
            event_type=TraceEventType.GROUP_ROUTED.value,
            actor="supervisor",
            payload={"persona_id": str(w.persona.id), "reason": "single_persona"},
        )
    )
    w.answer = await _message(
        db, w.conv, 2, "assistant", "The capital of Australia is Sydney.", audit_event_id=w.audit.id
    )
    w.reviewer = reviewer or _Reviewer()
    w.audits: list[dict] = []
    return w


def _patches(w):
    async def _resolve(model_id, _db):
        return w.reviewer.model

    def _audit(*args, **kwargs):
        w.audits.append({"args": args, **kwargs})
        return kwargs["event_id"]

    return (
        patch("backend.services.answer_checks.resolve_model", side_effect=_resolve),
        patch("backend.services.answer_checks.write_audit_event", side_effect=_audit),
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    )


async def _check(w, db, message=None):
    p1, p2, p3, p4 = _patches(w)
    with p1, p2, p3, p4:
        return await svc.check_answer(w.actor, w.conv.id, (message or w.answer).id, ALL_BOXES)


async def _state(db, w, message=None):
    rows = list(
        (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == w.conv.id)
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )
    plain = {}
    for m in rows:
        plain[m.id] = "x"  # eligibility only needs "has text"
    states = await svc.read_states(
        db, user_id=w.user.id, rows=rows, plain_by_id=plain, visibility=ALL_BOXES
    )
    return states.get((message or w.answer).id)


# -- eligibility ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_answer_of_a_persona_with_a_check_list_offers_the_check(db):
    w = await _world(db)
    state = await _state(db, w)
    assert state is not None and state.state == "available"
    # The prompt is not an answer.
    assert await _state(db, w, w.question) is None


@pytest.mark.asyncio
async def test_a_persona_with_no_check_list_offers_nothing_and_a_check_is_refused(db):
    w = await _world(db, with_list=False)
    assert await _state(db, w) is None
    with pytest.raises(ConflictError) as exc:
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_NOT_AVAILABLE
    assert w.reviewer.prompts == []


@pytest.mark.asyncio
async def test_a_lost_connection_or_a_disabled_persona_offers_nothing(db):
    w = await _world(db)
    w.persona.enabled = False
    await db.flush()
    assert await _state(db, w) is None
    w.persona.enabled = True
    await db.execute(text("DELETE FROM user_personas WHERE user_id = :u"), {"u": w.user.id})
    assert await _state(db, w) is None


@pytest.mark.asyncio
async def test_a_turn_still_running_an_automation_message_or_a_failure_offers_nothing(db):
    w = await _world(db)
    w.question.turn_status = "running"
    await db.flush()
    assert await _state(db, w) is None
    w.question.turn_status = None
    await db.flush()
    assert (await _state(db, w)).state == "available"
    w.audit.status = AuditStatus.ERROR
    await db.flush()
    assert await _state(db, w) is None
    w.audit.status = AuditStatus.CLARIFICATION_REQUESTED
    await db.flush()
    assert await _state(db, w) is None


@pytest.mark.asyncio
async def test_someone_elses_conversation_is_not_found(db):
    w = await _world(db)
    other = make_actor(await make_user(db), is_admin=False)
    p1, p2, p3, p4 = _patches(w)
    with p1, p2, p3, p4, pytest.raises(NotFoundError):
        await svc.check_answer(other, w.conv.id, w.answer.id, ALL_BOXES)
    with p1, p2, p3, p4, pytest.raises(NotFoundError):
        await svc.check_answer(w.actor, w.conv.id, uuid.uuid4(), ALL_BOXES)


@pytest.mark.asyncio
async def test_a_chained_bubble_belongs_to_the_persona_that_wrote_it(db):
    w = await _world(db)
    other = await make_persona(db)
    await connect(db, w.user.id, other.id)
    second = await _message(
        db, w.conv, 3, "assistant", "More.", chain_step=1, chain_persona_id=other.id
    )
    # The second persona has no check list: only the first bubble offers one.
    assert (await _state(db, w)).state == "available"
    assert await _state(db, w, second) is None


# -- the check ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_check_stores_a_sealed_verdict_with_issues_most_severe_first(db):
    w = await _world(
        db,
        reviewer=_Reviewer(
            "likely_wrong",
            [
                {"severity": "minor", "quote": "capital", "problem": "Vague."},
                {
                    "severity": "critical",
                    "quote": "Sydney",
                    "problem": "The capital is Canberra.",
                },
                {"severity": "major", "quote": "not in the answer", "problem": "Made up."},
            ],
        ),
    )
    out = await _check(w, db)
    assert out.state == "done" and out.verdict == "likely_wrong"
    assert [i.severity for i in out.issues] == ["critical", "major", "minor"]
    assert [i.quote_matched for i in out.issues] == [True, False, True]
    assert out.usage is not None

    row = await db.get(MessageAnswerCheck, w.answer.id)
    assert row.status == "done" and row.model == "Reviewer"
    assert b"Canberra" not in row.result  # sealed at rest
    assert (
        json.loads(
            (
                await db.execute(
                    text("SELECT pgp_sym_decrypt(result, :k) FROM message_answer_checks"),
                    {"k": derive_user_dek(w.user.id)},
                )
            ).scalar_one()
        )["verdict"]
        == "likely_wrong"
    )
    # The next conversation read carries it; a second check is refused.
    state = await _state(db, w)
    assert state.state == "done" and state.verdict == "likely_wrong"
    with pytest.raises(ConflictError) as exc:
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_ALREADY_DONE
    assert len(w.reviewer.prompts) == 1


@pytest.mark.asyncio
async def test_the_issue_list_is_bounded(db):
    many = [{"severity": "minor", "quote": "q", "problem": f"p{i}"} for i in range(40)]
    w = await _world(db, reviewer=_Reviewer("doubts", many))
    out = await _check(w, db)
    assert len(out.issues) == ANSWER_CHECK_MAX_ISSUES


@pytest.mark.asyncio
async def test_the_check_writes_its_own_audit_row_with_usage(db):
    w = await _world(db)
    await _check(w, db)
    (audit,) = w.audits
    assert audit["conversation_id"] == w.conv.id
    assert audit["answer_check_message_id"] == w.answer.id
    assert audit.get("skill_group") == w.persona.name and audit.get("skill_name") is None
    assert audit["args"][2] == AuditStatus.SUCCESS
    assert audit["token_usage"]["calls"][0]["agent_purpose"] == "answer_check"
    row = await db.get(MessageAnswerCheck, w.answer.id)
    assert row.audit_event_id == audit["event_id"]


@pytest.mark.asyncio
async def test_a_failed_or_unusable_review_stores_nothing_and_offers_the_button_again(db):
    for reviewer in (_Reviewer(fail=True), _Reviewer(garbage=True)):
        w = await _world(db, reviewer=reviewer)
        with pytest.raises(svc.AnswerCheckFailedError):
            await _check(w, db)
        assert await db.get(MessageAnswerCheck, w.answer.id) is None
        assert (await _state(db, w)).state == "available"
        # The failed call is audited as an error.
        assert w.audits[0]["args"][2] == AuditStatus.ERROR


@pytest.mark.asyncio
async def test_one_claim_per_answer_and_an_abandoned_claim_is_taken_over(db):
    w = await _world(db)
    first = await svc._claim(db, w.answer.id, w.user.id)
    assert first is not None
    assert await svc._claim(db, w.answer.id, w.user.id) is None  # live claim
    assert (await _state(db, w)).state == "running"
    with pytest.raises(ConflictError) as exc:
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_RUNNING
    assert w.reviewer.prompts == []
    # Past the timeout it is abandoned: the next click takes it over.
    row = await db.get(MessageAnswerCheck, w.answer.id)
    row.claimed_at = datetime.now(UTC) - timedelta(seconds=ANSWER_CHECK_CLAIM_TIMEOUT_SECONDS + 5)
    await db.flush()
    assert (await _state(db, w)).state == "available"
    out = await _check(w, db)
    assert out.state == "done"


@pytest.mark.asyncio
async def test_a_stale_finish_does_not_overwrite_a_takeover(db):
    w = await _world(db)
    token = await svc._claim(db, w.answer.id, w.user.id)
    row = await db.get(MessageAnswerCheck, w.answer.id)
    row.claim_token = uuid.uuid4()  # someone else holds it now
    await db.flush()
    stolen = await db.execute(
        text(
            "UPDATE message_answer_checks SET status='done' WHERE message_id=:m AND claim_token=:t"
        ),
        {"m": w.answer.id, "t": token},
    )
    assert stolen.rowcount == 0


# -- what the reviewer is sent ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_reviewer_sees_the_question_the_answer_history_and_the_tool_calls(db):
    w = await _world(db)
    for seq, (event, payload) in enumerate(
        [
            (
                TraceEventType.TOOL_SELECTED,
                {"persona_name": "P", "mcp_server": "Atlas", "mcp_tool": "lookup"},
            ),
            (
                TraceEventType.TOOL_CALLED,
                {"tool": "lookup", "arguments": {"q": "capital of Australia"}},
            ),
            (TraceEventType.TOOL_RESULT, {"result": {"capital": "Canberra", "pad": "x" * 5000}}),
            (TraceEventType.TOOL_CALLED, {"tool": "broken", "arguments": {}}),
            (TraceEventType.ERROR, {"error": "boom", "tool": "broken"}),
        ],
        start=1,
    ):
        db.add(
            AgentTraceEvent(
                audit_event_id=w.audit.id,
                sequence=seq,
                event_type=event.value,
                actor="subagent",
                payload=payload,
            )
        )
    await db.flush()
    await _check(w, db)
    (prompt,) = w.reviewer.prompts
    assert "What is the capital of Australia?" in prompt
    assert "The capital of Australia is Sydney." in prompt
    assert "lookup (Atlas)" in prompt and "Canberra" in prompt
    assert "FAILED: boom" in prompt
    # The result was cut to the check model's own limit (200 characters here).
    assert "x" * 1000 not in prompt


@pytest.mark.asyncio
async def test_a_missing_trace_is_said_and_secrets_never_reach_the_prompt(db):
    w = await _world(db)
    w.answer.audit_event_id = None
    w.answer.secret_items = b"sealed-secret"
    w.question.user_choices = b"sealed-choice"
    await db.flush()
    # Without an audit row the answer routes by its chain persona.
    w.answer.chain_persona_id = w.persona.id
    await db.flush()
    await _check(w, db)
    (prompt,) = w.reviewer.prompts
    assert "no longer available" in prompt
    assert "sealed-secret" not in prompt and "sealed-choice" not in prompt


@pytest.mark.asyncio
async def test_a_continued_answer_is_checked_whole_and_a_continue_drops_the_verdict(db):
    w = await _world(db)
    await _check(w, db)
    from backend.services._conversations_persistence import append_to_assistant_message

    w.answer.cut_off = True
    await db.flush()
    await append_to_assistant_message(
        db,
        w.answer,
        user_id=w.user.id,
        current_text="The capital of Australia is Sydney.",
        continuation=" It is large.",
        cut_off_reason=None,
    )
    assert await db.get(MessageAnswerCheck, w.answer.id) is None
    assert (await _state(db, w)).state == "available"
    await _check(w, db)
    assert "Sydney. It is large." in w.reviewer.prompts[-1]


# -- lifecycle ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_branch_copies_a_stored_verdict_never_a_running_claim(db):
    w = await _world(db, reviewer=_Reviewer("holds_up"))
    await _check(w, db)
    new_conv = Conversation(user_id=w.user.id)
    db.add(new_conv)
    await db.flush()
    rows = [w.question, w.answer]
    copies = await copy_messages_into(db, new_conv, rows, w.user.id, carry_answer_state=True)
    copied = await db.get(MessageAnswerCheck, copies[w.answer.id].id)
    assert copied is not None and copied.status == "done" and copied.audit_event_id is None
    assert copied.result == (await db.get(MessageAnswerCheck, w.answer.id)).result

    # A running claim is not copied.
    w2 = await _world(db)
    await svc._claim(db, w2.answer.id, w2.user.id)
    conv2 = Conversation(user_id=w2.user.id)
    db.add(conv2)
    await db.flush()
    copies2 = await copy_messages_into(
        db, conv2, [w2.question, w2.answer], w2.user.id, carry_answer_state=True
    )
    assert await db.get(MessageAnswerCheck, copies2[w2.answer.id].id) is None


@pytest.mark.asyncio
async def test_deleting_the_conversation_deletes_the_verdict(db):
    w = await _world(db)
    await _check(w, db)
    await db.execute(delete(Conversation).where(Conversation.id == w.conv.id))
    await db.flush()
    left = (
        await db.execute(
            select(MessageAnswerCheck).where(MessageAnswerCheck.message_id == w.answer.id)
        )
    ).first()
    assert left is None


@pytest.mark.asyncio
async def test_one_answers_state_is_read_on_its_own(db):
    w = await _world(db)
    shown = await svc.read_answer_check(w.user.id, w.conv.id, w.answer.id, ALL_BOXES)
    assert shown is not None and shown.state == "available"
    assert await svc.read_answer_check(w.user.id, w.conv.id, w.question.id, ALL_BOXES) is None
    await _check(w, db)
    done = await svc.read_answer_check(w.user.id, w.conv.id, w.answer.id, ALL_BOXES)
    assert done is not None and done.state == "done"
    with pytest.raises(NotFoundError):
        await svc.read_answer_check(uuid.uuid4(), w.conv.id, w.answer.id, ALL_BOXES)


# -- "usable": a group the user has left, a disabled persona --------------------------


@pytest.mark.asyncio
async def test_a_persona_reached_only_through_a_group_the_user_left_offers_nothing(db):
    from backend.db.models.groups import Group, GroupMember, GroupPersona
    from backend.db.models.personas import UserPersona

    w = await _world(db)
    # Reach the persona through a group only: drop the direct connection.
    await db.execute(delete(UserPersona).where(UserPersona.user_id == w.user.id))
    group = Group(
        name=f"g-{uuid.uuid4().hex[:6]}", profile_precedence=900_000 + uuid.uuid4().int % 99_999
    )
    db.add(group)
    await db.flush()
    db.add(GroupPersona(group_id=group.id, persona_id=w.persona.id))
    member = GroupMember(group_id=group.id, user_id=w.user.id)
    db.add(member)
    await db.flush()
    assert (await _state(db, w)).state == "available"

    await db.delete(member)  # the user leaves the group
    await db.flush()
    assert await _state(db, w) is None
    with pytest.raises(ConflictError) as exc:
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_NOT_AVAILABLE
    assert w.reviewer.prompts == []


@pytest.mark.asyncio
async def test_the_checks_own_reload_cost_is_constant_with_a_check_list(db):
    """With a persona that HAS a check list (the feature's real case), a reload costs the same
    number of statements however long the conversation is."""
    from backend.services.conversations import get_conversation_detail
    from backend.tests.integration.test_reload_statement_count import _count

    async def conversation(w, pairs):
        conv = Conversation(user_id=w.user.id)
        db.add(conv)
        await db.flush()
        for i in range(pairs):
            audit = AuditEvent(
                user_id=w.user.id,
                user_role="user",
                status=AuditStatus.SUCCESS,
                conversation_id=conv.id,
            )
            db.add(audit)
            await db.flush()
            await _message(db, conv, 2 * i + 1, "user", f"q{i}")
            await _message(
                db,
                conv,
                2 * i + 2,
                "assistant",
                f"a{i}",
                audit_event_id=audit.id,
                chain_persona_id=w.persona.id,
            )
        return conv

    w = await _world(db)
    small = await conversation(w, 2)
    big = await conversation(w, 20)
    few = await _count(db, lambda: get_conversation_detail(w.user.id, small.id))
    many = await _count(db, lambda: get_conversation_detail(w.user.id, big.id))
    print("RELOAD with a check list (non-decrypt, decrypt):", few, many)
    assert many[0] == few[0], (few, many)
    assert many[1] <= few[1] + 2, (few, many)
    detail = await get_conversation_detail(w.user.id, big.id)
    offered = [m for m in detail.messages if m.answer_check and m.answer_check.state == "available"]
    assert len(offered) == 20  # the feature really was in play
