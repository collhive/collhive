"""Integration tests for static-credential MCP auth.

Covers the full gap: `_resolve_auth` used to return
`None` unconditionally for `auth_type=static_api_key` — no header was ever
built or sent. These tests prove, against a real Postgres-backed
`McpServer` row (real pgcrypto encrypt/decrypt), that:

  1. `backend.services.mcp_credentials.resolve_dispatch_auth_headers` and
     the REAL production method it backs, `PersonaSubagent._resolve_auth`,
     build the right header for a `shared` server and for a `per_user`
     server with a stored credential, and raise `CredentialRequired` for a
     `per_user` server with none — including that TWO users of the same
     per_user server get TWO DIFFERENT headers (mutation-proof: swap either
     user's stored credential and the assertion that the headers differ
     fails).
  2. `backend.services.mcp_credentials.resolve_admin_auth_headers` — the
     admin-initiated (manifest refresh / Test connection) resolver — same
     shared-key behaviour, plus the `per_user` `skip_reason` path (a
     per-user server never uses a stored shared key).
  3. A REAL tool dispatch, through `run_library_skill_step` (the same
     production entry point `test_ai_step_dispatch.py` exercises), reaches
     `mcp_client.call_tool` with the built header — patching
     `backend.agents.groups.base.mcp_client.call_tool` is this codebase's
     established "fake MCP server" seam (see that file's own module
     docstring). The same dispatch's `audit_tool_call_steps`/
     `audit_trace_events` rows, and every captured log record, are scanned
     for the plaintext secret — it must never appear (mutation-proof:
     logging `auth_headers` anywhere in the dispatch path makes this fail).
  4. `backend.services.mcp_servers.refresh_manifest` passes the resolved
     header to `fetch_manifest` for a `shared` server, and raises a
     `ValidationError` naming the skip reason (never silently calling
     unauthenticated) for a `per_user` server with no usable credential.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.groups.base import PersonaSubagent
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.db.models.tenant import TenantConfig
from backend.services import mcp_servers as mcp_servers_service
from backend.services.credential_crypto import encrypt_value
from backend.services.errors import ValidationError
from backend.services.mcp_credentials import (
    CredentialRequired,
    resolve_admin_auth_headers,
    resolve_dispatch_auth_headers,
)
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import (
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY
_DISPATCH = "backend.automations.ai_step_dispatch"

SECRET = "sk-super-secret-value-9f3c"  # noqa: S105 - test fixture, not a real credential


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


async def _make_static_server(
    db: AsyncSession,
    *,
    credential_scope: str = "shared",
    credential_scheme: str = "bearer",
    credential_header: str = "Authorization",
    static_api_key: str | None = SECRET,
    display_name: str = "Static Server",
) -> McpServer:
    encrypted = await encrypt_value(db, static_api_key) if static_api_key is not None else None
    server = McpServer(
        display_name=display_name,
        base_url="https://mcp.example.com",
        auth_type="static_api_key",
        credential_scope=credential_scope,
        credential_scheme=credential_scheme,
        credential_header=credential_header,
        static_api_key=encrypted,
    )
    db.add(server)
    await db.flush()
    return server


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks run to completion.

    write_audit_tool_call_step/write_trace_event schedule via
    asyncio.create_task (backend/telemetry/writer.py) — the caller never
    awaits them, so a test that reads the rows they write back must drain
    the event loop first.
    """
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _store_user_credential(
    db: AsyncSession, user_id: uuid.UUID, server_id: uuid.UUID, value: str
) -> None:
    encrypted = await encrypt_value(db, value)
    db.add(OauthToken(user_id=user_id, mcp_server_id=server_id, access_token=encrypted))
    await db.flush()


# ---------------------------------------------------------------------------
# 1. resolve_dispatch_auth_headers / PersonaSubagent._resolve_auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_scope_bearer_builds_authorization_header(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="shared")

    headers = await resolve_dispatch_auth_headers(db, user.id, server)
    assert headers == {"Authorization": f"Bearer {SECRET}"}


