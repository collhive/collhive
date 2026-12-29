"""Definition settings - the ONE owner of ``definition_setting_values`` and the settings API.

A workspace or a service declares ``settings`` (``backend/environments/definition_settings.py``);
an admin sets them in Studio and every call gets them. This module reads the declaration, stores
and validates the values, and hands one call its values:

* the **declaration** is the workspace's live one (``execution_environments.settings``), or the
  service's PUBLISHED version's (``service_revisions.settings``; the draft's while nothing is
  published). It is frozen on a build and on a version, so what a call reads is what was reviewed;
* an **ordinary value** is a row of ``definition_setting_values`` (a missing row is the default),
  one per workspace or service, shared by every build and version, audited as
  ``definition_setting_changed`` with the old and the new value;
* a **secret** is a row of ``environment_secrets`` (a workspace) or ``service_secrets`` (a
  service): write-only, audited by name only. This module never returns a value of one except
  through ``resolve``, the reader a call path uses;
* **an update** that changes the declaration keeps the values by name (``reconcile``): one that no
  longer fits falls back to the default (its row deleted, audited ``definition_setting_reset``
  with the reason, flagged once on the card); a setting the definition dropped keeps its value,
  unused and hidden, and gets it back if the setting returns;
* ``resolve`` is what every call reads, per call and never cached past it.

Every function opens and closes its own session; none runs while a sandbox call is in flight.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select

from backend.db.constants import AdminActionStatus, AdminActionType, McpServerKind
from backend.db.models.configuration import McpServer
from backend.db.models.environments import (
    DefinitionSettingNotice,
    DefinitionSettingValue,
    ExecutionEnvironment,
)
from backend.db.models.services import Service, ServiceRevision
from backend.environments import definition_settings as rules
from backend.environments.definition_settings import SettingValueError
from backend.schemas.definition_settings import (
    SettingNotice,
    SettingsPatch,
    SettingsResponse,
    SettingView,
    UndeclaredSecret,
)
from backend.schemas.execution_environments import ExecutionEnvironmentRefusal
from backend.schemas.tool_services import ServiceRefusal
from backend.services import environment_secrets, service_secrets
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.secret_store import SecretStatus
from backend.telemetry.writer import write_admin_action

_NOT_FOUND = "Workspace or service not found"
_TABLES = ["definition_setting_values"]
_KINDS = {"environment": McpServerKind.ENVIRONMENT, "service": McpServerKind.SERVICE}


@dataclass(frozen=True)
class Resolved:
    """What ONE call gets of a workspace's or service's settings. Never logged or recorded:
    ``secrets`` holds values."""

    #: ``COLLHIVE_SETTING_<NAME>`` -> text, for a workspace (every ordinary setting).
    env: dict[str, str] = field(default_factory=dict)
    #: NAME -> typed value, for a service's ``context.settings``.
    typed: dict[str, Any] = field(default_factory=dict)
    #: NAME -> value of the declared secret settings that are set.
    secrets: dict[str, str] = field(default_factory=dict, repr=False)
    #: The declared, required settings that are not set (a call is refused before dispatch).
    missing: list[Any] = field(default_factory=list)
    #: The definition declares a secret setting (set or not): the workspace takes secrets.
    takes_secrets: bool = False

    @property
    def declared(self) -> bool:
        return bool(self.env or self.typed or self.secrets or self.missing)


@dataclass(frozen=True)
class _Target:
    server_id: UUID
    kind: str  # "environment" | "service"
    raw: list[dict[str, Any]]
    runtime: str | None = None
    has_daemons: bool = False

    @property
    def declaration(self) -> list[Any]:
        return rules.parse_declaration(self.raw)


def _refusal(kind: str, code: str, field_: str, message: str) -> ValidationError:
    model = ExecutionEnvironmentRefusal if kind == "environment" else ServiceRefusal
    return ValidationError(
        message,
        detail=model(code=code, field=field_, message=message).model_dump(),  # type: ignore[arg-type]
    )


async def _target(
    db: Any, server_id: UUID, *, draft: bool = False, kind: str | None = None
) -> _Target:
    server = await db.get(McpServer, server_id)
    if server is None:
        raise NotFoundError(_NOT_FOUND)
    if kind is not None and server.kind != _KINDS[kind]:
        raise NotFoundError(_NOT_FOUND)
    if server.kind == McpServerKind.ENVIRONMENT:
        environment = await db.get(ExecutionEnvironment, server_id)
        if environment is None:
            raise NotFoundError(_NOT_FOUND)
        return _Target(
            server_id,
            "environment",
            list(environment.settings or []),
            has_daemons=bool(environment.daemons),
        )
    if server.kind == McpServerKind.SERVICE:
        service = await db.get(Service, server_id)
        if service is None:
            raise NotFoundError(_NOT_FOUND)
        raw = service.settings
        daemons = service.daemons
        if not draft and service.published_revision_id is not None:
            revision = await db.get(ServiceRevision, service.published_revision_id)
            if revision is not None:
                raw, daemons = revision.settings, revision.daemons
        return _Target(
            server_id,
            "service",
            list(raw or []),
            runtime=service.runtime,
            has_daemons=bool(daemons),
        )
    raise NotFoundError(_NOT_FOUND)


async def _stored_values(db: Any, server_id: UUID) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(DefinitionSettingValue.name, DefinitionSettingValue.value).where(
                DefinitionSettingValue.mcp_server_id == server_id
            )
        )
    ).all()
    return {name: value for name, value in rows}


async def _secret_statuses(db: Any, target: _Target) -> list[SecretStatus]:
    spec = environment_secrets.SPEC if target.kind == "environment" else service_secrets.SPEC
    from backend.services import secret_store

    return await secret_store.list_statuses(spec, db, target.server_id)


# --- the read model ---------------------------------------------------------------------------


async def get_settings(server_id: UUID, kind: str | None = None) -> SettingsResponse:
    """The declaration with every setting's value and state: the card Studio draws.
    ``NotFoundError`` (404). A secret is only ever "set" or not."""
    async with session() as db:
        target = await _target(db, server_id, kind=kind)
        declaration = target.declaration
        stored = await _stored_values(db, server_id)
        statuses = {s.name: s for s in await _secret_statuses(db, target)}
        missing = {s.name for s in rules.needs_setup(declaration, stored, statuses)}
        views: list[SettingView] = []
        for setting in declaration:
            if setting.type == "secret":
                status = statuses.get(setting.name)
                views.append(
                    SettingView(
                        declaration=setting,
                        is_set=status is not None,
                        updated_at=status.updated_at if status else None,
                        needs_setup=setting.name in missing,
                    )
                )
                continue
            value = rules.effective_values([setting], stored)[setting.name]
            views.append(
                SettingView(
                    declaration=setting,
                    value=value,
                    changed=setting.name in stored and value != setting.default,
                    needs_setup=setting.name in missing,
                )
            )
        notices = (
            (
                await db.execute(
                    select(DefinitionSettingNotice)
                    .where(DefinitionSettingNotice.mcp_server_id == server_id)
                    .order_by(DefinitionSettingNotice.name)
                )
            )
            .scalars()
            .all()
        )
        declared_secrets = set(rules.secret_names(declaration))
        return SettingsResponse(
            kind=target.kind,  # type: ignore[arg-type]
            settings=views,
            needs_setup=[s.declaration.name for s in views if s.needs_setup],
            notices=[
                SettingNotice(name=n.name, reason=n.reason, created_at=n.created_at)
                for n in notices
            ],
            undeclared_secrets=[
                UndeclaredSecret(name=s.name, updated_at=s.updated_at)
                for s in statuses.values()
                if target.kind == "service" and s.name not in declared_secrets
            ],
            has_daemons=target.has_daemons,
            takes_secrets=rules.has_secrets(declaration) if target.kind == "environment" else False,
        )


async def needs_setup_ids(server_ids: list[UUID]) -> set[UUID]:
    """Which of the workspaces and services have a required setting that is not set: what the
    list rows show as "Needs setup"."""
    found: set[UUID] = set()
    for server_id in server_ids:
        try:
            if (await get_settings(server_id)).needs_setup:
                found.add(server_id)
        except NotFoundError:
            continue
    return found


# --- writing ------------------------------------------------------------------------------------


def _audit(
    actor: Actor | None, action: AdminActionType, payload: dict[str, Any], kind: str
) -> None:
    write_admin_action(
        admin_user_id=actor.id if actor is not None else None,
        action_type=action,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={"kind": kind, **payload},
        tables_written=_TABLES,
    )


async def update_settings(
    actor: Actor, server_id: UUID, body: SettingsPatch, kind: str | None = None
) -> SettingsResponse:
    """Set (or, with null, reset to the default) ordinary settings, and dismiss notices.
    Values are checked against the declaration: ``ValidationError`` (422) naming the setting and
    the limit, with nothing written. Audited per changed value (``definition_setting_changed``:
    the name, the old and the new value); a value that equals the default is stored as no row."""
    changed: list[tuple[str, Any, Any]] = []
    async with session() as db:
        target = await _target(db, server_id, kind=kind)
        by_name = {s.name: s for s in target.declaration}
        stored = await _stored_values(db, server_id)
        checked: dict[str, Any] = {}
        for name, value in body.values.items():
            setting = by_name.get(name)
            if setting is None:
                raise _refusal(
                    target.kind,
                    "setting_unknown",
                    f"settings.{name}",
                    f"The definition declares no setting {name}.",
                )
            if setting.type == "secret":
                raise _refusal(
                    target.kind,
                    "setting_is_secret",
                    f"settings.{name}",
                    f"{name} is a secret: set it through the secret routes, never as a value.",
                )
            if value is None:
                checked[name] = None
                continue
            try:
                checked[name] = rules.check_value(setting, value)
            except SettingValueError as exc:
                raise _refusal(
                    target.kind, "setting_value_invalid", f"settings.{name}", str(exc)
                ) from exc
        for name, value in checked.items():
            setting = by_name[name]
            old = rules.effective_values([setting], stored)[name]
            new = setting.default if value is None else value
            if value is None or value == setting.default:
                await db.execute(
                    delete(DefinitionSettingValue).where(
                        DefinitionSettingValue.mcp_server_id == server_id,
                        DefinitionSettingValue.name == name,
                    )
                )
            else:
                row = await db.get(DefinitionSettingValue, (server_id, name))
                if row is None:
                    db.add(
                        DefinitionSettingValue(
                            mcp_server_id=server_id, name=name, value=value, updated_by=actor.id
                        )
                    )
                else:
                    row.value = value
                    row.updated_by = actor.id
                    row.updated_at = (await db.execute(select(_now()))).scalar_one()
            # A setting an admin sets again is no longer news.
            await db.execute(
                delete(DefinitionSettingNotice).where(
                    DefinitionSettingNotice.mcp_server_id == server_id,
                    DefinitionSettingNotice.name == name,
                )
            )
            if new != old:
                changed.append((name, old, new))
        if body.dismiss_notices:
            await db.execute(
                delete(DefinitionSettingNotice).where(
                    DefinitionSettingNotice.mcp_server_id == server_id,
                    DefinitionSettingNotice.name.in_(body.dismiss_notices),
                )
            )
        await db.commit()
        kind = target.kind
    for name, old, new in changed:
        _audit(
            actor,
            AdminActionType.DEFINITION_SETTING_CHANGED,
            {"server_id": str(server_id), "name": name, "old": old, "new": new},
            kind,
        )
    return await get_settings(server_id, kind)


def _now():  # noqa: ANN202 - a SQL expression
    from sqlalchemy import func

    return func.now()


async def set_secret(
    actor: Actor, server_id: UUID, name: str, value: str, kind: str | None = None
) -> SecretStatus:
    """Set the value of a secret setting the definition declares (write-only; audited by name
    only: ``environment_secret_set`` / ``service_secret_set``)."""
    async with session() as db:
        target = await _target(db, server_id, kind=kind)
    if name not in rules.secret_names(target.declaration):
        raise _refusal(
            target.kind,
            "setting_not_secret",
            "name",
            f"The definition declares no secret setting {name}.",
        )
    store = environment_secrets if target.kind == "environment" else service_secrets
    status = await store.set_secret(actor, server_id, name, value)
    await _dismiss(server_id, name)
    return status


async def clear_secret(actor: Actor, server_id: UUID, name: str, kind: str | None = None) -> None:
    """Clear a secret setting's value. ``NotFoundError`` (404) when it is not set."""
    async with session() as db:
        target = await _target(db, server_id, kind=kind)
    if name not in rules.secret_names(target.declaration):
        raise _refusal(
            target.kind,
            "setting_not_secret",
            "name",
            f"The definition declares no secret setting {name}.",
        )
    store = environment_secrets if target.kind == "environment" else service_secrets
    await store.clear_secret(actor, server_id, name)


