"""Environment image builds — the job table.

The ONE owner of ``environment_builds``. Two kinds of caller:

- **the admin side** (the REST adapter, the Admin Assistant, and the
  environment service's saves): ``queue_build`` (inside a save's own
  transaction, when the image hash changed), ``request_build`` (an explicit
  build: audited), ``list_builds`` / ``get_build``, and ``image_states``
  (what ``ExecutionEnvironmentResponse`` reports);
- **the orchestrator loop** (``backend/orchestrator.py``): ``claim_next_build``
  / ``claim_build``, ``heartbeat_build``, ``finish_build``,
  ``images_to_remove`` / ``mark_images_removed`` and ``fail_stale_builds``.

Every function opens and closes its own session, and none of them calls the
sandbox runner: the orchestrator calls the runner BETWEEN these calls, so no
database transaction is ever held open across a runner call (a lesson
learned earlier). The rules:

- **One active build per (environment, image hash, runner)** — a partial unique
  index; queueing a hash that already has one on that runner returns that one.
- **A build belongs to a runner**: an image lives on one runner's Docker daemon, so
  every readiness question - ``image_states``, ``session_image``, ``hash_image``,
  ``protected_image_tags``, ``reconcile_images``, the pruning of earlier images - is asked of the
  builds on one runner: a record's CURRENT runner (its own choice, else the default), or the
  runner a build job was claimed on. A record is ready only when its definition has succeeded on
  its current runner; choosing another runner queues a build there.
- **Claiming** takes the oldest queued build ``FOR UPDATE SKIP LOCKED``, so
  any number of orchestrator processes share the queue. A build whose hash
  is no longer the environment's current one when it is claimed is failed
  as superseded (building an image nothing would use only costs time).
- **The stale rule**: a running build whose ``heartbeat_at`` is older than
  ``ORCHESTRATOR_JOB_STALE_SECONDS`` was abandoned by a worker that died; it
  is failed (not re-queued: a build that killed its worker would otherwise
  kill the next one too). An admin re-runs it with one click.
- **The current image** of an environment is its latest succeeded build for
  its current hash whose image has not been removed (``image_status``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from backend.constants import ENVIRONMENT_BUILDS_KEPT, ORCHESTRATOR_JOB_STALE_SECONDS
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    EnvironmentBuildStatus,
    sql_in,
)
from backend.db.models.environments import EnvironmentBuild, ExecutionEnvironment
from backend.db.models.services import Service, ServiceRevision
from backend.environments.image import definition_image_hash, image_tag
from backend.environments.install_output import InstalledPackages
from backend.environments.runtime_listing import runtime_listing_text
from backend.schemas.execution_environments import (
    EnvironmentBuildFile,
    EnvironmentBuildResponse,
    EnvironmentBuildSummary,
    ImageStatus,
    InstalledPackageResponse,
    InstalledPackagesResponse,
)
from backend.services import sandbox_runners
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_ACTIVE = (EnvironmentBuildStatus.QUEUED, EnvironmentBuildStatus.RUNNING)
_ACTIVE_PREDICATE = sql_in("status", _ACTIVE)
_QUEUE_ATTEMPTS = 3
_ENV_NOT_FOUND = "Execution environment not found"
_SERVICE_NOT_FOUND = "Service not found"
_BUILD_NOT_FOUND = "Build not found"

SUPERSEDED_ERROR = (
    "Superseded: the environment's base image or packages changed before this build started."
)
SUPERSEDED_RUNNER_ERROR = (
    "Superseded: the record moved to another runner before this build started."
)
STALE_ERROR = (
    "The orchestrator running this build stopped responding (its worker restarted or died). "
    "Build again."
)


def _now() -> ColumnElement:
    """The DATABASE clock (`clock_timestamp()`: real time, even inside a
    transaction) — every job timestamp and the stale rule's cutoff use it,
    so orchestrators on hosts with skewed clocks agree."""
    return func.clock_timestamp()


def on_runner(runner_id: UUID | None) -> ColumnElement:
    """The condition "this build is on *runner_id*" (None: the implicit dev runner, stored as
    NULL)."""
    return (
        EnvironmentBuild.runner_id.is_(None)
        if runner_id is None
        else (EnvironmentBuild.runner_id == runner_id)
    )


# --- what the admin sees ------------------------------------------------------------


def _summary(build: EnvironmentBuild) -> EnvironmentBuildSummary:
    return EnvironmentBuildSummary(
        id=build.id,
        environment_id=build.environment_id,
        image_hash=build.image_hash,
        runner_id=build.runner_id,
        status=build.status,
        error=build.error,
        requested_by=build.requested_by,
        created_at=build.created_at,
        started_at=build.started_at,
        finished_at=build.finished_at,
    )


def installed_response(stored: object) -> InstalledPackagesResponse | None:
    """A build's stored ``installed`` JSON as the API shape (None before a
    build finished, or for a failed one)."""
    if stored is None:
        return None
    parsed = InstalledPackages.from_json(stored)
    return InstalledPackagesResponse(
        pip=[InstalledPackageResponse(name=p.name, version=p.version) for p in parsed.pip],
        npm=[InstalledPackageResponse(name=p.name, version=p.version) for p in parsed.npm],
    )


def build_files_response(stored: object, installed: object) -> list[EnvironmentBuildFile]:
    """A build's frozen files with the size of each the build downloaded (the
    ``installed`` JSON's ``files``: index and bytes), in the definition's order."""
    sizes = dict(InstalledPackages.from_json(installed).files)
    out = []
    for index, entry in enumerate(stored if isinstance(stored, list) else []):
        try:
            out.append(EnvironmentBuildFile(**entry, size=sizes.get(index)))
        except (TypeError, ValueError):
            continue
    return out


def _response(build: EnvironmentBuild) -> EnvironmentBuildResponse:
    return EnvironmentBuildResponse(
        **_summary(build).model_dump(),
        base_image=build.base_image,
        packages=list(build.packages or []),
        python_enabled=build.python_enabled,
        node_enabled=build.node_enabled,
        pip_packages=list(build.pip_packages or []),
        npm_packages=list(build.npm_packages or []),
        allow_install_scripts=build.allow_install_scripts,
        files=build_files_response(build.files, build.installed),
        installed=installed_response(build.installed),
        image=image_tag(str(build.environment_id), build.image_hash),
        image_id=build.image_id,
        log_tail=build.log_tail,
        image_removed_at=build.image_removed_at,
    )


def image_status(current_hash: str, builds: Sequence[EnvironmentBuild]) -> ImageStatus:
    """The image status for *current_hash*, from an environment's builds
    (any order). Pure — pinned by unit tests."""
    of_hash = [b for b in builds if b.image_hash == current_hash]
    if any(b.status in _ACTIVE for b in of_hash):
        return "building"
    if any(
        b.status == EnvironmentBuildStatus.SUCCEEDED and b.image_removed_at is None for b in of_hash
    ):
        return "ready"
    finished = [b for b in of_hash if b.finished_at is not None]
    if finished:
        latest = max(finished, key=lambda b: (b.finished_at, b.created_at))
        if latest.status == EnvironmentBuildStatus.FAILED:
            return "failed"
    if any(
        b.status == EnvironmentBuildStatus.SUCCEEDED and b.image_removed_at is None for b in builds
    ):
        return "stale"
    return "none"


@dataclass(frozen=True)
class ImageState:
    image_hash: str
    status: ImageStatus
    latest: EnvironmentBuildSummary | None
    # The build a NEW session starts on: the current
    # hash's succeeded build when its image is in place, else the latest
    # succeeded build of any earlier definition, else None. Its versions are
    # `installed`; `using_previous_build` is True in the fallback case.
    active_build: EnvironmentBuildSummary | None = None
    using_previous_build: bool = False
    installed: InstalledPackagesResponse | None = None


def select_active_build(current_hash: str, builds: Sequence[Any]) -> tuple[Any | None, bool]:
    """The build a new session starts on, and whether it is a fallback.

    Generic: it never looks at WHAT changed (apt, pip, npm, the base image).
    The newest succeeded build of *current_hash* whose image is in place wins;
    failing that, a failed, queued or running build of the current definition
    falls back to the newest succeeded build of any earlier definition with its
    image in place (`(build, True)`); with no succeeded build at all there is
    none (`(None, False)`) and the caller keeps the old behaviour (wait for,
    or refuse on, the current definition's own build). *builds* in any order;
    objects with ``image_hash``, ``status``, ``image_removed_at``, ``finished_at``
    and ``created_at``."""
    ready = [
        b
        for b in builds
        if b.status == EnvironmentBuildStatus.SUCCEEDED and b.image_removed_at is None
    ]
    if not ready:
        return None, False

    def newest(items: list[Any]) -> Any:
        return max(items, key=lambda b: (b.finished_at or b.created_at, b.created_at))

    of_current = [b for b in ready if b.image_hash == current_hash]
    if of_current:
        return newest(of_current), False
    return newest(ready), True


async def image_states(
    db: AsyncSession, environments: Iterable[ExecutionEnvironment]
) -> dict[UUID, ImageState]:
    """Each environment's image hash, status and latest build — one query.
    Takes the caller's session: it is read inside the environment service's
    own reads (``backend/services/execution_environments.py``)."""
    envs = list(environments)
    if not envs:
        return {}
    result = await db.execute(
        select(EnvironmentBuild)
        .where(EnvironmentBuild.environment_id.in_([e.id for e in envs]))
        .order_by(EnvironmentBuild.created_at.desc())
    )
    default_id = await sandbox_runners.default_runner_id(db)
    by_env: dict[UUID, list[EnvironmentBuild]] = {e.id: [] for e in envs}
    for build in result.scalars().all():
        by_env[build.environment_id].append(build)
    states = {}
    for env in envs:
        current = definition_image_hash(env)
        # Only the builds on the runner the record runs on now count.
        runner_id = env.runner_id if env.runner_id is not None else default_id
        builds = [b for b in by_env[env.id] if b.runner_id == runner_id]
        active, previous = select_active_build(current, builds)
        states[env.id] = ImageState(
            image_hash=current,
            status=image_status(current, builds),
            latest=_summary(builds[0]) if builds else None,
            active_build=_summary(active) if active is not None else None,
            using_previous_build=previous,
            installed=installed_response(active.installed if active is not None else None),
        )
    return states


# --- queueing -------------------------------------------------------------------------


async def queue_build(
    db: AsyncSession, environment: ExecutionEnvironment | Service, requested_by: UUID | None
) -> EnvironmentBuild:
    """Queue a build of *environment*'s (or, a service's) current
    definition, on the runner the record runs on (its own choice, else the default),
    in the CALLER's transaction (a save queues its build atomically with the save), or return the
    build of that hash already queued or running there. Does not commit."""
    return await _queue(
        db,
        environment_id=environment.id,
        definition=environment,
        requested_by=requested_by,
        runner_id=await sandbox_runners.effective_runner_id(db, environment.runner_id),
    )


async def _queue(
    db: AsyncSession,
    *,
    environment_id: UUID,
    definition: Any,
    requested_by: UUID | None,
    runner_id: UUID | None,
) -> EnvironmentBuild:
    """*definition*: anything carrying the image fields under their column
    names (the environment row, a service row, a test's snapshot). Whatever
    has a ``service_runtime_version`` is a service's. *runner_id* is the runner the
    build runs on (None: the implicit dev runner)."""
    current = definition_image_hash(definition)
    # Insert-or-get. The active build the insert collided with can finish
    # between the two statements; then the next insert succeeds — so retry
    # rather than fail on an empty select.
    for _ in range(_QUEUE_ATTEMPTS):
        await db.execute(
            insert(EnvironmentBuild)
            .values(
                environment_id=environment_id,
                runner_id=runner_id,
                image_hash=current,
                base_image=definition.base_image,
                packages=list(definition.packages or []),
                python_enabled=bool(definition.python_enabled),
                node_enabled=bool(definition.node_enabled),
                pip_packages=list(definition.pip_packages or []),
                npm_packages=list(definition.npm_packages or []),
                allow_install_scripts=bool(definition.allow_install_scripts),
                files=list(getattr(definition, "files", None) or []),
                # A service's helpers are not in its image: its builds never freeze any.
                helper_files=(
                    []
                    if getattr(definition, "service_runtime_version", None) is not None
                    else list(getattr(definition, "helper_files", None) or [])
                ),
                # A workspace's daemons, frozen with the build; a service's are its revision's.
                daemons=(
                    None
                    if getattr(definition, "service_runtime_version", None) is not None
                    else (getattr(definition, "daemons", None) or None)
                ),
                # A workspace's settings declaration, frozen with the build; a service's is its
                # revision's.
                settings=(
                    None
                    if getattr(definition, "service_runtime_version", None) is not None
                    else (getattr(definition, "settings", None) or None)
                ),
                service_runtime_version=getattr(definition, "service_runtime_version", None),
                mcp_program=getattr(definition, "mcp_program", None),
                status=EnvironmentBuildStatus.QUEUED,
                requested_by=requested_by,
            )
            .on_conflict_do_nothing(
                index_elements=["environment_id", "image_hash", "runner_id"],
                # Literal, as the partial index spells it: Postgres matches the
                # predicate textually, and a bound parameter never matches.
                index_where=text(_ACTIVE_PREDICATE),
            )
        )
        result = await db.execute(
            select(EnvironmentBuild).where(
                EnvironmentBuild.environment_id == environment_id,
                EnvironmentBuild.image_hash == current,
                on_runner(runner_id),
                EnvironmentBuild.status.in_(list(_ACTIVE)),
            )
        )
        build = result.scalar_one_or_none()
        if build is not None:
            return build
    raise RuntimeError(f"could not queue a build of environment {environment_id}")


async def request_build(actor: Actor, environment_id: UUID) -> EnvironmentBuildResponse:
    """An admin's explicit build: queue one (or return the active one for
    the current hash) and write the audit row. ``NotFoundError`` (404)."""
    return await _request_build(
        actor,
        environment_id,
        model=ExecutionEnvironment,
        not_found=_ENV_NOT_FOUND,
        action_type=AdminActionType.EXECUTION_ENVIRONMENT_BUILD_REQUESTED,
        id_key="environment_id",
    )


async def request_service_build(actor: Actor, service_id: UUID) -> EnvironmentBuildResponse:
    """A service's explicit build: as ``request_build``, audited
    as ``service_build_requested``. ``NotFoundError`` (404)."""
    return await _request_build(
        actor,
        service_id,
        model=Service,
        not_found=_SERVICE_NOT_FOUND,
        action_type=AdminActionType.SERVICE_BUILD_REQUESTED,
        id_key="service_id",
    )


async def _request_build(
    actor: Actor,
    server_id: UUID,
    *,
    model: type[ExecutionEnvironment] | type[Service],
    not_found: str,
    action_type: AdminActionType,
    id_key: str,
) -> EnvironmentBuildResponse:
    async with session() as db:
        definition = await db.get(model, server_id)
        if definition is None:
            raise NotFoundError(not_found)
        build = await _queue(
            db,
            environment_id=server_id,
            definition=definition,
            requested_by=actor.id,
            runner_id=await sandbox_runners.effective_runner_id(db, definition.runner_id),
        )
        await db.commit()
        await db.refresh(build)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=action_type,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                id_key: str(server_id),
                "build_id": str(build.id),
                "image_hash": build.image_hash,
                "runner_id": str(build.runner_id) if build.runner_id is not None else None,
            },
            tables_written=["environment_builds"],
        )
        return _response(build)


async def list_builds(environment_id: UUID) -> list[EnvironmentBuildSummary]:
    """The environment's builds, newest first. ``NotFoundError`` (404)."""
    async with session() as db:
        if await db.get(ExecutionEnvironment, environment_id) is None:
            raise NotFoundError(_ENV_NOT_FOUND)
        result = await db.execute(
            select(EnvironmentBuild)
            .where(EnvironmentBuild.environment_id == environment_id)
            .order_by(EnvironmentBuild.created_at.desc())
        )
        return [_summary(b) for b in result.scalars().all()]


