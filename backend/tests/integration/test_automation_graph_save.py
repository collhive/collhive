"""Integration tests for PUT /api/automations/{id}/graph (the whole-graph save).

Covers:
  1. Ownership / 404.
  2. 409 on a stale `version`.
  3. 422s: one representative case per validator class (reachability,
     output_key, condition shape, for_each shape, reference validation)
     plus the two endpoint-only checks (block_id swap "identity abuse",
     2+ new webhook triggers in one save).
  4. A no-op save (identical payload) preserves ids/sidecars/cursors.
  5. An edit that doesn't touch the webhook trigger preserves its sidecar +
     secret hash.
  6. Add/remove steps, incl. a for_each with a body (unwrap via payload).
  7. Paths round-trip `when`/colors; absent colors auto-assigned.
  8. The inbound webhook mint returns a secret exactly once, step-keyed.
  9. Cursors recomputed from new schedule params post-save; cleared when
     the automation is not active.
  10. Concurrency: two saves, the second (stale) 409s.

Fixture/setup boilerplate is copied from ``test_automations_api.py`` (each
integration test file in this domain is self-contained — see that file's
own precedent, e.g. its ``seeded_tenant_config`` fixture comment).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.schemas.automations import AutomationGraphSave, GraphEdgeIn, GraphStepIn
from backend.services import automation_graph as graph_svc
from backend.services._automations_shared import compute_next_run_at
from backend.services.automations import get_automation
from backend.services.errors import ConflictError
from backend.tests.fixtures.persona_access import (
    connect,
    make_persona,
    offer_skill,
    own_automation_persona_id,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    import asyncio
    from unittest.mock import patch

    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(
        create_async_engine(ASYNC_URL),
        expire_on_commit=False,
    )

    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for webhook-url building (get_public_url
    raises RuntimeError otherwise) — mirrors test_automations_api.py."""
    import asyncio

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
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession) -> User:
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


def _make_app(user: User, db: AsyncSession):
    app = create_app()
    app.state.owner_id = user.id

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _get_seeded_block(db: AsyncSession, kind: str, subtype: str) -> AutomationBlock:
    """Fetch a seeded block from the (committed) DB via a fresh engine, so
    the seed's committed rows are visible from the per-test transaction."""
    fresh_engine = create_async_engine(ASYNC_URL)
    async with fresh_engine.connect() as conn:
        fresh_session = AsyncSession(bind=conn, expire_on_commit=False)
        result = await fresh_session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
        block = result.scalar_one()
        await fresh_session.close()
    await fresh_engine.dispose()
    return block


async def _get_ai_step_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.ACTION, "ai_step")


async def _get_trigger_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.TRIGGER, "scheduled")


async def _get_delivery_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.DELIVERY, "chat")


async def _get_condition_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.CONDITION, "expression")


async def _get_for_each_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.FOR_EACH, "for_each")


async def _make_webhook_trigger_block(db: AsyncSession) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Webhook",
        description="Fire via inbound HTTP call.",
        config={"auth_type": "token"},
        parameter_schema={},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


async def _make_user_with_role(db: AsyncSession) -> User:
    """Like ``_make_user`` (the name predates the removal of roles); callers add
    grants — copied from ``test_automations_api.py`` (each
    integration test file in this domain is self-contained, per this file's
    own module docstring)."""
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


async def _make_provider_model_group(db: AsyncSession) -> tuple[LlmProvider, LlmModel, Persona]:
    """Create the minimal LlmProvider + LlmModel + a shared persona on it
    (the persona stands in for the legacy skill group)."""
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

    persona = await make_persona(db, model_id=model.id)
    return provider, model, persona


# skill id -> the persona it is meant for (the legacy `skills.group_id`,
# kept test-side only).
_PERSONA_OF_SKILL: dict[uuid.UUID, uuid.UUID] = {}


async def _make_test_skill(db: AsyncSession, group: Persona) -> Skill:
    """Create a Skill (with a transient McpServer + its one declared tool)
    meant for *group* (a persona) but not yet offered by it."""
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
    _PERSONA_OF_SKILL[skill.id] = group.id
    return skill


async def _grant_skill(db: AsyncSession, user: User, skill: Skill) -> None:
    """Equivalent of the old direct skill GRANT:
    the skill's persona offers it. Reaches nobody without a connection
    (``_grant_group``)."""
    await offer_skill(db, _PERSONA_OF_SKILL[skill.id], skill.id)


async def _grant_group(db: AsyncSession, user: User, group: Persona) -> None:
    """Equivalent of the old group GRANT: the
    persona offers every skill made for it and *user* is connected to it."""
    for sid, pid in _PERSONA_OF_SKILL.items():
        if pid == group.id:
            await offer_skill(db, pid, sid)
    await connect(db, user.id, group.id)


async def _make_action_block_rbac(
    db: AsyncSession, *, display_name: str = "RBAC Action Block", required_skill_id: uuid.UUID
) -> AutomationBlock:
    """Create an enabled action block gated by ``required_skill_id`` —
     mirrors ``_make_action_block_rbac`` in ``test_automations_api.py``
    ."""
    block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name=display_name,
        config={"prompt_template": "Summarise {trigger.items}."},
        parameter_schema={},
        enabled=True,
        required_skill_id=required_skill_id,
    )
    db.add(block)
    await db.flush()
    return block


def _graph_payload_from_response(data: dict) -> dict:
    """Build a valid PUT body from a prior GET/POST/PUT response — the
    round-trip a real client performs (fetch, edit nothing or a little,
    save back)."""
    return {
        "steps": [
            {
                "id": s["id"],
                "block_id": s["block_id"],
                "role": s["role"],
                "position": s["position"],
                "params": s["params"],
                "output_key": s["output_key"],
                "container_step_id": s["container_step_id"],
            }
            for s in data["steps"]
        ],
        "edges": [
            {
                "from_step_id": e["from_step_id"],
                "to_step_id": e["to_step_id"],
                "outcome_key": e["outcome_key"],
            }
            for e in data["edges"]
        ],
        "paths": [
            {
                "id": p["id"],
                "condition_step_id": p["condition_step_id"],
                "outcome_key": p["outcome_key"],
                "name": p["name"],
                "color": p["color"],
                "when": p["when"],
            }
            for p in data["paths"]
        ],
        "version": data["updated_at"],
    }


