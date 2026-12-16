"""The Admin Assistant's tools that complete the Services pages: the
containers, kept processes, builds, a secret's value (set through chat, never kept), Read tools as
me, and Try it on any tool. Real database, services layer and tool registry; the sandbox runner is
the in-memory ``ServiceRunner``."""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.schemas.tool_services import ServicePatch
from backend.services import me as me_service
from backend.services import service_secrets
from backend.services import tool_services as svc
from backend.tests.fixtures.assistant_tools import Asked, capture_admin_actions, run_tool
from backend.tests.fixtures.persona_access import connect
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    use_service_runner,
)
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

SPEC = (
    'package: "mcp-server-time==2026.10.28"\n'
    'command: ["mcp-server-time"]\n'
    "env:\n"
    '  TOKEN: "{{ credential.value }}"\n'
)
STDIO_TOOL = {
    "name": "get_current_time",
    "description": "The time.",
    "input_schema": {
        "type": "object",
        "properties": {"timezone": {"type": "string"}},
        "additionalProperties": True,
    },
    "read_only": True,
    "destructive": False,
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


@pytest.fixture(autouse=True)
def audit():
    with (
        capture_admin_actions() as recorder,
        patch("backend.admin_agent.tools.wrapper.write_trace_event") as trace,
    ):
        recorder.trace = trace
        yield recorder


def _sid(world) -> str:
    return str(world.service.id)


async def _stdio_world(db, runner):
    return await make_service_world(
        db,
        runner,
        tools=[STDIO_TOOL],
        runtime="stdio_mcp",
        source=SPEC,
        auth_type="static_api_key",
    )


# --- containers, kept processes, builds --------------------------------------------------------


@pytest.mark.asyncio
async def test_list_service_containers_lists_the_live_ones_and_filters_by_service(db, runner):
    world = await make_service_world(db, runner)
    other = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    await drive(other, db, {"q": "x"})

    everything = await run_tool("list_service_containers", {}, world.admin)
    assert everything.status == "success" and len(everything.data) == 2
    one = await run_tool("list_service_containers", {"service_id": _sid(world)}, world.admin)
    assert [c["service"]["id"] for c in one.data] == [_sid(world)]
    assert one.data[0]["status"] in {"starting", "running"}


@pytest.mark.asyncio
async def test_a_per_user_services_kept_processes_are_listed_and_can_be_ended(db, runner, audit):
    world = await _stdio_world(db, runner)
    employee = await make_user(db)
    await connect(db, employee.id, world.persona.id)
    await me_service.set_static_credential(employee.id, world.service.id, "cred-one-aaaaaaaa")
    await drive(world, db, {"timezone": "UTC"}, tool="get_current_time", user=employee)

    listed = await run_tool("list_service_sessions", {"service_id": _sid(world)}, world.admin)
    assert listed.status == "success" and len(listed.data) == 1
    session = listed.data[0]
    assert session["user"]["id"] == str(employee.id) and session["requests"] == 1
    assert "cred-one-aaaaaaaa" not in json.dumps(listed.data)

    args = {"service_id": _sid(world), "session_id": session["id"]}
    declined = Asked(False)
    assert (
        await run_tool("end_service_session", args, world.admin, confirm_cb=declined)
    ).status == "declined"
    assert not runner.ended_sessions, "a decline ends nothing"

    asked = Asked()
    ended = await run_tool("end_service_session", args, world.admin, confirm_cb=asked)
    assert ended.status == "success" and ended.data["ended"] is True
    assert ended.data["route"].endswith("?tab=status")
    card = asked.cards[0]
    assert employee.email in json.dumps(card.rows), "the card names whose process it ends"
    assert len(runner.ended_sessions) == 1
    assert audit.of(AdminActionType.SERVICE_SESSION_ENDED)
    again = await run_tool("end_service_session", args, world.admin, confirm_cb=Asked())
    assert again.status == "success" and again.data["ended"] is False


@pytest.mark.asyncio
async def test_the_assistant_reads_a_services_daemons_and_restarts_them_after_a_confirm(
    db, runner, audit
):
    web = {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}}
    world = await make_service_world(db, runner, daemons=[web])
    await drive(world, db, {"q": "x"})

    read = await run_tool("get_service_daemons", {"service_id": _sid(world)}, world.admin)
    assert read.status == "success"
    assert [d["definition"]["name"] for d in read.data["daemons"]] == ["web"]

    args = {"service_id": _sid(world)}
    declined = Asked(False)
    assert (
        await run_tool("restart_service_daemons", args, world.admin, confirm_cb=declined)
    ).status == "declined"
    assert not audit.of(AdminActionType.SERVICE_DAEMONS_RESTARTED), "a decline restarts nothing"

    asked = Asked()
    done = await run_tool("restart_service_daemons", args, world.admin, confirm_cb=asked)
    assert done.status == "success" and done.data["containers_ended"] == 1
    assert done.data["route"].endswith("?tab=status")
    assert "web" in json.dumps(asked.cards[0].rows)
    assert audit.of(AdminActionType.SERVICE_DAEMONS_RESTARTED)


