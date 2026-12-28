"""Service containers: the database half.

``service_containers`` holds one row per warm container - the sandbox every
call of one (service, revision) runs in. This module is the only place that
table is queried; the call dispatch (``backend/environments/service_dispatch.py``)
and the orchestrator loop (``backend/orchestrator.py``) call it and the sandbox
runner, never both in one transaction: **every function here commits and
closes before it returns**, so no database transaction is ever held across a
runner call (the lesson).

Starting a container is a reservation (``reserve``), in the pattern of an
environment session's: one transaction locks the service row ``FOR UPDATE``,
takes the ``ENVIRONMENT_SESSIONS_LOCK_KEY`` advisory transaction lock (the
global count, shared with environment sessions - one ceiling,
``system_config.environment_max_sandboxes_total``, counts both), re-reads the
live container of the (service, revision), counts, and inserts the row
``starting`` - committed BEFORE the runner is asked for a sandbox, so a start
the runner is still busy with counts against the ceiling. Two racing starts
meet at the partial unique index on live rows (``ON CONFLICT DO NOTHING``): the
loser waits for the winner's row.

A change of the settings fixed when the sandbox is created (the network
allowlist, the concurrent-call cap: ``config_hash``) ends the live container
``replaced`` and a fresh one serves new calls; the old sandbox is not deleted,
so a call in flight finishes, and its lease removes it. A new revision does the
same without ending anything: its calls reserve a container of their own and the
old revision's idles out. The runner's lease is the authority on liveness; the
orchestrator's reconcile (``backend.orchestrator.reconcile_service_containers``)
ends rows whose sandbox the runner no longer lists.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy import or_ as sa_or
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_MAX_WARM_SESSIONS,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
    DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS,
    ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
    ENVIRONMENT_SESSIONS_LOCK_KEY,
    SERVICE_SESSION_RUNTIMES,
)
from backend.db.constants import (
    McpServerKind,
    ServiceContainerEndReason,
    ServiceContainerStatus,
    ServiceLifecycle,
    ServiceNetworkAccess,
    ServiceRevisionStatus,
    ServiceRuntime,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import EnvironmentBuild, EnvironmentSession
from backend.db.models.services import Service, ServiceContainer, ServiceRevision
from backend.environments.image import definition_image_hash
from backend.environments.service_validation import resolve_network_access
from backend.sandbox_runner.client import SandboxRunnerError, SandboxRunnerNotConfiguredError
from backend.sandbox_runner.schemas import (
    AllowlistEgress,
    EgressRequest,
    PublicWebEgress,
    ServiceStorage,
)
from backend.sandbox_runner.schemas import ServiceDaemon as RunnerServiceDaemon
from backend.schemas.service_daemons import (
    ServiceDaemonDefinition,
    daemons_json,
    daemons_memory_mib,
)
from backend.schemas.service_stream import stream_tool_names, streaming_tools
from backend.services import sandbox_runners, sandbox_sizes, service_revisions
from backend.services._session import session
from backend.services.environment_sessions import max_sandboxes_total

logger = logging.getLogger(__name__)

_ENDED = ServiceContainerStatus.ENDED.value


# --- value objects (no ORM row leaves this module) --------------------------------------


@dataclass(frozen=True)
class ServiceToolSpec:
    """One tool of the active revision, as the dispatch needs it."""

    name: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ServiceCallInfo:
    """What one call needs to know about its service, read once per call (a
    save between two calls takes effect on the next)."""

    service_id: UUID
    display_name: str
    enabled: bool
    runtime: str
    network_allowlist: tuple[str, ...]
    call_timeout_seconds: int
    max_concurrent_calls: int
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    # The revision this call runs: the PUBLISHED one for an employee's call, the
    # one an admin picked for Try it; None when there is none (nothing published,
    # or the picked one has not succeeded).
    revision_id: UUID | None
    source_hash: str | None
    image_hash: str | None
    tools: dict[str, ServiceToolSpec]
    # The container's memory.
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB
    # The threads per call.
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC
    # The container's CPUs: the service's own, else the default of the
    # runner it runs on now, resolved when the call's info is read - so a changed default
    # replaces the warm container on its next call (the CPUs join the config hash).
    cpus: int = DEFAULT_SANDBOX_CPUS
    # Set when that runner cannot give the service's CPUs or memory now (lowered after the
    # service was saved): the call is refused with it, never started smaller.
    size_refusal: str | None = None
    # The tools an admin switched off (a stdio MCP service's live
    # per-tool setting). They are in `tools`, but an employee's call to one is refused.
    disabled_tools: frozenset[str] = frozenset()
    # The process lifecycle. `per_user` keeps one process per employee and
    # credential (a session of the runner); the three session settings apply only then.
    lifecycle: str = ServiceLifecycle.PER_CALL
    session_idle_seconds: int = DEFAULT_SERVICE_SESSION_IDLE_SECONDS
    session_max_lifetime_seconds: int = DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS
    max_warm_sessions: int = DEFAULT_SERVICE_MAX_WARM_SESSIONS
    # A hash of the auth settings, part of a process session's key (``auth_fingerprint``).
    auth_fingerprint: str = ""
    # ``none`` | ``allowlist`` | ``public_web``. Unstated (None) it is derived from
    # the allowlist, what a caller that predates the setting meant.
    network_access: str | None = None
    # The service's own runner choice (None = follow the default). The runner a NEW
    # container starts on; a live container runs on the one recorded in its own row.
    runner_id: UUID | None = None
    # The persistent data folder (off by default) and its size limit (MB).
    storage_enabled: bool = False
    storage_size_mb: int = DEFAULT_SERVICE_STORAGE_MB
    # The daemons the container keeps up (empty: none).
    daemons: tuple[ServiceDaemonDefinition, ...] = ()
    # The hooks the revision declares (``forget_user``): never tools.
    hooks: frozenset[str] = frozenset()
    # The folder was last reported read-only (full).
    storage_locked: bool = False
    # The sandbox mounts the folder writable even when it is full: only a ``forget_user`` hook
    # call's own short-lived sandbox (deleting data is how a full folder gets room again). Never
    # part of a live container: employee calls never run in such a sandbox.
    unlock_data: bool = False
    # The live view of the revision this call runs: the tools that stream (the definition's
    # `stream.tools` with the admin's per-tool switches), what they may send, their limits, the
    # statement that no daemon produces what is streamed, and the shim version the image was
    # built with (None: unknown - it never streams).
    stream_tools: frozenset[str] = frozenset()
    stream_kinds: tuple[str, ...] = ()
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES
    stream_daemon_safe: bool = False
    image_runtime_version: int | None = None

    def __post_init__(self) -> None:
        if self.network_access is None:
            object.__setattr__(
                self, "network_access", resolve_network_access(None, list(self.network_allowlist))
            )

    @property
    def per_user(self) -> bool:
        """Whether calls run in a kept-open process per employee: the setting AND a runtime
        that serves sessions (a stored ``per_user`` on any other falls back to a fresh
        process per call, never to a process that could not be reused)."""
        return (
            self.lifecycle == ServiceLifecycle.PER_USER and self.runtime in SERVICE_SESSION_RUNTIMES
        )

    @property
    def call_slots(self) -> int:
        """The call slots the container is created with: the concurrent calls of a service
        that starts a process per call, the kept processes of one that keeps them (each holds
        a slot for its whole life, so the per-process memory share is computed from it)."""
        return self.max_warm_sessions if self.per_user else self.max_concurrent_calls

    @property
    def config_hash(self) -> str:
        return config_hash(
            self.network_allowlist,
            self.max_concurrent_calls,
            self.idle_timeout_seconds,
            self.max_lifetime_seconds,
            self.memory_mib,
            lifecycle=self.lifecycle,
            max_warm_sessions=self.max_warm_sessions,
            network_access=self.network_access,
            call_nproc=self.call_nproc,
            cpus=self.cpus,
            storage=self.storage_enabled,
            daemons=daemons_json(list(self.daemons)),
        )

    @property
    def daemons_request(self) -> list[RunnerServiceDaemon] | None:
        return service_daemons(self.daemons)

    @property
    def storage(self) -> ServiceStorage | None:
        return service_storage(
            self.service_id, self.storage_enabled, self.storage_size_mb, unlock=self.unlock_data
        )

    @property
    def egress(self) -> EgressRequest | None:
        return service_egress(self.network_access, self.network_allowlist)


@dataclass(frozen=True)
class ServiceImageDefinition:
    """The image definition a container starts from (the frozen definition of
    the build of the active revision's image hash): what
    ``backend.orchestrator.start_sandbox`` needs. ``environment_id`` is the
    service's ``mcp_servers`` id, the key the runner and the build job table
    use."""

    environment_id: UUID
    image_hash: str
    base_image: str
    packages: tuple[str, ...]
    python_enabled: bool
    node_enabled: bool
    pip_packages: tuple[str, ...]
    npm_packages: tuple[str, ...]
    allow_install_scripts: bool
    service_runtime_version: int | None
    requested_by: UUID | None = None
    # The pinned build-time files (part of the image hash), in their order.
    files: tuple[dict[str, Any], ...] = ()
    # A service image never holds helper files (they travel with the code): always empty.
    helper_files: tuple[dict[str, Any], ...] = ()
    # A stdio MCP service's program (None for a code service).
    mcp_program: str | None = None


@dataclass(frozen=True)
class ContainerRow:
    id: UUID
    service_id: UUID
    revision_id: UUID | None
    image_hash: str
    source_hash: str
    config_hash: str
    sandbox_id: str | None
    status: str
    ended_reason: str | None
    started_at: datetime
    last_used_at: datetime
    ended_at: datetime | None
    # The runner the container runs on: calls, kept-process work and clean-up go
    # here, never to the service's current choice. None: the implicit dev runner.
    runner_id: UUID | None = None


def _row(c: ServiceContainer) -> ContainerRow:
    return ContainerRow(
        id=c.id,
        service_id=c.service_id,
        revision_id=c.revision_id,
        image_hash=c.image_hash,
        source_hash=c.source_hash,
        config_hash=c.config_hash,
        sandbox_id=c.sandbox_id,
        status=c.status,
        ended_reason=c.ended_reason,
        started_at=c.started_at,
        last_used_at=c.last_used_at,
        ended_at=c.ended_at,
        runner_id=c.runner_id,
    )


@dataclass(frozen=True)
class LiveContainer:
    """A container to end, with the sandbox to delete (if it got one) and the runner it is on."""

    container_id: UUID
    service_id: UUID
    sandbox_id: str | None
    runner_id: UUID | None = None


@dataclass(frozen=True)
class Reservation:
    """``reserve``'s answer.

    - ``created``: this call inserted *row* (``starting``) and must start it;
    - ``existing``: the (service, revision) already has a live container, *row*
      (running - reuse it; starting - wait for it);
    - ``refused``: the global ceiling is reached - its *limit*;
    - ``gone``: the service no longer exists.

    *stale_ended* are dead starts this reservation ended ``start_failed``
    first; *replaced* is the live container it ended ``replaced`` because the
    service's network allowlist or concurrent-call cap changed.
    """

    kind: Literal["created", "existing", "refused", "gone"]
    row: ContainerRow | None = None
    limit: int | None = None
    stale_ended: tuple[LiveContainer, ...] = ()
    replaced: tuple[LiveContainer, ...] = ()


def service_egress(network_access: str, network_allowlist: Iterable[str]) -> EgressRequest | None:
    """The egress rule a service's sandbox is created with: ``public_web`` is
    the rule an environment sandbox gets, ``allowlist`` the listed destinations, ``none`` no
    internet at all. A caller creates the sandbox with ``internet_access=egress is not None``."""
    if network_access == ServiceNetworkAccess.PUBLIC_WEB:
        return PublicWebEgress(kind="public_web")
    entries = list(network_allowlist)
    if network_access == ServiceNetworkAccess.ALLOWLIST and entries:
        return AllowlistEgress(kind="allowlist", entries=entries)
    return None


def service_storage(
    service_id: UUID, enabled: bool, size_mb: int, *, unlock: bool = False
) -> ServiceStorage | None:
    """The data folder a service's sandbox is created with: None (the field is not sent at all,
    so a runner that predates it still serves the service) unless the service turned it on.
    Always the SERVICE's id, never a version's, so every published version reuses the data."""
    if not enabled:
        return None
    # `unlock` is sent only when set, so a runner that predates it is not sent a field it
    # does not know (the request model forbids extras).
    return (
        ServiceStorage(service_id=str(service_id), size_mb=size_mb, unlock=True)
        if unlock
        else ServiceStorage(service_id=str(service_id), size_mb=size_mb)
    )


def service_daemons(
    daemons: Iterable[ServiceDaemonDefinition],
) -> list[RunnerServiceDaemon] | None:
    """The daemons a service's sandbox is created with: None (the field is not sent at all, so
    a runner that predates it still serves the service) unless the service declares some."""
    out = [RunnerServiceDaemon.model_validate(d.model_dump(mode="json")) for d in daemons]
    return out or None


def config_hash(
    network_allowlist: Iterable[str],
    max_concurrent_calls: int,
    idle_timeout_seconds: int,
    max_lifetime_seconds: int,
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB,
    *,
    lifecycle: str = ServiceLifecycle.PER_CALL,
    max_warm_sessions: int = DEFAULT_SERVICE_MAX_WARM_SESSIONS,
    network_access: str = ServiceNetworkAccess.NONE,
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC,
    cpus: int = DEFAULT_SANDBOX_CPUS,
    storage: bool = False,
    daemons: Sequence[Mapping[str, object]] | None = None,
) -> str:
    """The hash of the settings a sandbox is created with and cannot change:
    the network allowlist (as a set: order does not matter), the cap, the
    lease and the memory. A change of any gives new calls a fresh container.
    The memory is always in the hash: a container made before the setting
    existed has the environments' tmpfs sizes, which the per-call shares are
    not computed for, so an upgrade replaces it.

    A service that keeps a process per employee is created with its kept processes as
    the call slots, so its lifecycle and their number join the hash - and ONLY then: a
    per-call service's hash is what it was before the setting existed, so an upgrade replaces
    none of their containers.

    The network access joins the hash ONLY when it is ``public_web`` (the
    allowlist already says ``none`` from ``allowlist``): an upgraded service's hash is
    unchanged, and switching to or from the open web gives new calls a fresh container.

    The threads per call join it ONLY when they are not the default 64, for the
    same reason: the container's pids limit follows it, so a change gives new calls a fresh
    container, and an upgraded service's hash is unchanged.

    The CPUs join it ONLY when they are not 1, the same way: the
    container's CPU limit is fixed at creation, so a change of the effective value (the service's
    own, or its runner's default) gives new calls a fresh container, and an upgraded service's
    hash is unchanged.

    The persistent data folder joins it ONLY when it is on, the same way: the mount is fixed at
    creation, so turning it on or off gives new calls a fresh container, and an upgraded
    service's hash is unchanged. Its size does not: it is the limit measured over the volume
    later, never a setting of the container.

    The daemons join it ONLY when the service declares some, the same way: they are started with
    the container, so a change gives new calls a fresh container, and the hash of a service
    without them is unchanged. They are part of the container's hash, never of the image's."""
    settings: dict[str, object] = {
        "allowlist": sorted(set(network_allowlist)),
        "max_concurrent_calls": max_concurrent_calls,
        "idle_timeout_seconds": idle_timeout_seconds,
        "max_lifetime_seconds": max_lifetime_seconds,
        "memory_mib": memory_mib,
    }
    if network_access == ServiceNetworkAccess.PUBLIC_WEB:
        settings["network_access"] = network_access
    if call_nproc != DEFAULT_SERVICE_CALL_NPROC:
        settings["call_nproc"] = call_nproc
    if cpus != DEFAULT_SANDBOX_CPUS:
        settings["cpus"] = cpus
    if storage:
        settings["storage"] = True
    if daemons:
        settings["daemons"] = [dict(d) for d in daemons]
    if lifecycle == ServiceLifecycle.PER_USER:
        settings["lifecycle"] = lifecycle
        settings["max_warm_sessions"] = max_warm_sessions
    document = json.dumps(
        settings,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(document.encode()).hexdigest()


# --- the service, as a call sees it --------------------------------------------------------


def auth_fingerprint(
    *,
    auth_type: str | None,
    credential_scope: str,
    credential_scheme: str,
    credential_header: str,
    oauth_authorize_url: str | None,
    oauth_token_url: str | None,
    oauth_scopes: list[str] | None,
    oauth_client_id: str | None,
) -> str:
    """A hash of the service's auth settings (none of them secret): the key changes when
    one is edited."""
    document = json.dumps(
        [
            auth_type,
            credential_scope,
            credential_scheme,
            credential_header,
            oauth_authorize_url,
            oauth_token_url,
            sorted(oauth_scopes) if oauth_scopes is not None else None,
            oauth_client_id,
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(document.encode()).hexdigest()


async def load_call_info(
    service_id: UUID, *, revision_id: UUID | None = None
) -> ServiceCallInfo | None:
    """The service's settings and the revision a call runs; None when it is gone
    or the row is not a service.

    An employee's call (*revision_id* None) runs the PUBLISHED revision - the one
    rule (``service_revisions.select_published_revision``). Try it passes the
    *revision_id* the admin picked: it runs when it belongs to this service and
    succeeded, else the info carries no revision."""
    async with session() as db:
        service = await db.get(Service, service_id)
        server = await db.get(McpServer, service_id) if service is not None else None
        if service is None or server is None or server.kind != McpServerKind.SERVICE:
            return None
        state = (await service_revisions.revision_states(db, [service]))[service_id]
        if revision_id is None:
            active = state.published
        else:
            rows = await service_revisions.list_revision_rows(db, service_id)
            active = next(
                (
                    r
                    for r in rows
                    if r.id == revision_id and r.status == ServiceRevisionStatus.SUCCEEDED
                ),
                None,
            )
        tools: dict[str, ServiceToolSpec] = {}
        if active is not None and isinstance(active.tools, list):
            for tool in active.tools:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    tools[tool["name"]] = ServiceToolSpec(
                        name=tool["name"],
                        input_schema=dict(tool.get("input_schema") or {}),
                    )
        disabled: frozenset[str] = frozenset()
        from backend.services import service_tool_settings  # lazy: avoids an import cycle

        settings = await service_tool_settings.load(db, service_id)
        if service.runtime == ServiceRuntime.STDIO_MCP:
            disabled = frozenset(name for name, s in settings.items() if not s.enabled)
        stream_tools: frozenset[str] = frozenset()
        stream_kinds: tuple[str, ...] = ()
        runtime_version: int | None = None
        if active is not None and service.runtime != ServiceRuntime.STDIO_MCP:
            stream_json_value = active.stream if isinstance(active.stream, dict) else None
            stream_tools = frozenset(
                streaming_tools(
                    stream_tool_names(stream_json_value),
                    {name: s.live_view for name, s in settings.items()},
                )
            )
            kinds = (stream_json_value or {}).get("kinds")
            stream_kinds = tuple(k for k in kinds if isinstance(k, str)) if kinds else ()
            if stream_tools:
                runtime_version = await service_revisions.image_runtime_version(
                    db, service_id, active.image_hash
                )
        # The daemons ride with the revision, like its code: a container keeps up those of the
        # revision it runs (a draft edited since changes nothing here).
        active_daemons = (getattr(active, "daemons", None) or []) if active is not None else []
        # The CPUs the container gets on the runner it runs on now, and whether that runner
        # still has room for the service.
        cpus, size_refusal = await sandbox_sizes.service_start_cpus(
            db,
            name=server.display_name,
            runner_choice=service.runner_id,
            cpus=service.cpus,
            # The daemons' memory is part of the container the runner is asked for: those of the
            # revision the container runs (the active one), never the draft's.
            memory_mib=service.memory_mib + daemons_memory_mib(active_daemons),
        )
        return ServiceCallInfo(
            service_id=service.id,
            display_name=server.display_name,
            enabled=server.enabled,
            runtime=service.runtime,
            network_allowlist=tuple(service.network_allowlist or ()),
            network_access=service.network_access,
            runner_id=service.runner_id,
            call_timeout_seconds=service.call_timeout_seconds,
            max_concurrent_calls=service.max_concurrent_calls,
            idle_timeout_seconds=service.idle_timeout_seconds,
            max_lifetime_seconds=service.max_lifetime_seconds,
            memory_mib=service.memory_mib,
            call_nproc=service.call_nproc,
            storage_enabled=service.storage_enabled,
            storage_size_mb=service.storage_size_mb,
            daemons=tuple(ServiceDaemonDefinition.model_validate(d) for d in active_daemons),
            storage_locked=service.storage_locked,
            hooks=frozenset(
                h for h in (getattr(active, "hooks", None) or []) if isinstance(h, str)
            ),
            cpus=cpus if cpus is not None else DEFAULT_SANDBOX_CPUS,
            size_refusal=size_refusal,
            stream_tools=stream_tools,
            stream_kinds=stream_kinds or (("video", "text") if stream_tools else ()),
            stream_max_fps=service.stream_max_fps,
            stream_max_frame_bytes=service.stream_max_frame_bytes,
            stream_daemon_safe=service.stream_daemon_safe,
            image_runtime_version=runtime_version,
            lifecycle=service.lifecycle,
            session_idle_seconds=service.session_idle_seconds,
            session_max_lifetime_seconds=service.session_max_lifetime_seconds,
            max_warm_sessions=service.max_warm_sessions,
            auth_fingerprint=auth_fingerprint(
                auth_type=server.auth_type,
                credential_scope=server.credential_scope,
                credential_scheme=server.credential_scheme,
                credential_header=server.credential_header,
                oauth_authorize_url=server.oauth_authorize_url,
                oauth_token_url=server.oauth_token_url,
                oauth_scopes=list(server.oauth_scopes) if server.oauth_scopes else None,
                oauth_client_id=server.oauth_client_id,
            ),
            revision_id=active.id if active is not None else None,
            source_hash=active.source_hash if active is not None else None,
            image_hash=active.image_hash if active is not None else None,
            tools=tools,
            disabled_tools=disabled,
        )


async def revision_source(revision_id: UUID) -> str | None:
    """The source a revision froze (None when it was pruned)."""
    async with session() as db:
        return (
            await db.execute(
                select(ServiceRevision.source).where(ServiceRevision.id == revision_id)
            )
        ).scalar_one_or_none()


async def revision_helpers(revision_id: UUID) -> list[dict[str, Any]]:
    """The helper files a revision froze (empty: none, or it was pruned)."""
    async with session() as db:
        return list(
            (
                await db.execute(
                    select(ServiceRevision.helper_files).where(ServiceRevision.id == revision_id)
                )
            ).scalar_one_or_none()
            or []
        )


async def image_definition(service_id: UUID, image_hash: str) -> ServiceImageDefinition | None:
    """The definition the image *image_hash* of this service was built from:
    the newest build of that hash (its frozen definition), else the service's
    current definition when that is the hash. None when neither names it."""
    async with session() as db:
        build = (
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
        if build is not None:
            return ServiceImageDefinition(
                environment_id=service_id,
                image_hash=image_hash,
                base_image=build.base_image,
                packages=tuple(build.packages or ()),
                python_enabled=build.python_enabled,
                node_enabled=build.node_enabled,
                pip_packages=tuple(build.pip_packages or ()),
                npm_packages=tuple(build.npm_packages or ()),
                allow_install_scripts=build.allow_install_scripts,
                service_runtime_version=build.service_runtime_version,
                files=tuple(build.files or ()),
                mcp_program=build.mcp_program,
            )
        service = await db.get(Service, service_id)
        if service is None or definition_image_hash(service) != image_hash:
            return None
        return ServiceImageDefinition(
            environment_id=service_id,
            image_hash=image_hash,
            base_image=service.base_image,
            packages=tuple(service.packages or ()),
            python_enabled=service.python_enabled,
            node_enabled=service.node_enabled,
            pip_packages=tuple(service.pip_packages or ()),
            npm_packages=tuple(service.npm_packages or ()),
            allow_install_scripts=service.allow_install_scripts,
            service_runtime_version=service.service_runtime_version,
            files=tuple(service.files or ()),
            mcp_program=service.mcp_program,
        )


# --- reading rows -------------------------------------------------------------------------


async def get_container(container_id: UUID) -> ContainerRow | None:
    async with session() as db:
        found = await db.get(ServiceContainer, container_id)
        return _row(found) if found is not None else None


async def database_now() -> datetime:
    async with session() as db:
        return (await db.execute(select(func.clock_timestamp()))).scalar_one()


async def count_live(db: AsyncSession) -> int:
    """How many containers hold a sandbox the global ceiling counts beside the
    environment sessions: the live ones (``starting`` or ``running``) and a
    ``replaced`` one until the reconcile sees its sandbox gone."""
    return (
        await db.execute(
            select(func.count())
            .select_from(ServiceContainer)
            .where(ServiceContainer.counts_toward_ceiling())
        )
    ).scalar_one()


def _stale_start_cutoff(older_than_seconds: float = ENVIRONMENT_SESSION_STARTING_STALE_SECONDS):
    return func.clock_timestamp() - func.make_interval(0, 0, 0, 0, 0, 0, older_than_seconds)


def is_stale_start(row: ContainerRow, now: datetime) -> bool:
    """Whether *row* is a dead start (``starting`` past
    ``ENVIRONMENT_SESSION_STARTING_STALE_SECONDS``, by *now*)."""
    return (
        row.status == ServiceContainerStatus.STARTING
        and (now - row.started_at).total_seconds() > ENVIRONMENT_SESSION_STARTING_STALE_SECONDS
    )


def missing_sandbox_reason(
    row: ContainerRow, *, idle_timeout_seconds: int, max_lifetime_seconds: int, now: datetime
) -> ServiceContainerEndReason:
    """Why the runner no longer has *row*'s sandbox, as far as the row's own
    timestamps tell: past its lifetime, idle past the timeout, else unknown."""
    if (now - row.started_at).total_seconds() >= max_lifetime_seconds:
        return ServiceContainerEndReason.LIFETIME
    if (now - row.last_used_at).total_seconds() >= idle_timeout_seconds:
        return ServiceContainerEndReason.IDLE
    return ServiceContainerEndReason.GONE


def _on_runner(runner_id: UUID | None):
    return (
        ServiceContainer.runner_id.is_(None)
        if runner_id is None
        else ServiceContainer.runner_id == runner_id
    )


async def running_containers(runner_id: UUID | None) -> list[ContainerRow]:
    """Every ``running`` container recorded on *runner_id* (each has its sandbox)."""
    async with session() as db:
        rows = await db.execute(
            select(ServiceContainer).where(
                ServiceContainer.status == ServiceContainerStatus.RUNNING.value,
                _on_runner(runner_id),
            )
        )
        return [_row(c) for c in rows.scalars().all()]


async def all_running_containers() -> list[ContainerRow]:
    """Every ``running`` container on any runner (each row names its own runner)."""
    async with session() as db:
        rows = await db.execute(
            select(ServiceContainer).where(
                ServiceContainer.status == ServiceContainerStatus.RUNNING.value
            )
        )
        return [_row(c) for c in rows.scalars().all()]


async def stale_starting_containers(
    older_than_seconds: float = ENVIRONMENT_SESSION_STARTING_STALE_SECONDS,
) -> list[ContainerRow]:
    """``starting`` rows older than *older_than_seconds* (by the DB clock):
    their process died mid-start."""
    async with session() as db:
        rows = await db.execute(
            select(ServiceContainer).where(
                ServiceContainer.status == ServiceContainerStatus.STARTING.value,
                ServiceContainer.started_at < _stale_start_cutoff(older_than_seconds),
            )
        )
        return [_row(c) for c in rows.scalars().all()]


async def container_ids_to_keep(ids: Iterable[UUID]) -> set[UUID]:
    """Which of *ids* have a row whose sandbox must be left alone: any row
    except one ended ``start_failed`` (no call can be in flight in it; its
    sandbox, if one exists, is deleted). A sandbox with no row at all is not
    here either."""
    wanted = list(ids)
    if not wanted:
        return set()
    async with session() as db:
        rows = await db.execute(
            select(ServiceContainer.id).where(
                ServiceContainer.id.in_(wanted),
                sa_or(
                    ServiceContainer.ended_reason.is_(None),
                    ServiceContainer.ended_reason != ServiceContainerEndReason.START_FAILED.value,
                ),
            )
        )
        return set(rows.scalars().all())


async def unreleased_replaced_containers(runner_id: UUID | None) -> list[ContainerRow]:
    """The ``replaced`` rows on *runner_id* whose sandbox may still exist (they still count
    toward the global ceiling)."""
    async with session() as db:
        rows = await db.execute(
            select(ServiceContainer).where(
                ServiceContainer.status == _ENDED,
                ServiceContainer.ended_reason == ServiceContainerEndReason.REPLACED.value,
                ServiceContainer.sandbox_released_at.is_(None),
                _on_runner(runner_id),
            )
        )
        return [_row(c) for c in rows.scalars().all()]


async def mark_released(container_id: UUID) -> None:
    """The runner no longer has this ended row's sandbox: it stops counting."""
    async with session() as db:
        await db.execute(
            update(ServiceContainer)
            .where(
                ServiceContainer.id == container_id,
                ServiceContainer.sandbox_released_at.is_(None),
            )
            .values(sandbox_released_at=func.clock_timestamp())
        )
        await db.commit()


