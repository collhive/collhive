"""Integration test: POST /api/admin/tools/mcp-servers/{id}/refresh backfills
null-classified skills on that server via reclassify_null_skills_for_server.

Publishing an annotated manifest upstream, then hitting the refresh endpoint,
should classify the server's mutating=NULL skills without touching any skill
already explicitly classified (admin override or prior inference).
"""

import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


async def _make_skill(
    db: AsyncSession, server: McpServer, mcp_tool: str, *, mutating: bool | None
) -> SkillTool:
    """Create a skill declaring *server*/*mcp_tool* with an explicit
    ``mutating`` override on its ``skill_tools`` row (the
    classification lives there now, not on ``skills``). Returns the
    ``skill_tools`` row, since that's what the backfill reads/writes."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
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


@pytest.mark.asyncio
async def test_refresh_manifest_backfills_null_skills_from_annotations(db):
    """Publishing readOnlyHint/destructiveHint annotations then refreshing the
    manifest classifies the server's mutating=NULL skills, and reports the
    count in the response; explicit classifications are left untouched."""
    admin = await _make_admin_user(db)

    server = McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
        capability_manifest={"tools": []},  # stale — refresh replaces this
    )
    db.add(server)
    await db.flush()

    null_read = await _make_skill(db, server, "list-things", mutating=None)
    null_write = await _make_skill(db, server, "delete-things", mutating=None)
    stays_null = await _make_skill(db, server, "mystery-thing", mutating=None)
    overridden = await _make_skill(db, server, "list-things-2", mutating=True)

    new_manifest = {
        "tools": [
            {"name": "list-things", "annotations": {"readOnlyHint": True}},
            {"name": "delete-things", "annotations": {"readOnlyHint": False}},
            {"name": "mystery-thing"},  # no annotations
            {"name": "list-things-2", "annotations": {"readOnlyHint": True}},
        ]
    }

    app = _make_app(admin, db)
    with patch(
        # Since the service-layer extraction, the refresh endpoint's
        # fetch_manifest call is made from backend.services.mcp_servers, not
        # this router module — patch where imported, not where defined (see
        # docs/claude-roles/CLAUDE-CODER.md).
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value=new_manifest),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["tool_count"] == 4
    assert body["reclassified_count"] == 2  # list-things + delete-things only

    result = await db.execute(
        select(SkillTool.id, SkillTool.mutating).where(SkillTool.mcp_server_id == server.id)
    )
    by_id = dict(result.all())
    assert by_id[null_read.id] is False
    assert by_id[null_write.id] is True
    assert by_id[stays_null.id] is None
    # Explicit admin override survives even though the manifest now says read-only.
    assert by_id[overridden.id] is True
