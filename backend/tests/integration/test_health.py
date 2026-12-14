import logging

import pytest
from fastapi.testclient import TestClient

from backend.api import health
from backend.main import create_app

# No get_db override needed here: the global override in
# backend/tests/integration/conftest.py routes every `Depends(get_db)` call
# to a fresh session against the *test* database, never the app's default
# engine — so there's no pooled-connection/event-loop cleanup to do between
# tests either (the old `_reset_engine` fixture, which disposed the app's
# default `db_session.engine` pool, is gone: that engine is never touched).


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def chat_runner_alive():
    """A chat runner is alive: its presence row, as a
    runner's beat writes it. Without one `/api/health` is degraded."""
    import asyncio
    import uuid

    from backend.services.chat_runners import deregister_runner, register_runner

    runner_id = uuid.uuid4()
    asyncio.run(register_runner(runner_id, "test-runner", 4))
    yield runner_id
    asyncio.run(deregister_runner(runner_id))


def test_health_returns_ok_when_db_pingable(client, chat_runner_alive):
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["checks"]["database"] == "ok"
    assert data["checks"]["bus"] == "ok"
    assert data["checks"]["chat_runner"] == "ok"


def test_health_returns_degraded_when_no_chat_runner_is_alive(client):
    """With no runner every prompt waits."""
    r = client.get("/api/health")
    data = r.json()
    assert data["status"] == "degraded"
    assert data["checks"]["chat_runner"] == "down"
    assert data["checks"]["database"] == "ok"


def test_health_returns_degraded_when_the_bus_is_down(client, monkeypatch):
    """The bus's LISTEN connection is down - this process
    serves chat but no frame reaches the other processes."""

    class DownBus:
        connected = False

    monkeypatch.setattr(health, "get_bus", lambda: DownBus())
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "degraded"
    assert data["checks"]["bus"] == "down"
    assert data["checks"]["database"] == "ok"


def test_health_returns_degraded_when_db_fails(client, monkeypatch):
    # Patch where the symbol is IMPORTED: the route does
    # `from backend.services.health import check_database`, so the name to
    # replace lives on backend.api.health.
    async def fake_check(timeout_s=2.0):
        return False

    monkeypatch.setattr(health, "check_database", fake_check)
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "degraded"
    assert data["checks"]["database"] == "down"


def test_health_does_not_require_auth(client):
    r = client.get("/api/health")
    assert r.status_code == 200


def test_health_request_not_in_access_log(client, caplog):
    with caplog.at_level(logging.INFO, logger="backend.middleware.logging"):
        client.get("/api/health")
    log_records = [r for r in caplog.records if r.name == "backend.middleware.logging"]
    assert log_records == []


def test_health_db_timeout_returns_degraded(client, monkeypatch):
    import asyncio

    async def slow_check(timeout_s=2.0):
        try:
            await asyncio.wait_for(asyncio.sleep(10), timeout=0.01)
            return True
        except TimeoutError:
            return False

    monkeypatch.setattr(health, "check_database", slow_check)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
