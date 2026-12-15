"""The ``forget_user`` hook of a service: removing a deleted employee's data from its folder.

CollHive cannot see inside a service's data folder, so it cannot erase a deleted employee's data
itself. A service that keeps data may declare ONE hook (``@forget_user`` in the Python shim,
``forgetUser(...)`` in the Node one; ``backend/service_runtime/README.md``) that CollHive calls
with the employee's id. This module is the durable half:

- ``enqueue_for_deleted_user`` runs in the SAME transaction as the user's deletion
  (``admin_users.delete_user``) and writes one ``service_forget_jobs`` row for every service
  whose PUBLISHED version declares the hook, whatever its storage state (the job waits while
  storage is off and runs once it is on again; Delete stored data drops it). A service
  without the hook (every stdio MCP service, any service published before it declared one)
  gets none: CollHive cannot do anything for it, and the admin's Storage card says so.
- ``run_due`` (the housekeeping loop, ``SERVICE_FORGET_WORKER_INTERVAL_SECONDS``) takes the due
  jobs, calls the hook in a short-lived sandbox of its own (``prepare_hook_call`` /
  ``dispatch_hook_call``: same image, runner and limits as the service, never the employees'
  live container; removed right after the call; the call timeout is
  ``SERVICE_FORGET_HOOK_TIMEOUT_SECONDS``) and, on success, deletes the job and writes ONE
  ``service_user_data_forgotten`` audit row (service id, user id) so the erasure is traceable.
  On failure (a ToolError, a crash, a timeout, a runner that cannot run it now) it records a
  short error and waits ``min(CAP, BASE * 2**(attempts-1))`` seconds. It retries for ever: the
  data must go eventually. A job that has failed ``SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS`` times
  shows on the service's page (``pending_jobs``).
- A job is PARKED, not run and not dropped, while its service has storage switched off (its
  sandbox has no folder, so the hook would "succeed" having removed nothing) or its published
  version no longer declares the hook (the Storage card says so; the jobs run again once a version
  with the hook is published). Parked jobs wait, untouched, until storage is on again,
  the service is deleted (they go with it, ``ON DELETE CASCADE``) or an admin deletes its stored
  data (``drop_for_service``: the data is gone, there is nothing left to forget).
- A folder that is full is read-only for tool calls; a hook call's own sandbox gets it writable
  (``prepare_hook_call``), since deleting data is how a full folder gets room again.

A job fails (and is retried) when the service's runner is no longer the one its volume was last
seen on: the data is still on the old runner, and a hook run on the new one would "succeed" on an
empty folder. A pass takes at most ONE job per service (the others of that service on the next
pass) and runs those of different services in parallel, so a slow or failing service never holds
up the others.

The job is claimed by moving ``next_attempt_at`` a lease ahead in one UPDATE, so no transaction
is open while the runner works and a pass that dies leaves the job to be retried after the lease.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    SERVICE_FORGET_BACKOFF_BASE_SECONDS,
    SERVICE_FORGET_BACKOFF_CAP_SECONDS,
    SERVICE_FORGET_BATCH_SIZE,
    SERVICE_FORGET_CLAIM_LEASE_SECONDS,
    SERVICE_FORGET_ERROR_MAX_CHARS,
    SERVICE_FORGET_HOOK_TIMEOUT_SECONDS,
    SERVICE_FORGET_PARALLELISM,
    SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS,
)
from backend.db.constants import AdminActionStatus, AdminActionType, ServiceRuntime
from backend.db.models.services import Service, ServiceForgetJob, ServiceRevision
from backend.services._session import session
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

HOOK_FORGET_USER = "forget_user"

#: Calls the service's hook for a user id; raises on any failure (the reason is its message).
HookCall = Callable[[UUID, UUID], Awaitable[None]]


class PendingForgets(NamedTuple):
    """What a service's page shows: jobs that keep failing (and the oldest one's last error),
    and jobs parked because the published version no longer declares the hook."""

    count: int
    last_error: str | None
    parked_no_hook: int = 0


def backoff_seconds(attempts: int) -> int:
    """How long a job waits after its *attempts*-th failure: 60 s, 120 s, 240 s ... at most an
    hour."""
    exponent = min(max(attempts, 1) - 1, 30)
    return min(
        SERVICE_FORGET_BACKOFF_CAP_SECONDS, SERVICE_FORGET_BACKOFF_BASE_SECONDS * 2**exponent
    )


def _short(text: str) -> str:
    flat = " ".join(str(text).split())
    limit = SERVICE_FORGET_ERROR_MAX_CHARS
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _declares_hook():
    """SQL condition on ``Service`` joined to its published ``ServiceRevision``."""
    return and_(
        Service.runtime != ServiceRuntime.STDIO_MCP,
        ServiceRevision.hooks.contains([HOOK_FORGET_USER]),
    )


async def enqueue_for_deleted_user(db: AsyncSession, user_id: UUID) -> int:
    """One job per service whose published version declares the hook, whatever its storage state
    (a job waits, parked, while storage is off, and is dropped by Delete stored data; storage
    turned off before a reconcile saw the volume must not lose the deletion). In the caller's
    transaction (does not commit). Returns how many were written."""
    hooked = (
        select(Service.id)
        .join(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
        .where(_declares_hook())
    )
    service_ids = list((await db.execute(hooked)).scalars().all())
    if not service_ids:
        return 0
    await db.execute(
        pg_insert(ServiceForgetJob)
        .values([{"service_id": sid, "user_id": user_id} for sid in service_ids])
        .on_conflict_do_nothing(constraint="uq_service_forget_jobs_service_user")
    )
    return len(service_ids)


async def drop_for_service(db: AsyncSession, service_id: UUID) -> int:
    """Delete a service's jobs, in the caller's transaction: its stored data was deleted, so
    there is nothing left to forget. Returns how many."""
    result = await db.execute(
        delete(ServiceForgetJob).where(ServiceForgetJob.service_id == service_id)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def pending_for_services(
    db: AsyncSession, service_ids: list[UUID]
) -> dict[UUID, PendingForgets]:
    """Per service, the jobs that have failed ``SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS`` times or
    more with the last error of the oldest of them, and the jobs parked for want of the hook in
    the published version. A service with neither is absent."""
    if not service_ids:
        return {}
    rows = (
        await db.execute(
            select(
                ServiceForgetJob.service_id,
                ServiceForgetJob.last_error,
                ServiceForgetJob.created_at,
            )
            .where(
                ServiceForgetJob.service_id.in_(service_ids),
                ServiceForgetJob.attempts >= SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS,
            )
            .order_by(ServiceForgetJob.created_at, ServiceForgetJob.id)
        )
    ).all()
    found: dict[UUID, PendingForgets] = {}
    for service_id, last_error, _created in rows:
        current = found.get(service_id)
        found[service_id] = PendingForgets(
            count=(current.count if current else 0) + 1,
            last_error=current.last_error if current else last_error,
        )
    parked = (
        await db.execute(
            select(ServiceForgetJob.service_id, func.count())
            .join(Service, Service.id == ServiceForgetJob.service_id)
            .outerjoin(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
            .where(
                ServiceForgetJob.service_id.in_(service_ids),
                or_(ServiceRevision.id.is_(None), ~_declares_hook()),
            )
            .group_by(ServiceForgetJob.service_id)
        )
    ).all()
    for service_id, count in parked:
        current = found.get(service_id) or PendingForgets(0, None)
        found[service_id] = current._replace(parked_no_hook=int(count))
    return found


async def _claim_due(now: datetime, limit: int) -> list[tuple[UUID, UUID, UUID, int]]:
    """Take up to *limit* due jobs, at most ONE per service: ``(job, service, user,
    attempts)``. Parked jobs (storage off, or the published version without the hook) are not
    taken. Each taken job is moved a lease ahead in the same statement, so another pass (or a
    restart) does not take it while it runs."""
    async with session() as db:
        ranked = (
            select(
                ServiceForgetJob.id.label("id"),
                func.row_number()
                .over(
                    partition_by=ServiceForgetJob.service_id,
                    order_by=(ServiceForgetJob.next_attempt_at, ServiceForgetJob.created_at),
                )
                .label("rank"),
                ServiceForgetJob.next_attempt_at.label("due"),
            )
            .join(Service, Service.id == ServiceForgetJob.service_id)
            .join(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
            .where(
                ServiceForgetJob.next_attempt_at <= now,
                Service.storage_enabled.is_(True),
                _declares_hook(),
            )
            .subquery()
        )
        first_per_service = (
            select(ranked.c.id).where(ranked.c.rank == 1).order_by(ranked.c.due).limit(limit)
        )
        rows = (
            await db.execute(
                update(ServiceForgetJob)
                .where(
                    ServiceForgetJob.id.in_(first_per_service.scalar_subquery()),
                    ServiceForgetJob.next_attempt_at <= now,
                )
                .values(next_attempt_at=now + timedelta(seconds=SERVICE_FORGET_CLAIM_LEASE_SECONDS))
                .returning(
                    ServiceForgetJob.id,
                    ServiceForgetJob.service_id,
                    ServiceForgetJob.user_id,
                    ServiceForgetJob.attempts,
                )
            )
        ).all()
        await db.commit()
    return [(r.id, r.service_id, r.user_id, r.attempts) for r in rows]


async def _wrong_runner(service_id: UUID) -> str | None:
    """Why the hook must not run now, or None: the service's runner is not the one its data
    volume was last seen on."""
    from backend.services import sandbox_runners

    async with session() as db:
        service = await db.get(Service, service_id)
        if service is None or service.storage_volume_runner_id is None:
            return None
        effective = await sandbox_runners.effective_runner_id(db, service.runner_id)
        if effective == service.storage_volume_runner_id:
            return None
        return (
            "the service now runs on another runner than the one holding its stored data "
            "(the data is not copied): move it back, or delete its stored data"
        )


async def _succeeded(job_id: UUID, service_id: UUID, user_id: UUID, attempts: int) -> None:
    async with session() as db:
        deleted = (
            await db.execute(
                delete(ServiceForgetJob)
                .where(ServiceForgetJob.id == job_id)
                .returning(ServiceForgetJob.id)
            )
        ).first()
        await db.commit()
    if deleted is None:  # dropped meanwhile (its data was deleted, or the service): no row
        return
    write_admin_action(
        admin_user_id=None,
        action_type=AdminActionType.SERVICE_USER_DATA_FORGOTTEN,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "user_id": str(user_id),
            "attempts": attempts + 1,
        },
        tables_written=["service_forget_jobs"],
    )


async def _failed(job_id: UUID, attempts: int, reason: str, now: datetime) -> None:
    attempts += 1
    async with session() as db:
        await db.execute(
            update(ServiceForgetJob)
            .where(ServiceForgetJob.id == job_id)
            .values(
                attempts=attempts,
                last_error=_short(reason),
                next_attempt_at=now + timedelta(seconds=backoff_seconds(attempts)),
            )
        )
        await db.commit()


async def call_hook(service_id: UUID, user_id: UUID) -> None:
    """The real hook call: the service's published version, as for any service call."""
    from dataclasses import replace

    from backend.environments import service_dispatch
    from backend.services.mcp_credentials import ServiceIdentity

    prepared = await service_dispatch.prepare_hook_call(service_id, HOOK_FORGET_USER, user_id)
    prepared = replace(
        prepared,
        info=replace(prepared.info, call_timeout_seconds=SERVICE_FORGET_HOOK_TIMEOUT_SECONDS),
    )
    await service_dispatch.dispatch_hook_call(prepared, ServiceIdentity.deleted_user(user_id))


