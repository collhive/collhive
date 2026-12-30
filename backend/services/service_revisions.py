"""Service revisions: queueing, the active revision
and retention - the ONE owner of ``service_revisions``.

A **revision** is one saved change of a service's source or image
(``queue_revision``, inside the save's own transaction): it freezes the source,
its hash, the image hash and the runtime, and waits ``queued``. Processing
(the extraction job, ``backend/orchestrator.py::run_extraction``: it starts a
sandbox on the revision's image, runs the shim's list mode and moves the
revision to ``succeeded`` / ``failed``) uses the orchestrator side below:
``claim_next_revision``, ``heartbeat_revision``, ``finish_revision`` and
``fail_stale_revisions`` - each opens and closes its own session, none calls
the runner, so no transaction is held across a runner call - and
``reconcile_revisions``, which queues the revision a service lacks.

- **One open revision per (service, source hash, image hash)** - a partial
  unique index; queueing a pair that already has one returns that one.
- **Two revisions matter (draft, then Publish).**
  - **The draft** (``select_draft_revision``, pure) is what the admin is editing:
    the newest succeeded revision for the service's CURRENT source and image
    hashes; failing that, the newest succeeded revision of any earlier definition,
    reported as ``using_previous_revision`` (the decision of for builds).
    Try it runs it by default.
  - **The published revision** (``select_published_revision``, pure) is the one
    ``services.published_revision_id`` names, when it succeeded - and the ONLY
    rule that decides what employees call and what ``resolve_server_manifest``
    offers. An unpublished service has no tools for employees. A save never moves
    it; ``tool_services.publish_revision`` does (a rollback is publishing an
    older revision).
- **A running revision whose heartbeat stopped is failed, never re-queued**
  (a job that kills its worker would otherwise kill the next one), by the
  builds' rule and clock: the DATABASE's ``clock_timestamp()``.
- **Retention** (``prune_revisions``): the newest ``SERVICE_REVISIONS_KEPT``
  finished revisions plus the active one; an open revision is never pruned.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from backend.constants import (
    ORCHESTRATOR_JOB_STALE_SECONDS,
    SERVICE_REVISIONS_KEPT,
    SERVICE_RUNTIME_VERSION,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    ServiceRevisionStatus,
    ServiceRuntime,
    sql_in,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.services import Service, ServiceRevision
from backend.environments import helper_files
from backend.environments.definition_settings import declaration_hash_part
from backend.environments.image import definition_image_hash
from backend.environments.service_tool_settings import apply_settings, offered
from backend.schemas.service_stream import stream_json, stream_tool_names
from backend.services import environment_builds, sandbox_runners
from backend.services._session import session
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_OPEN = (ServiceRevisionStatus.QUEUED, ServiceRevisionStatus.RUNNING)
_OPEN_PREDICATE = sql_in("status", _OPEN)
_QUEUE_ATTEMPTS = 3


def source_hash(
    source: str,
    daemons: Sequence[Any] | None = None,
    stream: Mapping[str, Any] | None = None,
    helpers: Sequence[Mapping[str, Any]] | None = None,
    settings: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """The hash of a service's source (64 lower-case hex characters), with its daemons and its
    live view definition when it declares any: a revision is the code AND its daemons AND the
    tools its definition says stream, so a draft that differs only in those is a different
    revision (needs its own extraction - the stream tools are checked against the tools read
    from the code -, is publishable, and a rollback brings them back). Without either it is the
    plain hash of the source, as it always was. *daemons*: the models or their stored JSON, in
    their order. *stream*: the stored ``{tools, kinds}`` (None or no tool: none). *helpers*: the
    helper files (``[{path, content, executable}]``), which sit beside the code: each one's path,
    the sha256 of its content and its executable flag, sorted by path (the order never matters), so
    changing one is a new revision (needs its own build and publish) and a rollback brings the
    old ones back; none: the hash is what it was before helper files. *settings*: the stored
    settings declaration, which a revision freezes with its code (what the version's calls read
    and its export carries), so a different declaration is a different revision; none: the hash
    is what it was before settings."""
    body = source.encode()
    if daemons:
        document = json.dumps(
            [
                d.model_dump(mode="json", exclude_none=True) if hasattr(d, "model_dump") else d
                for d in daemons
            ],
            sort_keys=True,
            separators=(",", ":"),
        )
        body += b"\0daemons\0" + document.encode()
    stored = stream_json(stream)
    if stored is not None:
        body += b"\0stream\0" + json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
    if helpers:
        body += (
            b"\0helpers\0"
            + json.dumps(
                helper_files.helpers_payload(helpers), sort_keys=True, separators=(",", ":")
            ).encode()
        )
    declared = declaration_hash_part(settings)
    if declared is not None:
        body += b"\0settings\0" + declared.encode()
    return hashlib.sha256(body).hexdigest()


async def published_daemons(db: AsyncSession, service: Service) -> list[Any] | None:
    """The daemons of the PUBLISHED revision (what employees' containers keep up); None when
    nothing is published or it declares none. A single column read."""
    if service.published_revision_id is None:
        return None
    return (
        await db.execute(
            select(ServiceRevision.daemons).where(
                ServiceRevision.id == service.published_revision_id
            )
        )
    ).scalar_one_or_none() or None


def current_hashes(service: Service) -> tuple[str, str]:
    """The service's current ``(source hash, image hash)``: the draft's."""
    return (
        source_hash(
            service.source,
            service.daemons,
            service.stream,
            service.helper_files,
            service.settings,
        ),
        definition_image_hash(service),
    )


def select_published_revision(
    published_revision_id: UUID | None, revisions: Sequence[Any]
) -> Any | None:
    """The revision employees call: the one *published_revision_id* names, when
    it is among *revisions* and succeeded; None otherwise. Pure - the single
    rule of what a service serves."""
    if published_revision_id is None:
        return None
    for revision in revisions:
        if revision.id == published_revision_id:
            return revision if revision.status == ServiceRevisionStatus.SUCCEEDED else None
    return None


def select_draft_revision(
    current_source_hash: str, current_image_hash: str, revisions: Sequence[Any]
) -> tuple[Any | None, bool]:
    """The revision the admin's draft is shown with (its tools, what Try it runs
    by default), and whether it is a fallback. Pure. *revisions* in any order:
    objects with ``status``, ``source_hash``, ``image_hash``, ``finished_at`` and
    ``created_at``.

    The newest succeeded revision of the current (source, image) hashes wins;
    failing that, the newest succeeded revision of any earlier definition
    (``(revision, True)``); with no succeeded revision there is none
    (``(None, False)``)."""
    succeeded = [r for r in revisions if r.status == ServiceRevisionStatus.SUCCEEDED]
    if not succeeded:
        return None, False

    def newest(items: list[Any]) -> Any:
        return max(items, key=lambda r: (r.finished_at or r.created_at, r.created_at))

    of_current = [
        r
        for r in succeeded
        if r.source_hash == current_source_hash and r.image_hash == current_image_hash
    ]
    if of_current:
        return newest(of_current), False
    return newest(succeeded), True


# The columns the active-revision decision and the responses need (never the
# frozen source: up to 256 KiB a row).
_LIGHT_COLUMNS = (
    ServiceRevision.id,
    ServiceRevision.service_id,
    ServiceRevision.number,
    ServiceRevision.source_hash,
    ServiceRevision.image_hash,
    ServiceRevision.runtime,
    ServiceRevision.status,
    ServiceRevision.error,
    ServiceRevision.tools,
    ServiceRevision.hooks,
    ServiceRevision.daemons,
    ServiceRevision.stream,
    ServiceRevision.requested_by,
    ServiceRevision.created_at,
    ServiceRevision.started_at,
    ServiceRevision.finished_at,
    ServiceRevision.published_at,
    ServiceRevision.published_by,
    ServiceRevision.published_automatically,
)


@dataclass(frozen=True)
class RevisionState:
    """A service's revisions as its response reports them: the draft (and
    whether it is a fallback), the newest revision of any status, and the
    published one."""

    draft: Any | None = None
    using_previous: bool = False
    latest: Any | None = None
    published: Any | None = None


async def revision_states(
    db: AsyncSession, services: Sequence[Service]
) -> dict[UUID, RevisionState]:
    """Each service's draft, latest and published revision - one query. The
    rows are light (no source)."""
    if not services:
        return {}
    result = await db.execute(
        select(*_LIGHT_COLUMNS)
        .where(ServiceRevision.service_id.in_([s.id for s in services]))
        .order_by(ServiceRevision.created_at.desc())
    )
    by_service: dict[UUID, list[Any]] = {s.id: [] for s in services}
    for row in result.all():
        by_service[row.service_id].append(row)
    states = {}
    for service in services:
        rows = by_service[service.id]
        draft, previous = select_draft_revision(*current_hashes(service), rows)
        states[service.id] = RevisionState(
            draft=draft,
            using_previous=previous,
            latest=rows[0] if rows else None,
            published=select_published_revision(service.published_revision_id, rows),
        )
    return states


async def list_revision_rows(db: AsyncSession, service_id: UUID) -> list[Any]:
    """The service's revisions, newest first (highest version number first), as
    light rows (no source)."""
    result = await db.execute(
        select(*_LIGHT_COLUMNS)
        .where(ServiceRevision.service_id == service_id)
        .order_by(ServiceRevision.number.desc())
    )
    return list(result.all())


async def published_tools(db: AsyncSession, service_id: UUID) -> list[Any] | None:
    """The tools of the service's PUBLISHED revision (``[]`` when nothing is
    published); None when there is no such service. What
    ``resolve_server_manifest`` synthesises a service's manifest from - the
    tools personas can attach and employees call."""
    service = await db.get(Service, service_id)
    if service is None:
        return None
    state = (await revision_states(db, [service]))[service_id]
    if state.published is None or not isinstance(state.published.tools, list):
        return []
    if service.runtime != ServiceRuntime.STDIO_MCP:
        return state.published.tools
    # A stdio MCP service: the published version's tools that are
    # switched on, with the admin's live classification overrides applied. The manifest,
    # persona attachment, the access chokepoint and the ask-before-tool rule all read
    # the tools here, so they see the effective values.
    from backend.services import service_tool_settings  # lazy: it imports this module

    settings = await service_tool_settings.load(db, service_id)
    return offered(apply_settings(state.published.tools, settings))


async def queue_revision(
    db: AsyncSession, service: Service, requested_by: UUID | None
) -> ServiceRevision:
    """Queue a revision of *service*'s current source and image in the
    CALLER's transaction (a save queues it atomically with the save), or
    return the open one for that pair. Does not commit."""
    source_hash_, image_hash = current_hashes(service)
    # Insert-or-get; the open revision the insert collided with can finish
    # between the two statements, then the next insert succeeds.
    for _ in range(_QUEUE_ATTEMPTS):
        await db.execute(
            insert(ServiceRevision)
            .values(
                service_id=service.id,
                source=service.source,
                daemons=service.daemons,
                stream=stream_json(service.stream),
                files=list(service.files or []),
                helper_files=list(service.helper_files or []),
                settings=service.settings,
                source_hash=source_hash_,
                image_hash=image_hash,
                runtime=service.runtime,
                status=ServiceRevisionStatus.QUEUED,
                requested_by=requested_by,
            )
            .on_conflict_do_nothing(
                index_elements=["service_id", "source_hash", "image_hash"],
                # Literal, as the partial index spells it: Postgres matches the
                # predicate textually, and a bound parameter never matches.
                index_where=text(_OPEN_PREDICATE),
            )
        )
        result = await db.execute(
            select(ServiceRevision).where(
                ServiceRevision.service_id == service.id,
                ServiceRevision.source_hash == source_hash_,
                ServiceRevision.image_hash == image_hash,
                ServiceRevision.status.in_(list(_OPEN)),
            )
        )
        revision = result.scalar_one_or_none()
        if revision is not None:
            await prune_revisions(db, service)
            return revision
    raise RuntimeError(f"could not queue a revision of service {service.id}")


async def prune_revisions(db: AsyncSession, service: Service) -> int:
    """Keep the newest ``SERVICE_REVISIONS_KEPT`` finished revisions of
    *service*, plus its draft and its published one (they name the tools being
    edited and served); an open revision is never touched. Returns the number
    deleted. Does not commit.

    Locks the service row first (as a publish does) and re-reads which revision
    is published under the lock: a rollback cannot slip between this read and the
    delete. The published FK is NO ACTION, so were it ever to, the delete would
    fail loudly rather than unpublish."""
    locked = (
        await db.execute(
            select(Service)
            .where(Service.id == service.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        return 0
    service = locked
    result = await db.execute(
        select(*_LIGHT_COLUMNS)
        .where(ServiceRevision.service_id == service.id)
        .order_by(ServiceRevision.created_at.desc())
    )
    rows = result.all()
    draft, _ = select_draft_revision(*current_hashes(service), rows)
    keep = {
        r.id for r in (draft, select_published_revision(service.published_revision_id, rows)) if r
    }
    finished = [r for r in rows if r.finished_at is not None]
    doomed = [r.id for r in finished[SERVICE_REVISIONS_KEPT:] if r.id not in keep]
    if doomed:
        await db.execute(delete(ServiceRevision).where(ServiceRevision.id.in_(doomed)))
    return len(doomed)


# --- the orchestrator's side -------------------------------------------------

SUPERSEDED_ERROR = (
    "Superseded: the service's source or image changed before this extraction started."
)
STALE_ERROR = (
    "The orchestrator running this extraction stopped responding (its worker restarted or "
    "died). Extract again."
)


def _now() -> ColumnElement:
    """The DATABASE clock (``clock_timestamp()``: real time, even inside a
    transaction), as for builds and tests: orchestrators on hosts with skewed
    clocks agree on every timestamp and on the stale rule's cutoff."""
    return func.clock_timestamp()


