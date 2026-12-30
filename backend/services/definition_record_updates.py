"""Update a record from a newer version of its definition.

A workspace or service imported from a catalogue source is offered the source's newer version
("Update available", computed from the cached catalogue). This module reviews and applies it, on
the files the catalogue lists (downloaded and verified exactly as a first import is):

- **preview** (``preview_update``) writes nothing. It returns the code diff (services), the package
  differences, and - for a service - the **live-setting** differences, which are never applied with
  the draft; a workspace's other differences (limits, flags, tools) are in ``workspace_changes``.
- **a service update** (``apply_service_update``) saves the new code, packages and daemons (the
  daemons ride with the revision, like the code) through the existing save path
  (``update_service``): a new **unpublished** revision (and an image build if the packages
  changed) the admin tries and publishes as any other. Employees keep calling the published
  version. The live settings - the network allowlist, the sign-in, the limits - are listed in the
  response and applied only when the admin asks, one group at a time (``apply_service_settings``).
- **a workspace update** (``apply_workspace_update``) is the whole definition as one PATCH through
  ``update_execution_environment``: audited as any update, with the display name and ``enabled``
  untouched.
- Either way a ``definition_imports`` row (``action='update'``, the source, the files and their
  hashes) is written in the same transaction as the change, and ``definition_updated`` is audited -
  versions, source id and the settings not applied; never the source text.

Updates are never automatic; nothing here is called by a background task.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from backend.constants import (
    DEFAULT_SERVICE_CALL_NPROC,
    SERVICE_DAEMONS_MIN_CONTEXT_API,
    SERVICE_FILES_MIN_CONTEXT_API,
    SERVICE_HELPERS_MIN_CONTEXT_API,
    SERVICE_SETTINGS_MIN_CONTEXT_API,
    SERVICE_STREAM_MIN_CONTEXT_API,
    WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA,
    WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA,
    WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA,
    EnvironmentGpu,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    DefinitionImportAction,
    ServiceRuntime,
)
from backend.definitions.fetch import audit_url
from backend.environments.build_files import file_host, file_name
from backend.environments.network_allowlist import canonical_workspace_allowlist
from backend.environments.sandbox_size import cpus_text
from backend.environments.service_validation import ServiceDefinitionError
from backend.environments.validation import EnvironmentDefinitionError
from backend.schemas.definition_provenance import DefinitionProvenance
from backend.schemas.definition_sources import (
    CatalogPick,
    DefinitionChange,
    DefinitionSettingsResponse,
    DefinitionUpdatePreview,
    DefinitionUpdateResponse,
    SourceCodeDiff,
)
from backend.schemas.definitions import ServiceDefinition, WorkspaceDefinition
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentPatch,
    ExecutionEnvironmentResponse,
)
from backend.schemas.service_daemons import ServiceDaemonDefinition
from backend.schemas.service_stream import ServiceStreamDefinition
from backend.schemas.tool_services import ServicePatch, ServiceResponse
from backend.services import definition_sources as sources
from backend.services import definitions as definitions_service
from backend.services import execution_environments as environments
from backend.services import service_secrets, service_versions
from backend.services import tool_services as services
from backend.services.actor import Actor
from backend.services.definition_imports import ImportRecord
from backend.services.errors import ValidationError
from backend.telemetry.writer import write_admin_action

_TEXT_MAX = 2000
_NONE = "(none)"

#: The live settings of a service, as the groups the admin applies one at a time. Settings that
#: constrain each other (concurrency and memory share; idle and lifetime) are one group, so a
#: group applied alone is always valid.
SETTING_GROUPS: dict[str, str] = {
    "network_allowlist": "Network access",
    "auth": "Sign-in",
    "call_timeout_seconds": "Call timeout",
    "concurrency": "Concurrent calls, memory and threads",
    "lease": "Container idle timeout and lifetime",
    # How the service's process lives between calls. The four settings
    # constrain each other (idle within lifetime; the kept processes by the memory), so one group.
    "lifecycle": "Process lifecycle",
    # The persistent data folder: on/off and its size, one group (the size means nothing off).
    "storage": "Persistent data folder",
    # The live view's rate and frame size (the tools that stream are a change of the draft).
    "stream": "Live view limits",
}

_PACKAGE_FIELDS: dict[str, str] = {
    "base_image": "Base image",
    "packages": "System packages",
    "pip_packages": "Python packages",
    "npm_packages": "Node packages",
    "allow_install_scripts": "Install scripts",
}
_WORKSPACE_PACKAGE_FIELDS: dict[str, str] = {
    **{k: v for k, v in _PACKAGE_FIELDS.items() if k != "allow_install_scripts"},
    "python_enabled": "Python",
    "node_enabled": "Node",
    "allow_install_scripts": "Install scripts",
}
#: The sandbox size a workspace definition may state; shown and applied
#: only when the definition states it - one that states none leaves the record's size alone.
_WORKSPACE_SIZE_FIELDS: dict[str, str] = {
    "cpus": "CPUs",
    "memory_mib": "Memory (MiB)",
    "work_mib": "Work space (MiB)",
}
_WORKSPACE_OTHER_FIELDS: dict[str, str] = {
    "internet_access": "Internet access",
    "exec_tool_enabled": "Command tool",
    "idle_timeout_seconds": "Idle timeout (seconds)",
    "max_lifetime_seconds": "Lifetime (seconds)",
    "max_instances": "Most sandboxes at once",
    "helper_max_count": "Helper scripts per user",
    "helper_max_bytes": "Helper script size (bytes)",
}


def _refuse(code: str, field: str | None, message: str) -> ValidationError:
    return sources.refusal(code, field, message)


def _text(value: Any) -> str:
    if value is None or value == [] or value == "":
        return _NONE
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)[:_TEXT_MAX]


def _file_text(file: Any, *, with_hash: bool = False) -> str:
    text = f"{file_name(file.url)} · {file_host(file.url)} · {file.path}"
    if file.unpack:
        text += " · unpacked"
        if file.strip_components:
            text += f" (strip {file.strip_components})"
    return f"{text} · sha256 {file.sha256[:12]}" if with_hash else text


def _file_changes(current: Any, definition: Any) -> list[DefinitionChange]:
    """The pinned build-time files added, removed or changed, by path. A file
    whose hash changed reads "new version"."""
    before = {f.path: f for f in current.files}
    after = {f.path: f for f in definition.files}
    changes = []
    for path, new in after.items():
        old = before.get(path)
        if old is None:
            changes.append(
                DefinitionChange(
                    field=f"files.{path}", label=f"File {path}", before=_NONE, after=_file_text(new)
                )
            )
        elif (old.url, old.sha256, old.unpack, old.strip_components) != (
            new.url,
            new.sha256,
            new.unpack,
            new.strip_components,
        ):
            note = "new version" if old.sha256 != new.sha256 else "changed"
            changes.append(
                DefinitionChange(
                    field=f"files.{path}",
                    label=f"File {path}",
                    before=_file_text(old, with_hash=True),
                    after=f"{_file_text(new, with_hash=True)} ({note})",
                )
            )
    for path, old in before.items():
        if path not in after:
            changes.append(
                DefinitionChange(
                    field=f"files.{path}", label=f"File {path}", before=_file_text(old), after=_NONE
                )
            )
    # The order the files are applied in is part of the image (a later one may nest in an
    # earlier archive): the same files in another order are a change too.
    kept_before = [p for p in before if p in after]
    kept_after = [p for p in after if p in before]
    if kept_before != kept_after:
        changes.append(
            DefinitionChange(
                field="files.order",
                label="Files",
                before=", ".join(kept_before),
                after="files reordered: " + ", ".join(kept_after),
            )
        )
    return changes


def _helper_text(helper: Any, *, with_hash: bool = False) -> str:
    text = f"{helper.size} bytes" + (" · executable" if helper.executable else "")
    return f"{text} · sha256 {helper.sha256[:12]}" if with_hash else text


def _helper_changes(current: Any, after: list[Any]) -> list[DefinitionChange]:
    """The helper files added, removed or changed, by path (*current*: the record's summaries,
    *after*: what the update would leave). A file whose bytes changed reads "new version"."""
    before = {h.path: h for h in current.helper_files}
    wanted = {h.path: h for h in after}
    changes = []
    for path, new in wanted.items():
        old = before.get(path)
        if old is None:
            changes.append(
                DefinitionChange(
                    field=f"helpers.{path}",
                    label=f"Helper file {path}",
                    before=_NONE,
                    after=_helper_text(new),
                )
            )
        elif (old.sha256, old.executable) != (new.sha256, new.executable):
            note = "new version" if old.sha256 != new.sha256 else "changed"
            changes.append(
                DefinitionChange(
                    field=f"helpers.{path}",
                    label=f"Helper file {path}",
                    before=_helper_text(old, with_hash=True),
                    after=f"{_helper_text(new, with_hash=True)} ({note})",
                )
            )
    for path, old in before.items():
        if path not in wanted:
            changes.append(
                DefinitionChange(
                    field=f"helpers.{path}",
                    label=f"Helper file {path}",
                    before=_helper_text(old),
                    after=_NONE,
                )
            )
    return changes


def _workspace_helpers_stated(definition: WorkspaceDefinition) -> bool:
    """Whether the definition speaks for the helper files: it lists some, or is of a format that
    knows them (definition schema 3 or more; then no list means none)."""
    return bool(definition.helpers) or (
        definition.requires.definition_schema >= WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA
    )


def _service_helpers_stated(definition: ServiceDefinition) -> bool:
    """Likewise for a service: it lists some, or is of context API 6 or more."""
    declared = definition.requires.context_api
    return bool(definition.helpers) or (
        declared is not None and declared >= SERVICE_HELPERS_MIN_CONTEXT_API
    )


def _helpers_after(
    current: Any, definition: WorkspaceDefinition | ServiceDefinition, stated: bool
) -> list[Any]:
    """The helper files the update would leave: the definition's when it speaks for them (an
    update replaces them), else the record's own (an older definition could not have stated them
    and must not remove what an admin added)."""
    return list(definition.helpers) if stated else list(current.helper_files)


def _change(field: str, label: str, before: Any, after: Any) -> DefinitionChange | None:
    if before == after:
        return None
    return DefinitionChange(field=field, label=label, before=_text(before), after=_text(after))


def _diff_fields(labels: dict[str, str], current: Any, definition: Any) -> list[DefinitionChange]:
    out = []
    for field, label in labels.items():
        change = _change(field, label, getattr(current, field), getattr(definition, field))
        if change is not None:
            out.append(change)
    return out


# --- the plan --------------------------------------------------------------------------------


@dataclass
class _Plan:
    kind: str
    record: ServiceResponse | ExecutionEnvironmentResponse
    provenance: DefinitionProvenance
    version: str
    parsed: definitions_service.ParsedDefinition
    source_url: str
    source_name: str


async def _plan(kind: str, server_id: UUID, version: str | None) -> _Plan:
    """The record, where it came from, and the verified files of the version to move to.
    ``NotFoundError`` (404); ``ValidationError`` (422) ``update_source_missing``,
    ``update_not_available`` or any refusal of the download."""
    record: ServiceResponse | ExecutionEnvironmentResponse
    if kind == "service":
        record = await services.get_service(server_id)
    else:
        record = await environments.get_execution_environment(server_id)
    origin = record.imported_from
    if origin is None or origin.source_id is None:
        raise _refuse(
            "update_source_missing",
            None,
            "This record was not imported from a definition source (or that source is gone), "
            "so there is nothing to update it from.",
        )
    chosen = version or (record.update_available.version if record.update_available else None)
    if chosen is None:
        raise _refuse(
            "update_not_available", "version", "No newer version of this definition is on offer."
        )
    pick = CatalogPick(
        source_id=origin.source_id,
        kind=kind,
        definition_id=origin.definition_id,
        version=chosen,  # type: ignore[arg-type]
    )
    downloaded = await sources.download_version(
        pick.source_id, pick.kind, pick.definition_id, pick.version
    )
    sources._check_matches(downloaded, pick)
    parsed = definitions_service.parse_upload(downloaded.zip_bytes)
    return _Plan(
        kind=kind,
        record=record,
        provenance=origin,
        version=chosen,
        parsed=parsed,
        source_url=downloaded.source_url,
        source_name=downloaded.source_name,
    )


# --- a service ---------------------------------------------------------------------------------


def _auth_text(
    auth_type: str | None,
    scope: str | None,
    scheme: str | None,
    header: str | None,
    authorize_url: str | None,
    token_url: str | None,
    scopes: list[str] | None,
) -> str:
    if auth_type in (None, "none"):
        return "No sign-in"
    if auth_type == "static_api_key":
        how = scheme or "bearer"
        if how == "header":
            how = f"header {header}"
        who = (scope or "per_user").replace("_", " ")
        return f"Each employee's own credential ({who}), sent as {how}"
    return (
        f"OAuth: authorize {authorize_url or _NONE}, token {token_url or _NONE}, "
        f"scopes {_text(scopes)}"
    )


def _setting_changes(
    current: ServiceResponse,
    definition: ServiceDefinition,
    allowlist: list[str],
    auth_type: str | None,
    network_access: str,
) -> list[DefinitionChange]:
    """Live-setting differences between *current* and the definition, one per group."""
    new_type = auth_type or "none"
    static = new_type == "static_api_key"
    oauth = new_type == "oauth"
    before_auth = _auth_text(
        current.auth_type,
        current.credential_scope,
        current.credential_scheme,
        current.credential_header,
        current.oauth_authorize_url,
        current.oauth_token_url,
        current.oauth_scopes,
    )
    after_auth = _auth_text(
        new_type,
        definition.credential_scope if static else None,
        definition.credential_scheme if static else None,
        definition.credential_header if static else None,
        definition.oauth_authorize_url if oauth else None,
        definition.oauth_token_url if oauth else None,
        definition.oauth_scopes if oauth else None,
    )
    candidates = [
        _change(
            "network_allowlist",
            SETTING_GROUPS["network_allowlist"],
            _network_text(current.network_access, current.network_allowlist),
            _network_text(network_access, allowlist),
        ),
        _change("auth", SETTING_GROUPS["auth"], before_auth, after_auth),
        _change(
            "call_timeout_seconds",
            SETTING_GROUPS["call_timeout_seconds"],
            current.call_timeout_seconds,
            definition.call_timeout_seconds,
        ),
        _change(
            "concurrency",
            SETTING_GROUPS["concurrency"],
            _concurrency_text(
                current.max_concurrent_calls, current.memory_mib, current.call_nproc, current.cpus
            ),
            _concurrency_text(
                definition.max_concurrent_calls,
                definition.memory_mib,
                definition.call_nproc or DEFAULT_SERVICE_CALL_NPROC,
                # A definition that states no CPUs leaves the record's as they are.
                definition.cpus if definition.cpus is not None else current.cpus,
            ),
        ),
        _change(
            "lease",
            SETTING_GROUPS["lease"],
            f"idle {current.idle_timeout_seconds} s, lifetime {current.max_lifetime_seconds} s",
            f"idle {definition.idle_timeout_seconds} s, "
            f"lifetime {definition.max_lifetime_seconds} s",
        ),
        _change(
            "lifecycle",
            SETTING_GROUPS["lifecycle"],
            _lifecycle_text(_lifecycle_of(current)),
            _lifecycle_text(_lifecycle_after(current, definition)),
        ),
        _change(
            "storage",
            SETTING_GROUPS["storage"],
            _storage_text(current.storage_enabled, current.storage_size_mb),
            _storage_text(*_storage_after(current, definition)),
        ),
        _change(
            "stream",
            SETTING_GROUPS["stream"],
            _stream_limits_text(current.stream_max_fps, current.stream_max_frame_bytes),
            _stream_limits_text(*_stream_limits_after(current, definition)),
        ),
    ]
    return [c for c in candidates if c is not None]


def _concurrency_text(calls: int, memory_mib: int, call_nproc: int, cpus: int | None) -> str:
    text = f"{calls} calls, {memory_mib} MiB"
    if call_nproc != DEFAULT_SERVICE_CALL_NPROC:
        text += f", {call_nproc} threads per call"
    if cpus is not None:
        text += f", {cpus_text(cpus)}"
    return text


def _storage_after(current: ServiceResponse, definition: ServiceDefinition) -> tuple[bool, int]:
    """The data folder the group would make of the record: a definition that does not state
    one leaves the record's own, so an older definition never reads as asking to turn it off."""
    if definition.storage is None:
        return current.storage_enabled, current.storage_size_mb
    return definition.storage.enabled, definition.storage.size_mb


