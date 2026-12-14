"""A sandbox's size on the runner and on the wire: the container-create
body applies the CPUs, memory and /work size CollHive asks for, the runner checks only the absolute
bounds, the client sends a size only when it is not today's, a runner that predates sizes is named,
and /healthz reports the Docker host's capacity."""

from __future__ import annotations

import dataclasses

import httpx
import httpx2
import pytest
from pydantic import ValidationError

from backend.constants import (
    ENVIRONMENT_CONTAINER_MEMORY_BYTES,
    ENVIRONMENT_CONTAINER_NANO_CPUS,
    ENVIRONMENT_TMP_TMPFS_BYTES,
    ENVIRONMENT_WORK_TMPFS_BYTES,
)
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import (
    SandboxRunnerClient,
    SandboxRunnerPredatesSizesClientError,
    SandboxRunnerRequestError,
    _create_body,
)
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerHandle,
    build_container_create_body,
)
from backend.sandbox_runner.sandboxes import SandboxService, _limits
from backend.sandbox_runner.schemas import CreateSandboxRequest
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

MIB = 1024 * 1024
SPEC = ContainerSpec(
    image="collhive-env/env-1:abc123",
    environment_id="env-1",
    session_id="sess-1",
    definition_hash="abc123",
    runtime="runc",
    idle_ttl=900,
    max_lifetime=7200,
    created_at=1_760_000_000,
)
CREATE = {
    "environment_id": "env-1",
    "definition_hash": "a" * 64,
    "session_id": "svc-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}


# --- the create body -------------------------------------------------------------------------


def test_the_default_spec_builds_todays_body():
    host = build_container_create_body(SPEC)["HostConfig"]
    assert host["NanoCpus"] == ENVIRONMENT_CONTAINER_NANO_CPUS == 1_000_000_000
    assert host["Memory"] == host["MemorySwap"] == ENVIRONMENT_CONTAINER_MEMORY_BYTES
    assert host["Tmpfs"]["/work"].startswith(
        f"rw,exec,nosuid,nodev,size={ENVIRONMENT_WORK_TMPFS_BYTES},"
    )
    assert host["Tmpfs"]["/tmp"].startswith(
        f"rw,exec,nosuid,nodev,size={ENVIRONMENT_TMP_TMPFS_BYTES},"
    )


def test_the_size_is_applied_as_nanocpus_memory_and_the_work_tmpfs():
    spec = dataclasses.replace(SPEC, cpus=2, memory_mib=3072, work_mib=1536)
    host = build_container_create_body(spec)["HostConfig"]
    assert host["NanoCpus"] == 2_000_000_000
    assert host["Memory"] == 3072 * MIB
    assert host["MemorySwap"] == 3072 * MIB  # no swap: memory + swap equals memory
    assert host["Tmpfs"]["/work"].startswith(f"rw,exec,nosuid,nodev,size={1536 * MIB},")
    # /tmp is not a setting.
    assert host["Tmpfs"]["/tmp"].startswith(
        f"rw,exec,nosuid,nodev,size={ENVIRONMENT_TMP_TMPFS_BYTES},"
    )


def test_a_service_container_takes_its_cpus_and_keeps_its_own_memory():
    spec = dataclasses.replace(
        SPEC, service_max_concurrent_calls=2, service_memory_mib=4096, cpus=4
    )
    host = build_container_create_body(spec)["HostConfig"]
    assert host["NanoCpus"] == 4_000_000_000
    assert host["Memory"] == 4096 * MIB
    with pytest.raises(ValueError, match="service_memory_mib"):
        build_container_create_body(
            dataclasses.replace(SPEC, service_max_concurrent_calls=2, memory_mib=4096)
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cpus", 0),
        ("cpus", 65),
        ("memory_mib", 1023),
        ("memory_mib", 262145),
        ("work_mib", 255),
        ("work_mib", 65537),
    ],
)
def test_the_runner_checks_the_absolute_bounds_and_nothing_else(field, value):
    with pytest.raises(ValueError, match=field):
        build_container_create_body(dataclasses.replace(SPEC, **{field: value}))
    # CollHive's maximum is its own policy: the runner builds a 64-CPU, 256-GiB box without asking.
    big = dataclasses.replace(SPEC, cpus=64, memory_mib=262144, work_mib=65536)
    assert build_container_create_body(big)["HostConfig"]["NanoCpus"] == 64_000_000_000


def test_the_limits_a_sandbox_was_created_with_are_read_back_from_its_host_config():
    inspect = {"HostConfig": {"NanoCpus": 3_000_000_000, "Memory": 5 * 1024 * MIB}}
    assert _limits(inspect) == (3.0, 5 * 1024 * MIB)
    # One without them (an older reading) has today's.
    assert _limits({}) == (1.0, ENVIRONMENT_CONTAINER_MEMORY_BYTES)


# --- the request and the schemas ---------------------------------------------------------------


