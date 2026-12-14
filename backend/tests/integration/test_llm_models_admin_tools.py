"""Integration tests for the LLM Models domain's Admin Control tools.

Scoped to the LLM Models
domain: ``list_models`` / ``get_model`` / ``list_providers`` (read) and
``create_model`` / ``update_model`` / ``delete_model`` / ``enable_model`` /
``disable_model`` (mutating, confirm-gated).

No LLM/agent loop involved — calls ``run_admin_tool`` directly, same as the
skills/rbac/automation-blocks tool tests.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import Ref, UiEffect, get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    TraceEventType,
)
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.schemas.providers import ProviderSummary
from backend.tests.fixtures.persona_access import make_persona
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEK = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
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
# Session factory for committed reads/writes (mutating-tool tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    return provider


async def _make_committed_provider(session_factory: async_sessionmaker) -> LlmProvider:
    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.commit()
        await s.refresh(provider)
        return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID, **kwargs) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier=kwargs.pop("model_identifier", f"model-{uuid.uuid4()}"),
        display_name=kwargs.pop("display_name", "Test Model"),
        **kwargs,
    )
    db.add(model)
    await db.flush()
    return model


async def _make_committed_model(
    session_factory: async_sessionmaker, provider_id: uuid.UUID
) -> LlmModel:
    async with session_factory() as s:
        model = LlmModel(
            provider_id=provider_id,
            model_identifier=f"model-{uuid.uuid4()}",
            display_name="Test Model",
        )
        s.add(model)
        await s.commit()
        await s.refresh(model)
        return model


def _make_confirm_cb(decision: bool, calls: list):
    async def _cb(tool, args):
        calls.append((tool.name, args))
        return decision

    return _cb


async def _run_and_drain(*args, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(*args, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _trace_rows(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [r[0] for r in result.all()]


# ---------------------------------------------------------------------------
# 1. Read tools: list_models / get_model / list_providers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_models_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model_a = await _make_model(db, provider.id, display_name="Alpha")
    model_b = await _make_model(db, provider.id, display_name="Beta")

    tool = get_admin_tool("list_models")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool, {"provider_id": str(provider.id)}, actor=admin, audit_ctx=ctx
    )

    assert result.status == "success"
    ids = {r.id for r in result.payload}
    assert model_a.id in ids
    assert model_b.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["tool"] == "list_models"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_list_models_unknown_provider_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("list_models")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"provider_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "error"
    assert result.payload is None
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_get_model_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id, display_name="Fetch Me")

    tool = get_admin_tool("get_model")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=ctx,
    )

    assert result.status == "success"
    assert result.payload.id == model.id
    assert result.payload.display_name == "Fetch Me"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "get_model"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_model_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    tool = get_admin_tool("get_model")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=ctx,
    )

    assert result.status == "error"
    assert result.payload is None
    assert "not found" in result.error.lower()

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].event_type == TraceEventType.ERROR
    assert rows[0].payload["status"] == "error"


@pytest.mark.asyncio
async def test_list_providers_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)

    tool = get_admin_tool("list_providers")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    ids = {p.id for p in result.payload}
    assert provider.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].payload["tool"] == "list_providers"
    assert rows[0].payload["status"] == "success"


@pytest.mark.asyncio
async def test_list_providers_tool_never_returns_api_key(session_factory):
    """A provider with a real encrypted credential still only surfaces
    the non-secret ProviderSummary fields — no api_key anywhere."""
    # Schema-level guarantee: ProviderSummary has no field that could carry a secret.
    assert "api_key" not in ProviderSummary.model_fields

    async with session_factory() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        await s.execute(
            text(
                "INSERT INTO llm_provider_credentials (provider_id, api_key)"
                " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :dek))"
            ),
            {"provider_id": str(provider.id), "api_key": "sk-super-secret", "dek": DEK},
        )
        await s.commit()
        provider_id = provider.id

        admin = await _make_committed_admin_user(session_factory)

    tool = get_admin_tool("list_providers")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain_background_tasks()

    assert result.status == "success"
    match = next(p for p in result.payload if p.id == provider_id)
    assert not hasattr(match, "api_key")
    dumped = match.model_dump()
    assert "api_key" not in dumped
    assert "sk-super-secret" not in str(dumped)


def test_real_llm_models_read_tools_do_not_declare_on_success_ui():
    """Reads must never auto-navigate."""
    for name in ("list_models", "get_model", "list_providers"):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.on_success_ui is None


# ---------------------------------------------------------------------------
# 2. Registration: the five mutating LLM Models tools
# ---------------------------------------------------------------------------


def test_mutating_llm_models_tools_are_registered_mutating():
    for name in ("create_model", "update_model", "delete_model", "enable_model", "disable_model"):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_model_tool_declares_on_success_ui_navigate_to_providers_page():
    tool = get_admin_tool("create_model")
    assert tool is not None
    assert tool.on_success_ui is not None
    assert tool.on_success_ui == UiEffect(navigate="/admin/providers", focus=Ref("result.id"))


# ---------------------------------------------------------------------------
# 3. create_model: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_model_tool_confirmed_executes_via_service_and_dual_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)

    tool = get_admin_tool("create_model")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {
            "provider_id": str(provider.id),
            "model_identifier": "gpt-confirmed",
            "display_name": "Confirmed Model",
        },
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed Model"
    new_model_id = result.payload.id

    async with session_factory() as s:
        persisted = await s.get(LlmModel, new_model_id)
        assert persisted is not None
        assert persisted.display_name == "Confirmed Model"

        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "create_model"

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.MODEL_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["model_id"] == str(new_model_id)
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_create_model_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    tool = get_admin_tool("create_model")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(LlmModel))).scalar_one()

    result = await _run_and_drain(
        tool,
        {
            "provider_id": str(provider.id),
            "model_identifier": "should-never-exist",
            "display_name": "Should Never Exist",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(LlmModel))).scalar_one()
    assert after_count == before_count

    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []


@pytest.mark.asyncio
async def test_create_model_tool_unknown_provider_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_model")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {
            "provider_id": str(uuid.uuid4()),
            "model_identifier": "x",
            "display_name": "X",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


# ---------------------------------------------------------------------------
# 4. update_model / delete_model: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_model_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    tool = get_admin_tool("update_model")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "provider_id": str(provider.id),
            "model_id": str(model.id),
            "display_name": "Updated via tool",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.display_name == "Updated via tool"
    assert result.payload.model_identifier == model.model_identifier  # untouched field preserved

    async with session_factory() as s:
        refreshed = await s.get(LlmModel, model.id)
        assert refreshed.display_name == "Updated via tool"
        assert refreshed.model_identifier == model.model_identifier


@pytest.mark.asyncio
async def test_delete_model_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    tool = get_admin_tool("delete_model")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    # The result also says which chains the model left (none
    # here); a model a list holds is refused instead.
    assert result.payload == {
        "deleted": True,
        "model_id": str(model.id),
        "removed_from_chains": [],
    }

    async with session_factory() as s:
        assert await s.get(LlmModel, model.id) is None


@pytest.mark.asyncio
async def test_delete_model_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    tool = get_admin_tool("delete_model")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_delete_model_tool_blocked_by_delete_blockers_returns_clean_error(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await make_persona(db, model_id=model.id)

    tool = get_admin_tool("delete_model")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert await db.get(LlmModel, model.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_model_tool_refusal_names_every_list_holding_the_model(db):
    """The refusal text the assistant relays names the
    persona holding the model directly, the skill holding it through a chain
    and the system setting — not just "it is still referenced"."""
    from backend.db.models.configuration import Skill
    from backend.db.models.providers import ModelChain, ModelChainMember
    from backend.tests.fixtures.model_lists import (
        chain as chain_entry,
    )
    from backend.tests.fixtures.model_lists import set_skill_models, set_system_models

    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await make_persona(db, model_id=model.id, name="Finance Direct")
    chain = ModelChain(name="EU only")
    db.add(chain)
    await db.flush()
    db.add(ModelChainMember(chain_id=chain.id, model_id=model.id, position=0))
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="Summarise")
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, chain_entry(chain.id))
    await set_system_models(db, "guard", model.id)

    tool = get_admin_tool("delete_model")
    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "the persona 'Finance Direct'" in result.error
    assert (
        "the model override of the skill 'Summarise' (through the chain 'EU only')" in result.error
    )
    assert "Chat-policy guard" in result.error
    assert await db.get(LlmModel, model.id) is not None


@pytest.mark.asyncio
async def test_delete_model_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    tool = get_admin_tool("delete_model")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"
    assert await db.get(LlmModel, model.id) is not None


# ---------------------------------------------------------------------------
# 5. enable_model / disable_model: confirmed executes via service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_model_tool_confirmed_executes_via_service_and_dual_audits(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    tool = get_admin_tool("disable_model")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=audit_event_id),
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.enabled is False

    async with session_factory() as s:
        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["model_id"] == str(model.id)
        assert action_rows[0].confirmed_payload["enabled"] is False


@pytest.mark.asyncio
async def test_enable_model_tool_confirmed_flips_enabled_true(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    provider = await _make_committed_provider(session_factory)
    model = await _make_committed_model(session_factory, provider.id)

    disable_tool = get_admin_tool("disable_model")
    enable_tool = get_admin_tool("enable_model")
    assert disable_tool is not None
    assert enable_tool is not None

    await run_admin_tool(
        disable_tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    result = await run_admin_tool(
        enable_tool,
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.enabled is True

    async with session_factory() as s:
        refreshed = await s.get(LlmModel, model.id)
        assert refreshed.enabled is True


@pytest.mark.asyncio
async def test_enable_model_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    provider = await _make_provider(db)
    tool = get_admin_tool("enable_model")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"provider_id": str(provider.id), "model_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()
