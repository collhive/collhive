"""Try it: run one tool of a service version **as the admin**.

It is a real call, exactly as an employee's would be, with the admin as the
employee: ``context.user`` is the admin, the credential or OAuth token is the
admin's OWN per-user one (``resolve_service_identity``, the employee path), and
the service's secrets and settings apply. An admin who has not connected gets the
same requirement an employee gets - ``needs_credential`` (the Connect form) or
``needs_oauth`` (the consent) - instead of a run. It goes through the same
dispatch (``backend.environments.service_dispatch``): the arguments are checked
against the version's stored schema, the version's own container is reserved
(counted by the sandbox ceiling), and the same result document is read.

What is different from an employee's call, and why:

- it runs the version the admin picks - by default the DRAFT (the newest
  succeeded version of the current definition) - not the published one;
- it needs no persona or profile (the admin tries their own service);
- the answer carries the run's ``context.log`` lines, the crash type, message and
  traceback and the stderr tail, which an employee's call never shows;
- no ``service_call`` trace row (it is not in a turn). It is audited as
  ``service_tried`` with the version, hash, tool and outcome - never the
  arguments or the result;
- files: the request may carry files for the arguments'
  ``<attachment:N>`` tokens (sent for this run only, never stored), and the files
  the call sent come back in the response (``files``, with their bytes, for a
  download) instead of going to a chat. The audit row names them by name and size.

Always answers (a failed call is an outcome, not an exception); only a missing
service or version, or oversized arguments, raise.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import time
import uuid
from dataclasses import replace
from typing import Any
from uuid import UUID

from pydantic_ai import ModelRetry

from backend.constants import SERVICE_CALL_FILES_MAX_BYTES, SERVICE_TRY_ARGUMENTS_MAX_BYTES
from backend.conversations.attachments import parse_attachment_token
from backend.db.constants import AdminActionStatus, AdminActionType, McpServerKind
from backend.db.models.configuration import McpServer
from backend.db.models.services import Service
from backend.environments import live_view, service_files
from backend.environments.files import human_size, sanitize_filename
from backend.environments.service_dispatch import (
    CallRecord,
    ServiceCallError,
    dispatch_service_tool,
    prepare_service_call,
)
from backend.environments.sniff import sniff_media_type
from backend.identity.tokens import OAuthTransientError
from backend.oauth.consent import OAuthConsentRequired
from backend.schemas.tool_services import (
    ServiceRefusal,
    ServiceTryCrash,
    ServiceTryLive,
    ServiceTryNeedsCredential,
    ServiceTryRequest,
    ServiceTryResponse,
    ServiceTrySentFile,
)
from backend.services import sandbox_runners as runners
from backend.services import service_revisions
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.mcp_credentials import CredentialRequired, resolve_service_identity
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)

_NOT_FOUND = "Service not found"
# How long past a call's timeout Try it's handle is honoured: the run may wait for its container.
TRY_LIVE_START_MARGIN_SECONDS = 300


def _refusal(code: str, field: str, message: str) -> ValidationError:
    return ValidationError(
        message,
        detail=ServiceRefusal(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def _failed(outcome: str, error: str, **extra: Any) -> ServiceTryResponse:
    return ServiceTryResponse(outcome=outcome, ok=False, error=error, **extra)  # type: ignore[arg-type]


def file_argument_names(arguments: dict[str, Any]) -> list[str]:
    """The arguments that are ``<attachment:N>`` tokens, i.e. name a file."""
    return sorted(service_files.token_arguments(arguments))


def _input_files(body: ServiceTryRequest) -> dict[str, service_files.InputFile]:
    """The request's files by token. ``ValidationError`` (422) for a token that is
    not ``<attachment:N>``, one given twice, data that is not base64, or files over
    the call's read budget."""
    files: dict[str, service_files.InputFile] = {}
    estimated = 0
    total = 0
    for item in body.files:
        if parse_attachment_token(item.token) is None:
            raise _refusal(
                "file_invalid", "files", f"{item.token!r} is not an <attachment:N> token."
            )
        if item.token in files:
            raise _refusal("file_invalid", "files", f"{item.token} is given more than once.")
        # The size is known from the text's length: refuse before decoding anything.
        text = item.data_base64
        padding = len(text) - len(text.rstrip("="))
        estimated += len(text) // 4 * 3 - min(padding, 2)
        if estimated > SERVICE_CALL_FILES_MAX_BYTES:
            raise _refusal(
                "files_too_large",
                "files",
                f"The files are larger than {human_size(SERVICE_CALL_FILES_MAX_BYTES)}, the most a "
                "service tool can read in one call.",
            )
        try:
            data = base64.b64decode(item.data_base64, validate=True)
        except (binascii.Error, ValueError):
            raise _refusal(
                "file_invalid", "files", f"The data of {item.token} is not valid base64."
            ) from None
        total += len(data)
        if total > SERVICE_CALL_FILES_MAX_BYTES:
            raise _refusal(
                "files_too_large",
                "files",
                f"The files are larger than {human_size(SERVICE_CALL_FILES_MAX_BYTES)}, the most a "
                "service tool can read in one call.",
            )
        files[item.token] = service_files.InputFile(
            token=item.token,
            name=sanitize_filename(item.name, fallback="file"),
            media_type=item.content_type or sniff_media_type(data),
            data=data,
        )
    return files


