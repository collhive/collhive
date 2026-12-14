"""A service's threads per call on a REAL Docker daemon.

A Python service with Debian's ``chromium`` and the ``playwright`` pip package renders a
JavaScript page it serves from its own temporary directory, through the real build path, the real
``SandboxService`` (the real container body: memory, pids limit) and the real ``call`` route
(``prlimit --nproc`` in the argv, a throwaway uid):

- with 256 threads per call (2048 MiB, 2 concurrent calls) the page is rendered, and the
  container's pids limit is 64 + 2 * 256 = 576;
- with the default 64 a probe that starts 200 threads is stopped below 64 (a browser needs about
  130; Chromium itself fails at that limit in several ways, so it is not the probe).

Skips cleanly when no Docker daemon is reachable or the base image is absent and cannot be
pulled. Every container and image it makes is removed at the end.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import uuid

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_RUNTIME_VERSION,
    SERVICE_SANDBOX_PIDS_BASE,
)
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest
from backend.tests.integration.test_service_call_limits_docker import CONTEXT, LIMITS

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)

PACKAGES = ["chromium"]
PIP_PACKAGES = ["playwright"]
MEMORY_MIB = 2048
BROWSER_THREADS_WARN = 224
CALLS = 2

SOURCE = '''
import os
from collhive import tool

PAGE = (
    "<body><div id=a>empty shell</div>"
    "<script>setTimeout(function(){document.getElementById('a').textContent="
    "'JS RENDERED OK';},100);</script></body>"
)

@tool
def render(context):
    """Render a local page with JavaScript in headless Chromium."""
    import resource
    from playwright.sync_api import sync_playwright
    path = os.path.join(os.environ["TMPDIR"], "page.html")
    with open(path, "w") as handle:
        handle.write(PAGE)
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                executable_path="/usr/bin/chromium",
                headless=True,
                args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
            )
        except Exception as exc:
            return {"launch_error": str(exc)}
        page = browser.new_page()
        page.goto("file://" + path, wait_until="load", timeout=20000)
        page.wait_for_timeout(400)
        text = page.inner_text("body")
        threads = _uid_threads()
        browser.close()
    return {
        "text": text,
        "nproc": list(resource.getrlimit(resource.RLIMIT_NPROC)),
        "threads": threads,
    }


def _uid_threads():
    """Threads of every process of this call's uid (what RLIMIT_NPROC counts)."""
    uid, total = os.getuid(), 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/" + entry + "/status") as handle:
                fields = dict(line.split(":", 1) for line in handle if ":" in line)
            if int(fields["Uid"].split()[0]) == uid:
                total += int(fields["Threads"])
        except (OSError, KeyError, ValueError):
            pass
    return total


@tool
def spawn(context, count: int):
    """Start *count* idle threads; say how many started and the error that stopped it."""
    import resource
    import threading
    # Small stacks: the default 8 MiB ones count against the call's data limit, which would
    # then stop the threads before the thread limit does.
    threading.stack_size(64 * 1024)
    release = threading.Event()
    started, error = 0, ""
    workers = []
    for _ in range(count):
        worker = threading.Thread(target=release.wait, daemon=True)
        try:
            worker.start()
        except RuntimeError as exc:
            error = str(exc)
            break
        workers.append(worker)
        started += 1
    release.set()
    return {
        "started": started,
        "error": error,
        "nproc": list(resource.getrlimit(resource.RLIMIT_NPROC)),
    }
'''


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        docker = handle.client()
        try:
            await docker.images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            try:
                await docker.images.pull(DEFAULT_ENVIRONMENT_BASE_IMAGE)
            except DockerError as exc:
                return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} unavailable: {exc}"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


async def _run(
    runner_id: str, environment_id: str, digest: str, call_nproc: int, tool: str, args: dict
) -> tuple:
    """A sandbox with *call_nproc* threads per call, one real call of *tool*; returns the
    runner's answer and the container's pids limit."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=runner_id,
    )
    sandbox_id = ""
    try:
        info = await service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": environment_id,
                    "definition_hash": digest,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {
                        "max_concurrent_calls": CALLS,
                        "memory_mib": MEMORY_MIB,
                        "call_nproc": call_nproc,
                    },
                }
            )
        )
        sandbox_id = info.sandbox_id
        await service.write_file(sandbox_id, "/work/service.py", SOURCE.encode())
        response = await service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {"tool": tool, "args": args, "context": CONTEXT, "limits": LIMITS},
                    "timeout_seconds": 90,
                    "runtime": "python",
                }
            ),
        )
        await service.settle()
        docker = aiodocker.Docker(url=resolve_docker_host())
        try:
            shown = await (await docker.containers.get(sandbox_id)).show()
        finally:
            await docker.close()
        return response, shown["HostConfig"]["PidsLimit"]
    finally:
        with contextlib.suppress(Exception):
            if sandbox_id:
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.aclose()


async def _scenario() -> dict:
    docker = aiodocker.Docker(url=resolve_docker_host())
    environment_id = str(uuid.uuid4())
    kwargs = {
        "python_enabled": True,
        "node_enabled": False,
        "pip_packages": PIP_PACKAGES,
        "service_runtime_version": SERVICE_RUNTIME_VERSION,
    }
    digest = image_hash(DEFAULT_ENVIRONMENT_BASE_IMAGE, PACKAGES, **kwargs)
    built = await build_image(
        docker,
        BuildImageRequest(
            environment_id=environment_id,
            image_hash=digest,
            base_image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
            packages=PACKAGES,
            **kwargs,
        ),
    )
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]
        runner_id = f"test-{uuid.uuid4().hex[:8]}"
        return {
            256: await _run(runner_id, environment_id, digest, 256, "render", {}),
            # The 64-thread side does not run the browser: a Chromium that cannot start threads
            # fails in several ways (launch error, "Target crashed", a hang to the call timeout),
            # so a deterministic probe pins the limit instead.
            64: await _run(runner_id, environment_id, digest, 64, "spawn", {"count": 200}),
        }
    finally:
        with contextlib.suppress(DockerError):
            await docker.images.delete(built.image, force=True)
        await docker.close()


def test_a_browser_service_needs_more_than_64_threads_and_renders_with_256():
    results = asyncio.run(_scenario())

    wide, wide_pids = results[256]
    assert wide.outcome == "completed", (wide.stdout, wide.stderr)
    document = json.loads(wide.stdout.strip().splitlines()[-1])
    assert document["ok"] is True, document
    assert document["result"]["text"] == "JS RENDERED OK"
    assert document["result"]["nproc"] == [256, 256]
    # The lower bound is the point: a browser that runs needs more than 64 threads, so the
    # default of 64 cannot run one. The ceiling is only an early warning that Chromium is
    # nearing the call limit (measured about 123 in 2026-11; the call limit is 256).
    assert 64 < document["result"]["threads"] <= BROWSER_THREADS_WARN, document
    assert wide_pids == SERVICE_SANDBOX_PIDS_BASE + CALLS * 256 == 576

    narrow, narrow_pids = results[64]
    assert narrow_pids == SERVICE_SANDBOX_PIDS_BASE + CALLS * 64 == 192
    assert narrow.outcome == "completed", (narrow.stdout, narrow.stderr)
    probe = json.loads(narrow.stdout.strip().splitlines()[-1])
    assert probe["ok"] is True, probe
    assert probe["result"]["nproc"] == [64, 64]
    # The limit stops the thread count below the browser's need (about 130), with the
    # operating system's own refusal.
    # 64 limit minus the call's own main thread.
    assert probe["result"]["started"] == 63, probe
    assert "can't start new thread" in probe["result"]["error"], probe
