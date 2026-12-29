"""Definition sources, the catalogue (``index.json``) and updates.

Two groups live here:

- **``index.json`` v1**, the catalogue a source serves (``DefinitionIndex``). It is read from
  a URL an admin configured, so it is validated strictly: a path is a plain relative path under
  the source's base URL (no ``..``, no absolute path, no scheme or other origin), a hash is 64
  lower-case hex digits, and the counts and sizes are bounded. Unknown fields are ignored (a
  newer generator may add some); a change that breaks the shape bumps ``index_schema``, which
  this CollHive refuses when it is not 1.
- **The admin API's** request and response models.

These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline - never hand-edit the
generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from backend.constants import (
    DEFINITION_HELPERS_DIR,
    DEFINITION_INDEX_MAX_DEFINITIONS,
    DEFINITION_INDEX_MAX_VERSIONS,
    DEFINITION_README_FILE,
    DEFINITION_README_MAX_BYTES,
    DEFINITION_SOURCE_NAME_MAX_LENGTH,
    DEFINITION_SOURCE_TOKEN_MAX_BYTES,
    DEFINITION_SOURCE_URL_MAX_LENGTH,
    DEFINITION_UNPACKED_MAX_BYTES,
    DEFINITION_YAML_FILE,
    DEFINITION_YAML_MAX_BYTES,
    DEFINITION_ZIP_MAX_FILES,
    HELPER_FILE_MAX_BYTES,
    HELPER_PATH_MAX_LENGTH,
    SERVICE_SOURCE_MAX_BYTES,
)
from backend.schemas.definition_provenance import DefinitionKindName
from backend.schemas.definitions import (
    DEFINITION_ENTRY_PATTERN,
    DefinitionId,
    DefinitionRequires,
    DefinitionVersion,
)

#: The only ``index_schema`` this CollHive reads.
INDEX_SCHEMA_VERSION = 1

#: A relative path under the source's base URL: safe segments joined by ``/`` (no leading slash,
#: no empty segment, no scheme, no backslash, no percent-escape).
RELATIVE_PATH_PATTERN = r"^[A-Za-z0-9._~+@=-]+(/[A-Za-z0-9._~+@=-]+)*$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"

RelativePath = Annotated[str, StringConstraints(pattern=RELATIVE_PATH_PATTERN, max_length=256)]
#: A file of a version folder: a name at its root, or a helper file under ``helpers/`` (a path of
#: up to 4 plain names, none starting with a dot).
_HELPER_NAME = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
FileName = Annotated[
    str,
    StringConstraints(
        pattern=(
            f"^(?:{DEFINITION_ENTRY_PATTERN[1:-1]}|"
            f"{DEFINITION_HELPERS_DIR}/{_HELPER_NAME}(?:/{_HELPER_NAME}){{0,3}})$"
        ),
        max_length=HELPER_PATH_MAX_LENGTH + len(DEFINITION_HELPERS_DIR) + 1,
    ),
]
Sha256 = Annotated[str, StringConstraints(pattern=SHA256_PATTERN)]


def _no_dot_segments(value: str) -> str:
    if any(segment in (".", "..") for segment in value.split("/")):
        raise ValueError("a path cannot contain . or .. segments")
    return value


class IndexFile(BaseModel):
    """One file of a version, by name inside the version's folder."""

    model_config = ConfigDict(extra="ignore")

    path: FileName
    sha256: Sha256
    size: int = Field(ge=0, le=DEFINITION_UNPACKED_MAX_BYTES)

    def size_cap(self) -> int:
        """The most this file may be, by its name (the archive's own caps)."""
        if self.path == DEFINITION_YAML_FILE:
            return DEFINITION_YAML_MAX_BYTES
        if self.path == DEFINITION_README_FILE:
            return DEFINITION_README_MAX_BYTES
        if self.path.startswith(f"{DEFINITION_HELPERS_DIR}/"):
            return HELPER_FILE_MAX_BYTES
        return SERVICE_SOURCE_MAX_BYTES