async def _dismiss(server_id: UUID, name: str) -> None:
    async with session() as db:
        await db.execute(
            delete(DefinitionSettingNotice).where(
                DefinitionSettingNotice.mcp_server_id == server_id,
                DefinitionSettingNotice.name == name,
            )
        )
        await db.commit()


# --- an update keeps the values by name -----------------------------------------------------------


async def reconcile(actor: Actor | None, server_id: UUID) -> list[str]:
    """After the declaration changed (the draft's, for a service): keep every value by name. A
    value that no longer fits its setting (another type, outside a narrowed range, a removed
    choice, too long) falls back to the default: its row is deleted, audited
    ``definition_setting_reset`` with the reason, and flagged once on the card. A setting the
    definition dropped is left alone (kept, unused, hidden). Returns the names reset."""
    reset: list[tuple[str, str, Any]] = []
    async with session() as db:
        target = await _target(db, server_id, draft=True)
        by_name = {s.name: s for s in target.declaration}
        stored = await _stored_values(db, server_id)
        for name, value in stored.items():
            setting = by_name.get(name)
            if setting is None or setting.type == "secret":
                continue
            try:
                rules.check_value(setting, value)
            except SettingValueError as exc:
                reason = exc.message
                reset.append((name, reason, value))
                await db.execute(
                    delete(DefinitionSettingValue).where(
                        DefinitionSettingValue.mcp_server_id == server_id,
                        DefinitionSettingValue.name == name,
                    )
                )
                notice = await db.get(DefinitionSettingNotice, (server_id, name))
                if notice is None:
                    db.add(
                        DefinitionSettingNotice(mcp_server_id=server_id, name=name, reason=reason)
                    )
                else:
                    notice.reason = reason
        await db.commit()
        kind = target.kind
    for name, reason, old in reset:
        _audit(
            actor,
            AdminActionType.DEFINITION_SETTING_RESET,
            {"server_id": str(server_id), "name": name, "reason": reason, "old": old},
            kind,
        )
    return [name for name, _reason, _old in reset]


