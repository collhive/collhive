"""A service's CPUs in its container's config hash: an upgraded service's
hash is unchanged at 1 CPU (no warm container is replaced), and any other effective value - the
service's own or its runner's default - gives new calls a fresh container."""

from __future__ import annotations

import uuid

from backend.services.service_containers import ServiceCallInfo, config_hash
from backend.tests.unit.test_service_network_access_runtime import (
    HASH_ALLOWLIST,
    HASH_NO_NETWORK,
    HASH_PER_USER,
)


def test_the_hash_is_unchanged_at_one_cpu_and_changes_otherwise():
    # The pinned hashes were computed before this setting existed.
    assert config_hash([], 8, 900, 7200, 2048, cpus=1) == HASH_NO_NETWORK
    assert config_hash([], 8, 900, 7200, 2048) == HASH_NO_NETWORK
    assert config_hash(["a.example", "b.example:443"], 4, 120, 600, 4096, cpus=1) == HASH_ALLOWLIST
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
            cpus=1,
        )
        == HASH_PER_USER
    )
    two = config_hash([], 8, 900, 7200, 2048, cpus=2)
    assert two != HASH_NO_NETWORK
    assert two != config_hash([], 8, 900, 7200, 2048, cpus=3)
    assert two == config_hash([], 8, 900, 7200, 2048, cpus=2)
    # Independent of the threads per call.
    assert two != config_hash([], 8, 900, 7200, 2048, call_nproc=128)
    assert config_hash([], 8, 900, 7200, 2048, cpus=2, call_nproc=128) not in (
        two,
        config_hash([], 8, 900, 7200, 2048, call_nproc=128),
    )


def test_a_call_infos_hash_follows_its_effective_cpus():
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
    assert ServiceCallInfo(**values, cpus=1).config_hash == HASH_NO_NETWORK
    assert ServiceCallInfo(**values, cpus=4).config_hash == config_hash(
        [], 8, 900, 7200, 2048, cpus=4
    )
