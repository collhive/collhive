"""A failed model attempt (a retry, a backup after a
failure, a stream that dropped mid-answer) may have been billed by the provider
though the run reports no usage for it. Each one is recorded in ``usage_out``
as an unmeasured marker - no invented numbers - so the answer's cost is partial
(reason ``unmeasured``) and its tokens carry a "+"."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from backend.agents._history import HistoryFit, LoadedHistory
from backend.agents.llm import (
    Backup,
    _text_chunk_cb,
    run_agent_streaming,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
)
from backend.providers.labels import ModelLabel, tag_model
from backend.services.usage_boxes import UsageBoxes
from backend.services.usage_cost import ModelPrice, compute_usage_cost
from backend.services.usage_view import usage_from_row

pytestmark = pytest.mark.unattributed_model_calls("engine test: no turn, no trace")

FIRST = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
BACKUP = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
PRICES = {
    FIRST: ModelPrice(Decimal("1"), Decimal("2")),
    BACKUP: ModelPrice(Decimal("1"), Decimal("2")),
}


def _model(name, model_id, *, fail=False, drop_after_text=False):
    def fn(messages, info):
        if fail:
            raise ModelHTTPError(400, name, {"error": "no"})
        return ModelResponse(parts=[TextPart(content="ok")])

    async def stream_fn(messages, info):
        if drop_after_text:
            yield "half a sentence"
            raise ModelHTTPError(400, name, {"error": "dropped"})
        if fail:
            raise ModelHTTPError(400, name, {"error": "no"})
        yield "ok"

    model = FunctionModel(fn, stream_function=stream_fn, model_name=name)
    tag_model(model, ModelLabel(f"{name} (display)", name, model_id=model_id))
    return model


def _priced(usage_out):
    return compute_usage_cost({"calls": usage_out}, PRICES)


@pytest.mark.asyncio
async def test_a_failed_first_choice_is_recorded_unmeasured_before_the_backup_answers():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST, fail=True), output_type=str)
    await run_agent_with_retry_fallback(
        agent, "q", backups=[Backup.of(_model("backup", BACKUP))], usage_out=usage
    )
    assert len(usage) == 2
    failed, answered = usage
    assert failed["model_id"] == FIRST
    assert failed["unmeasured_requests"] == 1
    assert (failed["input_tokens"], failed["output_tokens"]) == (0, 0)
    assert failed["kind"] == "failed_attempt"
    assert answered["model_id"] == BACKUP and not answered.get("unmeasured_requests")

    snap = _priced(usage)
    assert snap.partial is True
    assert snap.details[0]["partial_reason"] == "unmeasured"


@pytest.mark.asyncio
async def test_a_clean_run_records_no_marker():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST), output_type=str)
    await run_agent_with_retry_fallback(agent, "q", usage_out=usage)
    assert len(usage) == 1
    assert _priced(usage).partial is False


@pytest.mark.asyncio
async def test_the_streaming_walk_records_a_failed_first_choice_too():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST, fail=True), output_type=str)
    await run_agent_streaming_fallback(
        agent, "q", backups=[Backup.of(_model("backup", BACKUP))], usage_out=usage
    )
    assert [u.get("kind") for u in usage] == ["failed_attempt", None]
    assert _priced(usage).partial is True


@pytest.mark.asyncio
async def test_a_mid_stream_drop_and_its_regeneration_is_partial():
    """The answer dropped after text reached the client, then a backup
    wrote it again: the dropped attempt's tokens are unknown, so the result is
    partial with reason ``unmeasured`` and the line shows the "+"."""
    usage: list[dict] = []
    seen: list[str] = []

    async def cb(chunk: str) -> None:
        seen.append(chunk)

    token = _text_chunk_cb.set(cb)
    try:
        agent = Agent(_model("first", FIRST, drop_after_text=True), output_type=str)
        with pytest.raises(ModelHTTPError):
            await run_agent_streaming(agent, "q", usage_out=usage)
        # the regeneration, on the backup
        backup_agent = Agent(_model("backup", BACKUP), output_type=str)
        await run_agent_streaming(
            backup_agent,
            "q",
            usage_out=usage,
            history_fit=HistoryFit(LoadedHistory([]), kind="regenerate"),
        )
    finally:
        _text_chunk_cb.reset(token)

    assert [u.get("kind") for u in usage] == ["failed_attempt", "regenerate"]
    snap = _priced(usage)
    assert snap.partial is True
    assert snap.details[0]["partial_reason"] == "unmeasured"
    wire = usage_from_row(
        {"calls": usage},
        cost_usd=snap.cost_usd,
        cost_partial=snap.partial,
        cost_details=snap.details,
        visibility=UsageBoxes(tokens=True),
    )
    assert wire["tokens_partial"] is True


@pytest.mark.asyncio
async def test_a_failure_that_is_not_the_models_adds_no_marker():
    usage: list[dict] = []

    def fn(messages, info):
        raise RuntimeError("a bug in a tool, not the provider")

    agent = Agent(FunctionModel(fn, model_name="x"), output_type=str)
    with pytest.raises(RuntimeError):
        await run_agent_with_retry_fallback(agent, "q", usage_out=usage)
    assert usage == []
