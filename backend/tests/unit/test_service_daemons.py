"""Service daemons: the definition block and its bounds, the context API 3 guard, the listing, the
container's config hash and the runner request field. (What the runner does with them is
`test_service_daemons_runner.py` and `test_service_daemons_sandbox.py`.)"""

from __future__ import annotations

import uuid

import pytest
import yaml
from pydantic import ValidationError

from backend.constants import (
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_DAEMONS_MIN_CONTEXT_API,
    SERVICE_LISTING_CONTEXT_APIS,
)
from backend.definitions.errors import DefinitionError
from backend.definitions.package import parse_definition_upload
from backend.sandbox_runner.client import (
    SandboxRunnerPredatesDaemonsClientError,
    _create_body,
    _names_daemons,
)
from backend.sandbox_runner.schemas import CreateSandboxRequest, ServiceSandbox
from backend.schemas.definitions import (
    DEFINITION_ADAPTER,
    ServiceDefinition,
    definition_json,
)
from backend.schemas.service_daemons import ServiceDaemonDefinition, daemons_json
from backend.services import service_containers as containers
from backend.tests.unit.test_definition_package import SERVICE_CODE, SERVICE_YAML, make_zip
from backend.tests.unit.test_service_network_access_runtime import HASH_NO_NETWORK

SERVICE_ID = str(uuid.uuid4())


def _daemon(**changes) -> dict:
    return {"name": "searxng", "command": ["/usr/local/searxng/run.sh"], **changes}


def _definition(daemons=None, **extra) -> dict:
    document = {**yaml.safe_load(SERVICE_YAML), **extra}
    document["requires"] = {**document["requires"], "context_api": 3}
    if daemons is not None:
        document["daemons"] = daemons
    return document


def _parse(daemons) -> ServiceDefinition:
    return DEFINITION_ADAPTER.validate_python(_definition(daemons))


# --- the definition block -------------------------------------------------------------------------


def test_a_definition_without_daemons_is_valid_and_exports_without_the_key():
    definition = _parse(None)
    assert definition.daemons is None
    assert "daemons" not in definition_json(definition)


def test_a_daemon_has_its_defaults():
    (daemon,) = _parse([_daemon()]).daemons
    assert daemon.ready is None
    assert (daemon.restart, daemon.memory_mib, daemon.max_processes) == ("on_failure", 256, 64)
    assert daemon.env is None


def test_ready_defaults_its_timeout_to_60_seconds():
    (daemon,) = _parse([_daemon(ready={"port": 8888})]).daemons
    assert (daemon.ready.port, daemon.ready.timeout_seconds) == (8888, 60)
    (daemon,) = _parse([_daemon(ready={"command": ["curl", "-fs", "http://127.0.0.1:1/"]})]).daemons
    assert daemon.ready.command == ["curl", "-fs", "http://127.0.0.1:1/"]


@pytest.mark.parametrize("name", ["searxng", "a", "a-b-9", "a" * 32])
def test_a_daemon_name_in_the_pattern_is_accepted(name):
    assert _parse([_daemon(name=name)]).daemons[0].name == name


@pytest.mark.parametrize("name", ["", "A", "1a", "-a", "a_b", "a b", "a" * 33, "é"])
def test_a_daemon_name_outside_the_pattern_is_refused(name):
    with pytest.raises(ValidationError):
        _parse([_daemon(name=name)])


def test_duplicate_names_are_refused():
    with pytest.raises(ValidationError, match="unique"):
        _parse([_daemon(name="a"), _daemon(name="a")])


def test_at_most_four_daemons_and_an_empty_list_is_refused():
    four = [_daemon(name=f"d{i}") for i in range(4)]
    assert len(_parse(four).daemons) == 4
    with pytest.raises(ValidationError):
        _parse([*four, _daemon(name="d4")])
    with pytest.raises(ValidationError):
        _parse([])


@pytest.mark.parametrize("command", [[], [""], ["ok", ""], "run.sh", [1]])
def test_the_command_is_a_non_empty_argv_of_non_empty_strings(command):
    with pytest.raises(ValidationError):
        _parse([_daemon(command=command)])


@pytest.mark.parametrize(
    "ready",
    [
        {},
        {"timeout_seconds": 30},
        {"port": 80, "command": ["true"]},
        {"command": []},
        {"command": [""]},
        {"port": 0},
        {"port": 65536},
        {"port": 80, "timeout_seconds": 0},
        {"port": 80, "timeout_seconds": 601},
        {"port": 80, "http": "/healthz"},
    ],
)
def test_ready_needs_exactly_one_check_within_bounds(ready):
    with pytest.raises(ValidationError):
        _parse([_daemon(ready=ready)])


@pytest.mark.parametrize("ready", [{"port": 1}, {"port": 65535, "timeout_seconds": 600}])
def test_ready_bounds_are_inclusive(ready):
    assert _parse([_daemon(ready=ready)]).daemons[0].ready.port == ready["port"]


