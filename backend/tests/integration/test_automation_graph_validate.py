"""Integration tests for POST /api/automations/{id}/graph/validate (the thin Validate slice).

Covers:
  1. Parity: for several validator classes (structural, endpoint-only
     identity/mint, and PK-collision), the validate endpoint returns
     EXACTLY the same issues the save's 422 carries for the identical
     payload -- both call the shared `_compute_full_graph_issues` helper
     (backend/api/automations.py), so this is a regression guard against
     the two ever drifting apart.
  2. Always 200, never 422 -- issues (possibly empty) are in the body.
  3. Ownership / 404, same contract as every sibling route.
  4. No state change: a validate call -- even one describing a legitimate,
     clean edit -- writes nothing; the automation row is untouched.
  5. `version` is accepted (same request schema as the save) but ignored --
     a stale/bogus value never 409s.

Fixture/setup boilerplate is copied from `test_automation_graph_save.py`
(each integration test file in this domain is self-contained -- see that
file's own precedent).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    StepRole,
)
from backend.db.models.automations import Automation, AutomationBlock
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import own_automation_persona_id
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
    raises RuntimeError otherwise) -- mirrors test_automation_graph_save.py."""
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


@pytest.fixture(scope="module", autouse=True)
def webhook_delivery_block_id(seeded_blocks) -> uuid.UUID:
    """Create the one 'delivery/webhook' block the parity cases (below)
    compose from -- not seeded by default (admin-authored in real use); same
    fixture shape as test_automation_graph_delivery_webhook.py."""
    import asyncio

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.DELIVERY,
                subtype="webhook",
                display_name="Outbound Webhook",
                description="POST the result to a user-supplied URL.",
                config={"auth_type": "token"},
                parameter_schema={},
                enabled=True,
            )
            session.add(block)
            await session.commit()
            await session.refresh(block)
            block_id = block.id
            await session.close()
        await engine.dispose()
        return block_id

    return asyncio.run(_create())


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
# Helpers (byte-for-byte copies of test_automation_graph_save.py's)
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


async def _make_provider_model(db: AsyncSession) -> tuple[LlmProvider, LlmModel]:
    """Create the minimal LlmProvider + LlmModel a persona needs — copied
    from ``test_automation_graph_save.py``."""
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
    return provider, model


async def _make_test_skill(db: AsyncSession) -> Skill:
    """Create a Skill (with a transient McpServer + its one declared tool),
     offered by no persona — copied from ``test_automation_graph_save.py``
    ."""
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


async def _make_action_block_rbac(
    db: AsyncSession, *, display_name: str = "RBAC Action Block", required_skill_id: uuid.UUID
) -> AutomationBlock:
    """Create an enabled action block gated by ``required_skill_id`` —
    copied from ``test_automation_graph_save.py``."""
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


async def _get_trigger_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.TRIGGER, "scheduled")


async def _get_ai_step_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.ACTION, "ai_step")


async def _get_delivery_block(db: AsyncSession) -> AutomationBlock:
    return await _get_seeded_block(db, AutomationBlockKind.DELIVERY, "chat")


async def _get_webhook_delivery_block(db: AsyncSession) -> AutomationBlock:
    """The `webhook_delivery_block_id` fixture's block (not seeded by
    default -- see that fixture)."""
    return await _get_seeded_block(db, AutomationBlockKind.DELIVERY, "webhook")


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


def _graph_payload_from_response(data: dict) -> dict:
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


def _condition_step(step_id: str, block_id: str, position: int = 1) -> dict:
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
    return {
        "id": path_id,
        "condition_step_id": condition_id,
        "outcome_key": "yes",
        "name": "Yes",
        "color": None,
        "when": "true",
    }


# ---------------------------------------------------------------------------
# 1. Parity -- one mutator per validator class, incl. the endpoint-only
#    identity/mint checks and the PK-collision checks.
# ---------------------------------------------------------------------------

Mutator = Callable[[dict, dict, AsyncSession, AsyncClient], Awaitable[None]]


async def _mutate_reachability(payload: dict, detail: dict, db: AsyncSession, client: AsyncClient):
    ai_block = await _get_ai_step_block(db)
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


