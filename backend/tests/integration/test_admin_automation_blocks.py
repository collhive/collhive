"""Integration tests for the admin automation-block CRUD API.

Covers:
  1.  POST   → 201 with BlockResponse; row persisted; action_type accepted.
  2.  POST   bad kind → 422.
  3.  POST   bad max_autonomy → 422.
  4.  GET /  → lists enabled AND disabled blocks (admin sees all).
  5.  GET /{id} → 200 with correct body.
  6.  GET /{id} unknown → 404.
  7.  PATCH  → 200; fields updated; audit row has correct changes dict.
  8.  PATCH  bad kind → 422.
  9.  PATCH  unknown id → 404.
  10. DELETE unreferenced block → 204; row gone.
  11. DELETE block referenced by an automation_step → 409; row still present.
  12. DELETE unknown id → 404.
  13. AdminActionType values (automation_block_created/updated/deleted) accepted
      by the audit_admin_actions CHECK constraint (direct insert via
      _insert_admin_action).
  required_skill_id (tests 14–17):
  14. POST with valid required_skill_id → 201; field persisted; response includes it.
  15. POST with non-existent required_skill_id → 400.
  16. PATCH with valid required_skill_id → 200; field updated; response includes it.
  17. PATCH with non-existent required_skill_id → 400.

Design notes:
- All HTTP tests share a per-test rolled-back transaction (standard pattern).
- Audit CHECK tests use a committed session (fire-and-forget write_admin_action
  runs its own session; the committed session is the only reliable way to insert
  with the FK satisfied).
- `write_admin_action` is fire-and-forget (asyncio.create_task); HTTP tests do
  NOT verify those rows — they verify business logic only.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionStatus,
    AdminActionType,
    AiStepSource,
    AutomationBlockKind,
)
from backend.db.models.automations import Automation, AutomationBlock, AutomationStep
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.telemetry.writer import _insert_admin_action
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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
# Session factory for committed reads/writes (audit CHECK tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    """Yield a fresh-engine sessionmaker for committed reads/writes."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin_user(db: AsyncSession) -> User:
    """Create and flush an admin User within the test transaction."""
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


async def _make_block(
    db: AsyncSession,
    *,
    kind: str = AutomationBlockKind.ACTION,
    subtype: str = "ai_step",
    display_name: str | None = None,
    enabled: bool = True,
    max_autonomy: str | None = "read_only",
) -> AutomationBlock:
    """Create and flush an AutomationBlock within the test transaction.

    ai_step Source: defaults to ``free_prompt`` when
    (kind, subtype) is (action, ai_step) — the common case for this file's
    callers — so a bare ``_make_block(db)`` is a block the service's
    effective-state pairing validator (``validate_ai_step_source_pairing``)
    accepts unmodified on a later PATCH. NULL for every other (kind,
    subtype), matching the DB CHECK pairing.
    """
    source = (
        AiStepSource.FREE_PROMPT
        if kind == AutomationBlockKind.ACTION and subtype == "ai_step"
        else None
    )
    block = AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=display_name or f"block-{uuid.uuid4()}",
        enabled=enabled,
        max_autonomy=max_autonomy,
        source=source,
    )
    db.add(block)
    await db.flush()
    return block


async def _make_automation_with_step(
    db: AsyncSession,
    block: AutomationBlock,
    admin: User,
) -> tuple[Automation, AutomationStep]:
    """Create an Automation + AutomationStep that references *block*.

    The Automation is owned by the admin user (user_id=admin.id); this avoids
    creating a separate non-admin user fixture just to satisfy the FK.
    """
    automation = Automation(
        user_id=admin.id,
        display_name=f"automation-{uuid.uuid4()}",
    )
    db.add(automation)
    await db.flush()

    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role="action",
        position=0,
        params={},
    )
    db.add(step)
    await db.flush()
    return automation, step


