"""Building environment images inside the sandbox runner (`backend/sandbox_runner/images.py` and
`POST /images/build`).

The daemon is the only fake (`FakeImages`: inspect / pull / build / delete
with aiodocker's shapes, recording every call); the real `build_image`, the
real `SandboxService` and the real runner app run on top of it. Real-daemon
coverage is `backend/tests/integration/test_environment_jobs_docker.py`.
"""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from typing import Any

import httpx
import pytest

from backend.constants import (
    ENVIRONMENT_BUILD_NETWORK_MODE,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_IMAGE_HASH,
    ENVIRONMENT_LABEL_MANAGED,
)
from backend.environments.image import image_hash, image_tag
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.docker_backend import DockerError
from backend.sandbox_runner.images import LogTail, build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest

BASE = "debian:trixie-slim"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
TOKEN = "images-test-token"


def _request(packages=("jq",), base=BASE, **runtimes) -> BuildImageRequest:
    return BuildImageRequest(
        environment_id=ENV_ID,
        image_hash=image_hash(base, list(packages), **runtimes),
        base_image=base,
        packages=list(packages),
        **runtimes,
    )


class FakeImages:
    def __init__(self) -> None:
        self.images: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, Any]] = []
        self.build_chunks: list[dict[str, Any]] = [{"stream": "Step 1/2 : FROM x\n"}]
        self.build_error: str | None = None
        self.build_delay = 0.0
        self.pull_volumes: dict[str, Any] | None = None
        self.built_volumes: dict[str, Any] | None = None
        self.dockerfile: str | None = None
        self.context_files: dict[str, bytes] = {}
        # What `images.list` answers (the fetch stage's leftover images).
        self.stage_images: list[dict[str, Any]] = []
        self.build_kwargs: dict[str, Any] = {}
        self.delete_status: int | None = None
        self.tag_early = False
        # Chunks computed from the Dockerfile sent (the listing step's token).
        self.chunks_for: Any = None
        self._next = 0

    def add(self, ref: str, *, volumes=None, labels=None) -> str:
        self._next += 1
        image_id = f"sha256:{self._next:064x}"
        self.images[ref] = {
            "Id": image_id,
            "Config": {"Volumes": volumes, "Labels": labels or {}},
        }
        return image_id

    async def inspect(self, ref: str) -> dict[str, Any]:
        self.calls.append(("inspect", ref))
        if ref not in self.images:
            raise DockerError(404, f"No such image: {ref}")
        return self.images[ref]

    async def pull(self, ref: str, *, stream: bool = False):
        self.calls.append(("pull", ref))
        yield {"status": "Pulling from library/debian", "id": "trixie-slim"}
        yield {"status": "Downloading", "progressDetail": {"current": 1}, "id": "abc"}
        self.add(ref, volumes=self.pull_volumes)

    def build_lines(self, params: dict[str, Any], context: bytes) -> list[dict[str, Any]]:
        """What `POST /build` streams; registers the image when it succeeds."""
        tag = params["t"]
        self.calls.append(("build", tag))
        self.build_kwargs = params
        with tarfile.open(fileobj=io.BytesIO(context), mode="r") as archive:
            self.dockerfile = archive.extractfile("Dockerfile").read().decode()
            self.context_files = {
                m.name: archive.extractfile(m).read() for m in archive.getmembers() if m.isfile()
            }
        if self.tag_early:  # the daemon tags before the consumer stops
            self.build_done(params)
        if self.chunks_for is not None:
            return list(self.chunks_for(self.dockerfile))
        return list(self.build_chunks)

    def build_done(self, params: dict[str, Any]) -> None:
        self.add(params["t"], volumes=self.built_volumes, labels=json.loads(params["labels"]))

    async def list(self, *, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list", json.dumps(filters, sort_keys=True)))
        return list(self.stage_images)

    async def tag(self, ref: str, repo: str, *, tag: str) -> None:
        self.calls.append(("tag", f"{ref} {repo}:{tag}"))
        for image in list(self.images.values()):
            if image["Id"] == ref:
                self.images[f"{repo}:{tag}"] = image

    async def delete(self, ref: str, **_kwargs: Any) -> list[Any]:
        self.calls.append(("delete", ref))
        if self.delete_status is not None:
            raise DockerError(self.delete_status, "refused")
        for tag, image in list(self.images.items()):
            if ref in (tag, image["Id"]):
                del self.images[tag]
        return []


class _FakeContent:
    def __init__(self, response: FakeBuildResponse) -> None:
        self._response = response

    async def readline(self) -> bytes:
        return await self._response.next_line()


class FakeBuildResponse:
    """`POST /build`'s streamed response, the shape aiodocker's
    `json_stream_stream` reads: `content.readline()`, `close()`."""

    def __init__(self, docker: FakeDocker, params: dict[str, Any], context: bytes) -> None:
        self._docker = docker
        self._params = params
        self._lines = docker.images.build_lines(params, context)
        self.content = _FakeContent(self)
        self.closed = False
        docker.responses.append(self)

    async def next_line(self) -> bytes:
        if self._docker.images.build_delay:
            await asyncio.sleep(self._docker.images.build_delay)
        if self._lines:
            return (json.dumps(self._lines.pop(0)) + "\n").encode()
        error = self._docker.images.build_error
        if error is not None:
            self._docker.images.build_error = None
            return (json.dumps({"error": error, "errorDetail": {"message": error}}) + "\n").encode()
        if not self.closed and self._params is not None:
            self._docker.images.build_done(self._params)
            self._params = None
        return b""

    def close(self) -> None:
        self.closed = True


class _FakeContainer:
    def __init__(self, docker: FakeDocker, container_id: str) -> None:
        self._docker = docker
        self._id = container_id

    async def delete(self, **_kwargs: Any) -> None:
        self._docker.removed_containers.append(self._id)


class _FakeContainers:
    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    def container(self, container_id: str) -> _FakeContainer:
        return _FakeContainer(self._docker, container_id)


class FakeDocker:
    def __init__(self) -> None:
        self.images = FakeImages()
        self.containers = _FakeContainers(self)
        self.responses: list[FakeBuildResponse] = []
        self.removed_containers: list[str] = []

    async def _do_query(self, path, method, *, params, headers, data, timeout):
        assert (path, method) == ("build", "POST")
        assert headers["content-type"] == "application/x-tar"
        return FakeBuildResponse(self, params, data)


class FakeHandle:
    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker

    def client(self) -> FakeDocker:
        return self.docker

    async def reachable(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


# --- build_image ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_pulls_a_missing_base_then_builds_a_labelled_tag():
    docker = FakeDocker()
    request = _request(["jq", "curl"])
    result = await build_image(docker, request)

    assert result.outcome == "succeeded", result.error
    tag = image_tag(ENV_ID, request.image_hash)
    assert result.image == tag
    assert result.image_id == docker.images.images[tag]["Id"]
    calls = [name for name, _ in docker.images.calls]
    assert calls[:3] == ["inspect", "pull", "inspect"]
    assert ("build", tag) in docker.images.calls
    kwargs = docker.images.build_kwargs
    assert json.loads(kwargs["labels"]) == {
        ENVIRONMENT_LABEL_MANAGED: "true",
        ENVIRONMENT_LABEL_ENVIRONMENT_ID: ENV_ID,
        ENVIRONMENT_LABEL_IMAGE_HASH: request.image_hash,
    }
    assert kwargs["nocache"] is True and kwargs["forcerm"] is True
    assert kwargs["pull"] is False and kwargs["rm"] is True
    assert kwargs["networkmode"] == ENVIRONMENT_BUILD_NETWORK_MODE
    assert [r.closed for r in docker.responses] == [True]  # the response is closed
    assert docker.images.dockerfile.startswith(f"FROM {BASE}\n")
    assert "--no-install-recommends -- curl jq &&" in docker.images.dockerfile
    assert "Pulling from library/debian" in result.log_tail
    assert "Downloading" not in result.log_tail  # byte progress is dropped
    assert "Step 1/2" in result.log_tail


@pytest.mark.asyncio
async def test_a_base_already_on_the_host_is_not_pulled():
    docker = FakeDocker()
    docker.images.add(BASE)
    result = await build_image(docker, _request())
    assert result.outcome == "succeeded"
    assert "pull" not in [name for name, _ in docker.images.calls]


@pytest.mark.asyncio
async def test_a_base_image_with_volumes_is_refused_before_building():
    """The VOLUME refusal: a pulled base declaring VOLUMEs never builds."""
    docker = FakeDocker()
    docker.images.pull_volumes = {"/data": {}, "/var/lib/x": {}}
    result = await build_image(docker, _request())

    assert result.outcome == "failed"
    assert "VOLUME /data, /var/lib/x" in result.error
    assert "refused" in result.error
    assert result.image_id is None
    assert "build" not in [name for name, _ in docker.images.calls]
    assert "ERROR:" in result.log_tail


@pytest.mark.asyncio
async def test_volumes_on_the_built_image_are_refused_and_the_tag_removed():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.built_volumes = {"/data": {}}
    request = _request()
    result = await build_image(docker, request)
    assert result.outcome == "failed" and "VOLUME /data" in result.error
    assert image_tag(ENV_ID, request.image_hash) not in docker.images.images


@pytest.mark.asyncio
async def test_a_failing_build_step_is_a_failed_outcome_with_the_log():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_chunks = [{"stream": "E: Unable to locate package nosuchpkg\n"}]
    docker.images.build_error = "The command returned a non-zero code: 100"
    result = await build_image(docker, _request(["nosuchpkg"]))
    assert result.outcome == "failed"
    assert result.error == "Docker: The command returned a non-zero code: 100"
    assert "Unable to locate package nosuchpkg" in result.log_tail


@pytest.mark.asyncio
async def test_a_build_past_its_timeout_is_stopped():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_delay = 1.0
    result = await build_image(docker, _request(), timeout=0.05)
    assert result.outcome == "failed"
    assert "longer than" in result.error


@pytest.mark.asyncio
async def test_a_timed_out_build_closes_its_response_and_removes_no_container():
    """Closing the response is what makes the daemon cancel.
    A container id in the build's log — which a build step
    controls — is never acted on, so no container is ever removed."""
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_chunks = [
        {"stream": "Step 2/2 : RUN apt-get update\n"},
        {"stream": " ---> Running in 0123456789ab\n"},
        {"stream": "Get:1 http://deb.debian.org\n"},
    ]
    docker.images.build_delay = 0.05
    request = _request()
    result = await build_image(docker, request, timeout=0.12)
    assert result.outcome == "failed" and "stopped" in result.error
    assert [r.closed for r in docker.responses] == [True]
    assert docker.removed_containers == []
    assert image_tag(ENV_ID, request.image_hash) not in docker.images.images


@pytest.mark.asyncio
async def test_a_tag_the_stopped_build_still_made_is_undone():
    docker = FakeDocker()
    docker.images.add(BASE)
    request = _request()
    tag = image_tag(ENV_ID, request.image_hash)
    previous = docker.images.add(tag, labels={ENVIRONMENT_LABEL_MANAGED: "true"})
    # Untagged by the stopped build, the previous image still exists by id.
    docker.images.images[previous] = docker.images.images[tag]
    docker.images.tag_early = True
    docker.images.build_delay = 0.2
    result = await build_image(docker, request, timeout=0.05)
    assert result.outcome == "failed"
    assert docker.images.images[tag]["Id"] == previous  # the previous image is back
    assert len([c for c in docker.images.calls if c[0] == "delete"]) == 1


@pytest.mark.asyncio
async def test_a_cancelled_build_closes_its_response_too():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_delay = 0.5
    task = asyncio.create_task(build_image(docker, _request()))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r.closed for r in docker.responses] == [True]


@pytest.mark.asyncio
async def test_a_rebuild_removes_the_image_it_untagged():
    docker = FakeDocker()
    docker.images.add(BASE)
    request = _request()
    tag = image_tag(ENV_ID, request.image_hash)
    old_id = docker.images.add(tag, labels={ENVIRONMENT_LABEL_MANAGED: "true"})
    result = await build_image(docker, request)
    assert result.outcome == "succeeded"
    assert result.image_id != old_id
    assert ("delete", old_id) in docker.images.calls


@pytest.mark.asyncio
async def test_a_rebuild_leaves_an_untagged_image_a_container_uses():
    docker = FakeDocker()
    docker.images.add(BASE)
    request = _request()
    old = docker.images.add(image_tag(ENV_ID, request.image_hash))
    docker.images.delete_status = 409
    superseded: set[str] = set()
    result = await build_image(docker, request, superseded=superseded)
    assert result.outcome == "succeeded"  # the in-use previous image is not an error
    assert superseded == {old}  # recorded, for the prune to remove once unused


def test_log_tail_keeps_the_end_within_its_bound():
    tail = LogTail(10)
    tail.add("0123456789")
    tail.add("abcdef")
    assert tail.text() == "6789abcdef"
    assert tail.truncated
    tail = LogTail(4)
    tail.add("ab€")  # a cut inside a multi-byte character drops the fragment
    assert tail.text() in ("b€", "€")


# --- the request ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"image_hash": "0" * 64},  # not the hash of this definition
        {"packages": ["jq", "jq"]},
        {"packages": ["jq; id"]},
        {"python_enabled": True},  # a changed field with the old hash
        {"pip_packages": ["pandas"]},  # a list without its box
        {"npm_packages": ["lodash"]},
        {"python_enabled": True, "pip_packages": ["git+https://x/y"]},
        {"node_enabled": True, "npm_packages": ["lodash@http://x/y.tgz"]},
        {"python_enabled": True, "pip_packages": ["a", "A"]},
        {"base_image": "debian:trixie-slim\nRUN id"},
        {"privileged": True},  # no extra field
    ],
)
def test_the_build_request_refuses_what_it_does_not_allow(change):
    body = _request().model_dump() | change
    with pytest.raises(ValueError):
        BuildImageRequest.model_validate(body)


