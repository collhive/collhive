"""An automation AI step whose model runs out of output room:
the step retries once on the same model, then runs on the persona's backup;
with no backup it fails like any model failure (the run's normal, generic
failure text — no new automation behaviour)."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import LLMTransientError
from backend.db.constants import AiStepSource
from backend.tests.fixtures.persona_access import set_persona_backups
from backend.tests.integration.test_persona_consult import _build_world
from backend.tests.integration.test_retry_wait_holds_no_connection import (  # noqa: F401
    _truncate_after,
)
from backend.tests.integration.test_tool_call_limits import ASYNC_URL, _drain_background_tasks

pytestmark = [
    pytest.mark.default_own_automation_persona,
    pytest.mark.usefixtures("one_retry_test_doubles"),
    pytest.mark.usefixtures("_truncate_after"),
]


def _model(steps: list[str]) -> FunctionModel:
    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = steps[len(calls)]
        calls.append(1)
        if step == "length":
            return ModelResponse(parts=[], finish_reason="length")
        return ModelResponse(parts=[TextPart(step)])

    fn.calls = calls  # type: ignore[attr-defined]
    return FunctionModel(fn)


async def _run_step(primary: FunctionModel, backup: FunctionModel | None) -> Any:
    from backend.automations.runner import _execute_ai_step

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        w = await _build_world(s)
        if backup is not None:
            await set_persona_backups(s, w.persona_a.id, [w.model_b.id])
        await s.commit()

    async def _resolve(model_id, _db):
        return primary if model_id == w.model_a.id else backup

    async def _no_persist(db, conversation, content, *, automation_run_id=None):
        return None

    class _Automation:
        id = uuid.uuid4()
        name = "digest"

    try:
        async with maker() as step_db:
            with (
                patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
                patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve),
                patch("backend.automations.runner.persist_user_message", side_effect=_no_persist),
                patch(
                    "backend.automations.runner.persist_assistant_message",
                    side_effect=_no_persist,
                ),
                patch("backend.automations.runner.write_audit_event"),
                patch("backend.agents.llm.random.uniform", return_value=0.001),
            ):
                return await _execute_ai_step(
                    step_db,
                    automation=_Automation(),
                    automation_instance_id=uuid.uuid4(),
                    owner_id=w.user.id,
                    user_role_name="user",
                    conversation=object(),
                    ceiling="read_only",
                    prompt="Summarise today.",
                    automation_run_id=uuid.uuid4(),
                    trigger="scheduled",
                    source=AiStepSource.FREE_PROMPT,
                    source_skill_id=None,
                    run_persona_id=w.persona_a.id,
                )
    finally:
        await _drain_background_tasks()
        await engine.dispose()


@pytest.mark.asyncio
async def test_an_ai_step_retries_once_then_runs_on_the_personas_backup():
    primary = _model(["length", "length", "WRONG: a third attempt"])
    backup = _model(["Here is your digest."])
    out = await _run_step(primary, backup)
    assert out == "Here is your digest."
    assert (len(primary.function.calls), len(backup.function.calls)) == (2, 1)


@pytest.mark.asyncio
async def test_an_ai_step_with_no_backup_fails_as_a_model_failure():
    primary = _model(["length", "length"])
    with pytest.raises(LLMTransientError) as raised:
        await _run_step(primary, None)
    assert raised.value.error_kind == "output_limit"
    assert len(primary.function.calls) == 2