@pytest.mark.parametrize(
    "field,good,bad",
    [
        ("memory_mib", (16, 8192), (15, 8193)),
        ("max_processes", (1, 1024), (0, 1025)),
    ],
)
def test_the_resource_bounds(field, good, bad):
    for value in good:
        assert getattr(_parse([_daemon(**{field: value})]).daemons[0], field) == value
    for value in bad:
        with pytest.raises(ValidationError):
            _parse([_daemon(**{field: value})])


def test_restart_is_on_failure_or_never():
    assert _parse([_daemon(restart="never")]).daemons[0].restart == "never"
    with pytest.raises(ValidationError):
        _parse([_daemon(restart="always")])


def test_env_is_a_map_of_plain_strings():
    env = {"SEARXNG_SETTINGS_PATH": "/etc/searxng/settings.yml"}
    assert _parse([_daemon(env=env)]).daemons[0].env == env
    for bad in ({"1BAD": "x"}, {"A-B": "x"}, {"A": 1}, {"A": {"secret": "X"}}):
        with pytest.raises(ValidationError):
            _parse([_daemon(env=bad)])


def test_unknown_keys_are_refused_on_the_daemon_and_on_ready():
    with pytest.raises(ValidationError):
        _parse([_daemon(port=8888)])
    with pytest.raises(ValidationError):
        _parse([_daemon(ready={"port": 1, "tcp": True})])


def test_daemons_are_allowed_on_a_stdio_mcp_service():
    document = _definition([_daemon()], runtime="stdio_mcp", entry="launch.json")
    document.pop("pip_packages", None)
    assert DEFINITION_ADAPTER.validate_python(document).daemons[0].name == "searxng"


def test_the_export_json_keeps_the_stated_block():
    definition = _parse([_daemon(ready={"port": 8888})])
    assert definition_json(definition)["daemons"] == [
        {
            "name": "searxng",
            "command": ["/usr/local/searxng/run.sh"],
            "ready": {"port": 8888, "command": None, "timeout_seconds": 60},
            "restart": "on_failure",
            "memory_mib": 256,
            "max_processes": 64,
            "env": None,
        }
    ]


# --- the context API 3 guard ----------------------------------------------------------------------


def _package(
    context_api: int, daemons: str = "daemons:\n  - name: s\n    command: [run]\n"
) -> bytes:
    text = SERVICE_YAML.replace("context_api: 1", f"context_api: {context_api}") + daemons
    return make_zip({"definition.yaml": text, "service.py": SERVICE_CODE})


def test_the_provided_context_api_is_4_and_daemons_need_3():
    assert SERVICE_CONTEXT_API_VERSION == 4
    assert SERVICE_DAEMONS_MIN_CONTEXT_API == 3


@pytest.mark.parametrize("declared", [1, 2])
def test_daemons_with_an_older_context_api_are_refused(declared):
    with pytest.raises(DefinitionError) as refused:
        parse_definition_upload(_package(declared))
    error = refused.value
    assert (error.code, error.field) == ("definition_invalid", "requires.context_api")
    assert "must be 3 or more for a service with daemons" in error.message


def test_daemons_with_context_api_3_are_accepted():
    parsed = parse_definition_upload(_package(3))
    assert parsed.compatible and parsed.definition.daemons[0].name == "s"


def test_a_service_without_daemons_may_still_require_context_api_1():
    parsed = parse_definition_upload(
        make_zip({"definition.yaml": SERVICE_YAML, "service.py": SERVICE_CODE})
    )
    assert parsed.compatible and parsed.definition.daemons is None


def test_an_older_collhive_would_list_context_api_5_as_needing_an_update():
    text = SERVICE_YAML.replace("context_api: 1", f"context_api: {SERVICE_CONTEXT_API_VERSION + 1}")
    parsed = parse_definition_upload(
        make_zip({"definition.yaml": text, "service.py": SERVICE_CODE})
    )
    assert parsed.compatible is False
    assert parsed.incompatible.code == "context_api_unsupported"


def test_listings_of_context_api_1_to_4_are_accepted():
    # The shims still report 2; 4 is accepted ahead of the runtime that reports it.
    assert SERVICE_LISTING_CONTEXT_APIS == (1, 2, 3, 4)


# --- the container's config hash ------------------------------------------------------------------

_ARGS = ([], 4, 900, 7200)


def _hash(*daemons: dict) -> str:
    return containers.config_hash(
        *_ARGS, daemons=daemons_json([ServiceDaemonDefinition(**d) for d in daemons]) or None
    )


def test_no_daemons_leave_the_hash_unchanged():
    base = containers.config_hash(*_ARGS)
    assert containers.config_hash(*_ARGS, daemons=None) == base
    assert containers.config_hash(*_ARGS, daemons=[]) == base
    # A pinned value: a deploy must not replace an existing service's container.
    assert base == containers.config_hash(*_ARGS, storage=False)