def _make_app(user: User, db: AsyncSession):
    """Build a FastAPI test app with overridden auth + DB session."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


async def _make_committed_user(session_factory: async_sessionmaker) -> User:
    """Create a User in a committed session (visible to other sessions)."""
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


# ---------------------------------------------------------------------------
# Test 1: POST → 201 with BlockResponse; row persisted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_happy_path(db):
    """POST /api/admin/automation-blocks → 201 with correct BlockResponse."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "My AI Step",
                "description": "A test block",
                "max_autonomy": "read_only",
                "enabled": True,
                "source": "free_prompt",
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "action"
    assert body["subtype"] == "ai_step"
    assert body["display_name"] == "My AI Step"
    assert body["description"] == "A test block"
    assert body["max_autonomy"] == "read_only"
    assert body["enabled"] is True
    assert "id" in body
    assert "created_at" in body
    assert "updated_at" in body
    # Defaults for JSONB fields
    assert body["config"] == {}
    assert body["parameter_schema"] == {}
    assert body["caps"] == {}

    # Verify DB persistence within the test transaction
    block_id = uuid.UUID(body["id"])
    persisted = await db.get(AutomationBlock, block_id)
    assert persisted is not None
    assert persisted.display_name == "My AI Step"
    assert persisted.kind == "action"


# ---------------------------------------------------------------------------
# Test 2: POST bad kind → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_bad_kind_returns_422(db):
    """POST with an invalid kind → 422 Unprocessable Entity."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "not_a_valid_kind",
                "subtype": "something",
                "display_name": "Bad Block",
            },
        )

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 3: POST bad max_autonomy → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_bad_max_autonomy_returns_422(db):
    """POST with an invalid max_autonomy → 422 Unprocessable Entity."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Bad Autonomy Block",
                "max_autonomy": "unrestricted",
                "source": "free_prompt",
            },
        )

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 2a-2d: kind-aware (kind, subtype) pair validation (foundational cleanup
# ahead of subtype is now a validated closed set, not free text).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind,subtype",
    [
        ("trigger", "chat"),  # a real subtype, but for the wrong kind
        ("action", "scheduled"),  # a real subtype, but for the wrong kind
        ("action", "delivery"),  # earlier pair — delivery is now its own kind
        ("action", "bogus_subtype"),  # not a real subtype at all
        ("condition", "scheduled"),  # condition has no valid subtype yet
    ],
)
@pytest.mark.asyncio
async def test_create_block_invalid_kind_subtype_pair_returns_422(db, kind, subtype):
    """POST with an invalid (kind, subtype) pair → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": kind,
                "subtype": subtype,
                "display_name": "Some Block",
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    "kind,subtype",
    [
        ("trigger", "scheduled"),
        ("action", "ai_step"),
        ("delivery", "chat"),
    ],
)
@pytest.mark.asyncio
async def test_create_block_valid_kind_subtype_pair_returns_201(db, kind, subtype):
    """POST with a valid (kind, subtype) pair → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    body_json = {
        "kind": kind,
        "subtype": subtype,
        "display_name": "Some Block",
    }
    # ai_step requires a Source — every other
    # (kind, subtype) pair forbids one.
    if kind == "action" and subtype == "ai_step":
        body_json["source"] = "free_prompt"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json=body_json,
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == kind
    assert body["subtype"] == subtype


@pytest.mark.asyncio
async def test_patch_block_invalid_kind_subtype_pair_returns_422(db):
    """PATCH that would leave an invalid EFFECTIVE (kind, subtype) pair → 422.

    The block starts as action/ai_step; patching kind to 'trigger' alone
    (subtype stays 'ai_step', which is not valid for kind='trigger') must be
    rejected — this proves the endpoint validates the pair AFTER applying the
    patch, not just the individually-supplied field.
    """
    admin = await _make_admin_user(db)
    block = await _make_block(db, kind=AutomationBlockKind.ACTION, subtype="ai_step")
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"kind": "trigger"},
        )

    assert resp.status_code == 422, resp.text

    # Block must be unchanged.
    await db.refresh(block)
    assert block.kind == AutomationBlockKind.ACTION
    assert block.subtype == "ai_step"


@pytest.mark.asyncio
async def test_patch_block_valid_kind_subtype_pair_change_succeeds(db):
    """PATCHing kind AND subtype together to another valid pair → 200.

    Moving OFF ai_step must also clear ``source`` in the same PATCH — the effective-state validator
    forbids a non-ai_step
    block from carrying a Source, exactly as it already forbids e.g. a
    chat-delivery config on a webhook-delivery block.
    """
    admin = await _make_admin_user(db)
    block = await _make_block(db, kind=AutomationBlockKind.ACTION, subtype="ai_step")
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"kind": "delivery", "subtype": "chat", "source": None},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "delivery"
    assert body["subtype"] == "chat"


