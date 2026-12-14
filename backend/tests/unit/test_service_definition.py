"""A service's definition rules, manifest and revision selection. Pure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.constants import (
    EGRESS_RULE_MAX_ENTRIES,
    SERVICE_CALL_TIMEOUT_MAX_SECONDS,
    SERVICE_MAX_CONCURRENT_CALLS_MAX,
    SERVICE_SOURCE_MAX_BYTES,
    service_max_concurrent_calls_allowed,
)
from backend.environments.service_manifest import service_manifest
from backend.environments.service_validation import (
    ServiceDefinitionError,
    canonical_allowlist,
    validate_service,
)
from backend.services.service_revisions import (
    select_draft_revision,
    select_published_revision,
    source_hash,
)

BASE = "debian:trixie-slim"


def _valid(**overrides):
    values = {
        "display_name": "Files",
        "runtime": "python",
        "source": "",
        "base_image": BASE,
        "packages": [],
        "pip_packages": [],
        "npm_packages": [],
        "network_allowlist": [],
        "call_timeout_seconds": 60,
        "max_concurrent_calls": 5,
        "idle_timeout_seconds": 900,
        "max_lifetime_seconds": 7200,
    }
    values.update(overrides)
    return values


def _refused(**overrides) -> ServiceDefinitionError:
    with pytest.raises(ServiceDefinitionError) as exc_info:
        validate_service(**_valid(**overrides))
    return exc_info.value


def test_a_valid_definition_passes_and_returns_the_canonical_allowlist():
    assert validate_service(**_valid(network_allowlist=["API.Example.com:8443", "*.Foo.org"])) == [
        "api.example.com:8443",
        "*.foo.org",
    ]


@pytest.mark.parametrize(
    ("overrides", "code", "field"),
    [
        ({"display_name": "  "}, "display_name_blank", "display_name"),
        ({"display_name": "a\x00b"}, "display_name_invalid", "display_name"),
        ({"source": "a\x00b"}, "source_invalid", "source"),
        ({"source": "a\ud800b"}, "source_invalid", "source"),
        ({"runtime": "ruby"}, "runtime_invalid", "runtime"),
        ({"source": "x" * (SERVICE_SOURCE_MAX_BYTES + 1)}, "source_too_large", "source"),
        # A multi-byte source is measured in bytes, not characters.
        ({"source": "é" * SERVICE_SOURCE_MAX_BYTES}, "source_too_large", "source"),
        ({"base_image": "Not An Image!"}, "base_image_invalid", "base_image"),
        ({"packages": ["jq", "Bad_Name"]}, "package_name_invalid", "packages[1]"),
        ({"packages": ["jq", "jq"]}, "package_duplicate", "packages[1]"),
        ({"packages": [f"pkg{i:03d}" for i in range(201)]}, "too_many_packages", "packages"),
        ({"pip_packages": ["pandas", "-e ."]}, "pip_package_invalid", "pip_packages[1]"),
        ({"pip_packages": ["Pandas", "pandas==2"]}, "pip_package_duplicate", "pip_packages[1]"),
        (
            {"pip_packages": [f"p{i}" for i in range(201)]},
            "too_many_pip_packages",
            "pip_packages",
        ),
        (
            {"runtime": "node", "npm_packages": ["lodash", "https://x/y.tgz"]},
            "npm_package_invalid",
            "npm_packages[1]",
        ),
        (
            {"runtime": "node", "npm_packages": ["lodash", "lodash@4"]},
            "npm_package_duplicate",
            "npm_packages[1]",
        ),
        (
            {"runtime": "node", "npm_packages": [f"p{i}" for i in range(201)]},
            "too_many_npm_packages",
            "npm_packages",
        ),
        (
            {"runtime": "node", "pip_packages": ["pandas"]},
            "pip_packages_need_python",
            "pip_packages",
        ),
        (
            {"runtime": "python", "npm_packages": ["lodash"]},
            "npm_packages_need_node",
            "npm_packages",
        ),
        (
            {"network_allowlist": ["fine.example", "not a host"]},
            "network_allowlist_invalid",
            "network_allowlist[1]",
        ),
        ({"network_allowlist": ["10.0.0.1"]}, "network_allowlist_invalid", "network_allowlist[0]"),
        (
            {"network_allowlist": ["*.example.com:443"]},
            "network_allowlist_invalid",
            "network_allowlist[0]",
        ),
        (
            {"network_allowlist": [f"h{i}.example" for i in range(EGRESS_RULE_MAX_ENTRIES + 1)]},
            "too_many_network_allowlist_entries",
            "network_allowlist",
        ),
        ({"call_timeout_seconds": 0}, "call_timeout_out_of_range", "call_timeout_seconds"),
        (
            {"call_timeout_seconds": SERVICE_CALL_TIMEOUT_MAX_SECONDS + 1},
            "call_timeout_out_of_range",
            "call_timeout_seconds",
        ),
        ({"max_concurrent_calls": 0}, "max_concurrent_calls_out_of_range", "max_concurrent_calls"),
        (
            {"max_concurrent_calls": SERVICE_MAX_CONCURRENT_CALLS_MAX + 1},
            "max_concurrent_calls_out_of_range",
            "max_concurrent_calls",
        ),
        ({"idle_timeout_seconds": 59}, "idle_timeout_out_of_range", "idle_timeout_seconds"),
        ({"idle_timeout_seconds": 86401}, "idle_timeout_out_of_range", "idle_timeout_seconds"),
        ({"max_lifetime_seconds": 299}, "max_lifetime_out_of_range", "max_lifetime_seconds"),
        ({"max_lifetime_seconds": 86401}, "max_lifetime_out_of_range", "max_lifetime_seconds"),
        (
            {"idle_timeout_seconds": 1000, "max_lifetime_seconds": 999},
            "idle_exceeds_lifetime",
            "idle_timeout_seconds",
        ),
    ],
)
def test_every_refusal_names_its_code_and_field(overrides, code, field):
    error = _refused(**overrides)
    assert (error.code, error.field) == (code, field)
    assert error.message


def test_the_bounds_are_inclusive():
    validate_service(
        **_valid(
            source="x" * SERVICE_SOURCE_MAX_BYTES,
            call_timeout_seconds=1,
            max_concurrent_calls=service_max_concurrent_calls_allowed(),
        )
    )
    # The wire range stays 1..64 (the CHECK); what the container's memory allows is lower.
    validate_service(
        **_valid(max_concurrent_calls=SERVICE_MAX_CONCURRENT_CALLS_MAX), check_memory_share=False
    )
    validate_service(**_valid(call_timeout_seconds=SERVICE_CALL_TIMEOUT_MAX_SECONDS))
    validate_service(**_valid(idle_timeout_seconds=60, max_lifetime_seconds=300))
    validate_service(**_valid(idle_timeout_seconds=86400, max_lifetime_seconds=86400))
    validate_service(
        **_valid(idle_timeout_seconds=300, max_lifetime_seconds=300)
    )  # idle == lifetime


def test_the_lease_settings_default_to_fifteen_minutes_idle_and_two_hours():
    values = _valid()
    del values["idle_timeout_seconds"], values["max_lifetime_seconds"]
    validate_service(**values)
    from backend.constants import (
        DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS,
        DEFAULT_SERVICE_MAX_LIFETIME_SECONDS,
    )

    assert (DEFAULT_SERVICE_IDLE_TIMEOUT_SECONDS, DEFAULT_SERVICE_MAX_LIFETIME_SECONDS) == (
        900,
        7200,
    )


def test_the_allowlist_is_canonical_deduplicated_and_order_preserving():
    assert canonical_allowlist(
        ["B.example", "a.example:8080", "b.EXAMPLE", "[::ffff:1.2.3.4]:80", "1.2.3.4:80"]
    ) == ["b.example", "a.example:8080", "1.2.3.4:80"]
    assert canonical_allowlist([]) == []


# --- manifest -------------------------------------------------------------------------------


def test_the_manifest_carries_the_hints_and_strips_collhive_keywords():
    manifest = service_manifest(
        [
            {
                "name": "search",
                "description": "Search files",
                "input_schema": {
                    "type": "object",
                    "properties": {"q": {"type": "string", "x-collhive-allow-leading-dash": True}},
                },
                "read_only": True,
                "destructive": False,
            },
            {
                "name": "wipe",
                "input_schema": {"type": "object", "properties": {}},
                "destructive": True,
            },
        ]
    )
    first, second = manifest["tools"]
    assert first["name"] == "search" and first["description"] == "Search files"
    assert first["inputSchema"]["properties"]["q"] == {"type": "string"}
    assert first["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert second["annotations"] == {"readOnlyHint": False, "destructiveHint": True}
    assert second["description"] == ""


@pytest.mark.parametrize("stored", [None, [], "nope", [1, {"description": "no name"}]])
def test_no_active_tools_or_malformed_ones_give_an_empty_manifest(stored):
    assert service_manifest(stored) == {"tools": []}


# --- the draft revision and the published one ---

_T0 = datetime(2026, 10, 1, tzinfo=UTC)


def _rev(name, status, source, image, minutes, rid=None):
    created = _T0 + timedelta(minutes=minutes)
    return SimpleNamespace(
        id=rid or name,
        name=name,
        status=status,
        source_hash=source,
        image_hash=image,
        created_at=created,
        finished_at=created + timedelta(seconds=30) if status in ("succeeded", "failed") else None,
    )


def test_the_newest_succeeded_revision_of_the_current_hashes_is_active():
    revisions = [
        _rev("old", "succeeded", "s1", "i1", 0),
        _rev("cur-old", "succeeded", "s2", "i1", 10),
        _rev("cur-new", "succeeded", "s2", "i1", 20),
        _rev("later-failed", "failed", "s2", "i1", 30),
    ]
    active, previous = select_draft_revision("s2", "i1", revisions)
    assert (active.name, previous) == ("cur-new", False)


def test_without_a_succeeded_current_revision_the_newest_earlier_one_serves():
    revisions = [
        _rev("a", "succeeded", "s1", "i1", 0),
        _rev("b", "succeeded", "s2", "i1", 10),
        _rev("current-queued", "queued", "s3", "i1", 20),
        _rev("current-failed", "failed", "s3", "i1", 21),
        _rev("current-running", "running", "s3", "i1", 22),
    ]
    active, previous = select_draft_revision("s3", "i1", revisions)
    assert (active.name, previous) == ("b", True)
    # An image change alone also falls back until its revision succeeds.
    active, previous = select_draft_revision("s2", "i2", revisions)
    assert (active.name, previous) == ("b", True)


def test_no_succeeded_revision_means_no_draft_revision():
    revisions = [_rev("q", "queued", "s1", "i1", 0), _rev("f", "failed", "s1", "i1", 5)]
    assert select_draft_revision("s1", "i1", revisions) == (None, False)
    assert select_draft_revision("s1", "i1", []) == (None, False)


def test_what_employees_call_is_the_published_revision_and_nothing_else():
    """The ONE rule of what a service serves: the revision the
    pointer names, if it succeeded. A newer succeeded draft, a newer one of the same
    hashes and an older succeeded one never take its place."""
    revisions = [
        _rev("v1", "succeeded", "s1", "i1", 0),
        _rev("v2", "succeeded", "s2", "i1", 10),
        _rev("v3-draft", "succeeded", "s3", "i1", 20),
        _rev("v4-failed", "failed", "s4", "i1", 30),
    ]
    assert select_published_revision("v2", revisions).name == "v2"
    assert select_published_revision("v1", revisions).name == "v1"  # a rollback
    assert select_published_revision("v3-draft", revisions).name == "v3-draft"
    # The draft rule alone would have picked the newest succeeded one.
    assert select_draft_revision("s3", "i1", revisions)[0].name == "v3-draft"
    assert (
        select_published_revision("v2", revisions)
        is not select_draft_revision("s3", "i1", revisions)[0]
    )


def test_nothing_published_or_a_published_revision_that_did_not_succeed_serves_nothing():
    revisions = [_rev("ok", "succeeded", "s1", "i1", 0), _rev("bad", "failed", "s2", "i1", 5)]
    assert select_published_revision(None, revisions) is None
    assert select_published_revision("bad", revisions) is None
    assert select_published_revision("gone", revisions) is None
    assert select_published_revision("ok", []) is None


def test_source_hash_is_sha256_hex_of_the_source():
    assert source_hash("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert source_hash("a") != source_hash("b")
