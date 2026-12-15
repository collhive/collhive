"""A service's persistent data folder, without a Docker daemon.

The definition's `storage` block, the request field and when it is sent, the container body with
and without the folder (exactly one mount, the group, the label), the call argv and environment,
the cleanup scripts that must never look at `/data`, the init container, and the volume's
create/remove against a scripted daemon. The real thing - data written by one call read by the
next under another uid, surviving the container's removal - is
`backend/tests/integration/test_service_storage_docker.py`.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
import yaml
from aiodocker.exceptions import DockerError
from pydantic import ValidationError

from backend.constants import (
    DEFAULT_SERVICE_STORAGE_MB,
    ENVIRONMENT_CONTAINER_GID,
    ENVIRONMENT_CONTAINER_UID,
    SERVICE_DATA_DIR,
    SERVICE_DATA_ENV,
    SERVICE_DATA_GID,
    SERVICE_DATA_LABEL_SERVICE_ID,
    SERVICE_DATA_VOLUME_PREFIX,
    SERVICE_STORAGE_MB_MAX,
    SERVICE_STORAGE_MB_MIN,
)
from backend.definitions.package import parse_definition_upload
from backend.sandbox_runner import docker_backend
from backend.sandbox_runner import service_data as sd
from backend.sandbox_runner.client import (
    SandboxRunnerPredatesStorageClientError,
    _create_body,
    _names_storage,
)
from backend.sandbox_runner.docker_backend import ContainerSpec, build_container_create_body
from backend.sandbox_runner.schemas import CreateSandboxRequest, ServiceSandbox, ServiceStorage
from backend.sandbox_runner.service_calls import build_call_argv
from backend.schemas.definitions import (
    DEFINITION_ADAPTER,
    ServiceDefinition,
    ServiceStorageDefinition,
    definition_json,
)
from backend.services import service_containers as containers
from backend.tests.unit.test_definition_package import SERVICE_YAML, make_zip
from backend.tests.unit.test_docker_workspace_backend import SPEC, assert_no_mounts

SERVICE_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
VOLUME = f"collhive-svc-data-{SERVICE_ID}"


# --- the definition ------------------------------------------------------------------------


def _service_definition(extra: dict | None = None) -> dict:
    return {**yaml.safe_load(SERVICE_YAML), **(extra or {})}


def test_an_existing_service_definition_has_no_storage_and_stays_valid():
    definition = DEFINITION_ADAPTER.validate_python(_service_definition())
    assert isinstance(definition, ServiceDefinition)
    assert definition.storage is None
    assert "storage" not in definition_json(definition)


def test_the_storage_block_is_accepted_with_its_defaults():
    definition = DEFINITION_ADAPTER.validate_python(_service_definition({"storage": {}}))
    assert definition.storage == ServiceStorageDefinition(
        enabled=False, size_mb=DEFAULT_SERVICE_STORAGE_MB
    )
    on = DEFINITION_ADAPTER.validate_python(
        _service_definition({"storage": {"enabled": True, "size_mb": 2048}})
    )
    assert on.storage.enabled and on.storage.size_mb == 2048
    # Exported: only a folder that is on, so an export of an ordinary service still imports into
    # an older CollHive (its definition refuses unknown fields).
    assert definition_json(on)["storage"] == {"enabled": True, "size_mb": 2048}
    assert "storage" not in definition_json(definition)


@pytest.mark.parametrize("size", [SERVICE_STORAGE_MB_MIN - 1, SERVICE_STORAGE_MB_MAX + 1, 0, -5])
def test_the_storage_size_is_bounded(size):
    with pytest.raises(ValidationError):
        DEFINITION_ADAPTER.validate_python(
            _service_definition({"storage": {"enabled": True, "size_mb": size}})
        )
    for ok in (SERVICE_STORAGE_MB_MIN, SERVICE_STORAGE_MB_MAX):
        DEFINITION_ADAPTER.validate_python(
            _service_definition({"storage": {"enabled": True, "size_mb": ok}})
        )


def test_the_storage_block_refuses_an_unknown_field():
    with pytest.raises(ValidationError):
        DEFINITION_ADAPTER.validate_python(_service_definition({"storage": {"path": "/x"}}))


def test_the_definition_parser_reads_the_block_from_a_package():
    text = (
        SERVICE_YAML.replace("context_api: 1", "context_api: 2")
        + "storage:\n  enabled: true\n  size_mb: 64\n"
    )
    parsed = parse_definition_upload(make_zip({"definition.yaml": text, "service.py": "x = 1\n"}))
    assert parsed.definition.storage.enabled and parsed.definition.storage.size_mb == 64


# --- the request field: sent only when the folder is on ----------------------------------------


def _create_request(storage: ServiceStorage | None) -> CreateSandboxRequest:
    return CreateSandboxRequest(
        environment_id=SERVICE_ID,
        definition_hash="deadbeefcafe0123",
        session_id="s1",
        idle_ttl=900,
        max_lifetime=3600,
        service=ServiceSandbox(max_concurrent_calls=2, storage=storage),
    )


def test_the_storage_field_is_not_on_the_wire_without_a_folder():
    body = _create_body(_create_request(None))
    assert "storage" not in body["service"]
    # And nothing else changed: the body a runner that predates the folder accepts.
    assert set(body["service"]) == {"max_concurrent_calls", "memory_mib"}


def test_the_storage_field_carries_the_service_id_and_size_when_on():
    body = _create_body(_create_request(ServiceStorage(service_id=SERVICE_ID, size_mb=64)))
    assert body["service"]["storage"] == {"service_id": SERVICE_ID, "size_mb": 64}


@pytest.mark.parametrize("bad", ["", "Has Spaces", "../x", "UPPER", "a" * 200])
def test_the_storage_service_id_uses_the_id_pattern(bad):
    with pytest.raises(ValidationError):
        ServiceStorage(service_id=bad)


def test_the_storage_size_is_bounded_on_the_wire_and_extra_fields_are_refused():
    with pytest.raises(ValidationError):
        ServiceStorage(service_id=SERVICE_ID, size_mb=SERVICE_STORAGE_MB_MAX + 1)
    with pytest.raises(ValidationError):
        ServiceStorage.model_validate({"service_id": SERVICE_ID, "path": "/etc"})


def test_the_helper_sends_the_service_id_never_a_version_and_only_when_enabled():
    service_id = uuid.UUID(SERVICE_ID)
    assert containers.service_storage(service_id, False, 512) is None
    storage = containers.service_storage(service_id, True, 64)
    assert storage == ServiceStorage(service_id=SERVICE_ID, size_mb=64)


def test_a_runner_that_predates_the_folder_is_named_not_silently_run_without_it():
    body = {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", "service", "storage"],
                "msg": "Extra inputs are not permitted",
            }
        ]
    }
    assert _names_storage(body)
    assert not _names_storage({"detail": [{"type": "extra_forbidden", "loc": ["body", "gpu"]}]})
    assert "predates the persistent data folder" in str(
        SandboxRunnerPredatesStorageClientError("r1", body)
    )


# --- the config hash -----------------------------------------------------------------------------


def test_the_folder_joins_the_config_hash_only_when_on():
    args = ([], 4, 900, 7200)
    assert containers.config_hash(*args) == containers.config_hash(*args, storage=False)
    assert containers.config_hash(*args, storage=True) != containers.config_hash(*args)


# --- the container body ---------------------------------------------------------------------------


def _service_spec(**over) -> ContainerSpec:
    return ContainerSpec(**{**SPEC.__dict__, "service_max_concurrent_calls": 4, **over})


def test_a_service_without_a_folder_has_no_mount_and_no_group():
    body = build_container_create_body(_service_spec())
    assert_no_mounts(body)
    assert SERVICE_DATA_LABEL_SERVICE_ID not in body["Labels"]


def test_a_service_with_a_folder_has_exactly_the_one_named_volume_mount():
    plain = build_container_create_body(_service_spec())
    body = build_container_create_body(_service_spec(service_data_id=SERVICE_ID))
    host = body["HostConfig"]
    assert host["Mounts"] == [
        {
            "Type": "volume",
            "Source": VOLUME,
            "Target": SERVICE_DATA_DIR,
            "ReadOnly": False,
            "VolumeOptions": {
                "NoCopy": True,
                "Labels": {
                    "collhive.managed": "true",
                    "collhive.runner_id": "default",
                    SERVICE_DATA_LABEL_SERVICE_ID: SERVICE_ID,
                },
            },
        }
    ]
    assert host["GroupAdd"] == [str(SERVICE_DATA_GID)]
    assert "Binds" not in host and "VolumesFrom" not in host and "Volumes" not in body
    assert SERVICE_DATA_DIR == "/data"
    # Nothing else of the hardened body moves: the same body but for the mount, the group and
    # the service-id label.
    assert body["Labels"] == {**plain["Labels"], SERVICE_DATA_LABEL_SERVICE_ID: SERVICE_ID}
    assert {k: v for k, v in host.items() if k not in ("Mounts", "GroupAdd")} == plain["HostConfig"]
    assert {k: v for k, v in body.items() if k not in ("Labels", "HostConfig")} == {
        k: v for k, v in plain.items() if k not in ("Labels", "HostConfig")
    }
    assert body["User"] == f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"
    assert host["ReadonlyRootfs"] is True and host["CapDrop"] == ["ALL"]


def test_each_service_gets_its_own_volume():
    other = "11111111-2222-4333-8444-555555555555"
    a = build_container_create_body(_service_spec(service_data_id=SERVICE_ID))
    b = build_container_create_body(_service_spec(service_data_id=other))
    assert a["HostConfig"]["Mounts"][0]["Source"] == f"{SERVICE_DATA_VOLUME_PREFIX}{SERVICE_ID}"
    assert b["HostConfig"]["Mounts"][0]["Source"] == f"{SERVICE_DATA_VOLUME_PREFIX}{other}"
    assert a["HostConfig"]["Mounts"][0]["Source"] != b["HostConfig"]["Mounts"][0]["Source"]


def test_a_workspace_sandbox_cannot_have_a_folder():
    with pytest.raises(ValueError, match="service"):
        build_container_create_body(ContainerSpec(**{**SPEC.__dict__, "service_data_id": "x"}))


def test_the_runner_label_is_on_the_mount_of_a_runner_with_its_own_id():
    body = build_container_create_body(
        _service_spec(service_data_id=SERVICE_ID, runner_id="runner-2")
    )
    labels = body["HostConfig"]["Mounts"][0]["VolumeOptions"]["Labels"]
    assert labels["collhive.runner_id"] == "runner-2"


# --- the call: argv and environment -------------------------------------------------------------


def test_the_call_umask_is_set_only_with_a_folder():
    plain = build_call_argv("python", proxychains=False)
    with_data = build_call_argv("python", proxychains=False, data_dir=True)
    script = with_data[with_data.index("-c") + 1]
    assert script.startswith("umask 007 && mkdir -m 0700")
    assert plain[plain.index("-c") + 1] == 'mkdir -m 0700 -- "$TMPDIR" && exec "$@"'
    assert [a for a in with_data if a != script] == [
        a for a in plain if a != plain[plain.index("-c") + 1]
    ]


class _Container:
    def __init__(self) -> None:
        self.execs: list[dict] = []

    async def exec(self, **kwargs):
        self.execs.append(kwargs)
        return object()


def _backend() -> docker_backend.DockerWorkspaceBackend:
    return docker_backend.DockerWorkspaceBackend(
        SimpleNamespace(), max_output_bytes=1024, spec=_service_spec()
    )


@pytest.mark.asyncio
async def test_a_call_exec_names_the_folder_only_when_the_sandbox_has_one():
    container = _Container()
    backend = _backend()
    await backend._call_exec(container, ["x"], 200005)
    await backend._call_exec(container, ["x"], 200005, data_dir=True)
    plain, with_data = container.execs
    assert SERVICE_DATA_ENV not in plain["environment"]
    assert with_data["environment"][SERVICE_DATA_ENV] == "/data"
    assert SERVICE_DATA_ENV == "COLLHIVE_DATA_DIR"
    # The same user as always: each call's own uid, the folder's group comes from GroupAdd.
    assert plain["user"] == with_data["user"] == "200005:200005"
    assert {k: v for k, v in with_data["environment"].items() if k != SERVICE_DATA_ENV} == plain[
        "environment"
    ]


@pytest.mark.asyncio
async def test_a_process_session_exec_names_the_folder_too():
    container = _Container()
    backend = _backend()

    async def ensure():
        return container

    backend._ensure_container = ensure  # type: ignore[method-assign]

    class _Channel:
        def __init__(self, execution, *, max_line_bytes):
            pass

        async def open(self):
            pass

    original = docker_backend.ProcessChannel
    docker_backend.ProcessChannel = _Channel  # type: ignore[misc]
    try:
        await backend.open_process(["x"], uid=200006, max_line_bytes=10, data_dir=True)
    finally:
        docker_backend.ProcessChannel = original  # type: ignore[misc]
    assert container.execs[0]["environment"][SERVICE_DATA_ENV] == "/data"


def test_a_sandbox_made_with_a_folder_is_recognised_by_its_label_in_either_shape():
    assert sd.has_service_data({"Labels": {SERVICE_DATA_LABEL_SERVICE_ID: SERVICE_ID}})
    assert sd.has_service_data({"Config": {"Labels": {SERVICE_DATA_LABEL_SERVICE_ID: SERVICE_ID}}})
    assert not sd.has_service_data({"Labels": {"collhive.managed": "true"}})
    assert not sd.has_service_data({})


# --- the uid cleanup never touches /data ----------------------------------------------------------


def test_the_uid_cleanup_scripts_never_look_at_the_data_folder():
    """A file owned by a call's uid in /data is the service's data, not a leftover: none of the
    scripts that remove, count or find a uid's files may name, scan or follow into it."""
    for script in (
        docker_backend._REMOVE_UID_FILES_SCRIPT,
        docker_backend._COUNT_UID_SCRIPT,
        docker_backend._FIND_POOL_UIDS_SCRIPT,
    ):
        assert SERVICE_DATA_DIR not in script
        assert "/data" not in script
        assert "-delete" not in script or "$paths" in script
    # The places they do scan, pinned: exactly the three tmpfs, never a root-wide find.
    assert 'paths="/tmp /dev/shm /dev/mqueue"' in docker_backend._REMOVE_UID_FILES_SCRIPT
    assert "find /tmp /dev/shm /dev/mqueue -xdev" in docker_backend._FIND_POOL_UIDS_SCRIPT
    assert "find /" not in docker_backend._REMOVE_UID_FILES_SCRIPT.replace("find /tmp", "")
    # And `find` never crosses a mount point (the volume is one) even if a path were added.
    assert docker_backend._REMOVE_UID_FILES_SCRIPT.count("-xdev") == 2


