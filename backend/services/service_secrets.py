"""Service secrets - the ONE owner of ``service_secrets``.

A service's code needs values the author must not paste into the source: an API
key for the system it calls, a connection string. They are **named, per service,
encrypted, shared by every version of it and write-only**:

- ``set_secret`` stores the value (``pgp_sym_encrypt`` with the platform key, the
  way every platform credential is stored). ``list_secrets`` returns only the
  name, that it is set and when - no function here returns a value to a person,
  and no response schema has a field for one. The only reader of values is
  ``load_values``, called by the service call path to put them in the call's
  stdin payload (``context.secrets["NAME"]``), never into an environment
  variable, argv, a file name or a row.
- Setting or clearing is audited **by name only** (``service_secret_set`` /
  ``service_secret_cleared``). It takes effect on the next call: values are read
  per call, so no new version is needed and no container is restarted.
- ``referenced_names`` lists the names a source reads (a static scan of
  ``context.secrets["NAME"]`` / ``.get("NAME")``, and ``.NAME`` in Node), so the
  page and the Admin Assistant can say which are still missing. It is a
  convenience, not a declaration: a name built at run time is not seen.

Every function opens and closes its own session; none runs while a sandbox call
is in flight.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from backend.constants import (
    SERVICE_SECRET_NAME_PATTERN,
    SERVICE_SECRET_SCRUB_MIN_CHARS,
    SERVICE_SECRETS_MAX,
)
from backend.db.constants import (
    AdminActionType,
    McpServerKind,
    ServiceNetworkAccess,
    ServiceRuntime,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import Service, ServiceSecret
from backend.environments.stdio_mcp_spec import LaunchSpecError, parse_launch_spec
from backend.schemas.tool_services import ServiceRefusal
from backend.services import secret_store, service_sessions
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.secret_store import SecretStatus, redact_secrets
from backend.telemetry.writer import write_admin_action

_NOT_FOUND = "Service not found"
_NAME_RE = re.compile(rf"^{SERVICE_SECRET_NAME_PATTERN}$")
_PY_REF_RE = re.compile(
    rf"""\bsecrets\s*(?:\.\s*get\s*\(\s*|\[\s*)["'](?P<name>{SERVICE_SECRET_NAME_PATTERN})["']"""
)
_NODE_REF_RE = re.compile(
    rf"""\bsecrets\s*(?:\?\.|\.)\s*(?P<name>{SERVICE_SECRET_NAME_PATTERN})\b(?!\s*\()"""
)


#: A name that says "credential" followed by a long quoted literal on the same line:
#: ``password = "..."``, ``api_key: str = "..."``, ``{ token: "..." }``. A simple
#: pattern on purpose - a warning, never a block.
_CREDENTIAL_LITERAL_RE = re.compile(
    r"""(?i:password|passwd|pwd|secret|token|api[_-]?key|apikey|credential|auth(?!or))\w*"""
    r"""\s*(?::\s*[\w\[\], .|]+)?\s*[:=]\s*["'][^"'\s]{16,}["']"""
)


@dataclass(frozen=True)
class SourceWarning:
    """A line of the source that looks like it holds a credential."""

    line: int
    kind: str  # "stored_secret" | "credential_literal"
    message: str


#: An env variable name that says "credential" (a stdio MCP launch spec's env).
_CREDENTIAL_NAME_RE = re.compile(
    r"(?i)password|passwd|pwd|secret|token|api[_-]?key|apikey|credential|auth(?!or)"
)
_MIN_LITERAL_CHARS = 8


def _stdio_warnings(source: str, values: dict[str, str]) -> list[SourceWarning]:
    """The warnings of a launch spec: an env variable named like a credential set to a fixed
    text instead of a placeholder. A stored secret's value is found by the generic scan."""
    try:
        spec = parse_launch_spec(source)
    except LaunchSpecError:
        return []
    warnings: list[SourceWarning] = []
    lines = source.splitlines()
    for name, template in spec.env.items():
        if (
            _CREDENTIAL_NAME_RE.search(name)
            and "{{" not in template
            and len(template) >= _MIN_LITERAL_CHARS
        ):
            number = next(
                (
                    i
                    for i, line in enumerate(lines, 1)
                    if re.match(rf"\s*{re.escape(name)}\s*:", line)
                ),
                1,
            )
            warnings.append(
                SourceWarning(
                    number,
                    "credential_literal",
                    f"Line {number} sets {name} to a fixed text that looks like a credential. "
                    "Use {{ credential.value }} (the employee's own) or {{ secrets.NAME }} "
                    "(set on the Secrets tab) instead.",
                )
            )
    return warnings


def source_warnings(
    source: str, values: dict[str, str], runtime: str = "python"
) -> list[SourceWarning]:
    """Lines of *source* that look like a credential is written in them: the value
    of one of the service's own secrets (4+ characters), or an obvious
    password/key/token assignment of a long literal. Messages name the secret, never
    its value. Non-blocking: the save goes through."""
    stored = [
        (name, value)
        for name, value in values.items()
        if len(value) >= SERVICE_SECRET_SCRUB_MIN_CHARS
    ]
    stdio = runtime == ServiceRuntime.STDIO_MCP
    warnings: list[SourceWarning] = []
    for number, line in enumerate(source.splitlines(), start=1):
        hit = next((name for name, value in stored if value in line), None)
        if hit is not None:
            use = "{{ secrets." + hit + " }}" if stdio else f'read context.secrets["{hit}"] instead'
            warnings.append(
                SourceWarning(
                    number,
                    "stored_secret",
                    f"Line {number} contains the value of the secret {hit}. Remove it and "
                    + (f"use {use} instead." if stdio else f"{use}."),
                )
            )
        elif not stdio and _CREDENTIAL_LITERAL_RE.search(line):
            warnings.append(
                SourceWarning(
                    number,
                    "credential_literal",
                    f"Line {number} looks like a password, key or token written in the code. "
                    'Put it in the Secrets tab and read it as context.secrets["NAME"].',
                )
            )
    if stdio:
        warnings.extend(_stdio_warnings(source, values))
        warnings.sort(key=lambda w: w.line)
    return warnings


@dataclass(frozen=True)
class SecretsOverview:
    secrets: list[SecretStatus]
    #: Names the draft source reads (a static scan), set or not.
    referenced: list[str]
    #: Referenced names with no stored value.
    missing: list[str]


def _refusal(code: str, field: str, message: str) -> ValidationError:
    """A 422 whose detail is the structured ``ServiceRefusal`` (``{code, field,
    message}``), like every other refusal of the services API."""
    return ValidationError(
        message,
        detail=ServiceRefusal(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def check_name(name: str) -> str:
    """The secret name, or a ``ValidationError`` saying the rule."""
    return secret_store.check_name(SPEC, name)


def _audit(**row) -> None:
    write_admin_action(**row)


SPEC = secret_store.SecretStoreSpec(
    model=ServiceSecret,
    owner_column="service_id",
    set_action=AdminActionType.SERVICE_SECRET_SET,
    cleared_action=AdminActionType.SERVICE_SECRET_CLEARED,
    table="service_secrets",
    max_secrets=SERVICE_SECRETS_MAX,
    refuse=_refusal,
    owner_noun="service",
    audit=_audit,
)


def referenced_names(source: str, runtime: str) -> list[str]:
    """The secret names *source* reads, sorted. A static scan: ``["NAME"]`` and
    ``.get("NAME")`` (Python), ``.NAME`` and ``["NAME"]`` (Node)."""
    if runtime == ServiceRuntime.STDIO_MCP:
        try:
            return parse_launch_spec(source).secret_names()
        except LaunchSpecError:
            return []
    found = {m.group("name") for m in _PY_REF_RE.finditer(source)}
    if runtime == "node":
        found |= {m.group("name") for m in _NODE_REF_RE.finditer(source)}
    return sorted(found)


async def _service_or_404(db, service_id: UUID) -> Service:
    service = await db.get(Service, service_id)
    server = await db.get(McpServer, service_id) if service is not None else None
    if service is None or server is None or server.kind != McpServerKind.SERVICE:
        raise NotFoundError(_NOT_FOUND)
    return service


async def list_secrets(service_id: UUID) -> SecretsOverview:
    """The service's secrets - names and times only - and which names its draft
    source reads that are not set. ``NotFoundError`` (404)."""
    async with session() as db:
        service = await _service_or_404(db, service_id)
        secrets = await secret_store.list_statuses(SPEC, db, service_id)
        referenced = referenced_names(service.source, service.runtime)
        have = {s.name for s in secrets}
        return SecretsOverview(
            secrets=secrets,
            referenced=referenced,
            missing=[name for name in referenced if name not in have],
        )


async def set_secret(actor: Actor, service_id: UUID, name: str, value: str) -> SecretStatus:
    """Create or replace a secret's value. The value is never returned, logged
    or audited; the audit row names the secret only. ``NotFoundError`` (404),
    ``ValidationError`` (422) for a bad name, an empty or oversized value, or
    more than ``SERVICE_SECRETS_MAX`` secrets."""
    secret_store.check_name(SPEC, name)
    secret_store.check_value(SPEC, value)
    async with session() as db:
        # Serialise this service's secret writes: the cap is a count.
        service = (
            await db.execute(
                select(Service)
                .where(Service.id == service_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        server = await db.get(McpServer, service_id) if service is not None else None
        if service is None or server is None or server.kind != McpServerKind.SERVICE:
            raise NotFoundError(_NOT_FOUND)
        # The credential guard, under the service row lock above: a service open
        # to the whole web has no secret, and a switch to it checks for secrets under this lock.
        if service.network_access == ServiceNetworkAccess.PUBLIC_WEB:
            raise _refusal(
                "public_web_with_credential",
                "name",
                "This service reaches any public website, so it cannot have secrets: its "
                "allowlist is what keeps them from being sent anywhere else. Switch its network "
                "to listed hosts or none first.",
            )
        status_ = await secret_store.set_secret(SPEC, db, actor, service_id, name, value)
    # The kept-open processes of a per-user service were started with the old values.
    await service_sessions.end_sessions(service_id)
    return status_


async def clear_secret(actor: Actor, service_id: UUID, name: str) -> None:
    """Delete a secret. ``NotFoundError`` (404) when the service or the secret
    does not exist. Audited by name only."""
    async with session() as db:
        await _service_or_404(db, service_id)
        await secret_store.clear_secret(SPEC, db, actor, service_id, name)
    await service_sessions.end_sessions(service_id)


async def load_values(service_id: UUID) -> dict[str, str]:
    """The decrypted values of the service's secrets, for ONE call's stdin
    payload (``secret_store.load_values``): the only function that returns values."""
    return await secret_store.load_values(SPEC, service_id)


__all__ = [
    "SecretStatus",
    "SecretsOverview",
    "check_name",
    "clear_secret",
    "list_secrets",
    "load_values",
    "redact_secrets",
    "referenced_names",
    "source_warnings",
    "SourceWarning",
    "set_secret",
]