def _daemons_stated(definition: ServiceDefinition) -> bool:
    """Whether the definition speaks for the daemons: it states some, or is of a version that
    knows them (then no block means none)."""
    declared = definition.requires.context_api
    return definition.daemons is not None or (
        declared is not None and declared >= SERVICE_DAEMONS_MIN_CONTEXT_API
    )


def _daemons_after(
    current: ServiceResponse, definition: ServiceDefinition
) -> list[ServiceDaemonDefinition] | None:
    """The daemons the update would make of the draft. A definition that states none leaves the
    record's own when it predates daemons (context API below 3, it could not have stated them),
    and removes them when it is a version that knows them."""
    if definition.daemons is not None:
        return definition.daemons
    declared = definition.requires.context_api
    if declared is not None and declared >= SERVICE_DAEMONS_MIN_CONTEXT_API:
        return None
    return current.daemons


def _settings_stated(definition: ServiceDefinition | WorkspaceDefinition) -> bool:
    """Whether the definition speaks for the settings: it declares some, or is of a version that
    knows them (workspace schema 7, context API 8; then no list means none declared)."""
    if definition.settings is not None:
        return True
    if isinstance(definition, WorkspaceDefinition):
        return definition.requires.definition_schema >= WORKSPACE_SETTINGS_MIN_DEFINITION_SCHEMA
    declared = definition.requires.context_api
    return declared is not None and declared >= SERVICE_SETTINGS_MIN_CONTEXT_API


