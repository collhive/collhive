"""Integration tests for the admin blueprint-AUTHORING REST API.

HTTP-level: proves the thin REST adapter in
``backend/api/admin/automations.py`` translates ``ServiceError``s (and
``GraphValidationFailedError``) to the right status codes and returns the
right response shapes. Mirrors ``test_personas_admin_api.py``'s
``_make_app``/``db``/``session_factory`` pattern.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AiStepSource,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationTriggerWebhook,
)
from backend.db.models.configuration import Skill
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._automations_engine import claim_due_instance_trigger_steps
from backend.tests.fixtures.persona_access import offer_blueprint
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for mint_trigger_webhook's webhook-url
    building (get_public_url raises RuntimeError otherwise) — needed as of
    the first test in this file to
    mint a webhook credential from the admin authoring surface itself
    (mirrors test_automation_blueprints_api.py's own fixture of the same
    name/shape)."""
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


async def _make_non_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_blueprint(db: AsyncSession, *, display_name: str = "Test Blueprint") -> Automation:
    blueprint = Automation(user_id=None, display_name=display_name)
    db.add(blueprint)
    await db.flush()
    return blueprint


async def _make_full_block_set(
    db: AsyncSession,
) -> tuple[AutomationBlock, AutomationBlock, AutomationBlock]:
    """A (trigger/scheduled, action/ai_step[free_prompt], delivery/chat)
    block set — the minimal shape ``validate_graph`` accepts (it rejects
    any graph with no trigger step, so an admin blueprint's graph can never
    be saved genuinely empty — see ``no_trigger_step``)."""
    trigger = AutomationBlock(
        kind="trigger", subtype="scheduled", display_name="Scheduled", enabled=True
    )
    action = AutomationBlock(
        kind="action",
        subtype="ai_step",
        display_name="AI Step",
        config={"prompt_template": "Say hello."},
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    delivery = AutomationBlock(kind="delivery", subtype="chat", display_name="Chat", enabled=True)
    db.add_all([trigger, action, delivery])
    await db.flush()
    return trigger, action, delivery


async def _make_skill(db: AsyncSession) -> Skill:
    """Create the minimal LlmProvider + LlmModel + Skill needed
    to populate an ``AutomationBlock.required_skill_id`` FK -- copied from
    ``test_automations_api.py``'s ``_make_provider_model``/
    ``_make_test_skill`` (no role/grant setup needed here since
    the admin blueprint-authoring path never checks dispatchability -- see
    ``test_admin_save_graph_with_rbac_gated_block_is_a_noop`` below)."""
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Test Skill")
    db.add(skill)
    await db.flush()
    return skill


async def _make_delivery_webhook_block(db: AsyncSession) -> AutomationBlock:
    block = AutomationBlock(
        kind="delivery",
        subtype="webhook",
        display_name="Outbound Webhook",
        config={"auth_type": "token"},
        parameter_schema={},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


def _make_app_with_real_admin_check(user: User, session_factory: async_sessionmaker):
    """Like ``_make_app``, but leaves the REAL ``get_admin_user`` dependency
    in place (only ``get_current_user`` is overridden) — needed to actually
    exercise its ``is_admin`` check. ``_make_app`` overrides ``get_admin_user``
    directly, which bypasses that check entirely (deliberately, for every
    OTHER test here, which all pass an already-admin user and don't care to
    re-prove the gate on every call).

    Mirrors ``test_wrapper_test_operation_endpoint.py::_make_app``: the
    override reads the caller's COMMITTED ``users.role`` (via a genuinely
    separate connection — ``session_factory``, not the transactional ``db``
    fixture, which no other connection can see until teardown rolls it back
    anyway) and builds the ``Actor`` from it (``make_actor(user, is_admin=None)``
    derives ``is_admin`` from the row) so the 403/200 outcome is decided by
    real DB state — NOT by ``make_actor``'s own ``is_admin=True`` default
    (meant for tests that bypass this gate on purpose), which would make a
    403 assertion here vacuous."""
    app = create_app()

    async def _override_user():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = _override_user
    return app


# ---------------------------------------------------------------------------
# Admin gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blueprints_non_admin_403(session_factory):
    async with session_factory() as s:
        non_admin = await _make_non_admin_user(s)
        await s.commit()
        await s.refresh(non_admin)

    app = _make_app_with_real_admin_check(non_admin, session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/automation-blueprints")
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# list / get / create / update / delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blueprints_includes_unpublished(db):
    admin = await _make_admin_user(db)
    unpublished = await _make_blueprint(db, display_name="Unpublished")
    published = await _make_blueprint(db, display_name="Published")
    published.published = True
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/automation-blueprints")
    assert resp.status_code == 200
    ids = {row["id"] for row in resp.json()}
    assert str(unpublished.id) in ids
    assert str(published.id) in ids


@pytest.mark.asyncio
async def test_list_and_get_blueprint_enabled_instance_count_excludes_disabled(db):
    """`instance_count` counts every
    AutomationInstance regardless of `enabled` (unchanged, existing
    behaviour every other caller of this field relies on); the NEW
    `enabled_instance_count` field must count only the enabled ones — the
    admin Overview's "Active automations" metric needs that distinction,
    not the raw total. Three instances on one blueprint: two enabled, one
    disabled.

    A 1-enabled/
    1-disabled fixture makes `enabled_instance_count == 1` pass whether
    the field counts enabled instances OR, by an inverted-filter bug,
    disabled ones — both are 1. This asymmetric 2-enabled/1-disabled
    shape (`instance_count=3`, `enabled_instance_count=2`) makes that
    exact mutation (`enabled == False` instead of `== True`) produce a
    DIFFERENT wrong number (1, not 2) — genuinely distinguishing the two
    filters, not just happening to agree on this fixture.
    """
    admin = await _make_admin_user(db)
    owner_a = await _make_non_admin_user(db)
    owner_b = await _make_non_admin_user(db)
    owner_c = await _make_non_admin_user(db)
    blueprint = await _make_blueprint(db)
    db.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner_a.id, enabled=True))
    db.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner_b.id, enabled=True))
    db.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner_c.id, enabled=False))
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/api/admin/automation-blueprints")
        detail_resp = await client.get(f"/api/admin/automation-blueprints/{blueprint.id}")

    assert list_resp.status_code == 200
    row = next(r for r in list_resp.json() if r["id"] == str(blueprint.id))
    assert row["instance_count"] == 3
    assert row["enabled_instance_count"] == 2

    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["instance_count"] == 3
    assert detail["enabled_instance_count"] == 2


