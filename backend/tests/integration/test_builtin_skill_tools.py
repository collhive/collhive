"""The chat skill tools (decision 2026-10-20): ``list_my_skills``,
``read_my_skill``, ``create_my_skill``, ``update_my_skill``,
``delete_my_skill`` as built-in tools.

Covered: each tool's happy path through the real dispatch; the scope (only
the caller's personal skills on the persona making the call; another
persona's, another user's and shared skills read as the same "not found";
a created skill lands on the run's persona); the Teach a skill field rules
(the persona's attached tools minus profile-denied, the same service);
delete's broken steps and paused automation; the
classification (reads read-only, writes mutating) and what that means under
an admin block's read-only ceiling versus an own personal-skill step; the
gate and the security profile; the live-refresh signal; and that no record
stream holds a skill's text.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import AutonomyCeilingError, PersonaSubagent
from backend.builtin_tools.dispatch import dispatch_builtin_tool
from backend.builtin_tools.registry import REGISTRY, builtin_manifest
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    BuiltinTool,
    MaxAutonomy,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.environments.context import OutputCollector, output_collector
from backend.mcp_client.mutating import infer_mutating
from backend.rbac.enforce import check_tool_access
from backend.schemas.security_profiles import SecurityProfileCreate, SecurityProfileToolEntryIn
from backend.services import builtin_tools as svc
from backend.services import security_profiles as profiles_svc
from backend.telemetry import writer
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, make_personal_skill, offer_skill
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_environment_sessions_persona import _call, _script
from backend.tests.integration.test_own_automation_persona import (
    _automation_with_personal_step,
    _client,
)
from backend.tests.integration.test_own_automation_persona import _world as _auto_world

pytestmark = pytest.mark.asyncio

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


_MARKER = "SECRET-SKILL-TEXT-7f3a"
_NOT_FOUND = "No skill with that id among your own skills on this persona."


def _manifest() -> dict:
    return {
        "tools": [
            {
                "name": "do_thing",
                "description": "writes",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": False},
            },
            {
                "name": "peek",
                "description": "reads",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
        ]
    }


class W:
    """The own-automation world (owner and other, both connected to P and Q)
    plus: the built-in server attached to P and Q; an MCP server ``srv``
    attached to P only, and ``other_srv`` attached to Q only."""


async def _world(db) -> W:
    base = await _auto_world(db)
    w = W()
    w.__dict__.update(base.__dict__)
    w.builtin = await svc.ensure_builtin_server(db)
    for persona in (w.p, w.q):
        await attach_server(db, persona.id, w.builtin.id, None)
    w.srv = McpServer(
        display_name=f"Test server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=_manifest(),
    )
    w.other_srv = McpServer(
        display_name=f"Other server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/other",
        enabled=True,
        auth_type="none",
        capability_manifest=_manifest(),
    )
    db.add_all([w.srv, w.other_srv])
    await db.flush()
    await attach_server(db, w.p.id, w.srv.id, None)
    await attach_server(db, w.q.id, w.other_srv.id, None)
    return w


async def _run(db, w: W, tool: str, args: dict[str, Any] | None = None, *, user=None, persona=None):
    return await dispatch_builtin_tool(
        db,
        tool,
        args or {},
        user_id=(user or w.owner).id,
        persona_id=(persona or w.p).id,
    )


async def _retry_text(db, w: W, tool: str, args: dict[str, Any] | None = None, **kw) -> str:
    with pytest.raises(ModelRetry) as exc:
        await _run(db, w, tool, args, **kw)
    return str(exc.value)


def _tool(server: McpServer, name: str) -> dict:
    return {"server_id": str(server.id), "tool": name}


# --- registry ----------


async def test_the_five_tools_are_registered_and_classified_read_or_write(db):
    reads = {"list_my_skills", "read_my_skill"}
    writes = {"create_my_skill", "update_my_skill", "delete_my_skill"}
    assert reads | writes <= {t.value for t in REGISTRY}
    manifest = {t["name"]: t for t in builtin_manifest()["tools"]}
    for name in reads:
        assert manifest[name]["annotations"]["readOnlyHint"] is True
    for name in writes:
        assert manifest[name]["annotations"]["readOnlyHint"] is False
    assert manifest["delete_my_skill"]["annotations"]["destructiveHint"] is True
    w = await _world(db)
    for name in reads:
        assert await infer_mutating(db, w.builtin.id, name) is False
    for name in writes:
        assert await infer_mutating(db, w.builtin.id, name) is True


async def test_the_admin_built_in_tab_lists_them_from_the_registry(db):
    await svc.ensure_builtin_server(db)
    listed = await svc.list_builtin_tools()
    by_name = {t.name: t for t in listed.tools}
    for tool in BuiltinTool:
        assert tool.value in by_name
    assert by_name["create_my_skill"].read_only is False
    assert by_name["list_my_skills"].read_only is True
    assert by_name["create_my_skill"].settings_schema is None


# --- list / read ----------


async def test_list_returns_only_my_skills_on_this_persona_and_the_checklist(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Mine on P")
    await make_personal_skill(db, w.owner.id, w.q.id, display_name="Mine on Q")
    await make_personal_skill(db, w.other.id, w.p.id, display_name="Someone else's")
    shared = await make_personal_skill(db, w.owner.id, w.p.id, display_name="tmp")
    await db.delete(shared)
    await db.flush()
    await offer_skill(db, w.p.id, w.s1.id)  # a shared skill on P

    out = await _run(db, w, "list_my_skills")
    assert [s["id"] for s in out["skills"]] == [str(mine.id)]
    assert out["skills"][0]["name"] == "Mine on P"
    servers = {s["server_id"]: s for s in out["available_tools"]}
    assert set(servers) == {str(w.builtin.id), str(w.srv.id)}  # P's, never Q's
    assert {t["tool"] for t in servers[str(w.srv.id)]["tools"]} == {"do_thing", "peek"}


async def test_read_returns_the_screens_fields_and_the_automation_count(db):
    w = await _world(db)
    created = await _run(
        db,
        w,
        "create_my_skill",
        {
            "name": "Weekly sums",
            "description": "Sum the week.",
            "expects": "a week",
            "tools": [_tool(w.srv, "peek")],
        },
    )
    skill_id = created["skill"]["id"]
    out = (await _run(db, w, "read_my_skill", {"skill_id": skill_id}))["skill"]
    assert out == {
        "id": skill_id,
        "name": "Weekly sums",
        "description": "Sum the week.",
        "expects": "a week",
        "tools": [{"server_id": str(w.srv.id), "tool": "peek", "classification": "read_only"}],
        "automation_count": 0,
    }
    assert "instructions" not in out and "model" not in str(out.keys())


async def test_scope_every_unreachable_skill_reads_as_the_same_not_found(db):
    w = await _world(db)
    on_q = await make_personal_skill(db, w.owner.id, w.q.id)
    theirs = await make_personal_skill(db, w.other.id, w.p.id)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    messages = set()
    for skill_id in (on_q.id, theirs.id, w.s1.id, uuid.uuid4(), "not-a-uuid"):
        for tool, extra in (
            ("read_my_skill", {}),
            ("update_my_skill", {"name": "x"}),
            ("delete_my_skill", {}),
        ):
            messages.add(await _retry_text(db, w, tool, {"skill_id": str(skill_id), **extra}))
    assert len(messages) == 1 and _NOT_FOUND in messages.pop()
    # Nothing moved: the three foreign skills and mine are all still there.
    for sid in (on_q.id, theirs.id, w.s1.id, mine.id):
        assert await db.get(Skill, sid) is not None
    # A shared skill was not renamed or changed.
    assert (await db.get(Skill, w.s1.id)).display_name == "Skill One"


async def test_an_admin_calling_the_tools_sees_none_of_other_peoples_skills(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    admin = w.other
    admin.role = "admin"
    await db.flush()
    out = await _run(db, w, "list_my_skills", user=admin)
    assert out["skills"] == []
    assert _NOT_FOUND in await _retry_text(
        db, w, "read_my_skill", {"skill_id": str(mine.id)}, user=admin
    )


# --- create ----------


async def test_create_lands_on_the_run_persona_and_signals_a_refresh(db):
    w = await _world(db)
    collector = OutputCollector()
    with output_collector(collector):
        out = await _run(
            db,
            w,
            "create_my_skill",
            {"name": "Digest", "description": "Digest it.", "tools": [_tool(w.srv, "do_thing")]},
        )
    assert out["status"] == "created"
    skill = await db.get(Skill, uuid.UUID(out["skill"]["id"]))
    assert (skill.owner_user_id, skill.owner_persona_id) == (w.owner.id, w.p.id)
    rows = (await db.execute(select(SkillTool).where(SkillTool.skill_id == skill.id))).scalars()
    assert [(r.mcp_server_id, r.mcp_tool, r.mutating) for r in rows] == [
        (w.srv.id, "do_thing", None)
    ]
    assert collector.skills_changed is True
    # Run on Q, the same name lands on Q.
    q_out = await _run(db, w, "create_my_skill", {"name": "Digest"}, persona=w.q)
    assert (await db.get(Skill, uuid.UUID(q_out["skill"]["id"]))).owner_persona_id == w.q.id


async def test_a_read_does_not_signal_a_refresh(db):
    w = await _world(db)
    collector = OutputCollector()
    with output_collector(collector):
        await _run(db, w, "list_my_skills")
    assert collector.skills_changed is False


async def test_create_refuses_what_the_teach_checklist_refuses(db):
    w = await _world(db)
    # A tool of a server this persona does not attach.
    text = await _retry_text(
        db, w, "create_my_skill", {"name": "Bad", "tools": [_tool(w.other_srv, "peek")]}
    )
    assert "is not among this persona's available_tools" in text
    # A tool the manifest does not publish.
    text = await _retry_text(
        db, w, "create_my_skill", {"name": "Bad", "tools": [_tool(w.srv, "nope")]}
    )
    assert "is not among this persona's available_tools" in text
    # A tool the caller's security profile denies.
    actor = make_actor(w.owner)
    profile = await profiles_svc.create_security_profile(
        actor,
        SecurityProfileCreate(
            name="no-do-thing",
            tools=[
                SecurityProfileToolEntryIn(
                    mcp_server_id=w.srv.id, mcp_tool="do_thing", effect="deny"
                )
            ],
        ),
    )
    await profiles_svc.set_user_security_profile(actor, w.owner.id, profile.id)
    text = await _retry_text(
        db, w, "create_my_skill", {"name": "Bad", "tools": [_tool(w.srv, "do_thing")]}
    )
    assert "is not among this persona's available_tools" in text
    ok = await _run(db, w, "create_my_skill", {"name": "Fine", "tools": [_tool(w.srv, "peek")]})
    assert ok["status"] == "created"
    listed = await _run(db, w, "list_my_skills")
    allowed = {t["tool"] for s in listed["available_tools"] for t in s["tools"]}
    assert "do_thing" not in allowed and "peek" in allowed
    # Nothing was stored for the refused calls.
    count = (
        await db.execute(
            select(func.count())
            .select_from(Skill)
            .where(Skill.owner_user_id == w.owner.id, Skill.owner_persona_id == w.p.id)
        )
    ).scalar_one()
    assert count == 1


async def test_create_validates_its_arguments_with_actionable_errors(db):
    w = await _world(db)
    for args, fragment in (
        ({}, "name is required"),
        ({"name": "  "}, "name must not be blank"),
        ({"name": "x" * 500}, "too long"),
        ({"name": "n", "tools": "peek"}, "list of"),
        ({"name": "n", "tools": [{"server_id": "zzz", "tool": "peek"}]}, "not a valid id"),
        ({"name": "n", "tools": [_tool(w.srv, "peek"), _tool(w.srv, "peek")]}, "more than once"),
    ):
        assert fragment in await _retry_text(db, w, "create_my_skill", args)
    assert (await _run(db, w, "list_my_skills"))["skills"] == []


# --- update ----------


async def test_update_changes_only_what_is_sent_and_replaces_the_tool_list(db):
    w = await _world(db)
    created = await _run(
        db,
        w,
        "create_my_skill",
        {"name": "One", "description": "d", "tools": [_tool(w.srv, "peek")]},
    )
    sid = created["skill"]["id"]
    collector = OutputCollector()
    with output_collector(collector):
        out = await _run(
            db,
            w,
            "update_my_skill",
            {"skill_id": sid, "name": "Two", "tools": [_tool(w.srv, "do_thing")]},
        )
    assert collector.skills_changed is True
    assert out["skill"]["name"] == "Two"
    assert out["skill"]["description"] == "d"
    assert [t["tool"] for t in out["skill"]["tools"]] == ["do_thing"]
    cleared = await _run(db, w, "update_my_skill", {"skill_id": sid, "description": ""})
    assert cleared["skill"]["description"] is None
    # The skill stays on its persona.
    assert (await db.get(Skill, uuid.UUID(sid))).owner_persona_id == w.p.id
    assert "nothing to change" in await _retry_text(db, w, "update_my_skill", {"skill_id": sid})
    assert "available_tools" in await _retry_text(
        db, w, "update_my_skill", {"skill_id": sid, "tools": [_tool(w.other_srv, "peek")]}
    )


# --- delete ----------


async def test_delete_breaks_steps_and_pauses_the_automation(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Quarterly report skill")
    async with _client(w.owner) as client:
        detail = await _automation_with_personal_step(client, db, w, mine)
        collector = OutputCollector()
        with output_collector(collector):
            out = await _run(db, w, "delete_my_skill", {"skill_id": str(mine.id)})
        assert collector.skills_changed is True
        assert out["status"] == "deleted" and out["automations_paused"] == 1
        got = (await client.get(f"/api/automations/{detail['id']}")).json()
    assert await db.get(Skill, mine.id) is None
    assert got["broken_steps"] is True and got["status"] == "error"
    assert [s["personal_skill_deleted"] for s in got["steps"] if s["personal_skill_deleted"]] == [
        True
    ]


# --- the gate, the profile, the classification under ceilings ----------


async def test_not_attached_means_not_callable_and_a_profile_deny_applies(db):
    w = await _world(db)
    await attach_server(db, w.p.id, w.builtin.id, ["list_my_skills"])
    assert await check_tool_access(w.owner.id, w.p.id, (w.builtin.id, "list_my_skills"), db)
    decision = await check_tool_access(w.owner.id, w.p.id, (w.builtin.id, "create_my_skill"), db)
    assert not decision
    await attach_server(db, w.p.id, w.builtin.id, None)
    actor = make_actor(w.owner)
    profile = await profiles_svc.create_security_profile(
        actor,
        SecurityProfileCreate(
            name="no-delete",
            tools=[
                SecurityProfileToolEntryIn(
                    mcp_server_id=w.builtin.id, mcp_tool="delete_my_skill", effect="deny"
                )
            ],
        ),
    )
    await profiles_svc.set_user_security_profile(actor, w.owner.id, profile.id)
    decision = await check_tool_access(w.owner.id, w.p.id, (w.builtin.id, "delete_my_skill"), db)
    assert not decision and decision.denied_by == "profile"
    assert await check_tool_access(w.owner.id, w.p.id, (w.builtin.id, "update_my_skill"), db)


async def _turn(db, w: W, model, *, ceiling: str | None = None, collector=None):
    collector = collector if collector is not None else OutputCollector()
    audit_event_id = uuid.uuid4()

    async def _resolve(model_id, _db):
        return model

    async def go():
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            output_collector(collector),
        ):
            return await PersonaSubagent(w.p.id, None).run(
                user_id=w.owner.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="teach me",
                db=db,
            )

    if ceiling is None:
        result = await go()
    else:
        async with ceiling_context(ceiling):
            result = await go()
    await drain_pending_writes()
    return result, audit_event_id, collector


async def _denied_count(db, audit_id) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(AgentTraceEvent)
            .where(
                AgentTraceEvent.audit_event_id == audit_id,
                AgentTraceEvent.event_type == TraceEventType.AUTONOMY_DENIED,
            )
        )
    ).scalar_one()


async def test_an_admin_blocks_read_only_ceiling_allows_reads_and_refuses_writes(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id)
    read_model, _ = _script(
        _call("read_my_skill", skill_id=str(mine.id)), ModelResponse(parts=[TextPart("ok")])
    )
    result, audit_id, _ = await _turn(db, w, read_model, ceiling=MaxAutonomy.READ_ONLY)
    assert result.calls and await _denied_count(db, audit_id) == 0

    write_model, _ = _script(
        _call("create_my_skill", name="Nope"), ModelResponse(parts=[TextPart("ok")])
    )
    with pytest.raises(AutonomyCeilingError):
        await _turn(db, w, write_model, ceiling=MaxAutonomy.READ_ONLY)
    count = (
        await db.execute(
            select(func.count()).select_from(Skill).where(Skill.owner_user_id == w.owner.id)
        )
    ).scalar_one()
    assert count == 1  # only the one seeded above


async def test_an_own_personal_skill_step_runs_unrestricted_and_may_write(db):
    w = await _world(db)
    model, _ = _script(
        _call("create_my_skill", name="From automation"), ModelResponse(parts=[TextPart("ok")])
    )
    result, audit_id, collector = await _turn(db, w, model, ceiling=MaxAutonomy.UNRESTRICTED)
    assert result.calls and await _denied_count(db, audit_id) == 0
    assert collector.skills_changed is True
    names = (
        (await db.execute(select(Skill.display_name).where(Skill.owner_user_id == w.owner.id)))
        .scalars()
        .all()
    )
    assert names == ["From automation"]


# --- records ----------


async def test_no_record_stream_holds_a_skills_text(db):
    w = await _world(db)
    secret = {
        "name": f"{_MARKER}-name",
        "description": f"{_MARKER}-description",
        "expects": f"{_MARKER}-expects",
    }
    existing = await make_personal_skill(
        db, w.owner.id, w.p.id, display_name=f"{_MARKER}-existing", description=f"{_MARKER}-d"
    )
    model, seen = _script(
        _call("create_my_skill", **secret),
        _call("list_my_skills"),
        _call("read_my_skill", skill_id=str(existing.id)),
        _call("update_my_skill", skill_id=str(existing.id), description=f"{_MARKER}-new"),
        ModelResponse(parts=[TextPart(f"Saved {_MARKER}-name for you.")]),
    )
    frames: list[Any] = []

    async def stream_cb(event_type, sequence, actor, payload, ts=None):
        frames.append(payload)

    token = writer._trace_stream_cb.set(stream_cb)
    try:
        result, audit_id, _ = await _turn(db, w, model)
        await asyncio.sleep(0)
    finally:
        writer._trace_stream_cb.reset(token)

    # The model itself read the real text (the list result).
    assert _MARKER in str(seen[2][0])
    events = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id == audit_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(steps) == 4
    records = [
        str(frames),
        str([e.payload for e in events]),
        str([(s.arguments, s.response_summary) for s in steps]),
        str([c.arguments for c in result.calls]),
    ]
    for record in records:
        assert _MARKER not in record
    # Decision 2026-10-21: the turn's ANSWER is logged like any
    # chat answer, so it may quote a personal skill. `chat.py` stores
    # the answer text (`SupervisorResult.response[:500]`) as
    # `audit_tool_calls.response_summary`; only the
    # skill tools' own records above are redacted.
    assert _MARKER in (result.final_text or "")[:500]
    create_step = steps[0]
    assert create_step.arguments == {
        "name_chars": len(secret["name"]),
        "description_chars": len(secret["description"]),
        "expects_chars": len(secret["expects"]),
    }


# --- regression cases ----------


async def test_a_dormant_persona_is_not_found_for_every_tool(db):
    w = await _world(db)
    mine = await make_personal_skill(db, w.owner.id, w.p.id, display_name="Mine on P")
    w.p.enabled = False  # the home persona is no longer reachable
    await db.flush()
    sid = {"skill_id": str(mine.id)}
    for tool, args in (
        ("read_my_skill", sid),
        ("update_my_skill", {**sid, "name": "Renamed"}),
        ("delete_my_skill", sid),
    ):
        assert _NOT_FOUND in await _retry_text(db, w, tool, args), tool
    for tool, args in (("list_my_skills", {}), ("create_my_skill", {"name": "New"})):
        assert "persona is not available" in await _retry_text(db, w, tool, args), tool
    row = await db.get(Skill, mine.id, populate_existing=True)
    assert row is not None and row.display_name == "Mine on P"


async def test_refusals_never_echo_model_supplied_strings(db):
    w = await _world(db)
    secret = "zz-secret-tool-name"
    bad_tools = [
        [_tool(w.srv, secret)],
        [{"server_id": "not-a-uuid-zz", "tool": "peek"}],
        [_tool(w.srv, "peek"), _tool(w.srv, "peek")],
    ]
    for tools in bad_tools:
        text = await _retry_text(db, w, "create_my_skill", {"name": "Bad", "tools": tools})
        assert "zz" not in text and "peek" not in text, text
        assert "tool #" in text
    assert "tool #2 is listed more than once" in await _retry_text(
        db, w, "create_my_skill", {"name": "Bad", "tools": bad_tools[2]}
    )


async def test_a_simultaneous_same_name_save_is_a_clean_conflict(db):
    from sqlalchemy.exc import IntegrityError

    from backend.schemas.personal_skills import PersonalSkillCreate
    from backend.services import personal_skills as pskills
    from backend.services.errors import ConflictError

    w = await _world(db)

    async def boom():
        raise IntegrityError("INSERT", {}, Exception("DETAIL: Key (name)=(p-x) already exists."))

    real_commit = db.commit
    db.commit = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(ConflictError) as exc:
            await pskills.create_personal_skill(
                w.owner.id, PersonalSkillCreate(display_name="Race", persona_id=w.p.id, tools=[])
            )
    finally:
        db.commit = real_commit  # type: ignore[method-assign]
    assert "DETAIL" not in str(exc.value) and "Key" not in str(exc.value)
