# ruff: noqa: F811 - the shared fixtures are imported by name
"""Ask before a tool runs, in automations.

Nobody can click Approve in an unattended run, so a tool that asks runs in a step
of the owner's OWN automation only if the owner pre-approved it for THAT step
(``automation_step_tool_approvals``); otherwise the call is refused, the model is
told why, and the refusal is traced and audited. Admin blueprints are capped
read-only and never ask. The approval API (list what asks, approve exactly a set,
audited, webhook warning) is covered too.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from backend.db.constants import AutomationRunStatus
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AdminAction, AgentTraceEvent, AuditToolCallStep
from backend.schemas.automations import StepToolApprovalsIn, StepToolRef
from backend.services import automation_tool_approvals as approvals
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.integration.test_automation_persona_runs import _model as _unused  # noqa: F401
from backend.tests.integration.test_own_automation_persona import (  # noqa: F401, F811 - fixtures
    _models,
    _run,
    _runtime_world,
    db,
    session_factory,
)


@pytest_asyncio.fixture(autouse=True)
async def _restore_default(session_factory):
    """These tests commit a workspace default; leave the shipped one behind."""
    yield
    async with session_factory() as s:
        await s.execute(text("UPDATE system_config SET ask_before_tool = 'write_tools'"))
        await s.commit()


async def _world(session_factory, *, ask: str | None = None):
    async with session_factory() as s:
        ids = await _runtime_world(s, step_kind="personal", skill_tool=True)
        if ask is not None:
            await s.execute(
                text(
                    "INSERT INTO system_config (id, platform_version, ask_before_tool) "
                    f"VALUES (1, 'test', '{ask}') "
                    f"ON CONFLICT (id) DO UPDATE SET ask_before_tool = '{ask}'"
                )
            )
            await s.commit()
    return ids


async def _approve(ids) -> None:
    await approvals.set_step_tool_approvals(
        ids["owner"],
        ids["automation"],
        ids["ai"],
        StepToolApprovalsIn(tools=[StepToolRef(mcp_server_id=ids["server"], mcp_tool="t_skill")]),
    )


def _call_skill_tool(ids):
    models = _models(ids)
    models.persona(ids["m1"], "P1", ids["skill_name"])
    return models


@pytest.mark.asyncio
async def test_an_unapproved_tool_that_asks_is_refused_and_says_why(session_factory):
    ids = await _world(session_factory)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert mcp_calls == []  # never dispatched
    assert run.status == AutomationRunStatus.SUCCESS  # the run goes on, the call refused
    async with session_factory() as s:
        traces = (
            (
                await s.execute(
                    select(AgentTraceEvent).where(AgentTraceEvent.event_type == "tool_confirm")
                )
            )
            .scalars()
            .all()
        )
        steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
    [row] = [t.payload for t in traces]
    assert row["outcome"] == "not_preapproved" and row["tool"] == "t_skill"
    [step] = [st for st in steps if st.mcp_tool == "t_skill"]
    assert (
        step.status == "error" and "not approved for this automation step" in step.response_summary
    )


@pytest.mark.asyncio
async def test_a_tool_the_owner_approved_for_the_step_runs(session_factory):
    ids = await _world(session_factory)
    await _approve(ids)

    async def refusals() -> int:
        async with session_factory() as s:
            return (
                await s.execute(
                    select(func.count())
                    .select_from(AgentTraceEvent)
                    .where(AgentTraceEvent.event_type == "tool_confirm")
                )
            ).scalar_one()

    before = await refusals()
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS, run.error
    assert mcp_calls == ["t_skill"]
    assert await refusals() == before  # approved: no refusal row


@pytest.mark.asyncio
async def test_with_the_default_set_to_never_a_write_still_needs_approval(session_factory):
    """ "never" switches the card off, not the write gate."""
    ids = await _world(session_factory, ask="never")
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == []


@pytest.mark.asyncio
async def test_with_the_default_set_to_never_an_approved_write_runs(session_factory):
    ids = await _world(session_factory, ask="never")
    await _approve(ids)
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == ["t_skill"]


@pytest.mark.asyncio
async def test_an_approval_is_per_step_and_per_tool(session_factory):
    ids = await _world(session_factory)
    await _approve(ids)
    async with session_factory() as s:
        from backend.services._own_automation_steps import approved_tools_for_instance_step

        ai = await approvals.own_instance_step(s, ids["automation"], ids["owner"], ids["ai"])
        trigger = await approvals.own_instance_step(
            s, ids["automation"], ids["owner"], ids["trigger"]
        )
        assert await approved_tools_for_instance_step(s, ai.id) == {(ids["server"], "t_skill")}
        assert await approved_tools_for_instance_step(s, trigger.id) == frozenset()


@pytest.mark.asyncio
async def test_a_read_only_ceiling_never_asks_even_for_a_tool_set_to_ask(session_factory):
    """Admin blueprint blocks are capped read-only: the ceiling already refuses what
    is not read-only and never asks (nothing to pre-approve, no UI)."""
    import uuid

    from backend.agents.automation_ctx import ceiling_context
    from backend.agents.tool_confirm import GateCall, confirm_gate
    from backend.db.models.configuration import ToolAskSetting

    ids = await _world(session_factory)
    async with session_factory() as s:
        s.add(ToolAskSetting(mcp_server_id=ids["server"], mcp_tool="t_skill", mode="ask"))
        await s.commit()
        call = GateCall(
            mcp_server_id=ids["server"],
            user_id=ids["owner"],
            server_name="s",
            server_kind="native_mcp",
            mcp_tool="t_skill",
            tool_name="t_skill",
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

        async with ceiling_context("read_only"):
            result = await confirm_gate(
                call,
                db=s,
                audit_event_id=uuid.uuid4(),
                seq_ref=[0],
                latency_ms=lambda: 0,
                classify=classify,
            )
    assert result is None


# --- the approval API ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_step_lists_the_tools_that_ask_and_what_is_approved(session_factory):
    ids = await _world(session_factory)
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [(t.mcp_tool, t.approved, t.reason) for t in out.tools] == [
        ("t_skill", False, "workspace")
    ]
    assert out.webhook_triggered is False
    assert out.needs_approval is True  # what the builder's hint reads on load
    await _approve(ids)
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [t.approved for t in out.tools] == [True]
    assert out.needs_approval is False


@pytest.mark.asyncio
async def test_with_the_default_never_the_step_lists_the_write_as_a_write(session_factory):
    ids = await _world(session_factory, ask="never")
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [(t.mcp_tool, t.reason, t.writes) for t in out.tools] == [("t_skill", "write", True)]


@pytest.mark.asyncio
async def test_approving_a_tool_that_does_not_ask_is_refused_and_writes_nothing(session_factory):
    ids = await _world(session_factory)
    with pytest.raises(ValidationError):
        await approvals.set_step_tool_approvals(
            ids["owner"],
            ids["automation"],
            ids["ai"],
            StepToolApprovalsIn(tools=[StepToolRef(mcp_server_id=ids["server"], mcp_tool="nope")]),
        )
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [t.approved for t in out.tools] == [False]


@pytest.mark.asyncio
async def test_approvals_are_the_whole_set_and_audited(session_factory):
    ids = await _world(session_factory)
    await _approve(ids)
    await approvals.set_step_tool_approvals(
        ids["owner"], ids["automation"], ids["ai"], StepToolApprovalsIn(tools=[])
    )
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [t.approved for t in out.tools] == [False]
    from backend.telemetry.writer import drain_pending_writes

    await drain_pending_writes()
    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AdminAction)
                    .where(
                        AdminAction.action_type == "automation_step_tools_approved",
                        AdminAction.confirmed_payload["step_id"].astext == str(ids["ai"]),
                    )
                    .order_by(AdminAction.timestamp)
                )
            )
            .scalars()
            .all()
        )
    payloads = [r.confirmed_payload for r in rows]
    assert [len(p["approved"]) for p in payloads] == [1, 0]
    assert payloads[0]["approved"][0]["tool"] == "t_skill"
    assert payloads[1]["removed"][0]["tool"] == "t_skill"
    assert all(r.admin_user_id == ids["owner"] for r in rows)


@pytest.mark.asyncio
async def test_another_users_automation_is_not_found(session_factory):
    from backend.tests.integration.test_automation_persona_runs import _user

    ids = await _world(session_factory)
    async with session_factory() as s:
        other = await _user(s)
        await s.commit()
    with pytest.raises(NotFoundError):
        await approvals.step_tool_asks(other.id, ids["automation"], ids["ai"])
    with pytest.raises(NotFoundError):
        await approvals.set_step_tool_approvals(
            other.id, ids["automation"], ids["ai"], StepToolApprovalsIn(tools=[])
        )


@pytest.mark.asyncio
async def test_a_webhook_triggered_automation_says_so(session_factory):
    from backend.db.constants import AutomationBlockKind, AutomationBlockSubtype
    from backend.db.models.automations import AutomationBlock

    ids = await _world(session_factory)
    async with session_factory() as s:
        from backend.db.models.automations import AutomationStep

        trigger = await s.get(AutomationStep, ids["trigger"])
        block = await s.get(AutomationBlock, trigger.block_id)
        block.subtype = AutomationBlockSubtype.WEBHOOK
        block.kind = AutomationBlockKind.TRIGGER
        block.config = {"auth_type": "hmac_sha256", "signature_header": "X-Sig"}
        await s.commit()
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert out.webhook_triggered is True


@pytest.mark.asyncio
async def test_the_builder_lists_a_tool_that_asks_only_because_a_shared_skill_overrides_it(
    session_factory,
):
    """At run time a personal skill's tool is classified by the strictest declaration
    across the shared skills that also declare it (`mutating_for_call(personal=True)`).
    The builder must list - and so let the owner approve - every tool the gate can ask
    about, or the run refuses a call the owner could never approve."""
    from backend.db.models.configuration import Skill, SkillTool
    from backend.tests.fixtures.persona_access import offer_skill

    ids = await _world(session_factory)
    async with session_factory() as s:
        # The tool reads as read-only on its own and the personal skill sets no override ...
        server = await s.get(McpServer, ids["server"])
        server.capability_manifest = {
            "tools": [
                {
                    "name": "t_skill",
                    "inputSchema": {"type": "object"},
                    "annotations": {"readOnlyHint": True},
                }
            ]
        }
        personal_row = (
            await s.execute(select(SkillTool).where(SkillTool.skill_id == ids["skill"]))
        ).scalar_one()
        personal_row.mutating = None
        # ... but a shared skill the owner reaches declares it as a write.
        shared = Skill(name=f"sh-{uuid.uuid4().hex[:6]}", display_name="Shared", enabled=True)
        s.add(shared)
        await s.flush()
        s.add(
            SkillTool(
                skill_id=shared.id, mcp_server_id=ids["server"], mcp_tool="t_skill", mutating=True
            )
        )
        await offer_skill(s, ids["p1"], shared.id)
        await s.commit()
    out = await approvals.step_tool_asks(ids["owner"], ids["automation"], ids["ai"])
    assert [t.mcp_tool for t in out.tools] == ["t_skill"]
    await _approve(ids)  # no 422
    mcp_calls: list[str] = []
    run, _ = await _run(session_factory, ids, _call_skill_tool(ids), mcp_calls)
    assert run.status == AutomationRunStatus.SUCCESS and mcp_calls == ["t_skill"]
