"""Unit tests for ``require_admin_agent_models`` (re-keyed onto
the model lists).

The shared "the Admin Assistant's model list, or ``ValueError``" helper the
three ``backend/admin_agent/`` callers (``agent.py``, ``skill_description.py``,
``wrapper_discovery.py``) use, exercised with ``resolve_system_models``
replaced. The callers themselves are exercised end-to-end against a real
Postgres by the integration suites (``test_admin_agent_tool_loop.py``,
``test_wrapper_discovery.py``, ``test_admin_agent_ws_confirm.py``,
``test_llm_call_hygiene.py``, ``test_skills_service.py``,
``test_api_wrappers_service.py``); ``resolve_model`` stays a direct argument at
each call site so those suites' patches of it keep working.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from backend.agents.backups import ResolvedModels, require_admin_agent_models
from backend.agents.llm import BackupList
from backend.db.constants import SystemModelSetting


@pytest.mark.asyncio
async def test_returns_the_resolved_admin_assistant_models():
    resolved = ResolvedModels(object(), BackupList(), uuid4())
    resolve = AsyncMock()
    with patch(
        "backend.agents.backups.resolve_system_models", new=AsyncMock(return_value=resolved)
    ) as inner:
        got = await require_admin_agent_models(object(), resolve=resolve)  # type: ignore[arg-type]
    assert got is resolved
    # The Admin Assistant's list, resolved with the caller's own resolve_model.
    assert inner.await_args.args[1] == SystemModelSetting.ADMIN_AGENT
    assert inner.await_args.kwargs == {"resolve": resolve}


@pytest.mark.asyncio
async def test_raises_valueerror_with_exact_message_when_the_list_is_empty():
    with (
        patch("backend.agents.backups.resolve_system_models", new=AsyncMock(return_value=None)),
        pytest.raises(
            ValueError, match="Studio Assistant model is not configured in system_config"
        ),
    ):
        await require_admin_agent_models(object(), resolve=AsyncMock())  # type: ignore[arg-type]
