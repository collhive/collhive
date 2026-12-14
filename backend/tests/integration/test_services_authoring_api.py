"""Services: the authoring routes of
``/api/admin/tools/services`` - publish, secrets, Try it and stopping a warm
container - admin-only, their status codes and the write-only secret contract.
The behaviour behind them is covered by ``test_service_authoring.py``."""

from __future__ import annotations

import json
import logging
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.services import ServiceSecret
from backend.schemas.tool_services import ServicePatch
from backend.services import tool_services as svc
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    drive,
    finish_revision,
    make_service_world,
    ok_response,
    use_service_runner,
)
from backend.tests.integration.test_services_api import _app, _client

_BASE = "/api/admin/tools/services"


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


@pytest.fixture(autouse=True)
def _no_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_secrets.write_admin_action"),
        patch("backend.services.service_try.write_admin_action"),
    ):
        yield


@pytest.mark.asyncio
async def test_non_admin_is_refused_on_every_authoring_route(db):
    from backend.tests.integration.test_user_personas_service import make_user

    user = await make_user(db)
    sid, rid = uuid.uuid4(), uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        calls = [
            client.post(f"{_BASE}/{sid}/revisions/{rid}/publish"),
            client.post(f"{_BASE}/{sid}/try", json={"tool": "search"}),
            client.get(f"{_BASE}/{sid}/secrets"),
            client.put(f"{_BASE}/{sid}/secrets/API_KEY", json={"value": "v-1234"}),
            client.delete(f"{_BASE}/{sid}/secrets/API_KEY"),
            client.post(f"{_BASE}/containers/{sid}/stop"),
        ]
        for call in calls:
            assert (await call).status_code == 403


@pytest.mark.asyncio
async def test_publish_moves_the_pointer_and_refuses_what_it_should(db, runner):
    world = await make_service_world(db, runner)
    draft = (
        await svc.update_service(
            world.admin, world.service.id, ServicePatch(source=world.revision.source + "# v2\n")
        )
    ).latest_revision
    from backend.db.models.identity import User

    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        queued = await client.post(f"{_BASE}/{world.service.id}/revisions/{draft.id}/publish")
        assert queued.status_code == 422
        assert queued.json()["detail"]["code"] == "revision_not_succeeded"

        done = await finish_revision(
            db,
            world.service.id,
            source=world.revision.source + "# v2\n",
            image_hash=world.service.image_hash,
            tools=[SEARCH_TOOL],
            minutes=20,
        )
        ok = await client.post(f"{_BASE}/{world.service.id}/revisions/{done.id}/publish")
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["published_revision"]["id"] == str(done.id)
        assert (
            body["published_by"] == str(world.admin.id) and body["has_unpublished_changes"] is False
        )
        again = await client.post(f"{_BASE}/{world.service.id}/revisions/{done.id}/publish")
        assert again.status_code == 409 and "already published" in again.json()["detail"]
        # Rollback is the same call on an older version.
        back = await client.post(
            f"{_BASE}/{world.service.id}/revisions/{world.revision.id}/publish"
        )
        assert back.status_code == 200 and back.json()["published_revision"]["id"] == str(
            world.revision.id
        )
        assert (
            await client.post(f"{_BASE}/{world.service.id}/revisions/{uuid.uuid4()}/publish")
        ).status_code == 404
        detail = await client.get(f"{_BASE}/{world.service.id}/revisions/{done.id}")
        assert (
            detail.json()["published"] is False and "+# v2" in detail.json()["diff_from_previous"]
        )


