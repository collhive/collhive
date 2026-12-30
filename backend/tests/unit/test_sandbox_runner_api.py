"""The sandbox runner's API end to end, over an emulated Docker that runs
real subprocesses.

The real app (`create_runner_app`) and the real `SandboxService` over
`EmulatedDocker`, driven through an in-memory ASGI transport; the only fakes
are the daemon and the clock. Covers: no request field can express a
container setting; create/exec/files/heartbeat/delete/list; "sandbox gone"
(410) for removed, swept, foreign and expired sandboxes; files confined to
`/work`; the lease (renewal on use, expiry, max lifetime whatever the
heartbeats say) and the sweep; the image prune; image removal.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

import backend.sandbox_runner.docker_backend as docker_backend
import backend.sandbox_runner.sandboxes as sandboxes
from backend.constants import (
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS,
    SANDBOX_CREATE_GRACE_SECONDS,
    SANDBOX_WORKSPACE_PROGRAM_LABEL,
)
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.docker_backend import (
    DockerError,
    build_container_create_body,
    parse_process_list,
)
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "api-test-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "conv-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}
DAY = 86400
CAP = 128 * 1024


class Clock:
    def __init__(self, now: float = 1_760_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Runner:
    def __init__(self, docker: EmulatedDocker, service: SandboxService, clock: Clock, http):
        self.docker = docker
        self.service = service
        self.clock = clock
        self.http = http

    async def create(self, **overrides) -> str:
        response = await self.http.post("/sandboxes", json={**CREATE, **overrides})
        assert response.status_code == 201, response.text
        return response.json()["sandbox_id"]

    async def exec(self, sandbox_id: str, argv: list[str], timeout: float = 10):
        return await self.http.post(
            f"/sandboxes/{sandbox_id}/exec", json={"argv": argv, "timeout": timeout}
        )


@pytest_asyncio.fixture
async def runner(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    clock = Clock()
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=clock.now)
    service = SandboxService(
        EmulatedHandle(docker), runtime="runc", max_output_bytes=CAP, clock=clock
    )
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        yield Runner(docker, service, clock, http)
    await docker.close()


# --- create: identity and lease only ----------------------------------------------


@pytest.mark.asyncio
async def test_create_starts_a_hardened_sandbox_from_the_definitions_image(runner):
    response = await runner.http.post("/sandboxes", json=CREATE)
    assert response.status_code == 201, response.text
    info = response.json()
    container = runner.docker.by_id[info["sandbox_id"]]
    assert container.running
    expected = build_container_create_body(
        docker_backend.ContainerSpec(
            image=f"collhive-env/{ENV_ID}:{HASH}",
            environment_id=ENV_ID,
            session_id="conv-1",
            definition_hash=HASH,
            runtime="runc",
            idle_ttl=900,
            max_lifetime=3600,
            created_at=int(runner.clock.now),
        )
    )
    assert container.config == expected
    assert info["image"] == f"collhive-env/{ENV_ID}:{HASH}"
    assert info["expires_at"] == runner.clock.now + 900
    assert info["deadline"] == runner.clock.now + 3600


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "smuggled",
    [
        {"Privileged": True},
        {"privileged": True},
        {"HostConfig": {"Binds": ["/:/host"]}},
        {"binds": ["/:/host"]},
        {"devices": ["/dev/sda"]},
        {"network_mode": "host"},
        {"pid_mode": "host"},
        {"image": "alpine"},
        {"runtime": "runc"},
        {"user": "0"},
        {"cap_add": ["SYS_ADMIN"]},
    ],
)
async def test_no_request_field_can_express_a_container_setting(runner, smuggled):
    response = await runner.http.post("/sandboxes", json={**CREATE, **smuggled})
    assert response.status_code == 422
    assert runner.docker.by_id == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"environment_id": "../etc"},
        {"environment_id": "UPPER"},
        {"definition_hash": "not-hex"},
        {"idle_ttl": 1},
        {"max_lifetime": 10**9},
        {"idle_ttl": 3000, "max_lifetime": 2000},
    ],
)
async def test_create_validates_identity_and_lease(runner, bad):
    assert (await runner.http.post("/sandboxes", json={**CREATE, **bad})).status_code == 422


@pytest.mark.asyncio
async def test_create_without_a_built_image_is_a_distinct_404(runner):
    """A missing image is its own answer (404, not the
    generic 409), so the caller can rebuild and retry."""
    response = await runner.http.post("/sandboxes", json={**CREATE, "definition_hash": "abcdef12"})
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["code"] == "image_missing"
    assert "build the environment first" in detail["message"]
    assert all(c.removed for c in runner.docker.by_id.values())


# --- exec ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exec_runs_argv_and_reports_the_result(runner):
    sandbox_id = await runner.create()
    response = await runner.exec(sandbox_id, ["sh", "-c", 'printf "%s" "$1"; exit 3', "sh", "a b"])
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "completed",
        "exit_code": 3,
        "stdout": "a b",
        "stderr": "",
        "stream": None,
        "daemons_restarted": None,
    }


@pytest.mark.asyncio
async def test_exec_stdin_reaches_the_command_and_is_never_logged(runner, caplog):
    import base64
    import logging

    caplog.set_level(logging.DEBUG)
    sandbox_id = await runner.create()
    secret = "hunter2-correct-horse"
    document = base64.b64encode(f'{{"value":"{secret}"}}'.encode()).decode()
    response = await runner.http.post(
        f"/sandboxes/{sandbox_id}/exec",
        json={"argv": ["sh", "-c", "cat | wc -c"], "timeout": 10, "stdin": document},
    )
    assert response.status_code == 200
    assert response.json()["stdout"].strip() == str(len(f'{{"value":"{secret}"}}'))
    assert secret not in caplog.text and document not in caplog.text
    # No stdin, no feed: the command sees EOF at once, as it always did.
    plain = await runner.exec(sandbox_id, ["sh", "-c", "cat | wc -c"])
    assert plain.json()["stdout"].strip() == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("stdin", ["not base64!", "", "AAAA" * 100000])
async def test_exec_refuses_a_bad_stdin_without_echoing_it(runner, stdin):
    sandbox_id = await runner.create()
    response = await runner.http.post(
        f"/sandboxes/{sandbox_id}/exec", json={"argv": ["true"], "timeout": 1, "stdin": stdin}
    )
    assert response.status_code == 422
    assert stdin[:30] not in response.text or stdin == ""


@pytest.mark.asyncio
async def test_exec_kills_at_the_output_cap(runner):
    sandbox_id = await runner.create()
    response = await runner.exec(sandbox_id, ["yes"])
    body = response.json()
    assert body["outcome"] == "output_limit" and body["exit_code"] is None
    assert len(body["stdout"]) == CAP


@pytest.mark.asyncio
async def test_exec_kills_at_the_timeout(runner):
    sandbox_id = await runner.create()
    body = (await runner.exec(sandbox_id, ["sh", "-c", "echo started; sleep 60"], 0.5)).json()
    assert body["outcome"] == "timeout" and body["stdout"] == "started\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"argv": [], "timeout": 1},
        {"argv": ["true"], "timeout": 0},
        {"argv": ["true"], "timeout": 1, "shell": True},
        {"argv": ["true"], "timeout": 1, "user": "root"},
        {"argv": ["x"] * 65, "timeout": 1},
        {"argv": "echo hi", "timeout": 1},
    ],
)
async def test_exec_validates_its_request(runner, payload):
    sandbox_id = await runner.create()
    response = await runner.http.post(f"/sandboxes/{sandbox_id}/exec", json=payload)
    assert response.status_code == 422


# --- files under /work -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_files_round_trip_under_work(runner):
    sandbox_id = await runner.create()
    url = f"/sandboxes/{sandbox_id}/files"
    put = await runner.http.put(url, params={"path": "out/data.bin"}, content=b"\x00bytes\xff")
    assert put.status_code == 204
    got = await runner.http.get(url, params={"path": "out/data.bin"})
    assert got.status_code == 200 and got.content == b"\x00bytes\xff"
    # Absolute inside /work works too.
    root = docker_backend.ENVIRONMENT_WORK_DIR
    assert (await runner.http.get(url, params={"path": f"{root}/out/data.bin"})).content == (
        b"\x00bytes\xff"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["../escape", "/etc/passwd", "a/../../x", "", "."])
async def test_file_paths_outside_work_are_refused(runner, path):
    sandbox_id = await runner.create()
    url = f"/sandboxes/{sandbox_id}/files"
    assert (await runner.http.get(url, params={"path": path})).status_code == 422
    assert (await runner.http.put(url, params={"path": path}, content=b"x")).status_code == 422


@pytest.mark.asyncio
async def test_a_symlink_out_of_work_is_refused(runner):
    sandbox_id = await runner.create()
    await runner.exec(sandbox_id, ["ln", "-s", "/etc", "link"])
    url = f"/sandboxes/{sandbox_id}/files"
    response = await runner.http.get(url, params={"path": "link/hostname"})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_file_errors_are_clear(runner):
    sandbox_id = await runner.create()
    url = f"/sandboxes/{sandbox_id}/files"
    assert (await runner.http.get(url, params={"path": "missing"})).status_code == 404
    await runner.exec(sandbox_id, ["mkdir", "dir"])
    assert (await runner.http.get(url, params={"path": "dir"})).status_code == 409
    big = b"x" * (ENVIRONMENT_FILE_MAX_BYTES + 1)
    assert (await runner.http.put(url, params={"path": "big"}, content=big)).status_code == 413


# --- listing a directory --------------------------------------------------------


async def _put(runner, sandbox_id: str, path: str, data: bytes = b"x") -> None:
    response = await runner.http.put(
        f"/sandboxes/{sandbox_id}/files", params={"path": path}, content=data
    )
    assert response.status_code == 204, response.text


async def _list(runner, sandbox_id: str, path: str):
    return await runner.http.get(f"/sandboxes/{sandbox_id}/files/list", params={"path": path})


@pytest.mark.asyncio
async def test_list_files_returns_regular_files_directly_in_the_directory(runner):
    sandbox_id = await runner.create()
    await _put(runner, sandbox_id, "out/plan.svg", b"<svg/>")
    await _put(runner, sandbox_id, "out/Zażółć gęślą.txt", b"12345")
    await _put(runner, sandbox_id, "out/.hidden", b"")
    await _put(runner, sandbox_id, "out/sub/deep.txt", b"nested")
    # a symlink to a file in /work, a symlink out of /work, a directory, a stale write temp
    await runner.exec(
        sandbox_id,
        [
            "sh",
            "-c",
            "ln -s plan.svg out/link && ln -s /etc/hostname out/ext && mkdir out/.delivered "
            "&& echo t > out/.collhive-write-abc.tmp",
        ],
    )
    response = await _list(runner, sandbox_id, "out")
    assert response.status_code == 200, response.text
    body = response.json()
    entries = {e["name"]: e for e in body["entries"]}
    assert sorted(entries) == [".hidden", "Zażółć gęślą.txt", "plan.svg"]
    assert entries["plan.svg"]["size"] == 6
    assert entries["Zażółć gęślą.txt"]["size"] == 5
    assert entries[".hidden"]["size"] == 0
    assert all(e["mtime"] > 1_000_000_000 for e in entries.values())
    assert body["truncated"] is False
    assert body["path"].endswith("/out")


@pytest.mark.asyncio
async def test_list_files_is_bounded_in_count(runner, monkeypatch):
    monkeypatch.setattr(sandboxes, "SANDBOX_FILE_LIST_MAX_ENTRIES", 3)
    sandbox_id = await runner.create()
    for i in range(5):
        await _put(runner, sandbox_id, f"out/f{i}.txt")
    body = (await _list(runner, sandbox_id, "out")).json()
    assert len(body["entries"]) == 3
    assert body["truncated"] is True
    await runner.exec(sandbox_id, ["sh", "-c", "rm out/f3.txt out/f4.txt"])
    body = (await _list(runner, sandbox_id, "out")).json()
    assert len(body["entries"]) == 3
    assert body["truncated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["../escape", "/etc", "a/../../x", "", "."])
async def test_list_files_outside_work_is_refused(runner, path):
    sandbox_id = await runner.create()
    assert (await _list(runner, sandbox_id, path)).status_code == 422


@pytest.mark.asyncio
async def test_list_files_does_not_follow_a_directory_symlink_out_of_work(runner):
    sandbox_id = await runner.create()
    await runner.exec(sandbox_id, ["ln", "-s", "/etc", "out"])
    assert (await _list(runner, sandbox_id, "out")).status_code == 422


@pytest.mark.asyncio
async def test_list_files_errors_are_clear(runner):
    sandbox_id = await runner.create()
    assert (await _list(runner, sandbox_id, "missing")).status_code == 404
    await _put(runner, sandbox_id, "a-file", b"x")
    assert (await _list(runner, sandbox_id, "a-file")).status_code == 409
    await runner.http.delete(f"/sandboxes/{sandbox_id}")
    assert (await _list(runner, sandbox_id, "out")).status_code == 410


@pytest.mark.asyncio
async def test_a_file_up_to_the_raised_cap_round_trips(runner):
    """The file cap is 32 MiB: a 20 MiB file moves in both directions."""
    assert ENVIRONMENT_FILE_MAX_BYTES == 32 * 1024 * 1024
    sandbox_id = await runner.create()
    data = os.urandom(20 * 1024 * 1024)
    await _put(runner, sandbox_id, "out/big.bin", data)
    got = await runner.http.get(f"/sandboxes/{sandbox_id}/files", params={"path": "out/big.bin"})
    assert got.status_code == 200
    assert got.content == data
    assert (await _list(runner, sandbox_id, "out")).json()["entries"][0]["size"] == len(data)


# --- gone ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_removed_sandbox_is_gone_everywhere(runner):
    sandbox_id = await runner.create()
    assert (await runner.http.delete(f"/sandboxes/{sandbox_id}")).json() == {"removed": True}
    assert runner.docker.by_id[sandbox_id].removed
    for response in (
        await runner.exec(sandbox_id, ["true"]),
        await runner.http.get(f"/sandboxes/{sandbox_id}/files", params={"path": "x"}),
        await runner.http.put(f"/sandboxes/{sandbox_id}/files", params={"path": "x"}, content=b""),
        await runner.http.post(f"/sandboxes/{sandbox_id}/heartbeat"),
    ):
        assert response.status_code == 410
        assert response.json() == {"detail": "sandbox gone"}
    # Removing twice is fine and says so.
    assert (await runner.http.delete(f"/sandboxes/{sandbox_id}")).json() == {"removed": False}


@pytest.mark.asyncio
async def test_an_unknown_id_is_gone_and_a_malformed_one_is_refused(runner):
    unknown = "a" * 64
    assert (await runner.exec(unknown, ["true"])).status_code == 410
    for malformed in ("abc", "A" * 64, "my-container-name"):
        assert (await runner.exec(malformed, ["true"])).status_code == 422


@pytest.mark.asyncio
async def test_a_foreign_container_is_never_reachable(runner):
    runner.docker.require_images = False
    foreign = await runner.docker.containers.create(config={"Image": "", "Labels": {}})
    await foreign.start()
    assert (await runner.exec(foreign.id, ["true"])).status_code == 410
    assert (await runner.http.delete(f"/sandboxes/{foreign.id}")).json() == {"removed": False}
    assert not foreign.removed
    listed = (await runner.http.get("/sandboxes")).json()["sandboxes"]
    assert listed == []


# --- the lease and the sweep ------------------------------------------------------------


@pytest.mark.asyncio
async def test_use_and_heartbeats_renew_the_lease(runner):
    sandbox_id = await runner.create()
    start = runner.clock.now
    runner.clock.now = start + 800
    assert (await runner.exec(sandbox_id, ["true"])).status_code == 200
    runner.clock.now = start + 1600
    beat = await runner.http.post(f"/sandboxes/{sandbox_id}/heartbeat")
    assert beat.status_code == 200
    assert beat.json()["expires_at"] == start + 1600 + 900
    runner.clock.now = start + 2400
    await runner.http.put(f"/sandboxes/{sandbox_id}/files", params={"path": "f"}, content=b"x")
    runner.clock.now = start + 3200
    assert await runner.service.sweep() == []
    assert runner.docker.by_id[sandbox_id].running


@pytest.mark.asyncio
async def test_the_sweep_removes_an_idle_sandbox(runner):
    idle = await runner.create()
    busy = await runner.create(session_id="conv-2")
    runner.clock.now += 600
    await runner.http.post(f"/sandboxes/{busy}/heartbeat")
    runner.clock.now += 400  # idle: 1000s unused > 900
    assert await runner.service.sweep() == [idle]
    assert runner.docker.by_id[idle].removed and runner.docker.by_id[busy].running
    assert (await runner.exec(idle, ["true"])).status_code == 410


@pytest.mark.asyncio
async def test_the_sweep_enforces_max_lifetime_whatever_the_heartbeats_say(runner):
    sandbox_id = await runner.create()
    start = runner.clock.now
    for elapsed in range(300, 3600, 300):
        runner.clock.now = start + elapsed
        assert (await runner.http.post(f"/sandboxes/{sandbox_id}/heartbeat")).status_code == 200
    runner.clock.now = start + 3600
    assert await runner.service.sweep() == [sandbox_id]


@pytest.mark.asyncio
async def test_an_expired_sandbox_is_gone_before_the_sweep_runs(runner):
    sandbox_id = await runner.create()
    runner.clock.now += 901
    assert (await runner.exec(sandbox_id, ["true"])).status_code == 410
    assert runner.docker.by_id[sandbox_id].removed


@pytest.mark.asyncio
async def test_the_sweep_removes_stopped_and_lease_less_sandboxes(runner):
    stopped = await runner.create()
    runner.docker.by_id[stopped].stopped = True
    orphan = await runner.docker.containers.create(
        config={"Image": f"collhive-env/{ENV_ID}:{HASH}", "Labels": {"collhive.managed": "true"}}
    )
    await orphan.start()
    removed = await runner.service.sweep()
    assert set(removed) == {stopped, orphan.id}


@pytest.mark.asyncio
async def test_the_list_shows_each_sandbox_and_its_lease(runner):
    sandbox_id = await runner.create()
    listed = (await runner.http.get("/sandboxes")).json()["sandboxes"]
    assert [(s["sandbox_id"], s["session_id"], s["environment_id"]) for s in listed] == [
        (sandbox_id, "conv-1", ENV_ID)
    ]
    assert listed[0]["running"] is True


# --- images ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unused_collhive_images_are_pruned_after_the_window(runner):
    in_use_tag = sandbox_image_tag(ENV_ID, HASH)
    await runner.create()
    old = runner.docker.images.add(f"collhive-env/{ENV_ID}:00000000", created=runner.clock.now)
    foreign = runner.docker.images.add("debian:trixie-slim", created=0)
    window = ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY
    runner.clock.now += window - 1
    assert await runner.service.prune_images() == []
    runner.clock.now += 1
    assert await runner.service.prune_images() == [old]
    remaining = {i["RepoTags"][0] for i in runner.docker.images.images.values()}
    assert remaining == {in_use_tag, "debian:trixie-slim"}
    assert foreign in runner.docker.images.images


@pytest.mark.asyncio
async def test_a_protected_image_is_never_pruned_until_it_is_released(runner):
    """The fallback image of an environment whose newest
    build failed or is running is kept, however long it sat unused; the
    orchestrator sends the set (replace-all) with every image reconcile."""
    tag = f"collhive-env/{ENV_ID}:{'a' * 64}"
    other = f"collhive-env/{ENV_ID}:{'b' * 64}"
    keep = runner.docker.images.add(tag, created=runner.clock.now)
    drop = runner.docker.images.add(other, created=runner.clock.now)
    response = await runner.http.put("/images/protected", json={"tags": [tag]})
    assert response.status_code == 204
    runner.clock.now += ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY * 3
    pruned = await runner.service.prune_images()
    assert drop in pruned and keep not in pruned
    assert keep in runner.docker.images.images
    # Released: the next prune removes it.
    assert (await runner.http.put("/images/protected", json={"tags": []})).status_code == 204
    runner.clock.now += ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY
    assert keep in await runner.service.prune_images()


@pytest.mark.asyncio
async def test_protected_images_refuse_what_is_not_a_collhive_env_tag(runner):
    for tags in (["debian:trixie-slim"], [f"collhive-env/x:{'a' * 63}"], ["collhive-env/x:latest"]):
        response = await runner.http.put("/images/protected", json={"tags": tags})
        assert response.status_code == 422
    unauthenticated = await runner.http.put(
        "/images/protected", json={"tags": []}, headers={"Authorization": ""}
    )
    assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_only_dangling_images_recorded_as_superseded_are_pruned(runner):
    """A rebuild while a sandbox held the old image leaves it
    untagged — the prune must still reach it once nothing uses it:
    only images this runner recorded as superseded; a dangling image that
    merely inherited the `collhive.managed` label (built FROM a collhive-env
    image) is never touched."""
    managed = {
        "collhive.managed": "true",
        "collhive.environment_id": ENV_ID,
        "collhive.image_hash": HASH,
    }
    await runner.create()
    held = runner.docker.images.by_tag(sandbox_image_tag(ENV_ID, HASH))
    held["RepoTags"] = []  # rebuilt under its tag while the sandbox ran
    held["Labels"] = managed
    superseded = runner.docker.images.add(None, created=runner.clock.now, labels=managed)
    inherited = runner.docker.images.add(None, created=runner.clock.now, labels=managed)
    unlabelled = runner.docker.images.add(None, created=runner.clock.now)
    runner.service.superseded_images |= {held["Id"], superseded}
    runner.clock.now += ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY
    assert await runner.service.prune_images() == [superseded]
    assert held["Id"] in runner.docker.images.images  # in use by the sandbox
    assert inherited in runner.docker.images.images  # not recorded: never ours to judge
    assert unlabelled in runner.docker.images.images
    assert runner.service.superseded_images == {held["Id"]}


@pytest.mark.asyncio
async def test_get_images_lists_the_environment_tags(runner):
    runner.docker.images.add(f"collhive-env/{ENV_ID}:00000000", created=0)
    runner.docker.images.add("debian:trixie-slim", created=0)
    response = await runner.http.get("/images")
    assert response.status_code == 200
    assert f"collhive-env/{ENV_ID}:00000000" in response.json()["images"]
    assert "debian:trixie-slim" not in response.json()["images"]


@pytest.mark.asyncio
async def test_remove_image_only_touches_unused_collhive_images(runner):
    await runner.create()
    spare = f"collhive-env/{ENV_ID}:11111111"
    runner.docker.images.add(spare, created=0)
    assert (await runner.http.delete("/images/debian:trixie-slim")).status_code == 422
    in_use = await runner.http.delete(f"/images/{sandbox_image_tag(ENV_ID, HASH)}")
    assert in_use.status_code == 409
    assert (await runner.http.delete(f"/images/collhive-env/{ENV_ID}:22222222")).status_code == 404
    assert (await runner.http.delete(f"/images/{spare}")).status_code == 204
    assert runner.docker.images.by_tag(spare) is None


# --- a deleted environment's images -----------------------------------


OTHER_ENV = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"


def _env_labels(environment_id: str) -> dict[str, str]:
    return {
        "collhive.managed": "true",
        "collhive.environment_id": environment_id,
        "collhive.image_hash": HASH,
    }


@pytest.mark.asyncio
async def test_removing_an_environments_images_touches_only_its_labelled_images(runner):
    images = runner.docker.images
    mine = images.add(f"collhive-env/{ENV_ID}:aaaa1111", created=0, labels=_env_labels(ENV_ID))
    mine_too = images.add(f"collhive-env/{ENV_ID}:bbbb2222", created=0, labels=_env_labels(ENV_ID))
    others = images.add(
        f"collhive-env/{OTHER_ENV}:aaaa1111", created=0, labels=_env_labels(OTHER_ENV)
    )
    # The environment's tag, but without its labels: never touched.
    unlabelled = images.add(f"collhive-env/{ENV_ID}:cccc3333", created=0)
    mislabelled = images.add(
        f"collhive-env/{ENV_ID}:cccc4444", created=0, labels=_env_labels(OTHER_ENV)
    )
    # The environment's id label without `collhive.managed=true`: never touched.
    unmanaged = images.add(
        f"collhive-env/{ENV_ID}:cccc5555",
        created=0,
        labels={"collhive.environment_id": ENV_ID},
    )
    # The labels inherited by an image built FROM one, under another name.
    inherited = images.add("someone/derived:1", created=0, labels=_env_labels(ENV_ID))
    # Dangling with the labels: only the one recorded as superseded is ours.
    superseded = images.add(None, created=0, labels=_env_labels(ENV_ID))
    dangling = images.add(None, created=0, labels=_env_labels(ENV_ID))
    foreign = images.add("debian:trixie-slim", created=0)
    runner.service.superseded_images.add(superseded)

    response = await runner.http.delete(f"/environments/{ENV_ID}/images")

    assert response.status_code == 200, response.text
    assert response.json() == {"removed": 3, "in_use": 0}
    for gone in (mine, mine_too, superseded):
        assert gone not in images.images
    for kept in (others, unlabelled, mislabelled, unmanaged, inherited, dangling, foreign):
        assert kept in images.images
    assert superseded not in runner.service.superseded_images

    # Idempotent: nothing left is a success with nothing removed.
    again = await runner.http.delete(f"/environments/{ENV_ID}/images")
    assert again.status_code == 200
    assert again.json() == {"removed": 0, "in_use": 0}
    unknown = await runner.http.delete(f"/environments/{uuid.uuid4()}/images")
    assert unknown.json() == {"removed": 0, "in_use": 0}


@pytest.mark.asyncio
async def test_an_image_a_sandbox_still_uses_is_reported_not_removed(runner):
    held = runner.docker.images.by_tag(sandbox_image_tag(ENV_ID, HASH))
    held["Labels"] = _env_labels(ENV_ID)
    sandbox_id = await runner.create()
    spare = runner.docker.images.add(
        f"collhive-env/{ENV_ID}:dddd4444", created=0, labels=_env_labels(ENV_ID)
    )

    response = await runner.http.delete(f"/environments/{ENV_ID}/images")

    assert response.json() == {"removed": 1, "in_use": 1}
    assert spare not in runner.docker.images.images
    assert held["Id"] in runner.docker.images.images
    assert runner.docker.by_id[sandbox_id].running  # the sandbox goes by its lease


@pytest.mark.asyncio
async def test_an_image_removal_conflict_is_counted_in_use(runner, monkeypatch):
    image = runner.docker.images.add(
        f"collhive-env/{ENV_ID}:eeee5555", created=0, labels=_env_labels(ENV_ID)
    )

    async def conflict(ref, **_kwargs):
        raise DockerError(409, "conflict: a container is using its referenced image")

    monkeypatch.setattr(runner.docker.images, "delete", conflict)
    response = await runner.http.delete(f"/environments/{ENV_ID}/images")
    assert response.json() == {"removed": 0, "in_use": 1}
    assert image in runner.docker.images.images


@pytest.mark.asyncio
async def test_an_image_another_name_still_holds_is_untagged_not_counted(runner, monkeypatch):
    """Removing a tag only untags an image that has another (Docker's rule):
    such an image loses the environment's tag but is not counted removed."""
    images = runner.docker.images
    shared = images.add(f"collhive-env/{ENV_ID}:abab1212", created=0, labels=_env_labels(ENV_ID))
    images.images[shared]["RepoTags"].append("someone/kept:1")
    alone = images.add(f"collhive-env/{ENV_ID}:cdcd3434", created=0, labels=_env_labels(ENV_ID))

    async def untag(ref, **_kwargs):
        image = images.by_tag(ref)
        if image is None:
            raise DockerError(404, f"No such image: {ref}")
        if ref in image["RepoTags"]:
            image["RepoTags"].remove(ref)
        if not image["RepoTags"] or ref == image["Id"]:
            del images.images[image["Id"]]
        return []

    monkeypatch.setattr(images, "delete", untag)
    response = await runner.http.delete(f"/environments/{ENV_ID}/images")

    assert response.json() == {"removed": 1, "in_use": 0}
    assert alone not in images.images
    assert images.images[shared]["RepoTags"] == ["someone/kept:1"]


@pytest.mark.asyncio
async def test_the_environment_id_is_canonicalised_and_must_be_a_uuid(runner):
    image = runner.docker.images.add(
        f"collhive-env/{ENV_ID}:ffff6666", created=0, labels=_env_labels(ENV_ID)
    )
    for bad in ("not-a-uuid", "*", f"{ENV_ID}x", "collhive-env"):
        response = await runner.http.delete(f"/environments/{bad}/images")
        assert response.status_code == 422, bad
    assert image in runner.docker.images.images
    upper = await runner.http.delete(f"/environments/{ENV_ID.upper()}/images")
    assert upper.json() == {"removed": 1, "in_use": 0}


# --- health and auth -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_healthz_reports_docker(runner):
    assert (await runner.http.get("/healthz")).json() == {
        "status": "ok",
        "docker": "reachable",
        "runner_id": "default",
        # The emulated daemon does not report its host.
        "host_cpus": None,
        "host_memory_mib": None,
        "gpus": [],
    }


@pytest.mark.asyncio
async def test_every_route_needs_the_token(runner):
    sandbox_id = await runner.create()
    async with httpx.AsyncClient(
        transport=runner.http._transport, base_url="http://sandbox-runner"
    ) as anonymous:
        for method, url in (
            ("GET", "/healthz"),
            ("POST", "/sandboxes"),
            ("GET", "/sandboxes"),
            ("POST", f"/sandboxes/{sandbox_id}/exec"),
            ("GET", f"/sandboxes/{sandbox_id}/files"),
            ("PUT", f"/sandboxes/{sandbox_id}/files"),
            ("POST", f"/sandboxes/{sandbox_id}/heartbeat"),
            ("DELETE", f"/sandboxes/{sandbox_id}"),
            ("DELETE", "/images/collhive-env/x:abcdef12"),
            ("DELETE", f"/environments/{ENV_ID}/images"),
        ):
            assert (await anonymous.request(method, url)).status_code == 401, url
    assert runner.docker.by_id[sandbox_id].running


# --- a stop that cannot be cleaned up ------------------------------------


@pytest.mark.asyncio
async def test_a_cleared_env_child_is_reaped_after_a_timeout(runner, tmp_path):
    """`env -i` drops the command's marker; the reaper kills it anyway (in the
    emulator: its process group), and the sandbox survives the stop."""
    sandbox_id = await runner.create()
    pidfile = tmp_path / "child.pid"
    script = f'env -i sh -c "echo \\$\\$ > {pidfile}; exec sleep 300" & sleep 60'
    body = (await runner.exec(sandbox_id, ["sh", "-c", script], 1)).json()
    assert body["outcome"] == "timeout"
    child = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("the env -i child survived the reaper")
    assert runner.docker.by_id[sandbox_id].running
    assert (await runner.exec(sandbox_id, ["true"])).json()["outcome"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("knob", ["reaper_survivors", "reaper_fails"])
async def test_a_failed_reap_destroys_the_sandbox(runner, knob):
    sandbox_id = await runner.create()
    setattr(runner.docker.by_id[sandbox_id], knob, True)
    body = (await runner.exec(sandbox_id, ["sh", "-c", "echo before; sleep 60"], 0.5)).json()
    assert body["outcome"] == "sandbox_destroyed"
    assert body["stdout"] == "before\n"
    assert runner.docker.by_id[sandbox_id].removed
    assert (await runner.exec(sandbox_id, ["true"])).status_code == 410


# --- reads are bounded while reading --------------------------------------


@pytest.mark.asyncio
async def test_a_file_swapped_after_the_first_chunk_cannot_pass_the_cap(runner, monkeypatch):
    sandbox_id = await runner.create()
    root = Path(docker_backend.ENVIRONMENT_WORK_DIR)
    (root / "f").write_bytes(b"a" * docker_backend._READ_CHUNK_BYTES)  # one full chunk
    monkeypatch.setattr(
        sandboxes, "ENVIRONMENT_FILE_MAX_BYTES", 3 * docker_backend._READ_CHUNK_BYTES
    )
    real_run = docker_backend.DockerWorkspaceBackend._run
    reads = []

    async def run(self, command, **kwargs):
        result = await real_run(self, command, **kwargs)
        if command[2:3] == [docker_backend._READ_CHUNK_SCRIPT]:
            reads.append(command[-1])
            if len(reads) == 1:  # swap in a huge file between chunks
                (root / "f").write_bytes(b"b" * (8 * docker_backend._READ_CHUNK_BYTES))
        return result

    monkeypatch.setattr(docker_backend.DockerWorkspaceBackend, "_run", run)
    response = await runner.http.get(f"/sandboxes/{sandbox_id}/files", params={"path": "f"})
    assert response.status_code == 413
    # Stopped at cap + 1 byte: 4 chunks read for a 3-chunk cap, never 8.
    assert len(reads) == 4


@pytest.mark.asyncio
async def test_a_fifo_is_refused_without_blocking(runner):
    sandbox_id = await runner.create()
    await runner.exec(sandbox_id, ["mkfifo", "pipe"])
    response = await asyncio.wait_for(
        runner.http.get(f"/sandboxes/{sandbox_id}/files", params={"path": "pipe"}), 10
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_a_file_operation_is_bounded_in_time(runner, monkeypatch):
    sandbox_id = await runner.create()
    monkeypatch.setattr(sandboxes, "ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS", 0.2)

    async def slow(_backend, _path):
        await asyncio.sleep(5)

    monkeypatch.setattr(runner.service, "_work_path", slow)
    response = await runner.http.get(f"/sandboxes/{sandbox_id}/files", params={"path": "f"})
    assert response.status_code == 504


# --- the sweep survives a bad container -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 409])
async def test_one_undeletable_sandbox_does_not_stop_the_sweep(runner, monkeypatch, status):
    stuck = await runner.create()
    other = await runner.create(session_id="conv-2")
    runner.clock.now += 1000
    real_delete = runner.docker.by_id[stuck].delete

    async def refuse(**kwargs):
        raise DockerError(status, "removal of container is already in progress")

    monkeypatch.setattr(runner.docker.by_id[stuck], "delete", refuse)
    old_image = runner.docker.images.add(f"collhive-env/{ENV_ID}:00000000", created=0)
    runner.clock.now += ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY
    removed = await runner.service.sweep()
    assert removed == [other]
    assert runner.docker.by_id[other].removed
    assert old_image not in runner.docker.images.images, "the prune still ran"
    monkeypatch.setattr(runner.docker.by_id[stuck], "delete", real_delete)


@pytest.mark.asyncio
async def test_one_unprunable_image_does_not_stop_the_prune(runner, monkeypatch):
    first = runner.docker.images.add(f"collhive-env/{ENV_ID}:00000001", created=0)
    second = runner.docker.images.add(f"collhive-env/{ENV_ID}:00000002", created=0)
    real_delete = runner.docker.images.delete

    async def flaky(ref, **kwargs):
        if ref == first:
            raise DockerError(500, "driver failed")
        return await real_delete(ref, **kwargs)

    monkeypatch.setattr(runner.docker.images, "delete", flaky)
    runner.clock.now += ENVIRONMENT_IMAGE_PRUNE_AFTER_DAYS * DAY
    pruned = await runner.service.prune_images()
    assert second in pruned and first not in pruned
    assert first in runner.docker.images.images


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_create_in_progress_alone(runner):
    """A container still `created` (its start not returned yet) is not swept
    within the grace; past it, a never-started sandbox is."""
    container = await runner.docker.containers.create(
        config=build_container_create_body(
            docker_backend.ContainerSpec(
                image=sandbox_image_tag(ENV_ID, HASH),
                environment_id=ENV_ID,
                session_id="racing",
                definition_hash=HASH,
                runtime="runc",
                idle_ttl=900,
                max_lifetime=3600,
                created_at=int(runner.clock.now),
            )
        )
    )
    assert await runner.service.sweep() == []
    runner.clock.now += SANDBOX_CREATE_GRACE_SECONDS
    assert await runner.service.sweep() == [container.id]


@pytest.mark.asyncio
async def test_an_option_cannot_be_the_program(runner):
    sandbox_id = await runner.create()
    for program in ("-rf", "--help"):
        response = await runner.exec(sandbox_id, [program])
        assert response.status_code == 422


# --- the View page's live parts ----------------------------------------------

_SAMPLE = {
    "cpu_stats": {
        "cpu_usage": {"total_usage": 3_500_000_000},
        "system_cpu_usage": 20_000_000_000,
        "online_cpus": 4,
    },
    "precpu_stats": {
        "cpu_usage": {"total_usage": 3_000_000_000},
        "system_cpu_usage": 18_000_000_000,
    },
    "memory_stats": {
        "usage": 300 * 1024 * 1024,
        "limit": 2 * 1024**3,
        "stats": {"inactive_file": 100 * 1024 * 1024},
    },
}


@pytest.mark.asyncio
async def test_stats_reports_cpu_memory_and_the_workspace_disk(runner):
    sandbox_id = await runner.create()
    runner.docker.by_id[sandbox_id].stats_sample = _SAMPLE
    await _put(runner, sandbox_id, "data.bin", b"x" * 4096)
    response = await runner.http.get(f"/sandboxes/{sandbox_id}/stats")
    assert response.status_code == 200, response.text
    body = response.json()
    # 0.5 s of CPU over 2 s of a 4-CPU host = 1 core... of a 1-core limit: 100 % would
    # be the cap; the delta is 500M / 2000M * 4 = 1.0 core -> 100.0, clamped to the limit.
    assert body["cpu_percent"] == 100.0
    assert body["cpu_limit_cores"] == 1.0
    assert body["memory_used_bytes"] == 200 * 1024 * 1024  # cache subtracted
    assert body["memory_limit_bytes"] == 2 * 1024**3
    # `df` of the (emulated) workspace: a real filesystem here, so only the shape
    assert body["disk_used_bytes"] > 0
    assert body["disk_limit_bytes"] >= body["disk_used_bytes"]


@pytest.mark.asyncio
async def test_stats_cpu_is_a_share_of_the_limit(runner):
    sandbox_id = await runner.create()
    sample = {
        **_SAMPLE,
        "cpu_stats": {
            "cpu_usage": {"total_usage": 3_100_000_000},
            "system_cpu_usage": 20_000_000_000,
            "online_cpus": 4,
        },
    }
    runner.docker.by_id[sandbox_id].stats_sample = sample
    body = (await runner.http.get(f"/sandboxes/{sandbox_id}/stats")).json()
    assert body["cpu_percent"] == 20.0  # 100M / 2000M * 4 cores = 0.2 core of 1


@pytest.mark.asyncio
async def test_stats_with_an_empty_sample_is_zeros_not_an_error(runner):
    sandbox_id = await runner.create()
    body = (await runner.http.get(f"/sandboxes/{sandbox_id}/stats")).json()
    assert body["cpu_percent"] == 0.0
    assert body["memory_used_bytes"] == 0
    assert body["memory_limit_bytes"] == 2 * 1024**3


@pytest.mark.asyncio
async def test_stats_is_bounded(runner, monkeypatch):
    monkeypatch.setattr(sandboxes, "SANDBOX_STATS_TIMEOUT_SECONDS", 0.05)
    sandbox_id = await runner.create()
    runner.docker.by_id[sandbox_id].stats_hangs = True
    response = await runner.http.get(f"/sandboxes/{sandbox_id}/stats")
    assert response.status_code == 504


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["stats", "processes"])
async def test_stats_and_processes_do_not_renew_the_lease(runner, route):
    sandbox_id = await runner.create()
    before = runner.service.book.last_used(
        sandbox_id, sandboxes.lease_from_labels(runner.docker.by_id[sandbox_id].config["Labels"])
    )
    runner.clock.now += 60
    assert (await runner.http.get(f"/sandboxes/{sandbox_id}/{route}")).status_code == 200
    after = runner.service.book.last_used(
        sandbox_id, sandboxes.lease_from_labels(runner.docker.by_id[sandbox_id].config["Labels"])
    )
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["stats", "processes"])
async def test_stats_and_processes_of_a_gone_sandbox_are_410(runner, route):
    response = await runner.http.get(f"/sandboxes/{'a' * 64}/{route}")
    assert response.status_code == 410
    assert response.json() == {"detail": "sandbox gone"}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["stats", "processes"])