async def _mutate_duplicate_output_key(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    for s in payload["steps"]:
        if s["role"] in (StepRole.TRIGGER, StepRole.ACTION):
            s["output_key"] = "dup"


async def _mutate_condition_shape(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    condition_block = await _get_condition_block(db)
    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    condition_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": condition_id,
            "block_id": str(condition_block.id),
            "role": "condition",
            "position": 1,
            "params": {},  # missing operator/left_ref -> malformed
            "output_key": None,
            "container_step_id": None,
        }
    )
    payload["edges"].append(
        {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None}
    )


async def _mutate_for_each_shape(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    for_each_block = await _get_for_each_block(db)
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


async def _mutate_reference_validation(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
    action_step["params"] = {"focus": "{does_not_exist.value}"}


async def _mutate_block_id_swap(payload: dict, detail: dict, db: AsyncSession, client: AsyncClient):
    delivery_block = await _get_delivery_block(db)
    action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
    action_step["block_id"] = str(delivery_block.id)


async def _mutate_two_new_webhook_triggers_no_output_key(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    """The ``too_many_new_webhook_
    triggers`` cap this mutator used to trip is retired — adding two NEW webhook-
    trigger steps in one save is now VALID on its own (see
    ``test_automation_graph_save.py::
    test_two_new_webhook_triggers_in_one_save_both_mint_200``, which used
    to assert this mutator's exact payload shape 422s and now asserts it
    200s once each new trigger sets its own ``output_key``). Left with
    ``output_key: None`` here on purpose, this mutator now exercises a
    DIFFERENT, still-live rule instead: three trigger steps (the
    pre-existing scheduled one plus these two) all feeding the SAME
    downstream action step is a structural 3-source fan-in, and a fan-in
    SOURCE with no ``output_key`` is ``missing_output_key_fan_in_source``
    regardless of how many of the sources are webhook triggers — kept
    (repurposed, not deleted) because it is still genuine validate/save
    422-parity coverage for that code, which had none at this integration
    level before."""
    webhook_block = await _make_webhook_trigger_block(db)
    action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
    for _ in range(2):
        new_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_id,
                "block_id": str(webhook_block.id),
                "role": "trigger",
                "position": 1,
                "params": {},
                "output_key": None,
                "container_step_id": None,
            }
        )
        payload["edges"].append(
            {"from_step_id": new_id, "to_step_id": action_step["id"], "outcome_key": None}
        )


async def _mutate_new_step_on_disabled_block(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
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
    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    delivery_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.DELIVERY)
    new_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": new_id,
            "block_id": str(disabled_block.id),
            "role": "action",
            "position": 2,
            "params": {},
            "output_key": None,
            "container_step_id": None,
        }
    )
    payload["edges"].append({"from_step_id": trigger_id, "to_step_id": new_id, "outcome_key": None})
    payload["edges"].append(
        {"from_step_id": new_id, "to_step_id": delivery_id, "outcome_key": None}
    )


async def _mutate_new_step_on_rbac_hidden_block(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    """A NEW step referencing a block whose ``required_skill_id`` the
    CALLER cannot dispatch -> ``block_not_dispatchable`` -- the validate/save parity case for the
    graph-save catalogue-
    visibility rule, sibling to ``new_step_on_disabled_block`` above.
    ``_make_user`` (this file's) already produces a user connected to NO
    persona at all, so the gated block below is hidden from this
    caller with no extra revocation needed. Splices the new step LINEARLY
    between the existing action step and delivery, mirroring
    ``test_automation_graph_save.py``'s
    ``_insert_step_between_action_and_delivery`` shape, so this doesn't
    also create an unrelated fan-in at delivery."""
    await _make_provider_model(db)
    skill = await _make_test_skill(db)
    hidden_block = await _make_action_block_rbac(
        db, display_name="Hidden Action Block (validate parity)", required_skill_id=skill.id
    )
    action_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.DELIVERY)
    new_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": new_id,
            "block_id": str(hidden_block.id),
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
    payload["edges"].append({"from_step_id": action_id, "to_step_id": new_id, "outcome_key": None})
    payload["edges"].append(
        {"from_step_id": new_id, "to_step_id": delivery_id, "outcome_key": None}
    )


async def _mutate_step_id_collision(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    other_detail = await _create_linear_automation(client, db, "Another automation")
    other_action_id = next(s["id"] for s in other_detail["steps"] if s["role"] == StepRole.ACTION)
    ai_block = await _get_ai_step_block(db)
    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    delivery_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.DELIVERY)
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