# ---------------------------------------------------------------------------
# Test 4: GET / → lists enabled AND disabled blocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blocks_shows_enabled_and_disabled(db):
    """GET /api/admin/automation-blocks lists all blocks regardless of enabled state."""
    admin = await _make_admin_user(db)
    enabled_block = await _make_block(db, display_name="Enabled", enabled=True)
    disabled_block = await _make_block(db, display_name="Disabled", enabled=False)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/automation-blocks")

    assert resp.status_code == 200, resp.text
    ids_returned = {item["id"] for item in resp.json()}
    assert str(enabled_block.id) in ids_returned
    assert str(disabled_block.id) in ids_returned


# ---------------------------------------------------------------------------
# Test 5: GET /{id} → 200 with correct body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_block_by_id(db):
    """GET /api/admin/automation-blocks/{id} returns the correct block."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db,
        display_name="Fetch Me",
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
    )
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/automation-blocks/{block.id}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == str(block.id)
    assert body["display_name"] == "Fetch Me"
    assert body["subtype"] == "chat"


# ---------------------------------------------------------------------------
# Test 6: GET /{id} unknown → 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_block_unknown_id_returns_404(db):
    """GET a non-existent block id → 404."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/automation-blocks/{uuid.uuid4()}")

    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Test 7: PATCH → 200; fields updated; changes dict correct
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_block_updates_fields(db):
    """PATCH updates only the provided fields and returns the updated block."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Original Name", enabled=True)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"display_name": "Renamed Block", "enabled": False},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["display_name"] == "Renamed Block"
    assert body["enabled"] is False

    # Verify DB state in test transaction
    await db.refresh(block)
    assert block.display_name == "Renamed Block"
    assert block.enabled is False


# ---------------------------------------------------------------------------
# Test 8: PATCH bad kind → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_block_bad_kind_returns_422(db):
    """PATCH with an invalid kind → 422."""
    admin = await _make_admin_user(db)
    block = await _make_block(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"kind": "invalid_kind"},
        )

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 9: PATCH unknown id → 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_block_unknown_id_returns_404(db):
    """PATCH on a non-existent block id → 404."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{uuid.uuid4()}",
            json={"display_name": "irrelevant"},
        )

    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Test 10: DELETE unreferenced block → 204; row gone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_unreferenced_block_returns_204(db):
    """DELETE a block that has no referencing steps → 204; row gone."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Delete Me")
    block_id = block.id
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blocks/{block_id}")

    assert resp.status_code == 204, resp.text

    # Verify the block is gone from the DB (within test transaction).
    deleted = await db.get(AutomationBlock, block_id)
    assert deleted is None


# ---------------------------------------------------------------------------
# Test 11: DELETE block referenced by an automation_step → 409; row still present
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_referenced_block_returns_409(db):
    """DELETE a block that is used by an automation_step → 409 Conflict.

    The block must NOT be deleted; the automation_step is the blocker.
    """
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="In Use Block")
    _, step = await _make_automation_with_step(db, block, admin)

    assert step.block_id == block.id  # sanity

    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blocks/{block.id}")

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "1 automation step(s)" in detail
    assert "delete or reassign" in detail.lower()

    # Block must still exist
    still_there = await db.get(AutomationBlock, block.id)
    assert still_there is not None


# ---------------------------------------------------------------------------
# Test 12: DELETE unknown id → 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_block_unknown_id_returns_404(db):
    """DELETE on a non-existent block id → 404."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blocks/{uuid.uuid4()}")

    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# Test 13: AdminActionType CHECK constraint accepts all three new values
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_action_type_automation_block_created_accepted(session_factory):
    """automation_block_created is accepted by the audit_admin_actions CHECK."""
    user = await _make_committed_user(session_factory)

    await _insert_admin_action(
        action_id=uuid.uuid4(),
        admin_user_id=user.id,
        action_type=AdminActionType.AUTOMATION_BLOCK_CREATED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"block_id": str(uuid.uuid4()), "display_name": "test"},
        tables_written=["automation_blocks"],
    )

    async with session_factory() as s:
        result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == user.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
            )
        )
        row = result.scalar_one_or_none()
    assert row is not None, "automation_block_created should be accepted by the CHECK constraint"
    assert row.action_type == "automation_block_created"


