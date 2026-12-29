"""A workspace's daemons in a definition: the format version, the limits against the sandbox's own
memory and processes, the image hash and the runner's own copy of the schema."""

from __future__ import annotations

import pytest
import yaml

from backend.constants import (
    DEFINITION_SCHEMA_VERSIONS,
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    SERVICE_DAEMONS_MAX,
    WORKSPACE_DAEMON_MAX_JSON_BYTES,
    WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA,
)
from backend.definitions.errors import DefinitionError
from backend.definitions.package import parse_definition_upload
from backend.environments.image import definition_image_hash, image_hash
from backend.environments.sandbox_size import SandboxSize, daemons_refusal
from backend.sandbox_runner.schemas import CreateSandboxRequest, ServiceDaemon
from backend.schemas.workspace_daemons import (
    WorkspaceDaemonDefinition,
    daemons_json,
    daemons_limits_refusal,
    daemons_memory,
    daemons_processes,
)
from backend.tests.unit.test_definition_package import WORKSPACE_YAML, make_zip

BASE = "debian:trixie-slim"
BROWSER = {
    "name": "browser",
    "command": ["chromium", "--headless", "--remote-debugging-port=9222"],
    "ready": {"port": 9222, "timeout_seconds": 30},
    "restart": "on_failure",
    "memory_mib": 512,
    "max_processes": 100,
    "env": {"LANG": "C.UTF-8"},
}


def _definition(schema: int, daemons: list[dict] | None):
    document = yaml.safe_load(WORKSPACE_YAML)
    document["requires"]["definition_schema"] = schema
    if daemons is not None:
        document["daemons"] = daemons
    return parse_definition_upload(
        make_zip({"definition.yaml": yaml.safe_dump(document)})
    ).definition


def test_definition_schema_4_is_new_and_older_ones_stay():
    assert DEFINITION_SCHEMA_VERSIONS == (1, 2, 3, 4, 5, 6, 7)
    assert WORKSPACE_DAEMONS_MIN_DEFINITION_SCHEMA == 4


@pytest.mark.parametrize("schema", [1, 2, 3])
def test_a_workspace_with_daemons_needs_schema_4(schema):
    with pytest.raises(DefinitionError) as caught:
        _definition(schema, [BROWSER])
    assert caught.value.field == "requires.definition_schema"
    assert "4" in caught.value.message


def test_a_workspace_with_daemons_at_schema_4_is_read():
    definition = _definition(4, [BROWSER])
    assert [d.name for d in definition.daemons] == ["browser"]
    assert definition.daemons[0].memory_mib == 512


def test_a_definition_that_requires_a_newer_schema_than_this_one_is_refused():
    with pytest.raises(DefinitionError):
        _definition(max(DEFINITION_SCHEMA_VERSIONS) + 1, None)


def test_at_most_four_daemons_with_distinct_names_and_the_service_rules():
    many = [{**BROWSER, "name": f"d{i}"} for i in range(SERVICE_DAEMONS_MAX + 1)]
    with pytest.raises(DefinitionError):
        _definition(4, many)
    with pytest.raises(DefinitionError):
        _definition(4, [BROWSER, BROWSER])
    with pytest.raises(DefinitionError):
        _definition(4, [{**BROWSER, "ready": {"port": 80, "command": ["true"]}}])
    with pytest.raises(DefinitionError):
        _definition(4, [{**BROWSER, "env": {"1BAD": "x"}}])


def test_a_daemon_too_big_for_its_label_is_refused():
    huge = {**BROWSER, "command": ["x" * 1000] * 4}
    with pytest.raises(Exception, match=str(WORKSPACE_DAEMON_MAX_JSON_BYTES)):
        WorkspaceDaemonDefinition(**huge)


def _daemons(count: int, memory: int = 256, processes: int = 64):
    return [
        WorkspaceDaemonDefinition(
            name=f"d{i}", command=["sleep", "infinity"], memory_mib=memory, max_processes=processes
        )
        for i in range(count)
    ]