@pytest.mark.asyncio
async def test_get_blueprint_404_for_unknown_id(db):
    admin = await _make_admin_user(db)
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/automation-blueprints/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_get_blueprint_404_for_a_private_blueprint(db):
    """A user's own private blueprint (user_id NOT NULL) must read as 404
    on this admin surface — indistinguishable from an unknown id."""
    admin = await _make_admin_user(db)
    owner = await _make_non_admin_user(db)
    private = Automation(user_id=owner.id, display_name="Private")
    db.add(private)
    await db.flush()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/automation-blueprints/{private.id}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_create_blueprint_returns_empty_unpublished_shell(session_factory):
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        await s.commit()
        await s.refresh(admin)

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/automation-blueprints", json={"display_name": "New"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["display_name"] == "New"
    assert body["published"] is False
    assert body["instance_count"] == 0
    assert body["steps"] == []


@pytest.mark.asyncio
async def test_update_blueprint_display_name(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blueprints/{blueprint.id}", json={"display_name": "Renamed"}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "Renamed"


@pytest.mark.asyncio
async def test_update_blueprint_display_name_explicit_null_is_422(db):
    """``PATCH {"display_name": null}`` must
    be rejected — an explicit null is a client bug (there is nothing else
    ``display_name`` could mean set to null; omitting the field entirely is
    the correct way to leave it unchanged), distinct from simply not
    supplying the field at all (which the same schema still allows)."""
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blueprints/{blueprint.id}", json={"display_name": None}
        )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_update_blueprint_display_name_empty_string_is_422(db):
    """An empty ``display_name`` is also rejected on PATCH."""
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/admin/automation-blueprints/{blueprint.id}", json={"display_name": ""}
        )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_create_blueprint_empty_display_name_is_422(db):
    """An empty ``display_name`` is rejected on create too."""
    admin = await _make_admin_user(db)
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/automation-blueprints", json={"display_name": ""})
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_delete_blueprint_succeeds_when_no_instances(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blueprints/{blueprint.id}")
    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
async def test_delete_blueprint_409_when_instance_exists(db):
    admin = await _make_admin_user(db)
    owner = await _make_non_admin_user(db)
    blueprint = await _make_blueprint(db)
    db.add(AutomationInstance(blueprint_id=blueprint.id, user_id=owner.id))
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blueprints/{blueprint.id}")
    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_delete_blueprint_audits_persona_automations_in_tables_written(session_factory):
    """Deleting a blueprint cascades its
    ``persona_automations``/``automation_trigger_webhooks``/
    ``automation_delivery_webhooks`` rows via the FK's own ``ON DELETE
    CASCADE`` — the audit's ``tables_written`` must name that cascade, not
    just ``automations``/``automation_steps``."""
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        await s.commit()
        await s.refresh(admin)
        blueprint_id = blueprint.id

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/automation-blueprints/{blueprint_id}")
    assert resp.status_code == 204, resp.text
    await _drain_background_tasks()

    async with session_factory() as s:
        result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.BLUEPRINT_DELETED.value,
            )
        )
        action = result.scalar_one()
    assert "persona_automations" in action.tables_written


