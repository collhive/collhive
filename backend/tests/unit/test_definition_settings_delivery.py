"""What carries definition settings to a sandbox: the exec request's per-call ``env`` (bounds,
names, never in a repr), the client (nothing sent without settings, a runner that predates them
named), the stdin document's ``secrets`` and the daemon start (ordinary settings in the
environment, secrets on the start stdin)."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from pydantic import ValidationError

from backend import orchestrator
from backend.constants import SANDBOX_RUNNER_EXEC_ENV_MAX, SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES
from backend.environments import secret_inputs
from backend.sandbox_runner.client import (
    SandboxRunnerClient,
    SandboxRunnerPredatesSettingsClientError,
)
from backend.sandbox_runner.schemas import CreateSandboxRequest, ExecRequest
from backend.services.definition_settings import Resolved


def exec_request(env):
    return ExecRequest(argv=["x"], timeout=5, env=env)


def test_a_valid_env_is_accepted():
    request = exec_request({"COLLHIVE_SETTING_A": "1", "COLLHIVE_SETTING_B": "x y"})
    assert request.env == {"COLLHIVE_SETTING_A": "1", "COLLHIVE_SETTING_B": "x y"}
    assert ExecRequest(argv=["x"], timeout=5).env is None


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"PATH": "/tmp"},
        {"LD_PRELOAD": "x"},
        {"COLLHIVE_SETTING_A": "a\x00b"},
        {f"COLLHIVE_SETTING_{i}": "1" for i in range(SANDBOX_RUNNER_EXEC_ENV_MAX + 1)},
        {"COLLHIVE_SETTING_A": "x" * (SANDBOX_RUNNER_EXEC_ENV_MAX_BYTES + 1)},
    ],
    ids=["empty", "path", "preload", "nul", "too-many", "too-large"],
)
def test_an_env_that_breaks_a_bound_is_refused(env):
    with pytest.raises(ValidationError):
        exec_request(env)


def test_an_env_value_never_shows_in_the_requests_error_text():
    with pytest.raises(ValidationError) as caught:
        exec_request({"PATH": "very-private-value"})
    assert "very-private-value" not in str(caught.value).replace("input_value", "")


def client_with(handler):
    return SandboxRunnerClient("http://runner", "t", transport=httpx2.MockTransport(handler))


def ok(request: httpx2.Request, seen: list[bytes]) -> httpx2.Response:
    seen.append(request.content)
    return httpx2.Response(
        200, json={"outcome": "completed", "exit_code": 0, "stdout": "", "stderr": ""}
    )


@pytest.mark.asyncio
async def test_an_exec_sends_env_only_when_given():
    seen: list[bytes] = []
    client = client_with(lambda r: ok(r, seen))
    await client.exec("sb", ["echo"], 5.0)
    assert "env" not in json.loads(seen[0])
    await client.exec("sb", ["echo"], 5.0, env={"COLLHIVE_SETTING_A": "1"})
    assert json.loads(seen[1])["env"] == {"COLLHIVE_SETTING_A": "1"}


@pytest.mark.asyncio
async def test_a_runner_that_predates_settings_is_named_and_the_value_is_not():
    def old_runner(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            422,
            json={"detail": [{"type": "extra_forbidden", "loc": ["body", "env"], "msg": "x"}]},
        )

    with pytest.raises(SandboxRunnerPredatesSettingsClientError) as caught:
        await client_with(old_runner).exec(
            "sb", ["echo"], 5.0, env={"COLLHIVE_SETTING_A": "private-123"}
        )
    assert "update the sandbox runner" in str(caught.value)
    assert "private-123" not in str(caught.value) + repr(caught.value)


def test_the_stdin_document_carries_the_secret_settings_beside_the_inputs():
    document = secret_inputs.stdin_document(
        {"password": {"value": "p", "origin": "https://example.com"}}, {"API_KEY": "k-12345"}
    )
    assert json.loads(document) == {
        "collhive_stdin": 1,
        "inputs": {"password": {"value": "p", "origin": "https://example.com"}},
        "secrets": {"API_KEY": "k-12345"},
    }
    assert "secrets" not in json.loads(secret_inputs.stdin_document({}))
    merged = secret_inputs.with_secrets(
        secret_inputs.stdin_document({"a": {"value": "1"}}), {"K": "v"}
    )
    assert json.loads(merged)["inputs"] == {"a": {"value": "1"}}
    assert json.loads(secret_inputs.with_secrets(None, {"K": "v"})) == {
        "collhive_stdin": 1,
        "inputs": {},
        "secrets": {"K": "v"},
    }


def definition(daemons, settings=True):
    return SimpleNamespace(
        environment_id="env-1",
        daemons=daemons,
        settings=[{"name": "A"}] if settings else (),
    )


@pytest.mark.asyncio
async def test_a_workspace_daemon_starts_with_the_ordinary_settings_and_the_secrets_on_stdin():
    resolved = Resolved(
        env={"COLLHIVE_SETTING_RETRIES": "7"},
        typed={},
        secrets={"API_KEY": "k-12345"},
        missing=[],
        takes_secrets=True,
    )
    daemons = [
        {"name": "browser", "command": ["b"], "env": {"OWN": "1"}},
        {"name": "two", "command": ["t"]},
    ]
    with patch.object(
        orchestrator.definition_settings, "resolve", AsyncMock(return_value=resolved)
    ):
        started, stdin = await orchestrator._daemons_with_settings(definition(daemons), None)
    assert [d["env"] for d in started] == [
        {"OWN": "1", "COLLHIVE_SETTING_RETRIES": "7"},
        {"COLLHIVE_SETTING_RETRIES": "7"},
    ]
    assert "k-12345" not in json.dumps(started)  # never in the daemon's environment
    assert json.loads(base64.b64decode(stdin)) == {
        "collhive_stdin": 1,
        "inputs": {},
        "secrets": {"API_KEY": "k-12345"},
    }


@pytest.mark.asyncio
async def test_daemons_without_settings_or_of_a_service_are_unchanged():
    daemons = [{"name": "browser", "command": ["b"]}]
    started, stdin = await orchestrator._daemons_with_settings(definition(daemons, False), None)
    assert (started, stdin) == (daemons, None)
    assert await orchestrator._daemons_with_settings(definition(daemons), object()) == (None, None)
    assert await orchestrator._daemons_with_settings(definition([], True), None) == (None, None)


def sandbox_request(**extra):
    return CreateSandboxRequest(
        environment_id="e",
        definition_hash="a" * 64,
        session_id="s",
        idle_ttl=60,
        max_lifetime=600,
        **extra,
    )


def test_daemon_stdin_goes_only_with_a_workspaces_daemons():
    stdin = base64.b64encode(b"{}").decode()
    with pytest.raises(ValidationError, match="daemon_stdin goes with"):
        sandbox_request(daemon_stdin=stdin)
    with_daemons = sandbox_request(
        daemon_stdin=stdin,
        daemons=[{"name": "b", "command": ["b"], "ready": {"port": 9000}}],
    )
    assert with_daemons.daemon_stdin == stdin
