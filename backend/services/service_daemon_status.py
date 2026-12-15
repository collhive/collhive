"""What an admin sees of a service's daemons, and the restart they can ask for.

The published version's daemons are merged with their live state, read from the runner the
service's live container is on (``list_daemons``), and with what CollHive gave up on
(``service_daemon_state``). The runner being down is a partial answer (the declared daemons, their
state ``unknown`` and the reason), never an error. A daemon's output is scrubbed of the service's
secrets like a call's stderr tail. A restart forgets what was given up on and ends the service's
live containers, so the next call starts a fresh one with every daemon.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from backend.constants import SERVICE_DAEMON_LOG_BUFFER_BYTES, SERVICE_DAEMON_STATUS_LOG_CHARS
from backend.db.constants import AdminActionStatus, AdminActionType, ServiceContainerEndReason
from backend.db.models.services import Service, ServiceRevision
from backend.environments.service_scrub import scrub_forms, scrub_text
from backend.sandbox_runner.client import (
    SandboxGoneClientError,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
)
from backend.sandbox_runner.schemas import DaemonInfo
from backend.schemas.service_daemons import ServiceDaemonDefinition
from backend.schemas.tool_services import ServiceDaemonsResponse, ServiceDaemonStatus
from backend.services import (
    sandbox_runners,
    service_containers,
    service_daemon_state,
    service_secrets,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)


def _definitions(stored: object) -> list[ServiceDaemonDefinition]:
    return [ServiceDaemonDefinition.model_validate(d) for d in stored or []]  # type: ignore[attr-defined]


def _clean_log(log: str, secrets: list[str]) -> str:
    """The end of a daemon's output, scrubbed. The runner keeps the last
    ``SERVICE_DAEMON_LOG_BUFFER_BYTES`` bytes, so a full buffer starts mid-line: that partial line
    is dropped, so scrubbing never misses a secret cut in two."""
    if len(log.encode()) >= SERVICE_DAEMON_LOG_BUFFER_BYTES - 4:
        log = log.partition("\n")[2]
    return scrub_text(log, secrets)[-SERVICE_DAEMON_STATUS_LOG_CHARS:]


async def _live(
    service_id: UUID, revision_id: UUID
) -> tuple[bool, dict[str, DaemonInfo], str | None]:
    """``(a container of the version is live, its daemons by name, why they could not be read)``."""
    live = [
        c
        for c in await service_containers.list_live_containers(service_id)
        if c.row.revision_id == revision_id and c.row.sandbox_id
    ]
    if not live:
        return False, {}, None
    row = live[0].row  # the newest
    assert row.sandbox_id is not None
    try:
        client = await sandbox_runners.client_for_recorded(row.runner_id, allow_disabled=True)
        listed = await client.list_daemons(row.sandbox_id)
    except SandboxGoneClientError:
        return False, {}, None
    except SandboxRunnerNotConfiguredError:
        return True, {}, "No sandbox runner is configured, so the daemons' state cannot be read."
    except SandboxRunnerError as exc:
        logger.warning("could not read the daemons of service %s: %s", service_id, exc)
        return (
            True,
            {},
            f"The sandbox runner could not be reached, so the live state is unknown ({exc}).",
        )
    return True, {d.name: d for d in listed}, None


async def daemons_status(service_id: UUID) -> ServiceDaemonsResponse | None:
    """The status, or None for an unknown service."""
    async with session() as db:
        service = (
            await db.execute(select(Service).where(Service.id == service_id))
        ).scalar_one_or_none()
        if service is None:
            return None
        published = (
            await db.get(ServiceRevision, service.published_revision_id)
            if service.published_revision_id is not None
            else None
        )
    declared = _definitions(published.daemons) if published is not None else []
    draft = _definitions(service.daemons)
    draft_differs = [d.model_dump(mode="json") for d in draft] != [
        d.model_dump(mode="json") for d in declared
    ]
    response = ServiceDaemonsResponse(
        service_id=service_id,
        revision_number=published.number if published is not None else None,
        draft_daemons=draft if draft and draft_differs else None,
    )
    if published is None or not declared:
        return response
    running, live, error = await _live(service_id, published.id)
    now = datetime.now(UTC)
    marks = await service_daemon_state.failed_marks(service_id, published.id, now)
    secrets = scrub_forms((await service_secrets.load_values(service_id)).values())
    response.container_running = running
    response.live_error = error
    for definition in declared:
        info = live.get(definition.name)
        if info is not None:
            state, restarts, exit_code, log = (
                info.state,
                info.restart_count,
                info.last_exit_code,
                _clean_log(info.log_tail, secrets),
            )
        else:
            state = "unknown" if error else "not_running"
            restarts, exit_code, log = 0, None, ""
        response.daemons.append(
            ServiceDaemonStatus(
                definition=definition,
                state=state,
                restart_count=restarts,
                last_exit_code=exit_code,
                log_tail=log,
                failed=definition.name in marks,
                failed_until=marks.get(definition.name),
            )
        )
    return response


async def restart_daemons(actor: Actor, service_id: UUID) -> int:
    """An admin restarts the service's daemons: forget what was given up on and end every live
    container of the service (their sandboxes are deleted), so the next call starts a fresh one
    with all its daemons. Audited as ``service_daemons_restarted``. Returns how many containers
    were ended; a call running in one is lost. ``NotFoundError`` (404)."""
    async with session() as db:
        published = (
            await db.execute(select(Service.published_revision_id).where(Service.id == service_id))
        ).first()
    if published is None:
        raise NotFoundError("Service not found")
    await service_daemon_state.reset_daemon_failures(service_id)
    ended = await service_containers.end_service_containers(
        service_id, ServiceContainerEndReason.ADMIN_STOPPED
    )
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SERVICE_DAEMONS_RESTARTED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "revision_id": str(published[0]) if published[0] else None,
            "containers_ended": len(ended),
        },
        tables_written=["services", "service_containers"],
    )
    await service_containers.remove_sandboxes(ended)
    return len(ended)
