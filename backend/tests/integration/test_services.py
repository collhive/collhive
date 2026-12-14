"""Services: the definition's service layer
(``backend.services.tool_services``), its builds and revisions, the active
revision and retention, the manifest, the generic MCP-server refusals and the
orchestrator's build of a service image.

The database and the services are real; the sandbox runner is the only fake.
The REST adapter is ``test_services_api.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.execution_environments as env_svc
from backend import orchestrator
from backend.constants import SERVICE_REVISIONS_KEPT, SERVICE_RUNTIME_VERSION
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    McpServerKind,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AdminAction
from backend.db.models.personas import PersonaServer
from backend.db.models.services import Service, ServiceRevision
from backend.environments.image import definition_image_hash, image_hash, image_tag
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.rbac.enforce import attached_tools_for_persona, check_tool_access
from backend.sandbox_runner.client import SandboxRunnerRequestError
from backend.sandbox_runner.schemas import (
    BuildImageRequest,
    BuildImageResponse,
    EnvironmentImagesRemoved,
    ServiceDataRemoved,
)
from backend.schemas.mcp_servers import McpServerPatch
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import environment_builds as builds
from backend.services import mcp_servers as mcp_svc
from backend.services import persona_servers, service_revisions
from backend.services import tool_services as svc
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.runners import use_fake_runner_monkeypatch
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_execution_environments import _llm_model
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_SOURCE = (
    "from collhive import tool\n\n@tool(read_only=True)\ndef search(context, q: str):\n"
    "    '''Search.'''\n"
)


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _create(**overrides: Any) -> ServiceCreate:
    values: dict[str, Any] = {
        "display_name": f"Files {uuid.uuid4().hex[:6]}",
        "runtime": "python",
        "source": _SOURCE,
    }
    values.update(overrides)
    return ServiceCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _refusal(coro) -> dict:
    with pytest.raises(ValidationError) as exc_info:
        await coro
    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert set(detail) == {"code", "field", "message"}
    return detail


def _tool(name: str = "search", **overrides: Any) -> dict[str, Any]:
    tool = {
        "name": name,
        "description": f"Run {name}",
        "input_schema": {
            "type": "object",
            "properties": {"q": {"type": "string", "x-collhive-allow-leading-dash": True}},
            "required": ["q"],
        },
        "read_only": True,
        "destructive": False,
    }
    tool.update(overrides)
    return tool


async def _finish_revision(
    db: AsyncSession,
    service_id: uuid.UUID,
    *,
    source: str,
    image: str,
    tools: list[dict[str, Any]] | None,
    status: str = "succeeded",
    minutes: int = 0,
    runtime: str = "python",
    publish: bool = False,
) -> ServiceRevision:
    """Insert a finished revision directly (*publish*: also make it the one
    employees call) - nothing processes revisions here."""
    created = datetime.now(UTC) - timedelta(days=1) + timedelta(minutes=minutes)
    row = ServiceRevision(
        service_id=service_id,
        source=source,
        source_hash=service_revisions.source_hash(source),
        image_hash=image,
        runtime=runtime,
        status=status,
        tools=tools,
        error=None if status == "succeeded" else "boom",
        created_at=created,
        started_at=created,
        finished_at=created + timedelta(seconds=20),
    )
    db.add(row)
    await db.flush()
    if publish:
        service = await db.get(Service, service_id)
        service.published_revision_id = row.id
        service.published_at = row.finished_at
        await db.flush()
    return row


async def _revisions(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceRevision]:
    result = await db.execute(
        select(ServiceRevision)
        .where(ServiceRevision.service_id == service_id)
        .order_by(ServiceRevision.created_at)
    )
    return list(result.scalars().all())


async def _builds(db: AsyncSession, service_id: uuid.UUID) -> list[EnvironmentBuild]:
    result = await db.execute(
        select(EnvironmentBuild)
        .where(EnvironmentBuild.environment_id == service_id)
        .order_by(EnvironmentBuild.created_at)
    )
    return list(result.scalars().all())


class _Audit:
    """The admin-action writes the services made (the real writer is a
    fire-and-forget task on its own connection, which cannot see this test's
    uncommitted rows; ``test_writes_are_audited`` covers the real rows)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def rows(self, action_type: AdminActionType, service_id=None) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**c)
            for c in self.calls
            if c["action_type"] == action_type
            and (service_id is None or c["confirmed_payload"].get("service_id") == str(service_id))
        ]


@pytest.fixture
def audit(monkeypatch) -> _Audit:
    recorder = _Audit()
    monkeypatch.setattr(svc, "write_admin_action", recorder)
    monkeypatch.setattr(builds, "write_admin_action", recorder)
    return recorder


# ---------------------------------------------------------------------------
# Create, read, queueing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_writes_the_three_rows_and_queues_one_build_and_one_revision(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(
        admin,
        _create(
            display_name="Nextcloud files",
            packages=["jq"],
            pip_packages=["requests==2.32.3"],
            network_allowlist=["Cloud.Example.com", "*.Example.org", "Api.Example.net:8443"],
        ),
    )

    server = await db.get(McpServer, created.id)
    assert (server.kind, server.base_url, server.auth_type, server.capability_manifest) == (
        McpServerKind.SERVICE,
        None,
        None,
        None,
    )
    service = await db.get(Service, created.id)
    assert (service.runtime, service.call_timeout_seconds, service.max_concurrent_calls) == (
        "python",
        60,
        5,
    )
    assert (service.idle_timeout_seconds, service.max_lifetime_seconds) == (900, 7200)
    assert (created.idle_timeout_seconds, created.max_lifetime_seconds) == (900, 7200)
    assert service.network_allowlist == [
        "cloud.example.com",
        "*.example.org",
        "api.example.net:8443",
    ]  # canonical
    assert created.display_name == "Nextcloud files"
    assert (created.tools, created.manifest_tool_names) == ([], [])
    assert (created.draft_revision, created.using_previous_revision) == (None, False)
    assert (created.published_revision, created.has_unpublished_changes) == (None, True)
    assert created.latest_revision is not None and created.latest_revision.status == "queued"
    assert (created.image_status, created.installed) == ("building", None)

    # One build of the service image, frozen with the shim's version.
    (build,) = await _builds(db, created.id)
    assert (build.status, build.service_runtime_version) == ("queued", SERVICE_RUNTIME_VERSION)
    assert (build.python_enabled, build.node_enabled) == (True, False)
    assert build.image_hash == created.image_hash == definition_image_hash(service)
    assert created.latest_build.service_id == created.id
    assert created.latest_build.id == build.id

    # One revision freezing the source and both hashes.
    (revision,) = await _revisions(db, created.id)
    assert (revision.status, revision.source, revision.runtime) == ("queued", _SOURCE, "python")
    assert revision.source_hash == service_revisions.source_hash(_SOURCE) == created.source_hash
    assert revision.image_hash == created.image_hash
    assert revision.requested_by == admin.id

    (action,) = audit.rows(AdminActionType.SERVICE_CREATED, created.id)
    payload = action.confirmed_payload
    assert payload["build_id"] == str(build.id) and payload["revision_id"] == str(revision.id)
    assert "source" not in payload and payload["source_hash"] == created.source_hash
    assert payload["source_bytes"] == len(_SOURCE.encode())
    assert action.tables_written == [
        "mcp_servers",
        "services",
        "environment_builds",
        "service_revisions",
    ]

    assert (await svc.get_service(created.id)).id == created.id
    assert created.id in [s.id for s in await svc.list_services()]


