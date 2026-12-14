"""The admin helpers that hold their caller's DB
session across a model call name it for the retry waits
(``release_session_during_retry_waits``), so a busy model never pins that
connection "idle in transaction" — wrapper discovery (``_llm_extract``,
behind ``discover_from_url`` / ``discover_from_cli_help``), the single
operation autofill and the skill-description draft.

The model is a test double that records which session the engine would
commit before a retry wait, then fails (a non-retryable error) — what is
under test is that the wrap is entered around the call, with THEIR ``db``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents import llm
from backend.agents.backups import ResolvedModels
from backend.agents.llm import BackupList

pytestmark = pytest.mark.unattributed_model_calls("admin helpers called with no turn trace")


class _Stop(Exception):
    pass


def _recording_model(seen: list[object]) -> FunctionModel:
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(llm._retry_wait_session.get())
        raise _Stop

    return FunctionModel(fn)


def _patched(module: str, seen: list[object]):
    model = _recording_model(seen)
    return (
        patch(
            f"{module}.require_admin_agent_models",
            new=AsyncMock(return_value=ResolvedModels(model, BackupList(), uuid4())),
        ),
        patch(f"{module}.resolve_model", new=AsyncMock(return_value=model)),
    )


@pytest.mark.asyncio
async def test_wrapper_discovery_extraction_names_the_callers_session():
    from backend.admin_agent import wrapper_discovery

    db, seen = object(), []
    a, b = _patched("backend.admin_agent.wrapper_discovery", seen)
    with a, b, pytest.raises(_Stop):
        await wrapper_discovery._llm_extract("GET /users lists users", "http", db)
    assert seen == [db]


@pytest.mark.asyncio
async def test_single_operation_autofill_names_the_callers_session():
    from backend.admin_agent import wrapper_discovery

    db, seen = object(), []
    a, b = _patched("backend.admin_agent.wrapper_discovery", seen)
    with a, b, pytest.raises(_Stop):
        await wrapper_discovery.discover_single_operation(
            operation_name="list-users",
            base_url="https://api.example",
            transport="http",
            api_name=None,
            hint=None,
            db=db,
        )
    assert seen == [db]


@pytest.mark.asyncio
async def test_skill_description_draft_names_the_callers_session():
    from backend.admin_agent import skill_description

    db, seen = object(), []
    a, b = _patched("backend.admin_agent.skill_description", seen)
    with a, b, pytest.raises(_Stop):
        await skill_description.draft_skill_description("t_alpha", "Lists things", None, db)
    assert seen == [db]
