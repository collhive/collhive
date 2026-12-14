"""A service's network access at run time: the egress rule a service sandbox is
created with, the container's config hash (unchanged for a service that is not ``public_web``,
so an upgrade replaces no container) and the process-session key."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError as PydanticValidationError

from backend.sandbox_runner.schemas import (
    AllowlistEgress,
    CreateSandboxRequest,
    PublicWebEgress,
    ServiceSandbox,
)
from backend.services.mcp_credentials import ServiceIdentity
from backend.services.service_containers import ServiceCallInfo, config_hash, service_egress
from backend.services.service_sessions import session_key

# Computed from the code BEFORE migration 0184: what a live container of an upgraded service
# was created under. A change here replaces every service's container on upgrade.
HASH_NO_NETWORK = "6abe87258c97476b3bcad2e0d59cc7606dcb8eb97f8403a81b3e06d38792f6c2"
HASH_ALLOWLIST = "1da65ce6e25dcb6cf440aa1dffb692337bbe9a67fe5e1960bd395d08757086e2"
HASH_PER_USER = "69ec4fbf4526d9f74528b76e90abfb2aec37bc2ff2bf988ee19e6a8acdef44b8"


def test_an_upgraded_services_config_hash_is_what_it_was_before():
    assert config_hash([], 8, 900, 7200, 2048) == HASH_NO_NETWORK
    assert config_hash([], 8, 900, 7200, 2048, network_access="none") == HASH_NO_NETWORK
    assert (
        config_hash(["a.example", "b.example:443"], 4, 120, 600, 4096, network_access="allowlist")
        == HASH_ALLOWLIST
    )
    assert config_hash(["a.example", "b.example:443"], 4, 120, 600, 4096) == HASH_ALLOWLIST, (
        "the default is the earlier hash"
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
        )
        == HASH_PER_USER
    )


def test_public_web_joins_the_config_hash_so_a_change_replaces_the_container():
    closed = config_hash([], 8, 900, 7200, 2048, network_access="none")
    web = config_hash([], 8, 900, 7200, 2048, network_access="public_web")
    assert web != closed
    assert web == config_hash([], 8, 900, 7200, 2048, network_access="public_web")
    assert web != config_hash([], 8, 900, 7200, 2048, network_access="allowlist")


def _info(**overrides) -> ServiceCallInfo:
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
    values.update(overrides)
    return ServiceCallInfo(**values)


def test_the_call_info_hash_follows_the_network_access():
    assert _info(memory_mib=2048).config_hash == config_hash([], 8, 900, 7200, 2048)
    assert _info(network_access="public_web").config_hash != _info().config_hash
    assert _info(network_access="none").config_hash == _info().config_hash


@pytest.mark.parametrize(
    ("access", "allowlist", "expected_kind"),
    [
        ("none", [], None),
        ("allowlist", ["a.example"], "allowlist"),
        ("public_web", [], "public_web"),
    ],
)
def test_the_egress_a_service_sandbox_is_created_with(access, allowlist, expected_kind):
    egress = service_egress(access, allowlist)
    if expected_kind is None:
        assert egress is None
    else:
        assert egress is not None and egress.kind == expected_kind
    if access == "allowlist":
        assert isinstance(egress, AllowlistEgress) and egress.entries == ["a.example"]
    if access == "public_web":
        assert isinstance(egress, PublicWebEgress)


def _create_request(**extra):
    return CreateSandboxRequest(
        environment_id="svc-1",
        definition_hash="a" * 64,
        session_id="s-1",
        idle_ttl=300,
        max_lifetime=600,
        internet_access=True,
        service=ServiceSandbox(max_concurrent_calls=2, memory_mib=2048),
        **extra,
    )


def test_the_runner_accepts_a_public_web_service_sandbox_and_still_needs_a_rule():
    web = _create_request(egress=PublicWebEgress(kind="public_web"))
    assert web.egress is not None and web.egress.kind == "public_web"
    _create_request(egress=AllowlistEgress(kind="allowlist", entries=["a.example"]))
    # An internet-enabled service sandbox never defaults to a rule: it names one.
    with pytest.raises(PydanticValidationError, match="needs an egress rule"):
        _create_request()


def test_the_session_key_only_changes_for_public_web():
    identity = ServiceIdentity(user_id=uuid.uuid4(), email="a@example.com", display_name="Ann")
    args = dict(
        service_id=uuid.uuid4(),
        revision_id=uuid.uuid4(),
        network_allowlist=(),
        memory_mib=2048,
        auth_fingerprint="",
        identity=identity,
    )
    closed = session_key(**args)
    assert session_key(**args, network_access="none") == closed
    assert session_key(**args, network_access="allowlist") == closed
    assert session_key(**args, network_access="public_web") != closed


def test_the_public_web_request_becomes_the_rule_environments_use():
    """What the runner publishes for a ``public_web`` service sandbox is the environments' rule
    itself (the proxy's own tests cover what the rule lets through)."""
    from backend.egress_proxy.sandbox_rules import PUBLIC_WEB, public_web_rule

    rule = service_egress("public_web", []).to_rule()
    assert rule == public_web_rule() and rule.kind == PUBLIC_WEB
    listed = service_egress("allowlist", ["a.example"]).to_rule()
    assert listed.kind == "allowlist" and listed != rule


def test_an_unstated_network_access_is_derived_from_the_allowlist():
    """A caller that predates the field means what the allowlist says, in the hash and in the
    egress alike."""
    listed = _info(network_allowlist=("a.example",))
    assert listed.network_access == "allowlist"
    assert listed.egress is not None and listed.egress.kind == "allowlist"
    assert listed.config_hash == config_hash(["a.example"], 8, 900, 7200)
    assert _info().network_access == "none" and _info().egress is None
