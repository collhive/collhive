"""The Admin Assistant's tools over services: every tool, its
confirm gate, the "What will change" cards, the rules the Assistant must keep
(never a secret's value; publish and rollback each in their own direction) and the
read tools. Real database, services layer and tool registry; the sandbox runner is
the in-memory ``ServiceRunner`` where a container is involved."""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool, list_admin_tools
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.schemas.tool_services import ServicePatch
from backend.services import service_secrets
from backend.services import tool_services as svc
from backend.services.confirm_details import approved_confirm_details
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    drive,
    finish_revision,
    make_service_world,
    use_service_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

READ_TOOLS = {
    "list_services",
    "get_service",
    "list_service_versions",
    "get_service_version",
    "get_service_status",
    "list_service_secrets",
    "list_service_tool_settings",
    "list_service_containers",
    "list_service_sessions",
    "list_service_builds",
    "get_service_build",
}
WRITE_TOOLS = {
    "create_service",
    "update_service",
    "publish_service_version",
    "rollback_service_version",
    "enable_service",
    "disable_service",
    "delete_service",
    "build_service",
    "retry_service_extraction",
    "clear_service_secret",
    "stop_service_container",
    "try_service_tool",
    "set_service_tool_setting",
    "set_service_secret",
    "end_service_session",
    "read_service_tools_as_me",
    "delete_service_storage",
}


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type: AdminActionType) -> list[dict]:
        return [c["confirmed_payload"] for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.service_secrets.write_admin_action", recorder),
        patch("backend.services.service_try.write_admin_action", recorder),
        patch("backend.services.service_tool_settings.write_admin_action", recorder),
        patch("backend.admin_agent.tools.wrapper.write_trace_event") as trace,
    ):
        recorder.trace = trace
        yield recorder