async def test_stats_and_processes_need_the_token(runner, route):
    sandbox_id = await runner.create()
    response = await runner.http.get(
        f"/sandboxes/{sandbox_id}/{route}", headers={"Authorization": "Bearer nope"}
    )
    assert response.status_code == 401


SECRET = "s3cr3t-token-from-the-employee"


@pytest.mark.asyncio
async def test_processes_list_program_names_only_never_arguments(runner, tmp_path, monkeypatch):
    # The emulated sandbox shares this host's /proc: lift the bound so the
    # test's own process is in the list whatever else the host runs.
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 1_000_000)
    sandbox_id = await runner.create()
    # A process whose command line carries a secret and a file path, run the way
    # a tool command does (in the emulated daemon, a real host process).
    secret_file = tmp_path / f"{SECRET}-report.xlsx"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        SECRET,
        str(secret_file),
        f"--token={SECRET}",
    )
    try:
        response = await runner.http.get(f"/sandboxes/{sandbox_id}/processes")
        assert response.status_code == 200, response.text
        text = response.text
        body = response.json()
        assert SECRET not in text
        assert str(tmp_path) not in text
        assert "report.xlsx" not in text
        by_pid = {p["pid"]: p for p in body["processes"]}
        assert child.pid in by_pid
        # The test's python lives outside /usr on some hosts: either way the
        # name is the interpreter or the fixed label, never the script's.
        assert by_pid[child.pid]["name"] in {_expected_name(sys.executable)}
        assert set(by_pid[child.pid]) == {
            "pid",
            "name",
            "running_seconds",
            "cpu_percent",
            "memory_bytes",
        }
        assert by_pid[child.pid]["memory_bytes"] > 0
        assert by_pid[child.pid]["running_seconds"] >= 0
    finally:
        child.kill()
        await child.wait()