async def get_build(environment_id: UUID, build_id: UUID) -> EnvironmentBuildResponse:
    """One build of this environment, with its log tail. ``NotFoundError``.
    The build table also holds services' builds (the same ids as
    their servers): a service id is not an environment, so it is a 404 here."""
    async with session() as db:
        build = await db.get(EnvironmentBuild, build_id)
        if (
            build is None
            or build.environment_id != environment_id
            or await db.get(ExecutionEnvironment, environment_id) is None
        ):
            raise NotFoundError(_BUILD_NOT_FOUND)
        return _response(build)


async def list_service_builds(service_id: UUID) -> list[EnvironmentBuildSummary]:
    """The service's image builds, newest first (the job table is the
    environments'). ``NotFoundError`` (404)."""
    async with session() as db:
        if await db.get(Service, service_id) is None:
            raise NotFoundError(_SERVICE_NOT_FOUND)
        result = await db.execute(
            select(EnvironmentBuild)
            .where(EnvironmentBuild.environment_id == service_id)
            .order_by(EnvironmentBuild.created_at.desc())
        )
        return [_summary(b) for b in result.scalars().all()]


async def get_service_build(service_id: UUID, build_id: UUID) -> EnvironmentBuildResponse:
    """One build of this service, with its log tail - where a failed image
    build is read. ``NotFoundError``: another service's or an environment's
    build id is a 404."""
    async with session() as db:
        build = await db.get(EnvironmentBuild, build_id)
        if (
            build is None
            or build.environment_id != service_id
            or await db.get(Service, service_id) is None
        ):
            raise NotFoundError(_BUILD_NOT_FOUND)
        return _response(build)