class IndexVersion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: DefinitionVersion
    requires: DefinitionRequires
    path: RelativePath
    files: list[IndexFile] = Field(min_length=1, max_length=DEFINITION_ZIP_MAX_FILES)

    @field_validator("path")
    @classmethod
    def _path_safe(cls, v: str) -> str:
        return _no_dot_segments(v)

    @model_validator(mode="after")
    def _files_consistent(self) -> IndexVersion:
        names = [f.path for f in self.files]
        if len(set(names)) != len(names):
            raise ValueError("a file is listed twice")
        if DEFINITION_YAML_FILE not in names:
            raise ValueError(f"{DEFINITION_YAML_FILE} is not listed")
        for f in self.files:
            if f.size > f.size_cap():
                raise ValueError(f"{f.path} is larger than a definition file may be")
        if sum(f.size for f in self.files) > DEFINITION_UNPACKED_MAX_BYTES:
            raise ValueError("the files are larger than a definition may be")
        return self


class IndexDefinition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: DefinitionId
    kind: DefinitionKindName
    name: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=1000)
    versions: list[IndexVersion] = Field(min_length=1, max_length=DEFINITION_INDEX_MAX_VERSIONS)

    @model_validator(mode="after")
    def _versions_unique(self) -> IndexDefinition:
        numbers = [v.version for v in self.versions]
        if len(set(numbers)) != len(numbers):
            raise ValueError("a version is listed twice")
        return self


class DefinitionIndex(BaseModel):
    """``index.json``, version 1."""

    model_config = ConfigDict(extra="ignore")

    index_schema: Literal[1]
    definitions: list[IndexDefinition] = Field(max_length=DEFINITION_INDEX_MAX_DEFINITIONS)

    @model_validator(mode="after")
    def _definitions_unique(self) -> DefinitionIndex:
        keys = [(d.kind, d.id) for d in self.definitions]
        if len(set(keys)) != len(keys):
            raise ValueError("a definition is listed twice")
        return self


# --- the sources API -----------------------------------------------------------------------------

DefinitionSourceRefusalCode = Literal[
    "name_required",
    "name_too_long",
    "url_invalid",
    "url_scheme",
    "too_many_sources",
    "token_required",
    "token_invalid",
    "token_too_large",
]

#: The catalogue / download refusals, on top of the definition file's own codes.
DefinitionCatalogRefusalCode = Literal[
    "source_not_found",
    "source_disabled",
    "catalog_entry_not_found",
    "version_unavailable",
    "catalog_not_loaded",
    "file_hash_mismatch",
    "file_size_mismatch",
    "definition_mismatch",
    "fetch_failed",
    "update_not_available",
    "update_source_missing",
    "setting_not_changed",
    "setting_unknown",
]


class DefinitionSourceRefusal(BaseModel):
    """A refused source, catalogue or update request - the 422 ``detail``: ``{code, field,
    message}``. ``code`` is a source's own, a catalogue's, a definition file's, or the code of a
    create/patch validator the update went through."""

    code: str
    field: str | None = None
    message: str


class DefinitionSourceRefusalResponse(BaseModel):
    detail: DefinitionSourceRefusal


DEFINITION_SOURCE_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {"model": DefinitionSourceRefusalResponse, "description": "The request was refused."}
}


class DefinitionSourceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(max_length=DEFINITION_SOURCE_NAME_MAX_LENGTH * 4)
    base_url: str = Field(max_length=DEFINITION_SOURCE_URL_MAX_LENGTH * 2)
    enabled: bool = True


class DefinitionSourcePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=DEFINITION_SOURCE_NAME_MAX_LENGTH * 4)
    base_url: str | None = Field(default=None, max_length=DEFINITION_SOURCE_URL_MAX_LENGTH * 2)
    enabled: bool | None = None


class DefinitionSourceTokenSet(BaseModel):
    """The bearer token for the source. Write-only: nothing ever returns it."""

    model_config = ConfigDict(extra="forbid")

    token: SecretStr = Field(max_length=DEFINITION_SOURCE_TOKEN_MAX_BYTES * 2)


class DefinitionSourceResponse(BaseModel):
    id: UUID
    display_name: str
    base_url: str
    enabled: bool
    # The token itself is never returned.
    has_token: bool
    fetched_at: datetime | None = None
    fetch_error: str | None = None
    # Definitions in the cached catalogue; None until the first successful fetch.
    definition_count: int | None = None
    created_at: datetime
    updated_at: datetime


# --- the catalogue -------------------------------------------------------------------------------


class CatalogUnavailableVersion(BaseModel):
    """A version this CollHive cannot run, and why."""

    version: str
    reason: Literal["definition_schema_unsupported", "context_api_unsupported"]


class CatalogImportedAs(BaseModel):
    """A record imported from this definition."""

    server_id: UUID
    display_name: str
    version: str
    # The newest compatible version when it is newer than the imported one.
    update_available: str | None = None


