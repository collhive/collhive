"""Sandbox runners - the ONE owner of ``sandbox_runners`` and of the answer
to "which runner does this call go to".

A **runner** is a machine that runs environments and services in containers. This module owns:

- **CRUD**, with refusals as ``{code, field, message}`` (422), a taken name as a 409
  ``display_name_taken``, and a runner in use or the default as a 409 naming the records. Audited
  as ``sandbox_runner_created`` / ``_updated`` / ``_deleted`` / ``_token_set`` / ``_token_cleared``
  / ``_default_changed`` - by id and name, the address without userinfo or query, never the token.
- **The token**, write-only like a definition source's: stored with ``pgp_sym_encrypt``,
  re-encrypted by ``rekey_credentials``, never returned (responses carry ``has_token``), never
  logged or audited. It is decrypted by exactly one function (``_endpoint``) and sent to the
  runner's own origin only. **Changing a runner's address to another origin clears its token.**
- **The default**: exactly one while any row exists (a partial unique index and this layer). The
  default is always enabled, cannot be deleted, and a record with no runner of its own follows it.
- **The seed** (``seed_default_runner``): with the table empty and ``SANDBOX_RUNNER_URL`` set, the
  first boot creates the Default runner from ``SANDBOX_RUNNER_URL`` / ``_TOKEN`` / ``_TLS_CA`` and
  gives the live rows made before runners existed that runner. From then on the database is
  authoritative and those variables are ignored by the backend and workers.
- **The implicit default**: with the table empty and the in-process dev runner on
  (``ENVIRONMENTS_ENABLED``), that runner serves every record. It is not a row.
- **Routing**: ``client_for_record`` (new work: a record's own choice, NULL = the current
  default; fails closed when that runner is disabled) and ``client_for_recorded`` (a live thing's
  own runner: a session, a container, a build; the clean-up of a disabled runner included). No
  function falls back to another runner: placement is a security and capacity decision.
- **Health**: ``check_runner`` / ``check_all`` call each runner's health route and store the result
  on its row; ``health_summary`` is what ``GET /api/health`` reports.

No function here holds a database session open across a runner call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from backend.constants import (
    DEFAULT_PLATFORM_VERSION,
    DEFAULT_SANDBOX_MEMORY_MIB,
    SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS,
    SANDBOX_RUNNER_IMPLICIT_NAME,
    SANDBOX_RUNNER_IN_USE_NAMED_MAX,
    SANDBOX_RUNNER_NAME_MAX_LENGTH,
    SANDBOX_RUNNER_TOKEN_MAX_BYTES,
    SANDBOX_RUNNER_URL_MAX_LENGTH,
    SANDBOX_RUNNERS_MAX,
    SANDBOX_RUNNERS_SEED_LOCK_KEY,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    EnvironmentSessionStatus,
    ServiceContainerStatus,
)
from backend.db.models.configuration import McpServer
from backend.db.models.environments import (
    EnvironmentBuild,
    EnvironmentSession,
    ExecutionEnvironment,
    SandboxRunner,
)
from backend.db.models.platform import SystemConfig
from backend.db.models.services import Service, ServiceContainer, ServiceRevision
from backend.environments.sandbox_size import TODAY, SandboxSize
from backend.process_role import resolve_process_roles
from backend.sandbox_runner.client import (
    RunnerEndpoint,
    SandboxRunnerClient,
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
    SandboxRunnerUnavailableError,
    get_runner_client,
)
from backend.sandbox_runner.config import (
    CaPemError,
    SandboxRunnerConfigError,
    check_ca_pem,
    check_runner_base_url,
    embedded_runner_endpoint,
    embedded_runner_wanted,
    resolve_runner_token,
    seed_runner_ca_pem,
    seed_runner_url,
)
from backend.schemas.sandbox_runners import (
    ImplicitSandboxRunner,
    SandboxRunnerConflict,
    SandboxRunnerCreate,
    SandboxRunnerGpu,
    SandboxRunnerInUse,
    SandboxRunnerPatch,
    SandboxRunnerRef,
    SandboxRunnerRefusal,
    SandboxRunnerResponse,
    SandboxRunnersResponse,
    SandboxRunnerUseRecord,
)
from backend.schemas.service_daemons import daemons_memory_mib
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import decrypt_value, encrypt_value
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)
_TABLE = "sandbox_runners"
_NOT_FOUND = "Sandbox runner not found"
_ENDED_SESSION = EnvironmentSessionStatus.ENDED.value
_ENDED_CONTAINER = ServiceContainerStatus.ENDED.value


def refusal(
    code: str, field: str | None, message: str, *, runner_id: str | None = None
) -> ValidationError:
    """A 422 whose detail is the structured ``SandboxRunnerRefusal``; *runner_id* is the runner
    whose limit refused (the portal links to its settings)."""
    return ValidationError(
        message,
        detail=SandboxRunnerRefusal(
            code=code, field=field, message=message, runner_id=runner_id
        ).model_dump(),
    )


def conflict(
    code: str,
    message: str,
    *,
    records: list[SandboxRunnerUseRecord] | None = None,
    more: int = 0,
    live_sessions: int = 0,
    unreleased: int = 0,
    can_force: bool = False,
) -> ConflictError:
    """A 409 whose detail is the structured ``SandboxRunnerConflict``."""
    detail = SandboxRunnerConflict(
        code=code,
        message=message,
        records=records or [],
        more=more,
        live_sessions=live_sessions,
        unreleased=unreleased,
        can_force=can_force,
    )
    return ConflictError(message, detail=detail.model_dump(mode="json"))


def _origin_of(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    return (
        parts.scheme,
        (parts.hostname or "").lower(),
        parts.port or (443 if parts.scheme == "https" else 80),
    )


def audit_url(url: str) -> str:
    """The address as an audit row or a log may carry it: scheme, host and port, path."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


# --- validation ----------------------------------------------------------------------------------


def _checked_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise refusal("name_required", "display_name", "A runner needs a name.")
    if len(name) > SANDBOX_RUNNER_NAME_MAX_LENGTH:
        raise refusal(
            "name_too_long",
            "display_name",
            f"A runner's name is at most {SANDBOX_RUNNER_NAME_MAX_LENGTH} characters.",
        )
    return name


def _checked_url(raw: str) -> str:
    if len((raw or "").strip()) > SANDBOX_RUNNER_URL_MAX_LENGTH:
        raise refusal(
            "url_too_long",
            "base_url",
            f"An address is at most {SANDBOX_RUNNER_URL_MAX_LENGTH} characters.",
        )
    try:
        return check_runner_base_url((raw or "").strip(), source="The address")
    except SandboxRunnerConfigError as exc:
        raise refusal("url_invalid", "base_url", str(exc)) from exc


def _checked_token(raw: str) -> str:
    token = (raw or "").strip()
    if not token:
        raise refusal("token_required", "token", "A token cannot be empty.")
    if len(token.encode()) > SANDBOX_RUNNER_TOKEN_MAX_BYTES:
        raise refusal(
            "token_too_large",
            "token",
            f"A token is at most {SANDBOX_RUNNER_TOKEN_MAX_BYTES} bytes.",
        )
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in token):
        raise refusal(
            "token_invalid", "token", "A token is printable ASCII without spaces or line breaks."
        )
    return token