# --- the orchestrator's side --------------------------------------------------------------


@dataclass(frozen=True)
class ClaimedBuild:
    """A build this process now runs: everything the runner call needs."""

    id: UUID
    environment_id: UUID
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    # The runner this build runs on (None: the implicit dev runner).
    runner_id: UUID | None = None
    python_enabled: bool = False
    node_enabled: bool = False
    pip_packages: tuple[str, ...] = ()
    npm_packages: tuple[str, ...] = ()
    allow_install_scripts: bool = False
    # The pinned build-time files this build fetches (frozen at queue time).
    files: tuple[dict[str, Any], ...] = ()
    # The helper files this build puts in the image (frozen at queue time; a workspace's only).
    helper_files: tuple[dict[str, Any], ...] = ()
    # The daemons the sandboxes of this image start (frozen at queue time; a workspace's only).
    daemons: tuple[dict[str, Any], ...] = ()
    # The settings declaration frozen with the build (a workspace's only; part of the image hash).
    settings: tuple[dict[str, Any], ...] = ()
    # Set for a service image build (the shim's version).
    service_runtime_version: int | None = None
    # Set for a stdio MCP service's image build (the bin to check).
    mcp_program: str | None = None


def _claimed(build: EnvironmentBuild) -> ClaimedBuild:
    return ClaimedBuild(
        id=build.id,
        environment_id=build.environment_id,
        image_hash=build.image_hash,
        base_image=build.base_image,
        packages=tuple(build.packages or ()),
        runner_id=build.runner_id,
        python_enabled=build.python_enabled,
        node_enabled=build.node_enabled,
        pip_packages=tuple(build.pip_packages or ()),
        npm_packages=tuple(build.npm_packages or ()),
        allow_install_scripts=build.allow_install_scripts,
        files=tuple(build.files or ()),
        helper_files=tuple(build.helper_files or ()),
        daemons=tuple(build.daemons or ()),
        settings=tuple(build.settings or ()),
        service_runtime_version=build.service_runtime_version,
        mcp_program=build.mcp_program,
    )