@pytest.mark.asyncio
async def test_a_node_service_builds_a_node_image(db):
    created = await svc.create_service(
        await _admin(db),
        _create(runtime="node", npm_packages=["lodash@4.17.21"], source="export const a = 1"),
    )
    (build,) = await _builds(db, created.id)
    assert (build.python_enabled, build.node_enabled) == (False, True)
    assert build.npm_packages == ["lodash@4.17.21"]
    assert build.image_hash == image_hash(
        "debian:trixie-slim",
        [],
        node_enabled=True,
        npm_packages=["lodash@4.17.21"],
        service_runtime_version=SERVICE_RUNTIME_VERSION,
    )


@pytest.mark.asyncio
async def test_a_refused_create_writes_nothing_and_names_code_and_field(db, audit):
    admin = await _admin(db)
    before = (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()
    detail = await _refusal(svc.create_service(admin, _create(pip_packages=["-e ."])))
    assert (detail["code"], detail["field"]) == ("pip_package_invalid", "pip_packages[0]")
    detail = await _refusal(svc.create_service(admin, _create(runtime="node", pip_packages=["x"])))
    assert detail["code"] == "pip_packages_need_python"
    detail = await _refusal(svc.create_service(admin, _create(display_name="  ")))
    assert detail["code"] == "display_name_blank"
    detail = await _refusal(svc.create_service(admin, _create(network_allowlist=["10.0.0.1"])))
    assert (detail["code"], detail["field"]) == (
        "network_allowlist_invalid",
        "network_allowlist[0]",
    )
    detail = await _refusal(svc.create_service(admin, _create(call_timeout_seconds=601)))
    assert detail["code"] == "call_timeout_out_of_range"
    assert (await db.execute(select(func.count()).select_from(McpServer))).scalar_one() == before
    assert audit.rows(AdminActionType.SERVICE_CREATED) == []


@pytest.mark.asyncio
async def test_the_display_name_is_unique_across_every_tool_source(db):
    admin = await _admin(db)
    db.add(McpServer(display_name="Taken Name", base_url="https://x.example"))
    await db.flush()
    with pytest.raises(ConflictError):
        await svc.create_service(admin, _create(display_name="taken name"))
    other = await svc.create_service(admin, _create(display_name="Other"))
    with pytest.raises(ConflictError):
        await svc.update_service(admin, other.id, ServicePatch(display_name="TAKEN NAME"))
    renamed = await svc.update_service(admin, other.id, ServicePatch(display_name="Renamed"))
    assert renamed.display_name == "Renamed"


def test_a_name_field_is_refused_on_create():
    with pytest.raises(ValueError, match="display_name"):
        ServiceCreate(name="x", display_name="X", runtime="python")


# ---------------------------------------------------------------------------
# Saves queue builds and revisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_source_change_queues_a_revision_and_no_build(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    patched = await svc.update_service(admin, created.id, ServicePatch(source=_SOURCE + "# v2\n"))

    assert len(await _builds(db, created.id)) == 1  # the image did not change
    revisions = await _revisions(db, created.id)
    assert [r.source for r in revisions] == [_SOURCE, _SOURCE + "# v2\n"]
    assert revisions[1].source_hash == patched.source_hash
    assert revisions[1].image_hash == created.image_hash
    assert patched.latest_revision.id == revisions[1].id

    (action,) = audit.rows(AdminActionType.SERVICE_UPDATED, created.id)
    assert action.confirmed_payload["revision_id"] == str(revisions[1].id)
    assert "build_id" not in action.confirmed_payload
    assert "source" not in action.confirmed_payload
    assert action.tables_written == ["mcp_servers", "services", "service_revisions"]


@pytest.mark.asyncio
async def test_an_image_change_queues_a_build_and_a_revision(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    patched = await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))

    assert patched.image_hash != created.image_hash
    builds_ = await _builds(db, created.id)
    assert [b.image_hash for b in builds_] == [created.image_hash, patched.image_hash]
    revisions = await _revisions(db, created.id)
    assert [r.image_hash for r in revisions] == [created.image_hash, patched.image_hash]
    assert revisions[1].source_hash == revisions[0].source_hash

    (action,) = audit.rows(AdminActionType.SERVICE_UPDATED, created.id)
    assert action.confirmed_payload["build_id"] == str(builds_[1].id)
    assert action.confirmed_payload["revision_id"] == str(revisions[1].id)
    assert action.tables_written == [
        "mcp_servers",
        "services",
        "environment_builds",
        "service_revisions",
    ]