async def _create_linear_automation(
    client: AsyncClient, db: AsyncSession, name: str = "Test automation"
) -> dict:
    """POST a simple trigger(scheduled) -> action -> delivery automation via
    the real create endpoint, return its response JSON (incl. graph)."""
    trigger_block = await _get_trigger_block(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)
    resp = await client.post(
        "/api/automations",
        json={
            "display_name": name,
            "persona_id": str(
                await own_automation_persona_id(db, client._transport.app.state.owner_id)
            ),
            "trigger_block_id": str(trigger_block.id),
            "action_block_id": str(ai_block.id),
            "action_params": {"focus": "Summarise."},
            "schedule": {"interval_seconds": 3600},
            "delivery_block_id": str(delivery_block.id),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _get(client: AsyncClient, automation_id: str) -> dict:
    resp = await client.get(f"/api/automations/{automation_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _make_committed_linear_automation() -> tuple[User, Automation, AutomationStep]:
    """Create a real, COMMITTED trigger(scheduled) -> action -> delivery
    automation on its OWN fresh engine/session -- NOT the
    per-test transactional `db` fixture, and NOT via the HTTP endpoint
    (which, run under the `db` fixture, would join that same rolled-back
    transaction). The genuine two-session concurrency test needs rows every
    independent session can see and lock, so this commits for real.

    Returns ``(user, automation, action_step)`` -- the action step is the
    one both concurrent saves in the concurrency test edit.
    """
    trigger_block = await _get_trigger_block(None)
    ai_block = await _get_ai_step_block(None)
    delivery_block = await _get_delivery_block(None)

    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn, expire_on_commit=False)
        uid = uuid.uuid4()
        await session.flush()
        user = User(
            email=f"user-{uid}@test.local",
            display_name="Test User",
            sso_subject=f"sub-{uid}",
            role="user",
        )
        session.add(user)
        await session.flush()

        automation = Automation(
            user_id=user.id,
            display_name="Concurrency test automation",
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={"focus": "Summarise."},
        )
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add_all([trigger_step, action_step, delivery_step])
        await session.flush()
        session.add_all(
            [
                AutomationEdge(
                    automation_id=automation.id,
                    from_step_id=trigger_step.id,
                    to_step_id=action_step.id,
                ),
                AutomationEdge(
                    automation_id=automation.id,
                    from_step_id=action_step.id,
                    to_step_id=delivery_step.id,
                ),
            ]
        )
        # save_automation_graph now requires the
        # caller's own instance to exist (load_own_instance) — mirror
        # create_automation's own instance + instance-steps creation, since
        # this helper builds the automation directly rather than through the
        # real service.
        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user.id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
        )
        session.add(instance)
        await session.flush()
        session.add_all(
            [
                AutomationInstanceStep(
                    instance_id=instance.id, step_id=trigger_step.id, params=trigger_step.params
                ),
                AutomationInstanceStep(
                    instance_id=instance.id, step_id=action_step.id, params=action_step.params
                ),
                AutomationInstanceStep(
                    instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
                ),
            ]
        )
        await session.commit()
        await session.refresh(user)
        await session.refresh(automation)
        await session.refresh(action_step)
        await session.close()
    await engine.dispose()
    return user, automation, action_step


async def _delete_committed_linear_automation(user: User, automation: Automation) -> None:
    """Undo ``_make_committed_linear_automation``'s commit
    -- the genuine-concurrency test deliberately commits real
    rows (two independent sessions must be able to see and lock them, so a
    rolled-back transactional fixture would defeat the whole point), which
    otherwise permanently leaves a role/user/automation/steps/edges behind
    in the test database. Most integration test files drop+recreate the
    schema per run, so the leak is normally invisible, but it is an
    ordering-dependent landmine for any file that does not -- clean up
    explicitly instead.

    Children first, respecting FKs: deleting the ``User`` row cascades the
    ``Automation`` (``ON DELETE CASCADE user_id``), which in turn cascades
    its steps and edges (``ON DELETE CASCADE automation_id``) -- so one
    delete removes automation+steps+edges.
    """
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn, expire_on_commit=False)
        db_user = await session.get(User, user.id)
        if db_user is not None:
            await session.delete(db_user)
            await session.flush()
        await session.commit()
        await session.close()
    await engine.dispose()


def _condition_step(step_id: str, block_id: str, position: int = 1) -> dict:
    """A minimal well-formed condition step (params pass invalid_condition_*
    checks unrelated to what a given test is exercising)."""
    return {
        "id": step_id,
        "block_id": block_id,
        "role": "condition",
        "position": position,
        "params": {"left_ref": "{trigger.count}", "operator": "gt", "right": "0"},
        "output_key": None,
        "container_step_id": None,
    }


def _yes_path(path_id: str | None, condition_id: str) -> dict:
    """A minimal well-formed when='true' outcome path for a condition step."""
    return {
        "id": path_id,
        "condition_step_id": condition_id,
        "outcome_key": "yes",
        "name": "Yes",
        "color": None,
        "when": "true",
    }