@pytest.mark.asyncio
async def test_the_restart_card_lists_the_published_daemons_not_the_drafts(db, runner):
    web = {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}}
    world = await make_service_world(db, runner, daemons=[web])
    await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(daemons=[{"name": "draftonly", "command": ["d.sh"]}]),
    )
    asked = Asked()
    await run_tool(
        "restart_service_daemons", {"service_id": _sid(world)}, world.admin, confirm_cb=asked
    )
    rows = json.dumps(asked.cards[0].rows)
    assert "web" in rows and "draftonly" not in rows


@pytest.mark.asyncio
async def test_the_session_tools_refuse_an_unknown_service(db, runner):
    world = await make_service_world(db, runner)
    missing = {"service_id": str(uuid.uuid4())}
    assert (await run_tool("list_service_sessions", missing, world.admin)).status == "error"
    ended = await run_tool(
        "end_service_session", {**missing, "session_id": "x"}, world.admin, confirm_cb=Asked()
    )
    assert ended.status == "error"


@pytest.mark.asyncio
async def test_build_tools_list_and_read_a_build(db, runner):
    world = await make_service_world(db, runner)
    queued = await svc.request_service_build(world.admin, world.service.id)
    listed = await run_tool("list_service_builds", {"service_id": _sid(world)}, world.admin)
    assert listed.status == "success" and str(queued.id) in {b["id"] for b in listed.data}
    got = await run_tool(
        "get_service_build",
        {"service_id": _sid(world), "build_id": str(queued.id)},
        world.admin,
    )
    assert got.status == "success" and got.data["id"] == str(queued.id)
    wrong = await run_tool(
        "get_service_build",
        {"service_id": _sid(world), "build_id": str(uuid.uuid4())},
        world.admin,
    )
    assert wrong.status == "error"


# --- a secret's value, set through the chat ----------------------------------------------------

SECRET = "sk-live-correct-horse-battery-9876"


