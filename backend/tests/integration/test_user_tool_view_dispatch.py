"""The per-employee tool view at dispatch time.

Every run here goes through ``run_library_skill_step`` — the automations'
``library_skill`` entry point, which builds the same ``PersonaSubagent`` run
a chat turn does — so each test is also the proof that an unattended run
gets the view's filter and its silent lazy fetch, and never a prompt.

  1. Lazy fetch: a missing or stale view is fetched once per server per run
     with the employee's own credential; a fresh one is not fetched; a failed
     fetch keeps the previous view and the run proceeds.
  2. The filter: a declared tool in the view is offered, one outside it is
     not; no view, or a view on a server that is no longer per-user static,
     filters nothing; a profile-denied tool stays out whatever the view says.
     A skill whose every tool is outside the view runs tool-less.
  3. A refusal (401/403 on a per-user static server) marks the view stale
     without fetching; the next run re-fetches it.
  4. ``restricted`` in the employee skill listing.
  5. The credential appears in no log record and no audit row.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.mcp_client.client import McpCallError
from backend.mcp_client.manifest import ManifestFetchError
from backend.services import user_tool_views
from backend.services.mcp_credentials import CredentialRefused
from backend.services.rbac import list_accessible_skills
from backend.services.user_tool_views import USER_TOOL_VIEW_STALE_AT
from backend.tests.fixtures.persona_access import grant_via_persona
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_mcp_static_credentials import (
    SECRET,
    _drain_background_tasks,
    _make_provider_and_model,
    _make_role_user,
    _make_static_server,
    _set_supervisor_model,
    _store_user_credential,
)
from backend.tests.integration.test_user_tool_views import _Upstream, insert_view, view_row

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "backend.agents.groups.base"
_DISPATCH = "backend.automations.ai_step_dispatch"
FETCH = "backend.services.user_tool_views.fetch_manifest"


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


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n} for n in names]}


class _Model:
    """Every model call of a run: records the function tools each call was
    offered; the tool loop calls *call_tool_named* once (if given and
    offered), and every call answers in text otherwise."""

    def __init__(self, call_tool_named: str | None = None) -> None:
        self.offered: list[list[str]] = []
        self._call = call_tool_named
        self._called = False

    def _fn(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        names = [t.name for t in info.function_tools]
        self.offered.append(names)
        if self._call and not self._called:
            # A single-tool skill's tool is named after the skill itself.
            match = [n for n in names if n.endswith(self._call)] or names[:1]
            if match:
                self._called = True
                return ModelResponse(parts=[ToolCallPart(tool_name=match[0], args={})])
        return ModelResponse(parts=[TextPart(content="answered")])

    async def _stream(self, messages: list[ModelMessage], info: AgentInfo):
        self.offered.append([t.name for t in info.function_tools])
        yield "answered"

    async def resolve(self, _model_id, _db):
        return FunctionModel(self._fn, stream_function=self._stream)

    @property
    def tool_loop_offer(self) -> list[str]:
        """The tools the FIRST model call (the tool loop, or the tool-less
        run's single call) was offered."""
        return self.offered[0]


async def _setup(
    db: AsyncSession,
    tools: tuple[str, ...] = ("read_rows", "write_rows"),
    *,
    scope: str = "per_user",
):
    """A server (per-user static by default), a skill declaring *tools* on
    it, an employee connected to a persona offering the skill, with their
    own credential stored."""
    model = await _make_provider_and_model(db)
    await _set_supervisor_model(db, model.id)
    server = await _make_static_server(
        db,
        credential_scope=scope,
        static_api_key=SECRET if scope == "shared" else None,
    )
    server.capability_manifest = _manifest(*tools, "catalogue_only")
    skill = Skill(name=f"skill-{uuid4().hex[:8]}", display_name="View Skill", enabled=True)
    db.add(skill)
    await db.flush()
    for tool in tools:
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool, mutating=False))
    await db.flush()
    user = await _make_role_user(db)
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id, model_id=model.id)
    await _store_user_credential(db, user.id, server.id, SECRET)
    return server, skill, user


async def _run(db, user, skill, model: _Model, upstream: _Upstream | None = None, **patches):
    audit_event_id = uuid4()
    call_tool = patches.get("call_tool")

    async def default_call_tool(base_url, server_name, tool_name, arguments, **kw):
        return "tool result"

    with (
        patch(f"{_BASE}.resolve_model", side_effect=model.resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=model.resolve),
        patch(f"{_BASE}.mcp_client.call_tool", side_effect=call_tool or default_call_tool),
        patch(FETCH, new=upstream or _Upstream(ManifestFetchError("unreachable"))),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=audit_event_id,
            skill_id=skill.id,
            prompt="use the skill",
        )
    await _drain_background_tasks()
    return result, audit_event_id


def _offers(model: _Model, tool: str) -> bool:
    return any(name.endswith(tool) for name in model.tool_loop_offer)