# --- through the runner's API ------------------------------------------------------------


@pytest.fixture
def api():
    docker = FakeDocker()
    docker.images.add(BASE)
    service = SandboxService(FakeHandle(docker), runtime="runc", max_output_bytes=1024)
    app = create_runner_app(token=TOKEN, service=service)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    return client, docker


@pytest.mark.asyncio
async def test_post_images_build_answers_the_outcome(api):
    client, docker = api
    async with client:
        response = await client.post("/images/build", json=_request().model_dump())
        assert response.status_code == 200
        body = response.json()
        assert body["outcome"] == "succeeded"
        assert body["image"] in docker.images.images

        refused = await client.post(
            "/images/build", json=_request().model_dump() | {"network_mode": "host"}
        )
        assert refused.status_code == 422

        unauthenticated = await client.post(
            "/images/build", json=_request().model_dump(), headers={"Authorization": ""}
        )
        assert unauthenticated.status_code == 401


@pytest.mark.asyncio
async def test_post_images_build_reports_a_failed_build_as_200_failed(api):
    client, docker = api
    docker.images.build_error = "boom"
    async with client:
        response = await client.post("/images/build", json=_request().model_dump())
    assert response.status_code == 200
    assert response.json()["outcome"] == "failed"
    assert response.json()["error"] == "Docker: boom"


