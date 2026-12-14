"""Pinned build-time files against a REAL Docker daemon.

Nothing faked: the real runner build (`backend.sandbox_runner.images.build_image`) on a real
daemon fetches small public release assets over https, with their SHA-256 pinned: a single
binary and two archives (a ``.tar.gz`` and a ``.zip``, unpacked). The image that comes out is
inspected from inside a container: modes, owner, no set-id file, and nothing of the fetch
(no script, no list, no Python, no download tool, no extra layer naming them). A wrong
SHA-256 fails the build with a clear message and tags nothing, and no dangling stage image
is left behind.

Skips cleanly - the whole module, one reason - when no Docker daemon is reachable, the base
image is absent and cannot be pulled, or the internet (github.com) cannot be reached.
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_BUILD_FILES_FETCH_IMAGE,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_FILES_STAGE,
)
from backend.environments.image import image_hash, image_tag
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.schemas import BuildImageRequest

RELEASES = "https://github.com"
JQ = {
    "url": f"{RELEASES}/jqlang/jq/releases/download/jq-1.7.1/jq-linux-amd64",
    "sha256": "5942c9b0934e510ee61eb3e30273f1b3fe2590df93933a93d7c58b81d19c8ff5",
    "path": "/opt/tools/jq",
    "unpack": False,
}
RG_TAR = {
    "url": f"{RELEASES}/BurntSushi/ripgrep/releases/download/14.1.1/"
    "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz",
    "sha256": "4cf9f2741e6c465ffdb7c26f38056a59e2a2544b51f7cc128ef28337eeae4d8e",
    "path": "/opt/ripgrep",
    "unpack": True,
}
RG_ZIP = {
    "url": f"{RELEASES}/BurntSushi/ripgrep/releases/download/14.1.1/"
    "ripgrep-14.1.1-x86_64-pc-windows-msvc.zip",
    "sha256": "d0f534024c42afd6cb4d38907c25cd2b249b79bbe6cc1dbee8e3e37c2b6e25a1",
    "path": "/usr/local/share/rg-windows",
    "unpack": True,
}
LOOPTOOLS_SHA = "ff1ca3b3fff73094379da8b1fa2c1acbc9d88d26b7dfc73bb9de5941a6b50108"
# a real extension from extensions.blender.org: LZMA members (zip method 14), a colon in its path
LOOPTOOLS = {
    "url": "https://extensions.blender.org/download/sha256:"
    + LOOPTOOLS_SHA
    + "/add-on-looptools-v4.7.7.zip",
    "sha256": LOOPTOOLS_SHA,
    "path": "/opt/ripgrep/extensions/looptools",
    "unpack": True,
}
BASE = DEFAULT_ENVIRONMENT_BASE_IMAGE


async def _prepare() -> str | None:
    try:
        socket.create_connection(("github.com", 443), timeout=5).close()
    except OSError as exc:
        return f"github.com is unreachable ({exc})"
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        docker = handle.client()
        try:
            await docker.images.inspect(BASE)
        except DockerError:
            try:
                await docker.images.pull(BASE)
            except DockerError as exc:
                return f"base image {BASE} unavailable: {exc}"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


@pytest_asyncio.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


# The token `_local_build` gives its builds; the fixture removes the fetch-stage images it labels.
LOCAL_BUILD_TOKEN = uuid.uuid4().hex  # per run: concurrent runs never clean each other up


async def _remove_stage_images(docker, token: str) -> None:
    """The untagged images of a fetch stage carry the build's token as a label: remove them by
    it, newest first (the last image takes its untagged parents along)."""
    listed = await docker.images.list(
        all=True, filters={"label": [f"{ENVIRONMENT_LABEL_FILES_STAGE}={token}"]}
    )
    for image in sorted(listed, key=lambda i: i.get("Created", 0), reverse=True):
        try:
            await docker.images.delete(image["Id"])
        except DockerError:
            pass


@pytest_asyncio.fixture
async def environment(docker) -> AsyncIterator[str]:
    """An environment id whose images (`collhive-env/<id>:*`) are removed at the end."""
    env_id = str(uuid.uuid4())
    try:
        yield env_id
    finally:
        await _remove_stage_images(docker, LOCAL_BUILD_TOKEN)
        listed = await docker.images.list(
            filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={env_id}"]}
        )
        for image in listed:
            try:
                await docker.images.delete(image["Id"], force=True)
            except DockerError:
                pass


def _request(env_id: str, files: list[dict]) -> BuildImageRequest:
    return BuildImageRequest(
        environment_id=env_id,
        image_hash=image_hash(BASE, [], files=files),
        base_image=BASE,
        packages=[],
        files=files,
    )


async def _run(docker: aiodocker.Docker, image: str, *cmd: str) -> str:
    container = await docker.containers.create(
        config={
            "Image": image,
            "Cmd": list(cmd),
            "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True},
            "Labels": {"collhive.test": "1015"},
        }
    )
    try:
        await container.start()
        await container.wait(timeout=60)
        logs = await container.log(stdout=True, stderr=True)
        return "".join(logs)
    finally:
        await container.delete(force=True)


async def _stage_images(docker: aiodocker.Docker) -> set[str]:
    """Every image (intermediate ones too) carrying the fetch stage's label, whoever built it."""
    listed = await docker.images.list(all=True, filters={"label": [ENVIRONMENT_LABEL_FILES_STAGE]})
    return {i["Id"] for i in listed}


