"""Integration tests for the admin blueprint-AUTHORING domain's Admin
Control tools.

Mirrors ``test_personas_admin_tools.py`` — read tools (``list_blueprints`` /
``get_blueprint``) plus the mutating, confirm-gated tools (``create_blueprint``
/ ``update_blueprint`` / ``delete_blueprint`` / ``publish_blueprint`` /
``unpublish_blueprint`` / ``save_blueprint_graph``). No LLM/agent loop
involved — calls ``run_admin_tool`` directly.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import Ref, UiEffect, get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.automations import (
    Automation,
    AutomationEdge,
    AutomationInstance,
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for mint_trigger_webhook's webhook-url
    building (get_public_url raises RuntimeError otherwise) — needed as of
    the first test in this file to
    drive save_blueprint_graph's confirm_trigger_webhook_addition path
    (mirrors test_automation_blueprints_admin_api.py's own fixture of the
    same name/shape)."""
    from backend.db.models.tenant import TenantConfig

    async def _create() -> None:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            existing = (await session.execute(select(TenantConfig))).scalar_one_or_none()
            if existing is None:
                session.add(
                    TenantConfig(
                        tenant_name="Test",
                        app_display_name="Test",
                        public_url="https://collhive.test",
                    )
                )
                await session.commit()
            await session.close()
        await engine.dispose()

    asyncio.run(_create())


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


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


async def _make_blueprint(db: AsyncSession, *, display_name: str = "Test Blueprint") -> Automation:
    blueprint = Automation(user_id=None, display_name=display_name)
    db.add(blueprint)
    await db.flush()
    return blueprint


async def _make_committed_blueprint(session_factory: async_sessionmaker) -> Automation:
    async with session_factory() as s:
        blueprint = Automation(user_id=None, display_name="Committed Blueprint")
        s.add(blueprint)
        await s.commit()
        await s.refresh(blueprint)
        return blueprint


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


# ---------------------------------------------------------------------------
# 1. Read tools: list_blueprints / get_blueprint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blueprints_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    await _make_blueprint(db)
    tool = get_admin_tool("list_blueprints")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)
    assert result.status == "success"
    assert isinstance(result.payload, list)


@pytest.mark.asyncio
async def test_get_blueprint_tool_executes(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    tool = get_admin_tool("get_blueprint")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await _run_and_drain(
        tool, {"blueprint_id": str(blueprint.id)}, actor=admin, audit_ctx=ctx
    )
    assert result.status == "success"
    assert result.payload.id == blueprint.id


@pytest.mark.asyncio
async def test_get_blueprint_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_blueprint")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await _run_and_drain(
        tool, {"blueprint_id": str(uuid.uuid4())}, actor=admin, audit_ctx=ctx
    )
    assert result.status == "error"


