"""Integration tests for the native MCP Servers SERVICE layer.

Proves the extraction in ``backend/services/mcp_servers.py`` is directly
callable and HTTP-agnostic — this is what the Admin Control MCP tools
(``backend/admin_agent/tools/mcp_servers.py`` / ``mcp_servers_write.py``)
call instead of going through the REST layer. Mirrors
``test_llm_models_service.py``'s structure/fixture patterns exactly.

  1. list_mcp_servers() returns every server, ordered by display name.
  2. get_mcp_server() returns the correct server; unknown id raises
     NotFoundError.
  3. list_mcp_server_tools() reads the cached capability_manifest; unknown
     id raises NotFoundError.
  4. create_mcp_server() persists the row AND writes an audit_admin_actions
     row (MCP_DISCOVERED); a best-effort manifest fetch runs immediately
     after — a fetch failure does NOT fail the create.
  5. update_mcp_server() persists a partial patch AND writes a
     CONFIG_FIX_APPLIED audit row; unknown id raises NotFoundError.
  6. delete_mcp_server() removes the row and writes a CONFIG_FIX_APPLIED
     audit row; unknown id raises NotFoundError; a server referenced by a
     skill raises ConflictError and does not delete.
  7. enable_mcp_server()/disable_mcp_server() flip `enabled` AND write a
     CONFIG_FIX_APPLIED audit row.
  8. refresh_manifest() updates the cached manifest; an upstream fetch
     failure raises ValidationError(status_code=502).

Audit-row tests use a COMMITTED session (`session_factory`), not the
per-test rolled-back `db` fixture — `write_admin_action` is fire-and-forget
(`asyncio.create_task`) and opens its own DB session, so the actor it
references via FK must already be committed and visible to that other
session. Mirrors `test_llm_models_service.py`'s pattern.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    McpServerKind,
    OauthEventType,
    WrapperTransport,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AdminAction, AuditOauthEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.mcp_client.manifest import ManifestFetchError
from backend.schemas.mcp_servers import McpServerCreate, McpServerPatch
from backend.services.credential_crypto import encrypt_value
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.mcp_servers import (
    create_mcp_server,
    delete_mcp_server,
    disable_mcp_server,
    enable_mcp_server,
    get_mcp_server,
    list_mcp_server_tools,
    list_mcp_servers,
    refresh_manifest,
    update_mcp_server,
)
from backend.tests.fixtures.fake_oauth_provider import FakeOAuthProvider
from backend.tests.fixtures.model_lists import set_skill_models
from backend.tests.fixtures.persona_access import make_home_persona, own_skill
from backend.tests.integration.conftest import _current_test_session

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
# Session factory for committed reads/writes (audit-row tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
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


async def _make_server(db: AsyncSession, **kwargs) -> McpServer:
    server = McpServer(
        display_name=kwargs.pop("display_name", f"Test Server {uuid.uuid4().hex[:8]}"),
        base_url=kwargs.pop("base_url", "https://mcp.example.com"),
        kind=kwargs.pop("kind", McpServerKind.NATIVE_MCP),
        **kwargs,
    )
    db.add(server)
    await db.flush()
    return server


async def _make_committed_server(session_factory: async_sessionmaker, **kwargs) -> McpServer:
    async with session_factory() as s:
        server = McpServer(
            display_name=kwargs.pop("display_name", f"Test Server {uuid.uuid4().hex[:8]}"),
            base_url=kwargs.pop("base_url", "https://mcp.example.com"),
            kind=kwargs.pop("kind", McpServerKind.NATIVE_MCP),
            **kwargs,
        )
        s.add(server)
        await s.commit()
        await s.refresh(server)
        return server


async def _make_wrapper_server(
    db: AsyncSession,
    operations: list[dict],
    *,
    transport: str = WrapperTransport.HTTP,
) -> McpServer:
    """A ``kind=wrapper`` server with an ``ApiWrapper`` sibling row declaring
    *operations* (each ``{"name": ..., "method": ...}``), mirroring
    ``test_skill_mutating.py``'s helper of the same name."""
    server = McpServer(
        display_name=f"Wrapper {uuid.uuid4().hex[:8]}",
        base_url="https://api.example.com",
        kind=McpServerKind.WRAPPER,
    )
    db.add(server)
    await db.flush()
    db.add(
        ApiWrapper(
            mcp_server_id=server.id,
            transport=transport,
            base_config={},
            token_injection={},
            operations=operations,
        )
    )
    await db.flush()
    return server


async def _make_local_server(db: AsyncSession, declared_manifest: dict) -> McpServer:
    """A ``kind=local`` server with a ``LocalMcpServer`` sibling row declaring
    *declared_manifest* (MCP ``tools/list`` shape), mirroring
    ``test_skill_mutating.py``'s helper of the same name."""
    server = McpServer(
        display_name=f"Local {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.LOCAL,
        capability_manifest=declared_manifest,
    )
    db.add(server)
    await db.flush()
    db.add(
        LocalMcpServer(
            id=server.id,
            command="node",
            args=["server.js"],
            declared_manifest=declared_manifest,
        )
    )
    await db.flush()
    return server