# ---------------------------------------------------------------------------
# 1. Ownership / 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ownership_enforced_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    app = _make_app(owner, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)

    other_app = _make_app(other, db)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_payload_from_response(detail),
        )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 2. 409 on a stale version
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_version_409_and_nothing_written(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        payload["version"] = "2020-01-01T00:00:00+00:00"
        # Also change something, to prove a 409 never applies the edit.
        payload["steps"][0]["params"] = {"interval_seconds": 999}

        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 409

        after = await _get(client, detail["id"])
    trigger = next(s for s in after["steps"] if s["role"] == StepRole.TRIGGER)
    # `automation_out` now renders a TRIGGER step's params
    # through `effective_trigger_params`, not the bare merge — any
    # single schedule key's mere presence now reads as "the instance
    # owns the whole schedule," explicitly nulling the sibling key
    # (the computed `next_run_at` is unaffected; only this displayed
    # shape changed).
    assert trigger["params"] == {
        "interval_seconds": 3600,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    assert after["updated_at"] == detail["updated_at"]


# ---------------------------------------------------------------------------
# 3. 422s — one per validator class + the two endpoint-only checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_reachability(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    ai_block = await _get_ai_step_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        # Add an orphan action step with no edges at all.
        payload["steps"].append(
            {
                "id": str(uuid.uuid4()),
                "block_id": str(ai_block.id),
                "role": "action",
                "position": 1,
                "params": {},
                "output_key": None,
                "container_step_id": None,
            }
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "step_not_reachable" in codes


@pytest.mark.asyncio
async def test_422_output_key_duplicate(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        for s in payload["steps"]:
            if s["role"] in (StepRole.TRIGGER, StepRole.ACTION):
                s["output_key"] = "dup"
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "duplicate_output_key" in codes


@pytest.mark.asyncio
async def test_422_condition_shape(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        condition_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": condition_id,
                "block_id": str(condition_block.id),
                "role": "condition",
                "position": 1,
                # missing operator/left_ref -> malformed
                "params": {},
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "missing_condition_left_ref" in codes
    assert "missing_true_path" in codes


@pytest.mark.asyncio
async def test_422_for_each_shape(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    for_each_block = await _get_for_each_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        loop_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": loop_id,
                "block_id": str(for_each_block.id),
                "role": "for_each",
                "position": 1,
                "params": {},  # missing list_ref
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": trigger_id, "to_step_id": loop_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "missing_for_each_list_ref" in codes


@pytest.mark.asyncio
async def test_422_reference_validation(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        action_step["params"] = {"focus": "{does_not_exist.value}"}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "unknown_reference" in codes


@pytest.mark.asyncio
async def test_422_block_id_swap_on_existing_step(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    delivery_block = await _get_delivery_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        # Swap the action step's block_id in place — identity abuse.
        action_step["block_id"] = str(delivery_block.id)
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "block_id_changed" in codes


@pytest.mark.asyncio
async def test_two_new_webhook_triggers_in_one_save_both_mint_200(db):
    """The maintainer's decision retired the
    former ``too_many_new_webhook_triggers`` cap — this test used to assert
    the OLD 422 for exactly this payload shape (two brand-new
    ``trigger/webhook`` steps added in one save); it now asserts the NEW
    behaviour: BOTH mint their own credential, in the same save, and both
    appear in the response's ``AutomationOut.webhooks`` list. Each new
    trigger sets its own ``output_key`` — and so does the PRE-EXISTING
    scheduled trigger — unrelated to feeding the SAME downstream
    action step from three sources (the pre-existing scheduled trigger
    plus these two new webhook ones) is a structural 3-source fan-in, and
    the shared validator has always required an ``output_key`` on EVERY
    fan-in source, not just the new ones; see
    ``missing_output_key_fan_in_source``)."""
    user = await _make_user(db)
    app = _make_app(user, db)
    webhook_block = await _make_webhook_trigger_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        existing_trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        existing_trigger_step["output_key"] = "existing_scheduled_trigger"
        new_trigger_ids = []
        for i in range(2):
            new_id = str(uuid.uuid4())
            new_trigger_ids.append(new_id)
            payload["steps"].append(
                {
                    "id": new_id,
                    "block_id": str(webhook_block.id),
                    "role": "trigger",
                    "position": 1,
                    "params": {},
                    "output_key": f"new_webhook_trigger_{i}",
                    "container_step_id": None,
                }
            )
            payload["edges"].append(
                {
                    "from_step_id": new_id,
                    "to_step_id": action_step["id"],
                    "outcome_key": None,
                }
            )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    webhooks = body["webhooks"]
    assert len(webhooks) == 2, f"both new webhook-trigger steps must mint, got {webhooks}"
    assert {w["step_id"] for w in webhooks} == set(new_trigger_ids)
    assert all(w["secret"] for w in webhooks)
    assert len({w["secret"] for w in webhooks}) == 2, "each credential must have its own secret"


# ---------------------------------------------------------------------------
# 4. No-op save preserves ids/sidecars/cursors byte-for-byte
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_op_save_preserves_everything(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)

        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        after = resp.json()

    def _by_role(data):
        return {s["role"]: s for s in data["steps"]}

    before_by_role = _by_role(detail)
    after_by_role = _by_role(after)
    for role in ("trigger", "action", "delivery"):
        assert before_by_role[role]["id"] == after_by_role[role]["id"]
        assert before_by_role[role]["params"] == after_by_role[role]["params"]
    # `next_run_at` is deliberately NOT asserted equal here — the endpoint
    # recomputes it unconditionally from wall-clock "now" + interval on
    # every save while the automation is active (same as PATCH-enable), so
    # even a no-op save legitimately advances the cursor. What matters is
    # that it stays populated (still scheduled, not silently cleared).
    trigger_after = after_by_role["trigger"]
    assert trigger_after["next_run_at"] is not None

    before_edges = {(e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in detail["edges"]}
    after_edges = {(e["from_step_id"], e["to_step_id"], e["outcome_key"]) for e in after["edges"]}
    assert before_edges == after_edges


# ---------------------------------------------------------------------------
# 5. An edit that doesn't touch the webhook trigger preserves its sidecar
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edit_preserves_webhook_sidecar_and_secret_hash(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    webhook_block = await _make_webhook_trigger_block(db)
    ai_block = await _get_ai_step_block(db)
    delivery_block = await _get_delivery_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation",
                "persona_id": str(
                    await own_automation_persona_id(db, client._transport.app.state.owner_id)
                ),
                "trigger_block_id": str(webhook_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"focus": "Handle the payload."},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert resp.status_code == 201, resp.text
        detail = resp.json()
        original_secret = detail["webhooks"][0]["secret"]
        assert original_secret

        row_before = (
            await db.execute(
                select(AutomationTriggerWebhook).where(
                    AutomationTriggerWebhook.automation_id == uuid.UUID(detail["id"])
                )
            )
        ).scalar_one()
        secret_hash_before = row_before.secret_hash
        step_id_before = row_before.step_id

        # Edit something unrelated (the action step's params) and save.
        payload = _graph_payload_from_response(detail)
        action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        action_step["params"] = {"focus": "Handle the payload, updated."}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        after = resp.json()

    # The save did not mint a new webhook (no NEW webhook-trigger step) — no
    # entry (and so no secret) is echoed on this response.
    assert after["webhooks"] == []

    row_after = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one()
    assert row_after.id == row_before.id
    assert row_after.secret_hash == secret_hash_before
    assert row_after.step_id == step_id_before


# ---------------------------------------------------------------------------
# 6. Add/remove steps, incl. a for_each with a body (unwrap via payload)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_for_each_with_body_then_unwrap(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    for_each_block = await _get_for_each_block(db)
    ai_block = await _get_ai_step_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery = next(s for s in detail["steps"] if s["role"] == StepRole.DELIVERY)

        # --- add a for_each wrapping a NEW body step, wired trigger -> loop -> delivery
        payload = _graph_payload_from_response(detail)
        loop_id = str(uuid.uuid4())
        body_id = str(uuid.uuid4())
        payload["steps"] = [
            s for s in payload["steps"] if s["id"] not in (action["id"],)
        ]  # drop the old direct action step
        payload["steps"].append(
            {
                "id": loop_id,
                "block_id": str(for_each_block.id),
                "role": "for_each",
                "position": 1,
                "params": {"list_ref": "{trigger.items}"},
                "output_key": "loop",
                "container_step_id": None,
            }
        )
        payload["steps"].append(
            {
                "id": body_id,
                "block_id": str(ai_block.id),
                "role": "action",
                "position": 0,
                "params": {},
                "output_key": None,
                "container_step_id": loop_id,
            }
        )
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": loop_id, "outcome_key": None},
            {"from_step_id": loop_id, "to_step_id": delivery["id"], "outcome_key": None},
        ]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        with_loop = resp.json()
        body_after = next(s for s in with_loop["steps"] if s["id"] == body_id)
        assert body_after["container_step_id"] == loop_id

        # --- unwrap: body step sent top-level, loop step absent -----------
        payload2 = _graph_payload_from_response(with_loop)
        payload2["steps"] = [s for s in payload2["steps"] if s["id"] != loop_id]
        for s in payload2["steps"]:
            if s["id"] == body_id:
                s["container_step_id"] = None
        payload2["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": body_id, "outcome_key": None},
            {"from_step_id": body_id, "to_step_id": delivery["id"], "outcome_key": None},
        ]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload2)
        assert resp.status_code == 200, resp.text
        unwrapped = resp.json()

    unwrapped_body = next(s for s in unwrapped["steps"] if s["id"] == body_id)
    assert unwrapped_body["container_step_id"] is None
    assert not any(s["id"] == loop_id for s in unwrapped["steps"])
    assert not any(s["role"] == StepRole.FOR_EACH for s in unwrapped["steps"])


# ---------------------------------------------------------------------------
# 7. Paths round-trip when/colors; absent colors auto-assigned
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paths_round_trip_when_and_auto_assign_missing_color(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        delivery_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.DELIVERY)
        condition_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": condition_id,
                "block_id": str(condition_block.id),
                "role": "condition",
                "position": 1,
                "params": {"left_ref": "{trigger.count}", "operator": "gt", "right": "0"},
                "output_key": None,
                "container_step_id": None,
            }
        )
        # Rewire trigger -> condition -> (yes) action -> delivery, drop the
        # old direct trigger -> action edge (action -> delivery is kept).
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
            {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
            {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
        ]
        payload["paths"] = [
            {
                "id": None,
                "condition_step_id": condition_id,
                "outcome_key": "yes",
                "name": "Overdue",
                "color": "#123456",  # explicit
                "when": "true",
            },
            {
                "id": None,
                "condition_step_id": condition_id,
                "outcome_key": "no",
                "name": "All clear",
                "color": None,  # absent -> auto-assign
                "when": "false",
            },
        ]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text
    data = resp.json()
    by_outcome = {p["outcome_key"]: p for p in data["paths"]}
    assert by_outcome["yes"]["color"] == "#123456"
    assert by_outcome["yes"]["when"] == "true"
    assert by_outcome["no"]["when"] == "false"
    # Auto-assigned from the palette — the second entry (index 1) in
    # authoring order within this condition.
    assert by_outcome["no"]["color"] == "#5f8fa8"
    assert by_outcome["no"]["color"] != by_outcome["yes"]["color"]


# ---------------------------------------------------------------------------
# 8. The inbound webhook mint returns a secret once and the row is step-keyed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_webhook_trigger_mint_is_one_time_and_step_keyed(db):
    user = await _make_user(db)
    app = _make_app(user, db)
    webhook_block = await _make_webhook_trigger_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        original_trigger = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        # Fan-in: `action` now has two live inputs (the original scheduled
        # trigger + the new webhook trigger) — both sources need output_key.
        original_trigger["output_key"] = "scheduled"
        new_trigger_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_trigger_id,
                "block_id": str(webhook_block.id),
                "role": "trigger",
                "position": 1,
                "params": {},
                "output_key": "webhook",
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": new_trigger_id, "to_step_id": action["id"], "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data["webhooks"]) == 1
        assert data["webhooks"][0]["secret"]
        assert data["webhooks"][0]["url"]

        # A subsequent GET never re-reveals the secret.
        again = await _get(client, detail["id"])
        assert len(again["webhooks"]) == 1
        assert again["webhooks"][0]["secret"] is None
        assert again["webhooks"][0]["url"] == data["webhooks"][0]["url"]

    row = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one()
    assert str(row.step_id) == new_trigger_id


@pytest.mark.asyncio
async def test_new_trigger_step_gets_instance_step_cursor(db):
    """Step 10's cursor recompute reads
    ``instance_steps`` (a dict keyed by step id) — a NEW trigger step's own
    ``AutomationInstanceStep`` row is created in step 5, but is only
    findable there because of ``instance_steps[step_id] = new_instance_step``
    at the end of that same step. Without it, a brand-new SCHEDULED trigger
    step added by a graph save would never get a ``next_run_at`` at all —
    there is no blueprint-step fallback column left to compute it from
    (migration 0094) — even though it's a real, due-able
    scheduled trigger with real ``interval_seconds``.

    Mutation-proven: removing that one line from ``save_automation_graph``
    (``backend/services/automation_graph.py``) turns this test red (the new
    trigger step's ``next_run_at`` stays ``None``)."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        original_trigger = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        # Fan-in: `action` now has two live inputs — both sources need
        # output_key.
        original_trigger["output_key"] = "scheduled_a"
        new_trigger_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_trigger_id,
                "block_id": original_trigger["block_id"],
                "role": "trigger",
                "position": 1,
                "params": {"interval_seconds": 300},
                "output_key": "scheduled_b",
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": new_trigger_id, "to_step_id": action["id"], "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()

    new_trigger = next(s for s in data["steps"] if s["id"] == new_trigger_id)
    assert new_trigger["params"] == {
        "interval_seconds": 300,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    assert new_trigger["next_run_at"] is not None, (
        "a brand-new scheduled trigger step must get a scheduler cursor on the same save"
    )


# ---------------------------------------------------------------------------
# 9. Cursors recomputed from new schedule params post-save; cleared when
#    not active
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cursor_recomputed_from_new_schedule_params(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        old_next_run_at = next(
            s["next_run_at"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER
        )
        payload = _graph_payload_from_response(detail)
        trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        trigger_step["params"] = {"interval_seconds": 120}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()

    new_trigger = next(s for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    assert new_trigger["params"] == {
        "interval_seconds": 120,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    assert new_trigger["next_run_at"] is not None
    assert new_trigger["next_run_at"] != old_next_run_at


@pytest.mark.asyncio
async def test_cursor_recompute_heals_legacy_single_key_schedule_overlay(db):
    """The graph-save cursor
    recompute (step 10 of ``save_automation_graph``) must go through the
    HEALING ``effective_trigger_params``, not the bare ``effective_step_
    params``. Genuinely unreachable end-to-end: this module's own
    reconciliation (step 4, ``sync_instance_step_params``) keeps the
    blueprint step's and the matching instance-step's params IDENTICAL on
    every save, for every step the payload touches — so there is no way,
    even by writing directly to the DB beforehand, for step 10 to ever
    observe a genuine divergence through a real save call. To exercise
    the recompute in isolation anyway, step 4's own sync call is
    monkeypatched to a no-op for this one save (leaving the instance's
    directly-injected legacy row untouched) while every other line of
    ``save_automation_graph`` runs for real, against the real endpoint.

    Mutation-proven: reverting the recompute's ``effective_trigger_params``
    to the bare ``effective_step_params`` turns this red — the blueprint's
    own ``interval_seconds: 3600`` (freshly re-synced by step 4, since only
    the INSTANCE side is patched out) leaks through the bare merge and the
    recompute lands on an hourly cursor instead of the daily one the
    diverged instance row actually asks for."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_step_id = uuid.UUID(
            next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        )

        # Diverge the INSTANCE step only, directly via the ORM — a shape no
        # write site in this module can produce through its own reconciliation.
        instance = (
            await db.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == uuid.UUID(detail["id"])
                )
            )
        ).scalar_one()
        inst_step = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance.id,
                    AutomationInstanceStep.step_id == trigger_step_id,
                )
            )
        ).scalar_one()
        inst_step.params = {"cron": "0 8 * * *"}
        await db.commit()

        # Leave the payload's own trigger params UNCHANGED (a no-op edit,
        # same round-trip shape `_graph_payload_from_response`'s own
        # docstring describes) — step 4 re-syncs the BLUEPRINT step to
        # this same value regardless; only the instance side is patched
        # out below, to preserve the divergence just injected above.
        with patch("backend.services.automation_graph.sync_instance_step_params"):
            before = datetime.now(UTC)
            resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
            after = datetime.now(UTC)
        assert resp.status_code == 200, resp.text
        data = resp.json()

    new_trigger = next(s for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    next_run_at_str = new_trigger["next_run_at"]
    assert next_run_at_str is not None
    next_run_at = datetime.fromisoformat(next_run_at_str)

    expected_before = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=before)
    expected_after = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=after)
    assert expected_before == expected_after, (
        "the request straddled the daily 08:00 boundary itself — rerun; this is not the "
        "condition under test"
    )
    assert next_run_at == expected_before, (
        "a graph save's cursor recompute over a legacy single-key ({'daily_at': ...}) "
        "instance row must land on the DAILY cursor, not silently fall back to the "
        "blueprint's own interval_seconds"
    )


