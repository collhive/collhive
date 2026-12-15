"""A service's persistent data folder, the backend half: what the runners report, what is removed,
and what an admin may do with it.

The runner measures each of its service-data volumes and locks a full one read-only (see
``backend.sandbox_runner.service_data``); it has no database, so the backend PULLS. The
**reconcile** (``reconcile_all``, run by the housekeeping loop every
``SERVICE_DATA_RECONCILE_INTERVAL_SECONDS``) asks each runner for ``GET /service-data`` and:

- stores, per service whose runner it is, the latest ``storage_volume_exists`` /
  ``storage_used_bytes`` / ``storage_locked`` / ``storage_measured_at`` (migration 0204). A service
  the runner has no volume for is stored as "no volume, heard just now".
- tells the runner a new limit by recycling: the limit rides on the sandbox's label (set at
  create), so a service whose running sandbox reports another ``limit_mb`` than ``size_mb`` has
  its containers ended and removed; the next call creates one with the new limit (and, when the
  size was raised past the usage, mounts the folder read-write again).
- removes **orphans**: a volume of a service this database DELETED (its ``deleted_services``
  tombstone, written in the deletion's transaction). A volume of an id with no tombstone is
  "unknown": warned about and never touched. Never on first sight:
  only after the same volume has been an orphan for ``SERVICE_DATA_ORPHAN_GRACE_SECONDS``
  (kept in this process's memory, so a restart starts the clock again, the safe direction), and
  the database is asked again right before ``DELETE /service-data/{id}``. A volume whose id is
  not a UUID is never touched. A volume a sandbox still mounts is refused by Docker (409) and
  tried again at the next run.

The **move guard** (``move_refusal``): a service's data lives on its runner's disk and is never
copied, so a service whose runner changes while it holds data would silently start empty.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select, update

from backend.constants import SERVICE_DATA_ORPHAN_GRACE_SECONDS
from backend.db.constants import ServiceContainerEndReason
from backend.db.models.services import DeletedService, Service
from backend.sandbox_runner.client import SandboxRunnerError
from backend.sandbox_runner.schemas import ServiceDataList
from backend.services import sandbox_runners, service_containers
from backend.services._session import session

logger = logging.getLogger(__name__)

MIB = 1024 * 1024

# (runner, service id) -> when this process first saw the volume without a service.
_orphans_first_seen: dict[tuple[UUID | None, str], float] = {}


def move_refusal(
    *,
    storage_enabled: bool,
    volume_exists: bool,
    used_bytes: int | None,
    measured_at: datetime | None,
) -> str | None:
    """Why a service may not move to another runner now, or None. Data on the old runner is not
    copied, so the move is refused while there is any: a folder that holds bytes, one whose
    usage is unknown (listed but not measured), or storage turned on that no listing has covered
    yet (unknown). An empty folder does not block (it is removed from the old runner). Turning
    storage off keeps the volume, so the rule looks at the volume, not at the switch."""
    if measured_at is None:
        if storage_enabled:
            return "its stored data has not been measured yet; try again in a few minutes"
        return None
    if volume_exists and (used_bytes is None or used_bytes > 0):
        return "it still has stored data on its current runner; delete its stored data first"
    return None


def move_refusal_for(service: Service) -> str | None:
    return move_refusal(
        storage_enabled=service.storage_enabled,
        volume_exists=service.storage_volume_exists,
        used_bytes=service.storage_used_bytes,
        measured_at=service.storage_measured_at,
    )


def storage_events(
    *, was_enabled: bool, was_size_mb: int, enabled: bool, size_mb: int
) -> list[tuple[str, dict]]:
    """The audit events of a save: ``storage_enabled``, ``storage_disabled``,
    ``storage_size_changed``, each with what it was and is. The size counts as changed only while
    storage is on or being turned on (it is kept, but unused, while off)."""
    events: list[tuple[str, dict]] = []
    if enabled != was_enabled:
        events.append(("storage_enabled" if enabled else "storage_disabled", {"size_mb": size_mb}))
    if size_mb != was_size_mb:
        events.append(("storage_size_changed", {"from_mb": was_size_mb, "to_mb": size_mb}))
    return events


async def _effective_services(db, runner_id: UUID | None) -> list[Service]:
    """The services whose runner, resolved, is *runner_id*."""
    default = await sandbox_runners.default_runner_id(db)
    # A service with no runner of its own follows the default (None: the implicit dev runner,
    # while no runner row exists).
    follows_default = Service.runner_id.is_(None) if default == runner_id else None
    own = None if runner_id is None else Service.runner_id == runner_id
    conditions = [c for c in (own, follows_default) if c is not None]
    if not conditions:
        return []
    condition = or_(*conditions)
    return list((await db.execute(select(Service).where(condition))).scalars().all())


async def reconcile_runner(
    runner_id: UUID | None, *, clock: Callable[[], float] = time.monotonic
) -> None:
    """One runner's listing, stored and acted on (see the module docstring). A runner that
    cannot be reached, or predates the listing, is skipped (the stored numbers stay, with the
    time they were measured)."""
    try:
        client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
        listing: ServiceDataList = await client.list_service_data()
    except SandboxRunnerError as exc:
        logger.info("service data: runner %s not listed (%s)", runner_id, exc)
        return
    volumes = {v.service_id: v for v in listing.volumes}
    now = datetime.now(UTC)
    recycle: list[UUID] = []
    async with session() as db:
        services = await _effective_services(db, runner_id)
        for service in services:
            volume = volumes.get(str(service.id))
            used = volume.used_bytes if volume is not None else None
            limit_mb = volume.limit_mb if volume is not None else None
            # A running sandbox's own mode is what calls get; with none, the runner only knows
            # the limit it last remembered (maybe the size before the admin raised it), so it is
            # judged again against the service's size now.
            if volume is not None and volume.mounted:
                locked = bool(volume.locked)
            else:
                locked = bool(
                    volume is not None and used is not None and used > service.storage_size_mb * MIB
                )
            if volume is not None and runner_id is not None:
                service.storage_volume_runner_id = runner_id
            service.storage_volume_exists = volume is not None
            service.storage_used_bytes = used
            service.storage_locked = locked
            service.storage_measured_at = now
            if (
                volume is not None
                and service.storage_enabled
                and limit_mb is not None
                and limit_mb != service.storage_size_mb
            ):
                recycle.append(service.id)
        known = set(
            (
                await db.execute(
                    select(Service.id).where(
                        Service.id.in_(
                            [u for u in map(_uuid, volumes) if u is not None] or [UUID(int=0)]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
    for service_id in recycle:
        ended = await service_containers.end_service_containers(
            service_id, ServiceContainerEndReason.REPLACED
        )
        if ended:
            logger.info(
                "service %s: its size limit changed; its sandbox is recycled to learn it",
                service_id,
            )
            await service_containers.remove_sandboxes(ended)
    await _remove_orphans(runner_id, volumes, known, clock)


def _uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


async def _remove_orphans(runner_id: UUID | None, volumes, known: set[UUID], clock) -> None:
    """A volume of a service the database no longer has is removed only with POSITIVE proof that
    this database deleted it (its ``deleted_services`` tombstone), after the grace period and
    after the proof and the absence are checked again. A volume of an id with no tombstone is
    "unknown": logged at WARNING once per reconcile and never touched (a backend pointed at
    another or an empty database must not destroy data it never saw)."""
    gone = {sid for sid in volumes if (u := _uuid(sid)) is not None and u not in known}
    async with session() as db:
        proven = {
            str(i)
            for i in (
                await db.execute(
                    select(DeletedService.service_id).where(
                        DeletedService.service_id.in_([UUID(sid) for sid in gone] or [UUID(int=0)])
                    )
                )
            )
            .scalars()
            .all()
        }
    unknown = sorted(gone - proven)
    for service_id in unknown:
        logger.warning(
            "service data: runner %s has a data volume of service %s, which this database has "
            "never heard of; it is left alone",
            runner_id,
            service_id,
        )
    orphans = gone & proven
    logger.info(
        "service data: runner %s: %d volume(s), %d of deleted services, %d unknown",
        runner_id,
        len(volumes),
        len(orphans),
        len(unknown),
    )
    for key in [k for k in _orphans_first_seen if k[0] == runner_id and k[1] not in orphans]:
        del _orphans_first_seen[key]
    now = clock()
    for service_id in sorted(orphans):
        first = _orphans_first_seen.setdefault((runner_id, service_id), now)
        if now - first < SERVICE_DATA_ORPHAN_GRACE_SECONDS:
            continue
        async with session() as db:
            exists = (
                await db.execute(select(Service.id).where(Service.id == UUID(service_id)))
            ).first()
            tombstone = (
                await db.execute(
                    select(DeletedService.service_id).where(
                        DeletedService.service_id == UUID(service_id)
                    )
                )
            ).first()
        if exists is not None or tombstone is None:
            _orphans_first_seen.pop((runner_id, service_id), None)
            continue
        try:
            client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
            result = await client.remove_service_data(UUID(service_id))
        except SandboxRunnerError as exc:
            logger.warning(
                "service data: orphan volume of %s could not be removed yet (%s)", service_id, exc
            )
            continue
        _orphans_first_seen.pop((runner_id, service_id), None)
        if result.removed:
            logger.info("service data: removed the volume of deleted service %s", service_id)


async def reconcile_all(*, clock: Callable[[], float] = time.monotonic) -> int:
    """Reconcile every runner (``sandbox_runners.sweep_runner_ids``); one failing never stops
    the others. Returns how many runners were visited."""
    runner_ids = await sandbox_runners.sweep_runner_ids()
    for runner_id in runner_ids:
        try:
            await reconcile_runner(runner_id, clock=clock)
        except Exception:
            logger.exception("service data reconcile failed for runner %s", runner_id)
    return len(runner_ids)


async def store_deleted(service_id: UUID) -> None:
    """Record that the service's folder is gone (an admin deleted its data)."""
    async with session() as db:
        await db.execute(
            update(Service)
            .where(Service.id == service_id)
            .values(
                storage_volume_exists=False,
                storage_used_bytes=None,
                storage_locked=False,
                storage_measured_at=datetime.now(UTC),
                storage_volume_runner_id=None,
            )
        )
        await db.commit()
