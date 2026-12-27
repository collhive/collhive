"""Building environment images, inside the sandbox runner.

`build_image` turns a `BuildImageRequest` into a tagged image,
`collhive-env/<environment_id>:<image_hash>`, labelled `collhive.managed`:

1. the base image is inspected, and pulled when it is not on the host;
2. **a base image whose config declares `VOLUME`s is refused** — a sandbox
   created from it would get Docker anonymous volumes on the host's disk,
   outside the read-only root filesystem and the tmpfs mounts the runner
   controls;
3. the Dockerfile (`backend.environments.image.build_dockerfile`) is
   generated in memory and sent to the daemon as a one-file tar context —
   never written to the host filesystem;
4. the built image is inspected (its labels and, again, its volumes);
5. when the tag already named another image (a rebuild of the same hash),
   that now-untagged image is removed unless a container still uses it.

Builds are the only operation with network (the pull and apt): the build's
`RUN` uses the daemon's default build network, while every sandbox is
created with `NetworkMode: none`.

Rule 1c: aiodocker's `images.pull(stream=True)` streams a pull's progress
and raises `DockerStreamError` on an in-band error. The build goes through
`docker_backend.open_build` instead of `images.build(stream=True)` — same
request, same JSON stream parser — because aiodocker never closes a
streamed build's response when its consumer stops, so a timed-out build
kept running on the daemon and tagged the image later.
`open_build` closes the response on any exit, which makes the daemon
cancel the build — the ONLY stop mechanism (verified on a real daemon for
a timeout and a cancellation). This module then undoes any tag the stopped
build still produced (only its own tag). It never removes a container by
an id read from the build log: a build step controls its own output and
could name any container on the host.
pydantic-ai's workspaces have no image concept. What this module adds is
the request-to-Dockerfile mapping, the volume refusal, the bounded log tail
and the overall timeout.

The result is always a `BuildImageResponse`: a failed build is an
`outcome: "failed"` answer with the error and the log tail, never an HTTP
error, so the caller can record it as the job's outcome.
"""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import tarfile
from collections import deque
from collections.abc import Mapping
from typing import Any

from backend.constants import (
    ENVIRONMENT_BUILD_ABORT_CLEANUP_SECONDS,
    ENVIRONMENT_BUILD_FILES_FETCH_IMAGE,
    ENVIRONMENT_BUILD_LOG_TAIL_BYTES,
    ENVIRONMENT_BUILD_NETWORK_MODE,
    ENVIRONMENT_BUILD_TIMEOUT_SECONDS,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_FILES_STAGE,
    ENVIRONMENT_LABEL_IMAGE_HASH,
    ENVIRONMENT_LABEL_MANAGED,
)
from backend.environments.image import (
    build_context_files,
    build_dockerfile,
    helper_context_files,
    helper_context_modes,
    image_tag,
    service_context_files,
)
from backend.environments.install_output import (
    InstalledCollector,
    InstalledPackages,
    describe_install_failure,
)
from backend.sandbox_runner.docker_backend import DockerError, open_build
from backend.sandbox_runner.schemas import BuildImageRequest, BuildImageResponse

logger = logging.getLogger(__name__)

_DOCKERFILE = "Dockerfile"


class _Refused(Exception):
    """The build is refused for a reason of the definition (not Docker)."""


async def _abort_cleanup(docker: Any, tag: str, previous: Mapping[str, Any] | None) -> None:
    """After a stopped build (the closed response already cancelled it on
    the daemon): undo any tag the build still produced, putting the
    previous image of the tag back. Touches only this build's own tag —
    never a container, and never anything named in the build's log.
    Bounded; never raises."""
    try:
        async with asyncio.timeout(ENVIRONMENT_BUILD_ABORT_CLEANUP_SECONDS):
            now = await _inspect(docker, tag)
            previous_id = previous.get("Id") if previous is not None else None
            if now is not None and now.get("Id") != previous_id:
                repository, _, version = tag.rpartition(":")
                if previous_id:
                    await docker.images.tag(previous_id, repository, tag=version)
                await _remove_untagged(docker, str(now["Id"]))
                logger.info("removed the image the stopped build tagged %s", tag)
    except Exception:  # noqa: BLE001 - the cleanup is best effort; the prune is the backstop
        logger.warning("cleanup after the stopped build of %s failed", tag, exc_info=True)