@pytest.mark.asyncio
async def test_settings_that_change_neither_source_nor_image_queue_nothing(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    patched = await svc.update_service(
        admin,
        created.id,
        ServicePatch(
            display_name="Renamed",
            enabled=False,
            network_allowlist=["api.example.com"],
            call_timeout_seconds=120,
            max_concurrent_calls=2,
            idle_timeout_seconds=120,
            max_lifetime_seconds=600,
            source=_SOURCE,  # the same source is not a change
        ),
    )
    assert (patched.idle_timeout_seconds, patched.max_lifetime_seconds) == (120, 600)
    assert len(await _builds(db, created.id)) == 1
    assert len(await _revisions(db, created.id)) == 1
    assert (patched.enabled, patched.network_allowlist, patched.call_timeout_seconds) == (
        False,
        ["api.example.com"],
        120,
    )
    (action,) = audit.rows(AdminActionType.SERVICE_UPDATED, created.id)
    assert "build_id" not in action.confirmed_payload
    assert "revision_id" not in action.confirmed_payload
    assert action.tables_written == ["mcp_servers", "services"]


@pytest.mark.asyncio
async def test_a_save_of_a_definition_already_open_returns_the_open_revision(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await svc.update_service(admin, created.id, ServicePatch(source="# a\n"))
    await svc.update_service(admin, created.id, ServicePatch(source="# b\n"))
    again = await svc.update_service(admin, created.id, ServicePatch(source="# a\n"))
    # Three distinct open definitions (the first save's, a, b) - a second "a" added none.
    assert len(await _revisions(db, created.id)) == 3
    assert again.latest_revision.status == "queued"


@pytest.mark.asyncio
async def test_a_patch_without_a_service_is_a_404_and_other_kinds_are_not_services(db):
    admin = await _admin(db)
    with pytest.raises(NotFoundError):
        await svc.update_service(admin, uuid.uuid4(), ServicePatch(enabled=False))
    native = McpServer(display_name="Native", base_url="https://x.example")
    db.add(native)
    await db.flush()
    for call in (
        svc.get_service(native.id),
        svc.update_service(admin, native.id, ServicePatch(enabled=False)),
        svc.delete_service(admin, native.id),
        svc.request_service_build(admin, native.id),
        svc.list_revisions(native.id),
    ):
        with pytest.raises(NotFoundError):
            await call


@pytest.mark.asyncio
async def test_runtime_is_immutable_even_when_unchanged(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    for runtime in ("node", "python"):
        detail = await _refusal(
            svc.update_service(admin, created.id, ServicePatch(runtime=runtime))
        )
        assert (detail["code"], detail["field"]) == ("runtime_immutable", "runtime")
    # Refused before anything else is applied.
    refused = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(runtime="node", source="# x\n"))
    )
    assert refused["code"] == "runtime_immutable"
    assert (await db.get(Service, created.id)).source == _SOURCE
    assert (await db.get(Service, created.id)).runtime == "python"
    assert len(await _revisions(db, created.id)) == 1


@pytest.mark.asyncio
async def test_a_patch_is_validated_on_the_effective_definition(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create(pip_packages=["requests"]))
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(npm_packages=["lodash"]))
    )
    assert detail["code"] == "npm_packages_need_node"
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(max_concurrent_calls=65))
    )
    assert detail["code"] == "max_concurrent_calls_out_of_range"
    # The lease settings are checked on the effective values: a lifetime below the
    # stored idle timeout, an idle timeout above the stored lifetime.
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(max_lifetime_seconds=600))
    )
    assert (detail["code"], detail["field"]) == ("idle_exceeds_lifetime", "idle_timeout_seconds")
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(idle_timeout_seconds=7201))
    )
    assert detail["code"] == "idle_exceeds_lifetime"
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(idle_timeout_seconds=59))
    )
    assert detail["code"] == "idle_timeout_out_of_range"
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(max_lifetime_seconds=86401))
    )
    assert detail["code"] == "max_lifetime_out_of_range"
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(source="x" * (256 * 1024 + 1)))
    )
    assert detail["code"] == "source_too_large"
    assert audit.rows(AdminActionType.SERVICE_UPDATED) == []
    # Both at once is fine.
    patched = await svc.update_service(
        admin, created.id, ServicePatch(idle_timeout_seconds=7200, max_lifetime_seconds=7200)
    )
    assert (patched.idle_timeout_seconds, patched.max_lifetime_seconds) == (7200, 7200)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_OAUTH = {
    "auth_type": "oauth",
    "oauth_authorize_url": "https://idp.example/authorize",
    "oauth_token_url": "https://idp.example/token",
    "oauth_client_id": "client-1",
    "oauth_client_secret": "s3cret",
    "oauth_scopes": ["files.read"],
}


@pytest.mark.asyncio
async def test_a_service_can_use_no_auth_or_the_employees_own_credential(db):
    admin = await _admin(db)
    none = await svc.create_service(admin, _create(auth_type="none"))
    assert none.auth_type is None
    static = await svc.create_service(
        admin,
        _create(auth_type="static_api_key", credential_scheme="header", credential_header="X-Key"),
    )
    assert (static.auth_type, static.credential_scope) == ("static_api_key", "per_user")
    assert (static.credential_scheme, static.credential_header) == ("header", "X-Key")
    server = await db.get(McpServer, static.id)
    assert server.static_api_key is None  # no shared key is ever stored


@pytest.mark.asyncio
async def test_a_shared_credential_is_refused(db):
    admin = await _admin(db)
    detail = await _refusal(
        svc.create_service(admin, _create(auth_type="static_api_key", credential_scope="shared"))
    )
    assert (detail["code"], detail["field"]) == (
        "shared_credential_unsupported",
        "credential_scope",
    )
    created = await svc.create_service(admin, _create())
    detail = await _refusal(
        svc.update_service(
            admin,
            created.id,
            ServicePatch(auth_type="static_api_key", credential_scope="shared"),
        )
    )
    assert detail["code"] == "shared_credential_unsupported"
    # Switching to a credential without naming the scope takes the per-user default.
    patched = await svc.update_service(admin, created.id, ServicePatch(auth_type="static_api_key"))
    assert (patched.auth_type, patched.credential_scope) == ("static_api_key", "per_user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing", "code"),
    [
        ("oauth_authorize_url", "oauth_authorize_url_required"),
        ("oauth_token_url", "oauth_token_url_required"),
        ("oauth_client_id", "oauth_client_id_required"),
    ],
)
async def test_oauth_needs_every_endpoint_by_hand(db, missing, code):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(**{**_OAUTH, missing: None})))
    assert (detail["code"], detail["field"]) == (code, missing)
    detail = await _refusal(svc.create_service(admin, _create(**{**_OAUTH, missing: "  "})))
    assert detail["code"] == code