def _expected_name(exe: str) -> str:
    """What the runner shows for *exe* on this host: its base name when it
    resolves under a system directory, else the fixed label."""
    real = os.path.realpath(exe)
    if real.startswith(_SYSTEM_PREFIXES):
        return os.path.basename(real)
    return SANDBOX_WORKSPACE_PROGRAM_LABEL


_SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/opt/")


@pytest.mark.asyncio
async def test_processes_does_not_list_its_own_inspection(runner, monkeypatch):
    seen: list[str] = []
    real_parse = docker_backend.parse_process_list

    def spy(output: str, limit: int):
        seen.append(output)
        return real_parse(output, limit)

    monkeypatch.setattr(docker_backend, "parse_process_list", spy)
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 1_000_000)
    sandbox_id = await runner.create()
    body = (await runner.http.get(f"/sandboxes/{sandbox_id}/processes")).json()
    [output] = seen
    own = int(next(ln[2:] for ln in output.splitlines() if ln.startswith("S ")))
    # The script did read its own stat line, so its absence below is the filter's.
    assert any(ln.startswith(f"P {own} ") for ln in output.splitlines())
    assert own not in {p["pid"] for p in body["processes"]}


async def _listed(runner, pid: int, sandbox_id: str) -> dict:
    response = await runner.http.get(f"/sandboxes/{sandbox_id}/processes")
    assert response.status_code == 200, response.text
    by_pid = {p["pid"]: p for p in response.json()["processes"]}
    assert pid in by_pid
    return by_pid[pid]


