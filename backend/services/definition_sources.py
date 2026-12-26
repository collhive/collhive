"""Definition sources and the catalogue - the ONE owner of
``definition_sources``.

A **source** is an admin-configured HTTPS base URL serving ``index.json`` and the definition
files, with an optional bearer token. This module owns:

- **CRUD**, with refusals as ``{code, field, message}`` (422) and a taken name as a 409. Audited
  as ``definition_source_created`` / ``_updated`` / ``_deleted`` and ``definition_source_token_set``
  / ``_cleared`` - by id and name, the URL without userinfo or query, never the token.
- **The token**, write-only like a service secret: stored with ``pgp_sym_encrypt``, re-encrypted
  by ``rekey_credentials``, never returned (responses carry ``has_token``), never logged or
  audited. It is read by exactly one function (``_load_target``) and sent to the source's own
  origin only (``backend/definitions/fetch.py``). **Changing a source's address to another origin
  clears its token**: a token set for one host is never sent to another.
- **The cached catalogue** (``catalog`` / ``fetched_at`` / ``fetch_error`` on the row). It is
  fetched only when an admin asks: ``get_catalog`` refreshes an enabled source whose copy is older
  than ``DEFINITION_SOURCE_CATALOG_STALE_SECONDS`` (or ``refresh=True``), ``refresh_source`` is the
  explicit Refresh. Nothing fetches in the background. A failed fetch keeps the previous copy and
  records one short ``fetch_error``.
- **Downloading a version**: exactly the files the catalogue lists, each refused when its size or
  sha256 differs, then handed to the preview / import as a zip - one code path for a file and a
  source.

No function here returns the token; none runs a network call while a database session is open.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError

from backend.constants import (
    DEFINITION_INDEX_MAX_BYTES,
    DEFINITION_SOURCE_CATALOG_STALE_SECONDS,
    DEFINITION_SOURCE_NAME_MAX_LENGTH,
    DEFINITION_SOURCE_TOKEN_MAX_BYTES,
    DEFINITION_SOURCES_MAX,
)
from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.configuration import McpServer
from backend.db.models.services import DefinitionImport, DefinitionSource
from backend.definitions import fetch
from backend.definitions.fetch import SourceFetchError, audit_url
from backend.definitions.index import (
    CatalogIndexError,
    compatibility,
    compatible_versions,
    find_definition,
    newest_update,
    parse_index,
    sort_newest_first,
)
from backend.schemas.definition_sources import (
    CatalogEntry,
    CatalogImportedAs,
    CatalogPick,
    CatalogResponse,
    CatalogSourceStatus,
    CatalogUnavailableVersion,
    CatalogUse,
    DefinitionIndex,
    DefinitionSourceCreate,
    DefinitionSourcePatch,
    DefinitionSourceRefusal,
    DefinitionSourceResponse,
    IndexDefinition,
    IndexVersion,
    SourceDefinition,
    SourceDefinitionsResponse,
    SourceDefinitionVersion,
)
from backend.schemas.definitions import DefinitionImportResponse, DefinitionPreviewResponse
from backend.services import definitions as definitions_service
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import decrypt_value, encrypt_value
from backend.services.definition_imports import ImportOrigin
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)
_TABLE = "definition_sources"
_NOT_FOUND = "Definition source not found"


def refusal(code: str, field: str | None, message: str) -> ValidationError:
    """A 422 whose detail is the structured ``DefinitionSourceRefusal``."""
    return ValidationError(
        message,
        detail=DefinitionSourceRefusal(code=code, field=field, message=message).model_dump(),
    )


def _origin_of(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    return (
        parts.scheme,
        (parts.hostname or "").lower(),
        parts.port or (443 if parts.scheme == "https" else 80),
    )


# --- validation ----------------------------------------------------------------------------------


def _checked_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise refusal("name_required", "display_name", "A source needs a name.")
    if len(name) > DEFINITION_SOURCE_NAME_MAX_LENGTH:
        raise refusal(
            "name_too_long",
            "display_name",
            f"A source's name is at most {DEFINITION_SOURCE_NAME_MAX_LENGTH} characters.",
        )
    return name


def _checked_url(raw: str) -> str:
    try:
        return fetch.check_base_url(raw)
    except SourceFetchError as exc:
        raise refusal(exc.code, "base_url", exc.message) from exc


def _checked_token(raw: str) -> str:
    token = (raw or "").strip()
    if not token:
        raise refusal("token_required", "token", "A token cannot be empty.")
    if len(token.encode()) > DEFINITION_SOURCE_TOKEN_MAX_BYTES:
        raise refusal(
            "token_too_large",
            "token",
            f"A token is at most {DEFINITION_SOURCE_TOKEN_MAX_BYTES} bytes.",
        )
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in token):
        raise refusal(
            "token_invalid",
            "token",
            "A token is printable ASCII without spaces or line breaks.",
        )
    return token


# --- responses -----------------------------------------------------------------------------------


def _count(catalog: object) -> int | None:
    if isinstance(catalog, dict) and isinstance(catalog.get("definitions"), list):
        return len(catalog["definitions"])
    return None


def _response(row: DefinitionSource) -> DefinitionSourceResponse:
    return DefinitionSourceResponse(
        id=row.id,
        display_name=row.display_name,
        base_url=row.base_url,
        enabled=row.enabled,
        has_token=row.token is not None,
        fetched_at=row.fetched_at,
        fetch_error=row.fetch_error,
        definition_count=_count(row.catalog),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _load(db, source_id: UUID, *, lock: bool = False) -> DefinitionSource:
    query = select(DefinitionSource).where(DefinitionSource.id == source_id)
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(_NOT_FOUND)
    return row


# --- CRUD ----------------------------------------------------------------------------------------


async def list_sources() -> list[DefinitionSourceResponse]:
    async with session() as db:
        rows = (
            (
                await db.execute(
                    select(DefinitionSource).order_by(
                        func.lower(DefinitionSource.display_name), DefinitionSource.id
                    )
                )
            )
            .scalars()
            .all()
        )
        return [_response(r) for r in rows]


async def get_source(source_id: UUID) -> DefinitionSourceResponse:
    async with session() as db:
        return _response(await _load(db, source_id))


async def create_source(actor: Actor, body: DefinitionSourceCreate) -> DefinitionSourceResponse:
    """Raises ``ValidationError`` (422) for a refused name or URL or more than
    ``DEFINITION_SOURCES_MAX`` sources, ``ConflictError`` (409) when the name is taken
    (case-insensitively)."""
    name = _checked_name(body.display_name)
    url = _checked_url(body.base_url)
    async with session() as db:
        count = (await db.execute(select(func.count()).select_from(DefinitionSource))).scalar_one()
        if count >= DEFINITION_SOURCES_MAX:
            raise refusal(
                "too_many_sources",
                None,
                f"There can be at most {DEFINITION_SOURCES_MAX} definition sources.",
            )
        row = DefinitionSource(
            id=uuid4(),
            display_name=name,
            base_url=url,
            enabled=body.enabled,
            created_by=actor.id,
            updated_by=actor.id,
        )
        try:
            async with db.begin_nested():
                db.add(row)
                await db.flush()
        except IntegrityError as exc:
            raise ConflictError(f"A definition source named {name!r} already exists") from exc
        await db.commit()
        await db.refresh(row)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.DEFINITION_SOURCE_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "source_id": str(row.id),
                "display_name": row.display_name,
                "base_url": audit_url(row.base_url),
                "enabled": row.enabled,
            },
            tables_written=[_TABLE],
        )
        return _response(row)


async def update_source(
    actor: Actor, source_id: UUID, body: DefinitionSourcePatch
) -> DefinitionSourceResponse:
    """Rename, re-address or enable / disable a source. A new address on **another origin**
    clears the token and the cached catalogue (a token set for one host is never sent to another);
    a new path on the same origin drops the cache only."""
    sent = body.model_dump(exclude_unset=True)
    changes = {k: v for k, v in sent.items() if v is not None}
    async with session() as db:
        row = await _load(db, source_id, lock=True)
        payload: dict[str, object] = {"source_id": str(source_id)}
        if "display_name" in changes:
            row.display_name = _checked_name(changes["display_name"])
            payload["display_name"] = row.display_name
        if "enabled" in changes:
            row.enabled = changes["enabled"]
            payload["enabled"] = row.enabled
        if "base_url" in changes:
            url = _checked_url(changes["base_url"])
            if url != row.base_url:
                if _origin_of(url) != _origin_of(row.base_url) and row.token is not None:
                    row.token = None
                    payload["token_cleared"] = True
                row.base_url = url
                row.catalog = None
                row.fetched_at = None
                row.fetch_error = None
                payload["base_url"] = audit_url(url)
        if len(payload) > 1:
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor.id
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError(
                f"A definition source named {changes.get('display_name')!r} already exists"
            ) from exc
        await db.refresh(row)
        if len(payload) > 1:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.DEFINITION_SOURCE_UPDATED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload=payload,
                tables_written=[_TABLE],
            )
        return _response(row)


async def delete_source(actor: Actor, source_id: UUID) -> None:
    """Delete a source. Records imported from it keep their provenance row (``source_id``
    becomes NULL; the URL it had stays in ``source``)."""
    async with session() as db:
        row = await _load(db, source_id, lock=True)
        name, url = row.display_name, row.base_url
        await db.execute(delete(DefinitionSource).where(DefinitionSource.id == source_id))
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.DEFINITION_SOURCE_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "source_id": str(source_id),
                "display_name": name,
                "base_url": audit_url(url),
            },
            tables_written=[_TABLE, "definition_imports"],
        )


async def set_token(actor: Actor, source_id: UUID, token: str) -> DefinitionSourceResponse:
    """Store the source's bearer token (replacing any). Audited by id and name only."""
    value = _checked_token(token)
    async with session() as db:
        row = await _load(db, source_id, lock=True)
        row.token = await encrypt_value(db, value)
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor.id
        await db.commit()
        await db.refresh(row)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.DEFINITION_SOURCE_TOKEN_SET,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"source_id": str(source_id), "display_name": row.display_name},
            tables_written=[_TABLE],
        )
        return _response(row)