def _everything_recorded(audit, asked: Asked, result) -> str:
    """Every place a value could leak to: the trace rows, the admin-action rows, the confirm
    card, the confirm frame's arguments and the tool's result."""
    from backend.admin_agent.tools.registry import get_admin_tool
    from backend.api.admin.agent_ws import _humanize_confirm_args

    parts = [
        json.dumps([c.args for c in audit.trace.call_args_list], default=str),
        audit.everything(),
        json.dumps(
            [(c.rows, c.notes, c.columns) for c in asked.cards if c is not None], default=str
        ),
        json.dumps(
            [
                _humanize_confirm_args(a, get_admin_tool(t).secret_args)
                for t, a in zip(asked.tools, asked.args, strict=True)
            ],
            default=str,
        ),
        json.dumps(result.data, default=str),
        result.error or "",
    ]
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_set_service_secret_stores_the_value_and_keeps_it_out_of_every_record(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    asked = Asked()
    args = {"service_id": _sid(world), "name": "API_KEY", "value": SECRET}
    result = await run_tool("set_service_secret", args, world.admin, confirm_cb=asked)

    assert result.status == "success", result.error
    assert result.data["name"] == "API_KEY" and result.data["route"].endswith("?tab=secrets")
    assert (await service_secrets.load_values(world.service.id)) == {"API_KEY": SECRET}
    assert audit.of(AdminActionType.SERVICE_SECRET_SET)[-1]["name"] == "API_KEY"

    leaked = _everything_recorded(audit, asked, result)
    assert SECRET not in leaked
    # The card says what will happen without the value: a length, not the characters.
    (card,) = asked.cards
    assert [row[0] for row in card.rows][:2] == ["Service", "Secret"]
    assert f"{len(SECRET)} characters" in json.dumps(card.rows)
    # The trace keeps only the length, not even a hash of the value.
    traced = [c.args[4] for c in audit.trace.call_args_list]
    assert any(
        p.get("args", {}).get("value") == {"redacted": True, "length": len(SECRET)} for p in traced
    )
    assert "sha256" not in json.dumps(traced)
    # And the wrapper noted the value for the end-of-turn scrub.


@pytest.mark.asyncio
async def test_set_service_secret_that_replaces_says_so_and_a_decline_stores_nothing(
    db, runner, audit
):
    world = await make_service_world(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "old-value-1234")
    args = {"service_id": _sid(world), "name": "API_KEY", "value": SECRET}

    declined = Asked(False)
    blocked = await run_tool("set_service_secret", args, world.admin)
    assert blocked.status == "confirm_required"
    out = await run_tool("set_service_secret", args, world.admin, confirm_cb=declined)
    assert out.status == "declined"
    assert (await service_secrets.load_values(world.service.id)) == {"API_KEY": "old-value-1234"}

    asked = Asked()
    done = await run_tool("set_service_secret", args, world.admin, confirm_cb=asked)
    assert done.status == "success"
    assert "replaces" in json.dumps(asked.cards[0].rows + [asked.cards[0].notes]).lower()
    assert (await service_secrets.load_values(world.service.id)) == {"API_KEY": SECRET}
    assert SECRET not in _everything_recorded(audit, asked, done)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"name": "lower_case", "value": SECRET},
        {"name": "API_KEY", "value": ""},
        {"name": "API_KEY", "value": SECRET + "\x00"},
        {"name": "API_KEY", "value": SECRET * 400},
    ],
)
async def test_a_refused_secret_is_an_error_that_does_not_echo_the_value(db, runner, audit, args):
    world = await make_service_world(db, runner)
    asked = Asked()
    result = await run_tool(
        "set_service_secret", {"service_id": _sid(world), **args}, world.admin, confirm_cb=asked
    )
    assert result.status == "error" and result.error
    assert SECRET not in _everything_recorded(audit, asked, result)
    assert await service_secrets.load_values(world.service.id) == {}


@pytest.mark.asyncio
async def test_the_wrapper_notes_a_secret_value_for_the_end_of_turn_scrub(db, runner):
    from backend.admin_agent.tools.wrapper import turn_secret_values

    world = await make_service_world(db, runner)
    sink: list[str] = []
    token = turn_secret_values.set(sink)
    try:
        await run_tool(
            "set_service_secret",
            {"service_id": _sid(world), "name": "API_KEY", "value": SECRET},
            world.admin,
            confirm_cb=Asked(False),
        )
    finally:
        turn_secret_values.reset(token)
    assert sink == [SECRET], "even a declined call's value is scrubbed from the turn"