def test_daemons_change_the_hash_and_so_does_each_change_to_them():
    base = containers.config_hash(*_ARGS)
    one = _hash(_daemon())
    assert one != base
    assert _hash(_daemon(command=["other"])) != one
    assert _hash(_daemon(memory_mib=512)) != one
    assert _hash(_daemon(ready={"port": 1})) != one
    assert _hash(_daemon(env={"A": "1"})) != one
    assert _hash(_daemon(), _daemon(name="two")) != one
    assert _hash(_daemon()) == one


def _info(daemons=()) -> containers.ServiceCallInfo:
    return containers.ServiceCallInfo(
        service_id=uuid.UUID(SERVICE_ID),
        display_name="s",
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
        daemons=tuple(daemons),
    )


def test_a_call_infos_hash_follows_its_daemons():
    plain = _info()
    with_daemons = _info([ServiceDaemonDefinition(**_daemon())])
    # The hash pinned before daemons existed: an upgraded service's container is not replaced.
    assert plain.config_hash == HASH_NO_NETWORK
    assert with_daemons.config_hash != HASH_NO_NETWORK
    assert with_daemons.config_hash == containers.config_hash(
        [], 8, 900, 7200, 2048, daemons=daemons_json(list(with_daemons.daemons))
    )


# --- the runner request ---------------------------------------------------------------------------


def _request(daemons) -> CreateSandboxRequest:
    return CreateSandboxRequest(
        environment_id=SERVICE_ID,
        definition_hash="deadbeefcafe0123",
        session_id="s1",
        idle_ttl=900,
        max_lifetime=3600,
        service=ServiceSandbox(max_concurrent_calls=2, daemons=daemons),
    )


def test_the_daemons_field_is_not_on_the_wire_without_daemons():
    assert containers.service_daemons(()) is None
    assert _info().daemons_request is None
    body = _create_body(_request(None))
    assert "daemons" not in body["service"]
    assert set(body["service"]) == {"max_concurrent_calls", "memory_mib"}


def test_the_daemons_field_carries_the_spec_when_declared():
    info = _info([ServiceDaemonDefinition(**_daemon(ready={"port": 8888}, env={"A": "b"}))])
    body = _create_body(_request(info.daemons_request))
    (sent,) = body["service"]["daemons"]
    assert sent["name"] == "searxng"
    assert sent["command"] == ["/usr/local/searxng/run.sh"]
    assert sent["ready"]["port"] == 8888
    assert sent["env"] == {"A": "b"}
    assert (sent["restart"], sent["memory_mib"], sent["max_processes"]) == ("on_failure", 256, 64)


def test_the_runner_schema_refuses_bad_daemons_and_unknown_keys():
    from backend.sandbox_runner.schemas import ServiceDaemon

    ok = {"name": "a", "command": ["x"]}
    assert ServiceDaemon(**ok).restart == "on_failure"
    for bad in (
        {**ok, "name": "A"},
        {**ok, "command": []},
        {**ok, "command": [""]},
        {**ok, "extra": 1},
        {**ok, "ready": {}},
        {**ok, "ready": {"port": 1, "command": ["x"]}},
        {**ok, "memory_mib": 1},
    ):
        with pytest.raises(ValidationError):
            ServiceDaemon(**bad)
    with pytest.raises(ValidationError):
        ServiceSandbox(max_concurrent_calls=1, daemons=[])
    with pytest.raises(ValidationError, match="unique"):
        ServiceSandbox(max_concurrent_calls=1, daemons=[ServiceDaemon(**ok), ServiceDaemon(**ok)])


def test_a_runner_that_predates_daemons_is_named():
    body = {"detail": [{"type": "extra_forbidden", "loc": ["body", "service", "daemons"]}]}
    assert _names_daemons(body)
    assert not _names_daemons({"detail": [{"type": "extra_forbidden", "loc": ["body", "gpu"]}]})
    assert "predates service daemons" in str(SandboxRunnerPredatesDaemonsClientError("r1", body))


def test_the_daemons_memory_is_summed_from_models_or_stored_json_and_defaults_when_missing():
    from backend.constants import DEFAULT_SERVICE_DAEMON_MEMORY_MIB
    from backend.schemas.service_daemons import ServiceDaemonDefinition, daemons_memory_mib

    assert daemons_memory_mib(None) == 0 and daemons_memory_mib([]) == 0
    models = [
        ServiceDaemonDefinition(name="a", command=["x"], memory_mib=300),
        ServiceDaemonDefinition(name="b", command=["y"], memory_mib=200),
    ]
    assert daemons_memory_mib(models) == 500
    stored = [{"name": "a", "memory_mib": 300}, {"name": "b"}]
    assert daemons_memory_mib(stored) == 300 + DEFAULT_SERVICE_DAEMON_MEMORY_MIB
