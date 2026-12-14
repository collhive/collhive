"""Integration tests for a persona-scoped run's models (the skill-group fallback; one list per
setting).

A subagent run (``PersonaSubagent``) uses ONE ordered model list: the
skill's own list when it has one, else the persona's — nothing else. The run
starts on the first usable model of the expanded list and the models after it
are the fallbacks
(``backend.agents.groups.base.resolve_persona_skill_models``).

Covers:
  Resolution:
    - a skill with its own list runs on THAT list alone;
    - without one the persona's list is used;
    - an empty list -> ModelNotFoundError (no other fallback exists);
    - the backups are the rest of the list that supplied the model.
  Agent-level:
    1. Persona WITH backup: primary fails (LLMTransientError) → retry on
       backup → turn succeeds + llm_fallback trace event emitted.
    2. Persona WITHOUT backup: LLMTransientError propagates unchanged.
    3. Backup set but resolve_model raises ModelUnavailableError: proceed
       without fallback — no crash, primary still runs normally.
  Admin API (``/api/admin/personas``):
    4. POST with a valid two-entry ``models`` list → 201 + persisted in order.
    5. POST with a bogus model UUID → 422 (the shared validation).
    6. PATCH with models: null → refused (a persona always needs a model).
    7. PATCH omitting models → untouched.
"""

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent, resolve_persona_skill_models
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider, ModelChain, ModelChainMember
from backend.main import create_app
from backend.providers.registry import ModelNotFoundError, ModelUnavailableError
from backend.tests.fixtures.model_lists import set_skill_models
from backend.tests.fixtures.persona_access import (
    connect,
    offer_skill,
    set_persona_backups,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Model-fn helpers (real Agent + FunctionModel, not a mocked
# Agent class, so the tool loop's real dispatch/RBAC/audit wrapper still runs)
# ---------------------------------------------------------------------------


def _always_fails_fn(status_code: int = 503, model_name: str = "primary"):
    """FunctionModel fn that always raises a transient ModelHTTPError."""

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=status_code, model_name=model_name, body="boom")

    return model_fn


def _one_shot_tool_call_fn(tool_name: str):
    """FunctionModel fn: call *tool_name* once, then finish with text."""
    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    return model_fn


# ---------------------------------------------------------------------------
# Per-test transactional DB session
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Helpers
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
        provider_id=provider_id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    return model


async def _make_skill(
    db: AsyncSession,
    server_id: uuid.UUID,
    name: str | None = None,
    *,
    models: list[uuid.UUID] | None = None,
) -> Skill:
    """A skill; *models* — its own model list (the override)."""
    skill = Skill(
        name=name or f"skill-{uuid.uuid4()}",
        display_name="Test Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, *(models or []))
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="test_tool"))
    await db.flush()
    return skill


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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_persona(
    db: AsyncSession,
    skill: Skill,
    user: User,
    *,
    model_id: uuid.UUID | None,
    backup_model_id: uuid.UUID | None,
) -> Persona:
    """The persona the run is scoped to: offers *skill*, *user* connected,
    carrying the primary and (optional) backup model."""
    persona = Persona(name=f"persona-{uuid.uuid4()}")
    db.add(persona)
    await db.flush()
    # The persona's list: its model, then (optionally) the backup.
    await set_persona_models(
        db,
        persona.id,
        *[m for m in (model_id, backup_model_id) if m is not None],
    )
    await offer_skill(db, persona.id, skill.id)
    await connect(db, user.id, persona.id)
    return persona


