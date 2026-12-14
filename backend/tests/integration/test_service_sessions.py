"""Services that keep a process per employee: the backend call path.

The database, the services, the dispatch and the orchestrator are real; the sandbox runner is the
in-memory ``ServiceRunner`` (which now also tracks the kept-open processes by key). What is
proved here is the backend's half: which calls ask for a session, the key (never the same for two
employees, credentials, secrets, settings or versions), the sandbox's slot count, the trace saying
whether a call reused or started a process, what ends the affected processes (a settings save,
secrets, publish, a replaced or removed credential, a process started for the same employee), the
admin's list and end, and the lifecycle's rules. The real-daemon counterpart is
``test_service_mcp_sessions_docker.py``; the runner's own rules are
``backend/tests/unit/test_process_sessions.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.governance import AgentTraceEvent
from backend.schemas.tool_services import ServicePatch
from backend.services import me as me_service
from backend.services import service_secrets, service_sessions
from backend.services import tool_services as svc
from backend.services.errors import NotFoundError, ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import connect
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    finish_revision,
    make_service_world,
    use_service_runner,
)
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

SPEC = (
    'package: "mcp-server-time==2026.10.28"\n'
    'command: ["mcp-server-time"]\n'
    "env:\n"
    '  TOKEN: "{{ credential.value }}"\n'
)
TOOL = {
    "name": "get_current_time",
    "description": "The time.",
    "input_schema": {
        "type": "object",
        "properties": {"timezone": {"type": "string"}},
        "additionalProperties": True,
    },
    "read_only": True,
    "destructive": False,
}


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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_secrets.write_admin_action"),
        patch("backend.services.service_sessions.write_admin_action") as audit,
    ):
        yield audit


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


async def _world(db, runner, **overrides: Any):
    values: dict[str, Any] = {
        "runtime": "stdio_mcp",
        "source": SPEC,
        "auth_type": "static_api_key",
        "tools": [TOOL],
    }
    values.update(overrides)
    tools = values.pop("tools")
    return await make_service_world(db, runner, tools=tools, **values)


async def _employee(db, world, credential: str | None = "cred-one-aaaaaaaa"):
    user = await make_user(db)
    await connect(db, user.id, world.persona.id)
    if credential is not None:
        await me_service.set_static_credential(user.id, world.service.id, credential)
    return user


def _sessions(runner: ServiceRunner) -> list[tuple[str, dict[str, Any]]]:
    return [
        (key, state) for sandbox in runner.live_sessions.values() for key, state in sandbox.items()
    ]


async def _call(world, db, user=None, **kwargs):
    return await drive(world, db, {"timezone": "UTC"}, tool="get_current_time", user=user, **kwargs)


async def _trace(db, audit_event_id) -> AgentTraceEvent:
    await drain_pending_writes()
    rows = (
        (
            await db.execute(
                select(AgentTraceEvent).where(
                    AgentTraceEvent.audit_event_id == audit_event_id,
                    AgentTraceEvent.event_type == TraceEventType.SERVICE_CALL,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    return rows[0]


# --- the defaults and the rules ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_stdio_service_keeps_a_process_per_employee_and_a_code_service_does_not(
    db, runner
):
    stdio = await _world(db, runner)
    assert (stdio.service.lifecycle, stdio.service.lifecycle_options) == (
        "per_user",
        ["per_call", "per_user"],
    )
    assert (
        stdio.service.session_idle_seconds,
        stdio.service.session_max_lifetime_seconds,
        stdio.service.max_warm_sessions,
    ) == (600, 3600, 5)
    code = await make_service_world(db, ServiceRunner())
    assert (code.service.lifecycle, code.service.lifecycle_options) == ("per_call", ["per_call"])


@pytest.mark.asyncio
async def test_a_code_service_cannot_be_per_user_and_the_rule_names_the_runtime(db, runner):
    from backend.schemas.tool_services import ServiceCreate

    admin = make_actor(await make_user(db, is_admin=True))
    for runtime, source in (
        ("python", "from collhive import tool\n"),
        ("node", 'import { tool } from "collhive";\n'),
    ):
        with pytest.raises(ValidationError) as refused:
            await svc.create_service(
                admin,
                ServiceCreate(
                    display_name=f"Code {uuid.uuid4().hex[:6]}",
                    runtime=runtime,
                    source=source,
                    lifecycle="per_user",
                ),
            )
        detail = refused.value.http_detail
        assert detail["code"] == "lifecycle_not_supported" and detail["field"] == "lifecycle"
        assert runtime in detail["message"]
    world = await make_service_world(db, ServiceRunner())
    with pytest.raises(ValidationError) as patched:
        await svc.update_service(world.admin, world.service.id, ServicePatch(lifecycle="per_user"))
    assert patched.value.http_detail["code"] == "lifecycle_not_supported"
    assert (await svc.get_service(world.service.id)).lifecycle == "per_call"


@pytest.mark.asyncio
async def test_the_session_settings_are_bounded_and_the_memory_bounds_the_kept_processes(
    db, runner
):
    world = await _world(db, runner)

    async def refused(**fields) -> dict:
        with pytest.raises(ValidationError) as raised:
            await svc.update_service(world.admin, world.service.id, ServicePatch(**fields))
        return raised.value.http_detail

    assert (await refused(session_idle_seconds=59))["code"] == "session_idle_out_of_range"
    assert (await refused(session_max_lifetime_seconds=299))["code"] == (
        "session_max_lifetime_out_of_range"
    )
    assert (await refused(session_idle_seconds=4000))["code"] == "session_idle_exceeds_lifetime"
    assert (await refused(max_warm_sessions=0))["code"] == "max_warm_sessions_out_of_range"
    assert (await refused(max_warm_sessions=65))["code"] == "max_warm_sessions_out_of_range"
    too_high = await refused(max_warm_sessions=6)  # 2048 MiB carry 5 of the 320 MiB floor
    assert too_high["code"] == "max_warm_sessions_too_high" and "2048" in too_high["message"]
    ok = await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(max_warm_sessions=10, memory_mib=4096, session_idle_seconds=60),
    )
    assert (ok.max_warm_sessions, ok.memory_mib, ok.session_idle_seconds) == (10, 4096, 60)
    # Lowering the memory under the kept processes is refused with the number that would fit.
    low = await refused(memory_mib=2048)
    assert low["code"] == "max_warm_sessions_too_high"
    # A per-call service is not held to the count (it is not used).
    percall = await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(lifecycle="per_call", memory_mib=1024, max_concurrent_calls=2),
    )
    assert percall.lifecycle == "per_call" and percall.max_warm_sessions == 10


@pytest.mark.asyncio
async def test_a_new_services_default_count_is_what_its_memory_can_carry(db, runner):
    from backend.schemas.tool_services import ServiceCreate

    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_service(
        admin,
        ServiceCreate(
            display_name=f"Small {uuid.uuid4().hex[:6]}",
            runtime="stdio_mcp",
            source=SPEC,
            memory_mib=1024,
            max_concurrent_calls=1,
        ),
    )
    assert created.lifecycle == "per_user" and created.max_warm_sessions == 2


# --- the call path ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_per_user_call_asks_for_a_session_and_the_sandbox_gets_the_kept_processes_as_slots(
    db, runner
):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await _call(world, db)
    await _call(world, db)
    (create,) = runner.created
    assert create.service is not None and create.service.max_concurrent_calls == 5  # warm sessions
    for _sandbox, request in runner.requests:
        spec = request.session
        assert spec is not None and len(spec.key) == 64
        assert (spec.idle_seconds, spec.max_lifetime_seconds) == (600, 3600)
        assert set(spec.meta) == {"user", "service", "revision"}
        assert spec.meta["user"] == str(world.user.id)
        assert spec.meta["service"] == str(world.service.id)
        assert spec.meta["revision"] == str(world.revision.id)
    assert len({r.session.key for _s, r in runner.requests}) == 1
    assert len(_sessions(runner)) == 1 and _sessions(runner)[0][1]["requests"] == 2


@pytest.mark.asyncio
async def test_a_per_call_service_asks_for_no_session(db, runner):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await svc.update_service(world.admin, world.service.id, ServicePatch(lifecycle="per_call"))
    await _call(world, db)
    assert all(r.session is None for _s, r in runner.requests)
    assert runner.created[0].service.max_concurrent_calls == 5  # the concurrent calls
    code = await make_service_world(db, runner)
    await drive(code, db, {"q": "x"})
    assert runner.requests[-1][1].session is None


@pytest.mark.asyncio
async def test_the_trace_says_whether_a_call_started_a_process_or_reused_one(db, runner):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    first, second = uuid.uuid4(), uuid.uuid4()
    await _call(world, db, audit_event_id=first)
    await _call(world, db, audit_event_id=second)
    assert (await _trace(db, first)).payload["session"] == "started"
    assert (await _trace(db, second)).payload["session"] == "reused"
    # The key is in no row.
    key = runner.requests[0][1].session.key
    for event in (first, second):
        assert key not in json.dumps((await _trace(db, event)).payload, default=str)


@pytest.mark.asyncio
async def test_two_employees_never_share_a_key_and_each_keeps_their_own_process(db, runner):
    world = await _world(db, runner)
    second = await _employee(db, world, "cred-two-bbbbbbbb")
    await _employee_credential(world, db)
    await _call(world, db)
    await _call(world, db, user=second)
    await _call(world, db)
    keys = [r.session.key for _s, r in runner.requests]
    assert keys[0] == keys[2] and keys[0] != keys[1]
    assert len(_sessions(runner)) == 2


async def _employee_credential(world, db, value: str = "cred-one-aaaaaaaa"):
    await me_service.set_static_credential(world.user.id, world.service.id, value)


@pytest.mark.asyncio
async def test_one_credential_for_two_employees_still_gives_two_keys(db, runner):
    """The user id is in the key: the same credential string held by two employees is two
    processes (they may be two accounts of one shared login)."""
    world = await _world(db, runner)
    await _employee_credential(world, db, "shared-login-cccccccc")
    second = await _employee(db, world, "shared-login-cccccccc")
    await _call(world, db)
    await _call(world, db, user=second)
    assert runner.requests[0][1].session.key != runner.requests[1][1].session.key


@pytest.mark.asyncio
async def test_a_replaced_credential_is_a_new_process_and_the_old_one_is_ended(db, runner):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await _call(world, db)
    old_key = runner.requests[0][1].session.key
    await _employee_credential(world, db, "cred-two-bbbbbbbb")  # replaced
    # The replacement itself ended the employee's processes of this service.
    assert [k for _sb, k in runner.ended_sessions] == [old_key]
    assert _sessions(runner) == []
    audit = uuid.uuid4()
    await _call(world, db, audit_event_id=audit)
    assert runner.requests[1][1].session.key != old_key
    assert (await _trace(db, audit)).payload["session"] == "started"
    assert len(_sessions(runner)) == 1


@pytest.mark.asyncio
async def test_a_removed_credential_ends_the_process_and_only_that_employees(db, runner):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    other = await _employee(db, world, "cred-two-bbbbbbbb")
    await _call(world, db)
    await _call(world, db, user=other)
    keys = {r.session.meta["user"]: r.session.key for _s, r in runner.requests}
    await me_service.delete_oauth_token(world.user.id, world.service.id)
    assert [k for _sb, k in runner.ended_sessions] == [keys[str(world.user.id)]]
    assert [k for k, _s in _sessions(runner)] == [keys[str(other.id)]]


@pytest.mark.asyncio
async def test_a_process_that_starts_for_an_employee_ends_the_ones_a_changed_key_left_behind(
    db, runner
):
    """A token refreshed or a setting changed without an explicit end (another process, a
    runner that was away): the next process started for the employee ends the stale one."""
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await _call(world, db)
    old_key = runner.requests[0][1].session.key
    with patch("backend.services.me.service_sessions.end_sessions"):  # no explicit end
        await _employee_credential(world, db, "cred-two-bbbbbbbb")
    assert _sessions(runner)[0][0] == old_key
    await _call(world, db)
    new_key = runner.requests[1][1].session.key
    assert new_key != old_key
    assert [k for k, _s in _sessions(runner)] == [new_key]
    assert (runner.requests[1][0], old_key) in runner.ended_sessions


@pytest.mark.asyncio
async def test_a_secret_a_setting_and_a_publish_each_change_the_key_and_end_the_processes(
    db, runner
):
    world = await _world(db, runner)
    await _employee_credential(world, db)

    async def key_after(action) -> str:
        runner.ended_sessions.clear()
        before = len(runner.requests)
        await action()
        assert runner.ended_sessions, "the affected processes were ended"
        assert _sessions(runner) == []
        await _call(world, db)
        assert len(runner.requests) == before + 1
        return runner.requests[-1][1].session.key

    await _call(world, db)
    keys = [runner.requests[0][1].session.key]
    keys.append(
        await key_after(
            lambda: service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "v1")
        )
    )
    keys.append(
        await key_after(
            lambda: service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "v2")
        )
    )
    keys.append(
        await key_after(
            lambda: service_secrets.clear_secret(world.admin, world.service.id, "API_KEY")
        )
    )
    # The container is replaced by an allowlist change; the processes end with the save.
    keys.append(
        await key_after(
            lambda: svc.update_service(
                world.admin,
                world.service.id,
                ServicePatch(network_allowlist=["api.example.com:443"]),
            )
        )
    )
    keys.append(
        await key_after(
            lambda: svc.update_service(
                world.admin, world.service.id, ServicePatch(credential_scheme="basic")
            )
        )
    )
    newer = await finish_revision(
        db,
        world.service.id,
        source=world.revision.source,
        image_hash=world.service.image_hash,
        tools=[TOOL],
        runtime="stdio_mcp",
        minutes=30,
    )
    keys.append(
        await key_after(lambda: svc.publish_revision(world.admin, world.service.id, newer.id))
    )
    # Clearing the secret again is the very state the first key was made for.
    assert keys[3] == keys[0]
    assert len(set(keys)) == len(keys) - 1, "every other change is a different key"


@pytest.mark.asyncio
async def test_a_rename_ends_nothing_and_a_setting_that_does_not_reach_the_process_keeps_the_key(
    db, runner
):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await _call(world, db)
    await svc.update_service(world.admin, world.service.id, ServicePatch(display_name="Renamed"))
    assert runner.ended_sessions == []
    # The call timeout and the lifecycle's idle window reach the next request, not the key.
    await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(call_timeout_seconds=30, session_idle_seconds=120),
    )
    await _call(world, db)
    assert runner.requests[0][1].session.key == runner.requests[1][1].session.key
    assert runner.requests[1][1].session.idle_seconds == 120
    assert runner.requests[1][1].timeout_seconds == 30


@pytest.mark.asyncio
async def test_the_raw_credential_is_never_the_key_nor_in_any_label(db, runner):
    world = await _world(db, runner)
    credential = "cred-one-aaaaaaaa"
    await _employee_credential(world, db, credential)
    await _call(world, db)
    spec = runner.requests[0][1].session
    assert credential not in spec.key and credential not in json.dumps(spec.meta)
    assert credential not in repr(spec)


@pytest.mark.asyncio
async def test_try_it_runs_as_the_admin_in_the_admins_own_process(db, runner):
    from backend.schemas.tool_services import ServiceTryRequest
    from backend.services.service_try import try_service

    world = await _world(db, runner)
    await me_service.set_static_credential(world.admin.id, world.service.id, "admin-cred-dddddddd")
    await _employee_credential(world, db)
    await _call(world, db)
    result = await try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(
            tool="get_current_time", arguments={"timezone": "UTC"}, revision_id=world.revision.id
        ),
    )
    assert result.outcome == "ok"
    employee, admin = (r.session for _s, r in runner.requests[:2])
    assert employee.key != admin.key and admin.meta["user"] == str(world.admin.id)


# --- the admin's view -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_sees_who_holds_a_process_and_can_end_it(
    db, runner, _no_admin_audit_writes
):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    other = await _employee(db, world, "cred-two-bbbbbbbb")
    await _call(world, db)
    await _call(world, db, user=other)
    await _call(world, db)

    listed = await svc.list_service_sessions(world.service.id)
    assert {s.user.id for s in listed} == {world.user.id, other.id}
    mine = next(s for s in listed if s.user.id == world.user.id)
    assert mine.requests == 2 and mine.revision_number is not None and not mine.busy
    assert mine.user.email and mine.started_at <= mine.last_used_at
    dumped = json.dumps([s.model_dump(mode="json") for s in listed])
    assert "cred-one-aaaaaaaa" not in dumped and "cred-two-bbbbbbbb" not in dumped
    status = await svc.get_service_status(world.service.id)
    assert {s.id for s in status.sessions} == {s.id for s in listed}

    assert await svc.end_service_session(world.admin, world.service.id, mine.id) is True
    assert [s.user.id for s in await svc.list_service_sessions(world.service.id)] == [other.id]
    assert await svc.end_service_session(world.admin, world.service.id, mine.id) is False
    (_call_args,) = _no_admin_audit_writes.call_args_list
    payload = _call_args.kwargs["confirmed_payload"]
    assert payload["service_id"] == str(world.service.id) and payload["user_id"] == str(
        world.user.id
    )
    assert "cred" not in json.dumps(payload) and mine.id not in json.dumps(payload)
    with pytest.raises(NotFoundError):
        await svc.list_service_sessions(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_per_call_service_lists_no_sessions(db, runner):
    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    assert await svc.list_service_sessions(world.service.id) == []


@pytest.mark.asyncio
async def test_ending_sessions_never_fails_the_save_that_asked(db, runner):
    world = await _world(db, runner)
    await _employee_credential(world, db)
    await _call(world, db)

    async def refuse(*_a, **_k):
        raise RuntimeError("the runner is away")

    runner.end_session = refuse  # type: ignore[method-assign]
    done = await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "v1")
    assert done.name == "API_KEY"
    assert service_sessions  # the module is the one the saves call


# --- the key itself ---------------------------------------------------------------------------


def _identity(**fields):
    from backend.services.mcp_credentials import ServiceIdentity

    base: dict[str, Any] = {
        "user_id": uuid.UUID(int=1),
        "email": "ann@example.com",
        "display_name": "Ann",
        "credential": {"scheme": "bearer", "value": "secret-value-1"},
    }
    base.update(fields)
    return ServiceIdentity(**base)


def _key(**fields):
    values: dict[str, Any] = {
        "service_id": uuid.UUID(int=10),
        "revision_id": uuid.UUID(int=20),
        "network_allowlist": ("a.example:443",),
        "memory_mib": 2048,
        "auth_fingerprint": "f" * 64,
        "identity": _identity(),
    }
    values.update(fields)
    return service_sessions.session_key(**values)


def test_the_key_is_stable_for_the_same_inputs_and_differs_for_each_input():
    base = _key()
    assert base == _key() and len(base) == 64 and set(base) <= set("0123456789abcdef")
    assert "secret-value-1" not in base
    variants = {
        "user": _key(identity=_identity(user_id=uuid.UUID(int=2))),
        "email": _key(identity=_identity(email="other@example.com")),
        "name": _key(identity=_identity(display_name="Other")),
        "credential": _key(identity=_identity(credential={"scheme": "bearer", "value": "x-2"})),
        "scheme": _key(
            identity=_identity(credential={"scheme": "basic", "value": "secret-value-1"})
        ),
        "oauth": _key(identity=_identity(credential=None, oauth_token="tok-1")),
        "oauth refreshed": _key(identity=_identity(credential=None, oauth_token="tok-2")),
        "secret": _key(identity=_identity(secrets={"API_KEY": "v1"})),
        "secret value": _key(identity=_identity(secrets={"API_KEY": "v2"})),
        "service": _key(service_id=uuid.UUID(int=11)),
        "revision": _key(revision_id=uuid.UUID(int=21)),
        "allowlist": _key(network_allowlist=("b.example:443",)),
        "memory": _key(memory_mib=4096),
        "auth": _key(auth_fingerprint="e" * 64),
    }
    assert base not in variants.values()
    assert len(set(variants.values())) == len(variants)


def test_the_key_ignores_the_call_and_the_order_of_the_allowlist():
    first = _key(identity=_identity())
    again = _key(network_allowlist=("a.example:443",), identity=_identity())
    assert first == again
    assert _key(network_allowlist=("b:1", "a:1")) == _key(network_allowlist=("a:1", "b:1"))
    one = _identity(secrets={"A": "1", "B": "2"})
    two = _identity(secrets={"B": "2", "A": "1"})
    assert _key(identity=one) == _key(identity=two)


def test_the_key_is_unguessable_without_the_platform_key():
    from backend.services import _conversations_crypto as crypto

    base = _key()
    with patch.object(crypto, "_master_key", return_value=b"another-master-key"):
        assert _key() != base


@pytest.mark.asyncio
async def test_a_model_retry_for_a_busy_per_user_service_names_its_kept_processes(db, runner):
    from backend.sandbox_runner.client import SandboxBusyClientError  # noqa: F401

    world = await _world(db, runner)
    await _employee_credential(world, db)
    runner.busy_for = 10_000
    with pytest.raises(ModelRetry) as busy:
        with patch("backend.environments.service_dispatch.SERVICE_CALL_QUEUE_WAIT_SECONDS", 0.0):
            await _call(world, db)
    assert "kept processes" in str(busy.value)


@pytest.mark.asyncio
async def test_a_still_running_previous_request_has_its_own_busy_text(db, runner):
    from backend.sandbox_runner.client import SandboxSessionBusyClientError

    world = await _world(db, runner)
    await _employee_credential(world, db)
    runner.busy_error = SandboxSessionBusyClientError(
        "the session is still running its previous request"
    )
    runner.busy_for = 10_000
    with pytest.raises(ModelRetry) as busy:
        with patch("backend.environments.service_dispatch.SERVICE_CALL_QUEUE_WAIT_SECONDS", 0.0):
            await _call(world, db)
    text = str(busy.value)
    assert text == (
        f"The «{world.service.display_name}» service is still running your previous call. "
        "Try again when it has finished."
    )
    assert "10 seconds" not in text and "all 5" not in text


PLAIN_SPEC = 'package: "mcp-server-time==2026.10.28"\ncommand: ["mcp-server-time"]\n'


@pytest.mark.asyncio
async def test_deactivating_or_deleting_a_user_ends_their_kept_processes_and_only_theirs(
    db, runner
):
    from backend.services import admin_users

    world = await _world(db, runner, source=PLAIN_SPEC, auth_type=None)
    other = await _employee(db, world, credential=None)
    third = await _employee(db, world, credential=None)
    await _call(world, db)
    await _call(world, db, user=other)
    await _call(world, db, user=third)
    keys = {r.session.meta["user"]: r.session.key for _s, r in runner.requests}

    await admin_users.deactivate_user(world.admin, other.id)
    assert [k for _sb, k in runner.ended_sessions] == [keys[str(other.id)]]

    runner.ended_sessions.clear()
    await admin_users.delete_user(world.admin, third.id)
    assert [k for _sb, k in runner.ended_sessions] == [keys[str(third.id)]]
    assert [k for k, _s in _sessions(runner)] == [keys[str(world.user.id)]]


@pytest.mark.asyncio
async def test_each_auth_field_of_the_service_changes_the_key_through_the_real_load_path(
    db, runner
):
    """`load_call_info` fills the auth fingerprint from the service's row: a field left out of that
    wiring would leave the key (and so the process) unchanged by an edit of it."""
    from backend.db.models.configuration import McpServer
    from backend.services import service_containers as containers
    from backend.services.mcp_credentials import ServiceIdentity

    world = await _world(db, runner)
    server = await db.get(McpServer, world.service.id)
    identity = ServiceIdentity(world.user.id, "a@example.com", "A", credential={"value": "c-1234"})

    async def key() -> str:
        info = await containers.load_call_info(world.service.id)
        return service_sessions.session_key(
            service_id=info.service_id,
            revision_id=world.revision.id,
            network_allowlist=info.network_allowlist,
            memory_mib=info.memory_mib,
            auth_fingerprint=info.auth_fingerprint,
            identity=identity,
        )

    seen = {await key()}
    edits = {
        "auth_type": "oauth",
        "credential_scope": "shared",
        "credential_scheme": "header",
        "credential_header": "X-Other-Key",
        "oauth_authorize_url": "https://idp.example/authorize",
        "oauth_token_url": "https://idp.example/token",
        "oauth_scopes": ["files.read"],
        "oauth_client_id": "client-1",
    }
    for field, value in edits.items():
        setattr(server, field, value)
        await db.flush()
        after = await key()
        assert after not in seen, f"editing {field} did not change the key"
        seen.add(after)