@dataclass(frozen=True)
class ClaimedRevision:
    """A revision this process now extracts: the source frozen at its queueing
    and the image definition of the service it is for (a snapshot taken at the
    claim, which names exactly the revision's image hash - a revision whose
    hashes are no longer the service's is failed as superseded instead).
    ``environment_id`` is the ``mcp_servers`` id the image build job table and
    the runner key an image by (``orchestrator.ImageDefinition``)."""

    id: UUID
    service_id: UUID
    requested_by: UUID | None
    #: When the revision was queued (database clock): a build of its image
    #: hash that failed after this moment is the answer to this revision.
    created_at: datetime
    runtime: str
    source: str
    source_hash: str
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    python_enabled: bool
    node_enabled: bool
    pip_packages: tuple[str, ...]
    npm_packages: tuple[str, ...]
    allow_install_scripts: bool
    service_runtime_version: int
    # The pinned build-time files of the image (part of its hash), in their order.
    files: tuple[dict[str, Any], ...] = ()
    # The revision's helper files (frozen with its code), written beside the entry file in the
    # extraction sandbox. Not part of the image.
    helper_files: tuple[dict[str, Any], ...] = ()
    # A stdio MCP service's program (None for a code service).
    mcp_program: str | None = None
    # The tools the version's definition says stream: checked against the tools read from the code.
    stream_tools: tuple[str, ...] = ()
    # The runner the extraction runs on - the service's current one (its own choice,
    # else the default), read at the claim. None: the implicit dev runner.
    runner_id: UUID | None = None

    @property
    def environment_id(self) -> UUID:
        return self.service_id