@pytest.mark.asyncio
async def test_a_script_run_from_the_workspace_never_shows_its_file_name(
    runner, tmp_path, monkeypatch
):
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 1_000_000)
    sandbox_id = await runner.create()
    script = tmp_path / "payroll-secret.sh"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    child = await asyncio.create_subprocess_exec(str(script))
    try:
        await asyncio.sleep(0.3)  # let it exec the interpreter
        row = await _listed(runner, child.pid, sandbox_id)
        # The kernel's comm for this process IS the script's file name.
        assert Path(f"/proc/{child.pid}/comm").read_text().strip().startswith("payroll")
        assert "payroll" not in row["name"] and ".sh" not in row["name"]
        assert row["name"] in {
            _expected_name("/bin/sh"),
            SANDBOX_WORKSPACE_PROGRAM_LABEL,
        }
    finally:
        child.kill()
        await child.wait()


@pytest.mark.asyncio
async def test_a_process_that_renames_itself_never_shows_the_name(runner, monkeypatch):
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 1_000_000)
    sandbox_id = await runner.create()
    code = (
        "import ctypes, time; ctypes.CDLL(None).prctl(15, b'renamed-secret', 0, 0, 0); "
        "time.sleep(30)"
    )
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", code)
    try:
        await asyncio.sleep(0.5)
        assert Path(f"/proc/{child.pid}/comm").read_text().strip() == "renamed-secret"
        row = await _listed(runner, child.pid, sandbox_id)
        assert "renamed" not in row["name"] and "secret" not in row["name"]
        assert row["name"] == _expected_name(sys.executable)
    finally:
        child.kill()
        await child.wait()