# --- what a call reads -------------------------------------------------------------------------


async def resolve(server_id: UUID, *, load_secrets: bool = True) -> Resolved:
    """The settings ONE call gets, read now (never cached past the call): the env of a
    workspace's ordinary settings, a service's typed ``context.settings``, the values of the
    declared secret settings that are set, and the required settings that are still missing.
    ``NotFoundError`` when the server is gone. A definition with no settings resolves to nothing.
    *load_secrets* False leaves the secret values out (the caller only needs what is missing)."""
    async with session() as db:
        target = await _target(db, server_id)
        declaration = target.declaration
        if not declaration:
            return Resolved()
        stored = await _stored_values(db, server_id)
        statuses = [s.name for s in await _secret_statuses(db, target)]
    values = rules.effective_values(declaration, stored)
    secrets: dict[str, str] = {}
    secret_names = rules.secret_names(declaration)
    if load_secrets and secret_names:
        loaded = (
            await environment_secrets.load_values(server_id)
            if target.kind == "environment"
            else await service_secrets.load_values(server_id)
        )
        secrets = {name: loaded[name] for name in secret_names if name in loaded}
    missing = rules.needs_setup(declaration, stored, statuses)
    return Resolved(
        # A workspace tool gets it per call; a service's daemons get it in their start
        # environment (never a secret: those stay out of every daemon).
        env=rules.environment_for(declaration, values),
        typed=rules.typed_values(declaration, values) if target.kind == "service" else {},
        secrets=secrets,
        missing=missing,
        takes_secrets=bool(secret_names),
    )
