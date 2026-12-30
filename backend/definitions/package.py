"""Reading and writing a definition file.

A definition file is a **zip** of the definition's folder - ``definition.yaml``, a
service's entry file and an optional ``README.md`` - or, for a workspace, a bare
``definition.yaml``. The file comes from an admin's disk, so everything about it is
untrusted:

- the archive is read by the **bytes actually read**, never the sizes it declares: each
  member is read through a cap, the total is capped, and the unpacked bytes over the
  upload's own size must stay under a ratio (a bomb is a few hundred bytes of ``a``);
- only the known names sit at the root, and the helper files the definition lists under
  ``helpers/``: no ``..``, no absolute or drive path, no backslash, no symlink or other
  special file, no encrypted member, no duplicate name, and at most ``DEFINITION_ZIP_MAX_FILES``
  files. Tolerated, as ordinary zip tools write them: empty folder entries (not counted as
  files), a top-level ``__MACOSX/`` folder and ``.DS_Store`` files, and one wrapping folder
  (stripped; never one named ``helpers``). Entries of any kind are capped at
  ``DEFINITION_ZIP_MAX_ENTRIES``. A helper file the definition does not list, or lists and
  is missing, or whose sha256 or size differs, is a named refusal; a helper must be text;
- the YAML is ``safe_load`` (no Python objects), bounded in size, with no aliases (a
  billion-laughs document) and no duplicate keys;
- a refusal names its code and the offending path and never echoes a value from the file.

``parse_definition_upload`` is pure and database-free; the service layer
(``backend/services/definitions.py``) runs the create validators on what it returns.
"""

from __future__ import annotations

import hashlib
import io
import re
import stat
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import ValidationError

from backend.constants import (
    DEFINITION_HELPERS_DIR,
    DEFINITION_README_FILE,
    DEFINITION_README_MAX_BYTES,
    DEFINITION_SCHEMA_VERSIONS,
    DEFINITION_UNPACKED_MAX_BYTES,
    DEFINITION_UPLOAD_MAX_BYTES,
    DEFINITION_YAML_FILE,
    DEFINITION_YAML_MAX_BYTES,
    DEFINITION_ZIP_MAX_ENTRIES,
    DEFINITION_ZIP_MAX_FILES,
    DEFINITION_ZIP_MAX_RATIO,
    DEFINITION_ZIP_RATIO_FLOOR_BYTES,
    HELPER_FILE_MAX_BYTES,
    MACOS_ARCHIVE_JUNK_DIR,
    MACOS_DS_STORE_FILE,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_DAEMONS_MIN_CONTEXT_API,
    SERVICE_DEFINITION_SCHEMA_VERSIONS,
    SERVICE_FILES_MIN_CONTEXT_API,
    SERVICE_HELPERS_MIN_CONTEXT_API,
    SERVICE_SETTINGS_MIN_CONTEXT_API,
    SERVICE_SOURCE_MAX_BYTES,
    SERVICE_STORAGE_MIN_CONTEXT_API,
    SERVICE_STREAM_MIN_CONTEXT_API,
    WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA,
)
from backend.definitions.errors import DefinitionError
from backend.environments import helper_files as helper_rules
from backend.environments.manifest import declared_secret_inputs
from backend.schemas.definitions import (
    DEFINITION_ADAPTER,
    DefinitionFileInfo,
    DefinitionHelper,
    ServiceDefinition,
    WorkspaceDefinition,
    definition_json,
)

_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_MESSAGE_MAX = 300

#: Fields a definition never holds, whatever their value: a credential or a switch
#: that is the importing admin's to set. Refused by name.
FORBIDDEN_FIELDS = {
    "oauth_client_id": "the OAuth client id is the importing admin's to enter",
    "oauth_client_secret": "an OAuth client secret is never part of a definition",
    "client_id": "the OAuth client id is the importing admin's to enter",
    "client_secret": "an OAuth client secret is never part of a definition",
    "api_key": "an API key is never part of a definition",
    "static_api_key": "an API key is never part of a definition",
    "secret_values": "a secret's value is never part of a definition",
    "enabled": "an imported record always starts disabled; the admin enables it",
    "display_name": "the display name is chosen on import",
}