class CatalogEntry(BaseModel):
    source_id: UUID
    source_name: str
    kind: DefinitionKindName
    id: str
    name: str
    summary: str
    # The newest version this CollHive can run (None when none).
    latest_version: str | None = None
    # Every version this CollHive can run, newest first.
    versions: list[str]
    unavailable_versions: list[CatalogUnavailableVersion]
    imported_as: list[CatalogImportedAs]


class CatalogSourceStatus(BaseModel):
    id: UUID
    display_name: str
    fetched_at: datetime | None = None
    fetch_error: str | None = None


class CatalogResponse(BaseModel):
    entries: list[CatalogEntry]
    # The enabled sources, with how their last fetch went (an entry list can be empty because a
    # source failed).
    sources: list[CatalogSourceStatus]
    # Versions across the entries that this CollHive cannot run.
    unavailable_count: int


class SourceDefinitionVersion(BaseModel):
    """A version a source lists, and whether this CollHive can run it."""

    version: str
    compatible: bool
    # Why not, when not compatible (the catalogue's own reason).
    reason: Literal["definition_schema_unsupported", "context_api_unsupported"] | None = None


class SourceDefinition(BaseModel):
    kind: DefinitionKindName
    id: str
    name: str
    summary: str
    # Every version the index lists, newest first.
    versions: list[SourceDefinitionVersion]
    imported_as: list[CatalogImportedAs]


class SourceDefinitionsResponse(BaseModel):
    """What one source offered at its last fetch (never fetched by this call)."""

    source_id: UUID
    enabled: bool
    fetched_at: datetime | None = None
    fetch_error: str | None = None
    definitions: list[SourceDefinition]


class CatalogPick(BaseModel):
    """One version of one definition of one source."""

    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    kind: DefinitionKindName
    definition_id: str
    version: str


class CatalogUse(CatalogPick):
    display_name: str | None = Field(default=None, max_length=200)
    # The runner the record is created on (null: the default runner). A size
    # the definition asks for above its maximum is refused (422), naming the numbers.
    runner_id: UUID | None = None


# --- update from definition ----------------------------------------------------------------------


class DefinitionChange(BaseModel):
    """One field that differs between the record and the definition's newer version."""

    field: str
    label: str
    before: str
    after: str


class SourceCodeDiff(BaseModel):
    text: str
    truncated: bool


class DefinitionUpdatePreview(BaseModel):
    """What updating a record from a newer version would change. Nothing was written."""

    kind: DefinitionKindName
    server_id: UUID
    source_id: UUID
    source_name: str
    definition_id: str
    current_version: str
    new_version: str
    # A service: the unified diff of its draft code against the definition's entry file.
    code_diff: SourceCodeDiff | None = None
    code_changed: bool = False
    # Part of the new draft (a service) or of the one PATCH (a workspace): packages and the image.
    package_changes: list[DefinitionChange]
    # A service only: its live settings (network, auth, limits). Never applied with the draft;
    # the admin applies each one on its own.
    setting_changes: list[DefinitionChange]
    # A workspace: everything else (limits, tools, flags), applied with the PATCH.
    workspace_changes: list[DefinitionChange]
    # A service: secret names the definition reads that the service has no value for.
    secrets_missing: list[str]
    # A workspace: the site list the new version suggests, when it differs from the record's own.
    # An update never applies it (the admin's list is kept); null when it states none or the same.
    suggested_network_allowlist: list[str] | None = None


class DefinitionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Default: the newest compatible version the source offers.
    version: str | None = None


class DefinitionSettingsRequest(BaseModel):
    """Apply live-setting differences of a service, each on its own."""

    model_config = ConfigDict(extra="forbid")

    version: str
    fields: list[str] = Field(min_length=1, max_length=32)


class DefinitionUpdateResponse(BaseModel):
    kind: DefinitionKindName
    server_id: UUID
    version: str
    # A service: the new unpublished version the update queued (None if the code and packages
    # were already the same).
    revision_id: UUID | None = None
    # A service: the live-setting differences the update did NOT apply.
    setting_changes: list[DefinitionChange] = []
    # A workspace: the site list the definition suggests when it differs from the record's own,
    # which the update kept as it was (null: the definition states none, or the same).
    suggested_network_allowlist: list[str] | None = None


class DefinitionSettingsResponse(BaseModel):
    server_id: UUID
    applied: list[str]
    setting_changes: list[DefinitionChange]
