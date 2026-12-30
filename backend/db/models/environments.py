"""Execution environments (migration 0130).

An execution environment is attachable like any MCP server: one
``mcp_servers`` row (``kind='environment'``, ``base_url`` NULL) plus a 1:1
``execution_environments`` sidecar (``id`` is both its primary key and the
FK to ``mcp_servers.id``, ``ON DELETE CASCADE`` — the ``local_mcp_servers``
shape), and the admin-declared ``environment_tools`` (many per environment,
``ON DELETE CASCADE``). Persona attachment, security profiles, the access
gate and the audit trail are keyed on ``mcp_servers.id``, so they work on
an environment unchanged; its manifest is synthesised from these rows
(``backend/environments/manifest.py``), never fetched or cached in
``mcp_servers.capability_manifest``.

Every bound is a constant in ``backend/constants.py``, enforced by the
service (``backend/services/execution_environments.py``, a structured 422)
and mirrored here by a CHECK.

``environment_builds`` (migration 0132) is one row per image
build job: queued by a save that changed the image hash or by an explicit
build, claimed and run by the ``orchestrator`` loop
(``backend/orchestrator.py``) through the sandbox runner. An environment's
current image is its latest succeeded build for its current image hash
whose image has not been removed.

``environment_tests`` (migration 0132) is the test button's
health log: one row per test run (build the image if needed, boot a
throwaway sandbox, ``command -v`` each tool's program, smoke the
built-ins, always delete the sandbox), keeping the last
``ENVIRONMENT_TESTS_KEPT`` finished runs per environment.

``environment_sessions`` (migration 0135) is one row per
session: the sandbox a conversation (or one automation run) uses for one
environment, started on the first call to any of its tools. The row is
inserted (``starting``) before the runner is asked for the sandbox, so the
ceilings count it; ``running`` once the sandbox exists; ``ended`` with a
reason. Postgres is the shared truth any replica reads; the runner's lease
stays the authority on whether the sandbox is alive.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
    DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
    DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_ENVIRONMENT_MAX_INSTANCES,
    DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
    DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS,
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SANDBOX_MEMORY_MIB,
    DEFAULT_SANDBOX_WORK_MIB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    EGRESS_RULE_MAX_ENTRIES,
    ENVIRONMENT_ARGV_MAX_TOKENS,
    ENVIRONMENT_HELPER_MAX_BYTES_MAX,
    ENVIRONMENT_HELPER_MAX_BYTES_MIN,
    ENVIRONMENT_HELPER_MAX_COUNT_MAX,
    ENVIRONMENT_HELPER_MAX_COUNT_MIN,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_MAX_FILES,
    ENVIRONMENT_MAX_INSTANCES_MAX,
    ENVIRONMENT_MAX_INSTANCES_MIN,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_NPM_PACKAGES,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_PIP_PACKAGES,
    ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
    HELPER_FILES_MAX_COUNT,
    SANDBOX_CPUS_MAX,
    SANDBOX_CPUS_MIN,
    SANDBOX_MEMORY_MIB_MAX,
    SANDBOX_MEMORY_MIB_MIN,
    SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS,
    SANDBOX_RUNNER_URL_MAX_LENGTH,
    SANDBOX_WORK_MIB_MAX,
    SANDBOX_WORK_MIB_MIN,
    SERVICE_SECRET_NAME_PATTERN,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
    EnvironmentGpu,
)
from backend.db.base import Base
from backend.db.constants import (
    NOW,
    EnvironmentBuildStatus,
    EnvironmentBuiltinTool,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    EnvironmentTestStatus,
    argv_template_check_sql,
    sql_in,
)
from backend.environments.image import NPM_SPEC_PATTERN, PIP_SPEC_PATTERN

#: A Debian package name (Debian Policy §5.6.1: lower-case letters, digits,
#: ``+``, ``-`` and ``.``, at least two characters, starting alphanumeric).
#: The service validates each element with it; the CHECK below applies it
#: to the whole array (joined with a comma, which no valid name contains).
DEBIAN_PACKAGE_NAME_PATTERN = r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.]"


# The shape of an environment's pinned build-time files (migration 0189, which
# freezes the same text): a list of at most ENVIRONMENT_MAX_FILES objects whose url, sha256,
# path, unpack and strip_components (a whole number 0 to 3, absent meaning 0) have the right
# form. The credential, private-address, duplicate and nested path rules are the service's and
# the runner's (backend/environments/build_files.py).
_FILES_ENTRY = (
    '@.type() == "object" '
    '&& @.url.type() == "string" && @.sha256.type() == "string" '
    '&& @.path.type() == "string" && @.unpack.type() == "boolean" '
    '&& (!exists(@.strip_components) || (@.strip_components.type() == "number" '
    "&& @.strip_components.floor() == @.strip_components "
    "&& @.strip_components >= 0 && @.strip_components <= 3)) "
    '&& @.url like_regex "^https://[^ ]+$" '
    '&& @.sha256 like_regex "^[0-9a-f]{64}$" '
    '&& @.path like_regex "^/(opt|usr/local/share)/[A-Za-z0-9._+/-]+$" '
    '&& !(@.path like_regex "(^|/)[.]{1,2}(/|$)") '
    '&& !(@.path like_regex "//|/$") '
    '&& !(@.path like_regex "^/opt/collhive(/|$)")'
)
FILES_CHECK = (
    f"jsonb_typeof(files) = 'array' AND jsonb_array_length(files) <= {ENVIRONMENT_MAX_FILES} "
    "AND jsonb_array_length(files) = jsonb_array_length("
    f"jsonb_path_query_array(files, '$[*] ? ({_FILES_ENTRY})'))"
)


# The shape of a workspace's or a service's helper files (migration 0216, which freezes the same
# text): a list of at most 32 objects with a text path of 1 to 4 plain names (none starting with
# a dot) of at most 200 characters, a text content and a boolean executable; the JSON text of the
# list is bounded too. The byte limits, the case-insensitive uniqueness, the folder rule and the
# reserved names are the service layer's (backend/environments/helper_files.py).
_HELPER_NAME = "[A-Za-z0-9_-][A-Za-z0-9._-]*"
_HELPER_ENTRY = (
    '@.type() == "object" '
    '&& @.path.type() == "string" && @.content.type() == "string" '
    '&& @.executable.type() == "boolean" '
    f'&& @.path like_regex "^{_HELPER_NAME}(/{_HELPER_NAME}){{0,3}}$" '
    '&& !(@.path like_regex "^.{201}")'
)
# NULL: none; else 1 to 4 daemons (the fields are the service layer's, migration 0217).
DAEMONS_CHECK = (
    "daemons IS NULL OR (jsonb_typeof(daemons) = 'array' AND jsonb_array_length(daemons) "
    "BETWEEN 1 AND 4)"
)
# NULL: none; else 1 to 32 declared settings (the fields are the service layer's, migration 0222).
SETTINGS_CHECK = (
    "settings IS NULL OR (jsonb_typeof(settings) = 'array' AND jsonb_array_length(settings) "
    "BETWEEN 1 AND 32)"
)
HELPER_FILES_CHECK = (
    "jsonb_typeof(helper_files) = 'array' "
    f"AND jsonb_array_length(helper_files) <= {HELPER_FILES_MAX_COUNT} "
    "AND jsonb_array_length(helper_files) = jsonb_array_length("
    f"jsonb_path_query_array(helper_files, '$[*] ? ({_HELPER_ENTRY})')) "
    "AND octet_length(helper_files::text) <= 8388608"
)


# A pip / npm list entry: the very patterns the service applies
# (``backend/environments/image.py``), written in the syntax Python and
# Postgres' ARE share. The CHECKs apply them to the whole array joined with a
# space, which no valid entry contains.
def _spec_list_check(column: str, pattern: str, limit: int, enabled: str) -> str:
    return (
        f"cardinality({column}) <= {limit} "
        f"AND array_position({column}, NULL) IS NULL "
        # No element may hide the separator: splitting the joined string again
        # must give back as many elements.
        f"AND cardinality(string_to_array(array_to_string({column}, ' '), ' ')) "
        f"= cardinality({column}) "
        f"AND (cardinality({column}) = 0 OR "
        f"({enabled} AND array_to_string({column}, ' ') ~ '^{pattern}( {pattern})*$'))"
    )


#: A declared tool's name: a lower-case slug, valid as a model tool name.
ENVIRONMENT_TOOL_NAME_PATTERN = r"[a-z][a-z0-9_]{0,63}"


def _reserved_names_sql() -> str:
    return ", ".join(f"'{name}'" for name in EnvironmentBuiltinTool)


_SIZE_BOUNDS = {
    "cpus": (SANDBOX_CPUS_MIN, SANDBOX_CPUS_MAX),
    "memory_mib": (SANDBOX_MEMORY_MIB_MIN, SANDBOX_MEMORY_MIB_MAX),
    "work_mib": (SANDBOX_WORK_MIB_MIN, SANDBOX_WORK_MIB_MAX),
}


def sandbox_size_checks(table: str, kinds: tuple[str, ...]) -> tuple[sa.CheckConstraint, ...]:
    """The nullable size columns' bounds (migration 0187): NULL, or inside the
    absolute range."""
    return tuple(
        sa.CheckConstraint(
            f"{kind} IS NULL OR {kind} BETWEEN {_SIZE_BOUNDS[kind][0]} AND {_SIZE_BOUNDS[kind][1]}",
            name=f"ck_{table}_{kind}_bounds",
        )
        for kind in kinds
    )


def _size_column(kind: str) -> sa.Column:
    return sa.Column(kind, sa.Integer, nullable=True)


class SandboxRunner(Base):
    """A sandbox runner CollHive can use (migration 0185).

    The runners are admin-managed under Admin -> System. ``token`` is a pgcrypto BYTEA,
    **write-only** (responses carry ``has_token``). ``tls_ca`` is PEM text, validated as
    certificates on save. Exactly one row is ``is_default`` while any row exists (a partial
    unique index; the default is always enabled, a CHECK). The last health check is stored
    on the row. Owned by ``backend/services/sandbox_runners.py``.
    """

    __tablename__ = "sandbox_runners"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    display_name = sa.Column(sa.Text, nullable=False)
    base_url = sa.Column(sa.Text, nullable=False)
    token = sa.Column(sa.LargeBinary, nullable=True)  # pgcrypto BYTEA
    tls_ca = sa.Column(sa.Text, nullable=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    is_default = sa.Column(sa.Boolean, nullable=False, default=False, server_default=sa.false())
    checked_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    check_ok = sa.Column(sa.Boolean, nullable=True)
    check_error = sa.Column(sa.Text, nullable=True)
    reported_runner_id = sa.Column(sa.Text, nullable=True)
    # Migration 0187: the sandbox size. Defaults are what a record that
    # asks for nothing gets; maximums are the most a record on this runner may ask for.
    default_cpus = sa.Column(
        sa.Integer, nullable=False, default=DEFAULT_SANDBOX_CPUS, server_default=sa.text("1")
    )
    default_memory_mib = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SANDBOX_MEMORY_MIB,
        server_default=sa.text("2048"),
    )
    default_work_mib = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SANDBOX_WORK_MIB,
        server_default=sa.text("1024"),
    )
    max_cpus = sa.Column(
        sa.Integer, nullable=False, default=DEFAULT_SANDBOX_CPUS, server_default=sa.text("1")
    )
    max_memory_mib = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SANDBOX_MEMORY_MIB,
        server_default=sa.text("2048"),
    )
    max_work_mib = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SANDBOX_WORK_MIB,
        server_default=sa.text("1024"),
    )
    # The Docker host's capacity as the last health check reported it: shown, never enforced.
    host_cpus = sa.Column(sa.Integer, nullable=True)
    host_memory_mib = sa.Column(sa.Integer, nullable=True)
    # Migration 0188: the admin's statement that this host is kept for GPU
    # sandboxes (a GPU sandbox runs only on a dedicated runner), and the GPUs the last good
    # health check reported (id, vendor, model, memory_mib, held_by).
    dedicated = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    gpus = sa.Column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    created_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        sa.CheckConstraint("btrim(display_name) <> ''", name="ck_sandbox_runners_display_name"),
        sa.CheckConstraint(
            f"char_length(base_url) <= {SANDBOX_RUNNER_URL_MAX_LENGTH}",
            name="ck_sandbox_runners_base_url",
        ),
        sa.CheckConstraint(
            "check_error IS NULL OR "
            f"char_length(check_error) <= {SANDBOX_RUNNER_CHECK_ERROR_MAX_CHARS}",
            name="ck_sandbox_runners_check_error",
        ),
        *(
            c
            for kind in ("cpus", "memory_mib", "work_mib")
            for c in (
                sa.CheckConstraint(
                    f"default_{kind} BETWEEN {_SIZE_BOUNDS[kind][0]} AND {_SIZE_BOUNDS[kind][1]}",
                    name=f"ck_sandbox_runners_default_{kind}",
                ),
                sa.CheckConstraint(
                    f"max_{kind} BETWEEN {_SIZE_BOUNDS[kind][0]} AND {_SIZE_BOUNDS[kind][1]}",
                    name=f"ck_sandbox_runners_max_{kind}",
                ),
                sa.CheckConstraint(
                    f"default_{kind} <= max_{kind}",
                    name=f"ck_sandbox_runners_default_within_max_{kind}",
                ),
            )
        ),
        sa.CheckConstraint(
            "(host_cpus IS NULL OR host_cpus > 0) AND "
            "(host_memory_mib IS NULL OR host_memory_mib > 0)",
            name="ck_sandbox_runners_host",
        ),
        sa.CheckConstraint("jsonb_typeof(gpus) = 'array'", name="ck_sandbox_runners_gpus_list"),
        # The default is always enabled.
        sa.CheckConstraint("NOT is_default OR enabled", name="ck_sandbox_runners_default_enabled"),
        sa.Index(
            "ux_sandbox_runners_display_name_lower", sa.text("lower(display_name)"), unique=True
        ),
        # At most one default (the service layer keeps exactly one while any row exists).
        sa.Index(
            "ux_sandbox_runners_default",
            "is_default",
            unique=True,
            postgresql_where=sa.text("is_default"),
        ),
    )


class ExecutionEnvironment(Base):
    __tablename__ = "execution_environments"

    id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    base_image = sa.Column(
        sa.Text,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_BASE_IMAGE,
        server_default=DEFAULT_ENVIRONMENT_BASE_IMAGE,
    )
    # apt packages installed into the environment's image.
    packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    # Migration 0159: the Python / Node.js boxes (each adds its
    # apt prerequisites to the build), the pip / npm lists installed into the
    # image, and the switch that lets install scripts run. A non-empty list
    # needs its box on (CHECK).
    python_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    node_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    pip_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    npm_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    allow_install_scripts = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Migration 0189: files fetched when the image is built, each
    # {url, sha256, path, unpack} (see backend/environments/build_files.py). At most
    # ENVIRONMENT_MAX_FILES; the CHECK is the shape, the service and the runner the rest.
    files = sa.Column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    # Migration 0216: the helper files, [{path, content, executable}] (see
    # backend/environments/helper_files.py): placed under /opt/collhive/definition in the image,
    # and part of the image hash.
    helper_files = sa.Column(
        JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb")
    )
    # Migration 0217: the daemons, the JSON of WorkspaceDaemonDefinition per daemon (at most 4);
    # NULL: none. Started with every session's sandbox (backend/schemas/workspace_daemons.py).
    daemons = sa.Column(JSONB(none_as_null=True), nullable=True)
    # Migration 0222: the settings the workspace declares (the canonical JSON of
    # backend/environments/definition_settings.py, at most 32); NULL: none. The admin's values are
    # in ``definition_setting_values`` and, for a secret setting, ``environment_secrets``. Part of
    # the image hash when there are some.
    settings = sa.Column(JSONB(none_as_null=True), nullable=True)
    # Egress off by default.
    internet_access = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Migration 0219: the sites a workspace with internet access may reach: NULL = the whole
    # public web (what every workspace had), a list = only these hosts (``host`` or ``*.host``,
    # public addresses, ports 80 and 443; canonical form, 1 to EGRESS_RULE_MAX_ENTRIES). Valid only
    # with ``internet_access`` (CHECK). Read when a session starts, so a live session keeps the
    # rule it was created with.
    network_allowlist = sa.Column(ARRAY(sa.Text), nullable=True)
    # Adds the destructive ``exec`` built-in to the manifest.
    exec_tool_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    idle_timeout_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_IDLE_TIMEOUT_SECONDS)),
    )
    max_lifetime_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_MAX_LIFETIME_SECONDS)),
    )
    max_instances = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_MAX_INSTANCES,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_MAX_INSTANCES)),
    )
    # Helper library limits (migration 0149): how many helpers one
    # user may keep per persona on this environment, and one helper's size.
    helper_max_count = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT)),
    )
    helper_max_bytes = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES)),
    )
    # Migration 0185: where this environment's sandboxes run and its image is
    # built. NULL = the current default runner. FK RESTRICT: a runner in use cannot be deleted.
    runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # Migration 0187: the size this environment's sandboxes ask for.
    # NULL = the runner's default; a value above the runner's maximum is refused.
    cpus = _size_column("cpus")
    memory_mib = _size_column("memory_mib")
    work_mib = _size_column("work_mib")
    # Migration 0188: the GPU its sandboxes ask for, `none | any | nvidia | amd |
    # intel` (intel since migration 0190).
    # Allowed only on a runner dedicated to GPU sandboxes that reports a matching GPU.
    gpu = sa.Column(
        sa.Text,
        nullable=False,
        default=EnvironmentGpu.NONE.value,
        server_default=sa.text("'none'"),
    )
    # Migration 0215: the limits of every tool of this environment that has a live view
    # (``environment_tools.live_view``).
    stream_max_fps = sa.Column(
        sa.SmallInteger,
        nullable=False,
        default=DEFAULT_STREAM_MAX_FPS,
        server_default=sa.text(str(DEFAULT_STREAM_MAX_FPS)),
    )
    stream_max_frame_bytes = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_STREAM_MAX_FRAME_BYTES,
        server_default=sa.text(str(DEFAULT_STREAM_MAX_FRAME_BYTES)),
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(
            f"stream_max_fps BETWEEN {STREAM_MAX_FPS_MIN} AND {STREAM_MAX_FPS_MAX}",
            name="ck_execution_environments_stream_max_fps",
        ),
        sa.CheckConstraint(
            f"stream_max_frame_bytes BETWEEN {STREAM_MAX_FRAME_BYTES_MIN} "
            f"AND {STREAM_MAX_FRAME_BYTES_MAX}",
            name="ck_execution_environments_stream_max_frame_bytes",
        ),
        sa.CheckConstraint(sql_in("gpu", EnvironmentGpu), name="ck_execution_environments_gpu"),
        sa.CheckConstraint(
            "network_allowlist IS NULL OR (internet_access AND "
            f"cardinality(network_allowlist) BETWEEN 1 AND {EGRESS_RULE_MAX_ENTRIES} "
            "AND array_position(network_allowlist, NULL) IS NULL)",
            name="ck_execution_environments_network_allowlist",
        ),
        sa.CheckConstraint(FILES_CHECK, name="ck_execution_environments_files"),
        sa.CheckConstraint(HELPER_FILES_CHECK, name="ck_execution_environments_helper_files"),
        sa.CheckConstraint(DAEMONS_CHECK, name="ck_execution_environments_daemons"),
        sa.CheckConstraint(SETTINGS_CHECK, name="ck_execution_environments_settings"),
        *sandbox_size_checks("execution_environments", ("cpus", "memory_mib", "work_mib")),
        sa.CheckConstraint(
            f"helper_max_count BETWEEN {ENVIRONMENT_HELPER_MAX_COUNT_MIN} "
            f"AND {ENVIRONMENT_HELPER_MAX_COUNT_MAX}",
            name="ck_execution_environments_helper_max_count",
        ),
        sa.CheckConstraint(
            f"helper_max_bytes BETWEEN {ENVIRONMENT_HELPER_MAX_BYTES_MIN} "
            f"AND {ENVIRONMENT_HELPER_MAX_BYTES_MAX}",
            name="ck_execution_environments_helper_max_bytes",
        ),
        sa.CheckConstraint("btrim(base_image) <> ''", name="ck_execution_environments_base_image"),
        sa.CheckConstraint(
            f"cardinality(packages) <= {ENVIRONMENT_MAX_PACKAGES} "
            "AND array_position(packages, NULL) IS NULL "
            # No element may hide a comma: splitting the joined string again
            # must give back as many elements.
            "AND cardinality(string_to_array(array_to_string(packages, ','), ',')) "
            "= cardinality(packages) "
            "AND (cardinality(packages) = 0 OR array_to_string(packages, ',') ~ "
            f"'^{DEBIAN_PACKAGE_NAME_PATTERN}(,{DEBIAN_PACKAGE_NAME_PATTERN})*$')",
            name="ck_execution_environments_packages",
        ),
        sa.CheckConstraint(
            _spec_list_check(
                "pip_packages", PIP_SPEC_PATTERN, ENVIRONMENT_MAX_PIP_PACKAGES, "python_enabled"
            ),
            name="ck_execution_environments_pip_packages",
        ),
        sa.CheckConstraint(
            _spec_list_check(
                "npm_packages", NPM_SPEC_PATTERN, ENVIRONMENT_MAX_NPM_PACKAGES, "node_enabled"
            ),
            name="ck_execution_environments_npm_packages",
        ),
        sa.CheckConstraint(
            f"idle_timeout_seconds BETWEEN {ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS} "
            f"AND {ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS}",
            name="ck_execution_environments_idle_timeout",
        ),
        sa.CheckConstraint(
            f"max_lifetime_seconds BETWEEN {ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS} "
            f"AND {ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS}",
            name="ck_execution_environments_max_lifetime",
        ),
        sa.CheckConstraint(
            "idle_timeout_seconds <= max_lifetime_seconds",
            name="ck_execution_environments_idle_within_lifetime",
        ),
        sa.CheckConstraint(
            f"max_instances BETWEEN {ENVIRONMENT_MAX_INSTANCES_MIN} "
            f"AND {ENVIRONMENT_MAX_INSTANCES_MAX}",
            name="ck_execution_environments_max_instances",
        ),
    )


class EnvironmentTool(Base):
    """One admin-declared tool of an environment: an argv template (no
    shell) whose ``{param}`` placeholders name ``input_schema`` properties.
    ``argv_template`` is a JSONB list whose items are a token (a string) or
    a group ``{"when": param, "tokens": [...]}`` (migration
    0134; the rules are ``backend/environments/validation.py``'s).
    Written whole by ``set``-style saves (delete + insert), so rows carry
    no ``updated_at``."""

    __tablename__ = "environment_tools"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
        nullable=False,
    )
    name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=False, default="", server_default="")
    input_schema = sa.Column(JSONB, nullable=False)
    argv_template = sa.Column(JSONB, nullable=False)
    timeout_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_TOOL_TIMEOUT_SECONDS)),
    )
    # MCP annotation hints on the synthesised manifest entry
    # (readOnlyHint / destructiveHint) — what classifies the tool for the
    # read-only automation ceiling and the tool-error retry policy.
    read_only = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    destructive = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Migration 0215: the tool streams a live view (JPEG frames, status lines) while it runs.
    # Off by default; never set on the ``exec`` tool, which has no row.
    live_view = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    position = sa.Column(sa.Integer, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint("environment_id", "name", name="uq_environment_tools_environment_name"),
        sa.UniqueConstraint(
            "environment_id", "position", name="uq_environment_tools_environment_position"
        ),
        sa.CheckConstraint(
            f"name ~ '^{ENVIRONMENT_TOOL_NAME_PATTERN}$' AND name NOT IN ({_reserved_names_sql()})",
            name="ck_environment_tools_name",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input_schema) = 'object'", name="ck_environment_tools_input_schema"
        ),
        sa.CheckConstraint(
            argv_template_check_sql(ENVIRONMENT_ARGV_MAX_TOKENS),
            name="ck_environment_tools_argv_template",
        ),
        sa.CheckConstraint(
            f"timeout_seconds BETWEEN {ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS} "
            f"AND {ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS}",
            name="ck_environment_tools_timeout",
        ),
        sa.CheckConstraint("NOT (read_only AND destructive)", name="ck_environment_tools_hints"),
        sa.CheckConstraint("position >= 0", name="ck_environment_tools_position"),
    )


class EnvironmentBuild(Base):
    """One image build job of an environment.

    ``queued`` -> ``running`` (claimed with ``FOR UPDATE SKIP LOCKED``;
    ``heartbeat_at`` stamped while the runner builds) -> ``succeeded`` |
    ``failed``. A running job whose heartbeat stopped for
    ``ORCHESTRATOR_JOB_STALE_SECONDS`` is failed by the stale rule. At most
    one queued-or-running build per (environment, image hash). A finished
    row is never changed again, except ``image_removed_at``, stamped when
    the orchestrator removed its image after a newer image succeeded.
    """

    __tablename__ = "environment_builds"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # The ``mcp_servers`` id of the environment OR (migration 0170)
    # of the service the image is for: the two sidecars share their server's
    # id, and the job table serves both.
    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Migration 0185: the runner this build runs on (an image lives on one
    # runner's Docker daemon). NULL only for the implicit dev runner; existing rows are
    # backfilled with the seeded Default. A deleted runner takes its builds with it.
    runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="CASCADE"),
        nullable=True,
    )
    image_hash = sa.Column(sa.Text, nullable=False)
    # Migration 0170: the shim version a SERVICE image was built
    # with (``SERVICE_RUNTIME_VERSION``, part of its hash); NULL for an
    # environment's build. It is what makes the runner add the service
    # prerequisites to the image.
    service_runtime_version = sa.Column(sa.Integer, nullable=True)
    # Migration 0170: true on a failed build that did NOT fail on
    # its own - the worker stopped, the stale rule fired, or the hash was
    # superseded before it ran. A service revision waiting on the hash does
    # not take such a failure as its answer; it builds again.
    interrupted = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    # Migration 0181: the bin of the installed MCP package a stdio MCP
    # service's image must hold (the launch spec's program); NULL for every other build.
    # Part of the hash; the build checks it against the package's own bins.
    mcp_program = sa.Column(sa.Text, nullable=True)
    # The definition built (frozen at queue time, so a later save cannot
    # change what this job builds).
    base_image = sa.Column(sa.Text, nullable=False)
    packages = sa.Column(ARRAY(sa.Text), nullable=False)
    # Migration 0159: the rest of the frozen definition, and the
    # versions a succeeded build resolved ({"pip": [[name, version]],
    # "npm": [...]}; NULL before the build finishes or for a failed one).
    python_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    node_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    pip_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    npm_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    allow_install_scripts = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Migration 0189: the pinned build-time files this build fetches, frozen.
    files = sa.Column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    # Migration 0216: the helper files this build puts in the image, frozen.
    helper_files = sa.Column(
        JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb")
    )
    # Migration 0217: the daemons the sandboxes of this image start, frozen (NULL: none).
    daemons = sa.Column(JSONB(none_as_null=True), nullable=True)
    # Migration 0222: the settings declaration this build was queued with, frozen (NULL: none).
    settings = sa.Column(JSONB(none_as_null=True), nullable=True)
    installed = sa.Column(JSONB, nullable=True)
    status = sa.Column(
        sa.Text,
        nullable=False,
        default=EnvironmentBuildStatus.QUEUED,
        server_default=EnvironmentBuildStatus.QUEUED.value,
    )
    log_tail = sa.Column(sa.Text, nullable=True)
    error = sa.Column(sa.Text, nullable=True)
    # The Docker image id the runner reported for a succeeded build.
    image_id = sa.Column(sa.Text, nullable=True)
    requested_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # clock_timestamp(), not now(): jobs queued in one transaction still get
    # distinct, ordered times (the queue is claimed oldest first).
    created_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    heartbeat_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    finished_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    image_removed_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", EnvironmentBuildStatus), name="ck_environment_builds_status"
        ),
        sa.CheckConstraint(
            "image_hash ~ '^[a-f0-9]{64}$'", name="ck_environment_builds_image_hash"
        ),
        sa.CheckConstraint("jsonb_typeof(files) = 'array'", name="ck_environment_builds_files"),
        sa.CheckConstraint(
            "jsonb_typeof(helper_files) = 'array'", name="ck_environment_builds_helper_files"
        ),
        sa.CheckConstraint(DAEMONS_CHECK, name="ck_environment_builds_daemons"),
        sa.CheckConstraint(SETTINGS_CHECK, name="ck_environment_builds_settings"),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_environment_builds_finished",
        ),
        sa.Index(
            "uq_environment_builds_active",
            "environment_id",
            "image_hash",
            "runner_id",
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
            postgresql_nulls_not_distinct=True,
        ),
        sa.Index("ix_environment_builds_runner", "runner_id"),
        sa.Index("ix_environment_builds_environment", "environment_id", "created_at"),
        sa.Index(
            "ix_environment_builds_queued",
            "created_at",
            postgresql_where=sa.text("status = 'queued'"),
        ),
    )


class EnvironmentTest(Base):
    """One test run of an environment — the health log behind the test
    button's badge.

    A job row while it is ``queued`` / ``running`` (claimed ``FOR UPDATE
    SKIP LOCKED``, heartbeat, the same stale rule as builds), then
    append-only: the outcome (``passed`` / ``failed``), the per-check
    ``results`` and ``error`` are written once, when it finishes, and never
    changed again. Pruned to the newest ``ENVIRONMENT_TESTS_KEPT`` finished
    runs per environment. ``definition_fingerprint`` is what the run
    covered (``backend/environments/image.py``): a later definition with
    another fingerprint makes the badge ``stale``. At most one queued or
    running test per environment.
    """

    __tablename__ = "environment_tests"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
        nullable=False,
    )
    status = sa.Column(
        sa.Text,
        nullable=False,
        default=EnvironmentTestStatus.QUEUED,
        server_default=EnvironmentTestStatus.QUEUED.value,
    )
    # What was tested: set when the run is claimed (the definition then).
    image_hash = sa.Column(sa.Text, nullable=True)
    definition_fingerprint = sa.Column(sa.Text, nullable=True)
    # The build whose image the run booted (NULL once that build is pruned).
    build_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("environment_builds.id", ondelete="SET NULL"),
        nullable=True,
    )
    # [{check, name, ok, detail}] — one entry per check, in run order.
    results = sa.Column(JSONB, nullable=True)
    error = sa.Column(sa.Text, nullable=True)
    requested_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    heartbeat_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    finished_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", EnvironmentTestStatus), name="ck_environment_tests_status"
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_environment_tests_finished",
        ),
        sa.Index(
            "uq_environment_tests_active",
            "environment_id",
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        ),
        sa.Index("ix_environment_tests_environment", "environment_id", "created_at"),
        sa.Index(
            "ix_environment_tests_queued",
            "created_at",
            postgresql_where=sa.text("status = 'queued'"),
        ),
    )


class EnvironmentSession(Base):
    """One execution-environment session: the
    sandbox of one environment for one owner — a conversation, or one
    automation run (exactly one of the two, CHECK). At most one session per
    owner and environment is not ``ended`` (two partial unique indexes),
    which is what resolves racing starts. ``definition_hash`` is the image
    hash the sandbox was started from. Owned by
    ``backend/services/environment_sessions.py``."""

    __tablename__ = "environment_sessions"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
    )
    automation_run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_runs.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # The runner's sandbox (the full container id); NULL while starting.
    sandbox_id = sa.Column(sa.Text, nullable=True)
    # Migration 0185: the runner the sandbox runs on. Every later call and
    # clean-up goes to THIS runner, never to the environment's current choice. NULL only for
    # the implicit dev runner.
    runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Migration 0187: the size the sandbox started with, resolved from the
    # runner it started on. NULL: a session from before sizes existed (today's size).
    cpus = _size_column("cpus")
    memory_mib = _size_column("memory_mib")
    work_mib = _size_column("work_mib")
    # Migration 0188: the GPU the sandbox was given (the runner's id for it), for
    # the trace and the admin page. NULL: no GPU.
    gpu_id = sa.Column(sa.Text, nullable=True)
    definition_hash = sa.Column(sa.Text, nullable=False)
    status = sa.Column(
        sa.Text,
        nullable=False,
        default=EnvironmentSessionStatus.STARTING,
        server_default=EnvironmentSessionStatus.STARTING.value,
    )
    ended_reason = sa.Column(sa.Text, nullable=True)
    # Migration 0220: whether the manifest the session started under offered ``exec`` or
    # ``write_file`` (code the model may have run in this sandbox). A secret is never delivered
    # into such a session.
    offered_model_code = sa.Column(
        sa.Boolean, nullable=False, server_default=sa.text("false"), default=False
    )
    started_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    last_used_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    ended_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        *sandbox_size_checks("environment_sessions", ("cpus", "memory_mib", "work_mib")),
        sa.CheckConstraint(
            sql_in("status", EnvironmentSessionStatus), name="ck_environment_sessions_status"
        ),
        sa.CheckConstraint(
            f"ended_reason IS NULL OR {sql_in('ended_reason', EnvironmentSessionEndReason)}",
            name="ck_environment_sessions_ended_reason",
        ),
        sa.CheckConstraint(
            "(conversation_id IS NULL) <> (automation_run_id IS NULL)",
            name="ck_environment_sessions_one_owner",
        ),
        sa.CheckConstraint(
            "(status = 'ended') = (ended_at IS NOT NULL) "
            "AND (status = 'ended') = (ended_reason IS NOT NULL)",
            name="ck_environment_sessions_ended",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR sandbox_id IS NOT NULL",
            name="ck_environment_sessions_running_sandbox",
        ),
        sa.Index(
            "uq_environment_sessions_live_conversation",
            "environment_id",
            "conversation_id",
            unique=True,
            postgresql_where=sa.text("status <> 'ended' AND conversation_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_environment_sessions_live_run",
            "environment_id",
            "automation_run_id",
            unique=True,
            postgresql_where=sa.text("status <> 'ended' AND automation_run_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_environment_sessions_live",
            "environment_id",
            postgresql_where=sa.text("status <> 'ended'"),
        ),
        # Migration 0145: "Recently ended" filters and orders by it.
        sa.Index(
            "ix_environment_sessions_ended_at",
            "ended_at",
            postgresql_where=sa.text("status = 'ended'"),
        ),
        sa.Index("ix_environment_sessions_runner", "runner_id"),
        sa.Index("ix_environment_sessions_conversation", "conversation_id"),
        sa.Index("ix_environment_sessions_run", "automation_run_id"),
    )


class EnvironmentSessionFile(Base):
    """A conversation attachment copied into a session's ``/work/in``
    (migration 0138): what makes the copy-in
    idempotent per (session, attachment) and remembers which names the
    session's ``/work/in`` already uses, so a second file of the same name
    is de-duplicated (``name (2).dxf``). Both FKs CASCADE: it dies with its
    session or its attachment. Owned by ``backend/services/environment_files.py``."""

    __tablename__ = "environment_session_files"

    session_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("environment_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    attachment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("message_attachments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # The absolute path it was written to, always directly under /work/in
    # (or a subdirectory the model chose for import_attachment).
    path = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.UniqueConstraint("session_id", "path", name="uq_environment_session_files_path"),
        sa.Index("ix_environment_session_files_attachment", "attachment_id"),
    )


class EnvironmentHelper(Base):
    """One helper script the model keeps for itself (migration
    0149): private per (user, persona, environment), CASCADE from each. The
    ``name`` is a plain file name, unique per scope case-insensitively
    (``uq_environment_helpers_scope_name``). The content is encrypted at rest
    with the owner's per-user key (``backend.services._conversations_crypto``,
    pgcrypto), like conversation content; ``byte_size`` is the plaintext's
    length in bytes. ``last_used_at`` is best-effort (see
    ``backend/services/environment_helpers.py``). Owned by that service."""

    __tablename__ = "environment_helpers"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    persona_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("personas.id", ondelete="CASCADE"), nullable=False
    )
    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
        nullable=False,
    )
    name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=False, default="", server_default="")
    content = sa.Column(sa.LargeBinary, nullable=False)
    byte_size = sa.Column(sa.Integer, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    last_used_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        sa.CheckConstraint("btrim(name) <> ''", name="ck_environment_helpers_name"),
        sa.CheckConstraint("byte_size >= 0", name="ck_environment_helpers_byte_size"),
        sa.Index(
            "uq_environment_helpers_scope_name",
            "user_id",
            "persona_id",
            "environment_id",
            sa.text("lower(name)"),
            unique=True,
        ),
        sa.Index("ix_environment_helpers_environment", "environment_id"),
        sa.Index("ix_environment_helpers_persona", "persona_id"),
    )


class EnvironmentSessionHelperSync(Base):
    """Which persona's helpers a live session's ``/work/helpers`` holds, and
    their digest (migration 0149). One row per session (CASCADE):
    a session is per conversation and environment, but helpers are per
    persona, so a call by another persona (a consulted one, a later turn's)
    swaps the directory; the digest makes a save, replace, delete or admin
    delete re-sync on the next call. Owned by ``environment_helpers``."""

    __tablename__ = "environment_session_helper_syncs"

    session_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("environment_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    persona_id = sa.Column(UUID(as_uuid=True), nullable=False)
    digest = sa.Column(sa.Text, nullable=False)
    synced_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class EnvironmentEgressRefusal(Base):
    """A host a workspace's site allowlist refused, with how often and when (migration 0219): one
    row per (workspace, host), CASCADE from the workspace. The sandbox runners' egress proxies
    count refusals in memory and report cumulative totals; ``proxy_totals`` holds, per runner
    (its id, or ``implicit``), the last total seen, so a poll adds only the increase and reads a
    drop as a proxy restart. At most ``ENVIRONMENT_EGRESS_REFUSALS_MAX_HOSTS`` hosts per
    workspace (the oldest ``last_seen`` goes), and rows are deleted after
    ``ENVIRONMENT_EGRESS_REFUSALS_RETENTION_DAYS`` days without a sighting. Hosts and counts only.
    Owned by ``backend/services/environment_egress_refusals.py``."""

    __tablename__ = "environment_egress_refusals"

    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    host = sa.Column(sa.Text, primary_key=True)
    count = sa.Column(sa.BigInteger, nullable=False)
    first_seen = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    last_seen = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    proxy_totals = sa.Column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb")
    )

    __table_args__ = (
        sa.CheckConstraint("count >= 1", name="ck_environment_egress_refusals_count"),
        sa.CheckConstraint(
            "char_length(host) BETWEEN 1 AND 253", name="ck_environment_egress_refusals_host"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(proxy_totals) = 'object'", name="ck_environment_egress_refusals_totals"
        ),
        sa.Index("ix_environment_egress_refusals_recent", "mcp_server_id", "last_seen"),
    )


class EnvironmentSecret(Base):
    """One named secret of a workspace (migration 0222): the value of a ``secret`` setting its
    definition declares. The same shape as ``service_secrets`` and owned by the same shared code
    (``backend/services/secret_store.py``, ``backend/services/environment_secrets.py``):
    ``value`` is ``pgp_sym_encrypt``-ed BYTEA, **write-only** (no API returns it), delivered to a
    declared tool on stdin only."""

    __tablename__ = "environment_secrets"

    environment_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("execution_environments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    name = sa.Column(sa.Text, primary_key=True)
    value = sa.Column(sa.LargeBinary, nullable=False)  # pgcrypto BYTEA
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        sa.CheckConstraint(
            f"name ~ '^{SERVICE_SECRET_NAME_PATTERN}$'", name="ck_environment_secrets_name"
        ),
    )


class DefinitionSettingValue(Base):
    """The value an admin set for an ordinary (non-secret) setting of a workspace or a service
    (migration 0222): one row per value set, a missing row meaning the declared default. Keyed by
    the server (``mcp_servers.id``: the workspace's or the service's) and the setting's name, so
    one value serves every build and every published version; a row whose setting a newer
    definition dropped is kept, unused, and comes back if the setting returns. Owned by
    ``backend/services/definition_settings.py``."""

    __tablename__ = "definition_setting_values"

    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    name = sa.Column(sa.Text, primary_key=True)
    value = sa.Column(JSONB(none_as_null=False), nullable=False)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        sa.CheckConstraint(
            f"name ~ '^{SERVICE_SECRET_NAME_PATTERN}$'", name="ck_definition_setting_values_name"
        ),
    )


class DefinitionSettingNotice(Base):
    """A setting whose value an update reset (migration 0222): the value no longer fit the new
    declaration, so its row in ``definition_setting_values`` was deleted and the setting fell back
    to its default. The reason is shown once on Studio's Settings card; removed when the admin
    dismisses it or sets the setting again. Owned by ``backend/services/definition_settings.py``."""

    __tablename__ = "definition_setting_notices"

    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    name = sa.Column(sa.Text, primary_key=True)
    reason = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(
            f"name ~ '^{SERVICE_SECRET_NAME_PATTERN}$'", name="ck_definition_setting_notices_name"
        ),
    )
