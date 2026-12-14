"""The end-of-turn scrub and the secret noting."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

import backend.admin_agent.tools as admin_tools  # noqa: F401
from backend.admin_agent.scrub import DEBUG_TRUNCATION_CHARS, REDACTED, scrub, scrub_text
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool, turn_secret_values

SECRET = "sk-live-correct-horse-9876"


def test_a_debug_string_cut_inside_a_secret_loses_its_partial_tail():
    cut = ("x" * 480 + SECRET)[:500]  # the 500-char debug cut falls inside the secret
    assert SECRET not in cut and cut.endswith(SECRET[:20])
    out = scrub({"content": cut}, [SECRET], truncated_at=DEBUG_TRUNCATION_CHARS)
    assert SECRET[:6] not in out["content"] and out["content"].endswith(REDACTED)


def test_ordinary_text_is_never_cut_by_the_partial_tail_rule():
    # A string that merely ends like the start of a secret.
    assert scrub_text("Open http://localhost:8080", ["80801234"]) == "Open http://localhost:8080"
    assert scrub_text("since 2026", ["2026-key-abcdef"]) == "since 2026"
    action = {"route": "/admin/tools/services"}
    assert scrub(action, ["services-api-token-1"]) == action
    # ... and a string of another length is not a truncation, even in a debug payload.
    short = {"content": "ends with " + SECRET[:8]}
    assert scrub(short, [SECRET], truncated_at=DEBUG_TRUNCATION_CHARS) == short


def test_scrub_walks_nested_json():
    out = scrub({"a": [{"b": f"x {SECRET}"}], "n": 3}, [SECRET])
    assert out == {"a": [{"b": f"x {REDACTED}"}], "n": 3}


@pytest.mark.asyncio
async def test_a_number_sent_as_a_secret_is_noted_for_the_scrub():
    sink: list[str] = []
    token = turn_secret_values.set(sink)
    try:
        tool = get_admin_tool("set_service_secret")
        ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
        with patch("backend.admin_agent.tools.wrapper.write_trace_event"):
            await run_admin_tool(
                tool,
                {"service_id": str(uuid.uuid4()), "name": "PIN", "value": 482910552},
                actor=None,
                audit_ctx=ctx,  # type: ignore[arg-type]
            )
    finally:
        turn_secret_values.reset(token)
    assert sink == ["482910552"]


def test_the_debug_cut_size_is_the_one_llm_py_cuts_at():
    from pydantic_ai.messages import ModelResponse, TextPart

    from backend.admin_agent.scrub import DEBUG_TRUNCATION_CHARS
    from backend.agents.llm import _messages_to_debug

    cut = _messages_to_debug([ModelResponse(parts=[TextPart(content="z" * 5000)])])
    assert len(cut[0]["content"]) == DEBUG_TRUNCATION_CHARS
