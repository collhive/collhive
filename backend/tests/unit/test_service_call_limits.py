"""Per-call memory and temporary-file limits of a service's warm container
the numbers, the refusal on save, the argv of a call, the
container's tmpfs sizes, and the environment a call runs in.

The real kernel behaviour (a memory hog, a /tmp filler, a neighbour that keeps
working, on real Python and Node images) is
``backend/tests/integration/test_service_call_limits_docker.py``.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from backend.constants import (
    DEFAULT_SERVICE_MEMORY_MIB,
    ENVIRONMENT_CONTAINER_MEMORY_BYTES,
    SERVICE_CALL_FSIZE_BYTES,
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    SERVICE_MAX_CONCURRENT_CALLS_MAX,
    SERVICE_MEMORY_MAX_MIB,
    SERVICE_MEMORY_MIN_MIB,
    SERVICE_SHM_BYTES,
    SERVICE_TMP_TMPFS_BYTES,
    service_call_memory_bytes,
    service_call_tmpdir,
    service_max_concurrent_calls_allowed,
    service_memory_mib_needed,
)
from backend.environments.service_validation import ServiceDefinitionError, validate_service
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerWorkspaceBackend,
    build_container_create_body,
)
from backend.sandbox_runner.service_calls import build_call_argv

MIB = 1024 * 1024


def test_the_share_is_the_memory_beyond_the_tmpfs_divided_by_the_concurrent_calls():
    budget = ENVIRONMENT_CONTAINER_MEMORY_BYTES - SERVICE_TMP_TMPFS_BYTES - SERVICE_SHM_BYTES
    assert budget == 1888 * MIB
    assert service_call_memory_bytes(1) == budget
    assert service_call_memory_bytes(5) == budget // 5
    assert service_call_memory_bytes(0) == budget  # never divides by zero


def test_the_most_concurrent_calls_is_the_largest_count_whose_share_still_meets_the_floor():
    allowed = service_max_concurrent_calls_allowed()
    assert allowed == 5
    assert service_call_memory_bytes(allowed) >= SERVICE_CALL_MEMORY_FLOOR_BYTES
    assert service_call_memory_bytes(allowed + 1) < SERVICE_CALL_MEMORY_FLOOR_BYTES
    assert 1 <= allowed <= SERVICE_MAX_CONCURRENT_CALLS_MAX


def test_the_default_concurrent_calls_is_within_the_limit():
    from backend.constants import DEFAULT_SERVICE_MAX_CONCURRENT_CALLS

    assert DEFAULT_SERVICE_MAX_CONCURRENT_CALLS <= service_max_concurrent_calls_allowed()


def test_the_floor_and_caps_are_what_the_measurements_justify():
    # Node needed 248 MiB for a 16 MiB file both ways (Python 144): the floor sits above it.
    assert SERVICE_CALL_MEMORY_FLOOR_BYTES == 320 * MIB > 248 * MIB
    # A single temp file is a quarter of /tmp at most.
    assert SERVICE_CALL_FSIZE_BYTES * 4 <= SERVICE_TMP_TMPFS_BYTES
    assert service_call_tmpdir(200007) == "/tmp/call-200007"


# --- refused on save ------------------------------------------------------------------------


def _valid(**overrides):
    values = {
        "display_name": "Files",
        "runtime": "python",
        "source": "",
        "base_image": "debian:trixie-slim",
        "packages": [],
        "pip_packages": [],
        "npm_packages": [],
        "network_allowlist": [],
        "call_timeout_seconds": 60,
        "max_concurrent_calls": 5,
        "memory_mib": 2048,
        "idle_timeout_seconds": 900,
        "max_lifetime_seconds": 7200,
    }
    values.update(overrides)
    return values


def test_the_most_the_floor_allows_is_accepted():
    validate_service(**_valid(max_concurrent_calls=service_max_concurrent_calls_allowed()))


def test_a_count_whose_share_is_below_the_floor_is_refused_with_the_numbers():
    with pytest.raises(ServiceDefinitionError) as refused:
        validate_service(**_valid(max_concurrent_calls=8))
    assert refused.value.code == "max_concurrent_calls_too_high"
    assert refused.value.field == "max_concurrent_calls"
    assert str(refused.value) == (
        "8 concurrent calls with 2048 MiB give each call 236 MiB; the minimum is 320 MiB. "
        "Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB or more."
    )


def test_a_service_already_over_the_limit_is_untouched_by_an_edit_that_leaves_the_count_alone():
    # The count is judged only when the save sets it: an edit of the code of a service created
    # before the limit existed must not be refused for a setting the admin did not touch.
    validate_service(**_valid(max_concurrent_calls=8), check_memory_share=False)


# --- the argv of a call ---------------------------------------------------------------------


def test_a_calls_argv_carries_its_memory_file_size_and_process_limits_and_makes_its_tmpdir():
    argv = build_call_argv("python", proxychains=False, data_bytes=300 * MIB)
    head = argv[: argv.index("--") + 1]
    assert head == [
        "/usr/bin/prlimit",
        "--nproc=64:64",
        f"--data={300 * MIB}:{300 * MIB}",
        f"--fsize={SERVICE_CALL_FSIZE_BYTES}:{SERVICE_CALL_FSIZE_BYTES}",
        "--",
    ]
    # Then a shell that makes the call's private directory (no -p: an existing one is refused)
    # and replaces itself with the run command.
    assert argv[len(head) : len(head) + 2] == ["/bin/sh", "-c"]
    script = argv[len(head) + 2]
    assert 'mkdir -m 0700 -- "$TMPDIR"' in script and 'exec "$@"' in script
    assert argv[len(head) + 3] == "sh"
    assert argv[-5:] == [
        "/opt/collhive/python/bin/python3",
        "-I",
        "-m",
        "collhive._run",
        "/work/service.py",
    ]


def test_the_data_limit_is_never_the_address_space():
    assert not any("--as" in part for part in build_call_argv("node", proxychains=True))


# --- the container ----------------------------------------------------------------------------

SPEC = ContainerSpec(
    image="collhive-env/x:y",
    environment_id="e",
    session_id="s",
    definition_hash="h",
    runtime="runc",
    idle_ttl=900,
    max_lifetime=3600,
    created_at=1,
)


def test_a_service_container_has_small_tmp_and_shm_tmpfs_and_an_environment_is_unchanged():
    service = build_container_create_body(
        ContainerSpec(**{**SPEC.__dict__, "service_max_concurrent_calls": 4})
    )["HostConfig"]
    environment = build_container_create_body(SPEC)["HostConfig"]
    assert f"size={SERVICE_TMP_TMPFS_BYTES}," in service["Tmpfs"]["/tmp"]
    assert service["ShmSize"] == SERVICE_SHM_BYTES
    assert service["Memory"] == environment["Memory"] == ENVIRONMENT_CONTAINER_MEMORY_BYTES
    assert f"size={256 * MIB}," in environment["Tmpfs"]["/tmp"]
    assert environment["ShmSize"] == 256 * MIB


# --- the environment of a call ----------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="exec shape only")
@pytest.mark.asyncio
async def test_a_call_runs_with_its_private_directory_as_tmpdir_and_home():
    seen: dict = {}

    class Execution:  # what aiodocker's exec returns, as far as run_call touches it
        pass

    class Container:
        async def exec(self, **kwargs):
            seen.update(kwargs)
            return Execution()

    backend = object.__new__(DockerWorkspaceBackend)

    async def ensure():
        return Container()

    async def pump(execution, output, payload=None):
        return 0

    backend._ensure_container = ensure  # noqa: SLF001
    backend._pump = pump  # noqa: SLF001
    await backend.run_call(["/bin/true"], uid=200042, payload=b"{}", timeout=5, max_output=1000)
    assert seen["environment"]["TMPDIR"] == "/tmp/call-200042"
    assert seen["environment"]["HOME"] == "/tmp/call-200042"
    assert seen["user"] == "200042:200042"
    assert asyncio.iscoroutinefunction(DockerWorkspaceBackend.run_call)


# --- the service's own memory (the admin sets it per service) ---------------------------------


def test_the_memory_bounds_and_default():
    assert (SERVICE_MEMORY_MIN_MIB, DEFAULT_SERVICE_MEMORY_MIB, SERVICE_MEMORY_MAX_MIB) == (
        1024,
        2048,
        16384,
    )


def test_the_share_and_the_most_calls_follow_the_services_memory():
    # (4096 - 160 of tmpfs) / 8 calls
    assert service_call_memory_bytes(8, 4096) == (4096 - 160) * MIB // 8 == 492 * MIB
    assert service_max_concurrent_calls_allowed(4096) == (4096 - 160) // 320 == 12
    assert service_max_concurrent_calls_allowed(1024) == 2
    # The default memory is the one every earlier number was computed for.
    assert service_call_memory_bytes(5) == service_call_memory_bytes(5, DEFAULT_SERVICE_MEMORY_MIB)
    assert service_max_concurrent_calls_allowed() == 5
    # What memory a count needs: the floor for each call plus the tmpfs.
    assert service_memory_mib_needed(8) == 8 * 320 + 160 == 2720
    assert service_memory_mib_needed(1) == 480


def test_the_refusal_names_the_memory_and_what_would_fit():
    with pytest.raises(ServiceDefinitionError) as refused:
        validate_service(**_valid(max_concurrent_calls=8, memory_mib=2048))
    assert refused.value.code == "max_concurrent_calls_too_high"
    assert str(refused.value) == (
        "8 concurrent calls with 2048 MiB give each call 236 MiB; the minimum is 320 MiB. "
        "Lower concurrent calls to 5 or fewer, or raise memory to 2720 MiB or more."
    )
    # More memory makes the same count fit.
    validate_service(**_valid(max_concurrent_calls=8, memory_mib=2720))
    validate_service(**_valid(max_concurrent_calls=12, memory_mib=4096))


def test_a_count_no_memory_can_carry_is_refused_without_offering_more_memory():
    with pytest.raises(ServiceDefinitionError) as refused:
        validate_service(**_valid(max_concurrent_calls=64, memory_mib=16384))
    assert str(refused.value) == (
        "64 concurrent calls with 16384 MiB give each call 253 MiB; the minimum is 320 MiB. "
        "Lower concurrent calls to 50 or fewer."
    )


@pytest.mark.parametrize("memory", [1023, 16385, 0, -1])
def test_memory_outside_the_bounds_is_refused(memory):
    with pytest.raises(ServiceDefinitionError) as refused:
        validate_service(**_valid(memory_mib=memory))
    assert (refused.value.code, refused.value.field) == ("memory_out_of_range", "memory_mib")
    assert "between 1024 and 16384" in str(refused.value)


def test_the_container_gets_the_services_memory_and_says_so_in_a_label():
    from backend.constants import ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB

    body = build_container_create_body(
        ContainerSpec(
            **{**SPEC.__dict__, "service_max_concurrent_calls": 8, "service_memory_mib": 4096}
        )
    )
    assert body["HostConfig"]["Memory"] == body["HostConfig"]["MemorySwap"] == 4096 * MIB
    assert body["Labels"][ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB] == "4096"
    # No memory given: the default, as every container made before this setting existed.
    plain = build_container_create_body(
        ContainerSpec(**{**SPEC.__dict__, "service_max_concurrent_calls": 8})
    )
    assert plain["HostConfig"]["Memory"] == 2048 * MIB
    assert plain["Labels"][ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB] == "2048"


def test_the_create_request_carries_the_memory_within_its_bounds():
    from pydantic import ValidationError

    from backend.sandbox_runner.schemas import ServiceSandbox

    assert ServiceSandbox(max_concurrent_calls=8, memory_mib=4096).memory_mib == 4096
    assert ServiceSandbox(max_concurrent_calls=8).memory_mib == 2048
    for bad in (1023, 16385):
        with pytest.raises(ValidationError):
            ServiceSandbox(max_concurrent_calls=8, memory_mib=bad)