async def load_definition(
    db: AsyncSession, server_id: UUID
) -> ExecutionEnvironment | Service | None:
    """The image definition of the server *server_id*: its environment
    sidecar, else its service sidecar; None when it has neither.
    Both sidecars share their ``mcp_servers`` id, and both read as an
    "image definition" (``definition_image_hash``)."""
    environment = await db.get(ExecutionEnvironment, server_id)
    if environment is not None:
        return environment
    return await db.get(Service, server_id)


async def _start(db: AsyncSession, build: EnvironmentBuild) -> ClaimedBuild | None:
    """Mark a locked queued build running — or fail it as superseded when
    its hash is no longer the environment's. Commits."""
    now = _now()
    environment = await load_definition(db, build.environment_id)
    current = definition_image_hash(environment) if environment is not None else None
    superseded = None
    if current != build.image_hash:
        superseded = SUPERSEDED_ERROR
    elif await sandbox_runners.effective_runner_id(db, environment.runner_id) != build.runner_id:
        # The record moved to another runner (or the default it follows did): its image is built
        # there, and an image nothing would use here only costs time.
        superseded = SUPERSEDED_RUNNER_ERROR
    if superseded is not None:
        build.status = EnvironmentBuildStatus.FAILED
        build.error = superseded
        build.interrupted = True
        build.started_at = now
        build.finished_at = now
        await db.commit()
        return None
    build.status = EnvironmentBuildStatus.RUNNING
    build.started_at = now
    build.heartbeat_at = now
    await db.commit()
    return _claimed(build)