@dataclass
class ParsedDefinition:
    """A definition file after parsing and shape validation (the create validators
    have not run). *files* are the files of the archive with their hashes; *source*
    is a service's entry file; *incompatible* is set when this CollHive cannot run it."""

    definition: WorkspaceDefinition | ServiceDefinition
    files: list[DefinitionFileInfo]
    source: str | None
    incompatible: DefinitionError | None = None
    #: The helper files' text by path (as listed in ``definition.yaml``; the archive holds each
    #: as ``helpers/<path>``). Verified against the listed sha256 and size.
    helper_contents: dict[str, str] = field(default_factory=dict)

    @property
    def compatible(self) -> bool:
        return self.incompatible is None


def _info(path: str, data: bytes) -> DefinitionFileInfo:
    return DefinitionFileInfo(path=path, sha256=hashlib.sha256(data).hexdigest(), size=len(data))


# --- the YAML ------------------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a key written twice (``safe_load`` keeps the last)."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, str):
                raise yaml.constructor.ConstructorError(
                    None, None, "a key is not text", key_node.start_mark
                )
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, "a key appears twice", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


# A definition holds no dates: a date-looking value stays text (and an invalid one cannot raise).
_Loader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _yaml_error(exc: Exception) -> DefinitionError:
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f" near line {mark.line + 1}" if mark is not None else ""
    return DefinitionError(
        "yaml_invalid", DEFINITION_YAML_FILE, f"{DEFINITION_YAML_FILE} is not valid YAML{where}."
    )


def load_yaml(text: str) -> object:
    """``text`` as one YAML document, safely. ``DefinitionError`` for anything else."""
    try:
        for event in yaml.parse(text, Loader=_Loader):
            if isinstance(event, yaml.AliasEvent):
                raise DefinitionError(
                    "yaml_aliases_unsupported",
                    DEFINITION_YAML_FILE,
                    "YAML anchors and aliases are not supported in a definition.",
                )
        return yaml.load(text, Loader=_Loader)  # noqa: S506 - _Loader is a SafeLoader
    except DefinitionError:
        raise
    except yaml.YAMLError as exc:
        raise _yaml_error(exc) from exc
    except RecursionError as exc:
        raise DefinitionError(
            "yaml_invalid", DEFINITION_YAML_FILE, f"{DEFINITION_YAML_FILE} is nested too deeply."
        ) from exc
    except (ValueError, OverflowError) as exc:
        # A number too long to read, or a scalar PyYAML cannot construct: never echoed.
        raise _yaml_error(exc) from exc


# --- the shape -----------------------------------------------------------------------------


def _path(loc: tuple[Any, ...]) -> str | None:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or None


def _check_shape(raw: object) -> WorkspaceDefinition | ServiceDefinition:
    if not isinstance(raw, dict):
        raise DefinitionError(
            "definition_invalid", None, f"{DEFINITION_YAML_FILE} must be a mapping of fields."
        )
    requires = raw.get("requires")
    if isinstance(requires, dict) and "definition_schema" in requires:
        version = requires["definition_schema"]
        # A service stays at format 1 (it declares its newer features through context_api).
        readable = (
            SERVICE_DEFINITION_SCHEMA_VERSIONS
            if raw.get("kind") == "service"
            else DEFINITION_SCHEMA_VERSIONS
        )
        if isinstance(version, bool) or version not in readable:
            supported = ", ".join(str(v) for v in readable)
            raise DefinitionError(
                "definition_schema_unsupported",
                "requires.definition_schema",
                f"This CollHive reads definition schema {supported}; the file asks for another.",
            )
    for key, reason in FORBIDDEN_FIELDS.items():
        if key in raw:
            raise DefinitionError("forbidden_field", key, f"{key} is not allowed: {reason}.")
    if "secrets" in raw and not isinstance(raw["secrets"], list):
        raise DefinitionError(
            "forbidden_field",
            "secrets",
            "secrets lists the names of the secrets the code reads; a secret's value is never "
            "part of a definition.",
        )
    try:
        definition = DEFINITION_ADAPTER.validate_python(raw)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False, include_context=False)[0]
        loc = tuple(error["loc"])
        kind = raw.get("kind")
        if loc and loc[0] == kind:
            loc = loc[1:]
        if error["type"] in {"union_tag_invalid", "union_tag_not_found"}:
            loc = ("kind",)
        elif error["type"] == "value_error" and not loc:
            loc = ("requires",)
        field = _path(loc)
        if error["type"] == "extra_forbidden":
            raise DefinitionError(
                "unknown_field", field, f"{field} is not a field of a definition."
            ) from exc
        message = str(error["msg"])[:_MESSAGE_MAX]
        raise DefinitionError(
            "definition_invalid", field, f"{field or 'The definition'}: {message}"
        ) from exc
    _check_storage_context_api(definition)
    _check_daemons_context_api(definition)
    _check_files_context_api(definition)
    _check_stream(definition)
    _check_helpers_version(definition)
    _check_workspace_daemons_version(definition)
    _check_workspace_site_allowlist_version(definition)
    _check_workspace_secret_version(definition)
    _check_settings_version(definition)
    return definition