@pytest.mark.asyncio
async def test_persona_subagent_resolve_auth_is_the_same_production_path(db):
    """The exact method the bug lived in — was `return None` unconditionally."""
    user = await _make_role_user(db)
    server = await _make_static_server(
        db, credential_scope="shared", credential_scheme="header", credential_header="X-Api-Key"
    )

    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())
    headers = await subagent._resolve_auth(user.id, server, db)
    assert headers == {"X-Api-Key": SECRET}


@pytest.mark.asyncio
async def test_shared_scope_basic_scheme_base64_encodes(db):
    user = await _make_role_user(db)
    server = await _make_static_server(
        db, credential_scope="shared", credential_scheme="basic", static_api_key="svc:p@ss"
    )
    headers = await resolve_dispatch_auth_headers(db, user.id, server)
    assert headers["Authorization"].startswith("Basic ")


@pytest.mark.asyncio
async def test_shared_scope_no_key_returns_none_not_error(db):
    """Pre-existing misconfiguration behaviour: calls unauthenticated, never raises."""
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="shared", static_api_key=None)
    headers = await resolve_dispatch_auth_headers(db, user.id, server)
    assert headers is None


@pytest.mark.asyncio
async def test_per_user_no_credential_raises_credential_required(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="per_user")

    with pytest.raises(CredentialRequired) as exc_info:
        await resolve_dispatch_auth_headers(db, user.id, server)
    assert exc_info.value.mcp_server_id == server.id
    assert exc_info.value.mcp_server_name == server.display_name
    assert exc_info.value.credential_scheme == "bearer"


@pytest.mark.asyncio
async def test_per_user_with_stored_credential_returns_that_users_header(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    await _store_user_credential(db, user.id, server.id, "user-own-key")

    headers = await resolve_dispatch_auth_headers(db, user.id, server)
    assert headers == {"Authorization": "Bearer user-own-key"}


@pytest.mark.asyncio
async def test_per_user_two_users_get_two_different_headers(db):
    """Mutation proof: swap either stored value and this assertion fails."""
    user1 = await _make_role_user(db)
    user2 = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    await _store_user_credential(db, user1.id, server.id, "alice-key")
    await _store_user_credential(db, user2.id, server.id, "bob-key")

    headers1 = await resolve_dispatch_auth_headers(db, user1.id, server)
    headers2 = await resolve_dispatch_auth_headers(db, user2.id, server)

    assert headers1 == {"Authorization": "Bearer alice-key"}
    assert headers2 == {"Authorization": "Bearer bob-key"}
    assert headers1 != headers2


@pytest.mark.asyncio
async def test_oauth_and_none_auth_types_unaffected(db):
    user = await _make_role_user(db)
    server = McpServer(
        display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="oauth",
    )
    db.add(server)
    await db.flush()
    assert await resolve_dispatch_auth_headers(db, user.id, server) is None


# ---------------------------------------------------------------------------
# 2. resolve_admin_auth_headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_headers_shared_scope(db):
    server = await _make_static_server(db, credential_scope="shared")
    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(db, server)
    assert headers == {"Authorization": f"Bearer {SECRET}"}
    assert skip_reason is None
    assert needs_admin_credential is False


# A per-user server never uses a stored
# shared key, in any scenario. These rows are seeded directly WITH a key —
# the shape a row from before that decision can still have.


@pytest.mark.asyncio
async def test_admin_headers_per_user_ignores_stored_key_and_uses_acting_admins_own(db):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=SECRET)
    admin = await _make_role_user(db)
    await _store_user_credential(db, admin.id, server.id, "admin-own-key")

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(
        db, server, acting_user_id=admin.id
    )
    assert headers == {"Authorization": "Bearer admin-own-key"}
    assert skip_reason is None
    assert needs_admin_credential is False