# --- Read tools as me ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_service_tools_as_me_reads_with_the_admins_credential_after_the_card(
    db, runner, audit
):
    from backend.tests.integration.test_service_stdio_read_tools import (
        CREDENTIAL,
        _failed_service,
        _listing_response,
        _tool,
    )

    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response(
        [_tool("search", read_only=True), _tool("create_issue")]
    )
    args = {"service_id": str(created.id), "revision_id": str(revision.id)}

    assert (await run_tool("read_service_tools_as_me", args, admin)).status == "confirm_required"
    assert (
        await run_tool("read_service_tools_as_me", args, admin, confirm_cb=Asked(False))
    ).status == "declined"
    assert runner.created == [], "a decline ran nothing"

    asked = Asked()
    result = await run_tool("read_service_tools_as_me", args, admin, confirm_cb=asked)
    assert result.status == "success", result.error
    assert result.data["outcome"] == "ok"
    assert [t["name"] for t in result.data["tools"]] == ["search", "create_issue"]
    card = json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert "your own" in card.lower() and str(revision.number) in card
    assert CREDENTIAL not in json.dumps(result.data) + audit.everything() + card
    assert audit.of(AdminActionType.SERVICE_TOOLS_READ)
    assert result.actions and result.actions[0].route.endswith("?tab=tools")


@pytest.mark.asyncio
async def test_read_service_tools_as_me_without_a_connection_answers_needs_credential(db, runner):
    from backend.tests.integration.test_service_stdio_read_tools import _failed_service

    admin, created, revision = await _failed_service(db, runner)
    result = await run_tool(
        "read_service_tools_as_me",
        {"service_id": str(created.id)},
        admin,
        confirm_cb=Asked(),
    )
    assert result.status == "success" and result.data["outcome"] == "needs_credential"


@pytest.mark.asyncio
async def test_read_service_tools_as_me_refuses_a_code_service(db, runner):
    world = await make_service_world(db, runner)
    result = await run_tool(
        "read_service_tools_as_me", {"service_id": _sid(world)}, world.admin, confirm_cb=Asked()
    )
    assert result.status == "error" and "MCP" in result.error


# --- Try it on any tool, with files -------------------------------------------------------------

import base64  # noqa: E402
from datetime import timedelta  # noqa: E402

from backend.services import admin_chat_files  # noqa: E402
from backend.tests.fixtures.service_calls import (  # noqa: E402
    file_tool_spec,
    ok_response,
    tool_spec,
)

CSV = b"id,total\n1,41\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def _file_world(db, runner, *, read_only: bool = False):
    return await make_service_world(
        db, runner, tools=[file_tool_spec("upload", read_only=read_only), tool_spec("search")]
    )


@pytest.mark.asyncio
async def test_try_service_tool_runs_a_tool_that_writes_after_a_card_that_says_so(db, runner):
    writes = {**tool_spec("wipe"), "read_only": False, "destructive": False}
    world = await make_service_world(db, runner, tools=[tool_spec("search"), writes])
    args = {"service_id": _sid(world), "tool": "wipe", "arguments": {"q": "x"}}
    assert (await run_tool("try_service_tool", args, world.admin)).status == "confirm_required"
    declined = await run_tool("try_service_tool", args, world.admin, confirm_cb=Asked(False))
    assert declined.status == "declined" and runner.payloads() == []

    asked = Asked()
    result = await run_tool("try_service_tool", args, world.admin, confirm_cb=asked)
    assert result.status == "success", result.error
    assert result.data["outcome"] == "ok" and len(runner.payloads()) == 1
    card = json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert "wipe" in card and "may change" in card.lower()
    assert "read-only" not in dict((r[0], r[1]) for r in asked.cards[0].rows)["Tool"]


