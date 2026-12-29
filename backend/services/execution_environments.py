"""Execution environments — admin CRUD (no runtime).

The ONE owner of environment logic: the REST adapter
(``backend/api/admin/execution_environments.py``) and the Admin Assistant
tools (``backend/admin_agent/tools/execution_environments*.py``) both call
these functions, so both entry paths write identical rows and identical
``audit_admin_actions`` rows.

An environment is **three tables**, the ``local_mcp_servers`` shape plus a
child list: an ``mcp_servers`` row (``kind='environment'``, ``base_url``
NULL, ``auth_type`` NULL, ``capability_manifest`` NULL — the manifest is
synthesised on every read, ``backend/environments/manifest.py``), its 1:1
``execution_environments`` sidecar (same id) and its ``environment_tools``.
Its id everywhere is the ``mcp_servers`` id — what a persona attaches
(``persona_servers``) and a security profile names.

Rules decided here:

- **Validation** runs before any write, on the EFFECTIVE definition (a
  patch merged over the stored row), through
  ``backend/environments/validation.py``; a refusal is a ``ValidationError``
  (422) whose ``detail`` is an ``ExecutionEnvironmentRefusal``
  (``{code, field, message}``). The CHECK constraints are the backstop.
- **Tools are written whole.** Create takes the list; a patch carrying
  ``tools`` replaces it (delete + insert, positions = list order). Why a
  whole-list replace rather than per-tool CRUD (the ``model_chains``
  members precedent): the definition is one unit — one image is built per
  saved definition, the cross-tool rules (unique names, reserved names) are
  checked in one pass, one save writes one audit row, and the Admin
  Assistant's confirm shows the whole new list the admin approves.
- **Names**: ``display_name`` is required and is the environment's only name
  (no stored slug), unique case-insensitively across every tool
  source (409), editable.
- **Delete** follows the local server's: a NON-personal skill declaring one
  of its tools blocks it (409, naming the skills); a personal skill loses
  only its tool rows on this server. Persona attachments, security-profile
  entries and the sidecar rows go with the server (FK cascades), and so do
  its sessions. After the delete commits, the runner is asked — best effort,
  bounded, never failing the delete — first to delete the sessions'
  sandboxes, THEN to remove the environment's images
 an image a sandbox still uses is skipped, so the sandboxes
  must go first.
- **Manifest changes** (``tools`` or ``exec_tool_enabled``) stamp
  ``mcp_servers.manifest_refreshed_at`` and re-run the mutating
  classification of this server's still-unclassified ``skill_tools`` rows,
  like a local server's manifest edit.
- **Image builds**: a create, and a save that changes the image
  hash (the base image, the packages, the Python / Node.js boxes and
  their lists, the install-scripts switch - never the tools), queues a build
  in the same transaction (``backend/services/environment_builds.py``); the
  audit row carries its ``build_id``. Every response reports the image hash,
  ``image_status`` and the latest build.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from backend.constants import ENVIRONMENT_DELETE_IMAGE_CLEANUP_TIMEOUT_SECONDS, EnvironmentGpu
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    McpServerKind,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.environments import (
    EnvironmentSession,
    EnvironmentTool,
    ExecutionEnvironment,
)
from backend.environments import helper_files as helper_rules
from backend.environments.definition_settings import dump_declaration, parse_declaration
from backend.environments.image import definition_image_hash
from backend.environments.manifest import environment_manifest, takes_secrets
from backend.environments.network_allowlist import validate_network_allowlist
from backend.environments.validation import (
    EnvironmentDefinitionError,
    ToolDefinition,
    is_well_formed_argv_group,
    validate_secret_workspace,
    validate_settings,
    validate_tools,
)
from backend.mcp_client.manifest import manifest_tools
from backend.mcp_client.mutating import reclassify_null_skills_for_server
from backend.sandbox_runner.client import (
    SandboxRunnerError,
    SandboxRunnerNotConfiguredError,
)
from backend.schemas.execution_environments import (
    EnvironmentFile,
    EnvironmentToolResponse,
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
    ExecutionEnvironmentRefusal,
    ExecutionEnvironmentResponse,
    argv_template_json,
)
from backend.schemas.helper_files import HelperFileSummary
from backend.schemas.workspace_daemons import WorkspaceDaemonDefinition, daemons_json
from backend.services import (
    definition_settings,
    environment_builds,
    environment_sessions,
    sandbox_gpus,
    sandbox_runners,
    sandbox_sizes,
)
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.definition_imports import (
    ImportRecord,
    provenance_for,
    record_import,
    updates_for,
)
from backend.services.environment_builds import ImageState, image_states, queue_build
from backend.services.environment_tests import HealthState, health_states
from backend.services.errors import NotFoundError, ValidationError
from backend.services.tool_source_names import (
    check_display_name_free,
    raise_on_display_name_conflict,
)
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_TABLES = ["mcp_servers", "execution_environments", "environment_tools"]
_NOT_FOUND = "Execution environment not found"
# The sandbox size an environment asks for: an explicit null is a value
# ("the runner's default"), not "unchanged" - like the runner choice.
_SIZE_FIELDS = ("cpus", "memory_mib", "work_mib")
_NULLABLE_FIELDS = ("runner_id", "network_allowlist", *_SIZE_FIELDS)


def _refusal(exc: EnvironmentDefinitionError) -> ValidationError:
    return ValidationError(
        exc.message,
        detail=ExecutionEnvironmentRefusal(
            code=exc.code, field=exc.field, message=exc.message
        ).model_dump(),
    )


def _definitions(tools: list[EnvironmentToolSpec]) -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=t.name,
            description=t.description,
            input_schema=t.input_schema,
            argv_template=argv_template_json(t.argv_template),
            timeout_seconds=t.timeout_seconds,
            read_only=t.read_only,
            destructive=t.destructive,
        )
        for t in tools
    ]


def _validate(
    *,
    display_name: str,
    base_image: str,
    packages: list[str],
    python_enabled: bool,
    node_enabled: bool,
    pip_packages: list[str],
    npm_packages: list[str],
    files: list[dict[str, Any]],
    helper_files: list[dict[str, Any]],
    idle_timeout_seconds: int,
    max_lifetime_seconds: int,
    max_instances: int,
    helper_max_count: int,
    helper_max_bytes: int,
    stream_max_fps: int,
    stream_max_frame_bytes: int,
    tools: list[EnvironmentToolSpec] | None,
    internet_access: bool,
    network_allowlist: list[str] | None,
    exec_tool_enabled: bool = False,
    stored_input_schemas: list[dict[str, Any]] | None = None,
    settings: list[dict[str, Any]] | None = None,
) -> None:
    """*stored_input_schemas*: the input schemas of the tools already stored, for a patch that
    sends no ``tools`` (the workspace's tools are then those)."""
    try:
        validate_network_allowlist(network_allowlist, internet_access=internet_access)
        validate_settings(
            display_name=display_name,
            base_image=base_image,
            packages=packages,
            idle_timeout_seconds=idle_timeout_seconds,
            max_lifetime_seconds=max_lifetime_seconds,
            max_instances=max_instances,
            helper_max_count=helper_max_count,
            helper_max_bytes=helper_max_bytes,
            python_enabled=python_enabled,
            node_enabled=node_enabled,
            pip_packages=pip_packages,
            npm_packages=npm_packages,
            files=files,
            helper_files=helper_files,
            stream_max_fps=stream_max_fps,
            stream_max_frame_bytes=stream_max_frame_bytes,
        )
        if tools is not None:
            validate_tools(_definitions(tools))
        validate_secret_workspace(
            exec_tool_enabled=exec_tool_enabled,
            input_schemas=(
                [t.input_schema for t in tools] if tools is not None else stored_input_schemas or []
            ),
            settings=settings,
        )
    except EnvironmentDefinitionError as exc:
        raise _refusal(exc) from exc


def _argv_for_response(stored: Any) -> list[Any]:
    """A stored template as the response carries it. The DB CHECK does not
    look inside a group, so a row written around the service may hold an
    item ``ArgvGroup`` cannot parse; reading it must not 500. Such an item
    is shown as its JSON text — a token that always starts ``{"`` and so
    never parses as a token either: saving it back is refused at that very
    item (``argv_template_invalid``), and the admin sees where to fix it."""
    items = stored if isinstance(stored, list) else [stored]
    return [
        item
        if isinstance(item, str) or is_well_formed_argv_group(item)
        else json.dumps(item, sort_keys=True)
        for item in items
    ]


def _live_view_audit(tools: list[EnvironmentToolSpec]) -> dict[str, list[str]]:
    """Which tools show a live view, so a switch is in the audit trail; nothing when none does,
    so a payload without live views reads as it always did."""
    names = [t.name for t in tools if t.live_view]
    return {"live_view_tools": names} if names else {}


def _tool_rows(environment_id: UUID, tools: list[EnvironmentToolSpec]) -> list[EnvironmentTool]:
    return [
        EnvironmentTool(
            environment_id=environment_id,
            name=t.name,
            description=t.description,
            input_schema=t.input_schema,
            argv_template=argv_template_json(t.argv_template),
            timeout_seconds=t.timeout_seconds,
            read_only=t.read_only,
            destructive=t.destructive,
            live_view=t.live_view,
            position=index,
        )
        for index, t in enumerate(tools)
    ]


async def _tools_of(db: AsyncSession, environment_id: UUID) -> list[EnvironmentTool]:
    result = await db.execute(
        select(EnvironmentTool)
        .where(EnvironmentTool.environment_id == environment_id)
        .order_by(EnvironmentTool.position)
    )
    return list(result.scalars().all())


def _response(
    server: McpServer,
    environment: ExecutionEnvironment,
    tools: list[EnvironmentTool],
    image: ImageState,
    health: HealthState,
    running_sessions: int,
) -> ExecutionEnvironmentResponse:
    manifest = environment_manifest(
        display_name=server.display_name,
        exec_tool_enabled=environment.exec_tool_enabled,
        tools=tools,
        settings=environment.settings,
    )
    return ExecutionEnvironmentResponse(
        id=server.id,
        display_name=server.display_name,
        enabled=server.enabled,
        cpus=environment.cpus,
        memory_mib=environment.memory_mib,
        work_mib=environment.work_mib,
        gpu=environment.gpu,
        base_image=environment.base_image,
        packages=list(environment.packages or []),
        python_enabled=environment.python_enabled,
        node_enabled=environment.node_enabled,
        pip_packages=list(environment.pip_packages or []),
        npm_packages=list(environment.npm_packages or []),
        allow_install_scripts=environment.allow_install_scripts,
        files=[EnvironmentFile(**f) for f in environment.files or []],
        helper_files=[
            HelperFileSummary(**h) for h in helper_rules.summary(environment.helper_files or [])
        ],
        daemons=[WorkspaceDaemonDefinition(**d) for d in environment.daemons or []],
        settings=parse_declaration(environment.settings),
        internet_access=environment.internet_access,
        network_allowlist=list(environment.network_allowlist)
        if environment.network_allowlist is not None
        else None,
        exec_tool_enabled=environment.exec_tool_enabled,
        idle_timeout_seconds=environment.idle_timeout_seconds,
        max_lifetime_seconds=environment.max_lifetime_seconds,
        max_instances=environment.max_instances,
        helper_max_count=environment.helper_max_count,
        helper_max_bytes=environment.helper_max_bytes,
        stream_max_fps=environment.stream_max_fps,
        stream_max_frame_bytes=environment.stream_max_frame_bytes,
        tools=[
            EnvironmentToolResponse(
                name=t.name,
                description=t.description,
                input_schema=t.input_schema,
                argv_template=_argv_for_response(t.argv_template),
                timeout_seconds=t.timeout_seconds,
                read_only=t.read_only,
                destructive=t.destructive,
                live_view=t.live_view,
                position=t.position,
            )
            for t in tools
        ],
        manifest_tool_names=[t["name"] for t in manifest_tools(manifest)],
        image_hash=image.image_hash,
        image_status=image.status,
        latest_build=image.latest,
        active_build=image.active_build,
        using_previous_build=image.using_previous_build,
        installed=image.installed,
        definition_fingerprint=health.fingerprint,
        test_status=health.badge,
        latest_test=health.latest,
        running_sessions=running_sessions,
        created_at=environment.created_at,
        updated_at=environment.updated_at,
    )


async def _load_or_404(
    db: AsyncSession, environment_id: UUID
) -> tuple[McpServer, ExecutionEnvironment]:
    environment = await db.get(ExecutionEnvironment, environment_id)
    server = await db.get(McpServer, environment_id) if environment is not None else None
    if environment is None or server is None or server.kind != McpServerKind.ENVIRONMENT:
        raise NotFoundError(_NOT_FOUND)
    return server, environment


async def _full_response(
    db: AsyncSession, server: McpServer, environment: ExecutionEnvironment
) -> ExecutionEnvironmentResponse:
    tools = await _tools_of(db, environment.id)
    images = await image_states(db, [environment])
    health = await health_states(db, [environment], {environment.id: tools})
    live = await environment_sessions.live_counts(db, [environment.id])
    response = _response(
        server,
        environment,
        tools,
        images[environment.id],
        health[environment.id],
        live.get(environment.id, 0),
    )
    provenance = await provenance_for(db, [environment.id])
    response.imported_from = provenance.get(environment.id)
    response.update_available = (await updates_for(db, provenance)).get(environment.id)
    refs = await sandbox_runners.runner_refs(db, [environment.runner_id])
    response.runner_id = environment.runner_id
    response.runner = refs[environment.runner_id]
    response.needs_setup = bool(await definition_settings.needs_setup_ids([environment.id]))
    return response


async def list_execution_environments() -> list[ExecutionEnvironmentResponse]:
    """Every execution environment, by display name."""
    async with session() as db:
        result = await db.execute(
            select(McpServer, ExecutionEnvironment)
            .join(ExecutionEnvironment, ExecutionEnvironment.id == McpServer.id)
            .order_by(func.lower(McpServer.display_name), McpServer.id)
        )
        rows = result.all()
        tools_by_env: dict[UUID, list[EnvironmentTool]] = {env.id: [] for _, env in rows}
        if tools_by_env:
            tool_result = await db.execute(
                select(EnvironmentTool)
                .where(EnvironmentTool.environment_id.in_(list(tools_by_env)))
                .order_by(EnvironmentTool.environment_id, EnvironmentTool.position)
            )
            for tool in tool_result.scalars().all():
                tools_by_env[tool.environment_id].append(tool)
        envs = [env for _, env in rows]
        images = await image_states(db, envs)
        health = await health_states(db, envs, tools_by_env)
        live = await environment_sessions.live_counts(db, tools_by_env)
        provenance = await provenance_for(db, [e.id for e in envs])
        updates = await updates_for(db, provenance)
        responses = [
            _response(
                server,
                env,
                tools_by_env[env.id],
                images[env.id],
                health[env.id],
                live.get(env.id, 0),
            )
            for server, env in rows
        ]
        refs = await sandbox_runners.runner_refs(db, [env.runner_id for env in envs])
        for response, env in zip(responses, envs, strict=True):
            response.imported_from = provenance.get(response.id)
            response.update_available = updates.get(response.id)
            response.runner_id = env.runner_id
            response.runner = refs[env.runner_id]
        waiting = await definition_settings.needs_setup_ids([r.id for r in responses])
        for response in responses:
            response.needs_setup = response.id in waiting
        return responses


async def get_execution_environment(environment_id: UUID) -> ExecutionEnvironmentResponse:
    """One environment. Raises ``NotFoundError`` when there is none with
    this id (including the id of an MCP server of another kind)."""
    async with session() as db:
        server, environment = await _load_or_404(db, environment_id)
        return await _full_response(db, server, environment)


def validate_create(body: ExecutionEnvironmentCreate) -> None:
    """Every rule a create applies before it writes, without writing. Raises
    ``ValidationError`` (422, structured). Preview of a definition runs exactly this."""
    _validate(
        display_name=body.display_name,
        base_image=body.base_image,
        packages=body.packages,
        python_enabled=body.python_enabled,
        node_enabled=body.node_enabled,
        pip_packages=body.pip_packages,
        npm_packages=body.npm_packages,
        files=[f.model_dump() for f in body.files],
        helper_files=[h.model_dump() for h in body.helper_files],
        idle_timeout_seconds=body.idle_timeout_seconds,
        max_lifetime_seconds=body.max_lifetime_seconds,
        max_instances=body.max_instances,
        helper_max_count=body.helper_max_count,
        helper_max_bytes=body.helper_max_bytes,
        stream_max_fps=body.stream_max_fps,
        stream_max_frame_bytes=body.stream_max_frame_bytes,
        tools=body.tools,
        exec_tool_enabled=body.exec_tool_enabled,
        internet_access=body.internet_access,
        network_allowlist=body.network_allowlist,
        settings=dump_declaration(body.settings),
    )


async def create_execution_environment(
    actor: Actor,
    body: ExecutionEnvironmentCreate,
    *,
    provenance: ImportRecord | None = None,
) -> ExecutionEnvironmentResponse:
    """Create the ``mcp_servers`` row, its sidecar and its tools in one
    transaction, and write the audit row. Raises ``ValidationError`` (422,
    structured) on a refused definition, ``ConflictError`` (409) when the
    display name is taken by any tool source. *provenance*: the
    definition this was imported from, recorded in the same transaction."""
    validate_create(body)
    async with session() as db:
        await check_display_name_free(db, body.display_name.strip())
        await sandbox_runners.check_choice(db, body.runner_id)
        # Refuse a size the runner it will run on cannot give.
        await sandbox_sizes.check_environment_size(
            db,
            name=body.display_name.strip(),
            runner_choice=body.runner_id,
            asked=sandbox_sizes.Asked(
                body.cpus, body.memory_mib, body.work_mib, tuple(daemons_json(body.daemons) or ())
            ),
        )
        # Refuse a GPU the runner it will run on does not offer.
        await sandbox_gpus.check_environment_gpu(
            db, runner_choice=body.runner_id, gpu=body.gpu.value
        )

        now = datetime.now(UTC)
        server = McpServer(
            display_name=body.display_name.strip(),
            base_url=None,
            kind=McpServerKind.ENVIRONMENT,
            auth_type=None,
            enabled=body.enabled,
            capability_manifest=None,
            manifest_refreshed_at=now,
        )
        try:
            async with db.begin_nested():
                db.add(server)
                await db.flush()  # the server id is the sidecar's id
        except IntegrityError as e:
            raise_on_display_name_conflict(e)

        environment = ExecutionEnvironment(
            id=server.id,
            runner_id=body.runner_id,
            cpus=body.cpus,
            memory_mib=body.memory_mib,
            work_mib=body.work_mib,
            gpu=body.gpu.value,
            base_image=body.base_image,
            packages=list(body.packages),
            python_enabled=body.python_enabled,
            node_enabled=body.node_enabled,
            pip_packages=list(body.pip_packages),
            npm_packages=list(body.npm_packages),
            allow_install_scripts=body.allow_install_scripts,
            files=[f.model_dump() for f in body.files],
            helper_files=helper_rules.check_helpers([h.model_dump() for h in body.helper_files]),
            daemons=daemons_json(body.daemons),
            settings=dump_declaration(body.settings),
            internet_access=body.internet_access,
            network_allowlist=validate_network_allowlist(
                body.network_allowlist, internet_access=body.internet_access
            ),
            exec_tool_enabled=body.exec_tool_enabled,
            idle_timeout_seconds=body.idle_timeout_seconds,
            max_lifetime_seconds=body.max_lifetime_seconds,
            max_instances=body.max_instances,
            helper_max_count=body.helper_max_count,
            helper_max_bytes=body.helper_max_bytes,
            stream_max_fps=body.stream_max_fps,
            stream_max_frame_bytes=body.stream_max_frame_bytes,
        )
        db.add(environment)
        await db.flush()
        db.add_all(_tool_rows(server.id, body.tools))
        build = await queue_build(db, environment, actor.id)
        build_id = build.id
        if provenance is not None:
            await record_import(
                db, provenance, server_id=server.id, service_revision_id=None, actor_id=actor.id
            )
        await db.commit()
        await db.refresh(server)
        await db.refresh(environment)
        tools = await _tools_of(db, server.id)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.EXECUTION_ENVIRONMENT_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "environment_id": str(server.id),
                **body.model_dump(exclude={"tools", "runner_id", "helper_files", "settings"}),
                **(
                    {"settings": [s["name"] for s in environment.settings]}
                    if environment.settings
                    else {}
                ),
                **(
                    {"helper_files": helper_rules.audit_summary(environment.helper_files)}
                    if environment.helper_files
                    else {}
                ),
                "runner": await sandbox_runners.runner_label(db, body.runner_id),
                "tool_names": [t.name for t in tools],
                **_live_view_audit(tools),
                # The stored (canonical) list, which can differ from the one sent.
                **(
                    {"network_allowlist": list(environment.network_allowlist)}
                    if environment.network_allowlist is not None
                    else {}
                ),
                "build_id": str(build_id),
            },
            tables_written=[*_TABLES, "environment_builds"],
        )
        return await _full_response(db, server, environment)


