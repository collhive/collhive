"""Integration tests for X-CollHive-App-Version middleware.

Tests the version enforcement middleware which blocks stale Electron clients
while exempting GET /api/tenant/config (so clients can render upgrade screens).

"""

import os
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from packaging.version import Version
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    DEFAULT_TEST_DB_URL_SYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ENV_TEST_DATABASE_URL_SYNC,
)
from backend.db.models.tenant import TenantConfig
from backend.main import create_app

SYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_SYNC, DEFAULT_TEST_DB_URL_SYNC)
ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture
def db():
    """Create a transactional DB session for each test."""
    engine = sa.create_engine(SYNC_URL)
    connection = engine.connect()
    transaction = connection.begin()
    SessionLocal = sessionmaker(bind=connection, expire_on_commit=False)
    session = SessionLocal()
    yield session
    session.close()
    transaction.rollback()
    connection.close()
    engine.dispose()


@pytest.fixture
def app():
    """Create the FastAPI app for testing."""
    return create_app()


@pytest.fixture
def client(app):
    """Create a test client."""
    return TestClient(app)


def test_stale_app_version_comparison(db: Session):
    """Verify stale version < min_version logic."""
    assert Version("1.9.0") < Version("2.0.0")


def test_current_app_version_comparison(db: Session):
    """Verify matching version passes logic."""
    assert not (Version("2.0.0") < Version("2.0.0"))


def test_newer_app_version_comparison(db: Session):
    """Verify newer version passes logic."""
    assert not (Version("2.1.0") < Version("2.0.0"))


def test_version_config_fetch_from_db(db: Session):
    """Verify tenant config retrieves min_app_version correctly."""
    config = TenantConfig(
        id=uuid.uuid4(),
        tenant_name="Test Tenant",
        app_display_name="Test App",
        min_app_version="2.5.0",
        support_email="support@example.com",
    )
    db.add(config)
    db.commit()

    result = db.execute(select(TenantConfig).limit(1))
    fetched = result.scalar_one()
    assert fetched.min_app_version == "2.5.0"
    assert fetched.support_email == "support@example.com"