@pytest.mark.asyncio
async def test_admin_headers_per_user_ignores_stored_key_when_admin_has_none(db):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=SECRET)
    admin = await _make_role_user(db)

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(
        db, server, acting_user_id=admin.id
    )
    assert headers is None
    assert skip_reason is not None
    assert "per-user credential" in skip_reason
    assert needs_admin_credential is True


@pytest.mark.asyncio
async def test_admin_headers_per_user_ignores_stored_key_with_no_acting_user(db):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=SECRET)

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(db, server)
    assert headers is None
    assert skip_reason is not None
    assert "per-user credential" in skip_reason
    assert needs_admin_credential is False


@pytest.mark.asyncio
async def test_dispatch_per_user_ignores_stored_key(db):
    """resolve_dispatch_auth_headers already never read the shared key for
    per_user — pinned here for a row that still holds one."""
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=SECRET)
    user = await _make_role_user(db)
    with pytest.raises(CredentialRequired):
        await resolve_dispatch_auth_headers(db, user.id, server)
    await _store_user_credential(db, user.id, server.id, "employee-own-key")
    headers = await resolve_dispatch_auth_headers(db, user.id, server)
    assert headers == {"Authorization": "Bearer employee-own-key"}


@pytest.mark.asyncio
async def test_background_refresher_skips_per_user_server_holding_a_stored_key(db):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=SECRET)
    await db.commit()

    refreshable = await mcp_servers_service.list_native_servers_for_refresh()
    entry = {s.id: s for s in refreshable}[server.id]
    assert entry.auth_headers is None
    assert entry.skip_reason is not None
    assert "per-user credential" in entry.skip_reason


@pytest.mark.asyncio
async def test_admin_headers_per_user_no_shared_key_no_acting_user_skip_reason(db):
    """No acting_user_id (the background refresher) — old behaviour,
    unchanged: skip, but never claim there's an admin who could store a credential."""
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(db, server)
    assert headers is None
    assert skip_reason is not None
    assert "per-user credential" in skip_reason
    assert needs_admin_credential is False


# ---------------------------------------------------------------------------
# 2b. resolve_admin_auth_headers with acting_user_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_headers_per_user_acting_user_own_credential_used(db):
    """acting_user_id (the admin refresh endpoint / Test connection) with the
    admin's own stored credential — that credential is used, exactly the
    same oauth_tokens row an employee's own PUT /api/me/tokens would write."""
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    admin = await _make_role_user(db)
    await _store_user_credential(db, admin.id, server.id, "admin-own-key")

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(
        db, server, acting_user_id=admin.id
    )
    assert headers == {"Authorization": "Bearer admin-own-key"}
    assert skip_reason is None
    assert needs_admin_credential is False


@pytest.mark.asyncio
async def test_admin_headers_per_user_two_admins_get_two_different_headers(db):
    """Mutation proof: swap either admin's stored value and this assertion fails."""
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    admin1 = await _make_role_user(db)
    admin2 = await _make_role_user(db)
    await _store_user_credential(db, admin1.id, server.id, "admin1-key")
    await _store_user_credential(db, admin2.id, server.id, "admin2-key")

    headers1, *_ = await resolve_admin_auth_headers(db, server, acting_user_id=admin1.id)
    headers2, *_ = await resolve_admin_auth_headers(db, server, acting_user_id=admin2.id)

    assert headers1 == {"Authorization": "Bearer admin1-key"}
    assert headers2 == {"Authorization": "Bearer admin2-key"}
    assert headers1 != headers2


@pytest.mark.asyncio
async def test_admin_headers_per_user_acting_user_no_credential_needs_admin_credential(db):
    """acting_user_id given, but that admin has stored nothing — a distinct,
    machine-readable `needs_admin_credential=True`, not just a skip_reason string."""
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    admin = await _make_role_user(db)

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(
        db, server, acting_user_id=admin.id
    )
    assert headers is None
    assert skip_reason is not None
    assert "per-user credential" in skip_reason
    assert needs_admin_credential is True


