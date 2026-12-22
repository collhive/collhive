"""Mutating Admin Control tools over definition sources.

Add, rename, re-address, enable or delete a source, set or clear its bearer token, and refresh its
catalogue now. Each is a thin adapter over ``backend.services.definition_sources`` (the one owner
of sources, the token and the cached catalogue), behind the confirm gate.

**A source's token is typed into the chat** (decision 2026-11-03), like the panel's form: it is a
``secret_args`` field of ``set_definition_source_token`` and of ``create_definition_source`` /
``update_definition_source``. The model necessarily sees it; it is kept out of the trace (only its
length), the confirm frame and the card, the service layer audits only the source's id and name,
and ``agent_ws`` scrubs it from the turn's debug payloads, the answer and the stored prompt once
the turn is over. As in the panel, a create or an update with a token is two steps - the save,
then the token - and a refused token leaves the saved source in place (the error says so).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import UiEffect, admin_tool
from backend.schemas.definition_sources import (
    DefinitionSourceCreate,
    DefinitionSourcePatch,
    DefinitionSourceResponse,
)
from backend.services import definition_sources as sources
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails
from backend.services.errors import ServiceError, ValidationError

_PAGE = ADMIN_PAGE_ROUTES[AdminPage.SYSTEM]
_ON_SYSTEM = UiEffect(navigate=f"{_PAGE}?tab=definition-sources")


def _out(source: DefinitionSourceResponse) -> dict[str, Any]:
    return {**source.model_dump(mode="json"), "route": _PAGE}


def _token_row(token: str | None) -> list[list[str]]:
    return [["Token", f"{len(token)} characters (not shown)"]] if token else []


class CreateDefinitionSourceInput(BaseModel):
    display_name: str
    base_url: str
    enabled: bool = True
    # The bearer token, when the source needs one (a secret value, write-only).
    token: str | None = None


class UpdateDefinitionSourceInput(BaseModel):
    source_id: UUID
    display_name: str | None = None
    base_url: str | None = None
    enabled: bool | None = None
    token: str | None = None


class DefinitionSourceIdInput(BaseModel):
    source_id: UUID


class SetDefinitionSourceTokenInput(BaseModel):
    source_id: UUID
    token: str


async def _create_confirm_details(
    args: CreateDefinitionSourceInput, *, actor: Actor
) -> ConfirmDetails:
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Name", args.display_name],
            ["Address", args.base_url],
            ["Enabled", "yes" if args.enabled else "no"],
            *_token_row(args.token),
        ],
        notes=[
            "Its catalogue is fetched when you refresh it or open Start from a definition.",
            "CollHive will fetch definitions from this address (HTTPS only, public addresses "
            "only)" + (", sending the token as a bearer token." if args.token else "."),
        ],
    )


@admin_tool(
    name="create_definition_source",
    mutating=True,
    secret_args=("token",),
    input_model=CreateDefinitionSourceInput,
    confirm_details=_create_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Add a definition source: display_name (unique, case-insensitively) and base_url (an "
        "HTTPS address that serves index.json and the definition folders), enabled by default. "
        "token is the bearer token if the source needs one - a secret value the admin gave "
        "you: it is stored encrypted, can never be read back, is kept out of the audit, the "
        "trace and the confirm card, and is removed from the conversation after this turn; "
        "never repeat it. A token is saved after the source (as the panel does): if it is "
        "refused the source stays. refresh_definition_source then fetches its catalogue. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is added."
    ),
)
async def create_definition_source(
    args: CreateDefinitionSourceInput, *, actor: Actor
) -> dict[str, Any]:
    created = await sources.create_source(
        actor,
        DefinitionSourceCreate(
            display_name=args.display_name, base_url=args.base_url, enabled=args.enabled
        ),
    )
    if args.token:
        created = await _set_token_after_save(actor, created, args.token, verb="added")
    return _out(created)


async def _set_token_after_save(
    actor: Actor, saved: DefinitionSourceResponse, token: str, *, verb: str
) -> DefinitionSourceResponse:
    try:
        return await sources.set_token(actor, saved.id, token)
    except ServiceError as exc:
        # The message is the service's own (never the token); say what was kept.
        raise ValidationError(
            f"The source {saved.display_name!r} was {verb}, but its token was refused: {exc} "
            "Set it again with set_definition_source_token."
        ) from exc


async def _update_confirm_details(
    args: UpdateDefinitionSourceInput, *, actor: Actor
) -> ConfirmDetails:
    current = await sources.get_source(args.source_id)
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
    if args.token:
        rows.append(
            [
                "Token",
                "set" if current.has_token else "none",
                f"{len(args.token)} characters (not shown)",
            ]
        )
    notes = [f"Source: {current.display_name}"]
    if args.base_url and args.base_url != current.base_url:
        notes.append(
            "A new address clears the cached catalogue, and - on another host - the stored token."
        )
    if not rows:
        notes.append("Nothing in this update differs from the source as it is now.")
    return ConfirmDetails(columns=["Setting", "Now", "After"], rows=rows, notes=notes)


@admin_tool(
    name="update_definition_source",
    mutating=True,
    secret_args=("token",),
    input_model=UpdateDefinitionSourceInput,
    confirm_details=_update_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Rename, re-address or enable / disable a definition source by id; only the fields you "
        "give change. A new address on ANOTHER host also clears the stored token (a token set "
        "for one host is never sent to another) and the cached catalogue. token, if given, "
        "replaces the stored bearer token after the other changes (a secret value the admin gave "
        "you: kept out of the audit, the trace and the card, removed from the conversation after "
        "this turn; never repeat it). "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def update_definition_source(
    args: UpdateDefinitionSourceInput, *, actor: Actor
) -> dict[str, Any]:
    patch = {
        k: getattr(args, k)
        for k in ("display_name", "base_url", "enabled")
        if k in args.model_fields_set and getattr(args, k) is not None
    }
    if patch:
        saved = await sources.update_source(actor, args.source_id, DefinitionSourcePatch(**patch))
    else:
        saved = await sources.get_source(args.source_id)
    if args.token:
        saved = await _set_token_after_save(actor, saved, args.token, verb="updated")
    return _out(saved)


async def _delete_confirm_details(args: DefinitionSourceIdInput, *, actor: Actor) -> ConfirmDetails:
    current = await sources.get_source(args.source_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Source", current.display_name],
            ["Address", current.base_url],
            ["Definitions cached", str(current.definition_count or 0)],
        ],
        notes=[
            "Deletes the source, its stored token and its cached catalogue. Records imported "
            "from it keep their provenance (the address it had) but can no longer be updated "
            "from it."
        ],
    )


@admin_tool(
    name="delete_definition_source",
    mutating=True,
    input_model=DefinitionSourceIdInput,
    confirm_details=_delete_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Delete a definition source by id, with its stored token and cached catalogue. Records "
        "already imported from it keep their provenance. MUTATING - blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_definition_source(
    args: DefinitionSourceIdInput, *, actor: Actor
) -> dict[str, Any]:
    await sources.delete_source(actor, args.source_id)
    return {"deleted": True, "source_id": str(args.source_id), "route": _PAGE}


async def _token_confirm_details(
    args: SetDefinitionSourceTokenInput, *, actor: Actor
) -> ConfirmDetails:
    current = await sources.get_source(args.source_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Source", current.display_name],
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
    name="set_definition_source_token",
    mutating=True,
    secret_args=("token",),
    input_model=SetDefinitionSourceTokenInput,
    confirm_details=_token_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Set (or replace) a definition source's bearer token to the value the admin gave you in "
        "this conversation - the same as typing it into the source's form. Printable ASCII, no "
        "spaces. Stored encrypted; it can never be read back by anyone. It is kept out of the "
        "audit, the trace and the confirm card and removed from the conversation after this "
        "turn; never repeat it. The result is the source with has_token true. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is stored."
    ),
)
async def set_definition_source_token(
    args: SetDefinitionSourceTokenInput, *, actor: Actor
) -> dict[str, Any]:
    return _out(await sources.set_token(actor, args.source_id, args.token))


async def _clear_token_confirm_details(
    args: DefinitionSourceIdInput, *, actor: Actor
) -> ConfirmDetails:
    current = await sources.get_source(args.source_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Source", current.display_name],
            ["Token", "stored" if current.has_token else "none"],
        ],
        notes=["A source that needs the token cannot be fetched until one is set again."],
    )


@admin_tool(
    name="clear_definition_source_token",
    mutating=True,
    input_model=DefinitionSourceIdInput,
    confirm_details=_clear_token_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Clear (delete) a definition source's stored bearer token. MUTATING - blocked until "
        "the admin explicitly confirms it in the panel; if declined, nothing changes."
    ),
)
async def clear_definition_source_token(
    args: DefinitionSourceIdInput, *, actor: Actor
) -> dict[str, Any]:
    return _out(await sources.clear_token(actor, args.source_id))


async def _refresh_confirm_details(
    args: DefinitionSourceIdInput, *, actor: Actor
) -> ConfirmDetails:
    current = await sources.get_source(args.source_id)
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Source", current.display_name],
            ["Address", current.base_url],
            ["Sends token", "yes" if current.has_token else "no"],
        ],
        notes=[
            "Fetches the catalogue (index.json) now and caches it. A failed fetch is recorded on "
            "the source."
        ],
    )


@admin_tool(
    name="refresh_definition_source",
    mutating=True,
    input_model=DefinitionSourceIdInput,
    confirm_details=_refresh_confirm_details,
    on_success_ui=_ON_SYSTEM,
    description=(
        "(System page, Definition sources.) "
        "Fetch a definition source's catalogue (index.json) NOW and cache it - a request to the "
        "source's address, with its token if it has one. The answer is the source: fetched_at, "
        "definition_count and, if the fetch failed, fetch_error (a failed fetch is recorded, "
        "not raised). MUTATING (it contacts an external address and records the result) - "
        "blocked until the admin explicitly confirms it in the panel; if declined, nothing "
        "is fetched."
    ),
)
async def refresh_definition_source(
    args: DefinitionSourceIdInput, *, actor: Actor
) -> dict[str, Any]:
    return _out(await sources.refresh_source(args.source_id))
