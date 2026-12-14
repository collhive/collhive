"""A Continue's usage belongs to the answer it continues.

A Continue writes its own ``audit_tool_calls`` row (``continues_audit_event_id``
points at the answer's first row) while the message keeps its first
``audit_event_id``; the per-answer usage - the Continue's ``response`` frame and
the conversation read - sums the first turn and every Continue (chained ones
accumulate), the calls appended with ``kind="continue"``, and equals the
conversation total."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from backend.agents.groups.base import ContinuedAnswer
from backend.agents.llm import CutOff, _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.integration.test_cut_off_answer_chat import (  # noqa: F401
    PARTIAL,
    _Continue,
    _continue,
    session_factory,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _drain_background_tasks,
    _fetch_messages,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


async def _priced_model(maker) -> uuid.UUID:
    async with maker() as s:
        provider = LlmProvider(
            kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(
            provider_id=provider.id,
            model_identifier=f"m-{uuid.uuid4().hex[:8]}",
            display_name="Priced",
            cost_per_1k_input_tokens=Decimal("1"),
            cost_per_1k_output_tokens=Decimal("2"),
        )
        s.add(model)
        await s.commit()
        return model.id


def _call(model_id, i, o, purpose="tool_loop") -> dict:
    return {
        "agent_purpose": purpose,
        "model_id": str(model_id),
        "model": "Priced",
        "role": "primary",
        "input_tokens": i,
        "output_tokens": o,
        "requests": 1,
    }


def _usage(*calls) -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "requests": len(calls), "calls": list(calls)}


class _UsageContinue(_Continue):
    """``continue_answer`` that also reports usage like the real one."""

    def __init__(self, model_id, *outcomes) -> None:
        super().__init__(*outcomes)
        self.model_id = model_id

    async def continue_answer(self, **kwargs):
        text_, cut = self.outcomes.pop(0)
        kwargs["usage_out"].append(_call(self.model_id, 1000, 500))
        cb = _text_chunk_cb.get()
        await cb(text_)
        return ContinuedAnswer(text=text_, cut_off=cut, persona_name="Analyst", next_sequence=1)


_LEVELS = {
    "none": {"usage_show_tokens": False},
    "tokens": {"usage_show_tokens": True},
    "tokens_and_cost": {"usage_show_tokens": True, "usage_show_cost": True},
}


async def _setup(maker, visibility="tokens_and_cost"):
    model_id = await _priced_model(maker)
    user = await _make_user(maker)
    async with maker() as s:
        await s.execute(update(User).where(User.id == user.id).values(**_LEVELS[visibility]))
        await s.commit()
    for column, value in _LEVELS[visibility].items():
        setattr(user, column, value)
    conv = await _make_conversation(maker, user.id)
    cut = SupervisorResult(
        response=PARTIAL,
        cut_off=CutOff(model_name="m", output_tokens=50),
        usage=_usage(_call(model_id, 2000, 1000)),
    )
    await _turn(maker, user, _frame(conv.id), _Recorder(cut))
    msgs = await _fetch_messages(maker, conv.id)
    return model_id, user, conv, msgs[-1]


@pytest.mark.asyncio
async def test_the_continue_row_points_at_the_answers_first_row(session_factory):  # noqa: F811
    model_id, user, conv, answer = await _setup(session_factory)
    again = CutOff(model_name="m", output_tokens=50)
    script = _UsageContinue(model_id, ("more", again), ("rest", None))
    await _continue(session_factory, user, conv.id, answer.id, script)
    await _continue(session_factory, user, conv.id, answer.id, script)

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
    first = next(r for r in rows if r.continues_audit_event_id is None)
    assert first.id == answer.audit_event_id
    continues = [r for r in rows if r.continues_audit_event_id is not None]
    assert len(continues) == 2
    assert {r.continues_audit_event_id for r in continues} == {first.id}
    # priced at the model's rates at that moment: (1000*1 + 500*2) / 1000
    assert all(r.cost_usd == Decimal("2.00000000") for r in continues)


@pytest.mark.asyncio
async def test_two_continues_accumulate_in_the_frame_the_read_and_the_total(session_factory):  # noqa: F811
    from backend.api.conversations import get_conversation, get_conversation_usage
    from backend.services.usage_boxes import UsageBoxes
    from backend.services.usage_view import effective_visibility

    model_id, user, conv, answer = await _setup(session_factory)
    again = CutOff(model_name="m", output_tokens=50)
    script = _UsageContinue(model_id, ("more", again), ("rest", None))

    ws1 = await _continue(session_factory, user, conv.id, answer.id, script)
    [r1] = ws1.frames_of_type("response")
    assert r1["usage"]["total_tokens"] == 3000 + 1500
    assert r1["usage"]["models"] == []  # this viewer has no Model box
    # first turn: (2000*1 + 1000*2)/1000 = 4.00, continue: 2.00
    assert Decimal(r1["usage"]["cost_usd"]) == Decimal("6")

    ws2 = await _continue(session_factory, user, conv.id, answer.id, script)
    [r2] = ws2.frames_of_type("response")
    assert r2["usage"]["total_tokens"] == 3000 + 1500 + 1500
    assert r2["usage"]["models"] == []
    assert Decimal(r2["usage"]["cost_usd"]) == Decimal("8")
    assert r2["usage"]["cost_partial"] is False

    # a reload shows the same line...
    await _drain_background_tasks()
    detail = await get_conversation(
        conv.id, user.id, effective_visibility(False, UsageBoxes(tokens=True, cost=True))
    )
    wire = detail.messages[-1].usage
    assert wire is not None and wire.total_tokens == 6000
    assert Decimal(wire.cost_usd) == Decimal("8")
    assert wire.models == []

    # ...and it equals the conversation's total.
    total = await get_conversation_usage(
        conv.id, user.id, effective_visibility(False, UsageBoxes(tokens=True, cost=True))
    )
    assert total.total_tokens == wire.total_tokens
    assert Decimal(total.cost_usd) == Decimal(wire.cost_usd)


@pytest.mark.asyncio
async def test_a_tokens_only_user_gets_the_merged_tokens_and_no_cost(session_factory):  # noqa: F811
    model_id, user, conv, answer = await _setup(session_factory, visibility="tokens")
    script = _UsageContinue(model_id, ("rest", None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    [r] = ws.frames_of_type("response")
    assert r["usage"]["total_tokens"] == 4500
    assert "cost_usd" not in r["usage"]
    assert r["usage"]["models"] == []


@pytest.mark.asyncio
async def test_a_user_who_may_see_nothing_gets_no_usage_on_a_continue(session_factory):  # noqa: F811
    model_id, user, conv, answer = await _setup(session_factory, visibility="none")
    script = _UsageContinue(model_id, ("rest", None))
    ws = await _continue(session_factory, user, conv.id, answer.id, script)
    [r] = ws.frames_of_type("response")
    assert "usage" not in r
