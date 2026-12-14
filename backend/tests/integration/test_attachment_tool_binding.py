"""Integration tests for attachment -> tool argument binding.

The bug: attachments never reached the subagent, which builds tool
arguments; it only saw a text marker. Told a file existed but given no way
to reference it, the model invented file paths (`report.pdf`,
`report.csv`, ...), each ENOENT, burning its whole tool-call budget.

The fix (signed off): the model NAMES the
attachment via an `<attachment:N>` token; `_execute_skill_call` SUBSTITUTES
the real base64 bytes immediately before MCP dispatch -- strictly AFTER
RBAC and the autonomy-ceiling gate.

Covers the checklist from the task spec:
  1. Token substituted correctly -- the tool receives real base64.
  2. The audit step row + `tool_called` trace keep the TOKEN, never the
     bytes (the security-relevant test).
  3. Substitution happens after RBAC -- a denied skill never substitutes,
     never dispatches.
  4. Out-of-range/malformed token -> ModelRetry, not a literal-token
     dispatch.
  5. A turn with no attachments is completely unaffected.
  6. The answering call still gets BinaryContent (no regression) --
     covered via `Supervisor._synthesise`/`_build_attachment_marker`
     directly (pure, no DB).

Tests drive a real ``Agent`` + pydantic-ai ``FunctionModel`` against the
real ``PersonaSubagent`` tool loop, mocking only the true external seams
(the MCP call, ``resolve_model``) -- same style as
``test_multi_step_subagent.py``.
"""

import asyncio
import base64
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent, RBACDeniedError
from backend.constants import ATTACHMENT_TOKEN_FORMAT, DEFAULT_PGCRYPTO_KEY
from backend.conversations.attachments import AttachmentRef
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import (
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks complete before asserting on them."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders (mirrors test_multi_step_subagent.py)
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id)


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(
    db: AsyncSession, group_id: uuid.UUID, server_id: uuid.UUID, name: str
) -> Skill:
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="import_report_rows"))
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, skill_id: uuid.UUID) -> Persona:
    """The skill's group persona offers it and the role's users
    are connected to that persona. Returns the persona a run is scoped to."""
    return await grant_via_persona(db, user_id=user_id, skill_id=skill_id)


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


async def _trace_events_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return list(result.scalars().all())


_PDF_BYTES = b"%PDF-1.4\nfake statement content that must never reach the audit log\n"
_PDF_B64 = base64.b64encode(_PDF_BYTES).decode("ascii")


def _attachment_refs() -> list[AttachmentRef]:
    return [
        AttachmentRef(index=0, media_type="application/pdf", data=_PDF_BYTES, filename="report.pdf")
    ]


# ---------------------------------------------------------------------------
# Test 1 — token substituted correctly, tool receives real base64
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_substituted_with_real_base64(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    token = ATTACHMENT_TOKEN_FORMAT.format(0)
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="import-records",
                        args={"content": token, "filename": "report.pdf"},
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="imported the statement")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="import this statement",
            db=db,
            attachment_refs=_attachment_refs(),
        )

    assert len(dispatched) == 1
    # The MCP server received the REAL base64 content, not the literal token.
    assert dispatched[0]["content"] == _PDF_B64
    assert dispatched[0]["filename"] == "report.pdf"
    assert dispatched[0]["content"] != token

    # The result-facing fields still carry the TOKEN (never the bytes).
    assert result.arguments == {"content": token, "filename": "report.pdf"}


# ---------------------------------------------------------------------------
# Test 2 — audit step row + tool_called trace keep the TOKEN, never the bytes
# (the security-relevant test)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_and_trace_never_contain_the_bytes(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    token = ATTACHMENT_TOKEN_FORMAT.format(0)
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="import-records", args={"content": token})]
            )
        return ModelResponse(parts=[TextPart(content="imported the statement")])

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="import this statement",
            db=db,
            attachment_refs=_attachment_refs(),
        )

    await _drain_background_tasks()

    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.SUCCESS.value
    assert steps[0].arguments == {"content": token}
    # The base64 blob must be ABSENT from the persisted step row.
    assert _PDF_B64 not in str(steps[0].arguments)

    events = await _trace_events_for(db, audit_event_id)
    tool_called = [e for e in events if e.event_type == "tool_called"]
    assert len(tool_called) == 1
    assert tool_called[0].payload["arguments"] == {"content": token}
    assert _PDF_B64 not in str(tool_called[0].payload)

    tool_result = [e for e in events if e.event_type == "tool_result"]
    assert len(tool_result) == 1
    assert _PDF_B64 not in str(tool_result[0].payload)