async def run_due(
    *,
    hook: HookCall | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    limit: int = SERVICE_FORGET_BATCH_SIZE,
) -> int:
    """One pass: call the hook for the due jobs, one per service, the services in parallel
    (at most ``SERVICE_FORGET_PARALLELISM`` calls at once). Returns how many jobs were taken;
    the caller goes on at once while there were any (the next job of a service is for the next
    pass)."""
    call = hook or call_hook
    taken = await _claim_due(now(), limit)
    gate = asyncio.Semaphore(SERVICE_FORGET_PARALLELISM)

    async def one(job_id: UUID, service_id: UUID, user_id: UUID, attempts: int) -> None:
        async with gate:
            try:
                wrong = await _wrong_runner(service_id)
                if wrong is not None:
                    raise RuntimeError(wrong)
                await asyncio.wait_for(
                    call(service_id, user_id), timeout=SERVICE_FORGET_HOOK_TIMEOUT_SECONDS + 60
                )
            except asyncio.CancelledError:
                raise  # the job keeps its lease and is retried after it
            except Exception as exc:  # noqa: BLE001 - any failure is a retry, never the loop's end
                logger.warning(
                    "forget_user of service %s for a deleted employee failed (attempt %d): %s",
                    service_id,
                    attempts + 1,
                    exc,
                )
                await _failed(job_id, attempts, str(exc) or type(exc).__name__, now())
            else:
                await _succeeded(job_id, service_id, user_id, attempts)

    results = await asyncio.gather(*(one(*job) for job in taken), return_exceptions=True)
    for job, result in zip(taken, results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            # A failure of the job's own bookkeeping (a database error): the job keeps its lease
            # and is taken again after it; the pass goes on for the others.
            logger.error("forget_user job %s could not be settled: %r", job[0], result)
    return len(taken)


async def count_jobs(service_id: UUID) -> int:
    """How many jobs a service has, failing or not (tests, diagnostics)."""
    async with session() as db:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(ServiceForgetJob)
                    .where(ServiceForgetJob.service_id == service_id)
                )
            ).scalar_one()
        )