def _settings_text(settings: list[Any] | None) -> str:
    if not settings:
        return "none"
    return "; ".join(
        f"{s.name} ({s.type}{', required' if getattr(s, 'required', False) else ''})"
        for s in settings
    )


def _settings_changes(current: Any, definition: Any) -> list[Any]:
    """The settings declaration difference, a change of the DRAFT (of the record, for a
    workspace): the admin's values are kept by name, one that no longer fits goes back to its
    default and a setting that is new and required needs setting up."""
    if not _settings_stated(definition):
        return []
    change = _change(
        "settings",
        "Settings",
        _settings_text(list(current.settings)),
        _settings_text(list(definition.settings or [])),
    )
    return [change] if change is not None else []


def _stream_stated(definition: ServiceDefinition) -> bool:
    """Whether the definition speaks for the live view: it has a ``stream`` block, or is of a
    version that knows it (context API 4 or more; then no block means no live view)."""
    declared = definition.requires.context_api
    return definition.stream is not None or (
        declared is not None and declared >= SERVICE_STREAM_MIN_CONTEXT_API
    )


def _stream_after(
    current: ServiceResponse, definition: ServiceDefinition
) -> ServiceStreamDefinition | None:
    """The live view definition the update would make of the draft: the definition's when it
    speaks for it (no tool listed: none), else the record's own."""
    if not _stream_stated(definition):
        return current.stream
    if definition.stream is None or not definition.stream.tools:
        return None
    return definition.stream.version_part()


