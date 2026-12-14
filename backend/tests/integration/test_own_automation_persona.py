"""An employee's OWN automation belongs to one persona.

- Create takes a persona the caller is connected to and may use; it is fixed
  for good (no API field changes it).
- The builder is scoped to the persona: the block catalogue lists a skill
  block only if the persona offers its skill; "Your skills" lists only the
  caller's own enabled personal skills homed on that persona. The generic
  personal-skill system block appears in no block list (admin or employee).
- Graph save refuses a skill step the persona does not offer, and a personal
  skill that is not the caller's own / not homed on the persona (the same
  answer as "not found"); an admin blueprint can carry neither.
- Runtime: every AI step (library_skill, free_prompt, personal-skill) runs as
  the automation's persona; the delivery thread is pinned to it.
- Dormant: a persona the owner cannot reach (disconnected, disabled) refuses
  every run at start, naming the persona only; the automation returns when
  the owner reconnects and resumes it.
- A deleted personal skill leaves its step broken and pauses the automation;
  the personal-skill delete shows "Used by N of your automations".
- Deleting the persona deletes its employees' own automations (cascade) and
  the admin list/detail carry the count.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.automations.graph_runner import run_graph
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    PERSONAL_SKILL_BLOCK_ID,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.configuration import Skill, SkillTool
from backend.db.models.conversations import Conversation, ConversationPersona
from backend.db.models.personas import UserPersona
from backend.main import create_app
from backend.services import automations as automations_svc
from backend.services import personal_skills as personal_skills_svc
from backend.services import personas as personas_svc
from backend.services._own_automation_steps import ensure_personal_skill_block
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    make_personal_skill,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_automation_persona_runs import (
    _instance,
    _model,
    _Models,
    _patched,
    _persona,
    _server,
    _set_supervisor,
    _user,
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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _app(user):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


def _client(user) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=_app(user)), base_url="http://test")


async def _block(db, kind, subtype, *, name, source=None, skill_id=None, config=None, schema=None):
    block = AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=f"{name}-{uuid.uuid4().hex[:6]}",
        config=config if config is not None else {},
        parameter_schema=schema or {},
        caps={},
        max_autonomy=MaxAutonomy.READ_ONLY if kind == AutomationBlockKind.ACTION else None,
        source=source,
        source_skill_id=skill_id if source == "library_skill" else None,
        required_skill_id=skill_id,
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


class _World:
    """Owner connected to personas P (the automation's) and Q; skills S1
    (offered by P and Q) and S2 (offered by Q only); blocks b0 (free
    prompt), b1, b2."""


async def _world(db) -> _World:
    w = _World()
    model = await _model(db, "m")
    w.owner = await _user(db)
    w.other = await _user(db)
    w.p = await _persona(db, model.id, "P", 10)
    w.q = await _persona(db, model.id, "Q", 20)
    for persona in (w.p, w.q):
        await connect(db, w.owner.id, persona.id)
        await connect(db, w.other.id, persona.id)
    w.s1 = Skill(name=f"s1-{uuid.uuid4().hex[:6]}", display_name="Skill One", enabled=True)
    w.s2 = Skill(name=f"s2-{uuid.uuid4().hex[:6]}", display_name="Skill Two", enabled=True)
    db.add_all([w.s1, w.s2])
    await db.flush()
    await offer_skill(db, w.p.id, w.s1.id)
    await offer_skill(db, w.q.id, w.s1.id)
    await offer_skill(db, w.q.id, w.s2.id)
    w.trigger = await _block(
        db, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.SCHEDULED, name="trig"
    )
    w.delivery = await _block(db, AutomationBlockKind.DELIVERY, "chat", name="deliv")
    w.b0 = await _block(
        db,
        AutomationBlockKind.ACTION,
        AutomationBlockSubtype.AI_STEP,
        name="free",
        source="free_prompt",
        config={"prompt_template": "Do the free thing."},
    )
    w.b1 = await _block(
        db,
        AutomationBlockKind.ACTION,
        AutomationBlockSubtype.AI_STEP,
        name="one",
        source="library_skill",
        skill_id=w.s1.id,
        config={"prompt_template": "Use skill one."},
    )
    w.b2 = await _block(
        db,
        AutomationBlockKind.ACTION,
        AutomationBlockSubtype.AI_STEP,
        name="two",
        source="library_skill",
        skill_id=w.s2.id,
        config={"prompt_template": "Use skill two."},
    )
    return w


async def _create(client, w, *, persona_id=None, action=None, name="Mine"):
    return await client.post(
        "/api/automations",
        json={
            "display_name": name,
            "persona_id": str(persona_id or w.p.id),
            "trigger_block_id": str(w.trigger.id),
            "action_block_id": str((action or w.b0).id),
            "action_params": {},
            "schedule": {"interval_seconds": 3600},
            "delivery_block_id": str(w.delivery.id),
        },
    )


def _graph_body(detail: dict, extra_steps=(), rewire=None) -> dict:
    """A PUT /graph body from a GET detail, echoing personal_skill_id, plus
    *extra_steps* chained between the action step and the delivery."""
    steps = [
        {
            "id": s["id"],
            "block_id": s["block_id"],
            "personal_skill_id": s.get("personal_skill_id"),
            "role": s["role"],
            "position": s["position"],
            "params": s["params"],
            "output_key": s["output_key"],
            "container_step_id": s["container_step_id"],
        }
        for s in detail["steps"]
    ]
    edges = [
        {"from_step_id": e["from_step_id"], "to_step_id": e["to_step_id"], "outcome_key": None}
        for e in detail["edges"]
    ]
    if extra_steps:
        delivery = next(s for s in detail["steps"] if s["role"] == "delivery")
        action = next(s for s in detail["steps"] if s["role"] == "action")
        edges = [
            e
            for e in edges
            if not (e["from_step_id"] == action["id"] and e["to_step_id"] == delivery["id"])
        ]
        prev = action["id"]
        for i, extra in enumerate(extra_steps):
            steps.append(
                {
                    **extra,
                    "role": "action",
                    "position": 5 + i,
                    "output_key": None,
                    "container_step_id": None,
                }
            )
            edges.append({"from_step_id": prev, "to_step_id": extra["id"], "outcome_key": None})
            prev = extra["id"]
        edges.append({"from_step_id": prev, "to_step_id": delivery["id"], "outcome_key": None})
    return {"steps": steps, "edges": edges, "paths": [], "version": detail["updated_at"]}


def _personal_step(skill_id, *, prompt="Run my skill"):
    return {
        "id": str(uuid.uuid4()),
        "block_id": str(PERSONAL_SKILL_BLOCK_ID),
        "personal_skill_id": str(skill_id),
        "params": {"prompt": prompt},
    }


# ---------------------------------------------------------------------------
# Create — a usable persona, fixed for good
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_takes_a_connected_usable_persona_and_reports_it(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        resp = await _create(client, w)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["persona_id"] == str(w.p.id)
    assert body["persona_name"] == w.p.name
    assert body["persona_reachable"] is True
    row = (
        await db.execute(select(Automation).where(Automation.id == uuid.UUID(body["id"])))
    ).scalar_one()
    assert row.persona_id == w.p.id


@pytest.mark.asyncio
async def test_create_refuses_a_persona_the_caller_cannot_use(db):
    w = await _world(db)
    model = await _model(db, "m2")
    stranger = await _persona(db, model.id, "Stranger", 30)  # never connected
    disabled = await _persona(db, model.id, "Off", 31)
    await connect(db, w.owner.id, disabled.id)
    disabled.enabled = False
    await db.flush()
    async with _client(w.owner) as client:
        for persona_id in (stranger.id, disabled.id, uuid.uuid4()):
            resp = await _create(client, w, persona_id=persona_id)
            assert resp.status_code == 400, resp.text
            # nothing about the persona is revealed
            assert stranger.name not in resp.text and disabled.name not in resp.text
        missing = await client.post(
            "/api/automations",
            json={
                "display_name": "x",
                "trigger_block_id": str(w.trigger.id),
                "action_block_id": str(w.b0.id),
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(w.delivery.id),
            },
        )
    assert missing.status_code == 422


@pytest.mark.asyncio
async def test_create_refuses_an_action_block_whose_skill_the_persona_does_not_offer(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        refused = await _create(client, w, action=w.b2)  # S2: only Q offers it
        offered = await _create(client, w, action=w.b1)  # S1: P offers it
    assert refused.status_code == 400
    assert offered.status_code == 201, offered.text


@pytest.mark.asyncio
async def test_the_persona_is_immutable_on_patch_and_graph_save(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        patched = await client.patch(
            f"/api/automations/{detail['id']}",
            json={"display_name": "Renamed", "persona_id": str(w.q.id)},
        )
        assert patched.status_code == 200
        assert patched.json()["persona_id"] == str(w.p.id)
        body = _graph_body(patched.json())
        body["persona_id"] = str(w.q.id)
        saved = await client.put(f"/api/automations/{detail['id']}/graph", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["persona_id"] == str(w.p.id)
    row = (
        await db.execute(select(Automation).where(Automation.id == uuid.UUID(detail["id"])))
    ).scalar_one()
    await db.refresh(row)
    assert row.persona_id == w.p.id


# ---------------------------------------------------------------------------
# The builder — scoped to the persona
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_catalogue_is_scoped_to_the_automations_persona(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        scoped = await client.get(
            "/api/automations/blocks", params={"kind": "action", "automation_id": detail["id"]}
        )
        wide = await client.get("/api/automations/blocks", params={"kind": "action"})
        unknown = await client.get(
            "/api/automations/blocks",
            params={"kind": "action", "automation_id": str(uuid.uuid4())},
        )
    scoped_ids = {b["id"] for b in scoped.json()}
    assert str(w.b0.id) in scoped_ids and str(w.b1.id) in scoped_ids
    assert str(w.b2.id) not in scoped_ids  # S2: P does not offer it
    assert {str(w.b1.id), str(w.b2.id)} <= {b["id"] for b in wide.json()}  # unscoped: both
    assert unknown.status_code == 404
    # Another user's automation reads as not found as well.
    async with _client(w.other) as client:
        resp = await client.get(
            "/api/automations/blocks", params={"kind": "action", "automation_id": detail["id"]}
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_your_skills_lists_only_the_callers_enabled_personal_skills_on_the_persona(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Mine on P")
    await make_personal_skill(db, w.owner.id, w.q.id, display_name="Mine on Q")
    await make_personal_skill(db, w.owner.id, w.p.id, display_name="Off", enabled=False)
    await make_personal_skill(db, w.other.id, w.p.id, display_name="Someone else's on P")
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        resp = await client.get(f"/api/automations/{detail['id']}/personal-skills")
        # an ordinary block list never carries the generic system block
        blocks = await client.get("/api/automations/blocks", params={"kind": "action"})
    assert resp.status_code == 200
    assert [o["skill_id"] for o in resp.json()] == [str(mine.id)]
    assert resp.json()[0]["block_id"] == str(PERSONAL_SKILL_BLOCK_ID)
    assert resp.json()[0]["persona_id"] == str(w.p.id)
    assert str(PERSONAL_SKILL_BLOCK_ID) not in {b["id"] for b in blocks.json()}
    async with _client(w.other) as client:
        denied = await client.get(f"/api/automations/{detail['id']}/personal-skills")
    assert denied.status_code == 404


# ---------------------------------------------------------------------------
# Graph save / validate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_graph_save_accepts_a_personal_skill_step_and_hides_the_block_from_admins(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        resp = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_body(detail, [_personal_step(mine.id)]),
        )
    assert resp.status_code == 200, resp.text
    personal = [s for s in resp.json()["steps"] if s["personal_skill_id"] is not None]
    assert len(personal) == 1 and personal[0]["block_id"] == str(PERSONAL_SKILL_BLOCK_ID)
    assert personal[0]["personal_skill_deleted"] is False

    # No personal row anywhere in the admin block surface.
    from backend.services import automation_blocks as admin_blocks

    admin = make_actor(w.owner)
    listed = await admin_blocks.list_automation_blocks(admin)
    assert str(PERSONAL_SKILL_BLOCK_ID) not in {str(b.id) for b in listed}
    from backend.services.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await admin_blocks.get_automation_block(admin, PERSONAL_SKILL_BLOCK_ID)


@pytest.mark.asyncio
async def test_graph_save_refuses_a_skill_step_the_persona_does_not_offer(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        step = {
            "id": str(uuid.uuid4()),
            "block_id": str(w.b2.id),
            "personal_skill_id": None,
            "params": {},
        }
        resp = await client.put(
            f"/api/automations/{detail['id']}/graph", json=_graph_body(detail, [step])
        )
        validate = await client.post(
            f"/api/automations/{detail['id']}/graph/validate", json=_graph_body(detail, [step])
        )
    assert resp.status_code == 422
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "skill_not_offered_by_persona" in codes
    assert w.p.name in resp.text and w.s2.display_name not in resp.text
    assert "skill_not_offered_by_persona" in {i["code"] for i in validate.json()["issues"]}


@pytest.mark.asyncio
async def test_graph_save_refuses_personal_skills_that_are_not_the_callers_own_or_not_homed_here(
    db,
):
    w = await _world(db)
    elsewhere = await make_personal_skill(db, w.owner.id, w.q.id)
    theirs = await make_personal_skill(db, w.other.id, w.p.id)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        for skill_id in (elsewhere.id, theirs.id, uuid.uuid4()):
            resp = await client.put(
                f"/api/automations/{detail['id']}/graph",
                json=_graph_body(detail, [_personal_step(skill_id)]),
            )
            assert resp.status_code == 422, resp.text
            assert {i["code"] for i in resp.json()["detail"]} == {"personal_skill_not_found"}
        # A shared block carrying a personal_skill_id is refused too.
        mine = await make_personal_skill(db, w.owner.id, w.p.id)
        bad = {**_personal_step(mine.id), "block_id": str(w.b0.id)}
        resp = await client.put(
            f"/api/automations/{detail['id']}/graph", json=_graph_body(detail, [bad])
        )
        assert resp.status_code == 422


@pytest.mark.asyncio
async def test_a_step_whose_skill_the_persona_stopped_offering_is_reported(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w, action=w.b1)).json()
        ok = await client.post(
            f"/api/automations/{detail['id']}/graph/validate", json=_graph_body(detail)
        )
        assert ok.json()["issues"] == []
        from sqlalchemy import delete

        from backend.db.models.personas import PersonaSkill

        await db.execute(
            delete(PersonaSkill).where(
                PersonaSkill.persona_id == w.p.id, PersonaSkill.skill_id == w.s1.id
            )
        )
        await db.flush()
        marked = await client.post(
            f"/api/automations/{detail['id']}/graph/validate", json=_graph_body(detail)
        )
    issues = marked.json()["issues"]
    assert [i["code"] for i in issues] == ["skill_not_offered_by_persona"]
    action = next(s for s in detail["steps"] if s["role"] == "action")
    assert issues[0]["step_id"] == action["id"]


@pytest.mark.asyncio
async def test_an_admin_blueprint_graph_cannot_carry_a_personal_skill(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    await ensure_personal_skill_block(db)
    from backend.schemas.automations import AutomationGraphSave, GraphStepIn
    from backend.services.automation_graph import _compute_full_graph_issues

    step = GraphStepIn(
        id=uuid.uuid4(),
        block_id=PERSONAL_SKILL_BLOCK_ID,
        personal_skill_id=mine.id,
        role="action",
        params={"prompt": "x"},
    )
    body = AutomationGraphSave(steps=[step], edges=[], paths=[], version="2026-01-01T00:00:00Z")
    block = await db.get(AutomationBlock, PERSONAL_SKILL_BLOCK_ID)
    issues, _a, _b = await _compute_full_graph_issues(
        body, {}, {block.id: block}, uuid.uuid4(), None, db
    )
    assert "personal_skill_not_allowed" in {i.code for i in issues}


# ---------------------------------------------------------------------------
# Dormant — the owner cannot reach the persona
# ---------------------------------------------------------------------------


async def _disconnect(db, user, persona):
    from sqlalchemy import delete

    await db.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user.id, UserPersona.persona_id == persona.id
        )
    )
    await db.flush()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["disconnect", "disable"])
async def test_an_unreachable_persona_makes_the_automation_dormant(db, how):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        if how == "disconnect":
            await _disconnect(db, w.owner, w.p)
        else:
            w.p.enabled = False
            await db.flush()
        got = (await client.get(f"/api/automations/{detail['id']}")).json()
        listed = (await client.get("/api/automations")).json()
        personas = (await client.get("/api/personas")).json()
        run = await client.post(f"/api/automations/{detail['id']}/run", json={})
        # disable then enable: refused while dormant
        await client.patch(f"/api/automations/{detail['id']}", json={"enabled": False})
        enable = await client.patch(f"/api/automations/{detail['id']}", json={"enabled": True})
    assert got["persona_reachable"] is False and got["persona_name"] == w.p.name
    assert [a["persona_reachable"] for a in listed] == [False]
    # not on any persona card (the card is not shown / does not list it)
    assert all(not p["automations"] for p in personas)
    for refused in (run, enable):
        assert refused.status_code == 409, refused.text
        assert w.p.name in refused.text
        assert w.s1.display_name not in refused.text


@pytest.mark.asyncio
async def test_reconnecting_returns_the_automation_unchanged_and_resume_works(db):
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        row = (
            await db.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == uuid.UUID(detail["id"])
                )
            )
        ).scalar_one()
        row.status = AutomationStatus.ERROR  # what a refused run leaves behind
        await _disconnect(db, w.owner, w.p)
        refused = await client.post(f"/api/automations/{detail['id']}/resume")
        await connect(db, w.owner.id, w.p.id)
        resumed = await client.post(f"/api/automations/{detail['id']}/resume")
        card = (await client.get("/api/personas")).json()
    assert refused.status_code == 409 and w.p.name in refused.text
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "active" and resumed.json()["persona_reachable"] is True
    on_card = next(p for p in card if p["id"] == str(w.p.id))["automations"]
    assert [a["blueprint_id"] for a in on_card] == [detail["id"]]  # the Running list


# ---------------------------------------------------------------------------
# Persona delete cascades, with the admin count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_the_persona_deletes_its_employee_automations_and_the_count_shows(db):
    w = await _world(db)
    admin = await _user(db, role="admin")
    async with _client(w.owner) as client:
        mine = (await _create(client, w)).json()
        other_persona = (await _create(client, w, persona_id=w.q.id, name="Mine on Q")).json()
    async with _client(w.other) as client:
        theirs = (await _create(client, w)).json()

    listed = {p.id: p for p in await personas_svc.list_personas()}
    assert listed[w.p.id].employee_automation_count == 2
    assert listed[w.q.id].employee_automation_count == 1
    detail = await personas_svc.get_persona(w.p.id)
    assert detail.employee_automation_count == 2

    # A run row hangs off the instance: the cascade has to take it too.
    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == uuid.UUID(mine["id"])
            )
        )
    ).scalar_one()
    db.add(
        AutomationRun(
            instance_id=instance.id, trigger=AutomationTrigger.SCHEDULED, status="success"
        )
    )
    await db.flush()

    await personas_svc.delete_persona(make_actor(admin), w.p.id)

    gone = (
        (
            await db.execute(
                select(Automation.id).where(
                    Automation.id.in_([uuid.UUID(mine["id"]), uuid.UUID(theirs["id"])])
                )
            )
        )
        .scalars()
        .all()
    )
    assert gone == []
    assert (
        await db.execute(select(AutomationInstance).where(AutomationInstance.id == instance.id))
    ).first() is None
    assert (
        await db.execute(select(AutomationRun).where(AutomationRun.instance_id == instance.id))
    ).first() is None
    kept = await db.get(Automation, uuid.UUID(other_persona["id"]))
    assert kept is not None and kept.persona_id == w.q.id


# ---------------------------------------------------------------------------
# A deleted personal skill breaks its step and pauses the automation
# ---------------------------------------------------------------------------


async def _automation_with_personal_step(client, db, w, skill):
    detail = (await _create(client, w)).json()
    saved = await client.put(
        f"/api/automations/{detail['id']}/graph",
        json=_graph_body(detail, [_personal_step(skill.id)]),
    )
    assert saved.status_code == 200, saved.text
    return saved.json()


@pytest.mark.asyncio
async def test_deleting_a_personal_skill_marks_the_step_broken_and_pauses_the_automation(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Quarterly report skill")
    async with _client(w.owner) as client:
        detail = await _automation_with_personal_step(client, db, w, mine)
        skills = (await client.get("/api/skills")).json()
        entry = next(s for s in skills if s["id"] == str(mine.id))
        assert entry["automation_count"] == 1  # "Used by 1 of your automations"

        await personal_skills_svc.delete_personal_skill(w.owner.id, mine.id)

        got = (await client.get(f"/api/automations/{detail['id']}")).json()
        broken = [s for s in got["steps"] if s["personal_skill_deleted"]]
        assert len(broken) == 1 and broken[0]["personal_skill_id"] is None
        assert got["broken_steps"] is True
        assert got["status"] == "error" and "deleted" in got["last_error"]
        assert mine.display_name not in got["last_error"]  # the skill is never named
        # Every route back to running is refused until the step is fixed.
        resume = await client.post(f"/api/automations/{detail['id']}/resume")
        run = await client.post(f"/api/automations/{detail['id']}/run", json={})
        assert resume.status_code == 409 and "deleted" in resume.text
        assert run.status_code == 409 and "deleted" in run.text
        # Graph validate says so on the step.
        marked = await client.post(
            f"/api/automations/{detail['id']}/graph/validate", json=_graph_body(got)
        )
        assert [i["code"] for i in marked.json()["issues"]] == ["personal_skill_deleted"]
        assert marked.json()["issues"][0]["message"] == (
            "This skill was deleted. Replace or remove this step."
        )
        # Removing the broken step fixes it: save without it, then resume.
        fixed_body = _graph_body(got)
        broken_id = broken[0]["id"]
        fixed_body["steps"] = [s for s in fixed_body["steps"] if s["id"] != broken_id]
        fixed_body["edges"] = [
            {"from_step_id": e["from_step_id"], "to_step_id": e["to_step_id"], "outcome_key": None}
            for e in got["edges"]
            if broken_id not in (e["from_step_id"], e["to_step_id"])
        ]
        action = next(s for s in got["steps"] if s["role"] == "action" and s["id"] != broken_id)
        delivery = next(s for s in got["steps"] if s["role"] == "delivery")
        fixed_body["edges"].append(
            {"from_step_id": action["id"], "to_step_id": delivery["id"], "outcome_key": None}
        )
        saved = await client.put(f"/api/automations/{detail['id']}/graph", json=fixed_body)
        assert saved.status_code == 200, saved.text
        resumed = await client.post(f"/api/automations/{detail['id']}/resume")
        assert resumed.status_code == 200, resumed.text


@pytest.mark.asyncio
async def test_other_users_never_see_a_personal_skill_automation_count(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    async with _client(w.owner) as client:
        await _automation_with_personal_step(client, db, w, mine)
    async with _client(w.other) as client:
        skills = (await client.get("/api/skills")).json()
    assert str(mine.id) not in {s["id"] for s in skills}


# ---------------------------------------------------------------------------
# Runtime — run_graph, committed sessions
# ---------------------------------------------------------------------------


async def _runtime_world(s, *, step_kind: str, skill_tool: bool = False):
    """Owner connected to an OLDER persona P0 (the first in picker order)
    and to P1; the automation belongs to P1. *step_kind*: ``free`` (a
    free_prompt step), ``library`` (a library_skill step on a skill P1
    offers) or ``personal`` (a personal skill homed on P1)."""
    sup, model0, model1 = await _model(s, "sup"), await _model(s, "m0"), await _model(s, "m1")
    await _set_supervisor(s, sup.id)
    owner = await _user(s)
    p0 = await _persona(s, model0.id, "P0", 0)
    p1 = await _persona(s, model1.id, "P1", 10)
    await connect(s, owner.id, p0.id)
    await connect(s, owner.id, p1.id)
    skill = Skill(name=f"sk-{uuid.uuid4().hex[:6]}", display_name="Secret Skill Name", enabled=True)
    s.add(skill)
    await s.flush()
    block_kwargs = {}
    personal_skill_id = None
    skill_server_id = None
    if step_kind == "library":
        await offer_skill(s, p1.id, skill.id)
        action = await _block(
            s,
            AutomationBlockKind.ACTION,
            AutomationBlockSubtype.AI_STEP,
            name="lib",
            source="library_skill",
            skill_id=skill.id,
            config={"prompt_template": "Use the skill."},
        )
    elif step_kind == "personal":
        skill.owner_user_id, skill.owner_persona_id = owner.id, p1.id
        await s.flush()
        if skill_tool:
            # a MUTATING declared tool: the read-only ceiling would refuse it
            server = await _server(s, {"t_skill": False})
            s.add(
                SkillTool(
                    skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t_skill", mutating=True
                )
            )
            await s.flush()
            await attach_server(s, p1.id, server.id, ["t_skill"])  # taught on P1
            skill_server_id = server.id
        await ensure_personal_skill_block(s)
        action = await s.get(AutomationBlock, PERSONAL_SKILL_BLOCK_ID)
        personal_skill_id = skill.id
        block_kwargs = {"params": {"prompt": "Run my own skill"}}
    else:
        action = await _block(
            s,
            AutomationBlockKind.ACTION,
            AutomationBlockSubtype.AI_STEP,
            name="free",
            source="free_prompt",
            config={"prompt_template": "Do the free thing."},
        )
    automation = Automation(user_id=owner.id, persona_id=p1.id, display_name="Mine")
    s.add(automation)
    await s.flush()
    trigger_block = await _block(
        s, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.SCHEDULED, name="t"
    )
    delivery_block = await _block(s, AutomationBlockKind.DELIVERY, "chat", name="d")
    trigger = AutomationStep(
        automation_id=automation.id, block_id=trigger_block.id, role=StepRole.TRIGGER, position=0
    )
    ai = AutomationStep(
        automation_id=automation.id,
        block_id=action.id,
        role=StepRole.ACTION,
        position=1,
        personal_skill_id=personal_skill_id,
        **block_kwargs,
    )
    delivery = AutomationStep(
        automation_id=automation.id, block_id=delivery_block.id, role=StepRole.DELIVERY, position=2
    )
    s.add_all([trigger, ai, delivery])
    await s.flush()
    from backend.db.models.automations import AutomationEdge

    s.add_all(
        [
            AutomationEdge(automation_id=automation.id, from_step_id=trigger.id, to_step_id=ai.id),
            AutomationEdge(automation_id=automation.id, from_step_id=ai.id, to_step_id=delivery.id),
        ]
    )
    instance = await _instance(s, automation, owner)
    await s.commit()
    return {
        "sup": sup.id,
        "m0": model0.id,
        "m1": model1.id,
        "owner": owner.id,
        "p0": p0.id,
        "p1": p1.id,
        "p1_name": p1.name,
        "skill": skill.id,
        "skill_name": skill.name,
        "server": skill_server_id,
        "skill_display": skill.display_name,
        "automation": automation.id,
        "instance": instance.id,
        "trigger": trigger.id,
        "ai": ai.id,
    }


async def _run(session_factory, ids, models, mcp_calls=None):
    async with session_factory() as s:
        automation = await s.get(Automation, ids["automation"])
        instance = await s.get(AutomationInstance, ids["instance"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        p1, p2, p3 = _patched(models, mcp_calls if mcp_calls is not None else [])
        with p1, p2, p3:
            await run_graph(s, automation, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        run = (
            await s.execute(
                select(AutomationRun).where(AutomationRun.instance_id == ids["instance"])
            )
        ).scalar_one()
        await s.refresh(instance)
    return run, instance


def _models(ids) -> _Models:
    models = _Models()
    models.supervisor(ids["sup"])
    models.persona(ids["m0"], "P0", None)
    models.persona(ids["m1"], "P1", None)
    return models


@pytest.mark.asyncio
@pytest.mark.parametrize("step_kind", ["free", "library", "personal"])
async def test_every_ai_step_runs_as_the_automations_persona(session_factory, step_kind):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind=step_kind)
    models = _models(ids)
    run, instance = await _run(session_factory, ids, models)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    # P1's model answered — not the owner's older persona P0, not the Supervisor.
    assert models.calls == ["P1"]
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_the_delivery_thread_is_pinned_to_the_automations_persona(session_factory):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="free")
    run, instance = await _run(session_factory, ids, _models(ids))
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    async with session_factory() as s:
        threads = (
            (await s.execute(select(Conversation.id).where(Conversation.user_id == ids["owner"])))
            .scalars()
            .all()
        )
        delivery_threads = [t for t in threads if t != instance.conversation_id]
        assert len(delivery_threads) == 1
        pinned = (
            (
                await s.execute(
                    select(ConversationPersona.persona_id).where(
                        ConversationPersona.conversation_id == delivery_threads[0]
                    )
                )
            )
            .scalars()
            .all()
        )
    # P0 is older (first in picker order) — the pin is the automation's own P1.
    assert pinned == [ids["p1"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["disconnect", "disable"])
async def test_a_dormant_automation_is_refused_at_start_naming_the_persona_only(
    session_factory, how
):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal")
        if how == "disconnect":
            await _disconnect_by_id(s, ids["owner"], ids["p1"])
        else:
            from backend.db.models.personas import Persona

            (await s.get(Persona, ids["p1"])).enabled = False
        await s.commit()
    models = _models(ids)
    run, instance = await _run(session_factory, ids, models)
    assert models.calls == []  # refused before any model call
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert instance.status == AutomationStatus.ERROR
    assert f"can't reach the persona {ids['p1_name']!r}" in instance.last_error
    assert ids["skill_display"] not in instance.last_error  # never the skill


async def _disconnect_by_id(s, user_id, persona_id):
    from sqlalchemy import delete

    await s.execute(
        delete(UserPersona).where(
            UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
        )
    )


@pytest.mark.asyncio
async def test_resume_after_reconnect_runs_again(session_factory):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="free")
        await _disconnect_by_id(s, ids["owner"], ids["p1"])
        await s.commit()
    run, instance = await _run(session_factory, ids, _models(ids))
    assert instance.status == AutomationStatus.ERROR
    async with session_factory() as s:
        await connect(s, ids["owner"], ids["p1"])
        await s.commit()
    out = await automations_svc.resume_automation(ids["owner"], ids["automation"])
    assert out.status == "active"


@pytest.mark.asyncio
async def test_a_persona_that_stopped_offering_a_steps_skill_refuses_the_run_naming_the_persona(
    session_factory,
):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="library")
        from sqlalchemy import delete

        from backend.db.models.personas import PersonaSkill

        await s.execute(delete(PersonaSkill).where(PersonaSkill.persona_id == ids["p1"]))
        await s.commit()
    models = _models(ids)
    run, instance = await _run(session_factory, ids, models)
    assert models.calls == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert ids["p1_name"] in instance.last_error
    assert ids["skill_display"] not in instance.last_error


@pytest.mark.asyncio
async def test_a_run_over_a_broken_step_is_refused_and_says_to_fix_the_step(session_factory):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal")
        await s.execute(
            Skill.__table__.delete().where(Skill.id == ids["skill"])
        )  # the DB marks the step broken as the skill goes
        await s.commit()
    models = _models(ids)
    run, instance = await _run(session_factory, ids, models)
    async with session_factory() as s:
        step = await s.get(AutomationStep, ids["ai"])
        assert step.personal_skill_deleted is True and step.personal_skill_id is None
    assert models.calls == []
    assert run.status == AutomationRunStatus.RBAC_DENIED
    assert "deleted" in instance.last_error and "replace or remove" in instance.last_error


# ---------------------------------------------------------------------------
# DB guards (defence in depth)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_database_refuses_a_personal_step_on_someone_elses_skill(db):
    from sqlalchemy.exc import DBAPIError

    w = await _world(db)
    theirs = await make_personal_skill(db, w.other.id, w.p.id)
    await ensure_personal_skill_block(db)
    automation = Automation(user_id=w.owner.id, persona_id=w.p.id, display_name="x")
    db.add(automation)
    await db.flush()
    async with db.begin_nested():
        db.add(
            AutomationStep(
                automation_id=automation.id,
                block_id=PERSONAL_SKILL_BLOCK_ID,
                personal_skill_id=theirs.id,
                role=StepRole.ACTION,
                position=0,
            )
        )
        with pytest.raises(DBAPIError, match="personal skill step"):
            await db.flush()


@pytest.mark.asyncio
async def test_the_database_requires_a_persona_exactly_for_an_owned_automation(db):
    """Raw SQL: the conftest ORM default would fill a missing persona in."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    w = await _world(db)
    cases = [
        {"u": w.owner.id, "p": None},  # an owner without a persona
        {"u": None, "p": w.p.id},  # a persona on an admin blueprint
    ]
    for params in cases:
        with pytest.raises(IntegrityError, match="ck_automations_persona_owner"):
            async with db.begin_nested():
                await db.execute(
                    text(
                        "INSERT INTO automations (id, user_id, persona_id, display_name) "
                        "VALUES (gen_random_uuid(), :u, :p, 'bad')"
                    ),
                    params,
                )


@pytest.mark.asyncio
async def test_deleting_the_owner_deletes_their_automations_without_tripping_the_restrict(db):
    """The instance RESTRICT must not stop the user delete cascade
    (``trg_automations_delete_own_instances``)."""
    from sqlalchemy import text

    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
    await db.execute(text("DELETE FROM users WHERE id = :u"), {"u": w.owner.id})
    assert (
        await db.execute(select(Automation.id).where(Automation.id == uuid.UUID(detail["id"])))
    ).first() is None


# ---------------------------------------------------------------------------
# Opt-in default persona, personal-skill blocks, stored-step issues
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_default_persona_without_the_opt_in_marker(db):
    """This module does NOT carry ``default_own_automation_persona``, so
    production code (or a test) creating an owned Automation with no persona
    fails instead of being papered over."""
    from sqlalchemy.exc import IntegrityError

    w = await _world(db)
    with pytest.raises(IntegrityError, match="ck_automations_persona_owner"):
        async with db.begin_nested():
            db.add(Automation(user_id=w.owner.id, display_name="no persona"))
            await db.flush()


@pytest.mark.asyncio
async def test_a_personal_skill_block_cannot_be_authored_by_an_admin(db):
    """``source='personal_skill'`` belongs to the one generic system
    block — refused on create and PATCH (schema layer), and by a DB CHECK."""
    from pydantic import ValidationError as PydanticValidationError
    from sqlalchemy.exc import IntegrityError

    from backend.schemas.automations import BlockCreate, BlockUpdate
    from backend.services import automation_blocks as admin_blocks
    from backend.services.errors import ValidationError

    w = await _world(db)
    with pytest.raises(PydanticValidationError):
        BlockCreate(
            kind="action",
            subtype="ai_step",
            display_name="sneaky",
            source="personal_skill",
        )
    with pytest.raises(PydanticValidationError):
        BlockUpdate(source="personal_skill")
    with pytest.raises(PydanticValidationError):  # nor the unrestricted level
        BlockUpdate(max_autonomy="unrestricted")
    # PATCH of an existing ai_step block to that source via the service.
    with pytest.raises((ValidationError, PydanticValidationError)):
        await admin_blocks.update_automation_block(
            make_actor(w.owner), w.b0.id, BlockUpdate.model_construct(source="personal_skill")
        )
    with pytest.raises(IntegrityError, match="personal_skill_source"):
        async with db.begin_nested():
            db.add(
                AutomationBlock(
                    kind="action",
                    subtype="ai_step",
                    display_name="sneaky",
                    source="personal_skill",
                    config={},
                    parameter_schema={},
                    caps={},
                )
            )
            await db.flush()


@pytest.mark.asyncio
async def test_resaving_without_personal_skill_id_on_a_stored_step_is_unchanged(db):
    """An omitted ``personal_skill_id`` is "unchanged"; only an explicit
    different value is a change."""
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    other = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Other")
    async with _client(w.owner) as client:
        detail = await _automation_with_personal_step(client, db, w, mine)
        body = _graph_body(detail)
        for step in body["steps"]:
            step.pop("personal_skill_id")
        omitted = await client.put(f"/api/automations/{detail['id']}/graph", json=body)
        assert omitted.status_code == 200, omitted.text
        body = _graph_body(omitted.json())
        personal = next(s for s in body["steps"] if s["personal_skill_id"])
        personal["personal_skill_id"] = str(other.id)
        changed = await client.put(f"/api/automations/{detail['id']}/graph", json=body)
    assert changed.status_code == 422
    assert "personal_skill_id_changed" in {i["code"] for i in changed.json()["detail"]}


@pytest.mark.asyncio
async def test_stored_step_issues_are_validate_only_and_do_not_block_an_unrelated_save(db):
    """A stored step the persona stopped offering / whose personal skill
    was deleted is reported by VALIDATE but an unrelated edit still saves;
    a NEW step on the same skill is refused."""
    from sqlalchemy import delete

    from backend.db.models.personas import PersonaSkill

    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    async with _client(w.owner) as client:
        detail = (await _create(client, w, action=w.b1)).json()
        saved = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_body(detail, [_personal_step(mine.id)]),
        )
        detail = saved.json()
        await db.execute(
            delete(PersonaSkill).where(
                PersonaSkill.persona_id == w.p.id, PersonaSkill.skill_id == w.s1.id
            )
        )
        await db.flush()
        await personal_skills_svc.delete_personal_skill(w.owner.id, mine.id)
        detail = (await client.get(f"/api/automations/{detail['id']}")).json()
        body = _graph_body(detail)
        validated = await client.post(f"/api/automations/{detail['id']}/graph/validate", json=body)
        assert {i["code"] for i in validated.json()["issues"]} == {
            "skill_not_offered_by_persona",
            "personal_skill_deleted",
        }
        for step in body["steps"]:
            if step["role"] == "trigger":
                step["params"] = {"interval_seconds": 7200}
        unrelated = await client.put(f"/api/automations/{detail['id']}/graph", json=body)
        assert unrelated.status_code == 200, unrelated.text
        # ... but a NEW step on that skill is still refused.
        new_step = {
            "id": str(uuid.uuid4()),
            "block_id": str(w.b1.id),
            "personal_skill_id": None,
            "params": {},
        }
        refused = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_body(unrelated.json(), [new_step]),
        )
        assert refused.status_code == 422
        assert "skill_not_offered_by_persona" in {i["code"] for i in refused.json()["detail"]}