# ---------------------------------------------------------------------------
# list_mcp_servers() / get_mcp_server()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_mcp_servers_returns_all(db):
    server_a = await _make_server(db, display_name="Alpha")
    server_b = await _make_server(db, display_name="Beta")

    results = await list_mcp_servers()

    ids = {r.id for r in results}
    assert server_a.id in ids
    assert server_b.id in ids


@pytest.mark.asyncio
async def test_get_mcp_server_returns_correct_server(db):
    server = await _make_server(db, display_name="Fetch Me")

    result = await get_mcp_server(server.id)

    assert result.id == server.id
    assert result.display_name == "Fetch Me"


@pytest.mark.asyncio
async def test_get_mcp_server_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await get_mcp_server(uuid.uuid4())


# ---------------------------------------------------------------------------
# list_mcp_server_tools()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_mcp_server_tools_reads_capability_manifest(db):
    server = await _make_server(
        db,
        capability_manifest={
            "tools": [{"name": "do_thing", "description": "Does a thing", "inputSchema": {}}]
        },
    )

    tools = await list_mcp_server_tools(server.id)

    assert len(tools) == 1
    assert tools[0].name == "do_thing"
    assert tools[0].description == "Does a thing"


@pytest.mark.asyncio
async def test_list_mcp_server_tools_carries_resolved_mutating_classification(db):
    """Each ``ToolOut`` carries the tool's OWN inferred
    ``mutating`` classification (no skill context — see
    ``backend.mcp_client.mutating.infer_mutating``), so the admin skill editor can
    show a resolved classification for a tool BEFORE it is declared on any
    skill."""
    server = await _make_server(
        db,
        capability_manifest={
            "tools": [
                {"name": "freebusy.query", "annotations": {"readOnlyHint": True}},
                {"name": "events.insert", "annotations": {"readOnlyHint": False}},
                {"name": "events.delete", "annotations": {}},
            ]
        },
    )

    tools = await list_mcp_server_tools(server.id)

    by_name = {t.name: t for t in tools}
    assert by_name["freebusy.query"].mutating is False
    assert by_name["events.insert"].mutating is True
    assert by_name["events.delete"].mutating is None


@pytest.mark.asyncio
async def test_list_mcp_server_tools_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await list_mcp_server_tools(uuid.uuid4())


@pytest.mark.asyncio
async def test_list_mcp_server_tools_carries_resolved_mutating_classification_for_wrapper(db):
    """Same guarantee as the native_mcp classification test above, for a
    ``wrapper`` server: the HTTP-method-derived classification is identical
    to what ``infer_mutating`` would return per tool — a zero-behaviour-change
    pin for the batching refactor of ``list_mcp_server_tools``."""
    server = await _make_wrapper_server(
        db,
        [
            {"name": "list_events", "method": "GET", "path": "/events"},
            {"name": "create_event", "method": "POST", "path": "/events"},
            {"name": "weird_op", "method": "TRACE", "path": "/weird"},
        ],
    )

    tools = await list_mcp_server_tools(server.id)

    by_name = {t.name: t for t in tools}
    assert by_name["list_events"].mutating is False
    assert by_name["create_event"].mutating is True
    assert by_name["weird_op"].mutating is None


@pytest.mark.asyncio
async def test_list_mcp_server_tools_carries_resolved_mutating_classification_for_local(db):
    """Same guarantee as the native_mcp classification test above, for a
    ``local`` server: the MCP-annotation-derived classification is identical
    to what ``infer_mutating`` would return per tool."""
    server = await _make_local_server(
        db,
        {
            "tools": [
                {"name": "read_file", "annotations": {"readOnlyHint": True}},
                {"name": "write_file", "annotations": {"readOnlyHint": False}},
                {"name": "unclassified_tool", "annotations": {}},
            ]
        },
    )

    tools = await list_mcp_server_tools(server.id)

    by_name = {t.name: t for t in tools}
    assert by_name["read_file"].mutating is False
    assert by_name["write_file"].mutating is True
    assert by_name["unclassified_tool"].mutating is None


# ---------------------------------------------------------------------------
# list_mcp_server_tools() — O(1) statements regardless of tool
# count (was O(N) for wrapper/local servers — see backend/mcp_client/mutating.py's
# infer_mutating_for_listing docstring for the full story). Counted for real
# via a `before_cursor_execute` listener, not inferred from timing or from
# the returned data — a test that only asserts on the response would not
# have caught the regression this pins (that's exactly how it shipped
# undetected until measured against a real database).
# ---------------------------------------------------------------------------


async def _count_statements_for_list_tools(server_id: uuid.UUID) -> int:
    """Run ``list_mcp_server_tools(server_id)`` against a fresh session
    published via ``_current_test_session`` (so the service's own `session()`
    seam resolves to it — see the module docstring's "Audit-row tests" note
    and ``test_automation_conversations.py``'s identical pattern), counting
    every SQL statement issued between clearing the log and returning."""
    engine = create_async_engine(ASYNC_URL)
    query_log: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        query_log.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with engine.connect() as conn:
            await conn.begin()
            session = AsyncSession(bind=conn, expire_on_commit=False)
            token = _current_test_session.set(session)
            try:
                query_log.clear()  # only count statements from the call below
                tools = await list_mcp_server_tools(server_id)
                assert len(tools) > 0, "fixture bug: expected at least one tool"
            finally:
                _current_test_session.reset(token)
                await session.close()
                await conn.rollback()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await engine.dispose()

    return len(query_log)