def _checked_ca(raw: str | None) -> str | None:
    """The PEM text of a certificate authority, validated as certificates (a blank or absent
    value is "no private CA": the system trust store applies). Refused: text that is not PEM, a
    PEM that holds anything but certificates (a private key pasted by mistake never reaches the
    database), a bundle OpenSSL cannot load, or one over ``SANDBOX_RUNNER_TLS_CA_MAX_BYTES``
    (``backend.sandbox_runner.config.check_ca_pem``, shared with the boot seed)."""
    try:
        return check_ca_pem(raw)
    except CaPemError as exc:
        raise refusal(exc.code, "tls_ca", exc.message) from exc


# --- responses -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Records:
    """The records a runner serves: those that chose it (and, for the default, those that follow
    it) and the live sandboxes recorded on it."""

    environments: list[tuple[UUID, str]]
    services: list[tuple[UUID, str]]
    live_sessions: int
    # Containers that hold a sandbox: the live ones AND a replaced one whose sandbox is not yet
    # released (it still counts toward the global ceiling and nothing else would ever sweep it).
    live_containers: int
    # Builds running on the runner (a queued one has no worker under it and goes with the runner).
    builds_in_flight: int = 0

    @property
    def unreleased(self) -> int:
        """The rows that hold a sandbox or a build on the runner: what a forced delete ends."""
        return self.live_sessions + self.live_containers + self.builds_in_flight

    @property
    def counts(self) -> SandboxRunnerInUse:
        return SandboxRunnerInUse(
            environments=len(self.environments),
            services=len(self.services),
            live_sessions=self.live_sessions,
            live_containers=self.live_containers,
        )