def _stream_text(stream: ServiceStreamDefinition | None) -> str:
    if stream is None or not stream.tools:
        return "none"
    return f"{', '.join(stream.tools)} ({', '.join(str(k) for k in stream.kinds)})"


def _stream_changes(
    current: ServiceResponse, definition: ServiceDefinition
) -> list[DefinitionChange]:
    """The live view's tools, a change of the DRAFT like the daemons: saved into the new
    unpublished revision (the admin's per-tool switches still apply over it)."""
    change = _change(
        "stream",
        "Live view",
        _stream_text(current.stream),
        _stream_text(_stream_after(current, definition)),
    )
    return [change] if change is not None else []


def _stream_limits_text(max_fps: int, max_frame_bytes: int) -> str:
    return f"up to {max_fps} frames per second, {max_frame_bytes // 1024} KiB per frame"


def _stream_limits_after(
    current: ServiceResponse, definition: ServiceDefinition
) -> tuple[int, int]:
    """The limits the group would make of the record: a definition that does not state a
    ``stream`` block leaves the record's own."""
    if definition.stream is None:
        return current.stream_max_fps, current.stream_max_frame_bytes
    return definition.stream.max_fps, definition.stream.max_frame_bytes


def _daemon_changes(
    current: ServiceResponse, definition: ServiceDefinition
) -> list[DefinitionChange]:
    """The daemons difference, a change of the DRAFT like the code and packages: it is saved into
    the new unpublished revision and runs once that revision is published."""
    change = _change(
        "daemons",
        "Daemons",
        _daemons_text(current.daemons),
        _daemons_text(_daemons_after(current, definition)),
    )
    return [change] if change is not None else []


def _files_stated(definition: ServiceDefinition) -> bool:
    """Whether the definition speaks for the build-time files: it lists some, or is of a version
    that knows them (context API 3 or more; then no list means none)."""
    declared = definition.requires.context_api
    return bool(definition.files) or (
        declared is not None and declared >= SERVICE_FILES_MIN_CONTEXT_API
    )


def _files_after(current: ServiceResponse, definition: ServiceDefinition) -> list[Any]:
    """The files the update would make of the draft: the definition's when it speaks for them,
    else the record's own (an older definition could not have stated them)."""
    return list(definition.files) if _files_stated(definition) else list(current.files)


def _service_file_changes(
    current: ServiceResponse, definition: ServiceDefinition
) -> list[DefinitionChange]:
    """The build-time files difference, a change of the DRAFT like the packages."""
    return _file_changes(current, SimpleNamespace(files=_files_after(current, definition)))


def _workspace_daemons_stated(definition: WorkspaceDefinition) -> bool:
    """Whether the definition speaks for the daemons: it lists some, or is of a format that knows
    them (definition schema 4 or more; then no list means none)."""
    return definition.daemons is not None or (
        definition.requires.definition_schema >= WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA
    )


def _suggested_sites(current: Any, definition: WorkspaceDefinition) -> list[str] | None:
    """The site list the definition suggests when it differs from the record's own, else None.
    An update never applies it: the admin's list is kept."""
    suggested = definition.network_allowlist
    if suggested is None or not definition.internet_access:
        return None
    if not current.internet_access:
        return None  # the record had no internet: there is no admin list to keep, it is applied
    mine = list(current.network_allowlist) if current.network_allowlist is not None else None
    try:
        suggested = canonical_workspace_allowlist(suggested)
    except EnvironmentDefinitionError:
        return None  # a definition this CollHive refuses never reaches here
    return suggested if suggested != mine else None


