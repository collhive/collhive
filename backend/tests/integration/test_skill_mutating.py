"""Integration tests for infer_mutating and its native_mcp/local
annotation-based extension + null-skill backfill.

Covers the read-only vs mutating inference over a wrapper's HTTP operations,
MCP tool annotations for native_mcp/local servers, the null (unclassified)
fallbacks, and reclassify_null_skills_for_server. Enforcement is not
tested here.
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
    WrapperTransport,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.mcp_client.mutating import infer_mutating, reclassify_null_skills_for_server
from backend.tests.integration.conftest import _current_test_session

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


async def _make_wrapper_server(
    db: AsyncSession,
    operations: list[dict],
    *,
    transport: str = WrapperTransport.HTTP,
) -> McpServer:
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


async def _make_native_server(db: AsyncSession, manifest: dict | None = None) -> McpServer:
    server = McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
        capability_manifest=manifest,
    )
    db.add(server)
    await db.flush()
    return server


async def _make_local_server(db: AsyncSession, declared_manifest: dict) -> McpServer:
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


async def _make_skill_bound_to(
    db: AsyncSession,
    server: McpServer,
    mcp_tool: str,
    *,
    mutating: bool | None = None,
) -> SkillTool:
    """Create a skill declaring *server*/*mcp_tool*, with an explicit
    ``mutating`` override on that declared row (the
    classification lives on ``skill_tools``, not ``skills``, now).

    Returns the ``skill_tools`` row (not the ``Skill``) since that's what
    ``reclassify_null_skills_for_server`` reads/writes and what callers need
    to refresh/assert on.

    Creates a fresh skill each time — cheap and avoids cross-test
    coupling on shared fixtures.
    """
    skill = Skill(
        name=f"sk-{uuid.uuid4()}",
        display_name="Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    tool = SkillTool(
        skill_id=skill.id,
        mcp_server_id=server.id,
        mcp_tool=mcp_tool,
        mutating=mutating,
    )
    db.add(tool)
    await db.flush()
    return tool


_OPS = [
    {"name": "list-events", "method": "GET"},
    {"name": "create-event", "method": "POST"},
    {"name": "update-event", "method": "PATCH"},
    {"name": "delete-event", "method": "DELETE"},
    {"name": "odd-one", "method": "TRACE"},
    {"name": "no-method"},
]


@pytest.mark.asyncio
async def test_get_operation_is_read_only(db):
    server = await _make_wrapper_server(db, _OPS)
    assert await infer_mutating(db, server.id, "list-events") is False


@pytest.mark.asyncio
async def test_write_methods_are_mutating(db):
    server = await _make_wrapper_server(db, _OPS)
    for tool in ("create-event", "update-event", "delete-event"):
        assert await infer_mutating(db, server.id, tool) is True


@pytest.mark.asyncio
async def test_unknown_method_is_unclassified(db):
    server = await _make_wrapper_server(db, _OPS)
    assert await infer_mutating(db, server.id, "odd-one") is None


@pytest.mark.asyncio
async def test_missing_method_field_is_unclassified(db):
    server = await _make_wrapper_server(db, _OPS)
    assert await infer_mutating(db, server.id, "no-method") is None


@pytest.mark.asyncio
async def test_tool_not_in_operations_is_unclassified(db):
    server = await _make_wrapper_server(db, _OPS)
    assert await infer_mutating(db, server.id, "does-not-exist") is None


@pytest.mark.asyncio
async def test_cli_transport_wrapper_is_unclassified(db):
    # CLI transport has no deterministic method signal.
    server = await _make_wrapper_server(
        db, [{"name": "run", "method": "POST"}], transport=WrapperTransport.CLI_SUBPROCESS
    )
    assert await infer_mutating(db, server.id, "run") is None


@pytest.mark.asyncio
async def test_native_server_is_unclassified(db):
    server = await _make_native_server(db)
    assert await infer_mutating(db, server.id, "anything") is None


@pytest.mark.asyncio
async def test_unknown_server_is_unclassified(db):
    assert await infer_mutating(db, uuid.uuid4(), "anything") is None


# ---------------------------------------------------------------------------
# native_mcp: MCP tool annotations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_read_only_hint_true_is_read_only(db):
    manifest = {"tools": [{"name": "list-things", "annotations": {"readOnlyHint": True}}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "list-things") is False


@pytest.mark.asyncio
async def test_native_read_only_hint_false_is_mutating(db):
    manifest = {"tools": [{"name": "append-thing", "annotations": {"readOnlyHint": False}}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "append-thing") is True


@pytest.mark.asyncio
async def test_native_destructive_hint_fallback_is_mutating(db):
    """readOnlyHint absent, destructiveHint:true → mutating (fallback promotion only)."""
    manifest = {"tools": [{"name": "delete-thing", "annotations": {"destructiveHint": True}}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "delete-thing") is True


@pytest.mark.asyncio
async def test_native_destructive_hint_cannot_downgrade_to_read_only(db):
    """destructiveHint:false with no readOnlyHint must NOT be inferred as read-only."""
    manifest = {"tools": [{"name": "safe-ish-thing", "annotations": {"destructiveHint": False}}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "safe-ish-thing") is None


@pytest.mark.asyncio
async def test_native_no_annotations_is_unclassified(db):
    manifest = {"tools": [{"name": "plain-tool"}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "plain-tool") is None


@pytest.mark.asyncio
async def test_native_tool_not_in_manifest_is_unclassified(db):
    manifest = {"tools": [{"name": "other-tool", "annotations": {"readOnlyHint": True}}]}
    server = await _make_native_server(db, manifest)
    assert await infer_mutating(db, server.id, "does-not-exist") is None


@pytest.mark.asyncio
async def test_native_no_manifest_is_unclassified(db):
    server = await _make_native_server(db, manifest=None)
    assert await infer_mutating(db, server.id, "anything") is None


# ---------------------------------------------------------------------------
# Local: MCP tool annotations read from declared_manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_read_only_hint_true_is_read_only(db):
    manifest = {"tools": [{"name": "read-file", "annotations": {"readOnlyHint": True}}]}
    server = await _make_local_server(db, manifest)
    assert await infer_mutating(db, server.id, "read-file") is False


@pytest.mark.asyncio
async def test_local_read_only_hint_false_is_mutating(db):
    manifest = {"tools": [{"name": "write-file", "annotations": {"readOnlyHint": False}}]}
    server = await _make_local_server(db, manifest)
    assert await infer_mutating(db, server.id, "write-file") is True


@pytest.mark.asyncio
async def test_local_destructive_hint_fallback_is_mutating(db):
    manifest = {"tools": [{"name": "rm-file", "annotations": {"destructiveHint": True}}]}
    server = await _make_local_server(db, manifest)
    assert await infer_mutating(db, server.id, "rm-file") is True


@pytest.mark.asyncio
async def test_local_no_annotations_is_unclassified(db):
    manifest = {"tools": [{"name": "plain-tool"}]}
    server = await _make_local_server(db, manifest)
    assert await infer_mutating(db, server.id, "plain-tool") is None


@pytest.mark.asyncio
async def test_local_tool_not_in_manifest_is_unclassified(db):
    manifest = {"tools": [{"name": "other-tool", "annotations": {"readOnlyHint": True}}]}
    server = await _make_local_server(db, manifest)
    assert await infer_mutating(db, server.id, "does-not-exist") is None


# ---------------------------------------------------------------------------
# reclassify_null_skills_for_server — the backfill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reclassify_fills_only_null_skills(db):
    manifest = {
        "tools": [
            {"name": "list-things", "annotations": {"readOnlyHint": True}},
            {"name": "delete-things", "annotations": {"readOnlyHint": False}},
            {"name": "mystery-thing"},  # no annotations → stays null
        ]
    }
    server = await _make_native_server(db, manifest)
    null_read = await _make_skill_bound_to(db, server, "list-things", mutating=None)
    null_write = await _make_skill_bound_to(db, server, "delete-things", mutating=None)
    stays_null = await _make_skill_bound_to(db, server, "mystery-thing", mutating=None)

    count = await reclassify_null_skills_for_server(db, server.id)
    await db.flush()

    assert count == 2  # only the two with a usable annotation
    await db.refresh(null_read)
    await db.refresh(null_write)
    await db.refresh(stays_null)
    assert null_read.mutating is False
    assert null_write.mutating is True
    assert stays_null.mutating is None


@pytest.mark.asyncio
async def test_reclassify_never_overwrites_explicit_true_or_false(db):
    """The load-bearing override-safety test: an admin override (or a prior
    inference) must survive reclassification even if the manifest now
    contradicts it."""
    manifest = {
        "tools": [
            {"name": "list-things", "annotations": {"readOnlyHint": True}},
            {"name": "delete-things", "annotations": {"readOnlyHint": False}},
        ]
    }
    server = await _make_native_server(db, manifest)
    # Admin explicitly marked "list-things" as mutating despite the server now
    # claiming it's read-only — reclassify must NOT flip it.
    overridden_true = await _make_skill_bound_to(db, server, "list-things", mutating=True)
    # Admin explicitly marked "delete-things" as read-only despite the server
    # now claiming it's mutating — reclassify must NOT flip it either.
    overridden_false = await _make_skill_bound_to(db, server, "delete-things", mutating=False)

    count = await reclassify_null_skills_for_server(db, server.id)
    await db.flush()

    assert count == 0
    await db.refresh(overridden_true)
    await db.refresh(overridden_false)
    assert overridden_true.mutating is True
    assert overridden_false.mutating is False


@pytest.mark.asyncio
async def test_reclassify_ignores_skills_on_other_servers(db):
    manifest = {"tools": [{"name": "list-things", "annotations": {"readOnlyHint": True}}]}
    server = await _make_native_server(db, manifest)
    other_server = await _make_native_server(db, manifest)
    other_skill = await _make_skill_bound_to(db, other_server, "list-things", mutating=None)

    count = await reclassify_null_skills_for_server(db, server.id)
    await db.flush()

    assert count == 0
    await db.refresh(other_skill)
    assert other_skill.mutating is None


@pytest.mark.asyncio
async def test_reclassify_returns_zero_for_server_with_no_null_skills(db):
    manifest = {"tools": [{"name": "list-things", "annotations": {"readOnlyHint": True}}]}
    server = await _make_native_server(db, manifest)
    count = await reclassify_null_skills_for_server(db, server.id)
    assert count == 0