def _wrapper_ops(n: int) -> list[dict]:
    return [{"name": f"tool_{i}", "method": "GET", "path": f"/x/{i}"} for i in range(n)]


def _local_manifest(n: int) -> dict:
    return {
        "tools": [{"name": f"tool_{i}", "annotations": {"readOnlyHint": True}} for i in range(n)]
    }


@pytest.mark.asyncio
async def test_list_mcp_server_tools_issues_o1_statements_for_wrapper_server(session_factory):
    few = await _make_committed_server(
        session_factory, kind=McpServerKind.WRAPPER, display_name=f"wrap-few-{uuid.uuid4()}"
    )
    async with session_factory() as s:
        s.add(
            ApiWrapper(
                mcp_server_id=few.id,
                transport=WrapperTransport.HTTP,
                base_config={},
                token_injection={},
                operations=_wrapper_ops(3),
            )
        )
        await s.commit()

    many = await _make_committed_server(
        session_factory, kind=McpServerKind.WRAPPER, display_name=f"wrap-many-{uuid.uuid4()}"
    )
    async with session_factory() as s:
        s.add(
            ApiWrapper(
                mcp_server_id=many.id,
                transport=WrapperTransport.HTTP,
                base_config={},
                token_injection={},
                operations=_wrapper_ops(30),
            )
        )
        await s.commit()

    few_count = await _count_statements_for_list_tools(few.id)
    many_count = await _count_statements_for_list_tools(many.id)

    # The DoD: statement count does not scale with tool count. Before the
    # fix, `many_count` was `few_count + 27` (one extra `infer_mutating` call
    # per additional tool).
    assert many_count == few_count, (
        f"statement count scaled with tool count: {few_count} tools=3 statements vs "
        f"{many_count} tools=30 statements — list_mcp_server_tools is no longer O(1)"
    )
    # A generous fixed ceiling, not a tight pin on the exact number: proves
    # this is a small constant, not "equal but still linear in some other way".
    # 5, +1 for the one joined read of tool_ask_settings and the workspace default.
    assert few_count <= 6, f"expected a small constant number of statements, got {few_count}"


@pytest.mark.asyncio
async def test_list_mcp_server_tools_issues_o1_statements_for_local_server(session_factory):
    few = await _make_committed_server(
        session_factory,
        kind=McpServerKind.LOCAL,
        base_url=None,
        display_name=f"local-few-{uuid.uuid4()}",
    )
    async with session_factory() as s:
        s.add(
            LocalMcpServer(
                id=few.id,
                command="node",
                args=["server.js"],
                declared_manifest=_local_manifest(3),
            )
        )
        await s.commit()

    many = await _make_committed_server(
        session_factory,
        kind=McpServerKind.LOCAL,
        base_url=None,
        display_name=f"local-many-{uuid.uuid4()}",
    )
    async with session_factory() as s:
        s.add(
            LocalMcpServer(
                id=many.id,
                command="node",
                args=["server.js"],
                declared_manifest=_local_manifest(30),
            )
        )
        await s.commit()

    few_count = await _count_statements_for_list_tools(few.id)
    many_count = await _count_statements_for_list_tools(many.id)

    assert many_count == few_count, (
        f"statement count scaled with tool count: {few_count} tools=3 statements vs "
        f"{many_count} tools=30 statements — list_mcp_server_tools is no longer O(1)"
    )
    # 5, +1 for the one joined read of tool_ask_settings and the workspace default.
    assert few_count <= 6, f"expected a small constant number of statements, got {few_count}"


# ---------------------------------------------------------------------------
# create_mcp_server()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_mcp_server_persists_row_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    body = McpServerCreate(display_name="Service Created Server", base_url="https://mcp.svc.com")

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        before = asyncio.all_tasks()
        result = await create_mcp_server(admin, body)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Service Created Server"
    assert result.enabled is True

    async with session_factory() as s:
        persisted = await s.get(McpServer, result.id)
        assert persisted is not None
        assert persisted.display_name == "Service Created Server"

        audit_result = await s.execute(
            AdminAction.__table__.select().where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.MCP_DISCOVERED.value,
            )
        )
        audit_row = audit_result.mappings().one_or_none()
        assert audit_row is not None, "expected an MCP_DISCOVERED audit row"
        assert audit_row["confirmed_payload"]["id"] == str(result.id)
        assert audit_row["tables_written"] == ["mcp_servers"]