async def clear_token(actor: Actor, source_id: UUID) -> DefinitionSourceResponse:
    async with session() as db:
        row = await _load(db, source_id, lock=True)
        had = row.token is not None
        row.token = None
        if had:
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor.id
        await db.commit()
        await db.refresh(row)
        if had:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.DEFINITION_SOURCE_TOKEN_CLEARED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={"source_id": str(source_id), "display_name": row.display_name},
                tables_written=[_TABLE],
            )
        return _response(row)


# --- fetching ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    """What a fetch needs of a source. The only place the token is decrypted."""

    source_id: UUID
    name: str
    base_url: str
    token: str | None
    token_unreadable: bool = False


async def _load_target(db, row: DefinitionSource) -> _Target:
    token: str | None = None
    unreadable = False
    if row.token is not None:
        try:
            token = await decrypt_value(db, row.token)
        except DBAPIError:
            await db.rollback()  # a wrong key raises: the token is unreadable
            unreadable = True
    return _Target(row.id, row.display_name, row.base_url, token, unreadable)


async def _fetch_index(target: _Target) -> tuple[DefinitionIndex | None, str | None]:
    """The parsed catalogue, or ``(None, one short sentence)``. Never raises."""
    if target.token_unreadable:
        return None, "The token cannot be read (the platform key changed); set it again."
    try:
        data = await fetch.fetch_bytes(
            target.base_url, target.token, "index.json", DEFINITION_INDEX_MAX_BYTES
        )
        return parse_index(data), None
    except (SourceFetchError, CatalogIndexError) as exc:
        return None, exc.message if hasattr(exc, "message") else str(exc)
    except Exception as exc:
        # Whatever else goes wrong with ONE source must not take the others down with it. The
        # message is one fixed sentence: an exception's text can carry the token or a URL.
        logger.warning(
            "definition source %s: unexpected %s while fetching its catalogue",
            target.source_id,
            type(exc).__name__,
        )
        return None, "The source could not be fetched (an unexpected error)."


