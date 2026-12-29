"""The secret store shared by a service's secrets and a workspace's.

``service_secrets`` (a service's own secrets, migration 0176) and ``environment_secrets`` (the
values of a workspace's ``secret`` settings, migration 0221) are the same thing on two tables:
**named, encrypted, shared by every version, write-only**. This module is the one implementation
of that thing; the two owners add only what is theirs (the service's source scan and its
network-access guard, the workspace's declaration). Nothing here is copied per owner.

* ``set_secret`` stores a value (``pgp_sym_encrypt`` with the platform key, the way every platform
  credential is stored). The owner calls it with the owner row already locked, and ends whatever
  holds the old value afterwards.
* ``list_statuses`` returns only the name, that it is set and when. No function here returns a
  value to a person and no response schema has a field for one; the only reader of values is
  ``load_values``, called by the call path to put them on a call's stdin, never into an
  environment variable, argv, a file name or a row.
* Setting or clearing is audited **by name only**.
* ``redact_secrets`` is what the Studio Assistant and the audit may see of a text that someone
  pasted a secret into.

Every function opens and closes its own session unless it is given one.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError

from backend.constants import (
    SERVICE_SECRET_NAME_PATTERN,
    SERVICE_SECRET_SCRUB_MIN_CHARS,
    SERVICE_SECRET_VALUE_MAX_BYTES,
)
from backend.db.constants import AdminActionStatus, AdminActionType
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import decrypt_value, encrypt_value
from backend.services.errors import NotFoundError, ValidationError

_NAME_RE = re.compile(rf"^{SERVICE_SECRET_NAME_PATTERN}$")

#: Builds the owner's structured 422 (``{code, field, message}``) from a code, a field and a text.
Refuse = Callable[[str, str, str], ValidationError]


@dataclass(frozen=True)
class SecretStoreSpec:
    """What differs between two owners of a secret table."""

    #: The ORM model: ``owner_column``, ``name``, ``value``, ``created_at``, ``updated_at``,
    #: ``updated_by``.
    model: Any
    #: The owner's column on it (``service_id`` / ``environment_id``), also the audit key.
    owner_column: str
    set_action: AdminActionType
    cleared_action: AdminActionType
    #: The table's name, for the audit row's ``tables_written``.
    table: str
    #: The most secrets one owner may hold.
    max_secrets: int
    #: The owner's own refusal shape.
    refuse: Refuse
    #: "A service has at most N secrets." and the like name the owner in the sentence.
    owner_noun: str
    #: Writes the audit row (the owner's own ``write_admin_action``, looked up at call time).
    audit: Callable[..., None]


@dataclass(frozen=True)
class SecretStatus:
    """What a person may know of a secret: that it exists, and when it was set."""

    name: str
    updated_at: datetime


def redact_secrets(text: str, values: dict[str, str]) -> str:
    """*text* with every stored secret value (4 or more characters) replaced by
    ``[secret NAME]``, longest value first: what the Studio Assistant and the audit may see of
    code that someone pasted a secret into."""
    pairs = sorted(
        (
            (name, value)
            for name, value in values.items()
            if len(value) >= SERVICE_SECRET_SCRUB_MIN_CHARS
        ),
        key=lambda p: len(p[1]),
        reverse=True,
    )
    for name, value in pairs:
        text = text.replace(value, f"[secret {name}]")
    return text


def check_name(spec: SecretStoreSpec, name: str) -> str:
    """The secret name, or the owner's 422 saying the rule."""
    if not _NAME_RE.fullmatch(name):
        raise spec.refuse(
            "secret_name_invalid",
            "name",
            "A secret name is upper-case letters, digits and underscores, starting with a "
            "letter, at most 64 characters (for example API_KEY).",
        )
    return name


def check_value(spec: SecretStoreSpec, value: str) -> None:
    """A value that can be stored: not empty, no NUL, at most ``SERVICE_SECRET_VALUE_MAX_BYTES``."""
    if not value:
        raise spec.refuse("secret_value_required", "value", "A secret needs a value.")
    if "\x00" in value:
        raise spec.refuse(
            "secret_value_invalid", "value", "A secret cannot contain a NUL character."
        )
    if len(value.encode()) > SERVICE_SECRET_VALUE_MAX_BYTES:
        raise spec.refuse(
            "secret_value_too_large",
            "value",
            f"A secret value is at most {SERVICE_SECRET_VALUE_MAX_BYTES // 1024} KiB.",
        )


