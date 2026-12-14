"""The tool-result cap on an execution environment's ``exec``: a 1 MB command output
(the environment's own 64 KB clip, then this cap) reaches the model cut
(stdout trimmed field by field, the other fields intact), the trace keeps the
full result with the marker, and ``read_more`` pages through it without
running the command again."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select

from backend.constants import ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS, TOOL_RESULT_AUTO_NO_WINDOW_CHARS
from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent
from backend.environments.dispatch import _clip
from backend.sandbox_runner.schemas import ExecResponse
from backend.tests.integration.test_environment_sessions_persona import (
    _call,
    _run,
    _script,
    _tool_returns,
    _world,
)
from backend.tests.integration.test_environment_sessions_persona import (
    _truncate_after as _truncate_after_fixture,
)

_truncate_after = _truncate_after_fixture  # autouse: committed worlds are truncated after

# ~1 MB from the sandbox; the environment's own clip keeps its start and end
# (256 KB) as the tool's result, which is what this cap then cuts for the model.
_OUT = "line of output\n" * 70_000 + "THE REAL END\n"
_CLIPPED, _ = _clip(_OUT)


@pytest.mark.asyncio
async def test_a_huge_exec_output_is_cut_for_the_model_and_paged_with_read_more():
    w = await _world()
    try:
        w.runner.exec_result = lambda argv: ExecResponse(
            outcome="completed", exit_code=0, stdout=_OUT, stderr="a warning\n"
        )
        model, seen = _script(
            _call("exec", command="cat big.txt"),
            _call("read_more", call="c1", **{"from": 5_000}),
            ModelResponse(parts=[TextPart("done")]),
        )
        result, audit_id = await _run(w, model)

        assert len(w.runner.execs) == 1  # read_more never ran the command again
        sent = _tool_returns(seen[1][0])[0]
        assert len(str(sent)) <= TOOL_RESULT_AUTO_NO_WINDOW_CHARS
        assert sent["exit_code"] == 0 and sent["stderr"] == "a warning\n"
        assert sent["stdout"].startswith("line of output\n")
        assert sent["stdout"].endswith("THE REAL END\n")  # the end survives both layers
        assert (
            _CLIPPED.endswith("THE REAL END\n")
            and len(_CLIPPED) <= ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS
        )
        assert "KB cut — call read_more with call=c1 to see the rest" in sent["stdout"]
        # read_more is offered only after the cut.
        assert "read_more" not in {t.name for t in seen[0][1].function_tools}
        assert "read_more" in {t.name for t in seen[1][1].function_tools}
        page = _tool_returns(seen[2][0])[1]
        assert page.startswith("[chars 5000-") and len(page) <= TOOL_RESULT_AUTO_NO_WINDOW_CHARS
        assert result.calls[0].tool_result["stdout"] == _CLIPPED
        assert result.calls[0].cut is not None

        async with w.maker() as s:
            payloads = (
                (
                    await s.execute(
                        select(AgentTraceEvent.payload)
                        .where(
                            AgentTraceEvent.audit_event_id == audit_id,
                            AgentTraceEvent.event_type == TraceEventType.TOOL_RESULT.value,
                        )
                        .order_by(AgentTraceEvent.sequence)
                    )
                )
                .scalars()
                .all()
            )
        assert payloads[0]["result"]["stdout"] == _CLIPPED  # the trace keeps the full result
        assert payloads[0]["model_cut"]["call"] == "c1"
        assert payloads[0]["model_cut"]["full_chars"] > len(_CLIPPED)
    finally:
        await w.engine.dispose()