@pytest.mark.asyncio
async def test_try_service_tool_marks_an_unlabelled_or_destructive_tool_on_the_card(db, runner):
    unmarked = {**tool_spec("unmarked"), "read_only": False, "destructive": False}
    destructive = tool_spec("drop", read_only=False)  # destructive=True
    world = await make_service_world(db, runner, tools=[unmarked, destructive])
    for name, word in (("unmarked", "may change"), ("drop", "destructive")):
        asked = Asked()
        out = await run_tool(
            "try_service_tool",
            {"service_id": _sid(world), "tool": name, "arguments": {"q": "x"}},
            world.admin,
            confirm_cb=asked,
        )
        assert out.status == "success", out.error
        assert word in json.dumps(asked.cards[0].rows + [asked.cards[0].notes]).lower(), name
    unknown = Asked()
    refused = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "nope"},
        world.admin,
        confirm_cb=unknown,
    )
    assert refused.status == "error" and unknown.tools == [], "an unknown tool is refused first"


@pytest.mark.asyncio
async def test_try_service_tool_sends_an_uploaded_file_by_token_and_shows_it_on_the_card(
    db, runner, audit
):
    world = await _file_world(db, runner)
    uploaded = await admin_chat_files.store_upload(world.admin.id, "totals.csv", CSV, "text/csv")
    runner.call_handler = lambda request: ok_response({"read": len(CSV)})
    asked = Asked()
    result = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": uploaded.token}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    assert result.data["result"] == {"read": len(CSV)}
    (payload,) = runner.payloads()
    assert payload["args"] == {"file": uploaded.token}
    assert base64.b64decode(payload["files"][uploaded.token]["data"]) == CSV
    assert payload["files"][uploaded.token]["name"] == "totals.csv"
    # The card names the file; no record or answer carries its bytes.
    assert "totals.csv" in json.dumps(asked.cards[0].rows)
    everything = _everything_recorded(audit, asked, result)
    assert _b64(CSV) not in everything and CSV.decode() not in everything


@pytest.mark.asyncio
async def test_try_service_tool_refuses_a_token_that_is_not_the_admins_own_before_any_card(
    db, runner
):
    from backend.tests.integration.conftest import make_actor

    world = await _file_world(db, runner)
    other = make_actor(await make_user(db, is_admin=True))
    theirs = await admin_chat_files.store_upload(other.id, "secret.csv", CSV, "text/csv")
    asked = Asked()
    # Both admins' first file is number 1: the number alone grants nothing.
    mine = await admin_chat_files.store_upload(world.admin.id, "mine.csv", b"a,b\n", "text/csv")
    assert theirs.token == mine.token
    stolen = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": "<attachment:2>"}},
        world.admin,
        confirm_cb=asked,
    )
    assert stolen.status == "error" and "<attachment:2>" in stolen.error
    assert asked.tools == [] and runner.payloads() == []
    # And the same token resolves to MY file, never the other admin's.
    ok = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": mine.token}},
        world.admin,
        confirm_cb=Asked(),
    )
    assert ok.status == "success"
    assert base64.b64decode(runner.payloads()[0]["files"][mine.token]["data"]) == b"a,b\n"


@pytest.mark.asyncio
async def test_try_service_tool_refuses_a_file_of_a_conversation_that_was_reset(db, runner):
    from backend.services.admin_chat import reset_conversation

    world = await _file_world(db, runner)
    old = await admin_chat_files.store_upload(world.admin.id, "old.csv", CSV, "text/csv")
    await reset_conversation(world.admin.id)
    asked = Asked()
    result = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": old.token}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "error" and asked.tools == [] and runner.payloads() == []


@pytest.mark.asyncio
async def test_try_service_tool_refuses_an_expired_file(db, runner):
    from sqlalchemy import update

    from backend.db.models.admin_chat import AdminChatFile

    world = await _file_world(db, runner)
    old = await admin_chat_files.store_upload(world.admin.id, "old.csv", CSV, "text/csv")
    await db.execute(
        update(AdminChatFile).values(expires_at=AdminChatFile.created_at - timedelta(seconds=1))
    )
    assert await admin_chat_files.expire_files() == 1
    result = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": old.token}},
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "error" and "retention" in result.error


