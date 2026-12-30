"""Definition settings on a workspace: what a call is given, what refuses it, what is scrubbed.

Committed worlds on real connections (the harness of ``test_environment_sessions_persona``) with
the fake sandbox runner. Covered: an unset setting is its default and an ordinary value reaches a
declared tool as ``COLLHIVE_SETTING_<NAME>`` in the exec's own environment; a change reaches the
next call; the secret settings travel on the stdin document only (never argv or environment) and
only to a declared tool; a workspace with a secret setting offers no command tool; a required
setting that is not set refuses the call before anything reaches the runner; a secret value is
scrubbed from the output; a secret is never in a response, an audit row or the trace.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select

from backend.db.constants import AdminActionType
from backend.db.models.governance import AdminAction, AuditToolCallStep
from backend.environments.context import OutputCollector, output_collector
from backend.sandbox_runner.client import (
    SandboxDaemonNotReadyClientError,
    SandboxRunnerRequestError,
)
from backend.sandbox_runner.schemas import ExecResponse
from backend.schemas.definition_settings import SettingsPatch
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentPatch,
)
from backend.services import definition_settings as settings_svc
from backend.services import execution_environments as environments_svc
from backend.services.errors import ValidationError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import use_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_sessions_persona import (
    _call,
    _run,
    _script,
    _tool_returns,
    _truncate_after,  # noqa: F401 - autouse fixture
    _world,
)

TOKEN = "tok-correct-horse-9931"

ORDINARY = [
    {"name": "RETRIES", "label": "Retries", "type": "integer", "default": 3, "min": 1, "max": 10},
    {"name": "VERBOSE", "label": "Verbose", "type": "boolean", "default": False},
    {"name": "HOSTS", "label": "Hosts", "type": "list", "default": ["a"], "max_items": 3},
]
REQUIRED_TEXT = {
    "name": "REGION",
    "label": "Region",
    "type": "text",
    "default": "",
    "required": True,
}
SECRET = {"name": "API_KEY", "label": "API key", "type": "secret", "required": True}


def fetch_tool() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="fetch",
        description="Fetch something",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string", "maxLength": 80}},
            "required": ["url"],
        },
        argv_template=["fetch", "{url}"],
        timeout_seconds=30,
    )


async def world(settings: list[dict[str, Any]], **values: Any):
    return await _world(tools=[fetch_tool()], settings=settings, **values)


def fetch_calls(w) -> list[tuple[list[str], dict[str, str] | None, bytes | None]]:
    """(argv, env, stdin) of every declared ``fetch`` exec, in order."""
    out = []
    for i, (_, argv, _) in enumerate(w.runner.execs):
        if argv[:1] == ["fetch"]:
            out.append((argv, w.runner.exec_envs[i], w.runner.exec_stdins[i]))
    return out


async def one_call(w) -> list[Any]:
    model, seen = _script(
        _call("fetch", url="https://example.com"), ModelResponse(parts=[TextPart("ok")])
    )
    await _run(w, model)
    return _tool_returns(seen[1][0])


def text_of(returns: list[Any]) -> str:
    return " ".join(str(r) for r in returns)


def admin_of(w):
    return make_actor(w.user, is_admin=True)


@pytest.mark.asyncio
async def test_an_unset_setting_is_its_default_and_reaches_the_tool_in_the_environment():
    w = await world(ORDINARY)
    try:
        await one_call(w)
        [(argv, env, stdin)] = fetch_calls(w)
        assert argv == ["fetch", "https://example.com"]
        assert env == {
            "COLLHIVE_SETTING_RETRIES": "3",
            "COLLHIVE_SETTING_VERBOSE": "false",
            "COLLHIVE_SETTING_HOSTS": '["a"]',
        }
        assert stdin is None  # no secret setting, no secret input: nothing on stdin
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_changed_value_reaches_the_next_call_and_is_audited():
    w = await world(ORDINARY)
    try:
        await one_call(w)
        await settings_svc.update_settings(
            admin_of(w), w.env.id, SettingsPatch(values={"RETRIES": 7, "VERBOSE": True})
        )
        await one_call(w)
        calls = fetch_calls(w)
        assert [c[1]["COLLHIVE_SETTING_RETRIES"] for c in calls] == ["3", "7"]
        assert calls[1][1]["COLLHIVE_SETTING_VERBOSE"] == "true"
        await drain_pending_writes()
        async with w.maker() as s:
            rows = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.action_type == AdminActionType.DEFINITION_SETTING_CHANGED
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert sorted(r.confirmed_payload["name"] for r in rows) == ["RETRIES", "VERBOSE"]
        retries = next(r for r in rows if r.confirmed_payload["name"] == "RETRIES")
        assert (retries.confirmed_payload["old"], retries.confirmed_payload["new"]) == (3, 7)
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_value_outside_its_limits_is_refused_and_nothing_is_written():
    w = await world(ORDINARY)
    try:
        with pytest.raises(ValidationError) as caught:
            await settings_svc.update_settings(
                admin_of(w), w.env.id, SettingsPatch(values={"RETRIES": 11})
            )
        assert caught.value.detail["code"] == "setting_value_invalid"
        await one_call(w)
        assert fetch_calls(w)[0][1]["COLLHIVE_SETTING_RETRIES"] == "3"
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_exec_in_a_workspace_without_secret_settings_still_works_and_gets_no_stdin():
    w = await world(ORDINARY)
    try:
        model, _ = _script(_call("exec", command="id"), ModelResponse(parts=[TextPart("ok")]))
        await _run(w, model)
        shell = [i for i, (_, a, _) in enumerate(w.runner.execs) if a[:1] == ["/bin/sh"]]
        assert shell and all(w.runner.exec_stdins[i] is None for i in shell)
    finally:
        await w.engine.dispose()


# --- required settings --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_required_setting_that_is_not_set_refuses_the_call_before_it_reaches_the_runner():
    w = await world([REQUIRED_TEXT, *ORDINARY])
    try:
        returned = text_of(await one_call(w))
        assert fetch_calls(w) == []
        assert "needs an administrator to set \u00abRegion\u00bb in Studio" in returned
        # Set, and the same call runs.
        await settings_svc.update_settings(
            admin_of(w), w.env.id, SettingsPatch(values={"REGION": "eu"})
        )
        await one_call(w)
        [(_, env, _)] = fetch_calls(w)
        assert env["COLLHIVE_SETTING_REGION"] == "eu"
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_needs_setup_follows_the_required_settings():
    w = await world([REQUIRED_TEXT])
    try:
        assert await settings_svc.needs_setup_ids([w.env.id]) == {w.env.id}
        await settings_svc.update_settings(
            admin_of(w), w.env.id, SettingsPatch(values={"REGION": "eu"})
        )
        assert await settings_svc.needs_setup_ids([w.env.id]) == set()
    finally:
        await w.engine.dispose()


# --- secret settings ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_workspace_with_a_secret_setting_offers_no_command_tool_and_helpers_are_off():
    with pytest.raises(ValidationError) as caught:
        await world([SECRET], exec_tool_enabled=True)
    assert caught.value.detail["code"] == "workspace_takes_secrets"
    w = await world([SECRET], exec_tool_enabled=False)
    try:
        assert "exec" not in w.env.manifest_tool_names
        assert "write_file" not in w.env.manifest_tool_names
        with pytest.raises(ValidationError, match="must stay off"):
            await environments_svc.update_execution_environment(
                admin_of(w), w.env.id, ExecutionEnvironmentPatch(exec_tool_enabled=True)
            )
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_secret_setting_travels_on_stdin_only_and_is_scrubbed_from_the_output():
    w = await world([SECRET, *ORDINARY], exec_tool_enabled=False)
    try:
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", TOKEN, kind="environment")
        w.runner.exec_result = lambda argv: ExecResponse(
            outcome="completed", exit_code=0, stdout=f"auth={TOKEN}\n", stderr=f"warn {TOKEN}"
        )
        returned = text_of(await one_call(w))
        [(argv, env, stdin)] = fetch_calls(w)
        assert json.loads(stdin) == {
            "collhive_stdin": 1,
            "inputs": {},
            "secrets": {"API_KEY": TOKEN},
        }
        assert TOKEN not in " ".join(argv)
        assert TOKEN not in json.dumps(env)
        assert "COLLHIVE_SETTING_API_KEY" not in (env or {})
        assert env["COLLHIVE_SETTING_RETRIES"] == "3"
        assert TOKEN not in returned and "[secret API_KEY]" in returned
        await drain_pending_writes()
        async with w.maker() as s:
            steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
            actions = (await s.execute(select(AdminAction))).scalars().all()
        assert all(TOKEN not in json.dumps(st.arguments or {}) for st in steps)
        assert all(TOKEN not in (st.response_summary or "") for st in steps)
        assert all(TOKEN not in json.dumps(a.confirmed_payload or {}) for a in actions)
        [set_row] = [a for a in actions if a.action_type == AdminActionType.ENVIRONMENT_SECRET_SET]
        assert set_row.confirmed_payload["name"] == "API_KEY"
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_secret_a_daemon_or_the_runner_prints_never_reaches_the_model_text():
    w = await world([SECRET], exec_tool_enabled=False)
    try:
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", TOKEN, kind="environment")
        w.runner.exec_error = SandboxDaemonNotReadyClientError(
            f"daemon browser not ready (key {TOKEN})",
            daemon="browser",
            state="starting",
            log_tail=f"connecting with key={TOKEN}\nrefused\n",
            states={"browser": "starting"},
        )
        returned = text_of(await one_call(w))
        assert "refused" in returned  # the useful part of the log still reaches the model
        assert TOKEN not in returned and "[secret API_KEY]" in returned
        w.runner.exec_error = SandboxRunnerRequestError(400, f"bad request {TOKEN}")
        returned = text_of(await one_call(w))
        assert TOKEN not in returned
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_replacing_a_secret_of_a_workspace_with_daemons_ends_its_live_sessions():
    from backend.sandbox_runner.client import SandboxDaemonNotReadyClientError  # noqa: F401

    OLD, NEW = "old-key-correct-horse-1", "new-key-battery-staple-2"
    daemons = [{"name": "web", "command": ["web"], "ready": {"port": 9000}}]
    w = await world([SECRET, *ORDINARY], exec_tool_enabled=False, daemons=daemons)
    try:
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", OLD, kind="environment")
        await one_call(w)
        first = w.runner.created[-1]
        assert json.loads(base64.b64decode(first.daemon_stdin))["secrets"] == {"API_KEY": OLD}
        live_before = set(w.runner.sandboxes)
        with use_runner(w.runner):
            await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", NEW, kind="environment")
        # The session the daemon held the old key in is gone, and so is its sandbox.
        assert not (live_before & set(w.runner.sandboxes))
        await one_call(w)
        second = w.runner.created[-1]
        assert second is not first
        assert json.loads(base64.b64decode(second.daemon_stdin))["secrets"] == {"API_KEY": NEW}
        assert OLD not in json.dumps(second.model_dump(mode="json"))
        # Clearing ends it too.
        with use_runner(w.runner):
            await settings_svc.clear_secret(admin_of(w), w.env.id, "API_KEY", kind="environment")
        assert not w.runner.sandboxes
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_delivered_file_whose_name_holds_a_secret_value_shows_it_scrubbed():
    w = await world([SECRET], exec_tool_enabled=False)
    try:
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", TOKEN, kind="environment")

        def exec_result(argv):
            for sid in w.runner.files:
                w.runner.put(sid, f"/work/out/key-{TOKEN}.txt", b"report")
            return ExecResponse(outcome="completed", exit_code=0, stdout="ok\n", stderr="")

        w.runner.exec_result = exec_result
        with output_collector(OutputCollector()):
            returned = text_of(await one_call(w))
        assert TOKEN not in returned
        assert "Delivered to the user" in returned and "[secret API_KEY]" in returned
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_secret_that_is_not_set_refuses_the_call_and_a_cleared_one_does_again():
    w = await world([SECRET], exec_tool_enabled=False)
    try:
        assert "needs an administrator to set \u00abAPI key\u00bb in Studio" in text_of(
            await one_call(w)
        )
        assert fetch_calls(w) == []
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", TOKEN, kind="environment")
        await one_call(w)
        assert len(fetch_calls(w)) == 1
        await settings_svc.clear_secret(admin_of(w), w.env.id, "API_KEY", kind="environment")
        assert "needs an administrator to set \u00abAPI key\u00bb in Studio" in text_of(
            await one_call(w)
        )
        assert len(fetch_calls(w)) == 1
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_secret_is_never_returned_by_the_settings_view():
    w = await world([SECRET], exec_tool_enabled=False)
    try:
        await settings_svc.set_secret(admin_of(w), w.env.id, "API_KEY", TOKEN, kind="environment")
        view = await settings_svc.get_settings(w.env.id, "environment")
        assert TOKEN not in view.model_dump_json()
        [item] = view.settings
        assert item.is_set is True
        with pytest.raises(ValidationError) as caught:
            await settings_svc.update_settings(
                admin_of(w), w.env.id, SettingsPatch(values={"API_KEY": TOKEN})
            )
        assert caught.value.detail["code"] == "setting_is_secret"
        assert TOKEN not in str(caught.value)
    finally:
        await w.engine.dispose()


# --- the update path ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_update_keeps_fitting_values_resets_the_rest_and_restores_a_dropped_one():
    w = await world(ORDINARY, exec_tool_enabled=True)
    try:
        admin = admin_of(w)
        await settings_svc.update_settings(
            admin, w.env.id, SettingsPatch(values={"RETRIES": 8, "VERBOSE": True})
        )

        async def declare(*items):
            await environments_svc.update_execution_environment(
                admin, w.env.id, ExecutionEnvironmentPatch(settings=list(items))
            )
            return await settings_svc.get_settings(w.env.id, "environment")

        retries, verbose, hosts = ORDINARY
        # RETRIES now stops at 5: 8 no longer fits. VERBOSE is dropped.
        view = await declare({**retries, "max": 5}, hosts)
        by_name = {s.declaration.name: s for s in view.settings}
        assert list(by_name) == ["RETRIES", "HOSTS"]
        assert by_name["RETRIES"].value == 3  # the default again
        assert [n.name for n in view.notices] == ["RETRIES"]
        await drain_pending_writes()
        async with w.maker() as s:
            rows = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.action_type == AdminActionType.DEFINITION_SETTING_RESET
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert [r.confirmed_payload["name"] for r in rows] == ["RETRIES"]
        assert rows[0].confirmed_payload["reason"]
        await settings_svc.update_settings(
            admin, w.env.id, SettingsPatch(dismiss_notices=["RETRIES"])
        )
        assert (await settings_svc.get_settings(w.env.id, "environment")).notices == []
        # The dropped setting returns with the value it had.
        view = await declare(retries, verbose, hosts)
        assert next(s for s in view.settings if s.declaration.name == "VERBOSE").value is True
    finally:
        await w.engine.dispose()