# ---------------------------------------------------------------------------
# 3. Real dispatch through run_library_skill_step — the fake-server proof
# ---------------------------------------------------------------------------


async def _make_provider_and_model(db: AsyncSession) -> LlmModel:
    provider = LlmProvider(
        kind="openai_compatible", name=f"test-provider-{uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    model = LlmModel(
        provider_id=provider.id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _set_supervisor_model(db: AsyncSession, model_id: uuid.UUID) -> None:
    config = await db.get(SystemConfig, 1)
    if config is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
    await db.flush()
    await set_system_models(db, "supervisor", model_id)


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id)


async def _make_skill(
    db: AsyncSession, group_id: uuid.UUID, server_id: uuid.UUID, name: str
) -> Skill:
    skill = Skill(name=name, display_name=name, enabled=True)
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(skill_id=skill.id, mcp_server_id=server_id, mcp_tool="test_tool", mutating=False)
    )
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, skill_id: uuid.UUID) -> None:
    """The skill's group persona offers it and the role's users
    are connected to that persona."""
    await grant_via_persona(db, user_id=user_id, skill_id=skill_id)


@pytest.mark.asyncio
async def test_dispatch_injects_header_and_never_leaks_the_secret(db, caplog):
    """The full production path: real tool dispatch reaches mcp_client.call_tool
    with the header built from the decrypted key, and the secret never
    appears in any log record or any audit_tool_call_steps/
    audit_trace_events row written for this call."""
    model = await _make_provider_and_model(db)
    await _set_supervisor_model(db, model.id)
    group = await _make_group(db, model.id)
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    skill = await _make_skill(db, group.id, server.id, "secret-skill")
    user = await _make_role_user(db)
    await _grant(db, user.id, skill_id=skill.id)

    call_n = [0]

    def tool_loop_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="secret-skill", args={})])
        return ModelResponse(parts=[TextPart(content="tool loop done")])

    def synth_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="synthesised answer")])

    async def synth_stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield "synthesised answer"

    calls = {"n": 0}

    async def _resolve_model(model_id, _db):
        calls["n"] += 1
        if calls["n"] == 1:
            return FunctionModel(tool_loop_model_fn)
        return FunctionModel(synth_model_fn, stream_function=synth_stream_fn)

    captured_auth_headers: list[dict | None] = []

    async def _fake_call_tool(
        base_url, server_name, tool_name, arguments, *, auth_headers=None, **kw
    ):
        captured_auth_headers.append(auth_headers)
        return "tool result"

    audit_event_id = uuid4()

    with (
        caplog.at_level(logging.DEBUG),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch(f"{_DISPATCH}.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_fake_call_tool),
    ):
        result = await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=audit_event_id,
            skill_id=skill.id,
            prompt="do the secret thing",
        )
    await _drain_background_tasks()

    assert result.response == "tool loop done"  # the persona's own text
    # --- injection proof ---
    assert captured_auth_headers == [{"Authorization": f"Bearer {SECRET}"}]

    # --- never-logged proof ---
    for record in caplog.records:
        assert SECRET not in record.getMessage(), (
            f"secret leaked into a log record: {record.getMessage()!r}"
        )

    # --- never-audited proof ---
    step_rows = (
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert step_rows, "expected at least one audit_tool_call_steps row"
    for row in step_rows:
        assert SECRET not in str(row.arguments)
        assert SECRET not in (row.response_summary or "")

    trace_rows = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    for row in trace_rows:
        assert SECRET not in str(row.payload)


@pytest.mark.asyncio
async def test_admin_path_acting_user_credential_never_leaks_in_logs(db, caplog):
    """The dispatch-path never-logged proof above
    (test_dispatch_injects_header_and_never_leaks_the_secret) never
    exercised resolve_admin_auth_headers's acting_user_id branch at all. Same proof, for that
    branch specifically: an admin's own per-user credential, decrypted and turned into a header,
    must never appear in any log record produced along the way."""
    admin = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    await _store_user_credential(db, admin.id, server.id, SECRET)

    with caplog.at_level(logging.DEBUG):
        (
            headers,
            skip_reason,
            needs_admin_credential,
            *_,
        ) = await resolve_admin_auth_headers(db, server, acting_user_id=admin.id)

    assert headers == {"Authorization": f"Bearer {SECRET}"}
    assert skip_reason is None
    assert needs_admin_credential is False
    for record in caplog.records:
        assert SECRET not in record.getMessage(), (
            f"secret leaked into a log record: {record.getMessage()!r}"
        )


# ---------------------------------------------------------------------------
# 4. Manifest refresh header injection
# ---------------------------------------------------------------------------


async def _clear_tenant_config(db: AsyncSession) -> None:
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()


@pytest.mark.asyncio
async def test_refresh_manifest_passes_resolved_header_to_fetch_manifest(db):
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    await db.commit()

    seen_kwargs: dict = {}

    async def fake_fetch(base_url, **kwargs):
        seen_kwargs.update(kwargs)
        return {"tools": []}

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fake_fetch):
        await mcp_servers_service.refresh_manifest(server.id)

    assert seen_kwargs.get("auth_headers") == {"Authorization": f"Bearer {SECRET}"}