@pytest.mark.asyncio
async def test_oauth_urls_must_be_absolute_and_a_secret_is_required(db):
    admin = await _admin(db)
    detail = await _refusal(
        svc.create_service(admin, _create(**{**_OAUTH, "oauth_token_url": "idp.example/token"}))
    )
    assert (detail["code"], detail["field"]) == ("oauth_url_invalid", "oauth_token_url")
    detail = await _refusal(
        svc.create_service(admin, _create(**{**_OAUTH, "oauth_client_secret": None}))
    )
    assert detail["code"] == "oauth_client_secret_required"


@pytest.mark.asyncio
async def test_an_oauth_service_stores_its_settings_and_never_returns_the_secret(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create(**_OAUTH))
    assert (created.auth_type, created.oauth_client_id, created.oauth_scopes) == (
        "oauth",
        "client-1",
        ["files.read"],
    )
    assert created.oauth_authorize_url == "https://idp.example/authorize"
    assert created.has_oauth_client_secret is True
    assert "s3cret" not in created.model_dump_json()
    server = await db.get(McpServer, created.id)
    assert server.oauth_client_secret is not None and b"s3cret" not in bytes(
        server.oauth_client_secret
    )
    assert server.oauth_discovered_fields == []
    (action,) = audit.rows(AdminActionType.SERVICE_CREATED, created.id)
    assert "s3cret" not in str(action.confirmed_payload)


@pytest.mark.asyncio
async def test_oauth_tokens_go_when_oauth_is_switched_off_or_its_settings_change(db):
    admin = await _admin(db)
    user = await make_user(db)
    created = await svc.create_service(admin, _create(**_OAUTH))

    async def tokens() -> int:
        return (
            await db.execute(
                select(func.count())
                .select_from(OauthToken)
                .where(OauthToken.mcp_server_id == created.id)
            )
        ).scalar_one()

    async def store_token() -> None:
        await db.execute(
            text(
                "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, scopes) "
                "VALUES (:u, :s, '\\x00', ARRAY['files.read']) "
                "ON CONFLICT DO NOTHING"
            ),
            {"u": user.id, "s": created.id},
        )

    await store_token()
    assert await tokens() == 1
    # Unrelated saves keep them.
    await svc.update_service(
        admin, created.id, ServicePatch(source="# x\n", call_timeout_seconds=9)
    )
    assert await tokens() == 1
    # A new scope set invalidates them.
    await svc.update_service(admin, created.id, ServicePatch(oauth_scopes=["files.write"]))
    assert await tokens() == 0
    await store_token()
    # Switching to no auth removes them.
    patched = await svc.update_service(admin, created.id, ServicePatch(auth_type="none"))
    assert (patched.auth_type, await tokens()) == (None, 0)


# ---------------------------------------------------------------------------
# The active revision, the manifest, retention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_before_any_revision_succeeds_a_service_has_no_tools(db):
    created = await svc.create_service(await _admin(db), _create())
    server = await db.get(McpServer, created.id)
    assert await resolve_server_manifest(db, server) == {"tools": []}
    assert await infer_mutating(db, created.id, "search") is None