def test_the_request_schema_checks_the_absolute_bounds_and_defaults_to_todays_size():
    request = CreateSandboxRequest.model_validate(CREATE)
    assert (request.cpus, request.memory_mib, request.work_mib) == (1, 2048, 1024)
    for field, value in (("cpus", 65), ("memory_mib", 512), ("work_mib", 100000)):
        with pytest.raises(ValidationError):
            CreateSandboxRequest.model_validate({**CREATE, field: value})
    # A service's size is in `service`.
    with pytest.raises(ValidationError, match="takes its size from `service`"):
        CreateSandboxRequest.model_validate(
            {**CREATE, "cpus": 2, "service": {"max_concurrent_calls": 1}}
        )


def test_the_request_omits_every_size_that_is_todays():
    plain = _create_body(CreateSandboxRequest.model_validate(CREATE))
    assert not {"cpus", "memory_mib", "work_mib"} & plain.keys()
    service = _create_body(
        CreateSandboxRequest.model_validate({**CREATE, "service": {"max_concurrent_calls": 1}})
    )
    assert "cpus" not in service["service"] and "call_nproc" not in service["service"]


def test_the_request_sends_only_the_sizes_that_differ():
    only_cpus = _create_body(CreateSandboxRequest.model_validate({**CREATE, "cpus": 4}))
    assert only_cpus["cpus"] == 4 and "memory_mib" not in only_cpus and "work_mib" not in only_cpus
    sized = _create_body(
        CreateSandboxRequest.model_validate(
            {**CREATE, "cpus": 2, "memory_mib": 3072, "work_mib": 1536}
        )
    )
    assert (sized["cpus"], sized["memory_mib"], sized["work_mib"]) == (2, 3072, 1536)
    service = _create_body(
        CreateSandboxRequest.model_validate(
            {**CREATE, "service": {"max_concurrent_calls": 1, "cpus": 3}}
        )
    )
    assert service["service"]["cpus"] == 3 and "cpus" not in service


def _unknown(loc):
    return {
        "detail": [{"type": "extra_forbidden", "loc": loc, "msg": "Extra inputs are not permitted"}]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loc",
    [["body", "cpus"], ["body", "memory_mib"], ["body", "work_mib"], ["body", "service", "cpus"]],
)
async def test_a_runner_that_predates_sizes_is_named(loc):
    def client(body, status=422):
        return SandboxRunnerClient(
            "http://sandbox-runner:8100",
            "tok",
            name="Render box",
            transport=httpx2.MockTransport(lambda r: httpx2.Response(status, json=body)),
        )

    request = CreateSandboxRequest.model_validate({**CREATE, "cpus": 4})
    with pytest.raises(SandboxRunnerPredatesSizesClientError) as raised:
        await client(_unknown(loc)).create_sandbox(request)
    assert str(raised.value) == "The sandbox runner «Render box» predates sandbox sizes; update it."
    # A current runner's range error, another 422 and the same body under another status stay
    # the generic error.
    range_error = {
        "detail": [{"type": "less_than_equal", "loc": loc, "msg": "Input should be <= 64"}]
    }
    other = {"detail": [{"type": "missing", "loc": ["body", "idle_ttl"], "msg": "required"}]}
    for body, status in ((range_error, 422), (other, 422), (_unknown(loc), 400)):
        with pytest.raises(SandboxRunnerRequestError) as generic:
            await client(body, status).create_sandbox(request)
        assert not isinstance(generic.value, SandboxRunnerPredatesSizesClientError), (body, status)


# --- /healthz ----------------------------------------------------------------------------------


class _HandleWithHost(EmulatedHandle):
    def __init__(self, docker, *, cpus, memory_mib, reachable=True):
        super().__init__(docker, reachable=reachable)
        self._host = (cpus, memory_mib)

    async def host_capacity(self):
        return self._host


@pytest.mark.asyncio
async def test_healthz_reports_the_docker_hosts_cpus_and_memory(tmp_path):
    handle = _HandleWithHost(EmulatedDocker(tmp_path), cpus=16, memory_mib=65536)
    app = create_runner_app(
        token="t", service=SandboxService(handle, runtime="runc", max_output_bytes=1024)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://r"
    ) as client:
        response = await client.get("/healthz", headers={"Authorization": "Bearer t"})
    assert response.json() == {
        "status": "ok",
        "docker": "reachable",
        "runner_id": "default",
        "host_cpus": 16,
        "host_memory_mib": 65536,
        "gpus": [],
    }


@pytest.mark.asyncio
async def test_the_handle_reads_ncpu_and_memtotal_from_docker_info():
    class FakeSystem:
        def __init__(self, info):
            self._info = info

        async def info(self):
            return self._info

    class FakeDocker:
        def __init__(self, info):
            self.system = FakeSystem(info)

    def handle(info):
        h = DockerHandle(None)
        h._docker = FakeDocker(info)  # noqa: SLF001 - the Docker seam
        return h

    assert await handle({"NCPU": 4, "MemTotal": 8 * 1024 * MIB}).host_capacity() == (4, 8192)
    assert await handle({}).host_capacity() == (None, None)
    assert await handle({"NCPU": 0, "MemTotal": -1}).host_capacity() == (None, None)
