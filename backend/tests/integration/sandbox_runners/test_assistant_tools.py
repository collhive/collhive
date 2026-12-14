"""The Admin Assistant's sandbox-runner tools: list and check (read), the
writes behind the confirm gate with the token a secret argument (kept out of the card, the audit,
the trace), and ``runner_id`` on the environment and service tools."""

from __future__ import annotations

import uuid

import pytest
from backend.db.constants import AdminActionType
from backend.schemas.sandbox_runners import SandboxRunnerCreate
from backend.services import sandbox_runners
from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_health import HealthFake

pytestmark = pytest.mark.asyncio

SECRET = "assistant-typed-token-123"


def _actor(admin):
    return make_actor(admin, is_admin=True)


async def _create(admin, name="Render box", **extra):
    return await run_tool(
        "create_sandbox_runner",
        {"display_name": name, "base_url": "http://localhost:8100", **extra},
        _actor(admin),
        confirm_cb=Asked(),
    )


async def test_list_is_read_only_and_never_returns_a_token(db, admin):
    ask = Asked()
    made = await _create(admin, token=SECRET)
    assert made.status == "success", made.error
    listed = await run_tool("list_sandbox_runners", {}, _actor(admin), confirm_cb=ask)
    assert listed.status == "success" and ask.tools == []  # no confirmation for a read
    assert SECRET not in str(listed.data)
    (runner,) = listed.data["runners"]
    assert runner["has_token"] is True and runner["is_default"] is True


async def test_create_saves_then_sets_the_token_and_keeps_it_out_of_card_and_audit(
    db, admin, audit
):
    ask = Asked()
    made = await run_tool(
        "create_sandbox_runner",
        {"display_name": "Render box", "base_url": "http://localhost:8100", "token": SECRET},
        _actor(admin),
        confirm_cb=ask,
    )
    assert made.status == "success", made.error
    assert made.data["has_token"] is True and SECRET not in str(made.data)
    card = repr(ask.cards[0])
    assert SECRET not in card and "characters (not shown)" in card
    assert SECRET not in audit.text()
    assert audit.of(AdminActionType.SANDBOX_RUNNER_TOKEN_SET)


async def test_a_refused_token_leaves_the_saved_runner_and_says_so(db, admin):
    made = await _create(admin, token="has a space")
    assert made.status == "error"
    assert "was added, but its token was refused" in made.error
    assert "has a space" not in made.error
    assert len((await sandbox_runners.list_runners()).runners) == 1


async def test_update_delete_default_and_token_tools(db, admin):
    first = (await _create(admin, "First")).data
    second = (await _create(admin, "Second")).data
    ask = Asked()

    updated = await run_tool(
        "update_sandbox_runner",
        {"runner_id": second["id"], "display_name": "Second!", "token": SECRET},
        _actor(admin),
        confirm_cb=ask,
    )
    assert updated.status == "success" and updated.data["display_name"] == "Second!"
    assert SECRET not in repr(ask.cards[0])

    made_default = await run_tool(
        "set_default_sandbox_runner", {"runner_id": second["id"]}, _actor(admin), confirm_cb=Asked()
    )
    assert made_default.data["is_default"] is True

    cleared = await run_tool(
        "clear_sandbox_runner_token", {"runner_id": second["id"]}, _actor(admin), confirm_cb=Asked()
    )
    assert cleared.data["has_token"] is False
    reset = await run_tool(
        "set_sandbox_runner_token",
        {"runner_id": second["id"], "token": SECRET},
        _actor(admin),
        confirm_cb=Asked(),
    )
    assert reset.data["has_token"] is True and SECRET not in str(reset.data)

    deleted = await run_tool(
        "delete_sandbox_runner", {"runner_id": first["id"]}, _actor(admin), confirm_cb=Asked()
    )
    assert deleted.status == "success" and deleted.data["deleted"] is True
    # The default cannot be deleted while another exists: the refusal reaches the model.
    third = (await _create(admin, "Third")).data
    refused = await run_tool(
        "delete_sandbox_runner", {"runner_id": second["id"]}, _actor(admin), confirm_cb=Asked()
    )
    assert refused.status == "error" and "default" in refused.error
    assert third["is_default"] is False


async def test_a_declined_write_changes_nothing(db, admin):
    declined = await run_tool(
        "create_sandbox_runner",
        {"display_name": "Nope", "base_url": "http://localhost:8100"},
        _actor(admin),
        confirm_cb=Asked(answer=False),
    )
    assert declined.status != "success"
    assert (await sandbox_runners.list_runners()).runners == []


async def test_check_runs_without_a_confirmation_and_records_the_result(db, admin):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", HealthFake())
        ask = Asked()
        checked = await run_tool(
            "check_sandbox_runner", {"runner_id": str(row.id)}, _actor(admin), confirm_cb=ask
        )
    assert checked.status == "success" and checked.data["check_ok"] is True and ask.tools == []


async def test_the_environment_and_service_tools_take_a_runner(db, admin):
    runner = (await _create(admin)).data
    env = await run_tool(
        "create_environment",
        {"display_name": "Blender", "runner_id": runner["id"]},
        _actor(admin),
        confirm_cb=Asked(),
    )
    assert env.status == "success", env.error
    assert (
        env.data["runner_id"] == runner["id"] and env.data["runner"]["display_name"] == "Render box"
    )
    ask = Asked()
    moved = await run_tool(
        "update_service",
        {"service_id": str(uuid.uuid4()), "runner_id": "default"},
        _actor(admin),
        confirm_cb=ask,
    )
    assert (
        moved.status == "error"
    )  # no such service; the point is the schema accepts the word default
    svc = await run_tool(
        "create_service",
        {
            "display_name": "Pages",
            "runtime": "python",
            "source": "x = 1\n",
            "runner_id": runner["id"],
        },
        _actor(admin),
        confirm_cb=Asked(),
    )
    assert svc.status == "success", svc.error
    ask = Asked()
    back = await run_tool(
        "update_service",
        {"service_id": svc.data["id"], "runner_id": "default"},
        _actor(admin),
        confirm_cb=ask,
    )
    assert back.status == "success", back.error
    assert back.data["runner_id"] is None
    assert "Runs on" in repr(ask.cards[0]) and "Default (Render box)" in repr(ask.cards[0])


async def test_create_validation_reaches_the_model(db, admin):
    bad = await _create(admin, base_url="http://runner.example.com")
    assert bad.status == "error"
    created = await sandbox_runners.create_runner(
        _actor(admin), SandboxRunnerCreate(display_name="X", base_url="http://localhost:1")
    )
    assert created.is_default
