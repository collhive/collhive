"""Where a workspace or service came from.

Shared by the service and environment responses (``imported_from``) and the
definition API; a module of its own so neither imports the other.

These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline -
never hand-edit the generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

DefinitionKindName = Literal["workspace", "service"]


class DefinitionFileInfo(BaseModel):
    """One file of a definition: its name, the sha256 of its bytes and its size."""

    path: str
    sha256: str
    size: int


class UpdateAvailable(BaseModel):
    """A source offers a newer version than the one a record was imported from (computed from
    the source's cached catalogue; nothing is fetched to answer)."""

    version: str
    source_id: UUID
    source_name: str


class DefinitionProvenance(BaseModel):
    """A ``definition_imports`` row: the definition a record was imported from."""

    id: UUID
    kind: DefinitionKindName
    definition_id: str
    definition_version: str
    # NULL for an uploaded file; the URL as it was at import time otherwise.
    source: str | None = None
    # The catalogue source it came from (NULL for a file, or once the source was deleted)
    # and its current display name; what the row records.
    source_id: UUID | None = None
    source_name: str | None = None
    action: Literal["import", "update"] = "import"
    files: list[DefinitionFileInfo]
    # A service: the first version the import queued.
    service_revision_id: UUID | None = None
    imported_by: UUID | None = None
    imported_by_name: str | None = None
    imported_at: datetime