async def _mutate_path_id_collision(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    condition_block = await _get_condition_block(db)

    other_detail = await _create_linear_automation(client, db, "Another automation")
    other_trigger_id = next(s["id"] for s in other_detail["steps"] if s["role"] == StepRole.TRIGGER)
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
        {"from_step_id": other_action["id"], "to_step_id": other_delivery_id, "outcome_key": None},
    ]
    other_payload["paths"] = [_yes_path(other_path_id, other_condition_id)]
    resp = await client.put(f"/api/automations/{other_detail['id']}/graph", json=other_payload)
    assert resp.status_code == 200, resp.text

    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
    delivery_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.DELIVERY)
    condition_id = str(uuid.uuid4())
    payload["steps"].append(_condition_step(condition_id, str(condition_block.id)))
    payload["edges"] = [
        {"from_step_id": trigger_id, "to_step_id": condition_id, "outcome_key": None},
        {"from_step_id": condition_id, "to_step_id": action["id"], "outcome_key": "yes"},
        {"from_step_id": action["id"], "to_step_id": delivery_id, "outcome_key": None},
    ]
    # This automation's OWN path ids are all fresh (no prior condition step
    # existed) -- reusing the OTHER automation's path id here is a genuine
    # collision, not a legitimate resave.
    payload["paths"] = [_yes_path(other_path_id, condition_id)]


# ---------------------------------------------------------------------------
# A low-severity test gap -- the ONE class where save and validate
# run genuinely DIFFERENT code paths: a NEW delivery/webhook step's target
# URL. `save_automation_graph` pre-resolves it (`_new_delivery_webhook_targets`
# -> `_prevalidate_delivery_webhook_urls`) before the request even sees a row
# lock and threads the cached result into `_identity_and_mint_issues`;
# `validate_automation_graph` (as of a later fix) now ALSO
# pre-resolves via a DB-free payload scan (`_all_delivery_webhook_target_urls`)
# rather than falling through to the inline `await validate_delivery_url` --
# but the two still reach that cache through genuinely different code, so
# this is the one branch worth pinning with a dedicated parity case rather
# than trusting the other CASES entries to exercise it incidentally. Neither
# sub-case below reaches DNS resolution (both are rejected earlier in
# `validate_delivery_url` -- missing URL never calls it at all; a bad scheme
# is rejected before the `socket.getaddrinfo` call), so no DNS mock fixture
# is needed here.
# ---------------------------------------------------------------------------


async def _mutate_new_delivery_webhook_missing_url(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    webhook_delivery_block = await _get_webhook_delivery_block(db)
    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    new_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": new_id,
            "block_id": str(webhook_delivery_block.id),
            "role": "delivery",
            "position": 2,
            "params": {},
            "output_key": None,
            "container_step_id": None,
            # No delivery_webhook field at all -- missing target_url.
        }
    )
    payload["edges"].append({"from_step_id": trigger_id, "to_step_id": new_id, "outcome_key": None})