async def list_statuses(spec: SecretStoreSpec, db: Any, owner_id: UUID) -> list[SecretStatus]:
    """The owner's secrets, names and times only, sorted by name."""
    model = spec.model
    rows = (
        await db.execute(
            select(model.name, model.updated_at)
            .where(getattr(model, spec.owner_column) == owner_id)
            .order_by(model.name)
        )
    ).all()
    return [SecretStatus(name=name, updated_at=updated_at) for name, updated_at in rows]


async def set_secret(
    spec: SecretStoreSpec, db: Any, actor: Actor, owner_id: UUID, name: str, value: str
) -> SecretStatus:
    """Create or replace a secret's value in *db* (the owner row already locked by the caller, who
    holds the cap's serialisation) and audit it by name only. The value is never returned, logged
    or audited."""
    check_name(spec, name)
    check_value(spec, value)
    model = spec.model
    owner = getattr(model, spec.owner_column)
    existing = await db.get(model, (owner_id, name))
    if existing is None:
        count = (
            await db.execute(select(func.count()).select_from(model).where(owner == owner_id))
        ).scalar_one()
        if count >= spec.max_secrets:
            raise spec.refuse(
                "too_many_secrets",
                "name",
                f"A {spec.owner_noun} has at most {spec.max_secrets} secrets.",
            )
    encrypted = await encrypt_value(db, value)
    assert encrypted is not None
    now = (await db.execute(select(func.now()))).scalar_one()
    if existing is None:
        db.add(
            model(
                **{spec.owner_column: owner_id},
                name=name,
                value=encrypted,
                created_at=now,
                updated_at=now,
                updated_by=actor.id,
            )
        )
    else:
        existing.value = encrypted
        existing.updated_at = now
        existing.updated_by = actor.id
    await db.commit()
    spec.audit(
        admin_user_id=actor.id,
        action_type=spec.set_action,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            spec.owner_column: str(owner_id),
            "name": name,
            "replaced": existing is not None,
        },
        tables_written=[spec.table],
    )
    return SecretStatus(name=name, updated_at=now)


async def clear_secret(
    spec: SecretStoreSpec, db: Any, actor: Actor, owner_id: UUID, name: str
) -> None:
    """Delete a secret in *db* (``NotFoundError`` 404 when it is not there) and audit it by name
    only."""
    model = spec.model
    result = await db.execute(
        delete(model)
        .where(getattr(model, spec.owner_column) == owner_id, model.name == name)
        .returning(model.name)
    )
    if result.scalar_one_or_none() is None:
        raise NotFoundError("Secret not found")
    await db.commit()
    spec.audit(
        admin_user_id=actor.id,
        action_type=spec.cleared_action,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={spec.owner_column: str(owner_id), "name": name},
        tables_written=[spec.table],
    )


async def load_values(spec: SecretStoreSpec, owner_id: UUID) -> dict[str, str]:
    """The decrypted values of the owner's secrets, for ONE call's stdin payload. The only
    function that returns values; its callers keep them out of every row, log and model-facing
    text. A value that cannot be decrypted (a rotated key) is left out."""
    model = spec.model
    async with session() as db:
        rows = (
            await db.execute(
                select(model.name, model.value).where(getattr(model, spec.owner_column) == owner_id)
            )
        ).all()
        values: dict[str, str] = {}
        for name, ciphertext in rows:
            try:
                plaintext = await decrypt_value(db, ciphertext)
            except DBAPIError:
                await db.rollback()  # a wrong key raises: this secret is unreadable, skip it
                continue
            if plaintext is not None:
                values[name] = plaintext
        return values


__all__ = [
    "Refuse",
    "SecretStatus",
    "SecretStoreSpec",
    "check_name",
    "check_value",
    "clear_secret",
    "list_statuses",
    "load_values",
    "redact_secrets",
    "set_secret",
]