# --- the init container -----------------------------------------------------------------------


def test_the_init_container_is_narrow():
    body = sd.build_init_body(
        image="collhive-env/x:abc", service_id=SERVICE_ID, runner_id="default", runtime="runc"
    )
    host = body["HostConfig"]
    assert body["Entrypoint"] == ["/bin/sh", "-c", sd.INIT_SCRIPT]
    assert body["User"] == f"0:{SERVICE_DATA_GID}"
    assert host["NetworkMode"] == "none"
    assert host["CapDrop"] == ["ALL"] and host["CapAdd"] == ["CHOWN"]
    assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"] is True
    assert host["Mounts"] == [sd.service_data_mount(SERVICE_ID, "default")]
    assert "Binds" not in host and "Privileged" not in host and "Devices" not in host
    assert host["Memory"] <= 64 * 1024 * 1024 and host["PidsLimit"] <= 64
    # Only the volume's root, never recursive; setgid + group rwx + nothing for others.
    assert sd.INIT_SCRIPT == (
        f"chown 0:{SERVICE_DATA_GID} /data && chmod 2770 /data "
        f"&& chown {ENVIRONMENT_CONTAINER_UID} /data"
    )
    assert "-R" not in sd.INIT_SCRIPT


class _Volume:
    def __init__(self, labels):
        self.labels = labels
        self.deleted = False
        self.name = VOLUME

    async def show(self):
        return {"Name": VOLUME, "Labels": self.labels}

    async def delete(self):
        if self.fail_with:
            raise DockerError(self.fail_with, {"message": "in use"})
        self.deleted = True

    fail_with = None