@pytest.mark.asyncio
async def test_admin_action_type_automation_block_updated_accepted(session_factory):
    """automation_block_updated is accepted by the audit_admin_actions CHECK."""
    user = await _make_committed_user(session_factory)

    await _insert_admin_action(
        action_id=uuid.uuid4(),
        admin_user_id=user.id,
        action_type=AdminActionType.AUTOMATION_BLOCK_UPDATED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"block_id": str(uuid.uuid4()), "changes": {"enabled": False}},
        tables_written=["automation_blocks"],
    )

    async with session_factory() as s:
        result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == user.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_UPDATED.value,
            )
        )
        row = result.scalar_one_or_none()
    assert row is not None, "automation_block_updated should be accepted by the CHECK constraint"
    assert row.action_type == "automation_block_updated"


@pytest.mark.asyncio
async def test_admin_action_type_automation_block_deleted_accepted(session_factory):
    """automation_block_deleted is accepted by the audit_admin_actions CHECK."""
    user = await _make_committed_user(session_factory)

    await _insert_admin_action(
        action_id=uuid.uuid4(),
        admin_user_id=user.id,
        action_type=AdminActionType.AUTOMATION_BLOCK_DELETED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"block_id": str(uuid.uuid4()), "display_name": "gone"},
        tables_written=["automation_blocks"],
    )

    async with session_factory() as s:
        result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == user.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_DELETED.value,
            )
        )
        row = result.scalar_one_or_none()
    assert row is not None, "automation_block_deleted should be accepted by the CHECK constraint"
    assert row.action_type == "automation_block_deleted"


# ---------------------------------------------------------------------------
# required_skill_id on the admin block API (tests 14–17)
# ---------------------------------------------------------------------------


async def _make_admin_skill(db: AsyncSession) -> Skill:
    """Create the minimal provider → model → server → skill chain."""
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()

    model = LlmModel(
        provider_id=provider.id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()

    server = McpServer(
        display_name=f"Test MCP Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="none",
    )
    db.add(server)
    await db.flush()

    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Test Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="test-tool"))
    await db.flush()
    return skill


# ---------------------------------------------------------------------------
# Test 14: POST with valid required_skill_id → 201; field persisted + in response
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_with_required_skill_id(db):
    """POST with a valid required_skill_id persists the field; response includes it."""
    admin = await _make_admin_user(db)
    skill = await _make_admin_skill(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Block With Skill Gate",
                "max_autonomy": "read_only",
                "required_skill_id": str(skill.id),
                "source": "free_prompt",
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["required_skill_id"] == str(skill.id), (
        f"Expected required_skill_id={skill.id!s}, got {body['required_skill_id']!r}"
    )

    # Verify DB persistence within the test transaction.
    block_id = uuid.UUID(body["id"])
    persisted = await db.get(AutomationBlock, block_id)
    assert persisted is not None
    assert persisted.required_skill_id == skill.id


# ---------------------------------------------------------------------------
# Test 15: POST with non-existent required_skill_id → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_with_nonexistent_required_skill_id_returns_400(db):
    """POST with a UUID that doesn't reference any skill → 400 Bad Request."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    nonexistent_skill_id = str(uuid.uuid4())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Bad Skill Block",
                "required_skill_id": nonexistent_skill_id,
                "source": "free_prompt",
            },
        )

    assert resp.status_code == 400, resp.text
    assert nonexistent_skill_id in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Test 16: PATCH with valid required_skill_id → 200; field updated + in response
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_block_required_skill_id(db):
    """PATCH updates required_skill_id; response and DB row reflect the new value."""
    admin = await _make_admin_user(db)
    skill = await _make_admin_skill(db)
    block = await _make_block(db)  # starts with required_skill_id=None
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"required_skill_id": str(skill.id)},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["required_skill_id"] == str(skill.id)

    # Verify DB state within the test transaction.
    await db.refresh(block)
    assert block.required_skill_id == skill.id


# ---------------------------------------------------------------------------
# Test 17: PATCH with non-existent required_skill_id → 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_block_nonexistent_required_skill_id_returns_400(db):
    """PATCH with a UUID that doesn't reference any skill → 400 Bad Request."""
    admin = await _make_admin_user(db)
    block = await _make_block(db)
    app = _make_app(admin, db)
    nonexistent_skill_id = str(uuid.uuid4())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"required_skill_id": nonexistent_skill_id},
        )

    assert resp.status_code == 400, resp.text
    assert nonexistent_skill_id in resp.json()["detail"]


