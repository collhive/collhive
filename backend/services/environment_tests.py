"""Environment test runs — the test button's health log.

The ONE owner of ``environment_tests``. The admin side: ``request_test``
(audited; one queued-or-running run per environment, so a second click
returns the first), ``list_tests`` / ``get_test``, and ``health_states`` (the
badge on ``ExecutionEnvironmentResponse``). The orchestrator side
(``backend/orchestrator.py``): ``claim_next_test`` (``FOR UPDATE SKIP
LOCKED``; snapshots the definition to test), ``heartbeat_test``,
``finish_test`` (once) and ``fail_stale_tests`` (the builds' stale rule).
Every function opens and closes its own session and none calls the
sandbox runner, so no transaction is held across a runner call.

**The badge** (``badge_for``): ``untested`` with no finished run;
otherwise the latest finished run decides — ``stale`` when its
``definition_fingerprint`` is not the current definition's (the image or a
tool changed since it ran), else its ``passed`` / ``failed``.

**Append-only**: a run's outcome, checks and error are written once, when
it finishes (``finish_test`` only updates a ``running`` row), and the log
is pruned to the newest ``ENVIRONMENT_TESTS_KEPT`` finished runs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from backend.constants import ENVIRONMENT_TESTS_KEPT, ORCHESTRATOR_JOB_STALE_SECONDS
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    EnvironmentTestStatus,
    sql_in,
)
from backend.db.models.environments import EnvironmentTest, EnvironmentTool, ExecutionEnvironment
from backend.environments.image import definition_fingerprint, definition_image_hash
from backend.environments.validation import argv_program
from backend.schemas.execution_environments import (
    EnvironmentTestBadge,
    EnvironmentTestCheck,
    EnvironmentTestResponse,
    EnvironmentTestSummary,
)
from backend.services import sandbox_runners
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_ACTIVE = (EnvironmentTestStatus.QUEUED, EnvironmentTestStatus.RUNNING)
_ACTIVE_PREDICATE = sql_in("status", _ACTIVE)
_ENV_NOT_FOUND = "Execution environment not found"
_TEST_NOT_FOUND = "Test run not found"

STALE_ERROR = (
    "The orchestrator running this test stopped responding (its worker restarted or died). "
    "Test again."
)


def _now() -> ColumnElement:
    """The DATABASE clock (`clock_timestamp()`: real time, even inside a
    transaction) — every job timestamp and the stale rule's cutoff use it,
    so orchestrators on hosts with skewed clocks agree."""
    return func.clock_timestamp()


def current_fingerprint(environment: ExecutionEnvironment, tools: Sequence[EnvironmentTool]) -> str:
    return definition_fingerprint(
        image_hash_=definition_image_hash(environment),
        exec_tool_enabled=environment.exec_tool_enabled,
        tools=tools,
    )


def _summary(test: EnvironmentTest) -> EnvironmentTestSummary:
    return EnvironmentTestSummary(
        id=test.id,
        environment_id=test.environment_id,
        status=test.status,
        image_hash=test.image_hash,
        definition_fingerprint=test.definition_fingerprint,
        error=test.error,
        requested_by=test.requested_by,
        created_at=test.created_at,
        started_at=test.started_at,
        finished_at=test.finished_at,
    )


def _response(test: EnvironmentTest) -> EnvironmentTestResponse:
    return EnvironmentTestResponse(
        **_summary(test).model_dump(),
        build_id=test.build_id,
        results=[EnvironmentTestCheck.model_validate(r) for r in (test.results or [])],
    )


def badge_for(fingerprint: str, tests: Sequence[EnvironmentTest]) -> EnvironmentTestBadge:
    """The badge for the current *fingerprint*, from an environment's test
    runs (any order). Pure — pinned by unit tests."""
    finished = [t for t in tests if t.finished_at is not None]
    if not finished:
        return "untested"
    latest = max(finished, key=lambda t: (t.finished_at, t.created_at))
    if latest.definition_fingerprint != fingerprint:
        return "stale"
    return "passed" if latest.status == EnvironmentTestStatus.PASSED else "failed"


@dataclass(frozen=True)
class HealthState:
    fingerprint: str
    badge: EnvironmentTestBadge
    latest: EnvironmentTestSummary | None


async def health_states(
    db: AsyncSession,
    environments: Iterable[ExecutionEnvironment],
    tools_by_env: Mapping[UUID, Sequence[EnvironmentTool]],
) -> dict[UUID, HealthState]:
    """Each environment's fingerprint, badge and latest run — one query, in
    the caller's session (the environment service's own reads)."""
    envs = list(environments)
    if not envs:
        return {}
    result = await db.execute(
        select(EnvironmentTest)
        .where(EnvironmentTest.environment_id.in_([e.id for e in envs]))
        .order_by(EnvironmentTest.created_at.desc())
    )
    by_env: dict[UUID, list[EnvironmentTest]] = {e.id: [] for e in envs}
    for test in result.scalars().all():
        by_env[test.environment_id].append(test)
    states = {}
    for env in envs:
        fingerprint = current_fingerprint(env, tools_by_env.get(env.id, []))
        tests = by_env[env.id]
        states[env.id] = HealthState(
            fingerprint=fingerprint,
            badge=badge_for(fingerprint, tests),
            latest=_summary(tests[0]) if tests else None,
        )
    return states


async def request_test(actor: Actor, environment_id: UUID) -> EnvironmentTestResponse:
    """Queue a test run (or return the one already queued or running) and
    write the audit row. ``NotFoundError`` (404)."""
    async with session() as db:
        if await db.get(ExecutionEnvironment, environment_id) is None:
            raise NotFoundError(_ENV_NOT_FOUND)
        await db.execute(
            insert(EnvironmentTest)
            .values(
                environment_id=environment_id,
                status=EnvironmentTestStatus.QUEUED,
                requested_by=actor.id,
            )
            .on_conflict_do_nothing(
                index_elements=["environment_id"], index_where=text(_ACTIVE_PREDICATE)
            )
        )
        result = await db.execute(
            select(EnvironmentTest).where(
                EnvironmentTest.environment_id == environment_id,
                EnvironmentTest.status.in_(list(_ACTIVE)),
            )
        )
        test = result.scalar_one()
        await db.commit()
        await db.refresh(test)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.EXECUTION_ENVIRONMENT_TEST_REQUESTED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"environment_id": str(environment_id), "test_id": str(test.id)},
            tables_written=["environment_tests"],
        )
        return _response(test)


async def list_tests(environment_id: UUID) -> list[EnvironmentTestSummary]:
    """The environment's test runs, newest first. ``NotFoundError`` (404)."""
    async with session() as db:
        if await db.get(ExecutionEnvironment, environment_id) is None:
            raise NotFoundError(_ENV_NOT_FOUND)
        result = await db.execute(
            select(EnvironmentTest)
            .where(EnvironmentTest.environment_id == environment_id)
            .order_by(EnvironmentTest.created_at.desc())
        )
        return [_summary(t) for t in result.scalars().all()]