def test_the_tar_context_holds_only_the_dockerfile():
    from backend.sandbox_runner.images import _context

    buffer = _context("FROM x\n")
    with tarfile.open(fileobj=io.BytesIO(buffer.read()), mode="r") as archive:
        assert archive.getnames() == ["Dockerfile"]


def test_aiodocker_request_path_the_build_relies_on_is_still_there():
    """`docker_backend.open_build` calls aiodocker's private `_do_query` (the
    path `images.build` itself uses) to own the response and close it; a
    lock upgrade that renames it must fail here, not on a real build."""
    import inspect

    import aiodocker

    parameters = inspect.signature(aiodocker.Docker._do_query).parameters
    assert {"path", "method", "params", "headers", "data", "timeout"} <= set(parameters)


# --- Python / Node.js ----------------------------------------------------------


def _token_from(dockerfile: str) -> str:
    import re

    return re.search(r"([0-9a-f]{32}) pip", dockerfile).group(1)


@pytest.mark.asyncio
async def test_a_python_build_sends_the_runtime_dockerfile_and_returns_the_versions():
    docker = FakeDocker()
    docker.images.add(BASE)

    def stream(dockerfile: str):
        token = _token_from(dockerfile)
        return [
            {"stream": "Step 4/9 : RUN pip install ...\n"},
            {"stream": f"{token} pip pandas 2.2.3\n{token} pip numpy 2.0.1\n"},
            {"stream": f"{token} npm lodash 4.17.21\n"},
        ]

    docker.images.chunks_for = stream
    request = _request(
        ["jq"],
        python_enabled=True,
        node_enabled=True,
        pip_packages=["pandas==2.2.3"],
        npm_packages=["lodash"],
    )
    result = await build_image(docker, request)

    assert result.outcome == "succeeded", result.error
    dockerfile = docker.images.dockerfile
    assert "python3 python3-venv" in dockerfile and "nodejs" in dockerfile
    assert '"pandas==2.2.3"' in dockerfile and '"lodash"' in dockerfile
    assert result.installed == {
        "pip": [["numpy", "2.0.1"], ["pandas", "2.2.3"]],
        "npm": [["lodash", "4.17.21"]],
    }


