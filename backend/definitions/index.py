"""Reading a source's ``index.json`` and choosing versions from it.

``parse_index`` validates the bytes a source served (``backend/schemas/definition_sources.py`` is
the format) and refuses an unknown ``index_schema`` by name. ``compatibility`` says whether this
CollHive can run a version; ``compare_versions`` orders semantic versions (pre-releases below their
release), which "Update available" and "latest version" both use.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from pydantic import ValidationError

from backend.constants import (
    DEFINITION_SCHEMA_VERSIONS,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_DEFINITION_SCHEMA_VERSIONS,
)
from backend.schemas.definition_sources import (
    INDEX_SCHEMA_VERSION,
    DefinitionIndex,
    IndexDefinition,
    IndexVersion,
)

_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


@dataclass
class CatalogIndexError(Exception):
    """The catalogue a source served is unusable. ``code`` is ``index_schema_unsupported`` or
    ``index_invalid``; ``message`` is one sentence for the admin (never a value from the file)."""

    code: str
    message: str

    def __str__(self) -> str:
        return self.message


def parse_index(data: bytes) -> DefinitionIndex:
    try:
        raw = json.loads(data)
    except (ValueError, RecursionError, UnicodeDecodeError) as exc:
        raise CatalogIndexError(
            "index_invalid", "The source's index.json is not valid JSON."
        ) from exc
    if not isinstance(raw, dict):
        raise CatalogIndexError("index_invalid", "The source's index.json is not a JSON object.")
    schema = raw.get("index_schema")
    if schema != INDEX_SCHEMA_VERSION or isinstance(schema, bool):
        raise CatalogIndexError(
            "index_schema_unsupported",
            "The source's index.json uses a format version this CollHive does not read "
            f"(it reads {INDEX_SCHEMA_VERSION}).",
        )
    try:
        return DefinitionIndex.model_validate(raw)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False, include_context=False)[0]
        where = ".".join(str(p) for p in error["loc"])
        raise CatalogIndexError(
            "index_invalid",
            f"The source's index.json is not valid ({where}: {error['msg'][:120]}).",
        ) from exc


def compatibility(version: IndexVersion, kind: str | None = None) -> str | None:
    """None when this CollHive can run *version*, else the reason code. *kind* (the entry's
    ``workspace`` or ``service``): a service reads fewer definition schemas than a workspace
    (the live view's schema 2 is a workspace's), so a service entry at 2 is not offered."""
    readable = (
        SERVICE_DEFINITION_SCHEMA_VERSIONS if kind == "service" else DEFINITION_SCHEMA_VERSIONS
    )
    if version.requires.definition_schema not in readable:
        return "definition_schema_unsupported"
    needed = version.requires.context_api
    if needed is not None and needed > SERVICE_CONTEXT_API_VERSION:
        return "context_api_unsupported"
    return None


def _key(version: str) -> tuple[tuple[int, int, int], list[tuple[int, int | str]] | None]:
    match = _SEMVER_RE.fullmatch(version)
    if match is None:
        return (0, 0, 0), None
    major, minor, patch, pre = match.groups()
    numbers = (int(major), int(minor), int(patch))
    if pre is None:
        return numbers, None
    # Semver §11: numeric identifiers sort below alphanumeric ones, numerically.
    parts: list[tuple[int, int | str]] = [
        (0, int(p)) if p.isdigit() else (1, p) for p in pre.split(".")
    ]
    return numbers, parts


def compare_versions(a: str, b: str) -> int:
    """-1, 0 or 1: semantic-version precedence (build metadata ignored)."""
    (na, pa), (nb, pb) = _key(a), _key(b)
    if na != nb:
        return -1 if na < nb else 1
    if pa is None and pb is None:
        return 0
    if pa is None:
        return 1
    if pb is None:
        return -1
    if pa == pb:
        return 0
    return -1 if pa < pb else 1


def sort_newest_first(versions: list[str]) -> list[str]:
    from functools import cmp_to_key

    return sorted(versions, key=cmp_to_key(lambda x, y: compare_versions(y, x)))


def newer_than(candidate: str, current: str) -> bool:
    """*candidate* is offered as an update over *current*: newer by precedence, and a
    pre-release only when *current* is one too."""
    if compare_versions(candidate, current) <= 0:
        return False
    return _key(candidate)[1] is None or _key(current)[1] is not None


def compatible_versions(definition: IndexDefinition) -> list[IndexVersion]:
    ordered = sort_newest_first([v.version for v in definition.versions])
    by_version = {v.version: v for v in definition.versions}
    return [by_version[n] for n in ordered if compatibility(by_version[n], definition.kind) is None]


def find_definition(
    index: DefinitionIndex, kind: str, definition_id: str
) -> IndexDefinition | None:
    for definition in index.definitions:
        if definition.kind == kind and definition.id == definition_id:
            return definition
    return None


def newest_update(definition: IndexDefinition, current: str) -> str | None:
    """The newest version this CollHive can run that is an update over *current*, or None."""
    for candidate in compatible_versions(definition):
        if newer_than(candidate.version, current):
            return candidate.version
    return None