@pytest.mark.asyncio
async def test_a_build_with_files_places_them_with_the_right_modes_and_nothing_else(
    docker, environment
):
    files = [JQ, RG_TAR, RG_ZIP]
    request = _request(environment, files)
    before = await _stage_images(docker)
    result = await build_image(docker, request)
    assert result.outcome == "succeeded", (result.error, result.log_tail)

    # each file's size, from the stage's own lines; the log names every file
    sizes = dict(map(tuple, result.installed["files"]))
    assert sizes == {0: 2_319_424, 1: 2_566_310, 2: 2_058_893}
    for index, name in enumerate(
        ("jq-linux-amd64", "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz")
    ):
        assert f"files[{index}]: {name} from github.com" in result.log_tail
    assert "sha256 verified" in result.log_tail

    tag = image_tag(environment, request.image_hash)
    # modes, owner and kind of everything the files put in the image
    listing = await _run(
        docker,
        tag,
        "find",
        "/opt/tools",
        "/opt/ripgrep",
        "/usr/local/share/rg-windows",
        "-printf",
        "%m %U:%G %y %p\n",
    )
    rows = [line.split(" ", 3) for line in listing.strip().splitlines()]
    by_path = {path: (mode, owner, kind) for mode, owner, kind, path in rows}
    assert by_path["/opt/tools/jq"] == ("644", "0:0", "f")  # a single file: 0644, root
    rg = "/opt/ripgrep/ripgrep-14.1.1-x86_64-unknown-linux-musl"
    assert by_path[f"{rg}/rg"] == ("755", "0:0", "f")  # the archive's executable keeps 0755
    assert by_path[f"{rg}/README.md"] == ("644", "0:0", "f")
    assert by_path[f"{rg}/doc/rg.1"] == ("644", "0:0", "f")
    assert by_path[rg] == ("755", "0:0", "d")
    assert by_path["/opt/ripgrep"] == ("755", "0:0", "d")
    assert by_path["/opt/tools"] == ("755", "0:0", "d")
    zip_root = "/usr/local/share/rg-windows/ripgrep-14.1.1-x86_64-pc-windows-msvc"
    assert by_path[f"{zip_root}/rg.exe"] == ("644", "0:0", "f")  # a zip without unix bits
    assert by_path["/usr/local/share/rg-windows"] == ("755", "0:0", "d")
    # every file and folder is root-owned; nothing carries a set-id or sticky bit
    assert {owner for _, owner, _ in by_path.values()} == {"0:0"}
    assert all(len(mode) == 3 for mode, _, _ in by_path.values())

    # nothing of the fetch is in the final image: no script, list, scratch or output folder,
    # no Python, no download tool
    leftovers = await _run(
        docker,
        tag,
        "sh",
        "-c",
        "ls -d /out /collhive-files /tmp/collhive-* 2>&1; "
        "find / -xdev \\( -name fetch.py -o -name files.json \\) 2>/dev/null; "
        "for t in python3 python curl wget; do command -v $t; done; true",
    )
    assert "No such file" in leftovers
    assert "fetch.py" not in leftovers and "files.json" not in leftovers
    assert "/bin/" not in leftovers.replace("/usr/bin/ls", "")
    # the image's own history never names the stage
    history = await docker.images.history(tag)
    created_by = " ".join(layer.get("CreatedBy", "") for layer in history)
    for word in ("fetch.py", "files.json", "collhive-files", "python3", "urllib"):
        assert word not in created_by
    assert ENVIRONMENT_BUILD_FILES_FETCH_IMAGE.split("@")[0] not in created_by
    # the image is the base plus the guard's and the one COPY layer, nothing more
    copies = [layer for layer in history if "COPY" in layer.get("CreatedBy", "")]
    assert len(copies) == 3  # one COPY per top-level entry

    # the build left no image of the fetch stage (the one holding the downloads) behind
    assert await _stage_images(docker) - before == set()