def _make_app(user: User, db: AsyncSession):
    """Build a test app with user + DB overrides injected."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


# ---------------------------------------------------------------------------
# Unit/agent-level tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backup_model_used_when_primary_fails(db):
    """Persona with backup: primary tool-loop call fails → backup called → turn succeeds.

    The fallback is the next model of the persona's list.

    Drives a real Agent + FunctionModel per model id (mocking
    Agent away would skip the real tool-loop/dispatch machinery). The primary
    FunctionModel always raises a transient ModelHTTPError (exhausting
    run_agent_with_retry's own one retry); the backup FunctionModel calls the
    skill once and finishes.

    Asserts:
    - SubagentRunResult returned (turn did not raise), and the skill was
      actually dispatched via the backup model.
    - an llm_fallback trace event was emitted
    """
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)
    backup_model = await _make_model(db, provider.id)

    server = await _make_mcp_server(db)
    skill = await _make_skill(db, server.id)
    user = await _make_role_user(db)

    persona = await _make_persona(
        db, skill, user, model_id=primary_model.id, backup_model_id=backup_model.id
    )

    subagent = PersonaSubagent(persona.id, skill.id)

    captured_trace_events: list[dict] = []

    def _capture_trace(audit_event_id, sequence, event_type, actor, payload=None):
        captured_trace_events.append(
            {
                "event_type": event_type.value if hasattr(event_type, "value") else event_type,
                "payload": payload or {},
            }
        )

    async def _resolve_model(model_id, _db):
        if model_id == primary_model.id:
            return FunctionModel(_always_fails_fn(model_name="primary"))
        if model_id == backup_model.id:
            return FunctionModel(_one_shot_tool_call_fn(skill.name))
        raise ValueError(f"Unexpected model_id: {model_id}")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool") as mock_mcp,
        patch("backend.agents.groups.base.write_trace_event", side_effect=_capture_trace),
        patch("backend.agents.llm.write_trace_event", side_effect=_capture_trace),
    ):

        async def _mcp_result(*args, **kwargs):
            return "result"

        mock_mcp.side_effect = _mcp_result

        audit_event_id = uuid.uuid4()
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="test",
            db=db,
        )

    # Turn must have succeeded, dispatched via the backup model
    assert result.skill_name == skill.name
    assert len(result.calls) == 1

    # An llm_fallback trace event must have been emitted
    fallback_events = [
        e for e in captured_trace_events if e["event_type"] == TraceEventType.LLM_FALLBACK.value
    ]
    assert len(fallback_events) == 1


@pytest.mark.asyncio
async def test_no_backup_model_error_propagates_unchanged(db):
    """Persona WITHOUT backup: LLMTransientError propagates; no fallback
    attempted."""
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)

    server = await _make_mcp_server(db)
    skill = await _make_skill(db, server.id)
    user = await _make_role_user(db)

    persona = await _make_persona(db, skill, user, model_id=primary_model.id, backup_model_id=None)

    subagent = PersonaSubagent(persona.id, skill.id)

    from backend.agents.llm import LLMTransientError

    async def _resolve_model(model_id, _db):
        return FunctionModel(_always_fails_fn(model_name="primary"))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.write_trace_event"),
        patch("backend.agents.llm.write_trace_event"),
    ):
        audit_event_id = uuid.uuid4()
        with pytest.raises(LLMTransientError) as exc_info:
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=1,
                message="test",
                db=db,
            )

    # No fallback attempted — the transient error is the primary's, unwrapped
    assert exc_info.value.model_name == "primary"


@pytest.mark.asyncio
async def test_unavailable_backup_model_proceeds_on_primary(db):
    """Backup set but resolve_model raises ModelUnavailableError: no crash, no fallback.

    The turn must complete successfully using the primary model.
    """
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)
    backup_model = await _make_model(db, provider.id)

    server = await _make_mcp_server(db)
    skill = await _make_skill(db, server.id)
    user = await _make_role_user(db)

    persona = await _make_persona(
        db, skill, user, model_id=primary_model.id, backup_model_id=backup_model.id
    )

    subagent = PersonaSubagent(persona.id, skill.id)

    async def _resolve_model(model_id, _db):
        if model_id == primary_model.id:
            return FunctionModel(_one_shot_tool_call_fn(skill.name))
        # Backup model unavailable — must be silently swallowed
        raise ModelUnavailableError("backup model is disabled")

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool") as mock_mcp,
        patch("backend.agents.groups.base.write_trace_event") as mock_trace,
        patch("backend.agents.llm.write_trace_event"),
    ):

        async def _mcp_result(*args, **kwargs):
            return "result"

        mock_mcp.side_effect = _mcp_result

        audit_event_id = uuid.uuid4()
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=1,
            message="test",
            db=db,
        )

    # Turn succeeded on primary with no fallback
    assert result.skill_name == skill.name
    assert len(result.calls) == 1

    # No llm_fallback trace event — backup was never attempted
    fallback_calls = [
        c for c in mock_trace.call_args_list if c.args[2] == TraceEventType.LLM_FALLBACK
    ]
    assert fallback_calls == []


# ---------------------------------------------------------------------------
# resolve_persona_skill_models — no group fallback
# ---------------------------------------------------------------------------


async def _resolution_world(db: AsyncSession, *, skill_model: bool, persona_model: bool):
    provider = await _make_provider(db)
    skill_m = await _make_model(db, provider.id)
    persona_m = await _make_model(db, provider.id)
    backup_m = await _make_model(db, provider.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, server.id, models=[skill_m.id] if skill_model else None)
    user = await _make_role_user(db)
    persona = await _make_persona(
        db,
        skill,
        user,
        model_id=persona_m.id if persona_model else None,
        # An empty persona list has no backup either.
        backup_model_id=backup_m.id if persona_model else None,
    )
    return skill, persona, skill_m, persona_m, backup_m


async def _fake_resolve(model_id, _db):
    return f"model:{model_id}"


@pytest.mark.asyncio
async def test_skill_override_wins_over_persona_model(db):
    skill, persona, skill_m, _persona_m, backup_m = await _resolution_world(
        db, skill_model=True, persona_model=True
    )
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        model, backups, primary_id = await resolve_persona_skill_models(db, persona, skill)
    assert primary_id == skill_m.id
    assert model == f"model:{skill_m.id}"
    # The skill's list is the whole story: the
    # persona's backup is not appended to it.
    assert backups == []


@pytest.mark.asyncio
async def test_persona_model_used_without_a_skill_override(db):
    skill, persona, _skill_m, persona_m, backup_m = await _resolution_world(
        db, skill_model=False, persona_model=True
    )
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        model, backups, primary_id = await resolve_persona_skill_models(db, persona, skill)
    assert primary_id == persona_m.id
    assert model == f"model:{persona_m.id}"
    assert [(b.model, b.model_id) for b in backups] == [(f"model:{backup_m.id}", backup_m.id)]


@pytest.mark.asyncio
async def test_no_skill_override_and_no_persona_model_raises(db):
    """No fallback beyond the persona any more — the skill-group model it
    used to fall back to is gone with the groups."""
    skill, persona, *_ = await _resolution_world(db, skill_model=False, persona_model=False)
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve),
        pytest.raises(ModelNotFoundError),
    ):
        await resolve_persona_skill_models(db, persona, skill)


@pytest.mark.asyncio
async def test_the_backups_are_the_rest_of_the_list_that_supplied_the_model(db):
    skill, persona, skill_m, persona_m, backup_m = await _resolution_world(
        db, skill_model=True, persona_model=True
    )
    # A skill list of two: the second is the fallback, the persona's is unused.
    await set_skill_models(db, skill.id, skill_m.id, backup_m.id)
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        _model, backups, pid = await resolve_persona_skill_models(db, persona, skill)
    assert pid == skill_m.id
    assert [b.model_id for b in backups] == [backup_m.id]
    # With the skill's list emptied, the persona's whole list applies.
    await set_skill_models(db, skill.id)
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        _model, backups, pid = await resolve_persona_skill_models(db, persona, skill)
    assert pid == persona_m.id
    assert [b.model_id for b in backups] == [backup_m.id]


@pytest.mark.asyncio
async def test_backups_are_the_expanded_list_deduped_against_the_running_model(db):
    """The run gets the persona's WHOLE expanded list —
    a chain entry expands to its members in order, and a model equal to the
    running model is skipped."""
    skill, persona, _skill_m, persona_m, backup_m = await _resolution_world(
        db, skill_model=False, persona_model=True
    )
    provider = await _make_provider(db)
    in_chain = await _make_model(db, provider.id)
    chain = ModelChain(name=f"chain-{uuid.uuid4()}")
    db.add(chain)
    await db.flush()
    # The chain starts with the primary (deduped away), then in_chain.
    db.add_all(
        [
            ModelChainMember(chain_id=chain.id, model_id=persona_m.id, position=0),
            ModelChainMember(chain_id=chain.id, model_id=in_chain.id, position=1),
        ]
    )
    await db.flush()
    await set_persona_models(db, persona.id, persona_m.id, ("chain", chain.id), backup_m.id)
    with patch("backend.agents.groups.base.resolve_model", side_effect=_fake_resolve):
        _model, backups, _pid = await resolve_persona_skill_models(db, persona, skill)
    assert [b.model_id for b in backups] == [in_chain.id, backup_m.id]
    assert [b.via_chain for b in backups] == [chain.name, None]


# ---------------------------------------------------------------------------
# Admin API tests — the persona's backup model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_persona_with_backup_model_persisted(db):
    """POST /api/admin/personas with a valid backup → 201 + field in response."""
    admin_user = await _make_admin_user(db)
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)
    backup_model = await _make_model(db, provider.id)

    app = _make_app(admin_user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/personas",
            json={
                "name": f"persona-api-{uuid.uuid4()}",
                "models": [
                    {"model_id": str(primary_model.id)},
                    {"model_id": str(backup_model.id)},
                ],
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["models"] == [
        {"model_id": str(primary_model.id)},
        {"model_id": str(backup_model.id)},
    ]


@pytest.mark.asyncio
async def test_create_persona_bogus_backup_model_returns_422(db):
    admin_user = await _make_admin_user(db)
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)

    app = _make_app(admin_user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/personas",
            json={
                "name": f"persona-api-{uuid.uuid4()}",
                "models": [{"model_id": str(primary_model.id)}, {"model_id": str(uuid.uuid4())}],
            },
        )

    # The shared model-settings validation: 422.
    assert resp.status_code == 422, resp.text
    # Structured: the code, the field, the message.
    detail = resp.json()["detail"]
    assert detail["code"] == "unknown_model" and detail["setting"] == "models"
    assert "Unknown model" in detail["message"]


async def _persona_with_backup(db: AsyncSession) -> tuple[Persona, LlmModel]:
    provider = await _make_provider(db)
    primary_model = await _make_model(db, provider.id)
    backup_model = await _make_model(db, provider.id)
    persona = Persona(name=f"persona-patch-{uuid.uuid4()}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, primary_model.id)
    await set_persona_backups(db, persona.id, [backup_model.id])
    return persona, backup_model


@pytest.mark.asyncio
async def test_patch_persona_null_models_is_refused(db):
    """A persona always needs a model: ``models: null`` is a 400."""
    admin_user = await _make_admin_user(db)
    persona, _backup = await _persona_with_backup(db)

    app = _make_app(admin_user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/admin/personas/{persona.id}", json={"models": None})

    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_patch_persona_omitting_models_leaves_them_unchanged(db):
    admin_user = await _make_admin_user(db)
    persona, backup = await _persona_with_backup(db)

    app = _make_app(admin_user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/personas/{persona.id}", json={"description": "Updated"}
        )

    assert resp.status_code == 200, resp.text
    assert [e["model_id"] for e in resp.json()["models"]][-1] == str(backup.id)
    assert len(resp.json()["models"]) == 2
