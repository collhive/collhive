"""Service layer for the admin API Wrappers domain (read slice;
write/test/discovery slices moved here).

Mirrors ``backend/services/mcp_servers.py``'s convention: service functions
are HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/api_wrappers.py``) or
an Admin Control MCP tool (``backend/admin_agent/tools/api_wrappers.py``).

The Admin Control tool surface remains **read-only**
(``list_wrappers``/``get_wrapper`` — scope note: the wrapper
*builder* is a rich UI flow, deliberately not exposed as a tool). The builder's DB logic moved here
    as well (``create_wrapper`` /
``update_wrapper`` / ``delete_wrapper`` / ``test_wrapper_operation`` and the
two AI-discovery draft functions) so the router holds no queries — moving
the code does NOT widen the tool surface; no tool calls the write slice.

The AI-discovery functions preserve the admin-AI telemetry contract from
2026-06-10: each mints an ``audit_event_id`` + usage accumulator, threads
them into the LLM call, and writes a ``WRAPPER_DISCOVERY_DRAFTED`` /
``SKILL_DRAFTED``-style admin-action row carrying the aggregated
``token_usage``.

``build_wrapper_response``/``_get_staleness_days``/
``_get_latest_tests_for_wrapper``/``_get_test_summaries_for_wrappers`` were
moved verbatim (behavior-preserving) out of the router in the read
slice; the write functions now call ``build_wrapper_response`` here rather
than importing it back into the router.

Secret-safety: neither ``list_wrappers`` nor ``get_wrapper`` (nor any helper
here) ever decrypts or returns credential material. ``token_injection`` is
injection *config*, not a raw token (see ``backend/schemas/api_wrappers.py``
docstring); the actual OAuth token lives encrypted in ``oauth_tokens`` and is
resolved only at dispatch time (``backend.identity.tokens``), which this
module never touches.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.admin_agent.wrapper_discovery import (
    DiscoveredOperation,
    DiscoveryResult,
    discover_from_cli_help,
    discover_from_url,
    discover_single_operation,
)
from backend.agents.llm import _aggregate_usage
from backend.api_wrappers.cli_transport import WrapperDispatchError, validate_binary_path
from backend.api_wrappers.credential_place import (
    NO_CREDENTIAL_PLACE_CODE,
    NO_CREDENTIAL_PLACE_FIELD,
    credential_place_problem,
)
from backend.api_wrappers.operations import operations_to_capability_manifest
from backend.api_wrappers.runtime import (
    DispatchResult,
    dispatch_operation,
    key_place_refusal,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    McpAuthType,
    McpCredentialScope,
    McpServerKind,
    WrapperTransport,
)
from backend.db.models.api_wrappers import ApiWrapper, ApiWrapperOperationTest
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.tenant import TenantConfig
from backend.identity.tokens import get_or_refresh_token
from backend.schemas.api_wrappers import (
    LatestTestResult,
    TestRunResponse,
    TestSummary,
    WrapperCreate,
    WrapperPatch,
    WrapperResponse,
)
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import encrypt_value
from backend.services.errors import NotFoundError, PreconditionFailedError, ValidationError
from backend.services.mcp_credentials import (
    CredentialRequired,
    resolve_wrapper_key,
    wrapper_needs_key,
)
from backend.services.tool_source_names import (
    check_display_name_free,
    raise_on_display_name_conflict,
)
from backend.telemetry.writer import write_admin_action

_DEFAULT_STALENESS_DAYS = 14

_TEST_MAX_RESPONSE_BYTES = 4096
_TEST_PRUNE_KEEP = 10


def build_wrapper_response(
    wrapper: ApiWrapper,
    server: McpServer,
    *,
    latest_test_results: dict[str, LatestTestResult] | None = None,
    test_summary: TestSummary | None = None,
) -> WrapperResponse:
    return WrapperResponse(
        id=wrapper.id,
        mcp_server_id=wrapper.mcp_server_id,
        display_name=server.display_name,
        transport=wrapper.transport,
        base_config=wrapper.base_config,
        token_injection=wrapper.token_injection,
        auth_type=server.auth_type,
        credential_scope=server.credential_scope,
        has_static_api_key=server.has_static_api_key,
        needs_key=wrapper_needs_key(server),
        operations=wrapper.operations or [],
        cli_extra_env=wrapper.cli_extra_env or {},
        enabled=server.enabled,
        created_at=wrapper.created_at,
        updated_at=wrapper.updated_at,
        latest_test_results=latest_test_results,
        test_summary=test_summary,
    )


async def _get_staleness_days(db: AsyncSession) -> int:
    row = await db.execute(select(TenantConfig))
    config = row.scalar_one_or_none()
    if config is None:
        return _DEFAULT_STALENESS_DAYS
    return config.test_staleness_days or _DEFAULT_STALENESS_DAYS


async def _get_latest_tests_for_wrapper(
    db: AsyncSession,
    wrapper_id: UUID,
    staleness_days: int,
) -> dict[str, LatestTestResult]:
    """Return a dict of op_name → LatestTestResult for the given wrapper."""
    subq = (
        select(
            ApiWrapperOperationTest.operation_name,
            func.max(ApiWrapperOperationTest.tested_at).label("max_tested_at"),
        )
        .where(ApiWrapperOperationTest.wrapper_id == wrapper_id)
        .group_by(ApiWrapperOperationTest.operation_name)
        .subquery()
    )
    rows_result = await db.execute(
        select(ApiWrapperOperationTest)
        .join(
            subq,
            and_(
                ApiWrapperOperationTest.operation_name == subq.c.operation_name,
                ApiWrapperOperationTest.tested_at == subq.c.max_tested_at,
            ),
        )
        .where(ApiWrapperOperationTest.wrapper_id == wrapper_id)
    )
    stale_cutoff = datetime.now(UTC) - timedelta(days=staleness_days)
    out: dict[str, LatestTestResult] = {}
    for row in rows_result.scalars().all():
        tested_at = row.tested_at
        if tested_at.tzinfo is None:
            tested_at = tested_at.replace(tzinfo=UTC)
        out[row.operation_name] = LatestTestResult(
            status=row.status,
            tested_at=tested_at,
            latency_ms=row.latency_ms,
            is_stale=tested_at < stale_cutoff,
            error_message=row.error_message,
        )
    return out


async def _get_test_summaries_for_wrappers(
    db: AsyncSession,
    wrappers: list[ApiWrapper],
    staleness_days: int,
) -> dict[UUID, TestSummary]:
    """Return test_summary per wrapper_id using one query."""
    if not wrappers:
        return {}

    wrapper_ids = [w.id for w in wrappers]
    op_counts: dict[UUID, int] = {w.id: len(w.operations or []) for w in wrappers}

    # Latest test per (wrapper_id, operation_name)
    subq = (
        select(
            ApiWrapperOperationTest.wrapper_id,
            ApiWrapperOperationTest.operation_name,
            func.max(ApiWrapperOperationTest.tested_at).label("max_tested_at"),
        )
        .where(ApiWrapperOperationTest.wrapper_id.in_(wrapper_ids))
        .group_by(
            ApiWrapperOperationTest.wrapper_id,
            ApiWrapperOperationTest.operation_name,
        )
        .subquery()
    )
    rows_result = await db.execute(
        select(ApiWrapperOperationTest)
        .join(
            subq,
            and_(
                ApiWrapperOperationTest.wrapper_id == subq.c.wrapper_id,
                ApiWrapperOperationTest.operation_name == subq.c.operation_name,
                ApiWrapperOperationTest.tested_at == subq.c.max_tested_at,
            ),
        )
        .where(ApiWrapperOperationTest.wrapper_id.in_(wrapper_ids))
    )

    stale_cutoff = datetime.now(UTC) - timedelta(days=staleness_days)

    # Group by wrapper_id
    tested: dict[UUID, list[ApiWrapperOperationTest]] = {}
    for row in rows_result.scalars().all():
        tested.setdefault(row.wrapper_id, []).append(row)

    summaries: dict[UUID, TestSummary] = {}
    for w in wrappers:
        total = op_counts[w.id]
        rows = tested.get(w.id, [])
        green = red = stale = 0
        for r in rows:
            ta = r.tested_at
            if ta.tzinfo is None:
                ta = ta.replace(tzinfo=UTC)
            is_stale = ta < stale_cutoff
            if is_stale:
                stale += 1
            elif r.status == "success":
                green += 1
            else:
                red += 1
        summaries[w.id] = TestSummary(
            total_operations=total,
            green=green,
            red=red,
            stale=stale,
            untested=total - len(rows),
        )
    return summaries


async def list_wrappers() -> list[WrapperResponse]:
    """List every API wrapper, each carrying its per-wrapper test_summary."""
    async with session() as db:
        result = await db.execute(select(ApiWrapper))
        wrappers = result.scalars().all()
        staleness_days = await _get_staleness_days(db)
        summaries = await _get_test_summaries_for_wrappers(db, list(wrappers), staleness_days)

        out: list[WrapperResponse] = []
        for w in wrappers:
            server = await db.get(McpServer, w.mcp_server_id)
            if server is not None:
                out.append(build_wrapper_response(w, server, test_summary=summaries.get(w.id)))
        return out


async def get_wrapper(wrapper_id: UUID) -> WrapperResponse:
    """Return a single API wrapper by id, with its per-operation latest test results.

    Raises ``NotFoundError`` if the wrapper (or its linked ``mcp_servers``
    row) doesn't exist.
    """
    async with session() as db:
        wrapper = await db.get(ApiWrapper, wrapper_id)
        if wrapper is None:
            raise NotFoundError("Wrapper not found")
        server = await db.get(McpServer, wrapper.mcp_server_id)
        if server is None:
            raise NotFoundError("Linked server not found")
        staleness_days = await _get_staleness_days(db)
        latest = await _get_latest_tests_for_wrapper(db, wrapper_id, staleness_days)
        return build_wrapper_response(wrapper, server, latest_test_results=latest)


# ---------------------------------------------------------------------------
# Write slice — moved verbatim out of the router
# ---------------------------------------------------------------------------


def _check_cli_binary(transport: str, base_config: dict[str, Any]) -> None:
    """Validate the binary path for CLI wrappers. Raises ``ValidationError`` (422) on failure."""
    if transport != WrapperTransport.CLI_SUBPROCESS:
        return
    binary = base_config.get("binary_path", "")
    try:
        validate_binary_path(binary)
    except WrapperDispatchError as exc:
        raise ValidationError(str(exc)) from exc


def _base_url_for(transport: str, base_config: dict) -> str:
    if transport == WrapperTransport.HTTP:
        return base_config.get("base_url", "")
    return f"cli://{base_config.get('binary_path', 'local')}"


PER_USER_KEY_REFUSED = "a per-employee key has no shared key; each employee enters their own"
KEY_NEEDS_KEY_AUTH = "an API key is only used with API key authentication"


def _refuse(message: str, *, field: str, code: str) -> ValidationError:
    """A 422 whose body names what is wrong: ``{code, field, message}``."""
    return ValidationError(
        message, status_code=422, detail={"code": code, "field": field, "message": message}
    )


def _check_key_settings(
    *,
    auth_type: str | None,
    credential_scope: str,
    transport: str,
    token_injection: dict[str, Any] | None,
    static_api_key: str | None,
) -> str:
    """Validate the wrapper's key settings as they WILL be saved; return the scope to store.

    Refused (422, ``{code, field, message}``, nothing written): key auth whose token
    template has no place for a credential; a shared key sent with per-employee scope; a
    key sent with any other auth type. Any other auth type stores the column default scope.
    """
    if auth_type != McpAuthType.STATIC_API_KEY:
        if static_api_key:
            raise _refuse(KEY_NEEDS_KEY_AUTH, field="static_api_key", code="wrapper_key_unused")
        return McpCredentialScope.SHARED
    problem = credential_place_problem(transport, token_injection)
    if problem is not None:
        raise _refuse(problem, field=NO_CREDENTIAL_PLACE_FIELD, code=NO_CREDENTIAL_PLACE_CODE)
    if static_api_key and credential_scope == McpCredentialScope.PER_USER:
        raise _refuse(PER_USER_KEY_REFUSED, field="static_api_key", code="wrapper_key_per_user")
    return credential_scope


async def _write_key(db: AsyncSession, server: McpServer, static_api_key: str | None) -> None:
    """Store a typed shared key encrypted; a per-employee wrapper holds no shared key."""
    if server.auth_type != McpAuthType.STATIC_API_KEY or (
        server.credential_scope == McpCredentialScope.PER_USER
    ):
        server.static_api_key = None
    elif static_api_key:
        server.static_api_key = await encrypt_value(db, static_api_key)


async def create_wrapper(actor: Actor, body: WrapperCreate) -> WrapperResponse:
    """Create an API wrapper (and its linked ``mcp_servers`` row) and write its audit row.

    Raises ``ValidationError`` (HTTP 422) on an invalid transport or a bad
    CLI binary path.
    """
    if body.transport not in (WrapperTransport.HTTP, WrapperTransport.CLI_SUBPROCESS):
        raise ValidationError(
            f"transport must be 'http' or 'cli_subprocess', got {body.transport!r}"
        )

    _check_cli_binary(body.transport, body.base_config)
    base_url = _base_url_for(body.transport, body.base_config)

    display_name = body.display_name.strip()
    if not display_name:
        raise ValidationError("display_name must not be blank")
    credential_scope = _check_key_settings(
        auth_type=body.auth_type,
        credential_scope=body.credential_scope,
        transport=body.transport,
        token_injection=body.token_injection,
        static_api_key=body.static_api_key,
    )

    async with session() as db:
        await check_display_name_free(db, display_name)
        server = McpServer(
            display_name=display_name,
            base_url=base_url,
            auth_type=body.auth_type,
            credential_scope=credential_scope,
            kind=McpServerKind.WRAPPER,
            enabled=body.enabled,
            capability_manifest=(
                operations_to_capability_manifest(body.operations) if body.operations else None
            ),
        )
        await _write_key(db, server, body.static_api_key)
        try:
            async with db.begin_nested():
                db.add(server)
                await db.flush()  # get server.id
        except IntegrityError as e:
            raise_on_display_name_conflict(e)

        wrapper = ApiWrapper(
            mcp_server_id=server.id,
            transport=body.transport,
            base_config=body.base_config,
            token_injection=body.token_injection,
            operations=body.operations,
            cli_extra_env=body.cli_extra_env,
        )
        db.add(wrapper)
        await db.commit()
        await db.refresh(server)
        await db.refresh(wrapper)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.WRAPPER_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "wrapper_id": str(wrapper.id),
                "mcp_server_id": str(server.id),
                "display_name": display_name,
                "transport": body.transport,
            },
            tables_written=["mcp_servers", "api_wrappers"],
        )

        return build_wrapper_response(wrapper, server)


async def update_wrapper(actor: Actor, wrapper_id: UUID, body: WrapperPatch) -> WrapperResponse:
    """Partially update an API wrapper (and its linked server) and write its audit row.

    Raises ``NotFoundError`` (HTTP 404) if the wrapper or its linked server
    doesn't exist; ``ValidationError`` (HTTP 422) on an invalid transport or
    a bad CLI binary path.
    """
    async with session() as db:
        wrapper = await db.get(ApiWrapper, wrapper_id)
        if wrapper is None:
            raise NotFoundError("Wrapper not found")
        server = await db.get(McpServer, wrapper.mcp_server_id)
        if server is None:
            raise NotFoundError("Linked server not found")

        now = datetime.now(UTC)

        # The key settings the wrapper WILL have, checked before anything is written.
        new_auth_type = body.auth_type if body.auth_type is not None else server.auth_type
        new_scope = _check_key_settings(
            auth_type=new_auth_type,
            credential_scope=(
                body.credential_scope
                if body.credential_scope is not None
                else server.credential_scope
            ),
            transport=body.transport if body.transport is not None else wrapper.transport,
            token_injection=(
                body.token_injection
                if body.token_injection is not None
                else wrapper.token_injection
            ),
            static_api_key=body.static_api_key,
        )
        # A credential stored for one kind of auth or scope is never read as another:
        # employees' OAuth tokens and personal keys share one table.
        if new_auth_type != server.auth_type or new_scope != server.credential_scope:
            await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == server.id))

        if body.display_name is not None:
            new_display_name = body.display_name.strip()
            if not new_display_name:
                raise ValidationError("display_name must not be blank")
            if new_display_name.lower() != server.display_name.lower():
                await check_display_name_free(db, new_display_name, exclude_id=server.id)
            server.display_name = new_display_name
        if body.auth_type is not None:
            server.auth_type = body.auth_type
        server.credential_scope = new_scope
        await _write_key(db, server, body.static_api_key)
        if body.enabled is not None:
            server.enabled = body.enabled
        server.updated_at = now

        if body.transport is not None:
            if body.transport not in (WrapperTransport.HTTP, WrapperTransport.CLI_SUBPROCESS):
                raise ValidationError(f"Invalid transport: {body.transport!r}")
            wrapper.transport = body.transport

        if body.base_config is not None:
            _check_cli_binary(wrapper.transport, body.base_config)
            wrapper.base_config = body.base_config
            server.base_url = _base_url_for(wrapper.transport, body.base_config)

        if body.token_injection is not None:
            wrapper.token_injection = body.token_injection

        if body.operations is not None:
            wrapper.operations = body.operations
            server.capability_manifest = operations_to_capability_manifest(body.operations)
            server.manifest_refreshed_at = now

        if body.cli_extra_env is not None:
            wrapper.cli_extra_env = body.cli_extra_env

        wrapper.updated_at = now

        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)
        await db.refresh(server)
        await db.refresh(wrapper)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.WRAPPER_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"wrapper_id": str(wrapper_id)},
            tables_written=["mcp_servers", "api_wrappers"],
        )

        return build_wrapper_response(wrapper, server)


async def delete_wrapper(actor: Actor, wrapper_id: UUID) -> None:
    """Delete an API wrapper (via its linked server's cascade) and write its audit row.

    Raises ``NotFoundError`` (HTTP 404) when the wrapper does not exist.
    Raises ``ConflictError`` (HTTP 409) if any NON-personal skill still
    declares a tool on the wrapper's linked server — mirrors
    ``backend.services.mcp_servers.delete_mcp_server`` exactly:
    ``skill_tools.mcp_server_id`` is ``ON DELETE RESTRICT``, so without this
    guard a shared skill turned the delete into a raw
    ``ForeignKeyViolationError`` 500, and a personal skill violated the
    invariant that a personal skill never blocks a delete. A PERSONAL skill
    never blocks this delete and is never named in the 409: it loses only
    its ``skill_tools`` rows on this server and survives, tool-less if this
    was its only server (see
    ``backend.services._personal_skills_cascade.
    cascade_or_raise_on_personal_skills_for_server``).
    """
    async with session() as db:
        wrapper = await db.get(ApiWrapper, wrapper_id)
        if wrapper is None:
            raise NotFoundError("Wrapper not found")

        server_id = wrapper.mcp_server_id
        server = await db.get(McpServer, server_id)
        if server is not None:
            skills_result = await db.execute(
                select(Skill)
                .join(SkillTool, SkillTool.skill_id == Skill.id)
                .where(SkillTool.mcp_server_id == server_id)
                .distinct()
            )
            blocking_skills = list(skills_result.scalars().all())
            await cascade_or_raise_on_personal_skills_for_server(
                db,
                server_id,
                blocking_skills,
                message_fn=lambda non_personal: (
                    f"{len(non_personal)} skill(s) use this server "
                    f"({', '.join(repr(s.name) for s in non_personal)}); "
                    "reassign or delete them first"
                ),
            )
            await db.delete(server)  # cascades to api_wrappers via FK ON DELETE CASCADE
        else:
            await db.delete(wrapper)

        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.WRAPPER_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "deleted_wrapper_id": str(wrapper_id),
                "deleted_server_id": str(server_id),
            },
            tables_written=["mcp_servers", "api_wrappers"],
        )


# ---------------------------------------------------------------------------
# Per-operation test runner — moved verbatim out of the router
# ---------------------------------------------------------------------------


def _truncate_response(response: Any) -> tuple[str, bool]:
    """Return (preview, truncated)."""
    try:
        s = json.dumps(response)
    except (TypeError, ValueError):
        s = str(response)
    if len(s.encode()) <= _TEST_MAX_RESPONSE_BYTES:
        return s, False
    return s[:_TEST_MAX_RESPONSE_BYTES], True


async def _prune_old_test_results(db: AsyncSession, wrapper_id: UUID, operation_name: str) -> None:
    """Keep at most _TEST_PRUNE_KEEP most recent rows per (wrapper_id, operation_name)."""
    keep_ids_subq = (
        select(ApiWrapperOperationTest.id)
        .where(
            ApiWrapperOperationTest.wrapper_id == wrapper_id,
            ApiWrapperOperationTest.operation_name == operation_name,
        )
        .order_by(ApiWrapperOperationTest.tested_at.desc())
        .limit(_TEST_PRUNE_KEEP)
        .scalar_subquery()
    )
    await db.execute(
        delete(ApiWrapperOperationTest).where(
            ApiWrapperOperationTest.wrapper_id == wrapper_id,
            ApiWrapperOperationTest.operation_name == operation_name,
            ApiWrapperOperationTest.id.not_in(keep_ids_subq),
        )
    )


async def test_wrapper_operation(
    actor: Actor,
    wrapper_id: UUID,
    op_name: str,
    arguments: dict[str, Any],
) -> TestRunResponse:
    """Dispatch a single operation via the real wrapper runtime and record the result.

    Uses the acting admin's OAuth token (if the wrapper requires OAuth) or its API key
    (the shared key, or the admin's own under per-employee keys).

    Raises ``NotFoundError`` (HTTP 404) when the wrapper, its linked server,
    or the named operation doesn't exist; ``PreconditionFailedError``
    (HTTP 412, structured ``detail``) when the admin is not connected to the
    wrapper.
    """
    async with session() as db:
        wrapper = await db.get(ApiWrapper, wrapper_id)
        if wrapper is None:
            raise NotFoundError("Wrapper not found")
        server = await db.get(McpServer, wrapper.mcp_server_id)
        if server is None:
            raise NotFoundError("Linked server not found")

        op_dict = next((o for o in (wrapper.operations or []) if o.get("name") == op_name), None)
        if op_dict is None:
            raise NotFoundError(f"Operation {op_name!r} not found in wrapper")

        # Resolve admin's token if wrapper requires OAuth.
        access_token: str | None = None
        if server.auth_type == "oauth":
            token, _tok_status = await get_or_refresh_token(db, actor.id, wrapper.mcp_server_id)
            if token is None:
                raise PreconditionFailedError(
                    "Not connected to this wrapper",
                    detail={
                        "error": "not_connected",
                        "wrapper_name": server.display_name,
                    },
                )
            access_token = token
        elif server.auth_type == McpAuthType.STATIC_API_KEY:
            # The same key a real call sends: the shared key, or the acting admin's own.
            refusal = key_place_refusal(wrapper, server)
            if refusal is not None:
                raise PreconditionFailedError(
                    refusal,
                    detail={
                        "error": "key_no_place",
                        "wrapper_name": server.display_name,
                        "message": refusal,
                    },
                )
            try:
                access_token = await resolve_wrapper_key(db, actor.id, server)
            except CredentialRequired:
                raise PreconditionFailedError(
                    "No API key stored for you on this wrapper",
                    detail={"error": "needs_key", "wrapper_name": server.display_name},
                ) from None
            if access_token is None:
                raise PreconditionFailedError(
                    "This wrapper has no API key yet",
                    detail={"error": "needs_key", "wrapper_name": server.display_name},
                )

        dispatch_result: DispatchResult = await dispatch_operation(
            wrapper, op_dict, arguments, access_token
        )

        preview: str | None = None
        truncated = False
        if dispatch_result.success and dispatch_result.response is not None:
            preview, truncated = _truncate_response(dispatch_result.response)

        test_row = ApiWrapperOperationTest(
            wrapper_id=wrapper.id,
            operation_name=op_name,
            tested_by_user_id=actor.id,
            status="success" if dispatch_result.success else "failed",
            latency_ms=dispatch_result.latency_ms,
            response_summary={"preview": preview, "truncated": truncated} if preview else None,
            error_message=dispatch_result.error_message,
        )
        db.add(test_row)
        await db.flush()
        await _prune_old_test_results(db, wrapper.id, op_name)
        await db.commit()
        await db.refresh(test_row)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.WRAPPER_OPERATION_TESTED,
            status=(
                AdminActionStatus.CONFIRMED if dispatch_result.success else AdminActionStatus.FAILED
            ),
            confirmed_payload={
                "wrapper_id": str(wrapper_id),
                "operation_name": op_name,
                "test_status": "success" if dispatch_result.success else "failed",
                "latency_ms": dispatch_result.latency_ms,
            },
            tables_written=["api_wrapper_operation_tests"],
        )

        tested_at = test_row.tested_at
        if tested_at.tzinfo is None:
            tested_at = tested_at.replace(tzinfo=UTC)

        return TestRunResponse(
            status="success" if dispatch_result.success else "failed",
            latency_ms=dispatch_result.latency_ms,
            response_preview=preview,
            truncated=truncated,
            error_message=dispatch_result.error_message,
            tested_at=tested_at,
        )


# ---------------------------------------------------------------------------
# AI-assisted discovery drafts — moved verbatim out of the router
# ---------------------------------------------------------------------------


async def discover_wrapper_operations(
    actor: Actor,
    *,
    transport: str,
    source_type: str,
    url: str | None = None,
    cli_help_output: str | None = None,
    follow_links: bool = True,
) -> DiscoveryResult:
    """Run AI-assisted operation discovery from a docs URL or CLI help output.

    Returns a list of discovered operations WITHOUT saving. The admin reviews
    and applies them via the normal create/update endpoints. Threads an
    ``audit_event_id`` + usage accumulator into the LLM call and writes a
    ``WRAPPER_DISCOVERY_DRAFTED`` admin-action row carrying the aggregated
    ``token_usage`` and a ``prefill_api_operations`` agent action.

    Raises ``ValidationError`` (HTTP 422) on a bad request shape (missing/
    invalid url, invalid transport, missing cli_help_output, unknown
    source_type) or when the discovery run itself fails (e.g. the admin
    agent model is not configured).
    """
    audit_event_id = uuid4()
    seq = [0]
    usage_acc: list[dict] = []

    async with session() as db:
        if source_type == "url":
            if not url or not url.startswith(("http://", "https://")):
                raise ValidationError("source_type 'url' requires a valid http(s) URL")
            if transport not in (WrapperTransport.HTTP, WrapperTransport.CLI_SUBPROCESS):
                raise ValidationError(
                    f"transport must be 'http' or 'cli_subprocess', got {transport!r}"
                )
            try:
                result = await discover_from_url(
                    url,
                    transport,
                    follow_links,
                    db,
                    audit_event_id=audit_event_id,
                    seq=seq,
                    usage_out=usage_acc,
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        elif source_type == "cli_help":
            if not cli_help_output:
                raise ValidationError("source_type 'cli_help' requires cli_help_output")
            try:
                result = await discover_from_cli_help(
                    cli_help_output,
                    db,
                    audit_event_id=audit_event_id,
                    seq=seq,
                    usage_out=usage_acc,
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        else:
            raise ValidationError(f"source_type must be 'url' or 'cli_help', got {source_type!r}")

    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.WRAPPER_DISCOVERY_DRAFTED,
        status=AdminActionStatus.DRAFTED,
        draft_payload={
            "source_type": source_type,
            "url": url,
            "transport": transport,
            "operation_count": len(result.operations),
            "audit_event_id": str(audit_event_id),
            "token_usage": _aggregate_usage(usage_acc),
        },
        agent_actions=[
            {
                "action_type": "prefill_api_operations",
                "operations": [op.model_dump() for op in result.operations],
            }
        ],
    )

    return result


async def discover_wrapper_single_operation(
    actor: Actor,
    *,
    operation_name: str,
    base_url: str,
    transport: str,
    api_name: str | None = None,
    hint: str | None = None,
    url: str | None = None,
) -> DiscoveredOperation:
    """Use the admin agent model to produce a single complete operation definition.

    Standalone — not tied to a saved wrapper id, so it works in both create
    and edit mode. Threads an ``audit_event_id`` + usage accumulator into the
    LLM call and writes a ``WRAPPER_DISCOVERY_DRAFTED`` admin-action row
    carrying the aggregated ``token_usage``.

    Raises ``ValidationError`` (HTTP 400) when the admin agent model is not
    configured in system_config.
    """
    audit_event_id = uuid4()
    seq = [0]
    usage_acc: list[dict] = []

    async with session() as db:
        try:
            op = await discover_single_operation(
                operation_name=operation_name,
                base_url=base_url,
                transport=transport,
                api_name=api_name,
                hint=hint,
                url=url,
                db=db,
                audit_event_id=audit_event_id,
                seq=seq,
                usage_out=usage_acc,
            )
        except ValueError as exc:
            raise ValidationError(str(exc), status_code=400) from exc

    write_admin_action(
        admin_user_id=actor.id,
        action_type=AdminActionType.WRAPPER_DISCOVERY_DRAFTED,
        status=AdminActionStatus.DRAFTED,
        draft_payload={
            "operation_name": operation_name,
            "base_url": base_url,
            "transport": transport,
            "url": url,
            "audit_event_id": str(audit_event_id),
            "token_usage": _aggregate_usage(usage_acc),
        },
    )

    return op
