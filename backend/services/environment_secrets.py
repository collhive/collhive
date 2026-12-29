"""A workspace's secrets - the ONE owner of ``environment_secrets``.

The values of the ``secret`` settings a workspace's definition declares: **named, per workspace,
encrypted, shared by every build and write-only**. The storage is the shared secret store
(``backend/services/secret_store.py``, the same code as a service's secrets); this module adds
only what is a workspace's own: the row is a workspace, the name must be one the declaration
declares as a secret, and a live session is left alone (a call reads the values afresh).

No function here returns a value to a person; the only reader of values is ``load_values``,
called by the workspace's call path to put them on one declared tool's stdin
(``{"collhive_stdin": 1, "secrets": {...}}``), never into the environment, argv or a file.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from backend.constants import SERVICE_SECRETS_MAX
from backend.db.constants import AdminActionType, McpServerKind
from backend.db.models.configuration import McpServer
from backend.db.models.environments import EnvironmentSecret, ExecutionEnvironment
from backend.environments.definition_settings import declared_secret_names
from backend.schemas.execution_environments import ExecutionEnvironmentRefusal
from backend.services import secret_store
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.secret_store import SecretStatus
from backend.telemetry.writer import write_admin_action

_NOT_FOUND = "Execution environment not found"


def _refusal(code: str, field: str, message: str) -> ValidationError:
    """A 422 whose detail is the structured ``ExecutionEnvironmentRefusal``."""
    return ValidationError(
        message,
        detail=ExecutionEnvironmentRefusal(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def _audit(**row) -> None:
    write_admin_action(**row)


SPEC = secret_store.SecretStoreSpec(
    model=EnvironmentSecret,
    owner_column="environment_id",
    set_action=AdminActionType.ENVIRONMENT_SECRET_SET,
    cleared_action=AdminActionType.ENVIRONMENT_SECRET_CLEARED,
    table="environment_secrets",
    max_secrets=SERVICE_SECRETS_MAX,
    refuse=_refusal,
    owner_noun="workspace",
    audit=_audit,
)


async def _environment_or_404(db, environment_id: UUID) -> ExecutionEnvironment:
    environment = await db.get(ExecutionEnvironment, environment_id)
    server = await db.get(McpServer, environment_id) if environment is not None else None
    if environment is None or server is None or server.kind != McpServerKind.ENVIRONMENT:
        raise NotFoundError(_NOT_FOUND)
    return environment


async def list_secrets(environment_id: UUID) -> list[SecretStatus]:
    """The workspace's secrets - names and times only. ``NotFoundError`` (404)."""
    async with session() as db:
        await _environment_or_404(db, environment_id)
        return await secret_store.list_statuses(SPEC, db, environment_id)


async def set_secret(actor: Actor, environment_id: UUID, name: str, value: str) -> SecretStatus:
    """Create or replace the value of a secret setting the workspace declares. The value is never
    returned, logged or audited; the audit row names the secret only. ``NotFoundError`` (404),
    ``ValidationError`` (422) for a bad name, a name the definition does not declare as a secret,
    an empty or oversized value."""
    secret_store.check_name(SPEC, name)
    secret_store.check_value(SPEC, value)
    async with session() as db:
        # Serialise this workspace's secret writes: the cap is a count.
        environment = (
            await db.execute(
                select(ExecutionEnvironment)
                .where(ExecutionEnvironment.id == environment_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if environment is None or await db.get(McpServer, environment_id) is None:
            raise NotFoundError(_NOT_FOUND)
        if name not in declared_secret_names(environment.settings):
            raise _refusal(
                "setting_not_secret",
                "name",
                f"The workspace's definition does not declare a secret setting {name}.",
            )
        return await secret_store.set_secret(SPEC, db, actor, environment_id, name, value)


async def clear_secret(actor: Actor, environment_id: UUID, name: str) -> None:
    """Delete a secret. ``NotFoundError`` (404) when the workspace or the secret does not exist.
    Audited by name only."""
    async with session() as db:
        await _environment_or_404(db, environment_id)
        await secret_store.clear_secret(SPEC, db, actor, environment_id, name)


async def load_values(environment_id: UUID) -> dict[str, str]:
    """The decrypted values of the workspace's secrets, for ONE call's stdin: the only function
    that returns values (``secret_store.load_values``)."""
    return await secret_store.load_values(SPEC, environment_id)