@pytest.mark.asyncio
async def test_secrets_are_write_only_over_http(db, runner):
    from backend.db.models.identity import User

    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        put = await client.put(f"{_BASE}/{world.service.id}/secrets/API_KEY", json={"value": value})
        assert put.status_code == 200, put.text
        assert set(put.json()) == {"name", "is_set", "updated_at"}
        assert put.json()["name"] == "API_KEY" and put.json()["is_set"] is True
        listing = await client.get(f"{_BASE}/{world.service.id}/secrets")
        assert listing.status_code == 200
        assert [(s["name"], s["is_set"]) for s in listing.json()["secrets"]] == [("API_KEY", True)]
        assert set(listing.json()["secrets"][0]) == {"name", "is_set", "updated_at"}
        # No response of the service carries the value.
        for url in (f"{_BASE}/{world.service.id}", f"{_BASE}"):
            assert value not in (await client.get(url)).text
        # Replace, then clear.
        assert (
            await client.put(f"{_BASE}/{world.service.id}/secrets/API_KEY", json={"value": "x" * 8})
        ).status_code == 200
        assert (
            await client.delete(f"{_BASE}/{world.service.id}/secrets/API_KEY")
        ).status_code == 204
        assert (
            await client.delete(f"{_BASE}/{world.service.id}/secrets/API_KEY")
        ).status_code == 404
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}/secrets")).status_code == 404
        # Refusals are the structured 422.
        bad = await client.put(f"{_BASE}/{world.service.id}/secrets/bad-name", json={"value": "v"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "secret_name_invalid"
        empty = await client.put(f"{_BASE}/{world.service.id}/secrets/API_KEY", json={"value": ""})
        assert (
            empty.status_code == 422 and empty.json()["detail"]["code"] == "secret_value_required"
        )
    assert (await db.execute(select(ServiceSecret))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_failing_secret_write_never_logs_the_value_even_with_body_logging_on(
    db, runner, caplog, monkeypatch
):
    from backend.db.models.identity import User

    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    world = await make_service_world(db, runner)
    admin = await db.get(User, world.admin.id)
    value = "super-secret-secret-value-xyz"
    with caplog.at_level(logging.DEBUG):
        async with _client(_app(admin)) as client:
            refused = await client.put(
                f"{_BASE}/{world.service.id}/secrets/not_valid", json={"value": value}
            )
    assert refused.status_code == 422
    everything = " ".join(
        record.getMessage() + json.dumps(record.__dict__, default=str) for record in caplog.records
    )
    assert value not in everything


@pytest.mark.asyncio
async def test_try_it_answers_200_for_a_failed_run_and_404_for_an_unknown_service(db, runner):
    from backend.db.models.identity import User

    world = await make_service_world(db, runner)
    runner.call_handler = lambda request: ok_response({"n": 1}, logs=["hello"])
    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        ran = await client.post(
            f"{_BASE}/{world.service.id}/try", json={"tool": "search", "arguments": {"q": "x"}}
        )
        assert ran.status_code == 200, ran.text
        assert ran.json()["outcome"] == "ok" and ran.json()["result"] == {"n": 1}
        assert ran.json()["logs"] == ["hello"] and ran.json()["revision_number"] >= 1
        refused = await client.post(
            f"{_BASE}/{world.service.id}/try", json={"tool": "search", "arguments": {}}
        )
        assert refused.status_code == 200 and refused.json()["outcome"] == "refused"
        missing = await client.post(f"{_BASE}/{uuid.uuid4()}/try", json={"tool": "search"})
        assert missing.status_code == 404
        unknown_revision = await client.post(
            f"{_BASE}/{world.service.id}/try",
            json={"tool": "search", "arguments": {"q": "x"}, "revision_id": str(uuid.uuid4())},
        )
        assert unknown_revision.status_code == 404


@pytest.mark.asyncio
async def test_a_container_can_be_stopped_over_http(db, runner):
    from backend.db.models.identity import User

    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        (listed,) = (await client.get(f"{_BASE}/containers")).json()
        assert listed["published_revision"] is True and listed["revision_number"] >= 1
        stop = await client.post(f"{_BASE}/containers/{listed['id']}/stop")
        assert stop.status_code == 200 and stop.json()["stopped"] is True
        assert (await client.get(f"{_BASE}/containers")).json() == []
        assert (await client.post(f"{_BASE}/containers/{listed['id']}/stop")).json()[
            "stopped"
        ] is False
        assert (await client.post(f"{_BASE}/containers/{uuid.uuid4()}/stop")).status_code == 404
