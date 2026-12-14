"""Integration tests for the Admin Control tool registry + safety wrapper.

Covers, directly (no LLM/agent loop involved):

  1. The two read-only tools (``list_automation_blocks`` / ``get_automation_block``)
     execute via the service layer and each write ONE ``audit_trace_events``
     row, ``actor="admin_agent"``, status ``success``.
  2. ``get_automation_block`` on an unknown id returns a clean ``error``
     ``AdminToolResult`` — NOT a raised exception — and audits ``status=error``.
  3. The confirm-gate seam: a stub ``mutating=True`` tool with ``confirmed=False``
     returns ``confirm_required`` and does NOT execute the handler (proven via a
     side-effect flag); ``confirmed=True`` executes it.
  4. No ``audit_admin_actions`` row is written by any read-only or
     confirm-denied call — that ledger is separate (mutating + confirmed writes only).
  5. The ``on_success_ui`` -> ``AgentAction`` resolution
     mechanism: a stub tool declaring ``on_success_ui`` gets its effect
     resolved into ``AdminToolAuditCtx.actions`` on success (navigate literal,
     navigate via ``Ref``, focus via ``Ref``); a failed call contributes no
     action; the two REAL read-only tools (``list_automation_blocks`` /
     ``get_automation_block``) still declare ``on_success_ui=None`` — reads
     must never auto-navigate.

Mirrors the fixture/session pattern established in
``test_automation_blocks_service.py``: a per-test
transactional ``db`` session published via ``_current_test_session`` so the
patched telemetry-writer's app-routed reads/writes... actually the telemetry
writer uses its OWN per-call engine (``_PerCallSessionFactory`` in
``conftest.py``, autouse), i.e. a real, separate connection that commits for
real. Under Postgres's default READ COMMITTED isolation, a fresh statement on
the test's own open transaction sees anything already committed elsewhere by
the time it runs — so awaiting the writer's fire-and-forget background task
(``asyncio.gather`` over the newly-scheduled tasks, the pattern used in
``test_telemetry.py``) before querying via the ``db`` fixture is sufficient;
no second engine/session is needed in this file.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.actions import FocusElement, NavigateTo
from backend.admin_agent.tools.registry import (
    AdminTool,
    Ref,
    UiEffect,
    get_admin_tool,
    list_admin_tools,
)
from backend.admin_agent.tools.results import AdminToolResult
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, _resolve_ui_effect, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AiStepSource,
    AutomationBlockKind,
    TraceEventType,
)
from backend.db.models.automations import AutomationBlock
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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
# Session factory for committed reads/writes (mutating-tool tests) — mirrors
# test_automation_blocks_service.py's pattern: any
# call that reaches a REAL service commit (create/update/delete_automation_
# block) must not use the rolled-back `db` fixture — the service's own
# `db.commit()` would commit through the fixture's outer transaction (this
# session IS bound to that connection), defeating the "rolled back after the
# test" assumption, AND write_admin_action's fire-and-forget writer opens
# its OWN session that can't see an uncommitted admin user for its FK.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    """Create an admin User in a committed session (visible to other
    sessions, e.g. write_admin_action's own)."""
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_committed_block(
    session_factory: async_sessionmaker,
    *,
    kind: str = AutomationBlockKind.ACTION,
    subtype: str = "ai_step",
    display_name: str | None = None,
    enabled: bool = True,
) -> AutomationBlock:
    # ai_step Source: default to free_prompt for the
    # (action, ai_step) default pair, matching test_admin_automation_blocks.py's
    # _make_block — NULL for every other (kind, subtype).
    source = (
        AiStepSource.FREE_PROMPT
        if kind == AutomationBlockKind.ACTION and subtype == "ai_step"
        else None
    )
    async with session_factory() as s:
        block = AutomationBlock(
            kind=kind,
            subtype=subtype,
            display_name=display_name or f"block-{uuid.uuid4()}",
            enabled=enabled,
            source=source,
        )
        s.add(block)
        await s.commit()
        await s.refresh(block)
        return block


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks complete before asserting
    (mirrors test_admin_agent_tool_loop.py's helper of the same name)."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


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


async def _make_block(
    db: AsyncSession,
    *,
    kind: str = AutomationBlockKind.ACTION,
    subtype: str = "ai_step",
    display_name: str | None = None,
    enabled: bool = True,
    max_autonomy: str | None = "read_only",
) -> AutomationBlock:
    source = (
        AiStepSource.FREE_PROMPT
        if kind == AutomationBlockKind.ACTION and subtype == "ai_step"
        else None
    )
    block = AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=display_name or f"block-{uuid.uuid4()}",
        enabled=enabled,
        max_autonomy=max_autonomy,
        source=source,
    )
    db.add(block)
    await db.flush()
    return block


async def _run_and_drain(*args, **kwargs) -> AdminToolResult:
    """Call ``run_admin_tool`` and await its fire-and-forget audit write.

    ``write_trace_event`` schedules a background ``asyncio.create_task`` for
    the actual insert and returns immediately (see ``telemetry/writer.py``).
    Snapshot the task set before the call and await whatever got scheduled
    during it, mirroring ``test_telemetry.py``'s established pattern.
    """
    before = asyncio.all_tasks()
    result = await run_admin_tool(*args, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


async def _trace_rows(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    result = await db.execute(
        select(AgentTraceEvent)
        .where(AgentTraceEvent.audit_event_id == audit_event_id)
        .order_by(AgentTraceEvent.sequence)
    )
    return [r[0] for r in result.all()]


# ---------------------------------------------------------------------------
# 1. Read-only tools execute via the service layer + audit success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_automation_blocks_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    block_a = await _make_block(db, display_name="Alpha")
    block_b = await _make_block(db, display_name="Beta", enabled=False)

    tool = get_admin_tool("list_automation_blocks")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.error is None
    ids = {b.id for b in result.payload}
    assert block_a.id in ids
    assert block_b.id in ids

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.actor == "admin_agent"
    assert row.event_type == TraceEventType.TOOL_RESULT
    assert row.payload["tool"] == "list_automation_blocks"
    assert row.payload["status"] == "success"


@pytest.mark.asyncio
async def test_get_automation_block_tool_executes_and_audits_success(db):
    admin = await _make_admin_user(db)
    block = await _make_block(
        db, display_name="Daily Digest", kind=AutomationBlockKind.DELIVERY, subtype="chat"
    )

    tool = get_admin_tool("get_automation_block")
    assert tool is not None
    assert tool.mutating is False

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"block_id": str(block.id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload.id == block.id
    assert result.payload.display_name == "Daily Digest"

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["status"] == "success"
    assert rows[0].payload["tool"] == "get_automation_block"


# ---------------------------------------------------------------------------
# 2. Not-found -> clean error RESULT, not a raised exception; audited as error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_automation_block_unknown_id_returns_clean_error_result(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("get_automation_block")
    assert tool is not None

    unknown_id = uuid.uuid4()
    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    # Must return a result, never raise — this is the whole point of the
    # wrapper mapping ServiceError -> AdminToolResult.
    result = await _run_and_drain(tool, {"block_id": str(unknown_id)}, actor=admin, audit_ctx=ctx)

    assert result.status == "error"
    assert result.payload is None
    assert result.error is not None
    assert "not found" in result.error.lower()

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    assert rows[0].event_type == TraceEventType.ERROR
    assert rows[0].payload["status"] == "error"
    assert rows[0].payload["tool"] == "get_automation_block"


# ---------------------------------------------------------------------------
# 3. Confirm-gate seam (stub mutating=True tool — proves the hook works)
# ---------------------------------------------------------------------------


class _StubInput(BaseModel):
    pass


def _make_stub_mutating_tool(executed: dict) -> AdminTool:
    async def _handler(args: _StubInput, *, actor):
        executed["called"] = True
        return {"ok": True}

    return AdminTool(
        name="__test_stub_mutating_tool__",
        mutating=True,
        handler=_handler,
        input_model=_StubInput,
    )


@pytest.mark.asyncio
async def test_confirm_gate_blocks_mutating_tool_without_confirmation(db):
    admin = await _make_admin_user(db)
    executed: dict = {}
    tool = _make_stub_mutating_tool(executed)

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx, confirmed=False)

    assert result.status == "confirm_required"
    assert "confirmed" not in executed  # handler side-effect never ran
    assert executed == {}

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].actor == "admin_agent"
    # The dedicated ADMIN_CONFIRM event type, NOT the original
    # interim AUTONOMY_DENIED reuse.
    assert rows[0].event_type == TraceEventType.ADMIN_CONFIRM
    assert rows[0].payload["status"] == "confirm_required"
    assert rows[0].payload["tool"] == "__test_stub_mutating_tool__"
    assert rows[0].payload["mutating"] is True


@pytest.mark.asyncio
async def test_confirm_gate_allows_mutating_tool_when_confirmed(db):
    admin = await _make_admin_user(db)
    executed: dict = {}
    tool = _make_stub_mutating_tool(executed)

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx, confirmed=True)

    assert result.status == "success"
    assert executed.get("called") is True
    assert result.payload == {"ok": True}

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1
    assert rows[0].event_type == TraceEventType.TOOL_RESULT
    assert rows[0].payload["status"] == "success"


# ---------------------------------------------------------------------------
# 4. No audit_admin_actions row written by any read-only/confirm-denied call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_admin_action_row_written_by_read_only_or_confirm_denied_calls(db):
    admin = await _make_admin_user(db)
    block = await _make_block(db)

    list_tool = get_admin_tool("list_automation_blocks")
    get_tool = get_admin_tool("get_automation_block")
    executed: dict = {}
    mutating_tool = _make_stub_mutating_tool(executed)

    await _run_and_drain(list_tool, {}, actor=admin, audit_ctx=AdminToolAuditCtx(uuid.uuid4()))
    await _run_and_drain(
        get_tool,
        {"block_id": str(block.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(uuid.uuid4()),
    )
    await _run_and_drain(
        get_tool,
        {"block_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(uuid.uuid4()),
    )
    await _run_and_drain(
        mutating_tool,
        {},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(uuid.uuid4()),
        confirmed=False,
    )

    rows = (await db.execute(select(AdminAction))).scalars().all()
    assert rows == []


# ---------------------------------------------------------------------------
# 5. on_success_ui -> AgentAction resolution mechanism
# ---------------------------------------------------------------------------


def _make_stub_tool_with_ui_effect(
    *, on_success_ui: UiEffect, result: object, name: str = "__test_stub_ui_effect_tool__"
) -> AdminTool:
    async def _handler(args: _StubInput, *, actor):
        return result

    return AdminTool(
        name=name,
        mutating=False,
        handler=_handler,
        input_model=_StubInput,
        on_success_ui=on_success_ui,
    )


@pytest.mark.asyncio
async def test_on_success_ui_navigate_ref_resolves_into_navigate_to_action(db):
    """A stub tool whose on_success_ui.navigate is a Ref into the handler's
    result gets that Ref resolved and a NavigateTo action appended to the
    turn's accumulator."""
    admin = await _make_admin_user(db)
    tool = _make_stub_tool_with_ui_effect(
        on_success_ui=UiEffect(navigate=Ref("result.route")),
        result={"acknowledged": "ok", "route": "/admin/automations"},
    )
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert ctx.actions == [NavigateTo(route="/admin/automations")]


@pytest.mark.asyncio
async def test_on_success_ui_navigate_literal_string_resolves_directly(db):
    """A literal (non-Ref) navigate value is used as-is."""
    admin = await _make_admin_user(db)
    tool = _make_stub_tool_with_ui_effect(
        on_success_ui=UiEffect(navigate="/admin/access"),
        result={"whatever": "ignored"},
    )
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert ctx.actions == [NavigateTo(route="/admin/access")]


@pytest.mark.asyncio
async def test_on_success_ui_focus_ref_resolves_into_focus_element_action(db):
    """A focus Ref pulled off the result becomes a FocusElement action with a
    data-agent-id selector (the same selector convention useAgentActions.ts's
    domFocus/domPrefill already use)."""
    admin = await _make_admin_user(db)
    new_id = str(uuid.uuid4())
    tool = _make_stub_tool_with_ui_effect(
        on_success_ui=UiEffect(focus=Ref("result.id")),
        result={"id": new_id},
    )
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert ctx.actions == [FocusElement(selector=f'[data-agent-id="{new_id}"]')]


@pytest.mark.asyncio
async def test_on_success_ui_not_resolved_on_error(db):
    """A tool declaring on_success_ui that fails (ServiceError) must NOT
    contribute an action — resolution only fires in the success branch."""
    admin = await _make_admin_user(db)

    async def _failing_handler(args: _StubInput, *, actor):
        from backend.services.errors import ServiceError

        raise ServiceError("boom")

    tool = AdminTool(
        name="__test_stub_failing_ui_effect_tool__",
        mutating=False,
        handler=_failing_handler,
        input_model=_StubInput,
        on_success_ui=UiEffect(navigate=Ref("result.route")),
    )
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    result = await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert result.status == "error"
    assert ctx.actions == []


@pytest.mark.asyncio
async def test_no_on_success_ui_contributes_no_action(db):
    """A tool with on_success_ui=None (the default) never appends anything —
    the baseline every existing tool relies on."""
    admin = await _make_admin_user(db)
    tool = _make_stub_tool_with_ui_effect(
        on_success_ui=UiEffect(),  # all fields None
        result={"route": "/admin/automations"},
    )
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    await _run_and_drain(tool, {}, actor=admin, audit_ctx=ctx)

    assert ctx.actions == []


def test_all_registered_focus_effects_resolve_alongside_navigate():
    """Registry-driven regression test — NOT a stub.

    The bug this closes: every one of the six real ``create_*`` write tools
    declares BOTH ``navigate`` (a literal route) and ``focus=Ref("result.id")``
    on ``on_success_ui``. The pre-fix ``_resolve_ui_effect`` checked
    ``navigate`` first and returned immediately on a match, so ``focus`` was
    dead code for every real tool in the registry — no ``FocusElement`` was
    EVER emitted, even though a hand-written stub declaring ``focus`` alone
    (see ``test_on_success_ui_focus_ref_resolves_into_focus_element_action``
    above) made it look like the mechanism worked. Iterating the real
    registry — not a stub tool that conveniently avoids the collision — is
    what catches it.

    Mutation check performed by hand while writing this fix: reverting
    ``_resolve_ui_effect`` to return on the first match turns this test red
    (asserts ``navigate_action_expected`` below); the extend-both fix turns
    it green.
    """
    tools_with_focus = [
        tool
        for tool in list_admin_tools()
        if tool.on_success_ui is not None and tool.on_success_ui.focus is not None
    ]
    # Sanity: the six create_* tools must actually
    # be present, or this test would vacuously pass on an empty registry.
    assert {t.name for t in tools_with_focus} == {
        "create_model",
        "create_automation_block",
        "create_skill",
        "create_local_mcp_server",
        "create_mcp_server",
        "create_persona",
        "create_blueprint",
        "save_blueprint_graph",
        "create_user",
        "create_model_chain",
        "rename_model_chain",
        "set_model_chain_members",
        "create_environment",
    }

    fake_id = str(uuid.uuid4())
    fake_result = {"id": fake_id, "route": "/should-not-be-used"}
    for tool in tools_with_focus:
        navigate_action_expected = tool.on_success_ui.navigate is not None

        actions = _resolve_ui_effect(tool.on_success_ui, fake_result)

        focus_actions = [a for a in actions if isinstance(a, FocusElement)]
        assert focus_actions, (
            f"{tool.name!r} declares on_success_ui.focus but no FocusElement "
            f"was resolved from {actions!r}"
        )
        assert focus_actions == [FocusElement(selector=f'[data-agent-id="{fake_id}"]')]
        if navigate_action_expected:
            # navigate must come first, focus after — order matches the
            # docstring contract and lets the frontend navigate before it
            # tries to focus.
            assert isinstance(actions[0], NavigateTo)
            assert isinstance(actions[-1], FocusElement)
            assert len(actions) == 2


def test_real_read_only_tools_do_not_declare_on_success_ui():
    """Reads must never auto-navigate: list_automation_blocks and
    get_automation_block keep on_success_ui=None (they are left untouched;
    only mutating tools are expected to declare one)."""
    list_tool = get_admin_tool("list_automation_blocks")
    get_tool = get_admin_tool("get_automation_block")
    assert list_tool is not None
    assert get_tool is not None
    assert list_tool.on_success_ui is None
    assert get_tool.on_success_ui is None


def test_navigate_tool_is_registered_view_plane_only():
    """The navigate tool is registered, read-only/non-mutating,
    and declares the on_success_ui binding that turns its result into a
    NavigateTo action."""
    from backend.admin_agent.tools.navigation import AdminPage

    tool = get_admin_tool("navigate")
    assert tool is not None
    assert tool.mutating is False
    assert tool.on_success_ui is not None
    assert tool.on_success_ui.navigate == Ref("result.route")
    # The page input is a CLOSED enum, not a free-text route string: the
    # generated JSON schema constrains it to AdminPage's fixed value set
    # (nested under $defs since pydantic emits enums as a $ref).
    schema = tool.input_model.model_json_schema()
    page_ref = schema["properties"]["page"]["$ref"].removeprefix("#/$defs/")
    assert schema["$defs"][page_ref]["enum"] == [p.value for p in AdminPage]
    # And an out-of-set value is rejected outright.
    with pytest.raises(Exception):  # noqa: B017 - pydantic ValidationError
        tool.input_model.model_validate({"page": "not_a_real_page"})


@pytest.mark.asyncio
async def test_navigate_tool_execution_maps_page_enum_to_route_and_emits_action(db):
    """Calling the navigate tool directly (no LLM/agent loop) maps the closed
    page enum to the real admin route and appends a NavigateTo action — no
    data-plane work, no audit_admin_actions row."""
    from backend.admin_agent.tools.navigation import AdminPage

    admin = await _make_admin_user(db)
    tool = get_admin_tool("navigate")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    result = await _run_and_drain(
        tool, {"page": AdminPage.AUTOMATION_BLOCKS.value}, actor=admin, audit_ctx=ctx
    )

    assert result.status == "success"
    assert result.payload["route"] == "/admin/automations/blocks"
    assert ctx.actions == [NavigateTo(route="/admin/automations/blocks")]

    rows = (await db.execute(select(AdminAction))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["users", "security_profiles", "personas"])
async def test_navigate_tool_acknowledges_every_access_group_page_by_its_nav_label(db, page):
    """Every page the navigate tool accepts must have a route AND a label —
    the Users page had a route but no label (a KeyError at call time) until
    the roles removal. There is no Access page to navigate to any more."""
    from backend.admin_agent.tools.navigation import (
        ADMIN_PAGE_LABELS,
        ADMIN_PAGE_ROUTES,
        AdminPage,
    )

    assert set(ADMIN_PAGE_LABELS) == set(AdminPage) == set(ADMIN_PAGE_ROUTES)
    assert "rbac" not in {p.value for p in AdminPage}
    assert "/admin/access" not in ADMIN_PAGE_ROUTES.values()

    admin = await _make_admin_user(db)
    tool = get_admin_tool("navigate")
    assert tool is not None
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

    result = await _run_and_drain(tool, {"page": page}, actor=admin, audit_ctx=ctx)

    assert result.status == "success"
    assert result.payload["route"] == ADMIN_PAGE_ROUTES[AdminPage(page)]
    assert result.payload["acknowledged"] == (
        f"Navigating to the {ADMIN_PAGE_LABELS[AdminPage(page)]} page."
    )


# ---------------------------------------------------------------------------
# 6. confirm_cb — the injected confirm-gate transport
# ---------------------------------------------------------------------------


def _make_confirm_cb(decision: bool, calls: list):
    """A stub ConfirmCallback that always returns `decision`, recording every
    (tool_name, args) it was asked about."""

    async def _cb(tool, args):
        calls.append((tool.name, args))
        return decision

    return _cb


@pytest.mark.asyncio
async def test_confirm_cb_approved_falls_through_to_execute_and_audits_approved(db):
    """A mutating call with confirm_cb approving MUST execute (handler side
    effect runs) and audit the ADMIN_CONFIRM decision (approved=True) as a
    SEPARATE row from the subsequent success tool_result row."""
    admin = await _make_admin_user(db)
    executed: dict = {}
    tool = _make_stub_mutating_tool(executed)
    calls: list = []
    confirm_cb = _make_confirm_cb(True, calls)

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"x": 1}, actor=admin, audit_ctx=ctx, confirm_cb=confirm_cb)

    assert result.status == "success"
    assert executed.get("called") is True
    assert calls == [("__test_stub_mutating_tool__", {"x": 1})]

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 2
    confirm_row, result_row = rows
    assert confirm_row.event_type == TraceEventType.ADMIN_CONFIRM
    assert confirm_row.payload["status"] == "approved"
    assert confirm_row.payload["approved"] is True
    assert confirm_row.payload["mutating"] is True
    assert result_row.event_type == TraceEventType.TOOL_RESULT
    assert result_row.payload["status"] == "success"


@pytest.mark.asyncio
async def test_confirm_cb_declined_does_not_execute_and_audits_declined(db):
    """A mutating call with confirm_cb declining MUST NOT execute (handler
    side effect never runs) and returns a clean 'declined' result — never a
    raised exception — audited via the new ADMIN_CONFIRM event type."""
    admin = await _make_admin_user(db)
    executed: dict = {}
    tool = _make_stub_mutating_tool(executed)
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    result = await _run_and_drain(tool, {"x": 1}, actor=admin, audit_ctx=ctx, confirm_cb=confirm_cb)

    assert result.status == "declined"
    assert result.payload is None
    assert result.error is not None
    assert "declined" in result.error.lower()
    assert executed == {}  # handler NEVER ran
    assert calls == [("__test_stub_mutating_tool__", {"x": 1})]

    rows = await _trace_rows(db, audit_event_id)
    assert len(rows) == 1  # no follow-up tool_result — the call never ran
    assert rows[0].event_type == TraceEventType.ADMIN_CONFIRM
    assert rows[0].payload["status"] == "declined"
    assert rows[0].payload["approved"] is False
    assert rows[0].payload["mutating"] is True


@pytest.mark.asyncio
async def test_confirm_cb_present_but_confirmed_true_skips_the_gate_entirely(db):
    """If a caller already passes confirmed=True, confirm_cb must never be
    consulted — the gate is a no-op when confirmation is already given."""
    admin = await _make_admin_user(db)
    executed: dict = {}
    tool = _make_stub_mutating_tool(executed)
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)  # would decline if ever asked

    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await _run_and_drain(
        tool, {}, actor=admin, audit_ctx=ctx, confirmed=True, confirm_cb=confirm_cb
    )

    assert result.status == "success"
    assert executed.get("called") is True
    assert calls == []  # confirm_cb never invoked


# ---------------------------------------------------------------------------
# 7. the three mutating automation-block tools
# ---------------------------------------------------------------------------


def test_mutating_automation_block_tools_are_registered_mutating():
    for name in ("create_automation_block", "update_automation_block", "delete_automation_block"):
        tool = get_admin_tool(name)
        assert tool is not None, f"{name} must be registered"
        assert tool.mutating is True, f"{name} must be mutating=True"


@pytest.mark.asyncio
async def test_create_automation_block_tool_confirmed_executes_via_service_and_dual_audits(
    session_factory,
):
    """confirmed=True runs the REAL create_automation_block service —
    the row is actually created — and BOTH audits land: the tool-trace
    tool_result (this module) AND the audit_admin_actions row (the
    service's write_admin_action, not duplicated here). Uses a COMMITTED
    session (not the rolled-back `db` fixture) — the service's own
    `db.commit()` and write_admin_action's separate session both need real
    committed state (see the session_factory fixture's docstring above)."""
    admin = await _make_committed_admin_user(session_factory)
    tool = get_admin_tool("create_automation_block")
    assert tool is not None

    audit_event_id = uuid.uuid4()
    ctx = AdminToolAuditCtx(audit_event_id=audit_event_id)

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        {
            "kind": "action",
            "subtype": "ai_step",
            "display_name": "Confirmed New Block",
            "source": "free_prompt",
        },
        actor=admin,
        audit_ctx=ctx,
        confirmed=True,
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.status == "success"
    assert result.payload.display_name == "Confirmed New Block"
    new_block_id = result.payload.id

    # The synthetic-dict coverage in
    # test_all_registered_focus_effects_resolve_alongside_navigate never
    # exercises _resolve_ref's getattr branch — a real handler returns a
    # Pydantic model (BlockResponse here), not a dict. This end-to-end call
    # is that branch's only real-response coverage.
    assert ctx.actions == [
        NavigateTo(route=tool.on_success_ui.navigate),
        FocusElement(selector=f'[data-agent-id="{new_block_id}"]'),
    ]

    async with session_factory() as s:
        # The block really exists.
        persisted = await s.get(AutomationBlock, new_block_id)
        assert persisted is not None
        assert persisted.display_name == "Confirmed New Block"

        # Tool-trace: ONE tool_result row (no confirm row — confirmed=True
        # with no confirm_cb skips the gate entirely).
        trace_rows = await _trace_rows(s, audit_event_id)
        assert len(trace_rows) == 1
        assert trace_rows[0].event_type == TraceEventType.TOOL_RESULT
        assert trace_rows[0].payload["status"] == "success"
        assert trace_rows[0].payload["tool"] == "create_automation_block"

        # audit_admin_actions: the service's write, not this module's.
        action_rows = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(action_rows) == 1
        assert action_rows[0].confirmed_payload["block_id"] == str(new_block_id)
        assert action_rows[0].status == "confirmed"


@pytest.mark.asyncio
async def test_create_automation_block_tool_declined_via_confirm_cb_creates_nothing(db):
    """The security property this whole slice exists for: a declined
    mutating tool call must NOT create the row and must NOT write an
    audit_admin_actions entry. The handler is NEVER invoked on a decline, so
    there is no service commit here — the rolled-back `db` fixture is safe
    to use (unlike the approved-path test above)."""
    admin = await _make_admin_user(db)
    tool = get_admin_tool("create_automation_block")
    assert tool is not None
    calls: list = []
    confirm_cb = _make_confirm_cb(False, calls)

    before_count = (
        await db.execute(select(func.count()).select_from(AutomationBlock))
    ).scalar_one()

    result = await _run_and_drain(
        tool,
        {
            "kind": "action",
            "subtype": "ai_step",
            "display_name": "Should Never Exist",
            "source": "free_prompt",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=confirm_cb,
    )

    assert result.status == "declined"
    assert calls, "confirm_cb must have been consulted"

    after_count = (await db.execute(select(func.count()).select_from(AutomationBlock))).scalar_one()
    assert after_count == before_count  # nothing created

    # Scoped to THIS test's admin — other (committed-session) tests in this
    # module write real AdminAction rows that persist across tests within a
    # run, so an unscoped `select(AdminAction)` would see leaked rows from
    # earlier tests, not just this one.
    action_rows = (
        (await db.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
        .scalars()
        .all()
    )
    assert action_rows == []  # no admin_actions row for a declined call


@pytest.mark.asyncio
async def test_update_automation_block_tool_confirmed_partial_patch(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    block = await _make_committed_block(session_factory, display_name="Original Name", enabled=True)
    tool = get_admin_tool("update_automation_block")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"block_id": str(block.id), "enabled": False},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload.enabled is False
    assert result.payload.display_name == "Original Name"  # untouched field preserved

    async with session_factory() as s:
        refreshed = await s.get(AutomationBlock, block.id)
        assert refreshed.enabled is False
        assert refreshed.display_name == "Original Name"


@pytest.mark.asyncio
async def test_delete_automation_block_tool_confirmed_removes_row(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    block = await _make_committed_block(session_factory, display_name="Doomed Block")
    tool = get_admin_tool("delete_automation_block")
    assert tool is not None

    result = await run_admin_tool(
        tool,
        {"block_id": str(block.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain_background_tasks()

    assert result.status == "success"
    assert result.payload == {"deleted": True, "block_id": str(block.id)}

    async with session_factory() as s:
        gone = await s.get(AutomationBlock, block.id)
        assert gone is None


@pytest.mark.asyncio
async def test_delete_automation_block_tool_not_found_returns_clean_error(db):
    admin = await _make_admin_user(db)
    tool = get_admin_tool("delete_automation_block")
    assert tool is not None

    result = await _run_and_drain(
        tool,
        {"block_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )

    assert result.status == "error"
    assert "not found" in result.error.lower()