@pytest.mark.asyncio
async def test_a_forged_listing_line_from_an_install_script_is_ignored():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.chunks_for = lambda dockerfile: [
        {"stream": "0123456789abcdef0123456789abcdef pip evil 6.6.6\n"},
        {"stream": f"{_token_from(dockerfile)} pip real 1.0\n"},
    ]
    result = await build_image(docker, _request([], python_enabled=True, pip_packages=["real"]))
    assert result.installed == {"pip": [["real", "1.0"]], "npm": []}


@pytest.mark.asyncio
async def test_a_build_without_runtimes_has_no_token_and_no_installed():
    docker = FakeDocker()
    docker.images.add(BASE)
    result = await build_image(docker, _request())
    assert result.installed == {}
    assert "pip freeze" not in docker.images.dockerfile


@pytest.mark.asyncio
async def test_a_failed_pip_install_names_the_package():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_chunks = [
        {"stream": "Collecting pandas==3.1.0\n"},
        {
            "stream": "ERROR: Could not find a version that satisfies the requirement "
            "pandas==3.1.0 (from versions: 2.2.3)\n"
            "ERROR: No matching distribution found for pandas==3.1.0\n"
        },
    ]
    docker.images.build_error = (
        "The command '/opt/collhive/python/bin/pip' returned a non-zero code: 1"
    )
    result = await build_image(
        docker, _request([], python_enabled=True, pip_packages=["pandas==3.1.0"])
    )
    assert result.outcome == "failed"
    assert result.error == (
        "pip: pandas==3.1.0: no matching version (wheels only: install scripts are off)"
    )
    # The full log, with Docker's own error, stays.
    assert "returned a non-zero code: 1" in result.log_tail
    assert "No matching distribution found" in result.log_tail