def test_the_daemons_leave_256_mib_and_64_processes_to_the_commands():
    # 2048 MiB: 7 x 256 would leave 256 (more than the 4 allowed count) so test the edge by size.
    assert daemons_limits_refusal(_daemons(4), memory_mib=1280, processes=1000) is None
    field, message = daemons_limits_refusal(_daemons(4), memory_mib=1279, processes=1000)
    assert field == "daemons.memory_mib" and "1024" in message and "256" in message
    assert daemons_limits_refusal(_daemons(3), memory_mib=2048) is None  # 192 of 256 processes
    field, message = daemons_limits_refusal(_daemons(4), memory_mib=8192)
    assert field == "daemons.max_processes" and "256" in message and "64" in message
    assert daemons_limits_refusal([], memory_mib=1) is None
    assert daemons_limits_refusal(None, memory_mib=1) is None


def test_the_limits_read_the_stored_json_too():
    stored = daemons_json(_daemons(2, memory=300, processes=50))
    assert daemons_memory(stored) == 600 and daemons_processes(stored) == 100
    assert daemons_limits_refusal(stored, memory_mib=856) is None
    assert daemons_limits_refusal(stored, memory_mib=855) is not None
    assert ENVIRONMENT_CONTAINER_PIDS_LIMIT == 256


def test_the_size_check_names_the_workspace():
    refusal = daemons_refusal("Browser", SandboxSize(1, 1024, 256), daemons_json(_daemons(4)))
    assert refusal is not None and refusal.code == "daemons_too_large"
    assert refusal.message.startswith("«Browser»")
    assert daemons_refusal("Browser", SandboxSize(1, 2048, 1024), daemons_json(_daemons(2))) is None


def test_daemons_join_the_image_hash_only_when_there_are_some():
    plain = image_hash(BASE, ["jq"])
    assert image_hash(BASE, ["jq"], daemons=None) == plain
    assert image_hash(BASE, ["jq"], daemons=[]) == plain
    one = image_hash(BASE, ["jq"], daemons=daemons_json(_daemons(1)))
    assert one != plain
    changed = image_hash(BASE, ["jq"], daemons=daemons_json(_daemons(1, memory=300)))
    assert changed not in (one, plain)


def test_the_order_of_the_daemons_is_no_change():
    stored = daemons_json(_daemons(3))
    assert image_hash(BASE, [], daemons=stored) == image_hash(BASE, [], daemons=stored[::-1])


def test_a_service_row_never_hashes_its_daemons_into_its_image():
    from types import SimpleNamespace

    row = SimpleNamespace(
        base_image=BASE,
        packages=[],
        python_enabled=True,
        node_enabled=False,
        pip_packages=[],
        npm_packages=[],
        allow_install_scripts=False,
        service_runtime_version=3,
        files=[],
        daemons=daemons_json(_daemons(1)),
    )
    without = SimpleNamespace(**{**vars(row), "daemons": None})
    assert definition_image_hash(row) == definition_image_hash(without)


def test_the_runners_copy_of_a_daemon_dumps_as_the_backends_does():
    """The runner checks the build's hash with ITS copy of the schema: the two must agree."""
    stored = daemons_json([WorkspaceDaemonDefinition(**BROWSER)])
    runner = [ServiceDaemon(**d).model_dump(mode="json", exclude_none=True) for d in stored]
    assert runner == stored
    assert image_hash(BASE, [], daemons=runner) == image_hash(BASE, [], daemons=stored)


def test_the_runner_takes_daemons_for_an_environment_only():
    base = {
        "environment_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12,
        "definition_hash": "a" * 64,
        "session_id": "s1",
        "idle_ttl": 600,
        "max_lifetime": 3600,
    }
    request = CreateSandboxRequest(**base, daemons=[BROWSER])
    assert request.daemons[0].name == "browser"
    with pytest.raises(ValueError, match="unique"):
        CreateSandboxRequest(**base, daemons=[BROWSER, BROWSER])