async def _records(db, row: SandboxRunner, *, followers: bool = True) -> _Records:
    """What uses *row* (``_Records``). A record with no runner of its own follows the default, so
    for the default row it counts too (*followers* False leaves them out: deleting the LAST
    runner leaves its followers "not configured", it does not wait for them)."""

    def chose(column):
        if row.is_default and followers:
            return or_(column == row.id, column.is_(None))
        return column == row.id

    environments = (
        await db.execute(
            select(ExecutionEnvironment.id, McpServer.display_name)
            .join(McpServer, McpServer.id == ExecutionEnvironment.id)
            .where(chose(ExecutionEnvironment.runner_id))
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
    ).all()
    services = (
        await db.execute(
            select(Service.id, McpServer.display_name)
            .join(McpServer, McpServer.id == Service.id)
            .where(chose(Service.runner_id))
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
    ).all()
    sessions = (
        await db.execute(
            select(func.count())
            .select_from(EnvironmentSession)
            .where(
                EnvironmentSession.runner_id == row.id, EnvironmentSession.status != _ENDED_SESSION
            )
        )
    ).scalar_one()
    containers = (
        await db.execute(
            select(func.count())
            .select_from(ServiceContainer)
            .where(ServiceContainer.runner_id == row.id, ServiceContainer.counts_toward_ceiling())
        )
    ).scalar_one()
    builds = (
        await db.execute(
            select(func.count())
            .select_from(EnvironmentBuild)
            .where(
                EnvironmentBuild.runner_id == row.id,
                # Running only: a queued build has no worker under it and goes with the runner.
                EnvironmentBuild.status == "running",
            )
        )
    ).scalar_one()
    return _Records(
        environments=[(i, n) for i, n in environments],
        services=[(i, n) for i, n in services],
        live_sessions=sessions,
        live_containers=containers,
        builds_in_flight=builds,
    )


def _response(
    row: SandboxRunner, records: _Records, gpus: list[SandboxRunnerGpu]
) -> SandboxRunnerResponse:
    return SandboxRunnerResponse(
        id=row.id,
        display_name=row.display_name,
        base_url=row.base_url,
        has_token=row.token is not None,
        tls_ca=row.tls_ca,
        enabled=row.enabled,
        is_default=row.is_default,
        checked_at=row.checked_at,
        check_ok=row.check_ok,
        check_error=row.check_error,
        reported_runner_id=row.reported_runner_id,
        default_cpus=row.default_cpus,
        default_memory_mib=row.default_memory_mib,
        default_work_mib=row.default_work_mib,
        max_cpus=row.max_cpus,
        max_memory_mib=row.max_memory_mib,
        max_work_mib=row.max_work_mib,
        host_cpus=row.host_cpus,
        host_memory_mib=row.host_memory_mib,
        dedicated=row.dedicated,
        gpus=gpus,
        in_use=records.counts,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _load(db, runner_id: UUID, *, lock: bool = False) -> SandboxRunner:
    query = select(SandboxRunner).where(SandboxRunner.id == runner_id)
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    return row


async def _full(db, row: SandboxRunner) -> SandboxRunnerResponse:
    from backend.services import sandbox_gpus  # lazy: it imports this module

    return _response(row, await _records(db, row), await sandbox_gpus.render_report(db, row))


# --- the implicit default ------------------------------------------------------------------------


def implicit_endpoint() -> RunnerEndpoint | None:
    """The in-process dev runner (``ENVIRONMENTS_ENABLED``, ``all`` mode, development only) as an
    endpoint, or None when this process has none. It is the implicit default while there is no
    runner row; its id is None."""
    try:
        if not embedded_runner_wanted(resolve_process_roles()):
            return None
        url, token = embedded_runner_endpoint()
    except SandboxRunnerConfigError:
        return None
    return RunnerEndpoint(None, SANDBOX_RUNNER_IMPLICIT_NAME, url, token)


# --- the default and the first runner -------------------------------------------------------------


async def _lock_default_changes(db) -> None:
    """Serialise everything that creates the first runner or changes which one is the default
    (the boot seed, ``create_runner``, ``set_default``): the partial unique index would otherwise
    turn a race into a raw IntegrityError. A transaction-level advisory lock, released by the
    commit."""
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SANDBOX_RUNNERS_SEED_LOCK_KEY})


async def lock_default_shared(db) -> None:
    """Hold off any change of which runner is the default until this transaction ends, without
    queueing behind other holders of this lock (the same key as ``_lock_default_changes``, which
    is exclusive): a record that follows the default is being saved against it."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock_shared(:k)"), {"k": SANDBOX_RUNNERS_SEED_LOCK_KEY}
    )


async def _backfill_null_runner(db, runner_id: UUID) -> None:
    """Give the live rows recorded on NO runner (made before runners existed, or on the implicit
    dev runner) the first runner, in the transaction that creates it - the same as the boot seed."""
    for model in (EnvironmentBuild, EnvironmentSession, ServiceContainer):
        await db.execute(update(model).where(model.runner_id.is_(None)).values(runner_id=runner_id))


async def seed_has_run(db=None) -> bool:
    """Whether the Default runner has been seeded (or a first runner created through the API): from
    then on the runner variables never seed again, even from an emptied table."""
    if db is None:
        async with session() as own:
            return await seed_has_run(own)
    return bool(
        (await db.execute(select(SystemConfig.sandbox_runner_seeded).limit(1))).scalar_one_or_none()
    )


async def _mark_seeded(db) -> None:
    """Record that the seed has run, in the caller's transaction."""
    result = await db.execute(update(SystemConfig).values(sandbox_runner_seeded=True))
    if result.rowcount == 0:  # no system_config row yet (a test; the boot seeds it first)
        db.add(
            SystemConfig(
                id=1, platform_version=DEFAULT_PLATFORM_VERSION, sandbox_runner_seeded=True
            )
        )
        await db.flush()


def _integrity_conflict(exc: IntegrityError, name: str | None) -> ConflictError:
    """A 409 for a unique-index violation, saying WHICH rule: another change of the default just
    won (``default_changed``), or the name is taken."""
    if "ux_sandbox_runners_default" in str(exc):
        return conflict(
            "default_changed",
            "Another change of the default runner was just made. Try again.",
        )
    return conflict("display_name_taken", f"A sandbox runner named {name!r} already exists")


# --- CRUD ----------------------------------------------------------------------------------------


async def list_runners() -> SandboxRunnersResponse:
    async with session() as db:
        rows = (
            (
                await db.execute(
                    select(SandboxRunner).order_by(
                        SandboxRunner.is_default.desc(),
                        func.lower(SandboxRunner.display_name),
                        SandboxRunner.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        runners = [await _full(db, r) for r in rows]
    implicit = implicit_endpoint() if not runners else None
    return SandboxRunnersResponse(
        runners=runners,
        implicit_default=(
            ImplicitSandboxRunner(display_name=implicit.name, base_url=implicit.base_url)
            if implicit is not None
            else None
        ),
    )


async def get_runner(runner_id: UUID) -> SandboxRunnerResponse:
    async with session() as db:
        return await _full(db, await _load(db, runner_id))


_SIZE_FIELDS = (
    "default_cpus",
    "default_memory_mib",
    "default_work_mib",
    "max_cpus",
    "max_memory_mib",
    "max_work_mib",
)


async def largest_service_memory(db) -> int:
    """The largest container memory a service asks for (``services.memory_mib`` plus its daemons'
    memory, the larger of the draft's and the published revision's; a service may ask for up to
    16 GiB): a new runner's memory maximum is never below it, so no service is left on a runner
    it does not fit."""
    largest = (
        await db.execute(select(func.coalesce(func.max(Service.memory_mib), 0)))
    ).scalar_one()
    with_daemons = (
        await db.execute(
            select(Service.memory_mib, Service.daemons, ServiceRevision.daemons)
            .outerjoin(ServiceRevision, ServiceRevision.id == Service.published_revision_id)
            .where(or_(Service.daemons.is_not(None), ServiceRevision.daemons.is_not(None)))
        )
    ).all()
    for memory_mib, draft, published in with_daemons:
        largest = max(
            largest, memory_mib + max(daemons_memory_mib(draft), daemons_memory_mib(published))
        )
    return largest


def _sizes_from(
    sent: dict[str, object], *, defaults: SandboxSize, maximum: SandboxSize
) -> tuple[SandboxSize, SandboxSize]:
    """The default and maximum sizes after applying the size fields of *sent* (a field not sent
    keeps the value in *defaults* / *maximum*)."""

    def pick(name: str, current: int) -> int:
        value = sent.get(name)
        return current if value is None else value  # type: ignore[return-value]

    return (
        SandboxSize(
            pick("default_cpus", defaults.cpus),
            pick("default_memory_mib", defaults.memory_mib),
            pick("default_work_mib", defaults.work_mib),
        ),
        SandboxSize(
            pick("max_cpus", maximum.cpus),
            pick("max_memory_mib", maximum.memory_mib),
            pick("max_work_mib", maximum.work_mib),
        ),
    )


async def create_runner(actor: Actor, body: SandboxRunnerCreate) -> SandboxRunnerResponse:
    """Add a runner (the first one is the default). ``ValidationError`` (422) for a refused name,
    address or CA, a first runner that is disabled (the default is always enabled), or more than
    ``SANDBOX_RUNNERS_MAX``; ``ConflictError`` (409) when the name is taken (case-insensitively)."""
    name = _checked_name(body.display_name)
    url = _checked_url(body.base_url)
    ca = _checked_ca(body.tls_ca)
    async with session() as db:
        await _lock_default_changes(db)
        count = (await db.execute(select(func.count()).select_from(SandboxRunner))).scalar_one()
        if count >= SANDBOX_RUNNERS_MAX:
            raise refusal(
                "too_many_runners",
                None,
                f"There can be at most {SANDBOX_RUNNERS_MAX} sandbox runners.",
            )
        first = count == 0
        if first and not body.enabled:
            raise refusal(
                "default_must_be_enabled",
                "enabled",
                "The first runner is the default, and the default is always enabled.",
            )
        from backend.services import sandbox_sizes  # lazy: it imports this module

        # Today's size unless sent; the memory maximum never below a service already set.
        service_memory = await largest_service_memory(db)
        default_size, max_size = _sizes_from(
            body.model_dump(),
            defaults=TODAY,
            maximum=SandboxSize(
                TODAY.cpus, max(DEFAULT_SANDBOX_MEMORY_MIB, service_memory), TODAY.work_mib
            ),
        )
        sizes = sandbox_sizes.checked_runner_sizes(name, default_size, max_size)
        row = SandboxRunner(
            id=uuid4(),
            display_name=name,
            base_url=url,
            tls_ca=ca,
            enabled=body.enabled,
            is_default=first,
            dedicated=body.dedicated,
            default_cpus=sizes.default.cpus,
            default_memory_mib=sizes.default.memory_mib,
            default_work_mib=sizes.default.work_mib,
            max_cpus=sizes.maximum.cpus,
            max_memory_mib=sizes.maximum.memory_mib,
            max_work_mib=sizes.maximum.work_mib,
            created_by=actor.id,
            updated_by=actor.id,
        )
        if first:
            from backend.environments.sandbox_gpu import RunnerGpus
            from backend.services import sandbox_gpus  # lazy: it imports this module

            # Followers asking for a GPU need a dedicated default. A new runner has
            # no report yet, so only the flag is judged.
            await sandbox_gpus.refuse_if_misfits(
                db,
                row,
                RunnerGpus(name, dedicated=body.dedicated),
                with_followers=True,
                judge_report=False,
                headline=f"«{name}» would be the default runner, but it is not dedicated to "
                "GPU sandboxes.",
            )
            # It becomes the default: every record with no runner of its own follows it.
            await sandbox_sizes.refuse_if_misfits(
                db,
                row,
                sizes,
                with_followers=True,
                headline=f"«{name}» would be the default runner, but it is too small for records "
                "that follow the default.",
            )
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
        except IntegrityError as exc:
            raise _integrity_conflict(exc, name) from exc
        if first:
            # The seed must never run for an emptied table (the last runner can be deleted). The
            # rows recorded on no runner stay on the implicit dev runner and are swept there: this
            # runner never had those sandboxes or images (the boot seed's backfill is different).
            await _mark_seeded(db)
        await db.commit()
        await db.refresh(row)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SANDBOX_RUNNER_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "runner_id": str(row.id),
                "display_name": row.display_name,
                "base_url": audit_url(row.base_url),
                "has_tls_ca": row.tls_ca is not None,
                "enabled": row.enabled,
                "is_default": row.is_default,
                "dedicated": row.dedicated,
                **_size_payload(row),
            },
            tables_written=[_TABLE],
        )
        return await _full(db, row)


def _size_payload(row: SandboxRunner) -> dict[str, int]:
    """A runner's sizes as the audit row records them."""
    return {name: getattr(row, name) for name in _SIZE_FIELDS}


def _in_use_message(name: str, records: _Records, verb: str) -> str:
    named = [f"«{n}» (environment)" for _i, n in records.environments] + [
        f"«{n}» (service)" for _i, n in records.services
    ]
    shown = named[:SANDBOX_RUNNER_IN_USE_NAMED_MAX]
    parts = []
    if shown:
        extra = len(named) - len(shown)
        parts.append(", ".join(shown) + (f" and {extra} more" if extra else ""))
    if records.live_sessions or records.live_containers:
        live = records.live_sessions + records.live_containers
        parts.append(f"{live} sandbox(es) not yet released")
    if records.builds_in_flight:
        parts.append(f"{records.builds_in_flight} image build(s) in flight")
    return (
        f"The {name} runner is in use by {'; '.join(parts)}, so it cannot be {verb}. "
        "Move them to another runner first."
    )


def _use_records(records: _Records) -> tuple[list[SandboxRunnerUseRecord], int]:
    all_records = [
        SandboxRunnerUseRecord(kind="environment", id=i, display_name=n)
        for i, n in records.environments
    ] + [SandboxRunnerUseRecord(kind="service", id=i, display_name=n) for i, n in records.services]
    shown = all_records[:SANDBOX_RUNNER_IN_USE_NAMED_MAX]
    return shown, len(all_records) - len(shown)


def _refuse_in_use(
    row: SandboxRunner, records: _Records, verb: str, *, force: bool = False
) -> None:
    """Refuse (409 ``runner_in_use``, naming up to ``SANDBOX_RUNNER_IN_USE_NAMED_MAX`` records)
    while a record chose *row* or a sandbox or a build runs on it. *force* (a delete of a runner
    that is gone for good) lets the sandbox rows and builds go - they are ended as part of the
    delete - but never a record that chose it: those must be moved. The detail carries
    ``unreleased`` (how many rows hold a sandbox or a build) and ``can_force`` (only they hold
    it)."""
    has_records = bool(records.environments or records.services)
    if not (has_records or records.unreleased):
        return
    if force and not has_records:
        return
    shown, more = _use_records(records)
    raise conflict(
        "runner_in_use",
        _in_use_message(row.display_name, records, verb),
        records=shown,
        more=more,
        live_sessions=records.live_sessions + records.live_containers,
        unreleased=records.unreleased,
        can_force=verb == "deleted" and not has_records,
    )


async def update_runner(
    actor: Actor, runner_id: UUID, body: SandboxRunnerPatch
) -> SandboxRunnerResponse:
    """Rename, re-address, change the CA or enable / disable a runner. A new address on **another
    origin** clears the token and the last check (a token set for one host is never sent to
    another); disabling the default, or a runner in use, is a 409 naming what holds it."""
    sent = body.model_dump(exclude_unset=True)
    changes = {k: v for k, v in sent.items() if v is not None or k == "tls_ca"}
    async with session() as db:
        row = await _load(db, runner_id, lock=True)
        payload: dict[str, object] = {"runner_id": str(runner_id)}
        if "display_name" in changes:
            row.display_name = _checked_name(changes["display_name"])
            payload["display_name"] = row.display_name
        if "enabled" in changes and changes["enabled"] != row.enabled:
            if not changes["enabled"]:
                if row.is_default:
                    raise conflict(
                        "runner_is_default",
                        f"The {row.display_name} runner is the default and cannot be disabled. "
                        "Make another runner the default first.",
                    )
                _refuse_in_use(row, await _records(db, row), "disabled")
            row.enabled = changes["enabled"]
            payload["enabled"] = row.enabled
        if "tls_ca" in changes:
            ca = _checked_ca(changes["tls_ca"])
            if ca != row.tls_ca:
                row.tls_ca = ca
                payload["has_tls_ca"] = ca is not None
                row.checked_at = row.check_ok = row.check_error = row.reported_runner_id = None
                row.host_cpus = row.host_memory_mib = None
                row.gpus = []
        if "base_url" in changes:
            url = _checked_url(changes["base_url"])
            if url != row.base_url:
                if _origin_of(url) != _origin_of(row.base_url) and row.token is not None:
                    row.token = None
                    payload["token_cleared"] = True
                row.base_url = url
                row.checked_at = row.check_ok = row.check_error = row.reported_runner_id = None
                row.host_cpus = row.host_memory_mib = None
                row.gpus = []
                payload["base_url"] = audit_url(url)
        if "dedicated" in changes and changes["dedicated"] != row.dedicated:
            if not changes["dedicated"]:
                from backend.environments.sandbox_gpu import RunnerGpus
                from backend.services import sandbox_gpus  # lazy: it imports this module

                # Refuse, never leave an environment asking for a GPU on a runner that stops
                # offering it.
                await sandbox_gpus.refuse_if_misfits(
                    db,
                    row,
                    RunnerGpus(row.display_name, dedicated=False, gpus=tuple(row.gpus or ())),
                    with_followers=row.is_default,
                    headline=f"«{row.display_name}» cannot stop being dedicated to GPU sandboxes.",
                )
            row.dedicated = changes["dedicated"]
            payload["dedicated"] = row.dedicated
        size_changes = {k: v for k, v in changes.items() if k in _SIZE_FIELDS}
        if size_changes:
            from backend.services import sandbox_sizes  # lazy: it imports this module

            current = (
                SandboxSize(row.default_cpus, row.default_memory_mib, row.default_work_mib),
                SandboxSize(row.max_cpus, row.max_memory_mib, row.max_work_mib),
            )
            default_size, max_size = _sizes_from(
                size_changes, defaults=current[0], maximum=current[1]
            )
            sizes = sandbox_sizes.checked_runner_sizes(row.display_name, default_size, max_size)
            if (default_size, max_size) != current:
                # Refuse, never leave a record on a runner too small for it.
                await sandbox_sizes.refuse_if_misfits(
                    db,
                    row,
                    sizes,
                    with_followers=row.is_default,
                    headline=f"«{row.display_name}» cannot be made that small: records on it "
                    "need more.",
                )
                row.default_cpus, row.default_memory_mib, row.default_work_mib = (
                    default_size.cpus,
                    default_size.memory_mib,
                    default_size.work_mib,
                )
                row.max_cpus, row.max_memory_mib, row.max_work_mib = (
                    max_size.cpus,
                    max_size.memory_mib,
                    max_size.work_mib,
                )
                payload.update(_size_payload(row))
        if len(payload) > 1:
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor.id
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise _integrity_conflict(exc, changes.get("display_name")) from exc
        await db.refresh(row)
        if len(payload) > 1:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.SANDBOX_RUNNER_UPDATED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload=payload,
                tables_written=[_TABLE],
            )
        return await _full(db, row)


async def delete_runner(actor: Actor, runner_id: UUID, *, force: bool = False) -> None:
    """Delete a runner. Refused (409) while it is the default and another runner exists
    (``runner_is_default``: make another the default first) or in use (``runner_in_use``, naming
    the records and counting the sandboxes and builds that still sit on it). **The last runner can
    be deleted**: environments and services then report "not configured" (or use the dev
    in-process runner), and the env vars never re-seed it (``system_config.sandbox_runner_seeded``).
    Its builds go with it (the images live on its daemon).

    *force* is for a runner that is gone for good (a dead machine nobody can sweep): its
    unreleased sandbox rows (live sessions and containers, a replaced container not yet released)
    are marked ended and released as part of the delete, and the audit row counts them. After the
    commit the runner is asked, best effort (an unreachable one just logs), to delete those
    sandboxes, and the sessions' end is traced. A record that chose the runner still refuses: move
    it first."""
    sandboxes: list[tuple[UUID | None, UUID | None, str]] = []
    endpoint: RunnerEndpoint | None = None
    async with session() as db:
        # Serialised with create_runner / set_default / the seed: whether another runner exists
        # (so whether this one may go as the last) must not change under the delete.
        await _lock_default_changes(db)
        row = await _load(db, runner_id, lock=True)
        others = (
            await db.execute(
                select(func.count()).select_from(SandboxRunner).where(SandboxRunner.id != runner_id)
            )
        ).scalar_one()
        if row.is_default and others:
            raise conflict(
                "runner_is_default",
                f"The {row.display_name} runner is the default and cannot be deleted. "
                "Make another runner the default first.",
            )
        records = await _records(db, row, followers=bool(others))
        _refuse_in_use(row, records, "deleted", force=force)
        ended = records.unreleased if force else 0
        if ended:
            try:
                endpoint = await _endpoint(db, row, with_note=False)
            except SandboxRunnerError:
                endpoint = None  # the token is unreadable: nothing to ask the runner with
            session_rows = (
                await db.execute(
                    select(
                        EnvironmentSession.id,
                        EnvironmentSession.environment_id,
                        EnvironmentSession.sandbox_id,
                    ).where(
                        EnvironmentSession.runner_id == runner_id,
                        EnvironmentSession.status != _ENDED_SESSION,
                    )
                )
            ).all()
            container_rows = (
                await db.execute(
                    select(ServiceContainer.sandbox_id).where(
                        ServiceContainer.runner_id == runner_id,
                        ServiceContainer.sandbox_released_at.is_(None),
                        ServiceContainer.sandbox_id.is_not(None),
                    )
                )
            ).all()
            ended_sessions = [(sid, env) for sid, env, _sb in session_rows]
            sandboxes = [(sid, env, sb) for sid, env, sb in session_rows if sb] + [
                (None, None, sb) for (sb,) in container_rows
            ]
            now = datetime.now(UTC)
            await db.execute(
                update(EnvironmentSession)
                .where(
                    EnvironmentSession.runner_id == runner_id,
                    EnvironmentSession.status != _ENDED_SESSION,
                )
                .values(status=_ENDED_SESSION, ended_reason="admin_stopped", ended_at=now)
            )
            await db.execute(
                update(ServiceContainer)
                .where(
                    ServiceContainer.runner_id == runner_id,
                    ServiceContainer.status != _ENDED_CONTAINER,
                )
                .values(
                    status=_ENDED_CONTAINER,
                    ended_reason="admin_stopped",
                    ended_at=now,
                    sandbox_released_at=now,
                )
            )
            # A replaced one: already ended, its sandbox was the thing not yet released.
            await db.execute(
                update(ServiceContainer)
                .where(
                    ServiceContainer.runner_id == runner_id,
                    ServiceContainer.sandbox_released_at.is_(None),
                )
                .values(sandbox_released_at=now)
            )
        else:
            ended_sessions = []
        name, url = row.display_name, row.base_url
        await db.delete(row)
        await db.commit()
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SANDBOX_RUNNER_DELETED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "runner_id": str(runner_id),
            "display_name": name,
            "base_url": audit_url(url),
            "forced": force,
            "unreleased_ended": ended,
        },
        tables_written=[_TABLE, "environment_builds"],
    )
    if ended:
        await _remove_forced_sandboxes(endpoint, name, sandboxes, ended_sessions)