async def _remove_files_stage(docker: Any, token: str) -> None:
    """Remove the fetch stage's image of THIS build: the build leaves it on the
    daemon, untagged, holding the downloads. Found by the label the stage's last step carries
    (the build's own random token), only among untagged images; never by an id from the build
    log. Best effort and bounded; never raises."""
    try:
        async with asyncio.timeout(ENVIRONMENT_BUILD_ABORT_CLEANUP_SECONDS):
            stages = await docker.images.list(
                filters={
                    "label": [f"{ENVIRONMENT_LABEL_FILES_STAGE}={token}"],
                    "dangling": ["true"],
                }
            )
            # The newest first: removing the last image of the stage removes its untagged
            # parents with it (a parent removed first is refused for its child).
            for image in sorted(stages, key=lambda i: i.get("Created", 0), reverse=True):
                try:
                    await docker.images.delete(image["Id"])
                except DockerError as exc:
                    if exc.status not in (404, 409):
                        logger.warning("could not remove the files stage image: %s", exc)
    except Exception:  # noqa: BLE001 - the cleanup is best effort
        logger.warning("cleanup of the files stage image failed", exc_info=True)


class LogTail:
    """The last *limit* bytes of a log, kept while it streams in."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self.truncated = False

    def add(self, text: str) -> None:
        if not text:
            return
        data = text.encode("utf-8", "replace")
        self._chunks.append(data)
        self._size += len(data)
        while self._size > self._limit and self._chunks:
            excess = self._size - self._limit
            head = self._chunks[0]
            self.truncated = True
            if len(head) <= excess:
                self._chunks.popleft()
                self._size -= len(head)
            else:
                self._chunks[0] = head[excess:]
                self._size -= excess

    def add_progress(self, chunk: Mapping[str, Any]) -> None:
        """One JSON progress line of a pull or a build."""
        if "stream" in chunk:
            self.add(str(chunk["stream"]))
        elif "status" in chunk:
            # Pull progress: one line per layer status, without the
            # byte-by-byte "Downloading" bars.
            if chunk.get("progressDetail"):
                return
            ident = chunk.get("id")
            self.add(f"{ident}: {chunk['status']}\n" if ident else f"{chunk['status']}\n")

    def text(self) -> str:
        # A cut can land inside a multi-byte character: drop the fragment.
        return b"".join(self._chunks).decode("utf-8", "ignore")


def _context(
    dockerfile: str,
    files: Mapping[str, bytes] | None = None,
    modes: Mapping[str, int] | None = None,
) -> io.BytesIO:
    """A tar archive holding the Dockerfile (and, for a service image, the
    runtime shim *files*, keyed by their path in the context) — built in memory.
    *modes* sets the tar mode of an entry (default 0644); a key ending in ``/`` is a
    folder entry (the helper files' folders, so ``COPY`` places them 0755 root-owned)."""
    buffer = io.BytesIO()
    modes = modes or {}
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in sorted(k for k in modes if k.endswith("/")):
            folder = tarfile.TarInfo(name.rstrip("/"))
            folder.type = tarfile.DIRTYPE
            folder.mode = modes[name]
            archive.addfile(folder)
        for name, data in {_DOCKERFILE: dockerfile.encode(), **(files or {})}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = modes.get(name, 0o644)
            archive.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def _volumes(image: Mapping[str, Any]) -> list[str]:
    config = image.get("Config") or {}
    return sorted((config.get("Volumes") or {}).keys())


def _labels(image: Mapping[str, Any]) -> Mapping[str, str]:
    return (image.get("Config") or {}).get("Labels") or {}


async def _inspect(docker: Any, ref: str) -> Mapping[str, Any] | None:
    try:
        return await docker.images.inspect(ref)
    except DockerError as exc:
        if exc.status == 404:
            return None
        raise


async def _base_image(docker: Any, ref: str, log: LogTail) -> Mapping[str, Any]:
    image = await _inspect(docker, ref)
    if image is not None:
        log.add(f"Using base image {ref} (already on the host)\n")
        return image
    log.add(f"Pulling base image {ref}\n")
    async for chunk in docker.images.pull(ref, stream=True):
        log.add_progress(chunk)
    image = await _inspect(docker, ref)
    if image is None:
        raise DockerError(404, f"the base image {ref} is missing after its pull")
    return image


def _volume_refusal(ref: str, volumes: list[str]) -> str:
    return (
        f"The base image {ref} declares VOLUME {', '.join(volumes)}: refused. A sandbox from it "
        "would get Docker anonymous volumes on the host's disk. Choose a base image without "
        "VOLUME instructions."
    )


async def _remove_untagged(docker: Any, image_id: str, superseded: set[str] | None = None) -> None:
    """Remove the image a rebuild untagged, unless a container still uses it
    — then record its id in *superseded*, so the prune removes it once no
    container uses it (it is dangling: no `collhive-env/*` tag reaches it)."""
    try:
        await docker.images.delete(image_id)
    except DockerError as exc:
        if exc.status == 409 and superseded is not None:
            superseded.add(image_id)
        elif exc.status not in (404, 409):
            logger.warning("could not remove the previous image %s: %s", image_id[:19], exc)
        return
    logger.info("removed the previous image %s (rebuilt under the same tag)", image_id[:19])


async def _build(
    docker: Any,
    request: BuildImageRequest,
    tag: str,
    log: LogTail,
    superseded: set[str] | None,
    collector: InstalledCollector | None = None,
    token: str | None = None,
) -> str:
    """Build and tag the image; returns its id, or raises `_Refused` /
    `DockerError`. *collector* reads the installed versions the
    Dockerfile's last step prints under *token*."""
    base = await _base_image(docker, request.base_image, log)
    volumes = _volumes(base)
    if volumes:
        raise _Refused(_volume_refusal(request.base_image, volumes))
    previous = await _inspect(docker, tag)
    labels = {
        ENVIRONMENT_LABEL_MANAGED: "true",
        ENVIRONMENT_LABEL_ENVIRONMENT_ID: request.environment_id,
        ENVIRONMENT_LABEL_IMAGE_HASH: request.image_hash,
    }
    files = [f.model_dump() for f in request.files]
    helpers = [h.model_dump() for h in request.helpers]
    if files:
        # The first stage's image: pulled like the base image, since the build
        # itself never pulls (`open_build` sends pull=False).
        await _base_image(docker, ENVIRONMENT_BUILD_FILES_FETCH_IMAGE, log)
    dockerfile = build_dockerfile(
        request.base_image,
        request.packages,
        python_enabled=request.python_enabled,
        node_enabled=request.node_enabled,
        pip_packages=request.pip_packages,
        npm_packages=request.npm_packages,
        allow_install_scripts=request.allow_install_scripts,
        listing_token=token,
        service=request.service_runtime_version is not None,
        mcp_program=request.mcp_program,
        files=files,
        helpers=helpers,
    )
    shim_files = (
        service_context_files(
            python_enabled=request.python_enabled,
            node_enabled=request.node_enabled,
            stdio_mcp=request.mcp_program is not None,
        )
        if request.service_runtime_version is not None
        else None
    )
    context_files = {
        **(shim_files or {}),
        **build_context_files(files, token or ""),
        **helper_context_files(helpers),
    }
    context = _context(dockerfile, context_files, helper_context_modes(helpers)).getvalue()
    try:
        async with open_build(
            docker,
            context=context,
            tag=tag,
            labels=labels,
            network_mode=ENVIRONMENT_BUILD_NETWORK_MODE,
        ) as progress:
            async for chunk in progress:
                log.add_progress(chunk)
                if collector is not None and "stream" in chunk:
                    collector.feed(str(chunk["stream"]))
    except asyncio.CancelledError:
        # A timeout (asyncio.timeout cancels) or the caller went away. The
        # response is closed by now (open_build), which makes the daemon
        # cancel the build; the tag undo runs even if this task is cancelled
        # again meanwhile.
        await asyncio.shield(_abort_cleanup(docker, tag, previous))
        raise
    built = await _inspect(docker, tag)
    if built is None:
        raise DockerError(500, f"the build finished but {tag} is missing")
    if _labels(built).get(ENVIRONMENT_LABEL_MANAGED) != "true":
        raise DockerError(500, f"the built image {tag} is not labelled")
    volumes = _volumes(built)
    if volumes:
        await _remove_untagged(docker, tag)
        raise _Refused(_volume_refusal(request.base_image, volumes))
    image_id = str(built.get("Id") or "")
    if previous is not None and previous.get("Id") and previous.get("Id") != image_id:
        await _remove_untagged(docker, str(previous["Id"]), superseded)
    return image_id


async def build_image(
    docker: Any,
    request: BuildImageRequest,
    *,
    timeout: float = ENVIRONMENT_BUILD_TIMEOUT_SECONDS,
    log_limit: int = ENVIRONMENT_BUILD_LOG_TAIL_BYTES,
    superseded: set[str] | None = None,
) -> BuildImageResponse:
    """Build the request's image, bounded by *timeout* seconds overall. The
    id of a previous image a sandbox still holds is added to *superseded*
    (the runner's record of images its prune may remove once unused)."""
    tag = image_tag(request.environment_id, request.image_hash)
    log = LogTail(log_limit)
    installs = request.python_enabled or request.node_enabled
    # A random token per build: the listing step prints it, and only that
    # step knows it (an install script that ran before cannot forge a line).
    # The pinned files' fetch stage prints its lines under it too.
    token = secrets.token_hex(16) if installs or request.files else None
    collector = InstalledCollector(token) if token else None

    def failed(error: str) -> BuildImageResponse:
        # A pinned file's failure is named by its entry ("files[2]: ..."), a
        # pip / npm failure by its package; the Docker error stays
        # in the log.
        detail = (collector.files_error if collector is not None else None) or (
            describe_install_failure(
                log.text(), allow_install_scripts=request.allow_install_scripts
            )
            if installs
            else None
        )
        if request.files and '"/bin/sh"' in error and "no such file" in error.lower():
            # The guard before the files runs in the base image's own shell.
            detail = "The base image has no /bin/sh, which build-time files need."
        log.add(f"ERROR: {error}\n")
        logger.info("image build of %s failed: %s", tag, detail or error)
        return BuildImageResponse(
            outcome="failed", image=tag, log_tail=log.text(), error=detail or error
        )

    try:
        async with asyncio.timeout(timeout):
            image_id = await _build(docker, request, tag, log, superseded, collector, token)
    except TimeoutError:
        return failed(f"The build took longer than {timeout:.0f}s and was stopped.")
    except _Refused as exc:
        return failed(str(exc))
    except DockerError as exc:
        return failed(f"Docker: {str(exc.message).strip()}")
    finally:
        if token and request.files:
            await asyncio.shield(_remove_files_stage(docker, token))
    logger.info("built image %s (%s)", tag, image_id[:19])
    installed = collector.result() if collector is not None else InstalledPackages()
    return BuildImageResponse(
        outcome="succeeded",
        image=tag,
        image_id=image_id,
        log_tail=log.text(),
        installed=installed.to_json() if installed else {},
    )