def _check_settings_version(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A definition with ``settings`` needs a newer CollHive than one that does not know them: a
    workspace declares ``definition_schema`` 7 or more, a service ``context_api`` 8 or more, so an
    older CollHive says "needs a newer CollHive" instead of failing on an unknown field."""
    if not definition.settings:
        return
    if isinstance(definition, WorkspaceDefinition):
        declared_schema = definition.requires.definition_schema
        if declared_schema < WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA:
            raise DefinitionError(
                "definition_invalid",
                "requires.definition_schema",
                f"requires.definition_schema must be {WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA} "
                f"or more for a workspace with settings (it declares {declared_schema}).",
            )
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_SETTINGS_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_SETTINGS_MIN_CONTEXT_API} or more for a "
            f"service with settings (it declares {declared}).",
        )


def _check_workspace_secret_version(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A workspace with a tool that takes a secret (``x-collhive-secret``) declares
    ``definition_schema`` 6 or more, so an older CollHive says "needs a newer CollHive" instead of
    treating the keyword as unknown and handing the model a plain string input."""
    if not isinstance(definition, WorkspaceDefinition):
        return
    declared = definition.requires.definition_schema
    if declared < WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA and any(
        declared_secret_inputs(t.input_schema) for t in definition.tools
    ):
        raise DefinitionError(
            "definition_invalid",
            "requires.definition_schema",
            f"requires.definition_schema must be {WORKSPACE_SECRET_MIN_DEFINITION_SCHEMA} or "
            f"more for a workspace with a tool that takes a secret (it declares {declared}).",
        )


def _check_workspace_site_allowlist_version(
    definition: WorkspaceDefinition | ServiceDefinition,
) -> None:
    """A workspace with a ``network_allowlist`` declares ``definition_schema`` 5 or more, so an
    older CollHive says "needs a newer CollHive" instead of failing on an unknown field."""
    if not isinstance(definition, WorkspaceDefinition) or definition.network_allowlist is None:
        return
    declared = definition.requires.definition_schema
    if declared < WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA:
        raise DefinitionError(
            "definition_invalid",
            "requires.definition_schema",
            f"requires.definition_schema must be {WORKSPACE_SITE_ALLOWLIST_MIN_DEFINITION_SCHEMA} "
            f"or more for a workspace with a site list (it declares {declared}).",
        )


def _check_workspace_daemons_version(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A workspace with ``daemons`` declares ``definition_schema`` 4 or more, so an older
    CollHive says "needs a newer CollHive" instead of failing on an unknown field."""
    if not isinstance(definition, WorkspaceDefinition) or definition.daemons is None:
        return
    declared = definition.requires.definition_schema
    if declared < WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA:
        raise DefinitionError(
            "definition_invalid",
            "requires.definition_schema",
            f"requires.definition_schema must be {WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA} or "
            f"more for a workspace with daemons (it declares {declared}).",
        )


def _check_helpers_version(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """Helper files need a newer CollHive than one that does not know them: a workspace with
    ``helpers`` declares ``definition_schema`` 3 or more, a service ``context_api`` 6 or more,
    so an older CollHive says "needs a newer CollHive" instead of failing on an unknown field."""
    if not definition.helpers:
        return
    if isinstance(definition, WorkspaceDefinition):
        declared_schema = definition.requires.definition_schema
        if declared_schema < WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA:
            raise DefinitionError(
                "definition_invalid",
                "requires.definition_schema",
                f"requires.definition_schema must be {WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA} "
                f"or more for a workspace with helper files (it declares {declared_schema}).",
            )
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_HELPERS_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_HELPERS_MIN_CONTEXT_API} or more for a "
            f"service with helper files (it declares {declared}).",
        )


def _check_stream(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """The live view rules. A service with a ``stream`` block needs context API 4 or more, and
    with daemons ``stream.daemon_safe: true`` (a daemon is shared by every employee: one that
    produced what is streamed would show an employee another's pages). A workspace with a tool
    that has a ``live_view`` needs definition schema 2, so an older CollHive says "needs a newer
    CollHive" instead of dropping the setting."""
    if isinstance(definition, WorkspaceDefinition):
        declared_schema = definition.requires.definition_schema
        if (
            any(t.live_view for t in definition.tools) or definition.stream is not None
        ) and declared_schema < WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA:
            raise DefinitionError(
                "definition_invalid",
                "requires.definition_schema",
                f"requires.definition_schema must be {WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA} "
                f"or more for a workspace with a live view (it declares {declared_schema}).",
            )
        return
    if definition.stream is None:
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_STREAM_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_STREAM_MIN_CONTEXT_API} or more for a "
            f"service with a live view (it declares {declared}).",
        )
    if definition.stream.tools and definition.daemons and not definition.stream.daemon_safe:
        raise DefinitionError(
            "definition_invalid",
            "stream.daemon_safe",
            "A service with daemons that streams a live view must state stream.daemon_safe: "
            "true, that no daemon produces what is streamed (a daemon is shared by every "
            "employee).",
        )


def _check_storage_context_api(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A service with a ``storage`` block needs context API 2 or more: an older CollHive then
    says "needs a newer CollHive" (``context_api_unsupported``), not a failure on the unknown
    field."""
    if not isinstance(definition, ServiceDefinition) or definition.storage is None:
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_STORAGE_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_STORAGE_MIN_CONTEXT_API} or more for a "
            f"service with storage (it declares {declared}).",
        )


def _check_daemons_context_api(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A service with ``daemons`` needs context API 3 or more: an older CollHive then says
    "needs a newer CollHive", not a failure on the unknown field."""
    if not isinstance(definition, ServiceDefinition) or definition.daemons is None:
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_DAEMONS_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_DAEMONS_MIN_CONTEXT_API} or more for a "
            f"service with daemons (it declares {declared}).",
        )


