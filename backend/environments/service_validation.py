"""A service's definition rules. Pure and
database-free, in the posture of ``validation.py`` (an environment's): the
service layer (``backend/services/tool_services.py``) runs them on the
EFFECTIVE definition before any write, and a refusal is a
``ServiceDefinitionError`` whose ``code`` (a closed set), ``field`` and
message become the 422 ``{code, field, message}``. The CHECK constraints of
migration 0170 are the backstop.

The image fields follow the environment's rules (the very same patterns and
spec checkers, ``backend/environments/image.py``), the runtime standing for
the two boxes: pip packages need ``runtime = 'python'``, npm packages
``runtime = 'node'``. The network allowlist is parsed with
``backend.egress_proxy.sandbox_rules.parse_entry`` - the one parser the proxy
and the runner use - and stored in the canonical form of ``str(entry)``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from backend.constants import (
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_MAX_WARM_SESSIONS,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
    DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    EGRESS_RULE_MAX_ENTRIES,
    ENVIRONMENT_MAX_FILES,
    ENVIRONMENT_MAX_NPM_PACKAGES,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_PIP_PACKAGES,
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    SERVICE_CALL_NPROC_MAX,
    SERVICE_CALL_NPROC_MIN,
    SERVICE_CALL_TIMEOUT_MAX_SECONDS,
    SERVICE_CALL_TIMEOUT_MIN_SECONDS,
    SERVICE_IDLE_TIMEOUT_MAX_SECONDS,
    SERVICE_IDLE_TIMEOUT_MIN_SECONDS,
    SERVICE_MAX_CONCURRENT_CALLS_MAX,
    SERVICE_MAX_CONCURRENT_CALLS_MIN,
    SERVICE_MAX_LIFETIME_MAX_SECONDS,
    SERVICE_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_MAX_WARM_SESSIONS_MAX,
    SERVICE_MAX_WARM_SESSIONS_MIN,
    SERVICE_MEMORY_MAX_MIB,
    SERVICE_MEMORY_MIN_MIB,
    SERVICE_SESSION_IDLE_MAX_SECONDS,
    SERVICE_SESSION_IDLE_MIN_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_SESSION_RUNTIMES,
    SERVICE_SOURCE_MAX_BYTES,
    SERVICE_STORAGE_MB_MAX,
    SERVICE_STORAGE_MB_MIN,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
    service_memory_mib_needed,
)
from backend.db.constants import McpAuthType, ServiceLifecycle, ServiceNetworkAccess, ServiceRuntime
from backend.egress_proxy.sandbox_rules import RuleError, parse_entry
from backend.environments.build_files import FileError, check_files
from backend.environments.helper_files import (
    HelperFileError,
    check_helpers,
    refusal_code,
    refusal_field,
    reserved_for_runtime,
)
from backend.environments.image import (
    IMAGE_REFERENCE_RE,
    PACKAGE_NAME_RE,
    RESERVED_PACKAGE_NAME,
    SpecError,
    check_npm_specs,
    check_pip_specs,
    npm_spec_name,
    pip_spec_name,
)
from backend.environments.stdio_mcp_spec import (
    LaunchSpec,
    LaunchSpecError,
    dump_spec,
    image_packages,
    parse_launch_spec,
)
from backend.environments.validation import check_stream_limits

#: Why a service definition was refused - the admin UI maps on the code, never
#: on the message. The two ``oauth_*`` codes at the end can also come from the
#: shared OAuth planner (``backend/services/_mcp_oauth_setup.py``).
ServiceRefusalCode = Literal[
    "display_name_blank",
    "display_name_invalid",
    "source_invalid",
    "runtime_invalid",
    "runtime_immutable",
    "source_too_large",
    "base_image_invalid",
    "package_name_invalid",
    "package_duplicate",
    "too_many_packages",
    "pip_package_invalid",
    "pip_package_duplicate",
    "too_many_pip_packages",
    "npm_package_invalid",
    "npm_package_duplicate",
    "too_many_npm_packages",
    "pip_packages_need_python",
    "npm_packages_need_node",
    # Pinned build-time files: the codes of ``build_files.check_files`` (the environments').
    "file_url_invalid",
    "file_url_duplicate",
    "file_unpack_invalid",
    "file_strip_invalid",
    "file_sha256_invalid",
    "file_path_invalid",
    "file_path_duplicate",
    "too_many_files",
    "files_need_code_service",
    # Helper files: the codes of ``helper_files.check_helpers`` (the environments' too), and
    # the one a stdio MCP service gets.
    "helper_path_invalid",
    "helper_path_reserved",
    "helper_not_text",
    "helper_file_too_large",
    "helper_total_too_large",
    "helper_too_many",
    "helper_duplicate",
    "helper_folder_conflict",
    "helper_executable_invalid",
    "helper_files_need_code_service",
    "network_allowlist_invalid",
    "too_many_network_allowlist_entries",
    "call_timeout_out_of_range",
    "max_concurrent_calls_out_of_range",
    "max_concurrent_calls_too_high",
    "memory_out_of_range",
    "call_nproc_out_of_range",
    "storage_size_out_of_range",
    "idle_timeout_out_of_range",
    "max_lifetime_out_of_range",
    "idle_exceeds_lifetime",
    # The process lifecycle.
    "lifecycle_invalid",
    "lifecycle_not_supported",
    "session_idle_out_of_range",
    "session_max_lifetime_out_of_range",
    "session_idle_exceeds_lifetime",
    "max_warm_sessions_out_of_range",
    "max_warm_sessions_too_high",
    "auth_type_unsupported",
    "shared_credential_unsupported",
    "oauth_authorize_url_required",
    "oauth_token_url_required",
    "oauth_client_id_required",
    "oauth_url_invalid",
    "oauth_https_required",
    "oauth_client_secret_required",
    # Authoring: publishing, Try it and secrets.
    "revision_not_succeeded",
    "arguments_too_large",
    "file_invalid",
    "files_too_large",
    "secret_name_invalid",
    "secret_value_required",
    "secret_value_invalid",
    "secret_value_too_large",
    "too_many_secrets",
    "setting_value_invalid",
    "setting_unknown",
    "setting_is_secret",
    "setting_not_secret",
    "settings_declaration_invalid",
    # A stdio MCP service's launch spec.
    "launch_spec_invalid",
    "launch_package_required",
    "launch_package_not_pinned",
    "launch_package_invalid",
    "launch_package_multiple",
    "launch_command_required",
    "launch_command_shell",
    "launch_command_runner",
    "launch_command_program_invalid",
    "launch_command_placeholder",
    "launch_template_invalid",
    "launch_env_invalid",
    "launch_env_reserved",
    "launch_config_file_invalid",
    "package_lists_derived",
    # Per-tool settings of a stdio MCP service, and "Read tools as me".
    "tool_settings_unsupported",
    "tool_not_found",
    "tool_flags_conflict",
    "tool_description_invalid",
    "tools_not_readable",
    "read_tools_published",
    # A service's network access: the pairing with the allowlist, and the
    # credential guard.
    "allowlist_with_network_none",
    "allowlist_required",
    "allowlist_with_public_web",
    "public_web_with_credential",
    # The live view: the limits, a runtime that has none, and the daemon statement.
    "stream_max_fps_out_of_range",
    "stream_max_frame_bytes_out_of_range",
    "live_view_unsupported",
    "stream_daemons_unsafe",
]


def _text_storable(text: str) -> bool:
    """Whether Postgres can store *text*: no NUL, and encodable (no lone surrogate)."""
    if "\x00" in text:
        return False
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def check_live_view(*, runtime: str, streams: bool, has_daemons: bool, daemon_safe: bool) -> None:
    """The live view's rules on a service as it would be saved. *streams*: some tool streams
    (the definition's ``stream.tools`` with the admin's switches applied). A stdio MCP service
    has none (its tools are another server's). A service with daemons that streams needs the
    statement that no daemon produces what is streamed: a daemon is shared by every employee, so
    a browser daemon would show one employee another's pages."""
    if not streams:
        return
    if runtime == ServiceRuntime.STDIO_MCP:
        raise ServiceDefinitionError(
            "live_view_unsupported",
            "stream",
            "A service that runs an existing MCP server has no live view.",
        )
    if has_daemons and not daemon_safe:
        raise ServiceDefinitionError(
            "stream_daemons_unsafe",
            "stream_daemon_safe",
            "A service with daemons may stream a live view only when no daemon produces what is "
            "streamed (a daemon is shared by every employee, so it could show one employee "
            "another's pages): state it with stream_daemon_safe.",
        )


@dataclass
class ServiceDefinitionError(Exception):
    """A refused service definition: ``code`` (closed set), ``field`` (where -
    ``packages[2]``, ``network_allowlist[0]`` - or None) and the sentence for a
    human."""

    code: ServiceRefusalCode
    field: str | None
    message: str

    def __str__(self) -> str:
        return self.message


def _spec_list(
    kind: Literal["pip", "npm"], specs: list[str], *, allowed: bool, limit: int, check, box: str
) -> None:
    field = f"{kind}_packages"
    if specs and not allowed:
        raise ServiceDefinitionError(
            "pip_packages_need_python" if kind == "pip" else "npm_packages_need_node",
            field,
            f"The {kind} package list must be empty for a {box} service.",
        )
    if len(specs) > limit:
        raise ServiceDefinitionError(
            "too_many_pip_packages" if kind == "pip" else "too_many_npm_packages",
            field,
            f"At most {limit} {kind} packages, got {len(specs)}.",
        )
    try:
        check(specs)
        reserved = pip_spec_name if kind == "pip" else npm_spec_name
        for index, spec in enumerate(specs):
            if reserved(spec) == RESERVED_PACKAGE_NAME:
                raise SpecError(
                    "invalid",
                    index,
                    f"{RESERVED_PACKAGE_NAME!r} is reserved for CollHive's service runtime: "
                    f"choose another {kind} package.",
                )
    except SpecError as exc:
        raise ServiceDefinitionError(
            f"{kind}_package_{exc.kind}",  # type: ignore[arg-type]
            f"{field}[{exc.index}]",
            str(exc),
        ) from exc


def canonical_allowlist(entries: list[str]) -> list[str]:
    """The allowlist as stored: each entry parsed by the egress grammar and
    written back canonically (lower-cased, IDNA-normalised, an IPv4-mapped
    IPv6 address as IPv4), in the given order, an entry that is the same
    destination as an earlier one dropped. ``ServiceDefinitionError`` for an
    entry outside the grammar or more than the limit."""
    if len(entries) > EGRESS_RULE_MAX_ENTRIES:
        raise ServiceDefinitionError(
            "too_many_network_allowlist_entries",
            "network_allowlist",
            f"At most {EGRESS_RULE_MAX_ENTRIES} network allowlist entries, got {len(entries)}.",
        )
    canonical: list[str] = []
    for index, raw in enumerate(entries):
        try:
            entry = str(parse_entry(raw))
        except RuleError as exc:
            raise ServiceDefinitionError(
                "network_allowlist_invalid", f"network_allowlist[{index}]", str(exc)
            ) from exc
        if entry not in canonical:
            canonical.append(entry)
    return canonical


def stdio_launch_spec(source: str) -> LaunchSpec:
    """The launch spec of a stdio MCP service's *source*; ``ServiceDefinitionError``
    carrying the spec's own ``launch_*`` code and field when it is refused."""
    try:
        return parse_launch_spec(source)
    except LaunchSpecError as exc:
        raise ServiceDefinitionError(
            exc.code,  # type: ignore[arg-type]
            exc.field if exc.field is None else f"source.{exc.field}",
            exc.message,
        ) from exc


def stdio_canonical(source: str) -> str:
    """The stored form of a stdio MCP service's launch spec (keys in a fixed order, no
    comments); ``ServiceDefinitionError`` when it is refused."""
    return dump_spec(stdio_launch_spec(source))


def stdio_derived_packages(
    source: str, pip_packages: list[str], npm_packages: list[str]
) -> tuple[list[str], list[str]]:
    """The (pip, npm) lists a stdio MCP service's image installs: the launch spec's one
    package. The lists are never typed (the package is part of the source, which is the
    versioned thing), so a non-empty one is refused."""
    if pip_packages or npm_packages:
        raise ServiceDefinitionError(
            "package_lists_derived",
            "pip_packages" if pip_packages else "npm_packages",
            "A stdio MCP service installs the one package its launch spec names: leave the "
            "pip and npm lists empty.",
        )
    return image_packages(stdio_launch_spec(source))


def validate_runtime(runtime: str) -> None:
    if runtime not in {r.value for r in ServiceRuntime}:
        raise ServiceDefinitionError(
            "runtime_invalid",
            "runtime",
            f"The runtime must be one of: {', '.join(r.value for r in ServiceRuntime)}.",
        )


def default_max_warm_sessions(memory_mib: int) -> int:
    """The kept-open processes a NEW per-user service gets when none is asked for: the
    default, or as many as the container's memory can give each the call floor."""
    return max(
        SERVICE_MAX_WARM_SESSIONS_MIN,
        min(DEFAULT_SERVICE_MAX_WARM_SESSIONS, service_max_concurrent_calls_allowed(memory_mib)),
    )


def default_lifecycle(runtime: str) -> str:
    """What a NEW service of *runtime* is created with when none is asked for: a runtime that
    serves sessions keeps a process per employee, every other starts one per call."""
    return (
        ServiceLifecycle.PER_USER
        if runtime in SERVICE_SESSION_RUNTIMES
        else ServiceLifecycle.PER_CALL
    )


def warm_sessions_memory_message(max_warm_sessions: int, memory_mib: int) -> str | None:
    """The refusal text when *max_warm_sessions* kept-open processes leave each less than the
    call floor in a container of *memory_mib* (each holds a call slot for its whole life, so
    the memory check applies to them as it does to concurrent calls); None when it
    fits."""
    if service_call_memory_bytes(max_warm_sessions, memory_mib) >= SERVICE_CALL_MEMORY_FLOOR_BYTES:
        return None
    allowed = service_max_concurrent_calls_allowed(memory_mib)
    needed = service_memory_mib_needed(max_warm_sessions)
    message = (
        f"{max_warm_sessions} kept processes with {memory_mib} MiB give each less than the "
        f"{SERVICE_CALL_MEMORY_FLOOR_BYTES // (1024 * 1024)} MiB floor. Lower the kept "
        f"processes to {allowed} or fewer"
    )
    if needed <= SERVICE_MEMORY_MAX_MIB:
        return f"{message}, or raise the memory to {needed} MiB or more."
    return f"{message}."


def concurrent_calls_memory_message(max_concurrent_calls: int, memory_mib: int) -> str | None:
    """The refusal text when *max_concurrent_calls* leaves each call less than the
    floor in a container of *memory_mib*, naming the numbers and what would fit;
    None when it fits."""
    share = service_call_memory_bytes(max_concurrent_calls, memory_mib)
    if share >= SERVICE_CALL_MEMORY_FLOOR_BYTES:
        return None
    mib = 1024 * 1024
    message = (
        f"{max_concurrent_calls} concurrent calls with {memory_mib} MiB give each call "
        f"{share // mib} MiB; the minimum is {SERVICE_CALL_MEMORY_FLOOR_BYTES // mib} MiB. "
        f"Lower concurrent calls to {service_max_concurrent_calls_allowed(memory_mib)} or fewer"
    )
    needed = service_memory_mib_needed(max_concurrent_calls)
    if needed <= SERVICE_MEMORY_MAX_MIB:
        return f"{message}, or raise memory to {needed} MiB or more."
    return f"{message}."


def concurrent_calls_memory_refusal(max_concurrent_calls: int, memory_mib: int) -> None:
    message = concurrent_calls_memory_message(max_concurrent_calls, memory_mib)
    if message is not None:
        raise ServiceDefinitionError(
            "max_concurrent_calls_too_high", "max_concurrent_calls", message
        )


def resolve_network_access(requested: str | None, allowlist: list[str]) -> str:
    """The network access a service has: *requested*, else derived from the allowlist
    (``allowlist`` when it has entries, else ``none``), which is what every caller that does
    not know the field means."""
    if requested is not None:
        return requested
    return ServiceNetworkAccess.ALLOWLIST if allowlist else ServiceNetworkAccess.NONE


def check_network_pairing(network_access: str, allowlist: list[str]) -> None:
    """``none`` and ``public_web`` need an empty allowlist (the proxy's rule kinds are
    exclusive), ``allowlist`` at least one entry."""
    if network_access == ServiceNetworkAccess.NONE and allowlist:
        raise ServiceDefinitionError(
            "allowlist_with_network_none",
            "network_allowlist",
            "This service has no network, so its allowlist must be empty: choose 'allowlist' "
            "to let it reach the listed hosts.",
        )
    if network_access == ServiceNetworkAccess.PUBLIC_WEB and allowlist:
        raise ServiceDefinitionError(
            "allowlist_with_public_web",
            "network_allowlist",
            "A service that reaches any public website has no allowlist: empty it, or choose "
            "'allowlist' to limit the service to the listed hosts.",
        )
    if network_access == ServiceNetworkAccess.ALLOWLIST and not allowlist:
        raise ServiceDefinitionError(
            "allowlist_required",
            "network_allowlist",
            "Listed hosts needs at least one host: add one, or choose 'none' for no network.",
        )


#: Why a service open to the whole web carries no credential and no secret.
_PUBLIC_WEB_NO_CREDENTIAL = (
    "A service that reaches any public website cannot have an employee credential, an OAuth "
    "sign-in or secrets: its allowlist is what keeps them from being sent anywhere else."
)


def check_credential_guard(
    network_access: str, *, auth_type: str | None, has_secrets: bool, field: str
) -> None:
    """The credential guard: a ``public_web`` service has auth ``none`` and no
    secret. *field* is where the refusal is addressed (``network_access`` for a network change,
    ``auth_type`` for an auth change, ``name`` for a secret write)."""
    if network_access != ServiceNetworkAccess.PUBLIC_WEB:
        return
    if auth_type not in (None, McpAuthType.NONE):
        raise ServiceDefinitionError(
            "public_web_with_credential",
            field,
            f"{_PUBLIC_WEB_NO_CREDENTIAL} Set the auth to none first.",
        )
    if has_secrets:
        raise ServiceDefinitionError(
            "public_web_with_credential",
            field,
            f"{_PUBLIC_WEB_NO_CREDENTIAL} Clear its secrets first.",
        )


def check_service_settings(
    *, runtime: str, network_access: str, settings: list[dict[str, Any]] | None
) -> None:
    """The rules a service's ``settings`` declaration must meet beyond its own shape: a stdio MCP
    service takes only secret settings (its secrets, declared: the launch spec has nowhere to put
    another kind), and a service open to the whole public web has no secret, a secret setting
    included (the credential guard)."""
    declared = list(settings or ())
    if runtime == ServiceRuntime.STDIO_MCP:
        other = next((s for s in declared if s.get("type") != "secret"), None)
        if other is not None:
            raise ServiceDefinitionError(
                "settings_declaration_invalid",
                "settings",
                f"A stdio MCP service takes only secret settings; {other.get('name')} is "
                f"{other.get('type')}.",
            )
    check_credential_guard(
        network_access,
        auth_type=None,
        has_secrets=any(s.get("type") == "secret" for s in declared),
        field="network_access",
    )


def _validate_files(files: list[dict[str, Any]], *, stdio: bool) -> None:
    """The pinned build-time files, by the very rules of an environment's (``check_files``):
    at most ``ENVIRONMENT_MAX_FILES``, each entry well formed, no path twice or inside a later
    one. The refusal names the entry and the field (``files[2].path``). A stdio MCP service's
    image is its one package and takes none."""
    if files and stdio:
        raise ServiceDefinitionError(
            "files_need_code_service",
            "files",
            "A stdio MCP service installs the one package its launch spec names; it has no "
            "build-time files.",
        )
    try:
        check_files(files, max_files=ENVIRONMENT_MAX_FILES)
    except FileError as exc:
        field = f"files[{exc.index}].{exc.subfield}" if exc.subfield else "files"
        raise ServiceDefinitionError(exc.code, field, str(exc)) from exc  # type: ignore[arg-type]


def _validate_helper_files(helpers: list[dict[str, Any]], *, runtime: str, stdio: bool) -> None:
    """The helper files, by the one validator (``helper_files.check_helpers``), which also keeps
    a helper off the entry file's name. A stdio MCP service runs a launch spec, not code beside
    which a file could be imported, so it takes none."""
    if helpers and stdio:
        raise ServiceDefinitionError(
            "helper_files_need_code_service",
            "helper_files",
            "A stdio MCP service runs the program its launch spec names; helper files are for a "
            "Python or Node.js service.",
        )
    try:
        check_helpers(helpers, reserved=reserved_for_runtime(runtime))
    except HelperFileError as exc:
        raise ServiceDefinitionError(
            refusal_code(exc),  # type: ignore[arg-type]
            refusal_field(exc, helpers),
            str(exc),
        ) from exc


def validate_service(
    *,
    display_name: str,
    runtime: str,
    source: str,
    base_image: str,
    packages: list[str],
    pip_packages: list[str],
    npm_packages: list[str],
    network_allowlist: list[str],
    call_timeout_seconds: int,
    max_concurrent_calls: int,
    network_access: str | None = None,
    files: list[dict[str, Any]] | None = None,
    helper_files: list[dict[str, Any]] | None = None,
    idle_timeout_seconds: int = DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
    max_lifetime_seconds: int = DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    memory_mib: int = DEFAULT_SERVICE_MEMORY_MIB,
    call_nproc: int = DEFAULT_SERVICE_CALL_NPROC,
    storage_size_mb: int = DEFAULT_SERVICE_STORAGE_MB,
    check_memory_share: bool = True,
    lifecycle: str = ServiceLifecycle.PER_CALL,
    session_idle_seconds: int = DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
    session_max_lifetime_seconds: int = DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
    max_warm_sessions: int = DEFAULT_SERVICE_MAX_WARM_SESSIONS,
    check_warm_sessions_share: bool = True,
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS,
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES,
) -> list[str]:
    """The service-level rules, on the EFFECTIVE values (after a patch).
    Returns the canonical network allowlist (what to store).

    *check_memory_share*: refuse a `max_concurrent_calls` whose
    per-call share of *memory_mib* is below the floor. Off for a patch that
    changes neither the count nor the memory, so an edit of the code of a
    service saved before the limit is not refused for a setting the admin did
    not touch (its calls are clamped at run time instead).

    The process lifecycle: *lifecycle* must be a known value, and
    ``per_user`` only for a runtime that serves sessions (``SERVICE_SESSION_RUNTIMES``: today
    the stdio MCP bridge; a later shim serve mode only widens that set). The three session
    settings are range-checked always (they are stored for either lifecycle);
    *check_warm_sessions_share* (as *check_memory_share*) refuses a ``per_user`` count whose
    per-process share of *memory_mib* is below the floor."""
    if not display_name.strip():
        raise ServiceDefinitionError(
            "display_name_blank", "display_name", "The display name must not be blank."
        )
    if not _text_storable(display_name):
        raise ServiceDefinitionError(
            "display_name_invalid",
            "display_name",
            "The display name must not contain a NUL character or an invalid Unicode character.",
        )
    validate_runtime(runtime)
    if not _text_storable(source):
        raise ServiceDefinitionError(
            "source_invalid",
            "source",
            "The source must not contain a NUL character or an invalid Unicode character.",
        )
    if len(source.encode()) > SERVICE_SOURCE_MAX_BYTES:
        raise ServiceDefinitionError(
            "source_too_large",
            "source",
            f"The source is at most {SERVICE_SOURCE_MAX_BYTES} bytes, got {len(source.encode())}.",
        )
    if not IMAGE_REFERENCE_RE.fullmatch(base_image):
        raise ServiceDefinitionError(
            "base_image_invalid",
            "base_image",
            f"{base_image!r} is not a container image reference (like 'debian:trixie-slim').",
        )
    if len(packages) > ENVIRONMENT_MAX_PACKAGES:
        raise ServiceDefinitionError(
            "too_many_packages",
            "packages",
            f"At most {ENVIRONMENT_MAX_PACKAGES} packages, got {len(packages)}.",
        )
    seen: set[str] = set()
    for index, package in enumerate(packages):
        field = f"packages[{index}]"
        if not isinstance(package, str) or not PACKAGE_NAME_RE.fullmatch(package):
            raise ServiceDefinitionError(
                "package_name_invalid",
                field,
                f"{package!r} is not a Debian package name (lower-case letters, digits, "
                "'+', '-' and '.', at least two characters, starting with a letter or digit "
                "and never ending in '-').",
            )
        if package in seen:
            raise ServiceDefinitionError(
                "package_duplicate", field, f"The package {package!r} is listed twice."
            )
        seen.add(package)
    stdio = runtime == ServiceRuntime.STDIO_MCP
    if stdio:
        # The caller passes the lists derived from the spec (``stdio_derived_packages``).
        spec = stdio_launch_spec(source)
        expected_pip, expected_npm = image_packages(spec)
        if pip_packages != expected_pip or npm_packages != expected_npm:
            raise ServiceDefinitionError(
                "package_lists_derived",
                "pip_packages" if pip_packages != expected_pip else "npm_packages",
                "A stdio MCP service installs the one package its launch spec names.",
            )
    _spec_list(
        "pip",
        pip_packages,
        allowed=runtime in (ServiceRuntime.PYTHON, ServiceRuntime.STDIO_MCP),
        limit=ENVIRONMENT_MAX_PIP_PACKAGES,
        check=check_pip_specs,
        box="Node.js",
    )
    _spec_list(
        "npm",
        npm_packages,
        allowed=runtime in (ServiceRuntime.NODE, ServiceRuntime.STDIO_MCP),
        limit=ENVIRONMENT_MAX_NPM_PACKAGES,
        check=check_npm_specs,
        box="Python",
    )
    _validate_files(files or [], stdio=stdio)
    _validate_helper_files(helper_files or [], runtime=runtime, stdio=stdio)
    allowlist = canonical_allowlist(network_allowlist)
    check_network_pairing(resolve_network_access(network_access, allowlist), allowlist)
    if not (
        SERVICE_CALL_TIMEOUT_MIN_SECONDS <= call_timeout_seconds <= SERVICE_CALL_TIMEOUT_MAX_SECONDS
    ):
        raise ServiceDefinitionError(
            "call_timeout_out_of_range",
            "call_timeout_seconds",
            f"The call timeout (seconds) must be between {SERVICE_CALL_TIMEOUT_MIN_SECONDS} "
            f"and {SERVICE_CALL_TIMEOUT_MAX_SECONDS}, got {call_timeout_seconds}.",
        )
    if not (
        SERVICE_MAX_CONCURRENT_CALLS_MIN <= max_concurrent_calls <= SERVICE_MAX_CONCURRENT_CALLS_MAX
    ):
        raise ServiceDefinitionError(
            "max_concurrent_calls_out_of_range",
            "max_concurrent_calls",
            f"The concurrent calls must be between {SERVICE_MAX_CONCURRENT_CALLS_MIN} "
            f"and {SERVICE_MAX_CONCURRENT_CALLS_MAX}, got {max_concurrent_calls}.",
        )
    if not SERVICE_MEMORY_MIN_MIB <= memory_mib <= SERVICE_MEMORY_MAX_MIB:
        raise ServiceDefinitionError(
            "memory_out_of_range",
            "memory_mib",
            f"The memory (MiB) must be between {SERVICE_MEMORY_MIN_MIB} and "
            f"{SERVICE_MEMORY_MAX_MIB}, got {memory_mib}.",
        )
    if check_memory_share:
        concurrent_calls_memory_refusal(max_concurrent_calls, memory_mib)
    if not SERVICE_CALL_NPROC_MIN <= call_nproc <= SERVICE_CALL_NPROC_MAX:
        raise ServiceDefinitionError(
            "call_nproc_out_of_range",
            "call_nproc",
            f"The threads per call must be between {SERVICE_CALL_NPROC_MIN} and "
            f"{SERVICE_CALL_NPROC_MAX}, got {call_nproc}.",
        )
    check_stream_limits(stream_max_fps, stream_max_frame_bytes, ServiceDefinitionError)
    if not SERVICE_STORAGE_MB_MIN <= storage_size_mb <= SERVICE_STORAGE_MB_MAX:
        raise ServiceDefinitionError(
            "storage_size_out_of_range",
            "storage_size_mb",
            f"The data folder's size (MB) must be between {SERVICE_STORAGE_MB_MIN} and "
            f"{SERVICE_STORAGE_MB_MAX}, got {storage_size_mb}.",
        )
    if not (
        SERVICE_IDLE_TIMEOUT_MIN_SECONDS <= idle_timeout_seconds <= SERVICE_IDLE_TIMEOUT_MAX_SECONDS
    ):
        raise ServiceDefinitionError(
            "idle_timeout_out_of_range",
            "idle_timeout_seconds",
            f"The idle timeout (seconds) must be between {SERVICE_IDLE_TIMEOUT_MIN_SECONDS} "
            f"and {SERVICE_IDLE_TIMEOUT_MAX_SECONDS}, got {idle_timeout_seconds}.",
        )
    if not (
        SERVICE_MAX_LIFETIME_MIN_SECONDS <= max_lifetime_seconds <= SERVICE_MAX_LIFETIME_MAX_SECONDS
    ):
        raise ServiceDefinitionError(
            "max_lifetime_out_of_range",
            "max_lifetime_seconds",
            f"The maximum lifetime (seconds) must be between {SERVICE_MAX_LIFETIME_MIN_SECONDS} "
            f"and {SERVICE_MAX_LIFETIME_MAX_SECONDS}, got {max_lifetime_seconds}.",
        )
    if idle_timeout_seconds > max_lifetime_seconds:
        raise ServiceDefinitionError(
            "idle_exceeds_lifetime",
            "idle_timeout_seconds",
            f"The idle timeout ({idle_timeout_seconds} s) must not exceed the maximum "
            f"lifetime ({max_lifetime_seconds} s).",
        )
    _validate_lifecycle(
        runtime=runtime,
        lifecycle=lifecycle,
        session_idle_seconds=session_idle_seconds,
        session_max_lifetime_seconds=session_max_lifetime_seconds,
        max_warm_sessions=max_warm_sessions,
        memory_mib=memory_mib,
        check_share=check_warm_sessions_share,
    )
    return allowlist


def _validate_lifecycle(
    *,
    runtime: str,
    lifecycle: str,
    session_idle_seconds: int,
    session_max_lifetime_seconds: int,
    max_warm_sessions: int,
    memory_mib: int,
    check_share: bool,
) -> None:
    if lifecycle not in {v.value for v in ServiceLifecycle}:
        raise ServiceDefinitionError(
            "lifecycle_invalid",
            "lifecycle",
            "The process lifecycle must be one of: "
            f"{', '.join(v.value for v in ServiceLifecycle)}.",
        )
    if lifecycle == ServiceLifecycle.PER_USER and runtime not in SERVICE_SESSION_RUNTIMES:
        raise ServiceDefinitionError(
            "lifecycle_not_supported",
            "lifecycle",
            f"A {runtime} service starts a fresh process for every call: only a stdio MCP "
            "service can keep a process per employee.",
        )
    if not (
        SERVICE_SESSION_IDLE_MIN_SECONDS <= session_idle_seconds <= SERVICE_SESSION_IDLE_MAX_SECONDS
    ):
        raise ServiceDefinitionError(
            "session_idle_out_of_range",
            "session_idle_seconds",
            f"The idle time of a kept process (seconds) must be between "
            f"{SERVICE_SESSION_IDLE_MIN_SECONDS} and {SERVICE_SESSION_IDLE_MAX_SECONDS}, "
            f"got {session_idle_seconds}.",
        )
    if not (
        SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS
        <= session_max_lifetime_seconds
        <= SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS
    ):
        raise ServiceDefinitionError(
            "session_max_lifetime_out_of_range",
            "session_max_lifetime_seconds",
            f"The lifetime of a kept process (seconds) must be between "
            f"{SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS} and "
            f"{SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS}, got {session_max_lifetime_seconds}.",
        )
    if session_idle_seconds > session_max_lifetime_seconds:
        raise ServiceDefinitionError(
            "session_idle_exceeds_lifetime",
            "session_idle_seconds",
            f"The idle time of a kept process ({session_idle_seconds} s) must not exceed its "
            f"lifetime ({session_max_lifetime_seconds} s).",
        )
    if not (SERVICE_MAX_WARM_SESSIONS_MIN <= max_warm_sessions <= SERVICE_MAX_WARM_SESSIONS_MAX):
        raise ServiceDefinitionError(
            "max_warm_sessions_out_of_range",
            "max_warm_sessions",
            f"The kept processes must be between {SERVICE_MAX_WARM_SESSIONS_MIN} and "
            f"{SERVICE_MAX_WARM_SESSIONS_MAX}, got {max_warm_sessions}.",
        )
    if check_share and lifecycle == ServiceLifecycle.PER_USER:
        message = warm_sessions_memory_message(max_warm_sessions, memory_mib)
        if message is not None:
            raise ServiceDefinitionError("max_warm_sessions_too_high", "max_warm_sessions", message)