@pytest.mark.asyncio
async def test_a_wrong_sha256_fails_the_build_with_the_specs_message(docker, environment):
    wrong = "0" * 64
    files = [JQ, {**RG_TAR, "sha256": wrong}]
    request = _request(environment, files)
    before = await _stage_images(docker)
    result = await build_image(docker, request)

    assert result.outcome == "failed"
    assert result.error == (
        f"files[1]: the download's sha256 is {RG_TAR['sha256']}, expected {wrong}"
    )
    assert "returned a non-zero code" in result.log_tail
    with pytest.raises(DockerError) as missing:
        await docker.images.inspect(image_tag(environment, request.image_hash))
    assert missing.value.status == 404  # nothing was tagged
    assert await _stage_images(docker) - before == set()


@pytest.mark.asyncio
async def test_an_address_that_does_not_exist_fails_by_name(docker, environment):
    gone = {**JQ, "url": f"{RELEASES}/jqlang/jq/releases/download/jq-0.0.0/nothing-here"}
    result = await build_image(docker, _request(environment, [gone]))
    assert result.outcome == "failed"
    assert result.error == "files[0]: the download failed: HTTP 404 (Not Found)"


@pytest.mark.asyncio
async def test_a_stripped_release_with_an_lzma_extension_unpacked_inside_it(docker, environment):
    release = {**RG_TAR, "strip_components": 1}
    files = [release, LOOPTOOLS]
    request = _request(environment, files)
    result = await build_image(docker, request)
    assert result.outcome == "succeeded", (result.error, result.log_tail)
    assert dict(map(tuple, result.installed["files"]))[1] == 30_534
    tag = image_tag(environment, request.image_hash)
    listing = await _run(
        docker, tag, "find", "/opt/ripgrep", "-maxdepth", "3", "-printf", "%m %U:%G %y %p\n"
    )
    by_path = {p: (m, o, k) for m, o, k, p in (ln.split(" ", 3) for ln in listing.splitlines())}
    # the release's own top folder is gone (strip 1): the program is directly under /opt/ripgrep
    assert by_path["/opt/ripgrep/rg"] == ("755", "0:0", "f")
    assert "/opt/ripgrep/ripgrep-14.1.1-x86_64-unknown-linux-musl" not in by_path
    # the extension (LZMA zip, a colon in the address) sits inside it
    ext = "/opt/ripgrep/extensions/looptools"
    assert by_path[f"{ext}/blender_manifest.toml"] == ("644", "0:0", "f")
    assert by_path[f"{ext}/__init__.py"] == ("644", "0:0", "f")
    assert by_path[ext] == ("755", "0:0", "d")
    assert by_path["/opt/ripgrep/doc"] == ("755", "0:0", "d")  # the release's own files are intact


