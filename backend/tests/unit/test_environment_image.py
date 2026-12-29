"""An environment's image hash, tag, Dockerfile and test fingerprint
(`backend/environments/image.py`). Pure."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.constants import ENVIRONMENT_IMAGE_REPOSITORY
from backend.environments import validation
from backend.environments.image import (
    IMAGE_REFERENCE_RE,
    PACKAGE_NAME_RE,
    build_dockerfile,
    definition_fingerprint,
    image_hash,
    image_tag,
)

BASE = "debian:trixie-slim"


def _tool(**overrides):
    tool = {
        "name": "jq_version",
        "description": "",
        "input_schema": {"type": "object", "properties": {}},
        "argv_template": ["jq", "--version"],
        "timeout_seconds": 60,
        "read_only": True,
        "destructive": False,
    }
    tool.update(overrides)
    return SimpleNamespace(**tool)


def test_image_hash_is_stable_hex_and_a_valid_tag():
    first = image_hash(BASE, ["jq", "curl"])
    assert first == image_hash(BASE, ["jq", "curl"])
    assert len(first) == 64 and all(c in "0123456789abcdef" for c in first)


def test_image_hash_ignores_package_order():
    assert image_hash(BASE, ["jq", "curl"]) == image_hash(BASE, ["curl", "jq"])


@pytest.mark.parametrize(
    ("base", "packages"),
    [("debian:bookworm-slim", ["jq"]), (BASE, ["jq", "git"]), (BASE, [])],
)
def test_image_hash_changes_with_the_base_or_the_packages(base, packages):
    assert image_hash(base, packages) != image_hash(BASE, ["jq"])


def test_image_hash_takes_no_tools():
    """Tools never change the image: the hash has no way to see them."""
    import inspect

    # The Python / Node.js fields are keyword-only; the service marker is the shim's
    # version (None for an environment); then come the pinned build-time files and the helper
    # files, the daemons and the settings declaration; still no tools.
    assert list(inspect.signature(image_hash).parameters) == [
        "base_image",
        "packages",
        "python_enabled",
        "node_enabled",
        "pip_packages",
        "npm_packages",
        "allow_install_scripts",
        "service_runtime_version",
        "mcp_program",
        "files",
        "helpers",
        "daemons",
        "settings",
    ]


def test_image_tag():
    assert image_tag("env-1", "ab" * 32) == f"{ENVIRONMENT_IMAGE_REPOSITORY}/env-1:{'ab' * 32}"


def test_dockerfile_installs_each_package_after_double_dash():
    dockerfile = build_dockerfile(BASE, ["jq", "curl"])
    assert dockerfile == (
        "FROM debian:trixie-slim\n"
        "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "--no-install-recommends -- curl jq && rm -rf /var/lib/apt/lists/*\n"
    )


def test_dockerfile_without_packages_is_the_base_alone():
    assert build_dockerfile(BASE, []) == "FROM debian:trixie-slim\n"


@pytest.mark.parametrize(
    ("base", "packages"),
    [
        (BASE, ["jq; rm -rf /"]),
        (BASE, ["-y"]),
        (BASE, ["jq\n"]),
        ("debian:trixie-slim\nRUN id", []),
        ("-debian", []),
    ],
)
def test_dockerfile_refuses_a_value_that_is_not_a_name(base, packages):
    with pytest.raises(ValueError):
        build_dockerfile(base, packages)


def test_validation_shares_the_patterns():
    assert validation._PACKAGE_RE is PACKAGE_NAME_RE
    assert validation._IMAGE_RE is IMAGE_REFERENCE_RE


def test_fingerprint_changes_with_any_tool_field_or_exec_or_image():
    base = definition_fingerprint(image_hash_="a" * 64, exec_tool_enabled=False, tools=[_tool()])
    assert base == definition_fingerprint(
        image_hash_="a" * 64, exec_tool_enabled=False, tools=[_tool()]
    )
    variants = [
        definition_fingerprint(image_hash_="b" * 64, exec_tool_enabled=False, tools=[_tool()]),
        definition_fingerprint(image_hash_="a" * 64, exec_tool_enabled=True, tools=[_tool()]),
        definition_fingerprint(image_hash_="a" * 64, exec_tool_enabled=False, tools=[]),
        definition_fingerprint(
            image_hash_="a" * 64,
            exec_tool_enabled=False,
            tools=[_tool(argv_template=["jqq", "--version"])],
        ),
        definition_fingerprint(
            image_hash_="a" * 64, exec_tool_enabled=False, tools=[_tool(timeout_seconds=5)]
        ),
    ]
    assert base not in variants
    assert len(set(variants)) == len(variants)