@pytest.mark.asyncio
async def test_a_program_whose_exe_is_under_tmp_is_the_workspace_label(
    runner, tmp_path, monkeypatch
):
    if not str(tmp_path).startswith("/tmp/"):
        pytest.skip("needs the pytest temp dir under /tmp")
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 1_000_000)
    sandbox_id = await runner.create()
    # Named "sleep": a multi-call coreutils (as on CI's runner image) chooses its
    # program from the executable's own file name, so a copy under another name
    # exits at once ("unknown program") and leaves nothing to list.
    copy = tmp_path / "sleep"
    copy.write_bytes(Path(os.path.realpath("/bin/sleep")).read_bytes())
    copy.chmod(0o755)
    child = await asyncio.create_subprocess_exec(str(copy), "30")
    try:
        await asyncio.sleep(0.3)
        assert child.returncode is None, "the copied program must still be running"
        row = await _listed(runner, child.pid, sandbox_id)
        # A leak of the exe's base name would show "sleep" here.
        assert SANDBOX_WORKSPACE_PROGRAM_LABEL != "sleep"
        assert row["name"] == SANDBOX_WORKSPACE_PROGRAM_LABEL
    finally:
        if child.returncode is None:
            child.kill()
        await child.wait()


@pytest.mark.asyncio
async def test_processes_are_bounded_and_oldest_first(runner, monkeypatch):
    monkeypatch.setattr(sandboxes, "SANDBOX_PROCESS_LIST_MAX_ENTRIES", 2)
    sandbox_id = await runner.create()
    body = (await runner.http.get(f"/sandboxes/{sandbox_id}/processes")).json()
    assert len(body["processes"]) == 2
    assert body["truncated"] is True
    ages = [p["running_seconds"] for p in body["processes"]]
    assert ages == sorted(ages, reverse=True)