async def _remove_forced_sandboxes(
    endpoint: RunnerEndpoint | None,
    name: str,
    sandboxes: list[tuple[UUID | None, UUID | None, str]],
    ended_sessions: list[tuple[UUID, UUID]],
) -> None:
    """After a forced delete committed: trace each ended session and ask the (deleted) runner,
    with the endpoint captured before the delete, to remove the sandboxes it ended. Best effort and
    bounded: an unreachable runner (the usual reason for the force) just logs. Never raises."""
    from backend.constants import ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS
    from backend.db.constants import EnvironmentSessionEndReason
    from backend.services.environment_sessions import trace_session_ended

    for session_id, environment_id in ended_sessions:
        trace_session_ended(session_id, environment_id, EnvironmentSessionEndReason.ADMIN_STOPPED)
    if endpoint is None or not sandboxes:
        return
    try:
        async with asyncio.timeout(ENVIRONMENT_SESSION_CLEANUP_TIMEOUT_SECONDS):
            client = get_runner_client(endpoint)
            for _sid, _env, sandbox_id in sandboxes:
                try:
                    await client.remove_sandbox(sandbox_id)
                except SandboxRunnerError as exc:
                    logger.warning(
                        "could not delete sandbox %s of the deleted %s runner (%s)",
                        sandbox_id[:12],
                        name,
                        exc,
                    )
    except TimeoutError:
        logger.warning("deleting the sandboxes of the deleted %s runner timed out", name)
    except Exception:  # noqa: BLE001 - the delete has committed; nothing here may fail it
        logger.warning(
            "deleting the sandboxes of the deleted %s runner failed", name, exc_info=True
        )


