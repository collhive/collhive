"""On the persona tool loop: inside one answer, once the context
passes 60% of the called model's window, old tool results the model has already
answered are replaced by short stubs that point at ``read_more``, oldest first.

Drives the real ``PersonaSubagent`` loop with ``FunctionModel``s; only
``resolve_model`` and the MCP transport are faked. The window comes from the
model's registry tag (``ModelLabel.context_window``) the way ``resolve_model``
tags a built model.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select

from backend.agents.groups.base import PersonaSubagent
from backend.agents.resume import ResumedCall, ResumeState, TurnGathered, turn_gathered
from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent
from backend.providers.labels import ModelLabel, tag_model
from backend.telemetry.writer import drain_pending_writes
from backend.tests.integration.test_builtin_skill_tools import _world
from backend.tests.integration.test_builtin_skill_tools import db as _builtin_db

pytestmark = pytest.mark.asyncio

db = _builtin_db  # the same per-test transactional session fixture

STUB = re.compile(r"^Output of `\w+`, [\d.]+ KB, already read; .*read_more with call=(c\d+)")
RESULT_CHARS = 5000


def _result(n: int) -> dict:
    return {"content": [{"type": "text", "text": f"R{n}-" + "x" * RESULT_CHARS}]}


def _peek(n: int) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool_name="peek", args={"n": n})])


def _read_more(call: str, **extra: Any) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool_name="read_more", args={"call": call, **extra})])


def _text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def _stub_id(content: Any) -> str | None:
    match = STUB.match(content) if isinstance(content, str) else None
    return match.group(1) if match else None


class Loop:
    """A scripted tool loop: *peeks* calls of ``peek`` (distinct arguments, so
    the repeat-call guard never fires), then - when *read_stub* - one
    ``read_more`` of the first stub it sees, then an answer. Records, per
    request, the tools offered and every tool return the model was given."""

    def __init__(
        self,
        peeks: int,
        *,
        window: int | None,
        limit: int = 8_000,
        read_stub: bool = False,
        first_peek: int = 0,
        lead: tuple[ModelResponse, ...] = (),
    ) -> None:
        self.lead = lead
        self.peeks = peeks
        self.first_peek = first_peek
        self.read_stub = read_stub
        self.offered: list[set[str]] = []
        self.returns: list[list[Any]] = []
        self.read_page: str | None = None
        self._asked = False
        self.model = FunctionModel(self._fn)
        tag_model(
            self.model,
            ModelLabel("m", "m", None, tool_result_chars=limit, context_window=window),
        )

    def _fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.offered.append({t.name for t in info.function_tools})
        returns = [
            p
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        self.returns.append([p.content for p in returns])
        if self._asked and returns and returns[-1].tool_name == "read_more":
            self.read_page = _text(returns[-1].content)
        made = sum(1 for p in returns if p.tool_name == "peek")
        led = sum(1 for p in returns if p.tool_name not in ("peek", "read_more"))
        if self.read_stub and not self._asked:
            for p in returns:
                stub = _stub_id(p.content)
                if stub is not None:
                    self._asked = True
                    return _read_more(stub)
        if led < len(self.lead):
            return self.lead[led]
        if made < self.peeks:
            return _peek(self.first_peek + made)
        return ModelResponse(parts=[TextPart("done")])


class Mcp:
    def __init__(self, result=_result) -> None:
        self.dispatched: list[int] = []
        self._result = result

    async def call(self, *args: Any, **kwargs: Any) -> Any:
        n = len(self.dispatched)
        self.dispatched.append(n)
        return self._result(n)


async def _turn(db, w, loop: Loop, mcp: Mcp | None = None, *, resume=None, record=None):
    audit_event_id = uuid.uuid4()
    mcp = mcp or Mcp()

    async def _resolve(model_id, _db):
        return loop.model

    token = turn_gathered.set(record) if record is not None else None
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        ):
            result = await PersonaSubagent(w.p.id, None).run(
                user_id=w.owner.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="go",
                db=db,
                resume=resume,
            )
    finally:
        if token is not None:
            turn_gathered.reset(token)
    await drain_pending_writes()
    return result, audit_event_id, mcp


async def _rows(db, audit_id, event_type: TraceEventType) -> list[dict]:
    rows = (
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(
                    AgentTraceEvent.audit_event_id == audit_id,
                    AgentTraceEvent.event_type == event_type.value,
                )
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )
    return [r.payload for r in rows]


# 9 results of ~5 KB (~1,260 tokens each) against a 14,000-token window: the
# 60% line (8,400 tokens) is crossed around the 7th round.
WINDOW = 14_000


async def test_a_long_loop_replaces_old_results_with_stubs_and_the_model_can_read_one_again(db):
    w = await _world(db)
    loop = Loop(9, window=WINDOW, read_stub=True)
    result, audit_id, mcp = await _turn(db, w, loop)

    # Every peek ran once; the stub read re-dispatched nothing.
    assert len(mcp.dispatched) == 9
    # The `read_more` page is a return too; the peeks are the rest.
    final = [c for c in loop.returns[-1] if not (isinstance(c, str) and c.startswith("[chars"))]
    stubs = [i for i, c in enumerate(final) if _stub_id(c) is not None]
    assert stubs and stubs == list(range(len(stubs)))  # the OLDEST results, contiguous
    # The 2 newest results are in full; so is everything after the stubs.
    assert all(isinstance(c, dict) for i, c in enumerate(final) if i not in stubs)
    assert stubs[-1] <= len(final) - 3
    # The first request after the first stub (and only from then on) offers read_more.
    first_stub_request = next(i for i, r in enumerate(loop.returns) if any(_stub_id(c) for c in r))
    assert all("read_more" in names for names in loop.offered[first_stub_request:])
    assert all("read_more" not in names for names in loop.offered[:first_stub_request])

    # read_more on the stub returned the original text of that result, from memory.
    assert loop.read_page is not None and loop.read_page.startswith("[chars 0-")
    assert "R0-" + "x" * 100 in loop.read_page
    # The records keep every full result: compaction touches what the model is sent only.
    assert [c.tool_result for c in result.calls if c.mcp_tool == "peek"] == [
        _result(i) for i in range(9)
    ]

    # One trace row per stub: ids, the tool name and sizes - never content.
    rows = await _rows(db, audit_id, TraceEventType.TOOL_RESULT_COMPACTED)
    assert len(rows) == len(stubs)
    assert rows[0]["tool"] == "peek" and rows[0]["call"] == "c1"
    assert rows[0]["full_chars"] > RESULT_CHARS and rows[0]["stub_chars"] < 400
    assert "xxxx" not in json.dumps(rows) and "R0-" not in json.dumps(rows)


async def test_the_context_never_reaches_the_model_over_the_line_once_old_results_can_go(db):
    w = await _world(db)
    loop = Loop(9, window=WINDOW)
    await _turn(db, w, loop)
    # Count what the last request carried: stubs shrank it under 60% of the window.
    carried = sum(len(_text(c)) for c in loop.returns[-1])
    assert carried / 4 < WINDOW * 0.6


async def test_a_model_with_no_recorded_window_gets_every_result_in_full(db):
    w = await _world(db)
    loop = Loop(9, window=None)
    result, audit_id, _ = await _turn(db, w, loop)
    assert all(isinstance(c, dict) for c in loop.returns[-1])
    assert all("read_more" not in names for names in loop.offered)
    assert await _rows(db, audit_id, TraceEventType.TOOL_RESULT_COMPACTED) == []


async def test_a_cut_result_is_stubbed_with_the_id_of_its_cut_and_read_more_pages_the_full_one(db):
    w = await _world(db)

    def big(n: int) -> dict:
        return {"content": [{"type": "text", "text": f"R{n}-" + "y" * 20_000}]}

    # Every result is cut to 3,000 characters; the window still fills up.
    loop = Loop(12, window=3_600, limit=3_000, read_stub=True)
    result, audit_id, mcp = await _turn(db, w, loop, Mcp(big))

    stub_ids = [_stub_id(c) for c in loop.returns[-1] if _stub_id(c)]
    assert stub_ids and stub_ids[0] == "c1"  # the SAME id as the cut marker's
    assert loop.read_page is not None
    assert "R0-" in loop.read_page and "y" * 100 in loop.read_page  # the full text, not the cut
    assert len(mcp.dispatched) == 12


async def test_continue_compacts_its_replay_and_the_replayed_results_stay_readable(db):
    w = await _world(db)
    replayed = tuple(
        ResumedCall(
            tool_name="peek",
            tool_call_id=f"old{i}",
            mcp_server_id=w.srv.id,
            mcp_server_name=w.srv.display_name,
            skill_name=None,
            mcp_tool="peek",
            arguments={"n": i},
            result=_result(i),
        )
        for i in range(9)
    )
    state = ResumeState(
        persona_id=w.p.id, skill_id=None, calls_made=9, calls=replayed, budget_asked=True
    )
    loop = Loop(0, window=WINDOW, read_stub=True)
    record = TurnGathered()
    result, audit_id, mcp = await _turn(db, w, loop, resume=state, record=record)

    # Nothing was dispatched again; the replay arrived with its oldest results stubbed.
    assert mcp.dispatched == []
    first = loop.returns[0]
    assert [i for i, c in enumerate(first) if _stub_id(c) is not None] != []
    # The model read one back: the replayed text came from the resume state.
    assert loop.read_page is not None and "R0-" + "x" * 100 in loop.read_page
    rows = await _rows(db, audit_id, TraceEventType.TOOL_RESULT_COMPACTED)
    assert rows and rows[0]["tool_call_id"] == "old0"
    # The turn records that something was compacted, for the answer's note.
    assert record.tool_results_compacted is True
    # The resume state a LATER failure would store still holds the full results.
    assert [c.tool_result for c in result.calls[:9]] == [_result(i) for i in range(9)]


async def test_a_turn_that_compacted_nothing_leaves_the_flag_off(db):
    w = await _world(db)
    record = TurnGathered()
    await _turn(db, w, Loop(3, window=1_000_000), record=record)
    assert record.tool_results_compacted is False
    record2 = TurnGathered()
    await _turn(db, w, Loop(9, window=WINDOW), record=record2)
    assert record2.tool_results_compacted is True


# --- redaction, backup hops, consults ----------------------------------

SECRET = "TOP-SECRET-SKILL-TEXT"


async def _records(db, audit_id) -> str:
    """Everything the audit keeps of the turn: every trace payload and step."""
    from backend.db.models.governance import AuditToolCallStep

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
    return str([e.payload for e in events]) + str(
        [(s.arguments, s.response_summary) for s in steps]
    )


async def _skill_read(db, w) -> ModelResponse:
    from backend.tests.fixtures.persona_access import make_personal_skill

    skill = await make_personal_skill(
        db, w.owner.id, w.p.id, display_name="Mine", description=SECRET * 150
    )
    return ModelResponse(
        parts=[ToolCallPart(tool_name="read_my_skill", args={"skill_id": str(skill.id)})]
    )


async def test_a_live_builtin_result_stays_redacted_through_a_stub_and_read_more(db):
    w = await _world(db)
    loop = Loop(8, window=WINDOW, read_stub=True, lead=(await _skill_read(db, w),))
    _, audit_id, _ = await _turn(db, w, loop)
    assert loop.read_page is not None and SECRET in loop.read_page  # the model read it
    assert await _rows(db, audit_id, TraceEventType.TOOL_RESULT_COMPACTED)
    assert SECRET not in await _records(db, audit_id)


async def test_a_replayed_builtin_result_stays_redacted_through_a_stub_and_read_more(db):
    w = await _world(db)
    skill_result = {"skill": {"display_name": "Mine", "description": SECRET * 150}}
    builtin = ResumedCall(
        tool_name="read_my_skill",
        tool_call_id="old_skill",
        mcp_server_id=w.builtin.id,
        mcp_server_name=w.builtin.display_name,
        skill_name=None,
        mcp_tool="read_my_skill",
        arguments={"skill_id": "x"},
        result=skill_result,
        builtin=True,
    )
    peeks = tuple(
        ResumedCall(
            tool_name="peek",
            tool_call_id=f"old{i}",
            mcp_server_id=w.srv.id,
            mcp_server_name=w.srv.display_name,
            skill_name=None,
            mcp_tool="peek",
            arguments={"n": i},
            result=_result(i),
        )
        for i in range(8)
    )
    state = ResumeState(
        persona_id=w.p.id, skill_id=None, calls_made=9, calls=(builtin, *peeks), budget_asked=True
    )
    loop = Loop(0, window=WINDOW, read_stub=True)
    _, audit_id, mcp = await _turn(db, w, loop, resume=state)
    assert mcp.dispatched == []
    assert loop.read_page is not None and SECRET in loop.read_page
    assert SECRET not in await _records(db, audit_id)


def _failing_after(peeks: int, limit: int = 8_000, lead: tuple[ModelResponse, ...] = ()):
    """A primary model that makes *lead* then *peeks* calls and then fails (400)."""
    from pydantic_ai.exceptions import ModelHTTPError

    state = {"n": 0}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n = state["n"]
        state["n"] += 1
        if n < len(lead):
            return lead[n]
        if n - len(lead) < peeks:
            return _peek(n - len(lead))
        raise ModelHTTPError(status_code=400, model_name="primary")

    model = FunctionModel(fn)
    tag_model(model, ModelLabel("p", "p", None, tool_result_chars=limit, context_window=WINDOW))
    return model


async def _backup_hop(db, w, primary: FunctionModel, backup: Loop):
    from backend.db.models.providers import LlmModel
    from backend.tests.fixtures.persona_access import persona_model_id, set_persona_backups

    primary_row = await db.get(LlmModel, await persona_model_id(db, w.p.id))
    backup_row = LlmModel(
        provider_id=primary_row.provider_id, model_identifier="backup", display_name="Backup"
    )
    db.add(backup_row)
    await db.flush()
    await set_persona_backups(db, w.p.id, [backup_row.id])
    primary_id, backup_id = primary_row.id, backup_row.id
    audit_event_id = uuid.uuid4()
    mcp = Mcp()

    async def _resolve(model_id, _db):
        return primary if model_id == primary_id else backup.model

    assert backup_id != primary_id
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
    ):
        result = await PersonaSubagent(w.p.id, None).run(
            user_id=w.owner.id, audit_event_id=audit_event_id, sequence=0, message="go", db=db
        )
    await drain_pending_writes()
    return result, audit_event_id, mcp


async def test_after_a_backup_hop_what_the_primary_gathered_can_still_be_compacted(db):
    w = await _world(db)
    backup = Loop(9, window=WINDOW)
    _, audit_id, mcp = await _backup_hop(db, w, _failing_after(8), backup)
    assert len(mcp.dispatched) == 9  # the 8 replayed calls were not dispatched again
    final = backup.returns[-1]
    assert any(_stub_id(c) for c in final)
    assert await _rows(db, audit_id, TraceEventType.TOOL_RESULT_COMPACTED)
    carried = sum(len(_text(c)) for c in final)
    assert carried / 4 < WINDOW * 0.6


async def test_a_redacted_original_stays_redacted_through_a_hop_a_stub_and_read_more(db):
    w = await _world(db)
    lead = (await _skill_read(db, w),)
    backup = Loop(7, window=WINDOW, read_stub=True, lead=lead)
    _, audit_id, _ = await _backup_hop(db, w, _failing_after(7, lead=lead), backup)
    assert backup.read_page is not None and SECRET in backup.read_page
    assert SECRET not in await _records(db, audit_id)


async def test_a_repeat_of_a_replayed_builtin_call_stays_redacted_through_its_stub_and_read_more(
    db,
):
    """Continue seeds the repeat-call record from the resume state; the model
    then repeats the stored ``read_my_skill`` call (a replay), and both
    copies of the skill text are stubbed and read back with ``read_more``. The
    seeded entry's redacted bit is what keeps the replay's copy out of the records."""
    from backend.tests.fixtures.persona_access import make_personal_skill

    w = await _world(db)
    skill = await make_personal_skill(
        db, w.owner.id, w.p.id, display_name="Mine", description=SECRET * 150
    )
    args = {"skill_id": str(skill.id)}
    stored = ResumedCall(
        tool_name="read_my_skill",
        tool_call_id="old_skill",
        mcp_server_id=w.builtin.id,
        mcp_server_name=w.builtin.display_name,
        skill_name=None,
        mcp_tool="read_my_skill",
        arguments=args,
        result={"skill": {"display_name": "Mine", "description": SECRET * 150}},
        builtin=True,
    )
    state = ResumeState(
        persona_id=w.p.id, skill_id=None, calls_made=1, calls=(stored,), budget_asked=True
    )

    asked: list[str] = []
    pages: list[str] = []
    step = {"n": 0}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns = [
            p
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        if returns and returns[-1].tool_name == "read_more":
            pages.append(_text(returns[-1].content))
        n = step["n"]
        step["n"] += 1
        if n == 0:
            return ModelResponse(parts=[ToolCallPart(tool_name="read_my_skill", args=args)])
        if n <= 8:
            return _peek(100 + n)
        for p in returns:
            stub = _stub_id(p.content)
            if stub is not None and stub not in asked:
                asked.append(stub)
                return _read_more(stub)
        return ModelResponse(parts=[TextPart("done")])

    model = FunctionModel(fn)
    tag_model(model, ModelLabel("m", "m", None, tool_result_chars=8_000, context_window=WINDOW))
    loop = Loop(0, window=WINDOW)
    loop.model = model
    _, audit_id, mcp = await _turn(db, w, loop, resume=state)

    assert len(mcp.dispatched) == 8  # the repeat was a replay, not a dispatch
    assert len(asked) >= 2  # both copies of the skill text were stubbed and read back
    assert sum(SECRET in page for page in pages) >= 2
    assert SECRET not in await _records(db, audit_id)