@pytest.mark.asyncio
async def test_scoped_catalogue_requires_an_enabled_skill(db):
    """A block whose (offered) skill is disabled is not listed."""
    w = await _world(db)
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        before = await client.get(
            "/api/automations/blocks", params={"kind": "action", "automation_id": detail["id"]}
        )
        w.s1.enabled = False
        await db.flush()
        after = await client.get(
            "/api/automations/blocks", params={"kind": "action", "automation_id": detail["id"]}
        )
    assert str(w.b1.id) in {b["id"] for b in before.json()}
    assert str(w.b1.id) not in {b["id"] for b in after.json()}
    assert str(w.b0.id) in {b["id"] for b in after.json()}


@pytest.mark.asyncio
async def test_catalogue_can_be_scoped_to_a_persona_before_the_automation_exists(db):
    """``?persona_id=`` for the create flow."""
    w = await _world(db)
    model = await _model(db, "m3")
    stranger = await _persona(db, model.id, "Stranger", 40)
    async with _client(w.owner) as client:
        scoped = await client.get(
            "/api/automations/blocks", params={"kind": "action", "persona_id": str(w.p.id)}
        )
        unconnected = await client.get(
            "/api/automations/blocks", params={"kind": "action", "persona_id": str(stranger.id)}
        )
        both = await client.get(
            "/api/automations/blocks",
            params={
                "kind": "action",
                "persona_id": str(w.p.id),
                "automation_id": str(uuid.uuid4()),
            },
        )
    ids = {b["id"] for b in scoped.json()}
    assert str(w.b1.id) in ids and str(w.b0.id) in ids and str(w.b2.id) not in ids
    assert unconnected.status_code == 404
    assert both.status_code == 422