async def set_token(actor: Actor, runner_id: UUID, token: str) -> SandboxRunnerResponse:
    """Store the runner's access token (replacing any). Audited by id and name only."""
    value = _checked_token(token)
    async with session() as db:
        row = await _load(db, runner_id, lock=True)
        row.token = await encrypt_value(db, value)
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor.id
        await db.commit()
        await db.refresh(row)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SANDBOX_RUNNER_TOKEN_SET,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"runner_id": str(runner_id), "display_name": row.display_name},
            tables_written=[_TABLE],
        )
        return await _full(db, row)


async def clear_token(actor: Actor, runner_id: UUID) -> SandboxRunnerResponse:
    async with session() as db:
        row = await _load(db, runner_id, lock=True)
        had = row.token is not None
        row.token = None
        if had:
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor.id
        await db.commit()
        await db.refresh(row)
        if had:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.SANDBOX_RUNNER_TOKEN_CLEARED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={"runner_id": str(runner_id), "display_name": row.display_name},
                tables_written=[_TABLE],
            )
        return await _full(db, row)


async def set_default(actor: Actor, runner_id: UUID) -> SandboxRunnerResponse:
    """Make a runner the default (it must be enabled). Records with no runner of their own follow
    it from now on: their image is built there, and new sessions start there."""
    async with session() as db:
        await _lock_default_changes(db)
        row = await _load(db, runner_id, lock=True)
        if not row.enabled:
            raise refusal(
                "runner_disabled",
                None,
                f"The {row.display_name} runner is disabled: enable it before making it the "
                "default.",
            )
        if row.is_default:
            return await _full(db, row)
        from backend.services import sandbox_gpus, sandbox_sizes  # lazy: they import this module

        # The environments with no runner of their own follow the default: refuse, never leave
        # one asking for a GPU the new default does not give...
        await sandbox_gpus.refuse_if_misfits(
            db,
            row,
            sandbox_gpus.gpus_of(row),
            with_followers=True,
            headline=f"«{row.display_name}» cannot be the default runner.",
        )
        # ...nor on a runner too small for it.
        await sandbox_sizes.refuse_if_misfits(
            db,
            row,
            sandbox_sizes.sizes_of(row),
            with_followers=True,
            headline=f"«{row.display_name}» cannot be the default runner: records that follow "
            "the default need more.",
        )
        # ...nor leave a service's stored data behind: a service with no runner of its own that
        # holds data (or whose usage is unknown) would silently start empty on the new default.
        from backend.services import service_storage  # lazy: it imports this module

        stuck = [
            (name, why)
            for name, service in (
                await db.execute(
                    select(McpServer.display_name, Service)
                    .join(Service, Service.id == McpServer.id)
                    .where(Service.runner_id.is_(None))
                    .order_by(func.lower(McpServer.display_name))
                )
            ).all()
            if (why := service_storage.move_refusal_for(service)) is not None
        ]
        if stuck:
            names = ", ".join(f"«{name}»" for name, _ in stuck[:5])
            more = f" and {len(stuck) - 5} more" if len(stuck) > 5 else ""
            raise refusal(
                "service_storage_data_present",
                None,
                f"«{row.display_name}» cannot be the default runner: {names}{more} "
                f"{'follows' if len(stuck) == 1 else 'follow'} the default and "
                f"{'keeps' if len(stuck) == 1 else 'keep'} data on the current "
                "one, which is never copied. Delete their stored data, or give them a runner of "
                "their own, first.",
            )
        previous = (
            await db.execute(select(SandboxRunner).where(SandboxRunner.is_default.is_(True)))
        ).scalar_one_or_none()
        now = datetime.now(UTC)
        if previous is not None:
            previous.is_default = False
            previous.updated_at = now
            await db.flush()
        row.is_default = True
        row.updated_at = now
        row.updated_by = actor.id
        # The records with no runner of their own follow the default: their image is built on the
        # new one now (the same as choosing it), so their next call does not wait for a build.
        # Their running sandboxes finish where they started (each is recorded on its runner).
        queued = await _queue_follower_builds(db, actor)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise _integrity_conflict(exc, row.display_name) from exc
        await db.refresh(row)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SANDBOX_RUNNER_DEFAULT_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "runner_id": str(runner_id),
                "display_name": row.display_name,
                "previous_runner_id": str(previous.id) if previous is not None else None,
                "previous_display_name": previous.display_name if previous is not None else None,
                "builds_queued": queued,
            },
            tables_written=[_TABLE, "environment_builds"] if queued else [_TABLE],
        )
        return await _full(db, row)


