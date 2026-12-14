"""The shared MCP catalogue is protected from one employee's view.

A per-user static server (``native_mcp`` + ``static_api_key`` +
``credential_scope=per_user``) sends each employee's own credential on
their calls, but ``mcp_servers.capability_manifest`` is ONE catalogue for
everyone. Covers:

  1. ``PersonaSubagent._ensure_tool_in_manifest`` never fetches
     ``tools/list`` with the calling employee's credential for such a
     server, never writes the shared manifest, and the tool call is still
     attempted; a shared-key server and a no-auth server keep the one live
     refresh written back.
  2. A 401/403 from a per-user static server is recorded and given to the
     model as a refusal of the employee's own credential, naming the
     server and the tool — never carrying the credential. Other statuses
     and other servers keep today's text. When the policy does not retry
     the call (a mutating or unclassified tool), ``CredentialRefused`` is
     raised in place of the upstream error, with the same text and no
     chained upstream body.
"""

from __future__ import annotations

import logging
import os
import traceback
import uuid
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent, SubagentRunResult
from backend.agents.llm import _retry_feedback_of
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.mcp_client.client import McpCallError
from backend.services.mcp_credentials import CredentialRefused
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
    _set_supervisor_model,
    _store_user_credential,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_DISPATCH = "backend.automations.ai_step_dispatch"
_BASE = "backend.agents.groups.base"

CATALOGUE = {"tools": [{"name": "catalogue_tool"}]}
REFRESHED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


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


def _tool_loop_models(seen_retries: list[str] | None = None):
    """A FunctionModel pair: the tool loop calls the skill once, then stops;
    every later model call answers with fixed text. The retry prompts the
    tool loop was handed (what the model saw of a failed call) are appended
    to *seen_retries*."""
    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if seen_retries is not None and call_n[0] > 1:
            for part in messages[-1].parts if isinstance(messages[-1], ModelRequest) else []:
                if (retry := _retry_feedback_of(part)) is not None:
                    seen_retries.append(str(retry[0]))
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=info.function_tools[0].name)])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    return _resolve_model


async def _per_user_server_with_catalogue(db: AsyncSession) -> McpServer:
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    server.capability_manifest = CATALOGUE
    server.manifest_refreshed_at = REFRESHED_AT
    await db.flush()
    return server


async def _reread(db: AsyncSession, server_id: uuid.UUID) -> McpServer:
    db.expire_all()
    return (await db.execute(select(McpServer).where(McpServer.id == server_id))).scalar_one()


# ---------------------------------------------------------------------------
# 1. An employee's view never overwrites the catalogue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_user_missing_tool_is_called_without_refreshing_the_catalogue(db):
    """The full dispatch path: the skill declares ``test_tool``, which the
    shared catalogue does not list. No ``tools/list`` fetch is made with the
    employee's credential, the catalogue and its timestamp are untouched,
    and the call still reaches the upstream with the employee's header."""
    model = await _make_provider_and_model(db)
    await _set_supervisor_model(db, model.id)
    persona = await _make_group(db, model.id)
    server = await _per_user_server_with_catalogue(db)
    skill = await _make_skill(db, persona.id, server.id, "per-user-skill")
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill.id)
    await _store_user_credential(db, user.id, server.id, SECRET)

    fetches: list[dict] = []

    async def fake_fetch(base_url, **kwargs):
        fetches.append(kwargs)
        return {"tools": [{"name": "test_tool"}]}

    called: list[tuple[str, dict | None]] = []

    async def fake_call_tool(
        base_url, server_name, tool_name, arguments, *, auth_headers=None, **kw
    ):
        called.append((tool_name, auth_headers))
        return "tool result"

    resolve = _tool_loop_models()
    with (
        patch(f"{_BASE}.resolve_model", side_effect=resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=resolve),
        patch(f"{_BASE}.fetch_manifest", side_effect=fake_fetch),
        patch(f"{_BASE}.mcp_client.call_tool", side_effect=fake_call_tool),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid4(),
            skill_id=skill.id,
            prompt="call the tool",
        )
    await _drain_background_tasks()

    assert result.response == "tool loop done"  # the persona's own text
    assert fetches == []
    assert called == [("test_tool", {"Authorization": f"Bearer {SECRET}"})]
    stored = await _reread(db, server.id)
    assert stored.capability_manifest == CATALOGUE
    assert stored.manifest_refreshed_at == REFRESHED_AT