async def update_execution_environment(
    actor: Actor,
    environment_id: UUID,
    body: ExecutionEnvironmentPatch,
    *,
    provenance: ImportRecord | None = None,
    helper_edit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> ExecutionEnvironmentResponse:
    """Apply the fields *body* carries (``tools`` replaces the whole list),
    after validating the merged definition, and write the audit row.

    *helper_edit*: a change to the helper files made on the list as it is when this update
    reads the record (so two edits of different files never overwrite each other); it takes the
    stored list and returns the new one. It replaces ``body.helper_files``.

    *provenance*: an update from a newer version of the record's
    definition - its ``definition_imports`` row (``action='update'``) is written in
    this very transaction.

    Raises ``NotFoundError`` (404), or ``ValidationError`` (422, structured)
    with nothing written."""
    async with session() as db:
        server, environment = await _load_or_404(db, environment_id)
        if helper_edit is not None:
            # Read under a row lock: the edit applies to the list as it is now.
            await db.refresh(environment, with_for_update=True)
        sent = body.model_dump(exclude_unset=True)
        # A field sent as null means "unchanged" (every field is optional) - except the runner
        # where null is "follow the default runner".
        changes: dict[str, Any] = {
            k: v for k, v in sent.items() if v is not None and k not in _NULLABLE_FIELDS
        }
        if helper_edit is not None:
            changes["helper_files"] = helper_edit([dict(h) for h in environment.helper_files or []])
        if "settings" in changes:
            # Stored canonical (None: none); an empty list removes the declaration.
            changes["settings"] = dump_declaration(parse_declaration(changes["settings"]))
        if "daemons" in changes:
            # Stored in the models' own JSON (None: none), whatever fields the request spelled.
            changes["daemons"] = daemons_json(
                [WorkspaceDaemonDefinition(**d) for d in changes["daemons"]]
            )
        runner_sent = "runner_id" in sent
        # The site list: an explicit null removes it (the whole public web).
        allowlist_sent = "network_allowlist" in sent
        allowlist_before = (
            list(environment.network_allowlist)
            if environment.network_allowlist is not None
            else None
        )
        # The size too: an explicit null clears it (the runner's default).
        size_sent = {k: sent[k] for k in _SIZE_FIELDS if k in sent}

        def effective(field: str, current: Any) -> Any:
            return changes.get(field, current)

        stored_schemas = [t.input_schema for t in await _tools_of(db, environment_id)]
        _validate(
            display_name=effective("display_name", server.display_name),
            base_image=effective("base_image", environment.base_image),
            packages=effective("packages", list(environment.packages or [])),
            python_enabled=effective("python_enabled", environment.python_enabled),
            node_enabled=effective("node_enabled", environment.node_enabled),
            pip_packages=effective("pip_packages", list(environment.pip_packages or [])),
            npm_packages=effective("npm_packages", list(environment.npm_packages or [])),
            files=effective("files", list(environment.files or [])),
            helper_files=effective("helper_files", list(environment.helper_files or [])),
            idle_timeout_seconds=effective(
                "idle_timeout_seconds", environment.idle_timeout_seconds
            ),
            max_lifetime_seconds=effective(
                "max_lifetime_seconds", environment.max_lifetime_seconds
            ),
            max_instances=effective("max_instances", environment.max_instances),
            helper_max_count=effective("helper_max_count", environment.helper_max_count),
            helper_max_bytes=effective("helper_max_bytes", environment.helper_max_bytes),
            stream_max_fps=effective("stream_max_fps", environment.stream_max_fps),
            stream_max_frame_bytes=effective(
                "stream_max_frame_bytes", environment.stream_max_frame_bytes
            ),
            tools=body.tools,
            exec_tool_enabled=effective("exec_tool_enabled", environment.exec_tool_enabled),
            stored_input_schemas=stored_schemas,
            internet_access=effective("internet_access", environment.internet_access),
            network_allowlist=sent["network_allowlist"] if allowlist_sent else allowlist_before,
            settings=effective("settings", environment.settings),
        )
        # The workspace now takes secrets and did not: its live sessions may hold code the model
        # ran in them, so they end and the next one starts clean (after the commit, below).
        takes_after = takes_secrets(
            [t.input_schema for t in body.tools] if body.tools is not None else stored_schemas,
            effective("settings", environment.settings),
        )
        became_secret = not takes_secrets(stored_schemas, environment.settings) and takes_after

        hash_before = definition_image_hash(environment)
        settings_before = list(environment.settings or [])
        helper_files_before = helper_rules.audit_summary(environment.helper_files or [])
        if "helper_files" in changes:
            # Stored in its normal form (sorted by path).
            changes["helper_files"] = helper_rules.check_helpers(changes["helper_files"])
        now = datetime.now(UTC)
        # The runner: the choice changing is audited; the runner it resolves to
        # changing ends the live sessions on the old one and builds the image on the new one.
        moved_to: UUID | None = None
        moved = False
        runner_audit: dict[str, Any] | None = None
        runner_choice = sent["runner_id"] if runner_sent else environment.runner_id
        asked = sandbox_sizes.Asked(
            **{
                f: size_sent[f] if f in size_sent else getattr(environment, f) for f in _SIZE_FIELDS
            },
            daemons=tuple(effective("daemons", environment.daemons) or ()),
        )
        if runner_sent and sent["runner_id"] != environment.runner_id:
            await sandbox_runners.check_choice(db, sent["runner_id"])
        if (
            size_sent
            or "daemons" in changes
            or (runner_sent and sent["runner_id"] != environment.runner_id)
        ):
            # A size above the runner it will run on (a new size, or a move to a runner that
            # cannot give the one it has) is refused, never clamped.
            await sandbox_sizes.check_environment_size(
                db,
                name=changes.get("display_name", server.display_name).strip(),
                runner_choice=runner_choice,
                asked=asked,
            )
        gpu_after = changes.get("gpu", environment.gpu)
        if gpu_after != EnvironmentGpu.NONE and (
            ("gpu" in changes and gpu_after != environment.gpu)
            or (runner_sent and sent["runner_id"] != environment.runner_id)
        ):
            # A GPU the runner it will run on does not offer (a new GPU, or a move to a runner
            # that cannot give the one it asks for) is refused.
            await sandbox_gpus.check_environment_gpu(
                db, runner_choice=runner_choice, gpu=str(gpu_after)
            )
        if runner_sent and sent["runner_id"] != environment.runner_id:
            old_effective = await sandbox_runners.effective_runner_id(db, environment.runner_id)
            new_effective = await sandbox_runners.effective_runner_id(db, sent["runner_id"])
            runner_audit = {
                "from": await sandbox_runners.runner_label(db, old_effective),
                "to": await sandbox_runners.runner_label(db, new_effective),
                "follows_default": sent["runner_id"] is None,
            }
            environment.runner_id = sent["runner_id"]
            moved = old_effective != new_effective
            moved_to = new_effective
        if "display_name" in changes:
            new_display_name = changes["display_name"].strip()
            if new_display_name.lower() != server.display_name.lower():
                await check_display_name_free(db, new_display_name, exclude_id=environment_id)
            server.display_name = new_display_name
            # Flush now so a race-lost rename is a 409 here, not an uncaught
            # IntegrityError from a later autoflushing statement.
            try:
                await db.flush()
            except IntegrityError as e:
                await db.rollback()
                raise_on_display_name_conflict(e)
        if "enabled" in changes:
            server.enabled = changes["enabled"]
        for field, value in size_sent.items():
            setattr(environment, field, value)
        if "gpu" in changes:
            environment.gpu = str(changes["gpu"])
        if allowlist_sent:
            # Stored canonical (validated above with the internet flag it will have).
            environment.network_allowlist = validate_network_allowlist(
                sent["network_allowlist"],
                internet_access=effective("internet_access", environment.internet_access),
            )
        for field in (
            "base_image",
            "packages",
            "python_enabled",
            "node_enabled",
            "pip_packages",
            "npm_packages",
            "allow_install_scripts",
            "files",
            "helper_files",
            "daemons",
            "settings",
            "internet_access",
            "exec_tool_enabled",
            "idle_timeout_seconds",
            "max_lifetime_seconds",
            "max_instances",
            "helper_max_count",
            "helper_max_bytes",
            "stream_max_fps",
            "stream_max_frame_bytes",
        ):
            if field in changes:
                setattr(environment, field, changes[field])

        manifest_changed = "tools" in changes or "exec_tool_enabled" in changes
        live_before: list[str] = []
        if body.tools is not None:
            live_before = [t.name for t in await _tools_of(db, environment_id) if t.live_view]
            await db.execute(
                delete(EnvironmentTool).where(EnvironmentTool.environment_id == environment_id)
            )
            await db.flush()
            db.add_all(_tool_rows(environment_id, body.tools))
        if manifest_changed:
            server.manifest_refreshed_at = now
        server.updated_at = now
        environment.updated_at = now
        if not takes_after:
            # The manifest now offers exec / write_file: a live session may be (or become) one the
            # model runs code in, so it never gets a secret later - same transaction as the save.
            await db.execute(
                update(EnvironmentSession)
                .where(
                    EnvironmentSession.environment_id == environment_id,
                    EnvironmentSession.status != EnvironmentSessionStatus.ENDED.value,
                )
                .values(offered_model_code=True)
            )
        build_id = None
        if definition_image_hash(environment) != hash_before or moved:
            build_id = (await queue_build(db, environment, actor.id)).id
        if moved:
            await environment_builds.supersede_queued_elsewhere(db, environment_id, moved_to)
        if provenance is not None:
            await record_import(
                db,
                provenance,
                server_id=environment_id,
                service_revision_id=None,
                actor_id=actor.id,
            )
        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)

        if manifest_changed and await reclassify_null_skills_for_server(db, environment_id):
            await db.commit()

        await db.refresh(server)
        await db.refresh(environment)
        tools = await _tools_of(db, environment_id)

        payload: dict[str, Any] = {
            "environment_id": str(environment_id),
            **{k: v for k, v in changes.items() if k not in ("tools", "helper_files", "settings")},
            **size_sent,
        }
        if "settings" in changes:
            # Names only: what the definition declares now and did before.
            payload["settings"] = [s["name"] for s in environment.settings or []]
            payload["previous_settings"] = [s["name"] for s in settings_before]
        if "helper_files" in changes:
            # Never the content: each file's path, size, sha256 and executable flag, before and
            # after.
            payload["helper_files"] = helper_rules.audit_summary(environment.helper_files)
            payload["previous_helper_files"] = helper_files_before
        if allowlist_sent and environment.network_allowlist != allowlist_before:
            # Both lists: who limited a workspace to which sites, and what it was before.
            payload["network_allowlist"] = (
                list(environment.network_allowlist)
                if environment.network_allowlist is not None
                else None
            )
            payload["previous_network_allowlist"] = allowlist_before
        if body.tools is not None:
            payload["tool_names"] = [t.name for t in tools]
            live_after = [t.name for t in tools if t.live_view]
            if live_before or live_after:
                # Before and after, so turning the last one off is in the trail too.
                payload["live_view_tools"] = live_after
                payload["previous_live_view_tools"] = live_before
        if build_id is not None:
            payload["build_id"] = str(build_id)
        if changes or size_sent or allowlist_sent or body.tools is not None or runner_audit is None:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.EXECUTION_ENVIRONMENT_UPDATED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload=payload,
                tables_written=[*_TABLES, "environment_builds"] if build_id else _TABLES,
            )
        if runner_audit is not None:
            write_admin_action(
                admin_user_id=actor.id,
                action_type=AdminActionType.ENVIRONMENT_RUNNER_CHANGED,
                status=AdminActionStatus.CONFIRMED,
                confirmed_payload={
                    "environment_id": str(environment_id),
                    "display_name": server.display_name,
                    **runner_audit,
                    **({"build_id": str(build_id)} if build_id is not None else {}),
                },
                tables_written=[*_TABLES, "environment_builds"] if build_id else _TABLES,
            )
        if "settings" in changes:
            # Values are kept by name; one that no longer fits the new declaration falls back to
            # its default (its row deleted, audited, flagged once on the card).
            await definition_settings.reconcile(actor, environment_id)
        response = await _full_response(db, server, environment)
    if became_secret:
        ended = await environment_sessions.end_environment_sessions(
            environment_id,
            EnvironmentSessionEndReason.ADMIN_STOPPED,
            elsewhere_than=None,
            everywhere=True,
        )
        await environment_sessions.remove_sandboxes(
            ended, EnvironmentSessionEndReason.ADMIN_STOPPED
        )
    if moved:
        # After the commit and outside the session: its live sessions on the OLD runner end
        # (best effort, then that runner's sweeps) - those on the runner it runs on now, which a
        # racing start made, stay.
        ended = await environment_sessions.end_environment_sessions(
            environment_id, EnvironmentSessionEndReason.ADMIN_STOPPED, elsewhere_than=moved_to
        )
        await environment_sessions.remove_sandboxes(
            ended, EnvironmentSessionEndReason.ADMIN_STOPPED
        )
    return response