def _check_files_context_api(definition: WorkspaceDefinition | ServiceDefinition) -> None:
    """A service with ``files`` needs context API 3 or more: an older CollHive then says
    "needs a newer CollHive", not a failure on the unknown field."""
    if not isinstance(definition, ServiceDefinition) or not definition.files:
        return
    declared = definition.requires.context_api
    if declared is not None and declared < SERVICE_FILES_MIN_CONTEXT_API:
        raise DefinitionError(
            "definition_invalid",
            "requires.context_api",
            f"requires.context_api must be {SERVICE_FILES_MIN_CONTEXT_API} or more for a "
            f"service with build-time files (it declares {declared}).",
        )


def _compatibility(definition: WorkspaceDefinition | ServiceDefinition) -> DefinitionError | None:
    needed = definition.requires.context_api
    if needed is not None and needed > SERVICE_CONTEXT_API_VERSION:
        return DefinitionError(
            "context_api_unsupported",
            "requires.context_api",
            f"The service needs the context API version {needed}; this CollHive provides "
            f"{SERVICE_CONTEXT_API_VERSION}. Update CollHive to import it.",
        )
    return None


# --- the archive ---------------------------------------------------------------------------


def _decode(name: str, data: bytes, *, signature: bool = False) -> str:
    try:
        return data.decode("utf-8-sig" if signature else "utf-8")
    except UnicodeDecodeError as exc:
        raise DefinitionError("file_not_utf8", name, f"{name} is not UTF-8 text.") from exc


def _check_path(name: str) -> None:
    if (
        "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or _DRIVE_RE.match(name)
        or ".." in name.split("/")
    ):
        raise DefinitionError(
            "zip_unsafe_path", None, "The archive holds a path that leaves its folder."
        )


def _is_junk(name: str) -> bool:
    """What macOS's Finder adds to a zip: resource-fork entries and ``.DS_Store`` files.

    Only these exact names; any other dot-file stays refused by the helper rules."""
    parts = name.split("/")
    return parts[0] == MACOS_ARCHIVE_JUNK_DIR or parts[-1] == MACOS_DS_STORE_FILE


