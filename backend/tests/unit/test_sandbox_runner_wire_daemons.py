"""What the client sends a runner about daemons: nothing at all when there are none, so a runner
that predates them (it refuses an unknown field) still serves every workspace without."""

from __future__ import annotations

import json

import httpx2
import pytest

from backend.environments.image import image_hash
from backend.sandbox_runner.client import SandboxRunnerClient, _create_body
from backend.sandbox_runner.schemas import BuildImageRequest, CreateSandboxRequest, ServiceDaemon

ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"


def _create(**fields) -> CreateSandboxRequest:
    return CreateSandboxRequest(
        environment_id=ENV_ID,
        definition_hash="deadbeefcafe0123",
        session_id="s-1",
        idle_ttl=900,
        max_lifetime=3600,
        **fields,
    )


def _build(daemons: list[ServiceDaemon]) -> BuildImageRequest:
    hash_ = image_hash(
        "python:3.12-slim",
        [],
        daemons=[d.model_dump(mode="json", exclude_none=True) for d in daemons],
    )
    return BuildImageRequest(
        environment_id=ENV_ID,
        image_hash=hash_,
        base_image="python:3.12-slim",
        packages=[],
        daemons=daemons,
    )


def test_a_create_without_daemons_has_no_daemons_key():
    assert "daemons" not in _create_body(_create())


def test_a_create_with_daemons_sends_them():
    daemon = ServiceDaemon.model_validate({"name": "browser", "command": ["run"]})
    assert _create_body(_create(daemons=[daemon]))["daemons"][0]["name"] == "browser"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_daemons", [False, True])
async def test_a_build_sends_daemons_only_when_there_are_some(with_daemons):
    seen: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json={"outcome": "built", "image": "x", "log": ""})

    client = SandboxRunnerClient("http://runner", "t", transport=httpx2.MockTransport(handler))
    daemons = (
        [ServiceDaemon.model_validate({"name": "browser", "command": ["run"]})]
        if with_daemons
        else []
    )
    try:
        await client.build_image(_build(daemons))
    except Exception:  # noqa: BLE001 - only the request matters here
        pass
    assert ("daemons" in seen[0]) is with_daemons