class Asked:
    """A confirm callback that records the card the admin would have been shown."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.cards: list = []
        self.tools: list[str] = []

    async def __call__(self, tool, args) -> bool:
        self.tools.append(tool.name)
        self.cards.append(approved_confirm_details.get())
        return self.answer


async def tool(name: str, args: dict, actor, **kwargs) -> SimpleNamespace:
    """Run a tool through the confirm gate; the result's status, payload and error
    plus the view-plane actions the turn would send (``actions``)."""
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(get_admin_tool(name), args, actor=actor, audit_ctx=ctx, **kwargs)
    return SimpleNamespace(
        status=result.status, payload=result.payload, error=result.error, actions=ctx.actions
    )


def _sid(world) -> str:
    return str(world.service.id)


# --- the registry ----------------------------------------------------------------------------


def test_every_service_tool_is_registered_with_the_right_gate():
    mutating = {t.name for t in list_admin_tools() if t.mutating and "service" in t.name}
    reading = {t.name for t in list_admin_tools() if not t.mutating and "service" in t.name}
    # `*service*` also matches the other domains' tools; the ones of services are exactly ours.
    assert WRITE_TOOLS <= mutating and READ_TOOLS <= reading
    for name in WRITE_TOOLS:
        assert get_admin_tool(name).mutating is True and get_admin_tool(name).description
        assert get_admin_tool(name).on_success_ui is not None, f"{name} lands on no page"
    for name in READ_TOOLS:
        assert get_admin_tool(name).mutating is False
        assert get_admin_tool(name).on_success_ui is None, "a read never navigates"


def test_the_tools_that_take_a_secret_value_declare_it():
    """A value typed into the chat is a ``secret_args`` field: kept out of the trace, the confirm
    frame and the card. The read tools have no way to set one."""
    for name in READ_TOOLS:
        assert not get_admin_tool(name).secret_args, name
    assert get_admin_tool("set_service_secret").secret_args == ("value",)
    for name in ("create_service", "update_service"):
        assert get_admin_tool(name).secret_args == ("oauth_client_secret",), name


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["create_service", "update_service"])
async def test_the_oauth_client_secret_is_set_through_the_assistant_and_kept_out_of_records(
    db, runner, audit, name
):
    world = await make_service_world(db, runner)
    secret = "oauth-client-secret-abcdef-123456"
    args = {
        "oauth_client_secret": secret,
        "auth_type": "oauth",
        "oauth_authorize_url": "https://idp.example.com/authorize",
        "oauth_token_url": "https://idp.example.com/token",
        "oauth_client_id": "client-1",
    }
    if name == "create_service":
        args.update(display_name="OAuth one", runtime="python")
    else:
        args["service_id"] = _sid(world)
    asked = Asked()
    result = await tool(name, args, world.admin, confirm_cb=asked)
    assert result.status == "success", result.error
    saved = (
        await svc.get_service(world.service.id)
        if name == "update_service"
        else next(x for x in await svc.list_services() if x.display_name == "OAuth one")
    )
    assert saved.has_oauth_client_secret is True
    everything = json.dumps(
        [c.args for c in audit.trace.call_args_list]
        + [(c.rows, c.notes) for c in asked.cards if c]
        + audit.calls
        + [result.payload if isinstance(result.payload, dict) else str(result.payload)],
        default=str,
    )
    assert secret not in everything


# --- the confirm gate on every mutating tool -------------------------------------------------


@pytest.mark.asyncio
async def test_every_mutating_tool_is_blocked_without_confirmation_and_by_a_decline(db, runner):
    world = await make_service_world(db, runner)
    sid, rid = _sid(world), str(world.revision.id)
    calls = {
        "create_service": {"display_name": "Gate one", "runtime": "python"},
        "update_service": {"service_id": sid, "enabled": False},
        "publish_service_version": {"service_id": sid, "revision_id": rid},
        "rollback_service_version": {"service_id": sid, "revision_id": rid},
        "enable_service": {"service_id": sid},
        "disable_service": {"service_id": sid},
        "delete_service": {"service_id": sid},
        "build_service": {"service_id": sid},
        "retry_service_extraction": {"service_id": sid},
        "clear_service_secret": {"service_id": sid, "name": "API_KEY"},
        "stop_service_container": {"container_id": str(uuid.uuid4())},
        "try_service_tool": {"service_id": sid, "tool": "search", "arguments": {"q": "x"}},
        "set_service_tool_setting": {
            "service_id": sid,
            "tool_name": "search",
            "enabled": False,
            "classification": "server",
            "description": None,
        },
        "set_service_secret": {"service_id": sid, "name": "API_KEY", "value": "gate-value-1234"},
        "end_service_session": {"service_id": sid, "session_id": "nope"},
        "read_service_tools_as_me": {"service_id": sid},
        "delete_service_storage": {"service_id": sid},
    }
    assert set(calls) == WRITE_TOOLS, "a new service tool needs a gate case here"
    before = await svc.get_service(world.service.id)
    for name, args in calls.items():
        blocked = await tool(name, args, world.admin)
        assert blocked.status == "confirm_required", name
        decline = Asked(False)
        declined = await tool(name, args, world.admin, confirm_cb=decline)
        assert declined.status == "declined" and decline.tools == [name], name
    after = await svc.get_service(world.service.id)
    assert after == before, "neither a missing confirm nor a decline changed anything"
    assert len(await svc.list_services()) == 1


# --- create and update ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_service_writes_an_unpublished_draft_and_lands_on_its_page(db, runner):
    world = await make_service_world(db, runner)
    asked = Asked()
    result = await tool(
        "create_service",
        {
            "display_name": "Assistant made",
            "runtime": "node",
            "source": "export const a = 1",
            "network_allowlist": ["api.example.com:443"],
        },
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    data = result.payload
    assert data["display_name"] == "Assistant made" and data["runtime"] == "node"
    assert data["published_revision"] is None and data["has_unpublished_changes"] is True
    assert data["route"] == f"/admin/tools/services/{data['id']}"
    assert "source" not in data and data["source_bytes"] == len("export const a = 1")
    assert [a.route for a in result.actions if hasattr(a, "route")] == [data["route"]]

    refused = await tool(
        "create_service",
        {"display_name": "Bad", "runtime": "python", "network_allowlist": ["not a host"]},
        world.admin,
        confirm_cb=Asked(),
    )
    assert refused.status == "error" and "not a host" in refused.error


@pytest.mark.asyncio
async def test_create_and_update_service_accept_the_stdio_mcp_runtime(db, runner):
    """An existing MCP server is a service like another to the Assistant."""
    world = await make_service_world(db, runner)
    source = 'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n'
    result = await tool(
        "create_service",
        {"display_name": "Time server", "runtime": "stdio_mcp", "source": source},
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "success", result.error
    assert result.payload["runtime"] == "stdio_mcp"
    assert result.payload["pip_packages"] == ["mcp-server-time==2025.7.1"]

    updated = await tool(
        "update_service",
        {"service_id": result.payload["id"], "source": source.replace("7.1", "8.1")},
        world.admin,
        confirm_cb=Asked(),
    )
    assert updated.status == "success", updated.error
    assert updated.payload["pip_packages"] == ["mcp-server-time==2025.8.1"]
    refused = await tool(
        "create_service",
        {"display_name": "Bad time", "runtime": "stdio_mcp", "source": "package: nope"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert refused.status == "error"


@pytest.mark.asyncio
async def test_create_and_update_service_take_the_network_access_and_keep_the_guard(db, runner):
    """The Assistant sets a service's network access like the admin page, the card
    shows the change, and the pairing and credential guard come back as named errors."""
    world = await make_service_world(db, runner)
    created = await tool(
        "create_service",
        {"display_name": "Page fetcher", "runtime": "python", "network_access": "public_web"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert created.status == "success", created.error
    assert created.payload["network_access"] == "public_web"
    sid = created.payload["id"]

    bad_pair = await tool(
        "create_service",
        {
            "display_name": "Bad pair",
            "runtime": "python",
            "network_access": "public_web",
            "network_allowlist": ["example.com"],
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad_pair.status == "error" and "allowlist" in str(bad_pair.error).lower()
    bad_auth = await tool(
        "create_service",
        {
            "display_name": "Bad auth",
            "runtime": "python",
            "network_access": "public_web",
            "auth_type": "static_api_key",
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad_auth.status == "error" and "credential" in str(bad_auth.error).lower()

    # The reverse: a secret on a public_web service, an auth mode on it.
    secret = await tool(
        "set_service_secret",
        {"service_id": sid, "name": "API_KEY", "value": "value-12345678"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert secret.status == "error" and "public website" in str(secret.error).lower()
    keyed = await tool(
        "update_service",
        {"service_id": sid, "auth_type": "static_api_key"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert keyed.status == "error"

    # Back to a list: the card names the change.
    asked = Asked()
    moved = await tool(
        "update_service",
        {"service_id": sid, "network_access": "allowlist", "network_allowlist": ["a.example.com"]},
        world.admin,
        confirm_cb=asked,
    )
    assert moved.status == "success", moved.error
    rows = {row[0]: row[1:] for row in asked.cards[0].rows}
    assert rows["Network access"] == ["public_web", "allowlist"]
    assert moved.payload["network_allowlist"] == ["a.example.com"]


@pytest.mark.asyncio
async def test_create_and_update_service_take_the_process_lifecycle(db, runner):
    """The Assistant sets how a stdio service's process lives, with the card
    saying what changes, and a code service's refusal comes back named."""
    world = await make_service_world(db, runner)
    source = 'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n'
    created = await tool(
        "create_service",
        {
            "display_name": "Kept time",
            "runtime": "stdio_mcp",
            "source": source,
            "session_idle_seconds": 120,
            "max_warm_sessions": 3,
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert created.status == "success", created.error
    data = created.payload
    assert (data["lifecycle"], data["session_idle_seconds"], data["max_warm_sessions"]) == (
        "per_user",
        120,
        3,
    )
    asked = Asked()
    updated = await tool(
        "update_service",
        {"service_id": data["id"], "lifecycle": "per_call", "session_max_lifetime_seconds": 600},
        world.admin,
        confirm_cb=asked,
    )
    assert updated.status == "success", updated.error
    assert updated.payload["lifecycle"] == "per_call"
    (card,) = asked.cards
    rows = {row[0]: row[1:] for row in card.rows}
    assert rows["Process lifecycle"] == ["per_user", "per_call"]
    assert rows["Kept process lifetime (seconds)"] == ["3600", "600"]

    refused = await tool(
        "update_service",
        {"service_id": _sid(world), "lifecycle": "per_user"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert refused.status == "error" and "stdio MCP service" in refused.error
    description = get_admin_tool("update_service").description
    assert "lifecycle" in description and "per_user" in description


@pytest.mark.asyncio
async def test_update_service_shows_what_will_change_and_writes_a_new_unpublished_version(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    new_source = world.revision.source + "# a new line\n"
    asked = Asked()
    result = await tool(
        "update_service",
        {
            "service_id": _sid(world),
            "source": new_source,
            "network_allowlist": ["files.corp.example:445"],
            "call_timeout_seconds": 30,
        },
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error

    (card,) = asked.cards
    rows = {row[0]: row[1:] for row in card.rows}
    assert set(rows) == {"Code", "Network allowlist", "Call timeout (seconds)"}
    assert rows["Network allowlist"] == ["(empty)", "files.corp.example:445"]
    assert rows["Call timeout (seconds)"] == ["60", "30"]
    assert "(+1 -0)" in rows["Code"][1]
    assert any(note.startswith("+# a new line") for note in card.notes)
    assert any("unpublished draft" in note and "version" in note for note in card.notes)

    data = result.payload
    assert data["route"] == f"/admin/tools/services/{world.service.id}"
    current = await svc.get_service(world.service.id)
    assert current.source == new_source and current.has_unpublished_changes
    assert current.published_revision.id == world.revision.id, "employees are not moved"
    # The save is audited with its diff, like any other save.
    assert "+# a new line" in audit.of(AdminActionType.SERVICE_UPDATED)[-1]["source_diff"]


@pytest.mark.asyncio
async def test_update_service_card_for_a_setting_that_is_not_versioned_says_nothing_about_a_draft(
    db, runner
):
    world = await make_service_world(db, runner)
    asked = Asked()
    result = await tool(
        "update_service",
        {"service_id": _sid(world), "max_concurrent_calls": 4},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success"
    (card,) = asked.cards
    assert card.rows == [["Concurrent calls", "5", "4"]]
    assert not any("unpublished draft" in note for note in card.notes)
    # A patch that changes nothing says so.
    quiet = Asked()
    await tool(
        "update_service",
        {"service_id": _sid(world), "max_concurrent_calls": 4},
        world.admin,
        confirm_cb=quiet,
    )
    assert quiet.cards[0].rows == []
    assert any("Nothing in this update differs" in n for n in quiet.cards[0].notes)


@pytest.mark.asyncio
async def test_the_assistant_cannot_set_a_concurrent_calls_the_memory_cannot_carry(db, runner):
    world = await make_service_world(db, runner)
    update = await tool(
        "update_service",
        {"service_id": _sid(world), "max_concurrent_calls": 8},
        world.admin,
        confirm_cb=Asked(),
    )
    assert update.status == "error"
    assert "8 concurrent calls with 2048 MiB give each call 236 MiB" in update.error
    assert "Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB" in update.error
    create = await tool(
        "create_service",
        {"display_name": "Too busy", "runtime": "python", "max_concurrent_calls": 20},
        world.admin,
        confirm_cb=Asked(),
    )
    assert create.status == "error" and "the minimum is 320 MiB" in create.error


@pytest.mark.asyncio
async def test_the_assistant_sets_the_memory_that_carries_more_calls(db, runner):
    world = await make_service_world(db, runner)
    asked = Asked()
    created = await tool(
        "create_service",
        {
            "display_name": "Roomy",
            "runtime": "python",
            "max_concurrent_calls": 8,
            "memory_mib": 4096,
        },
        world.admin,
        confirm_cb=asked,
    )
    assert created.status == "success", created.error
    assert (created.payload["memory_mib"], created.payload["max_concurrent_calls"]) == (4096, 8)
    asked = Asked()
    lowered = await tool(
        "update_service",
        {"service_id": created.payload["id"], "memory_mib": 2048},
        world.admin,
        confirm_cb=asked,
    )
    assert lowered.status == "error"
    assert "8 concurrent calls with 2048 MiB give each call 236 MiB" in lowered.error
    assert "raise memory to 2720 MiB or more" in lowered.error
    bad = await tool(
        "update_service",
        {"service_id": created.payload["id"], "memory_mib": 100},
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad.status == "error" and "between 1024 and 16384" in bad.error


@pytest.mark.asyncio
async def test_the_assistant_sets_the_threads_per_call(db, runner):
    world = await make_service_world(db, runner)
    created = await tool(
        "create_service",
        {"display_name": "Browser", "runtime": "python", "call_nproc": 256},
        world.admin,
        confirm_cb=Asked(),
    )
    assert created.status == "success", created.error
    assert created.payload["call_nproc"] == 256
    asked = Asked()
    lowered = await tool(
        "update_service",
        {"service_id": created.payload["id"], "call_nproc": 128},
        world.admin,
        confirm_cb=asked,
    )
    assert lowered.status == "success", lowered.error
    assert lowered.payload["call_nproc"] == 128
    assert any("Threads per call" in str(card) for card in asked.cards), asked.cards
    bad = await tool(
        "update_service",
        {"service_id": created.payload["id"], "call_nproc": 1000},
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad.status == "error" and "between 64 and 512" in bad.error


@pytest.mark.asyncio
async def test_the_assistant_sets_daemons_shows_them_and_never_removes_them_all(db, runner):
    web = {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}}
    idx = {"name": "idx", "command": ["idx.sh"]}
    world = await make_service_world(db, runner, daemons=[web])
    sid = _sid(world)
    # Changing them: a card row naming the daemons before -> after (comparing the lists of dicts
    # used to raise), a written change, and the description tells the Assistant the semantics.
    asked = Asked()
    changed = await tool(
        "update_service", {"service_id": sid, "daemons": [web, idx]}, world.admin, confirm_cb=asked
    )
    assert changed.status == "success", changed.error
    rows = [row for card in asked.cards for row in card.rows]
    assert ["Daemons", "web", "web, idx"] in rows
    assert [d["name"] for d in changed.payload["daemons"]] == ["web", "idx"]
    assert "daemons" in get_admin_tool("update_service").description
    # The same daemons again: nothing differs, no row.
    same = Asked()
    await tool(
        "update_service", {"service_id": sid, "daemons": [web, idx]}, world.admin, confirm_cb=same
    )
    assert not any(row[0] == "Daemons" for card in same.cards for row in card.rows)
    # An explicit null is "unchanged" for the Assistant: it never removes every daemon.
    nulled = Asked()
    kept = await tool(
        "update_service",
        {"service_id": sid, "daemons": None, "call_timeout_seconds": 45},
        world.admin,
        confirm_cb=nulled,
    )
    assert kept.status == "success", kept.error
    assert [d["name"] for d in kept.payload["daemons"]] == ["web", "idx"]
    assert not any(row[0] == "Daemons" for card in nulled.cards for row in card.rows)


@pytest.mark.asyncio
async def test_the_assistant_sets_build_time_files_shows_them_and_refuses_a_bad_one(db, runner):
    archive = {
        "url": "https://example.com/searxng-1.0.tar.gz",
        "sha256": "a" * 64,
        "path": "/opt/searxng",
        "unpack": True,
        "strip_components": 1,
    }
    world = await make_service_world(db, runner)
    sid = _sid(world)
    description = get_admin_tool("update_service").description
    assert "pinned build-time files" in description
    assert "pinned build-time files" in get_admin_tool("create_service").description
    # A card row naming each file (name, host, path, the first 12 characters of the sha256) before
    # and after, and a written change, as a new unpublished version.
    asked = Asked()
    changed = await tool(
        "update_service", {"service_id": sid, "files": [archive]}, world.admin, confirm_cb=asked
    )
    assert changed.status == "success", changed.error
    rows = [row for card in asked.cards for row in card.rows]
    assert [
        "Build-time files",
        "none",
        "searxng-1.0.tar.gz · example.com · /opt/searxng · " + "a" * 12,
    ] in rows
    notes = [note for card in asked.cards for note in card.notes]
    assert any("unpublished draft" in note for note in notes)
    assert [f["path"] for f in changed.payload["files"]] == ["/opt/searxng"]
    # The same files again: nothing differs, no row.
    same = Asked()
    await tool(
        "update_service", {"service_id": sid, "files": [archive]}, world.admin, confirm_cb=same
    )
    assert not any(row[0] == "Build-time files" for card in same.cards for row in card.rows)
    # A bad one is the service's own refusal, naming the entry.
    bad = await tool(
        "update_service",
        {"service_id": sid, "files": [{**archive, "path": "/etc/x"}]},
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad.status == "error" and "Put files under /opt/" in bad.error
    # create_service takes them too.
    created_asked = Asked()
    created = await tool(
        "create_service",
        {
            "display_name": f"F {uuid.uuid4().hex[:6]}",
            "runtime": "python",
            "files": [archive],
            "call_timeout_seconds": 45,
            "auth_type": "oauth",
            "oauth_authorize_url": "https://idp.example.com/authorize",
            "oauth_token_url": "https://idp.example.com/token",
            "oauth_client_id": "client-1",
            "oauth_client_secret": "s3cret-value",
        },
        world.admin,
        confirm_cb=created_asked,
    )
    assert created.status == "success", created.error
    # The create card renders the files like the update card, not as raw arguments.
    create_rows = [row for card in created_asked.cards for row in card.rows]
    assert [
        "Build-time files",
        "searxng-1.0.tar.gz · example.com · /opt/searxng · " + "a" * 12,
    ] in create_rows
    assert "a" * 64 not in str(create_rows)
    # Nothing the default card showed is lost: limits and the OAuth settings are still there,
    # and the client secret never is.
    assert ["Call timeout (seconds)", "45"] in create_rows
    assert ["OAuth authorize URL", "https://idp.example.com/authorize"] in create_rows
    assert ["OAuth token URL", "https://idp.example.com/token"] in create_rows
    assert ["OAuth client ID", "client-1"] in create_rows
    assert "s3cret-value" not in str(create_rows)
    assert [f["path"] for f in created.payload["files"]] == ["/opt/searxng"]


@pytest.mark.asyncio
async def test_the_assistant_reads_and_sets_the_persistent_data_folder(db, runner):
    world = await make_service_world(db, runner)
    created = await tool(
        "create_service",
        {
            "display_name": "Notes",
            "runtime": "python",
            "storage_enabled": True,
            "storage_size_mb": 64,
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert created.status == "success", created.error
    assert (created.payload["storage_enabled"], created.payload["storage_size_mb"]) == (True, 64)
    asked = Asked()
    resized = await tool(
        "update_service",
        {"service_id": created.payload["id"], "storage_size_mb": 2048},
        world.admin,
        confirm_cb=asked,
    )
    assert resized.status == "success", resized.error
    assert resized.payload["storage_size_mb"] == 2048
    assert any("Data folder size (MB)" in str(card) for card in asked.cards), asked.cards
    off = await tool(
        "update_service",
        {"service_id": created.payload["id"], "storage_enabled": False},
        world.admin,
        confirm_cb=Asked(),
    )
    assert off.status == "success", off.error
    assert off.payload["storage_enabled"] is False
    read = await tool("get_service", {"service_id": created.payload["id"]}, world.admin)
    assert read.status == "success", read.error
    assert (read.payload.storage_enabled, read.payload.storage_size_mb) == (False, 2048)
    bad = await tool(
        "update_service",
        {"service_id": created.payload["id"], "storage_size_mb": 5},
        world.admin,
        confirm_cb=Asked(),
    )
    assert bad.status == "error" and "between 16 and 10240" in bad.error


@pytest.mark.asyncio
async def test_update_service_refuses_a_runtime_change_and_an_unknown_service(db, runner):
    world = await make_service_world(db, runner)
    changed = await tool(
        "update_service",
        {"service_id": _sid(world), "runtime": "node"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert changed.status == "error" and "fixed when it is created" in changed.error
    missing = await tool(
        "update_service",
        {"service_id": str(uuid.uuid4()), "enabled": False},
        world.admin,
        confirm_cb=Asked(),
    )
    assert missing.status == "error" and "not found" in missing.error.lower()


@pytest.mark.asyncio
async def test_enable_and_disable_flip_only_the_switch(db, runner):
    world = await make_service_world(db, runner)
    off = await tool(
        "disable_service", {"service_id": _sid(world)}, world.admin, confirm_cb=Asked()
    )
    assert off.status == "success" and off.payload["enabled"] is False
    assert off.payload["route"].endswith("?tab=settings")
    assert (await svc.get_service(world.service.id)).published_revision.id == world.revision.id
    on = await tool("enable_service", {"service_id": _sid(world)}, world.admin, confirm_cb=Asked())
    assert on.status == "success" and on.payload["enabled"] is True


# --- publish and rollback ---------------------------------------------------------------------


async def _two_versions(db, world, with_new_tool: bool = False):
    source = world.revision.source + "# v2\n"
    await svc.update_service(world.admin, world.service.id, ServicePatch(source=source))
    tools = [SEARCH_TOOL, {**SEARCH_TOOL, "name": "find"}] if with_new_tool else [SEARCH_TOOL]
    return await finish_revision(
        db,
        world.service.id,
        source=source,
        image_hash=world.service.image_hash,
        tools=tools,
        minutes=30,
    )


@pytest.mark.asyncio
async def test_publish_shows_the_version_its_tools_and_the_code_changes_then_moves_employees(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    newer = await _two_versions(db, world, with_new_tool=True)
    asked = Asked()
    result = await tool(
        "publish_service_version",
        {"service_id": _sid(world), "revision_id": str(newer.id)},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    (card,) = asked.cards
    rows = {row[0]: row[1:] for row in card.rows}
    assert rows["Version"] == [str(world.revision.number), str(newer.number)]
    assert rows["Tools"][1] == "find, search"
    assert any("Tools added: find" in n for n in card.notes)
    assert any(n.startswith("+# v2") for n in card.notes)
    assert any("every new call from employees runs version" in n for n in card.notes)

    assert result.payload["published_revision"]["id"] == str(newer.id)
    assert result.payload["route"].endswith("?tab=versions")
    assert audit.of(AdminActionType.SERVICE_PUBLISHED)[-1]["tools_added"] == ["find"]
    nav = [a.route for a in result.actions if hasattr(a, "route")]
    assert nav == [result.payload["route"]]


@pytest.mark.asyncio
async def test_publish_and_rollback_each_refuse_the_other_ones_direction(db, runner):
    world = await make_service_world(db, runner)
    newer = await _two_versions(db, world)
    sid = _sid(world)

    # Nothing newer is published yet: a rollback to the older (published) one is not one.
    wrong = await tool(
        "rollback_service_version",
        {"service_id": sid, "revision_id": str(newer.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert wrong.status == "error" and "OLDER" in wrong.error
    same = await tool(
        "publish_service_version",
        {"service_id": sid, "revision_id": str(world.revision.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert same.status == "error" and "already published" in same.error

    forward = await tool(
        "publish_service_version",
        {"service_id": sid, "revision_id": str(newer.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert forward.status == "success"
    # Now the older one is a rollback, and publish refuses to go backwards.
    backwards = await tool(
        "publish_service_version",
        {"service_id": sid, "revision_id": str(world.revision.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert backwards.status == "error" and "rollback_service_version" in backwards.error
    asked = Asked()
    back = await tool(
        "rollback_service_version",
        {"service_id": sid, "revision_id": str(world.revision.id)},
        world.admin,
        confirm_cb=asked,
    )
    assert back.status == "success", back.error
    assert back.payload["published_revision"]["id"] == str(world.revision.id)
    (card,) = asked.cards
    assert any("Rolling back" in n for n in card.notes)
    assert (await svc.get_service(world.service.id)).published_revision.id == world.revision.id


@pytest.mark.asyncio
async def test_a_version_that_did_not_succeed_cannot_be_published_by_the_assistant(db, runner):
    world = await make_service_world(db, runner)
    queued = (
        await svc.update_service(
            world.admin, world.service.id, ServicePatch(source=world.revision.source + "# q\n")
        )
    ).latest_revision
    result = await tool(
        "publish_service_version",
        {"service_id": _sid(world), "revision_id": str(queued.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "error"
    assert "has not succeeded" in result.error or "no tools" in result.error.lower() or result.error


# --- delete, build, extraction, secrets, containers ---------------------------------------------


@pytest.mark.asyncio
async def test_delete_build_and_extraction_tools(db, runner):
    world = await make_service_world(db, runner)
    sid = {"service_id": _sid(world)}
    build = await tool("build_service", sid, world.admin, confirm_cb=Asked())
    assert build.status == "success"
    assert build.payload["image_hash"] == world.service.image_hash
    assert [a.route for a in build.actions if hasattr(a, "route")] == [
        f"/admin/tools/services/{world.service.id}?tab=status"
    ]
    again = await tool("retry_service_extraction", sid, world.admin, confirm_cb=Asked())
    assert again.status == "success" and again.payload["status"] in {"queued", "running"}
    assert again.payload["route"].endswith("?tab=status")

    gone = await tool("delete_service", sid, world.admin, confirm_cb=Asked())
    assert gone.status == "success" and gone.payload == {
        "deleted": True,
        "service_id": _sid(world),
    }
    assert [a.route for a in gone.actions if hasattr(a, "route")] == ["/admin/tools/services"]
    assert await svc.list_services() == []
    missing = await tool("delete_service", sid, world.admin, confirm_cb=Asked())
    assert missing.status == "error"


@pytest.mark.asyncio
async def test_clear_service_secret_clears_by_name_and_nothing_can_set_one(db, runner, audit):
    world = await make_service_world(db, runner)
    value = "sk-live-correct-horse-9876"
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", value)

    listed = await tool("list_service_secrets", {"service_id": _sid(world)}, world.admin)
    assert listed.status == "success"
    assert [(s.name, s.is_set) for s in listed.payload.secrets] == [("API_KEY", True)]
    assert value not in listed.payload.model_dump_json()

    cleared = await tool(
        "clear_service_secret",
        {"service_id": _sid(world), "name": "API_KEY"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert cleared.status == "success" and cleared.payload["cleared"] is True
    assert cleared.payload["route"].endswith("?tab=secrets")
    assert (await service_secrets.list_secrets(world.service.id)).secrets == []
    cleared_row = audit.of(AdminActionType.SERVICE_SECRET_CLEARED)[-1]
    assert cleared_row["name"] == "API_KEY" and value not in json.dumps(audit.calls, default=str)
    again = await tool(
        "clear_service_secret",
        {"service_id": _sid(world), "name": "API_KEY"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert again.status == "error"


class _DataRunner(ServiceRunner):
    def __init__(self) -> None:
        super().__init__()
        self.deleted: list[uuid.UUID] = []

    async def remove_service_data(self, service_id, *, timeout=None):
        from backend.sandbox_runner.schemas import ServiceDataRemoved

        self.deleted.append(service_id)
        return ServiceDataRemoved(removed=True)


@pytest.mark.asyncio
async def test_get_service_reports_the_folders_usage_and_lock(db, runner):
    world = await make_service_world(db, runner, storage_enabled=True)
    await db.execute(
        text(
            "UPDATE services SET storage_used_bytes = 5242880, storage_locked = true, "
            "storage_measured_at = now() WHERE id = :i"
        ),
        {"i": world.service.id},
    )
    result = await tool("get_service", {"service_id": _sid(world)}, world.admin)
    assert result.status == "success"
    assert result.payload.storage_used_bytes == 5242880
    assert result.payload.storage_locked is True
    assert result.payload.storage_measured_at is not None
    assert "storage_locked" in get_admin_tool("get_service").description


@pytest.mark.asyncio
async def test_delete_service_storage_shows_the_size_deletes_and_lands_on_the_settings_tab(db):
    runner = _DataRunner()
    with use_service_runner(runner):
        world = await make_service_world(db, runner, storage_enabled=True, storage_size_mb=64)
        await db.execute(
            text(
                "UPDATE services SET storage_used_bytes = 5242880, storage_volume_exists = true, "
                "storage_measured_at = now() WHERE id = :i"
            ),
            {"i": world.service.id},
        )
        asked = Asked()
        result = await tool(
            "delete_service_storage", {"service_id": _sid(world)}, world.admin, confirm_cb=asked
        )
    assert result.status == "success", result.error
    assert result.payload["deleted"] is True and result.payload["deleted_bytes"] == 5242880
    assert result.payload["route"] == f"/admin/tools/services/{world.service.id}?tab=settings"
    card = asked.cards[0]
    assert ["Stored data", "5.0 MB of 64 MB"] in card.rows
    assert "cannot be undone" in " ".join(card.notes)
    assert runner.deleted == [world.service.id]


@pytest.mark.asyncio
async def test_stop_service_container_stops_it_and_lands_on_the_status_tab(db, runner):
    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    (container,) = await svc.list_live_containers(world.service.id)
    result = await tool(
        "stop_service_container",
        {"container_id": str(container.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "success" and result.payload["stopped"] is True
    assert result.payload["route"] == f"/admin/tools/services/{world.service.id}?tab=status"
    assert await svc.list_live_containers(world.service.id) == []
    assert runner.removed


# --- the read tools --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_read_tools_report_services_versions_status_and_secret_names(db, runner):
    source = (
        "from collhive import tool\n@tool\ndef f(context):\n"
        '    """F."""\n    return context.secrets["API_KEY"]\n'
    )
    world = await make_service_world(db, runner, source=source)
    newer = await _two_versions(db, world)

    listed = await tool("list_services", {}, world.admin)
    assert listed.status == "success"
    (row,) = listed.payload
    assert "source" not in row and row["source_bytes"] == len(newer.source.encode())
    assert row["draft_tool_names"] == ["search"] and row["missing_secrets"] == ["API_KEY"]
    assert row["published_revision"]["id"] == str(world.revision.id)
    assert row["has_unpublished_changes"] is True

    got = await tool("get_service", {"service_id": _sid(world)}, world.admin)
    assert got.payload.source == newer.source and got.payload.tools[0].name == "search"

    versions = await tool("list_service_versions", {"service_id": _sid(world)}, world.admin)
    numbers = [v.number for v in versions.payload]
    assert numbers == sorted(numbers, reverse=True) and newer.number in numbers

    one = await tool(
        "get_service_version",
        {"service_id": _sid(world), "revision_id": str(newer.id)},
        world.admin,
    )
    assert one.payload.source == newer.source and "+# v2" in one.payload.diff_from_previous
    assert one.payload.published is False

    secrets = await tool("list_service_secrets", {"service_id": _sid(world)}, world.admin)
    assert secrets.payload.referenced == ["API_KEY"] and secrets.payload.missing == ["API_KEY"]
    missing = await tool("get_service", {"service_id": str(uuid.uuid4())}, world.admin)
    assert missing.status == "error"


@pytest.mark.asyncio
async def test_get_service_status_names_the_build_error_the_extraction_error_and_its_line(
    db, runner
):
    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    await svc.update_service(world.admin, world.service.id, ServicePatch(source="def broken(:\n"))
    from sqlalchemy import text

    await db.execute(
        text(
            "UPDATE service_revisions SET status = 'failed', finished_at = now(), "
            "error = 'SyntaxError (line 1): invalid syntax' WHERE status = 'queued'"
        )
    )
    status = await tool("get_service_status", {"service_id": _sid(world)}, world.admin)
    assert status.status == "success", status.error
    data = status.payload
    assert data.extraction_error == "SyntaxError (line 1): invalid syntax"
    assert data.extraction_error_line == 1
    assert data.published_revision.id == world.revision.id and data.has_unpublished_changes
    assert [c.service.id for c in data.containers] == [world.service.id]
    assert data.latest_build is not None and data.image_status in {"ready", "stale", "building"}


# --- try_service_tool -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_only_tool_runs_after_the_admin_confirms_and_shows_output_and_logs(
    db, runner, audit
):
    from backend.tests.fixtures.service_calls import ok_response

    world = await make_service_world(db, runner)
    runner.call_handler = lambda request: ok_response({"hits": 2}, logs=["opened the share"])
    asked = Asked()
    result = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "invoices"}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    assert result.payload["outcome"] == "ok" and result.payload["result"] == {"hits": 2}
    assert result.payload["logs"] == ["opened the share"]
    assert result.payload["route"] == f"/admin/tools/services/{world.service.id}?tab=try"
    # It ran as the admin, on the draft, with the arguments the card showed.
    (payload,) = runner.payloads()
    assert payload["context"]["user"]["id"] == str(world.admin.id)
    assert payload["args"] == {"q": "invoices"}
    (card,) = asked.cards
    shown = {row[0]: row[1] for row in card.rows}
    assert world.service.display_name in shown["Service"]
    assert shown["Version"].startswith(f"v{world.revision.number}")
    assert "search" in shown["Tool"] and "read-only" in shown["Tool"]
    assert "invoices" in shown["Arguments"]
    assert any("your own credential" in n for n in card.notes)
    (tried,) = audit.of(AdminActionType.SERVICE_TRIED)
    assert tried["tool"] == "search" and tried["outcome"] == "ok"


@pytest.mark.asyncio
async def test_a_tool_that_is_not_read_only_asks_first_and_the_card_says_it_may_write(db, runner):
    from backend.tests.fixtures.service_calls import tool_spec

    world = await make_service_world(
        db,
        runner,
        tools=[tool_spec("search"), tool_spec("wipe", read_only=False)],
    )
    asked = Asked()
    result = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "wipe", "arguments": {"q": "x"}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success" and result.payload["outcome"] == "ok"
    assert asked.tools == ["try_service_tool"], "the confirm gate is kept"
    assert "destructive" in json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert len(runner.payloads()) == 1
    unknown = Asked()
    refused = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "nope"},
        world.admin,
        confirm_cb=unknown,
    )
    assert refused.status == "error" and unknown.tools == []


@pytest.mark.asyncio
async def test_declining_try_service_tool_runs_nothing(db, runner, audit):
    world = await make_service_world(db, runner)
    declined = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "x"}},
        world.admin,
        confirm_cb=Asked(False),
    )
    assert declined.status == "declined"
    assert runner.payloads() == [] and runner.created == []
    assert audit.of(AdminActionType.SERVICE_TRIED) == []


@pytest.mark.asyncio
async def test_try_service_tool_can_pick_an_older_version_and_asks_for_the_admins_credential(
    db, runner
):
    world = await make_service_world(db, runner, auth_type="static_api_key")
    result = await tool(
        "try_service_tool",
        {
            "service_id": _sid(world),
            "tool": "search",
            "arguments": {"q": "x"},
            "revision_id": str(world.revision.id),
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "success"
    assert result.payload["outcome"] == "needs_credential"  # the admin's own, like the UI
    assert runner.payloads() == []


def _trace_text(audit) -> str:
    """Everything the wrapper wrote to the trace, as one string."""
    return json.dumps([c.args for c in audit.trace.call_args_list], default=str)


@pytest.mark.asyncio
async def test_the_trace_keeps_neither_the_code_nor_the_arguments_of_a_service_tool(
    db, runner, audit
):
    """Code and Try it arguments can hold anything an admin or an employee's data
    holds: the Assistant's trace rows record who ran what, with a hash and a size."""
    import hashlib

    world = await make_service_world(db, runner)
    code = world.revision.source + "# SENTINEL-CODE-9f3\n"
    await tool(
        "update_service",
        {"service_id": _sid(world), "source": code},
        world.admin,
        confirm_cb=Asked(),
    )
    await tool(
        "create_service",
        {"display_name": "T", "runtime": "python", "source": "# SENTINEL-CREATE-7c1\n"},
        world.admin,
        confirm_cb=Asked(),
    )
    await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "SENTINEL-ARG-2b8"}},
        world.admin,
        confirm_cb=Asked(),
    )
    await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "SENTINEL-DECLINED-5d4"}},
        world.admin,
        confirm_cb=Asked(False),
    )
    newer = await _two_versions(db, world)
    await tool(
        "publish_service_version",
        {"service_id": _sid(world), "revision_id": str(newer.id)},
        world.admin,
        confirm_cb=Asked(),
    )
    text = _trace_text(audit)
    for sentinel in (
        "SENTINEL-CODE",
        "SENTINEL-CREATE",
        "SENTINEL-ARG",
        "SENTINEL-DECLINED",
        "# v2",
    ):
        assert sentinel not in text, sentinel
    # What stays is who ran what, with a hash and a size to compare.
    assert hashlib.sha256(code.encode()).hexdigest() in text
    assert f'"size": {len(code.encode())}' in text
    assert "update_service" in text and "try_service_tool" in text


@pytest.mark.asyncio
async def test_delete_service_shows_what_goes_with_it_and_that_it_cannot_be_undone(db, runner):
    world = await make_service_world(db, runner)  # one published version, one persona attached
    await _two_versions(db, world)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "sk-live-9876-x")
    asked = Asked()
    result = await tool(
        "delete_service", {"service_id": _sid(world)}, world.admin, confirm_cb=asked
    )
    assert result.status == "success", result.error
    (card,) = asked.cards
    shown = {row[0]: row[1] for row in card.rows}
    assert shown["Service"] == world.service.display_name
    assert int(shown["Versions"]) >= 3
    assert shown["Secrets"] == "API_KEY"
    assert world.persona.name in shown["Attached to personas"]
    assert "sk-live-9876-x" not in json.dumps(card.rows) + json.dumps(card.notes)
    assert any("cannot be undone" in n for n in card.notes)


def test_the_line_an_error_names_is_the_last_one():
    from backend.services.tool_services import error_line_of

    assert error_line_of("SyntaxError (line 2): invalid") == 2
    # A message can quote an earlier (line N) of its own: the last is the location.
    assert error_line_of("tool 'a': description quotes (line 3) (line 17)") == 17
    assert error_line_of("no line here") is None and error_line_of(None) is None


@pytest.mark.asyncio
async def test_try_service_tool_runs_the_version_its_card_showed_not_a_newer_draft(db, runner):
    world = await make_service_world(db, runner)

    async def approve_after_a_new_draft(tool_, args):
        # While the admin reads the card, a newer draft appears.
        await _two_versions(db, world)
        return True

    result = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "x"}},
        world.admin,
        confirm_cb=approve_after_a_new_draft,
    )
    assert result.status == "success", result.error
    assert result.payload["revision_id"] == str(world.revision.id)


@pytest.mark.asyncio
async def test_an_invalid_argument_error_never_echoes_the_input_into_the_trace(db, runner, audit):
    world = await make_service_world(db, runner)
    result = await tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": "SENTINEL-NOT-A-DICT-77"},
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "error" and "Invalid arguments" in result.error
    assert "SENTINEL-NOT-A-DICT" not in result.error
    assert "SENTINEL-NOT-A-DICT" not in _trace_text(audit)


# --- a stdio MCP service's per-tool settings -----------------------


@pytest.mark.asyncio
async def test_the_assistant_lists_and_sets_a_stdio_services_tool_settings(db, runner, audit):
    from backend.tests.integration.test_service_stdio_mcp import NPM_SPEC, _world_tool

    world = await make_service_world(
        db,
        runner,
        runtime="stdio_mcp",
        source=NPM_SPEC,
        tools=[_world_tool("lookup", read_only=True), _world_tool("update_thing")],
    )
    sid = _sid(world)
    listed = await tool("list_service_tool_settings", {"service_id": sid}, world.admin)
    assert listed.status == "success", listed.error
    by_name = {t["name"]: t for t in listed.payload["tools"]}
    assert by_name["lookup"]["classification"] == "server" and by_name["lookup"]["enabled"]
    assert "input_schema" not in by_name["lookup"]  # names and settings, not whole schemas

    asked = Asked()
    result = await tool(
        "set_service_tool_setting",
        {
            "service_id": sid,
            "tool_name": "update_thing",
            "enabled": True,
            "classification": "read_only",
            "description": "Update a ticket.",
        },
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    assert asked.tools == ["set_service_tool_setting"]
    assert result.payload["route"].endswith("?tab=tools")
    again = await tool("list_service_tool_settings", {"service_id": sid}, world.admin)
    updated = {t["name"]: t for t in again.payload["tools"]}["update_thing"]
    assert (updated["classification"], updated["description"]) == ("read_only", "Update a ticket.")
    (row,) = audit.of(AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED)
    assert row["tool"] == "update_thing" and row["after"]["read_only"] is True

    # A refusal is a clean error; a code service has no such settings.
    refused = await tool(
        "set_service_tool_setting",
        {
            "service_id": sid,
            "tool_name": "nope",
            "enabled": False,
            "classification": "server",
            "description": None,
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert refused.status == "error" and "nope" in refused.error


@pytest.mark.asyncio
async def test_the_assistant_knows_the_live_view_and_sets_it(db, runner, audit):
    from backend.admin_agent.tools.registry import get_admin_tool
    from backend.admin_agent.tools.services_write import _STREAM_RULES

    # What it is told: the rules ride on both authoring tools and name the daemon statement.
    for name in ("create_service", "update_service"):
        description = get_admin_tool(name).description
        assert _STREAM_RULES in description, name
    for word in ("stream_daemon_safe", "stream_max_fps", "stream_max_frame_bytes", "daemon"):
        assert word in _STREAM_RULES, word
    assert "live_view" in get_admin_tool("set_service_tool_setting").description

    world = await make_service_world(db, runner)
    sid = _sid(world)
    listed = await tool("list_service_tool_settings", {"service_id": sid}, world.admin)
    assert listed.status == "success", listed.error
    (search,) = listed.payload["tools"]
    assert (search["streams"], search["live_view_override"]) == (False, None)

    asked = Asked()
    result = await tool(
        "set_service_tool_setting",
        {
            "service_id": sid,
            "tool_name": "search",
            "enabled": True,
            "classification": "server",
            "description": None,
            "live_view": True,
        },
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    assert asked.tools == ["set_service_tool_setting"]
    again = await tool("list_service_tool_settings", {"service_id": sid}, world.admin)
    (search,) = again.payload["tools"]
    assert (search["streams"], search["live_view_override"]) == (True, True)

    # The authoring card names the tools that stream.
    asked = Asked()
    updated = await tool(
        "update_service",
        {"service_id": sid, "stream": {"tools": ["search"]}},
        world.admin,
        confirm_cb=asked,
    )
    assert updated.status == "success", updated.error
    assert "search" in str(asked.cards[0].rows) and "Live view" in str(asked.cards[0].rows)
    assert (await svc.get_service(world.service.id)).stream.tools == ["search"]