async def supersede_queued_elsewhere(
    db: AsyncSession, server_id: UUID, runner_id: UUID | None
) -> int:
    """The record moved to *runner_id*: its builds still QUEUED on any other runner
    will never be wanted - fail them as superseded now, in the caller's transaction, so they do not
    keep the old runner "in use". A running build is left to finish (its result is unused)."""
    now = _now()
    result = await db.execute(
        update(EnvironmentBuild)
        .where(
            EnvironmentBuild.environment_id == server_id,
            EnvironmentBuild.status == EnvironmentBuildStatus.QUEUED,
            EnvironmentBuild.runner_id.is_distinct_from(runner_id),
        )
        .values(
            status=EnvironmentBuildStatus.FAILED,
            error=SUPERSEDED_RUNNER_ERROR,
            interrupted=True,
            started_at=now,
            finished_at=now,
        )
        .returning(EnvironmentBuild.id)
    )
    return len(result.scalars().all())


async def claim_next_build() -> ClaimedBuild | None:
    """Claim the oldest queued build (``FOR UPDATE SKIP LOCKED``), skipping
    — and failing — superseded ones. None when nothing is queued."""
    while True:
        async with session() as db:
            result = await db.execute(
                select(EnvironmentBuild)
                .where(EnvironmentBuild.status == EnvironmentBuildStatus.QUEUED)
                .order_by(EnvironmentBuild.created_at, EnvironmentBuild.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            build = result.scalar_one_or_none()
            if build is None:
                return None
            claimed = await _start(db, build)
            if claimed is not None:
                return claimed


async def claim_build(build_id: UUID) -> ClaimedBuild | None:
    """Claim one specific build if it is still queued (the test job running
    the build it needs itself). None when another process has it, or it
    finished, or it was superseded."""
    async with session() as db:
        result = await db.execute(
            select(EnvironmentBuild)
            .where(
                EnvironmentBuild.id == build_id,
                EnvironmentBuild.status == EnvironmentBuildStatus.QUEUED,
            )
            .with_for_update(skip_locked=True)
        )
        build = result.scalar_one_or_none()
        if build is None:
            return None
        return await _start(db, build)


async def heartbeat_build(build_id: UUID) -> None:
    """Stamp a running build's heartbeat (the orchestrator, while it waits)."""
    async with session() as db:
        await db.execute(
            update(EnvironmentBuild)
            .where(
                EnvironmentBuild.id == build_id,
                EnvironmentBuild.status == EnvironmentBuildStatus.RUNNING,
            )
            .values(heartbeat_at=_now())
        )
        await db.commit()


async def finish_build(
    build_id: UUID,
    *,
    succeeded: bool,
    log_tail: str | None,
    error: str | None,
    image_id: str | None = None,
    installed: InstalledPackages | None = None,
    interrupted: bool = False,
) -> bool:
    """Record a running build's outcome, once. *interrupted* marks a failure
    that was not the build's own (the worker stopped). False when the build is no
    longer running (the stale rule failed it meanwhile): nothing changes."""
    status = EnvironmentBuildStatus.SUCCEEDED if succeeded else EnvironmentBuildStatus.FAILED
    async with session() as db:
        result = await db.execute(
            update(EnvironmentBuild)
            .where(
                EnvironmentBuild.id == build_id,
                EnvironmentBuild.status == EnvironmentBuildStatus.RUNNING,
            )
            .values(
                status=status,
                log_tail=log_tail,
                error=error,
                interrupted=interrupted and not succeeded,
                image_id=image_id if succeeded else None,
                installed=(installed.to_json() if installed is not None else None)
                if succeeded
                else None,
                finished_at=_now(),
            )
            .returning(EnvironmentBuild.environment_id)
        )
        environment_id = result.scalar_one_or_none()
        if environment_id is not None:
            await _prune(db, environment_id)
        await db.commit()
        return environment_id is not None


async def image_runner_ids(db: AsyncSession, server_id: UUID) -> list[UUID | None]:
    """The runners that hold images of this environment or service (the distinct runners of its
    builds), for the clean-up of a deletion: read before the delete cascades the builds away."""
    return list(
        (
            await db.execute(
                select(EnvironmentBuild.runner_id)
                .where(EnvironmentBuild.environment_id == server_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )


async def _service_images_in_use(db: AsyncSession, environment_id: UUID) -> set[str]:
    """The image hashes of a service that employees' calls or a
    queued rebuild still need: the PUBLISHED revision's, and that of every open
    rebuild of it. Neither its image nor its build row (the frozen definition
    `image_definition()` and the reconcile read) may be removed or pruned just
    because the service's CURRENT definition - a draft - moved on. Empty for an
    environment."""
    published = (
        (
            await db.execute(
                select(ServiceRevision.image_hash)
                .join(Service, Service.published_revision_id == ServiceRevision.id)
                .where(Service.id == environment_id)
            )
        )
        .scalars()
        .all()
    )
    rebuilding = (
        (
            await db.execute(
                select(ServiceRevision.image_hash).where(
                    ServiceRevision.service_id == environment_id,
                    ServiceRevision.rebuild_of.is_not(None),
                    ServiceRevision.status.in_(["queued", "running"]),
                )
            )
        )
        .scalars()
        .all()
    )
    return {*published, *rebuilding}


async def _prune(db: AsyncSession, environment_id: UUID) -> None:
    """Keep the newest ``ENVIRONMENT_BUILDS_KEPT`` finished builds, plus every
    succeeded build whose image is still in place (it names an image), plus (a
    service) every build of the published revision's image."""
    in_use = await _service_images_in_use(db, environment_id)
    # Per runner: builds on one runner must not push another's out of the log.
    runner_ids = (
        (
            await db.execute(
                select(EnvironmentBuild.runner_id)
                .where(EnvironmentBuild.environment_id == environment_id)
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    old: list[UUID] = []
    for runner_id in runner_ids:
        result = await db.execute(
            select(EnvironmentBuild.id)
            .where(
                EnvironmentBuild.environment_id == environment_id,
                EnvironmentBuild.finished_at.is_not(None),
                on_runner(runner_id),
            )
            .order_by(EnvironmentBuild.created_at.desc())
            .offset(ENVIRONMENT_BUILDS_KEPT)
        )
        old.extend(result.scalars().all())
    if old:
        await db.execute(
            delete(EnvironmentBuild).where(
                EnvironmentBuild.id.in_(old),
                ~(
                    (EnvironmentBuild.status == EnvironmentBuildStatus.SUCCEEDED)
                    & EnvironmentBuild.image_removed_at.is_(None)
                ),
                EnvironmentBuild.image_hash.not_in(in_use),
            )
        )


@dataclass(frozen=True)
class ImageToRemove:
    build_ids: tuple[UUID, ...]
    tag: str


async def images_to_remove(
    environment_id: UUID, built_hash: str, runner_id: UUID | None
) -> list[ImageToRemove]:
    """The environment's earlier images ON *runner_id* to remove after an image of
    *built_hash* succeeded there: succeeded builds of OTHER hashes whose image is
    still in place — never the environment's current hash (nor, for a service,
    the published revision's or an open rebuild's), and nothing at
    all when *built_hash* is no longer current (the definition changed
    while it built: the current image must stay)."""
    async with session() as db:
        environment = await load_definition(db, environment_id)
        if environment is None:
            return []
        current = definition_image_hash(environment)
        if built_hash != current:
            return []
        in_use = await _service_images_in_use(db, environment_id)
        result = await db.execute(
            select(EnvironmentBuild.id, EnvironmentBuild.image_hash).where(
                EnvironmentBuild.environment_id == environment_id,
                on_runner(runner_id),
                EnvironmentBuild.status == EnvironmentBuildStatus.SUCCEEDED,
                EnvironmentBuild.image_removed_at.is_(None),
                EnvironmentBuild.image_hash != current,
                EnvironmentBuild.image_hash.not_in(in_use),
            )
        )
        by_hash: dict[str, list[UUID]] = {}
        for build_id, hash_ in result.all():
            by_hash.setdefault(hash_, []).append(build_id)
        return [
            ImageToRemove(build_ids=tuple(ids), tag=image_tag(str(environment_id), hash_))
            for hash_, ids in sorted(by_hash.items())
        ]


async def mark_images_removed(build_ids: Iterable[UUID]) -> None:
    ids = list(build_ids)
    if not ids:
        return
    async with session() as db:
        await db.execute(
            update(EnvironmentBuild)
            .where(EnvironmentBuild.id.in_(ids), EnvironmentBuild.image_removed_at.is_(None))
            .values(image_removed_at=_now())
        )
        await db.commit()


async def fail_stale_builds() -> list[UUID]:
    """Fail every running build whose heartbeat is older than
    ``ORCHESTRATOR_JOB_STALE_SECONDS`` (its worker died). Returns their ids."""
    now = _now()
    cutoff = _now() - timedelta(seconds=ORCHESTRATOR_JOB_STALE_SECONDS)
    async with session() as db:
        result = await db.execute(
            update(EnvironmentBuild)
            .where(
                EnvironmentBuild.status == EnvironmentBuildStatus.RUNNING,
                EnvironmentBuild.heartbeat_at < cutoff,
            )
            .values(
                status=EnvironmentBuildStatus.FAILED,
                error=STALE_ERROR,
                interrupted=True,
                finished_at=now,
            )
            .returning(EnvironmentBuild.id)
        )
        ids = list(result.scalars().all())
        await db.commit()
        return ids


async def build_status(build_id: UUID) -> EnvironmentBuildStatus | None:
    """A build's status (None when it no longer exists)."""
    async with session() as db:
        result = await db.execute(
            select(EnvironmentBuild.status).where(EnvironmentBuild.id == build_id)
        )
        status = result.scalar_one_or_none()
        return EnvironmentBuildStatus(status) if status is not None else None


# --- what a test run needs ------------------------------------------------


@dataclass(frozen=True)
class HashImage:
    """The image of one (environment, hash): ``ready`` (with the build that
    made it), ``queued`` / ``running`` (the active build), ``failed`` (the
    latest finished build of the hash failed, with its error) or ``none``."""

    state: str
    build_id: UUID | None = None
    error: str | None = None
    #: When the failed build finished (``failed`` only).
    finished_at: datetime | None = None
    #: The failed build did not fail on its own (stopped, stale, superseded).
    interrupted: bool = False


async def hash_image(environment_id: UUID, hash_: str, runner_id: UUID | None) -> HashImage:
    """The image of (environment, hash) ON *runner_id*: an image built on another runner is not
    here."""
    async with session() as db:
        result = await db.execute(
            select(EnvironmentBuild)
            .where(
                EnvironmentBuild.environment_id == environment_id,
                EnvironmentBuild.image_hash == hash_,
                on_runner(runner_id),
            )
            .order_by(EnvironmentBuild.created_at.desc())
        )
        rows = list(result.scalars().all())
    for row in rows:
        if row.status in _ACTIVE:
            return HashImage(state=row.status, build_id=row.id)
    for row in rows:
        if row.status == EnvironmentBuildStatus.SUCCEEDED and row.image_removed_at is None:
            return HashImage(state="ready", build_id=row.id)
    if rows and rows[0].status == EnvironmentBuildStatus.FAILED:
        return HashImage(
            state="failed",
            build_id=rows[0].id,
            error=rows[0].error,
            finished_at=rows[0].finished_at,
            interrupted=bool(rows[0].interrupted),
        )
    return HashImage(state="none")


async def queue_build_of(
    environment_id: UUID, *, definition: Any, requested_by: UUID | None, runner_id: UUID | None
) -> UUID:
    """Queue a build of exactly this definition (a test run's snapshot) on *runner_id*, or
    return the active build of its hash there. Commits. A definition that is no
    longer the environment's current one is failed as superseded when
    claimed — the test then reports that."""
    async with session() as db:
        build = await _queue(
            db,
            environment_id=environment_id,
            definition=definition,
            requested_by=requested_by,
            runner_id=runner_id,
        )
        build_id = build.id
        await db.commit()
        return build_id


# --- what the model is told ---------------------------------------------------


_FROZEN_COLUMNS = (
    EnvironmentBuild.id,
    EnvironmentBuild.image_hash,
    EnvironmentBuild.status,
    EnvironmentBuild.image_removed_at,
    EnvironmentBuild.finished_at,
    EnvironmentBuild.created_at,
    EnvironmentBuild.base_image,
    EnvironmentBuild.packages,
    EnvironmentBuild.python_enabled,
    EnvironmentBuild.node_enabled,
    EnvironmentBuild.pip_packages,
    EnvironmentBuild.npm_packages,
    EnvironmentBuild.allow_install_scripts,
    EnvironmentBuild.files,
    EnvironmentBuild.helper_files,
    EnvironmentBuild.daemons,
    EnvironmentBuild.settings,
    EnvironmentBuild.installed,
)


@dataclass(frozen=True)
class SessionImage:
    """What a new session of an environment starts on: the image hash and the frozen definition of
    the build actually used,
    which is the newest succeeded build when the current definition's own
    build failed or is still running. ``installed`` is that build's."""

    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    python_enabled: bool
    node_enabled: bool
    pip_packages: tuple[str, ...]
    npm_packages: tuple[str, ...]
    allow_install_scripts: bool
    installed: InstalledPackages
    using_previous_build: bool
    # The pinned build-time files of that build's frozen definition.
    files: tuple[dict[str, Any], ...] = ()
    # Its helper files.
    helper_files: tuple[dict[str, Any], ...] = ()
    # Its daemons: what the sandbox of a new session starts.
    daemons: tuple[dict[str, Any], ...] = ()
    # Its settings declaration: what a call of the session reads.
    settings: tuple[dict[str, Any], ...] = ()


async def session_image(db: AsyncSession, environment: ExecutionEnvironment) -> SessionImage:
    """The image a new session of *environment* starts on. With no succeeded
    build whose image is in place it is the CURRENT definition (no
    ``installed``), so the old path applies: wait for its build, or refuse
    when that failed."""
    runner_id = await sandbox_runners.effective_runner_id(db, environment.runner_id)
    result = await db.execute(
        select(*_FROZEN_COLUMNS).where(
            EnvironmentBuild.environment_id == environment.id, on_runner(runner_id)
        )
    )
    active, previous = select_active_build(definition_image_hash(environment), list(result.all()))
    if active is None:
        return SessionImage(
            image_hash=definition_image_hash(environment),
            base_image=environment.base_image,
            packages=tuple(environment.packages or ()),
            python_enabled=environment.python_enabled,
            node_enabled=environment.node_enabled,
            pip_packages=tuple(environment.pip_packages or ()),
            npm_packages=tuple(environment.npm_packages or ()),
            allow_install_scripts=environment.allow_install_scripts,
            installed=InstalledPackages(),
            using_previous_build=False,
            files=tuple(environment.files or ()),
            helper_files=tuple(environment.helper_files or ()),
            daemons=tuple(environment.daemons or ()),
            settings=tuple(environment.settings or ()),
        )
    return SessionImage(
        image_hash=active.image_hash,
        base_image=active.base_image,
        packages=tuple(active.packages or ()),
        python_enabled=active.python_enabled,
        node_enabled=active.node_enabled,
        pip_packages=tuple(active.pip_packages or ()),
        npm_packages=tuple(active.npm_packages or ()),
        allow_install_scripts=active.allow_install_scripts,
        installed=InstalledPackages.from_json(active.installed),
        using_previous_build=previous,
        files=tuple(active.files or ()),
        helper_files=tuple(active.helper_files or ()),
        daemons=tuple(active.daemons or ()),
        settings=tuple(active.settings or ()),
    )


async def runtime_listing(environment_id: UUID, *, usage: bool = True) -> str:
    """The text appended to the environment's ``exec`` (else ``read_file``)
    tool description: how to run Python / Node.js and the exact versions
    installed in the image a new session starts on - the build ACTUALLY USED
    (`session_image`), which is an earlier build while the current
    definition's build failed or is running. ``""`` when that image has
    neither Python nor Node.js. *usage* False (the text rides on
    ``read_file``, not ``exec``) leaves out the how-to-run lines. Not
    per-user: the same for every run."""
    async with session() as db:
        environment = await db.get(ExecutionEnvironment, environment_id)
        if environment is None:
            return ""
        image = await session_image(db, environment)
        if not (image.python_enabled or image.node_enabled):
            return ""
        return runtime_listing_text(
            python_enabled=image.python_enabled,
            node_enabled=image.node_enabled,
            pip_requested=list(image.pip_packages),
            npm_requested=list(image.npm_packages),
            pip_installed=image.installed.pip,
            npm_installed=image.installed.npm,
            usage=usage,
        )


async def protected_image_tags() -> list[str]:
    """The image tags every runner's unused-image prune must keep: for each environment and
    service, judged on the builds of the runner it runs on now, its fallback image
    (`select_active_build`'s) while its newest build there is failed, queued or running or the
    fallback is an earlier definition's - the image new sessions rely on until a newer build
    succeeds.

    The SAME list goes to every runner: runners that share one Docker
    daemon prune the same images, so a runner told only its own records' tags would delete
    another's fallback; with separate daemons the extra tags simply name nothing there. The
    images of a record that moved away are not listed: they are the old runner's to prune."""
    async with session() as db:
        result = await db.execute(select(ExecutionEnvironment).order_by(ExecutionEnvironment.id))
        environments: list[ExecutionEnvironment | Service] = list(result.scalars().all())
        services_result = await db.execute(select(Service).order_by(Service.id))
        environments.extend(services_result.scalars().all())
        builds_result = await db.execute(
            select(*_FROZEN_COLUMNS, EnvironmentBuild.environment_id, EnvironmentBuild.runner_id)
        )
        by_env: dict[UUID, list[Any]] = {}
        for row in builds_result.all():
            by_env.setdefault(row.environment_id, []).append(row)
        default_id = await sandbox_runners.default_runner_id(db)
        runner_of = {
            env.id: (env.runner_id if env.runner_id is not None else default_id)
            for env in environments
        }
    tags = []
    for env in environments:
        rows = [b for b in by_env.get(env.id, []) if b.runner_id == runner_of[env.id]]
        active, previous = select_active_build(definition_image_hash(env), rows)
        if active is None:
            continue
        newest = max(rows, key=lambda b: b.created_at)
        if previous or newest.status != EnvironmentBuildStatus.SUCCEEDED:
            tags.append(image_tag(str(env.id), active.image_hash))
    # Employees run the PUBLISHED revision's image, which can be older
    # than the service's current definition's (a draft with other packages, a new
    # shim): keep it as well.
    async with session() as db:
        published = await db.execute(
            select(Service.id, ServiceRevision.image_hash).join(
                ServiceRevision, ServiceRevision.id == Service.published_revision_id
            )
        )
        for service_id, published_hash in published.all():
            tag = image_tag(str(service_id), published_hash)
            if tag not in tags:
                tags.append(tag)
    return tags


# --- keeping image_status truthful ------------------------------------------


async def mark_hash_image_missing(environment_id: UUID, hash_: str, runner_id: UUID | None) -> int:
    """The runner said this hash's image is not on the Docker host (its
    unused-image prune removed it): stamp ``image_removed_at`` on the
    succeeded builds that named it, so ``image_status`` stops saying
    ``ready`` and the next start rebuilds. Returns the rows stamped."""
    async with session() as db:
        result = await db.execute(
            update(EnvironmentBuild)
            .where(
                EnvironmentBuild.environment_id == environment_id,
                EnvironmentBuild.image_hash == hash_,
                on_runner(runner_id),
                EnvironmentBuild.status == EnvironmentBuildStatus.SUCCEEDED,
                EnvironmentBuild.image_removed_at.is_(None),
            )
            .values(image_removed_at=_now())
            .returning(EnvironmentBuild.id)
        )
        stamped = len(result.scalars().all())
        await db.commit()
        return stamped


async def database_now():
    """The database clock now — taken BEFORE asking the runner which images
    exist, so a build that finishes during the listing is never judged by it."""
    async with session() as db:
        return (await db.execute(select(_now()))).scalar_one()


async def reconcile_images(
    present_tags: set[str], listed_after, runner_id: UUID | None
) -> list[UUID]:
    """Stamp ``image_removed_at`` on every ready build ON *runner_id* (succeeded, image in
    place) that finished before *listed_after* and whose tag is not in
    *present_tags* (that runner's `GET /images`). Returns the builds stamped."""
    async with session() as db:
        result = await db.execute(
            select(
                EnvironmentBuild.id, EnvironmentBuild.environment_id, EnvironmentBuild.image_hash
            ).where(
                on_runner(runner_id),
                EnvironmentBuild.status == EnvironmentBuildStatus.SUCCEEDED,
                EnvironmentBuild.image_removed_at.is_(None),
                EnvironmentBuild.finished_at < listed_after,
            )
        )
        gone = [
            build_id
            for build_id, environment_id, hash_ in result.all()
            if image_tag(str(environment_id), hash_) not in present_tags
        ]
        if gone:
            await db.execute(
                update(EnvironmentBuild)
                .where(EnvironmentBuild.id.in_(gone), EnvironmentBuild.image_removed_at.is_(None))
                .values(image_removed_at=_now())
            )
        await db.commit()
        return gone