async def get_test(environment_id: UUID, test_id: UUID) -> EnvironmentTestResponse:
    """One run of this environment, with its checks. ``NotFoundError``."""
    async with session() as db:
        test = await db.get(EnvironmentTest, test_id)
        if test is None or test.environment_id != environment_id:
            raise NotFoundError(_TEST_NOT_FOUND)
        return _response(test)


# --- the orchestrator's side --------------------------------------------------------------


@dataclass(frozen=True)
class ToolToCheck:
    name: str
    program: str


@dataclass(frozen=True)
class ClaimedTest:
    """A test run this process now runs, with the definition it tests (a
    snapshot taken at the claim: a save during the run does not change it)."""

    id: UUID
    environment_id: UUID
    requested_by: UUID | None
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    exec_tool_enabled: bool
    tools: tuple[ToolToCheck, ...]
    # The test sandbox gets the environment's network (egress).
    internet_access: bool
    # The image fields.
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: tuple[str, ...] = ()
    npm_packages: tuple[str, ...] = ()
    allow_install_scripts: bool = False
    # The pinned build-time files.
    files: tuple[dict[str, Any], ...] = ()
    # The helper files (part of the image hash).
    helper_files: tuple[dict[str, Any], ...] = ()
    # The daemons (part of the image hash): the test's sandbox starts them.
    daemons: tuple[dict[str, Any], ...] = ()
    # The settings declaration (part of the image hash).
    settings: tuple[dict[str, Any], ...] = ()
    # The sites the environment's internet access is limited to (empty: the whole public web).
    network_allowlist: tuple[str, ...] = ()
    # The runner the test runs on - the environment's current one (its own choice,
    # else the default), read at the claim. None: the implicit dev runner.
    runner_id: UUID | None = None


