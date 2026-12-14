"""Where a workspace or service was imported from.

``definition_imports`` is insert-only from code: the create services call
``record_import`` in the very transaction that creates the record (so a record
and its provenance exist together or not at all) and the responses read it back
as ``imported_from``. The audit row of an import, ``definition_imported``, is
written by ``backend/services/definitions.py`` and never carries the source text.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, select

from backend.db.constants import DefinitionImportAction
from backend.db.models.identity import User
from backend.db.models.services import DefinitionImport, DefinitionSource
from backend.definitions.index import find_definition, newest_update
from backend.schemas.definition_provenance import (
    DefinitionFileInfo,
    DefinitionProvenance,
    UpdateAvailable,
)
from backend.schemas.definition_sources import DefinitionIndex

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class ImportRecord:
    """What an import remembers about the definition it came from."""

    kind: str
    definition_id: str
    definition_version: str
    files: list[DefinitionFileInfo] = field(default_factory=list)
    # NULL for an uploaded file; a catalogue source's URL as it was at the time.
    source: str | None = None
    source_id: UUID | None = None
    action: str = DefinitionImportAction.IMPORT


@dataclass(frozen=True)
class ImportOrigin:
    """The catalogue source an import (or update) was downloaded from."""

    source_id: UUID
    source_url: str


async def record_import(
    db: AsyncSession,
    record: ImportRecord,
    *,
    server_id: UUID,
    service_revision_id: UUID | None,
    actor_id: UUID | None,
) -> DefinitionImport:
    row = DefinitionImport(
        server_id=server_id,
        kind=record.kind,
        definition_id=record.definition_id,
        definition_version=record.definition_version,
        source=record.source,
        source_id=record.source_id,
        action=record.action,
        files=[f.model_dump() for f in record.files],
        service_revision_id=service_revision_id,
        imported_by=actor_id,
        # The wall clock, not the transaction's start: two rows of one record written in one
        # transaction must still order (the newest is the one a response shows).
        imported_at=func.clock_timestamp(),
    )
    db.add(row)
    await db.flush()
    return row


def _provenance(
    row: DefinitionImport, imported_by_name: str | None, source_name: str | None
) -> DefinitionProvenance:
    return DefinitionProvenance(
        id=row.id,
        kind=row.kind,  # type: ignore[arg-type]
        definition_id=row.definition_id,
        definition_version=row.definition_version,
        source=row.source,
        source_id=row.source_id,
        source_name=source_name,
        action=row.action,  # type: ignore[arg-type]
        files=[DefinitionFileInfo(**f) for f in (row.files or [])],
        service_revision_id=row.service_revision_id,
        imported_by=row.imported_by,
        imported_by_name=imported_by_name,
        imported_at=row.imported_at,
    )


async def provenance_for(
    db: AsyncSession, server_ids: Iterable[UUID]
) -> dict[UUID, DefinitionProvenance]:
    """The newest import of each server that has one."""
    ids = list(server_ids)
    if not ids:
        return {}
    result = await db.execute(
        select(DefinitionImport, User.display_name, DefinitionSource.display_name)
        .outerjoin(User, User.id == DefinitionImport.imported_by)
        .outerjoin(DefinitionSource, DefinitionSource.id == DefinitionImport.source_id)
        .where(DefinitionImport.server_id.in_(ids))
        .order_by(DefinitionImport.imported_at, DefinitionImport.id)
    )
    # Oldest first, so the newest import of a server is the one left in the map.
    return {row.server_id: _provenance(row, name, src) for row, name, src in result.all()}


async def updates_for(
    db: AsyncSession, provenance: dict[UUID, DefinitionProvenance]
) -> dict[UUID, UpdateAvailable]:
    """Which records have a newer version of their definition in their source's **cached**
    catalogue. Computed from the cache alone: nothing is fetched to answer. Only an enabled
    source counts, and only a version this CollHive can run."""
    wanted = {p.source_id for p in provenance.values() if p.source_id is not None}
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(
                DefinitionSource.id, DefinitionSource.display_name, DefinitionSource.catalog
            ).where(
                DefinitionSource.id.in_(wanted),
                DefinitionSource.enabled.is_(True),
                DefinitionSource.catalog.is_not(None),
            )
        )
    ).all()
    catalogs: dict[UUID, tuple[str, DefinitionIndex]] = {}
    for source_id, name, catalog in rows:
        try:
            catalogs[source_id] = (name, DefinitionIndex.model_validate(catalog))
        except ValueError:
            continue  # an unreadable cache offers no update; a refresh replaces it
    found: dict[UUID, UpdateAvailable] = {}
    for server_id, p in provenance.items():
        cached = catalogs.get(p.source_id) if p.source_id is not None else None
        if cached is None:
            continue
        definition = find_definition(cached[1], p.kind, p.definition_id)
        newest = newest_update(definition, p.definition_version) if definition else None
        if newest is not None:
            found[server_id] = UpdateAvailable(
                version=newest, source_id=p.source_id, source_name=cached[0]
            )
    return found