async def lease_settings(service_ids: Iterable[UUID]) -> dict[UUID, tuple[int, int]]:
    """Each service's (idle timeout, max lifetime), in seconds."""
    ids = list(service_ids)
    if not ids:
        return {}
    async with session() as db:
        rows = await db.execute(
            select(Service.id, Service.idle_timeout_seconds, Service.max_lifetime_seconds).where(
                Service.id.in_(ids)
            )
        )
        return {sid: (idle, lifetime) for sid, idle, lifetime in rows.all()}


# --- reserving, running, ending -------------------------------------------------------------


async def _live_of_revision(
    db: AsyncSession, service_id: UUID, revision_id: UUID
) -> ServiceContainer | None:
    return (
        await db.execute(
            select(ServiceContainer).where(
                ServiceContainer.service_id == service_id,
                ServiceContainer.revision_id == revision_id,
                ServiceContainer.status != _ENDED,
            )
        )
    ).scalar_one_or_none()


async def reserve(info: ServiceCallInfo) -> Reservation:
    """Reserve the container of *info*'s active revision: its live container
    when it has one (with the current config), else a new ``starting`` row -
    unless the global ceiling is reached.

    One transaction, committed before this returns: the service row ``FOR
    UPDATE`` (serializes this service's starts), then the global advisory lock
    (serializes the count across services and environments), then the re-read,
    the count and the insert. The locks are released by that commit, before any
    runner call."""
    assert info.revision_id is not None and info.image_hash and info.source_hash
    # The fast path, no lock: a running container of this revision with the
    # settings the service has now, on the runner the service runs on now, is
    # what almost every call finds. Only a create or a replace takes the row lock and the
    # global advisory lock.
    async with session() as db:
        runner_id = await sandbox_runners.effective_runner_id(db, info.runner_id)
        running = (
            await db.execute(
                select(ServiceContainer).where(
                    ServiceContainer.service_id == info.service_id,
                    ServiceContainer.revision_id == info.revision_id,
                    ServiceContainer.status == ServiceContainerStatus.RUNNING.value,
                    ServiceContainer.config_hash == info.config_hash,
                    _on_runner(runner_id),
                )
            )
        ).scalar_one_or_none()
        if running is not None:
            row = _row(running)
            await db.commit()
            return Reservation("existing", row=row)
        await db.commit()
    async with session() as db:
        service = (
            await db.execute(select(Service).where(Service.id == info.service_id).with_for_update())
        ).scalar_one_or_none()
        if service is None:
            await db.rollback()
            return Reservation("gone")
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": ENVIRONMENT_SESSIONS_LOCK_KEY}
        )
        # A start older than its own bound plus a margin is dead (its process
        # died mid-start): end it here, so it neither blocks a caller nor counts
        # toward the ceiling.
        runner_id = await sandbox_runners.effective_runner_id(db, service.runner_id)
        stale = tuple(
            LiveContainer(cid, sid, sandbox, runner)
            for cid, sid, sandbox, runner in (
                await db.execute(
                    update(ServiceContainer)
                    .where(
                        ServiceContainer.status == ServiceContainerStatus.STARTING.value,
                        ServiceContainer.started_at < _stale_start_cutoff(),
                    )
                    .values(
                        status=_ENDED,
                        ended_reason=ServiceContainerEndReason.START_FAILED.value,
                        ended_at=func.clock_timestamp(),
                    )
                    .returning(
                        ServiceContainer.id,
                        ServiceContainer.service_id,
                        ServiceContainer.sandbox_id,
                        ServiceContainer.runner_id,
                    )
                )
            ).all()
        )
        wanted_config = info.config_hash
        replaced: tuple[LiveContainer, ...] = ()
        existing = await _live_of_revision(db, info.service_id, info.revision_id)
        if (
            existing is not None
            and existing.config_hash == wanted_config
            and existing.runner_id == runner_id
        ):
            row = _row(existing)
            await db.commit()
            return Reservation("existing", row=row, stale_ended=stale)
        if existing is not None:
            # The allowlist or the cap changed since the sandbox was created:
            # it cannot be changed in place. It is left to idle out (a call in
            # flight finishes); new calls get a fresh container.
            await db.execute(
                update(ServiceContainer)
                .where(ServiceContainer.id == existing.id)
                .values(
                    status=_ENDED,
                    ended_reason=ServiceContainerEndReason.REPLACED.value,
                    ended_at=func.clock_timestamp(),
                    # No sandbox yet: nothing to wait for. Else it counts until
                    # the reconcile sees the sandbox gone.
                    sandbox_released_at=(
                        func.clock_timestamp() if existing.sandbox_id is None else None
                    ),
                )
            )
            replaced = (
                LiveContainer(
                    existing.id, existing.service_id, existing.sandbox_id, existing.runner_id
                ),
            )
        total_limit = await max_sandboxes_total(db)
        environment_count = (
            await db.execute(
                select(func.count())
                .select_from(EnvironmentSession)
                .where(EnvironmentSession.status != "ended")
            )
        ).scalar_one()
        total = environment_count + await count_live(db)
        if total >= total_limit:
            await db.commit()
            return Reservation("refused", limit=total_limit, stale_ended=stale, replaced=replaced)
        inserted = (
            await db.execute(
                pg_insert(ServiceContainer)
                .values(
                    service_id=info.service_id,
                    revision_id=info.revision_id,
                    image_hash=info.image_hash,
                    source_hash=info.source_hash,
                    config_hash=wanted_config,
                    status=ServiceContainerStatus.STARTING.value,
                    runner_id=runner_id,
                )
                .on_conflict_do_nothing(
                    index_elements=["service_id", "revision_id"],
                    index_where=text("status <> 'ended'"),
                )
                .returning(ServiceContainer.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            # A racing start for this revision won the unique index.
            found = await _live_of_revision(db, info.service_id, info.revision_id)
            row = _row(found) if found is not None else None
            await db.commit()
            if row is None:
                return Reservation("gone", stale_ended=stale, replaced=replaced)
            return Reservation("existing", row=row, stale_ended=stale, replaced=replaced)
        await db.commit()
        created = await db.get(ServiceContainer, inserted)
        assert created is not None
        return Reservation("created", row=_row(created), stale_ended=stale, replaced=replaced)


async def mark_running(container_id: UUID, sandbox_id: str) -> bool:
    """``starting`` -> ``running`` with its sandbox. False when the row is no
    longer ``starting`` (ended meanwhile, replaced, or its service deleted):
    the caller then deletes the sandbox it just made."""
    async with session() as db:
        result = await db.execute(
            update(ServiceContainer)
            .where(
                ServiceContainer.id == container_id,
                ServiceContainer.status == ServiceContainerStatus.STARTING.value,
            )
            .values(
                status=ServiceContainerStatus.RUNNING.value,
                sandbox_id=sandbox_id,
                last_used_at=func.clock_timestamp(),
            )
            .returning(ServiceContainer.id)
        )
        moved = result.scalar_one_or_none() is not None
        await db.commit()
        return moved


async def touch(container_id: UUID) -> None:
    """Stamp ``last_used_at`` (a call used the container)."""
    async with session() as db:
        await db.execute(
            update(ServiceContainer)
            .where(ServiceContainer.id == container_id, ServiceContainer.status != _ENDED)
            .values(last_used_at=func.clock_timestamp())
        )
        await db.commit()


async def end_container(
    container_id: UUID,
    reason: ServiceContainerEndReason,
    *,
    sandbox_id: str | None = None,
) -> ContainerRow | None:
    """End a live container. With *sandbox_id*, only while the row still names
    that sandbox. Returns the ended row, or None when it was not live."""
    async with session() as db:
        stmt = (
            update(ServiceContainer)
            .where(ServiceContainer.id == container_id, ServiceContainer.status != _ENDED)
            .values(status=_ENDED, ended_reason=reason.value, ended_at=func.clock_timestamp())
            .returning(ServiceContainer)
        )
        if sandbox_id is not None:
            stmt = stmt.where(ServiceContainer.sandbox_id == sandbox_id)
        ended = (await db.execute(stmt)).scalar_one_or_none()
        row = _row(ended) if ended is not None else None
        await db.commit()
        return row


async def live_for_service(db: AsyncSession, service_id: UUID) -> list[LiveContainer]:
    """The live containers of this service - read in the caller's session
    before it deletes the service (the rows cascade away with it)."""
    rows = await db.execute(
        select(
            ServiceContainer.id,
            ServiceContainer.service_id,
            ServiceContainer.sandbox_id,
            ServiceContainer.runner_id,
        ).where(ServiceContainer.service_id == service_id, ServiceContainer.status != _ENDED)
    )
    return [LiveContainer(cid, sid, sandbox, runner) for cid, sid, sandbox, runner in rows.all()]


async def end_service_containers(
    service_id: UUID, reason: ServiceContainerEndReason
) -> list[LiveContainer]:
    """End every live container of the service (committed); returns them for
    the caller to delete their sandboxes."""
    return await _end_live_containers(
        [ServiceContainer.service_id == service_id, ServiceContainer.status != _ENDED], reason
    )


async def end_containers_elsewhere_than(
    service_id: UUID, reason: ServiceContainerEndReason, runner_id: UUID | None
) -> list[LiveContainer]:
    """End the service's live containers that are NOT on *runner_id* - the runner the service runs
    on now (it moved; a container a racing start made there is the new one and
    stays). Committed; returns them with their runners for ``remove_sandboxes``."""
    return await _end_live_containers(
        [
            ServiceContainer.service_id == service_id,
            ServiceContainer.status != _ENDED,
            ServiceContainer.runner_id.is_distinct_from(runner_id),
        ],
        reason,
    )


async def _end_live_containers(
    condition: list, reason: ServiceContainerEndReason
) -> list[LiveContainer]:
    async with session() as db:
        rows = await db.execute(
            update(ServiceContainer)
            .where(*condition)
            .values(status=_ENDED, ended_reason=reason.value, ended_at=func.clock_timestamp())
            .returning(
                ServiceContainer.id,
                ServiceContainer.service_id,
                ServiceContainer.sandbox_id,
                ServiceContainer.runner_id,
            )
        )
        ended = [
            LiveContainer(cid, sid, sandbox, runner) for cid, sid, sandbox, runner in rows.all()
        ]
        await db.commit()
        return ended


# --- the admin's list ---------------------------------------------------------------------


@dataclass(frozen=True)
class ContainerListing:
    """One live container with the names an admin reads."""

    row: ContainerRow
    service_display_name: str
    idle_timeout_seconds: int
    max_lifetime_seconds: int
    # Whether it runs the service's published revision (else an earlier one
    # idling out, or a draft being tried).
    published_revision: bool
    revision_number: int | None = None


async def list_live_containers(service_id: UUID | None = None) -> list[ContainerListing]:
    """The live containers (``starting`` or ``running``), newest first - one
    service's when *service_id* is given."""
    stmt = (
        select(ServiceContainer, McpServer.display_name, Service)
        .join(Service, Service.id == ServiceContainer.service_id)
        .join(McpServer, McpServer.id == ServiceContainer.service_id)
        .where(ServiceContainer.status != _ENDED)
        .order_by(ServiceContainer.started_at.desc(), ServiceContainer.id)
    )
    if service_id is not None:
        stmt = stmt.where(ServiceContainer.service_id == service_id)
    async with session() as db:
        found = (await db.execute(stmt)).all()
        states = await service_revisions.revision_states(db, [s for _c, _n, s in found])
        wanted = [c.revision_id for c, _n, _s in found if c.revision_id is not None]
        numbers: dict[UUID, int] = {}
        if wanted:
            numbers = dict(
                (
                    await db.execute(
                        select(ServiceRevision.id, ServiceRevision.number).where(
                            ServiceRevision.id.in_(wanted)
                        )
                    )
                ).all()
            )
    return [
        ContainerListing(
            row=_row(c),
            service_display_name=name,
            idle_timeout_seconds=s.idle_timeout_seconds,
            max_lifetime_seconds=s.max_lifetime_seconds,
            published_revision=states[s.id].published is not None
            and states[s.id].published.id == c.revision_id,
            revision_number=numbers.get(c.revision_id) if c.revision_id is not None else None,
        )
        for c, name, s in found
    ]


async def remove_sandboxes(sandboxes: Sequence[LiveContainer]) -> None:
    """After the service's removal (or its containers' end) committed: ask the runner each
    sandbox is ON (the one recorded in its row, never the service's current choice; a
    disabled runner included) to delete it. Best effort, bounded by
    ``ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS`` all together: no runner, a
    runner error or a timeout is a WARNING - the runner's lease removes the
    sandbox anyway, and the orchestrator's reconcile deletes a sandbox no row
    names. Never raises."""
    by_runner: dict[UUID | None, list[str]] = {}
    for item in sandboxes:
        if item.sandbox_id:
            by_runner.setdefault(item.runner_id, []).append(item.sandbox_id)
    if not by_runner:
        return
    total = sum(len(v) for v in by_runner.values())
    try:
        async with asyncio.timeout(ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS):
            for runner_id, targets in by_runner.items():
                try:
                    client = await sandbox_runners.client_for_recorded(
                        runner_id, allow_disabled=True
                    )
                except SandboxRunnerNotConfiguredError:
                    logger.warning(
                        "%d service container(s) ended but no sandbox runner is configured",
                        len(targets),
                    )
                    continue
                except SandboxRunnerError as exc:
                    logger.warning(
                        "%d service container(s) ended but their runner cannot be reached (%s); "
                        "their leases remove them",
                        len(targets),
                        exc,
                    )
                    continue
                for sandbox_id in targets:
                    try:
                        await client.remove_sandbox(sandbox_id)
                    except SandboxRunnerError as exc:
                        logger.warning(
                            "could not delete service sandbox %s (%s); its lease removes it",
                            sandbox_id[:12],
                            exc,
                        )
    except TimeoutError:
        logger.warning(
            "deleting %d service sandbox(es) took longer than %.0fs; their leases remove them",
            total,
            ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - the owner's removal has committed; nothing here may fail it
        logger.warning("deleting %d service sandbox(es) failed unexpectedly", total, exc_info=True)


async def remove_service_data(service_id: UUID, runner_ids: Iterable[UUID | None]) -> None:
    """After a service's deletion committed and its sandboxes were asked to go: ask each runner
    that may hold its persistent data volume to remove it (a disabled runner included). Best
    effort, bounded by ``ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS`` all together: no runner, a
    runner error (Docker refuses a volume a sandbox still has mounted: a 409), or a timeout is a
    WARNING and the delete stands. Never raises.

    A volume whose delete failed here is removed later as an orphan (``service_storage``: the
    backend's reconcile lists each runner's volumes and removes those of no service, after a
    grace period)."""
    try:
        async with asyncio.timeout(ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS):
            for runner_id in dict.fromkeys(runner_ids):
                try:
                    client = await sandbox_runners.client_for_recorded(
                        runner_id, allow_disabled=True
                    )
                    result = await client.remove_service_data(service_id)
                except SandboxRunnerNotConfiguredError:
                    continue  # no runner, no volume
                except SandboxRunnerError as exc:
                    logger.warning(
                        "deleted service %s: its data volume could not be removed from a runner "
                        "(%s); the reconcile of orphaned volumes removes it later",
                        service_id,
                        exc,
                    )
                else:
                    if result.removed:
                        logger.info("deleted service %s: its data volume was removed", service_id)
    except TimeoutError:
        logger.warning(
            "deleted service %s: removing its data volume took longer than %.0fs; it may stay "
            "on a runner",
            service_id,
            ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - the delete has committed; nothing here may fail it
        logger.warning(
            "deleted service %s: removing its data volume failed unexpectedly",
            service_id,
            exc_info=True,
        )


async def effective_runner_of(runner_choice: UUID | None) -> UUID | None:
    """The runner a service with this own choice runs on now (the default's when None)."""
    async with session() as db:
        return await sandbox_runners.effective_runner_id(db, runner_choice)