async def claim_next_test() -> ClaimedTest | None:
    """Claim the oldest queued run (``FOR UPDATE SKIP LOCKED``), mark it
    running and snapshot its definition. None when nothing is queued."""
    async with session() as db:
        result = await db.execute(
            select(EnvironmentTest)
            .where(EnvironmentTest.status == EnvironmentTestStatus.QUEUED)
            .order_by(EnvironmentTest.created_at, EnvironmentTest.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        test = result.scalar_one_or_none()
        if test is None:
            return None
        environment = await db.get(ExecutionEnvironment, test.environment_id)
        tools_result = await db.execute(
            select(EnvironmentTool)
            .where(EnvironmentTool.environment_id == test.environment_id)
            .order_by(EnvironmentTool.position)
        )
        tools = list(tools_result.scalars().all())
        now = _now()
        hash_ = definition_image_hash(environment)
        test.status = EnvironmentTestStatus.RUNNING
        test.started_at = now
        test.heartbeat_at = now
        test.image_hash = hash_
        test.definition_fingerprint = current_fingerprint(environment, tools)
        claimed = ClaimedTest(
            id=test.id,
            environment_id=test.environment_id,
            requested_by=test.requested_by,
            image_hash=hash_,
            base_image=environment.base_image,
            packages=tuple(environment.packages or ()),
            python_enabled=environment.python_enabled,
            node_enabled=environment.node_enabled,
            pip_packages=tuple(environment.pip_packages or ()),
            npm_packages=tuple(environment.npm_packages or ()),
            allow_install_scripts=environment.allow_install_scripts,
            files=tuple(environment.files or ()),
            helper_files=tuple(environment.helper_files or ()),
            daemons=tuple(environment.daemons or ()),
            settings=tuple(environment.settings or ()),
            exec_tool_enabled=environment.exec_tool_enabled,
            internet_access=environment.internet_access,
            network_allowlist=tuple(environment.network_allowlist or ()),
            tools=tuple(
                ToolToCheck(name=t.name, program=argv_program(t.argv_template)) for t in tools
            ),
            runner_id=await sandbox_runners.effective_runner_id(db, environment.runner_id),
        )
        await db.commit()
        return claimed


async def heartbeat_test(test_id: UUID) -> None:
    async with session() as db:
        await db.execute(
            update(EnvironmentTest)
            .where(
                EnvironmentTest.id == test_id,
                EnvironmentTest.status == EnvironmentTestStatus.RUNNING,
            )
            .values(heartbeat_at=_now())
        )
        await db.commit()


async def finish_test(
    test_id: UUID,
    *,
    checks: Sequence[EnvironmentTestCheck],
    error: str | None,
    build_id: UUID | None,
) -> bool:
    """Record a running test's outcome — ``passed`` iff there is no error
    and every check passed — once. False when it is no longer running (the
    stale rule failed it meanwhile): nothing changes. Prunes the log."""
    passed = error is None and bool(checks) and all(c.ok for c in checks)
    async with session() as db:
        result = await db.execute(
            update(EnvironmentTest)
            .where(
                EnvironmentTest.id == test_id,
                EnvironmentTest.status == EnvironmentTestStatus.RUNNING,
            )
            .values(
                status=EnvironmentTestStatus.PASSED if passed else EnvironmentTestStatus.FAILED,
                results=[c.model_dump() for c in checks],
                error=error,
                build_id=build_id,
                finished_at=_now(),
            )
            .returning(EnvironmentTest.environment_id)
        )
        environment_id = result.scalar_one_or_none()
        if environment_id is not None:
            await _prune(db, environment_id)
        await db.commit()
        return environment_id is not None


async def _prune(db: AsyncSession, environment_id: UUID) -> None:
    result = await db.execute(
        select(EnvironmentTest.id)
        .where(
            EnvironmentTest.environment_id == environment_id,
            EnvironmentTest.finished_at.is_not(None),
        )
        .order_by(EnvironmentTest.created_at.desc())
        .offset(ENVIRONMENT_TESTS_KEPT)
    )
    old = list(result.scalars().all())
    if old:
        await db.execute(delete(EnvironmentTest).where(EnvironmentTest.id.in_(old)))


async def fail_stale_tests() -> list[UUID]:
    """Fail every running test whose heartbeat is older than
    ``ORCHESTRATOR_JOB_STALE_SECONDS``. Its throwaway sandbox, if one was
    left, goes with the runner's lease sweep (a short idle TTL)."""
    now = _now()
    cutoff = _now() - timedelta(seconds=ORCHESTRATOR_JOB_STALE_SECONDS)
    async with session() as db:
        result = await db.execute(
            update(EnvironmentTest)
            .where(
                EnvironmentTest.status == EnvironmentTestStatus.RUNNING,
                EnvironmentTest.heartbeat_at < cutoff,
            )
            .values(status=EnvironmentTestStatus.FAILED, error=STALE_ERROR, finished_at=now)
            .returning(EnvironmentTest.id)
        )
        ids = list(result.scalars().all())
        await db.commit()
        return ids