# ---------------------------------------------------------------------------
# 1b. Read tool: validate_blueprint_graph — same shared
# validation pipeline save_blueprint_graph uses, but never writes anything.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_blueprint_graph_tool_returns_empty_issues_for_clean_graph(
    session_factory,
):
    from backend.db.constants import AiStepSource
    from backend.db.models.automations import AutomationBlock

    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)

    async with session_factory() as s:
        trigger_block = AutomationBlock(
            kind="trigger", subtype="scheduled", display_name="Scheduled", enabled=True
        )
        action_block = AutomationBlock(
            kind="action",
            subtype="ai_step",
            display_name="AI Step",
            config={"prompt_template": "hi"},
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        delivery_block = AutomationBlock(
            kind="delivery", subtype="chat", display_name="Chat", enabled=True
        )
        s.add_all([trigger_block, action_block, delivery_block])
        await s.commit()
        await s.refresh(trigger_block)
        await s.refresh(action_block)
        await s.refresh(delivery_block)

    tool = get_admin_tool("validate_blueprint_graph")
    assert tool is not None
    assert tool.mutating is False

    trigger_id, action_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    args = {
        "blueprint_id": str(blueprint.id),
        "version": blueprint.updated_at.isoformat(),
        "steps": [
            {
                "id": trigger_id,
                "block_id": str(trigger_block.id),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": action_id,
                "block_id": str(action_block.id),
                "role": "action",
                "position": 0,
                "params": {},
            },
            {
                "id": delivery_id,
                "block_id": str(delivery_block.id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
        "edges": [
            {"from_step_id": trigger_id, "to_step_id": action_id, "outcome_key": None},
            {"from_step_id": action_id, "to_step_id": delivery_id, "outcome_key": None},
        ],
        "paths": [],
    }
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(tool, args, actor=admin, audit_ctx=ctx)
    await _drain_background_tasks()

    assert result.status == "success", result
    assert result.payload.issues == []

    # Read-only: the candidate graph above was never actually saved.
    async with session_factory() as s:
        step_count = (
            await s.execute(
                select(func.count())
                .select_from(AutomationStep)
                .where(AutomationStep.automation_id == blueprint.id)
            )
        ).scalar_one()
        assert step_count == 0


@pytest.mark.asyncio
async def test_validate_blueprint_graph_tool_returns_issues_for_delivery_webhook_step(
    session_factory,
):
    """Admin-blueprint-specific rejection — the
    tool must surface the SAME rejection save_blueprint_graph would 422 on,
    without writing anything."""
    from backend.db.models.automations import AutomationBlock

    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)

    async with session_factory() as s:
        trigger_block = AutomationBlock(
            kind="trigger", subtype="scheduled", display_name="Scheduled", enabled=True
        )
        webhook_delivery_block = AutomationBlock(
            kind="delivery", subtype="webhook", display_name="Webhook Delivery", enabled=True
        )
        s.add_all([trigger_block, webhook_delivery_block])
        await s.commit()
        await s.refresh(trigger_block)
        await s.refresh(webhook_delivery_block)

    tool = get_admin_tool("validate_blueprint_graph")
    assert tool is not None

    trigger_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4())
    args = {
        "blueprint_id": str(blueprint.id),
        "version": blueprint.updated_at.isoformat(),
        "steps": [
            {
                "id": trigger_id,
                "block_id": str(trigger_block.id),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": delivery_id,
                "block_id": str(webhook_delivery_block.id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
        "edges": [
            {"from_step_id": trigger_id, "to_step_id": delivery_id, "outcome_key": None},
        ],
        "paths": [],
    }
    result = await run_admin_tool(
        tool, args, actor=admin, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    )
    await _drain_background_tasks()

    assert result.status == "success", result
    codes = {issue.code for issue in result.payload.issues}
    assert "admin_blueprint_delivery_webhook_unsupported" in codes

    async with session_factory() as s:
        step_count = (
            await s.execute(
                select(func.count())
                .select_from(AutomationStep)
                .where(AutomationStep.automation_id == blueprint.id)
            )
        ).scalar_one()
        assert step_count == 0


@pytest.mark.asyncio
async def test_validate_blueprint_graph_unknown_blueprint_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("validate_blueprint_graph")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {
            "blueprint_id": str(uuid.uuid4()),
            "version": "2026-01-01T00:00:00+00:00",
            "steps": [],
            "edges": [],
            "paths": [],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "error"


@pytest.mark.asyncio
async def test_validate_blueprint_graph_tool_accepts_missing_version(session_factory):
    """Version is documented as optional/ignored;
    omitting it (the natural thing to do for a field an LLM caller is
    told is ignored) must not fail input validation before the graph is
    ever validated."""
    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)
    tool = get_admin_tool("validate_blueprint_graph")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {
            "blueprint_id": str(blueprint.id),
            "steps": [],
            "edges": [],
            "paths": [],
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain_background_tasks()

    assert result.status == "success", result
    # An empty graph genuinely has issues (no trigger step) — the point
    # here is that input validation accepted the missing `version` at all
    # and the call reached real graph validation, not that this
    # particular graph is clean.
    codes = {issue.code for issue in result.payload.issues}
    assert "no_trigger_step" in codes


# ---------------------------------------------------------------------------
# 2. Registry sanity — every mutating tool is declared mutating=True
# ---------------------------------------------------------------------------


def test_read_tools_are_not_mutating():
    for name in ("list_blueprints", "get_blueprint", "validate_blueprint_graph"):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.mutating is False, f"{name} must be mutating=False"


def test_write_tools_are_mutating():
    for name in (
        "create_blueprint",
        "update_blueprint",
        "delete_blueprint",
        "publish_blueprint",
        "unpublish_blueprint",
        "save_blueprint_graph",
    ):
        tool = get_admin_tool(name)
        assert tool is not None
        assert tool.mutating is True, f"{name} must be mutating=True"


def test_create_blueprint_tool_declares_on_success_ui_navigate_to_workflows():
    tool = get_admin_tool("create_blueprint")
    assert tool is not None
    assert tool.on_success_ui == UiEffect(
        navigate="/admin/automations/workflows", focus=Ref("result.id")
    )


# ---------------------------------------------------------------------------
# 3. create_blueprint: confirmed executes via service + dual audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_blueprint_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    admin = await _make_committed_admin_user(session_factory)
    tool = get_admin_tool("create_blueprint")
    assert tool is not None

    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(
        tool,
        {"display_name": "Confirmed New Blueprint"},
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed New Blueprint"
    new_id = result.payload.id

    async with session_factory() as s:
        persisted = await s.get(Automation, new_id)
        assert persisted is not None

        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.BLUEPRINT_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["id"] == str(new_id)


@pytest.mark.asyncio
async def test_create_blueprint_tool_declined_via_confirm_cb_creates_nothing(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_blueprint")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (await db.execute(select(func.count()).select_from(Automation))).scalar_one()

    result = await _run_and_drain(
        tool,
        {"display_name": "Should Never Exist"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(Automation))).scalar_one()
    assert after_count == before_count


# ---------------------------------------------------------------------------
# 4. update_blueprint / delete_blueprint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_blueprint_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)
    tool = get_admin_tool("update_blueprint")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"blueprint_id": str(blueprint.id), "display_name": "Renamed"},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success"
    assert result.payload.display_name == "Renamed"


@pytest.mark.asyncio
async def test_delete_blueprint_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)
    tool = get_admin_tool("delete_blueprint")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success"

    async with session_factory() as s:
        assert await s.get(Automation, blueprint.id) is None


@pytest.mark.asyncio
async def test_delete_blueprint_tool_blocked_while_instance_exists(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)
    async with session_factory() as s:
        await s.flush()
        owner = User(
            email=f"owner-{uuid.uuid4()}@test.local",
            display_name="Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(owner)
        await s.flush()
        s.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner.id))
        await s.commit()

    tool = get_admin_tool("delete_blueprint")
    assert tool is not None
    result = await run_admin_tool(
        tool,
        {"blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "error"
    # `status == "error"` alone cannot distinguish the
    # intended ConflictError from a raw FK ForeignKeyViolationError — proven
    # by mutation (replacing `delete_blueprint`'s `if instance_count:` guard
    # with `if False:` leaves this exact assertion passing while the REST
    # equivalent, `test_delete_blueprint_409_when_instance_exists`, goes
    # correctly red). Asserting on the actual ConflictError message closes
    # that gap.
    assert result.error is not None and "currently have it enabled" in result.error

    async with session_factory() as s:
        assert await s.get(Automation, blueprint.id) is not None


@pytest.mark.asyncio
async def test_delete_blueprint_tool_declined_via_confirm_cb_deletes_nothing(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()
    tool = get_admin_tool("delete_blueprint")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    result = await _run_and_drain(
        tool,
        {"blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )
    assert result.status == "declined"
    assert calls

    still_there = await db.get(Automation, blueprint.id)
    assert still_there is not None


# ---------------------------------------------------------------------------
# 5. publish / unpublish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_then_unpublish_tool_round_trip(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)
    publish_tool = get_admin_tool("publish_blueprint")
    unpublish_tool = get_admin_tool("unpublish_blueprint")
    assert publish_tool is not None
    assert unpublish_tool is not None

    published = await run_admin_tool(
        publish_tool,
        {"blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert published.status == "success"
    assert published.payload.published is True

    unpublished = await run_admin_tool(
        unpublish_tool,
        {"blueprint_id": str(blueprint.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert unpublished.status == "success"
    assert unpublished.payload.published is False


# ---------------------------------------------------------------------------
# 6. save_blueprint_graph
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_blueprint_graph_tool_confirmed_writes_steps(session_factory):
    from backend.db.constants import AiStepSource
    from backend.db.models.automations import AutomationBlock

    admin = await _make_committed_admin_user(session_factory)
    blueprint = await _make_committed_blueprint(session_factory)

    async with session_factory() as s:
        trigger_block = AutomationBlock(
            kind="trigger", subtype="scheduled", display_name="Scheduled", enabled=True
        )
        action_block = AutomationBlock(
            kind="action",
            subtype="ai_step",
            display_name="AI Step",
            config={"prompt_template": "hi"},
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        delivery_block = AutomationBlock(
            kind="delivery", subtype="chat", display_name="Chat", enabled=True
        )
        s.add_all([trigger_block, action_block, delivery_block])
        await s.commit()
        await s.refresh(trigger_block)
        await s.refresh(action_block)
        await s.refresh(delivery_block)

    tool = get_admin_tool("save_blueprint_graph")
    assert tool is not None

    trigger_id, action_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    args = {
        "blueprint_id": str(blueprint.id),
        "version": blueprint.updated_at.isoformat(),
        "steps": [
            {
                "id": trigger_id,
                "block_id": str(trigger_block.id),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": action_id,
                "block_id": str(action_block.id),
                "role": "action",
                "position": 0,
                "params": {},
            },
            {
                "id": delivery_id,
                "block_id": str(delivery_block.id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
        "edges": [
            {"from_step_id": trigger_id, "to_step_id": action_id, "outcome_key": None},
            {"from_step_id": action_id, "to_step_id": delivery_id, "outcome_key": None},
        ],
        "paths": [],
    }
    result = await run_admin_tool(
        tool,
        args,
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success", result
    assert len(result.payload.steps) == 3


@pytest.mark.asyncio
async def test_save_blueprint_graph_tool_confirmed_addition_mints_credential_row(
    session_factory,
):
    """The tool forwards
    confirm_trigger_webhook_addition through to the service exactly like
    the REST route does (test_automation_blueprints_admin_api.py already
    covers the REST path; nothing previously drove this through the
    tool). Swaps a published blueprint's scheduled trigger for a webhook
    one, with one live enabler already committed, via the confirmed
    call — asserts the confirm gate lets the save through and a credential
    row is created for the pre-existing instance."""
    from backend.db.constants import AiStepSource, StepRole
    from backend.db.models.automations import AutomationBlock, AutomationInstanceStep

    admin = await _make_committed_admin_user(session_factory)

    async with session_factory() as s:
        blueprint = Automation(user_id=None, display_name="Webhook Swap", published=True)
        s.add(blueprint)
        scheduled_trigger_block = AutomationBlock(
            kind="trigger", subtype="scheduled", display_name="Scheduled", enabled=True
        )
        webhook_trigger_block = AutomationBlock(
            kind="trigger",
            subtype="webhook",
            display_name="Webhook Trigger",
            config={"auth_type": "token"},
            enabled=True,
        )
        action_block = AutomationBlock(
            kind="action",
            subtype="ai_step",
            display_name="AI Step",
            config={"prompt_template": "hi"},
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        delivery_block = AutomationBlock(
            kind="delivery", subtype="chat", display_name="Chat", enabled=True
        )
        s.add_all([scheduled_trigger_block, webhook_trigger_block, action_block, delivery_block])
        await s.flush()

        trigger_step = AutomationStep(
            automation_id=blueprint.id,
            block_id=scheduled_trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        action_step = AutomationStep(
            automation_id=blueprint.id,
            block_id=action_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        delivery_step = AutomationStep(
            automation_id=blueprint.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        s.add_all([trigger_step, action_step, delivery_step])
        await s.flush()
        s.add(
            AutomationEdge(
                automation_id=blueprint.id, from_step_id=trigger_step.id, to_step_id=action_step.id
            )
        )
        s.add(
            AutomationEdge(
                automation_id=blueprint.id, from_step_id=action_step.id, to_step_id=delivery_step.id
            )
        )

        owner = await _make_committed_admin_user(session_factory)
        instance = AutomationInstance(blueprint_id=blueprint.id, user_id=owner.id, enabled=True)
        s.add(instance)
        await s.flush()
        for step in (trigger_step, action_step, delivery_step):
            s.add(
                AutomationInstanceStep(instance_id=instance.id, step_id=step.id, params=step.params)
            )

        await s.commit()
        await s.refresh(blueprint)
        await s.refresh(instance)
        blueprint_id = blueprint.id
        instance_id = instance.id
        action_id, delivery_id = action_step.id, delivery_step.id
        webhook_trigger_block_id = webhook_trigger_block.id
        blueprint_version = blueprint.updated_at.isoformat()

    tool = get_admin_tool("save_blueprint_graph")
    assert tool is not None

    new_webhook_trigger_id = str(uuid.uuid4())
    args = {
        "blueprint_id": str(blueprint_id),
        "version": blueprint_version,
        "steps": [
            {
                "id": new_webhook_trigger_id,
                "block_id": str(webhook_trigger_block_id),
                "role": "trigger",
                "position": 0,
                "params": {},
            },
            {
                "id": str(action_id),
                "block_id": str(action_block.id),
                "role": "action",
                "position": 0,
                "params": {},
            },
            {
                "id": str(delivery_id),
                "block_id": str(delivery_block.id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
        "edges": [
            {
                "from_step_id": new_webhook_trigger_id,
                "to_step_id": str(action_id),
                "outcome_key": None,
            },
            {"from_step_id": str(action_id), "to_step_id": str(delivery_id), "outcome_key": None},
        ],
        "paths": [],
        "confirm_trigger_webhook_addition": True,
    }
    result = await run_admin_tool(
        tool,
        args,
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()
    assert result.status == "success", result

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.step_id == uuid.UUID(new_webhook_trigger_id),
                        AutomationTriggerWebhook.instance_id == instance_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1, (
        "the tool must forward confirm_trigger_webhook_addition through to the "
        "service so a confirmed call mints a credential row for the pre-existing enabler"
    )