@pytest.mark.asyncio
async def test_per_user_ensure_tool_in_manifest_neither_fetches_nor_raises(db):
    """The method itself: it returns (the call proceeds), fetches nothing
    and leaves the row as it was."""
    server = await _per_user_server_with_catalogue(db)

    # Recorded, not raised: the method swallows a failed fetch, so an
    # AssertionError raised here would never reach the test.
    fetches: list[dict] = []

    async def fake_fetch(base_url, **kwargs):
        fetches.append(kwargs)
        return {"tools": [{"name": "missing_tool"}]}

    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())
    with patch(f"{_BASE}.fetch_manifest", side_effect=fake_fetch):
        await subagent._ensure_tool_in_manifest(
            server, "missing_tool", {"Authorization": f"Bearer {SECRET}"}, db
        )

    assert fetches == []
    stored = await _reread(db, server.id)
    assert stored.capability_manifest == CATALOGUE
    assert stored.manifest_refreshed_at == REFRESHED_AT


async def _no_auth_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Open Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type=None,
    )
    db.add(server)
    await db.flush()
    return server


@pytest.mark.parametrize("server_shape", ["shared_key", "no_auth"])
@pytest.mark.asyncio
async def test_other_servers_still_refresh_and_write_the_manifest(db, server_shape):
    if server_shape == "shared_key":
        server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    else:
        server = await _no_auth_server(db)
    server.capability_manifest = CATALOGUE
    server.manifest_refreshed_at = REFRESHED_AT
    await db.flush()

    refreshed = {"tools": [{"name": "catalogue_tool"}, {"name": "new_tool"}]}
    fetches: list[str] = []

    async def fake_fetch(base_url, **kwargs):
        fetches.append(base_url)
        return refreshed

    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())
    with patch(f"{_BASE}.fetch_manifest", side_effect=fake_fetch):
        await subagent._ensure_tool_in_manifest(server, "new_tool", None, db)
        with pytest.raises(ValueError, match="still absent"):
            await subagent._ensure_tool_in_manifest(server, "gone_tool", None, db)

    assert fetches == ["https://mcp.example.com", "https://mcp.example.com"]
    stored = await _reread(db, server.id)
    assert stored.capability_manifest == refreshed
    assert stored.manifest_refreshed_at is not None
    assert stored.manifest_refreshed_at > REFRESHED_AT


# ---------------------------------------------------------------------------
# 2. A refused call says whose credential was refused
# ---------------------------------------------------------------------------

UPSTREAM_BODY = f"invalid api key {SECRET}"  # an upstream that echoes the key back


