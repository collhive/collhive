"""Services (migration 0170).

A service is an admin-written tool function (Python or Node.js) that runs as
the employee in a sandbox. Like an execution environment it is attachable
like any MCP server: one ``mcp_servers`` row (``kind='service'``,
``base_url`` NULL) plus a 1:1 ``services`` sidecar (``id`` is both its
primary key and the FK to ``mcp_servers.id``, ``ON DELETE CASCADE``).
Persona attachment, security profiles, the access gate and the audit trail
are keyed on ``mcp_servers.id``, so they work on a service unchanged; its
manifest is synthesised from the active ``service_revisions`` row
(``backend/environments/service_manifest.py``), never fetched or cached in
``mcp_servers.capability_manifest``. Authentication reuses the ``mcp_servers``
columns (``auth_type``, ``credential_scope`` / ``credential_scheme``)
and the OAuth settings, which a service enters by hand (no discovery).

The image fields have the names and rules of ``execution_environments``'
(base image, apt packages, pip / npm lists, install scripts), the runtime
replacing the two boxes: pip packages need ``runtime = 'python'``, npm
packages ``runtime = 'node'``. The image is built through the same job table,
``environment_builds`` (its ``environment_id`` is the ``mcp_servers`` id of
either kind), and a service image also carries the runtime's prerequisites
and CollHive's shim.

``service_revisions`` is one row per saved change of the source or of the
image: it freezes the source, the hashes and the runtime, and (the
extraction job) the tools found in it. The active revision is the newest
succeeded one for the service's current hashes, else the newest succeeded
one of any earlier definition (``backend/services/service_revisions.py``) -
the *draft* an admin edits and tries. What employees call is the **published**
revision (``services.published_revision_id``, migration 0176): a
save writes a new unpublished revision, and only an admin's Publish (or a
rollback, which is publishing an older revision) moves employees to it.
``service_secrets`` holds a service's named, write-only secrets.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
    DEFAULT_SERVICE_MAX_CONCURRENT_CALLS,
    DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_MAX_WARM_SESSIONS,
    DEFAULT_SERVICE_MEMORY_MIB,
    DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
    DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
    DEFAULT_SERVICE_STORAGE_MB,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    EGRESS_RULE_MAX_ENTRIES,
    ENVIRONMENT_MAX_NPM_PACKAGES,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_PIP_PACKAGES,
    SANDBOX_CPUS_MAX,
    SANDBOX_CPUS_MIN,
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
    SERVICE_RUNTIME_VERSION,
    SERVICE_SECRET_NAME_PATTERN,
    SERVICE_SESSION_IDLE_MAX_SECONDS,
    SERVICE_SESSION_IDLE_MIN_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS,
    SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS,
    SERVICE_SOURCE_MAX_BYTES,
    SERVICE_STORAGE_MB_MAX,
    SERVICE_STORAGE_MB_MIN,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
)
from backend.db.base import Base
from backend.db.constants import (
    NOW,
    DefinitionImportAction,
    DefinitionKind,
    ServiceContainerEndReason,
    ServiceContainerStatus,
    ServiceLifecycle,
    ServiceNetworkAccess,
    ServiceRevisionStatus,
    ServiceRuntime,
    sql_in,
)
from backend.db.models.environments import (
    DEBIAN_PACKAGE_NAME_PATTERN,
    FILES_CHECK,
    HELPER_FILES_CHECK,
    SETTINGS_CHECK,
    _spec_list_check,
)
from backend.environments.image import NPM_SPEC_PATTERN, PIP_SPEC_PATTERN


class Service(Base):
    __tablename__ = "services"

    id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # python | node. Immutable after create (the service layer refuses a
    # patch: ``runtime_immutable``).
    runtime = sa.Column(sa.Text, nullable=False)
    # The single entry file.
    source = sa.Column(sa.Text, nullable=False, default="", server_default="")
    base_image = sa.Column(
        sa.Text,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_BASE_IMAGE,
        server_default=DEFAULT_ENVIRONMENT_BASE_IMAGE,
    )
    packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    pip_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    npm_packages = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    # Pinned build-time files (migration 0211), the same list and rules as an environment's
    # ``files``: fetched, verified and placed when the image is built. The DRAFT's; a build
    # freezes it (``environment_builds.files``) with the rest of the image definition.
    files = sa.Column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    # Helper files (migration 0216), [{path, content, executable}]: the DRAFT's, versioned with
    # its code. Written beside the entry file when a container starts; part of the revision's
    # source hash, and frozen on a revision when it is queued.
    helper_files = sa.Column(
        JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb")
    )
    allow_install_scripts = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # The egress allowlist (canonical ``backend.egress_proxy.sandbox_rules``
    # entries); empty means no network.
    network_allowlist = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    # What the sandbox may reach (migration 0184): ``none``, ``allowlist`` (the
    # list above, at least one entry) or ``public_web`` (any public site on 80/443; the list is
    # empty and the service has no auth and no secret). The pairing and the credential guard
    # are the service layer's rules.
    network_access = sa.Column(
        sa.Text,
        nullable=False,
        default=ServiceNetworkAccess.NONE,
        server_default=ServiceNetworkAccess.NONE.value,
    )
    call_timeout_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS,
        server_default=sa.text(str(DEFAULT_SERVICE_CALL_TIMEOUT_SECONDS)),
    )
    max_concurrent_calls = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_MAX_CONCURRENT_CALLS,
        server_default=sa.text(str(DEFAULT_SERVICE_MAX_CONCURRENT_CALLS)),
    )
    # The container's memory limit (migration 0178): each concurrent call gets an
    # equal share, net of the tmpfs, and the share has a floor.
    memory_mib = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_MEMORY_MIB,
        server_default=sa.text(str(DEFAULT_SERVICE_MEMORY_MIB)),
    )
    # The process and thread limit of each call (migration 0186).
    call_nproc = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_CALL_NPROC,
        server_default=sa.text(str(DEFAULT_SERVICE_CALL_NPROC)),
    )
    # The optional persistent data folder (migration 0203): on/off and the size it may grow to.
    storage_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    storage_size_mb = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_STORAGE_MB,
        server_default=sa.text(str(DEFAULT_SERVICE_STORAGE_MB)),
    )
    # The DRAFT's daemons (migration 0208): the JSON of ServiceDaemonDefinition per daemon, at most
    # 4; NULL: none. Edited like the draft's code; a container runs the daemons of the revision
    # it is of (``service_revisions.daemons``), never these.
    daemons = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The DRAFT's live view definition (migration 0215): ``{"tools": [...], "kinds": [...]}``, the
    # definition's ``stream.tools`` / ``stream.kinds``; NULL: none. Rides with the version like the
    # daemons (``service_revisions.stream`` is the frozen copy). An admin's switch per tool
    # (``service_tool_settings.live_view``) overrides it, on or off.
    stream = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The DRAFT's settings declaration (migration 0222, the canonical JSON of
    # backend/environments/definition_settings.py, at most 32; NULL: none). Rides with the version
    # like the daemons (``service_revisions.settings`` is the frozen copy); the admin's values are
    # in ``definition_setting_values`` and ``service_secrets``.
    settings = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The live limits of every streaming tool of the service (migration 0215) and the statement
    # that no daemon produces what is streamed (a daemon is shared by every employee). Not
    # versioned; audited with the save.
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
    stream_daemon_safe = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Which daemons were replaced once or given up on (migration 0209), per daemon name:
    # {"revision_id", "replaced_at", "failed_at"}; NULL: nothing remembered.
    daemon_state = sa.Column(JSONB(none_as_null=True), nullable=True)
    # What the runner last reported of that folder (migration 0204; written only by the backend's
    # reconcile of the runners' data volumes): a volume exists, the bytes it held when measured
    # (NULL: none or not yet measured), read-only for calls (full), and when the runner was heard.
    storage_volume_exists = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    storage_used_bytes = sa.Column(sa.BigInteger, nullable=True)
    storage_locked = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    storage_measured_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # The runner a listing last showed the volume on (migration 0207); NULL: never seen.
    storage_volume_runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The warm container's lease: unused this long it is removed,
    # and it never lives past the maximum lifetime (idle <= lifetime, CHECK).
    idle_timeout_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
        server_default=sa.text(str(DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS)),
    )
    max_lifetime_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
        server_default=sa.text(str(DEFAULT_SERVICE_MAX_LIFETIME_SECONDS)),
    )
    # The process lifecycle (migration 0182): ``per_call`` (a fresh process
    # for every call) or ``per_user`` (one kept open per employee and credential). Live
    # settings, audited and not versioned. Existing services keep ``per_call``; a NEW stdio
    # MCP service is created ``per_user`` by the service layer. Only a runtime that serves
    # sessions may be ``per_user``: a rule of the service layer, written to be widened.
    lifecycle = sa.Column(
        sa.Text,
        nullable=False,
        default=ServiceLifecycle.PER_CALL,
        server_default=ServiceLifecycle.PER_CALL.value,
    )
    # A kept-open process ends unused this long, and never lives past the lifetime
    # (idle <= lifetime, CHECK). `max_warm_sessions` is how many one container keeps; each
    # holds a call slot, so it obeys the memory rule of `max_concurrent_calls` (service layer).
    session_idle_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_SESSION_IDLE_SECONDS,
        server_default=sa.text(str(DEFAULT_SERVICE_SESSION_IDLE_SECONDS)),
    )
    session_max_lifetime_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS,
        server_default=sa.text(str(DEFAULT_SERVICE_SESSION_MAX_LIFETIME_SECONDS)),
    )
    max_warm_sessions = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SERVICE_MAX_WARM_SESSIONS,
        server_default=sa.text(str(DEFAULT_SERVICE_MAX_WARM_SESSIONS)),
    )
    # The revision employees call: NULL until an admin first
    # publishes one (the service has no tools for employees until then). Set to
    # NULL when that revision row is deleted (a pruned revision is never the
    # published one, so this is only a backstop).
    published_revision_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey(
            "service_revisions.id",
            use_alter=True,
            name="fk_services_published_revision",
        ),
        nullable=True,
    )
    published_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    published_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Migration 0185: where this service's containers run and its image is built.
    # NULL = the current default runner. FK RESTRICT: a runner in use cannot be deleted.
    runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # Migration 0187: the container's CPUs. NULL = the runner's default.
    cpus = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # The "image definition" view (``backend/environments/image.py``'s
    # ``definition_image_hash`` reads these names off any definition): the
    # runtime stands for the two boxes, and the shim's version joins the hash.
    # A stdio MCP service always has Python (CollHive's bridge runs on it) and has
    # Node only when its one package is an npm package; that package is derived from the
    # launch spec on every save into ``pip_packages`` / ``npm_packages``, so the image
    # build, hash and listing machinery are the ones every service uses.
    @property
    def python_enabled(self) -> bool:
        return self.runtime in (ServiceRuntime.PYTHON, ServiceRuntime.STDIO_MCP)

    @property
    def node_enabled(self) -> bool:
        return self.runtime == ServiceRuntime.NODE or (
            self.runtime == ServiceRuntime.STDIO_MCP and bool(self.npm_packages)
        )

    @property
    def mcp_program(self) -> str | None:
        """The bin the image must hold for a stdio MCP service (the launch spec's
        program); None for a code service. Part of the image hash."""
        if self.runtime != ServiceRuntime.STDIO_MCP:
            return None
        from backend.environments.stdio_mcp_spec import program_of

        return program_of(self.source)

    @property
    def service_runtime_version(self) -> int:
        return SERVICE_RUNTIME_VERSION

    __table_args__ = (
        sa.CheckConstraint(
            f"cpus IS NULL OR cpus BETWEEN {SANDBOX_CPUS_MIN} AND {SANDBOX_CPUS_MAX}",
            name="ck_services_cpus_bounds",
        ),
        sa.CheckConstraint(sql_in("runtime", ServiceRuntime), name="ck_services_runtime"),
        sa.CheckConstraint(
            f"octet_length(source) <= {SERVICE_SOURCE_MAX_BYTES}", name="ck_services_source"
        ),
        sa.CheckConstraint("btrim(base_image) <> ''", name="ck_services_base_image"),
        sa.CheckConstraint(
            f"cardinality(packages) <= {ENVIRONMENT_MAX_PACKAGES} "
            "AND array_position(packages, NULL) IS NULL "
            "AND cardinality(string_to_array(array_to_string(packages, ','), ',')) "
            "= cardinality(packages) "
            "AND (cardinality(packages) = 0 OR array_to_string(packages, ',') ~ "
            f"'^{DEBIAN_PACKAGE_NAME_PATTERN}(,{DEBIAN_PACKAGE_NAME_PATTERN})*$')",
            name="ck_services_packages",
        ),
        sa.CheckConstraint(FILES_CHECK, name="ck_services_files"),
        sa.CheckConstraint(HELPER_FILES_CHECK, name="ck_services_helper_files"),
        sa.CheckConstraint(SETTINGS_CHECK, name="ck_services_settings"),
        sa.CheckConstraint(
            _spec_list_check(
                "pip_packages",
                PIP_SPEC_PATTERN,
                ENVIRONMENT_MAX_PIP_PACKAGES,
                f"runtime IN ('{ServiceRuntime.PYTHON}', '{ServiceRuntime.STDIO_MCP}')",
            ),
            name="ck_services_pip_packages",
        ),
        sa.CheckConstraint(
            _spec_list_check(
                "npm_packages",
                NPM_SPEC_PATTERN,
                ENVIRONMENT_MAX_NPM_PACKAGES,
                f"runtime IN ('{ServiceRuntime.NODE}', '{ServiceRuntime.STDIO_MCP}')",
            ),
            name="ck_services_npm_packages",
        ),
        sa.CheckConstraint(
            f"cardinality(network_allowlist) <= {EGRESS_RULE_MAX_ENTRIES} "
            "AND array_position(network_allowlist, NULL) IS NULL",
            name="ck_services_network_allowlist",
        ),
        sa.CheckConstraint(
            f"call_timeout_seconds BETWEEN {SERVICE_CALL_TIMEOUT_MIN_SECONDS} "
            f"AND {SERVICE_CALL_TIMEOUT_MAX_SECONDS}",
            name="ck_services_call_timeout",
        ),
        sa.CheckConstraint(
            f"memory_mib BETWEEN {SERVICE_MEMORY_MIN_MIB} AND {SERVICE_MEMORY_MAX_MIB}",
            name="ck_services_memory_mib",
        ),
        sa.CheckConstraint(
            f"storage_size_mb BETWEEN {SERVICE_STORAGE_MB_MIN} AND {SERVICE_STORAGE_MB_MAX}",
            name="ck_services_storage_size_mb",
        ),
        sa.CheckConstraint(
            f"call_nproc BETWEEN {SERVICE_CALL_NPROC_MIN} AND {SERVICE_CALL_NPROC_MAX}",
            name="ck_services_call_nproc",
        ),
        sa.CheckConstraint(
            f"stream_max_fps BETWEEN {STREAM_MAX_FPS_MIN} AND {STREAM_MAX_FPS_MAX}",
            name="ck_services_stream_max_fps",
        ),
        sa.CheckConstraint(
            f"stream_max_frame_bytes BETWEEN {STREAM_MAX_FRAME_BYTES_MIN} "
            f"AND {STREAM_MAX_FRAME_BYTES_MAX}",
            name="ck_services_stream_max_frame_bytes",
        ),
        sa.CheckConstraint(
            "stream IS NULL OR (jsonb_typeof(stream) = 'object' "
            "AND jsonb_typeof(stream -> 'tools') = 'array' "
            "AND jsonb_typeof(stream -> 'kinds') = 'array')",
            name="ck_services_stream",
        ),
        sa.CheckConstraint(
            f"max_concurrent_calls BETWEEN {SERVICE_MAX_CONCURRENT_CALLS_MIN} "
            f"AND {SERVICE_MAX_CONCURRENT_CALLS_MAX}",
            name="ck_services_max_concurrent_calls",
        ),
        sa.CheckConstraint(
            f"idle_timeout_seconds BETWEEN {SERVICE_IDLE_TIMEOUT_MIN_SECONDS} "
            f"AND {SERVICE_IDLE_TIMEOUT_MAX_SECONDS}",
            name="ck_services_idle_timeout",
        ),
        sa.CheckConstraint(
            f"max_lifetime_seconds BETWEEN {SERVICE_MAX_LIFETIME_MIN_SECONDS} "
            f"AND {SERVICE_MAX_LIFETIME_MAX_SECONDS}",
            name="ck_services_max_lifetime",
        ),
        sa.CheckConstraint(
            "idle_timeout_seconds <= max_lifetime_seconds",
            name="ck_services_idle_within_lifetime",
        ),
        sa.CheckConstraint(
            "published_revision_id IS NULL OR published_at IS NOT NULL",
            name="ck_services_published",
        ),
        sa.CheckConstraint(sql_in("lifecycle", ServiceLifecycle), name="ck_services_lifecycle"),
        sa.CheckConstraint(
            sql_in("network_access", ServiceNetworkAccess), name="ck_services_network_access"
        ),
        sa.CheckConstraint(
            f"session_idle_seconds BETWEEN {SERVICE_SESSION_IDLE_MIN_SECONDS} "
            f"AND {SERVICE_SESSION_IDLE_MAX_SECONDS}",
            name="ck_services_session_idle",
        ),
        sa.CheckConstraint(
            f"session_max_lifetime_seconds BETWEEN {SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS} "
            f"AND {SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS}",
            name="ck_services_session_max_lifetime",
        ),
        sa.CheckConstraint(
            f"max_warm_sessions BETWEEN {SERVICE_MAX_WARM_SESSIONS_MIN} "
            f"AND {SERVICE_MAX_WARM_SESSIONS_MAX}",
            name="ck_services_max_warm_sessions",
        ),
        sa.CheckConstraint(
            "session_idle_seconds <= session_max_lifetime_seconds",
            name="ck_services_session_idle_within_lifetime",
        ),
    )


class ServiceToolSetting(Base):
    """An admin's live setting for one tool of a stdio MCP service (migration 0181): ``enabled`` (a
    disabled tool is neither offered nor callable) and an
    override of the server's own ``read_only`` / ``destructive`` annotations (NULL = the
    server's). Keyed by the tool NAME, so a setting survives a new version; not versioned
    and audited like the network allowlist. Owned by ``backend/services/service_tool_settings.py``.
    """

    __tablename__ = "service_tool_settings"

    service_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("services.id", ondelete="CASCADE"), primary_key=True
    )
    tool_name = sa.Column(sa.Text, primary_key=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    read_only = sa.Column(sa.Boolean, nullable=True)
    destructive = sa.Column(sa.Boolean, nullable=True)
    # What the model reads instead of the server's own description (NULL = the server's).
    description = sa.Column(sa.Text, nullable=True)
    # The live view of the tool (migration 0215), on or off: TRUE streams it, FALSE does not even if
    # the definition's ``stream.tools`` names it, NULL follows the definition (else off). The one
    # setting a CODE service has (python / node); a stdio MCP service has no live view.
    live_view = sa.Column(sa.Boolean, nullable=True)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        sa.CheckConstraint(
            "description IS NULL OR "
            "(btrim(description) <> '' AND char_length(description) <= 8000)",
            name="ck_service_tool_settings_description",
        ),
        sa.CheckConstraint(
            "NOT (coalesce(read_only, false) AND coalesce(destructive, false))",
            name="ck_service_tool_settings_hints",
        ),
        sa.CheckConstraint(
            "tool_name ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_service_tool_settings_name"
        ),
    )


class ServiceRevision(Base):
    """One saved change of a service's source or image.

    ``queued`` -> ``running`` -> ``succeeded`` | ``failed`` (the extraction
    job that moves it is separate; a save only creates it ``queued``).
    The source, the hashes and the runtime are frozen at queue time. ``tools``
    is the extracted, validated tool list (a JSON array of ``{name,
    description, input_schema, read_only, destructive}``), set once when the
    revision succeeds. At most one open (queued or running) revision per
    (service, source hash, image hash). A finished row never changes again.
    """

    __tablename__ = "service_revisions"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    # The version number an admin reads ("v7"): 1, 2, 3... per service, set by
    # a BEFORE INSERT trigger (migration 0176) so no insert path can skip it.
    number = sa.Column(sa.Integer, nullable=False, server_default=sa.FetchedValue())
    source = sa.Column(sa.Text, nullable=False)
    source_hash = sa.Column(sa.Text, nullable=False)
    image_hash = sa.Column(sa.Text, nullable=False)
    runtime = sa.Column(sa.Text, nullable=False)
    status = sa.Column(
        sa.Text,
        nullable=False,
        default=ServiceRevisionStatus.QUEUED,
        server_default=ServiceRevisionStatus.QUEUED.value,
    )
    error = sa.Column(sa.Text, nullable=True)
    # none_as_null: an unset list is SQL NULL, never the JSON value null.
    tools = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The hooks the source declares (migration 0206), e.g. ``{forget_user}``: found by the same
    # list-mode run as the tools, and the published version's value is what counts. Never tools.
    hooks = sa.Column(
        ARRAY(sa.Text), nullable=False, default=list, server_default=sa.text("'{}'::text[]")
    )
    # The daemons the draft declared when this revision was queued (the JSON of
    # ``ServiceDaemonDefinition``; NULL: none), frozen like the source: what a container of this
    # revision keeps up. Part of the revision's ``source_hash`` (see
    # ``service_revisions.source_hash``), so a draft that differs only in daemons is a new revision.
    daemons = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The draft's live view definition when this revision was queued (migration 0215, the shape
    # of ``services.stream``; NULL: none), frozen like the code: the tools it names are checked
    # against the tools read from the code when the revision builds, and an export of this version
    # carries it. Part of ``source_hash`` (see ``service_revisions.source_hash``).
    stream = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The draft's settings declaration when this revision was queued (migration 0222), frozen like
    # the code: what the published version's calls read and an export of it carries. Part of
    # ``source_hash`` only when present.
    settings = sa.Column(JSONB(none_as_null=True), nullable=True)
    # The draft's pinned build-time files when this revision was queued (migration 0211): what its
    # image was built from, and what an export of this version carries. They are part of the
    # image hash, so ``image_hash`` already tells two revisions with different files apart.
    files = sa.Column(JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb"))
    # The draft's helper files when this revision was queued (migration 0216): frozen like the
    # code, written beside the entry file in every container of this version, carried by an
    # export of it, and part of ``source_hash`` (so a changed helper is a new version).
    helper_files = sa.Column(
        JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb")
    )
    requested_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # When, by whom (NULL for the system, see ``published_automatically``) this version
    # was last published: what the Versions tab shows.
    published_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    published_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    published_automatically = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Set on a rebuild the reconcile queued for the PUBLISHED revision's frozen
    # definition under a new shim: the published revision it stands in for.
    rebuild_of = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("service_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # clock_timestamp(), not now(): revisions queued in one transaction still
    # get distinct, ordered times.
    created_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    heartbeat_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    finished_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    # ``number`` is server-generated: fetch it back with the insert.
    __mapper_args__ = {"eager_defaults": True}

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", ServiceRevisionStatus), name="ck_service_revisions_status"
        ),
        sa.CheckConstraint(sql_in("runtime", ServiceRuntime), name="ck_service_revisions_runtime"),
        sa.CheckConstraint("jsonb_typeof(files) = 'array'", name="ck_service_revisions_files"),
        sa.CheckConstraint(
            "jsonb_typeof(helper_files) = 'array'", name="ck_service_revisions_helper_files"
        ),
        sa.CheckConstraint(SETTINGS_CHECK, name="ck_service_revisions_settings"),
        sa.CheckConstraint(
            "stream IS NULL OR (jsonb_typeof(stream) = 'object' "
            "AND jsonb_typeof(stream -> 'tools') = 'array' "
            "AND jsonb_typeof(stream -> 'kinds') = 'array')",
            name="ck_service_revisions_stream",
        ),
        sa.CheckConstraint(
            "source_hash ~ '^[a-f0-9]{64}$' AND image_hash ~ '^[a-f0-9]{64}$'",
            name="ck_service_revisions_hashes",
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_service_revisions_finished",
        ),
        sa.CheckConstraint(
            "tools IS NULL OR jsonb_typeof(tools) = 'array'", name="ck_service_revisions_tools"
        ),
        sa.Index(
            "uq_service_revisions_open",
            "service_id",
            "source_hash",
            "image_hash",
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        ),
        sa.UniqueConstraint("service_id", "number", name="uq_service_revisions_number"),
        sa.Index("ix_service_revisions_service", "service_id", "created_at"),
        sa.Index(
            "ix_service_revisions_queued",
            "created_at",
            postgresql_where=sa.text("status = 'queued'"),
        ),
    )


class ServiceSecret(Base):
    """One named secret of a service (migration 0176).

    Shared by every version of the service, **write-only**: ``value`` is
    ``pgp_sym_encrypt``-ed BYTEA (the key every platform credential uses) and no
    API returns it - only the name, that it is set and when. The service's code
    reads it as ``context.secrets["NAME"]``; it reaches the sandbox on stdin only.
    Owned by ``backend/services/service_secrets.py``.
    """

    __tablename__ = "service_secrets"

    service_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("services.id", ondelete="CASCADE"), primary_key=True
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
            f"name ~ '^{SERVICE_SECRET_NAME_PATTERN}$'", name="ck_service_secrets_name"
        ),
    )


class DeletedService(Base):
    """A tombstone (migration 0205): this database deleted the service with this id. Written in
    the same transaction as the deletion, and the ONLY proof the reconcile of the runners' data
    volumes accepts before removing a volume whose service no longer exists
    (``backend/services/service_storage.py``): a volume of an id this database never knew is
    never touched, whatever database the backend happens to be pointed at."""

    __tablename__ = "deleted_services"

    service_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    deleted_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ServiceForgetJob(Base):
    """A pending ``forget_user`` hook call (migration 0206): the employee ``user_id`` was deleted
    and this service, which keeps data of its own, must be told to remove theirs. Written in the
    SAME transaction as the user's deletion, one row per storage-enabled service whose published
    version declares the hook; removed when the call succeeds, with the service (``ON DELETE
    CASCADE``), or when an admin deletes the service's stored data. ``user_id`` is NOT a foreign
    key: the user's row is gone. The service gets the id only."""

    __tablename__ = "service_forget_jobs"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    user_id = sa.Column(UUID(as_uuid=True), nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    attempts = sa.Column(sa.Integer, nullable=False, default=0, server_default=sa.text("0"))
    next_attempt_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    last_error = sa.Column(sa.Text, nullable=True)

    __table_args__ = (
        sa.UniqueConstraint("service_id", "user_id", name="uq_service_forget_jobs_service_user"),
        sa.Index("ix_service_forget_jobs_next_attempt_at", "next_attempt_at"),
    )


class ServiceContainer(Base):
    """The warm container of one (service, revision).

    A service's calls run in a sandbox started by the first call and reused by
    every later one: ``starting`` (the row is the reservation, committed before
    the runner is asked for a sandbox) -> ``running`` (``sandbox_id`` set, the
    code written) -> ``ended`` (``ended_reason`` says why). At most one live row
    per (service, revision) - the partial unique index that resolves racing
    starts. A revision change starts a fresh container for new calls while the
    old one idles out; ``config_hash`` is the hash of the settings fixed at
    create (the network allowlist and the concurrent-call cap), so a change of
    either does the same. ``revision_id`` is nulled when the revision is pruned
    (the container then simply serves nobody). Owned by
    ``backend/services/service_containers.py``; the runner's lease stays the
    authority on liveness.
    """

    __tablename__ = "service_containers"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False
    )
    revision_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("service_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    image_hash = sa.Column(sa.Text, nullable=False)
    source_hash = sa.Column(sa.Text, nullable=False)
    config_hash = sa.Column(sa.Text, nullable=False)
    # The runner's sandbox (the full container id); NULL while starting.
    sandbox_id = sa.Column(sa.Text, nullable=True)
    # Migration 0185: the runner the container runs on; calls, kept-process work
    # and clean-up go to THIS runner. NULL only for the implicit dev runner.
    runner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("sandbox_runners.id", ondelete="SET NULL"),
        nullable=True,
    )
    status = sa.Column(
        sa.Text,
        nullable=False,
        default=ServiceContainerStatus.STARTING,
        server_default=ServiceContainerStatus.STARTING.value,
    )
    ended_reason = sa.Column(sa.Text, nullable=True)
    started_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    last_used_at = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
    )
    ended_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # Set once the runner no longer has the sandbox of a row ended ``replaced``
    # (that sandbox is left to idle out, so it keeps counting toward the global
    # ceiling until then). NULL while it may still exist.
    sandbox_released_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    @staticmethod
    def counts_toward_ceiling():
        """The SQL condition of a row that holds a sandbox the global ceiling
        counts: any live row, and a ``replaced`` one until its sandbox is gone."""
        return sa.or_(
            ServiceContainer.status != ServiceContainerStatus.ENDED.value,
            sa.and_(
                ServiceContainer.ended_reason == ServiceContainerEndReason.REPLACED.value,
                ServiceContainer.sandbox_released_at.is_(None),
            ),
        )

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", ServiceContainerStatus), name="ck_service_containers_status"
        ),
        sa.CheckConstraint(
            f"ended_reason IS NULL OR {sql_in('ended_reason', ServiceContainerEndReason)}",
            name="ck_service_containers_ended_reason",
        ),
        sa.CheckConstraint(
            "(status = 'ended') = (ended_at IS NOT NULL) "
            "AND (status = 'ended') = (ended_reason IS NOT NULL)",
            name="ck_service_containers_ended",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR sandbox_id IS NOT NULL",
            name="ck_service_containers_running_sandbox",
        ),
        sa.CheckConstraint(
            "image_hash ~ '^[a-f0-9]{64}$' AND source_hash ~ '^[a-f0-9]{64}$' "
            "AND config_hash ~ '^[a-f0-9]{64}$'",
            name="ck_service_containers_hashes",
        ),
        sa.Index(
            "uq_service_containers_live",
            "service_id",
            "revision_id",
            unique=True,
            postgresql_where=sa.text("status <> 'ended'"),
        ),
        sa.CheckConstraint(
            "sandbox_released_at IS NULL OR status = 'ended'",
            name="ck_service_containers_released",
        ),
        sa.Index("ix_service_containers_runner", "runner_id"),
        sa.Index(
            "ix_service_containers_live",
            "status",
            postgresql_where=sa.text("status <> 'ended'"),
        ),
        sa.Index(
            "ix_service_containers_unreleased",
            "service_id",
            postgresql_where=sa.text(
                "status = 'ended' AND ended_reason = 'replaced' AND sandbox_released_at IS NULL"
            ),
        ),
    )