@pytest.mark.asyncio
async def test_a_file_never_merges_into_a_path_that_exists_already(docker, environment):
    release = {**RG_TAR, "strip_components": 1}
    # the release has its own /opt/ripgrep/doc: an extension at that path would merge into it
    clash = {**LOOPTOOLS, "path": "/opt/ripgrep/doc"}
    result = await build_image(docker, _request(environment, [release, clash]))
    assert result.outcome == "failed"
    assert result.error == (
        "files[1]: /opt/ripgrep/doc already exists in the image "
        "(a file never replaces or merges into what is there)"
    )
    # and the base image's own path: refused too, for the first file as for any
    taken = {**JQ, "path": "/usr/local/share/man"}
    result = await build_image(docker, _request(environment, [taken]))
    assert result.outcome == "failed"
    assert result.error.startswith("files[0]: /usr/local/share/man already exists")


@pytest.mark.asyncio
async def test_a_path_with_underscores_builds(docker, environment):
    path = "/opt/ripgrep/5.2/extensions/system/extra_curve_objectes"
    files = [{**RG_TAR, "strip_components": 1}, {**LOOPTOOLS, "path": path}]
    request = _request(environment, files)
    result = await build_image(docker, request)
    assert result.outcome == "succeeded", (result.error, result.log_tail)
    listing = await _run(
        docker, image_tag(environment, request.image_hash), "ls", f"{path}/blender_manifest.toml"
    )
    assert listing.strip() == f"{path}/blender_manifest.toml"


# --- links across entries --------------------------------------

HARNESS = """
import hashlib, shutil, sys
sys.path.insert(0, "/collhive-files")
import fetch

SOURCES = "/collhive-files/src"
_order = iter(range(100))


def local_download(url, dest, label, limits, total_so_far, rules):
    # the one seam of this probe: the bytes come from the build context, not the internet
    name = url.rsplit("/", 1)[-1]
    shutil.copy(f"{SOURCES}/{name}", dest)
    data = open(dest, "rb").read()
    return hashlib.sha256(data).hexdigest(), len(data)


fetch._download = local_download
sys.exit(fetch.run(sys.argv[1], sys.argv[2]))
"""


def _tar_bytes(members: list[tuple]) -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        for kind, name, payload in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(payload)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(payload))
            else:
                info.type = tarfile.SYMTYPE
                info.linkname = payload
                tf.addfile(info)
    return buffer.getvalue()


async def _local_build(docker, env_id: str, sources: list[tuple[str, bytes, dict]], base: str):
    """The REAL generated Dockerfile and build-context files, built by the real classic-builder
    path (`open_build`), with only the stage's download swapped for files from the context."""
    import hashlib

    from backend.constants import ENVIRONMENT_BUILD_NETWORK_MODE
    from backend.environments.image import build_context_files, build_dockerfile
    from backend.sandbox_runner.docker_backend import open_build
    from backend.sandbox_runner.images import _context

    files = []
    for name, data, over in sources:
        files.append(
            {
                "url": f"https://example.com/{name}",
                "sha256": hashlib.sha256(data).hexdigest(),
                "path": over["path"],
                "unpack": over.get("unpack", False),
            }
        )
    token = LOCAL_BUILD_TOKEN
    dockerfile = build_dockerfile(base, [], python_enabled=True, files=files, listing_token=token)
    lines = []
    for line in dockerfile.splitlines():
        if line.startswith('RUN ["python3", "-I", "/collhive-files/fetch.py"'):
            line = line.replace("/collhive-files/fetch.py", "/collhive-files/harness.py")
            lines.append('COPY ["collhive-files/harness.py", "/collhive-files/"]')
            lines.append('COPY ["collhive-files/src/", "/collhive-files/src/"]')
        lines.append(line)
    context = {
        **build_context_files(files, token),
        "collhive-files/harness.py": HARNESS.encode(),
        **{f"collhive-files/src/{name}": data for name, data, _ in sources},
    }
    tag = f"collhive-env/{env_id}:{'f' * 64}"
    log = []
    error = None
    try:
        async with open_build(
            docker,
            context=_context("\n".join(lines) + "\n", context).getvalue(),
            tag=tag,
            labels={"collhive.managed": "true", ENVIRONMENT_LABEL_ENVIRONMENT_ID: env_id},
            network_mode=ENVIRONMENT_BUILD_NETWORK_MODE,
        ) as progress:
            async for chunk in progress:
                log.append(str(chunk.get("stream", "")))
    except Exception as exc:  # noqa: BLE001 - the daemon's refusal is what is asserted
        error = str(exc)
    return tag, "".join(log), error


