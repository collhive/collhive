"""Mutating Admin Control tools over definitions.

Import a definition (from a catalogue source, or from a file the admin attached to a message) and
apply "Update available" to a service or a workspace. Every tool is a thin adapter over the same
service function the REST route calls, so the rules, refusals and audit rows are identical, and
every one is ``mutating=True``: nothing is written until the admin approves a card that says what
will be created or changed (``confirm_details``), and a decline (or the confirm timeout) means the
handler never runs.

The update tools write exactly what their card showed: the card resolves the version (the one on
offer when it was built) and pins it in ``ConfirmDetails.payload``, so a source that offers a
newer version in between does not change what is applied.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools._chat_files import attached_file
from backend.admin_agent.tools._runner_choice import runner_name
from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage, service_route
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.constants import DEFINITION_UPLOAD_MAX_BYTES, EnvironmentGpu
from backend.environments.build_files import file_host, file_name
from backend.environments.files import human_size
from backend.environments.sandbox_gpu import gpu_ask_text
from backend.environments.sandbox_size import cpus_text, mib_text
from backend.schemas.definition_sources import CatalogPick, CatalogUse, DefinitionUpdatePreview
from backend.schemas.definitions import DefinitionNeeds, DefinitionPreviewResponse
from backend.services import definition_record_updates as updates_service
from backend.services import definition_sources as sources_service
from backend.services import definitions as definitions_service
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails, approved_confirm_details

_ENVIRONMENTS = ADMIN_PAGE_ROUTES[AdminPage.ENVIRONMENTS]
_NAVIGATE_TO_RESULT = UiEffect(navigate=Ref("result.route"))

#: Diff lines on a card (the audit row of the update has the full change).
_CARD_DIFF_LINES = 40


def _record_route(kind: str, server_id: UUID) -> str:
    """The page of an imported or updated record."""
    return service_route(server_id) if kind == "service" else f"{_ENVIRONMENTS}/{server_id}"


def _short(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _listed(values: list[str]) -> str:
    return ", ".join(values) if values else "none"


def _needs_rows(needs: DefinitionNeeds) -> list[list[str]]:
    rows = [
        ["Packages (apt)", _listed(needs.packages)],
        ["Python packages", _listed(needs.pip_packages)],
        ["Node packages", _listed(needs.npm_packages)],
    ]
    if needs.network_allowlist or needs.auth_type is not None:
        rows.append(
            [
                "Network",
                "any public website"
                if needs.network_access == "public_web"
                else _listed(needs.network_allowlist),
            ]
        )
        rows.append(["Sign-in", f"{needs.auth_type or 'none'} ({needs.credential_scope or '-'})"])
        rows.append(["Secrets it reads", _listed(needs.secrets)])
    else:
        rows.append(["Internet access", "yes" if needs.internet_access else "no"])
        rows.append(["Tools", _listed(needs.tools)])
        if needs.files:
            # What the image build downloads, pinned by SHA-256.
            rows.append(
                [
                    f"Downloads {len(needs.files)} file(s) when the image is built",
                    "; ".join(
                        f"{file_name(f.url)} from {file_host(f.url)} to {f.path}"
                        for f in needs.files
                    ),
                ]
            )
    asks = _asks(needs)
    if asks:
        rows.append(["Asks for", asks])
    return rows


def _asks(needs: DefinitionNeeds) -> str:
    """The sandbox size a definition states, or "" when it states none."""
    parts = []
    if needs.cpus is not None:
        parts.append(cpus_text(needs.cpus))
    if needs.memory_mib is not None:
        parts.append(f"{mib_text(needs.memory_mib)} memory")
    if needs.work_mib is not None:
        parts.append(f"{mib_text(needs.work_mib)} work space")
    if needs.gpu != EnvironmentGpu.NONE:
        parts.append(gpu_ask_text(needs.gpu))
    return ", ".join(parts)


async def _runner_row(runner_id: UUID | None) -> list[str]:
    return ["Runs on", await runner_name("default" if runner_id is None else runner_id)]


async def _import_card(
    preview: DefinitionPreviewResponse,
    *,
    record_name: str,
    origin: str,
    runner_id: UUID | None = None,
) -> ConfirmDetails:
    kind = "service" if preview.kind == "service" else "workspace"
    rows = [
        ["Definition", f"{preview.name} ({preview.id})"],
        ["Kind", kind],
        ["Version", preview.version],
        ["From", origin],
        ["Name of the new record", record_name or preview.name],
        await _runner_row(runner_id),
        *_needs_rows(preview.needs),
    ]
    notes = [
        f"Creates the {kind} DISABLED"
        + (" and unpublished" if kind == "service" else "")
        + ": nothing runs until you review it, "
        + ("publish a version and " if kind == "service" else "")
        + "switch it on."
    ]
    if not preview.compatible and preview.incompatible is not None:
        notes.insert(0, f"This CollHive cannot run it: {preview.incompatible.message}")
    return ConfirmDetails(columns=["", "Value"], rows=rows, notes=notes)


# --- import ---------------------------------------------------------------------------------


class UseCatalogDefinitionInput(CatalogUse):
    """``CatalogUse`` as the assistant sends it (the ids come from list_definition_catalog)."""


class ImportDefinitionFileInput(BaseModel):
    # The token of a definition file the admin attached to a message, e.g. "<attachment:2>".
    file: str
    # The new record's name; default: the definition's own.
    display_name: str | None = None
    # The sandbox runner the record is created on: an id from
    # list_sandbox_runners; null = the default runner. A size the definition asks for above that
    # runner's maximum is refused with the numbers - pick a bigger runner.
    runner_id: UUID | None = None


async def _use_confirm_details(args: UseCatalogDefinitionInput, *, actor: Actor) -> ConfirmDetails:
    preview = await sources_service.preview_pick(
        CatalogPick(**args.model_dump(exclude={"display_name", "runner_id"}))
    )
    return await _import_card(
        preview,
        record_name=(args.display_name or "").strip(),
        origin=f"source {args.source_id}",
        runner_id=args.runner_id,
    )


@admin_tool(
    name="use_catalog_definition",
    mutating=True,
    input_model=UseCatalogDefinitionInput,
    confirm_details=_use_confirm_details,
    on_success_ui=_NAVIGATE_TO_RESULT,
    description=(
        "(Tools page, Start from a definition.) "
        "Create a workspace or a service from ONE version of a catalogue definition (source_id, "
        "kind, definition_id, version - from list_definition_catalog; display_name is the new "
        "record's name, default the definition's, unique across every tool source; runner_id "
        "is the sandbox runner it runs on - an id from list_sandbox_runners, null = the default "
        "runner - and a definition that asks for more CPUs, memory or work space than that "
        "runner's maximum is refused with the numbers). The files "
        "are downloaded and verified against the catalogue, then imported as the Import "
        "button does: the record is created DISABLED (a service also unpublished), with the "
        "source recorded as its provenance (so Update available can offer newer versions). "
        "Returns {kind, server_id, route}. The admin's confirm card shows what it is and needs. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is created."
    ),
)
async def use_catalog_definition(
    args: UseCatalogDefinitionInput, *, actor: Actor
) -> dict[str, Any]:
    created = await sources_service.use_pick(actor, CatalogUse(**args.model_dump()))
    return {
        "kind": created.kind,
        "server_id": str(created.server_id),
        "route": _record_route(created.kind, created.server_id),
    }


async def _file_import_confirm_details(
    args: ImportDefinitionFileInput, *, actor: Actor
) -> ConfirmDetails:
    meta, data = await attached_file(
        actor, args.file, max_bytes=DEFINITION_UPLOAD_MAX_BYTES, what="definition"
    )
    preview = await definitions_service.preview_definition(data)
    return await _import_card(
        preview,
        record_name=(args.display_name or "").strip(),
        origin=f"file {meta.name} ({human_size(meta.size)})",
        runner_id=args.runner_id,
    )


@admin_tool(
    name="import_definition_file",
    mutating=True,
    input_model=ImportDefinitionFileInput,
    confirm_details=_file_import_confirm_details,
    on_success_ui=_NAVIGATE_TO_RESULT,
    description=(
        "(Tools page, Import from file.) "
        "Create a workspace or a service from a definition file the admin ATTACHED to a message "
        '(give its token, for example "<attachment:2>"; a zip, or for a workspace a bare '
        "definition.yaml; at most "
        f"{DEFINITION_UPLOAD_MAX_BYTES // 1024} KiB). display_name is the new record's name "
        "(default the definition's, unique across every tool source). runner_id is the sandbox "
        "runner it runs on (an id from list_sandbox_runners; null = the default runner): a "
        "definition that asks for more CPUs, memory or work space than that runner's maximum "
        "is refused with the numbers. The record is created "
        "DISABLED (a service also unpublished), exactly as the Import button does. Returns "
        "{kind, server_id, route}. preview_definition_file says what a file is first. The "
        "admin's confirm card shows what it is and needs. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is created."
    ),
)
async def import_definition_file(
    args: ImportDefinitionFileInput, *, actor: Actor
) -> dict[str, Any]:
    _meta, data = await attached_file(
        actor, args.file, max_bytes=DEFINITION_UPLOAD_MAX_BYTES, what="definition"
    )
    created = await definitions_service.import_definition(
        actor, data, args.display_name, runner_id=args.runner_id
    )
    return {
        "kind": created.kind,
        "server_id": str(created.server_id),
        "route": _record_route(created.kind, created.server_id),
    }


# --- Update available -------------------------------------------------------------------------


class UpdateServiceFromDefinitionInput(BaseModel):
    service_id: UUID
    # Omit for the newest compatible version the source offers.
    version: str | None = None


class ApplyServiceDefinitionSettingsInput(BaseModel):
    service_id: UUID
    version: str
    # Setting groups to apply, from preview_service_update's setting_changes[].field:
    # network_allowlist, auth, call_timeout_seconds, concurrency, lease, lifecycle.
    fields: list[str]


class UpdateWorkspaceFromDefinitionInput(BaseModel):
    environment_id: UUID
    version: str | None = None


def _change_rows(changes) -> list[list[str]]:
    return [[c.label, _short(c.before), _short(c.after)] for c in changes]


def _diff_notes(preview: DefinitionUpdatePreview) -> list[str]:
    if preview.code_diff is None or not preview.code_changed:
        return []
    lines = preview.code_diff.text.splitlines()
    shown = lines[:_CARD_DIFF_LINES]
    if len(lines) > _CARD_DIFF_LINES or preview.code_diff.truncated:
        shown.append(f"... {max(len(lines) - _CARD_DIFF_LINES, 0)} more diff lines")
    return shown


def _update_header(preview: DefinitionUpdatePreview) -> list[list[str]]:
    return [
        ["Definition", f"{preview.definition_id} (from {preview.source_name})"],
        ["Version", f"{preview.current_version} -> {preview.new_version}"],
    ]


async def _service_update_confirm_details(
    args: UpdateServiceFromDefinitionInput, *, actor: Actor
) -> ConfirmDetails:
    preview = await updates_service.preview_update("service", args.service_id, args.version)
    code = ["Code", "now", "changed"] if preview.code_changed else ["Code", "now", "unchanged"]
    rows = [*_update_header(preview), code, *_change_rows(preview.package_changes)]
    notes = _diff_notes(preview)
    notes.append(
        "Saves the new code and packages as a NEW UNPUBLISHED version: employees keep calling "
        "the published one until you publish."
    )
    if preview.setting_changes:
        notes.append(
            "Not applied (live settings, each applied on its own): "
            + ", ".join(c.label for c in preview.setting_changes)
            + "."
        )
    if preview.secrets_missing:
        notes.append("It reads secrets with no value yet: " + ", ".join(preview.secrets_missing))
    return ConfirmDetails(
        columns=["", "Now", "After"],
        rows=rows,
        notes=notes,
        # What the card showed: the handler applies this version, not a newer one.
        payload=preview.new_version,
    )


@admin_tool(
    name="update_service_from_definition",
    mutating=True,
    redact_card=True,
    input_model=UpdateServiceFromDefinitionInput,
    confirm_details=_service_update_confirm_details,
    on_success_ui=_NAVIGATE_TO_RESULT,
    description=(
        "(Tools page, Services tab, Update available.) "
        "Update a service imported from a catalogue definition to a newer version of it "
        "(default: the newest on offer; preview_service_update shows the change): saves the new "
        "code and packages as a NEW UNPUBLISHED version - employees keep calling the "
        "published one - and returns the live settings that differ (setting_changes) without "
        "applying them; apply_service_definition_settings applies chosen ones. The card shows "
        "the code diff and package changes, and the version it shows is the one applied. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def update_service_from_definition(
    args: UpdateServiceFromDefinitionInput, *, actor: Actor
) -> dict[str, Any]:
    approved = approved_confirm_details.get()
    version = approved.payload if approved is not None and approved.payload else args.version
    done = await updates_service.apply_service_update(actor, args.service_id, version)
    return {
        **done.model_dump(mode="json"),
        "route": service_route(args.service_id, "versions"),
    }


async def _settings_confirm_details(
    args: ApplyServiceDefinitionSettingsInput, *, actor: Actor
) -> ConfirmDetails:
    preview = await updates_service.preview_update("service", args.service_id, args.version)
    chosen = [c for c in preview.setting_changes if c.field in set(args.fields)]
    missing = [f for f in dict.fromkeys(args.fields) if f not in {c.field for c in chosen}]
    notes = ["Live settings take effect at once and create no new version."]
    if missing:
        notes.append(
            "These are unknown or already match the version, and the update will be refused: "
            + ", ".join(missing)
        )
    return ConfirmDetails(
        columns=["Setting", "Now", "After"],
        rows=[*_update_header(preview)[1:], *_change_rows(chosen)],
        notes=notes,
    )


@admin_tool(
    name="apply_service_definition_settings",
    mutating=True,
    input_model=ApplyServiceDefinitionSettingsInput,
    confirm_details=_settings_confirm_details,
    on_success_ui=_NAVIGATE_TO_RESULT,
    description=(
        "(Tools page, Services tab, Update available.) "
        "Apply the named live-setting differences of a definition version to a service, each on "
        "its own (fields from preview_service_update's setting_changes[].field: "
        "network_allowlist, auth, call_timeout_seconds, concurrency, lease, lifecycle; version "
        "is required). Settings are not versioned: they take effect on the next call. A "
        "setting that does not exist or already matches is refused. "
        "MUTATING - blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing changes."
    ),
)
async def apply_service_definition_settings(
    args: ApplyServiceDefinitionSettingsInput, *, actor: Actor
) -> dict[str, Any]:
    done = await updates_service.apply_service_settings(
        actor, args.service_id, args.version, args.fields
    )
    return {**done.model_dump(mode="json"), "route": service_route(args.service_id, "settings")}


async def _workspace_update_confirm_details(
    args: UpdateWorkspaceFromDefinitionInput, *, actor: Actor
) -> ConfirmDetails:
    preview = await updates_service.preview_update("workspace", args.environment_id, args.version)
    rows = [
        *_update_header(preview),
        *_change_rows(preview.package_changes),
        *_change_rows(preview.workspace_changes),
    ]
    return ConfirmDetails(
        columns=["", "Now", "After"],
        rows=rows,
        notes=["Applies the new version as one audited change to the workspace."],
        payload=preview.new_version,
    )


@admin_tool(
    name="update_workspace_from_definition",
    mutating=True,
    input_model=UpdateWorkspaceFromDefinitionInput,
    confirm_details=_workspace_update_confirm_details,
    on_success_ui=_NAVIGATE_TO_RESULT,
    description=(
        "(Tools page, Environments tab, Update available.) "
        "Update a workspace (execution environment) imported from a catalogue definition to a "
        "newer version of it (default: the newest on offer; preview_workspace_update shows the "
        "change) as one audited change. The card shows the changes and the version it shows is "
        "the one applied. MUTATING - blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing changes."
    ),
)
async def update_workspace_from_definition(
    args: UpdateWorkspaceFromDefinitionInput, *, actor: Actor
) -> dict[str, Any]:
    approved = approved_confirm_details.get()
    version = approved.payload if approved is not None and approved.payload else args.version
    done = await updates_service.apply_workspace_update(actor, args.environment_id, version)
    return {
        **done.model_dump(mode="json"),
        "route": _record_route("workspace", args.environment_id),
    }