async def _queue_follower_builds(db, actor: Actor) -> int:
    """Queue the build of every environment and service that follows the default on the (new)
    default runner, in the caller's transaction; a service's published version's image too.
    Returns how many builds were queued (an already queued or running one counts as queued)."""
    from backend.services import environment_builds, service_revisions  # lazy: they import this

    count = 0
    for environment in (
        (
            await db.execute(
                select(ExecutionEnvironment).where(ExecutionEnvironment.runner_id.is_(None))
            )
        )
        .scalars()
        .all()
    ):
        await environment_builds.queue_build(db, environment, actor.id)
        count += 1
    for service in (
        (await db.execute(select(Service).where(Service.runner_id.is_(None)))).scalars().all()
    ):
        await environment_builds.queue_build(db, service, actor.id)
        count += 1
        if await service_revisions.queue_published_image(db, service) is not None:
            count += 1
    return count


# --- the seed ------------------------------------------------------------------------------------


async def seed_default_runner() -> bool:
    """With no runner row and ``SANDBOX_RUNNER_URL`` set, create the **Default** runner from
    ``SANDBOX_RUNNER_URL``, ``SANDBOX_RUNNER_TOKEN`` and the PEM read from ``SANDBOX_RUNNER_TLS_CA``
    (when set), and give the live rows made before runners existed (builds, sessions, containers:
    ``runner_id`` NULL) that runner - one transaction, so there is never a Default without its
    backfill. Logged once. With a row already there it does nothing (the database is
    authoritative; those variables are seed-only). Returns whether it seeded."""
    if await seed_has_run():
        return False  # a leftover value is ignored (the boot says so), even a malformed one
    url = seed_runner_url()
    if url is None:
        return False
    token = resolve_runner_token()
    ca_pem = seed_runner_ca_pem()  # validated as certificates (a SandboxRunnerConfigError if not)
    async with session() as db:
        # Several replicas boot together: one seeds, the others find a row.
        await _lock_default_changes(db)
        if (
            await db.execute(select(func.count()).select_from(SandboxRunner))
        ).scalar_one() or await seed_has_run(db):
            await db.commit()  # releases the lock
            return False
        row = SandboxRunner(
            id=uuid4(),
            display_name="Default",
            base_url=url,
            token=await encrypt_value(db, token),
            tls_ca=ca_pem,
            enabled=True,
            is_default=True,
            # Today's sizes; the memory maximum keeps every service memory already set.
            max_memory_mib=max(DEFAULT_SANDBOX_MEMORY_MIB, await largest_service_memory(db)),
        )
        db.add(row)
        await db.flush()
        await _backfill_null_runner(db, row.id)
        await _mark_seeded(db)
        await db.commit()
    logger.info(
        "Seeded the Default sandbox runner from SANDBOX_RUNNER_URL (%s%s). From now on the runners "
        "are managed under System, Sandbox runners; SANDBOX_RUNNER_URL, SANDBOX_RUNNER_TOKEN and "
        "SANDBOX_RUNNER_TLS_CA are ignored by the backend and the workers.",
        audit_url(url),
        ", with its CA" if ca_pem else "",
    )
    return True


# --- a record's choice ---------------------------------------------------------------------------


async def check_choice(db, runner_id: UUID | None) -> None:
    """Refuse (422) a runner choice that names no runner or a disabled one. None (follow the
    default) is always a valid choice."""
    if runner_id is None:
        return
    row = await db.get(SandboxRunner, runner_id)
    if row is None:
        raise refusal("runner_not_found", "runner_id", "That sandbox runner does not exist.")
    if not row.enabled:
        raise refusal(
            "runner_disabled",
            "runner_id",
            f"The {row.display_name} runner is disabled: enable it, or choose another runner.",
        )


async def runner_label(db, runner_id: UUID | None) -> dict[str, str | None]:
    """A runner as an audit row names it: id and name (the implicit dev runner and "no row"
    have neither)."""
    if runner_id is None:
        return {"id": None, "name": None}
    row = await db.get(SandboxRunner, runner_id)
    return {"id": str(runner_id), "name": row.display_name if row is not None else None}


def _gpu_ref(gpu: dict) -> SandboxRunnerGpu:
    return SandboxRunnerGpu(
        id=str(gpu.get("id")),
        vendor=gpu.get("vendor"),
        model=str(gpu.get("model") or ""),
        memory_mib=gpu.get("memory_mib"),
    )