# ---------------------------------------------------------------------------
# ai_step Source = library_skill write path (this whole write path was previously untested:
# _validate_source_skill's body could be replaced with a bare `return` and
# every existing test still passed).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_block_library_skill_happy_path(db):
    """POST source='library_skill' + a valid source_skill_id -> 201, persisted."""
    admin = await _make_admin_user(db)
    skill = await _make_admin_skill(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Library Skill Block",
                "max_autonomy": "read_only",
                "source": "library_skill",
                "source_skill_id": str(skill.id),
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == "library_skill"
    assert body["source_skill_id"] == str(skill.id)

    block_id = uuid.UUID(body["id"])
    persisted = await db.get(AutomationBlock, block_id)
    assert persisted is not None
    assert persisted.source == "library_skill"
    assert persisted.source_skill_id == skill.id


@pytest.mark.asyncio
async def test_create_block_library_skill_nonexistent_source_skill_id_returns_400(db):
    """POST source='library_skill' + a UUID naming no skill -> 400, not 500.

    This is the mutation-killing case: without
    ``_validate_source_skill`` actually running, this UUID reaches the
    ``source_skill_id`` FK unvalidated and the request would 500 instead of
    400. Verified by deleting the validator's body and re-running this
    test.
    """
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    nonexistent_skill_id = str(uuid.uuid4())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Bad Library Skill Block",
                "source": "library_skill",
                "source_skill_id": nonexistent_skill_id,
            },
        )

    assert resp.status_code == 400, resp.text
    assert nonexistent_skill_id in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_block_library_skill_without_source_skill_id_returns_422(db):
    """POST source='library_skill' with no source_skill_id -> 422 (Pydantic
    layer — validate_ai_step_source_pairing), never reaches the service."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Incomplete Library Skill Block",
                "source": "library_skill",
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_patch_block_library_skill_to_free_prompt_requires_explicit_null_skill_id(db):
    """The transition, through the real endpoint: switching an existing
    library_skill block to free_prompt requires sending
    source_skill_id: null explicitly in the same PATCH — omitting it leaves
    the stored skill id in place and the effective-state validator rejects
    the patch with 422 (the exact wire-protocol tool-description issue)."""
    admin = await _make_admin_user(db)
    skill = await _make_admin_skill(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "action",
                "subtype": "ai_step",
                "display_name": "Switchable Block",
                "source": "library_skill",
                "source_skill_id": str(skill.id),
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        block_id = create_resp.json()["id"]

        # Omitting source_skill_id leaves the stored UUID in place -> 422.
        bad_resp = await client.patch(
            f"/api/admin/automation-blocks/{block_id}",
            json={"source": "free_prompt"},
        )
        assert bad_resp.status_code == 422, bad_resp.text

        # Sending source_skill_id: null explicitly clears it -> 200.
        good_resp = await client.patch(
            f"/api/admin/automation-blocks/{block_id}",
            json={"source": "free_prompt", "source_skill_id": None},
        )
        assert good_resp.status_code == 200, good_resp.text
        body = good_resp.json()
        assert body["source"] == "free_prompt"
        assert body["source_skill_id"] is None


# ---------------------------------------------------------------------------
# Webhook trigger block (authoring slice): the block declares
# only the auth METHOD in `config` — no secret, no endpoint, no verification.
# Tests 18–25.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_webhook_block_token_auth_returns_201(db):
    """POST trigger/webhook with config={auth_type:'token'} → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Inbound Webhook (token)",
                "config": {"auth_type": "token"},
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "trigger"
    assert body["subtype"] == "webhook"
    assert body["config"] == {"auth_type": "token"}