@pytest.mark.asyncio
async def test_the_draft_feeds_the_response_and_only_the_published_revision_the_manifest(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    server = await db.get(McpServer, created.id)
    row = await _finish_revision(
        db,
        created.id,
        source=_SOURCE,
        image=created.image_hash,
        tools=[_tool(), _tool("wipe", read_only=False, destructive=True)],
        minutes=1,
    )
    got = await svc.get_service(created.id)
    # The draft shows its tools to the admin ...
    assert [t.name for t in got.tools] == ["search", "wipe"]
    assert got.draft_revision is not None and got.using_previous_revision is False
    assert got.latest_revision.status == "queued"  # the saved one still waits
    # ... but nothing is served until an admin publishes.
    assert got.manifest_tool_names == [] and got.published_revision is None
    assert await resolve_server_manifest(db, server) == {"tools": []}
    assert await infer_mutating(db, created.id, "search") is None

    published = await svc.publish_revision(admin, created.id, row.id)
    assert published.manifest_tool_names == ["search", "wipe"]
    manifest = await resolve_server_manifest(db, server)
    first, second = manifest["tools"]
    assert first["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert second["annotations"] == {"readOnlyHint": False, "destructiveHint": True}
    # The x-collhive-* keyword is for CollHive, not the model.
    assert first["inputSchema"]["properties"]["q"] == {"type": "string"}
    assert got.tools[0].input_schema["properties"]["q"]["x-collhive-allow-leading-dash"] is True
    assert await infer_mutating(db, created.id, "search") is False
    assert await infer_mutating(db, created.id, "wipe") is True


@pytest.mark.asyncio
async def test_an_earlier_revision_serves_until_the_new_definition_succeeds(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _finish_revision(
        db,
        created.id,
        source=_SOURCE,
        image=created.image_hash,
        tools=[_tool("old_tool")],
        minutes=1,
    )
    patched = await svc.update_service(admin, created.id, ServicePatch(source="# v2\n"))
    assert [t.name for t in patched.tools] == ["old_tool"]
    assert patched.using_previous_revision is True
    assert patched.draft_revision.source_hash != patched.source_hash

    # A failed attempt at the new definition changes nothing.
    await _finish_revision(
        db,
        created.id,
        source="# v2\n",
        image=created.image_hash,
        tools=None,
        status="failed",
        minutes=2,
    )
    assert (await svc.get_service(created.id)).using_previous_revision is True

    # Success makes it the active one, and the fallback flag clears.
    await _finish_revision(
        db,
        created.id,
        source="# v2\n",
        image=created.image_hash,
        tools=[_tool("new_tool")],
        minutes=3,
    )
    current = await svc.get_service(created.id)
    assert [t.name for t in current.tools] == ["new_tool"]
    assert current.using_previous_revision is False

    # An image change falls back to the last good revision until its own succeeds.
    image_changed = await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))
    assert [t.name for t in image_changed.tools] == ["new_tool"]
    assert image_changed.using_previous_revision is True


@pytest.mark.asyncio
async def test_retention_keeps_the_newest_finished_revisions_plus_the_active_and_open_ones(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    service = await db.get(Service, created.id)
    # The ACTIVE revision is the oldest finished one (a long-failing newer definition).
    active = await _finish_revision(
        db, created.id, source=_SOURCE, image=created.image_hash, tools=[_tool()], minutes=-1000
    )
    sources = []
    for index in range(SERVICE_REVISIONS_KEPT + 4):
        source = f"# failed {index}\n"
        sources.append(source)
        await _finish_revision(
            db,
            created.id,
            source=source,
            image=created.image_hash,
            tools=None,
            status="failed",
            minutes=index,
        )
    # Make the current definition one that never succeeded, so `active` serves as the fallback.
    service.source = "# current, never succeeded\n"
    await db.flush()
    open_before = [r.id for r in await _revisions(db, created.id) if r.finished_at is None]
    assert open_before  # the create's queued revision

    deleted = await service_revisions.prune_revisions(db, service)
    # 25 finished (the active one + 24 failed): the 20 newest + the active are kept.
    assert deleted == 4
    rows = await _revisions(db, created.id)
    finished = [r for r in rows if r.finished_at is not None]
    assert active.id in {r.id for r in finished}
    assert len(finished) == SERVICE_REVISIONS_KEPT + 1
    assert [r.id for r in rows if r.finished_at is None] == open_before
    # The failed ones kept are the newest.
    kept_failed = {r.source for r in finished if r.status == "failed"}
    assert kept_failed == set(sources[-SERVICE_REVISIONS_KEPT:])


@pytest.mark.asyncio
async def test_a_save_prunes_so_revisions_stay_bounded(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    for index in range(SERVICE_REVISIONS_KEPT + 3):
        await _finish_revision(
            db,
            created.id,
            source=f"# old {index}\n",
            image=created.image_hash,
            tools=None,
            status="failed",
            minutes=index,
        )
    await svc.update_service(admin, created.id, ServicePatch(source="# now\n"))
    finished = [r for r in await _revisions(db, created.id) if r.finished_at is not None]
    assert len(finished) == SERVICE_REVISIONS_KEPT


# ---------------------------------------------------------------------------
# Revision reads and builds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revisions_are_listed_newest_first_and_read_with_source_and_tools(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    done = await _finish_revision(
        db, created.id, source="# done\n", image=created.image_hash, tools=[_tool()], minutes=1
    )
    listed = await svc.list_revisions(created.id)
    # Newest first = highest version number first (the inserted one is version 2).
    assert [(r.number, r.status) for r in listed] == [(2, "succeeded"), (1, "queued")]
    assert listed[0].id == done.id
    assert not hasattr(listed[0], "source") and not hasattr(listed[0], "tools")

    one = await svc.get_revision(created.id, done.id)
    assert (one.source, one.status, [t.name for t in one.tools]) == (
        "# done\n",
        "succeeded",
        ["search"],
    )
    queued = next(r for r in listed if r.status == "queued")
    assert (await svc.get_revision(created.id, queued.id)).tools is None

    with pytest.raises(NotFoundError):
        await svc.get_revision(created.id, uuid.uuid4())
    other = await svc.create_service(admin, _create())
    with pytest.raises(NotFoundError):  # another service's revision
        await svc.get_revision(other.id, done.id)
    with pytest.raises(NotFoundError):
        await svc.list_revisions(uuid.uuid4())


@pytest.mark.asyncio
async def test_an_explicit_build_returns_the_open_one_and_is_audited(db, audit):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    first = await svc.request_service_build(admin, created.id)
    assert (first.status, first.service_id, first.image_hash) == (
        "queued",
        created.id,
        created.image_hash,
    )
    assert first.image == image_tag(str(created.id), created.image_hash)
    assert first.base_image == "debian:trixie-slim"
    assert len(await _builds(db, created.id)) == 1  # the create's build, returned again
    (action,) = audit.rows(AdminActionType.SERVICE_BUILD_REQUESTED, created.id)
    assert action.confirmed_payload["build_id"] == str(first.id)
    assert action.tables_written == ["environment_builds"]


@pytest.mark.asyncio
async def test_the_environment_api_does_not_see_a_service(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    (build,) = await _builds(db, created.id)
    with pytest.raises(NotFoundError):
        await env_svc.get_execution_environment(created.id)
    with pytest.raises(NotFoundError):
        await builds.request_build(admin, created.id)
    with pytest.raises(NotFoundError):
        await builds.list_builds(created.id)
    with pytest.raises(NotFoundError):
        await builds.get_build(created.id, build.id)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


class _RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[uuid.UUID] = []
        self.data: list[uuid.UUID] = []

    async def remove_service_data(self, service_id):
        self.data.append(service_id)
        return ServiceDataRemoved(removed=True)

    async def remove_environment_images(self, environment_id, *, timeout):
        self.calls.append(environment_id)
        return EnvironmentImagesRemoved(removed=1, in_use=0)


@pytest.mark.asyncio
async def test_delete_cascades_asks_the_runner_for_its_images_and_is_audited(
    db, monkeypatch, audit
):
    runner = _RecordingRunner()
    use_fake_runner_monkeypatch(monkeypatch, runner)
    admin, persona = await _admin(db), await make_persona(db, model_id=(await _llm_model(db)).id)
    created = await svc.create_service(admin, _create())
    await attach_server(db, persona.id, created.id, None)

    await svc.delete_service(admin, created.id)

    assert runner.calls == [created.id]
    assert await db.get(McpServer, created.id) is None
    for model, column in (
        (Service, Service.id),
        (ServiceRevision, ServiceRevision.service_id),
        (EnvironmentBuild, EnvironmentBuild.environment_id),
    ):
        count = await db.execute(
            select(func.count()).select_from(model).where(column == created.id)
        )
        assert count.scalar_one() == 0, model
    assert await db.get(PersonaServer, (persona.id, created.id)) is None
    (action,) = audit.rows(AdminActionType.SERVICE_DELETED, created.id)
    assert action.confirmed_payload["display_name"] == created.display_name
    with pytest.raises(NotFoundError):
        await svc.get_service(created.id)


@pytest.mark.asyncio
async def test_delete_asks_the_runner_to_remove_the_services_data_volume(db, monkeypatch, audit):
    runner = _RecordingRunner()
    use_fake_runner_monkeypatch(monkeypatch, runner)
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await svc.delete_service(admin, created.id)
    assert runner.data == [created.id]
    assert await db.get(McpServer, created.id) is None


@pytest.mark.asyncio
async def test_a_data_volume_the_runner_cannot_remove_never_fails_the_delete(
    db, monkeypatch, audit
):
    class Refusing(_RecordingRunner):
        async def remove_service_data(self, service_id):
            raise SandboxRunnerRequestError(409, "the service's data volume is still in use")

    use_fake_runner_monkeypatch(monkeypatch, Refusing())
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await svc.delete_service(admin, created.id)
    assert await db.get(McpServer, created.id) is None


@pytest.mark.asyncio
async def test_a_runner_failure_never_fails_the_delete(db, monkeypatch):
    class Broken:
        async def remove_environment_images(self, environment_id, *, timeout):
            raise RuntimeError("boom")

    use_fake_runner_monkeypatch(monkeypatch, Broken())
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await svc.delete_service(admin, created.id)
    assert await db.get(McpServer, created.id) is None


@pytest.mark.asyncio
async def test_delete_is_blocked_by_a_shared_skill_using_one_of_its_tools(db, monkeypatch, audit):
    use_fake_runner_monkeypatch(monkeypatch, _RecordingRunner())
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    skill = Skill(name=f"s-{uuid.uuid4().hex[:8]}", display_name="Finder")
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=created.id, mcp_tool="search"))
    await db.flush()
    with pytest.raises(ConflictError, match=skill.name):
        await svc.delete_service(admin, created.id)
    assert await db.get(Service, created.id) is not None
    await db.execute(text("DELETE FROM skill_tools WHERE skill_id = :s"), {"s": skill.id})
    await svc.delete_service(admin, created.id)
    assert await db.get(Service, created.id) is None


@pytest.mark.asyncio
async def test_writes_are_audited(session_factory, monkeypatch):
    """The real ``audit_admin_actions`` rows (committed, as the fire-and-forget
    writer needs): one per create, save, explicit build and delete."""

    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    created = await svc.create_service(actor, _create())
    await svc.update_service(actor, created.id, ServicePatch(source="# v2\n", enabled=False))
    await svc.request_service_build(actor, created.id)
    await svc.delete_service(actor, created.id)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        rows = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == user.id)))
            .scalars()
            .all()
        )
    by_type = {r.action_type: r for r in rows}
    assert len(rows) == 4 and all(r.status == "confirmed" for r in rows)
    sid = str(created.id)
    assert by_type[AdminActionType.SERVICE_CREATED.value].confirmed_payload["service_id"] == sid
    updated = by_type[AdminActionType.SERVICE_UPDATED.value].confirmed_payload
    assert updated["service_id"] == sid and updated["enabled"] is False
    assert updated["source_hash"] == service_revisions.source_hash("# v2\n")
    assert "source" not in updated and "revision_id" in updated and "build_id" not in updated
    assert (
        by_type[AdminActionType.SERVICE_BUILD_REQUESTED.value].confirmed_payload["service_id"]
        == sid
    )
    assert by_type[AdminActionType.SERVICE_DELETED.value].confirmed_payload == {
        "service_id": sid,
        "display_name": created.display_name,
    }


