"""Execution environments: the service (CRUD, the
structured refusals, the whole-list tool replace, audit), the synthesised
manifest as every reader sees it (resolver, mutating classification,
persona attachment, security profiles, ``check_tool_access``) and the
base-layer runtime refusal. The REST adapter and the Admin Assistant tools:
``test_execution_environments_api.py``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.groups.base import PersonaSubagent
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENVIRONMENTS_UNAVAILABLE_MESSAGE
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AuditStepStatus,
    McpServerKind,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.environments import EnvironmentTool, ExecutionEnvironment
from backend.db.models.governance import AdminAction, AgentTraceEvent, AuditToolCallStep
from backend.db.models.personas import PersonaServer
from backend.db.models.providers import LlmModel, LlmProvider
from backend.mcp_client.mutating import infer_mutating, infer_mutating_for_listing
from backend.mcp_client.tool_resolver import resolve_server_manifest, resolve_server_tools
from backend.rbac.enforce import attached_tools_for_persona, check_tool_access
from backend.sandbox_runner.client import (
    SandboxRunnerNotConfiguredError,
    SandboxRunnerUnavailableError,
)
from backend.sandbox_runner.schemas import EnvironmentImagesRemoved
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import execution_environments as svc
from backend.services import persona_servers, sandbox_runners
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.fixtures.security_profiles import assign_profile
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_BUILTINS_NO_EXEC = [
    "session_start",
    "session_end",
    "read_file",
    "write_file",
    "import_attachment",
]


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


def _render(**overrides: Any) -> EnvironmentToolSpec:
    values: dict[str, Any] = {
        "name": "render",
        "description": "Render one frame of a scene",
        "input_schema": {
            "type": "object",
            "properties": {"scene": {"type": "string"}, "frame": {"type": "integer"}},
            "required": ["scene"],
        },
        "argv_template": ["blender", "-b", "{scene}", "--render-frame={frame}"],
        "timeout_seconds": 600,
    }
    values.update(overrides)
    return EnvironmentToolSpec(**values)


def _list_files() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="list_files", argv_template=["ls", "-la", "/work"], read_only=True
    )


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Blender {uuid.uuid4().hex[:6]}",
        "packages": ["blender", "python3"],
        "tools": [_render(), _list_files()],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as exc_info:
        await coro
    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert set(detail) == {"code", "field", "message"}
    return detail


# ---------------------------------------------------------------------------
# Service — CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_get_list_patch_delete_round_trip(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(display_name="Blender lab"))

    assert created.display_name == "Blender lab"
    assert (created.base_image, created.internet_access, created.exec_tool_enabled) == (
        "debian:trixie-slim",
        False,
        False,
    )
    assert (created.idle_timeout_seconds, created.max_lifetime_seconds, created.max_instances) == (
        900,
        7200,
        3,
    )
    assert [(t.position, t.name) for t in created.tools] == [(0, "render"), (1, "list_files")]
    assert created.manifest_tool_names == [
        "session_start",
        "session_end",
        "render",
        "list_files",
        "read_file",
        "write_file",
        "import_attachment",
    ]

    server = await db.get(McpServer, created.id)
    assert (server.kind, server.base_url, server.auth_type, server.capability_manifest) == (
        McpServerKind.ENVIRONMENT,
        None,
        None,
        None,
    )
    assert await db.get(ExecutionEnvironment, created.id) is not None

    assert (await svc.get_execution_environment(created.id)).tools == created.tools
    assert created.id in [e.id for e in await svc.list_execution_environments()]

    patched = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            exec_tool_enabled=True,
            internet_access=True,
            packages=["blender"],
            tools=[_list_files()],
        ),
    )
    assert [t.name for t in patched.tools] == ["list_files"]
    assert patched.packages == ["blender"]
    assert patched.internet_access is True
    assert patched.manifest_tool_names == [
        "session_start",
        "session_end",
        "list_files",
        "exec",
        "read_file",
        "write_file",
        "import_attachment",
    ]
    # Untouched fields keep their value.
    assert patched.display_name == "Blender lab"
    assert patched.max_instances == 3

    # A patch without `tools` keeps the tool list.
    renamed = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(display_name="Blender")
    )
    assert [t.name for t in renamed.tools] == ["list_files"]
    assert renamed.display_name == "Blender"  # the display name is the only name

    await svc.delete_execution_environment(admin, created.id)
    with pytest.raises(NotFoundError):
        await svc.get_execution_environment(created.id)
    assert await db.get(McpServer, created.id) is None
    remaining = await db.execute(
        select(func.count())
        .select_from(EnvironmentTool)
        .where(EnvironmentTool.environment_id == created.id)
    )
    assert remaining.scalar_one() == 0


@pytest.mark.asyncio
async def test_display_names_are_unique_across_tool_sources_ignoring_case(db):
    """The display name is the only name — a taken one (any kind,
    any letter case) is a 409, on create and on rename."""
    admin = await _admin(db)
    first = await svc.create_execution_environment(admin, _create(display_name="Sandbox"))
    with pytest.raises(ConflictError, match="A tool source with that name already exists."):
        await svc.create_execution_environment(admin, _create(display_name="sandbox"))
    db.add(McpServer(display_name="Taken By A Native", base_url="https://x.example"))
    await db.flush()
    with pytest.raises(ConflictError, match="A tool source with that name already exists."):
        await svc.create_execution_environment(admin, _create(display_name="TAKEN by a native"))
    other = await svc.create_execution_environment(admin, _create(display_name="Other"))
    with pytest.raises(ConflictError, match="A tool source with that name already exists."):
        await svc.update_execution_environment(
            admin, other.id, ExecutionEnvironmentPatch(display_name="SANDBOX")
        )
    # Re-casing its own name is not a collision.
    again = await svc.update_execution_environment(
        admin, first.id, ExecutionEnvironmentPatch(display_name="SANDBOX")
    )
    assert again.display_name == "SANDBOX"


@pytest.mark.asyncio
async def test_an_mcp_server_of_another_kind_is_not_an_environment(db):
    server = McpServer(display_name=f"N {uuid.uuid4().hex[:8]}", base_url="https://x.example")
    db.add(server)
    await db.flush()
    with pytest.raises(NotFoundError):
        await svc.get_execution_environment(server.id)
    with pytest.raises(NotFoundError):
        await svc.update_execution_environment(
            await _admin(db), server.id, ExecutionEnvironmentPatch(max_instances=2)
        )


# ---------------------------------------------------------------------------
# Service — structured refusals, nothing written
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_refusals_are_structured_and_write_nothing(db):
    admin = await _admin(db)
    cases = [
        (_create(packages=["Blender"]), "package_name_invalid", "packages[0]"),
        (_create(tools=[_render(name="exec")]), "tool_name_reserved", "tools[0].name"),
        (
            _create(tools=[_render(argv_template=["blender", "{scene}", "{frames}"])]),
            "argv_placeholder_unknown",
            "tools[0].argv_template[2]",
        ),
        (
            _create(tools=[_render(input_schema={"type": "array"})]),
            "input_schema_invalid",
            "tools[0].input_schema",
        ),
        (
            _create(
                tools=[
                    _render(
                        input_schema={
                            "type": "object",
                            "properties": {"scene": {"type": "object"}},
                        },
                        argv_template=["blender", "{scene}"],
                    )
                ]
            ),
            "input_schema_property_invalid",
            "tools[0].input_schema.properties.scene",
        ),
        (_create(max_instances=0), "max_instances_out_of_range", "max_instances"),
    ]
    before = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()
    for body, code, field in cases:
        detail = await _refusal(svc.create_execution_environment(admin, body))
        assert (detail["code"], detail["field"]) == (code, field)
    after = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()
    assert after == before


@pytest.mark.asyncio
async def test_patch_is_validated_merged_over_the_stored_row_and_writes_nothing(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(max_lifetime_seconds=1200))
    detail = await _refusal(
        svc.update_execution_environment(
            admin,
            created.id,
            ExecutionEnvironmentPatch(idle_timeout_seconds=1800, packages=["ok-package"]),
        )
    )
    assert (detail["code"], detail["field"]) == (
        "idle_timeout_exceeds_lifetime",
        "idle_timeout_seconds",
    )
    detail = await _refusal(
        svc.update_execution_environment(
            admin,
            created.id,
            ExecutionEnvironmentPatch(tools=[_list_files(), _list_files()], packages=["x1"]),
        )
    )
    assert detail["code"] == "tool_name_duplicate"
    unchanged = await svc.get_execution_environment(created.id)
    assert unchanged.packages == ["blender", "python3"]
    assert [t.name for t in unchanged.tools] == ["render", "list_files"]


# ---------------------------------------------------------------------------
# The synthesised manifest, as every reader sees it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolver_and_mutating_classification_read_the_synthesised_manifest(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    server = await db.get(McpServer, created.id)

    tools = await resolve_server_tools(db, server)
    assert sorted(tools) == sorted(["render", "list_files", *_BUILTINS_NO_EXEC])
    assert tools["render"]["input_schema"]["required"] == ["scene"]
    manifest = await resolve_server_manifest(db, server)
    assert "exec" not in [t["name"] for t in manifest["tools"]]

    expected = {
        "session_start": False,
        "session_end": True,
        "read_file": False,
        "write_file": True,
        "import_attachment": True,
        "list_files": False,
        "render": True,
        "exec": None,  # off: not in the manifest
    }
    for name, value in expected.items():
        assert await infer_mutating(db, server.id, name) is value, name
    assert await infer_mutating_for_listing(db, server, list(expected)) == expected

    await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(exec_tool_enabled=True)
    )
    await db.refresh(server)
    assert "exec" in await resolve_server_tools(db, server)
    assert await infer_mutating(db, server.id, "exec") is True


@pytest.mark.asyncio
async def test_a_manifest_change_classifies_an_unclassified_skill_tool(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(tools=[_render()]))
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="S")
    db.add(skill)
    await db.flush()
    row = SkillTool(skill_id=skill.id, mcp_server_id=created.id, mcp_tool="list_files")
    db.add(row)
    await db.flush()
    assert row.mutating is None
    await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(tools=[_render(), _list_files()])
    )
    await db.refresh(row)
    assert row.mutating is False


async def _llm_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://x.example"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:p, pgp_sym_encrypt('k', :key))"
        ),
        {"p": provider.id, "key": DEFAULT_PGCRYPTO_KEY},
    )
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    return model


async def _persona_world(db: AsyncSession):
    admin = await _admin(db)
    environment = await svc.create_execution_environment(admin, _create())
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    return admin, environment, user, persona


@pytest.mark.asyncio
async def test_persona_attachment_lists_the_tools_and_a_profile_can_deny_them(db):
    admin, environment, user, persona = await _persona_world(db)

    # The persona attach UI's catalogue offers the environment and its tools.
    attachable = {
        s.mcp_server_id: s for s in await persona_servers.list_attachable_servers(persona.id)
    }
    assert attachable[environment.id].kind == "environment"
    assert set(attachable[environment.id].tool_names) == set(environment.manifest_tool_names)

    # Attach by name (validated against the synthesised manifest).
    with pytest.raises(ValidationError):
        await persona_servers.set_persona_server(admin, persona.id, environment.id, ["exec"])
    item = await persona_servers.set_persona_server(
        admin, persona.id, environment.id, ["session_start", "render"]
    )
    assert item.effective_tool_names == ["render", "session_start"]

    assert await check_tool_access(user.id, persona.id, (environment.id, "render"), db)
    assert not await check_tool_access(user.id, persona.id, (environment.id, "list_files"), db)

    # The whole manifest.
    await attach_server(db, persona.id, environment.id, None)
    assert await attached_tools_for_persona(user.id, persona.id, db) == {
        environment.id: set(environment.manifest_tool_names)
    }

    # A profile denying one tool, then the whole environment.
    await assign_profile(db, user.id, name="no-render", tools={(environment.id, "render"): "deny"})
    decision = await check_tool_access(user.id, persona.id, (environment.id, "render"), db)
    assert not decision and decision.denied_by == "profile"
    assert await check_tool_access(user.id, persona.id, (environment.id, "session_start"), db)
    await assign_profile(db, user.id, name="no-env", servers={environment.id: "deny"})
    for tool in environment.manifest_tool_names:
        decision = await check_tool_access(user.id, persona.id, (environment.id, tool), db)
        assert decision.denied_by == "profile"


@pytest.mark.asyncio
async def test_delete_cascades_attachments_and_is_blocked_by_a_shared_skill(db):
    admin, environment, _user, persona = await _persona_world(db)
    await attach_server(db, persona.id, environment.id, None)
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="Renderer")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=environment.id, mcp_tool="render"))
    await db.flush()

    with pytest.raises(ConflictError, match=skill.name):
        await svc.delete_execution_environment(admin, environment.id)

    await db.execute(text("DELETE FROM skill_tools WHERE skill_id = :s"), {"s": skill.id})
    await svc.delete_execution_environment(admin, environment.id)
    assert await db.get(PersonaServer, (persona.id, environment.id)) is None


# ---------------------------------------------------------------------------
# A deleted environment's images
# ---------------------------------------------------------------------------


class _RecordingRunner:
    """Stands in for the runner client: records the call, then *behaviour*."""

    def __init__(self, behaviour=None) -> None:
        self.calls: list[uuid.UUID] = []
        self._behaviour = behaviour

    async def remove_environment_images(self, environment_id, *, timeout):
        self.calls.append(environment_id)
        if self._behaviour is not None:
            await self._behaviour(environment_id)
        return EnvironmentImagesRemoved(removed=2, in_use=1)


@pytest.mark.asyncio
async def test_delete_asks_the_runner_only_after_the_commit_and_the_session(
    session_factory, monkeypatch
):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await svc.create_execution_environment(actor, _create())

    events: list[str] = []
    seen_by_another_connection: list[Any] = []
    real_session = svc.session

    @asynccontextmanager
    async def tracked_session():
        events.append("session open")
        async with real_session() as db:
            yield db
        events.append("session closed")

    async def check_committed(environment_id):
        events.append("runner")
        async with session_factory() as other:
            seen_by_another_connection.append(await other.get(McpServer, environment_id))

    runner = _RecordingRunner(check_committed)
    monkeypatch.setattr(svc, "session", tracked_session)
    use_fake_runner_monkeypatch(monkeypatch, runner)
    await svc.delete_execution_environment(actor, created.id)

    assert runner.calls == [created.id]
    assert seen_by_another_connection == [None]  # the delete was committed
    assert events == ["session open", "session closed", "runner"]  # and the session closed


@pytest.mark.asyncio
async def test_a_refused_delete_never_asks_the_runner(db, monkeypatch):
    admin = await _admin(db)
    runner = _RecordingRunner()
    use_fake_runner_monkeypatch(monkeypatch, runner)
    with pytest.raises(NotFoundError):
        await svc.delete_execution_environment(admin, uuid.uuid4())
    assert runner.calls == []


async def _unavailable(_environment_id):
    raise SandboxRunnerUnavailableError("The sandbox runner could not be reached (ConnectError).")


async def _unexpected(_environment_id):
    raise RuntimeError("boom")


async def _hangs(_environment_id):
    await asyncio.sleep(30)


def _not_configured():
    raise SandboxRunnerNotConfiguredError()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("factory", "level", "expected"),
    [
        # No runner, no images: INFO, not a WARNING on every delete.
        (_not_configured, logging.INFO, "no sandbox runner is configured"),
        (lambda: _RecordingRunner(_unavailable), logging.WARNING, "could not be reached"),
        (lambda: _RecordingRunner(_unexpected), logging.WARNING, "failed unexpectedly"),
        (lambda: _RecordingRunner(_hangs), logging.WARNING, "did not answer within"),
    ],
    ids=["not-configured", "runner-error", "unexpected", "timeout"],
)
async def test_the_delete_stands_whatever_the_runner_does(
    db, monkeypatch, caplog, factory, level, expected
):
    caplog.set_level(logging.INFO, logger=svc.__name__)
    monkeypatch.setattr(svc, "ENVIRONMENT_DELETE_IMAGE_CLEANUP_TIMEOUT_SECONDS", 0.2)

    async def _recorded(runner_id=None, *, allow_disabled):
        return factory()

    monkeypatch.setattr(sandbox_runners, "client_for_recorded", _recorded)
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())

    started = time.monotonic()
    await svc.delete_execution_environment(admin, created.id)
    elapsed = time.monotonic() - started

    for model in (McpServer, ExecutionEnvironment):
        remaining = await db.execute(
            select(func.count()).select_from(model).where(model.id == created.id)
        )
        assert remaining.scalar_one() == 0, model
    assert elapsed < 5  # bounded: the hanging runner was cut off at the timeout
    ours = [r for r in caplog.records if r.name == svc.__name__ and r.levelno >= logging.INFO]
    assert len(ours) == 1, [(r.levelname, r.getMessage()) for r in ours]
    assert ours[0].levelno == level
    message = ours[0].getMessage()
    assert str(created.id) in message
    assert expected in message
    if level == logging.WARNING:
        assert "unused-image prune" in message


# ---------------------------------------------------------------------------
# Registration (the exclusion lifted) and the no-runner backstop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_environment_tools_are_offered_to_the_model_beside_other_tools(db):
    """An attached environment registers its tools like any attached server
    (they were left out until the runtime shipped). The
    persona's other tools are offered too; nothing is called."""
    _admin_actor, environment, user, persona = await _persona_world(db)
    await attach_server(db, persona.id, environment.id, None)
    other = McpServer(
        display_name=f"Other {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example",
        auth_type="none",
        capability_manifest={"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]},
    )
    db.add(other)
    await db.flush()
    await attach_server(db, persona.id, other.id, None)
    offered: list[set[str]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append({t.name for t in info.function_tools})
        return ModelResponse(parts=[TextPart(content="No environment here.")])

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    audit_event_id = uuid.uuid4()
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        result = await PersonaSubagent(persona.id, None).run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="start the environment",
            db=db,
        )

    assert result.direct_answer == "No environment here."
    assert offered and "lookup" in offered[0]
    assert set(environment.manifest_tool_names) <= offered[0]
    await drain_pending_writes()
    steps = await db.execute(
        select(func.count())
        .select_from(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
    )
    assert steps.scalar_one() == 0


@pytest.mark.asyncio
async def test_backstop_refuses_a_dispatch_before_identity_proxying_without_a_runner(db):
    """With no sandbox runner configured for this process (the backstop's one remaining case), a
    call passes the access checks and
    is then refused as a tool error (``ModelRetry``) before any credential
    is resolved: no ``identity_proxied``, no ``tool_called``, one ERROR
    step."""
    _admin_actor, environment, user, persona = await _persona_world(db)
    await attach_server(db, persona.id, environment.id, None)
    subagent = PersonaSubagent(persona.id, None)

    async def _never(*args: Any, **kwargs: Any):
        raise AssertionError("no credential resolution or dispatch for an environment")

    audit_event_id = uuid.uuid4()
    failed_calls: list[dict[str, Any]] = []
    with (
        patch.object(subagent, "_resolve_auth", side_effect=_never),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_never),
        pytest.raises(ModelRetry) as exc_info,
    ):
        await subagent._execute_skill_call(
            None,
            {},
            mcp_server_id=environment.id,
            mcp_tool="session_start",
            user_id=user.id,
            audit_event_id=audit_event_id,
            db=db,
            persona=persona,
            server_name=environment.display_name,
            seq_ref=[0],
            position_ref=[0],
            calls=[],
            failed_calls=failed_calls,
            tool_error_policy="retry_read_only",
        )
    assert ENVIRONMENTS_UNAVAILABLE_MESSAGE in str(exc_info.value)
    assert failed_calls == [
        {"skill_name": None, "mcp_tool": "session_start", "error": ENVIRONMENTS_UNAVAILABLE_MESSAGE}
    ]

    await drain_pending_writes()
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
    assert [(s.mcp_tool, s.status, s.response_summary) for s in steps] == [
        ("session_start", AuditStepStatus.ERROR.value, ENVIRONMENTS_UNAVAILABLE_MESSAGE)
    ]
    events = (
        (
            await db.execute(
                select(AgentTraceEvent.event_type).where(
                    AgentTraceEvent.audit_event_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert TraceEventType.TOOL_SELECTED.value in events  # it passed the access gate
    assert TraceEventType.ERROR.value in events
    assert TraceEventType.IDENTITY_PROXIED.value not in events
    assert TraceEventType.TOOL_CALLED.value not in events


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_writes_are_audited(session_factory):
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    created = await svc.create_execution_environment(actor, _create())
    await svc.update_execution_environment(
        actor, created.id, ExecutionEnvironmentPatch(max_instances=5, tools=[_list_files()])
    )
    await svc.delete_execution_environment(actor, created.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == user.id)))
            .scalars()
            .all()
        )
    # Fire-and-forget writes: they may land in any order.
    by_type = {r.action_type: r for r in rows}
    assert len(rows) == 3
    created_row = by_type[AdminActionType.EXECUTION_ENVIRONMENT_CREATED.value]
    updated_row = by_type[AdminActionType.EXECUTION_ENVIRONMENT_UPDATED.value]
    deleted_row = by_type[AdminActionType.EXECUTION_ENVIRONMENT_DELETED.value]
    assert created_row.confirmed_payload["environment_id"] == str(created.id)
    assert created_row.confirmed_payload["tool_names"] == ["render", "list_files"]
    assert created_row.confirmed_payload["packages"] == ["blender", "python3"]
    assert updated_row.confirmed_payload == {
        "environment_id": str(created.id),
        "max_instances": 5,
        "tool_names": ["list_files"],
    }
    assert deleted_row.confirmed_payload == {
        "environment_id": str(created.id),
        "display_name": created.display_name,
    }
    assert all(r.status == "confirmed" for r in rows)
