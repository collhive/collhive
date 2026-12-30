"""Studio Assistant tools for the settings a workspace or a service declares.

``get_definition_settings`` is read-only (the declaration, each value, whether each secret is set,
what needs setup - never a secret's value). The three writers are ``mutating=True``, so each goes
through the confirm gate: ``set_definition_settings`` (ordinary values, null resets one to its
default), ``set_definition_secret`` (the value is a ``secret_args`` field: kept out of the trace,
the card and the audit, scrubbed from the conversation once the turn ends) and
``clear_definition_secret``. Each is a thin adapter over ``backend.services.definition_settings``.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage, service_route
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.definition_settings import SettingsPatch, SettingsResponse
from backend.services import definition_settings
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails

_PAGE_BY_ROUTE = UiEffect(navigate=Ref("result.route"))


def _route(kind: str, record_id: UUID) -> str:
    if kind == "service":
        return service_route(record_id)
    return f"{ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS]}/{record_id}"


class RecordInput(BaseModel):
    """The id of a workspace (execution environment) or a service."""

    record_id: UUID


class SetSettingsInput(BaseModel):
    record_id: UUID
    # Setting name -> its new value; null puts the setting back to its default.
    values: dict[str, Any]


class SecretInput(BaseModel):
    record_id: UUID
    name: str
    value: str


class ClearSecretInput(BaseModel):
    record_id: UUID
    name: str


@admin_tool(
    name="get_definition_settings",
    mutating=False,
    input_model=RecordInput,
    description=(
        "(Tools page, Workspaces or Services, Settings.) "
        "Read the settings a workspace or a service declares, by its id: each one's declaration "
        "(name, label, help, type and limits, default), its value now and whether it differs "
        "from the default, and for a secret setting only whether it is set (a value cannot be "
        "read back by anyone). needs_setup names the required settings that are not set: until "
        "an admin sets them the tool cannot be used. Read-only."
    ),
)
async def get_definition_settings(args: RecordInput, *, actor: Actor) -> SettingsResponse:
    return await definition_settings.get_settings(args.record_id)


async def _set_details(args: SetSettingsInput, *, actor: Actor) -> ConfirmDetails:
    current = await definition_settings.get_settings(args.record_id)
    by_name = {s.declaration.name: s for s in current.settings}
    rows = [
        [name, str(by_name[name].value) if name in by_name else "(not declared)", str(value)]
        for name, value in args.values.items()
    ]
    return ConfirmDetails(
        columns=["Setting", "Now", "After"],
        rows=rows,
        notes=["Takes effect on the next call. A null value puts the setting back to its default."],
    )


@admin_tool(
    name="set_definition_settings",
    mutating=True,
    input_model=SetSettingsInput,
    confirm_details=_set_details,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Workspaces or Services, Settings.) "
        "Set the ordinary (not secret) settings of a workspace or a service: values maps each "
        "setting's name to its new value (boolean, integer or number, a choice, text or a list "
        "of text, as its declaration says; null resets it to its default). A value outside the "
        "declared limits is refused naming the setting and the limit. Secret settings are set "
        "with set_definition_secret. Takes effect on the next call. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if declined, "
        "nothing changes."
    ),
)
async def set_definition_settings(args: SetSettingsInput, *, actor: Actor) -> dict[str, Any]:
    result = await definition_settings.update_settings(
        actor, args.record_id, SettingsPatch(values=args.values)
    )
    return {
        "needs_setup": result.needs_setup,
        "record_id": str(args.record_id),
        "route": _route(result.kind, args.record_id),
    }


async def _secret_details(args: SecretInput, *, actor: Actor) -> ConfirmDetails:
    """By name and length only: the card never holds the value."""
    return ConfirmDetails(
        columns=["", "Value"],
        rows=[
            ["Secret setting", args.name],
            ["Value", f"{len(args.value)} characters (not shown)"],
        ],
        notes=[
            "It is stored encrypted and can never be read back. Calls use it from their next call."
        ],
    )


@admin_tool(
    name="set_definition_secret",
    mutating=True,
    secret_args=("value",),
    input_model=SecretInput,
    confirm_details=_secret_details,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Workspaces or Services, Settings.) "
        "Set (create or replace) a secret setting of a workspace or a service by its name, to "
        "the value the admin gave you in this conversation. Only a setting the definition "
        "declares as a secret can be set. The value is stored encrypted and can never be read "
        "back; it is kept out of the audit, the trace and the confirm card and removed from the "
        "conversation once this turn ends: never repeat it, and never call this with a value "
        "the admin did not give you. Takes effect on the next call. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if declined, "
        "nothing is stored."
    ),
)
async def set_definition_secret(args: SecretInput, *, actor: Actor) -> dict[str, Any]:
    stored = await definition_settings.set_secret(actor, args.record_id, args.name, args.value)
    kind = (await definition_settings.get_settings(args.record_id)).kind
    return {
        "name": stored.name,
        "updated_at": stored.updated_at.isoformat(),
        "route": _route(kind, args.record_id),
    }


@admin_tool(
    name="clear_definition_secret",
    mutating=True,
    input_model=ClearSecretInput,
    on_success_ui=_PAGE_BY_ROUTE,
    description=(
        "(Tools page, Workspaces or Services, Settings.) "
        "Clear (delete) a secret setting's value by name. Calls fail until it is set again if "
        "the setting is required. Takes effect on the next call. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if declined, "
        "nothing changes."
    ),
)
async def clear_definition_secret(args: ClearSecretInput, *, actor: Actor) -> dict[str, Any]:
    await definition_settings.clear_secret(actor, args.record_id, args.name)
    kind = (await definition_settings.get_settings(args.record_id)).kind
    return {"cleared": True, "name": args.name, "route": _route(kind, args.record_id)}
