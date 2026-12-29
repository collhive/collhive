"""The Answer check's cost and evidence: statement counts, the finish and claim guards, what
reaches the prompt (and what never does), chained bubbles, the size budget, and branch copies."""

# ruff: noqa: F811
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.constants import ANSWER_CHECK_MAX_EVIDENCE_CHARS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    TraceEventType,
)
from backend.db.models.conversations import Conversation, Message, MessageAnswerCheck
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.providers.labels import ModelLabel, tag_model
from backend.services import answer_checks as svc
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import copy_messages_into
from backend.services.errors import ConflictError
from backend.tests.integration.test_answer_check import (  # noqa: F401
    ALL_BOXES,
    _check,
    _message,
    _Reviewer,
    _world,
    db,
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


def _counter(db):
    n = [0]

    def cb(*_a, **_k):
        n[0] += 1

    return (
        n,
        cb,
        db.bind.sync_engine if hasattr(db.bind, "sync_engine") else db.bind.engine.sync_engine,
    )


async def _statements(db, call) -> int:
    n, cb, engine = _counter(db)
    event.listen(engine, "before_cursor_execute", cb)
    try:
        await call()
    finally:
        event.remove(engine, "before_cursor_execute", cb)
    return n[0]


async def _checked_answers(db, w, extra: int) -> None:
    """*extra* more answers, each with a stored verdict, after the world's own."""
    seq = max(m.sequence for m in await _rows(db, w)) + 1
    for k in range(extra):
        await _message(db, w.conv, seq, "user", f"q{k}")
        a = await _message(
            db, w.conv, seq + 1, "assistant", f"a{k}",
            audit_event_id=w.audit.id, chain_persona_id=w.persona.id,
        )  # fmt: skip
        seq += 2
        db.add(
            MessageAnswerCheck(
                message_id=a.id,
                user_id=w.user.id,
                status="done",
                claim_token=uuid.uuid4(),
                result=await encrypt_message_content(
                    db, '{"verdict":"holds_up","issues":[]}', w.user.id
                ),
            )
        )
    await db.flush()


async def _rows(db, w):
    return list(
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


# -- reload cost does not grow with the answers checked ----------------------------------


@pytest.mark.asyncio
async def test_reading_states_costs_the_same_for_0_1_and_5_checked_answers(db):
    w = await _world(db)
    counts = {}
    for target in (0, 1, 5):
        have = len([m for m in await _rows(db, w) if m.role == "assistant"]) - 1
        await _checked_answers(db, w, target - have if target > have else 0)
        rows = await _rows(db, w)
        plain = {m.id: "x" for m in rows}

        async def read(rows=rows, plain=plain):
            await svc.read_states(
                db, user_id=w.user.id, rows=rows, plain_by_id=plain, visibility=ALL_BOXES
            )

        counts[target] = await _statements(db, read)
    print("STATEMENTS by checked answers:", counts)
    assert counts[0] <= counts[1] == counts[5], counts
    states = await svc.read_states(
        db, user_id=w.user.id, rows=await _rows(db, w), plain_by_id={}, visibility=ALL_BOXES
    )
    assert len([s for s in states.values() if s.state == "done"]) == 5


@pytest.mark.asyncio
async def test_the_single_answer_poll_reads_only_that_answer_whatever_the_length(db):
    short = await _world(db)
    long = await _world(db)
    await _checked_answers(db, long, 30)  # a 60+ message conversation

    async def poll(w):
        return await svc.read_answer_check(w.user.id, w.conv.id, w.answer.id, ALL_BOXES)

    a = await _statements(db, lambda: poll(short))
    b = await _statements(db, lambda: poll(long))
    print("POLL statements:", a, b)
    assert a == b
    assert (await poll(long)).state == "available"


# -- the finish and claim guards ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_check_whose_claim_was_taken_over_while_it_ran_stores_nothing(db):
    """The real finish path: another claim replaces ours between the model call and the
    update. Without the ``claim_token`` guard the verdict would overwrite theirs."""
    w = await _world(db)
    real = svc.encrypt_message_content

    async def taken_over(db_, plaintext, user_id):
        sealed = await real(db_, plaintext, user_id)
        await db_.execute(
            update(MessageAnswerCheck)
            .where(MessageAnswerCheck.message_id == w.answer.id)
            .values(claim_token=uuid.uuid4())
        )
        return sealed

    with (
        patch("backend.services.answer_checks.encrypt_message_content", side_effect=taken_over),
        pytest.raises(ConflictError) as exc,
    ):
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_RUNNING
    row = await db.get(MessageAnswerCheck, w.answer.id)
    await db.refresh(row)
    assert row.status == "running" and row.result is None


@pytest.mark.asyncio
async def test_two_simultaneous_claims_on_two_connections_have_exactly_one_winner():
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            w = await _world(s)
            await s.commit()

        async def claim():
            async with maker() as s:
                token = await svc._claim(s, w.answer.id, w.user.id)
                await s.commit()
                return token

        results = await asyncio.gather(*(claim() for _ in range(4)))
        assert len([t for t in results if t is not None]) == 1
        async with maker() as s:
            row = await s.get(MessageAnswerCheck, w.answer.id)
            assert row.claim_token == next(t for t in results if t is not None)
    finally:
        await engine.dispose()


# -- what reaches the reviewer ------------------------------------------------------------


async def _trace(db, w, audit_id, rows):
    for seq, (kind, payload) in enumerate(rows, start=10):
        db.add(
            AgentTraceEvent(
                audit_event_id=audit_id,
                sequence=seq,
                event_type=kind.value,
                actor="subagent",
                payload=payload,
            )
        )
    await db.flush()


@pytest.mark.asyncio
async def test_secrets_the_record_holds_back_never_reach_the_prompt(db):
    from backend.agents.resume import REDACTED_ARGUMENTS_NOTE

    w = await _world(db)
    w.answer.secret_items = await encrypt_message_content(
        db, '[{"value":"REAL-REVEAL-VALUE"}]', w.user.id
    )
    w.question.user_choices = await encrypt_message_content(
        db, '[{"other":"REAL-TYPED-ANSWER"}]', w.user.id
    )
    await db.flush()
    # What the trace records for an ask_user secret and a scrubbed result: placeholders and notes.
    await _trace(
        db, w, w.audit.id,
        [
            (TraceEventType.TOOL_SELECTED, {"mcp_server": "Atlas", "mcp_tool": "login"}),
            (TraceEventType.TOOL_CALLED, {"tool": "login", "arguments": {"pw": "secret:abc123"}}),
            (TraceEventType.TOOL_RESULT, {"result": {"note": REDACTED_ARGUMENTS_NOTE, "r": "ok"}}),
        ],
    )  # fmt: skip
    await _check(w, db)
    (prompt,) = w.reviewer.prompts
    assert (
        "secret:abc123" in prompt
    )  # the placeholder is what the record holds, and all the model sees
    assert REDACTED_ARGUMENTS_NOTE in prompt
    for real in ("REAL-REVEAL-VALUE", "REAL-TYPED-ANSWER"):
        assert real not in prompt


@pytest.mark.asyncio
async def test_a_continues_tool_calls_are_in_the_evidence_after_the_first_ones(db):
    w = await _world(db)
    cont = AuditEvent(
        user_id=w.user.id, user_role="user", status=AuditStatus.SUCCESS,
        conversation_id=w.conv.id, continues_audit_event_id=w.audit.id,
        timestamp=datetime.now(UTC) + timedelta(seconds=3),
    )  # fmt: skip
    db.add(cont)
    await db.flush()
    for aid, tag in ((w.audit.id, "FIRSTCALL"), (cont.id, "CONTCALL")):
        await _trace(
            db, w, aid,
            [
                (TraceEventType.TOOL_CALLED, {"tool": tag, "arguments": {}}),
                (TraceEventType.TOOL_RESULT, {"result": f"{tag}-RESULT"}),
            ],
        )  # fmt: skip
    await _check(w, db)
    (prompt,) = w.reviewer.prompts
    assert "CONTCALL-RESULT" in prompt and "FIRSTCALL-RESULT" in prompt
    assert prompt.index("FIRSTCALL") < prompt.index("CONTCALL")


@pytest.mark.asyncio
async def test_the_evidence_total_is_capped_and_says_what_it_left_out(db):
    calls = [
        svc._Call(server=None, tool=f"t{i}", arguments={}, result="y" * 5000, has_result=True)
        for i in range(40)
    ]
    evidence = svc._evidence(calls, 5000, budget=ANSWER_CHECK_MAX_EVIDENCE_CHARS)
    assert len(evidence) <= ANSWER_CHECK_MAX_EVIDENCE_CHARS + 200
    assert "more tool call(s) are left out for length" in evidence


@pytest.mark.asyncio
async def test_the_budget_follows_the_check_models_window_and_a_too_long_answer_is_refused(db):
    w = await _world(db)
    tag_model(w.reviewer.model, ModelLabel("Reviewer", "reviewer", context_window=1000))
    w.answer.content = await encrypt_message_content(db, "long answer " * 2000, w.user.id)
    await db.flush()
    with pytest.raises(ConflictError) as exc:
        await _check(w, db)
    assert exc.value.detail["code"] == svc.CHECK_TOO_LONG
    assert w.reviewer.prompts == []
    assert await db.get(MessageAnswerCheck, w.answer.id) is None  # no claim was left behind


@pytest.mark.asyncio
async def test_a_later_chained_bubble_is_shown_the_earlier_bubbles_of_its_turn(db):
    w = await _world(db)
    second = await _message(
        db, w.conv, 3, "assistant", "Second bubble builds on it.", chain_step=1,
        chain_persona_id=w.persona.id,
    )  # fmt: skip
    await _check(w, db, second)
    (prompt,) = w.reviewer.prompts
    conversation = prompt.split("<question>")[0]
    assert "The capital of Australia is Sydney." in conversation  # step 1 is in the history
    assert "earlier answers of the same turn" in conversation
    assert "<answer>\nSecond bubble builds on it." in prompt


@pytest.mark.asyncio
async def test_the_prompt_names_overconfidence_contradictions_and_all_its_material_tags(db):
    w = await _world(db)
    await _check(w, db)
    assert "overconfidence" in svc.INSTRUCTIONS and "contradicts" in svc.INSTRUCTIONS
    for tag in ("<answer>", "<question>", "<conversation>", "<tool_calls>"):
        assert tag in svc.INSTRUCTIONS


# -- branch copies ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_branch_copy_of_a_policy_blocked_or_unavailable_reply_offers_no_check(db):
    for status in (AuditStatus.POLICY_BLOCKED, AuditStatus.SKILL_UNAVAILABLE):
        w = await _world(db)
        w.audit.status = status
        await db.flush()
        new_conv = Conversation(user_id=w.user.id)
        db.add(new_conv)
        await db.flush()
        copies = await copy_messages_into(
            db, new_conv, [w.question, w.answer], w.user.id, carry_answer_state=True
        )
        copy = copies[w.answer.id]
        assert copy.copied_answer_status == "not_checkable"
        states = await svc.read_states(
            db,
            user_id=w.user.id,
            rows=[copies[w.question.id], copy],
            plain_by_id={copy.id: "x"},
            visibility=ALL_BOXES,
        )
        assert copy.id not in states
    # An ordinary successful reply copies as checkable.
    w = await _world(db)
    new_conv = Conversation(user_id=w.user.id)
    db.add(new_conv)
    await db.flush()
    copies = await copy_messages_into(
        db, new_conv, [w.question, w.answer], w.user.id, carry_answer_state=True
    )
    assert copies[w.answer.id].copied_answer_status is None


def test_the_budget_follows_the_smallest_window_across_the_backups():
    from types import SimpleNamespace

    from backend.agents.llm import Backup

    def model(window):
        m = SimpleNamespace(model_name="m")
        tag_model(m, ModelLabel("M", "m", context_window=window))
        return m

    big, small = model(200_000), model(8_000)
    alone = svc._prompt_budget(big)
    with_backup = svc._prompt_budget(big, [Backup.of(small)])
    assert with_backup < alone
    assert with_backup == svc._prompt_budget(small)
    # A skipped (unusable) backup is never called, so its window does not count.
    skipped = Backup(name="x", model=small, skip_reason="model_disabled")
    assert svc._prompt_budget(big, [skipped]) == alone
