"""The admin's persona health marker for a
blueprint — ``persona_skill_readiness`` (once ``persona_tools_readiness``, the transition band to
the flag that was removed).

Every AI step of an admin blueprint runs as the persona through which the
owner reaches it, so every persona it is attached to must offer each
``library_skill`` step's skill. Attach, graph save and publish refuse a
miss (422), but a blueprint can still miss it — migration 0118 switched
every admin blueprint without a check, and a skill can leave a persona
afterwards — and a run through such a persona refuses at start. So:

- on the admin blueprint list and detail: ready when every attached persona
  offers every ``library_skill`` step's skill; otherwise one issue per
  (persona, step) naming the persona, the step and the skill;
- fixing the persona turns it ready (no flag, nothing to turn on);
- ``list_blueprints`` (the admin-control tool) carries it;
- the list computes it in one batched pass whose personas are each
  blueprint's own (``attached_personas_batch`` — the same query
  ``attached_personas`` runs).
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StepRole,
)
from backend.db.models.automations import AutomationEdge, AutomationStep
from backend.services._automations_persona_steps import (
    StepRef,
    attached_personas,
    persona_skill_readiness_batch,
)
from backend.tests.fixtures.persona_access import offer_automation, offer_skill
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_automation_blueprints_admin_api import _make_app
from backend.tests.integration.test_automation_persona_runs import (
    _admin_setup,
    _ai_block,
    _skill,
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


async def _readiness_via_api(admin, blueprint_id: uuid.UUID) -> tuple[dict, dict]:
    """``(list row, detail)`` for *blueprint_id* over the real admin API."""
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/api/admin/automation-blueprints")
        detail = await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")
    assert listed.status_code == 200, listed.text
    assert detail.status_code == 200, detail.text
    [row] = [b for b in listed.json() if b["id"] == str(blueprint_id)]
    return row, detail.json()


@pytest.mark.asyncio
async def test_blueprint_names_the_persona_that_does_not_offer_a_steps_skill(db):
    admin, _server, _skill_row, offering, lacking, blueprint, ai_step = await _admin_setup(db)
    await offer_automation(db, offering.id, blueprint.id)
    await offer_automation(db, lacking.id, blueprint.id)
    await db.commit()

    row, detail = await _readiness_via_api(admin, blueprint.id)

    for readiness in (row["persona_skill_readiness"], detail["persona_skill_readiness"]):
        assert readiness["ready"] is False
        [issue] = readiness["issues"]
        assert issue["persona_id"] == str(lacking.id)
        assert issue["persona_name"] == lacking.name
        assert issue["step_id"] == str(ai_step.id)
        assert issue["step_position"] == 1
        assert issue["skill_name"] == "Invoice Check"
        assert issue["message"] == (
            f"{lacking.name} does not offer Invoice Check (step 2, {issue['block_name']})"
        )
    assert "persona_tools" not in row
    assert "persona_tools_readiness" not in detail


@pytest.mark.asyncio
async def test_fixing_the_persona_makes_it_ready(db):
    admin, _server, skill, _offering, lacking, blueprint, _ai = await _admin_setup(db)
    await offer_automation(db, lacking.id, blueprint.id)
    await db.commit()
    row, _detail = await _readiness_via_api(admin, blueprint.id)
    assert row["persona_skill_readiness"]["ready"] is False

    await offer_skill(db, lacking.id, skill.id)
    await db.commit()
    row, detail = await _readiness_via_api(admin, blueprint.id)
    assert row["persona_skill_readiness"] == {"ready": True, "issues": []}
    assert detail["persona_skill_readiness"] == {"ready": True, "issues": []}


@pytest.mark.asyncio
async def test_blueprint_attached_to_no_persona_is_ready(db):
    admin, _server, _skill_row, _offering, _lacking, blueprint, _ai = await _admin_setup(db)
    await db.commit()
    row, detail = await _readiness_via_api(admin, blueprint.id)
    assert row["persona_skill_readiness"] == {"ready": True, "issues": []}
    assert detail["persona_skill_readiness"] == {"ready": True, "issues": []}


@pytest.mark.asyncio
async def test_readiness_checks_every_library_skill_step(db):
    """Two library_skill steps; the attached persona offers the first
    step's skill but not the second's — the readiness problem names the SECOND step."""
    admin, server, skill, offering, _lacking, blueprint, ai_step = await _admin_setup(db)
    await offer_automation(db, offering.id, blueprint.id)
    second_skill = await _skill(db, server.id, "t_write", mutating=False)
    second_skill.display_name = "Payment Run"
    second_block = await _ai_block(db, skill_id=second_skill.id)
    second_step = AutomationStep(
        automation_id=blueprint.id,
        block_id=second_block.id,
        role=StepRole.ACTION,
        position=3,
    )
    db.add(second_step)
    await db.flush()
    db.add(
        AutomationEdge(
            automation_id=blueprint.id, from_step_id=ai_step.id, to_step_id=second_step.id
        )
    )
    await db.commit()

    _row, detail = await _readiness_via_api(admin, blueprint.id)
    readiness = detail["persona_skill_readiness"]
    assert readiness["ready"] is False
    [issue] = readiness["issues"]
    assert issue["step_id"] == str(second_step.id)
    assert issue["step_position"] == 3
    assert issue["skill_name"] == "Payment Run"
    assert skill.display_name not in issue["message"]


@pytest.mark.asyncio
async def test_list_blueprints_admin_tool_carries_the_readiness(db):
    admin, _server, _skill_row, _offering, lacking, blueprint, _ai = await _admin_setup(db)
    await offer_automation(db, lacking.id, blueprint.id)
    await db.commit()
    tool = get_admin_tool("list_blueprints")
    assert tool is not None
    assert "persona_skill_readiness" in tool.description
    assert "persona_tools" not in tool.description

    result = await run_admin_tool(
        tool,
        {},
        actor=make_actor(admin),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "success", result.error
    [item] = [b for b in result.payload if b.id == blueprint.id]
    assert item.persona_skill_readiness.ready is False
    assert item.persona_skill_readiness.issues[0].persona_name == lacking.name


@pytest.mark.asyncio
async def test_list_readiness_is_per_blueprint_in_one_batched_pass(db):
    """The list computes readiness for every blueprint in one pass;
    each row gets its OWN attached personas: one blueprint
    attached to the persona that offers its skill is ready, another attached
    to one that does not names that persona — and only that one (a batch
    that mixed the blueprints' personas would name both)."""
    admin, _s, _skill_a, offering_a, lacking_a, ready_bp, _ai_a = await _admin_setup(db)
    _admin_b, _s2, _skill_b, offering_b, lacking_b, blocked_bp, _ai_b = await _admin_setup(db)
    await offer_automation(db, offering_a.id, ready_bp.id)
    await offer_automation(db, lacking_b.id, blocked_bp.id)
    await db.commit()

    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/api/admin/automation-blueprints")
    rows = {b["id"]: b for b in listed.json()}
    assert rows[str(ready_bp.id)]["persona_skill_readiness"] == {"ready": True, "issues": []}
    blocked = rows[str(blocked_bp.id)]["persona_skill_readiness"]
    assert blocked["ready"] is False
    assert [i["persona_name"] for i in blocked["issues"]] == [lacking_b.name]
    assert lacking_a.name not in str(listed.json())
    assert offering_b.name not in str(blocked)


@pytest.mark.asyncio
async def test_readiness_batch_is_four_statements_and_shares_attached_personas(db):
    """``persona_skill_readiness_batch`` issues at most four statements for
    any number of blueprints, and reads the same personas
    ``attached_personas`` returns for each (one query)."""
    setups = [await _admin_setup(db) for _ in range(3)]
    for _admin, _s, _skill_row, offering, lacking, bp, _ai in setups:
        await offer_automation(db, offering.id, bp.id)
        await offer_automation(db, lacking.id, bp.id)
    await db.flush()
    items = []
    for *_rest, bp, _ai in setups:
        steps = (
            (
                await db.execute(
                    AutomationStep.__table__.select().where(AutomationStep.automation_id == bp.id)
                )
            )
            .mappings()
            .all()
        )
        items.append(
            (
                bp.id,
                [
                    StepRef(step_id=r["id"], block_id=r["block_id"], position=r["position"])
                    for r in steps
                ],
            )
        )

    statements: list[str] = []
    sync_conn = (await db.connection()).sync_connection

    def _count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(sync_conn, "before_cursor_execute", _count)
    try:
        readiness = await persona_skill_readiness_batch(db, items)
    finally:
        event.remove(sync_conn, "before_cursor_execute", _count)

    assert len(statements) <= 4, statements
    for _admin, _s, _skill_row, offering, lacking, bp, _ai in setups:
        assert [i.persona_name for i in readiness[bp.id].issues] == [lacking.name]
        assert await attached_personas(db, bp.id) == [
            (offering.id, offering.name),
            (lacking.id, lacking.name),
        ]