def _sites_after(current: Any, definition: WorkspaceDefinition) -> tuple[bool, list[str] | None]:
    """Whether an update changes the record's site list, and to what. The admin's list is kept
    while internet access stays on; the two moments it is not: a definition that turns internet
    access off removes it (a list needs internet access), and one that turns it ON from off takes
    the definition's own (there was no admin list to keep)."""
    if not definition.internet_access:
        return (current.network_allowlist is not None), None
    if not current.internet_access:
        wanted = definition.network_allowlist
        listed = canonical_workspace_allowlist(wanted) if wanted is not None else None
        return (listed != current.network_allowlist), listed
    return False, None


def _site_list_changes(current: Any, definition: WorkspaceDefinition) -> list[Any]:
    """The change the update makes to the site list, when it makes one (see `_sites_after`)."""
    changed, value = _sites_after(current, definition)
    if not changed:
        return []
    before = ", ".join(current.network_allowlist) if current.network_allowlist else _NONE
    if value is None:
        after = (
            "removed (internet access is off)"
            if not definition.internet_access
            else "the whole public web"
        )
    else:
        after = ", ".join(value)
    return [
        DefinitionChange(
            field="network_allowlist", label="Sites it may reach", before=before, after=after
        )
    ]


def _workspace_daemons_after(current: Any, definition: WorkspaceDefinition) -> list[Any]:
    """The daemons the update would leave: the definition's when it speaks for them (an update
    replaces them), else the record's own (an older definition could not have stated them and
    must not remove what an admin added)."""
    if _workspace_daemons_stated(definition):
        return list(definition.daemons or [])
    return list(current.daemons)


def _workspace_daemon_changes(current: Any, definition: WorkspaceDefinition) -> list[Any]:
    change = _change(
        "daemons",
        "Daemons",
        _daemons_text(current.daemons),
        _daemons_text(_workspace_daemons_after(current, definition)),
    )
    return [change] if change is not None else []


def _daemons_text(daemons: list[Any] | None) -> str:
    if not daemons:
        return "none"
    return "; ".join(
        f"{d.name}: {' '.join(d.command)}"
        f" (restart {d.restart}, {d.memory_mib} MiB, {d.max_processes} processes"
        + (f", ready on {_ready_text(d.ready)}" if d.ready else "")
        + (f", env {', '.join(f'{k}={v}' for k, v in sorted(d.env.items()))}" if d.env else "")
        + ")"
        for d in daemons
    )


def _ready_text(ready: Any) -> str:
    check = f"port {ready.port}" if ready.port is not None else " ".join(ready.command)
    return f"{check} within {ready.timeout_seconds}s"


def _storage_text(enabled: bool, size_mb: int) -> str:
    return f"on, up to {size_mb} MB" if enabled else "off"


def _network_text(network_access: str, allowlist: list[str]) -> str:
    if network_access == "public_web":
        return "any public website"
    if network_access == "allowlist":
        return ", ".join(allowlist)
    return _NONE


def _lifecycle_of(current: ServiceResponse) -> dict[str, Any]:
    return {
        "lifecycle": current.lifecycle,
        "session_idle_seconds": current.session_idle_seconds,
        "session_max_lifetime_seconds": current.session_max_lifetime_seconds,
        "max_warm_sessions": current.max_warm_sessions,
    }


def _lifecycle_after(current: ServiceResponse, definition: ServiceDefinition) -> dict[str, Any]:
    """What the lifecycle group would make of the record: a definition that does not state its
    lifecycle (or its kept processes) leaves the record's own, so an older definition never
    reads as asking to change them."""
    return {
        "lifecycle": definition.lifecycle or current.lifecycle,
        "session_idle_seconds": (
            definition.session_idle_seconds
            if definition.session_idle_seconds is not None
            else current.session_idle_seconds
        ),
        "session_max_lifetime_seconds": (
            definition.session_max_lifetime_seconds
            if definition.session_max_lifetime_seconds is not None
            else current.session_max_lifetime_seconds
        ),
        "max_warm_sessions": (
            definition.max_warm_sessions
            if definition.max_warm_sessions is not None
            else current.max_warm_sessions
        ),
    }


def _lifecycle_text(values: dict[str, Any]) -> str:
    if values["lifecycle"] == "per_user":
        return (
            f"a process per employee (up to {values['max_warm_sessions']} kept, "
            f"idle {values['session_idle_seconds']} s, "
            f"lifetime {values['session_max_lifetime_seconds']} s)"
        )
    return (
        f"a fresh process per call (kept-process settings: up to {values['max_warm_sessions']}, "
        f"idle {values['session_idle_seconds']} s, "
        f"lifetime {values['session_max_lifetime_seconds']} s)"
    )


def _setting_patch(
    group: str,
    definition: ServiceDefinition,
    allowlist: list[str],
    auth_type: str | None,
    network_access: str,
    current: ServiceResponse | None = None,
) -> dict[str, Any]:
    if group == "lifecycle":
        assert current is not None
        return _lifecycle_after(current, definition)
    if group == "storage":
        assert current is not None
        enabled, size_mb = _storage_after(current, definition)
        return {"storage_enabled": enabled, "storage_size_mb": size_mb}
    if group == "stream":
        assert current is not None
        max_fps, max_frame_bytes = _stream_limits_after(current, definition)
        return {"stream_max_fps": max_fps, "stream_max_frame_bytes": max_frame_bytes}
    if group == "network_allowlist":
        return {"network_access": network_access, "network_allowlist": allowlist}
    if group == "call_timeout_seconds":
        return {"call_timeout_seconds": definition.call_timeout_seconds}
    if group == "concurrency":
        return {
            "max_concurrent_calls": definition.max_concurrent_calls,
            "memory_mib": definition.memory_mib,
            "call_nproc": definition.call_nproc or DEFAULT_SERVICE_CALL_NPROC,
            # Only when the definition states them.
            **({"cpus": definition.cpus} if definition.cpus is not None else {}),
        }
    if group == "lease":
        return {
            "idle_timeout_seconds": definition.idle_timeout_seconds,
            "max_lifetime_seconds": definition.max_lifetime_seconds,
        }
    # auth
    new_type = auth_type or "none"
    patch: dict[str, Any] = {"auth_type": new_type}
    if new_type == "static_api_key":
        patch |= {
            "credential_scope": definition.credential_scope,
            "credential_scheme": definition.credential_scheme,
            "credential_header": definition.credential_header,
        }
    elif new_type == "oauth":
        patch |= {
            "oauth_authorize_url": definition.oauth_authorize_url,
            "oauth_token_url": definition.oauth_token_url,
            "oauth_scopes": definition.oauth_scopes,
        }
    return patch


