"""Retry and Continue of a failed automation run.

Drives the REAL graph runner, the persona tool loop (a scripted pydantic-ai
``FunctionModel``; only ``resolve_model`` and the MCP transport are faked) and
the HTTP routes, on committed sessions (a run owns its connection):

    trigger -> A (AI) -> D1 (chat delivery)
                      -> B (AI, two tool calls) -> D2 (chat delivery)

A webhook request starts the run; B fails after its first tool call.

- the failed run stores, encrypted, its input, A's output, B's calls and the
  write record; the listing and the delivery thread offer Retry and Continue;
- Retry runs the automation as it is now with the original input, as a new
  linked run, and carries the "already wrote" flag;
- Continue keeps A's stored output (A and D1 do not run again), resumes B from
  its stored call (not dispatched again) and runs the rest; a Continue that
  fails again stores the combined calls;
- refusals: edited since (Continue), expired (the reaper purged it), another
  user, a run in flight, the concurrency limit;
- a successful redo clears the instance's ``error`` state.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.automations import get_manual_run_session_factory
from backend.auth.jwt import get_current_user
from backend.automations import manual_run as manual_run_module
from backend.automations.graph_runner import run_graph
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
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
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationRunDelivery,
    AutomationRunState,
    AutomationStep,
)
from backend.main import create_app
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.services.automation_runs_reaper import purge_expired_automations_run_states
from backend.tests.fixtures.persona_access import attach_server, connect
from backend.tests.integration.conftest import make_actor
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

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PAYLOAD = "PAYLOAD-4711"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Script:
    """The persona model of both AI steps. Step A answers ``A-OUT``. Step B
    makes two tool calls (``t_read`` with ``n`` 1 then 2) and answers
    ``B-OUT``; ``fail_after`` — the number of tool returns after which B
    raises instead — is what a test sets to make B fail."""

    def __init__(self) -> None:
        self.fail_after: int | None = 1
        self.prompts: list[str] = []

    def fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        first = next(
            p.content
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, UserPromptPart)
        )
        prompt = first if isinstance(first, str) else str(first)
        returns = sum(
            isinstance(p, ToolReturnPart)
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
        )
        if "STEP-A" in prompt:
            self.prompts.append(prompt)
            if returns == 0:
                return ModelResponse(parts=[ToolCallPart(tool_name="t_read", args={"n": 0})])
            return ModelResponse(parts=[TextPart(content="A-OUT")])
        self.prompts.append(prompt)
        if self.fail_after is not None and returns >= self.fail_after:
            raise RuntimeError("provider exploded")
        if returns < 2:
            return ModelResponse(parts=[ToolCallPart(tool_name="t_read", args={"n": returns + 1})])
        return ModelResponse(parts=[TextPart(content="B-OUT")])


async def _block(db, kind, subtype, *, config=None):
    block = AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=f"{subtype}-{uuid.uuid4().hex[:6]}",
        config=config or {},
        parameter_schema={},
        caps={},
        max_autonomy=MaxAutonomy.READ_ONLY if kind == AutomationBlockKind.ACTION else None,
        source="free_prompt" if kind == AutomationBlockKind.ACTION else None,
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


async def _world(session_factory):
    async with session_factory() as s:
        sup, model = await _model(s, "sup"), await _model(s, "m")
        await _set_supervisor(s, sup.id)
        server = await _server(s, {"t_read": True})
        owner, other = await _user(s), await _user(s)
        persona = await _persona(s, model.id, "P", 0)
        await attach_server(s, persona.id, server.id, ["t_read"])
        await connect(s, owner.id, persona.id)
        automation = Automation(user_id=owner.id, persona_id=persona.id, display_name="Mine")
        s.add(automation)
        await s.flush()
        trig_b = await _block(s, AutomationBlockKind.TRIGGER, AutomationBlockSubtype.SCHEDULED)
        a_block = await _block(
            s,
            AutomationBlockKind.ACTION,
            AutomationBlockSubtype.AI_STEP,
            config={"prompt_template": "STEP-A {payload}"},
        )
        b_block = await _block(
            s,
            AutomationBlockKind.ACTION,
            AutomationBlockSubtype.AI_STEP,
            config={"prompt_template": "STEP-B {a_out} {note}"},
        )
        d_block = await _block(s, AutomationBlockKind.DELIVERY, "chat")
        trigger = AutomationStep(
            automation_id=automation.id, block_id=trig_b.id, role=StepRole.TRIGGER, position=0
        )
        a = AutomationStep(
            automation_id=automation.id,
            block_id=a_block.id,
            role=StepRole.ACTION,
            position=1,
            output_key="a",
            params={"payload": "{trigger.webhook_payload}"},
        )
        d1 = AutomationStep(
            automation_id=automation.id, block_id=d_block.id, role=StepRole.DELIVERY, position=2
        )
        b = AutomationStep(
            automation_id=automation.id,
            block_id=b_block.id,
            role=StepRole.ACTION,
            position=3,
            params={"a_out": "{a}", "note": "orig"},
        )
        d2 = AutomationStep(
            automation_id=automation.id, block_id=d_block.id, role=StepRole.DELIVERY, position=4
        )
        s.add_all([trigger, a, d1, b, d2])
        await s.flush()
        s.add_all(
            AutomationEdge(automation_id=automation.id, from_step_id=x.id, to_step_id=y.id)
            for x, y in [(trigger, a), (a, d1), (a, b), (b, d2)]
        )
        instance = await _instance(s, automation, owner)
        await s.commit()
        return {
            "sup": sup.id,
            "model": model.id,
            "owner": owner.id,
            "other": other.id,
            "automation": automation.id,
            "instance": instance.id,
            "trigger": trigger.id,
            "b": b.id,
        }


class Harness:
    def __init__(self, session_factory, ids) -> None:
        self.session_factory = session_factory
        self.ids = ids
        self.script = Script()
        self.models = _Models()
        self.models.supervisor(ids["sup"])
        self.models.by_id[ids["model"]] = FunctionModel(self.script.fn)
        self.mcp_calls: list[str] = []

    def patched(self):
        p1, p2, p3 = _patched(self.models, self.mcp_calls)
        return p1, p2, p3

    async def run_webhook(self, payload: str = PAYLOAD) -> None:
        async with self.session_factory() as s:
            automation = await s.get(Automation, self.ids["automation"])
            instance = await s.get(AutomationInstance, self.ids["instance"])
            trigger = await s.get(AutomationStep, self.ids["trigger"])
            await run_graph(
                s,
                automation,
                instance,
                trigger,
                trigger=AutomationTrigger.WEBHOOK,
                extra_context={"webhook_payload": payload},
            )

    async def runs(self) -> list[AutomationRun]:
        async with self.session_factory() as s:
            return list(
                (
                    await s.execute(
                        select(AutomationRun)
                        .where(AutomationRun.instance_id == self.ids["instance"])
                        .order_by(AutomationRun.started_at)
                    )
                )
                .scalars()
                .all()
            )

    async def instance(self) -> AutomationInstance:
        async with self.session_factory() as s:
            return await s.get(AutomationInstance, self.ids["instance"])

    def client(self, user_id=None) -> AsyncClient:
        app = create_app()

        async def _user_override():
            async with self.session_factory() as s:
                from backend.db.models.identity import User

                return make_actor(await s.get(User, user_id or self.ids["owner"]))

        app.dependency_overrides[get_current_user] = _user_override
        app.dependency_overrides[get_manual_run_session_factory] = lambda: self.session_factory
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def list_runs(self, client) -> list[dict]:
        r = await client.get(f"/api/automations/{self.ids['automation']}/runs")
        assert r.status_code == 200, r.text
        return r.json()

    async def post(self, client, run_id, what):
        r = await client.post(f"/api/automations/{self.ids['automation']}/runs/{run_id}/{what}")
        await drain()
        return r

    async def stored(self, run_id) -> AutomationRunState | None:
        async with self.session_factory() as s:
            return await s.get(AutomationRunState, run_id)


async def drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = list(manual_run_module._in_flight)
    if pending:
        await asyncio.gather(*pending)
    other = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if other:
        await asyncio.gather(*other, return_exceptions=True)


async def _failed_world(session_factory):
    ids = await _world(session_factory)
    h = Harness(session_factory, ids)
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        await h.run_webhook()
    (failed,) = await h.runs()
    assert failed.status == AutomationRunStatus.ERROR
    return h, failed


async def _deliveries(session_factory, run_id) -> int:
    async with session_factory() as s:
        return len(
            (
                await s.execute(
                    select(AutomationRunDelivery).where(AutomationRunDelivery.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_a_failed_webhook_run_stores_its_state_encrypted_and_offers_both(session_factory):
    h, failed = await _failed_world(session_factory)
    assert failed.error_code == "internal_error"
    # A and B each dispatched one call before B failed.
    assert h.mcp_calls == ["t_read", "t_read"]

    state = await h.stored(failed.id)
    assert state is not None and state.wrote is True
    assert state.input_context and state.step_outputs and state.failed_step and state.writes
    # Encrypted: no plaintext of the input, the outputs or the calls.
    for blob in (state.input_context, state.step_outputs, state.failed_step, state.writes):
        assert PAYLOAD.encode() not in bytes(blob)
        assert b"A-OUT" not in bytes(blob)
        assert b"t_read" not in bytes(blob)

    async with h.client() as c:
        (row,) = await h.list_runs(c)
    assert (row["can_retry"], row["can_continue"], row["wrote"]) == (True, True, True)
    assert row["wrote_tools"] == ["chat delivery"]


@pytest.mark.asyncio
async def test_retry_replays_the_input_as_a_new_linked_run_and_clears_the_error(session_factory):
    h, failed = await _failed_world(session_factory)
    assert (await h.instance()).status == AutomationStatus.ERROR
    h.script.fail_after = None
    h.script.prompts.clear()
    h.mcp_calls.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            r = await h.post(c, failed.id, "retry")
            assert r.status_code == 202, r.text
            listed = await h.list_runs(c)

    new = next(x for x in listed if x["id"] != str(failed.id))
    assert new["status"] == AutomationRunStatus.SUCCESS
    assert new["retry_of_run_id"] == str(failed.id) and new["continue_of_run_id"] is None
    assert new["trigger"] == AutomationTrigger.WEBHOOK
    # The original webhook request reached A's prompt again, and everything
    # re-ran: A's call and both of B's.
    assert any(PAYLOAD in p for p in h.script.prompts)
    assert h.mcp_calls == ["t_read", "t_read", "t_read"]
    # Both deliveries.
    assert await _deliveries(session_factory, uuid.UUID(new["id"])) == 2
    inst = await h.instance()
    assert inst.status == AutomationStatus.ACTIVE and inst.last_error is None


@pytest.mark.asyncio
async def test_continue_keeps_finished_steps_and_does_not_redispatch_stored_calls(
    session_factory,
):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    h.script.prompts.clear()
    h.mcp_calls.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            r = await h.post(c, failed.id, "continue")
            assert r.status_code == 202, r.text
            listed = await h.list_runs(c)

    new = next(x for x in listed if x["id"] != str(failed.id))
    assert new["status"] == AutomationRunStatus.SUCCESS
    assert new["continue_of_run_id"] == str(failed.id) and new["retry_of_run_id"] is None
    # A did not run again (its prompt was never sent), and B's first call came
    # from the store: only its SECOND call was dispatched.
    assert not any("STEP-A" in p for p in h.script.prompts)
    assert h.mcp_calls == ["t_read"]
    # B saw A's stored output and the original input's consequences.
    assert any("A-OUT" in p for p in h.script.prompts)
    # D1 had delivered in the failed run: only D2 delivers now.
    assert await _deliveries(session_factory, uuid.UUID(new["id"])) == 1
    inst = await h.instance()
    assert inst.status == AutomationStatus.ACTIVE and inst.last_error is None
    # A successful run stores nothing.
    assert await h.stored(uuid.UUID(new["id"])) is None


@pytest.mark.asyncio
async def test_a_failed_continue_stores_the_combined_state_and_can_be_continued_again(
    session_factory,
):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = 2  # the continued B makes its second call, then fails
    h.mcp_calls.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            assert (await h.post(c, failed.id, "continue")).status_code == 202
            runs = await h.runs()
            second = next(r for r in runs if r.continue_of_run_id == failed.id)
            assert second.status == AutomationRunStatus.ERROR
            # Only the second call was dispatched; the first came from the store.
            assert h.mcp_calls == ["t_read"]
            listed = await h.list_runs(c)
            row = next(x for x in listed if x["id"] == str(second.id))
            assert (row["can_retry"], row["can_continue"]) == (True, True)
            # D1 (delivered by the first run) is kept, not repeated - and the
            # write record carries it on, so a Retry of this run still warns.
            assert (row["wrote"], row["wrote_tools"]) == (True, ["chat delivery"])

            # Continue the continuation: both calls come from the store.
            h.script.fail_after = None
            h.mcp_calls.clear()
            assert (await h.post(c, second.id, "continue")).status_code == 202
            assert h.mcp_calls == []
    third = next(r for r in await h.runs() if r.continue_of_run_id == second.id)
    assert third.status == AutomationRunStatus.SUCCESS


@pytest.mark.asyncio
async def test_continue_is_refused_after_an_edit_but_retry_runs_the_edited_graph(session_factory):
    h, failed = await _failed_world(session_factory)
    async with session_factory() as s:
        # The user's own edit of the step: their instance's overlay.
        await s.execute(
            update(AutomationInstanceStep)
            .where(AutomationInstanceStep.step_id == h.ids["b"])
            .values(params={"a_out": "{a}", "note": "EDITED"})
        )
        await s.commit()
    h.script.fail_after = None
    h.script.prompts.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            (row,) = await h.list_runs(c)
            assert (row["can_retry"], row["can_continue"]) == (True, False)
            r = await h.post(c, failed.id, "continue")
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "rerun_graph_edited"
            r = await h.post(c, failed.id, "retry")
            assert r.status_code == 202
    # Retry ran the automation as it is NOW.
    assert any("EDITED" in p for p in h.script.prompts)


@pytest.mark.asyncio
async def test_after_seven_days_the_reaper_purges_the_state_and_the_buttons_go(session_factory):
    h, failed = await _failed_world(session_factory)
    async with session_factory() as s:
        await s.execute(
            update(AutomationRunState)
            .where(AutomationRunState.run_id == failed.id)
            .values(stored_at=datetime.now(UTC) - timedelta(days=7, minutes=1))
        )
        await s.execute(
            update(AutomationRun)
            .where(AutomationRun.id == failed.id)
            .values(finished_at=datetime.now(UTC) - timedelta(days=7, minutes=1))
        )
        await s.commit()
    assert await purge_expired_automations_run_states() >= 1
    assert await h.stored(failed.id) is None
    async with h.client() as c:
        (row,) = await h.list_runs(c)
        assert (row["can_retry"], row["can_continue"]) == (False, False)
        for what in ("retry", "continue"):
            r = await h.post(c, failed.id, what)
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "rerun_expired"


@pytest.mark.asyncio
async def test_a_recent_state_survives_the_reaper(session_factory):
    h, failed = await _failed_world(session_factory)
    await purge_expired_automations_run_states()
    assert await h.stored(failed.id) is not None


@pytest.mark.asyncio
async def test_only_the_owner_may_retry_or_continue(session_factory):
    h, failed = await _failed_world(session_factory)
    async with h.client(h.ids["other"]) as c:
        for what in ("retry", "continue"):
            r = await h.post(c, failed.id, what)
            assert r.status_code == 404
        assert (await c.get(f"/api/automations/{h.ids['automation']}/runs")).status_code == 404
    assert len(await h.runs()) == 1


@pytest.mark.asyncio
async def test_a_run_in_flight_and_the_concurrency_limit_are_respected(session_factory):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            # The concurrency limit: a 429, nothing started.
            with patch.object(manual_run_module, "RUN_CONCURRENCY_LIMIT", 0):
                r = await h.post(c, failed.id, "retry")
            assert r.status_code == 429
            # The per-instance lock held elsewhere: a 409.
            lock_engine = create_async_engine(ASYNC_URL)
            lock_conn = await lock_engine.connect()
            lock_session = AsyncSession(bind=lock_conn, expire_on_commit=False)
            try:
                assert await try_acquire_run_lock(lock_session, h.ids["instance"])
                r = await h.post(c, failed.id, "continue")
                assert r.status_code == 409
                assert r.json()["detail"]["code"] == "rerun_run_active"
            finally:
                await release_run_lock(lock_session, h.ids["instance"])
                await lock_session.close()
                await lock_conn.close()
                await lock_engine.dispose()
            assert len(await h.runs()) == 1


@pytest.mark.asyncio
async def test_a_successful_or_running_run_offers_nothing(session_factory):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        await h.run_webhook()
        async with h.client() as c:
            ok = next(r for r in await h.runs() if r.status == AutomationRunStatus.SUCCESS)
            r = await h.post(c, ok.id, "retry")
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "rerun_not_allowed"


@pytest.mark.asyncio
async def test_the_delivery_thread_message_of_the_failed_run_carries_the_actions(session_factory):
    h, failed = await _failed_world(session_factory)
    async with h.client() as c:
        (row,) = await h.list_runs(c)
        assert row["conversation_id"] is not None
        r = await c.get(f"/api/conversations/{row['conversation_id']}")
        assert r.status_code == 200, r.text
        messages = r.json()["messages"]
    tagged = [m for m in messages if m["run_retry"] is not None]
    assert len(tagged) == 1 and tagged[0] is messages[-1]
    assert tagged[0]["run_retry"] == {
        "automation_id": str(h.ids["automation"]),
        "run_id": str(failed.id),
        "can_retry": True,
        "can_continue": True,
        "wrote": True,
        "wrote_tools": ["chat delivery"],
    }


# ---------------------------------------------------------------------------
# Non-retryable failures, latest attempt only, re-checks at run start,
# and the files of replayed steps.
# ---------------------------------------------------------------------------


def _blocked(kind: str):
    from backend.agents.supervisor import SupervisorResult

    async def _fake(**_kwargs):
        if kind == "policy":
            return SupervisorResult(response="refused", policy_blocked=True)
        return SupervisorResult(response="?", clarification_request="which one?")

    return _fake


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "status", "code"),
    [
        ("policy", AutomationRunStatus.POLICY_BLOCKED, "policy_blocked"),
        ("clarify", AutomationRunStatus.CLARIFICATION, "clarification_needed"),
    ],
)
async def test_a_policy_blocked_or_clarification_run_stores_no_state_and_offers_nothing(
    session_factory, kind, status, code
):
    ids = await _world(session_factory)
    h = Harness(session_factory, ids)
    p1, p2, p3 = h.patched()
    with p1, p2, p3, patch("backend.automations.runner.run_free_prompt_step", _blocked(kind)):
        await h.run_webhook()
    (run,) = await h.runs()
    assert (run.status, run.error_code) == (status, code)
    assert await h.stored(run.id) is None
    async with h.client() as c:
        (row,) = await h.list_runs(c)
        assert (row["can_retry"], row["can_continue"]) == (False, False)
        for what in ("retry", "continue"):
            r = await h.post(c, run.id, what)
            assert (r.status_code, r.json()["detail"]["code"]) == (409, "rerun_not_allowed")


async def _plan(h, run_id, kind):
    from backend.services import automation_run_actions as actions

    return await actions.plan_rerun(h.ids["owner"], h.ids["automation"], run_id, kind)


@pytest.mark.asyncio
async def test_once_a_continue_started_the_source_offers_neither_button(session_factory):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            assert (await h.post(c, failed.id, "continue")).status_code == 202
            h.mcp_calls.clear()
            runs_before = len(await h.runs())
            # The source lost its buttons in the listing...
            listed = {x["id"]: x for x in await h.list_runs(c)}
            assert (
                listed[str(failed.id)]["can_retry"],
                listed[str(failed.id)]["can_continue"],
            ) == (
                False,
                False,
            )
            # ... and a second click on it is refused, running nothing.
            for what in ("continue", "retry"):
                r = await h.post(c, failed.id, what)
                assert (r.status_code, r.json()["detail"]["code"]) == (409, "rerun_not_allowed")
            assert h.mcp_calls == []
            assert len(await h.runs()) == runs_before


@pytest.mark.asyncio
async def test_a_continue_after_a_successful_retry_of_the_same_run_is_refused(session_factory):
    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        async with h.client() as c:
            assert (await h.post(c, failed.id, "retry")).status_code == 202
            h.mcp_calls.clear()
            r = await h.post(c, failed.id, "continue")
            assert (r.status_code, r.json()["detail"]["code"]) == (409, "rerun_not_allowed")
            assert h.mcp_calls == []


@pytest.mark.asyncio
async def test_two_plans_of_one_source_start_at_most_one_redo(session_factory):
    from backend.services.errors import ConflictError

    h, failed = await _failed_world(session_factory)
    h.script.fail_after = None
    plan_a = await _plan(h, failed.id, "continue")
    plan_b = await _plan(h, failed.id, "continue")  # both clicks passed the plan
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        h.mcp_calls.clear()
        assert await manual_run_module.start_manual_run(
            h.ids["automation"], session_factory=session_factory, rerun=plan_a
        )
        await drain()
        assert h.mcp_calls == ["t_read"]
        with pytest.raises(ConflictError):
            await manual_run_module.start_manual_run(
                h.ids["automation"], session_factory=session_factory, rerun=plan_b
            )
        await drain()
        assert h.mcp_calls == ["t_read"]
    assert len([r for r in await h.runs() if r.continue_of_run_id == failed.id]) == 1


@pytest.mark.asyncio
async def test_a_continue_edited_between_plan_and_start_is_refused_with_nothing_run(
    session_factory,
):
    import dataclasses

    h, failed = await _failed_world(session_factory)
    plan = dataclasses.replace(await _plan(h, failed.id, "continue"), graph_fingerprint="stale")
    h.mcp_calls.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        assert await manual_run_module.start_manual_run(
            h.ids["automation"], session_factory=session_factory, rerun=plan
        )
        await drain()
    refused = next(r for r in await h.runs() if r.continue_of_run_id == failed.id)
    assert (refused.status, refused.error_code) == (AutomationRunStatus.ERROR, "rerun_graph_edited")
    assert "edited" in (refused.error or "")
    assert h.mcp_calls == []
    # Nothing was consumed: the source still offers Retry.
    assert await h.stored(failed.id) is not None


@pytest.mark.asyncio
async def test_continue_is_not_offered_when_another_persona_would_run_the_step(session_factory):
    import dataclasses

    h, failed = await _failed_world(session_factory)
    async with session_factory() as s:
        await s.execute(
            update(AutomationRunState)
            .where(AutomationRunState.run_id == failed.id)
            .values(failed_persona_id=uuid.uuid4())
        )
        await s.commit()
    async with h.client() as c:
        (row,) = await h.list_runs(c)
        assert (row["can_retry"], row["can_continue"]) == (True, False)
        r = await h.post(c, failed.id, "continue")
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "rerun_not_allowed")

    # And a persona that changes between plan and start refuses the run.
    async with session_factory() as s:
        await s.execute(
            update(AutomationRunState)
            .where(AutomationRunState.run_id == failed.id)
            .values(failed_persona_id=(await _own_persona(s, h)))
        )
        await s.commit()
    plan = await _plan(h, failed.id, "continue")
    plan = dataclasses.replace(
        plan, resume=dataclasses.replace(plan.resume, persona_id=uuid.uuid4())
    )
    h.mcp_calls.clear()
    p1, p2, p3 = h.patched()
    with p1, p2, p3:
        assert await manual_run_module.start_manual_run(
            h.ids["automation"], session_factory=session_factory, rerun=plan
        )
        await drain()
    refused = next(r for r in await h.runs() if r.continue_of_run_id == failed.id)
    assert refused.error_code == "rerun_persona_changed"
    assert h.mcp_calls == []


async def _own_persona(s, h):
    return (await s.get(Automation, h.ids["automation"])).persona_id


async def _store_files(h, failed, *, make_row: bool = True) -> uuid.UUID:
    """Make the failed run's stored outputs carry one delivered file."""
    import json

    from backend.db.models.conversations import MessageAttachment
    from backend.services._automations_run_state import open_run_state
    from backend.services._conversations_crypto import encrypt_message_content

    async with h.session_factory() as s:
        state = await s.get(AutomationRunState, failed.id)
        opened = await open_run_state(s, state, h.ids["owner"])
        att_id = uuid.uuid4()
        if make_row:
            s.add(
                MessageAttachment(
                    id=att_id,
                    user_id=h.ids["owner"],
                    media_type="text/csv",
                    data=b"x",
                    byte_size=1,
                    filename="report.csv",
                    origin="sandbox_output",
                )
            )
        blob = json.dumps(
            {"v": 1, "outputs": opened.outputs, "files": [[str(att_id), "report.csv"]]}
        )
        state.step_outputs = await encrypt_message_content(s, blob, h.ids["owner"])
        await s.commit()
    return att_id


