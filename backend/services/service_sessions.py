"""The kept-open processes of a ``per_user`` service: the session
key, and ending sessions.

**The key** (``session_key``) is what decides who a process may serve, so it is the
isolation. It is an HMAC-SHA256 (hex) under a key derived from the platform master
(``derive_service_session_key``) over a canonical document of EVERY input that shapes the
process:

- the service and the revision it runs (the revision freezes the code and the launch spec,
  so the rendered launch inputs follow from it and the values below);
- the live settings that reach the process: the network allowlist, the container's memory
  and an auth fingerprint (the auth type, scheme, header and OAuth endpoints and client);
- the employee: the user id, the email and display name they are rendered as, and EVERY
  value the call carries for them - their credential (scheme, value, header), their OAuth
  access token - plus the service's own secrets' values.

So two employees never share a key, one employee with a replaced credential, a refreshed
OAuth token, another secret or another setting gets a new one, and a new key is a new
process: the old one is never reused (and is ended, below). The raw values are never the key
and never logged; the HMAC key keeps even a weak credential from being recovered from a key
(which an admin's session list shows).

An OAuth access token that is refreshed is a new value, so it is a new session: about one
fresh process per token lifetime per employee. That is the right behaviour, not churn: the
running server holds the OLD token in its environment, and keying on something steadier (the
refresh token, the token row) would keep serving with an access token that has expired.

**Ending** is housekeeping on top of the key (a stale process can never be reached again, it
only holds memory and a call slot until its idle window): saving a service's settings, auth
or secrets, publishing, and an employee replacing or removing their credential end the
affected processes at once (``end_sessions``); a process that starts for an employee ends the
others they hold in that container (``end_superseded``). Every function here is best effort
against the runner (a runner that cannot be reached is logged, never raised): the key is what
keeps the isolation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from backend.db.constants import AdminActionStatus, AdminActionType, ServiceNetworkAccess
from backend.sandbox_runner.client import (
    SandboxGoneClientError,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
)
from backend.services import sandbox_runners, service_containers
from backend.services._conversations_crypto import derive_service_session_key
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.mcp_credentials import ServiceIdentity
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

#: The label keys of a session (opaque to the runner, listed back to the admin).
META_USER = "user"
META_SERVICE = "service"
META_REVISION = "revision"
_KEY_VERSION = 1


def session_key(
    *,
    service_id: UUID,
    revision_id: UUID,
    network_allowlist: tuple[str, ...] | list[str],
    memory_mib: int,
    auth_fingerprint: str,
    identity: ServiceIdentity,
    network_access: str = ServiceNetworkAccess.NONE,
    stream: Any = None,
) -> str:
    """The opaque key of the process that serves *identity* on this revision of this
    service with these settings (module docstring). Hex, 64 characters."""
    context = identity.payload_context("")
    context.pop("call_id", None)  # the one value that differs per call
    fields: dict[str, Any] = {
        "v": _KEY_VERSION,
        "service": str(service_id),
        "revision": str(revision_id),
        "allowlist": sorted(set(network_allowlist)),
        "memory_mib": memory_mib,
        "auth": auth_fingerprint,
        # The user id, email and name, the credential, the OAuth token and the secrets:
        # everything the call carries for the employee.
        "context": context,
    }
    if network_access == ServiceNetworkAccess.PUBLIC_WEB:
        # Only the open web joins the key, so every other service keeps the key it had.
        fields["network_access"] = network_access
    if stream is not None:
        # A process that may stream gets its channel when it starts, with the limits it was
        # started under: a changed setting (or a call that streams after one that did not) is
        # another process. A key of a call that does not stream is what it always was.
        fields["stream"] = {
            "max_fps": stream.max_fps,
            "max_frame_bytes": stream.max_frame_bytes,
            "kinds": sorted(stream.kinds),
        }
    document = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(derive_service_session_key(), document.encode(), hashlib.sha256).hexdigest()


def session_meta(user_id: UUID, service_id: UUID, revision_id: UUID) -> dict[str, str]:
    """The labels a session carries for the admin's list: ids only, never a credential."""
    return {
        META_USER: str(user_id),
        META_SERVICE: str(service_id),
        META_REVISION: str(revision_id),
    }


@dataclass(frozen=True)
class SessionView:
    """One kept-open process, for the admin's Status view."""

    key: str
    container_id: Any
    sandbox_id: str
    user_id: UUID | None
    revision_id: UUID | None
    started_at: datetime
    last_used_at: datetime
    busy: bool
    requests: int


def _uuid(value: str | None) -> UUID | None:
    try:
        return UUID(value) if value else None
    except ValueError:
        return None


def _when(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)