@pytest.mark.asyncio
async def test_links_across_entries_cannot_reach_out_and_nothing_runs_at_build_time(
    docker, environment
):
    """Entry 0 holds a link that dangles on its own (`d -> m/x/x/../../..`), entry 1 (inside
    entry 0's folder) holds `x -> .`: together `/opt/a/d` leads to `/`. Entries 2 and 3 then
    write through it, to a path outside the roots and a `.pth` file that the next build step
    that starts Python would run as root. The build must be refused, and nothing may be written."""
    a = _tar_bytes([("file", "readme", b"hi\n"), ("sym", "d", "m/x/x/../../..")])
    b = _tar_bytes([("file", "f", b"x\n"), ("sym", "x", ".")])
    c = b"escaped outside the allowed roots\n"
    d = b"import os; open('/BUILD_TIME_CODE_RAN','w').write(str(os.getuid()))\n"
    sources = [
        ("A.tar", a, {"path": "/opt/a", "unpack": True}),
        ("B.tar", b, {"path": "/opt/a/m", "unpack": True}),
        ("C", c, {"path": "/opt/a/d/etc/collhive-escaped"}),
        (
            "D",
            d,
            {"path": "/opt/a/d/usr/local/lib/python3.13/site-packages/zz-evil.pth"},
        ),
    ]
    tag, log, error = await _local_build(docker, environment, sources, "python:3.13-slim")
    assert error is not None, "the build was accepted"
    assert "files[2]" in log and "symbolic link" in log, log[-800:]
    with pytest.raises(DockerError):
        await docker.images.inspect(tag)  # nothing was tagged
    # and nothing ran: no image exists that holds the marker
    assert "BUILD_TIME_CODE_RAN" not in log.replace("BUILD_TIME_CODE_RAN','w'", "")


@pytest.mark.asyncio
async def test_existing_parent_folders_keep_their_mode_and_owner(docker, environment):
    """A base whose /opt is 0711 owned 1000:1000 and whose /usr/local/share is 2775 root:staff: the
    copies must leave both exactly so (one COPY of a whole tree onto / rewrote them to 755 root)."""
    import io
    import tarfile

    base = f"collhive-test-parents:{uuid.uuid4().hex[:12]}"
    dockerfile = (
        f"FROM {BASE}\n"
        "RUN chown 1000:1000 /opt && chmod 0711 /opt "
        "&& chown root:staff /usr/local/share && chmod 2775 /usr/local/share\n"
    ).encode()
    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode="w") as archive:
        info = tarfile.TarInfo("Dockerfile")
        info.size = len(dockerfile)
        archive.addfile(info, io.BytesIO(dockerfile))
    context.seek(0)
    await docker.images.build(fileobj=context, encoding="identity", tag=base)
    try:
        probe = ("stat", "-c", "%a %U:%G %n", "/opt", "/usr/local/share")
        before = await _run(docker, base, *probe)
        assert before.splitlines()[0].startswith("711 ") or "711" in before
        request = BuildImageRequest(
            environment_id=environment,
            image_hash=image_hash(base, [], files=[JQ, RG_ZIP]),
            base_image=base,
            packages=[],
            files=[JQ, RG_ZIP],  # one under /opt, one under /usr/local/share
        )
        result = await build_image(docker, request)
        assert result.outcome == "succeeded", (result.error, result.log_tail)
        assert await _run(docker, image_tag(environment, request.image_hash), *probe) == before
    finally:
        try:
            await docker.images.delete(base, force=True)
        except DockerError:
            pass