async def _refresh(source_ids: list[UUID]) -> None:
    """Fetch each source's catalogue (concurrently, outside any session) and store the outcome."""
    if not source_ids:
        return
    targets: list[_Target] = []
    async with session() as db:
        for source_id in source_ids:
            row = await db.get(DefinitionSource, source_id)
            if row is not None:
                targets.append(await _load_target(db, row))
    results = await asyncio.gather(*(_fetch_index(t) for t in targets))
    now = datetime.now(UTC)
    async with session() as db:
        for target, (index, error) in zip(targets, results, strict=True):
            row = await db.get(DefinitionSource, target.source_id, with_for_update=True)
            if row is None or row.base_url != target.base_url:
                continue  # deleted or re-addressed meanwhile: the result is for another address
            if index is not None:
                row.catalog = index.model_dump(mode="json")
                row.fetched_at = now
                row.fetch_error = None
            else:
                row.fetch_error = error  # the previous copy and its time stay
        await db.commit()


async def refresh_source(source_id: UUID) -> DefinitionSourceResponse:
    """The explicit Refresh: fetch now. A failure is recorded on the row (``fetch_error``), not
    raised. ``NotFoundError`` (404)."""
    async with session() as db:
        await _load(db, source_id)
    await _refresh([source_id])
    return await get_source(source_id)


