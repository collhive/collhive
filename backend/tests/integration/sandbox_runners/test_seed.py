"""The boot seed of the Default runner and the implicit dev runner.

``SANDBOX_RUNNER_URL`` / ``_TOKEN`` / ``_TLS_CA`` only SEED the Default runner when the table is
empty; the rows made before runners existed (builds, sessions, containers) are backfilled in the
same transaction; from then on the database is authoritative."""

from __future__ import annotations

import logging
import uuid

import pytest
from backend.db.models.environments import EnvironmentBuild, SandboxRunner
from backend.db.seed import seed_default_sandbox_runner
from backend.sandbox_runner.config import SandboxRunnerConfigError
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners
from backend.services.credential_crypto import credential_key
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio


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


async def _runners(db) -> list[SandboxRunner]:
    return list((await db.execute(select(SandboxRunner))).scalars().all())


async def test_an_empty_table_and_a_url_seeds_the_default_with_its_token_and_ca(
    db, monkeypatch, tmp_path, caplog
):
    cert, _key = write_self_signed_pair(tmp_path)
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "https://runner.example.com:8100/")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "seed-token-123")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CA", str(cert))
    caplog.set_level(logging.INFO, logger=sandbox_runners.__name__)

    assert await sandbox_runners.seed_default_runner() is True

    (row,) = await _runners(db)
    assert row.display_name == "Default" and row.is_default is True and row.enabled is True
    assert row.base_url == "https://runner.example.com:8100"
    assert row.tls_ca == cert.read_text().strip()
    assert row.token is not None and b"seed-token-123" not in bytes(row.token)
    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(token, :k) FROM sandbox_runners"),
            {"k": credential_key()},
        )
    ).scalar_one()
    assert decrypted == "seed-token-123"
    # Logged once, the token never.
    seeded = [r for r in caplog.records if "Seeded the Default sandbox runner" in r.getMessage()]
    assert len(seeded) == 1
    assert "seed-token-123" not in caplog.text
    # And a second boot finds a row: a no-op, nothing logged again.
    caplog.clear()
    assert await sandbox_runners.seed_default_runner() is False
    assert not [r for r in caplog.records if "Seeded" in r.getMessage()]
    assert len(await _runners(db)) == 1


async def test_a_non_empty_table_is_never_touched_and_the_variables_are_ignored(db, monkeypatch):
    await db.execute(
        text(
            "INSERT INTO sandbox_runners (id, display_name, base_url, is_default) "
            "VALUES (:i, 'Mine', 'https://mine.example.com', true)"
        ),
        {"i": uuid.uuid4()},
    )
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "https://other.example.com")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "other-token")

    assert await sandbox_runners.seed_default_runner() is False

    (row,) = await _runners(db)
    assert (row.display_name, row.base_url, row.token) == ("Mine", "https://mine.example.com", None)


async def test_no_url_seeds_nothing(db, monkeypatch):
    assert await sandbox_runners.seed_default_runner() is False
    assert await _runners(db) == []
    # The in-process dev runner is not a row either: it is the implicit default.
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    assert await sandbox_runners.seed_default_runner() is False
    assert await _runners(db) == []


async def test_a_refused_url_refuses_the_seed(db, monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://runner.example.com:8100")
    with pytest.raises(SandboxRunnerConfigError, match="https://"):
        await sandbox_runners.seed_default_runner()
    assert await _runners(db) == []


async def test_the_seed_backfills_the_rows_made_before_runners_existed(db, monkeypatch):
    """Builds, sessions and containers with no runner (made before the migration) get the seeded
    Default in the same transaction that creates it; environments and services stay NULL (they
    follow the default)."""
    admin = make_actor(await make_user(db, is_admin=True), is_admin=True)
    env = await environments_svc.create_execution_environment(
        admin, ExecutionEnvironmentCreate(display_name="Old env")
    )
    assert (await _builds(db, env.id))[0].runner_id is None  # no runner configured yet

    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "t")
    await sandbox_runners.seed_default_runner()

    (row,) = await _runners(db)
    build = (await _builds(db, env.id))[0]
    await db.refresh(build)
    assert build.runner_id == row.id
    assert (
        await db.execute(
            text("SELECT runner_id FROM execution_environments WHERE id = :i"), {"i": env.id}
        )
    ).scalar_one() is None


async def _builds(db, environment_id):
    await db.flush()
    return list(
        (
            await db.execute(
                select(EnvironmentBuild).where(EnvironmentBuild.environment_id == environment_id)
            )
        )
        .scalars()
        .all()
    )


async def test_the_boot_seed_step_runs_it(db, monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "t")
    await seed_default_sandbox_runner()
    (row,) = await _runners(db)
    assert row.is_default is True


async def test_the_implicit_default_serves_records_while_the_table_is_empty(db, monkeypatch):
    """With the in-process dev runner on and no row, every record runs on it (the implicit
    default, no id); the first runner row replaces it."""
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    endpoint = await sandbox_runners.endpoint_for_record(None)
    assert endpoint.runner_id is None and endpoint.name == "Development (in-process)"
    assert endpoint.base_url.startswith("http://127.0.0.1:")
    assert await sandbox_runners.sweep_runner_ids() == [None]

    await db.execute(
        text(
            "INSERT INTO sandbox_runners (id, display_name, base_url, is_default) "
            "VALUES (:i, 'Real', 'https://real.example.com', true)"
        ),
        {"i": (real := uuid.uuid4())},
    )
    endpoint = await sandbox_runners.endpoint_for_record(None)
    assert endpoint.runner_id == real and endpoint.name == "Real"
    assert await sandbox_runners.sweep_runner_ids() == [real]


async def test_nothing_configured_is_not_configured_and_fails_closed(db):
    from backend.sandbox_runner.client import SandboxRunnerNotConfiguredError

    assert await sandbox_runners.sweep_runner_ids() == []
    with pytest.raises(SandboxRunnerNotConfiguredError):
        await sandbox_runners.endpoint_for_record(None)
    with pytest.raises(SandboxRunnerNotConfiguredError):
        await sandbox_runners.endpoint_recorded(None, allow_disabled=True)


async def test_the_seeded_runner_has_todays_size_and_keeps_every_service_memory_in_reach(
    db, monkeypatch
):
    # An install that goes straight to this release has services of up to
    # 16 GiB and no runner row yet; the Default seeded for them must not be smaller.
    from backend.schemas.tool_services import ServiceCreate
    from backend.services import tool_services as services_svc

    actor = make_actor(await make_user(db, is_admin=True), is_admin=True)
    await services_svc.create_service(
        actor,
        ServiceCreate(display_name="Big", runtime="python", source="x = 1\n", memory_mib=12288),
    )
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "seed-token-123")

    assert await sandbox_runners.seed_default_runner() is True

    (row,) = await _runners(db)
    assert (row.default_cpus, row.default_memory_mib, row.default_work_mib) == (1, 2048, 1024)
    assert (row.max_cpus, row.max_memory_mib, row.max_work_mib) == (1, 12288, 1024)


async def test_the_seeded_runner_without_services_is_exactly_todays_size(db, monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://localhost:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "seed-token-123")
    assert await sandbox_runners.seed_default_runner() is True
    (row,) = await _runners(db)
    assert (row.max_cpus, row.max_memory_mib, row.max_work_mib) == (1, 2048, 1024)