# ---------------------------------------------------------------------------
# 1. Lazy fetch at dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_view_is_fetched_once_per_server_and_filters_the_offer(db, caplog):
    server, skill, user = await _setup(db)
    upstream = _Upstream(_manifest("read_rows"))
    model = _Model()

    with caplog.at_level(logging.DEBUG):
        result, _ = await _run(db, user, skill, model, upstream)

    # Two declared tools on one server: one tools/list, with the employee's
    # own credential.
    assert upstream.headers == [{"Authorization": f"Bearer {SECRET}"}]
    row = await view_row(db, user.id, server.id)
    assert row is not None and row.tool_names == ["read_rows"]
    assert _offers(model, "read_rows")
    assert not _offers(model, "write_rows")
    assert result.response
    for record in caplog.records:
        assert SECRET not in record.getMessage()


@pytest.mark.asyncio
async def test_stale_view_is_refetched_once(db):
    server, skill, user = await _setup(db)
    old = datetime.now(UTC) - timedelta(seconds=86_400 + 60)
    await insert_view(db, user.id, server.id, ["read_rows"], checked_at=old)
    upstream = _Upstream(_manifest("read_rows", "write_rows"))
    model = _Model()

    await _run(db, user, skill, model, upstream)

    assert len(upstream.headers) == 1
    row = await view_row(db, user.id, server.id)
    assert row.tool_names == ["read_rows", "write_rows"]
    assert row.checked_at > old
    assert _offers(model, "read_rows") and _offers(model, "write_rows")


@pytest.mark.asyncio
async def test_fresh_view_is_not_fetched(db):
    server, skill, user = await _setup(db)
    checked = datetime.now(UTC) - timedelta(seconds=86_400 - 600)
    await insert_view(db, user.id, server.id, ["write_rows"], checked_at=checked)
    upstream = _Upstream()  # any call would pop from an empty queue and fail
    model = _Model()

    await _run(db, user, skill, model, upstream)

    assert upstream.headers == []
    assert _offers(model, "write_rows")
    assert not _offers(model, "read_rows")
    assert (await view_row(db, user.id, server.id)).checked_at == checked


@pytest.mark.asyncio
async def test_ttl_comes_from_the_resolved_constant(db, monkeypatch):
    server, skill, user = await _setup(db)
    checked = datetime.now(UTC) - timedelta(seconds=120)
    await insert_view(db, user.id, server.id, ["read_rows"], checked_at=checked)
    monkeypatch.setattr(user_tool_views, "USER_TOOL_VIEW_TTL_SECONDS", 60)
    upstream = _Upstream(_manifest("read_rows"))

    await _run(db, user, skill, _Model(), upstream)

    assert len(upstream.headers) == 1


@pytest.mark.asyncio
async def test_failed_fetch_keeps_the_previous_view_and_the_run_proceeds(db, caplog):
    server, skill, user = await _setup(db)
    old = datetime.now(UTC) - timedelta(days=3)
    await insert_view(db, user.id, server.id, ["read_rows"], checked_at=old)
    upstream = _Upstream(ManifestFetchError(f"refused {SECRET}"))
    model = _Model(call_tool_named="read_rows")

    with caplog.at_level(logging.DEBUG):
        result, audit_event_id = await _run(db, user, skill, model, upstream)

    assert len(upstream.headers) == 1
    row = await view_row(db, user.id, server.id)
    assert row.tool_names == ["read_rows"] and row.checked_at == old
    assert _offers(model, "read_rows") and not _offers(model, "write_rows")
    assert result.response
    for record in caplog.records:
        assert SECRET not in record.getMessage()
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert [s.mcp_tool for s in steps] == ["read_rows"]
    for row in steps:
        assert SECRET not in str(row.arguments) and SECRET not in (row.response_summary or "")


# ---------------------------------------------------------------------------
# 2. The filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_view_filters_nothing(db):
    _server, skill, user = await _setup(db)
    model = _Model()

    await _run(db, user, skill, model)  # the fetch fails: no view

    assert _offers(model, "read_rows") and _offers(model, "write_rows")


@pytest.mark.asyncio
async def test_view_on_a_server_no_longer_per_user_is_ignored(db):
    server, skill, user = await _setup(db)
    await insert_view(db, user.id, server.id, ["read_rows"])
    # Flipped under the view's feet (a direct write: the admin edit path
    # deletes the views, tested in test_user_tool_views.py).
    server.credential_scope = "shared"
    await db.flush()
    upstream = _Upstream()
    model = _Model()

    await _run(db, user, skill, model, upstream)

    assert upstream.headers == []  # not per-user: never fetched
    assert _offers(model, "read_rows") and _offers(model, "write_rows")


@pytest.mark.asyncio
async def test_profile_denied_tool_stays_denied_whatever_the_view_says(db):
    server, skill, user = await _setup(db)
    await insert_view(db, user.id, server.id, ["read_rows", "write_rows"])
    await assign_profile(db, user.id, tools={(server.id, "write_rows"): "deny"})
    model = _Model()

    await _run(db, user, skill, model, _Upstream())

    assert _offers(model, "read_rows")
    assert not _offers(model, "write_rows")