# ---------------------------------------------------------------------------
# publish / unpublish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_then_unpublish_round_trip(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        publish_resp = await client.post(f"/api/admin/automation-blueprints/{blueprint.id}/publish")
        assert publish_resp.status_code == 200, publish_resp.text
        assert publish_resp.json()["published"] is True

        unpublish_resp = await client.post(
            f"/api/admin/automation-blueprints/{blueprint.id}/unpublish"
        )
        assert unpublish_resp.status_code == 200, unpublish_resp.text
        assert unpublish_resp.json()["published"] is False


@pytest.mark.asyncio
async def test_publish_is_idempotent(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(f"/api/admin/automation-blueprints/{blueprint.id}/publish")
        second = await client.post(f"/api/admin/automation-blueprints/{blueprint.id}/publish")
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["published"] is True


@pytest.mark.asyncio
async def test_unpublish_does_not_touch_existing_instances(db):
    """Rule: unpublishing never touches an existing
    AutomationInstance — an enabler keeps running exactly as before."""
    admin = await _make_admin_user(db)
    owner = await _make_non_admin_user(db)
    blueprint = await _make_blueprint(db)
    blueprint.published = True
    instance = AutomationInstance(blueprint_id=blueprint.id, user_id=owner.id, enabled=True)
    db.add(instance)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/automation-blueprints/{blueprint.id}/unpublish")
    assert resp.status_code == 200
    assert resp.json()["published"] is False

    # Read back through the SAME `db` fixture session, not a fresh engine
    # connection: the fixture wraps the whole test in one outer transaction
    # that a separate connection can never see (never committed to the
    # database — only rolled back at teardown), so a genuinely independent
    # connection would see nothing at all here regardless of correctness.
    await db.refresh(instance)
    assert instance.enabled is True


@pytest.mark.asyncio
async def test_unpublished_blueprint_invisible_on_employee_facing_list(session_factory):
    """Rule: unpublished blueprints are invisible
    to GET /api/automations/blueprints (the employee-facing surface)."""
    from backend.api.automations import router as automations_router
    from backend.main import create_app as _create_app

    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s, display_name="Unpublished for employees")
        await s.commit()
        await s.refresh(admin)
        blueprint_id = blueprint.id

    admin_app = _make_app(admin)
    async with AsyncClient(
        transport=ASGITransport(app=admin_app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/admin/automation-blueprints")
    assert str(blueprint_id) in {row["id"] for row in resp.json()}

    employee_app = _create_app()

    async def _override_user():
        return make_actor(admin)

    employee_app.dependency_overrides[get_current_user] = _override_user
    assert automations_router  # imported only to document the route this proves
    async with AsyncClient(
        transport=ASGITransport(app=employee_app), base_url="http://test"
    ) as client:
        employee_resp = await client.get("/api/automations/blueprints")
    assert employee_resp.status_code == 200
    assert str(blueprint_id) not in {row["id"] for row in employee_resp.json()}


# ---------------------------------------------------------------------------
# graph save / validate — incl. the delivery/webhook 422
# ---------------------------------------------------------------------------


def _graph_save_body(version: str, steps: list[dict] | None = None) -> dict:
    return {"steps": steps or [], "edges": [], "paths": [], "version": version}


async def _drain_background_tasks() -> None:
    """A mutating admin route's ``write_admin_action`` audit write is
    scheduled fire-and-forget (``asyncio.create_task`` — see
    ``backend/telemetry/writer.py``); it is NOT guaranteed to have
    completed by the time an ``AsyncClient`` call returns, so a test that
    asserts on the resulting ``audit_admin_actions`` row right afterward
    can flake (found empirically: intermittent ``assert 0 == 1`` on the
    audit-row count in this exact file). Mirrors
    ``test_automation_blueprints_admin_tools.py``'s own helper of the same
    name."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_save_valid_trigger_action_delivery_graph_succeeds(db):
    """A genuinely empty graph is rejected by the shared structural
    validator (``no_trigger_step`` — reused unmodified from
    ``backend.automations.graph_validation.validate_graph``, see
    ``_make_full_block_set``'s docstring); this is the minimal graph shape
    that DOES save cleanly."""
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    trigger_block, action_block, delivery_block = await _make_full_block_set(db)
    await db.commit()

    trigger_id, action_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    body = _graph_save_body(
        blueprint.updated_at.isoformat(),
        steps=[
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
    )
    body["edges"] = [
        {"from_step_id": trigger_id, "to_step_id": action_id, "outcome_key": None},
        {"from_step_id": action_id, "to_step_id": delivery_id, "outcome_key": None},
    ]

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(f"/api/admin/automation-blueprints/{blueprint.id}/graph", json=body)
    assert resp.status_code == 200, resp.text
    result_body = resp.json()
    assert len(result_body["steps"]) == 3
    assert len(result_body["edges"]) == 2


@pytest.mark.asyncio
async def test_admin_save_graph_with_rbac_gated_block_is_a_noop(db):
    """The catalogue-visibility rule ``save_automation_graph``
    now applies to a NEW step's block (a non-NULL ``required_skill_id`` the
    caller's role can't dispatch) is a deliberate NO-OP for admin blueprint
    authoring -- ``save_blueprint_graph`` always calls
    ``_compute_full_graph_issues`` with ``user_id=None``, and the shared
    check skips entirely when ``user_id is None`` (mirrors
    ``validate_blueprint_graph``'s own ``user_id=None`` call).

    An admin's catalogue is every block, so a NEW step referencing a
    skill-gated action block -- one no role anywhere has been granted --
    must still save 200, not 422."""
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    trigger_block, _default_action_block, delivery_block = await _make_full_block_set(db)
    gated_skill = await _make_skill(db)
    gated_action_block = AutomationBlock(
        kind="action",
        subtype="ai_step",
        display_name="RBAC-gated Action",
        config={"prompt_template": "Say hello."},
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
        required_skill_id=gated_skill.id,
    )
    db.add(gated_action_block)
    await db.flush()
    await db.commit()

    trigger_id, action_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    body = _graph_save_body(
        blueprint.updated_at.isoformat(),
        steps=[
            {
                "id": trigger_id,
                "block_id": str(trigger_block.id),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": action_id,
                "block_id": str(gated_action_block.id),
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
    )
    body["edges"] = [
        {"from_step_id": trigger_id, "to_step_id": action_id, "outcome_key": None},
        {"from_step_id": action_id, "to_step_id": delivery_id, "outcome_key": None},
    ]

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(f"/api/admin/automation-blueprints/{blueprint.id}/graph", json=body)
    assert resp.status_code == 200, resp.text
    result_body = resp.json()
    assert len(result_body["steps"]) == 3
    assert any(s["block_id"] == str(gated_action_block.id) for s in result_body["steps"])


@pytest.mark.asyncio
async def test_save_graph_stale_version_409(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint.id}/graph",
            json=_graph_save_body("2020-01-01T00:00:00+00:00"),
        )
    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_save_graph_with_delivery_webhook_step_422(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    webhook_block = await _make_delivery_webhook_block(db)
    await db.commit()

    step_id = str(uuid.uuid4())
    body = _graph_save_body(
        blueprint.updated_at.isoformat(),
        steps=[
            {
                "id": step_id,
                "block_id": str(webhook_block.id),
                "role": "delivery",
                "position": 0,
                "params": {},
            }
        ],
    )

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(f"/api/admin/automation-blueprints/{blueprint.id}/graph", json=body)
    assert resp.status_code == 422, resp.text
    issues = resp.json()["detail"]
    assert any(i["code"] == "admin_blueprint_delivery_webhook_unsupported" for i in issues)


@pytest.mark.asyncio
async def test_validate_graph_with_delivery_webhook_step_reports_issue_without_writing(db):
    admin = await _make_admin_user(db)
    blueprint = await _make_blueprint(db)
    webhook_block = await _make_delivery_webhook_block(db)
    await db.commit()

    step_id = str(uuid.uuid4())
    body = _graph_save_body(
        blueprint.updated_at.isoformat(),
        steps=[
            {
                "id": step_id,
                "block_id": str(webhook_block.id),
                "role": "delivery",
                "position": 0,
                "params": {},
            }
        ],
    )

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/admin/automation-blueprints/{blueprint.id}/graph/validate", json=body
        )
    assert resp.status_code == 200, resp.text
    issues = resp.json()["issues"]
    assert any(i["code"] == "admin_blueprint_delivery_webhook_unsupported" for i in issues)


# ---------------------------------------------------------------------------
# save_blueprint_graph reconciles
# automation_instance_steps for every existing instance of the blueprint.
# ---------------------------------------------------------------------------


async def _make_trigger_webhook_block(db: AsyncSession) -> AutomationBlock:
    block = AutomationBlock(
        kind="trigger",
        subtype="webhook",
        display_name="Webhook Trigger",
        config={"auth_type": "token"},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


async def _publish_and_enable(
    session_factory: async_sessionmaker,
    client,
    blueprint_id: uuid.UUID,
    trigger_block_id: uuid.UUID,
    action_block_id: uuid.UUID,
    delivery_block_id: uuid.UUID,
    *,
    version: str,
) -> tuple[dict, uuid.UUID]:
    """Save an initial (trigger, action, delivery) graph via the real REST
    route, publish it, then commit a real ``AutomationInstance`` (+ one
    instance-step per blueprint step) directly — simulating a real
    enabler without going through the employee-facing ``enable_blueprint``
    endpoint (out of scope for this admin-only test file). Returns the
    saved graph's step ids and the instance id.

    Uses a REAL, separately-committed session throughout (never the
    transactional ``db`` fixture) — this test file's mutating admin routes
    each schedule a fire-and-forget ``write_admin_action`` audit write on
    its OWN fresh connection (``patch_writer_session``'s ``_PerCallSessionFactory``,
    ``backend/tests/integration/conftest.py``), which cannot see a row that
    only exists inside another connection's uncommitted transaction — a
    test doing several sequential mutating calls (as every test in this
    section does) gives that background task enough scheduling
    opportunities to actually run before the test ends, hitting a REAL
    ``ForeignKeyViolationError`` against an admin/owner user that was only
    ``flush()``ed, not committed (found empirically writing these tests —
    the very first version used the transactional ``db`` fixture and failed
    intermittently on exactly this).
    """
    trigger_id, action_id, delivery_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    body = _graph_save_body(
        version,
        steps=[
            {
                "id": trigger_id,
                "block_id": str(trigger_block_id),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": action_id,
                "block_id": str(action_block_id),
                "role": "action",
                "position": 0,
                "params": {},
            },
            {
                "id": delivery_id,
                "block_id": str(delivery_block_id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
    )
    body["edges"] = [
        {"from_step_id": trigger_id, "to_step_id": action_id, "outcome_key": None},
        {"from_step_id": action_id, "to_step_id": delivery_id, "outcome_key": None},
    ]
    save_resp = await client.put(
        f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
    )
    assert save_resp.status_code == 200, save_resp.text
    saved = save_resp.json()

    publish_resp = await client.post(f"/api/admin/automation-blueprints/{blueprint_id}/publish")
    assert publish_resp.status_code == 200, publish_resp.text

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
        instance = AutomationInstance(blueprint_id=blueprint_id, user_id=owner.id, enabled=True)
        s.add(instance)
        await s.flush()
        for step in saved["steps"]:
            s.add(
                AutomationInstanceStep(
                    instance_id=instance.id,
                    step_id=uuid.UUID(step["id"]),
                    params=step["params"],
                    next_run_at=(datetime.now(UTC) if step["role"] == "trigger" else None),
                )
            )
        await s.commit()
        instance_id = instance.id

    return {
        "trigger_id": trigger_id,
        "action_id": action_id,
        "delivery_id": delivery_id,
    }, instance_id


@pytest.mark.asyncio
async def test_save_graph_swap_action_step_seeds_instance_step_for_existing_enabler(
    session_factory,
):
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        blueprint.published = True
        trigger_block, action_block, delivery_block = await _make_full_block_set(s)
        await s.commit()
        await s.refresh(admin)
        await s.refresh(blueprint)
        blueprint_updated_at = blueprint.updated_at.isoformat()
        blueprint_id, trigger_block_id = blueprint.id, trigger_block.id
        action_block_id, delivery_block_id = action_block.id, delivery_block.id

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        step_ids, instance_id = await _publish_and_enable(
            session_factory,
            client,
            blueprint_id,
            trigger_block_id,
            action_block_id,
            delivery_block_id,
            version=blueprint_updated_at,
        )

        async with session_factory() as s:
            before_count = (
                await s.execute(
                    select(func.count(AutomationInstanceStep.id)).where(
                        AutomationInstanceStep.instance_id == instance_id
                    )
                )
            ).scalar_one()
        assert before_count == 3

        get_resp = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        current = get_resp.json()

        new_action_id = str(uuid.uuid4())
        body = _graph_save_body(
            current["updated_at"],
            steps=[
                {
                    "id": step_ids["trigger_id"],
                    "block_id": str(trigger_block_id),
                    "role": "trigger",
                    "position": 0,
                    "params": {"interval_seconds": 3600},
                },
                {
                    "id": new_action_id,
                    "block_id": str(action_block_id),
                    "role": "action",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["delivery_id"],
                    "block_id": str(delivery_block_id),
                    "role": "delivery",
                    "position": 1,
                    "params": {},
                },
            ],
        )
        body["edges"] = [
            {
                "from_step_id": step_ids["trigger_id"],
                "to_step_id": new_action_id,
                "outcome_key": None,
            },
            {
                "from_step_id": new_action_id,
                "to_step_id": step_ids["delivery_id"],
                "outcome_key": None,
            },
        ]
        swap_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
    assert swap_resp.status_code == 200, swap_resp.text

    # The pre-existing enabler's instance must have an instance-step
    # row for the NEW action step, not just the trigger/delivery steps
    # that survived unchanged.
    async with session_factory() as s:
        result = await s.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance_id,
                AutomationInstanceStep.step_id == uuid.UUID(new_action_id),
            )
        )
        new_action_instance_step = result.scalar_one_or_none()
        assert new_action_instance_step is not None, (
            "a step added to a published blueprint must seed an instance-step "
            "row for every existing enabler"
        )

        after_count = (
            await s.execute(
                select(func.count(AutomationInstanceStep.id)).where(
                    AutomationInstanceStep.instance_id == instance_id
                )
            )
        ).scalar_one()
    assert after_count == 3, "the old action step's instance-step row must be gone (CASCADE)"


@pytest.mark.asyncio
async def test_save_graph_add_trigger_step_is_claimed_by_scheduler_for_existing_enabler(
    session_factory,
):
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        blueprint.published = True
        trigger_block, action_block, delivery_block = await _make_full_block_set(s)
        await s.commit()
        await s.refresh(admin)
        await s.refresh(blueprint)
        blueprint_updated_at = blueprint.updated_at.isoformat()
        blueprint_id, trigger_block_id = blueprint.id, trigger_block.id
        action_block_id, delivery_block_id = action_block.id, delivery_block.id

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        step_ids, instance_id = await _publish_and_enable(
            session_factory,
            client,
            blueprint_id,
            trigger_block_id,
            action_block_id,
            delivery_block_id,
            version=blueprint_updated_at,
        )

        get_resp = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        current = get_resp.json()

        new_trigger_id = str(uuid.uuid4())
        # Two trigger steps now feed the SAME action step (fan-in, 2+ live
        # inputs) — the structural validator requires each fed-in step to
        # carry an output_key so the merged result is keyed meaningfully
        # (`missing_output_key_fan_in_source`); give both the existing and
        # the new trigger step one.
        existing_steps_with_output_key = [
            {**step, "output_key": "existing_trigger"}
            if step["id"] == step_ids["trigger_id"]
            else step
            for step in current["steps"]
        ]
        body = _graph_save_body(
            current["updated_at"],
            steps=[
                *existing_steps_with_output_key,
                {
                    "id": new_trigger_id,
                    "block_id": str(trigger_block_id),
                    "role": "trigger",
                    "position": 1,
                    "params": {"interval_seconds": 3600},
                    "output_key": "new_trigger",
                },
            ],
        )
        body["edges"] = [
            {"from_step_id": e["from_step_id"], "to_step_id": e["to_step_id"], "outcome_key": None}
            for e in current["edges"]
        ] + [
            {
                "from_step_id": new_trigger_id,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            }
        ]
        add_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
    assert add_resp.status_code == 200, add_resp.text

    # The new trigger step's instance-step row exists AND is claimable
    # — force its cursor into the past (simulating time passing since the
    # save) and prove `claim_due_instance_trigger_steps` (the scheduler's
    # own claim query) finds it for the PRE-EXISTING enabler.
    new_trigger_step_id = uuid.UUID(new_trigger_id)
    async with session_factory() as s:
        result = await s.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance_id,
                AutomationInstanceStep.step_id == new_trigger_step_id,
            )
        )
        new_instance_step = result.scalar_one_or_none()
        assert new_instance_step is not None, (
            "a NEW trigger step must seed an instance-step row for the existing enabler"
        )
        new_instance_step.next_run_at = datetime.now(UTC)
        await s.commit()

        claimed = await claim_due_instance_trigger_steps(s, datetime.now(UTC), limit=50)
        claimed_step_ids = {step.step_id for step in claimed}
        await s.rollback()  # never actually run anything — release the row locks

    assert new_trigger_step_id in claimed_step_ids, (
        "claim_due_instance_trigger_steps (the scheduler's own claim query) must pick "
        "up a NEW trigger step added to a published blueprint for a PRE-EXISTING enabler — "
        "before this fix, no instance-step row existed for it at all, so it could never be "
        "claimed, silently and permanently"
    )


@pytest.mark.asyncio
async def test_save_graph_removing_trigger_webhook_step_with_instance_refused_without_confirm(
    session_factory,
):
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        blueprint.published = True
        trigger_webhook_block = await _make_trigger_webhook_block(s)
        _trigger_block, action_block, delivery_block = await _make_full_block_set(s)
        new_trigger_block = (await _make_full_block_set(s))[0]
        await s.commit()
        await s.refresh(admin)
        await s.refresh(blueprint)
        blueprint_updated_at = blueprint.updated_at.isoformat()
        blueprint_id = blueprint.id
        trigger_webhook_block_id = trigger_webhook_block.id
        action_block_id, delivery_block_id = action_block.id, delivery_block.id
        new_trigger_block_id = new_trigger_block.id

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        step_ids, _instance_id = await _publish_and_enable(
            session_factory,
            client,
            blueprint_id,
            trigger_webhook_block_id,
            action_block_id,
            delivery_block_id,
            version=blueprint_updated_at,
        )

        get_resp = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        current = get_resp.json()

        # Replace the webhook trigger step with a NEW (scheduled) one —
        # i.e. genuinely REMOVE the webhook trigger step id from the
        # payload (a graph with zero trigger steps is itself invalid,
        # `no_trigger_step`, so a bare removal can't be tested in
        # isolation from *something* filling the trigger role).
        new_trigger_id = str(uuid.uuid4())
        body = _graph_save_body(
            current["updated_at"],
            steps=[
                {
                    "id": new_trigger_id,
                    "block_id": str(new_trigger_block_id),
                    "role": "trigger",
                    "position": 0,
                    "params": {"interval_seconds": 3600},
                },
                {
                    "id": step_ids["action_id"],
                    "block_id": str(action_block_id),
                    "role": "action",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["delivery_id"],
                    "block_id": str(delivery_block_id),
                    "role": "delivery",
                    "position": 1,
                    "params": {},
                },
            ],
        )
        body["edges"] = [
            {
                "from_step_id": new_trigger_id,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            },
            {
                "from_step_id": step_ids["action_id"],
                "to_step_id": step_ids["delivery_id"],
                "outcome_key": None,
            },
        ]

        refused_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        assert refused_resp.status_code == 409, refused_resp.text
        # the frontend keys on this
        # structured, stable marker — never on the human-readable prose.
        refused_detail = refused_resp.json()["detail"]
        assert refused_detail["code"] == "confirm_required"
        assert refused_detail["flag"] == "confirm_trigger_webhook_removal"
        assert refused_detail["affected_instances"] == 1
        assert "webhook" in refused_detail["message"].lower()

        # The blueprint must be UNCHANGED — the old webhook trigger step
        # still exists.
        still_there = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        assert any(st["id"] == step_ids["trigger_id"] for st in still_there.json()["steps"]), (
            "a refused save must not have removed the step"
        )

        # Confirmed removal succeeds and is audited.
        body["confirm_trigger_webhook_removal"] = True
        confirmed_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        await _drain_background_tasks()
    assert confirmed_resp.status_code == 200, confirmed_resp.text
    saved_ids = {s["id"] for s in confirmed_resp.json()["steps"]}
    assert step_ids["trigger_id"] not in saved_ids

    async with session_factory() as s:
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.BLUEPRINT_UPDATED.value,
            )
        )
        audited = [
            a
            for a in audit_result.scalars().all()
            if "trigger_webhook_steps_removed" in (a.confirmed_payload or {})
        ]
    assert len(audited) == 1
    assert audited[0].confirmed_payload["affected_instance_count"] == 1
    assert audited[0].confirmed_payload["trigger_webhook_steps_removed"] == [step_ids["trigger_id"]]


@pytest.mark.asyncio
async def test_save_graph_adding_trigger_webhook_step_with_instance_refused_without_confirm(
    session_factory,
):
    """The SYMMETRIC gap the instance-step reconciliation
    left open. That fix closed the ADD direction for a scheduled trigger and
    the REMOVE direction for a webhook trigger; this closes the ADD
    direction for a webhook trigger: swapping a published blueprint's
    SCHEDULED trigger for a WEBHOOK one, with a live enabler, must be
    refused (409) unless confirmed — and on confirm must mint that
    enabler their own credential, through the same path enable_blueprint
    uses. A LATER enabler (via the real employee-facing enable route)
    must still get their own credential too."""
    from backend.api.automations import router as automations_router
    from backend.auth.jwt import get_current_user
    from backend.main import create_app as _create_app

    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        blueprint.published = True
        scheduled_trigger_block, action_block, delivery_block = await _make_full_block_set(s)
        webhook_trigger_block = await _make_trigger_webhook_block(s)
        later_enabler = await _make_non_admin_user(s)
        await offer_blueprint(s, blueprint.id, later_enabler.id)
        await s.commit()
        await s.refresh(admin)
        await s.refresh(blueprint)
        await s.refresh(later_enabler)
        blueprint_updated_at = blueprint.updated_at.isoformat()
        blueprint_id = blueprint.id
        scheduled_trigger_block_id = scheduled_trigger_block.id
        webhook_trigger_block_id = webhook_trigger_block.id
        action_block_id, delivery_block_id = action_block.id, delivery_block.id

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        step_ids, instance_id = await _publish_and_enable(
            session_factory,
            client,
            blueprint_id,
            scheduled_trigger_block_id,
            action_block_id,
            delivery_block_id,
            version=blueprint_updated_at,
        )

        get_resp = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        current = get_resp.json()

        # Replace the SCHEDULED trigger step with a NEW WEBHOOK one — a
        # graph with zero trigger steps is itself invalid
        # (no_trigger_step), so a bare addition can't be tested in
        # isolation from removing the old one. The removed step is
        # trigger/scheduled, so the removal confirm gate
        # (confirm_trigger_webhook_removal) correctly does not fire here —
        # only the new confirm_trigger_webhook_addition should.
        new_webhook_trigger_id = str(uuid.uuid4())
        body = _graph_save_body(
            current["updated_at"],
            steps=[
                {
                    "id": new_webhook_trigger_id,
                    "block_id": str(webhook_trigger_block_id),
                    "role": "trigger",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["action_id"],
                    "block_id": str(action_block_id),
                    "role": "action",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["delivery_id"],
                    "block_id": str(delivery_block_id),
                    "role": "delivery",
                    "position": 1,
                    "params": {},
                },
            ],
        )
        body["edges"] = [
            {
                "from_step_id": new_webhook_trigger_id,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            },
            {
                "from_step_id": step_ids["action_id"],
                "to_step_id": step_ids["delivery_id"],
                "outcome_key": None,
            },
        ]

        refused_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        assert refused_resp.status_code == 409, refused_resp.text
        # the frontend keys on this
        # structured, stable marker — never on the human-readable prose.
        refused_detail = refused_resp.json()["detail"]
        assert refused_detail["code"] == "confirm_required"
        assert refused_detail["flag"] == "confirm_trigger_webhook_addition"
        assert refused_detail["affected_instances"] == 1
        assert "credential" in refused_detail["message"].lower()

        # The blueprint must be UNCHANGED — the old scheduled trigger step
        # still exists, and no credential was minted.
        still_there = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
        assert any(st["id"] == step_ids["trigger_id"] for st in still_there.json()["steps"]), (
            "a refused save must not have added the step"
        )
        async with session_factory() as s:
            rows = (
                (
                    await s.execute(
                        select(AutomationTriggerWebhook).where(
                            AutomationTriggerWebhook.step_id == uuid.UUID(new_webhook_trigger_id)
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert rows == [], "a refused save must not mint any credential"

        # Confirmed addition succeeds, is audited, and mints the
        # PRE-EXISTING enabler their own credential.
        body["confirm_trigger_webhook_addition"] = True
        confirmed_resp = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        await _drain_background_tasks()
    assert confirmed_resp.status_code == 200, confirmed_resp.text
    saved_ids = {s["id"] for s in confirmed_resp.json()["steps"]}
    assert step_ids["trigger_id"] not in saved_ids
    assert new_webhook_trigger_id in saved_ids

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
            "adding a webhook trigger step to a published blueprint with a live "
            "enabler must mint that enabler their own credential"
        )

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.BLUEPRINT_UPDATED.value,
            )
        )
        audited = [
            a
            for a in audit_result.scalars().all()
            if "trigger_webhook_steps_added" in (a.confirmed_payload or {})
        ]
    assert len(audited) == 1
    assert audited[0].confirmed_payload["new_webhook_credentials_minted"] == 1
    assert audited[0].confirmed_payload["trigger_webhook_steps_added"] == [new_webhook_trigger_id]

    # A LATER enabler, via the REAL employee-facing enable route, still
    # gets their own distinct credential — this fix must not somehow make
    # enable_blueprint's own minting redundant or double-mint.
    employee_app = _create_app()

    async def _override_user():
        return make_actor(later_enabler)

    employee_app.dependency_overrides[get_current_user] = _override_user
    assert automations_router  # imported only to document the route this proves
    async with AsyncClient(
        transport=ASGITransport(app=employee_app), base_url="http://test"
    ) as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint_id}/enable", json={}
        )
    assert enable_resp.status_code == 200, enable_resp.text
    later_webhook_url = enable_resp.json()["webhooks"][0]["url"]
    assert later_webhook_url

    async with session_factory() as s:
        all_rows = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.step_id == uuid.UUID(new_webhook_trigger_id)
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(all_rows) == 2, "the pre-existing enabler and the later enabler must each have one"
    assert len({r.instance_id for r in all_rows}) == 2