# ---------------------------------------------------------------------------
# The generic MCP-server routes refuse a service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_generic_routes_refuse_a_service_and_point_at_its_own_api(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create(display_name="Cloud files"))
    route = f"/api/admin/tools/services/{created.id}"

    for call in (
        mcp_svc.update_mcp_server(admin, created.id, McpServerPatch(base_url="https://x.example")),
        mcp_svc.update_mcp_server(admin, created.id, McpServerPatch(auth_type="oauth")),
        mcp_svc.update_mcp_server(admin, created.id, McpServerPatch(display_name="Renamed")),
        mcp_svc.rediscover_oauth(admin, created.id),
        mcp_svc.refresh_manifest(created.id),
    ):
        with pytest.raises(ValidationError) as exc_info:
            await call
        assert "is a service" in str(exc_info.value) and route in str(exc_info.value)
    assert exc_info.value.status_code == 400  # the refresh; the patches are 422
    with pytest.raises(ConflictError, match=route):
        await mcp_svc.delete_mcp_server(admin, created.id)

    server = await mcp_svc.get_mcp_server(created.id)
    refusal = mcp_svc.probe_refusal(server)
    assert refusal is not None and refusal.status_code == 400 and route in str(refusal)

    # Nothing changed; the row is still a service, and the listing shows its kind.
    assert (await db.get(McpServer, created.id)).display_name == "Cloud files"
    assert server.kind == "service" and server.base_url is None
    assert (await db.get(Service, created.id)) is not None


# ---------------------------------------------------------------------------
# Persona attachment
# ---------------------------------------------------------------------------


async def _persona_world(db: AsyncSession):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    await _finish_revision(
        db,
        created.id,
        source=_SOURCE,
        image=created.image_hash,
        tools=[_tool()],
        minutes=1,
        publish=True,
    )
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    return admin, created, user, persona


@pytest.mark.asyncio
async def test_a_service_attaches_like_any_server_through_its_manifest(db):
    admin, service, user, persona = await _persona_world(db)
    attachable = {
        s.mcp_server_id: s for s in await persona_servers.list_attachable_servers(persona.id)
    }
    assert attachable[service.id].kind == "service"
    assert attachable[service.id].tool_names == ["search"]
    with pytest.raises(ValidationError):  # names are validated against the active manifest
        await persona_servers.set_persona_server(admin, persona.id, service.id, ["nope"])
    await attach_server(db, persona.id, service.id, None)
    assert await attached_tools_for_persona(user.id, persona.id, db) == {service.id: {"search"}}
    assert await check_tool_access(user.id, persona.id, (service.id, "search"), db)


@pytest.mark.asyncio
async def test_a_tool_the_persona_cannot_call_is_refused_by_the_access_gate(db):
    _admin_actor, service, user, persona = await _persona_world(db)  # not attached
    assert not await check_tool_access(user.id, persona.id, (service.id, "search"), db)