async def _running_sandboxes(service_id: UUID) -> list[tuple[Any, str, UUID | None]]:
    """The service's live containers as (container id, sandbox id, the runner it is on)."""
    async with session() as db:
        live = await service_containers.live_for_service(db, service_id)
    return [(c.container_id, c.sandbox_id, c.runner_id) for c in live if c.sandbox_id]


async def list_sessions(service_id: UUID) -> list[SessionView]:
    """The service's kept-open processes across its live containers (each asked on the runner it
    runs on), newest first. Empty when there is no runner or none is reachable."""
    views: list[SessionView] = []
    try:
        for container_id, sandbox_id, runner_id in await _running_sandboxes(service_id):
            client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
            try:
                listed = await client.list_sessions(sandbox_id)
            except SandboxGoneClientError:
                continue
            for s in listed:
                views.append(
                    SessionView(
                        key=s.key,
                        container_id=container_id,
                        sandbox_id=sandbox_id,
                        user_id=_uuid(s.meta.get(META_USER)),
                        revision_id=_uuid(s.meta.get(META_REVISION)),
                        started_at=_when(s.started_at),
                        last_used_at=_when(s.last_used_at),
                        busy=s.busy,
                        requests=s.requests,
                    )
                )
    except SandboxRunnerNotConfiguredError:
        return []
    except SandboxRunnerError as exc:
        logger.warning("could not list the sessions of service %s: %s", service_id, exc)
        return []
    return sorted(views, key=lambda v: v.last_used_at, reverse=True)


async def end_sessions(
    service_id: UUID, *, user_id: UUID | None = None, key: str | None = None
) -> int:
    """End the service's kept-open processes - all of them, one employee's (*user_id*), or the
    one with *key* - in every live container, each on the runner it runs on. A
    running request is never interrupted: the process ends when it finishes. Best effort; returns
    how many were ended."""
    ended = 0
    try:
        for _container_id, sandbox_id, runner_id in await _running_sandboxes(service_id):
            try:
                client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
                for s in await client.list_sessions(sandbox_id):
                    if key is not None and s.key != key:
                        continue
                    if user_id is not None and s.meta.get(META_USER) != str(user_id):
                        continue
                    if await client.end_session(sandbox_id, s.key):
                        ended += 1
            except SandboxGoneClientError:
                continue
            except SandboxRunnerNotConfiguredError:
                continue
            except SandboxRunnerError as exc:
                logger.warning(
                    "could not end the sessions of service %s on one runner: %s", service_id, exc
                )
    except Exception:  # noqa: BLE001 - ending is housekeeping: never fail the save that asked
        logger.warning("ending the sessions of service %s failed", service_id, exc_info=True)
    return ended


async def end_user_sessions(user_id: UUID) -> int:
    """End every kept-open process of *user_id*, in every service (the employee was deactivated
    or deleted: nothing of theirs - a credential in a server's environment - stays running), on
    every runner. Best effort; returns how many were ended."""
    ended = 0
    try:
        for row in await service_containers.all_running_containers():
            if not row.sandbox_id:
                continue
            try:
                client = await sandbox_runners.client_for_recorded(
                    row.runner_id, allow_disabled=True
                )
                for s in await client.list_sessions(row.sandbox_id):
                    if s.meta.get(META_USER) == str(user_id) and await client.end_session(
                        row.sandbox_id, s.key
                    ):
                        ended += 1
            except SandboxGoneClientError:
                continue
            except SandboxRunnerError as exc:
                logger.warning(
                    "could not end the sessions of user %s on one runner: %s", user_id, exc
                )
    except Exception:  # noqa: BLE001 - housekeeping: never fail the deactivation that asked
        logger.warning("ending the sessions of user %s failed", user_id, exc_info=True)
    return ended


async def end_superseded(
    sandbox_id: str, runner_id: UUID | None, user_id: UUID, keep_key: str
) -> None:
    """A process just started for *user_id*: end the others they hold in this container (a
    replaced credential, a refreshed token, another setting made their key different), on the
    runner the container is on. Best effort."""
    try:
        client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
        for s in await client.list_sessions(sandbox_id):
            if s.key != keep_key and s.meta.get(META_USER) == str(user_id):
                await client.end_session(sandbox_id, s.key)
    except Exception:  # noqa: BLE001 - housekeeping only
        logger.warning("ending superseded sessions failed", exc_info=True)


async def end_one(actor: Actor, service_id: UUID, key: str) -> bool:
    """An admin ends one kept-open process (audited: the service and the employee it served,
    never the key's inputs). False when no live container held it."""
    views = [v for v in await list_sessions(service_id) if v.key == key]
    if not views:
        return False
    ended = await end_sessions(service_id, key=key)
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SERVICE_SESSION_ENDED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "user_id": str(views[0].user_id) if views[0].user_id else None,
            "ended": ended,
        },
        tables_written=[],
    )
    return ended > 0
