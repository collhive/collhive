"""A chat tool call through the real chokepoint, over the real MCP transport.

``PersonaSubagent._execute_skill_call`` — the one function every chat (and
automation) tool call goes through: access check, ceiling, dispatch, trace
and audit — runs unpatched down to the wire: ``backend.mcp_client.client`` and
``backend.mcp_client.transport`` (the ``mcp`` SDK) talk to a fake Streamable HTTP
server with SSE replies (``backend/tests/fixtures/fake_mcp_server.py``).
Covers the success path with the employee's own credential on every request
(identity proxying), and a 401 + ``WWW-Authenticate`` from a per-user static
server still becoming the ``CredentialRefused``.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ToolErrorPolicy,
)
from backend.db.models.configuration import SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.services.mcp_credentials import CredentialRefused
from backend.tests.fixtures.fake_mcp_server import FakeMcpServer
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_mcp_static_credentials import (
    SECRET,
    _drain_background_tasks,
    _grant,
    _make_group,
    _make_provider_and_model,
    _make_role_user,
    _make_skill,
    _make_static_server,
    _store_user_credential,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


async def _setup(db, *, mutating: bool = False):
    model = await _make_provider_and_model(db)
    persona = await _make_group(db, model.id)
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    skill = await _make_skill(db, persona.id, server.id, f"skill-{uuid.uuid4().hex[:8]}")
    await db.execute(
        update(SkillTool).where(SkillTool.skill_id == skill.id).values(mutating=mutating)
    )
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill.id)
    await _store_user_credential(db, user.id, server.id, SECRET)
    return persona, server, skill, user


async def _call(db, persona, server, skill, user, audit_event_id, calls, failed_calls):
    return await PersonaSubagent(persona.id, skill.id)._execute_skill_call(
        skill,
        {"q": "collhive"},
        mcp_server_id=server.id,
        mcp_tool="test_tool",
        user_id=user.id,
        audit_event_id=audit_event_id,
        db=db,
        persona=persona,
        server_name=server.display_name,
        seq_ref=[0],
        position_ref=[0],
        calls=calls,
        failed_calls=failed_calls,
        tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
    )


async def _steps(db, audit_event_id):
    return (
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_a_chat_tool_call_reaches_a_streamable_http_server_over_sse(db, monkeypatch):
    persona, server, skill, user = await _setup(db)
    fake = FakeMcpServer(
        lambda method, params: {"content": [{"type": "text", "text": "found 3 repos"}]},
        reply="sse",
        events_before=[
            {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": 1, "progress": 1},
            },
        ],
        require_bearer=SECRET,
    ).install(monkeypatch)
    audit_event_id = uuid.uuid4()
    calls: list = []

    result = await _call(db, persona, server, skill, user, audit_event_id, calls, [])
    await _drain_background_tasks()

    assert result == {"content": [{"type": "text", "text": "found 3 repos"}]}
    [call] = fake.hits("tools/call")
    assert call.body["params"] == {"name": "test_tool", "arguments": {"q": "collhive"}}
    # The employee's own credential on every request of the operation.
    assert {h.headers.get("authorization") for h in fake.log} == {f"Bearer {SECRET}"}
    assert [c.mcp_tool for c in calls] == ["test_tool"]
    [step] = await _steps(db, audit_event_id)
    assert step.status == "success"
    assert "found 3 repos" in step.response_summary


@pytest.mark.asyncio
async def test_an_upstream_401_still_becomes_the_per_user_credential_refusal(db, monkeypatch):
    persona, server, skill, user = await _setup(db, mutating=True)  # not retried
    FakeMcpServer(
        require_bearer="someone-elses-key",
        www_authenticate='Bearer error="invalid_token"',
        refusal_message=f"invalid api key {SECRET}",
    ).install(monkeypatch)
    audit_event_id = uuid.uuid4()

    with pytest.raises(CredentialRefused) as exc_info:
        await _call(db, persona, server, skill, user, audit_event_id, [], [])
    await _drain_background_tasks()

    refusal = exc_info.value
    assert refusal.status_code == 401
    assert "HTTP 401" in str(refusal) and SECRET not in str(refusal)
    [step] = await _steps(db, audit_event_id)
    assert step.status == "error"
    assert step.response_summary == str(refusal)
