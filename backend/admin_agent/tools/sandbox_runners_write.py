"""Mutating Admin Control tools over sandbox runners.

Add, change, delete a runner, set or clear its access token, and make one the default. Each is a
thin adapter over ``backend.services.sandbox_runners`` (the one owner of runners, their token and
their health), behind the confirm gate.

**A runner's token is typed into the chat** (like a definition source's, decision 2026-11-03): it
is a ``secret_args`` field of ``set_sandbox_runner_token`` and of ``create_sandbox_runner`` /
``update_sandbox_runner``. The model necessarily sees it; it is kept out of the trace (only its
length), the confirm frame and the card, the service layer audits only the runner's id and name,
and ``agent_ws`` scrubs it from the turn's debug payloads, the answer and the stored prompt once
the turn is over. As in the panel, a create or an update with a token is two steps - the save,
then the token - and a refused token leaves the saved runner in place (the error says so).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import UiEffect, admin_tool
from backend.environments.sandbox_gpu import DEDICATED_WARNING
from backend.schemas.sandbox_runners import (
    SandboxRunnerCreate,
    SandboxRunnerPatch,
    SandboxRunnerResponse,
)
from backend.services import sandbox_runners as runners
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails
from backend.services.errors import ServiceError, ValidationError

_PAGE = ADMIN_PAGE_ROUTES[AdminPage.SYSTEM]
_ON_SYSTEM = UiEffect(navigate=f"{_PAGE}?tab=sandbox-runners")


def _out(runner: SandboxRunnerResponse) -> dict[str, Any]:
    return {**runner.model_dump(mode="json"), "route": _PAGE}


_SIZE_FIELDS = (
    "default_cpus",
    "default_memory_mib",
    "default_work_mib",
    "max_cpus",
    "max_memory_mib",
    "max_work_mib",
)
#: How the cards label a runner's size.
_SIZE_LABELS = {
    "default_cpus": "Default CPUs",
    "default_memory_mib": "Default memory (MiB)",
    "default_work_mib": "Default work space (MiB)",
    "max_cpus": "Maximum CPUs",
    "max_memory_mib": "Maximum memory (MiB)",
    "max_work_mib": "Maximum work space (MiB)",
}
_SIZE_RULE = (
    "Its sandbox size: default_cpus, default_memory_mib and default_work_mib (MiB) are what an "
    "environment or service that asks for nothing gets; max_cpus, max_memory_mib and "
    "max_work_mib (MiB) are the most one may ask for. CPUs 1 to 64, memory 1024 to 262144 MiB, "
    "work space (/work) 256 to 65536 MiB; each default at most its maximum; /work and /tmp "
    "(256 MiB) live in memory and must leave 768 MiB of the default memory for programs. "
    "Left out, a new runner has today's size (1 CPU, 2048 MiB, 1024 MiB of work space) and an "
    "update leaves it as it is. Lowering a maximum or default below what environments or "
    "services on the runner need is refused, listing them. The runner's host CPUs and memory "
    "(host_cpus, host_memory_mib, from its health check) are shown, not enforced: Docker "
    "refuses a sandbox with more CPUs than the host has. "
)


_DEDICATED_RULE = (
    "dedicated marks the runner's host as kept for GPU sandboxes (default false): a GPU runs "
    "only on a dedicated runner, since a sandbox escape through the GPU driver lands on that "
    "host. Which GPUs a runner offers is set on the host itself (SANDBOX_RUNNER_GPUS) and "
    "checked there at boot; its last health check reports them (gpus). Clearing dedicated "
    "while environments on the runner ask for a GPU is refused, listing them. "
)


def _dedicated_row(value: bool) -> list[str]:
    return ["Dedicated to GPU sandboxes", "yes" if value else "no"]


def _size_rows(args: Any) -> list[list[str]]:
    return [
        [_SIZE_LABELS[f], str(getattr(args, f))]
        for f in _SIZE_FIELDS
        if getattr(args, f, None) is not None
    ]


def _token_row(token: str | None) -> list[list[str]]:
    return [["Token", f"{len(token)} characters (not shown)"]] if token else []


class CreateSandboxRunnerInput(SandboxRunnerCreate):
    # The access token the runner expects (a secret value, write-only).
    token: str | None = None


class UpdateSandboxRunnerInput(SandboxRunnerPatch):
    runner_id: UUID
    token: str | None = None


class SandboxRunnerIdInput(BaseModel):
    runner_id: UUID


class SetSandboxRunnerTokenInput(BaseModel):
    runner_id: UUID
    token: str


async def _create_confirm_details(
    args: CreateSandboxRunnerInput, *, actor: Actor
) -> ConfirmDetails:
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Name", args.display_name],
            ["Address", args.base_url],
            ["Enabled", "yes" if args.enabled else "no"],
            ["Certificate authority", "private CA given" if args.tls_ca else "system trust store"],
            _dedicated_row(args.dedicated),
            *_size_rows(args),
            *_token_row(args.token),
        ],
        notes=[
            *([DEDICATED_WARNING] if args.dedicated else []),
            "CollHive will send commands and the access token to this address: use https:// for "
            "any runner that is not on this host.",
            "The first runner added is the default. It is checked when you press Check now, and "
            "every minute.",
        ],
    )


async def _set_token_after_save(
    actor: Actor, saved: SandboxRunnerResponse, token: str, *, verb: str
) -> SandboxRunnerResponse:
    try:
        return await runners.set_token(actor, saved.id, token)
    except ServiceError as exc:
        # The message is the service's own (never the token); say what was kept.
        raise ValidationError(
            f"The runner {saved.display_name!r} was {verb}, but its token was refused: {exc} "
            "Set it again with set_sandbox_runner_token."
        ) from exc


@admin_tool(
    name="create_sandbox_runner",
    mutating=True,
    secret_args=("token",),
    input_model=CreateSandboxRunnerInput,
    confirm_details=_create_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Add a sandbox runner: display_name (unique, case-insensitively) and base_url (https:// "
        "unless it runs on this host or the internal compose network); optional tls_ca (the PEM "
        "of a private certificate authority its certificate is signed by - certificates only); "
        "enabled by default. The first runner added becomes the default. token is the access "
        "token the runner expects (its own SANDBOX_RUNNER_TOKEN) - a secret value the admin gave "
        "you: it is stored encrypted, can never be read back, is kept out of the audit, the "
        "trace and the confirm card, and is removed from the conversation after this turn; never "
        "repeat it. A token is saved after the runner (as the panel does): if it is refused the "
        "runner stays. check_sandbox_runner then checks it. "
        f"{_DEDICATED_RULE}{_SIZE_RULE}"
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is added."
    ),
)
async def create_sandbox_runner(args: CreateSandboxRunnerInput, *, actor: Actor) -> dict[str, Any]:
    created = await runners.create_runner(
        actor,
        SandboxRunnerCreate(
            display_name=args.display_name,
            base_url=args.base_url,
            tls_ca=args.tls_ca,
            enabled=args.enabled,
            dedicated=args.dedicated,
            **{f: getattr(args, f) for f in _SIZE_FIELDS if getattr(args, f) is not None},
        ),
    )
    if args.token:
        created = await _set_token_after_save(actor, created, args.token, verb="added")
    return _out(created)


async def _update_confirm_details(
    args: UpdateSandboxRunnerInput, *, actor: Actor
) -> ConfirmDetails:
    current = await runners.get_runner(args.runner_id)
    rows: list[list[str]] = []
    for label, now, new in (
        ("Name", current.display_name, args.display_name),
        ("Address", current.base_url, args.base_url),
        (
            "Enabled",
            "yes" if current.enabled else "no",
            None if args.enabled is None else ("yes" if args.enabled else "no"),
        ),
    ):
        if new is not None and new != now:
            rows.append([label, now, new])
    if args.dedicated is not None and args.dedicated != current.dedicated:
        rows.append(
            [
                "Dedicated to GPU sandboxes",
                "yes" if current.dedicated else "no",
                "yes" if args.dedicated else "no",
            ]
        )
    for field in _SIZE_FIELDS:
        new_size = getattr(args, field)
        if new_size is not None and new_size != getattr(current, field):
            rows.append([_SIZE_LABELS[field], str(getattr(current, field)), str(new_size)])
    if "tls_ca" in args.model_fields_set and (args.tls_ca or None) != current.tls_ca:
        rows.append(
            [
                "Certificate authority",
                "private CA" if current.tls_ca else "system trust store",
                "private CA given" if args.tls_ca else "system trust store",
            ]
        )
    if args.token:
        rows.append(
            [
                "Token",
                "set" if current.has_token else "none",
                f"{len(args.token)} characters (not shown)",
            ]
        )
    notes = [f"Runner: {current.display_name}"]
    if args.base_url and args.base_url != current.base_url:
        notes.append("A new address on another host clears the stored token.")
    if args.enabled is False:
        notes.append(
            "A runner that environments or services use, or the default, cannot be disabled."
        )
    if args.dedicated:
        notes.append(DEDICATED_WARNING)
    if args.dedicated is False and current.dedicated:
        notes.append(
            "Refused while environments on this runner ask for a GPU; the error lists them."
        )
    if not rows:
        notes.append("Nothing in this update differs from the runner as it is now.")
    return ConfirmDetails(columns=["Setting", "Now", "After"], rows=rows, notes=notes)


@admin_tool(
    name="update_sandbox_runner",
    mutating=True,
    secret_args=("token",),
    input_model=UpdateSandboxRunnerInput,
    confirm_details=_update_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Rename, re-address, change the certificate authority (tls_ca; null clears it) or enable "
        "/ disable a sandbox runner by id; only the fields you give change. A new address on "
        "ANOTHER host also clears the stored token (a token set for one host is never sent to "
        "another). Disabling a runner that environments, services or running sandboxes use, or "
        "the default, is refused. token, if given, replaces the stored access token after the "
        "other changes (a secret value the admin gave you: kept out of the audit, the trace and "
        "the card, removed from the conversation after this turn; never repeat it). "
        f"{_DEDICATED_RULE}{_SIZE_RULE}"
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def update_sandbox_runner(args: UpdateSandboxRunnerInput, *, actor: Actor) -> dict[str, Any]:
    patch = {
        k: getattr(args, k)
        for k in ("display_name", "base_url", "tls_ca", "enabled", "dedicated", *_SIZE_FIELDS)
        if k in args.model_fields_set and (k == "tls_ca" or getattr(args, k) is not None)
    }
    if patch:
        saved = await runners.update_runner(actor, args.runner_id, SandboxRunnerPatch(**patch))
    else:
        saved = await runners.get_runner(args.runner_id)
    if args.token:
        saved = await _set_token_after_save(actor, saved, args.token, verb="updated")
    return _out(saved)


async def _delete_confirm_details(args: SandboxRunnerIdInput, *, actor: Actor) -> ConfirmDetails:
    current = await runners.get_runner(args.runner_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Runner", current.display_name],
            ["Address", current.base_url],
            [
                "In use by",
                f"{current.in_use.environments} environment(s), {current.in_use.services} "
                f"service(s), {current.in_use.live_sessions + current.in_use.live_containers} "
                "running sandbox(es)",
            ],
        ],
        notes=[
            "Deletes the runner, its stored token and its image builds. A runner that is the "
            "default or that anything uses is refused.",
        ],
    )


@admin_tool(
    name="delete_sandbox_runner",
    mutating=True,
    input_model=SandboxRunnerIdInput,
    confirm_details=_delete_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Delete a sandbox runner by id, with its stored token and image builds. Refused (the "
        "error names the records) while it is the default or an environment, a service or a "
        "running sandbox uses it: move them to another runner first. MUTATING - blocked until "
        "the admin explicitly confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_sandbox_runner(args: SandboxRunnerIdInput, *, actor: Actor) -> dict[str, Any]:
    await runners.delete_runner(actor, args.runner_id)
    return {"deleted": True, "runner_id": str(args.runner_id), "route": _PAGE}


async def _token_confirm_details(
    args: SetSandboxRunnerTokenInput, *, actor: Actor
) -> ConfirmDetails:
    current = await runners.get_runner(args.runner_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Runner", current.display_name],
            ["Address", current.base_url],
            ["Token", f"{len(args.token)} characters (not shown)"],
        ],
        notes=[
            ("This replaces the stored token." if current.has_token else "No token is stored now."),
            "It is stored encrypted, can never be read back, and is sent only to this address "
            "as a bearer token.",
        ],
    )


@admin_tool(
    name="set_sandbox_runner_token",
    mutating=True,
    secret_args=("token",),
    input_model=SetSandboxRunnerTokenInput,
    confirm_details=_token_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Set (or replace) a sandbox runner's access token to the value the admin gave you in "
        "this conversation - the same as typing it into the runner's form (the runner's own "
        "SANDBOX_RUNNER_TOKEN). Printable ASCII, no spaces. Stored encrypted; it can never be "
        "read back by anyone. It is kept out of the audit, the trace and the confirm card and "
        "removed from the conversation after this turn; never repeat it. The result is the "
        "runner with has_token true. MUTATING - blocked until the admin explicitly confirms it "
        "in the panel; if declined, nothing is stored."
    ),
)
async def set_sandbox_runner_token(
    args: SetSandboxRunnerTokenInput, *, actor: Actor
) -> dict[str, Any]:
    return _out(await runners.set_token(actor, args.runner_id, args.token))


async def _clear_token_confirm_details(
    args: SandboxRunnerIdInput, *, actor: Actor
) -> ConfirmDetails:
    current = await runners.get_runner(args.runner_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Runner", current.display_name],
            ["Token", "stored" if current.has_token else "none"],
        ],
        notes=["A runner that needs the token cannot be reached until one is set again."],
    )


@admin_tool(
    name="clear_sandbox_runner_token",
    mutating=True,
    input_model=SandboxRunnerIdInput,
    confirm_details=_clear_token_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Clear (delete) a sandbox runner's stored access token. MUTATING - blocked until the "
        "admin explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def clear_sandbox_runner_token(args: SandboxRunnerIdInput, *, actor: Actor) -> dict[str, Any]:
    return _out(await runners.clear_token(actor, args.runner_id))


async def _default_confirm_details(args: SandboxRunnerIdInput, *, actor: Actor) -> ConfirmDetails:
    current = await runners.get_runner(args.runner_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[["Runner", current.display_name], ["Address", current.base_url]],
        notes=[
            "New environments and services, and every one with no runner of its own, use the "
            "default from now on: their image is built on it and new sandboxes start there. "
            "Sandboxes already running finish on the runner they started on.",
        ],
    )


@admin_tool(
    name="set_default_sandbox_runner",
    mutating=True,
    input_model=SandboxRunnerIdInput,
    confirm_details=_default_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Sandbox runners.) "
        "Make a sandbox runner the default, by id (it must be enabled). New environments and "
        "services use the default, and so does every one that has no runner of its own. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if declined, "
        "nothing changes."
    ),
)
async def set_default_sandbox_runner(args: SandboxRunnerIdInput, *, actor: Actor) -> dict[str, Any]:
    return _out(await runners.set_default(actor, args.runner_id))