# --- the catalogue -------------------------------------------------------------------------------


def _is_stale(fetched_at: datetime | None) -> bool:
    if fetched_at is None:
        return True
    return (
        datetime.now(UTC) - fetched_at
    ).total_seconds() > DEFINITION_SOURCE_CATALOG_STALE_SECONDS


def _read_cached(catalog: object) -> DefinitionIndex | None:
    if catalog is None:
        return None
    try:
        return DefinitionIndex.model_validate(catalog)
    except ValueError:
        return None


async def _imported_as(
    db, source_ids: list[UUID]
) -> dict[tuple[UUID, str, str], list[CatalogImportedAs]]:
    """For each (source, kind, definition id), the records whose newest import came from it."""
    if not source_ids:
        return {}
    rows = (
        await db.execute(
            select(DefinitionImport, McpServer.display_name)
            .join(McpServer, McpServer.id == DefinitionImport.server_id)
            .order_by(DefinitionImport.imported_at, DefinitionImport.id)
        )
    ).all()
    newest: dict[UUID, tuple[DefinitionImport, str]] = {}
    for row, name in rows:
        newest[row.server_id] = (row, name)  # oldest first: the last one wins
    out: dict[tuple[UUID, str, str], list[CatalogImportedAs]] = {}
    for row, name in newest.values():
        if row.source_id in source_ids:
            out.setdefault((row.source_id, row.kind, row.definition_id), []).append(
                CatalogImportedAs(
                    server_id=row.server_id, display_name=name, version=row.definition_version
                )
            )
    return out


def _imported_records(
    source_id: UUID,
    definition: IndexDefinition,
    imported: dict[tuple[UUID, str, str], list[CatalogImportedAs]],
) -> list[CatalogImportedAs]:
    """The records imported from this definition, each with the newer version on offer (the one
    rule, shared by the catalogue and a source's own definitions list)."""
    records = imported.get((source_id, definition.kind, definition.id), [])
    for record in records:
        record.update_available = newest_update(definition, record.version)
    return records


def _entries(
    source_id: UUID,
    source_name: str,
    index: DefinitionIndex,
    kind: str | None,
    imported: dict[tuple[UUID, str, str], list[CatalogImportedAs]],
) -> list[CatalogEntry]:
    entries: list[CatalogEntry] = []
    for definition in index.definitions:
        if kind is not None and definition.kind != kind:
            continue
        usable = [v.version for v in compatible_versions(definition)]
        unavailable = [
            CatalogUnavailableVersion(version=v.version, reason=reason)  # type: ignore[arg-type]
            for v in definition.versions
            if (reason := compatibility(v, definition.kind)) is not None
        ]
        order = sort_newest_first([u.version for u in unavailable])
        unavailable.sort(key=lambda u: order.index(u.version))
        records = _imported_records(source_id, definition, imported)
        entries.append(
            CatalogEntry(
                source_id=source_id,
                source_name=source_name,
                kind=definition.kind,
                id=definition.id,
                name=definition.name,
                summary=definition.summary,
                latest_version=usable[0] if usable else None,
                versions=usable,
                unavailable_versions=unavailable,
                imported_as=records,
            )
        )
    return entries


