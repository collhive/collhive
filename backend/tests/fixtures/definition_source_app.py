"""Shared fixtures for the definition-source integration tests."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.main import create_app
from backend.tests.fixtures.definitions_source import SourceFixture
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SOURCES = "/api/admin/system/definition-sources"
DEFS = "/api/admin/tools/definitions"
ENVS = "/api/admin/tools/environments"
SERVICES = "/api/admin/tools/services"

#: Every module that writes an admin audit row on these paths.
AUDIT_WRITERS = (
    "backend.services.definition_sources.write_admin_action",
    "backend.services.definitions.write_admin_action",
    "backend.services.definition_record_updates.write_admin_action",
    "backend.services.tool_services.write_admin_action",
    "backend.services.execution_environments.write_admin_action",
)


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


class Audit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**c["confirmed_payload"], _tables=c["tables_written"])
            for c in self.calls
            if c["action_type"] == action_type
        ]

    def text(self) -> str:
        return repr(self.calls)


@pytest.fixture
def audit():
    recorder = Audit()
    patches = [patch(target, recorder) for target in AUDIT_WRITERS]
    for p in patches:
        p.start()
    try:
        yield recorder
    finally:
        for p in patches:
            p.stop()


def make_app(user, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def client_for(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest_asyncio.fixture
async def admin(db):
    return await make_user(db, is_admin=True)


@pytest.fixture
def source_fixture(monkeypatch) -> SourceFixture:
    """A standard source (the three service examples and the workspace, 1.0.0) served through
    the real fetcher."""
    source = SourceFixture.standard()
    source.install(monkeypatch)
    return source