async def _run_failing_call(db: AsyncSession, server: McpServer, exc: McpCallError, caplog):
    """Dispatch one call of ``test_tool`` on *server* that fails with *exc*;
    return what the model saw, the run's failed_calls, the step rows and the
    ERROR trace payloads."""
    model = await _make_provider_and_model(db)
    await _set_supervisor_model(db, model.id)
    persona = await _make_group(db, model.id)
    skill = await _make_skill(db, persona.id, server.id, f"skill-{uuid4().hex[:8]}")
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill.id)
    await _store_user_credential(db, user.id, server.id, SECRET)

    async def fake_call_tool(
        base_url, server_name, tool_name, arguments, *, auth_headers=None, **kw
    ):
        raise exc

    run_results: list[SubagentRunResult] = []
    original_run = PersonaSubagent.run

    async def spy_run(self, *args, **kwargs):
        result = await original_run(self, *args, **kwargs)
        run_results.append(result)
        return result

    seen_retries: list[str] = []
    resolve = _tool_loop_models(seen_retries)
    audit_event_id = uuid4()
    with (
        caplog.at_level(logging.DEBUG),
        patch(f"{_BASE}.resolve_model", side_effect=resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=resolve),
        patch(f"{_BASE}.mcp_client.call_tool", side_effect=fake_call_tool),
        patch.object(PersonaSubagent, "run", spy_run),
    ):
        await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=audit_event_id,
            skill_id=skill.id,
            prompt="call the tool",
        )
    await _drain_background_tasks()

    steps = (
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
    traces = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    (run_result,) = run_results
    return seen_retries, run_result.failed_calls, steps, traces


def _error_trace_texts(traces) -> list[str]:
    return [t.payload["error"] for t in traces if t.event_type == "error"]


@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.asyncio
async def test_per_user_refusal_names_server_tool_and_the_employees_credential(
    db, caplog, status_code
):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    exc = McpCallError(
        f"MCP server {server.display_name!r} returned {status_code}: {UPSTREAM_BODY}",
        status_code=status_code,
    )

    seen, failed_calls, steps, traces = await _run_failing_call(db, server, exc, caplog)

    [failed] = failed_calls
    message = failed["error"]
    assert "'Static Server'" in message  # the display name
    assert "'test_tool'" in message
    assert "employee's own credential" in message
    assert f"HTTP {status_code}" in message
    assert ("Connected Integrations" in message) is (status_code == 401)
    assert ("wrong or expired" in message) is (status_code == 401)

    # The same text reached the model, the step row and the ERROR trace.
    assert len(seen) == 1 and message in seen[0]
    [step] = steps
    assert step.status == "error"
    assert step.response_summary == message
    assert _error_trace_texts(traces) == [message]

    # The credential (echoed back by the upstream here) appears nowhere.
    assert SECRET not in message
    assert SECRET not in seen[0]
    for row in steps:
        assert SECRET not in str(row.arguments)
        assert SECRET not in (row.response_summary or "")
    for row in traces:
        assert SECRET not in str(row.payload)
    for record in caplog.records:
        assert SECRET not in record.getMessage(), (
            f"secret leaked into a log record: {record.getMessage()!r}"
        )


@pytest.mark.parametrize(
    ("scope", "status_code"),
    [("shared", 403), ("per_user", 500)],
    ids=["shared-key-403", "per-user-500"],
)
@pytest.mark.asyncio
async def test_other_refusals_keep_todays_text(db, caplog, scope, status_code):
    server = await _make_static_server(
        db,
        credential_scope=scope,
        static_api_key=SECRET if scope == "shared" else None,
    )
    original = f"MCP server {server.display_name!r} returned {status_code}"
    exc = McpCallError(original, status_code=status_code)

    seen, failed_calls, steps, traces = await _run_failing_call(db, server, exc, caplog)

    assert [f["error"] for f in failed_calls] == [original]
    assert len(seen) == 1 and original in seen[0]
    assert [s.response_summary for s in steps] == [original]
    assert _error_trace_texts(traces) == [original]


# --- the call is not retried: CredentialRefused replaces the upstream error


def _formatted_logs(caplog) -> list[str]:
    """Every record as a handler would write it — tracebacks included."""
    formatter = logging.Formatter("%(message)s")
    return [formatter.format(r) for r in caplog.records]


async def _run_unretried_call(
    db: AsyncSession, server: McpServer, exc: McpCallError, mutating: bool | None, caplog
):
    """Dispatch one call of a *mutating* (True) or unclassified (None) tool
    that fails with *exc*. Under the default ``retry_read_only`` policy it is
    not retried, so the run raises; return that exception and the ERROR
    trace texts and step summaries written for it."""
    model = await _make_provider_and_model(db)
    await _set_supervisor_model(db, model.id)
    persona = await _make_group(db, model.id)
    skill = await _make_skill(db, persona.id, server.id, f"skill-{uuid4().hex[:8]}")
    await db.execute(
        update(SkillTool).where(SkillTool.skill_id == skill.id).values(mutating=mutating)
    )
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill.id)
    await _store_user_credential(db, user.id, server.id, SECRET)

    async def fake_call_tool(
        base_url, server_name, tool_name, arguments, *, auth_headers=None, **kw
    ):
        raise exc

    resolve = _tool_loop_models()
    audit_event_id = uuid4()
    raised: BaseException | None = None
    with (
        caplog.at_level(logging.DEBUG),
        patch(f"{_BASE}.resolve_model", side_effect=resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=resolve),
        patch(f"{_BASE}.mcp_client.call_tool", side_effect=fake_call_tool),
    ):
        try:
            await run_library_skill_step(
                db=db,
                owner_id=user.id,
                persona_id=None,
                audit_event_id=audit_event_id,
                skill_id=skill.id,
                prompt="call the tool",
            )
        except Exception as e:  # noqa: BLE001 - the test inspects whatever escaped
            raised = e
    await _drain_background_tasks()
    steps = (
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
    traces = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    return raised, [s.response_summary for s in steps], _error_trace_texts(traces)


@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.parametrize("mutating", [True, None], ids=["mutating", "unclassified"])
@pytest.mark.asyncio
async def test_unretried_refusal_raises_credential_refused(db, caplog, mutating, status_code):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    upstream = f"MCP server {server.display_name!r} returned {status_code}: {UPSTREAM_BODY}"
    exc = McpCallError(upstream, status_code=status_code)

    raised, summaries, errors = await _run_unretried_call(db, server, exc, mutating, caplog)

    assert isinstance(raised, CredentialRefused), repr(raised)
    assert isinstance(raised, McpCallError)  # every existing handler still catches it
    assert raised.status_code == status_code
    text = str(raised)
    assert "'Static Server'" in text and "'test_tool'" in text
    assert f"HTTP {status_code}" in text
    assert UPSTREAM_BODY not in text and SECRET not in text
    # The step, the trace and the exception carry the same refusal text.
    assert summaries == [text]
    assert errors == [text]
    # No chained upstream error: a logger.exception/exc_info handler up the
    # stack prints the chain, and the upstream body echoes the credential.
    assert raised.__cause__ is None and raised.__suppress_context__ is True
    formatted = "".join(traceback.format_exception(raised))
    assert SECRET not in formatted and UPSTREAM_BODY not in formatted
    for line in _formatted_logs(caplog):
        assert SECRET not in line, f"secret leaked into a log record: {line!r}"
    employee = raised.employee_message
    assert employee.startswith("Static Server refused test_tool for your credential.")
    assert ("Connected Integrations" in employee) is (status_code == 401)
    assert "HTTP" not in employee and str(status_code) not in employee
    assert SECRET not in employee


@pytest.mark.asyncio
async def test_unretried_shared_key_403_keeps_the_upstream_error(db, caplog):
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    original = f"MCP server {server.display_name!r} returned 403"
    exc = McpCallError(original, status_code=403)

    raised, summaries, errors = await _run_unretried_call(db, server, exc, True, caplog)

    assert raised is exc
    assert not isinstance(raised, CredentialRefused)
    assert summaries == [original]
    assert errors == [original]


# ---------------------------------------------------------------------------
# 3. The dispatch-time live refresh reports removed tools in use
# ---------------------------------------------------------------------------


def _removed_in_use_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
        and r.getMessage().startswith("Manifest refresh for")
        and "removed tools still in use:" in r.getMessage()
    ]