class _InitContainer:
    def __init__(self, code: int):
        self.code = code
        self.started = False
        self.removed = False

    async def start(self):
        self.started = True

    async def wait(self):
        return {"StatusCode": self.code}

    async def delete(self, force=False):
        self.removed = True


class _Docker:
    def __init__(self, *, volume_labels=None, init_code=0, create_error=None):
        self.created_volumes: list[dict] = []
        self.created_containers: list[dict] = []
        self.volume = _Volume(
            volume_labels
            if volume_labels is not None
            else sd.service_data_labels(SERVICE_ID, "default")
        )
        self.init = _InitContainer(init_code)
        self.create_error = create_error
        self.volumes = SimpleNamespace(create=self._create_volume, get=self._get_volume)
        self.containers = SimpleNamespace(create=self._create_container)
        self.missing = False

    async def _create_volume(self, config):
        self.created_volumes.append(config)
        return self.volume

    async def _get_volume(self, name):
        if self.missing:
            raise DockerError(404, {"message": "no such volume"})
        return self.volume

    async def _create_container(self, config):
        if self.create_error:
            raise self.create_error
        self.created_containers.append(config)
        return self.init


@pytest.mark.asyncio
async def test_the_volume_is_created_labelled_and_its_root_set_up_before_the_sandbox():
    docker = _Docker()
    await sd.ensure_service_data_volume(
        docker,
        image="collhive-env/x:abc",
        service_id=SERVICE_ID,
        runner_id="default",
        runtime="runc",
    )
    assert docker.created_volumes == [
        {
            "Name": VOLUME,
            "Labels": {
                "collhive.managed": "true",
                "collhive.runner_id": "default",
                SERVICE_DATA_LABEL_SERVICE_ID: SERVICE_ID,
            },
        }
    ]
    assert docker.created_containers[0]["Image"] == "collhive-env/x:abc"
    assert docker.init.started and docker.init.removed


