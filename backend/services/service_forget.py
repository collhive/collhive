"""The ``forget_user`` hook of a service: removing a deleted employee's data from its folder.

CollHive cannot see inside a service's data folder, so it cannot erase a deleted employee's data
itself. A service that keeps data may declare ONE hook (``@forget_user`` in the Python shim,
``forgetUser(...)`` in the Node one; ``backend/service_runtime/README.md``) that CollHive calls
with the employee's id. This module is the durable half:

- ``enqueue_for_deleted_user`` runs in the SAME transaction as the user's deletion
  (``admin_users.delete_user``) and writes one ``service_forget_jobs`` row for every service
  that has storage turned on and whose PUBLISHED version declares the hook. A service without
  the hook (every stdio MCP service, any service published before it declared one) gets none:
  CollHive cannot do anything for it, and the admin's Storage card says so.
- ``run_due`` (the housekeeping loop, ``SERVICE_FORGET_WORKER_INTERVAL_SECONDS``) takes the due
  jobs, calls the hook through the ordinary service call path (``prepare_hook_call`` /
  ``dispatch_service_tool``: same sandbox, runner, uid pool and limits; the call timeout is
  ``SERVICE_FORGET_HOOK_TIMEOUT_SECONDS``) and, on success, deletes the job and writes ONE
  ``service_user_data_forgotten`` audit row (service id, user id) so the erasure is traceable.
  On failure (a ToolError, a crash, a timeout, a runner that cannot run it now) it records a
  short error and waits ``min(CAP, BASE * 2**(attempts-1))`` seconds. It retries for ever: the
  data must go eventually. A job that has failed ``SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS`` times
  shows on the service's page (``pending_jobs``).
- A service whose storage is switched off is skipped (its sandbox has no folder, so the hook
  would "succeed" having removed nothing): its jobs wait, untouched, until storage is on again,
  the service is deleted (they go with it, ``ON DELETE CASCADE``) or an admin deletes its stored
  data (``drop_for_service``: the data is gone, there is nothing left to forget).
- A folder that is full is read-only for tool calls; a hook call gets it writable
  (``prepare_hook_call``), since deleting data is how a full folder gets room again.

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

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    SERVICE_FORGET_BACKOFF_BASE_SECONDS,
    SERVICE_FORGET_BACKOFF_CAP_SECONDS,
    SERVICE_FORGET_BATCH_SIZE,
    SERVICE_FORGET_CLAIM_LEASE_SECONDS,
    SERVICE_FORGET_ERROR_MAX_CHARS,
    SERVICE_FORGET_HOOK_TIMEOUT_SECONDS,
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
    """What a service's page shows: jobs that keep failing, and the oldest one's last error."""

    count: int
    last_error: str | None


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


async def enqueue_for_deleted_user(db: AsyncSession, user_id: UUID) -> int:
    """One job per storage-enabled service whose published version declares the hook, in the
    caller's transaction (does not commit). Returns how many were written."""
    hooked = (
        select(Service.id)
        .join(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
        .where(
            Service.storage_enabled.is_(True),
            Service.runtime != ServiceRuntime.STDIO_MCP,
            ServiceRevision.hooks.contains([HOOK_FORGET_USER]),
        )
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
    more and the last error of the oldest of them. A service with none is absent."""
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
    return found


async def _claim_due(now: datetime, limit: int) -> list[tuple[UUID, UUID, UUID, int]]:
    """Take up to *limit* due jobs of services with storage on: ``(job, service, user,
    attempts)``. Each is moved a lease ahead in the same statement, so another pass (or a
    restart) does not take it while it runs."""
    async with session() as db:
        due = (
            select(ServiceForgetJob.id)
            .join(Service, Service.id == ServiceForgetJob.service_id)
            .where(ServiceForgetJob.next_attempt_at <= now, Service.storage_enabled.is_(True))
            .order_by(ServiceForgetJob.next_attempt_at, ServiceForgetJob.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = (
            await db.execute(
                update(ServiceForgetJob)
                .where(ServiceForgetJob.id.in_(due.scalar_subquery()))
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
    await service_dispatch.dispatch_service_tool(
        prepared,
        ServiceIdentity.deleted_user(user_id),
        audit_event_id=None,
        seq_ref=[0],
        deliver_files=False,
    )


async def run_due(
    *,
    hook: HookCall | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    limit: int = SERVICE_FORGET_BATCH_SIZE,
) -> int:
    """One pass: call the hook for every due job (sequentially, so a bulk deletion does not
    start hundreds of calls at once). Returns how many jobs were taken; the caller goes on at
    once when that is *limit*."""
    call = hook or call_hook
    taken = await _claim_due(now(), limit)
    for job_id, service_id, user_id, attempts in taken:
        try:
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
