"""A service's threads per call (migration 0186): the bounds, the argv of a call, the
container's pids limit and label, the config hash (unchanged at the default 64, so an upgrade
replaces no container), the create request, the definition's field, and a kept process.

The real kernel behaviour (a headless browser failing at 64 and working at 256) is
``backend/tests/integration/test_service_call_nproc_docker.py``.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError as PydanticValidationError

from backend.constants import (
    DEFAULT_SERVICE_CALL_NPROC,
    ENVIRONMENT_LABEL_SERVICE_CALL_NPROC,
    SERVICE_CALL_NPROC_MAX,
    SERVICE_CALL_NPROC_MIN,
    SERVICE_SANDBOX_PIDS_BASE,
)
from backend.environments.service_validation import ServiceDefinitionError, validate_service
from backend.sandbox_runner.docker_backend import ContainerSpec, build_container_create_body
from backend.sandbox_runner.schemas import ServiceSandbox
from backend.sandbox_runner.service_calls import build_call_argv
from backend.schemas.definitions import ServiceDefinition, definition_json
from backend.services.service_containers import ServiceCallInfo, config_hash
from backend.tests.unit.test_service_call_limits import SPEC, _valid
from backend.tests.unit.test_service_network_access_runtime import (
    HASH_ALLOWLIST,
    HASH_NO_NETWORK,
    HASH_PER_USER,
)


def test_the_bounds_and_default():
    assert (SERVICE_CALL_NPROC_MIN, DEFAULT_SERVICE_CALL_NPROC, SERVICE_CALL_NPROC_MAX) == (
        64,
        64,
        512,
    )


@pytest.mark.parametrize("value,ok", [(63, False), (64, True), (512, True), (513, False)])
def test_threads_per_call_are_bounded_on_save(value, ok):
    if ok:
        validate_service(**_valid(call_nproc=value))
        return
    with pytest.raises(ServiceDefinitionError) as refused:
        validate_service(**_valid(call_nproc=value))
    assert (refused.value.code, refused.value.field) == ("call_nproc_out_of_range", "call_nproc")
    assert "between 64 and 512" in str(refused.value)


def test_a_save_that_does_not_name_it_is_valid_at_the_default():
    validate_service(**{k: v for k, v in _valid().items() if k != "call_nproc"})


def test_a_calls_argv_carries_the_services_value():
    argv = build_call_argv("python", proxychains=False, nproc=256)
    assert "--nproc=256:256" in argv and "--nproc=64:64" not in argv
    assert "--nproc=64:64" in build_call_argv("python", proxychains=False)


@pytest.mark.parametrize("calls,nproc,expected", [(2, 256, 576), (4, 64, 320), (8, 512, 4160)])
def test_the_pids_limit_is_the_base_plus_the_calls_times_the_threads(calls, nproc, expected):
    body = build_container_create_body(
        ContainerSpec(
            **{
                **SPEC.__dict__,
                "service_max_concurrent_calls": calls,
                "service_call_nproc": nproc,
            }
        )
    )
    assert body["HostConfig"]["PidsLimit"] == SERVICE_SANDBOX_PIDS_BASE + calls * nproc == expected
    assert body["Labels"][ENVIRONMENT_LABEL_SERVICE_CALL_NPROC] == str(nproc)


def test_a_container_made_without_the_setting_has_the_default():
    body = build_container_create_body(
        ContainerSpec(**{**SPEC.__dict__, "service_max_concurrent_calls": 4})
    )
    assert body["HostConfig"]["PidsLimit"] == SERVICE_SANDBOX_PIDS_BASE + 4 * 64
    assert body["Labels"][ENVIRONMENT_LABEL_SERVICE_CALL_NPROC] == "64"


def test_the_create_request_carries_it_within_its_bounds():
    assert ServiceSandbox(max_concurrent_calls=2, call_nproc=256).call_nproc == 256
    assert ServiceSandbox(max_concurrent_calls=2).call_nproc == 64
    for bad in (63, 513):
        with pytest.raises(PydanticValidationError):
            ServiceSandbox(max_concurrent_calls=2, call_nproc=bad)


def test_an_upgraded_services_config_hash_is_unchanged_at_64_and_changes_otherwise():
    # The pinned hashes were computed before this setting existed.
    assert config_hash([], 8, 900, 7200, 2048, call_nproc=64) == HASH_NO_NETWORK
    assert config_hash([], 8, 900, 7200, 2048) == HASH_NO_NETWORK
    assert (
        config_hash(["a.example", "b.example:443"], 4, 120, 600, 4096, call_nproc=64)
        == HASH_ALLOWLIST
    )
    assert (
        config_hash(
            ["a.example"],
            5,
            900,
            7200,
            2048,
            lifecycle="per_user",
            max_warm_sessions=5,
            network_access="allowlist",
            call_nproc=64,
        )
        == HASH_PER_USER
    )
    bigger = config_hash([], 8, 900, 7200, 2048, call_nproc=256)
    assert bigger != HASH_NO_NETWORK
    assert bigger != config_hash([], 8, 900, 7200, 2048, call_nproc=128)
    assert bigger == config_hash([], 8, 900, 7200, 2048, call_nproc=256)


def test_a_call_infos_hash_follows_its_threads():
    values = dict(
        service_id=uuid.uuid4(),
        display_name="Pages",
        enabled=True,
        runtime="python",
        network_allowlist=(),
        call_timeout_seconds=60,
        max_concurrent_calls=8,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        revision_id=uuid.uuid4(),
        source_hash="a" * 64,
        image_hash="b" * 64,
        tools={},
    )
    assert ServiceCallInfo(**values).config_hash == HASH_NO_NETWORK
    assert ServiceCallInfo(**values, call_nproc=256).config_hash == config_hash(
        [], 8, 900, 7200, 2048, call_nproc=256
    )


def _definition(**extra) -> ServiceDefinition:
    return ServiceDefinition.model_validate(
        {
            "kind": "service",
            "id": "pages",
            "name": "Pages",
            "version": "1.0.0",
            "description": "d",
            "runtime": "python",
            "entry": "main.py",
            "requires": {"definition_schema": 1, "context_api": 1},
            **extra,
        }
    )


def test_a_definition_writes_the_threads_only_when_set():
    assert "call_nproc" not in definition_json(_definition())
    assert definition_json(_definition(call_nproc=256))["call_nproc"] == 256
    assert _definition().call_nproc is None
