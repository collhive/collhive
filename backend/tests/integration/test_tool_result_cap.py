"""Every tool result sent to the model is
capped at the limit of the model making the call, the trace keeps the full
result with a sizes-only marker, and ``read_more`` pages through a cut result
from memory without dispatching the tool again.

Drives the real ``PersonaSubagent`` loop with ``FunctionModel``s; only
``resolve_model`` and the MCP transport are faked. The limit is read from the
model's registry tag (``ModelLabel.tool_result_chars``), the way
``resolve_model`` tags a built model; an untagged test model gets the
no-context-window default (16 KB).
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select

from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import PersonaSubagent
from backend.agents.llm import _retry_feedback_of
from backend.constants import TOOL_RESULT_AUTO_NO_WINDOW_CHARS
from backend.db.constants import AuditStepStatus, MaxAutonomy, TraceEventType
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.providers import LlmModel
from backend.providers.labels import ModelLabel, tag_model
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import (
    make_personal_skill,
    persona_model_id,
    set_persona_backups,
)
from backend.tests.integration.test_builtin_skill_tools import _world
from backend.tests.integration.test_builtin_skill_tools import db as _builtin_db
from backend.tests.integration.test_environment_sessions_persona import _call

pytestmark = pytest.mark.asyncio

db = _builtin_db  # the same per-test transactional session fixture

_LIMIT = TOOL_RESULT_AUTO_NO_WINDOW_CHARS


def _text_result(n: int, char: str = "A") -> dict:
    return {"content": [{"type": "text", "text": char * n}]}


def _tag(model: FunctionModel, chars: int | None) -> FunctionModel:
    tag_model(model, ModelLabel("m", "m", None, tool_result_chars=chars))
    return model


class Script:
    """A scripted model that records, per request, the tools it was offered
    and the tool returns it carried."""

    def __init__(self, *responses: ModelResponse, limit: int | None = None) -> None:
        self.responses = list(responses)
        self.offered: list[set[str]] = []
        self.returns: list[list[Any]] = []
        self.retry_texts: list[str] = []
        self.model = _tag(FunctionModel(self._fn), limit)

    def _fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.offered.append({t.name for t in info.function_tools})
        self.retry_texts = [
            str(retry[0])
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if (retry := _retry_feedback_of(p)) is not None
        ]
        self.returns.append(
            [
                p.content
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart)
            ]
        )
        return self.responses[len(self.offered) - 1]


async def _turn(db, w, script: Script, *, mcp_result: Any = None, ceiling=None):
    audit_event_id = uuid.uuid4()
    mcp = AsyncMock(return_value=mcp_result)

    async def _resolve(model_id, _db):
        return script.model

    async def go():
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", mcp),
        ):
            return await PersonaSubagent(w.p.id, None).run(
                user_id=w.owner.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="go",
                db=db,
            )

    if ceiling is None:
        result = await go()
    else:
        async with ceiling_context(ceiling):
            result = await go()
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


def _as_text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


async def test_a_long_result_reaches_the_model_cut_and_the_trace_keeps_the_full_one(db):
    w = await _world(db)
    big = _text_result(200_000)
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]))
    result, audit_id, _ = await _turn(db, w, script, mcp_result=big)

    sent = _as_text(script.returns[1][0])
    assert len(sent) <= _LIMIT
    assert "KB cut — call read_more with call=c1 to see the rest" in sent
    # The model's own record and the call record: full result + the cut version.
    assert result.calls[0].tool_result == big
    assert result.calls[0].cut is not None and result.calls[0].cut.call_id == "c1"
    assert result.calls[0].model_result == {"content": [{"type": "text", "text": sent_text(sent)}]}
    # The trace row keeps the FULL result and carries the marker (sizes only).
    [row] = await _rows(db, audit_id, TraceEventType.TOOL_RESULT)
    assert row["result"] == big
    assert row["model_cut"]["call"] == "c1"
    assert row["model_cut"]["full_chars"] > 200_000
    assert row["model_cut"]["sent_chars"] <= _LIMIT


def sent_text(sent: str) -> str:
    return json.loads(sent)["content"][0]["text"]


async def test_the_models_own_limit_is_used_not_a_default(db):
    w = await _world(db)
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]), limit=3000)
    await _turn(db, w, script, mcp_result=_text_result(50_000))
    assert len(_as_text(script.returns[1][0])) <= 3000


async def test_a_result_within_the_limit_is_untouched_and_read_more_is_not_offered(db):
    w = await _world(db)
    small = _text_result(500)
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]))
    result, audit_id, _ = await _turn(db, w, script, mcp_result=small)
    assert script.returns[1][0] == small
    assert all("read_more" not in names for names in script.offered)
    assert result.calls[0].cut is None and result.calls[0].model_result is None
    [row] = await _rows(db, audit_id, TraceEventType.TOOL_RESULT)
    assert "model_cut" not in row


async def test_read_more_is_offered_once_a_result_was_cut_and_pages_without_redispatch(db):
    w = await _world(db)
    text = "".join(f"line {i:06d}\n" for i in range(40_000))  # 480,000 chars
    script = Script(
        _call("peek"),
        _call("read_more", call="c1", **{"from": 0}),
        _call("read_more", call="c1", **{"from": 20_000}),
        ModelResponse(parts=[TextPart("done")]),
    )
    result, audit_id, mcp = await _turn(db, w, script, mcp_result=text)

    # Offered only from the request after the cut.
    assert "read_more" not in script.offered[0]
    assert all("read_more" in names for names in script.offered[1:])
    assert mcp.await_count == 1  # never re-dispatched
    page1 = script.returns[2][1]
    page2 = script.returns[3][2]
    assert len(page1) <= _LIMIT and len(page2) <= _LIMIT
    header, body, footer = (
        page1.split("\n", 1)[0],
        page1.split("\n", 1)[1],
        page1.rsplit("\n", 1)[1],
    )
    assert header.startswith("[chars 0-") and "of 480000 of call c1]" in header
    end = int(header.split("-")[1].split(" ")[0])
    assert text.startswith(body.rsplit("\n", 1)[0].rstrip("\n")[:1000])
    assert footer == f"Next: call read_more with call=c1, from={end}."
    assert page2.split("\n", 1)[0].startswith("[chars 20000-")
    # Both are tool calls like any other: trace rows, step rows, calls.
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep)
                .where(AuditToolCallStep.audit_tool_call_id == audit_id)
                .order_by(AuditToolCallStep.position)
            )
        )
        .scalars()
        .all()
    )
    assert [(s.mcp_tool, s.status) for s in steps] == [
        ("peek", AuditStepStatus.SUCCESS.value),
        ("read_more", AuditStepStatus.SUCCESS.value),
        ("read_more", AuditStepStatus.SUCCESS.value),
    ]
    assert steps[1].arguments == {"call": "c1", "from": 0}
    assert [c.mcp_tool for c in result.calls] == ["peek", "read_more", "read_more"]
    # `read_more` is bookkeeping: the turn's singular result is the real call's.
    assert result.mcp_tool == "peek"
    # A page is never cut again.
    assert not any(c.cut for c in result.calls[1:])


async def test_read_more_reaches_the_end_and_refuses_what_it_cannot_read(db):
    w = await _world(db)
    script = Script(
        _call("peek"),
        _call("read_more", call="c9"),
        _call("read_more", call="c1", **{"from": 10_000_000}),
        _call("read_more", call="c1", **{"from": 300_000}),
        ModelResponse(parts=[TextPart("done")]),
    )
    # Not an MCP server result shape the cut treats specially: a plain string.
    result, audit_id, _ = await _turn(db, w, script, mcp_result="x" * 300_100)
    messages = " ".join(script.retry_texts)
    assert "There is no cut result 'c9' to read. Results that were cut: c1." in messages
    assert "from=10000000 is past the end of call c1 (300100 chars)." in messages
    assert "End of the result." in _as_text(script.returns[-1][-1])
    # Failed calls still wrote their step rows (error), like any failed call.
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep.status)
                .where(AuditToolCallStep.audit_tool_call_id == audit_id)
                .order_by(AuditToolCallStep.position)
            )
        )
        .scalars()
        .all()
    )
    assert steps == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.ERROR.value,
        AuditStepStatus.ERROR.value,
        AuditStepStatus.SUCCESS.value,
    ]
    assert result.final_text == "done"


async def test_a_structured_result_stays_valid_json_within_the_limit(db):
    w = await _world(db)
    structured = {
        "total": 3000,
        "items": [{"id": i, "name": "n" * 40, "tags": ["a", "b"]} for i in range(3000)],
        "note": "é" * 40_000,
    }
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]))
    result, _, _ = await _turn(db, w, script, mcp_result=structured)
    sent = script.returns[1][0]
    assert isinstance(sent, dict)
    assert len(json.dumps(sent, ensure_ascii=False, separators=(",", ":"))) <= _LIMIT
    assert sent["total"] == 3000
    assert sent["items"][0] == {"id": 0, "name": "n" * 40, "tags": ["a", "b"]}
    assert "more items" in str(sent["items"][-1])
    assert "KB cut — call read_more" in sent["note"]
    assert result.calls[0].tool_result == structured


async def test_an_exec_shaped_result_is_trimmed_field_by_field(db):
    w = await _world(db)
    exec_result = {
        "exit_code": 0,
        "stdout": "o" * 1_000_000,
        "stderr": "warn\n" * 10,
        "truncated": False,
        "timed_out": False,
    }
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]))
    await _turn(db, w, script, mcp_result=exec_result)
    sent = script.returns[1][0]
    assert sent["exit_code"] == 0 and sent["stderr"] == "warn\n" * 10
    assert sent["stdout"].startswith("o" * 1000) and sent["stdout"].endswith("o" * 1000)
    assert "KB cut — call read_more with call=c1" in sent["stdout"]
    assert len(json.dumps(sent)) <= _LIMIT


async def test_a_backup_models_own_limit_applies_to_its_calls(db):
    w = await _world(db)
    backup_script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]), limit=2500)

    def failing(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        from pydantic_ai.exceptions import ModelHTTPError

        raise ModelHTTPError(status_code=500, model_name="primary")

    primary = _tag(FunctionModel(failing), 9000)
    primary_row = await db.get(LlmModel, await persona_model_id(db, w.p.id))
    backup_row = LlmModel(
        provider_id=primary_row.provider_id, model_identifier="backup", display_name="Backup"
    )
    db.add(backup_row)
    await db.flush()
    backup_id = backup_row.id
    await set_persona_backups(db, w.p.id, [backup_id])
    primary_id = primary_row.id

    async def _resolve(model_id, _db):
        return primary if model_id == primary_id else backup_script.model

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch(
            "backend.agents.groups.base.mcp_client.call_tool", AsyncMock(return_value="z" * 60_000)
        ),
    ):
        await PersonaSubagent(w.p.id, None).run(
            user_id=w.owner.id, audit_event_id=uuid.uuid4(), sequence=0, message="go", db=db
        )
    assert len(_as_text(backup_script.returns[1][0])) <= 2500


async def test_an_automation_step_is_capped_too(db):
    w = await _world(db)
    script = Script(_call("peek"), ModelResponse(parts=[TextPart("done")]))
    await _turn(db, w, script, mcp_result=_text_result(100_000), ceiling=MaxAutonomy.READ_ONLY)
    assert len(_as_text(script.returns[1][0])) <= _LIMIT
    assert "read_more" in script.offered[1]


async def test_a_personal_skills_text_stays_redacted_in_every_record_read_more_included(db):
    w = await _world(db)
    secret = "TOP-SECRET-SKILL-TEXT"
    skill = await make_personal_skill(
        db, w.owner.id, w.p.id, display_name="Mine", description=secret * 3000
    )
    script = Script(
        _call("read_my_skill", skill_id=str(skill.id)),
        _call("read_more", call="c1", **{"from": 100}),
        ModelResponse(parts=[TextPart("done")]),
    )
    result, audit_id, _ = await _turn(db, w, script)

    # The model read the text (cut), and a page of it.
    assert secret in _as_text(script.returns[1][0])
    assert secret in script.returns[2][1]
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
    records = [
        str([e.payload for e in events]),
        str([(s.arguments, s.response_summary) for s in steps]),
        str([c.arguments for c in result.calls]),
    ]
    for record in records:
        assert secret not in record
    # The marker carries sizes only, and the page is recorded by size.
    tool_results = await _rows(db, audit_id, TraceEventType.TOOL_RESULT)
    assert "model_cut" in tool_results[0]
    assert tool_results[1]["result"]["redacted"] is True
    assert set(tool_results[1]["result"]) == {"call", "from", "chars", "redacted"}


async def test_a_repeat_call_replay_keeps_the_original_cut_and_stays_redacted(db):
    w = await _world(db)
    secret = "TOP-SECRET-SKILL-TEXT"
    skill = await make_personal_skill(
        db, w.owner.id, w.p.id, display_name="Mine", description=secret * 3000
    )
    script = Script(
        _call("read_my_skill", skill_id=str(skill.id)),
        _call("read_my_skill", skill_id=str(skill.id)),
        _call("read_more", call="c1", **{"from": 0}),
        ModelResponse(parts=[TextPart("done")]),
    )
    result, audit_id, _ = await _turn(db, w, script)

    # The replay carries the first call's cut under the same id (no c2), and
    # read_more on it still reads the text.
    replay = _as_text(script.returns[2][1])
    assert "read_more with call=c1" in replay
    assert "call=c2" not in replay
    assert secret in script.returns[3][2]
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
    assert secret not in str([e.payload for e in events])
    assert secret not in str([(s.arguments, s.response_summary) for s in steps])
    assert secret not in str([c.arguments for c in result.calls])
    tool_results = await _rows(db, audit_id, TraceEventType.TOOL_RESULT)
    assert tool_results[-1]["result"]["redacted"] is True


async def test_read_more_from_null_reads_from_the_start(db):
    w = await _world(db)
    script = Script(
        _call("peek"),
        _call("read_more", call="c1", **{"from": None}),
        ModelResponse(parts=[TextPart("done")]),
    )
    await _turn(db, w, script, mcp_result=_text_result(100_000))
    assert script.returns[2][1].startswith("[chars 0-")


async def test_read_more_is_listed_on_the_builtin_tab_but_never_attachable(db):
    from backend.builtin_tools.registry import REGISTRY, builtin_manifest, get_spec
    from backend.db.constants import BuiltinTool
    from backend.services import builtin_tools as builtin_svc
    from backend.services import persona_servers

    w = await _world(db)
    listed = await builtin_svc.list_builtin_tools()
    # Listed as always on, with no settings, apart from the attachable tools.
    assert [(t.name, t.availability) for t in listed.always_on_tools] == [
        ("read_more", "Always on — offered automatically when a tool result was cut or compacted")
    ]
    assert "read_more" not in {t.name for t in listed.tools}
    # Not a built-in tool at all: not in the enum, the registry or the manifest
    # that attach panels, security profiles and the access check read.
    assert "read_more" not in {t.value for t in BuiltinTool}
    assert get_spec("read_more") is None and "read_more" not in {t.value for t in REGISTRY}
    assert "read_more" not in {t["name"] for t in builtin_manifest()["tools"]}
    attached = await persona_servers.list_persona_servers(w.p.id)
    assert all("read_more" not in item.manifest_tool_names for item in attached)


async def test_builtin_tab_carries_read_more_input_schema_exactly(db):
    from backend.builtin_tools.read_more import READ_MORE_SCHEMA
    from backend.services import builtin_tools as builtin_svc

    await _world(db)
    listed = await builtin_svc.list_builtin_tools()
    (read_more,) = listed.always_on_tools
    assert read_more.input_schema == READ_MORE_SCHEMA