@dataclass
class _ServiceView:
    plan: _Plan
    current: ServiceResponse
    definition: ServiceDefinition
    source: str
    allowlist: list[str]
    auth_type: str | None
    network_access: str


async def _service_view(server_id: UUID, version: str | None) -> _ServiceView:
    plan = await _plan("service", server_id, version)
    current = plan.record
    definition = plan.parsed.definition
    assert isinstance(current, ServiceResponse) and isinstance(definition, ServiceDefinition)
    if definition.runtime != current.runtime:
        raise _refuse(
            "runtime_changed",
            "runtime",
            f"The new version runs on {definition.runtime}, this service on {current.runtime}; a "
            "service's runtime cannot change. Import it as a new service instead.",
        )
    source = plan.parsed.source or ""
    try:
        # A stdio MCP service stores its launch spec in canonical form: compare like with like.
        source = services.stdio_fields(definition.runtime, source, [], [])[0]
    except ServiceDefinitionError:
        pass  # validate_create below refuses it with the spec's own code
    try:
        _, allowlist, auth_type, network_access = services.validate_create(
            definitions_service.service_create_body(
                definition, source, current.display_name, None, plan.parsed.helper_contents
            ),
            defer_oauth_client=True,
            declared_secrets=len(definition.secrets),
        )
    except ValidationError as exc:
        raise definitions_service._in_definition_terms(exc) from exc
    return _ServiceView(plan, current, definition, source, allowlist, auth_type, network_access)


async def _service_preview(view: _ServiceView) -> DefinitionUpdatePreview:
    plan, current, definition = view.plan, view.current, view.definition
    diff = service_versions.bounded_diff(
        current.source,
        view.source,
        old_label="current draft",
        new_label=f"version {plan.version}",
    )
    stored = {s.name for s in (await service_secrets.list_secrets(current.id)).secrets}
    return DefinitionUpdatePreview(
        kind="service",
        server_id=current.id,
        source_id=plan.provenance.source_id,  # type: ignore[arg-type]
        source_name=plan.source_name,
        definition_id=plan.provenance.definition_id,
        current_version=plan.provenance.definition_version,
        new_version=plan.version,
        code_diff=SourceCodeDiff(text=diff.text, truncated=diff.truncated) if diff else None,
        code_changed=current.source != view.source,
        package_changes=_diff_fields(
            {
                k: v
                for k, v in _PACKAGE_FIELDS.items()
                # A stdio MCP service's package is a line of its launch spec (in the code diff).
                if not (
                    definition.runtime == ServiceRuntime.STDIO_MCP
                    and k in ("pip_packages", "npm_packages")
                )
            },
            current,
            definition,
        )
        + _service_file_changes(current, definition)
        + _helper_changes(
            current, _helpers_after(current, definition, _service_helpers_stated(definition))
        )
        + _daemon_changes(current, definition)
        + _settings_changes(current, definition)
        + _stream_changes(current, definition),
        setting_changes=_setting_changes(
            current, definition, view.allowlist, view.auth_type, view.network_access
        ),
        workspace_changes=[],
        secrets_missing=[n for n in definition.secrets if n not in stored],
    )


def _record(plan: _Plan) -> ImportRecord:
    return ImportRecord(
        kind=plan.kind,
        definition_id=plan.provenance.definition_id,
        definition_version=plan.version,
        files=plan.parsed.files,
        source=plan.source_url,
        source_id=plan.provenance.source_id,
        action=DefinitionImportAction.UPDATE,
    )


def _audit_update(actor: Actor, plan: _Plan, **extra: Any) -> None:
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.DEFINITION_UPDATED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "kind": plan.kind,
            "server_id": str(plan.record.id),
            "display_name": plan.record.display_name,
            "definition_id": plan.provenance.definition_id,
            "from_version": plan.provenance.definition_version,
            "to_version": plan.version,
            "source_id": str(plan.provenance.source_id),
            "source": audit_url(plan.source_url),
            "files": [f.model_dump() for f in plan.parsed.files],
            **extra,
        },
        tables_written=["mcp_servers", "definition_imports"],
    )