def _check_member(info: zipfile.ZipInfo, name: str, seen: set[str]) -> None:
    """Check one file member under its (possibly re-rooted) ``name``."""
    if "/" in name and not name.startswith(f"{DEFINITION_HELPERS_DIR}/"):
        raise DefinitionError(
            "zip_directory_entry",
            None,
            "The archive must hold its files at the root (helper files under helpers/), with no "
            "other folders.",
        )
    if name in seen:
        raise DefinitionError("zip_duplicate_file", name, f"{name} appears twice in the archive.")
    seen.add(name)
    if info.flag_bits & 0x1:
        raise DefinitionError("zip_encrypted", name, f"{name} is encrypted.")
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFREG):
        raise DefinitionError(
            "zip_symlink", name, f"{name} is a link or special file; only plain files are allowed."
        )


def _file_members(members: list[zipfile.ZipInfo]) -> list[tuple[zipfile.ZipInfo, str]]:
    """The file members with the name each lands under.

    Folder entries and macOS junk are dropped (their paths are still checked). When every
    file sits under one common top folder (and none at the root) that folder is stripped, as
    when a folder is compressed rather than its contents; a folder named ``helpers`` never is."""
    kept: list[zipfile.ZipInfo] = []
    for info in members:
        _check_path(info.filename)
        if _is_junk(info.filename):
            continue
        if info.filename.endswith("/"):
            if info.file_size:
                raise DefinitionError(
                    "zip_directory_entry", None, "The archive holds a folder entry with content."
                )
            continue
        kept.append(info)
    if len(kept) > DEFINITION_ZIP_MAX_FILES:
        raise DefinitionError(
            "zip_too_many_files",
            None,
            f"The archive holds {len(kept)} files; at most {DEFINITION_ZIP_MAX_FILES}.",
        )
    tops = {i.filename.split("/", 1)[0] for i in kept if "/" in i.filename}
    wrapped = (
        bool(kept)
        and all("/" in i.filename for i in kept)
        and len(tops) == 1
        and tops != {DEFINITION_HELPERS_DIR}
    )
    if not wrapped:
        return [(i, i.filename) for i in kept]
    return [(i, i.filename.split("/", 1)[1]) for i in kept]


def _cap_for(name: str) -> int:
    if name.startswith(f"{DEFINITION_HELPERS_DIR}/"):
        return HELPER_FILE_MAX_BYTES
    if name == DEFINITION_YAML_FILE:
        return DEFINITION_YAML_MAX_BYTES
    if name == DEFINITION_README_FILE:
        return DEFINITION_README_MAX_BYTES
    return SERVICE_SOURCE_MAX_BYTES


def _read_zip(data: bytes) -> dict[str, bytes]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise DefinitionError("not_a_zip", None, "The file is not a readable zip archive.") from exc
    members = archive.infolist()
    if len(members) > DEFINITION_ZIP_MAX_ENTRIES:
        raise DefinitionError(
            "zip_too_many_files",
            None,
            f"The archive holds {len(members)} entries; at most {DEFINITION_ZIP_MAX_ENTRIES}.",
        )
    named = _file_members(members)
    seen: set[str] = set()
    for info, name in named:
        _check_member(info, name, seen)
    files: dict[str, bytes] = {}
    total = 0
    for info, name in named:
        cap = _cap_for(name)
        try:
            with archive.open(info) as handle:
                content = handle.read(cap + 1)
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, EOFError, RuntimeError) as exc:
            raise DefinitionError(
                "not_a_zip", name, f"{name} could not be read from the archive."
            ) from exc
        if len(content) > cap:
            raise DefinitionError("zip_too_large", name, f"{name} is larger than {cap} bytes.")
        total += len(content)
        if total > DEFINITION_UNPACKED_MAX_BYTES:
            raise DefinitionError(
                "zip_too_large",
                None,
                f"The archive unpacks to more than {DEFINITION_UNPACKED_MAX_BYTES} bytes.",
            )
        files[name] = content
    if (
        total > DEFINITION_ZIP_RATIO_FLOOR_BYTES
        and total / max(len(data), 1) > DEFINITION_ZIP_MAX_RATIO
    ):
        raise DefinitionError(
            "zip_ratio_too_high", None, "The archive compresses suspiciously well; it was refused."
        )
    return files