async def _shared_key_server_used_by_a_skill(db: AsyncSession) -> McpServer:
    """A shared-key server whose cached manifest lists ``test_tool`` (declared
    by a shared skill) and ``unused_tool``."""
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    server.capability_manifest = {"tools": [{"name": "test_tool"}, {"name": "unused_tool"}]}
    model = await _make_provider_and_model(db)
    persona = await _make_group(db, model.id)
    await _make_skill(db, persona.id, server.id, "Declaring Skill")
    await db.flush()
    return server


async def _miss_and_refresh(db: AsyncSession, server: McpServer, refreshed: dict, caplog):
    async def fake_fetch(base_url, **kwargs):
        return refreshed

    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())
    with (
        caplog.at_level(logging.INFO),
        patch(f"{_BASE}.fetch_manifest", side_effect=fake_fetch),
    ):
        await subagent._ensure_tool_in_manifest(server, "new_tool", None, db)


@pytest.mark.asyncio
async def test_live_refresh_that_drops_a_tool_in_use_logs_one_warning(db, caplog):
    server = await _shared_key_server_used_by_a_skill(db)
    refreshed = {"tools": [{"name": "new_tool"}]}

    await _miss_and_refresh(db, server, refreshed, caplog)

    [message] = _removed_in_use_warnings(caplog)
    assert server.display_name in message
    assert "'test_tool' (used by skill 'Declaring Skill')" in message
    assert "unused_tool" not in message
    assert (await _reread(db, server.id)).capability_manifest == refreshed


@pytest.mark.asyncio
async def test_live_refresh_that_drops_nothing_in_use_logs_no_warning(db, caplog):
    server = await _shared_key_server_used_by_a_skill(db)
    refreshed = {"tools": [{"name": "test_tool"}, {"name": "new_tool"}]}

    await _miss_and_refresh(db, server, refreshed, caplog)

    assert _removed_in_use_warnings(caplog) == []
    assert (await _reread(db, server.id)).capability_manifest == refreshed


@pytest.mark.asyncio
async def test_live_refresh_whose_report_fails_still_writes_the_manifest(db, caplog):
    """The report query raising changes nothing the guard does: one WARNING
    says the check failed, the manifest is written as before, and the
    turn's session stays usable (the query ran in its own savepoint)."""
    server = await _shared_key_server_used_by_a_skill(db)
    refreshed = {"tools": [{"name": "new_tool"}]}

    async def failing_report(db_, server_id, previous, new):
        await db_.execute(
            select(McpServer).where(McpServer.display_name == "x").limit(-1)
        )  # SQL error

    with patch(
        "backend.services._manifest_removals.removed_tools_in_use", side_effect=failing_report
    ):
        await _miss_and_refresh(db, server, refreshed, caplog)

    failures = [r for r in caplog.records if "Could not check the manifest refresh" in r.message]
    assert len(failures) == 1
    assert _removed_in_use_warnings(caplog) == []
    assert (await _reread(db, server.id)).capability_manifest == refreshed
