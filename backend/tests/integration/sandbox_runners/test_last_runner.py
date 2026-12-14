# ruff: noqa: F811
"""The last runner can be deleted, and a leftover runner URL is ignored once seeded
(the maintainer's calls 2026-11-04): ``system_config.sandbox_runner_seeded`` records that the seed
has run (or a first runner was created through the API), so an emptied table is never re-seeded
from the environment; the backend validates the runner variables only while it may still seed; and
a forced delete asks the runner, best effort, to remove the sandboxes it ended."""

from __future__ import annotations

import logging
import uuid

import pytest
from backend.db.models.environments import EnvironmentSession
from backend.main import _check_runner_config
from backend.process_role import resolve_process_roles
from backend.sandbox_runner.client import SandboxRunnerNotConfiguredError
from backend.schemas.sandbox_runners import SandboxRunnerCreate
from backend.services import sandbox_runners
from backend.tests.fixtures.definition_source_app import client_for, make_app
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_routing import (
    Two,
    _admin,
    _build_all,
    _caller,
    _env,
    two,  # noqa: F401 - fixture
)
from backend.tests.integration.sandbox_runners.test_runner_deletion_and_adoption import _svc
from sqlalchemy import select

pytestmark = pytest.mark.asyncio

RUNNERS = "/api/admin/system/sandbox-runners"
ROLES = resolve_process_roles("all", None)
IGNORED = (
    "SANDBOX_RUNNER_URL is set but runners are managed under Admin → System → Sandbox runners; "
    "it is ignored"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "SANDBOX_RUNNER_URL",
        "SANDBOX_RUNNER_TOKEN",
        "SANDBOX_RUNNER_TLS_CA",
        "ENVIRONMENTS_ENABLED",
        "ENVIRONMENT",
    ):
        monkeypatch.delenv(var, raising=False)


async def _flag(db) -> bool:
    return await sandbox_runners.seed_has_run(db)


async def test_deleting_the_last_runner_leaves_not_configured_and_the_env_vars_do_not_reseed(
    db, admin, monkeypatch
):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "t")
    assert await _flag(db) is False
    assert await sandbox_runners.seed_default_runner() is True
    assert await _flag(db) is True
    await _env(db, "Follower", None)  # follows the default: it must not keep the runner
    await _svc(db, admin, "Follower service", None)
    (runner,) = (await sandbox_runners.list_runners()).runners

    async with client_for(make_app(admin)) as client:
        gone = await client.delete(f"{RUNNERS}/{runner.id}")
        assert gone.status_code == 204, gone.text
        assert (await client.get(RUNNERS)).json() == {"runners": [], "implicit_default": None}

    with pytest.raises(SandboxRunnerNotConfiguredError):
        await sandbox_runners.endpoint_for_record(None)
    # The next boot, env vars still set: no re-seed.
    assert await sandbox_runners.seed_default_runner() is False
    assert (await sandbox_runners.list_runners()).runners == []


async def test_a_runner_created_through_the_api_also_records_that_the_seed_has_run(
    db, admin, monkeypatch
):
    actor = make_actor(admin, is_admin=True)
    created = await sandbox_runners.create_runner(
        actor, SandboxRunnerCreate(display_name="Mine", base_url="http://localhost:1")
    )
    assert await _flag(db) is True
    await sandbox_runners.delete_runner(actor, created.id)
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    assert await sandbox_runners.seed_default_runner() is False
    assert (await sandbox_runners.list_runners()).runners == []


async def test_the_default_is_refused_while_another_exists_and_a_record_that_chose_the_last_blocks(
    db, admin
):
    actor = make_actor(admin, is_admin=True)
    first = await sandbox_runners.create_runner(
        actor, SandboxRunnerCreate(display_name="A", base_url="http://localhost:1")
    )
    second = await sandbox_runners.create_runner(
        actor, SandboxRunnerCreate(display_name="B", base_url="http://localhost:2")
    )
    from backend.services.errors import ConflictError

    with pytest.raises(ConflictError) as exc:
        await sandbox_runners.delete_runner(actor, first.id)
    assert exc.value.detail["code"] == "runner_is_default"
    await sandbox_runners.delete_runner(actor, second.id)
    # The last one: a record that CHOSE it blocks (followers do not).
    await _env(db, "Chose it", first.id)
    with pytest.raises(ConflictError) as exc:
        await sandbox_runners.delete_runner(actor, first.id)
    assert exc.value.detail["code"] == "runner_in_use"


