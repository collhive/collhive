# ruff: noqa: F811 - the shared fixtures are imported by name
"""Write automations: an AI step of an ENABLER'S instance of an admin
blueprint may call a write tool once that enabler approved the tool for their own instance step.

Covered here: an unapproved write refused (trace and audit) and an approved one runs; one
enabler's approval never lets another enabler's instance write; an admin step edit clears every
enabler's approvals (one audit row per instance, an unchanged step keeps its own, publish clears
nothing); a persona detach and a skill edit clear them; the switch off, the security profile and
the tool view still apply; the approval services accept the caller's own instance only; the
"Needs tool approval" flag and the per-step previews; the admin's "Writes" badge data grouped
per persona; the Admin Assistant's graph save clears; the chat tools show an instance's tools.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.automations.graph_runner import run_graph
from backend.builtin_tools.base import BuiltinToolContext
from backend.db.constants import AutomationRunStatus, AutomationTrigger
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.governance import AdminAction
from backend.schemas.automations import StepToolApprovalsIn, StepToolRef
from backend.schemas.skills import SkillUpdate
from backend.services import automation_tool_approvals as approvals
from backend.services import skills as skills_svc
from backend.services.errors import NotFoundError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, offer_automation
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_automation_blueprints_admin_api import _make_app
from backend.tests.integration.test_automation_persona_runs import (  # noqa: F401 - fixtures
    _blueprint_graph,
    _instance,
    _model,
    _Models,
    _patched,
    _persona,
    _server,
    _set_supervisor,
    _user,
    db,
    session_factory,
)
from backend.tests.integration.test_own_automation_persona import _app
from backend.tests.integration.test_write_automations import (  # noqa: F401 - fixtures
    _denied,
    _restore_settings,
    _rows,
    _seen,
    _settings,
)


async def _world(session_factory, *, ask: str = "never", second_persona: bool = False):
    """An admin blueprint (trigger -> free-prompt AI step -> chat delivery) offered by persona
    P1, which attaches a write tool ``t_write`` and a read-only ``t_read``; two enablers A and B
    with an instance each, and C who connected to P1 but never enabled it. With
    *second_persona* the blueprint is also attached to P2 (attaching ``t_read`` only), newer
    than P1 in every picker."""
    await _settings(session_factory, ask=ask)
    async with session_factory() as s:
        sup, model = await _model(s, "sup"), await _model(s, "m1")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_write": False, "t_read": True})
        p1 = await _persona(s, model.id, "P1", 0)
        await attach_server(s, p1.id, server.id, ["t_write", "t_read"])
        users = {name: await _user(s) for name in ("a", "b", "c")}
        for u in users.values():
            await connect(s, u.id, p1.id)
        p2 = None
        if second_persona:
            p2 = await _persona(s, model.id, "P2", 10)
            await attach_server(s, p2.id, server.id, ["t_read"])
            for u in users.values():
                await connect(s, u.id, p2.id)
        blueprint, trigger, ai = await _blueprint_graph(s, skill_id=None)
        await offer_automation(s, p1.id, blueprint.id)
        if p2 is not None:
            await offer_automation(s, p2.id, blueprint.id)
        inst_a = await _instance(s, blueprint, users["a"])
        inst_b = await _instance(s, blueprint, users["b"])
        await s.commit()
        return {
            "sup": sup.id,
            "m1": model.id,
            "server": server.id,
            "p1": p1.id,
            "p1_name": p1.name,
            "p2": p2.id if p2 else None,
            "p2_name": p2.name if p2 else None,
            "blueprint": blueprint.id,
            "trigger": trigger.id,
            "ai": ai.id,
            "a": users["a"].id,
            "b": users["b"].id,
            "c": users["c"].id,
            "inst_a": inst_a.id,
            "inst_b": inst_b.id,
        }


def _calls(ids, tool: str) -> _Models:
    models = _Models()
    models.supervisor(ids["sup"])
    models.persona(ids["m1"], "P1", tool)
    return models


async def _run(session_factory, ids, who: str, models, mcp_calls: list[str]):
    async with session_factory() as s:
        blueprint = await s.get(Automation, ids["blueprint"])
        instance = await s.get(AutomationInstance, ids[f"inst_{who}"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        p1, p2, p3 = _patched(models, mcp_calls)
        with p1, p2, p3:
            await run_graph(s, blueprint, instance, trigger, trigger=AutomationTrigger.SCHEDULED)
        return (
            await s.execute(select(AutomationRun).where(AutomationRun.instance_id == instance.id))
        ).scalar_one()


async def _approve(ids, who: str, *tools: str) -> None:
    await approvals.set_step_tool_approvals(
        ids[who],
        ids["blueprint"],
        ids["ai"],
        StepToolApprovalsIn(
            tools=[StepToolRef(mcp_server_id=ids["server"], mcp_tool=t) for t in tools]
        ),
    )


async def _approved_of(session_factory, ids, who: str) -> set[str]:
    async with session_factory() as s:
        rows = (
            await s.execute(
                select(AutomationStepToolApproval.mcp_tool)
                .join(
                    AutomationInstanceStep,
                    AutomationInstanceStep.id == AutomationStepToolApproval.instance_step_id,
                )
                .where(AutomationInstanceStep.instance_id == ids[f"inst_{who}"])
            )
        ).scalars()
        return set(rows)


async def _cleared_audits(session_factory, ids, reason: str) -> list[dict]:
    await drain_pending_writes()
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.action_type == "automation_step_tools_approved"
                    )
                )
            )
            .scalars()
            .all()
        )
    return [
        r.confirmed_payload
        for r in rows
        if r.confirmed_payload.get("automation_id") == str(ids["blueprint"])
        and r.confirmed_payload.get("reason") == reason
    ]


def _graph_payload(ids, *, ai_params: dict | None = None, version=None) -> dict:
    return {
        "version": version,
        "steps": [
            {
                "id": str(ids["trigger"]),
                "block_id": str(ids["trigger_block"]),
                "role": "trigger",
                "position": 0,
                "params": {"interval_seconds": 3600},
            },
            {
                "id": str(ids["ai"]),
                "block_id": str(ids["ai_block"]),
                "role": "action",
                "position": 1,
                "params": ai_params or {},
            },
            {
                "id": str(ids["delivery"]),
                "block_id": str(ids["delivery_block"]),
                "role": "delivery",
                "position": 2,
                "params": {},
            },
        ],
        "edges": [
            {"from_step_id": str(ids["trigger"]), "to_step_id": str(ids["ai"])},
            {"from_step_id": str(ids["ai"]), "to_step_id": str(ids["delivery"])},
        ],
        "paths": [],
    }


async def _admin_save(session_factory, ids, *, ai_params: dict | None = None):
    """The admin saves the blueprint's graph over REST, the AI step's params as given (the
    trigger carries a schedule the save accepts); returns the response."""
    async with session_factory() as s:
        blueprint = await s.get(Automation, ids["blueprint"])
        steps = {
            st.role: st
            for st in (
                await s.execute(
                    select(AutomationStep).where(AutomationStep.automation_id == blueprint.id)
                )
            ).scalars()
        }
        ids = {
            **ids,
            "trigger_block": steps["trigger"].block_id,
            "ai_block": steps["action"].block_id,
            "delivery": steps["delivery"].id,
            "delivery_block": steps["delivery"].block_id,
        }
        admin = await _user(s, "admin")
        await s.commit()
        version = blueprint.updated_at.isoformat()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.put(
            f"/api/admin/automation-blueprints/{ids['blueprint']}/graph",
            json=_graph_payload(ids, ai_params=ai_params, version=version),
        )


# --- the write gate for an enabler's instance ---------------------------------------------


@pytest.mark.asyncio
async def test_a_blueprint_instance_write_is_refused_until_its_enabler_approves(session_factory):
    ids = await _world(session_factory)
    seen = await _seen(session_factory)
    mcp_calls: list[str] = []
    run = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == []  # never dispatched
    assert run.status == AutomationRunStatus.SUCCESS  # the run goes on, the call refused
    traces, steps = await _denied(session_factory, "t_write", seen)
    [trace] = traces
    assert trace["reason"] == "not_approved" and trace["ceiling"] == "unrestricted"
    [step] = steps
    assert "was not approved for this automation step" in step.response_summary

    await _approve(ids, "a", "t_write")
    seen = await _seen(session_factory)
    mcp_calls = []
    async with session_factory() as s:  # a fresh run row for the same instance
        await s.execute(
            AutomationRun.__table__.delete().where(AutomationRun.instance_id == ids["inst_a"])
        )
        await s.commit()
    run = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_write"]
    assert await _denied(session_factory, "t_write", seen) == ([], [])


@pytest.mark.asyncio
async def test_a_read_only_tool_needs_no_approval_on_a_blueprint_instance(session_factory):
    ids = await _world(session_factory)
    mcp_calls: list[str] = []
    run = await _run(session_factory, ids, "a", _calls(ids, "t_read"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_read"]


@pytest.mark.asyncio
async def test_one_enablers_approval_never_lets_another_enablers_instance_write(session_factory):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    # A's instance writes ...
    mcp_a: list[str] = []
    run_a = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_a)
    assert run_a.status == AutomationRunStatus.SUCCESS and mcp_a == ["t_write"]
    # ... B's, on the very same blueprint step, does not.
    seen = await _seen(session_factory)
    mcp_b: list[str] = []
    run_b = await _run(session_factory, ids, "b", _calls(ids, "t_write"), mcp_b)
    assert mcp_b == [] and run_b.status == AutomationRunStatus.SUCCESS
    traces, _steps = await _denied(session_factory, "t_write", seen)
    assert [t["reason"] for t in traces] == ["not_approved"]
    assert await _approved_of(session_factory, ids, "b") == set()


@pytest.mark.asyncio
async def test_an_approved_blueprint_write_is_still_refused_when_the_profile_denies_it(
    session_factory,
):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    async with session_factory() as s:
        await assign_profile(s, ids["a"], tools={(ids["server"], "t_write"): "deny"})
        await s.commit()
    mcp_calls: list[str] = []
    run = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_calls)
    # An approval never widens access: the denied tool is not even offered to the model.
    assert mcp_calls == [] and run.status == AutomationRunStatus.SUCCESS
    out = await approvals.step_tool_asks(ids["b"], ids["blueprint"], ids["ai"])
    assert [t.mcp_tool for t in out.tools] == ["t_write"]  # B, with no profile, still sees it
    out_a = await approvals.step_tool_asks(ids["a"], ids["blueprint"], ids["ai"])
    assert out_a.tools == []  # A's profile hides it from the dialog too


@pytest.mark.asyncio
async def test_the_switch_off_refuses_every_blueprint_write_even_an_approved_one(session_factory):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    await _settings(session_factory, writes=False)
    seen = await _seen(session_factory)
    mcp_calls: list[str] = []
    run = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == []
    # Read-only again, as: the ceiling refuses the write outright.
    assert run.status == AutomationRunStatus.AUTONOMY_DENIED
    traces, steps = await _denied(session_factory, "t_write", seen)
    assert [t["ceiling"] for t in traces] == ["read_only"] and len(steps) == 1
    out = await approvals.step_tool_asks(ids["a"], ids["blueprint"], ids["ai"])
    assert out.writes_allowed is False and out.needs_approval is False
    assert [t.approved for t in out.tools] == [True]  # kept, inert


@pytest.mark.asyncio
async def test_a_blueprint_write_that_also_asks_keeps_its_refusal(session_factory):
    ids = await _world(session_factory, ask="write_tools")
    mcp_calls: list[str] = []
    run = await _run(session_factory, ids, "a", _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == [] and run.status == AutomationRunStatus.SUCCESS
    from backend.db.models.governance import AgentTraceEvent

    traces = await _rows(
        session_factory, AgentTraceEvent, AgentTraceEvent.event_type == "tool_confirm"
    )
    assert "not_preapproved" in [t.payload["outcome"] for t in traces]


# --- who may approve ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_services_accept_the_callers_own_instance_only(session_factory):
    ids = await _world(session_factory)
    # C connected to the persona but never enabled the blueprint: no instance, so nothing to
    # read or approve - and never A's.
    with pytest.raises(NotFoundError):
        await approvals.step_tool_asks(ids["c"], ids["blueprint"], ids["ai"])
    with pytest.raises(NotFoundError):
        await _approve(ids, "c", "t_write")
    # A's own works; the approval lands on A's instance step only.
    await _approve(ids, "a", "t_write")
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}
    assert await _approved_of(session_factory, ids, "b") == set()
    out_b = await approvals.step_tool_asks(ids["b"], ids["blueprint"], ids["ai"])
    assert [(t.mcp_tool, t.approved) for t in out_b.tools] == [("t_write", False)]


@pytest.mark.asyncio
async def test_a_tool_the_step_cannot_call_is_refused_for_approval(session_factory):
    ids = await _world(session_factory)
    from backend.services.errors import ValidationError

    with pytest.raises(ValidationError):
        await _approve(ids, "a", "t_read")  # read-only: nothing to approve


# --- clearing -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_step_edit_clears_every_enablers_approvals_and_audits_each(session_factory):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    await _approve(ids, "b", "t_write")
    response = await _admin_save(session_factory, ids, ai_params={"note": "now different"})
    assert response.status_code == 200, response.text
    assert await _approved_of(session_factory, ids, "a") == set()
    assert await _approved_of(session_factory, ids, "b") == set()
    audits = await _cleared_audits(session_factory, ids, "blueprint_edited")
    assert len(audits) == 2  # one row per affected instance
    for payload in audits:
        [cleared] = payload["cleared"]
        assert cleared["step_id"] == str(ids["ai"])
        assert [t["tool"] for t in cleared["tools"]] == ["t_write"]
    # The enabler sees "Needs tool approval" again.
    out = await approvals.step_tool_asks(ids["a"], ids["blueprint"], ids["ai"])
    assert out.needs_approval is True
    async with session_factory() as s:
        blueprint = await s.get(Automation, ids["blueprint"])
        assert await approvals.needs_approval_for(s, ids["a"], blueprint) is True
        assert await approvals.needs_approval_for(s, ids["c"], blueprint) is False  # no instance


@pytest.mark.asyncio
async def test_an_admin_save_that_leaves_the_step_alone_keeps_the_approvals(session_factory):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    response = await _admin_save(session_factory, ids)  # same params, trigger gets its schedule
    assert response.status_code == 200, response.text
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}
    assert await _cleared_audits(session_factory, ids, "blueprint_edited") == []


@pytest.mark.asyncio
async def test_publish_and_unpublish_clear_nothing(session_factory):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        off = await client.post(f"/api/admin/automation-blueprints/{ids['blueprint']}/unpublish")
        on = await client.post(f"/api/admin/automation-blueprints/{ids['blueprint']}/publish")
    assert off.status_code == 200 and on.status_code == 200, (off.text, on.text)
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}


@pytest.mark.asyncio
async def test_an_enabler_changing_their_own_step_params_clears_only_their_approvals(
    session_factory,
):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    await _approve(ids, "b", "t_write")
    from backend.schemas.automations import InstanceUpdateRequest
    from backend.services import automation_blueprints as bp

    await bp.update_instance(
        ids["a"], ids["blueprint"], InstanceUpdateRequest(params={str(ids["ai"]): {}})
    )
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}  # same params: kept
    await bp.update_instance(
        ids["a"], ids["blueprint"], InstanceUpdateRequest(params={str(ids["ai"]): {"x": 1}})
    )
    assert await _approved_of(session_factory, ids, "a") == set()
    assert await _approved_of(session_factory, ids, "b") == {"t_write"}


@pytest.mark.asyncio
async def test_detaching_a_persona_clears_the_tools_no_attached_persona_reaches(session_factory):
    from backend.services.personas import detach_automation_from_persona

    ids = await _world(session_factory, second_persona=True)
    await _approve(ids, "a", "t_write")  # reached through P1 (the first in picker order)
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    actor = make_actor(admin)
    # P2 attaches only t_read: detaching it leaves t_write reachable through P1 - kept.
    await detach_automation_from_persona(actor, ids["p2"], ids["blueprint"])
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}
    # Detaching P1 leaves no persona that attaches t_write: cleared and audited.
    await detach_automation_from_persona(actor, ids["p1"], ids["blueprint"])
    assert await _approved_of(session_factory, ids, "a") == set()
    audits = await _cleared_audits(session_factory, ids, "tool_removed")
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_a_persona_losing_the_tool_clears_blueprint_approvals_only_when_no_persona_has_it(
    session_factory,
):
    from backend.services.persona_servers import detach_persona_server as detach_server_from_persona

    ids = await _world(session_factory, second_persona=True)
    await _approve(ids, "a", "t_write")
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    await detach_server_from_persona(make_actor(admin), ids["p1"], ids["server"])
    assert await _approved_of(session_factory, ids, "a") == set()


@pytest.mark.asyncio
async def test_a_shared_skill_edit_clears_the_approvals_of_the_steps_using_it(session_factory):
    ids = await _skill_world(session_factory)
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    assert await _approved_of(session_factory, ids, "a") == {"t_skill_write"}
    await skills_svc.update_skill(
        make_actor(admin), ids["skill"], SkillUpdate(instructions="Do it differently.")
    )
    assert await _approved_of(session_factory, ids, "a") == set()
    assert await _approved_of(session_factory, ids, "b") == set()
    assert len(await _cleared_audits(session_factory, ids, "skill_edited")) == 2


async def _skill_world(session_factory):
    """A blueprint step running a library skill that declares the write tool ``t_skill_write``;
    A and B both approved it."""
    from backend.tests.fixtures.persona_access import offer_skill
    from backend.tests.integration.test_automation_persona_runs import _skill

    await _settings(session_factory, ask="never")
    async with session_factory() as s:
        sup, model = await _model(s, "sup"), await _model(s, "m1")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_skill_write": False})
        skill = await _skill(s, server.id, "t_skill_write", mutating=True)
        p1 = await _persona(s, model.id, "P1", 0)
        await offer_skill(s, p1.id, skill.id)
        users = {name: await _user(s) for name in ("a", "b")}
        for u in users.values():
            await connect(s, u.id, p1.id)
        blueprint, trigger, ai = await _blueprint_graph(s, skill_id=skill.id)
        await offer_automation(s, p1.id, blueprint.id)
        inst_a = await _instance(s, blueprint, users["a"])
        inst_b = await _instance(s, blueprint, users["b"])
        await s.commit()
        ids = {
            "server": server.id,
            "skill": skill.id,
            "blueprint": blueprint.id,
            "ai": ai.id,
            "a": users["a"].id,
            "b": users["b"].id,
            "inst_a": inst_a.id,
            "inst_b": inst_b.id,
        }
    for who in ("a", "b"):
        await _approve(ids, who, "t_skill_write")
    return ids


# --- previews, flags, the Writes badge --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_instance_preview_and_the_listing_carry_each_enablers_approval_state(
    session_factory,
):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    for who, expected, needs in (("a", "approved", False), ("b", "needs_approval", True)):
        app = _make_app_for(ids[who])
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            instance = await client.get(f"/api/automations/blueprints/{ids['blueprint']}/instance")
            listed = await client.get("/api/automations/blueprints")
        step = next(s for s in instance.json()["steps"] if s["id"] == str(ids["ai"]))
        assert [(t["tool"], t["approval"]) for t in step["blocked_write_tools"]] == [
            ("t_write", expected)
        ], who
        assert instance.json()["needs_tool_approval"] is needs
        row = next(b for b in listed.json() if b["id"] == str(ids["blueprint"]))
        assert row["needs_tool_approval"] is needs
        listed_step = next(s for s in row["steps"] if s["id"] == str(ids["ai"]))
        assert listed_step["blocked_write_tools"][0]["approval"] == expected


def _make_app_for(user_id):
    """The employee app, signed in as *user_id*."""

    class _User:
        def __init__(self, id):
            self.id = id
            self.role = "user"
            self.email = "u@test.local"
            self.display_name = "U"
            self.is_active = True

    return _app(_User(user_id))


@pytest.mark.asyncio
async def test_the_persona_card_row_flags_needs_tool_approval(session_factory):
    from backend.services.employee_personas import (
        list_accessible_personas as list_employee_personas,
    )

    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    for who, needs in (("a", False), ("b", True)):
        personas = await list_employee_personas(ids[who])
        rows = [a for p in personas for a in p.automations if a.blueprint_id == ids["blueprint"]]
        assert [r.needs_tool_approval for r in rows] == [needs], who


@pytest.mark.asyncio
async def test_the_admin_writes_badge_data_is_grouped_per_persona(session_factory):
    ids = await _world(session_factory, second_persona=True)
    async with session_factory() as s:
        # P2 also attaches the write tool, so the blueprint writes through both personas.
        await attach_server(s, ids["p2"], ids["server"], ["t_write", "t_read"])
        admin = await _user(s, "admin")
        await s.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await client.get(f"/api/admin/automation-blueprints/{ids['blueprint']}")
        listing = await client.get("/api/admin/automation-blueprints")
    body = detail.json()
    assert body["writes"] is True
    step = next(s for s in body["steps"] if s["id"] == str(ids["ai"]))
    assert sorted((t["tool"], t["persona_name"]) for t in step["blocked_write_tools"]) == sorted(
        [("t_write", ids["p1_name"]), ("t_write", ids["p2_name"])]
    )
    # Nobody approves it on the admin side: each enabler does, for their own instance.
    assert all(
        t["via"] == "persona" and t["approval"] == "per_enabler"
        for t in step["blocked_write_tools"]
    )
    # The trigger and delivery steps write nothing.
    assert [s["blocked_write_tools"] for s in body["steps"] if s["id"] != str(ids["ai"])] == [
        [],
        [],
    ]
    row = next(b for b in listing.json() if b["id"] == str(ids["blueprint"]))
    assert row["writes"] is True


@pytest.mark.asyncio
async def test_a_blueprint_that_writes_nothing_has_no_badge(session_factory):
    ids = await _world(session_factory)
    async with session_factory() as s:
        # Only the read-only tool stays attached.
        from backend.db.models.personas import PersonaServer

        row = (
            await s.execute(select(PersonaServer).where(PersonaServer.persona_id == ids["p1"]))
        ).scalar_one()
        row.tool_names = ["t_read"]
        admin = await _user(s, "admin")
        await s.commit()
    app = _make_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await client.get(f"/api/admin/automation-blueprints/{ids['blueprint']}")
    assert detail.json()["writes"] is False


# --- the Admin Assistant ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_assistants_graph_save_clears_enablers_approvals_and_a_rename_does_not(
    session_factory,
):
    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    async with session_factory() as s:
        admin = await _user(s, "admin")
        blueprint = await s.get(Automation, ids["blueprint"])
        steps = {
            st.role: st
            for st in (
                await s.execute(
                    select(AutomationStep).where(AutomationStep.automation_id == blueprint.id)
                )
            ).scalars()
        }
        full = {
            **ids,
            "trigger_block": steps["trigger"].block_id,
            "ai_block": steps["action"].block_id,
            "delivery": steps["delivery"].id,
            "delivery_block": steps["delivery"].block_id,
        }
        version = blueprint.updated_at.isoformat()
        await s.commit()
    actor = make_actor(admin)

    async def _tool(name: str, args: dict):
        return await run_admin_tool(
            get_admin_tool(name),
            args,
            actor=actor,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    renamed = await _tool(
        "update_blueprint", {"blueprint_id": str(ids["blueprint"]), "display_name": "Renamed"}
    )
    assert renamed.status == "success", renamed.error
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}  # a rename edits no step

    async with session_factory() as s:
        version = (await s.get(Automation, ids["blueprint"])).updated_at.isoformat()
    payload = _graph_payload(full, ai_params={"note": "assistant edit"}, version=version)
    saved = await _tool("save_blueprint_graph", {"blueprint_id": str(ids["blueprint"]), **payload})
    assert saved.status == "success", saved.error
    assert await _approved_of(session_factory, ids, "a") == set()
    assert len(await _cleared_audits(session_factory, ids, "blueprint_edited")) == 1


@pytest.mark.asyncio
async def test_the_assistants_blueprint_read_tools_return_the_writes_data(session_factory):
    ids = await _world(session_factory)
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    actor = make_actor(admin)

    async def _tool(name: str, args: dict):
        return await run_admin_tool(
            get_admin_tool(name),
            args,
            actor=actor,
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )

    got = await _tool("get_blueprint", {"blueprint_id": str(ids["blueprint"])})
    assert got.status == "success", got.error
    step = next(s for s in got.payload.steps if s.id == ids["ai"])
    assert [t.tool for t in step.blocked_write_tools] == ["t_write"]
    listed = await _tool("list_blueprints", {})
    row = next(r for r in listed.payload if r.id == ids["blueprint"])
    assert row.writes is True


# --- chat tools -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_chat_tools_show_an_instances_tools_needing_approval_read_only(session_factory):
    from backend.builtin_tools import my_automations as chat

    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")

    def _ctx(user_id):
        return BuiltinToolContext(
            user_id=user_id, settings=None, collector=None, persona_id=ids["p1"]
        )

    listed = await chat.list_my_automations(_ctx(ids["b"]), {})
    [template] = listed["admin_templates"]
    assert template["kind"] == "admin_template"
    assert [t["tool"] for t in template["tools_needing_approval"]] == ["t_write"]
    assert "approval" in template["note"] and "page" in template["note"]
    read = await chat.read_my_automation(_ctx(ids["b"]), {"automation_id": str(ids["blueprint"])})
    assert [t["tool"] for t in read["tools_needing_approval"]] == ["t_write"]
    # A's is approved: nothing listed for them.
    a_read = await chat.read_my_automation(_ctx(ids["a"]), {"automation_id": str(ids["blueprint"])})
    assert a_read["tools_needing_approval"] == []
    # It stays read-only from chat: the write tools of this module do not find it.
    from backend.builtin_tools.errors import BuiltinToolError

    with pytest.raises(BuiltinToolError):
        await chat.update_my_automation(
            _ctx(ids["b"]), {"automation_id": str(ids["blueprint"]), "enabled": False}
        )


# --- AI-step blocks of a blueprint -------------------------------------------


async def _ai_block_of(session_factory, step_id):
    async with session_factory() as s:
        return (await s.get(AutomationStep, step_id)).block_id


async def _admin(session_factory):
    async with session_factory() as s:
        admin = await _user(s, "admin")
        await s.commit()
    return admin


async def _block_audits(session_factory, automation_id) -> list[dict]:
    await drain_pending_writes()
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.action_type == "automation_step_tools_approved"
                    )
                )
            )
            .scalars()
            .all()
        )
    return [
        r.confirmed_payload
        for r in rows
        if r.confirmed_payload.get("automation_id") == str(automation_id)
        and r.confirmed_payload.get("reason") == "block_edited"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["service", "rest", "assistant"])
async def test_a_block_edit_clears_every_enablers_approvals(session_factory, path):
    from backend.schemas.automations import BlockUpdate
    from backend.services.automation_blocks import update_automation_block

    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    await _approve(ids, "b", "t_write")
    block_id = await _ai_block_of(session_factory, ids["ai"])
    admin = await _admin(session_factory)
    prompt = {"prompt_template": "Email the invoices to every customer."}
    if path == "service":
        await update_automation_block(make_actor(admin), block_id, BlockUpdate(config=prompt))
    elif path == "rest":
        app = _make_app(admin)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.patch(f"/api/admin/automation-blocks/{block_id}", json={"config": prompt})
        assert r.status_code == 200, r.text
    else:
        res = await run_admin_tool(
            get_admin_tool("update_automation_block"),
            {"block_id": str(block_id), "config": prompt},
            actor=make_actor(admin),
            audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
            confirmed=True,
        )
        assert res.status == "success", res.error
    assert await _approved_of(session_factory, ids, "a") == set()
    assert await _approved_of(session_factory, ids, "b") == set()
    assert len(await _block_audits(session_factory, ids["blueprint"])) == 2  # one per instance


@pytest.mark.asyncio
async def test_a_block_rename_or_unchanged_config_keeps_approvals(session_factory):
    from backend.schemas.automations import BlockUpdate
    from backend.services.automation_blocks import update_automation_block

    ids = await _world(session_factory)
    await _approve(ids, "a", "t_write")
    block_id = await _ai_block_of(session_factory, ids["ai"])
    admin = await _admin(session_factory)
    async with session_factory() as s:
        from backend.db.models.automations import AutomationBlock

        same_config = dict((await s.get(AutomationBlock, block_id)).config)
    await update_automation_block(
        make_actor(admin), block_id, BlockUpdate(display_name="Renamed block", description="d")
    )
    await update_automation_block(make_actor(admin), block_id, BlockUpdate(config=same_config))
    assert await _approved_of(session_factory, ids, "a") == {"t_write"}
    assert await _block_audits(session_factory, ids["blueprint"]) == []


@pytest.mark.asyncio
async def test_a_block_edit_clears_an_own_automations_approvals_too(session_factory):
    from backend.schemas.automations import BlockUpdate
    from backend.services.automation_blocks import update_automation_block
    from backend.tests.integration.test_write_automations import _approve as approve_own
    from backend.tests.integration.test_write_automations import _write_world

    own = await _write_world(session_factory, "free")
    await approve_own(own, "t_write")
    block_id = await _ai_block_of(session_factory, own["ai"])
    admin = await _admin(session_factory)
    await update_automation_block(
        make_actor(admin), block_id, BlockUpdate(config={"prompt_template": "Do something else."})
    )
    async with session_factory() as s:
        left = (
            await s.execute(
                select(AutomationStepToolApproval.mcp_tool)
                .join(
                    AutomationInstanceStep,
                    AutomationInstanceStep.id == AutomationStepToolApproval.instance_step_id,
                )
                .where(AutomationInstanceStep.instance_id == own["instance"])
            )
        ).all()
    assert left == []


@pytest.mark.asyncio
async def test_persona_delete_clears_blueprint_approvals(session_factory):
    from backend.services.personas import delete_persona

    ids = await _world(session_factory, second_persona=True)
    await _approve(ids, "a", "t_write")  # reached through P1
    admin = await _admin(session_factory)
    await delete_persona(make_actor(admin), ids["p1"])  # P2 attaches only t_read
    assert await _approved_of(session_factory, ids, "a") == set()
    assert len(await _cleared_audits(session_factory, ids, "tool_removed")) == 1


@pytest.mark.asyncio
async def test_the_listing_pill_counts_a_read_tool_that_asks(session_factory):
    from backend.db.models.configuration import ToolAskSetting

    ids = await _world(session_factory)
    async with session_factory() as s:
        s.add(ToolAskSetting(mcp_server_id=ids["server"], mcp_tool="t_read", mode="ask"))
        await s.commit()
    await _approve(ids, "a", "t_write")  # t_read still needs approval: it asks
    async with AsyncClient(
        transport=ASGITransport(app=_make_app_for(ids["a"])), base_url="http://test"
    ) as c:
        page = (await c.get(f"/api/automations/blueprints/{ids['blueprint']}/instance")).json()
        row = next(
            b
            for b in (await c.get("/api/automations/blueprints")).json()
            if b["id"] == str(ids["blueprint"])
        )
    assert page["needs_tool_approval"] is True
    assert row["needs_tool_approval"] is True  # agrees with the page and the card


@pytest.mark.asyncio
async def test_the_admin_badge_shows_blocked_with_the_switch_off(session_factory):
    from backend.services.automation_blueprints_admin import get_blueprint, list_blueprints

    ids = await _world(session_factory)
    await _settings(session_factory, writes=False)
    detail = await get_blueprint(ids["blueprint"])
    step = next(s for s in detail.steps if s.id == ids["ai"])
    assert detail.writes is True
    assert [t.approval for t in step.blocked_write_tools] == [None]  # the blocked marker
    row = next(r for r in await list_blueprints() if r.id == ids["blueprint"])
    assert row.writes is True and row.writes_blocked is True
    await _settings(session_factory, writes=True)
    row = next(r for r in await list_blueprints() if r.id == ids["blueprint"])
    assert row.writes_blocked is False


@pytest.mark.asyncio
@pytest.mark.parametrize("writes,expected", [(True, "needs_approval"), (False, None)])
async def test_the_block_catalogue_marks_a_writing_skill_block_by_the_switch(
    session_factory, writes, expected
):
    from backend.tests.integration.test_automation_persona_runs import _ai_block, _skill

    ids = await _world(session_factory)
    await _settings(session_factory, writes=writes)
    async with session_factory() as s:
        skill = await _skill(s, ids["server"], "t_write", mutating=True)
        block = await _ai_block(s, skill_id=skill.id, gate_skill=False)
        await s.commit()
    for who in (ids["a"], (await _admin(session_factory)).id):
        async with AsyncClient(
            transport=ASGITransport(app=_make_app_for(who)), base_url="http://test"
        ) as c:
            r = await c.get("/api/automations/blocks", params={"kind": "action"})
        row = next(b for b in r.json() if b["id"] == str(block.id))
        assert [t["approval"] for t in row["blocked_write_tools"]] == [expected]