@pytest.mark.asyncio
async def test_a_failed_npm_install_names_the_package_and_an_apt_failure_keeps_its_error():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_chunks = [
        {
            "stream": "npm error code ETARGET\n"
            "npm error notarget No matching version found for x@99.\n"
        }
    ]
    docker.images.build_error = "boom"
    result = await build_image(docker, _request([], node_enabled=True, npm_packages=["x@99"]))
    assert result.error == "npm: x@99: no matching version"

    docker.images.build_chunks = [{"stream": "E: Unable to locate package nosuchpkg\n"}]
    docker.images.build_error = "apt failed"
    result = await build_image(docker, _request(["nosuchpkg"], python_enabled=True))
    assert result.error == "Docker: apt failed"


# --- pinned build-time files ------------------------------------------------


def _files_request(files, **kw) -> BuildImageRequest:
    return BuildImageRequest(
        environment_id=ENV_ID,
        image_hash=image_hash(BASE, ["libx11-6"], files=files, **kw),
        base_image=BASE,
        packages=["libx11-6"],
        files=files,
        **kw,
    )


_FILE = {
    "url": "https://download.example.com/blender-4.5.0.tar.xz",
    "sha256": "a" * 64,
    "path": "/opt/blender",
    "unpack": True,
}


@pytest.mark.asyncio
async def test_a_files_build_pulls_the_fetch_image_and_ships_the_script_and_the_list():
    from backend.constants import ENVIRONMENT_BUILD_FILES_FETCH_IMAGE
    from backend.environments import build_files

    docker = FakeDocker()
    docker.images.add(BASE)

    def stream(dockerfile: str):
        import re

        spec = json.loads(docker.images.context_files["collhive-files/files.json"])
        token = spec["token"]
        assert re.fullmatch(r"[0-9a-f]{32}", token)
        return [{"stream": f"files[0]: ok\n{token} file 0 12345\n"}]

    docker.images.chunks_for = stream
    result = await build_image(docker, _files_request([_FILE]))

    assert result.outcome == "succeeded", result.error
    assert ("pull", ENVIRONMENT_BUILD_FILES_FETCH_IMAGE) in docker.images.calls
    assert docker.images.dockerfile.startswith(f"FROM {ENVIRONMENT_BUILD_FILES_FETCH_IMAGE} AS ")
    assert docker.images.context_files["collhive-files/fetch.py"] == build_files.script_bytes()
    spec = json.loads(docker.images.context_files["collhive-files/files.json"])
    assert spec["files"] == [{**_FILE, "strip_components": 0}]
    assert result.installed == {"pip": [], "npm": [], "files": [[0, 12345]]}