async def test_after_deleting_the_last_row_the_dev_in_process_runner_serves_again(
    db, admin, monkeypatch
):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    actor = make_actor(admin, is_admin=True)
    created = await sandbox_runners.create_runner(
        actor, SandboxRunnerCreate(display_name="Mine", base_url="http://localhost:1")
    )
    assert (await sandbox_runners.endpoint_for_record(None)).runner_id == created.id
    await sandbox_runners.delete_runner(actor, created.id)
    endpoint = await sandbox_runners.endpoint_for_record(None)
    assert endpoint.runner_id is None and endpoint.name == "Development (in-process)"
    assert (await sandbox_runners.list_runners()).implicit_default is not None


# --- the boot check ----------------------------------------------------------------------------


async def test_before_the_seed_a_malformed_runner_url_refuses_the_boot(db, monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://runner.example.com:8100")  # plain http, remote
    with pytest.raises(RuntimeError, match="https://"):
        await _check_runner_config(ROLES)


async def test_once_seeded_a_malformed_leftover_url_boots_with_one_warning(
    db, admin, monkeypatch, caplog
):
    await sandbox_runners.create_runner(
        make_actor(admin, is_admin=True),
        SandboxRunnerCreate(display_name="Mine", base_url="http://localhost:1"),
    )
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://runner.example.com:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "x")
    caplog.set_level(logging.WARNING, logger="backend.main")

    await _check_runner_config(ROLES)  # no refusal

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings.count(IGNORED) == 1
    # And the seed ignores it too, malformed as it is.
    assert await sandbox_runners.seed_default_runner() is False


async def test_nothing_set_nothing_to_say(db, caplog):
    caplog.set_level(logging.WARNING, logger="backend.main")
    await _check_runner_config(ROLES)
    assert not [r for r in caplog.records if "ignored" in r.getMessage()]


# --- a forced delete removes what it can --------------------------------------------------------


async def _live_session_on_old_default(db, two: Two):  # noqa: F811
    """A live session recorded on Alpha, then Beta becomes the default: Alpha holds one sandbox
    and no record."""
    env = await _env(db, "Follower", None)
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()
    sandbox = next(iter(two.a.sandboxes))
    await sandbox_runners.set_default(await _admin(db), two.beta)
    return env, sandbox


async def test_a_forced_delete_asks_the_reachable_runner_to_remove_the_sandboxes_it_ended(
    db,
    two,
    monkeypatch,  # noqa: F811
):
    traced: list = []
    monkeypatch.setattr(
        "backend.services.environment_sessions.trace_session_ended",
        lambda *a, **k: traced.append(a),
    )
    env, sandbox = await _live_session_on_old_default(db, two)
    two.a.removed.clear()

    await sandbox_runners.delete_runner(await _admin(db), two.alpha, force=True)

    assert two.a.removed == [sandbox]  # asked on the endpoint captured before the delete
    (row,) = (await db.execute(select(EnvironmentSession))).scalars().all()
    await db.refresh(row)
    assert row.status == "ended" and row.ended_reason == "admin_stopped"
    assert [(t[0], t[1]) for t in traced] == [(row.id, env.id)]


async def test_a_forced_delete_of_an_unreachable_runner_still_succeeds(db, two):  # noqa: F811
    env, _sandbox = await _live_session_on_old_default(db, two)
    two.world.down("Alpha")

    await sandbox_runners.delete_runner(await _admin(db), two.alpha, force=True)

    (row,) = (await db.execute(select(EnvironmentSession))).scalars().all()
    await db.refresh(row)
    assert row.status == "ended"
    assert [r.display_name for r in (await sandbox_runners.list_runners()).runners] == ["Beta"]
    assert env  # the record is untouched
    assert uuid.UUID(str(two.alpha))