@pytest.mark.asyncio
async def test_try_service_tool_holds_the_files_to_the_ui_limit(db, runner):
    from backend.constants import SERVICE_CALL_FILES_MAX_BYTES

    world = await make_service_world(
        db,
        runner,
        tools=[
            {
                **file_tool_spec("two"),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "string", "x-collhive-attachment": True},
                        "b": {"type": "string", "x-collhive-attachment": True},
                    },
                    "required": ["a", "b"],
                    "additionalProperties": False,
                },
            }
        ],
    )
    big = b"x" * (SERVICE_CALL_FILES_MAX_BYTES // 2 + 1024)
    first = await admin_chat_files.store_upload(world.admin.id, "a.bin", big)
    second = await admin_chat_files.store_upload(world.admin.id, "b.bin", big)
    result = await run_tool(
        "try_service_tool",
        {
            "service_id": _sid(world),
            "tool": "two",
            "arguments": {"a": first.token, "b": second.token},
        },
        world.admin,
        confirm_cb=Asked(),
    )
    assert result.status == "error" and "larger than" in result.error
    assert runner.payloads() == []


@pytest.mark.asyncio
async def test_try_service_tool_hands_the_files_a_call_sent_to_the_panel_not_the_model(
    db, runner, audit
):
    world = await _file_world(db, runner)
    runner.call_handler = lambda request: ok_response(
        "done", files=[{"name": "report.txt", "data": _b64(b"SECRET-REPORT-BYTES")}]
    )
    uploaded = await admin_chat_files.store_upload(world.admin.id, "in.csv", CSV)
    asked = Asked()
    result = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "upload", "arguments": {"file": uploaded.token}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "success", result.error
    (sent,) = result.data["files"]
    assert (sent["name"], sent["size"], sent["content_type"]) == ("report.txt", 19, "text/plain")
    assert sent["token"].startswith("<attachment:")
    everything = _everything_recorded(audit, asked, result)
    assert (
        "SECRET-REPORT-BYTES" not in everything and _b64(b"SECRET-REPORT-BYTES") not in everything
    )
    # It is waiting for the panel as a download, with its bytes, for this admin only.
    (pending,) = await admin_chat_files.pending_downloads(world.admin.id)
    assert pending.token == sent["token"]
    _file, data = await admin_chat_files.content(world.admin.id, pending.id)
    assert data == b"SECRET-REPORT-BYTES"


# --- the admin's own credential for a service (the Try it "Connect" form) ---------------------

CREDENTIAL = "admin-own-credential-7731-xyz"


@pytest.mark.asyncio
async def test_set_my_service_credential_stores_the_admins_own_and_keeps_it_out_of_records(
    db, runner, audit
):
    from backend.services import me as me_service_module

    world = await make_service_world(
        db, runner, auth_type="static_api_key", credential_scope="per_user"
    )
    asked = Asked()
    args = {"service_id": _sid(world), "credential": CREDENTIAL}
    assert (
        await run_tool("set_my_service_credential", args, world.admin)
    ).status == "confirm_required"
    declined = await run_tool(
        "set_my_service_credential", args, world.admin, confirm_cb=Asked(False)
    )
    assert declined.status == "declined"

    stored: list = []
    original = me_service_module.set_static_credential

    async def spy(user_id, server_id, credential):
        stored.append((user_id, server_id, credential))
        return await original(user_id, server_id, credential)

    with patch("backend.services.me.set_static_credential", spy):
        result = await run_tool("set_my_service_credential", args, world.admin, confirm_cb=asked)
    assert result.status == "success", result.error
    assert stored == [(world.admin.id, world.service.id, CREDENTIAL)], "the admin's OWN credential"
    assert result.data["connected"] is True and result.data["route"].endswith("?tab=try")
    assert CREDENTIAL not in _everything_recorded(audit, asked, result)
    card = json.dumps(asked.cards[0].rows + [asked.cards[0].notes])
    assert f"{len(CREDENTIAL)} characters" in card and "your own" in card.lower()

    # Try it now resolves it instead of asking to connect.
    tried = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "x"}},
        world.admin,
        confirm_cb=Asked(),
    )
    assert tried.data["outcome"] == "ok"


