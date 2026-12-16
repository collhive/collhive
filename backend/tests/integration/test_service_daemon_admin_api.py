"""The admin's view of a service's daemons: ``GET /{id}/daemons`` merges the published version's
daemons with their live state and with what CollHive gave up on (a runner that cannot be asked is a
partial answer; a daemon's output is scrubbed of the service's secrets), and ``POST
/{id}/daemons/restart`` clears what was given up on, ends the live containers and is audited. Both
are admin-only. The database and the services are real; the runner is the in-memory
``ServiceRunner``."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import (
    SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS,
    SERVICE_DAEMON_LOG_BUFFER_BYTES,
    SERVICE_DAEMON_STATUS_LOG_CHARS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.identity import User
from backend.sandbox_runner.client import SandboxRunnerUnavailableError
from backend.sandbox_runner.schemas import DaemonInfo
from backend.schemas.tool_services import ServicePatch
from backend.services import service_daemon_state, service_secrets
from backend.services import tool_services as svc
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    use_service_runner,
)
from backend.tests.integration.test_services_api import _app, _client

_BASE = "/api/admin/tools/services"
ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
WEB = {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}}
IDX = {"name": "idx", "command": ["idx.sh"]}


class _Audit:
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
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.service_daemon_status.write_admin_action", recorder),
    ):
        yield recorder


def _info(name: str, state: str = "ready", **fields) -> DaemonInfo:
    return DaemonInfo(
        **{"name": name, "state": state, "restart_count": 0, "log_tail": "", **fields}
    )


async def _world_with_container(db, runner, daemons=(WEB, IDX)):
    world = await make_service_world(db, runner, daemons=list(daemons))
    await drive(world, db, {"q": "x"})
    (sandbox_id,) = runner.sandbox_ids
    admin = await db.get(User, world.admin.id)
    return world, sandbox_id, admin


@pytest.mark.asyncio
async def test_the_status_merges_the_declared_daemons_with_their_live_state(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    runner.daemon_infos[sandbox_id] = [
        _info("web", "restarting", restart_count=2, last_exit_code=137, log_tail="boom\n"),
        _info("idx"),
    ]
    async with _client(_app(admin)) as client:
        got = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()
    assert got["container_running"] is True and got["live_error"] is None
    assert got["revision_number"] == world.revision.number and got["draft_daemons"] is None
    web, idx = got["daemons"]
    assert web["definition"]["name"] == "web" and web["definition"]["ready"]["port"] == 8888
    assert (web["state"], web["restart_count"], web["last_exit_code"]) == ("restarting", 2, 137)
    assert web["log_tail"] == "boom\n" and web["failed"] is False and web["failed_until"] is None
    assert (idx["state"], idx["restart_count"]) == ("ready", 0)


@pytest.mark.asyncio
async def test_a_given_up_daemon_says_so_and_when_it_clears(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    runner.daemon_infos[sandbox_id] = [_info("web", "exhausted"), _info("idx")]
    now = datetime.now(UTC)
    record = service_daemon_state.record_exhausted
    await record(
        world.service.id,
        world.revision.id,
        ["web"],
        container_started_at=now - timedelta(hours=1),
        now=now - timedelta(seconds=30),
    )
    await record(
        world.service.id,
        world.revision.id,
        ["web"],
        container_started_at=now - timedelta(seconds=20),
        now=now,
    )
    async with _client(_app(admin)) as client:
        web, idx = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()["daemons"]
    assert web["failed"] is True and idx["failed"] is False
    clears = datetime.fromisoformat(web["failed_until"])
    assert abs((clears - now).total_seconds() - SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS) < 5


@pytest.mark.asyncio
async def test_without_a_live_container_the_daemons_are_not_running(db, runner):
    world = await make_service_world(db, runner, daemons=[WEB])
    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        got = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()
    assert got["container_running"] is False and got["live_error"] is None
    assert [(d["definition"]["name"], d["state"]) for d in got["daemons"]] == [
        ("web", "not_running")
    ]


@pytest.mark.asyncio
async def test_a_runner_that_cannot_be_asked_gives_a_partial_answer_not_an_error(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    runner.daemons_error = SandboxRunnerUnavailableError("connection refused")
    async with _client(_app(admin)) as client:
        response = await client.get(f"{_BASE}/{world.service.id}/daemons")
    assert response.status_code == 200
    got = response.json()
    assert got["container_running"] is True
    assert "could not be reached" in got["live_error"]
    assert [d["state"] for d in got["daemons"]] == ["unknown", "unknown"]
    assert [d["definition"]["name"] for d in got["daemons"]] == ["web", "idx"]


@pytest.mark.asyncio
async def test_a_newer_draft_container_does_not_hide_the_published_ones_daemons(db, runner):
    from backend.db.models.services import ServiceContainer
    from backend.tests.fixtures.service_calls import finish_revision

    world, sandbox_id, admin = await _world_with_container(db, runner)
    runner.daemon_infos[sandbox_id] = [_info("web", "ready"), _info("idx")]
    draft = await finish_revision(
        db,
        world.service.id,
        source=world.revision.source,
        image_hash=world.service.image_hash,
        tools=world.revision.tools,
        minutes=30,
        daemons=[{"name": "other", "command": ["o.sh"]}],
    )
    row = ServiceContainer(
        service_id=world.service.id,
        revision_id=draft.id,
        image_hash=world.service.image_hash,
        source_hash=draft.source_hash,
        config_hash="d" * 64,
        status="running",
        sandbox_id="draft-sandbox",
    )
    db.add(row)
    await db.flush()
    await db.execute(
        sa.text(
            "UPDATE service_containers SET started_at = now() + interval '1 minute' WHERE id = :i"
        ),
        {"i": row.id},
    )
    await db.commit()
    runner.daemon_infos["draft-sandbox"] = [_info("other", "exhausted", restart_count=9)]
    async with _client(_app(admin)) as client:
        got = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()
    assert [(d["definition"]["name"], d["state"]) for d in got["daemons"]] == [
        ("web", "ready"),
        ("idx", "ready"),
    ]


@pytest.mark.asyncio
async def test_a_secret_cut_by_the_start_of_the_window_leaves_no_fragment(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "hunter2-secret")
    keep = SERVICE_DAEMON_STATUS_LOG_CHARS
    # the secret straddles the start of the shown window: its last 4 characters are inside it
    log = "a" * 100 + "hunter2-secret" + "b" * (keep - 4)
    assert log[-keep:].startswith("cret")
    runner.daemon_infos[sandbox_id] = [_info("web", log_tail=log), _info("idx")]
    async with _client(_app(admin)) as client:
        web = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()["daemons"][0]
    assert "cret" not in web["log_tail"] and "hunter" not in web["log_tail"]


@pytest.mark.asyncio
async def test_a_full_log_buffer_is_cut_to_its_end(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    full = "cut-first-line\n" + "x" * (SERVICE_DAEMON_LOG_BUFFER_BYTES - 20) + "\nlast\n"
    runner.daemon_infos[sandbox_id] = [_info("web", log_tail=full), _info("idx")]
    async with _client(_app(admin)) as client:
        web = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()["daemons"][0]
    assert (
        "cut-first-line" not in web["log_tail"]
        and web["log_tail"].endswith("last\n")
        and len(web["log_tail"]) <= SERVICE_DAEMON_STATUS_LOG_CHARS
    )


@pytest.mark.asyncio
async def test_the_log_is_scrubbed_of_the_services_secrets(db, runner):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "hunter2-secret")
    runner.daemon_infos[sandbox_id] = [
        _info("web", log_tail="connecting with hunter2-secret and aHVudGVyMi1zZWNyZXQ=\nok\n"),
        _info("idx"),
    ]
    async with _client(_app(admin)) as client:
        web = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()["daemons"][0]
    assert "hunter2-secret" not in web["log_tail"]
    assert "aHVudGVyMi1zZWNyZXQ=" not in web["log_tail"]
    assert web["log_tail"].endswith("ok\n") and "[redacted]" in web["log_tail"]


@pytest.mark.asyncio
async def test_the_draft_daemons_are_listed_when_they_differ_from_the_published_ones(db, runner):
    world, _sandbox_id, admin = await _world_with_container(db, runner, daemons=[WEB])
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=[WEB, IDX]))
    async with _client(_app(admin)) as client:
        got = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()
    assert [d["definition"]["name"] for d in got["daemons"]] == ["web"]
    assert [d["name"] for d in got["draft_daemons"]] == ["web", "idx"]


@pytest.mark.asyncio
async def test_a_service_with_no_daemons_and_an_unknown_one(db, runner):
    world = await make_service_world(db, runner)
    admin = await db.get(User, world.admin.id)
    async with _client(_app(admin)) as client:
        got = (await client.get(f"{_BASE}/{world.service.id}/daemons")).json()
        assert got["daemons"] == [] and got["draft_daemons"] is None
        assert (await client.get(f"{_BASE}/{uuid.uuid4()}/daemons")).status_code == 404
        assert (await client.post(f"{_BASE}/{uuid.uuid4()}/daemons/restart")).status_code == 404


@pytest.mark.asyncio
async def test_a_restart_clears_what_was_given_up_on_ends_the_container_and_is_audited(
    db, runner, audit
):
    world, sandbox_id, admin = await _world_with_container(db, runner)
    now = datetime.now(UTC)
    for when in (now - timedelta(seconds=30), now):
        await service_daemon_state.record_exhausted(
            world.service.id,
            world.revision.id,
            ["web"],
            container_started_at=when - timedelta(seconds=5),
            now=when,
        )
    assert await service_daemon_state.failed_daemons(world.service.id, world.revision.id)
    async with _client(_app(admin)) as client:
        restarted = await client.post(f"{_BASE}/{world.service.id}/daemons/restart")
        assert restarted.status_code == 200
        assert restarted.json() == {
            "service_id": str(world.service.id),
            "containers_ended": 1,
        }
        assert (await client.get(f"{_BASE}/containers")).json() == []
        again = await client.post(f"{_BASE}/{world.service.id}/daemons/restart")
        assert again.json()["containers_ended"] == 0
    assert sandbox_id not in runner.sandboxes, "the sandbox was removed on the runner"
    assert await service_daemon_state.failed_daemons(world.service.id, world.revision.id) == set()
    first, _second = audit.of(AdminActionType.SERVICE_DAEMONS_RESTARTED)
    assert first.service_id == str(world.service.id) and first.containers_ended == 1
    assert first.revision_id == str(world.revision.id)


@pytest.mark.asyncio
async def test_both_routes_are_admin_only(db):
    from backend.tests.integration.test_user_personas_service import make_user

    user = await make_user(db)
    sid = uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        assert (await client.get(f"{_BASE}/{sid}/daemons")).status_code == 403
        assert (await client.post(f"{_BASE}/{sid}/daemons/restart")).status_code == 403