# ---------------------------------------------------------------------------
# The orchestrator builds a service image
# ---------------------------------------------------------------------------


class _FakeRunner:
    def __init__(self) -> None:
        self.builds: list[BuildImageRequest] = []
        self.removed: list[str] = []

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        self.builds.append(request)  # the runner's own validation already ran on construction
        return BuildImageResponse(
            outcome="succeeded",
            image=image_tag(request.environment_id, request.image_hash),
            image_id="sha256:" + "1" * 64,
            log_tail="ok",
        )

    async def remove_image(self, tag: str) -> None:
        self.removed.append(tag)


@pytest.mark.asyncio
async def test_the_orchestrator_claims_and_builds_a_service_image(db):
    admin = await _admin(db)
    created = await svc.create_service(
        admin, _create(packages=["jq"], pip_packages=["requests"], runtime="python")
    )
    runner = _FakeRunner()

    claimed = await builds.claim_next_build()
    assert claimed is not None and claimed.environment_id == created.id
    assert claimed.service_runtime_version == SERVICE_RUNTIME_VERSION
    assert await orchestrator.run_build(claimed, lambda *_: runner) is True

    (request,) = runner.builds
    assert request.service_runtime_version == SERVICE_RUNTIME_VERSION
    assert request.image_hash == created.image_hash  # the runner re-derived the same hash
    assert (request.python_enabled, request.node_enabled) == (True, False)
    (build,) = await _builds(db, created.id)
    await db.refresh(build)
    assert build.status == "succeeded"
    assert (await svc.get_service(created.id)).image_status == "ready"


@pytest.mark.asyncio
async def test_a_service_build_of_a_replaced_definition_is_superseded_and_its_old_image_removed(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = _FakeRunner()
    first = await builds.claim_next_build()
    assert await orchestrator.run_build(first, lambda *_: runner)

    patched = await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))
    second = await builds.claim_next_build()
    assert second is not None and second.image_hash == patched.image_hash
    assert await orchestrator.run_build(second, lambda *_: runner)
    # The earlier succeeded image is removed once the current one is built.
    assert runner.removed == [image_tag(str(created.id), created.image_hash)]

    # Queue another, then change the definition again before it is claimed: superseded.
    await svc.update_service(admin, created.id, ServicePatch(packages=["jq", "curl"]))
    await svc.update_service(admin, created.id, ServicePatch(packages=["curl"]))
    claimed = await builds.claim_next_build()
    assert claimed is not None
    assert claimed.image_hash == (await svc.get_service(created.id)).image_hash


@pytest.mark.asyncio
async def test_a_services_fallback_image_is_protected_from_the_prune(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    runner = _FakeRunner()
    assert await orchestrator.run_build(await builds.claim_next_build(), lambda *_: runner)
    assert created.image_hash and await builds.protected_image_tags() == []
    await svc.update_service(admin, created.id, ServicePatch(packages=["jq"]))  # new build queued
    assert image_tag(str(created.id), created.image_hash) in await builds.protected_image_tags()


# ---------------------------------------------------------------------------
# Credentials on auth-type change, concurrent saves, unstorable text
# ---------------------------------------------------------------------------


async def _store_token(db: AsyncSession, user_id, server_id) -> None:
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, scopes) "
            "VALUES (:u, :s, '\\x00', NULL) ON CONFLICT DO NOTHING"
        ),
        {"u": user_id, "s": server_id},
    )


async def _token_count(db: AsyncSession, server_id) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(OauthToken)
            .where(OauthToken.mcp_server_id == server_id)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_stored_credentials_go_when_the_auth_type_changes_either_way(db):
    """An employee's own API key lives in ``oauth_tokens`` too: it must never
    be read as an OAuth token after a switch (and the reverse)."""
    admin = await _admin(db)
    user = await make_user(db)
    created = await svc.create_service(admin, _create(auth_type="static_api_key"))
    await _store_token(db, user.id, created.id)
    assert await _token_count(db, created.id) == 1
    # An unrelated save keeps the key.
    await svc.update_service(admin, created.id, ServicePatch(call_timeout_seconds=9))
    assert await _token_count(db, created.id) == 1

    await svc.update_service(admin, created.id, ServicePatch(**_OAUTH))
    assert await _token_count(db, created.id) == 0

    await _store_token(db, user.id, created.id)
    await svc.update_service(admin, created.id, ServicePatch(auth_type="static_api_key"))
    assert await _token_count(db, created.id) == 0


@pytest.mark.asyncio
async def test_concurrent_saves_each_hash_the_committed_state(session_factory, monkeypatch):
    """Admin A changes the source while admin B changes the packages: the final
    definition (A's source, B's image) must have a revision."""

    class Runner:
        async def remove_environment_images(self, environment_id, *, timeout):
            return EnvironmentImagesRemoved(removed=0, in_use=0)

    use_fake_runner_monkeypatch(monkeypatch, Runner())
    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    created = await svc.create_service(actor, _create())

    a_in_flight = asyncio.Event()
    real_queue = svc.queue_revision
    first = True

    async def slow_queue(db, service, requested_by):
        nonlocal first
        if first:
            first = False
            a_in_flight.set()
            await asyncio.sleep(0.6)  # A holds its uncommitted source while B starts
        return await real_queue(db, service, requested_by)

    monkeypatch.setattr(svc, "queue_revision", slow_queue)
    try:
        task_a = asyncio.create_task(
            svc.update_service(actor, created.id, ServicePatch(source="# A\n"))
        )
        await a_in_flight.wait()
        task_b = asyncio.create_task(
            svc.update_service(actor, created.id, ServicePatch(packages=["jq"]))
        )
        await asyncio.gather(task_a, task_b)

        final = await svc.get_service(created.id)
        assert final.source == "# A\n" and final.packages == ["jq"]
        async with session_factory() as s:
            rows = (
                await s.execute(
                    select(ServiceRevision.source_hash, ServiceRevision.image_hash).where(
                        ServiceRevision.service_id == created.id
                    )
                )
            ).all()
        assert (final.source_hash, final.image_hash) in {tuple(r) for r in rows}
    finally:
        await svc.delete_service(actor, created.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"])
async def test_unstorable_text_is_a_422_not_a_500(db, bad):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(source=bad)))
    assert (detail["code"], detail["field"]) == ("source_invalid", "source")
    detail = await _refusal(svc.create_service(admin, _create(display_name=f"X{bad}")))
    assert (detail["code"], detail["field"]) == ("display_name_invalid", "display_name")
    created = await svc.create_service(admin, _create())
    detail = await _refusal(svc.update_service(admin, created.id, ServicePatch(source=bad)))
    assert detail["code"] == "source_invalid"
    detail = await _refusal(svc.update_service(admin, created.id, ServicePatch(display_name=bad)))
    assert detail["code"] == "display_name_invalid"