async def get_catalog(
    kind: str | None = None, refresh: bool = False, *, cached_only: bool = False
) -> CatalogResponse:
    """The definitions across the enabled sources, for one kind or both. A source never fetched,
    or fetched more than ``DEFINITION_SOURCE_CATALOG_STALE_SECONDS`` ago, is refreshed first
    (every enabled source when *refresh*); a source that fails keeps its previous copy and its
    ``fetch_error`` is returned in ``sources``. Only versions this CollHive can run are offered; the
    others are listed as unavailable and counted. *cached_only* (the Admin Assistant's read tool)
    contacts no source at all: it reads what the last refresh cached."""
    async with session() as db:
        rows = (
            await db.execute(
                select(DefinitionSource.id, DefinitionSource.fetched_at)
                .where(DefinitionSource.enabled.is_(True))
                .order_by(func.lower(DefinitionSource.display_name), DefinitionSource.id)
            )
        ).all()
    due = [] if cached_only else [sid for sid, f in rows if refresh or _is_stale(f)]
    await _refresh(due)
    async with session() as db:
        sources = (
            (
                await db.execute(
                    select(DefinitionSource)
                    .where(DefinitionSource.enabled.is_(True))
                    .order_by(func.lower(DefinitionSource.display_name), DefinitionSource.id)
                )
            )
            .scalars()
            .all()
        )
        imported = await _imported_as(db, [s.id for s in sources])
        entries: list[CatalogEntry] = []
        statuses: list[CatalogSourceStatus] = []
        for source in sources:
            statuses.append(
                CatalogSourceStatus(
                    id=source.id,
                    display_name=source.display_name,
                    fetched_at=source.fetched_at,
                    fetch_error=source.fetch_error,
                )
            )
            index = _read_cached(source.catalog)
            if index is not None:
                entries.extend(_entries(source.id, source.display_name, index, kind, imported))
    entries.sort(key=lambda e: (e.name.lower(), e.source_name.lower()))
    return CatalogResponse(
        entries=entries,
        sources=statuses,
        unavailable_count=sum(len(e.unavailable_versions) for e in entries),
    )


async def get_source_definitions(source_id: UUID) -> SourceDefinitionsResponse:
    """One source's CACHED catalogue, enabled or not (the Definitions panel and the Admin
    Assistant's ``list_source_definitions``). It never contacts the source. Every version the
    index lists is returned, newest first, with whether this CollHive can run it;
    ``update_available`` is set only for an enabled source, as in ``get_catalog``."""
    async with session() as db:
        source = await _load(db, source_id)
        imported = await _imported_as(db, [source.id])
        index = _read_cached(source.catalog)
        definitions: list[SourceDefinition] = []
        for definition in index.definitions if index is not None else []:
            reasons = {v.version: compatibility(v, definition.kind) for v in definition.versions}
            versions = [
                SourceDefinitionVersion(
                    version=number,
                    compatible=reasons[number] is None,
                    reason=reasons[number],  # type: ignore[arg-type]
                )
                for number in sort_newest_first(list(reasons))
            ]
            if source.enabled:
                records = _imported_records(source.id, definition, imported)
            else:  # a disabled source offers no update
                records = imported.get((source.id, definition.kind, definition.id), [])
            definitions.append(
                SourceDefinition(
                    kind=definition.kind,
                    id=definition.id,
                    name=definition.name,
                    summary=definition.summary,
                    versions=versions,
                    imported_as=records,
                )
            )
        definitions.sort(key=lambda d: (d.kind, d.name.lower(), d.id))
        return SourceDefinitionsResponse(
            source_id=source.id,
            enabled=source.enabled,
            fetched_at=source.fetched_at,
            fetch_error=source.fetch_error,
            definitions=definitions,
        )


# --- downloading a version -----------------------------------------------------------------------


@dataclass(frozen=True)
class DownloadedVersion:
    zip_bytes: bytes
    source_id: UUID
    source_name: str
    source_url: str
    definition: IndexDefinition
    version: IndexVersion