@pytest.mark.asyncio
async def test_deleting_the_owner_with_a_personal_skill_step_in_one_transaction(db):
    """The user delete cascades the skill and the automation together;
    the skill-delete trigger must not trip over steps that are going too."""
    from sqlalchemy import text

    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    async with _client(w.owner) as client:
        detail = await _automation_with_personal_step(client, db, w, mine)
    await db.execute(text("DELETE FROM users WHERE id = :u"), {"u": w.owner.id})
    assert (
        await db.execute(select(Automation.id).where(Automation.id == uuid.UUID(detail["id"])))
    ).first() is None
    assert (await db.execute(select(Skill.id).where(Skill.id == mine.id))).first() is None


# ---------------------------------------------------------------------------
# A personal-skill step follows chat's write rules (maintainer, 2026-10-20)
# ---------------------------------------------------------------------------


async def _approve_skill_tool(ids) -> None:
    """The owner approved the skill's tool for the personal step: a
    tool that would ask runs in an unattended step only with this."""
    from backend.schemas.automations import StepToolApprovalsIn, StepToolRef
    from backend.services.automation_tool_approvals import set_step_tool_approvals

    await set_step_tool_approvals(
        ids["owner"],
        ids["automation"],
        ids["ai"],
        StepToolApprovalsIn(tools=[StepToolRef(mcp_server_id=ids["server"], mcp_tool="t_skill")]),
    )