@pytest.mark.asyncio
async def test_create_mcp_server_manifest_fetch_failure_does_not_fail_create(session_factory):
    """Best-effort manifest fetch — an upstream error must not block the create."""
    admin = await _make_committed_admin_user(session_factory)
    body = McpServerCreate(display_name="Survives Fetch Failure", base_url="https://mcp.down.com")

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(side_effect=ManifestFetchError("connection refused")),
    ):
        before = asyncio.all_tasks()
        result = await create_mcp_server(admin, body)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Survives Fetch Failure"

    async with session_factory() as s:
        persisted = await s.get(McpServer, result.id)
        assert persisted is not None
        assert persisted.capability_manifest is None
        assert persisted.manifest_refreshed_at is None


@pytest.mark.asyncio
async def test_create_mcp_server_duplicate_display_name_raises_conflict_error(db):
    """Display names are unique across every tool source, ignoring letter case
    (decision 2026-10-20)."""
    admin = await _make_admin_user(db)
    await _make_server(db, display_name="Taken Name", kind=McpServerKind.LOCAL, base_url=None)

    body = McpServerCreate(display_name="taken NAME", base_url="https://x.com")
    with (
        patch(
            "backend.services.mcp_servers.fetch_manifest", new=AsyncMock(return_value={"tools": []})
        ),
        pytest.raises(ConflictError, match="A tool source with that name already exists."),
    ):
        await create_mcp_server(admin, body)


@pytest.mark.asyncio
async def test_update_mcp_server_rename_to_a_taken_display_name_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    await _make_server(db, display_name="Alpha")
    other = await _make_server(db, display_name="Beta")

    with pytest.raises(ConflictError, match="A tool source with that name already exists."):
        await update_mcp_server(admin, other.id, McpServerPatch(display_name="ALPHA"))
    # A change of letter case on its own name is not a collision.
    result = await update_mcp_server(admin, other.id, McpServerPatch(display_name="BETA"))
    assert result.display_name == "BETA"


def test_create_mcp_server_refuses_a_name_field():
    """No ignored transition field: a stray ``name`` is a validation error (422)."""
    with pytest.raises(PydanticValidationError):
        McpServerCreate.model_validate(
            {"name": "slug", "display_name": "X", "base_url": "https://x.com"}
        )


@pytest.mark.asyncio
async def test_create_mcp_server_blank_display_name_raises_validation_error(db):
    admin = await _make_admin_user(db)
    body = McpServerCreate(display_name="   ", base_url="https://x.com")

    with pytest.raises(ValidationError):
        await create_mcp_server(admin, body)


