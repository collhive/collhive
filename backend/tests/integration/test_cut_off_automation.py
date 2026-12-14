"""An automation AI step whose answer is cut off by the model's output limit
the partial output is kept and flows on exactly as
today (a delivery step receives it as the step's output), the run row counts
the step (``automation_runs.cut_off_steps``), the monitoring thread and a chat
delivery thread say so, and Recent runs (``AutomationRunOut``) reports it.
Real ``run_graph`` over committed sessions, the harness of
``test_ai_step_dispatch.py``'s section 8."""

# ruff: noqa: F811

from __future__ import annotations

from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select

from backend.automations.graph_runner import run_graph
from backend.constants import AI_STEP_CUT_OFF_NOTE, RUN_CUT_OFF_DELIVERY_NOTE
from backend.db.constants import (
    AutomationRunStatus,
    AutomationTrigger,
    StepRole,
    TraceEventType,
)
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.services import automations as automation_service
from backend.tests.integration.test_ai_step_dispatch import (
    _connect_run_persona,
    _drain_background_tasks,
    _fetch_conversation_messages,
    _fetch_delivery_conversation_messages,
    _make_model,
    _make_provider,
    _mk_ai_step_block,
    _mk_delivery_block,
    _mk_edge,
    _mk_instance_for,
    _mk_step,
    _mk_trigger_block,
    _mk_user_and_automation,
    _set_supervisor_model,
    session_factory,  # noqa: F401 — pytest fixture
)

pytestmark = [
    pytest.mark.default_own_automation_persona,
    pytest.mark.usefixtures("one_retry_test_doubles"),
]

PARTIAL = "Revenue grew 12% and"


def _resolver(reason: str):
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(PARTIAL)], finish_reason=reason)

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    return _resolve


async def _run(session_factory, reason: str):
    async with session_factory() as session:
        user, automation = await _mk_user_and_automation(session)
        provider = await _make_provider(session)
        model = await _make_model(session, provider.id)
        await _set_supervisor_model(session, model.id)
        await _connect_run_persona(session, user.id, model.id)
        trigger = await _mk_step(
            session, automation, await _mk_trigger_block(session), role=StepRole.TRIGGER
        )
        step = await _mk_step(
            session,
            automation,
            await _mk_ai_step_block(session, prompt="Summarise the quarter."),
            role=StepRole.ACTION,
            output_key="summary",
        )
        delivery = await _mk_step(
            session, automation, await _mk_delivery_block(session), role=StepRole.DELIVERY
        )
        await _mk_edge(session, automation, trigger, step)
        await _mk_edge(session, automation, step, delivery)
        instance_id = await _mk_instance_for(session, automation, user)
        await session.commit()
        automation_id, trigger_id, user_id = automation.id, trigger.id, user.id

    resolve = _resolver(reason)
    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        instance_row = await db.get(AutomationInstance, instance_id)
        trigger_step = await db.get(AutomationStep, trigger_id)
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
            patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=resolve),
        ):
            await run_graph(
                db, live_automation, instance_row, trigger_step, trigger=AutomationTrigger.SCHEDULED
            )
    async with session_factory() as db:
        run = (
            await db.execute(select(AutomationRun).where(AutomationRun.instance_id == instance_id))
        ).scalar_one()
        run_snapshot = (run.status, run.cut_off_steps)
    monitoring = await _fetch_conversation_messages(session_factory, automation_id)
    delivered = await _fetch_delivery_conversation_messages(session_factory, automation_id, user_id)
    return run_snapshot, monitoring, delivered, (user_id, instance_id, automation_id)


@pytest.mark.asyncio
async def test_a_cut_off_step_keeps_its_partial_output_and_marks_the_run(session_factory):
    (status, cut_off_steps), monitoring, delivered, ids = await _run(session_factory, "length")
    user_id, _instance_id, automation_id = ids

    # The run still succeeds (kept, marked) and counts the step.
    assert status == AutomationRunStatus.SUCCESS
    assert cut_off_steps == 1
    # The monitoring thread's message is the partial plus the note.
    assistant = [c for role, c in monitoring if role == "assistant"]
    assert assistant[-1] == f"{PARTIAL}\n\n{AI_STEP_CUT_OFF_NOTE}"
    # The delivery step received the partial as the step's output unchanged,
    # and the chat thread says a step of the run was cut off.
    assert delivered[-1][1] == f"{PARTIAL}\n\n{RUN_CUT_OFF_DELIVERY_NOTE}"

    # The trace records it, written by the step's own model call.
    await _drain_background_tasks()
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AgentTraceEvent)
                    .join(AuditEvent, AuditEvent.id == AgentTraceEvent.audit_event_id)
                    .where(
                        AuditEvent.automation_id == automation_id,
                        AgentTraceEvent.event_type == TraceEventType.ANSWER_CUT_OFF.value,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [r.payload["purpose"] for r in rows] == ["tool_loop"]
    assert rows[0].payload["output_tokens"] is not None

    # Recent runs reports it.
    runs = await automation_service.list_automation_runs(user_id, automation_id, limit=10)
    assert [r.cut_off_steps for r in runs] == [1]


@pytest.mark.asyncio
async def test_a_whole_step_has_no_marker_or_note(session_factory):
    (status, cut_off_steps), monitoring, delivered, ids = await _run(session_factory, "stop")
    user_id, _instance_id, automation_id = ids
    assert (status, cut_off_steps) == (AutomationRunStatus.SUCCESS, 0)
    assert [c for role, c in monitoring if role == "assistant"][-1] == PARTIAL
    assert delivered[-1][1] == PARTIAL
    runs = await automation_service.list_automation_runs(user_id, automation_id, limit=10)
    assert [r.cut_off_steps for r in runs] == [0]