@pytest.mark.asyncio
async def test_an_explicit_null_runtime_is_refused_too(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    detail = await _refusal(svc.update_service(admin, created.id, ServicePatch(runtime=None)))
    assert detail["code"] == "runtime_immutable"


@pytest.mark.asyncio
async def test_the_build_log_line_names_a_service(db, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="backend.orchestrator")
    created = await svc.create_service(await _admin(db), _create())
    claimed = await builds.claim_next_build()
    assert await orchestrator.run_build(claimed, lambda *_: _FakeRunner())
    messages = [r.getMessage() for r in caplog.records if r.name == "backend.orchestrator"]
    assert any(f"of service {created.id} succeeded" in m for m in messages), messages


# --- the per-call memory floor --------------------------------------------------

_TOO_MANY = (
    "8 concurrent calls with 2048 MiB give each call 236 MiB; the minimum is 320 MiB. "
    "Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB or more."
)


@pytest.mark.asyncio
async def test_a_service_whose_calls_would_get_less_than_the_floor_is_refused_on_create(db):
    admin = await _admin(db)
    detail = await _refusal(svc.create_service(admin, _create(max_concurrent_calls=8)))
    assert detail["code"] == "max_concurrent_calls_too_high"
    assert detail["field"] == "max_concurrent_calls"
    assert detail["message"] == _TOO_MANY
    # The most it allows is accepted, and the response says what each call gets.
    ok = await svc.create_service(admin, _create(max_concurrent_calls=5))
    assert (ok.max_concurrent_calls_allowed, ok.call_memory_mib) == (5, 377)
    # Nothing was written for the refused one.
    assert (await db.execute(select(func.count()).select_from(Service))).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_patch_that_raises_the_count_past_the_floor_is_refused_with_nothing_written(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create(max_concurrent_calls=2))
    assert created.call_memory_mib == 944
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(max_concurrent_calls=8))
    )
    assert (detail["code"], detail["message"]) == ("max_concurrent_calls_too_high", _TOO_MANY)
    assert (await svc.get_service(created.id)).max_concurrent_calls == 2


@pytest.mark.asyncio
async def test_a_service_saved_above_the_floor_stays_editable_and_says_what_its_calls_get(db):
    """A service created before the floor existed (here: its count set past it directly): an
    edit that leaves the count alone is not refused, a change of the count is judged, and the
    response carries the numbers the page warns with."""
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    row = await db.get(Service, created.id)
    row.max_concurrent_calls = 8
    await db.flush()

    shown = await svc.get_service(created.id)
    assert (shown.max_concurrent_calls, shown.max_concurrent_calls_allowed) == (8, 5)
    assert shown.call_memory_mib == 377  # clamped to the allowed count, never below the floor
    # An edit of something else, and the same count sent again, both pass.
    patched = await svc.update_service(
        admin, created.id, ServicePatch(call_timeout_seconds=30, max_concurrent_calls=8)
    )
    assert (patched.call_timeout_seconds, patched.max_concurrent_calls) == (30, 8)
    # A change of the count is judged: 7 is still too many, 5 is fine.
    detail = await _refusal(
        svc.update_service(admin, created.id, ServicePatch(max_concurrent_calls=7))
    )
    assert detail["code"] == "max_concurrent_calls_too_high"
    lowered = await svc.update_service(admin, created.id, ServicePatch(max_concurrent_calls=5))
    assert lowered.max_concurrent_calls == 5


@pytest.mark.asyncio
async def test_the_memory_is_a_setting_that_carries_more_calls_and_is_judged_with_the_count(db):
    admin = await _admin(db)
    # 8 calls do not fit in the default memory, and do in 2752 MiB.
    big = await svc.create_service(admin, _create(max_concurrent_calls=8, memory_mib=2752))
    assert (big.memory_mib, big.max_concurrent_calls_allowed, big.call_memory_mib) == (
        2752,
        8,
        324,
    )
    # Taking the memory away is refused, naming the numbers; so is a memory outside its bounds.
    detail = await _refusal(svc.update_service(admin, big.id, ServicePatch(memory_mib=2048)))
    assert detail["code"] == "max_concurrent_calls_too_high"
    assert "8 concurrent calls with 2048 MiB" in detail["message"]
    for bad in (1023, 16385):
        detail = await _refusal(svc.update_service(admin, big.id, ServicePatch(memory_mib=bad)))
        assert (detail["code"], detail["field"]) == ("memory_out_of_range", "memory_mib")
    assert (await svc.get_service(big.id)).memory_mib == 2752
    # Both in one patch: judged together.
    both = await svc.update_service(
        admin, big.id, ServicePatch(memory_mib=2048, max_concurrent_calls=5)
    )
    assert (both.memory_mib, both.max_concurrent_calls) == (2048, 5)
    # A new service takes the default memory.
    assert (await svc.create_service(admin, _create())).memory_mib == 2048


@pytest.mark.asyncio
async def test_raising_the_memory_of_a_service_above_the_floor_makes_it_whole(db):
    admin = await _admin(db)
    created = await svc.create_service(admin, _create())
    row = await db.get(Service, created.id)
    row.max_concurrent_calls = 8
    await db.flush()
    shown = await svc.get_service(created.id)
    assert (shown.max_concurrent_calls_allowed, shown.call_memory_mib) == (5, 377)
    fixed = await svc.update_service(admin, created.id, ServicePatch(memory_mib=4096))
    assert (fixed.max_concurrent_calls_allowed, fixed.call_memory_mib) == (12, 492)