@pytest.mark.asyncio
async def test_a_fetch_image_already_on_the_host_is_not_pulled():
    from backend.constants import ENVIRONMENT_BUILD_FILES_FETCH_IMAGE

    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.add(ENVIRONMENT_BUILD_FILES_FETCH_IMAGE)
    await build_image(docker, _files_request([_FILE]))
    assert ("pull", ENVIRONMENT_BUILD_FILES_FETCH_IMAGE) not in docker.images.calls


@pytest.mark.asyncio
async def test_a_build_without_files_ships_nothing_extra():
    docker = FakeDocker()
    docker.images.add(BASE)
    await build_image(docker, _request())
    assert list(docker.images.context_files) == ["Dockerfile"]


@pytest.mark.asyncio
async def test_a_failed_file_is_named_by_its_entry():
    docker = FakeDocker()
    docker.images.add(BASE)
    message = "files[0]: the download's sha256 is " + "c" * 64 + ", expected " + "a" * 64
    docker.images.chunks_for = lambda dockerfile: [
        {"stream": "ERROR: " + message + "\n"},
        {
            "stream": json.loads(docker.images.context_files["collhive-files/files.json"])["token"]
            + " fileserror "
            + message
            + "\n"
        },
    ]
    docker.images.build_error = "The command '/usr/local/bin/python3' returned a non-zero code: 1"
    result = await build_image(docker, _files_request([_FILE]))
    assert result.outcome == "failed"
    assert result.error == message
    assert "returned a non-zero code: 1" in result.log_tail


@pytest.mark.asyncio
async def test_a_forged_file_error_line_without_the_token_is_ignored():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.chunks_for = lambda dockerfile: [
        {"stream": "0123456789abcdef0123456789abcdef fileserror files[0]: forged\n"}
    ]
    docker.images.build_error = "apt failed"
    result = await build_image(docker, _files_request([_FILE]))
    assert result.error == "Docker: apt failed"


def test_the_runner_re_validates_the_files_of_a_request():
    import pydantic

    good = _files_request([_FILE])
    assert good.files[0].path == "/opt/blender"
    for change in (
        {"url": "http://download.example.com/blender.tar.xz"},
        {"url": "https://user:pw@download.example.com/blender.tar.xz"},
        {"url": "https://10.1.2.3/blender.tar.xz"},
        {"url": "https://169.254.169.254/x.tar.xz"},
        {"sha256": "A" * 64},
        {"sha256": "a" * 63},
        {"path": "/etc/cron.d/x"},
        {"path": "/opt/collhive/python"},
        {"path": "/opt/../etc/x"},
        {"path": "/opt/a b"},
        {"url": "https://download.example.com/blender.bin"},  # unpack of a non-archive
    ):
        files = [{**_FILE, **change}]
        with pytest.raises(pydantic.ValidationError):
            BuildImageRequest(
                environment_id=ENV_ID,
                image_hash=good.image_hash,
                base_image=BASE,
                packages=["libx11-6"],
                files=files,
            )