async def claim_next_revision() -> ClaimedRevision | None:
    """Claim the oldest queued revision (``FOR UPDATE SKIP LOCKED``, so N
    orchestrators share the queue), mark it running and snapshot the image
    definition. A revision whose (source hash, image hash) is no longer the
    service's current pair is failed as superseded and skipped. None when
    nothing is queued."""
    while True:
        async with session() as db:
            result = await db.execute(
                select(ServiceRevision)
                .where(ServiceRevision.status == ServiceRevisionStatus.QUEUED)
                .order_by(ServiceRevision.created_at, ServiceRevision.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            revision = result.scalar_one_or_none()
            if revision is None:
                return None
            service = await db.get(Service, revision.service_id)
            now = _now()
            if revision.rebuild_of is not None:
                # A rebuild of the PUBLISHED revision on a new shim: it runs from that
                # revision's frozen build definition (its own packages), not the
                # service's current one, and only while it is still the published one.
                build = await _latest_build(db, revision.service_id, revision.image_hash)
                if (
                    service is None
                    or build is None
                    or service.published_revision_id != revision.rebuild_of
                ):
                    revision.status = ServiceRevisionStatus.FAILED
                    revision.error = SUPERSEDED_ERROR
                    revision.started_at = now
                    revision.finished_at = now
                    await db.commit()
                    continue
                revision.status = ServiceRevisionStatus.RUNNING
                revision.started_at = now
                revision.heartbeat_at = now
                claimed = ClaimedRevision(
                    id=revision.id,
                    service_id=service.id,
                    requested_by=None,
                    created_at=revision.created_at,
                    runtime=revision.runtime,
                    source=revision.source,
                    helper_files=tuple(revision.helper_files or ()),
                    source_hash=revision.source_hash,
                    image_hash=revision.image_hash,
                    base_image=build.base_image,
                    packages=tuple(build.packages or ()),
                    python_enabled=build.python_enabled,
                    node_enabled=build.node_enabled,
                    pip_packages=tuple(build.pip_packages or ()),
                    npm_packages=tuple(build.npm_packages or ()),
                    allow_install_scripts=build.allow_install_scripts,
                    files=tuple(build.files or ()),
                    service_runtime_version=build.service_runtime_version
                    or SERVICE_RUNTIME_VERSION,
                    mcp_program=build.mcp_program,
                    stream_tools=tuple(stream_tool_names(revision.stream)),
                    runner_id=await sandbox_runners.effective_runner_id(db, service.runner_id),
                )
                await db.commit()
                return claimed
            if service is None or current_hashes(service) != (
                revision.source_hash,
                revision.image_hash,
            ):
                revision.status = ServiceRevisionStatus.FAILED
                revision.error = SUPERSEDED_ERROR
                revision.started_at = now
                revision.finished_at = now
                await db.commit()
                continue
            revision.status = ServiceRevisionStatus.RUNNING
            revision.started_at = now
            revision.heartbeat_at = now
            claimed = ClaimedRevision(
                id=revision.id,
                service_id=service.id,
                requested_by=revision.requested_by,
                created_at=revision.created_at,
                runtime=revision.runtime,
                source=revision.source,
                helper_files=tuple(revision.helper_files or ()),
                source_hash=revision.source_hash,
                image_hash=revision.image_hash,
                base_image=service.base_image,
                packages=tuple(service.packages or ()),
                python_enabled=service.python_enabled,
                node_enabled=service.node_enabled,
                pip_packages=tuple(service.pip_packages or ()),
                npm_packages=tuple(service.npm_packages or ()),
                allow_install_scripts=service.allow_install_scripts,
                files=tuple(service.files or ()),
                service_runtime_version=service.service_runtime_version,
                mcp_program=service.mcp_program,
                stream_tools=tuple(stream_tool_names(revision.stream)),
                runner_id=await sandbox_runners.effective_runner_id(db, service.runner_id),
            )
            await db.commit()
            return claimed


async def heartbeat_revision(revision_id: UUID) -> None:
    async with session() as db:
        await db.execute(
            update(ServiceRevision)
            .where(
                ServiceRevision.id == revision_id,
                ServiceRevision.status == ServiceRevisionStatus.RUNNING,
            )
            .values(heartbeat_at=_now())
        )
        await db.commit()


def _same_tools(a: Any, b: Any) -> bool:
    """Whether two stored tool lists are identical (names, schemas, read_only,
    destructive, descriptions), whatever their order."""
    if not isinstance(a, list) or not isinstance(b, list):
        return False
    try:
        return sorted(a, key=lambda t: t["name"]) == sorted(b, key=lambda t: t["name"])
    except (KeyError, TypeError):
        return False


async def _latest_build(
    db: AsyncSession, service_id: UUID, image_hash: str
) -> EnvironmentBuild | None:
    """The newest build of this service's image *image_hash*: the frozen
    definition that image was (or is being) built from."""
    return (
        await db.execute(
            select(EnvironmentBuild)
            .where(
                EnvironmentBuild.environment_id == service_id,
                EnvironmentBuild.image_hash == image_hash,
            )
            .order_by(EnvironmentBuild.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def image_runtime_version(db: AsyncSession, service_id: UUID, image_hash: str) -> int | None:
    """The shim version the image *image_hash* of this service was built with
    (``environment_builds.service_runtime_version``), None when no build of it is recorded:
    what says whether the image can stream a live view (``SERVICE_STREAM_MIN_RUNTIME_VERSION``)."""
    build = await _latest_build(db, service_id, image_hash)
    return build.service_runtime_version if build is not None else None


_DEFINITION_FIELDS = (
    "base_image",
    "packages",
    "python_enabled",
    "node_enabled",
    "pip_packages",
    "npm_packages",
    "allow_install_scripts",
    "files",
    "mcp_program",
)


def _same_definition(a: EnvironmentBuild, b: EnvironmentBuild) -> bool:
    """Two frozen build definitions equal in everything but the shim's version."""
    return all(
        # The files keep their order (a later one may nest in an earlier one): never sorted.
        sorted(getattr(a, f)) == sorted(getattr(b, f))
        if isinstance(getattr(a, f), list) and f != "files"
        else getattr(a, f) == getattr(b, f)
        for f in _DEFINITION_FIELDS
    )


async def _auto_publish_image_update(db: AsyncSession, revision_id: UUID) -> dict[str, Any] | None:
    """Publish a just-succeeded REBUILD of the published revision by itself
    (decisions 2026-10-31): the reconcile queued it
    (``rebuild_of``) to carry the published revision's own frozen definition onto
    a new shim, so nothing an employee sees changes - when it still stands in for
    the published revision, has its source hash, a frozen build definition equal
    in everything but the shim's version, and IDENTICAL extracted tools. An
    ordinary revision - the draft, with whatever packages the admin has pending -
    is never published here. Runs in the caller's transaction under the service
    row lock; returns the audit payload (written after the commit) or None."""
    # populate_existing: the status was just set by a bulk UPDATE.
    revision = await db.get(ServiceRevision, revision_id, populate_existing=True)
    if (
        revision is None
        or revision.status != ServiceRevisionStatus.SUCCEEDED
        or revision.rebuild_of is None
    ):
        return None
    service = (
        await db.execute(select(Service).where(Service.id == revision.service_id).with_for_update())
    ).scalar_one_or_none()
    if service is None or service.published_revision_id != revision.rebuild_of:
        return None
    published = await db.get(ServiceRevision, service.published_revision_id, populate_existing=True)
    if (
        published is None
        or published.status != ServiceRevisionStatus.SUCCEEDED
        or published.source_hash != revision.source_hash
        or published.runtime != revision.runtime
        or published.image_hash == revision.image_hash
        or published.number > revision.number
        or not _same_tools(published.tools, revision.tools)
        or sorted(published.hooks or []) != sorted(revision.hooks or [])
    ):
        return None
    before = await _latest_build(db, service.id, published.image_hash)
    after = await _latest_build(db, service.id, revision.image_hash)
    if before is None or after is None or not _same_definition(before, after):
        return None
    service.published_revision_id = revision.id
    service.published_at = datetime.now(UTC)
    service.published_by = None
    service.updated_at = service.published_at
    revision.published_at = service.published_at
    revision.published_by = None
    revision.published_automatically = True
    names = sorted(t["name"] for t in revision.tools or [] if isinstance(t, dict))
    return {
        "service_id": str(service.id),
        "revision_id": str(revision.id),
        "revision_number": revision.number,
        "source_hash": revision.source_hash,
        "image_hash": revision.image_hash,
        "tools": names,
        "tools_added": [],
        "tools_removed": [],
        "first_publish": False,
        "rollback": False,
        "automatic": True,
        "reason": "image_update",
        "previous_revision_id": str(published.id),
        "previous_revision_number": published.number,
        "previous_image_hash": published.image_hash,
    }


async def queue_published_image(db: AsyncSession, service: Service) -> UUID | None:
    """Queue, in the caller's transaction, the build of the PUBLISHED revision's image on the
    runner the service runs on now, when that image is not the current definition's (the
    service moved to another runner, and employees call the published version, whose image is
    not there yet). The build runs from the revision's frozen build definition. Returns the build
    id, or None when nothing is published, the images coincide, or its definition is gone."""
    published = (
        await db.get(ServiceRevision, service.published_revision_id)
        if service.published_revision_id is not None
        else None
    )
    if published is None or published.image_hash == current_hashes(service)[1]:
        return None
    build = await _latest_build(db, service.id, published.image_hash)
    if build is None:
        return None
    frozen = SimpleNamespace(
        id=service.id,
        base_image=build.base_image,
        packages=list(build.packages or []),
        python_enabled=build.python_enabled,
        node_enabled=build.node_enabled,
        pip_packages=list(build.pip_packages or []),
        npm_packages=list(build.npm_packages or []),
        allow_install_scripts=build.allow_install_scripts,
        files=list(build.files or []),
        service_runtime_version=build.service_runtime_version,
        mcp_program=build.mcp_program,
        runner_id=service.runner_id,
    )
    return (await environment_builds.queue_build(db, frozen, None)).id  # type: ignore[arg-type]


async def _queue_published_rebuild(db: AsyncSession, service: Service) -> UUID | None:
    """Queue the rebuild of the PUBLISHED revision's frozen definition under the
    current shim, when its image is not on it yet (the draft's rebuild, which
    carries whatever packages the admin has pending, is the caller's other
    job). The service row is locked by the caller."""
    if service.published_revision_id is None:
        return None
    published = await db.get(ServiceRevision, service.published_revision_id)
    if published is None or published.status != ServiceRevisionStatus.SUCCEEDED:
        return None
    build = await _latest_build(db, service.id, published.image_hash)
    if build is None:
        server = await db.get(McpServer, service.id)
        logger.warning(
            "service %s (%s): its published version's build definition is gone, so it cannot be "
            "rebuilt on the new shim; an admin must re-extract and publish it",
            service.id,
            server.display_name if server is not None else "?",
        )
        return None
    frozen = SimpleNamespace(
        id=service.id,
        base_image=build.base_image,
        packages=list(build.packages or []),
        python_enabled=build.python_enabled,
        node_enabled=build.node_enabled,
        pip_packages=list(build.pip_packages or []),
        npm_packages=list(build.npm_packages or []),
        allow_install_scripts=build.allow_install_scripts,
        files=list(build.files or []),
        service_runtime_version=SERVICE_RUNTIME_VERSION,
        mcp_program=build.mcp_program,
        runner_id=service.runner_id,
    )
    new_hash = definition_image_hash(frozen)
    if new_hash == published.image_hash:
        return None
    existing = await db.execute(
        select(ServiceRevision.id)
        .where(
            ServiceRevision.service_id == service.id,
            ServiceRevision.source_hash == published.source_hash,
            ServiceRevision.image_hash == new_hash,
        )
        .limit(1)
    )
    if existing.first() is not None:
        return None
    await environment_builds.queue_build(db, frozen, None)  # type: ignore[arg-type]
    rebuild = ServiceRevision(
        service_id=service.id,
        source=published.source,
        daemons=published.daemons,
        stream=published.stream,
        files=list(published.files or []),
        helper_files=list(published.helper_files or []),
        source_hash=published.source_hash,
        image_hash=new_hash,
        runtime=published.runtime,
        status=ServiceRevisionStatus.QUEUED,
        requested_by=None,
        rebuild_of=published.id,
    )
    db.add(rebuild)
    await db.flush()
    return rebuild.id


async def finish_revision(
    revision_id: UUID,
    *,
    tools: list[dict[str, Any]] | None,
    error: str | None,
    hooks: list[str] | None = None,
) -> bool:
    """Record a running revision's outcome, once: ``succeeded`` with *tools*
    (and the *hooks* the service declares, none when omitted)
    when *error* is None (and *tools* given), else ``failed`` with *error*.
    False when it is no longer running (the stale rule failed it meanwhile, or
    its service was deleted): nothing changes. Prunes the service's log."""
    succeeded = error is None and tools is not None
    async with session() as db:
        # The service row first, as every save locks it: updating the revision row
        # before taking it (the prune does) is the opposite order, and could deadlock.
        owner = (
            await db.execute(
                select(ServiceRevision.service_id).where(ServiceRevision.id == revision_id)
            )
        ).scalar_one_or_none()
        if owner is None:
            return False
        await db.execute(select(Service.id).where(Service.id == owner).with_for_update())
        result = await db.execute(
            update(ServiceRevision)
            .where(
                ServiceRevision.id == revision_id,
                ServiceRevision.status == ServiceRevisionStatus.RUNNING,
            )
            .values(
                status=(
                    ServiceRevisionStatus.SUCCEEDED if succeeded else ServiceRevisionStatus.FAILED
                ),
                tools=tools if succeeded else None,
                hooks=list(hooks or []) if succeeded else [],
                error=None if succeeded else error,
                finished_at=_now(),
            )
            .returning(ServiceRevision.service_id)
        )
        service_id = result.scalar_one_or_none()
        automatic = None
        if service_id is not None:
            automatic = await _auto_publish_image_update(db, revision_id) if succeeded else None
            service = await db.get(Service, service_id)
            if service is not None:
                await prune_revisions(db, service)
        await db.commit()
        if automatic is not None:
            # A system row: no admin behind it (migration 0176's CHECK ties a NULL
            # admin to ``automatic``).
            write_admin_action(
                admin_user_id=None,
                action_type=AdminActionType.SERVICE_PUBLISHED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload=automatic,
                tables_written=["services"],
            )
        return service_id is not None


async def store_read_tools(
    revision_id: UUID, service_id: UUID, tools: list[dict[str, Any]]
) -> Literal["stored", "published", "missing"]:
    """Record the tools an admin read with their own credential ("Read tools as me") as this
    finished revision's: it becomes ``succeeded`` with them and no error. The one place a finished
    revision changes besides publishing - the extraction that placeholders could not complete is
    finished by a person's real credential.

    ``published``: the revision is the one employees call (checked UNDER the service row
    lock, so a publish racing the read is seen): its tools change only through a new version
    and a publish, never here. ``missing``: not this service's, or still open. Nothing
    changes in either case."""
    async with session() as db:
        service = (
            await db.execute(select(Service).where(Service.id == service_id).with_for_update())
        ).scalar_one_or_none()
        if service is None:
            return "missing"
        if service.published_revision_id == revision_id:
            return "published"
        result = await db.execute(
            update(ServiceRevision)
            .where(
                ServiceRevision.id == revision_id,
                ServiceRevision.service_id == service_id,
                ServiceRevision.status.in_(
                    [ServiceRevisionStatus.FAILED, ServiceRevisionStatus.SUCCEEDED]
                ),
            )
            .values(status=ServiceRevisionStatus.SUCCEEDED, tools=tools, error=None)
            .returning(ServiceRevision.id)
        )
        stored = result.scalar_one_or_none() is not None
        if stored:
            await prune_revisions(db, service)
        await db.commit()
        return "stored" if stored else "missing"


async def fail_stale_revisions() -> list[UUID]:
    """Fail every running revision whose heartbeat is older than
    ``ORCHESTRATOR_JOB_STALE_SECONDS``. Its throwaway sandbox, if one was left,
    goes with the runner's lease sweep (a short idle TTL)."""
    now = _now()
    cutoff = _now() - timedelta(seconds=ORCHESTRATOR_JOB_STALE_SECONDS)
    async with session() as db:
        result = await db.execute(
            update(ServiceRevision)
            .where(
                ServiceRevision.status == ServiceRevisionStatus.RUNNING,
                ServiceRevision.heartbeat_at < cutoff,
            )
            .values(status=ServiceRevisionStatus.FAILED, error=STALE_ERROR, finished_at=now)
            .returning(ServiceRevision.id)
        )
        ids = list(result.scalars().all())
        await db.commit()
        return ids


async def reconcile_revisions() -> list[UUID]:
    """Queue a revision for every service that has NONE, of any status, for
    its current (source hash, image hash) - which heals an image-hash-only
    change (a shim bump) and any revision lost some other way. It never loops:
    a failed revision of the pair counts as existing (an admin re-extracts
    explicitly). A service being saved right now (its row locked) is skipped -
    the save queues its own. Returns the queued revisions' ids."""
    queued: list[UUID] = []
    async with session() as db:
        service_ids = list((await db.execute(select(Service.id))).scalars().all())
    for service_id in service_ids:
        async with session() as db:
            service = (
                await db.execute(
                    select(Service)
                    .where(Service.id == service_id)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if service is None:
                continue
            # The published revision first: when nothing is pending, its rebuild IS the
            # current pair and must carry ``rebuild_of``.
            rebuilt = await _queue_published_rebuild(db, service)
            if rebuilt is not None:
                queued.append(rebuilt)
            source_hash_, image_hash = current_hashes(service)
            existing = await db.execute(
                select(ServiceRevision.id)
                .where(
                    ServiceRevision.service_id == service_id,
                    ServiceRevision.source_hash == source_hash_,
                    ServiceRevision.image_hash == image_hash,
                )
                .limit(1)
            )
            if existing.first() is not None:
                await db.commit()
                continue
            revision = await queue_revision(db, service, None)
            await db.commit()
            queued.append(revision.id)
    return queued
