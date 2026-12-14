"""Read-only Admin Control tool over definition sources.

A definition source is an admin-configured HTTPS address that serves a catalogue (``index.json``)
of importable definitions. ``list_definition_sources`` reads them (the bearer token is
write-only: only ``has_token`` is ever returned). The writes are in ``definition_sources_write``.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.definition_sources import DefinitionSourceResponse, SourceDefinitionsResponse
from backend.services import definition_sources as sources
from backend.services.actor import Actor


class ListDefinitionSourcesInput(BaseModel):
    """No parameters - lists every definition source."""


@admin_tool(
    name="list_definition_sources",
    mutating=False,
    input_model=ListDefinitionSourcesInput,
    description=(
        "(System page, Definition sources.) "
        "List the definition sources: each has its id, display name, base URL, whether it is "
        "enabled, has_token (whether a bearer token is stored - a token can never be read "
        "back), when its catalogue was last fetched (fetched_at), the last fetch error "
        "(fetch_error) and how many definitions the cached catalogue holds. Read-only."
    ),
)
async def list_definition_sources(
    args: ListDefinitionSourcesInput, *, actor: Actor
) -> list[DefinitionSourceResponse]:
    return await sources.list_sources()


class ListSourceDefinitionsInput(BaseModel):
    source_id: UUID


@admin_tool(
    name="list_source_definitions",
    mutating=False,
    input_model=ListSourceDefinitionsInput,
    description=(
        "(System page, Definition sources, Definitions.) "
        "List what ONE definition source offered at its last fetch (source_id from "
        "list_definition_sources), whether the source is enabled or not. Each definition has "
        "its kind, id, name, summary, every version listed newest first (compatible, and the "
        "reason when this CollHive cannot run it) and the records already imported from it "
        "(imported_as, with update_available when a newer version is on offer, enabled sources "
        "only). It reads the CACHED catalogue and contacts no source: fetched_at says when it "
        "was fetched (null if never) and fetch_error how the last fetch went; to fetch now, use "
        "refresh_definition_source (it asks the admin first). Read-only."
    ),
)
async def list_source_definitions(
    args: ListSourceDefinitionsInput, *, actor: Actor
) -> SourceDefinitionsResponse:
    return await sources.get_source_definitions(args.source_id)