def _stored_zip(files: dict[str, bytes]) -> bytes:
    """The files as a zip, stored uncompressed (so the archive's compression ratio is 1)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, data)
    return buffer.getvalue()


async def download_version(
    source_id: UUID, kind: str, definition_id: str, version: str
) -> DownloadedVersion:
    """Download exactly the files the cached catalogue lists for one version and verify them.

    ``ValidationError`` (422) with ``source_disabled``, ``catalog_not_loaded``,
    ``catalog_entry_not_found``, ``version_unavailable`` (this CollHive cannot run it),
    ``file_size_mismatch``, ``file_hash_mismatch`` or ``fetch_failed``; ``NotFoundError`` (404)
    for an unknown source."""
    async with session() as db:
        row = await _load(db, source_id)
        if not row.enabled:
            raise refusal("source_disabled", "source_id", "That source is disabled.")
        index = _read_cached(row.catalog)
        target = await _load_target(db, row)
    if index is None:
        raise refusal("catalog_not_loaded", "source_id", "Refresh the source's catalogue first.")
    definition = find_definition(index, kind, definition_id)
    entry = (
        next((v for v in definition.versions if v.version == version), None) if definition else None
    )
    if definition is None or entry is None:
        raise refusal(
            "catalog_entry_not_found",
            "definition_id",
            "That definition and version are not in the source's catalogue.",
        )
    if compatibility(entry, definition.kind) is not None:
        raise refusal(
            "version_unavailable",
            "version",
            "This CollHive cannot run that version (it needs a newer definition format or "
            "service API).",
        )
    if target.token_unreadable:
        raise refusal(
            "fetch_failed", "source_id", "The token cannot be read; set it again on the source."
        )
    files: dict[str, bytes] = {}
    for listed in entry.files:
        try:
            data = await fetch.fetch_bytes(
                target.base_url, target.token, f"{entry.path}/{listed.path}", listed.size
            )
        except SourceFetchError as exc:
            if exc.code == "too_large":
                raise refusal(
                    "file_size_mismatch",
                    listed.path,
                    f"{listed.path} is larger than the catalogue says; refused.",
                ) from exc
            raise refusal("fetch_failed", listed.path, exc.message) from exc
        if len(data) != listed.size:
            raise refusal(
                "file_size_mismatch",
                listed.path,
                f"{listed.path} is not the size the catalogue lists; refused.",
            )
        if hashlib.sha256(data).hexdigest() != listed.sha256:
            raise refusal(
                "file_hash_mismatch",
                listed.path,
                f"{listed.path} does not match the checksum the catalogue lists; refused.",
            )
        files[listed.path] = data
    return DownloadedVersion(
        zip_bytes=_stored_zip(files),
        source_id=source_id,
        source_name=target.name,
        source_url=target.base_url,
        definition=definition,
        version=entry,
    )


def _check_matches(downloaded: DownloadedVersion, pick: CatalogPick) -> None:
    """The definition inside the files is the one the catalogue promised."""
    parsed = definitions_service.parse_upload(downloaded.zip_bytes)
    definition = parsed.definition
    if (definition.kind, definition.id, definition.version) != (
        pick.kind,
        pick.definition_id,
        pick.version,
    ):
        raise refusal(
            "definition_mismatch",
            "definition_id",
            "The downloaded definition is not the kind, id and version the catalogue lists; "
            "refused.",
        )


async def preview_pick(pick: CatalogPick) -> DefinitionPreviewResponse:
    """Preview the downloaded, verified files. Writes nothing."""
    downloaded = await download_version(pick.source_id, pick.kind, pick.definition_id, pick.version)
    _check_matches(downloaded, pick)
    return await definitions_service.preview_definition(downloaded.zip_bytes)


async def use_pick(actor: Actor, use: CatalogUse) -> DefinitionImportResponse:
    """Import the downloaded, verified files, with the source as provenance: the
    record is created disabled (a service also unpublished)."""
    downloaded = await download_version(use.source_id, use.kind, use.definition_id, use.version)
    _check_matches(downloaded, use)
    return await definitions_service.import_definition(
        actor,
        downloaded.zip_bytes,
        use.display_name,
        origin=ImportOrigin(source_id=downloaded.source_id, source_url=downloaded.source_url),
        runner_id=use.runner_id,
    )