class DefinitionImport(Base):
    """Where a workspace or service came from (migration 0179).

    One row per import of a definition file, inserted in the same transaction as the
    record it created and never updated (insert-only from code). The definition's
    ``definition_id`` and ``definition_version`` are external references: the
    record's own name is its display name. ``source`` is NULL for an uploaded
    file (a catalogue source fills it). ``files`` is ``[{path, sha256, size}]``
    for each file the archive held. ``service_revision_id`` is the first version a
    service import queued (SET NULL when it is pruned).
    """

    __tablename__ = "definition_imports"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False
    )
    kind = sa.Column(sa.Text, nullable=False)
    definition_id = sa.Column(sa.Text, nullable=False)
    definition_version = sa.Column(sa.Text, nullable=False)
    source = sa.Column(sa.Text, nullable=True)
    # (migration 0180): the catalogue source it came from (SET NULL when the source is
    # deleted; ``source`` keeps the URL as it was) and what the row records.
    source_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("definition_sources.id", ondelete="SET NULL"),
        nullable=True,
    )
    action = sa.Column(
        sa.Text, nullable=False, default=DefinitionImportAction.IMPORT, server_default="import"
    )
    files = sa.Column(JSONB, nullable=False)
    service_revision_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("service_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    imported_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    imported_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.CheckConstraint(sql_in("kind", DefinitionKind), name="ck_definition_imports_kind"),
        sa.CheckConstraint("jsonb_typeof(files) = 'array'", name="ck_definition_imports_files"),
        sa.CheckConstraint(
            sql_in("action", DefinitionImportAction), name="ck_definition_imports_action"
        ),
        sa.Index("ix_definition_imports_server", "server_id", "imported_at"),
    )


class DefinitionSource(Base):
    """A place definitions are downloaded from (migration 0180).

    An admin-configured HTTPS base URL that serves ``index.json`` and the definition
    files, with an optional bearer ``token`` (pgcrypto BYTEA, **write-only**: no
    response carries it, only ``has_token``). The catalogue (``index.json``) is cached
    in ``catalog`` with ``fetched_at`` / ``fetch_error``; it is fetched only when an
    admin asks, never in the background. ``display_name`` is the only name,
    unique case-insensitively. Owned by ``backend/services/definition_sources.py``.
    """

    __tablename__ = "definition_sources"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    display_name = sa.Column(sa.Text, nullable=False)
    base_url = sa.Column(sa.Text, nullable=False)
    token = sa.Column(sa.LargeBinary, nullable=True)  # pgcrypto BYTEA
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.true())
    catalog = sa.Column(JSONB, nullable=True)
    fetched_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    fetch_error = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    created_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        sa.Index(
            "ux_definition_sources_display_name_lower", sa.text("lower(display_name)"), unique=True
        ),
    )