async def mint_live(actor: Actor, service_id: UUID) -> ServiceTryLive:
    """Try it's live view, minted before the run (which blocks until it ends): a call id for the
    run to use and the signed handle that opens its view. The handle names the service, not a
    sandbox (none exists yet): the relay finds the service's live container itself."""
    async with session() as db:
        service = await db.get(Service, service_id)
        server = await db.get(McpServer, service_id) if service is not None else None
        if service is None or server is None or server.kind != McpServerKind.SERVICE:
            raise NotFoundError(_NOT_FOUND)
        timeout = service.call_timeout_seconds
    call_id = str(uuid.uuid4())
    # The run may first wait for its container to start: the handle outlives that too.
    seconds = timeout + TRY_LIVE_START_MARGIN_SECONDS
    handle = live_view.mint_handle(
        live_view.Handle(
            kind="service",
            user_id=actor.id,
            conversation_id=None,
            runner_id=None,
            sandbox_id=str(service_id),
            call_id=call_id,
            expires_at=live_view.handle_expiry(seconds),
        )
    )
    return ServiceTryLive(call_id=call_id, handle=handle, expires_in_seconds=seconds)


async def try_service(
    actor: Actor, service_id: UUID, body: ServiceTryRequest
) -> ServiceTryResponse:
    """Run ``body.tool`` of the chosen version as *actor*. ``NotFoundError``
    (404) for a service or version that does not exist; ``ValidationError`` (422)
    for arguments over ``SERVICE_TRY_ARGUMENTS_MAX_BYTES``."""
    if len(json.dumps(body.arguments, default=str).encode()) > SERVICE_TRY_ARGUMENTS_MAX_BYTES:
        raise _refusal(
            "arguments_too_large",
            "arguments",
            f"The arguments are larger than {SERVICE_TRY_ARGUMENTS_MAX_BYTES // 1024} KiB.",
        )
    given = _input_files(body)
    async with session() as db:
        service = await db.get(Service, service_id)
        server = await db.get(McpServer, service_id) if service is not None else None
        if service is None or server is None or server.kind != McpServerKind.SERVICE:
            raise NotFoundError(_NOT_FOUND)
        rows = await service_revisions.list_revision_rows(db, service_id)
        if body.revision_id is not None:
            chosen = next((r for r in rows if r.id == body.revision_id), None)
            if chosen is None:
                raise NotFoundError("Revision not found")
        else:
            chosen, _fallback = service_revisions.select_draft_revision(
                *service_revisions.current_hashes(service), rows
            )
        identity = None
        needs: ServiceTryResponse | None = None
        problem = await runners.runner_problem(service.runner_id)
        if chosen is not None and chosen.status == "succeeded" and problem is None:
            try:
                identity = await resolve_service_identity(db, actor.id, server)
            except CredentialRequired as exc:
                needs = ServiceTryResponse(
                    outcome="needs_credential",
                    ok=False,
                    error=f"Connect your own credential for «{exc.mcp_server_name}» to try it "
                    "as yourself.",
                    needs_credential=ServiceTryNeedsCredential(
                        server_id=exc.mcp_server_id,
                        server_name=exc.mcp_server_name,
                        credential_scheme=exc.credential_scheme,
                    ),
                )
            except OAuthConsentRequired as exc:
                needs = ServiceTryResponse(
                    outcome="needs_oauth",
                    ok=False,
                    error=(
                        f"Connect your account for «{exc.mcp_server_name}» to try it as yourself."
                    ),
                    needs_oauth=True,
                )
            except OAuthTransientError as exc:
                needs = _failed("failed", f"Your connected account could not be used now: {exc}")
        if chosen is None:
            return _failed(
                "not_runnable",
                "No version has succeeded yet, so there is nothing to run. Save the code and wait "
                "for its tools to be extracted (see Status).",
            )
        meta = {
            "revision_id": chosen.id,
            "revision_number": chosen.number,
            "source_hash": chosen.source_hash,
        }
        if chosen.status != "succeeded":
            return _failed(
                "not_runnable",
                f"Version {chosen.number} has not succeeded ({chosen.status}"
                + (f": {chosen.error}" if chosen.error else "")
                + "), so it cannot run.",
                **meta,
            )
        if problem is not None:
            return _failed("not_runnable", f"{problem} A service cannot run.", **meta)
        if needs is not None:
            needs = needs.model_copy(update=meta)
            return needs
        assert identity is not None

    started = time.monotonic()
    record = CallRecord()
    result: Any = None
    error: str | None = None
    outcome: str
    try:
        prepared = await prepare_service_call(
            service_id, body.tool, body.arguments, revision_id=chosen.id, ignore_enabled=True
        )
        # Only the files the arguments name go in; a token with no file is refused.
        wanted: list[service_files.InputFile] = []
        for name, token in (
            (n, prepared.arguments[n]) for n in service_files.token_arguments(prepared.arguments)
        ):
            if token not in given:
                raise ModelRetry(
                    f"The argument {name!r} is an attachment token ({token}), but no file was "
                    "attached to it. Choose a file for it."
                )
            if all(f.token != token for f in wanted):
                wanted.append(given[token])
        prepared = replace(prepared, files=tuple(wanted))
    except ModelRetry as exc:
        return _failed("refused", str(exc), **meta)
    try:
        result = await dispatch_service_tool(
            prepared,
            identity,
            audit_event_id=None,
            seq_ref=[0],
            record=record,
            deliver_files=False,
            live_call_id=body.live_call_id,
        )
        outcome = "ok"
    except ServiceCallError as exc:
        outcome, error = record.outcome, str(exc)
    except ModelRetry as exc:
        outcome, error = record.outcome, str(exc)
    duration_ms = int((time.monotonic() - started) * 1000)
    if outcome == "ok" and record.outcome != "ok":
        outcome = record.outcome
    if outcome not in _OUTCOMES:
        outcome = "failed"

    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.SERVICE_TRIED,
        status=AdminActionStatus.CONFIRMED,
        confirmed_payload={
            "service_id": str(service_id),
            "revision_id": str(chosen.id),
            "revision_number": chosen.number,
            "source_hash": chosen.source_hash,
            "tool": body.tool,
            "outcome": outcome,
            "duration_ms": duration_ms,
            # Names, sizes and types only - never a file's bytes.
            **({"files_read": record.files_read} if record.files_read else {}),
            **({"files_sent": record.files_sent} if record.files_sent else {}),
            **(
                {"live_view": live_view.trace_counts(record.stream, record.live_frame)}
                if record.stream is not None
                else {}
            ),
        },
        tables_written=None,
    )

    admin = record.admin
    crash = admin.get("crash")
    return ServiceTryResponse(
        outcome=outcome,  # type: ignore[arg-type]
        ok=outcome == "ok",
        result=result if outcome == "ok" else None,
        error=error,
        logs=list(admin.get("logs") or []),
        logs_dropped=int(admin.get("logs_dropped") or 0),
        crash=ServiceTryCrash(**crash) if isinstance(crash, dict) else None,
        stderr_tail=admin.get("stderr_tail"),
        files=[
            ServiceTrySentFile(
                name=f.name,
                size=f.size,
                content_type=f.media_type,
                data_base64=base64.b64encode(f.data).decode("ascii"),
            )
            for f in [
                *(record.sent_files if outcome == "ok" else []),
                # The last frame of the live view comes back like the files the call sent.
                *([record.live_frame] if record.live_frame is not None else []),
            ]
        ],
        duration_ms=duration_ms,
        **meta,
    )


_OUTCOMES = frozenset(
    {
        "ok",
        "tool_error",
        "credential_rejected",
        "crash",
        "result_too_large",
        "timeout",
        "output_limit",
        "sandbox_destroyed",
        "start_failed",
        "busy",
        "refused",
        "files_refused",
        "failed",
    }
)