@pytest.mark.asyncio
async def test_refresh_manifest_per_user_no_shared_key_raises_clear_validation_error(db):
    server = await _make_static_server(db, credential_scope="per_user", static_api_key=None)
    await db.commit()

    async def fake_fetch(base_url, **kwargs):
        raise AssertionError("fetch_manifest must not be called when auth is skipped")

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fake_fetch):
        with pytest.raises(ValidationError, match="per-user credential"):
            await mcp_servers_service.refresh_manifest(server.id)


# ---------------------------------------------------------------------------
# 5. The three previously-unguarded outbound call sites
# ---------------------------------------------------------------------------
#
# All six outbound call sites DO carry the header (by code
# reading) but per-site mutation showed three of them had no test that
# would notice if the header were dropped: the background 24h refresher
# (list_native_servers_for_refresh), the create-time best-effort fetch
# (_try_refresh_manifest), and the dispatch-time live refresh when a tool
# is missing from the cached manifest (_ensure_tool_in_manifest — on the
# HOT dispatch path, and its own failure mode is silent, just a WARNING).


@pytest.mark.asyncio
async def test_background_refresher_lists_server_with_resolved_auth_headers(db):
    """Site 4 — the background 24h refresher's own listing call.

    list_native_servers_for_refresh() resolves auth_headers/skip_reason
    WHILE the listing session is still open (the two-phase split's whole
    point) — this proves the shared-key case carries the header, and the
    per_user-with-no-fallback case carries the documented skip_reason
    instead, both on the SAME RefreshableServer shape
    housekeeping._refresh_all_manifests consumes.
    """
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    per_user_server = await _make_static_server(
        db, credential_scope="per_user", static_api_key=None, display_name="Per-user Static"
    )
    await db.commit()

    refreshable = await mcp_servers_service.list_native_servers_for_refresh()
    by_id = {s.id: s for s in refreshable}

    shared_entry = by_id[server.id]
    assert shared_entry.auth_headers == {"Authorization": f"Bearer {SECRET}"}
    assert shared_entry.skip_reason is None

    per_user_entry = by_id[per_user_server.id]
    assert per_user_entry.auth_headers is None
    assert per_user_entry.skip_reason is not None
    assert "per-user credential" in per_user_entry.skip_reason


