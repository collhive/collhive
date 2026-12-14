"""Pins for pydantic-ai behaviour changes (2.56 - 2.63) that could
shift what CollHive records or sends without any test noticing."""

import json
import uuid

from pydantic_ai.models._anthropic_schema_limits import exceeded_limit
from pydantic_ai.usage import RunUsage

from backend.agents._history import ratio_from_calls
from backend.agents.chat_policy import _PolicyVerdict
from backend.agents.llm import _usage_to_jsonable
from backend.agents.supervisor import _build_route_model, _Clarify


def test_strict_output_tools_stay_within_anthropic_schema_limits():
    """2.63 counts every strict schema in a request against Anthropic's grammar
    limits (an explicit `strict=True` over them raises ModelRequestRejectedError
    before the call). The Supervisor's `route` (a Literal over the selected
    personas, even 100 of them) and the guard's `policy_verdict` are the strict
    output tools we send; both must stay far inside."""
    ids = [str(uuid.uuid4()) for _ in range(100)]
    route = _build_route_model(ids).model_json_schema()
    verdict = _PolicyVerdict.model_json_schema()
    assert exceeded_limit([route], None) is None
    assert exceeded_limit([verdict], None) is None
    # `clarify` is a non-strict ToolOutput, so it does not count; strict ones together:
    assert exceeded_limit([route, verdict], None) is None
    assert _Clarify.model_json_schema()["properties"]


def test_usage_omitted_by_the_provider_serialises_as_json():
    """2.59 records a response whose provider omitted usage in
    `unmeasured_requests` (token totals stay 0, cost stays None). The usage dict
    we persist must stay JSON-serialisable with integer token counts."""
    usage = RunUsage(requests=1, unmeasured_requests=1)
    out = _usage_to_jsonable(usage)
    assert json.dumps(out)
    assert out["input_tokens"] == 0 and out["output_tokens"] == 0
    assert out["unmeasured_requests"] == 1
    assert out["cost"] is None


def test_calibration_ignores_a_call_whose_usage_was_omitted():
    measured = {"input_tokens": 1000, "requests": 1, "input_chars": 4000}
    omitted = {
        "input_tokens": 500,
        "requests": 1,
        "input_chars": 2000,
        "unmeasured_requests": 1,
    }
    assert ratio_from_calls([measured]) == (4.0, True)
    # A skewed omitted call would move the ratio if it were counted.
    skewed = {**omitted, "input_chars": 50000}
    assert ratio_from_calls([measured, skewed]) == (4.0, True)
    # Alone, it measures nothing.
    assert ratio_from_calls([skewed])[1] is False