def test_the_runner_refuses_a_hash_that_ignores_the_files():
    import pydantic

    with pytest.raises(pydantic.ValidationError, match="image_hash"):
        BuildImageRequest(
            environment_id=ENV_ID,
            image_hash=image_hash(BASE, ["libx11-6"]),
            base_image=BASE,
            packages=["libx11-6"],
            files=[_FILE],
        )
    other = {**_FILE, "sha256": "b" * 64}
    with pytest.raises(pydantic.ValidationError, match="image_hash"):
        BuildImageRequest(
            environment_id=ENV_ID,
            image_hash=image_hash(BASE, ["libx11-6"], files=[_FILE]),
            base_image=BASE,
            packages=["libx11-6"],
            files=[other],
        )


def test_the_runner_refuses_too_many_files_duplicates_and_extra_fields():
    import pydantic

    many = [
        {**_FILE, "path": f"/opt/f{i}", "unpack": False, "url": "https://e.com/x"}
        for i in range(33)
    ]
    with pytest.raises(pydantic.ValidationError):
        BuildImageRequest(
            environment_id=ENV_ID,
            image_hash="0" * 64,
            base_image=BASE,
            packages=[],
            files=many,
        )
    with pytest.raises(pydantic.ValidationError):
        _files_request([_FILE, {**_FILE, "url": "https://e.com/other.tar.gz"}])
    with pytest.raises(pydantic.ValidationError):
        BuildImageRequest(
            environment_id=ENV_ID,
            image_hash="0" * 64,
            base_image=BASE,
            packages=[],
            files=[{**_FILE, "mode": "0777"}],
        )


def test_a_stdio_mcp_service_image_request_cannot_carry_files():
    import pydantic

    with pytest.raises(pydantic.ValidationError, match="stdio MCP"):
        BuildImageRequest(
            environment_id=ENV_ID,
            image_hash="0" * 64,
            base_image=BASE,
            packages=[],
            python_enabled=True,
            pip_packages=["x==1"],
            service_runtime_version=1,
            mcp_program="x",
            files=[_FILE],
        )


@pytest.mark.asyncio
async def test_the_fetch_stage_image_of_this_build_is_removed_whatever_the_outcome():
    from backend.constants import ENVIRONMENT_LABEL_FILES_STAGE

    for fails in (False, True):
        docker = FakeDocker()
        docker.images.add(BASE)
        docker.images.stage_images = [{"Id": "sha256:" + "5" * 64}]
        if fails:
            docker.images.build_error = "boom"
        result = await build_image(docker, _files_request([_FILE]))
        assert (result.outcome == "failed") is fails
        token = json.loads(docker.images.context_files["collhive-files/files.json"])["token"]
        # the Dockerfile labels the stage's last image with the build's own token ...
        assert f"LABEL {ENVIRONMENT_LABEL_FILES_STAGE}={token}\n" in docker.images.dockerfile
        # ... and only untagged images carrying that very label are looked up and removed
        [listed] = [json.loads(arg) for name, arg in docker.images.calls if name == "list"]
        assert listed == {
            "dangling": ["true"],
            "label": [f"{ENVIRONMENT_LABEL_FILES_STAGE}={token}"],
        }
        assert ("delete", "sha256:" + "5" * 64) in docker.images.calls


@pytest.mark.asyncio
async def test_a_build_without_files_looks_for_no_stage_image():
    docker = FakeDocker()
    docker.images.add(BASE)
    await build_image(docker, _request(["jq"], python_enabled=True))
    assert not [c for c in docker.images.calls if c[0] == "list"]


@pytest.mark.asyncio
async def test_a_base_without_a_shell_is_named_for_the_files_guard():
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_error = (
        'OCI runtime create failed: exec: "/bin/sh": stat /bin/sh: no such file or directory'
    )
    result = await build_image(docker, _files_request([_FILE]))
    assert result.outcome == "failed"
    assert result.error == "The base image has no /bin/sh, which build-time files need."
    # without files the daemon's own words stay
    docker = FakeDocker()
    docker.images.add(BASE)
    docker.images.build_error = 'exec: "/bin/sh": stat /bin/sh: no such file or directory'
    assert (await build_image(docker, _request(["jq"]))).error.startswith("Docker: ")