async def apply_service_update(
    actor: Actor, server_id: UUID, version: str | None = None
) -> DefinitionUpdateResponse:
    """Save the new version's code and packages as a new **unpublished** revision of the service.
    Its live settings are not touched: the ones that differ are returned for the admin to apply."""
    view = await _service_view(server_id, version)
    definition = view.definition
    patch = ServicePatch(
        source=view.source,
        base_image=definition.base_image,
        packages=definition.packages,
        pip_packages=definition.pip_packages,
        npm_packages=definition.npm_packages,
        allow_install_scripts=definition.allow_install_scripts,
        # The files likewise (the draft's own when the definition predates them).
        files=_files_after(view.current, definition),
        # The helper files likewise: the definition's replace the draft's when it speaks for
        # them, else the draft's own stay.
        **(
            {
                "helper_files": definitions_service.helper_bodies(
                    definition, view.plan.parsed.helper_contents
                )
            }
            if _service_helpers_stated(definition)
            else {}
        ),
        # The daemons go into the draft with the code, whichever way they change (a definition
        # of a version that knows daemons and states none removes them); one that predates them
        # leaves the draft's own.
        **(
            {"daemons": _daemons_after(view.current, definition)}
            if _daemons_stated(definition)
            else {}
        ),
        # The settings declaration likewise: replaced by the definition's, the values kept by name.
        **({"settings": list(definition.settings or [])} if _settings_stated(definition) else {}),
        # The live view's tools likewise (with the definition's own statement about daemons, which
        # the save's daemon rule needs; an update never revokes one).
        **(
            {"stream": _stream_after(view.current, definition)}
            if _stream_stated(definition)
            else {}
        ),
        **(
            {"stream_daemon_safe": True}
            if definition.stream is not None and definition.stream.daemon_safe
            else {}
        ),
    )
    updated = await services.update_service(actor, server_id, patch, provenance=_record(view.plan))
    remaining = _setting_changes(
        updated, definition, view.allowlist, view.auth_type, view.network_access
    )
    revision_id = updated.imported_from.service_revision_id if updated.imported_from else None
    _audit_update(
        actor,
        view.plan,
        revision_id=str(revision_id) if revision_id else None,
        settings_not_applied=[c.field for c in remaining],
    )
    return DefinitionUpdateResponse(
        kind="service",
        server_id=server_id,
        version=view.plan.version,
        revision_id=revision_id,
        setting_changes=remaining,
    )


async def apply_service_settings(
    actor: Actor, server_id: UUID, version: str, fields: list[str]
) -> DefinitionSettingsResponse:
    """Apply the named live-setting groups of *version* to the service - each an explicit change,
    through the existing save path (so every rule applies). Settings are not versioned: no new
    revision. ``setting_unknown`` / ``setting_not_changed`` (422) for a group that does not exist or
    already matches."""
    view = await _service_view(server_id, version)
    differing = {
        c.field
        for c in _setting_changes(
            view.current, view.definition, view.allowlist, view.auth_type, view.network_access
        )
    }
    patch: dict[str, Any] = {}
    for field in dict.fromkeys(fields):
        if field not in SETTING_GROUPS:
            raise _refuse("setting_unknown", field, f"{field} is not a setting of a definition.")
        if field not in differing:
            raise _refuse(
                "setting_not_changed",
                field,
                f"{SETTING_GROUPS[field]} already matches that version.",
            )
        patch |= _setting_patch(
            field,
            view.definition,
            view.allowlist,
            view.auth_type,
            view.network_access,
            view.current,
        )
    updated = await services.update_service(actor, server_id, ServicePatch(**patch))
    applied = list(dict.fromkeys(fields))
    _audit_update(actor, view.plan, settings_applied=applied)
    return DefinitionSettingsResponse(
        server_id=server_id,
        applied=applied,
        setting_changes=_setting_changes(
            updated, view.definition, view.allowlist, view.auth_type, view.network_access
        ),
    )


# --- a workspace -------------------------------------------------------------------------------


def _tool_json(tool: EnvironmentToolSpec) -> dict[str, Any]:
    return EnvironmentToolSpec.model_validate(tool.model_dump()).model_dump(mode="json")


def _tool_text(spec: dict[str, Any] | None) -> str:
    if spec is None:
        return _NONE
    return json.dumps(spec, indent=2, sort_keys=True)[:_TEXT_MAX]


def _tool_changes(
    current: ExecutionEnvironmentResponse, definition: WorkspaceDefinition
) -> list[DefinitionChange]:
    before = {t.name: _tool_json(t) for t in current.tools}
    after = {t.name: _tool_json(t) for t in definition.tools}
    changes: list[DefinitionChange] = []
    for name, spec in after.items():
        if name not in before:
            changes.append(
                DefinitionChange(
                    field=f"tools.{name}",
                    label=f"Tool {name}",
                    before=_NONE,
                    after=_tool_text(spec),
                )
            )
        elif before[name] != spec:
            changes.append(
                DefinitionChange(
                    field=f"tools.{name}",
                    label=f"Tool {name}",
                    before=_tool_text(before[name]),
                    after=_tool_text(spec),
                )
            )
    for name, spec in before.items():
        if name not in after:
            changes.append(
                DefinitionChange(
                    field=f"tools.{name}",
                    label=f"Tool {name}",
                    before=_tool_text(spec),
                    after=_NONE,
                )
            )
    if not changes and list(before) != list(after):
        changes.append(
            DefinitionChange(
                field="tools",
                label="Tool order",
                before=_text(list(before)),
                after=_text(list(after)),
            )
        )
    return changes


@dataclass
class _WorkspaceView:
    plan: _Plan
    current: ExecutionEnvironmentResponse
    definition: WorkspaceDefinition


async def _workspace_view(server_id: UUID, version: str | None) -> _WorkspaceView:
    plan = await _plan("workspace", server_id, version)
    current = plan.record
    definition = plan.parsed.definition
    assert isinstance(current, ExecutionEnvironmentResponse)
    assert isinstance(definition, WorkspaceDefinition)
    try:
        environments.validate_create(
            definitions_service.environment_create_body(
                definition, current.display_name, None, plan.parsed.helper_contents
            )
        )
    except ValidationError as exc:
        raise definitions_service._in_definition_terms(exc) from exc
    return _WorkspaceView(plan, current, definition)