@pytest.mark.asyncio
async def test_a_personal_skill_step_may_run_a_mutating_tool(session_factory):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal", skill_tool=True)
    await _approve_skill_tool(ids)
    models = _models(ids)
    models.persona(ids["m1"], "P1", ids["skill_name"])  # the model calls the skill's tool
    mcp_calls: list[str] = []
    run, instance = await _run(session_factory, ids, models, mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_skill"]  # not refused by the read-only ceiling
    assert models.offered["P1"][0] == [ids["skill_name"]]


@pytest.mark.asyncio
async def test_the_owners_security_profile_still_refuses_a_personal_skills_tool(session_factory):
    from backend.tests.fixtures.security_profiles import assign_profile

    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal", skill_tool=True)
        await assign_profile(s, ids["owner"], tools={(ids["server"], "t_skill"): "deny"})
        await s.commit()
    models = _models(ids)  # no first_call: the denied tool is never offered
    mcp_calls: list[str] = []
    run, _instance = await _run(session_factory, ids, models, mcp_calls)
    assert mcp_calls == []
    assert models.offered["P1"][0] == []  # never offered to the model


@pytest.mark.asyncio
async def test_a_later_free_prompt_step_keeps_the_read_only_ceiling_after_a_personal_step(
    session_factory,
):
    """The personal block's level must not leak into the run's ceiling: the
    FIRST action step is a personal one (its mutating skill tool runs), the
    NEXT is a free_prompt step whose persona attaches a mutating tool — that
    call is refused by the read-only ceiling before dispatch."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from backend.db.models.automations import AutomationEdge

    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal", skill_tool=True)
        # P1 also attaches a MUTATING tool of its own (not the skill's).
        server2 = await _server(s, {"t_persona": False})
        await attach_server(s, ids["p1"], server2.id, ["t_persona"])
        free = await _block(
            s,
            AutomationBlockKind.ACTION,
            AutomationBlockSubtype.AI_STEP,
            name="free2",
            source="free_prompt",
            config={"prompt_template": "Do the free thing."},
        )
        steps = (
            (
                await s.execute(
                    select(AutomationStep).where(AutomationStep.automation_id == ids["automation"])
                )
            )
            .scalars()
            .all()
        )
        delivery = next(st for st in steps if st.role == StepRole.DELIVERY)
        delivery.position = 3
        free_step = AutomationStep(
            automation_id=ids["automation"], block_id=free.id, role=StepRole.ACTION, position=2
        )
        s.add(free_step)
        await s.flush()
        await s.execute(
            AutomationEdge.__table__.delete().where(
                AutomationEdge.automation_id == ids["automation"],
                AutomationEdge.to_step_id == delivery.id,
            )
        )
        s.add_all(
            [
                AutomationEdge(
                    automation_id=ids["automation"], from_step_id=ids["ai"], to_step_id=free_step.id
                ),
                AutomationEdge(
                    automation_id=ids["automation"],
                    from_step_id=free_step.id,
                    to_step_id=delivery.id,
                ),
            ]
        )
        await s.commit()
    await _approve_skill_tool(ids)

    models = _models(ids)

    def p1_model(messages, info):
        offered = sorted(t.name for t in info.function_tools)
        models.offered.setdefault("P1", []).append(offered)
        returned = any(
            type(part).__name__ == "ToolReturnPart"
            for m in messages
            for part in getattr(m, "parts", [])
        )
        if not returned:
            # the personal step offers the skill's tool; the free step does not
            name = ids["skill_name"] if ids["skill_name"] in offered else "t_persona"
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args={})])
        from pydantic_ai.messages import TextPart

        return ModelResponse(parts=[TextPart(content="P1 ANSWER")])

    models.by_id[ids["m1"]] = FunctionModel(p1_model)
    mcp_calls: list[str] = []
    await _run(session_factory, ids, models, mcp_calls)

    # The personal step's mutating skill tool ran; the free step's mutating
    # persona tool was refused before dispatch (read-only ceiling).
    assert mcp_calls == ["t_skill"]
    assert models.offered["P1"][0] == sorted([ids["skill_name"], "t_persona"])


@pytest.mark.asyncio
async def test_the_preview_lists_a_personal_skills_writing_tools_per_step(db):
    w = await _world(db)
    server = await _server(db, {"t_w": False, "t_r": True})
    skill = await make_personal_skill(db, w.owner.id, w.p.id)
    other = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Reader")
    db.add_all(
        [
            SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t_w", mutating=True),
            SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t_r", mutating=False),
            SkillTool(skill_id=other.id, mcp_server_id=server.id, mcp_tool="t_r", mutating=False),
        ]
    )
    await db.flush()
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        saved = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_body(detail, [_personal_step(skill.id), _personal_step(other.id)]),
        )
    assert saved.status_code == 200, saved.text
    previews = {
        s["personal_skill_id"]: s["blocked_write_tools"]
        for s in saved.json()["steps"]
        if s["personal_skill_id"]
    }
    assert previews[str(skill.id)] == [
        {
            "server": server.display_name,
            "tool": "t_w",
            "via": "skill",
            "persona_name": None,
            "mcp_server_id": str(server.id),
            "approval": "needs_approval",
        }
    ]
    assert previews[str(other.id)] == []


@pytest.mark.asyncio
async def test_the_preview_also_lists_the_personas_attached_writing_tools(db):
    """A personal step runs persona tools ∪ skill tools with no ceiling, so
    even a TOOL-LESS personal skill previews the persona's non-read-only
    attached tools (``via: persona``); a read-only attached tool does not."""
    w = await _world(db)
    server = await _server(db, {"t_attached_w": False, "t_attached_r": True})
    await attach_server(db, w.p.id, server.id, ["t_attached_w", "t_attached_r"])
    skill = await make_personal_skill(db, w.owner.id, w.p.id)  # declares nothing
    await db.flush()
    async with _client(w.owner) as client:
        detail = (await _create(client, w)).json()
        saved = await client.put(
            f"/api/automations/{detail['id']}/graph",
            json=_graph_body(detail, [_personal_step(skill.id)]),
        )
    assert saved.status_code == 200, saved.text
    (step,) = [s for s in saved.json()["steps"] if s["personal_skill_id"]]
    assert step["blocked_write_tools"] == [
        {
            "server": server.display_name,
            "tool": "t_attached_w",
            "via": "persona",
            "persona_name": w.p.name,
            "mcp_server_id": str(server.id),
            "approval": "needs_approval",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_failure", [True, False])
async def test_a_run_that_deletes_its_own_skill_keeps_the_pause(session_factory, earlier_failure):
    """The delete pauses the automation in its own session while
    the run holds a stale in-memory instance. The run's success path must
    not heal that pause back to ``active`` / clear its message."""
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal")
        inst = await s.get(AutomationInstance, ids["instance"])
        if earlier_failure:
            inst.status, inst.last_error = AutomationStatus.ERROR, "an earlier failure"
        await s.commit()

    async def deleting_executor(ctx, step, params, upstream):
        if step.role == StepRole.ACTION:
            await personal_skills_svc.delete_personal_skill(ids["owner"], ids["skill"])
        return "done"

    async with session_factory() as s:
        automation = await s.get(Automation, ids["automation"])
        instance = await s.get(AutomationInstance, ids["instance"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        await run_graph(
            s,
            automation,
            instance,
            trigger,
            trigger=AutomationTrigger.SCHEDULED,
            step_executor=deleting_executor,
        )
    async with session_factory() as s:
        fresh = await s.get(AutomationInstance, ids["instance"])
        assert fresh.status == AutomationStatus.ERROR
        assert fresh.last_error and fresh.last_error != "an earlier failure"