@pytest.mark.asyncio
async def test_set_my_service_credential_is_refused_for_a_service_that_takes_none(
    db, runner, audit
):
    world = await make_service_world(db, runner)  # no auth
    asked = Asked()
    result = await run_tool(
        "set_my_service_credential",
        {"service_id": _sid(world), "credential": CREDENTIAL},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "error" and "per-user credential" in result.error
    assert CREDENTIAL not in _everything_recorded(audit, asked, result)
    missing = await run_tool(
        "set_my_service_credential",
        {"service_id": str(uuid.uuid4()), "credential": CREDENTIAL},
        world.admin,
        confirm_cb=Asked(),
    )
    assert missing.status == "error"


@pytest.mark.asyncio
async def test_try_service_tool_checks_the_files_total_from_metadata_before_reading_any(db, runner):
    from backend.constants import SERVICE_CALL_FILES_MAX_BYTES

    world = await make_service_world(
        db,
        runner,
        tools=[
            {
                **file_tool_spec("two"),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "string", "x-collhive-attachment": True},
                        "b": {"type": "string", "x-collhive-attachment": True},
                    },
                    "required": ["a", "b"],
                    "additionalProperties": False,
                },
            }
        ],
    )
    big = b"x" * (SERVICE_CALL_FILES_MAX_BYTES // 2 + 1024)
    first = await admin_chat_files.store_upload(world.admin.id, "a.bin", big)
    second = await admin_chat_files.store_upload(world.admin.id, "b.bin", big)
    asked = Asked()
    with patch("backend.services.admin_chat_files.resolve") as read:
        result = await run_tool(
            "try_service_tool",
            {
                "service_id": _sid(world),
                "tool": "two",
                "arguments": {"a": first.token, "b": second.token},
            },
            world.admin,
            confirm_cb=asked,
        )
    assert result.status == "error" and "larger than" in result.error
    read.assert_not_called()
    assert asked.tools == [], "refused before any card"


@pytest.mark.asyncio
async def test_try_service_tool_refuses_before_running_when_the_conversation_has_no_room(
    db, runner
):
    from backend.constants import ADMIN_CHAT_FILE_MAX_LIVE

    world = await make_service_world(db, runner)
    for index in range(ADMIN_CHAT_FILE_MAX_LIVE):
        await admin_chat_files.store_upload(world.admin.id, f"f{index}.txt", b"x")
    asked = Asked()
    result = await run_tool(
        "try_service_tool",
        {"service_id": _sid(world), "tool": "search", "arguments": {"q": "x"}},
        world.admin,
        confirm_cb=asked,
    )
    assert result.status == "error" and "no room" in result.error
    assert asked.tools == [] and runner.payloads() == [], "nothing ran"


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_kept_does_not_turn_a_run_tool_into_an_error(db, runner):
    from backend.services.errors import ValidationError

    world = await _file_world(db, runner)
    runner.call_handler = lambda request: ok_response(
        "done", files=[{"name": "report.txt", "data": _b64(b"BYTES")}]
    )
    uploaded = await admin_chat_files.store_upload(world.admin.id, "in.csv", CSV)

    async def full(*args, **kwargs):
        raise ValidationError("This conversation already holds 40 files.")

    with patch("backend.services.admin_chat_files.store_download", full):
        result = await run_tool(
            "try_service_tool",
            {"service_id": _sid(world), "tool": "upload", "arguments": {"file": uploaded.token}},
            world.admin,
            confirm_cb=Asked(),
        )
    assert result.status == "success", result.error
    assert result.data["outcome"] == "ok" and len(runner.payloads()) == 1, "the tool really ran"
    assert result.data["files"] == []
    (lost,) = result.data["files_not_kept"]
    assert lost["name"] == "report.txt" and "already holds" in lost["reason"]
