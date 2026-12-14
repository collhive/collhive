"""Every per-call usage entry names the model that made the call,
its role (first choice or backup N) and, for a regeneration, its kind - what
the audit row's cost snapshot and the per-answer breakdown are built from."""

from __future__ import annotations

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from backend.agents._history import HistoryFit, LoadedHistory
from backend.agents.llm import (
    Backup,
    run_agent_streaming_fallback,
    run_agent_with_retry_fallback,
)
from backend.providers.labels import ModelLabel, tag_model

pytestmark = pytest.mark.unattributed_model_calls("engine test: no turn, no trace")

FIRST_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
BACKUP_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _model(name: str, model_id: str | None, *, fail: bool = False) -> FunctionModel:
    def fn(messages, info):
        if fail:
            raise ModelHTTPError(400, name, {"error": "no"})
        return ModelResponse(parts=[TextPart(content="ok")])

    async def stream_fn(messages, info):
        if fail:
            raise ModelHTTPError(400, name, {"error": "no"})
        yield "ok"

    model = FunctionModel(fn, stream_function=stream_fn, model_name=name)
    tag_model(model, ModelLabel(f"{name} (display)", name, model_id=model_id))
    return model


@pytest.mark.asyncio
async def test_the_entry_names_the_model_and_a_primary_role():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST_ID), output_type=str)
    await run_agent_with_retry_fallback(agent, "q", usage_out=usage, agent_purpose="route")
    (entry,) = usage
    assert entry["model_id"] == FIRST_ID
    assert entry["model"] == "first (display)"
    assert entry["role"] == "primary"
    assert "backup_position" not in entry
    assert "kind" not in entry
    assert entry["agent_purpose"] == "route"


@pytest.mark.asyncio
async def test_a_call_answered_by_a_backup_is_the_backups_with_its_position():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST_ID, fail=True), output_type=str)
    await run_agent_with_retry_fallback(
        agent,
        "q",
        backups=[Backup.of(_model("backup", BACKUP_ID), model_id=None)],
        usage_out=usage,
    )
    # The failed first choice is an unmeasured marker; the backup answered
    marker, entry = usage
    assert marker["model_id"] == FIRST_ID and marker["kind"] == "failed_attempt"
    assert entry["model_id"] == BACKUP_ID
    assert entry["role"] == "backup"
    assert entry["backup_position"] == 1


@pytest.mark.asyncio
async def test_the_streaming_walk_records_the_model_too():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST_ID, fail=True), output_type=str)
    await run_agent_streaming_fallback(
        agent, "q", backups=[Backup.of(_model("backup", BACKUP_ID))], usage_out=usage
    )
    _marker, entry = usage
    assert entry["model_id"] == BACKUP_ID
    assert entry["role"] == "backup"


@pytest.mark.asyncio
async def test_a_regeneration_call_is_marked():
    usage: list[dict] = []
    agent = Agent(_model("first", FIRST_ID), output_type=str)
    await run_agent_with_retry_fallback(
        agent,
        "q",
        history_fit=HistoryFit(LoadedHistory([]), kind="regenerate"),
        usage_out=usage,
    )
    assert usage[0]["kind"] == "regenerate"


@pytest.mark.asyncio
async def test_an_untagged_model_has_no_id_and_is_named_by_its_identifier():
    usage: list[dict] = []

    def fn(messages, info):
        return ModelResponse(parts=[TextPart(content="ok")])

    agent = Agent(FunctionModel(fn, model_name="plain"), output_type=str)
    await run_agent_with_retry_fallback(agent, "q", usage_out=usage)
    assert usage[0]["model_id"] is None
    assert usage[0]["model"] == "plain"