def _ref(row: SandboxRunner) -> SandboxRunnerRef:
    return SandboxRunnerRef(
        id=row.id,
        display_name=row.display_name,
        is_default=row.is_default,
        enabled=row.enabled,
        check_ok=row.check_ok,
        check_error=row.check_error,
        checked_at=row.checked_at,
        default_cpus=row.default_cpus,
        default_memory_mib=row.default_memory_mib,
        default_work_mib=row.default_work_mib,
        max_cpus=row.max_cpus,
        max_memory_mib=row.max_memory_mib,
        max_work_mib=row.max_work_mib,
        dedicated=row.dedicated,
        # Without who holds each (that is the runner's own page).
        gpus=[_gpu_ref(g) for g in row.gpus or ()],
    )


async def runner_refs(
    db, record_runner_ids: Iterable[UUID | None]
) -> dict[UUID | None, SandboxRunnerRef | None]:
    """Where records with these runner choices run now, for their responses: a record's own
    choice resolves to that runner, None to the current default - or, with no runner row, to the
    in-process dev runner (an unnamed id), or to nothing (not configured)."""
    wanted = set(record_runner_ids)
    rows = {
        r.id: r
        for r in (
            await db.execute(
                select(SandboxRunner).where(
                    or_(
                        SandboxRunner.id.in_([i for i in wanted if i is not None]),
                        SandboxRunner.is_default.is_(True),
                    )
                )
            )
        )
        .scalars()
        .all()
    }
    default = next((r for r in rows.values() if r.is_default), None)
    refs: dict[UUID | None, SandboxRunnerRef | None] = {}
    for record_runner_id in wanted:
        if record_runner_id is not None:
            row = rows.get(record_runner_id)
            refs[record_runner_id] = _ref(row) if row is not None else None
        elif default is not None:
            refs[None] = _ref(default)
        else:
            implicit = implicit_endpoint()
            refs[None] = (
                SandboxRunnerRef(
                    id=None,
                    display_name=implicit.name,
                    is_default=True,
                    enabled=True,
                    check_ok=None,
                )
                if implicit is not None
                else None
            )
    return refs


# --- routing -------------------------------------------------------------------------------------


def _ago(moment: datetime) -> str:
    seconds = max(0, int((datetime.now(UTC) - moment).total_seconds()))
    if seconds < 90:
        return "a minute ago" if seconds >= 45 else "moments ago"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} minutes ago"
    hours = round(minutes / 60)
    return f"{hours} hours ago" if hours < 48 else f"{round(hours / 24)} days ago"


def _check_note(row: SandboxRunner) -> str:
    if row.check_ok is False and row.checked_at is not None:
        error = (row.check_error or "").strip()
        error = (error[:200] + "…") if len(error) > 200 else error
        return f" (last checked {_ago(row.checked_at)}{': ' + error if error else ''})"
    return ""


async def _endpoint(db, row: SandboxRunner, *, with_note: bool = True) -> RunnerEndpoint:
    """The only place a runner's token is decrypted."""
    token = ""
    name = row.display_name
    if row.token is not None:
        try:
            # A savepoint: a wrong key raises, and that must not poison the session (or expire
            # the other rows of a sweep).
            async with db.begin_nested():
                token = (await decrypt_value(db, row.token)) or ""
        except DBAPIError as exc:
            raise SandboxRunnerUnavailableError(
                f"The {name} runner's access token cannot be read (the platform key "
                "changed); set it again."
            ) from exc
    return RunnerEndpoint(
        runner_id=row.id,
        name=row.display_name,
        base_url=row.base_url,
        token=token,
        ca_pem=row.tls_ca,
        updated_at=row.updated_at,
        check_note=_check_note(row) if with_note else "",
    )


async def default_runner_id(db) -> UUID | None:
    """The default runner's id, None while there is no runner row."""
    return (
        await db.execute(select(SandboxRunner.id).where(SandboxRunner.is_default.is_(True)))
    ).scalar_one_or_none()


async def effective_runner_id(db, record_runner_id: UUID | None) -> UUID | None:
    """The runner a record with *record_runner_id* runs on now: its own choice, else the current
    default (None: no runner row at all, the implicit dev runner or nothing)."""
    if record_runner_id is not None:
        return record_runner_id
    return await default_runner_id(db)


def _disabled(row: SandboxRunner) -> SandboxRunnerUnavailableError:
    return SandboxRunnerUnavailableError(
        f"The {row.display_name} runner is disabled, so nothing can run on it. An administrator "
        "can enable it, or move this record to another runner."
    )


async def endpoint_for_record(record_runner_id: UUID | None) -> RunnerEndpoint:
    """The runner for NEW work of a record (a session start, a service call, a build to queue):
    its own choice, else the current default, else the implicit dev runner. Fails closed -
    ``SandboxRunnerNotConfiguredError`` with nothing configured, ``SandboxRunnerUnavailableError``
    naming a disabled one - and never falls back to another runner."""
    async with session() as db:
        runner_id = await effective_runner_id(db, record_runner_id)
        if runner_id is None:
            implicit = implicit_endpoint()
            if implicit is None:
                raise SandboxRunnerNotConfiguredError()
            return implicit
        row = await db.get(SandboxRunner, runner_id)
        if row is None:  # a FK makes it unreachable for a record's own choice
            raise SandboxRunnerNotConfiguredError()
        if not row.enabled:
            raise _disabled(row)
        return await _endpoint(db, row)


async def endpoint_recorded(
    recorded_runner_id: UUID | None, *, allow_disabled: bool
) -> RunnerEndpoint:
    """The runner a LIVE thing was recorded on (a session, a container, a build): later calls,
    file transfers and clean-up go here, never to the record's current choice. NULL is the
    implicit dev runner. *allow_disabled* is for clean-up and the sweeps (a disabled runner still
    gets them); a later call or a build on a disabled runner fails closed."""
    if recorded_runner_id is None:
        implicit = implicit_endpoint()
        if implicit is None:
            raise SandboxRunnerNotConfiguredError()
        return implicit
    async with session() as db:
        row = await db.get(SandboxRunner, recorded_runner_id)
        if row is None:
            raise SandboxRunnerNotConfiguredError()
        if not row.enabled and not allow_disabled:
            raise _disabled(row)
        return await _endpoint(db, row)


async def client_for_record(record_runner_id: UUID | None) -> SandboxRunnerClient:
    """The client for new work of a record (``endpoint_for_record``)."""
    return get_runner_client(await endpoint_for_record(record_runner_id))


async def client_for_recorded(
    recorded_runner_id: UUID | None, *, allow_disabled: bool
) -> SandboxRunnerClient:
    """The client for the runner a live thing was recorded on (``endpoint_recorded``)."""
    return get_runner_client(
        await endpoint_recorded(recorded_runner_id, allow_disabled=allow_disabled)
    )


