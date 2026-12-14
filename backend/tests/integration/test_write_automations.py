# ruff: noqa: F811 - the shared fixtures are imported by name
"""Write automations: an AI step of an employee's own automation may call
a write tool once its owner approved that tool for that step.

Covered here: an unapproved write refused (trace and audit), an approved write runs, a read-only
tool needs nothing, the profile still denies an approved tool, a step edit clears its approvals
while an unchanged save keeps them, the workspace switch off refuses every write (personal-skill
steps included, and live mid-run), a webhook-triggered run may write, the per-step previews and
the "needs tool approval" flag, and the one-time upgrade backfill.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from backend.agents.automation_ctx import AutomationStepScope, automation_step_ctx, ceiling_context
from backend.agents.tool_confirm import GateCall, confirm_gate
from backend.db.constants import AutomationRunStatus, AutomationTrigger
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationStep,
    AutomationStepToolApproval,
)
from backend.db.models.governance import AdminAction, AgentTraceEvent, AuditToolCallStep
from backend.db.models.platform import SystemConfig
from backend.schemas.automations import StepToolApprovalsIn, StepToolRef
from backend.services import automation_tool_approvals as approvals
from backend.services.automation_approval_backfill import backfill_personal_skill_approvals
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.test_automation_persona_runs import _server
from backend.tests.integration.test_own_automation_persona import (  # noqa: F401, F811 - fixtures
    _client,
    _create,
    _graph_body,
    _models,
    _run,
    _runtime_world,
    _world,
    db,
    session_factory,
)


@pytest_asyncio.fixture(autouse=True)
async def _restore_settings(session_factory):
    """These tests commit workspace settings; leave the shipped ones behind."""
    yield
    async with session_factory() as s:
        await s.execute(
            text(
                "UPDATE system_config SET ask_before_tool = 'write_tools', "
                "automations_allow_writes = true, automation_approvals_backfilled_at = NULL"
            )
        )
        await s.commit()


async def _settings(session_factory, *, ask: str = "never", writes: bool = True) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO system_config (id, platform_version, ask_before_tool, "
                "automations_allow_writes) VALUES (1, 'test', :a, :w) "
                "ON CONFLICT (id) DO UPDATE SET ask_before_tool = :a, automations_allow_writes = :w"
            ),
            {"a": ask, "w": writes},
        )
        await s.commit()


async def _write_world(session_factory, step_kind: str = "free", *, ask: str = "never"):
    """A committed own automation whose persona attaches a write tool ``t_write`` and a
    read-only tool ``t_read``. *ask* is the workspace default: ``never`` makes ``t_write`` a write
    that does NOT ask (the new gate), ``write_tools`` one that also asks (the refusal)."""
    await _settings(session_factory, ask=ask)
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind=step_kind)
        server = await _server(s, {"t_write": False, "t_read": True})
        await attach_server(s, ids["p1"], server.id, ["t_write", "t_read"])
        # A schedule the graph save accepts.
        for table, column in (("automation_steps", "id"), ("automation_instance_steps", "step_id")):
            await s.execute(
                text(f"UPDATE {table} SET params = CAST(:p AS jsonb) WHERE {column} = :t"),
                {"p": '{"interval_seconds": 3600}', "t": ids["trigger"]},
            )
        await s.commit()
    ids["server"] = server.id
    return ids


def _calls(ids, tool: str):
    models = _models(ids)
    models.persona(ids["m1"], "P1", tool)
    return models


async def _approve(ids, *tools: str) -> None:
    await approvals.set_step_tool_approvals(
        ids["owner"],
        ids["automation"],
        ids["ai"],
        StepToolApprovalsIn(
            tools=[StepToolRef(mcp_server_id=ids["server"], mcp_tool=t) for t in tools]
        ),
    )


async def _rows(session_factory, model, *where):
    async with session_factory() as s:
        return (await s.execute(select(model).where(*where))).scalars().all()


async def _seen(session_factory) -> set:
    """The ids of every trace and audit step already stored (the test DB is shared, so a test
    reads only what its own run added)."""
    return {r.id for r in await _rows(session_factory, AgentTraceEvent)} | {
        r.id for r in await _rows(session_factory, AuditToolCallStep)
    }


async def _denied(session_factory, tool: str, seen: set | None = None):
    seen = seen or set()
    traces = [
        t.payload
        for t in await _rows(
            session_factory, AgentTraceEvent, AgentTraceEvent.event_type == "autonomy_denied"
        )
        if t.id not in seen and t.payload.get("mcp_tool") == tool
    ]
    steps = [
        st
        for st in await _rows(session_factory, AuditToolCallStep)
        if st.id not in seen and st.mcp_tool == tool and st.status == "autonomy_denied"
    ]
    return traces, steps


# --- the write gate -------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("step_kind", ["free", "library", "personal"])
async def test_an_unapproved_write_is_refused_with_trace_and_audit(session_factory, step_kind):
    ids = await _write_world(session_factory, step_kind)
    seen = await _seen(session_factory)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == []  # never dispatched
    assert run.status == AutomationRunStatus.SUCCESS  # the run goes on, the call refused
    traces, steps = await _denied(session_factory, "t_write", seen)
    assert len(traces) == 1, traces
    [trace] = traces
    assert trace["reason"] == "not_approved" and trace["ceiling"] == "unrestricted"
    [step] = steps
    assert "was not approved for this automation step" in step.response_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("step_kind", ["free", "library", "personal"])
async def test_an_approved_write_runs(session_factory, step_kind):
    ids = await _write_world(session_factory, step_kind)
    await _approve(ids, "t_write")
    seen = await _seen(session_factory)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_write"]
    assert await _denied(session_factory, "t_write", seen) == ([], [])


@pytest.mark.asyncio
async def test_a_read_only_tool_needs_no_approval(session_factory):
    ids = await _write_world(session_factory)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_read"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_read"]


@pytest.mark.asyncio
async def test_a_write_that_also_asks_keeps_its_refusal(session_factory):
    ids = await _write_world(session_factory, ask="write_tools")
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == [] and run.status == AutomationRunStatus.SUCCESS
    traces = await _rows(
        session_factory, AgentTraceEvent, AgentTraceEvent.event_type == "tool_confirm"
    )
    assert [t.payload["outcome"] for t in traces] == ["not_preapproved"]


@pytest.mark.asyncio
async def test_an_approved_write_is_still_refused_when_the_profile_denies_it(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    async with session_factory() as s:
        await assign_profile(s, ids["owner"], tools={(ids["server"], "t_write"): "deny"})
        await s.commit()
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    # An approval never widens access: the denied tool is not even offered to the model.
    assert mcp_calls == [] and run.status == AutomationRunStatus.SUCCESS


@pytest.mark.asyncio
async def test_a_profile_denied_tool_is_not_offered_for_approval(session_factory):
    ids = await _write_world(session_factory)
    async with session_factory() as s:
        await assign_profile(s, ids["owner"], tools={(ids["server"], "t_write"): "deny"})
        await s.commit()
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert out.tools == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step_kind", ["free", "personal"])
async def test_the_switch_off_refuses_every_write_even_an_approved_one(session_factory, step_kind):
    ids = await _write_world(session_factory, step_kind)
    await _approve(ids, "t_write")
    await _settings(session_factory, writes=False)
    seen = await _seen(session_factory)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == []
    # Read-only again, exactly as: the ceiling refuses the write outright.
    assert run.status == AutomationRunStatus.AUTONOMY_DENIED
    traces, steps = await _denied(session_factory, "t_write", seen)
    assert [t["ceiling"] for t in traces] == ["read_only"] and len(steps) == 1


@pytest.mark.asyncio
async def test_the_switch_off_keeps_the_approvals_and_reads_still_run(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    await _settings(session_factory, writes=False)
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert out.writes_allowed is False and out.needs_approval is False
    assert [t.approved for t in out.tools] == [True]  # kept, inert
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_read"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == ["t_read"]
    await _settings(session_factory, writes=True)
    assert [
        t.approved
        for t in (await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])).tools
    ] == [True]


@pytest.mark.asyncio
async def test_turning_the_switch_off_mid_run_stops_the_next_write(session_factory):
    """The gate reads the switch per call: an approved write of a run that started with it on
    is refused once an admin turns it off."""
    ids = await _write_world(session_factory)
    await _settings(session_factory, writes=False)
    async with session_factory() as s:
        call = GateCall(
            mcp_server_id=ids["server"],
            user_id=ids["owner"],
            server_name="s",
            server_kind="native_mcp",
            mcp_tool="t_write",
            tool_name="t_write",
            tool_call_id="c1",
            position=0,
            skill_name=None,
            persona_name="p",
            arguments={},
            raw_arguments={},
            digest="d",
        )

        async def classify():
            return True

        scope = AutomationStepScope(uuid.uuid4(), frozenset({(ids["server"], "t_write")}))
        token = automation_step_ctx.set(scope)
        try:
            async with ceiling_context("unrestricted"):
                refusal = await confirm_gate(
                    call,
                    db=s,
                    audit_event_id=uuid.uuid4(),
                    seq_ref=[0],
                    latency_ms=lambda: 0,
                    classify=classify,
                )
        finally:
            automation_step_ctx.reset(token)
    assert refusal is not None and "does not allow automations to write" in refusal


@pytest.mark.asyncio
async def test_a_webhook_triggered_run_may_write(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    async with session_factory() as s:
        automation = await s.get(Automation, ids["automation"])
        instance = await s.get(AutomationInstance, ids["instance"])
        trigger = await s.get(AutomationStep, ids["trigger"])
        from backend.automations.graph_runner import run_graph
        from backend.tests.integration.test_own_automation_persona import _patched

        mcp_calls: list[str] = []
        p1, p2, p3 = _patched(_calls(ids, "t_write"), mcp_calls)
        with p1, p2, p3:
            await run_graph(s, automation, instance, trigger, trigger=AutomationTrigger.WEBHOOK)
    assert mcp_calls == ["t_write"]


# --- the approval API, keys and audit -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_step_lists_its_write_tools_and_marks_what_is_approved(session_factory):
    ids = await _write_world(session_factory)
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    # t_read is read-only and asks nothing under "never": only the write is offered.
    assert [(t.mcp_tool, t.reason, t.writes, t.approved) for t in out.tools] == [
        ("t_write", "write", True, False)
    ]
    assert out.needs_approval is True and out.writes_allowed is True
    await _approve(ids, "t_write")
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert out.needs_approval is False and [t.approved for t in out.tools] == [True]


@pytest.mark.asyncio
async def test_an_approval_hangs_on_the_instance_step_and_is_audited(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    async with session_factory() as s:
        inst = await approvals.own_instance_step(s, ids["automation"], ids["owner"], ids["ai"])
        [row] = (
            (
                await s.execute(
                    select(AutomationStepToolApproval).where(
                        AutomationStepToolApproval.instance_step_id == inst.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert (row.mcp_server_id, row.mcp_tool, row.approved_by) == (
        ids["server"],
        "t_write",
        ids["owner"],
    )
    await drain_pending_writes()
    [audit] = await _rows(
        session_factory,
        AdminAction,
        AdminAction.action_type == "automation_step_tools_approved",
        AdminAction.confirmed_payload["step_id"].astext == str(ids["ai"]),
    )
    assert audit.confirmed_payload["approved"][0]["writes"] is True


@pytest.mark.asyncio
async def test_the_pages_flag_and_the_step_preview_follow_the_approval(session_factory):
    from backend.services import automations as automations_svc

    ids = await _write_world(session_factory)
    detail = await automations_svc.get_automation(ids["owner"], ids["automation"])
    assert detail.needs_tool_approval is True
    [ai] = [s for s in detail.steps if s.id == ids["ai"]]
    assert [(t.tool, t.approval) for t in ai.blocked_write_tools] == [("t_write", "needs_approval")]
    [listed] = [
        a for a in await automations_svc.list_automations(ids["owner"]) if a.id == ids["automation"]
    ]
    assert listed.needs_tool_approval is True
    await _approve(ids, "t_write")
    detail = await automations_svc.get_automation(ids["owner"], ids["automation"])
    assert detail.needs_tool_approval is False
    [ai] = [s for s in detail.steps if s.id == ids["ai"]]
    assert [(t.tool, t.approval) for t in ai.blocked_write_tools] == [("t_write", "approved")]
    await _settings(session_factory, writes=False)
    detail = await automations_svc.get_automation(ids["owner"], ids["automation"])
    assert detail.needs_tool_approval is False
    [ai] = [s for s in detail.steps if s.id == ids["ai"]]
    assert [t.approval for t in ai.blocked_write_tools] == [None]  # blocked, as before


# --- clear on change ------------------------------------------------------------------------


async def _approved_tools(session_factory, ids) -> list[str]:
    async with session_factory() as s:
        inst = await approvals.own_instance_step(s, ids["automation"], ids["owner"], ids["ai"])
        return sorted(
            (
                await s.execute(
                    select(AutomationStepToolApproval.mcp_tool).where(
                        AutomationStepToolApproval.instance_step_id == inst.id
                    )
                )
            )
            .scalars()
            .all()
        )


async def _save(ids, *, prompt: str | None = None):
    """Save the automation's graph as the composer would: every step echoed, one prompt
    optionally changed."""
    from backend.schemas.automations import AutomationGraphSave
    from backend.services import automation_graph
    from backend.services import automations as automations_svc

    detail = (await automations_svc.get_automation(ids["owner"], ids["automation"])).model_dump(
        mode="json"
    )
    body = _graph_body(detail)
    if prompt is not None:
        for step in body["steps"]:
            if step["id"] == str(ids["ai"]):
                step["params"] = {**step["params"], "prompt": prompt}
    body["version"] = detail["updated_at"]
    try:
        return await automation_graph.save_automation_graph(
            ids["owner"], ids["automation"], AutomationGraphSave.model_validate(body)
        )
    except automation_graph.GraphValidationFailedError as exc:
        raise AssertionError([i.model_dump() for i in exc.issues]) from exc


@pytest.mark.asyncio
async def test_a_step_edit_clears_its_approvals_and_an_unchanged_save_keeps_them(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    assert await _approved_tools(session_factory, ids) == ["t_write"]

    # An unchanged save (rows updated in place, not recreated) keeps the approval.
    same = await _save(ids)
    assert await _approved_tools(session_factory, ids) == ["t_write"]
    assert same.needs_tool_approval is False

    # Editing the step's prompt clears it, and the automation needs approval again.
    saved = await _save(ids, prompt="A different job")
    assert await _approved_tools(session_factory, ids) == []
    assert saved.needs_tool_approval is True

    await drain_pending_writes()
    audits = await _rows(
        session_factory,
        AdminAction,
        AdminAction.action_type == "automation_step_tools_approved",
        AdminAction.confirmed_payload["automation_id"].astext == str(ids["automation"]),
    )
    cleared = [a.confirmed_payload for a in audits if "cleared" in a.confirmed_payload]
    assert len(cleared) == 1 and cleared[0]["reason"] == "step_changed"
    assert cleared[0]["cleared"][0]["step_id"] == str(ids["ai"])
    assert cleared[0]["cleared"][0]["tools"][0]["tool"] == "t_write"


@pytest.mark.asyncio
async def test_a_cleared_step_refuses_its_write_again(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    await _save(ids, prompt="A different job")
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == [] and run.status == AutomationRunStatus.SUCCESS


@pytest.mark.asyncio
async def test_an_approval_goes_with_its_instance_step(session_factory):
    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    async with session_factory() as s:
        inst = await approvals.own_instance_step(s, ids["automation"], ids["owner"], ids["ai"])
        inst_id = inst.id
        await s.execute(text("DELETE FROM automation_instance_steps WHERE id = :i"), {"i": inst_id})
        await s.commit()
        left = (
            (
                await s.execute(
                    select(AutomationStepToolApproval).where(
                        AutomationStepToolApproval.instance_step_id == inst_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert left == []


# --- the upgrade backfill -------------------------------------------------------------------
# The test DB is shared, so the backfill also visits other tests' committed automations: every
# check below reads the approvals of THIS test's automation only.


async def _marker(session_factory):
    async with session_factory() as s:
        return (await s.execute(select(SystemConfig.automation_approvals_backfilled_at))).scalar()


async def _unmark(session_factory) -> None:
    async with session_factory() as s:
        await s.execute(text("UPDATE system_config SET automation_approvals_backfilled_at = NULL"))
        await s.commit()


@pytest.mark.asyncio
async def test_the_backfill_keeps_a_personal_skills_dont_ask_write_running(session_factory):
    """Before write-automation approvals a personal-skill step ran a write that did not ask with
    no approval. After the upgrade backfill it still runs; before it, the new gate refuses it."""
    ids = await _write_world(session_factory, "personal")
    await _unmark(session_factory)
    mcp_calls: list[str] = []
    refused, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert mcp_calls == [] and refused.status == AutomationRunStatus.SUCCESS  # no approval yet

    assert await backfill_personal_skill_approvals() >= 1
    assert await _approved_tools(session_factory, ids) == ["t_write"]  # the write, never t_read
    assert await _marker(session_factory) is not None

    async with session_factory() as s:
        await s.execute(
            text("DELETE FROM automation_runs WHERE instance_id = :i"), {"i": ids["instance"]}
        )
        await s.commit()
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == ["t_write"]

    # Audited as one row per automation, reason "upgrade".
    await drain_pending_writes()
    audits = [
        a.confirmed_payload
        for a in await _rows(
            session_factory,
            AdminAction,
            AdminAction.action_type == "automation_step_tools_approved",
            AdminAction.confirmed_payload["automation_id"].astext == str(ids["automation"]),
        )
    ]
    assert [a["reason"] for a in audits] == ["upgrade"]
    assert audits[0]["approved"][0]["tool"] == "t_write"


@pytest.mark.asyncio
async def test_the_backfill_is_idempotent_and_runs_once(session_factory):
    ids = await _write_world(session_factory, "personal")
    await _unmark(session_factory)
    assert await backfill_personal_skill_approvals() >= 1
    assert await backfill_personal_skill_approvals() == 0  # the marker: nothing to do twice
    # Even with the marker cleared, the inserts conflict instead of duplicating.
    await _unmark(session_factory)
    assert await backfill_personal_skill_approvals() == 0
    assert await _approved_tools(session_factory, ids) == ["t_write"]
    # An approval the owner removes after the upgrade is not given back by a later boot.
    await approvals.set_step_tool_approvals(
        ids["owner"], ids["automation"], ids["ai"], StepToolApprovalsIn(tools=[])
    )
    assert await _marker(session_factory) is not None
    assert await backfill_personal_skill_approvals() == 0
    assert await _approved_tools(session_factory, ids) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step_kind", ["free", "library"])
async def test_the_backfill_gives_free_prompt_and_shared_skill_steps_nothing(
    session_factory, step_kind
):
    ids = await _write_world(session_factory, step_kind)
    await _unmark(session_factory)
    await backfill_personal_skill_approvals()
    assert await _approved_tools(session_factory, ids) == []


@pytest.mark.asyncio
async def test_the_backfill_does_not_approve_a_write_that_asks(session_factory):
    """A write that asked and was never approved was refused before; it stays refused."""
    ids = await _write_world(session_factory, "personal", ask="write_tools")
    await _unmark(session_factory)
    await backfill_personal_skill_approvals()
    assert await _approved_tools(session_factory, ids) == []


@pytest.mark.asyncio
async def test_the_backfill_respects_the_owners_profile(session_factory):
    ids = await _write_world(session_factory, "personal")
    async with session_factory() as s:
        await assign_profile(s, ids["owner"], tools={(ids["server"], "t_write"): "deny"})
        await s.commit()
    await _unmark(session_factory)
    await backfill_personal_skill_approvals()
    assert await _approved_tools(session_factory, ids) == []


@pytest.mark.asyncio
async def test_the_persona_card_row_says_when_an_automation_needs_tool_approval(session_factory):
    from backend.services.employee_personas import list_accessible_personas

    ids = await _write_world(session_factory)

    async def flags() -> list[bool]:
        personas = await list_accessible_personas(ids["owner"])
        return [
            a.needs_tool_approval
            for p in personas
            for a in p.automations
            if a.blueprint_id == ids["automation"]
        ]

    assert await flags() == [True]
    await _approve(ids, "t_write")
    assert await flags() == [False]


# --- the workspace switch (Admin -> System) -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_switch_is_on_by_default_and_the_service_sets_and_audits_it(session_factory):
    from backend.schemas.system_config import SystemConfigPatch
    from backend.services import system_config as svc
    from backend.tests.integration.conftest import make_actor
    from backend.tests.integration.test_user_personas_service import make_user

    await _settings(session_factory, writes=True)
    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    assert (await svc.get_system_config()).automations_allow_writes is True
    actor = make_actor(admin)
    off = await svc.update_system_config(actor, SystemConfigPatch(automations_allow_writes=False))
    assert off.automations_allow_writes is False
    # null leaves it as it is.
    same = await svc.update_system_config(actor, SystemConfigPatch(automations_allow_writes=None))
    assert same.automations_allow_writes is False
    await drain_pending_writes()
    audits = await _rows(
        session_factory,
        AdminAction,
        AdminAction.admin_user_id == admin.id,
        AdminAction.action_type == "config_fix_applied",
    )
    assert any(a.confirmed_payload.get("automations_allow_writes") is False for a in audits)


# --- approvals follow what a step can call ---------------------------------


async def _admin_actor(session_factory):
    from backend.tests.integration.conftest import make_actor
    from backend.tests.integration.test_user_personas_service import make_user

    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    return make_actor(admin)


async def _cleared_audits(session_factory, ids) -> list[dict]:
    await drain_pending_writes()
    return [
        a.confirmed_payload
        for a in await _rows(
            session_factory,
            AdminAction,
            AdminAction.action_type == "automation_step_tools_approved",
            AdminAction.confirmed_payload["automation_id"].astext == str(ids["automation"]),
        )
        if "cleared" in a.confirmed_payload
    ]


async def _first_action(session_factory, ids) -> None:
    """The world's action step sits at position 1; ``update_automation`` edits the first action
    step (position 0), as every created automation has it."""
    async with session_factory() as s:
        await s.execute(
            text("UPDATE automation_steps SET position = 0 WHERE id = :i"), {"i": ids["ai"]}
        )
        await s.commit()


@pytest.mark.asyncio
async def test_update_automation_action_params_clears_the_steps_approvals_and_audits(
    session_factory,
):
    from backend.schemas.automations import AutomationUpdate
    from backend.services import automations as automations_svc

    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    await _first_action(session_factory, ids)
    await automations_svc.update_automation(
        ids["owner"], ids["automation"], AutomationUpdate(action_params={"focus": "other"})
    )
    assert await _approved_tools(session_factory, ids) == []
    [audit] = await _cleared_audits(session_factory, ids)
    assert audit["reason"] == "step_changed"
    assert audit["cleared"][0]["step_id"] == str(ids["ai"])


@pytest.mark.asyncio
async def test_update_automation_with_the_same_params_keeps_the_approvals(session_factory):
    from backend.schemas.automations import AutomationUpdate
    from backend.services import automations as automations_svc

    ids = await _write_world(session_factory)
    await _first_action(session_factory, ids)
    async with session_factory() as s:
        step = await s.get(AutomationStep, ids["ai"])
        params = dict(step.params or {})
    await _approve(ids, "t_write")
    await automations_svc.update_automation(
        ids["owner"], ids["automation"], AutomationUpdate(action_params=params)
    )
    assert await _approved_tools(session_factory, ids) == ["t_write"]


@pytest.mark.asyncio
@pytest.mark.parametrize("narrow", [False, True])
async def test_a_tool_that_leaves_the_personas_attachment_loses_its_approval(
    session_factory, narrow
):
    """Detaching the server, or narrowing its tool_names, deletes the approval of the tool that
    left; a tool added back later needs approval again. A tool still reachable keeps it."""
    from backend.services import persona_servers

    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    actor = await _admin_actor(session_factory)
    if narrow:
        await persona_servers.set_persona_server(actor, ids["p1"], ids["server"], ["t_read"])
    else:
        await persona_servers.detach_persona_server(actor, ids["p1"], ids["server"])
    assert await _approved_tools(session_factory, ids) == []
    [audit] = await _cleared_audits(session_factory, ids)
    assert audit["reason"] == "tool_removed"
    assert audit["cleared"][0]["tools"][0]["tool"] == "t_write"
    # Added back: needs approval again.
    await persona_servers.set_persona_server(actor, ids["p1"], ids["server"], None)
    assert await _approved_tools(session_factory, ids) == []
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [(t.mcp_tool, t.approved) for t in out.tools] == [("t_write", False)]


@pytest.mark.asyncio
async def test_widening_the_attachment_keeps_the_approvals(session_factory):
    from backend.services import persona_servers

    ids = await _write_world(session_factory)
    await _approve(ids, "t_write")
    actor = await _admin_actor(session_factory)
    await persona_servers.set_persona_server(actor, ids["p1"], ids["server"], None)
    assert await _approved_tools(session_factory, ids) == ["t_write"]


@pytest.mark.asyncio
async def test_a_tool_the_skill_still_declares_keeps_its_approval_when_the_persona_drops_it(
    session_factory,
):
    from backend.db.models.configuration import SkillTool
    from backend.services import persona_servers

    ids = await _write_world(session_factory, "personal")
    async with session_factory() as s:
        s.add(
            SkillTool(
                skill_id=ids["skill"],
                mcp_server_id=ids["server"],
                mcp_tool="t_write",
                mutating=True,
            )
        )
        await s.commit()
    await _approve(ids, "t_write")
    actor = await _admin_actor(session_factory)
    await persona_servers.detach_persona_server(actor, ids["p1"], ids["server"])
    assert await _approved_tools(session_factory, ids) == ["t_write"]


@pytest.mark.asyncio
async def test_editing_a_personal_skill_clears_the_approvals_of_every_step_using_it(
    session_factory,
):
    from backend.schemas.personal_skills import PersonalSkillUpdate
    from backend.services import personal_skills

    ids = await _write_world(session_factory, "personal")
    await _approve(ids, "t_write")
    # A rename is not an edit of what the skill does.
    await personal_skills.update_personal_skill(
        ids["owner"], ids["skill"], PersonalSkillUpdate(display_name="Renamed skill")
    )
    assert await _approved_tools(session_factory, ids) == ["t_write"]
    await personal_skills.update_personal_skill(
        ids["owner"], ids["skill"], PersonalSkillUpdate(description="Now it does something else")
    )
    assert await _approved_tools(session_factory, ids) == []
    [audit] = await _cleared_audits(session_factory, ids)
    assert audit["reason"] == "skill_edited"
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert out.needs_approval is True


@pytest.mark.asyncio
async def test_an_admin_editing_a_shared_skill_clears_every_own_step_using_it(session_factory):
    from backend.schemas.skills import SkillUpdate
    from backend.services import skills as skills_svc

    first = await _write_world(session_factory, "library")
    second = await _write_world(session_factory, "library")
    await _approve(first, "t_write")
    await _approve(second, "t_write")
    actor = await _admin_actor(session_factory)
    # An edit that changes nothing leaves them.
    await skills_svc.update_skill(actor, first["skill"], SkillUpdate(display_name="Just a rename"))
    assert await _approved_tools(session_factory, first) == ["t_write"]
    await skills_svc.update_skill(actor, first["skill"], SkillUpdate(instructions="Do it newly."))
    assert await _approved_tools(session_factory, first) == []
    # The other world's skill is another skill: untouched.
    assert await _approved_tools(session_factory, second) == ["t_write"]
    [audit] = await _cleared_audits(session_factory, first)
    assert audit["reason"] == "skill_edited"


@pytest.mark.asyncio
async def test_changing_a_shared_skills_declared_tools_clears_the_approvals(session_factory):
    from backend.schemas.skills import DeclaredToolIn, SkillUpdate
    from backend.services import skills as skills_svc

    ids = await _write_world(session_factory, "library")
    await _approve(ids, "t_write")
    actor = await _admin_actor(session_factory)
    await skills_svc.update_skill(
        actor,
        ids["skill"],
        SkillUpdate(tools=[DeclaredToolIn(mcp_server_id=ids["server"], mcp_tool="t_read")]),
    )
    assert await _approved_tools(session_factory, ids) == []


@pytest.mark.asyncio
async def test_a_skill_edit_clears_all_its_automations_steps_in_one_pass(session_factory):
    from backend.schemas.skills import SkillUpdate
    from backend.services import automation_approval_sync as sync
    from backend.services import skills as skills_svc

    ids = await _write_world(session_factory, "library")
    await _approve(ids, "t_write")
    async with session_factory() as s:
        # A second own automation of the same owner on the same skill, approved too.
        inst = await approvals.own_instance_step(s, ids["automation"], ids["owner"], ids["ai"])
        s.add(
            AutomationStepToolApproval(
                instance_step_id=inst.id,
                mcp_server_id=ids["server"],
                mcp_tool="t_read",
                approved_by=ids["owner"],
            )
        )
        await s.commit()
        cleared = await sync.clear_for_skill_edit(s, ids["skill"])
        await s.rollback()
    assert sorted(c.mcp_tool for c in cleared) == ["t_read", "t_write"]
    actor = await _admin_actor(session_factory)
    await skills_svc.update_skill(actor, ids["skill"], SkillUpdate(instructions="again"))
    assert await _approved_tools(session_factory, ids) == []


# --- previews, the backfill's reach, the list -------------------------------


@pytest.mark.asyncio
async def test_the_step_marker_follows_the_owners_profile_like_the_dialog(session_factory):
    from backend.services import automations as automations_svc

    ids = await _write_world(session_factory)
    async with session_factory() as s:
        await assign_profile(s, ids["owner"], tools={(ids["server"], "t_write"): "deny"})
        await s.commit()
    detail = await automations_svc.get_automation(ids["owner"], ids["automation"])
    [ai] = [s for s in detail.steps if s.id == ids["ai"]]
    assert ai.blocked_write_tools == []  # never "needs approval" for what cannot be approved
    assert detail.needs_tool_approval is False
    assert (await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])).tools == []


@pytest.mark.asyncio
async def test_the_backfill_reaches_a_server_disabled_or_an_owner_disconnected_at_upgrade(
    session_factory,
):
    ids = await _write_world(session_factory, "personal")
    async with session_factory() as s:
        await s.execute(
            text("UPDATE mcp_servers SET enabled = false WHERE id = :i"), {"i": ids["server"]}
        )
        await s.execute(
            text("DELETE FROM user_personas WHERE user_id = :u AND persona_id = :p"),
            {"u": ids["owner"], "p": ids["p1"]},
        )
        await s.commit()
    await _unmark(session_factory)
    await backfill_personal_skill_approvals()
    assert await _approved_tools(session_factory, ids) == ["t_write"]
    # Back to normal: the step runs the write it ran before the upgrade.
    async with session_factory() as s:
        await s.execute(
            text("UPDATE mcp_servers SET enabled = true WHERE id = :i"), {"i": ids["server"]}
        )
        await s.execute(
            text(
                "INSERT INTO user_personas (id, user_id, persona_id) "
                "VALUES (gen_random_uuid(), :u, :p)"
            ),
            {"u": ids["owner"], "p": ids["p1"]},
        )
        await s.commit()
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _calls(ids, "t_write"), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == ["t_write"]


@pytest.mark.asyncio
async def test_the_list_decides_needs_tool_approval_in_one_batched_call(session_factory):
    from unittest.mock import patch

    from backend.services import automations as automations_svc

    ids = await _write_world(session_factory)
    real = approvals.automations_needing_approval
    calls: list[int] = []

    async def counting(db, user_id, automations):
        calls.append(len(automations))
        return await real(db, user_id, automations)

    with patch.object(approvals, "automations_needing_approval", counting):
        listed = await automations_svc.list_automations(ids["owner"])
    assert len(calls) == 1 and calls[0] >= 1
    assert [a.needs_tool_approval for a in listed if a.id == ids["automation"]] == [True]