@pytest.mark.asyncio
async def test_create_webhook_block_hmac_auth_returns_201(db):
    """POST trigger/webhook with a full HMAC config → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Inbound Webhook (hmac)",
                "config": {
                    "auth_type": "hmac",
                    "signature_header": "X-Hub-Signature-256",
                    "provider": "github",
                },
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["config"] == {
        "auth_type": "hmac",
        "signature_header": "X-Hub-Signature-256",
        "provider": "github",
    }


@pytest.mark.asyncio
async def test_create_webhook_block_hmac_without_provider_returns_201(db):
    """POST trigger/webhook hmac config with no (optional) provider → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Inbound Webhook (hmac, no provider)",
                "config": {
                    "auth_type": "hmac",
                    "signature_header": "X-Signature",
                },
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["config"] == {
        "auth_type": "hmac",
        "signature_header": "X-Signature",
    }


@pytest.mark.asyncio
async def test_create_webhook_block_missing_auth_type_returns_422(db):
    """POST trigger/webhook with no config (no auth_type) → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Broken Webhook",
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_create_webhook_block_invalid_auth_type_returns_422(db):
    """POST trigger/webhook with an auth_type outside {token, hmac} → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Broken Webhook",
                "config": {"auth_type": "basic"},
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_create_webhook_block_hmac_without_signature_header_returns_422(db):
    """POST trigger/webhook with auth_type=hmac but no signature_header → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "trigger",
                "subtype": "webhook",
                "display_name": "Broken HMAC Webhook",
                "config": {"auth_type": "hmac"},
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_patch_webhook_block_to_hmac_without_signature_header_returns_422(db):
    """PATCHing an existing token webhook block's config to hmac (no header) → 422.

    Proves the validator checks the EFFECTIVE config after the patch is
    applied (merged with the block's current config), same discipline as the
    (kind, subtype) pair validation above.
    """
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.TRIGGER, subtype="webhook", max_autonomy=None
    )
    block.config = {"auth_type": "token"}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"config": {"auth_type": "hmac"}},
        )

    assert resp.status_code == 422, resp.text

    await db.refresh(block)
    assert block.config == {"auth_type": "token"}


@pytest.mark.asyncio
async def test_patch_webhook_block_config_valid_change_succeeds(db):
    """PATCHing a webhook block's config to a valid hmac shape → 200."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.TRIGGER, subtype="webhook", max_autonomy=None
    )
    block.config = {"auth_type": "token"}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={
                "config": {
                    "auth_type": "hmac",
                    "signature_header": "X-Hub-Signature-256",
                    "provider": "github",
                }
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"] == {
        "auth_type": "hmac",
        "signature_header": "X-Hub-Signature-256",
        "provider": "github",
    }


# ---------------------------------------------------------------------------
# Delivery/chat block config.conversation_mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_delivery_block_no_conversation_mode_returns_201(db):
    """POST delivery/chat with NO config (conversation_mode omitted) → 201.

    The runner treats a missing conversation_mode as per_run (fail-safe,
    same shape as the pre-existing seeded "Chat Delivery" block) — the admin
    API must accept the omission, not require the field.
    """
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "chat",
                "display_name": "Chat Delivery (no mode)",
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["config"] == {}


@pytest.mark.asyncio
async def test_create_chat_delivery_block_per_run_mode_returns_201(db):
    """POST delivery/chat with config.conversation_mode='per_run' → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "chat",
                "display_name": "Chat Delivery (per_run)",
                "config": {"conversation_mode": "per_run"},
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["config"] == {"conversation_mode": "per_run"}


@pytest.mark.asyncio
async def test_create_chat_delivery_block_single_mode_returns_201(db):
    """POST delivery/chat with config.conversation_mode='single' → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "chat",
                "display_name": "Chat Delivery (single)",
                "config": {"conversation_mode": "single"},
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["config"] == {"conversation_mode": "single"}