async def delete_execution_environment(actor: Actor, environment_id: UUID) -> None:
    """Delete the environment (its ``mcp_servers`` row; the sidecar, its
    tools, persona attachments and profile entries cascade) and write the
    audit row, then — the delete committed, the session closed — ask the
    runner to remove its images (best effort, ``remove_server_images``).
    Raises ``NotFoundError`` (404), or ``ConflictError`` (409) while a
    non-personal skill declares one of its tools."""
    async with session() as db:
        server, _environment = await _load_or_404(db, environment_id)
        skills_result = await db.execute(
            select(Skill)
            .join(SkillTool, SkillTool.skill_id == Skill.id)
            .where(SkillTool.mcp_server_id == environment_id)
            .distinct()
        )
        await cascade_or_raise_on_personal_skills_for_server(
            db,
            environment_id,
            list(skills_result.scalars().all()),
            message_fn=lambda non_personal: (
                f"{len(non_personal)} skill(s) use this environment "
                f"({', '.join(repr(s.name) for s in non_personal)}); reassign or delete them first"
            ),
        )
        display_name = server.display_name
        # Its sessions cascade away with it; their
        # sandboxes are deleted after the commit, outside the session.
        sandboxes = await environment_sessions.live_sandboxes_for_environment(db, environment_id)
        # The runners holding its images, read before the builds cascade away.
        image_runners = await environment_builds.image_runner_ids(db, environment_id)
        await db.delete(server)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.EXECUTION_ENVIRONMENT_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"environment_id": str(environment_id), "display_name": display_name},
            tables_written=_TABLES,
        )
    # After the commit and outside the session: no transaction is held while
    # the runner works, and its answer can never undo the delete. Sandboxes
    # first: the image removal skips an image a
    # container still uses.
    await environment_sessions.remove_sandboxes(
        sandboxes, EnvironmentSessionEndReason.ENVIRONMENT_DELETED
    )
    await remove_server_images(environment_id, runner_ids=image_runners)


