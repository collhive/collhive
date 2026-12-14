"""Two runners on one daemon never share a call uid.

`RLIMIT_NPROC` counts a uid host-wide, so a fork bomb holding its limit in one runner's sandbox left
a call of ANOTHER runner's sandbox running as the same uid unable to fork: `sh: Cannot fork`, an
empty stdout. Each real-Docker test now draws its call uids from a block of its own
(`backend.tests.fixtures.docker_uids`); this forces the collision - a bomb in one runner, a call
in the other, at the same moment - and the second runner's call must still run."""

import asyncio
import sys
import uuid

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from backend.constants import DEFAULT_ENVIRONMENT_BASE_IMAGE, SERVICE_CALL_NPROC
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.sandbox_runner.service_calls import CallUidPool
from backend.tests.fixtures import docker_uids

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        try:
            await handle.client().images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} is not on this host"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)

ENV_ID = f"forced-{uuid.uuid4().hex[:8]}"
HASH = "d" * 64
BOMB = r"""
cat > /dev/null
exec perl -e '
  $| = 1; my $n = 0;
  while (1) {
    my $p = fork(); last unless defined $p;
    if ($p == 0) { sleep 6; exit 0 }
    $n++; last if $n > 500;
  }
  print "forked=$n\n"; sleep 4;'
"""


def make(pool):
    s = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=262144,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
        uid_pool=pool,
    )
    return s


async def mk(s):
    info = await s.create(
        CreateSandboxRequest.model_validate(
            {
                "environment_id": ENV_ID,
                "definition_hash": HASH,
                "session_id": f"s-{uuid.uuid4().hex[:12]}",
                "idle_ttl": 600,
                "max_lifetime": 1200,
                "service": {"max_concurrent_calls": 2},
            }
        )
    )
    return info.sandbox_id


def call(s, sid):
    return s.call(
        sid,
        CallRequest.model_validate(
            {"payload": {"x": 1}, "timeout_seconds": 20, "runtime": "python"}
        ),
    )


@pytest.mark.asyncio
async def test_a_bomb_in_one_runner_does_not_starve_another_runners_call():
    docker = aiodocker.Docker(url=resolve_docker_host())
    image = sandbox_image_tag(ENV_ID, HASH)
    await docker.images.tag(DEFAULT_ENVIRONMENT_BASE_IMAGE, repo=image.rsplit(":", 1)[0], tag=HASH)
    blocks = [docker_uids.claim_block(), docker_uids.claim_block()]
    assert blocks[1].high < blocks[0].low  # disjoint: two tests never hand out one uid
    pa, pb = (CallUidPool(b.low, b.high) for b in blocks)
    a, b = make(pa), make(pb)
    try:
        a._run_commands["python"] = ("/bin/sh", "-c", BOMB, "sh")
        b._run_commands["python"] = ("/bin/sh", "-c", "cat > /dev/null; echo b-ok", "sh")
        sa, sb = await mk(a), await mk(b)
        bomb = asyncio.ensure_future(call(a, sa))
        await asyncio.sleep(2.0)  # the bomb holds its runner's uid at the nproc limit
        other = await call(b, sb)
        bombed = await bomb
        # The bomb really held its uid at the nproc cap (it stopped forking before 500), so the
        # other runner's call ran under contention, not beside an idle neighbour.
        forked = int(bombed.stdout.split("forked=")[1].split()[0])
        assert 20 <= forked < SERVICE_CALL_NPROC, bombed.stdout
        assert (other.outcome, other.stdout.strip()) == ("completed", "b-ok"), other
    finally:
        for s in (a, b):
            await s.settle()
        for c in await docker.containers.list(
            all=True,
            filters={
                "label": [
                    f"collhive.runner_id={a.runner_id}",
                ]
            },
        ) + await docker.containers.list(
            all=True, filters={"label": [f"collhive.runner_id={b.runner_id}"]}
        ):
            await c.delete(force=True, v=True)
        await a.aclose()
        await b.aclose()
        try:
            await docker.images.delete(image)
        except Exception:
            pass
        await docker.close()
        for bl in blocks:
            bl.release()


def test_every_service_of_a_docker_test_gets_the_tests_own_uid_block_by_default():
    """The autouse fixture (integration/conftest.py) injects the pool: a service built the usual
    way, with no `uid_pool`, draws from this test's block and never from 200000..200999 whole."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()), runtime="runc", max_output_bytes=1, runner_id="test-x"
    )
    assert docker_uids.CURRENT is not None
    assert service.call_uids.free == frozenset(
        range(docker_uids.uid_min(), docker_uids.uid_max() + 1)
    )