# ---------------------------------------------------------------------------
# update_mcp_server()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_mcp_server_persists_changes_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    before = asyncio.all_tasks()
    result = await update_mcp_server(
        admin, server.id, McpServerPatch(display_name="Renamed via Service")
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Renamed via Service"

    async with session_factory() as s:
        persisted = await s.get(McpServer, server.id)
        assert persisted.display_name == "Renamed via Service"

        audit_result = await s.execute(
            AdminAction.__table__.select().where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.mappings().one_or_none()
        assert audit_row is not None
        assert audit_row["confirmed_payload"]["server_id"] == str(server.id)


@pytest.mark.asyncio
async def test_update_mcp_server_only_touches_supplied_fields(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db, display_name="Original", base_url="https://orig.com")

    result = await update_mcp_server(admin, server.id, McpServerPatch(base_url="https://new.com"))

    assert result.base_url == "https://new.com"
    assert result.display_name == "Original"  # untouched field preserved


@pytest.mark.asyncio
async def test_update_mcp_server_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await update_mcp_server(admin, uuid.uuid4(), McpServerPatch(display_name="x"))


@pytest.mark.asyncio
async def test_update_mcp_server_oauth_missing_fields_raises_validation_error(db, monkeypatch):
    admin = await _make_admin_user(db)
    server = await _make_server(db)
    # Missing OAuth fields are now discovered first; this upstream
    # publishes no OAuth metadata at all (every request 404s), so the save is
    # still refused, with discovery's reason.
    FakeOAuthProvider(resource="https://elsewhere.example.com/mcp").install(monkeypatch)

    with pytest.raises(ValidationError, match="no OAuth protected-resource metadata"):
        await update_mcp_server(admin, server.id, McpServerPatch(auth_type="oauth"))


# ---------------------------------------------------------------------------
# update_mcp_server() / create_mcp_server(): credential_scope normalization
# (see _normalize_credential_scope's own
# docstring in backend/services/mcp_servers.py).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_mcp_server_switching_away_from_static_resets_credential_scope(
    session_factory,
):
    """Switching a per_user static server to oauth via a normal patch must
    not leave credential_scope='per_user' behind — that stale combination
    is exactly what made the admin UI's per_user "Remove my credential"
    affordance target the server's REAL OAuth token instead. Mutation proof: comment out the reset
    in
    update_mcp_server and this fails.

    Uses the COMMITTED session_factory pattern (like the audit-writing
    tests above), not the per-test rolled-back `db` fixture: this and its
    three siblings below all go through the real update/create service
    functions, whose write_admin_action call is fire-and-forget
    (asyncio.create_task) against its OWN session — an uncommitted actor
    row from the `db` fixture is a genuine, timing-dependent FK race
    against that background task, not merely a slower assertion.
    """
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(
        session_factory, auth_type="static_api_key", credential_scope="per_user"
    )

    before = asyncio.all_tasks()
    result = await update_mcp_server(
        admin,
        server.id,
        McpServerPatch(
            auth_type="oauth",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_token_url="https://idp.example.com/token",
            oauth_client_id="client-id",
            oauth_client_secret="client-secret",  # noqa: S106 - test fixture, not a real secret
        ),
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.auth_type == "oauth"
    assert result.credential_scope == "shared"


@pytest.mark.asyncio
async def test_update_mcp_server_switching_to_none_also_resets_credential_scope(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(
        session_factory, auth_type="static_api_key", credential_scope="per_user"
    )

    before = asyncio.all_tasks()
    result = await update_mcp_server(admin, server.id, McpServerPatch(auth_type="none"))
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.auth_type == "none"
    assert result.credential_scope == "shared"


@pytest.mark.asyncio
async def test_update_mcp_server_staying_static_keeps_explicit_credential_scope(session_factory):
    """The reset must NOT fire while auth_type stays static_api_key — an
    unrelated patch (e.g. renaming) must not disturb a legitimate per_user
    server's scope."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(
        session_factory, auth_type="static_api_key", credential_scope="per_user"
    )

    before = asyncio.all_tasks()
    result = await update_mcp_server(
        admin, server.id, McpServerPatch(display_name=f"Renamed {uuid.uuid4().hex[:6]}")
    )
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.credential_scope == "per_user"


@pytest.mark.asyncio
async def test_create_mcp_server_per_user_scope_ignored_for_non_static_auth_type(session_factory):
    """Same invariant at CREATE time: credential_scope='per_user' requested
    directly alongside a non-static auth_type must not stick."""
    admin = await _make_committed_admin_user(session_factory)

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        before = asyncio.all_tasks()
        result = await create_mcp_server(
            admin,
            McpServerCreate(
                display_name="Create-Time OAuth Server",
                base_url="https://mcp.example.com",
                auth_type="oauth",
                credential_scope="per_user",
                # An OAuth create resolves its settings; a full
                # manual set fetches nothing (no discovery in this test).
                oauth_authorize_url="https://idp.example.com/authorize",
                oauth_token_url="https://idp.example.com/token",
                oauth_client_id="client-123",
                oauth_client_secret="secret-xyz",
            ),
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.auth_type == "oauth"
    assert result.credential_scope == "shared"


# ---------------------------------------------------------------------------
# Decision 2026-10-01: a per-user static server has no shared
# key — saving a server as per-user removes one, and a patch carrying one
# with a resulting per-user scope is refused before anything is written.
# ---------------------------------------------------------------------------

_SHARED_KEY = "sk-shared-1"  # noqa: S105 - test fixture, not a real credential


async def _make_committed_server_with_key(
    session_factory: async_sessionmaker, **kwargs
) -> McpServer:
    async with session_factory() as s:
        encrypted = await encrypt_value(s, _SHARED_KEY)
    return await _make_committed_server(session_factory, static_api_key=encrypted, **kwargs)


async def _stored_key(session_factory: async_sessionmaker, server_id: uuid.UUID) -> bytes | None:
    async with session_factory() as s:
        return (
            await s.execute(sa.select(McpServer.static_api_key).where(McpServer.id == server_id))
        ).scalar_one()


async def _settled(coro):
    before = asyncio.all_tasks()
    result = await coro
    await asyncio.gather(*(asyncio.all_tasks() - before))
    return result


@pytest.mark.asyncio
async def test_update_shared_to_per_user_clears_the_stored_key(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server_with_key(
        session_factory, auth_type="static_api_key", credential_scope="shared"
    )
    assert await _stored_key(session_factory, server.id) is not None

    result = await _settled(
        update_mcp_server(admin, server.id, McpServerPatch(credential_scope="per_user"))
    )

    assert result.credential_scope == "per_user"
    assert result.has_static_api_key is False
    assert await _stored_key(session_factory, server.id) is None


@pytest.mark.asyncio
async def test_update_oauth_to_static_per_user_clears_a_leftover_key(session_factory):
    """Any auth type -> static per_user: a key sitting on the row (e.g. from
    an earlier static-shared life) is removed too."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server_with_key(session_factory, auth_type="none")

    result = await _settled(
        update_mcp_server(
            admin,
            server.id,
            McpServerPatch(auth_type="static_api_key", credential_scope="per_user"),
        )
    )

    assert result.has_static_api_key is False
    assert await _stored_key(session_factory, server.id) is None


@pytest.mark.asyncio
async def test_update_per_user_resave_clears_a_dormant_key_and_shared_switch_cannot_revive_it(
    session_factory,
):
    """A row that was already per-user before that decision and still holds a key:
    any save clears it, so switching that row back to Shared afterwards
    leaves it with no key rather than reviving the dormant one."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server_with_key(
        session_factory, auth_type="static_api_key", credential_scope="per_user"
    )
    assert await _stored_key(session_factory, server.id) is not None

    result = await _settled(
        update_mcp_server(
            admin, server.id, McpServerPatch(display_name=f"Re-saved {uuid.uuid4().hex[:6]}")
        )
    )
    assert result.has_static_api_key is False
    assert await _stored_key(session_factory, server.id) is None

    result = await _settled(
        update_mcp_server(admin, server.id, McpServerPatch(credential_scope="shared"))
    )
    assert result.credential_scope == "shared"
    assert result.has_static_api_key is False
    assert await _stored_key(session_factory, server.id) is None


@pytest.mark.asyncio
async def test_update_staying_shared_keeps_the_stored_key(session_factory):
    """Control: an unrelated patch on a shared server leaves its key alone."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server_with_key(
        session_factory, auth_type="static_api_key", credential_scope="shared"
    )

    result = await _settled(
        update_mcp_server(
            admin, server.id, McpServerPatch(display_name=f"Renamed {uuid.uuid4().hex[:6]}")
        )
    )

    assert result.has_static_api_key is True
    assert await _stored_key(session_factory, server.id) is not None


@pytest.mark.parametrize(
    "patch_fields",
    [
        # shared -> per_user with a key in the same patch
        {"credential_scope": "per_user", "static_api_key": "sk-new"},
        # already per_user, key only
        {"static_api_key": "sk-new"},
        # none -> static per_user with a key
        {"auth_type": "static_api_key", "credential_scope": "per_user", "static_api_key": "sk-new"},
    ],
)
@pytest.mark.asyncio
async def test_update_refuses_a_key_with_a_per_user_scope_and_writes_nothing(
    session_factory, patch_fields
):
    admin = await _make_committed_admin_user(session_factory)
    starting_scope = "per_user" if patch_fields.keys() == {"static_api_key"} else "shared"
    starting_auth = "none" if "auth_type" in patch_fields else "static_api_key"
    before_name = f"Before {uuid.uuid4().hex[:8]}"
    server = await _make_committed_server_with_key(
        session_factory,
        auth_type=starting_auth,
        credential_scope=starting_scope,
        display_name=before_name,
    )
    before_key = await _stored_key(session_factory, server.id)

    with pytest.raises(ValidationError) as excinfo:
        await update_mcp_server(
            admin, server.id, McpServerPatch(display_name="After", **patch_fields)
        )

    assert excinfo.value.status_code == 422
    assert "a per-user server has no shared key; employees enter their own" in str(excinfo.value)
    async with session_factory() as s:
        row = await s.get(McpServer, server.id)
        assert row.display_name == before_name
        assert row.auth_type == starting_auth
        assert row.credential_scope == starting_scope
    assert await _stored_key(session_factory, server.id) == before_key


@pytest.mark.asyncio
async def test_update_shared_scope_with_a_key_is_still_accepted(session_factory):
    """Control for the refusal: Shared + a typed key stores it."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(
        session_factory, auth_type="static_api_key", credential_scope="shared"
    )

    result = await _settled(
        update_mcp_server(admin, server.id, McpServerPatch(static_api_key="sk-new"))
    )

    assert result.has_static_api_key is True


@pytest.mark.asyncio
async def test_create_per_user_never_stores_a_key(session_factory):
    """McpServerCreate has no static_api_key field: a key sent on create is
    dropped by the schema, so a per-user server is never created with one."""
    admin = await _make_committed_admin_user(session_factory)
    body = McpServerCreate.model_validate(
        {
            "display_name": "Create-Time Per-User Server",
            "base_url": "https://mcp.example.com",
            "auth_type": "static_api_key",
            "credential_scope": "per_user",
            "static_api_key": "sk-on-create",
        }
    )

    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        result = await _settled(create_mcp_server(admin, body))

    assert result.credential_scope == "per_user"
    assert result.has_static_api_key is False
    assert await _stored_key(session_factory, result.id) is None


# ---------------------------------------------------------------------------
# enable_mcp_server() / disable_mcp_server()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_then_enable_mcp_server_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    disabled = await disable_mcp_server(admin, server.id)
    await asyncio.sleep(0)
    assert disabled.enabled is False

    async with session_factory() as s:
        persisted = await s.get(McpServer, server.id)
        assert persisted.enabled is False

    before = asyncio.all_tasks()
    enabled = await enable_mcp_server(admin, server.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    assert enabled.enabled is True

    async with session_factory() as s:
        persisted = await s.get(McpServer, server.id)
        assert persisted.enabled is True

        audit_result = await s.execute(
            AdminAction.__table__.select().where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_rows = audit_result.mappings().all()
        assert len(audit_rows) == 2  # one disable, one enable
        enabled_values = {row["confirmed_payload"]["enabled"] for row in audit_rows}
        assert enabled_values == {True, False}


@pytest.mark.asyncio
async def test_enable_mcp_server_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await enable_mcp_server(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_disable_mcp_server_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await disable_mcp_server(admin, uuid.uuid4())


# ---------------------------------------------------------------------------
# delete_mcp_server()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_mcp_server_removes_row_and_writes_audit_action(session_factory):
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory)

    before = asyncio.all_tasks()
    await delete_mcp_server(admin, server.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        assert await s.get(McpServer, server.id) is None

        audit_result = await s.execute(
            AdminAction.__table__.select().where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.CONFIG_FIX_APPLIED.value,
            )
        )
        audit_row = audit_result.mappings().one_or_none()
        assert audit_row is not None
        assert audit_row["confirmed_payload"]["deleted_id"] == str(server.id)


@pytest.mark.asyncio
async def test_delete_mcp_server_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)
    with pytest.raises(NotFoundError):
        await delete_mcp_server(admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_delete_mcp_server_blocked_by_skill_raises_conflict_error(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Blocking Skill")
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, model.id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="tool"))
    await db.flush()

    with pytest.raises(ConflictError):
        await delete_mcp_server(admin, server.id)

    assert await db.get(McpServer, server.id) is not None  # not deleted


@pytest.mark.asyncio
async def test_delete_mcp_server_no_blockers_succeeds(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db)

    await delete_mcp_server(admin, server.id)

    assert await db.get(McpServer, server.id) is None


@pytest.mark.asyncio
async def test_delete_mcp_server_with_oauth_consent_history_succeeds(session_factory):
    """A server an employee ever consented to must still be
    deletable. Before migration 0096, ``audit_oauth_events.mcp_server_id``
    was NOT NULL with a NO-ACTION FK, so this delete raised a raw
    ``ForeignKeyViolationError`` (surfaced as a 500) — the append-only
    audit row is now preserved with ``mcp_server_id`` cleared and its
    ``mcp_server_name`` intact instead of blocking the delete."""
    admin = await _make_committed_admin_user(session_factory)
    server = await _make_committed_server(session_factory, display_name="OAuth consented server")
    server_id, server_name = server.id, server.display_name

    async with session_factory() as s:
        s.add(
            AuditOauthEvent(
                user_id=admin.id,
                mcp_server_id=server_id,
                mcp_server_name=server_name,
                event_type=OauthEventType.CONSENT_INITIAL,
            )
        )
        await s.commit()

    await delete_mcp_server(admin, server_id)

    async with session_factory() as s:
        assert await s.get(McpServer, server_id) is None

        event = (
            await s.execute(
                sa.select(AuditOauthEvent).where(AuditOauthEvent.mcp_server_name == server_name)
            )
        ).scalar_one()
        assert event.mcp_server_id is None
        assert event.mcp_server_name == server_name


async def _make_owner_user(db: AsyncSession) -> User:
    """A plain, non-admin user — the owner of a PERSONAL skill in a test."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"owner-{uid}@test.local",
        display_name="Owner",
        sso_subject=f"sub-owner-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_home_persona_and_owner(db: AsyncSession) -> tuple[Persona, User]:
    """A persona the owner is connected to: the home of their PERSONAL skills
    ."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    owner = await _make_owner_user(db)
    persona = await make_home_persona(db, owner.id, model_id=model.id)
    return persona, owner


async def _assert_tool_less_and_offered(db: AsyncSession, skill_id, persona_id) -> None:
    """The personal skill still exists, declares no tool, and is still
    still on its home persona."""
    assert await db.get(Skill, skill_id) is not None
    tools = await db.execute(sa.select(SkillTool).where(SkillTool.skill_id == skill_id))
    assert tools.scalars().all() == []
    skill = await db.get(Skill, skill_id)
    assert skill.owner_persona_id == persona_id


@pytest.mark.asyncio
async def test_delete_mcp_server_with_only_personal_skill_leaves_it_tool_less(db):
    """A server referenced only by a PERSONAL skill deletes cleanly — the
    personal skill is never a blocker — and
    the skill survives tool-less, still offered by its owner's private
    persona (a tool-less skill is valid)."""
    admin = await _make_admin_user(db)
    server = await _make_server(db)
    persona, owner = await _make_home_persona_and_owner(db)
    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server.id, mcp_tool="tool"))
    await db.flush()
    personal_id = personal.id

    await delete_mcp_server(admin, server.id)

    assert await db.get(McpServer, server.id) is None
    await _assert_tool_less_and_offered(db, personal_id, persona.id)


@pytest.mark.asyncio
async def test_delete_mcp_server_with_shared_and_personal_409_names_only_shared(db):
    """A server referenced by one shared + one personal skill 409s naming
    ONLY the shared skill — the personal skill's slug must never appear in
    the message, and nothing is deleted."""
    admin = await _make_admin_user(db)
    server = await _make_server(db)
    persona, owner = await _make_home_persona_and_owner(db)

    shared = Skill(
        name=f"shared-{uuid.uuid4()}",
        display_name="Shared Skill",
    )
    db.add(shared)
    await db.flush()
    db.add(SkillTool(skill_id=shared.id, mcp_server_id=server.id, mcp_tool="tool-a"))

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server.id, mcp_tool="tool-b"))
    await db.flush()
    personal_slug = personal.name
    personal_id = personal.id

    with pytest.raises(ConflictError) as excinfo:
        await delete_mcp_server(admin, server.id)

    assert shared.name in str(excinfo.value)
    assert personal_slug not in str(excinfo.value)

    # Nothing was touched.
    assert await db.get(McpServer, server.id) is not None
    assert await db.get(Skill, personal_id) is not None


@pytest.mark.asyncio
async def test_delete_mcp_server_personal_skill_spanning_two_servers_is_trimmed_not_deleted(db):
    """A personal skill declaring tools on servers A and B survives a
    delete of B with only A's tools left;
    deleting A too (now its only remaining server) leaves it
    tool-less, not deleted."""
    admin = await _make_admin_user(db)
    server_a = await _make_server(db, display_name=f"server-a-{uuid.uuid4()}")
    server_b = await _make_server(db, display_name=f"server-b-{uuid.uuid4()}")
    persona, owner = await _make_home_persona_and_owner(db)

    personal = Skill(
        name=f"p-{owner.id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name="Personal Skill",
    )
    db.add(personal)
    await db.flush()
    await own_skill(db, personal, owner.id, persona.id)
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_a.id, mcp_tool="tool-a"))
    db.add(SkillTool(skill_id=personal.id, mcp_server_id=server_b.id, mcp_tool="tool-b"))
    await db.flush()
    personal_id = personal.id

    # Delete B — the skill survives, only its tool-b row goes.
    await delete_mcp_server(admin, server_b.id)

    assert await db.get(McpServer, server_b.id) is None
    survivor = await db.get(Skill, personal_id)
    assert survivor is not None
    remaining_tools = (
        (await db.execute(sa.select(SkillTool).where(SkillTool.skill_id == personal_id)))
        .scalars()
        .all()
    )
    assert [t.mcp_server_id for t in remaining_tools] == [server_a.id]

    # Now delete A too — its only remaining server — the skill survives tool-less.
    await delete_mcp_server(admin, server_a.id)

    assert await db.get(McpServer, server_a.id) is None
    await _assert_tool_less_and_offered(db, personal_id, persona.id)


# ---------------------------------------------------------------------------
# refresh_manifest()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_manifest_updates_cached_manifest(db):
    server = await _make_server(db, capability_manifest={"tools": []})

    new_manifest = {"tools": [{"name": "a"}, {"name": "b"}]}
    with patch(
        "backend.services.mcp_servers.fetch_manifest", new=AsyncMock(return_value=new_manifest)
    ):
        result = await refresh_manifest(server.id)

    assert result.tool_count == 2
    assert server.capability_manifest == new_manifest


@pytest.mark.asyncio
async def test_refresh_manifest_unknown_id_raises_not_found_error(db):
    with pytest.raises(NotFoundError):
        await refresh_manifest(uuid.uuid4())


@pytest.mark.asyncio
async def test_refresh_manifest_upstream_failure_raises_validation_error_502(db):
    server = await _make_server(db)

    with (
        patch(
            "backend.services.mcp_servers.fetch_manifest",
            new=AsyncMock(side_effect=ManifestFetchError("timed out")),
        ),
        pytest.raises(ValidationError) as exc_info,
    ):
        await refresh_manifest(server.id)

    assert exc_info.value.status_code == 502


# ---------------------------------------------------------------------------
# refresh_manifest() with acting_user_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_manifest_per_user_no_shared_key_no_acting_user_raises_400(db):
    """Old behaviour, unchanged: no acting_user_id at all -> 400 skip."""
    server = await _make_server(db, auth_type="static_api_key", credential_scope="per_user")
    with pytest.raises(ValidationError) as exc_info:
        await refresh_manifest(server.id)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_refresh_manifest_per_user_acting_admin_own_credential_used(db):
    """The admin refresh endpoint's acting_user_id lets a
    per_user server with no shared key resolve via the admin's OWN stored
    credential instead of failing. Mutation proof: drop the acting_user_id
    plumbing anywhere along resolve_admin_auth_headers -> refresh_manifest
    -> the endpoint, and this fails (400, not tool_count=0)."""
    admin = await _make_admin_user(db)
    server = await _make_server(db, auth_type="static_api_key", credential_scope="per_user")
    encrypted = await encrypt_value(db, "admin-own-key")
    db.add(OauthToken(user_id=admin.id, mcp_server_id=server.id, access_token=encrypted))
    await db.flush()

    seen_kwargs: dict = {}

    async def fake_fetch(base_url, **kwargs):
        seen_kwargs.update(kwargs)
        return {"tools": []}

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fake_fetch):
        result = await refresh_manifest(server.id, acting_user_id=admin.id)

    assert result.tool_count == 0
    assert seen_kwargs.get("auth_headers") == {"Authorization": "Bearer admin-own-key"}


@pytest.mark.asyncio
async def test_refresh_manifest_per_user_acting_admin_no_credential_raises_400_with_marker(db):
    admin = await _make_admin_user(db)
    server = await _make_server(db, auth_type="static_api_key", credential_scope="per_user")

    with pytest.raises(ValidationError) as exc_info:
        await refresh_manifest(server.id, acting_user_id=admin.id)
    assert exc_info.value.status_code == 400
    assert "per-user credential" in str(exc_info.value)