@pytest.mark.asyncio
async def test_create_chat_delivery_block_bad_conversation_mode_returns_422(db):
    """POST delivery/chat with an out-of-set conversation_mode → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "chat",
                "display_name": "Broken Chat Delivery",
                "config": {"conversation_mode": "every_time"},
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_patch_chat_delivery_block_to_single_mode_succeeds(db):
    """PATCHing an existing delivery/chat block's config to add
    conversation_mode='single' → 200 (proves the EFFECTIVE-config validator
    branch, same discipline as the webhook-trigger PATCH tests above)."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.DELIVERY, subtype="chat", max_autonomy=None
    )
    block.config = {}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"config": {"conversation_mode": "single"}},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["config"] == {"conversation_mode": "single"}


@pytest.mark.asyncio
async def test_patch_chat_delivery_block_bad_conversation_mode_returns_422(db):
    """PATCHing a delivery/chat block's config to an invalid conversation_mode
    → 422; the block's stored config is left unchanged."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.DELIVERY, subtype="chat", max_autonomy=None
    )
    block.config = {"conversation_mode": "per_run"}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"config": {"conversation_mode": "nightly"}},
        )

    assert resp.status_code == 422, resp.text

    await db.refresh(block)
    assert block.config == {"conversation_mode": "per_run"}


# ---------------------------------------------------------------------------
# Delivery/webhook block config.auth_type — mirrors the
# trigger/webhook validator tests above (18-25), same shape, delivery side.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_webhook_delivery_block_token_auth_returns_201(db):
    """POST delivery/webhook with config={auth_type:'token'} → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "webhook",
                "display_name": "Outbound Webhook (token)",
                "config": {"auth_type": "token"},
            },
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "delivery"
    assert body["subtype"] == "webhook"
    assert body["config"] == {"auth_type": "token"}


@pytest.mark.asyncio
async def test_create_webhook_delivery_block_hmac_auth_returns_201(db):
    """POST delivery/webhook with a full HMAC config → 201."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "webhook",
                "display_name": "Outbound Webhook (hmac)",
                "config": {
                    "auth_type": "hmac",
                    "signature_header": "X-CollHive-Signature",
                },
            },
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["config"] == {
        "auth_type": "hmac",
        "signature_header": "X-CollHive-Signature",
    }


@pytest.mark.asyncio
async def test_create_webhook_delivery_block_missing_auth_type_returns_422(db):
    """POST delivery/webhook with no config (no auth_type) → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "webhook",
                "display_name": "Broken Outbound Webhook",
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_create_webhook_delivery_block_invalid_auth_type_returns_422(db):
    """POST delivery/webhook with an auth_type outside {token, hmac} → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "webhook",
                "display_name": "Broken Outbound Webhook",
                "config": {"auth_type": "basic"},
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_create_webhook_delivery_block_hmac_without_signature_header_returns_422(db):
    """POST delivery/webhook with auth_type=hmac but no signature_header → 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/admin/automation-blocks",
            json={
                "kind": "delivery",
                "subtype": "webhook",
                "display_name": "Broken HMAC Outbound Webhook",
                "config": {"auth_type": "hmac"},
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_patch_webhook_delivery_block_to_hmac_without_signature_header_returns_422(db):
    """PATCHing an existing token delivery/webhook block's config to hmac
    (no header) → 422 — the EFFECTIVE-config validator applies to delivery
    just like it does for the trigger side."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.DELIVERY, subtype="webhook", max_autonomy=None
    )
    block.config = {"auth_type": "token"}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={"config": {"auth_type": "hmac"}},
        )

    assert resp.status_code == 422, resp.text

    await db.refresh(block)
    assert block.config == {"auth_type": "token"}


@pytest.mark.asyncio
async def test_patch_webhook_delivery_block_config_valid_change_succeeds(db):
    """PATCHing a delivery/webhook block's config to a valid hmac shape → 200."""
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, kind=AutomationBlockKind.DELIVERY, subtype="webhook", max_autonomy=None
    )
    block.config = {"auth_type": "token"}
    await db.flush()
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blocks/{block.id}",
            json={
                "config": {
                    "auth_type": "hmac",
                    "signature_header": "X-CollHive-Signature",
                }
            },
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["config"] == {
        "auth_type": "hmac",
        "signature_header": "X-CollHive-Signature",
    }