def _workspace_preview(view: _WorkspaceView) -> DefinitionUpdatePreview:
    plan, current, definition = view.plan, view.current, view.definition
    return DefinitionUpdatePreview(
        kind="workspace",
        server_id=current.id,
        source_id=plan.provenance.source_id,  # type: ignore[arg-type]
        source_name=plan.source_name,
        definition_id=plan.provenance.definition_id,
        current_version=plan.provenance.definition_version,
        new_version=plan.version,
        code_diff=None,
        code_changed=False,
        package_changes=[
            *_diff_fields(_WORKSPACE_PACKAGE_FIELDS, current, definition),
            *_file_changes(current, definition),
            *_helper_changes(
                current, _helpers_after(current, definition, _workspace_helpers_stated(definition))
            ),
        ],
        setting_changes=[],
        workspace_changes=[
            *_diff_fields(_WORKSPACE_OTHER_FIELDS, current, definition),
            *_diff_fields(
                {
                    f: label
                    for f, label in _WORKSPACE_SIZE_FIELDS.items()
                    if getattr(definition, f) is not None
                },
                current,
                definition,
            ),
            # The GPU, shown only when the definition asks for one.
            *(
                _diff_fields({"gpu": "GPU"}, current, definition)
                if definition.gpu != EnvironmentGpu.NONE
                else []
            ),
            # The live view's limits, shown only when the definition states them.
            *(
                [
                    c
                    for c in (
                        _change(
                            "stream_max_fps",
                            "Live view: frames per second",
                            current.stream_max_fps,
                            definition.stream.max_fps,
                        ),
                        _change(
                            "stream_max_frame_bytes",
                            "Live view: bytes per frame",
                            current.stream_max_frame_bytes,
                            definition.stream.max_frame_bytes,
                        ),
                    )
                    if c is not None
                ]
                if definition.stream is not None
                else []
            ),
            *_workspace_daemon_changes(current, definition),
            *_settings_changes(current, definition),
            *_site_list_changes(current, definition),
            *_tool_changes(current, definition),
        ],
        secrets_missing=[],
        suggested_network_allowlist=_suggested_sites(current, definition),
    )


async def apply_workspace_update(
    actor: Actor, server_id: UUID, version: str | None = None
) -> DefinitionUpdateResponse:
    """Apply the whole definition as one PATCH (audited as any environment update), keeping the
    record's display name and ``enabled``."""
    view = await _workspace_view(server_id, version)
    d = view.definition
    tools = [EnvironmentToolSpec.model_validate(t.model_dump()) for t in d.tools]
    current_env = view.current
    if view.definition.requires.definition_schema < WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA:
        # A definition that predates the live view cannot state it: the admin's choice for a tool
        # of the same name stays (the tools are replaced whole, which would switch it off).
        current = {
            t.name: t.live_view
            for t in (await environments.get_execution_environment(server_id)).tools
        }
        for tool in tools:
            tool.live_view = current.get(tool.name, False)
    patch = ExecutionEnvironmentPatch(
        base_image=d.base_image,
        packages=d.packages,
        python_enabled=d.python_enabled,
        node_enabled=d.node_enabled,
        pip_packages=d.pip_packages,
        npm_packages=d.npm_packages,
        allow_install_scripts=d.allow_install_scripts,
        files=list(d.files),
        # The helper files: replaced by the definition's when it speaks for them (schema 3 or
        # more, or it lists some), else the record's own stay.
        **(
            {"helper_files": definitions_service.helper_bodies(d, view.plan.parsed.helper_contents)}
            if _workspace_helpers_stated(d)
            else {}
        ),
        # The daemons likewise (schema 4 or more, or it lists some), else the record's own stay.
        **({"daemons": list(d.daemons or [])} if _workspace_daemons_stated(d) else {}),
        **({"settings": list(d.settings or [])} if _settings_stated(d) else {}),
        internet_access=d.internet_access,
        # The admin's site list is kept, whatever the definition suggests (see
        # `suggested_network_allowlist` of the answer), except when internet access turns off (the
        # list goes with it) or on (the definition's own list applies): see `_sites_after`.
        **(
            {"network_allowlist": _sites_after(current_env, d)[1]}
            if _sites_after(current_env, d)[0]
            else {}
        ),
        exec_tool_enabled=d.exec_tool_enabled,
        idle_timeout_seconds=d.idle_timeout_seconds,
        max_lifetime_seconds=d.max_lifetime_seconds,
        max_instances=d.max_instances,
        helper_max_count=d.helper_max_count,
        helper_max_bytes=d.helper_max_bytes,
        tools=tools,
        # Only what the definition states: a size the admin set is not wiped by a definition
        # that says nothing about it.
        **{f: getattr(d, f) for f in _WORKSPACE_SIZE_FIELDS if getattr(d, f) is not None},
        # The GPU likewise, only when the definition asks for one.
        **({"gpu": d.gpu} if d.gpu != EnvironmentGpu.NONE else {}),
        # The live view's limits likewise, only when the definition states them.
        **(
            {
                "stream_max_fps": d.stream.max_fps,
                "stream_max_frame_bytes": d.stream.max_frame_bytes,
            }
            if d.stream is not None
            else {}
        ),
    )
    try:
        await environments.update_execution_environment(
            actor, server_id, patch, provenance=_record(view.plan)
        )
    except ValidationError as exc:
        raise definitions_service._in_definition_terms(exc) from exc
    _audit_update(actor, view.plan)
    return DefinitionUpdateResponse(
        kind="workspace",
        server_id=server_id,
        version=view.plan.version,
        suggested_network_allowlist=_suggested_sites(
            await environments.get_execution_environment(server_id), d
        ),
    )


# --- the preview -------------------------------------------------------------------------------


async def preview_update(
    kind: str, server_id: UUID, version: str | None
) -> DefinitionUpdatePreview:
    """What updating the record to *version* (default: the version on offer) would change.
    Writes nothing."""
    if kind == "service":
        return await _service_preview(await _service_view(server_id, version))
    return _workspace_preview(await _workspace_view(server_id, version))