async def _mutate_new_delivery_webhook_bad_scheme(
    payload: dict, detail: dict, db: AsyncSession, client: AsyncClient
):
    webhook_delivery_block = await _get_webhook_delivery_block(db)
    trigger_id = next(s["id"] for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
    new_id = str(uuid.uuid4())
    payload["steps"].append(
        {
            "id": new_id,
            "block_id": str(webhook_delivery_block.id),
            "role": "delivery",
            "position": 2,
            "params": {},
            "output_key": None,
            "container_step_id": None,
            "delivery_webhook": {"target_url": "http://example.com/hook"},  # not https
        }
    )
    payload["edges"].append({"from_step_id": trigger_id, "to_step_id": new_id, "outcome_key": None})


CASES: list[tuple[str, Mutator, set[str]]] = [
    ("reachability", _mutate_reachability, {"step_not_reachable"}),
    ("duplicate_output_key", _mutate_duplicate_output_key, {"duplicate_output_key"}),
    (
        "condition_shape",
        _mutate_condition_shape,
        {"missing_condition_left_ref", "missing_true_path"},
    ),
    ("for_each_shape", _mutate_for_each_shape, {"missing_for_each_list_ref"}),
    ("reference_validation", _mutate_reference_validation, {"unknown_reference"}),
    ("block_id_swap", _mutate_block_id_swap, {"block_id_changed"}),
    (
        # Repurposed — see the mutator's own docstring for
        # why this case no longer exercises the (retired)
        # too_many_new_webhook_triggers code.
        "two_new_webhook_triggers_no_output_key_fan_in",
        _mutate_two_new_webhook_triggers_no_output_key,
        {"missing_output_key_fan_in_source"},
    ),
    ("new_step_on_disabled_block", _mutate_new_step_on_disabled_block, {"block_disabled"}),
    (
        "new_step_on_rbac_hidden_block",
        _mutate_new_step_on_rbac_hidden_block,
        {"block_not_dispatchable"},
    ),
    ("step_id_collision", _mutate_step_id_collision, {"step_id_collision"}),
    ("path_id_collision", _mutate_path_id_collision, {"path_id_collision"}),
    # The divergent-code delivery-webhook-URL branch,
    # see the block comment above these two mutators.
    (
        "new_delivery_webhook_missing_url",
        _mutate_new_delivery_webhook_missing_url,
        {"invalid_delivery_target_url"},
    ),
    (
        "new_delivery_webhook_bad_scheme",
        _mutate_new_delivery_webhook_bad_scheme,
        {"invalid_delivery_target_url"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutator,expected_codes", [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
async def test_validate_matches_save_422_exactly(db, mutator, expected_codes):
    """For every validator class exercised here, the validate endpoint's
    200 `issues` list is BYTE-IDENTICAL to the save's 422 `detail` list for
    the exact same payload -- both call `_compute_full_graph_issues`, so
    they cannot drift apart."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        await mutator(payload, detail, db, client)

        validate_resp = await client.post(
            f"/api/automations/{detail['id']}/graph/validate", json=payload
        )
        save_resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert validate_resp.status_code == 200, validate_resp.text
    assert save_resp.status_code == 422, save_resp.text

    validate_issues = validate_resp.json()["issues"]
    save_issues = save_resp.json()["detail"]
    validate_codes = {i["code"] for i in validate_issues}
    save_codes = {i["code"] for i in save_issues}

    assert expected_codes <= validate_codes, validate_issues
    assert expected_codes <= save_codes, save_issues
    assert validate_issues == save_issues


# ---------------------------------------------------------------------------
# 2. Always 200 with an empty list for a clean payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_returns_empty_issues_for_a_clean_payload(db):
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)

        resp = await client.post(f"/api/automations/{detail['id']}/graph/validate", json=payload)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"issues": []}


# ---------------------------------------------------------------------------
# 3. Ownership / 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_ownership_enforced_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    app = _make_app(owner, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)

    other_app = _make_app(other, db)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/automations/{detail['id']}/graph/validate",
            json=_graph_payload_from_response(detail),
        )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 4. No state change -- not even for a legitimate, clean edit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_never_writes_even_for_a_clean_edit(db):
    """A Validate call describing a legitimate, would-succeed edit still
    writes NOTHING -- the automation row (incl. updated_at) and its stored
    steps are byte-identical before and after. Only a real PUT applies a
    change."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        trigger_step = next(s for s in payload["steps"] if s["role"] == StepRole.TRIGGER)
        trigger_step["params"] = {"interval_seconds": 999}

        resp = await client.post(f"/api/automations/{detail['id']}/graph/validate", json=payload)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"issues": []}

        after = await _get(client, detail["id"])

    assert after["updated_at"] == detail["updated_at"]
    after_trigger = next(s for s in after["steps"] if s["role"] == StepRole.TRIGGER)
    # `automation_out` now renders a TRIGGER step's params
    # through `effective_trigger_params`, not the bare merge — see
    # test_automation_graph_save.py's first such assertion for the full
    # rationale (computed `next_run_at` unaffected; only this displayed
    # shape changed).
    assert after_trigger["params"] == {
        "interval_seconds": 3600,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }

    # Direct DB check too, not just the GET response -- proves the row
    # itself was never touched (not merely that the read path masked a write).
    row = await db.get(Automation, uuid.UUID(detail["id"]))
    assert row is not None
    assert row.updated_at == datetime.fromisoformat(detail["updated_at"])


# ---------------------------------------------------------------------------
# 5. `version` accepted (same schema) but ignored -- never 409s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_ignores_a_stale_or_arbitrary_version(db):
    """Unlike the save's optimistic-concurrency check, validate never 409s
    on a stale/bogus `version` -- it is read-only and has nothing to
    protect (see validate_automation_graph's docstring)."""
    user = await _make_user(db)
    app = _make_app(user, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        payload["version"] = "2020-01-01T00:00:00+00:00"

        resp = await client.post(f"/api/automations/{detail['id']}/graph/validate", json=payload)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"issues": []}