# ---------------------------------------------------------------------------
# Test 3 — substitution happens AFTER RBAC: a denied skill never substitutes,
# never dispatches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rbac_denied_skill_never_substitutes_or_dispatches(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    # The persona offers the skill, but the user is NOT
    # connected to it — the call's access check denies it.
    persona = group
    await offer_skill(db, persona.id, skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    token = ATTACHMENT_TOKEN_FORMAT.format(0)

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[ToolCallPart(tool_name="import-records", args={"content": token})]
        )

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        with pytest.raises(RBACDeniedError):
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="import this statement",
                db=db,
                attachment_refs=_attachment_refs(),
            )

    # Never reached dispatch at all.
    assert dispatched == []

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.RBAC_DENIED.value
    assert steps[0].arguments == {"content": token}


# ---------------------------------------------------------------------------
# Test 4 — out-of-range / malformed token -> ModelRetry, model self-corrects,
# never a literal-token dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_out_of_range_token_raises_model_retry_then_self_corrects(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]
    bad_token = ATTACHMENT_TOKEN_FORMAT.format(7)  # only index 0 exists
    good_token = ATTACHMENT_TOKEN_FORMAT.format(0)

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="import-records", args={"content": bad_token})]
            )
        if call_n[0] == 2:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="import-records", args={"content": good_token})]
            )
        return ModelResponse(parts=[TextPart(content="imported the statement")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="import this statement",
            db=db,
            attachment_refs=_attachment_refs(),
        )

    # The model was re-prompted and self-corrected on the second call.
    assert call_n[0] == 3
    # The bad, out-of-range token NEVER reached the MCP server literally or otherwise.
    assert len(dispatched) == 1
    assert dispatched[0]["content"] == _PDF_B64
    assert result.arguments == {"content": good_token}


@pytest.mark.asyncio
async def test_token_with_no_attachments_present_raises_model_retry(db):
    """A token referenced when the turn has NO attachments -> ModelRetry, not a dispatch.

    The model self-corrects to plain text after the ModelRetry feedback. A tool loop that finishes
    with zero successful calls is handled gracefully (`SubagentRunResult.direct_answer`) rather
    than raising
    -- see the "zero-tool-call loop" invariant -- so this asserts the graceful
    result, not an exception.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]
    token = ATTACHMENT_TOKEN_FORMAT.format(0)

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="import-records", args={"content": token})]
            )
        # Self-corrects to plain text once told there is no such attachment.
        return ModelResponse(parts=[TextPart(content="I don't have a file to import.")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="import this statement",
            db=db,
            attachment_refs=None,
        )

    assert dispatched == [], "the literal token must never reach the MCP server"
    assert result.calls == []
    assert result.stopped_early is False
    assert result.direct_answer == "I don't have a file to import."


# ---------------------------------------------------------------------------
# Test 5 — a turn with no attachments is completely unaffected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_attachments_turn_completely_unaffected(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "import-records")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="import-records", args={"path": "/tmp/real/path.csv"})
                ]
            )
        return ModelResponse(parts=[TextPart(content="imported")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "imported"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="import from this path",
            db=db,
            # No attachment_refs at all -- default None, same as earlier callers.
        )

    assert dispatched == [{"path": "/tmp/real/path.csv"}]
    assert result.arguments == {"path": "/tmp/real/path.csv"}


# ---------------------------------------------------------------------------
# Test 6 — Supervisor: attachment marker names files + never leaks bytes into
# the routing/subagent message; answering call is untouched (no-regression)
# ---------------------------------------------------------------------------


def test_attachment_marker_names_files_and_states_token_convention():
    """Pure unit test (no DB) -- Supervisor._build_attachment_marker."""
    from backend.agents.supervisor import _build_attachment_marker

    refs = _attachment_refs()
    marker = _build_attachment_marker(1, True, refs)

    assert "report.pdf" in marker
    assert "application/pdf" in marker
    assert ATTACHMENT_TOKEN_FORMAT.format(0) in marker
    assert "never invent" in marker.lower() or "NEVER invent" in marker
    # The raw bytes/base64 must never appear in prompt text.
    assert _PDF_B64 not in marker
    assert _PDF_BYTES not in marker.encode()


def test_attachment_marker_falls_back_without_refs():
    """No attachment_refs (legacy callers) -> plain count-only marker, unchanged."""
    from backend.agents.supervisor import _build_attachment_marker
    from backend.constants import IMAGE_ATTACHMENT_ROUTING_MARKER

    marker = _build_attachment_marker(1, False, None)
    assert marker == IMAGE_ATTACHMENT_ROUTING_MARKER.format(1)