async def remove_server_images(
    environment_id: UUID, *, label: str = "environment", runner_ids: Iterable[UUID | None]
) -> None:
    """Ask the sandbox runners that built the deleted environment's (or, with
    *label* ``"service"``, a service's) images to remove them (an image lives on the runner that
    built it, so *runner_ids* - read BEFORE the delete cascaded its builds away - are each asked, a
    disabled one included). Best effort, each bounded by
    ``ENVIRONMENT_DELETE_IMAGE_CLEANUP_TIMEOUT_SECONDS``: a runner error or a timeout is a WARNING
    and the delete stands — the runner's unused-image prune is the backstop; no runner configured
    is INFO (such a deployment has no images). Never raises."""
    timeout = ENVIRONMENT_DELETE_IMAGE_CLEANUP_TIMEOUT_SECONDS
    backstop = "its images stay until the runner's unused-image prune"
    for runner_id in dict.fromkeys(runner_ids):
        try:
            async with asyncio.timeout(timeout):
                client = await sandbox_runners.client_for_recorded(runner_id, allow_disabled=True)
                result = await client.remove_environment_images(environment_id, timeout=timeout)
        except SandboxRunnerNotConfiguredError:
            # No runner, no images: a deployment without one has nothing to clean.
            logger.info(
                "deleted " + label + " %s: no sandbox runner is configured, so no images to remove",
                environment_id,
            )
        except TimeoutError:
            logger.warning(
                "deleted " + label + " %s: the sandbox runner did not answer within %.0fs, so %s",
                environment_id,
                timeout,
                backstop,
            )
        except SandboxRunnerError as exc:
            logger.warning(
                "deleted " + label + " %s: removing its images failed (%s), so %s",
                environment_id,
                exc,
                backstop,
            )
        except Exception:  # noqa: BLE001 - the delete has committed; nothing here may fail it
            logger.warning(
                "deleted " + label + " %s: removing its images failed unexpectedly, so %s",
                environment_id,
                backstop,
                exc_info=True,
            )
        else:
            logger.info(
                "deleted " + label + " %s: the runner removed %d image(s); %d still in use "
                "(left for the unused-image prune)",
                environment_id,
                result.removed,
                result.in_use,
            )