@pytest.mark.asyncio
async def test_every_tool_outside_the_view_runs_the_skill_tool_less(db):
    server, skill, user = await _setup(db)
    await insert_view(db, user.id, server.id, ["catalogue_only"])
    model = _Model()

    result, _ = await _run(db, user, skill, model, _Upstream())

    assert model.tool_loop_offer == []
    assert len(model.offered) == 1  # one tools-free model call
    assert result.response == "answered"


# ---------------------------------------------------------------------------
# 3. A refusal marks the view stale; the next run re-fetches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403])
@pytest.mark.asyncio
async def test_refusal_marks_the_view_stale_and_the_next_run_refetches(db, caplog, status_code):
    server, skill, user = await _setup(db, ("read_rows",))
    await insert_view(db, user.id, server.id, ["read_rows"])
    upstream = _Upstream()  # a fresh view: the first run fetches nothing

    async def refusing_call_tool(base_url, server_name, tool_name, arguments, **kw):
        raise McpCallError(f"returned {status_code}: bad key {SECRET}", status_code=status_code)

    # A mutating tool, so the default policy does not retry the refusal and
    # it ends the run; nothing may be fetched inside the failing call.
    await db.execute(
        SkillTool.__table__.update().where(SkillTool.skill_id == skill.id).values(mutating=True)
    )
    raised = None
    with caplog.at_level(logging.DEBUG):
        try:
            await _run(
                db,
                user,
                skill,
                _Model(call_tool_named="read_rows"),
                upstream,
                call_tool=refusing_call_tool,
            )
        except CredentialRefused as exc:
            raised = exc
    assert raised is not None
    assert upstream.headers == []
    row = await view_row(db, user.id, server.id)
    assert row.checked_at == USER_TOOL_VIEW_STALE_AT
    assert row.tool_names == ["read_rows"]
    for record in caplog.records:
        assert SECRET not in record.getMessage()

    upstream2 = _Upstream(_manifest("read_rows"))
    await _run(db, user, skill, _Model(), upstream2)
    assert upstream2.headers == [{"Authorization": f"Bearer {SECRET}"}]
    assert (await view_row(db, user.id, server.id)).checked_at > USER_TOOL_VIEW_STALE_AT


@pytest.mark.asyncio
async def test_other_failures_leave_the_view_alone(db):
    server, skill, user = await _setup(db, ("read_rows",))
    checked = datetime.now(UTC) - timedelta(minutes=5)
    await insert_view(db, user.id, server.id, ["read_rows"], checked_at=checked)

    async def failing_call_tool(base_url, server_name, tool_name, arguments, **kw):
        raise McpCallError("returned 500", status_code=500)

    try:
        await _run(
            db,
            user,
            skill,
            _Model(call_tool_named="read_rows"),
            _Upstream(),
            call_tool=failing_call_tool,
        )
    except McpCallError:
        pass
    assert (await view_row(db, user.id, server.id)).checked_at == checked


# ---------------------------------------------------------------------------
# 4. `restricted` in the employee skill listing
# ---------------------------------------------------------------------------


async def _listed(user_id: uuid.UUID, skill_id: uuid.UUID):
    [row] = [s for s in await list_accessible_skills(user_id) if s.id == skill_id]
    return row


@pytest.mark.asyncio
async def test_listing_marks_a_skill_with_a_tool_outside_the_view_restricted(db):
    server, skill, user = await _setup(db)
    assert (await _listed(user.id, skill.id)).restricted is False  # no view yet

    await insert_view(db, user.id, server.id, ["read_rows"])
    row = await _listed(user.id, skill.id)
    assert row.restricted is True
    # The tool stays listed: the view is not a rule.
    assert {t.mcp_tool for t in row.tools} == {"read_rows", "write_rows"}


@pytest.mark.asyncio
async def test_listing_with_every_tool_in_the_view_is_not_restricted(db):
    server, skill, user = await _setup(db)
    await insert_view(db, user.id, server.id, ["read_rows", "write_rows", "extra"])
    assert (await _listed(user.id, skill.id)).restricted is False


@pytest.mark.asyncio
async def test_listing_ignores_a_view_on_a_server_no_longer_per_user(db):
    server, skill, user = await _setup(db)
    await insert_view(db, user.id, server.id, ["read_rows"])
    server.credential_scope = "shared"
    await db.flush()
    assert (await _listed(user.id, skill.id)).restricted is False


# ---------------------------------------------------------------------------
# 5. No credential in the trace either
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lazy_fetch_writes_no_credential_to_the_trace(db):
    _server, skill, user = await _setup(db)
    _, audit_event_id = await _run(
        db, user, skill, _Model(call_tool_named="read_rows"), _Upstream(_manifest("read_rows"))
    )
    traces = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    assert traces
    for row in traces:
        assert SECRET not in str(row.payload)