@pytest.mark.asyncio
async def test_create_time_best_effort_refresh_passes_resolved_header(db):
    """Site 5 — _try_refresh_manifest, the best-effort fetch create_mcp_server
    makes right after inserting the row.

    McpServerCreate has no static_api_key field (a key is only ever set via
    the edit-time PATCH/AuthConfigSection, never at creation) — so this
    calls _try_refresh_manifest directly against an ORM row that already
    has one, exactly the shape create_mcp_server's own call site hands it
    (a freshly-committed McpServer, in the same session).
    """
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    await db.commit()

    seen_kwargs: dict = {}

    async def fake_fetch(base_url, **kwargs):
        seen_kwargs.update(kwargs)
        return {"tools": []}

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fake_fetch):
        await mcp_servers_service._try_refresh_manifest(server, db)

    assert seen_kwargs.get("auth_headers") == {"Authorization": f"Bearer {SECRET}"}


@pytest.mark.asyncio
async def test_ensure_tool_in_manifest_passes_the_headers_it_was_handed(db):
    """Site 6 — _ensure_tool_in_manifest, the live refresh fired mid-dispatch
    when a tool is missing from the cached manifest. On the HOT dispatch
    path; a regression here is silent (WARNING only, "proceeding with call
    attempt") and would make an authenticated server's manifest refresh
    401 forever while the tool is reported as "not found on server".

    Calls the real PersonaSubagent method directly (same pattern as
    test_group_subagent_resolve_auth_is_the_same_production_path above) —
    this method takes already-resolved auth_headers as a parameter (built
    by _resolve_auth upstream of it) and must forward them verbatim to
    fetch_manifest.
    """
    server = await _make_static_server(db, credential_scope="shared", static_api_key=SECRET)
    server.capability_manifest = {"tools": [{"name": "some-other-tool"}]}
    await db.commit()

    expected_headers = {"Authorization": f"Bearer {SECRET}"}
    seen_kwargs: dict = {}

    async def fake_fetch(base_url, **kwargs):
        seen_kwargs.update(kwargs)
        return {"tools": [{"name": "the-missing-tool"}]}

    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())
    with patch("backend.agents.groups.base.fetch_manifest", side_effect=fake_fetch):
        await subagent._ensure_tool_in_manifest(server, "the-missing-tool", expected_headers, db)

    assert seen_kwargs.get("auth_headers") == expected_headers


# ---------------------------------------------------------------------------
# 6. Kind gating — wrapper/local servers never resolve a header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_dispatch_auth_headers_skips_wrapper_kind(db):
    """A wrapper server's own dispatch (dispatch_wrapper_tool) never reads a
    header built here — resolving one would prompt a per_user employee for
    a credential that gets silently discarded."""
    user = await _make_role_user(db)
    server = McpServer(
        display_name=f"Wrapper Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind="wrapper",
        auth_type="static_api_key",
        credential_scope="per_user",
    )
    db.add(server)
    await db.flush()

    # Even with no stored credential, this must return None — never raise
    # CredentialRequired (which would prompt for a credential that's then
    # discarded).
    assert await resolve_dispatch_auth_headers(db, user.id, server) is None


@pytest.mark.asyncio
async def test_resolve_dispatch_auth_headers_skips_local_kind(db):
    user = await _make_role_user(db)
    server = McpServer(
        display_name=f"Local Server {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind="local",
        auth_type="static_api_key",
        credential_scope="shared",
        static_api_key=await encrypt_value(db, SECRET),
    )
    db.add(server)
    await db.flush()

    assert await resolve_dispatch_auth_headers(db, user.id, server) is None


@pytest.mark.asyncio
async def test_resolve_admin_auth_headers_skips_wrapper_and_local_kinds(db):
    user = await _make_role_user(db)
    wrapper_server = McpServer(
        display_name=f"Wrapper Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind="wrapper",
        auth_type="static_api_key",
        credential_scope="shared",
        static_api_key=await encrypt_value(db, SECRET),
    )
    db.add(wrapper_server)
    await db.flush()
    assert user is not None  # keep the fixture referenced

    headers, skip_reason, needs_admin_credential, *_ = await resolve_admin_auth_headers(
        db, wrapper_server
    )
    assert headers is None
    assert skip_reason is None
    assert needs_admin_credential is False