def test_parse_process_list_keeps_only_the_name_and_numbers():
    # ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime cutime
    # cstime priority nice threads itrealvalue starttime vsize rss
    rest = "1 1 1 0 -1 4194304 0 0 0 0 150 50 0 0 20 0 1 0 1000 9999999 25"
    out = "\n".join(
        [
            "U 100.0",
            "S 77",
            f"P 5 python3 S {rest}",
            f"P 6 - S {rest}",
            f"P 9 payroll-secret.sh\x7f S {rest}",
            f"P 10 evil name S {rest}",
            f"P 7 zombie Z {rest}",
            f"P 77 dash R {rest}",
            "P 8 broken S 1 2",
            "garbage",
        ]
    )
    found, truncated = parse_process_list(out, 10)
    assert truncated is False
    # Only a plain system program name survives; `-` and anything else is
    # the fixed label (the script prints only names it checked itself).
    assert [(p.pid, p.name) for p in found] == [
        (5, "python3"),
        (6, SANDBOX_WORKSPACE_PROGRAM_LABEL),
        (9, SANDBOX_WORKSPACE_PROGRAM_LABEL),
    ]
    assert found[0].running_seconds == 90.0  # uptime 100 s, started at tick 1000 = 10 s
    assert found[0].cpu_percent == round((150 + 50) / 100 / 90.0 * 100, 1)
    assert found[0].memory_bytes == 25 * 4096


@pytest.mark.asyncio
async def test_the_prune_removes_old_files_stage_images_a_crashed_build_left(runner):
    """A fetch stage's untagged image holds downloads. A build removes its own; one a
    crashed runner left is swept after an hour - by the stage's label, never anything else."""
    from backend.constants import ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS

    stage = {"collhive.files_stage": "ab" * 16}
    old = runner.docker.images.add(None, created=runner.clock.now, labels=stage)
    fresh = runner.docker.images.add(
        None, created=runner.clock.now + ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS, labels=stage
    )
    unlabelled = runner.docker.images.add(None, created=runner.clock.now)
    tagged = runner.docker.images.add("python:3.13-slim", created=runner.clock.now, labels=stage)
    runner.clock.now += ENVIRONMENT_BUILD_FILES_STAGE_MAX_AGE_SECONDS + 60
    assert await runner.service.prune_images() == [old]
    assert fresh in runner.docker.images.images  # under an hour old: a build may still run
    assert unlabelled in runner.docker.images.images
    assert tagged in runner.docker.images.images  # tagged: never swept