async def sweep_runner_ids() -> list[UUID | None]:
    """Every runner the housekeeping sweeps and the reconciliation visit: every row - **disabled
    included, so nothing is left running** - and the implicit dev runner (None) when it is
    available and there is no row, or rows are still recorded on it (made before the first runner
    was added; the first runner created through the API takes them over, but a row can outlive
    that). Empty when nothing is configured."""
    async with session() as db:
        ids = list(
            (await db.execute(select(SandboxRunner.id).order_by(SandboxRunner.created_at)))
            .scalars()
            .all()
        )
        recorded_on_none = False
        if ids and implicit_endpoint() is not None:
            recorded_on_none = bool(
                (
                    await db.execute(
                        select(EnvironmentSession.id)
                        .where(
                            EnvironmentSession.runner_id.is_(None),
                            EnvironmentSession.status != _ENDED_SESSION,
                        )
                        .limit(1)
                    )
                ).first()
                or (
                    await db.execute(
                        select(ServiceContainer.id)
                        .where(
                            ServiceContainer.runner_id.is_(None),
                            ServiceContainer.counts_toward_ceiling(),
                        )
                        .limit(1)
                    )
                ).first()
            )
    if ids:
        return [*ids, None] if recorded_on_none else ids
    return [None] if implicit_endpoint() is not None else []


async def runner_problem(record_runner_id: UUID | None) -> str | None:
    """Why NEW work of a record cannot go to its runner at all, as a plain sentence for an admin,
    or None when the runner can be tried: no runner configured, or the record's runner disabled.
    An unreachable runner is not judged here (the call's own failure names it)."""
    try:
        await endpoint_for_record(record_runner_id)
    except (SandboxRunnerNotConfiguredError, SandboxRunnerUnavailableError) as exc:
        return str(exc)
    return None


async def unavailable_reason(record_runner_id: UUID | None, *, kind: str) -> str | None:
    """``runner_problem`` as a sentence for the MODEL, for the chokepoint's backstop and the
    dispatches (a call of an environment or service, *kind*): not configured is the fixed
    "not available" message; a disabled runner is named. Fails closed: never another runner."""
    from backend.constants import ENVIRONMENTS_UNAVAILABLE_MESSAGE, SERVICES_UNAVAILABLE_MESSAGE

    try:
        await endpoint_for_record(record_runner_id)
    except SandboxRunnerNotConfiguredError:
        return (
            ENVIRONMENTS_UNAVAILABLE_MESSAGE
            if kind == "environment"
            else SERVICES_UNAVAILABLE_MESSAGE
        )
    except SandboxRunnerUnavailableError as exc:
        return f"{exc} Tell the user the tool could not be used and continue without it."
    return None


async def unavailable_reason_for_server(server_id: UUID, *, kind: str) -> str | None:
    """``unavailable_reason`` for the environment or service whose ``mcp_servers`` id is
    *server_id* (its sidecar names its runner choice): the chokepoint's backstop, before a call is
    dispatched. None when the sidecar is gone too (the dispatch refuses that itself)."""
    async with session() as db:
        model = ExecutionEnvironment if kind == "environment" else Service
        found = (await db.execute(select(model.runner_id).where(model.id == server_id))).first()
    if found is None:
        return None
    return await unavailable_reason(found[0], kind=kind)


# --- health --------------------------------------------------------------------------------------


def _clip_error(message: str) -> str:
    message = " ".join(message.split())
    if len(message) <= SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS:
        return message
    return message[: SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS - 1] + "…"


@dataclass(frozen=True)
class _Probe:
    ok: bool
    error: str | None
    reported_runner_id: str | None
    # The Docker host's capacity as /healthz reported it (None from a runner that predates it).
    host_cpus: int | None = None
    host_memory_mib: int | None = None
    # The GPUs /healthz reported, as stored. None: this check brought no report
    # (it failed), so the last good one stays.
    gpus: list[dict] | None = None


async def _probe(endpoint: RunnerEndpoint) -> _Probe:
    """One call to the runner's health route. Never raises."""
    try:
        health = await get_runner_client(endpoint).health()
    except SandboxRunnerError as exc:
        return _Probe(False, _clip_error(str(exc)), None)
    except Exception:  # noqa: BLE001 - one runner's failure must not stop the others' checks
        logger.warning(
            "the health check of runner %s failed unexpectedly", endpoint.name, exc_info=True
        )
        return _Probe(False, "The check failed unexpectedly.", None)
    if health.status != "ok":
        return _Probe(
            False,
            f"The {endpoint.name} runner is up but cannot reach Docker, so no sandbox can start.",
            health.runner_id,
        )
    return _Probe(
        True,
        None,
        health.runner_id,
        health.host_cpus,
        health.host_memory_mib,
        [g.model_dump(mode="json") for g in health.gpus],
    )


async def _store_check(runner_id: UUID, probe: _Probe, address: str, updated_at: datetime) -> None:
    async with session() as db:
        row = await db.get(SandboxRunner, runner_id, with_for_update=True)
        if row is None or row.base_url != address or row.updated_at != updated_at:
            return  # deleted or edited meanwhile: the result is for another address or token
        # Not `updated_at`: a check changes no setting, and the cached client is keyed on it.
        row.checked_at = datetime.now(UTC)
        row.check_ok = probe.ok
        row.check_error = probe.error
        row.reported_runner_id = probe.reported_runner_id
        row.host_cpus = probe.host_cpus
        row.host_memory_mib = probe.host_memory_mib
        if probe.gpus is not None:
            row.gpus = probe.gpus
        await db.commit()


async def check_runner(runner_id: UUID) -> SandboxRunnerResponse:
    """The "Check now": call the runner's health route and store the result on its row (it is
    returned, not raised). ``NotFoundError`` (404)."""
    async with session() as db:
        row = await _load(db, runner_id)
        endpoint = await _endpoint_or_unreadable(db, row)
        address, updated_at = row.base_url, row.updated_at
    probe = await _probe_endpoint(endpoint)
    await _store_check(runner_id, probe, address, updated_at)
    return await get_runner(runner_id)


async def _endpoint_or_unreadable(db, row: SandboxRunner) -> RunnerEndpoint | SandboxRunnerError:
    try:
        return await _endpoint(db, row, with_note=False)
    except SandboxRunnerError as exc:
        return exc


async def _probe_endpoint(endpoint: RunnerEndpoint | SandboxRunnerError) -> _Probe:
    if isinstance(endpoint, SandboxRunnerError):
        return _Probe(False, _clip_error(str(endpoint)), None)
    return await _probe(endpoint)


async def check_all() -> int:
    """Check every runner now (the housekeeping loop's pass); returns how many were checked."""
    async with session() as db:
        rows = (await db.execute(select(SandboxRunner))).scalars().all()
        targets = [
            (r.id, r.base_url, r.updated_at, await _endpoint_or_unreadable(db, r)) for r in rows
        ]
    probes = await asyncio.gather(*(_probe_endpoint(t[3]) for t in targets))
    for (runner_id, address, updated_at, _endpoint), probe in zip(targets, probes, strict=True):
        await _store_check(runner_id, probe, address, updated_at)
    return len(targets)


async def health_summary() -> tuple[bool, str | None]:
    """``(ok, first failing runner's name)`` for ``GET /api/health``: not ok when any **enabled**
    runner that records use (a record on it - the default's include every record that follows
    it - or a live sandbox) failed its last check. Informational, like the chat runner."""
    async with session() as db:
        rows = (
            (
                await db.execute(
                    select(SandboxRunner)
                    .where(SandboxRunner.enabled.is_(True), SandboxRunner.check_ok.is_(False))
                    .order_by(
                        SandboxRunner.is_default.desc(), func.lower(SandboxRunner.display_name)
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            records = await _records(db, row)
            if (
                records.environments
                or records.services
                or records.live_sessions
                or records.live_containers
            ):
                return False, row.display_name
    return True, None