def parse_definition_upload(data: bytes) -> ParsedDefinition:
    """Read a definition file's bytes: a zip, or a bare ``definition.yaml``.

    Raises ``DefinitionError`` for everything wrong with the file itself. A service
    needs its entry file in the archive (a bare yaml is refused ``entry_file_missing``).
    """
    if not data:
        raise DefinitionError("file_missing", None, "No file was uploaded.")
    if len(data) > DEFINITION_UPLOAD_MAX_BYTES:
        raise DefinitionError(
            "file_too_large", None, f"The file is larger than {DEFINITION_UPLOAD_MAX_BYTES} bytes."
        )
    if data.startswith(_ZIP_MAGICS):
        files = _read_zip(data)
    else:
        if len(data) > DEFINITION_YAML_MAX_BYTES:
            raise DefinitionError(
                "yaml_too_large",
                DEFINITION_YAML_FILE,
                f"{DEFINITION_YAML_FILE} is larger than {DEFINITION_YAML_MAX_BYTES} bytes.",
            )
        files = {DEFINITION_YAML_FILE: data}
    if DEFINITION_YAML_FILE not in files:
        raise DefinitionError(
            "definition_file_missing",
            DEFINITION_YAML_FILE,
            f"The archive has no {DEFINITION_YAML_FILE}.",
        )
    definition = _check_shape(
        load_yaml(_decode(DEFINITION_YAML_FILE, files[DEFINITION_YAML_FILE], signature=True))
    )
    source: str | None = None
    allowed = {DEFINITION_YAML_FILE, DEFINITION_README_FILE}
    helper_contents = _read_helpers(definition.helpers, files)
    allowed.update(f"{DEFINITION_HELPERS_DIR}/{path}" for path in helper_contents)
    if isinstance(definition, ServiceDefinition):
        if definition.entry not in files:
            raise DefinitionError(
                "entry_file_missing",
                "entry",
                f"A service needs its entry file {definition.entry!r} beside "
                f"{DEFINITION_YAML_FILE}; a bare {DEFINITION_YAML_FILE} is not enough.",
            )
        allowed.add(definition.entry)
        source = _decode(definition.entry, files[definition.entry])
    for name in files:
        if name not in allowed:
            raise DefinitionError("zip_unknown_file", name, f"{name} is not part of a definition.")
    return ParsedDefinition(
        definition=definition,
        files=[_info(name, content) for name, content in files.items()],
        source=source,
        incompatible=_compatibility(definition),
        helper_contents=helper_contents,
    )


def _read_helpers(listed: list[DefinitionHelper], files: dict[str, bytes]) -> dict[str, str]:
    """The text of each helper file the definition lists, read from the files of the archive
    (``helpers/<path>``): a listed file that is missing, whose size or sha256 differs from the
    listing, or that is not UTF-8 text without a NUL byte is refused naming the file."""
    out: dict[str, str] = {}
    for helper in listed:
        name = f"{DEFINITION_HELPERS_DIR}/{helper.path}"
        data = files.get(name)
        if data is None:
            raise DefinitionError(
                "helper_file_missing",
                name,
                f"{name} is listed in helpers but is not in the definition.",
            )
        if len(data) != helper.size or hashlib.sha256(data).hexdigest() != helper.sha256:
            raise DefinitionError(
                "helper_file_mismatch",
                name,
                f"{name} is not the size and sha256 listed for it in helpers; refused.",
            )
        try:
            out[helper.path] = helper_rules.decode_text(helper.path, data)
        except helper_rules.HelperFileError as exc:
            raise DefinitionError("helper_file_invalid", name, str(exc)) from exc
    return out


# --- writing -------------------------------------------------------------------------------

#: A fixed timestamp and mode, so the same definition always zips to the same bytes.
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def definition_yaml(definition: WorkspaceDefinition | ServiceDefinition) -> str:
    return yaml.safe_dump(
        definition_json(definition),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=100,
    )


def build_definition_zip(
    definition: WorkspaceDefinition | ServiceDefinition,
    source: str | None,
    helper_contents: dict[str, str] | None = None,
) -> tuple[bytes, list[DefinitionFileInfo]]:
    """The zip of a definition: ``definition.yaml``, for a service its entry file and each helper
    file under ``helpers/`` (*helper_contents*, the text of each path the definition lists).
    Returns the bytes and the files' hashes."""
    members: list[tuple[str, bytes]] = [
        (DEFINITION_YAML_FILE, definition_yaml(definition).encode("utf-8"))
    ]
    if isinstance(definition, ServiceDefinition):
        members.append((definition.entry, (source or "").encode("utf-8")))
    for helper in definition.helpers:
        members.append(
            (
                f"{DEFINITION_HELPERS_DIR}/{helper.path}",
                (helper_contents or {})[helper.path].encode("utf-8"),
            )
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, content)
    return buffer.getvalue(), [_info(name, content) for name, content in members]
