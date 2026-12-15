"""A service's data folder, measured and locked: the runner's side, without a Docker daemon.

How usage is read from Docker's `system/df`, the lock decision, the container body of a locked
folder (`ReadOnly` mount, labels), `COLLHIVE_DATA_READONLY` in the call's environment, what a create
decides from the volume's size, the sweep that recycles a sandbox whose mount mode no longer
matches, the listing route and its client method, and the backend's pure rules (the move guard and
the audit events). The real Docker behaviour is
`backend/tests/integration/test_service_storage_limit_docker.py`.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from backend.constants import (
    SERVICE_DATA_LABEL_READONLY,
    SERVICE_DATA_LABEL_SERVICE_ID,
    SERVICE_DATA_LABEL_SIZE_MB,
    SERVICE_DATA_LABEL_UNLOCKED,
    SERVICE_DATA_MEASURE_MAX_AGE_SECONDS,
    SERVICE_DATA_READONLY_ENV,
)
from backend.sandbox_runner import docker_backend
from backend.sandbox_runner import service_data as sd
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.docker_backend import DockerError, build_container_create_body
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import (
    CreateSandboxRequest,
    ServiceDataList,
    ServiceSandbox,
    ServiceStorage,
)
from backend.services import service_storage
from backend.tests.unit.test_docker_workspace_backend import SPEC
from backend.tests.unit.test_service_storage import SERVICE_ID, VOLUME, _Container, _service_spec

MB = 1024 * 1024
OTHER = "9a0c6a7e-1b2c-4d5e-8f90-123456789abc"


def _vol(service_id: str, size, *, runner: str | None = "default", managed: bool = True) -> dict:
    labels = {SERVICE_DATA_LABEL_SERVICE_ID: service_id}
    if managed:
        labels["collhive.managed"] = "true"
    if runner is not None:
        labels["collhive.runner_id"] = runner
    return {
        "Name": f"collhive-svc-data-{service_id}",
        "Labels": labels,
        "UsageData": {"Size": size},
    }


# --- reading the usage ---------------------------------------------------------------------------


def test_usage_is_read_per_service_from_this_runners_volumes_only():
    df = {
        "Volumes": [
            _vol(SERVICE_ID, 5 * MB),
            _vol(OTHER, 7, runner="another"),  # another runner's
            _vol("c" * 36, 9, managed=False),  # not CollHive's
            {"Name": "anonymous", "Labels": None, "UsageData": {"Size": 100}},
            _vol("d" * 36, -1),  # not computed
            {**_vol("e" * 36, 1), "UsageData": None},
        ]
    }
    assert sd.parse_volume_usage(df, "default") == {SERVICE_ID: 5 * MB}


def test_a_volume_with_no_runner_label_belongs_to_the_default_runner():
    df = {"Volumes": [_vol(SERVICE_ID, 3, runner=None)]}
    assert sd.parse_volume_usage(df, "default") == {SERVICE_ID: 3}
    assert sd.parse_volume_usage(df, "another") == {}


@pytest.mark.parametrize("df", [{}, {"Volumes": None}, {"Volumes": []}, {"Volumes": ["junk"]}])
def test_an_empty_or_odd_answer_reads_as_nothing_measured(df):
    assert sd.parse_volume_usage(df, "default") == {}


def test_the_lock_decision_is_strictly_over_the_limit():
    assert sd.over_limit(64 * MB + 1, 64) is True
    assert sd.over_limit(64 * MB, 64) is False
    assert sd.over_limit(0, 16) is False


def test_the_limit_and_mode_are_read_from_the_sandbox_labels_in_either_shape():
    labels = {SERVICE_DATA_LABEL_SIZE_MB: "128", SERVICE_DATA_LABEL_READONLY: "1"}
    for summary in ({"Labels": labels}, {"Config": {"Labels": labels}}):
        assert sd.data_limit_mb(summary) == 128
        assert sd.data_readonly_mounted(summary) is True
    assert sd.data_limit_mb({"Labels": {}}) is None
    assert sd.data_limit_mb({"Labels": {SERVICE_DATA_LABEL_SIZE_MB: "x"}}) is None
    assert sd.data_limit_mb({"Labels": {SERVICE_DATA_LABEL_SIZE_MB: "0"}}) is None
    assert sd.data_readonly_mounted({"Labels": {SERVICE_DATA_LABEL_READONLY: "0"}}) is False


# --- the container body and the environment ------------------------------------------------------


def test_a_full_folder_is_mounted_read_only_and_labelled_and_still_the_one_mount():
    open_body = build_container_create_body(
        _service_spec(service_data_id=SERVICE_ID, service_data_size_mb=64)
    )
    locked = build_container_create_body(
        _service_spec(
            service_data_id=SERVICE_ID, service_data_size_mb=64, service_data_readonly=True
        )
    )
    (open_mount,) = open_body["HostConfig"]["Mounts"]
    (mount,) = locked["HostConfig"]["Mounts"]
    assert open_mount["ReadOnly"] is False
    assert mount == {**open_mount, "ReadOnly": True} and mount["Source"] == VOLUME
    assert open_body["Labels"][SERVICE_DATA_LABEL_SIZE_MB] == "64"
    assert SERVICE_DATA_LABEL_READONLY not in open_body["Labels"]
    assert locked["Labels"][SERVICE_DATA_LABEL_READONLY] == "1"
    # Nothing else about the body differs.
    for key in ("Mounts",):
        locked["HostConfig"].pop(key), open_body["HostConfig"].pop(key)
    assert {k: v for k, v in locked["Labels"].items() if k != SERVICE_DATA_LABEL_READONLY} == (
        open_body["Labels"]
    )
    assert locked["HostConfig"] == open_body["HostConfig"]


def test_a_service_without_a_folder_gets_no_limit_label_whatever_the_spec_says():
    body = build_container_create_body(_service_spec())
    assert SERVICE_DATA_LABEL_SIZE_MB not in body["Labels"]
    assert SPEC.service_data_readonly is False


@pytest.mark.asyncio
async def test_the_call_environment_says_so_only_when_the_folder_is_read_only():
    container = _Container()
    backend = docker_backend.DockerWorkspaceBackend(
        SimpleNamespace(), max_output_bytes=1024, spec=_service_spec()
    )
    await backend._call_exec(container, ["x"], 200005, data_dir=True)
    await backend._call_exec(container, ["x"], 200005, data_dir=True, data_readonly=True)
    await backend._call_exec(container, ["x"], 200005, data_readonly=True)  # no folder: nothing
    writable, readonly, none = container.execs
    assert SERVICE_DATA_READONLY_ENV not in writable["environment"]
    assert readonly["environment"][SERVICE_DATA_READONLY_ENV] == "1"
    assert SERVICE_DATA_READONLY_ENV not in none["environment"]
    assert SERVICE_DATA_READONLY_ENV == "COLLHIVE_DATA_READONLY"
    assert {k: v for k, v in readonly["environment"].items() if k != SERVICE_DATA_READONLY_ENV} == (
        writable["environment"]
    )


# --- measuring -----------------------------------------------------------------------


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Df:
    """A Docker whose `system/df` answers from a script and is counted."""

    def __init__(self, volumes=None, *, error: Exception | None = None, delay: float = 0.0):
        self.volumes = volumes if volumes is not None else {}
        self.error = error
        self.delay = delay
        self.asked: list[tuple[str, dict]] = []

    async def _query_json(self, path, method="GET", *, params=None, **_):
        self.asked.append((path, params))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return {"Volumes": [_vol(sid, size) for sid, size in self.volumes.items()]}


@pytest.mark.asyncio
async def test_measuring_asks_docker_for_the_volume_usage_only_and_remembers_it():
    clock = _Clock()
    usage = sd.ServiceDataUsage(clock)
    docker = _Df({SERVICE_ID: 3 * MB})
    assert await usage.measure(docker, "default") == {SERVICE_ID: 3 * MB}
    assert docker.asked == [("system/df", {"type": "volume"})]
    assert usage.measured[SERVICE_ID] == sd.Measurement(3 * MB, 1000.0)


@pytest.mark.asyncio
async def test_a_failed_or_slow_measurement_keeps_the_earlier_numbers(monkeypatch):
    usage = sd.ServiceDataUsage(_Clock())
    await usage.measure(_Df({SERVICE_ID: 3 * MB}), "default")
    for broken in (
        _Df(error=DockerError(500, {"message": "boom"})),
        _Df(error=OSError("socket")),
    ):
        assert await usage.measure(broken, "default") == {}
    monkeypatch.setattr(sd, "SERVICE_DATA_MEASURE_TIMEOUT_SECONDS", 0.01)
    assert await usage.measure(_Df({SERVICE_ID: 99}, delay=1.0), "default") == {}
    assert usage.measured[SERVICE_ID].used_bytes == 3 * MB


@pytest.mark.asyncio
async def test_a_create_locks_a_folder_over_its_limit_and_trusts_only_a_recent_measurement():
    clock = _Clock()
    usage = sd.ServiceDataUsage(clock)
    docker = _Df({SERVICE_ID: 65 * MB})
    assert await usage.locked_at_create(docker, "default", SERVICE_ID, 64) is True
    assert len(docker.asked) == 1  # measured because nothing was known
    # Recent: no new measurement; the decision follows the limit it is asked with.
    assert await usage.locked_at_create(docker, "default", SERVICE_ID, 128) is False
    assert len(docker.asked) == 1
    # Stale: measured again.
    clock.now += SERVICE_DATA_MEASURE_MAX_AGE_SECONDS + 1
    docker.volumes[SERVICE_ID] = 10 * MB
    assert await usage.locked_at_create(docker, "default", SERVICE_ID, 64) is False
    assert len(docker.asked) == 2
    assert usage.limits[SERVICE_ID] == 64


@pytest.mark.asyncio
async def test_a_create_whose_measurement_fails_mounts_read_write():
    usage = sd.ServiceDataUsage(_Clock())
    docker = _Df(error=DockerError(500, {"message": "boom"}))
    assert await usage.locked_at_create(docker, "default", SERVICE_ID, 64) is False


# --- the service: create, sweep, listing ---------------------------------------------


class _Cont:
    """A container as aiodocker lists it."""

    def __init__(self, summary: dict) -> None:
        self._container = summary
        self.id = summary["Id"]


def _sandbox(
    sandbox_id: str,
    service_id: str,
    *,
    limit: int,
    readonly: bool,
    running=True,
    unlocked: bool = False,
) -> dict:
    labels = {
        "collhive.managed": "true",
        "collhive.runner_id": "default",
        SERVICE_DATA_LABEL_SERVICE_ID: service_id,
        SERVICE_DATA_LABEL_SIZE_MB: str(limit),
    }
    if readonly:
        labels[SERVICE_DATA_LABEL_READONLY] = "1"
    if unlocked:
        labels[SERVICE_DATA_LABEL_UNLOCKED] = "1"
    return {"Id": sandbox_id, "Labels": labels, "State": "running" if running else "exited"}


class _World(_Df):
    def __init__(self, sandboxes=(), volumes=None, listed=None):
        super().__init__(volumes)
        self.sandboxes = list(sandboxes)
        self.listed = listed if listed is not None else [_vol(sid, 0) for sid in (volumes or {})]
        self.containers = SimpleNamespace(list=self._list_containers)
        self.volumes_api = SimpleNamespace(list=self._list_volumes)

    async def _info(self):
        return {"Driver": "overlay2", "DriverStatus": []}

    async def _list_containers(self, **_kw):
        return [_Cont(s) for s in self.sandboxes]

    async def _list_volumes(self, *, filters=None):
        return {"Volumes": self.listed}


def _service(world: _World, clock: _Clock | None = None):
    class Docker:
        containers = world.containers
        volumes = world.volumes_api
        _query_json = world._query_json
        system = SimpleNamespace(info=world._info)

        @staticmethod
        async def version():
            return {"Version": "27.0.0"}

    handle = SimpleNamespace(client=lambda: Docker())
    service = SandboxService(handle, runtime="runc", max_output_bytes=1024, clock=clock or _Clock())
    removed: list[str] = []

    async def remove(sandbox_id, *, reason, summary):
        removed.append(sandbox_id)
        return True

    service._remove = remove  # type: ignore[method-assign]
    return service, removed


@pytest.mark.asyncio
async def test_the_sweep_recycles_a_sandbox_over_its_limit_that_is_still_writable():
    world = _World([_sandbox("s1", SERVICE_ID, limit=64, readonly=False)], {SERVICE_ID: 65 * MB})
    service, removed = _service(world)
    assert await service.sweep_service_data(world.sandboxes) == ["s1"]
    assert removed == ["s1"]
    assert service.data_usage.limits[SERVICE_ID] == 64


@pytest.mark.asyncio
async def test_the_sweep_unlocks_a_read_only_sandbox_once_the_volume_is_under_its_limit():
    world = _World([_sandbox("s1", SERVICE_ID, limit=64, readonly=True)], {SERVICE_ID: 10 * MB})
    service, removed = _service(world)
    assert await service.sweep_service_data(world.sandboxes) == ["s1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("used", "readonly"), [(10 * MB, False), (65 * MB, True), (64 * MB, False)]
)
async def test_the_sweep_leaves_a_sandbox_whose_mode_matches_its_volume(used, readonly):
    world = _World([_sandbox("s1", SERVICE_ID, limit=64, readonly=readonly)], {SERVICE_ID: used})
    service, removed = _service(world)
    assert await service.sweep_service_data(world.sandboxes) == []
    assert removed == []


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_sandbox_whose_volume_could_not_be_measured():
    world = _World([_sandbox("s1", SERVICE_ID, limit=64, readonly=False)], {})
    world.listed = [_vol(SERVICE_ID, 0)]
    world.error = DockerError(500, {"message": "boom"})
    service, removed = _service(world)
    assert await service.sweep_service_data(world.sandboxes) == []


@pytest.mark.asyncio
async def test_the_sweep_ignores_stopped_sandboxes_and_ones_without_a_limit():
    stopped = _sandbox("s1", SERVICE_ID, limit=64, readonly=False, running=False)
    old = _sandbox("s2", OTHER, limit=64, readonly=False)
    del old["Labels"][SERVICE_DATA_LABEL_SIZE_MB]  # made before the limit was a label
    world = _World([stopped, old], {SERVICE_ID: 90 * MB, OTHER: 90 * MB})
    service, removed = _service(world)
    assert await service.sweep_service_data(world.sandboxes) == []


@pytest.mark.asyncio
async def test_the_sweep_measures_nothing_when_there_are_no_data_volumes():
    world = _World([], {}, listed=[])
    service, removed = _service(world)
    assert await service.sweep_service_data([]) == []
    assert world.asked == []


@pytest.mark.asyncio
async def test_the_sweep_measures_idle_volumes_too_for_the_listing():
    world = _World([], {SERVICE_ID: 3 * MB})
    service, _ = _service(world)
    await service.sweep_service_data([])
    assert service.data_usage.measured[SERVICE_ID].used_bytes == 3 * MB


@pytest.mark.asyncio
async def test_a_create_decides_the_mount_mode_from_the_volume(monkeypatch):
    """`_create` mounts read-only exactly when the volume is over the limit it was sent."""
    from backend.sandbox_runner import sandboxes

    seen: list[docker_backend.ContainerSpec] = []

    class Stop(Exception):
        pass

    class FakeBackend:
        ref = None

        def __init__(self, docker, *, max_output_bytes, spec):
            seen.append(spec)

        async def working_dir(self):
            raise sandboxes.WorkspaceError("stop here")

    async def ensure(*_a, **_k):
        return None

    monkeypatch.setattr(sandboxes, "DockerWorkspaceBackend", FakeBackend)
    monkeypatch.setattr(sandboxes, "ensure_service_data_volume", ensure)
    world = _World([], {SERVICE_ID: 65 * MB})
    service, _ = _service(world)

    def request(size_mb: int, unlock: bool = False) -> CreateSandboxRequest:
        return CreateSandboxRequest(
            environment_id=SERVICE_ID,
            definition_hash="deadbeefcafe0123",
            session_id="s1",
            idle_ttl=900,
            max_lifetime=3600,
            service=ServiceSandbox(
                max_concurrent_calls=2,
                storage=ServiceStorage(service_id=SERVICE_ID, size_mb=size_mb, unlock=unlock),
            ),
        )

    for size, unlock in ((64, False), (128, False), (64, True)):
        with pytest.raises(sandboxes.SandboxRequestError):
            await service._create(request(size, unlock), egress=None)
    # `unlock` (a forget_user hook call) mounts a full folder writable all the same.
    assert [(s.service_data_size_mb, s.service_data_readonly) for s in seen] == [
        (64, True),
        (128, False),
        (64, False),
    ]


# --- the listing ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_listing_gives_usage_limit_and_lock_per_volume_of_this_runner():
    world = _World(
        [
            _sandbox("s1", SERVICE_ID, limit=64, readonly=True),
            _sandbox("s9", "f" * 36, limit=64, readonly=False, running=False),
        ],
        {SERVICE_ID: 70 * MB, OTHER: 5 * MB},
        listed=[
            _vol(SERVICE_ID, 0),
            _vol(OTHER, 0),  # no sandbox
            _vol("b" * 36, 0, runner="another"),
            _vol("f" * 36, 0),
        ],
    )
    service, _ = _service(world)
    await service.sweep_service_data([])  # fills the measurements
    service.data_usage.limits[OTHER] = 4
    listing = await service.service_data()
    by_id = {v.service_id: v for v in listing.volumes}
    assert set(by_id) == {SERVICE_ID, OTHER, "f" * 36}
    assert (by_id[SERVICE_ID].used_bytes, by_id[SERVICE_ID].limit_mb, by_id[SERVICE_ID].locked) == (
        70 * MB,
        64,
        True,
    )
    # With no sandbox the last remembered limit decides (5 MB over a 4 MB limit).
    assert (by_id[OTHER].limit_mb, by_id[OTHER].locked) == (4, True)
    # Never measured: unknown, not zero.
    assert by_id["f" * 36].used_bytes is None and by_id["f" * 36].locked is False
    assert by_id[SERVICE_ID].measured_at is not None


@pytest.mark.asyncio
async def test_the_listing_route_and_its_schema():
    world = _World([], {SERVICE_ID: 3 * MB})
    service, _ = _service(world)
    await service.sweep_service_data([])
    app = create_runner_app(token="t", service=service, sweep_interval=3600)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": "Bearer t"},
    ) as client:
        response = await client.get("/service-data")
        unauthorised = await httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sandbox-runner"
        ).get("/service-data")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "volumes": [
            {
                "service_id": SERVICE_ID,
                "used_bytes": 3 * MB,
                "limit_mb": None,
                "locked": False,
                "measured_at": service.data_usage.measured[SERVICE_ID].measured_at,
                "mounted": False,
            }
        ]
    }
    assert ServiceDataList.model_validate(body).volumes[0].used_bytes == 3 * MB
    assert unauthorised.status_code in (401, 403)


@pytest.mark.asyncio
async def test_the_client_reads_the_listing(monkeypatch):
    from backend.sandbox_runner.client import SandboxRunnerClient

    seen = {}

    async def request(self, method, path, **kwargs):
        seen.update(method=method, path=path)
        return {"volumes": [{"service_id": SERVICE_ID, "used_bytes": 1, "locked": True}]}

    monkeypatch.setattr(SandboxRunnerClient, "_request", request)
    client = SandboxRunnerClient.__new__(SandboxRunnerClient)
    client._label = "runner"
    listing = await client.list_service_data()
    assert seen == {"method": "GET", "path": "/service-data"}
    assert listing.volumes[0].locked is True and listing.volumes[0].limit_mb is None


@pytest.mark.asyncio
async def test_removing_a_services_data_forgets_its_measurement():
    world = _World([], {SERVICE_ID: 3 * MB})
    service, _ = _service(world)
    await service.sweep_service_data([])
    service.data_usage.forget(SERVICE_ID)
    assert SERVICE_ID not in service.data_usage.measured


# --- the backend's pure rules ---------------------------------------------------------------------


NOW = datetime(2026, 12, 14, tzinfo=UTC)


@pytest.mark.parametrize(
    ("enabled", "exists", "used", "measured", "refused"),
    [
        (True, False, None, None, True),  # on, never listed: unknown
        (False, False, None, None, False),  # off, never listed: no folder known
        (True, False, None, NOW, False),  # listed, no volume yet
        (True, True, 0, NOW, False),  # an empty folder does not block
        (True, True, 1, NOW, True),  # holds a byte
        (True, True, None, NOW, True),  # listed, usage unknown
        (False, True, 5 * MB, NOW, True),  # off, but the volume is kept
        (False, True, 0, NOW, False),
    ],
)
def test_the_move_guard(enabled, exists, used, measured, refused):
    why = service_storage.move_refusal(
        storage_enabled=enabled, volume_exists=exists, used_bytes=used, measured_at=measured
    )
    assert (why is not None) is refused
    if why is not None and measured is not None:
        assert "delete its stored data first" in why


def test_the_audit_events_of_a_save():
    events = service_storage.storage_events
    assert events(was_enabled=False, was_size_mb=512, enabled=True, size_mb=512) == [
        ("storage_enabled", {"size_mb": 512})
    ]
    assert events(was_enabled=True, was_size_mb=512, enabled=False, size_mb=512) == [
        ("storage_disabled", {"size_mb": 512})
    ]
    assert events(was_enabled=True, was_size_mb=512, enabled=True, size_mb=64) == [
        ("storage_size_changed", {"from_mb": 512, "to_mb": 64})
    ]
    assert [e for e, _ in events(was_enabled=False, was_size_mb=512, enabled=True, size_mb=64)] == [
        "storage_enabled",
        "storage_size_changed",
    ]
    assert events(was_enabled=True, was_size_mb=512, enabled=True, size_mb=512) == []


@pytest.mark.asyncio
async def test_the_sweep_never_recycles_an_unlocked_sandbox_with_a_call_in_flight():
    world = _World(
        [_sandbox("s1", SERVICE_ID, limit=64, readonly=False, unlocked=True)],
        {SERVICE_ID: 65 * MB},
    )
    service, removed = _service(world)
    assert service.calls.reserve("s1", 4)  # a hook call is running in it
    assert await service.sweep_service_data(world.sandboxes) == []
    assert removed == []


@pytest.mark.asyncio
async def test_the_sweep_locks_an_unlocked_sandbox_again_once_it_is_idle():
    world = _World(
        [_sandbox("s1", SERVICE_ID, limit=64, readonly=False, unlocked=True)],
        {SERVICE_ID: 65 * MB},
    )
    service, removed = _service(world)
    service.calls.reserve("s1", 4)
    assert await service.sweep_service_data(world.sandboxes) == []
    service.calls.finish("s1")
    assert await service.sweep_service_data(world.sandboxes) == ["s1"]
    assert removed == ["s1"]


@pytest.mark.asyncio
async def test_a_sandbox_in_flight_that_is_not_unlocked_is_still_recycled_when_over_the_limit():
    world = _World([_sandbox("s1", SERVICE_ID, limit=64, readonly=False)], {SERVICE_ID: 65 * MB})
    service, _ = _service(world)
    service.calls.reserve("s1", 4)
    assert await service.sweep_service_data(world.sandboxes) == ["s1"]


def test_an_unlock_gets_the_unlocked_label_and_a_writable_mount():
    body = build_container_create_body(
        _service_spec(service_data_id=SERVICE_ID, service_data_unlock=True)
    )
    assert body["Labels"][SERVICE_DATA_LABEL_UNLOCKED] == "1"
    assert SERVICE_DATA_LABEL_READONLY not in body["Labels"]
    plain = build_container_create_body(_service_spec())
    assert SERVICE_DATA_LABEL_UNLOCKED not in plain["Labels"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "info", "refused"),
    [
        (
            "24.0.7",
            {
                "Driver": "overlayfs",
                "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]],
            },
            True,
        ),
        ("24.0.7", {"Driver": "overlay2", "DriverStatus": []}, False),
        (
            "25.0.0",
            {
                "Driver": "overlayfs",
                "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]],
            },
            False,
        ),
        ("27.1.1", {"Driver": "overlayfs", "DriverStatus": []}, False),
    ],
)
async def test_the_data_folder_is_refused_on_old_docker_with_the_containerd_image_store(
    version, info, refused
):
    async def get_info():
        return info

    async def get_version():
        return {"Version": version}

    docker = SimpleNamespace(system=SimpleNamespace(info=get_info), version=get_version)
    if refused:
        with pytest.raises(sd.ServiceDataError) as exc_info:
            await sd.check_data_folder_engine(docker)
        assert exc_info.value.status == 409 and "Docker Engine 25" in str(exc_info.value)
    else:
        await sd.check_data_folder_engine(docker)


@pytest.mark.asyncio
async def test_a_create_and_a_removal_of_one_service_never_interleave():
    world = _World([], {SERVICE_ID: 0})
    service, _ = _service(world)
    order: list[str] = []
    gate = asyncio.Event()

    async def slow_remove(*_a, **_k):
        order.append("remove-start")
        await gate.wait()
        order.append("remove-end")
        return False

    async def fast_create(self_, request, **_k):
        order.append("create")
        return "info"

    import backend.sandbox_runner.sandboxes as sandboxes_module

    original = sandboxes_module.remove_service_data
    sandboxes_module.remove_service_data = slow_remove
    service._create_unlocked = lambda request, **kw: fast_create(service, request, **kw)  # type: ignore[method-assign]
    request = SimpleNamespace(
        service=SimpleNamespace(storage=SimpleNamespace(service_id=SERVICE_ID))
    )
    try:
        removing = asyncio.create_task(service.remove_service_data(SERVICE_ID))
        await asyncio.sleep(0.01)
        creating = asyncio.create_task(service._create(request, egress=None))
        await asyncio.sleep(0.01)
        assert order == ["remove-start"]  # the create waits for the removal
        gate.set()
        await asyncio.gather(removing, creating)
    finally:
        sandboxes_module.remove_service_data = original
    assert order == ["remove-start", "remove-end", "create"]
