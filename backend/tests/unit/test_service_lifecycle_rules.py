"""The service lifecycle's rules without a database: which runtimes may keep a
process, what a new service defaults to, the memory rule that bounds the kept processes, and that a
per-call service's container hash is exactly what it was before the setting existed (an upgrade
replaces none of their containers)."""

from __future__ import annotations

import hashlib
import json

import pytest

from backend.constants import (
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    SERVICE_SESSION_COMMANDS,
    SERVICE_SESSION_RUNTIMES,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.db.constants import ServiceLifecycle
from backend.environments.service_validation import (
    ServiceDefinitionError,
    default_lifecycle,
    default_max_warm_sessions,
    validate_service,
    warm_sessions_memory_message,
)
from backend.services.service_containers import ServiceCallInfo, config_hash

STDIO_SOURCE = 'package: "mcp-server-time==2026.10.28"\ncommand: ["mcp-server-time"]\n'


def _validate(**overrides):
    values = {
        "display_name": "S",
        "runtime": "stdio_mcp",
        "source": STDIO_SOURCE,
        "base_image": "debian:trixie-slim",
        "packages": [],
        "pip_packages": ["mcp-server-time==2026.10.28"],
        "npm_packages": [],
        "network_allowlist": [],
        "call_timeout_seconds": 60,
        "max_concurrent_calls": 5,
    }
    values.update(overrides)
    return validate_service(**values)


def test_only_a_runtime_with_a_session_command_may_be_per_user():
    assert SERVICE_SESSION_RUNTIMES == frozenset({"stdio_mcp"}) == set(SERVICE_SESSION_COMMANDS)
    assert default_lifecycle("stdio_mcp") == ServiceLifecycle.PER_USER
    assert default_lifecycle("python") == default_lifecycle("node") == ServiceLifecycle.PER_CALL


def test_the_rule_is_the_set_so_a_later_runtime_only_widens_it(monkeypatch):
    for runtime, kwargs in (("python", {"pip_packages": []}), ("node", {"pip_packages": []})):
        with pytest.raises(ServiceDefinitionError) as refused:
            _validate(runtime=runtime, source="", lifecycle="per_user", **kwargs)
        assert refused.value.code == "lifecycle_not_supported" and runtime in str(refused.value)
    import backend.environments.service_validation as rules

    monkeypatch.setattr(rules, "SERVICE_SESSION_RUNTIMES", frozenset({"stdio_mcp", "python"}))
    _validate(runtime="python", source="", pip_packages=[], lifecycle="per_user")  # no refusal


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"lifecycle": "per_conversation"}, "lifecycle_invalid"),
        ({"session_idle_seconds": 59}, "session_idle_out_of_range"),
        (
            {"session_idle_seconds": 86401, "session_max_lifetime_seconds": 86400},
            "session_idle_out_of_range",
        ),
        ({"session_max_lifetime_seconds": 299}, "session_max_lifetime_out_of_range"),
        ({"session_idle_seconds": 3601}, "session_idle_exceeds_lifetime"),
        ({"max_warm_sessions": 0}, "max_warm_sessions_out_of_range"),
        ({"max_warm_sessions": 65}, "max_warm_sessions_out_of_range"),
        ({"max_warm_sessions": 6}, "max_warm_sessions_too_high"),
    ],
)
def test_each_session_setting_is_bounded_with_its_own_code(fields, code):
    with pytest.raises(ServiceDefinitionError) as refused:
        _validate(**{"lifecycle": "per_user", **fields})
    assert refused.value.code == code


def test_the_count_is_judged_against_memory_only_for_a_per_user_service_and_only_when_asked():
    _validate(lifecycle="per_call", max_warm_sessions=40)  # not used: not held to the memory
    _validate(lifecycle="per_user", max_warm_sessions=40, memory_mib=16384)
    _validate(lifecycle="per_user", max_warm_sessions=40, check_warm_sessions_share=False)
    with pytest.raises(ServiceDefinitionError):
        _validate(lifecycle="per_user", max_warm_sessions=40)


def test_the_memory_message_names_what_would_fit():
    assert warm_sessions_memory_message(5, 2048) is None
    message = warm_sessions_memory_message(10, 2048)
    assert "Lower the kept processes to 5 or fewer" in message
    assert "raise the memory to 3360 MiB or more" in message
    assert service_call_memory_bytes(5, 2048) >= SERVICE_CALL_MEMORY_FLOOR_BYTES


def test_a_new_services_default_count_is_the_default_or_what_its_memory_carries():
    assert default_max_warm_sessions(2048) == 5
    assert default_max_warm_sessions(1024) == service_max_concurrent_calls_allowed(1024) == 2
    assert default_max_warm_sessions(16384) == 5


def test_a_per_call_services_container_hash_is_what_it_was_before_the_setting_existed():
    allowlist = ["b.example:443", "a.example:443"]
    settings = {
        "allowlist": sorted(set(allowlist)),
        "max_concurrent_calls": 5,
        "idle_timeout_seconds": 900,
        "max_lifetime_seconds": 7200,
        "memory_mib": 2048,
    }
    before = hashlib.sha256(
        json.dumps(settings, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert config_hash(allowlist, 5, 900, 7200, 2048) == before
    assert (
        config_hash(allowlist, 5, 900, 7200, 2048, lifecycle="per_call", max_warm_sessions=9)
        == before
    )
    kept = config_hash(allowlist, 5, 900, 7200, 2048, lifecycle="per_user", max_warm_sessions=5)
    assert kept != before
    assert kept != config_hash(
        allowlist, 5, 900, 7200, 2048, lifecycle="per_user", max_warm_sessions=4
    )


def _info(**overrides) -> ServiceCallInfo:
    import uuid

    values = {
        "service_id": uuid.uuid4(),
        "display_name": "S",
        "enabled": True,
        "runtime": "stdio_mcp",
        "network_allowlist": (),
        "call_timeout_seconds": 60,
        "max_concurrent_calls": 3,
        "idle_timeout_seconds": 900,
        "max_lifetime_seconds": 7200,
        "revision_id": None,
        "source_hash": None,
        "image_hash": None,
        "tools": {},
    }
    values.update(overrides)
    return ServiceCallInfo(**values)


def test_the_call_slots_are_the_kept_processes_for_a_per_user_service_and_the_calls_otherwise():
    kept = _info(lifecycle="per_user", max_warm_sessions=4)
    assert kept.per_user and kept.call_slots == 4
    plain = _info(lifecycle="per_call", max_warm_sessions=4)
    assert not plain.per_user and plain.call_slots == 3
    # A stored per_user on a runtime that cannot serve it never becomes a process that could not
    # be reused.
    code = _info(runtime="python", lifecycle="per_user", max_warm_sessions=4)
    assert not code.per_user and code.call_slots == 3