@pytest.mark.asyncio
async def test_a_failed_init_is_an_error_and_still_removes_the_init_container():
    docker = _Docker(init_code=1)
    with pytest.raises(sd.ServiceDataError, match="exit code 1"):
        await sd.ensure_service_data_volume(
            docker, image="i", service_id=SERVICE_ID, runner_id="default", runtime="runc"
        )
    assert docker.init.removed


@pytest.mark.asyncio
async def test_a_missing_image_is_a_404_so_the_caller_rebuilds():
    docker = _Docker(create_error=DockerError(404, {"message": "no such image"}))
    with pytest.raises(sd.ServiceDataError) as caught:
        await sd.ensure_service_data_volume(
            docker, image="i", service_id=SERVICE_ID, runner_id="default", runtime="runc"
        )
    assert caught.value.status == 404


@pytest.mark.asyncio
async def test_another_runners_volume_is_never_taken_over():
    docker = _Docker(volume_labels=sd.service_data_labels(SERVICE_ID, "other"))
    with pytest.raises(sd.ServiceDataError) as caught:
        await sd.ensure_service_data_volume(
            docker, image="i", service_id=SERVICE_ID, runner_id="default", runtime="runc"
        )
    assert caught.value.status == 409 and not docker.created_containers


@pytest.mark.asyncio
async def test_removing_a_service_removes_only_its_own_labelled_volume():
    docker = _Docker()
    assert await sd.remove_service_data(docker, service_id=SERVICE_ID, runner_id="default") is True
    assert docker.volume.deleted
    # None there: nothing to do, not an error.
    gone = _Docker()
    gone.missing = True
    assert await sd.remove_service_data(gone, service_id=SERVICE_ID, runner_id="default") is False
    # A volume of that name that is not a CollHive data volume, or is another runner's, stays.
    for labels in ({}, {"collhive.managed": "true"}, sd.service_data_labels(SERVICE_ID, "other")):
        foreign = _Docker(volume_labels=labels)
        assert (
            await sd.remove_service_data(foreign, service_id=SERVICE_ID, runner_id="default")
            is False
        )
        assert not foreign.volume.deleted


@pytest.mark.asyncio
async def test_a_volume_still_mounted_is_refused_safely_not_forced():
    docker = _Docker()
    docker.volume.fail_with = 409
    with pytest.raises(sd.ServiceDataError) as caught:
        await sd.remove_service_data(docker, service_id=SERVICE_ID, runner_id="default")
    assert caught.value.status == 409 and "in use" in str(caught.value)


def test_the_runners_own_sweeps_never_remove_a_volume():
    """The idle sweep and the image prune: neither names a volume (a container's `v=True` removes
    anonymous volumes only), so the data outlives them. Pinned on the source."""
    import inspect  # noqa: PLC0415

    from backend.sandbox_runner import sandboxes  # noqa: PLC0415

    for name in ("sweep", "prune_images", "_prune_files_stage_images", "delete", "remove"):
        member = getattr(sandboxes.SandboxService, name, None)
        if member is not None:
            assert "volumes" not in inspect.getsource(member), name
    assert json.dumps(sd.build_init_body(image="i", service_id="s", runner_id="r", runtime="runc"))
