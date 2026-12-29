"""Read tools as me.

A stdio MCP service's tools are read when a version is built, by starting the server with
PLACEHOLDER values for the credential and the secrets (``bridge.py list``). A server that
will not start - or will not list - without a real credential fails the version with its
own (scrubbed, clipped) message. This is the way out: the admin presses "Read tools as me"
and the server is started ONCE more with the admin's own credential or OAuth token, resolved
exactly as Try it resolves it (``resolve_service_identity``: no credential connected is a
``needs_credential``, an OAuth account not connected a ``needs_oauth``), and the tools it lists
are validated like an extraction's and stored as that version's. The version becomes
``succeeded``; the draft is then selectable, publishable and tryable as any other.

How it runs: a throwaway SERVICE sandbox of the version's image (the service's own network
allowlist; the call route needs a service sandbox), the launch spec written as
``/work/launch.json`` (templates only), one call to the bridge with ``mode: "list"`` and the
call context on stdin like any call - the credential is in no file, no argv and no row - and
the sandbox deleted whatever happens. Nothing about the credential is stored: the audit row
(``service_tools_read``) names the version and the tools. No transaction is open while the
runner works.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from typing import Any
from uuid import UUID

from backend.constants import (
    ENVIRONMENT_WORK_DIR,
    SERVICE_CALL_MAX_DOCUMENT_BYTES,
    SERVICE_LAUNCH_JSON_FILE,
    SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS,
    SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS,
    SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    McpServerKind,
    ServiceRevisionStatus,
    ServiceRuntime,
)
from backend.db.models.configuration import McpServer
from backend.db.models.services import Service
from backend.environments.service_dispatch import (
    identity_secrets,
    parse_document,
    scrub_text,
)
from backend.environments.service_tools import ToolExtractionError, one_line, validate_tools
from backend.environments.stdio_mcp_spec import launch_json_bytes
from backend.identity.tokens import OAuthTransientError
from backend.oauth.consent import OAuthConsentRequired
from backend.sandbox_runner.client import SandboxRunnerError
from backend.sandbox_runner.schemas import (
    CallRequest,
    EgressRequest,
    ServiceSandbox,
    ServiceStorage,
)
from backend.schemas.tool_services import (
    ServiceReadToolsResponse,
    ServiceRefusal,
    ServiceToolResponse,
    ServiceTryNeedsCredential,
)
from backend.services import (
    definition_settings,
    service_revisions,
    service_secrets,
    service_tool_settings,
)
from backend.services import sandbox_runners as runners
from backend.services import service_containers as containers
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.environment_sessions import install_id, sandbox_label
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.mcp_credentials import CredentialRequired, resolve_service_identity
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

_NOT_FOUND = "Service not found"


def _answer(outcome: str, error: str | None = None, **fields: Any) -> ServiceReadToolsResponse:
    return ServiceReadToolsResponse(outcome=outcome, error=error, **fields)  # type: ignore[arg-type]


def _published_conflict(number: int) -> ConflictError:
    message = (
        f"Version {number} is the one employees call: the tools of a published version change "
        "only through a new version and a publish. Save a change to make a new version, read "
        "its tools, then publish it."
    )
    return ConflictError(
        message,
        detail=ServiceRefusal(
            code="read_tools_published", field=None, message=message
        ).model_dump(),
    )


def _refusal(code: str, message: str) -> ValidationError:
    return ValidationError(
        message,
        detail=ServiceRefusal(code=code, field=None, message=message).model_dump(),  # type: ignore[arg-type]
    )


async def read_tools_as_me(
    actor: Actor, service_id: UUID, revision_id: UUID | None
) -> ServiceReadToolsResponse:
    """Read the tools of *revision_id* (default: the newest version of the service's
    current definition) with *actor*'s own credential and store them. ``NotFoundError``
    (404) for a service or version that does not exist; ``ValidationError`` (422
    ``tools_not_readable``) for a service that is not a stdio MCP service; otherwise it
    always answers (see ``ServiceReadToolsResponse``)."""
    async with session() as db:
        service = await db.get(Service, service_id)
        server = await db.get(McpServer, service_id) if service is not None else None
        if service is None or server is None or server.kind != McpServerKind.SERVICE:
            raise NotFoundError(_NOT_FOUND)
        if service.runtime != ServiceRuntime.STDIO_MCP:
            raise _refusal(
                "tools_not_readable",
                "Only a service that runs an existing MCP server reads its tools from the server.",
            )
        rows = await service_revisions.list_revision_rows(db, service_id)
        if revision_id is not None:
            chosen = next((r for r in rows if r.id == revision_id), None)
            if chosen is None:
                raise NotFoundError("Revision not found")
        else:
            current = service_revisions.current_hashes(service)
            chosen = next(
                (r for r in rows if (r.source_hash, r.image_hash) == current),
                rows[0] if rows else None,
            )
            if chosen is None:
                raise NotFoundError("Revision not found")
        if service.published_revision_id == chosen.id:
            raise _published_conflict(chosen.number)
        meta = {"revision_id": chosen.id, "revision_number": chosen.number}
        if chosen.status not in (ServiceRevisionStatus.FAILED, ServiceRevisionStatus.SUCCEEDED):
            return _answer(
                "not_runnable",
                f"Version {chosen.number} is still being extracted ({chosen.status}): wait for "
                "it to finish.",
                **meta,
            )
        problem = await runners.runner_problem(service.runner_id)
        if problem is not None:
            return _answer("not_runnable", f"{problem} The server cannot be started.", **meta)
        runner_id = await runners.effective_runner_id(db, service.runner_id)
        try:
            identity = await resolve_service_identity(db, actor.id, server)
        except CredentialRequired as exc:
            return _answer(
                "needs_credential",
                f"Connect your own credential for «{exc.mcp_server_name}» to read its tools as "
                "yourself.",
                needs_credential=ServiceTryNeedsCredential(
                    server_id=exc.mcp_server_id,
                    server_name=exc.mcp_server_name,
                    credential_scheme=exc.credential_scheme,
                ),
                **meta,
            )
        except OAuthConsentRequired as exc:
            return _answer(
                "needs_oauth",
                f"Connect your account for «{exc.mcp_server_name}» to read its tools as yourself.",
                **meta,
            )
        except OAuthTransientError as exc:
            return _answer("failed", f"Your connected account could not be used now: {exc}", **meta)
        egress = containers.service_egress(
            service.network_access, list(service.network_allowlist or [])
        )
        memory_mib = service.memory_mib
        call_nproc = service.call_nproc
        storage = containers.service_storage(
            service_id, service.storage_enabled, service.storage_size_mb
        )
        settings = await service_tool_settings.load(db, service_id)

    source = await containers.revision_source(chosen.id)
    definition = await containers.image_definition(service_id, chosen.image_hash)
    if source is None or definition is None:
        return _answer("failed", "The version's code or image is gone.", **meta)
    identity = replace(identity, secrets=await service_secrets.load_values(service_id))
    identity = replace(
        identity,
        settings=(await definition_settings.resolve(service_id, load_secrets=False)).typed,
    )
    secrets = identity_secrets(identity)

    outcome = await _list(
        definition, source, identity, egress, memory_mib, call_nproc, chosen.id, runner_id, storage
    )
    if isinstance(outcome, str):
        return _answer("failed", scrub_text(outcome, secrets), **meta)
    tools = outcome
    stored = await service_revisions.store_read_tools(chosen.id, service_id, tools)
    if stored == "published":  # published while the server was being listed
        raise _published_conflict(chosen.number)
    if stored != "stored":
        return _answer("failed", "The version changed while its tools were being read.", **meta)
    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SERVICE_TOOLS_READ,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "revision_id": str(chosen.id),
            "revision_number": chosen.number,
            "source_hash": chosen.source_hash,
            "tools": [t["name"] for t in tools],
        },
        tables_written=["service_revisions"],
    )
    from backend.environments.service_tool_settings import apply_settings

    return _answer(
        "ok",
        tools=[
            ServiceToolResponse(
                **{k: v for k, v in t.items() if k in ServiceToolResponse.model_fields}
            )
            for t in apply_settings(tools, settings)
        ],
        **meta,
    )


async def _list(
    definition: Any,
    source: str,
    identity: Any,
    egress: EgressRequest | None,
    memory_mib: int,
    call_nproc: int,
    revision_id: UUID,
    runner_id: UUID | None,
    storage: ServiceStorage | None = None,
) -> list[dict[str, Any]] | str:
    """The validated tools the bridge lists with *identity*'s values, or the one-line
    reason it could not (an author-controlled text: the caller scrubs it)."""
    from backend.orchestrator import EnvironmentUnavailableError, start_sandbox

    client = None
    sandbox_id: str | None = None
    try:
        client, sandbox, _image = await start_sandbox(
            definition,
            runner_id=runner_id,
            session_id=sandbox_label(await install_id(), f"readtools-{revision_id}"),
            idle_ttl=SERVICE_TOOL_EXTRACT_SANDBOX_IDLE_TTL_SECONDS,
            max_lifetime=SERVICE_TOOL_EXTRACT_SANDBOX_MAX_LIFETIME_SECONDS,
            internet_access=egress is not None,
            build_inline=False,
            egress=egress,
            service=ServiceSandbox(
                max_concurrent_calls=1,
                memory_mib=memory_mib,
                call_nproc=call_nproc,
                storage=storage,
            ),
        )
        sandbox_id = sandbox.sandbox_id
        await client.write_file(
            sandbox_id,
            f"{ENVIRONMENT_WORK_DIR}/{SERVICE_LAUNCH_JSON_FILE}",
            launch_json_bytes(source),
        )
        response = await client.call(
            sandbox_id,
            CallRequest(
                payload={
                    "tool": "",
                    "args": {},
                    "mode": "list",
                    "context": identity.payload_context(str(uuid.uuid4())),
                    "limits": {"max_document_bytes": SERVICE_CALL_MAX_DOCUMENT_BYTES},
                },
                timeout_seconds=SERVICE_TOOL_EXTRACT_TIMEOUT_SECONDS,
                runtime="stdio_mcp",
            ),
        )
    except (EnvironmentUnavailableError, SandboxRunnerError) as exc:
        return one_line(f"The server could not be started: {exc}")
    except Exception:  # noqa: BLE001 - an answer, never a 500 holding a credential's traceback
        logger.exception("reading the tools of revision %s failed unexpectedly", revision_id)
        return "An unexpected error occurred while reading the tools."
    finally:
        if sandbox_id is not None and client is not None:
            try:
                await client.remove_sandbox(sandbox_id)
            except Exception:  # noqa: BLE001 - the runner's lease sweep is the backstop
                logger.warning(
                    "could not delete the read-tools sandbox %s", sandbox_id[:12], exc_info=True
                )

    if response.outcome != "completed":
        return f"The server did not answer in time ({response.outcome})."
    document = parse_document(response.stdout)
    if document is None:
        return "The bridge wrote no result document."
    if document["ok"] is not True:
        message = document.get("message")
        return one_line(
            message
            if isinstance(message, str) and message
            else "The server could not list its tools."
        )
    listing = document.get("result")
    try:
        if not isinstance(listing, dict):
            raise ToolExtractionError("The tool listing is not a JSON document.")
        return validate_tools(listing.get("tools"), mcp=True)
    except ToolExtractionError as exc:
        return str(exc)