@pytest.mark.asyncio
async def test_a_continue_reregisters_the_files_finished_steps_delivered(session_factory):
    from backend.automations import graph_runner

    h, failed = await _failed_world(session_factory)
    att_id = await _store_files(h, failed)
    h.script.fail_after = None
    seen: list = []
    real = graph_runner._deliver_message

    async def spy(*args, **kwargs):
        seen.append(kwargs.get("copy_files"))
        return await real(*args, **kwargs)

    p1, p2, p3 = h.patched()
    with p1, p2, p3, patch.object(graph_runner, "_deliver_message", spy):
        async with h.client() as c:
            assert (await h.post(c, failed.id, "continue")).status_code == 202
    # D2 (the only delivery that runs) attaches the replayed step's file.
    assert [att_id] in seen


@pytest.mark.asyncio
async def test_a_continue_whose_earlier_file_is_gone_is_refused_but_retry_runs(session_factory):
    h, failed = await _failed_world(session_factory)
    await _store_files(h, failed, make_row=False)
    async with h.client() as c:
        r = await h.post(c, failed.id, "continue")
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "rerun_not_allowed")
        h.script.fail_after = None
        p1, p2, p3 = h.patched()
        with p1, p2, p3:
            assert (await h.post(c, failed.id, "retry")).status_code == 202


@pytest.mark.asyncio
async def test_a_failed_run_keeps_the_files_its_registry_holds():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from backend.automations import graph_runner
    from backend.environments.context import RunFile, run_output_files

    att = uuid.uuid4()
    captured: list = []

    async def fake_run_graph(*_a, record, **_k):
        run_output_files.get().add([RunFile(attachment_id=att, name="report.csv")])
        record.failure = RuntimeError("boom")

    async def capture(_db, _run, _owner, record, _rerun):
        captured.append(list(record.files))

    with (
        patch.object(graph_runner, "_run_graph", fake_run_graph),
        patch.object(graph_runner, "_store_run_state", capture),
        patch.object(graph_runner, "_end_run_sessions", AsyncMock()),
    ):
        await graph_runner.run_graph(
            None,
            None,
            SimpleNamespace(user_id=uuid.uuid4()),
            None,  # type: ignore[arg-type]
        )
    assert captured == [[(att, "report.csv")]]
