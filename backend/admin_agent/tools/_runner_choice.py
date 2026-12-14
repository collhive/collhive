"""The Admin Assistant's way to name a sandbox runner on an environment or service.

The REST PATCH reads an explicit ``runner_id: null`` as "follow the default runner" (the UI sends it
deliberately). For the model that would be a trap - in every other optional field of every tool null
or absent means unchanged - so here ``runner_id`` is a runner id or the literal string ``"default"``
(follow the default); null or absent leaves it as it is. The tools convert before they call the
service.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from backend.schemas.sandbox_runners import SandboxRunnerRef
from backend.services import sandbox_runners

#: A runner id, or "default"; null / absent = unchanged (create: follow the default).
RunnerChoice = UUID | Literal["default"] | None

RUNNER_ID_RULE = (
    "runner_id is the sandbox runner it runs on: an id from list_sandbox_runners, or the word "
    '"default" to follow the default runner (which an administrator can change); left out or '
    "null leaves it as it is (a new one follows the default). Its sandboxes run there and its "
    "image is built there. Changing it ends its running sandboxes on the old runner now and "
    "builds the image on the new one before the next call. "
)


def for_create(choice: RunnerChoice) -> UUID | None:
    """The service's ``runner_id`` for a new record: a runner, or None (follow the default)."""
    return None if choice in (None, "default") else UUID(str(choice))


def for_patch(choice: RunnerChoice) -> dict[str, Any]:
    """The patch fields for an update: nothing when unchanged, ``{"runner_id": None}`` for
    "default" (the service reads an explicit null as follow-the-default), else the id."""
    if choice is None:
        return {}
    return {"runner_id": None if choice == "default" else UUID(str(choice))}


async def runner_name(choice: RunnerChoice, current: SandboxRunnerRef | None = None) -> str:
    """How a card names the runner *choice* resolves to."""
    if choice is None:
        return current.display_name if current is not None else "(none configured)"
    if choice == "default":
        listed = (await sandbox_runners.list_runners()).runners
        default = next((r.display_name for r in listed if r.is_default), None)
        return f"Default ({default})" if default else "Default (follows the default runner)"
    listed = (await sandbox_runners.list_runners()).runners
    return next((r.display_name for r in listed if r.id == UUID(str(choice))), str(choice))


# --- the sandbox size -----------------------------------------------------

#: What an environment's or service's size fields mean to the model.
SIZE_RULE = (
    "cpus{memory} are the size its sandboxes ask for; left out, they follow the runner's default "
    "(list_sandbox_runners shows each runner's default and maximum). A value above the runner's "
    "maximum is refused with the numbers, never reduced. Send 0 to clear a size back to the "
    "runner's default; null or absent leaves it as it is. Changes apply to the next sandbox. "
)
ENVIRONMENT_SIZE_RULE = SIZE_RULE.format(memory=", memory_mib and work_mib (MiB)") + (
    "/work and /tmp live in memory: work_mib plus 256 MiB must leave at least 768 MiB of "
    "memory_mib for programs. "
)
SERVICE_SIZE_RULE = SIZE_RULE.format(memory="") + (
    "A service's memory is its own memory_mib, also bounded by the runner's maximum. "
)


def sizes_for_patch(args: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    """The size fields an update sends: only those the model gave a value (null / absent is
    unchanged, unlike the REST patch where null clears), 0 meaning "clear" (None)."""
    out: dict[str, Any] = {}
    for field in fields:
        value = getattr(args, field, None)
        if field in args.model_fields_set and value is not None:
            out[field] = None if value == 0 else value
    return out


def sizes_for_create(args: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    """The size fields a create sends: the ones given, 0 / null meaning the runner's default."""
    return {f: getattr(args, f) or None for f in fields if f in args.model_fields_set}
