"""Read-only Admin Control tools over definitions.

A definition is an importable workspace or service (a zip of ``definition.yaml``, a service's entry
file and an optional README). These tools are thin adapters over the same service functions the
REST routes call (``backend.services.definitions``, ``definition_sources``,
``definition_record_updates``), so the rules and refusals are identical:

- ``list_definition_catalog`` / ``preview_catalog_definition``: what the enabled sources offer, and
  what one version is and needs (downloaded, size- and hash-verified; nothing is written);
- ``preview_service_update`` / ``preview_workspace_update``: what "Update available" would change;
- ``preview_definition_file``: what a file the admin attached is and needs;
- ``export_service_definition`` / ``export_workspace_definition``: build the definition zip of a
  record and hand it to the admin's panel as a download (the model sees a token, name and size).

None of them changes configuration, so none asks first. The writes are in ``definitions_write``.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools._chat_files import attached_file, deliver
from backend.admin_agent.tools.registry import admin_tool
from backend.constants import DEFINITION_UPLOAD_MAX_BYTES
from backend.schemas.definition_sources import (
    CatalogPick,
    CatalogResponse,
    DefinitionUpdatePreview,
)
from backend.schemas.definitions import DefinitionPreviewResponse
from backend.services import definition_record_updates as updates_service
from backend.services import definition_sources as sources_service
from backend.services import definitions as definitions_service
from backend.services.actor import Actor


class ListDefinitionCatalogInput(BaseModel):
    kind: Literal["workspace", "service"] | None = None


class PreviewCatalogDefinitionInput(CatalogPick):
    """One version of one definition of one source (the ids come from the catalogue)."""


class PreviewServiceUpdateInput(BaseModel):
    service_id: UUID
    # Omit for the newest compatible version the source offers.
    version: str | None = None


class PreviewWorkspaceUpdateInput(BaseModel):
    environment_id: UUID
    version: str | None = None


class PreviewDefinitionFileInput(BaseModel):
    # The token of a definition file the admin attached to a message, e.g. "<attachment:2>".
    file: str


class ExportServiceDefinitionInput(BaseModel):
    service_id: UUID
    # Default: an id from the display name, version 1.0.0 (what the Export dialog proposes).
    definition_id: str | None = None
    version: str | None = None
    # Export an older version's code instead of the draft.
    revision_id: UUID | None = None


class ExportWorkspaceDefinitionInput(BaseModel):
    environment_id: UUID
    definition_id: str | None = None
    version: str | None = None


@admin_tool(
    name="list_definition_catalog",
    mutating=False,
    input_model=ListDefinitionCatalogInput,
    description=(
        "(Tools page, Start from a definition.) "
        "List the definitions the enabled definition sources offer (workspaces and services), "
        "one kind or both. Each entry has its source (source_id), kind, id, name, summary, the "
        "newest version this CollHive can run (latest_version), every runnable version, the "
        "versions it cannot run and why, and the records already imported from it "
        "(imported_as, with update_available when a newer version is on offer). It reads the "
        "CACHED catalogue and contacts no source: 'sources' says when each was last fetched "
        "(fetched_at, null if never) and how that went (fetch_error); to fetch now, use "
        "refresh_definition_source (it asks the admin first). The ids here are what "
        "preview_catalog_definition and use_catalog_definition take. Read-only."
    ),
)
async def list_definition_catalog(
    args: ListDefinitionCatalogInput, *, actor: Actor
) -> CatalogResponse:
    return await sources_service.get_catalog(args.kind, cached_only=True)


@admin_tool(
    name="preview_catalog_definition",
    mutating=False,
    input_model=PreviewCatalogDefinitionInput,
    description=(
        "(Tools page, Start from a definition.) "
        "Download the listed files of ONE version of a catalogue definition (source_id, kind, "
        "definition_id, version - from list_definition_catalog), verify their size and sha256, "
        "and say what it is and needs: name, description, requires, compatible (and why not), "
        "its files, a service's entry code verbatim, and what importing asks (packages, "
        "network, auth, secrets, tools). Writes nothing - use_catalog_definition imports it. "
        "Read-only."
    ),
)
async def preview_catalog_definition(
    args: PreviewCatalogDefinitionInput, *, actor: Actor
) -> DefinitionPreviewResponse:
    return await sources_service.preview_pick(CatalogPick(**args.model_dump()))


@admin_tool(
    name="preview_service_update",
    mutating=False,
    input_model=PreviewServiceUpdateInput,
    description=(
        "(Tools page, Services tab, Update available.) "
        "What updating a service imported from a catalogue definition to a newer version of it "
        "(default: the newest on offer) would change: the code diff against its draft, the "
        "package differences, the live-setting differences (never applied with the draft) and "
        "the secret names the new version reads that the service has no value for. Writes "
        "nothing. update_service_from_definition applies it. Read-only."
    ),
)
async def preview_service_update(
    args: PreviewServiceUpdateInput, *, actor: Actor
) -> DefinitionUpdatePreview:
    return await updates_service.preview_update("service", args.service_id, args.version)


@admin_tool(
    name="preview_workspace_update",
    mutating=False,
    input_model=PreviewWorkspaceUpdateInput,
    description=(
        "(Tools page, Environments tab, Update available.) "
        "What updating a workspace (execution environment) imported from a catalogue "
        "definition to a newer version (default: the newest on offer) would change: its "
        "packages and image, limits, tools and flags. Writes nothing. "
        "update_workspace_from_definition applies it. Read-only."
    ),
)
async def preview_workspace_update(
    args: PreviewWorkspaceUpdateInput, *, actor: Actor
) -> DefinitionUpdatePreview:
    return await updates_service.preview_update("workspace", args.environment_id, args.version)


@admin_tool(
    name="preview_definition_file",
    mutating=False,
    input_model=PreviewDefinitionFileInput,
    description=(
        "(Tools page, Import from file.) "
        "Say what a definition file the admin ATTACHED to a message is and needs (give its "
        'token, for example "<attachment:2>"; a zip of definition.yaml, a service\'s entry file '
        "and an optional README, or for a workspace a bare definition.yaml): kind, id, name, "
        "version, compatible (and why not), files, a service's entry code verbatim, and what "
        f"importing asks. The file is at most {DEFINITION_UPLOAD_MAX_BYTES // 1024} KiB. "
        "Writes nothing - import_definition_file imports it. Read-only."
    ),
)
async def preview_definition_file(
    args: PreviewDefinitionFileInput, *, actor: Actor
) -> DefinitionPreviewResponse:
    _meta, data = await attached_file(
        actor, args.file, max_bytes=DEFINITION_UPLOAD_MAX_BYTES, what="definition"
    )
    return await definitions_service.preview_definition(data)


@admin_tool(
    name="export_service_definition",
    mutating=False,
    input_model=ExportServiceDefinitionInput,
    description=(
        "(Tools page, Services tab, Export.) "
        "Build the definition zip of a service (its draft code, or the version revision_id "
        "names, with packages, network, auth and limits; never secrets values or credentials) "
        "and hand it to the admin as a DOWNLOAD under your answer. definition_id and version "
        "default to an id from the display name and 1.0.0. The result is the file's token, "
        "name and size (you cannot read its content; the token can be passed to "
        "preview_definition_file or import_definition_file). Writes nothing in the platform. "
        "Read-only."
    ),
)
async def export_service_definition(
    args: ExportServiceDefinitionInput, *, actor: Actor
) -> dict[str, Any]:
    exported = await definitions_service.export_service(
        args.service_id,
        definition_id=args.definition_id,
        version=args.version,
        revision_id=args.revision_id,
    )
    return await deliver(actor, exported.filename, exported.content, "application/zip")


@admin_tool(
    name="export_workspace_definition",
    mutating=False,
    input_model=ExportWorkspaceDefinitionInput,
    description=(
        "(Tools page, Environments tab, Export.) "
        "Build the definition zip of a workspace (execution environment) and hand it to the "
        "admin as a DOWNLOAD under your answer. definition_id and version default to an id "
        "from the display name and 1.0.0. The result is the file's token, name and size (you "
        "cannot read its content). Writes nothing in the platform. Read-only."
    ),
)
async def export_workspace_definition(
    args: ExportWorkspaceDefinitionInput, *, actor: Actor
) -> dict[str, Any]:
    exported = await definitions_service.export_environment(
        args.environment_id, definition_id=args.definition_id, version=args.version
    )
    return await deliver(actor, exported.filename, exported.content, "application/zip")