@pytest.mark.asyncio
async def test_cursor_cleared_when_automation_not_active(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        disable_resp = await client.patch(
            f"/api/automations/{detail['id']}", json={"enabled": False}
        )
        assert disable_resp.status_code == 200, disable_resp.text
        disabled = disable_resp.json()
        assert (
            next(s["next_run_at"] for s in disabled["steps"] if s["role"] == StepRole.TRIGGER)
            is None
        )

        payload = _graph_payload_from_response(disabled)
        trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        trigger_step["params"] = {"interval_seconds": 120}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()

    new_trigger = next(s for s in data["steps"] if s["role"] == StepRole.TRIGGER)
    assert new_trigger["params"] == {
        "interval_seconds": 120,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    assert new_trigger["next_run_at"] is None


# ---------------------------------------------------------------------------
# 10. Concurrency: two saves, second (stale) 409s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrency_second_save_409s(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload_a = _graph_payload_from_response(detail)
        payload_a["steps"][0]["params"] = {"interval_seconds": 100}
        payload_b = _graph_payload_from_response(detail)
        payload_b["steps"][0]["params"] = {"interval_seconds": 200}

        resp_a = await client.put(f"/api/automations/{detail['id']}/graph", json=payload_a)
        assert resp_a.status_code == 200, resp_a.text

        # payload_b still carries the ORIGINAL (now stale) version.
        resp_b = await client.put(f"/api/automations/{detail['id']}/graph", json=payload_b)
        assert resp_b.status_code == 409, resp_b.text

        final = await _get(client, detail["id"])
    trigger = next(s for s in final["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger["params"] == {
        "interval_seconds": 100,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }


# ---------------------------------------------------------------------------
# Full-suite sanity: automation row itself survives a graph save intact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_automation_row_status_unaffected_by_graph_save(db):
    """Migration 0094: ``status`` lives on the caller's own
    instance now — the blueprint's own now-superseded column no longer
    exists; ``display_name`` stays on the blueprint itself."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text

    automation = await db.get(Automation, uuid.UUID(detail["id"]))
    assert automation.display_name == detail["display_name"]
    instance_result = await db.execute(
        select(AutomationInstance).where(
            AutomationInstance.blueprint_id == automation.id,
            AutomationInstance.user_id == user.id,
        )
    )
    instance = instance_result.scalar_one()
    assert instance.status == AutomationStatus.ACTIVE


# ---------------------------------------------------------------------------
# The version check is atomic (SELECT ... FOR UPDATE)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_saves_disjoint_edits_second_409s_never_500(db):
    """Two saves that both loaded the SAME (currently
    valid) version, with DISJOINT edits (the exact repro shape --
    each touches a DIFFERENT step, so a lost update would otherwise be
    completely silent, no 500 to notice). The second save must be rejected
    with 409 -- never a silent 200 (lost update) and never a raw
    IntegrityError 500.

    This is a SEQUENTIAL simulation (save 1 commits, then save 2 replays
    with the now-stale version), run over the ordinary transactional `db`
    fixture (see `backend/tests/integration/conftest.py`'s
    `patch_app_db_session` + `_current_test_session`), which routes every
    app-side `get_db()` call in a test through one shared AsyncSession --
    fine for a sequential replay, but it cannot open two genuinely
    concurrent transactions on the same row (SQLAlchemy rejects concurrent
    use of one AsyncSession). It is a useful HTTP-contract check (409, not
    500, on a plain stale-version resave) but on its own does NOT exercise
    the actual race the lock closes: the naive `!=` compare ALONE (pre-fix, no row
    lock) already 409s a sequential replay like this one, because save 1 has
    already committed and bumped `updated_at` by the time save 2 is sent.

    The genuine concurrency guarantee -- two overlapping transactions
    racing on the SAME row, real `SELECT ... FOR UPDATE` blocking a second
    reader at the Postgres level -- is exercised by
    `test_genuinely_concurrent_saves_same_step_one_wins_one_409s` below,
    which opens two independent sessions/connections and is what caught the
    identity-map staleness bug that code inspection alone did not catch.
    Do not rely on this test, or a docstring, as a
    substitute for a real concurrent-session test again.
    """
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)

        payload_a = _graph_payload_from_response(detail)
        payload_a["steps"][0]["params"] = {"interval_seconds": 555}  # touches the trigger step

        payload_b = _graph_payload_from_response(detail)
        for s in payload_b["steps"]:
            if s["id"] == action["id"]:
                s["params"] = {"focus": "A disjoint, would-be-concurrent edit."}

        resp_a = await client.put(f"/api/automations/{detail['id']}/graph", json=payload_a)
        assert resp_a.status_code == 200, resp_a.text

        # payload_b still carries the version from BEFORE payload_a saved.
        resp_b = await client.put(f"/api/automations/{detail['id']}/graph", json=payload_b)
        assert resp_b.status_code == 409, resp_b.text

        final = await _get(client, detail["id"])

    final_trigger = next(s for s in final["steps"] if s["role"] == StepRole.TRIGGER)
    final_action = next(s for s in final["steps"] if s["role"] == StepRole.ACTION)
    assert final_trigger["params"] == {
        "interval_seconds": 555,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    # payload_b's edit must NOT have been silently applied (lost update).
    assert final_action["params"] != {"focus": "A disjoint, would-be-concurrent edit."}


@pytest.mark.asyncio
async def test_genuinely_concurrent_saves_same_step_one_wins_one_409s():
    """A REAL two-session concurrency test -- not a sequential
    stand-in. Two overlapping ``save_automation_graph`` calls, on two
    independent sessions/connections, both carrying the SAME (currently
    valid) ``version`` and editing the SAME step. Exactly one must succeed;
    the other must raise ``ConflictError``; the surviving stored state must
    be the WINNER's edit -- never a silent merge and never the loser's edit
    clobbering the winner's (the lost-update shape).

    Deliberately does NOT request the `db` fixture: `conftest.py`'s
    `patch_app_db_session` routes every app-side session through the SAME
    shared AsyncSession only when a test's `db` fixture has published one
    via `_current_test_session`. A test that never touches `db` falls back
    (per `_AppSessionFactory`) to a genuinely fresh engine+session PER CALL
    to `session()`/`get_db()` -- so each of the two concurrent
    ``save_automation_graph`` calls below opens its OWN real connection and
    transaction, and the row lock they race on is a REAL Postgres
    ``SELECT ... FOR UPDATE``, not a shared in-process object.

    Ordering is made deterministic (so this test is not flaky) by gating on
    ``_compute_full_graph_issues`` -- the function ``save_automation_graph``
    calls immediately after acquiring the row lock and passing its version
    check (see that function's docstring). The FIRST call to reach it (== the
    save that won the lock) is held there with ``asyncio.sleep`` before the
    second save is even started, guaranteeing the second save's own
    ``FOR UPDATE`` genuinely blocks at the Postgres level on the first
    save's still-open, uncommitted transaction -- the exact shape of the
    production race, not an approximation of it.
    """
    user, automation, action_step = await _make_committed_linear_automation()
    try:

        async def _build_payload(*, focus: str) -> AutomationGraphSave:
            # Re-read fresh (own session) so both payloads start from the SAME
            # currently-valid stored graph/version, mirroring two browser tabs
            # that both loaded the page before either saved.
            current = await get_automation(user.id, automation.id)
            steps = [
                GraphStepIn(
                    id=s.id,
                    block_id=s.block_id,
                    role=s.role,
                    position=s.position,
                    params={"focus": focus} if s.id == action_step.id else s.params,
                    output_key=s.output_key,
                    container_step_id=s.container_step_id,
                )
                for s in current.steps
            ]
            trigger = next(s for s in current.steps if s.role == StepRole.TRIGGER)
            action = next(s for s in current.steps if s.role == StepRole.ACTION)
            delivery = next(s for s in current.steps if s.role == StepRole.DELIVERY)
            edges = [
                GraphEdgeIn(from_step_id=trigger.id, to_step_id=action.id),
                GraphEdgeIn(from_step_id=action.id, to_step_id=delivery.id),
            ]
            return AutomationGraphSave(
                steps=steps, edges=edges, paths=[], version=current.updated_at
            )

        payload_a = await _build_payload(focus="Tab A's edit.")
        payload_b = await _build_payload(focus="Tab B's edit.")
        assert payload_a.version == payload_b.version, (
            "both payloads must carry the SAME version — that's the race being tested"
        )

        lock_held = asyncio.Event()
        original_compute = graph_svc._compute_full_graph_issues

        async def _gate(*args, **kwargs):
            # Fires once, for whichever save reaches the lock FIRST — holds that
            # save's transaction (and its row lock) open long enough for the
            # other save's own FOR UPDATE to genuinely reach Postgres and block.
            if not lock_held.is_set():
                lock_held.set()
                await asyncio.sleep(0.5)
            return await original_compute(*args, **kwargs)

        async def _run_a():
            return await graph_svc.save_automation_graph(user.id, automation.id, payload_a)

        async def _run_b():
            # Bounded wait: if save A ever raises BEFORE
            # reaching the gate (e.g. a future regression moves the version
            # check earlier), `lock_held` never gets set and an unbounded
            # `await lock_held.wait()` here would hang this test — and the
            # pre-commit hook — forever, since no pytest-timeout is configured
            # anywhere in this repo. Fail cleanly with a TimeoutError instead.
            await asyncio.wait_for(lock_held.wait(), timeout=10)
            return await graph_svc.save_automation_graph(user.id, automation.id, payload_b)

        with patch.object(graph_svc, "_compute_full_graph_issues", side_effect=_gate):
            task_a = asyncio.create_task(_run_a())
            task_b = asyncio.create_task(_run_b())
            result_a, result_b = await asyncio.gather(task_a, task_b, return_exceptions=True)

        outcomes = [result_a, result_b]
        successes = [r for r in outcomes if not isinstance(r, Exception)]
        conflicts = [r for r in outcomes if isinstance(r, ConflictError)]
        others = [
            r for r in outcomes if isinstance(r, Exception) and not isinstance(r, ConflictError)
        ]

        assert not others, f"unexpected exception(s): {others!r}"
        assert len(successes) == 1, (
            f"expected exactly 1 success, got {len(successes)}: {outcomes!r}"
        )
        assert len(conflicts) == 1, (
            f"expected exactly 1 ConflictError, got {len(conflicts)}: {outcomes!r}"
        )

        winner = successes[0]
        winner_focus = "Tab A's edit." if winner is not result_b else "Tab B's edit."
        winner_action = next(s for s in winner.steps if s.id == action_step.id)
        assert winner_action.params == {"focus": winner_focus}, (
            "the winner's own response must reflect its own edit"
        )

        # The stored state, re-read on a THIRD fresh session, must be exactly
        # the winner's edit — not a merge, and not the loser's edit silently
        # clobbering it (the lost-update shape).
        stored = await get_automation(user.id, automation.id)
        stored_action = next(s for s in stored.steps if s.id == action_step.id)
        assert stored_action.params == {"focus": winner_focus}, (
            f"lost update: stored state is {stored_action.params!r}, expected the "
            f"winner's {{'focus': {winner_focus!r}}}"
        )
    finally:
        await _delete_committed_linear_automation(user, automation)


# ---------------------------------------------------------------------------
# Body -> loop edges are now rejected too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_body_to_loop_edge_now_rejected(db):
    """Only loop -> body is a valid loop-boundary edge.
    body -> loop (an edge from a step INSIDE a for_each's body back to the
    loop step itself) must now also be rejected -- graph_runner treats it
    as a nested loop and raises at runtime (see the comment at the
    edge_crosses_loop_boundary check site in graph_validation.py)."""
    user = await _make_user(db)
    app = _make_app(user, db)
    for_each_block = await _get_for_each_block(db)
    ai_block = await _get_ai_step_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery = next(s for s in detail["steps"] if s["role"] == StepRole.DELIVERY)

        payload = _graph_payload_from_response(detail)
        loop_id = str(uuid.uuid4())
        body_id = str(uuid.uuid4())
        payload["steps"] = [s for s in payload["steps"] if s["id"] != action["id"]]
        payload["steps"].append(
            {
                "id": loop_id,
                "block_id": str(for_each_block.id),
                "role": "for_each",
                "position": 1,
                "params": {"list_ref": "{trigger.items}"},
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["steps"].append(
            {
                "id": body_id,
                "block_id": str(ai_block.id),
                "role": "action",
                "position": 0,
                "params": {},
                "output_key": None,
                "container_step_id": loop_id,
            }
        )
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": loop_id, "outcome_key": None},
            # body -> loop: an edge from the body step back to the loop node
            # itself -- this is the shape that must 422.
            {"from_step_id": body_id, "to_step_id": loop_id, "outcome_key": None},
            {"from_step_id": loop_id, "to_step_id": delivery["id"], "outcome_key": None},
        ]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "edge_crosses_loop_boundary" in codes


# ---------------------------------------------------------------------------
# Trigger-only / no-trigger graphs are rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_no_trigger_step(db):
    """A payload with zero trigger-role steps must 422
    -- nothing would ever run it, instead of a 200 that saves a dead graph."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        payload["steps"] = [s for s in payload["steps"] if s["role"] != StepRole.TRIGGER]
        payload["edges"] = [e for e in payload["edges"] if e["from_step_id"] != trigger_id]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "no_trigger_step" in codes


@pytest.mark.asyncio
async def test_422_no_runnable_steps(db):
    """A trigger with nothing after it must 422 --
    saving would wipe the graph down to a trigger that runs nothing, and
    the runner bricks the automation at its next tick."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_step = next(s for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        payload = {
            "steps": [
                {
                    "id": trigger_step["id"],
                    "block_id": trigger_step["block_id"],
                    "role": trigger_step["role"],
                    "position": trigger_step["position"],
                    "params": trigger_step["params"],
                    "output_key": trigger_step["output_key"],
                    "container_step_id": trigger_step["container_step_id"],
                }
            ],
            "edges": [],
            "paths": [],
            "version": detail["updated_at"],
        }
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "no_runnable_steps" in codes


@pytest.mark.asyncio
async def test_minimal_trigger_and_action_chain_still_saves(db):
    """Control case: a legitimate minimal chain (a trigger with at
    least one runnable step after it) must NOT be caught by the new
    no_trigger_step/no_runnable_steps rules."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        delivery = next(s for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        # trigger -> action only is already a legitimate minimal chain.
        payload["steps"] = [s for s in payload["steps"] if s["id"] != delivery["id"]]
        payload["edges"] = [e for e in payload["edges"] if e["to_step_id"] != delivery["id"]]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# A graph save refuses a DISABLED block for NEW steps
# only -- a survivor step whose block was disabled later stays re-saveable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_new_step_on_disabled_block(db):
    """A NEW step referencing a disabled admin block
    must 422 -- `create_automation`'s `_get_action_block` already refuses a
    disabled block for a brand new automation (compose refuses it); a graph
    save must refuse it too for a brand new STEP."""
    user = await _make_user(db)
    app = _make_app(user, db)

    disabled_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Disabled action",
        description="Disabled for this test.",
        config={"prompt_template": "Summarise {trigger.items}."},
        parameter_schema={},
        enabled=False,
    )
    db.add(disabled_block)
    await db.flush()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        new_step_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_step_id,
                "block_id": str(disabled_block.id),
                "role": "action",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": trigger_id, "to_step_id": new_step_id, "outcome_key": None}
        )
        payload["edges"].append(
            {"from_step_id": new_step_id, "to_step_id": delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "block_disabled" in codes


@pytest.mark.asyncio
async def test_survivor_step_with_since_disabled_block_still_saves(db):
    """An EXISTING step whose block was disabled AFTER
    it was added must remain re-saveable (e.g. when editing an unrelated
    step in the same automation) -- the block_disabled check is scoped to
    NEW steps only."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)

    action_step = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
    action_block = await db.get(AutomationBlock, uuid.UUID(action_step["block_id"]))
    action_block.enabled = False
    await db.flush()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = _graph_payload_from_response(detail)
        trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        trigger_step["params"] = {"interval_seconds": 42}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Graph save applies the SAME catalogue-visibility rule
# POST /api/automations already enforces — a NEW step must not be
# addable from a block hidden from the caller's own catalogue (a non-NULL
# required_skill_id the caller's role cannot dispatch).
# ---------------------------------------------------------------------------


def _insert_step_between_action_and_delivery(detail: dict, block_id: str) -> dict:
    """Build a graph-save payload from *detail* (a create/PUT response) with
    a brand NEW action step spliced in LINEARLY between the existing action
    step and the delivery step (action -> new_step -> delivery, replacing
    the action -> delivery edge) -- avoids delivery becoming a 2-input
    fan-in target (which would need an output_key on its feeders and is not
    what these tests are about)."""
    action_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
    payload = _graph_payload_from_response(detail)
    new_step_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": new_step_id,
            "block_id": block_id,
            "role": "action",
            "position": 2,
            "params": {},
            "output_key": None,
            "container_step_id": None,
        }
    )
    payload["edges"] = [
        e
        for e in payload["edges"]
        if not (e["from_step_id"] == action_id and e["to_step_id"] == delivery_id)
    ]
    payload["edges"].append(
        {"from_step_id": action_id, "to_step_id": new_step_id, "outcome_key": None}
    )
    payload["edges"].append(
        {"from_step_id": new_step_id, "to_step_id": delivery_id, "outcome_key": None}
    )
    return payload


@pytest.mark.asyncio
async def test_422_new_step_on_rbac_hidden_block(db):
    """A NEW step referencing a block whose required_skill_id the caller's
    role cannot dispatch -> 422 with code block_not_dispatchable (the
    graph-save mirror of the create-time fix)."""
    user = await _make_user_with_role(db)
    # _role has no skill assignments at all -- the block below is hidden.
    _provider, _model, group = await _make_provider_model_group(db)
    skill = await _make_test_skill(db, group)
    hidden_block = await _make_action_block_rbac(
        db, display_name="Hidden Action Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _insert_step_between_action_and_delivery(detail, str(hidden_block.id))
        new_step_id = payload["steps"][-1]["id"]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    issues = resp.json()["detail"]
    codes = {i["code"] for i in issues}
    assert "block_not_dispatchable" in codes
    hidden_issue = next(i for i in issues if i["code"] == "block_not_dispatchable")
    assert hidden_issue["step_id"] == new_step_id


@pytest.mark.asyncio
async def test_survivor_step_with_since_rbac_hidden_block_still_saves(db):
    """An EXISTING step whose block's required_skill_id becomes
     undispatchable for this user AFTER it was added (e.g. a role grant is
     revoked) must remain re-saveable -- the block_not_dispatchable check is
     scoped to NEW steps only, identical to the block_disabled carve-out
    ."""
    user = await _make_user_with_role(db)
    _provider, _model, group = await _make_provider_model_group(db)
    skill = await _make_test_skill(db, group)
    await _grant_group(db, user, group)
    await _grant_skill(db, user, skill)

    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        gated_block = await _make_action_block_rbac(
            db, display_name="Later-hidden Block", required_skill_id=skill.id
        )
        payload = _insert_step_between_action_and_delivery(detail, str(gated_block.id))
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
    assert resp.status_code == 200, resp.text
    detail = resp.json()

    # Disconnect the user from the persona offering the skill (the
    # access predicate is persona connections). This makes the gated
    # step genuinely hidden from this user's catalogue now, exactly like a
    # block an admin disables afterwards.
    await db.execute(delete(UserPersona).where(UserPersona.user_id == user.id))
    await db.flush()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = _graph_payload_from_response(detail)
        trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        trigger_step["params"] = {"interval_seconds": 99}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_new_step_with_rbac_visible_block_saves_200(db):
    """Positive coverage (the earlier tests all
    asserted 4xx only): a NEW step whose block's required_skill_id the
    caller's role CAN dispatch (both RBAC gates granted) -> 200. An
    inverted block_not_dispatchable check would go red on this test."""
    user = await _make_user_with_role(db)
    _provider, _model, group = await _make_provider_model_group(db)
    skill = await _make_test_skill(db, group)
    await _grant_group(db, user, group)
    await _grant_skill(db, user, skill)

    visible_block = await _make_action_block_rbac(
        db, display_name="Visible Action Block", required_skill_id=skill.id
    )
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _insert_step_between_action_and_delivery(detail, str(visible_block.id))
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text
    returned_block_ids = {s["block_id"] for s in resp.json()["steps"]}
    assert str(visible_block.id) in returned_block_ids


# ---------------------------------------------------------------------------
# PK collisions and duplicate edges are 422s, not 500s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_new_step_id_collides_with_another_automations_step(db):
    """A NEW step's client-supplied id must not already
    be the primary key of a DIFFERENT automation's step -- would otherwise
    500 with a raw UniqueViolationError. No hijack is possible (the PK
    constraint protects the other row); this is a response-code fix."""
    user = await _make_user(db)
    app = _make_app(user, db)
    ai_block = await _get_ai_step_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        other_detail = await _create_linear_automation(client, db, "Another automation")
        other_action_id = next(
            s["id"] for s in other_detail["steps"] if s["role"] == StepRole.ACTION
        )

        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        payload["steps"].append(
            {
                "id": other_action_id,  # collides with the OTHER automation's step PK
                "block_id": str(ai_block.id),
                "role": "action",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": trigger_id, "to_step_id": other_action_id, "outcome_key": None}
        )
        payload["edges"].append(
            {"from_step_id": other_action_id, "to_step_id": delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "step_id_collision" in codes


@pytest.mark.asyncio
async def test_422_new_path_id_collides_with_another_automations_path(db):
    """A path id must not already belong to a DIFFERENT
    automation's path row -- would otherwise 500 with a raw
    UniqueViolationError. Resubmitting one's OWN prior path id (the
    ordinary edit-and-resave case) is deliberately NOT flagged -- see
    `_pk_collision_issues`'s docstring."""
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        other_detail = await _create_linear_automation(client, db, "Another automation")
        other_trigger_id = next(
            s["id"] for s in other_detail["steps"] if s["role"] == StepRole.TRIGGER
        )
        other_action = next(s for s in other_detail["steps"] if s["role"] == StepRole.ACTION)
        other_delivery_id = next(
            s["id"] for s in other_detail["steps"] if s["role"] == StepRole.DELIVERY
        )
        other_payload = _graph_payload_from_response(other_detail)
        other_condition_id = str(uuid.uuid4())
        other_path_id = str(uuid.uuid4())
        other_payload["steps"].append(_condition_step(other_condition_id, str(condition_block.id)))
        other_payload["edges"] = [
            {
                "from_step_id": other_trigger_id,
                "to_step_id": other_condition_id,
                "outcome_key": None,
            },
            {
                "from_step_id": other_condition_id,
                "to_step_id": other_action["id"],
                "outcome_key": "yes",
            },
            {
                "from_step_id": other_action["id"],
                "to_step_id": other_delivery_id,
                "outcome_key": None,
            },
        ]
        other_payload["paths"] = [_yes_path(other_path_id, other_condition_id)]
        resp = await client.put(f"/api/automations/{other_detail['id']}/graph", json=other_payload)
        assert resp.status_code == 200, resp.text

        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        condition_id = str(uuid.uuid4())
        payload["steps"].append(_condition_step(condition_id, str(condition_block.id)))
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
            {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
            {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
        ]
        # This automation's OWN path ids are all fresh (no prior condition
        # step existed) -- reusing the OTHER automation's path id here is a
        # genuine collision, not a legitimate resave.
        payload["paths"] = [_yes_path(other_path_id, condition_id)]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "path_id_collision" in codes


@pytest.mark.asyncio
async def test_422_duplicate_edge(db):
    """The exact same (from, to, outcome_key) edge
    listed twice in one payload must 422 -- would otherwise hit
    `uq_automation_edges_from_to_outcome` as a raw IntegrityError. Caught
    purely by the validator, no DB round-trip needed."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        payload["edges"].append(dict(payload["edges"][0]))  # exact duplicate
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "duplicate_edge" in codes


# ---------------------------------------------------------------------------
# An RE2-invalid `matches` pattern is rejected at save
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_422_invalid_matches_regex(db):
    """An operator == 'matches' with an RE2-invalid pattern
    (a lookbehind, which RE2 rejects by design -- it's linear-time,
    no backtracking) must 422 at save time instead of only failing when
    the automation actually runs."""
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        condition_id = str(uuid.uuid4())
        condition_step = _condition_step(condition_id, str(condition_block.id))
        condition_step["params"] = {
            "left_ref": "{trigger.text}",
            "operator": "matches",
            "right": "(?<=foo)bar",  # lookbehind -- RE2 rejects this
        }
        payload["steps"].append(condition_step)
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
            {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
            {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
        ]
        payload["paths"] = [_yes_path(None, condition_id)]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "invalid_condition_regex" in codes


@pytest.mark.asyncio
async def test_valid_matches_regex_passes(db):
    """Control case: a well-formed RE2 pattern must not be flagged."""
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        condition_id = str(uuid.uuid4())
        condition_step = _condition_step(condition_id, str(condition_block.id))
        condition_step["params"] = {
            "left_ref": "{trigger.text}",
            "operator": "matches",
            "right": "^bar[0-9]+$",
        }
        payload["steps"].append(condition_step)
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
            {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
            {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
        ]
        payload["paths"] = [_yes_path(None, condition_id)]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_matches_regex_with_reference_right_skips_static_check(db):
    """Control case: a `right` containing a `{ref}` token resolves at
    RUN time against the trigger/step namespace -- its final pattern text
    isn't known at save time, so the static RE2 check must skip it rather
    than flag (or wrongly pass) an unresolved token string."""
    user = await _make_user(db)
    app = _make_app(user, db)
    condition_block = await _get_condition_block(db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        trigger_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.TRIGGER)
        action = next(s for s in detail["steps"] if s["role"] == StepRole.ACTION)
        delivery_id = next(s["id"] for s in detail["steps"] if s["role"] == StepRole.DELIVERY)
        payload = _graph_payload_from_response(detail)
        condition_id = str(uuid.uuid4())
        condition_step = _condition_step(condition_id, str(condition_block.id))
        condition_step["params"] = {
            "left_ref": "{trigger.text}",
            "operator": "matches",
            "right": "{trigger.pattern}",
        }
        payload["steps"].append(condition_step)
        payload["edges"] = [
            {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
            {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
            {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
        ]
        payload["paths"] = [_yes_path(None, condition_id)]
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 200, resp.text
