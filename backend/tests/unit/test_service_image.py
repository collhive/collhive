"""A service's image hash and Dockerfile (``backend/environments/image.py``) - and the pin that an
environment's own
hash and image did not move when the file was generalised. Pure."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.constants import SERVICE_RUNTIME_VERSION
from backend.db.models.services import Service
from backend.environments.image import (
    SERVICE_PREREQUISITES,
    apt_packages,
    build_dockerfile,
    definition_image_hash,
    image_hash,
    listing_runs,
    service_context_files,
)
from backend.sandbox_runner.schemas import BuildImageRequest

BASE = "debian:trixie-slim"


# --- the environment image did not change -------------------------------------------------

#: Hashes computed by the code BEFORE services existed (the parent commit's
#: ``image.py``); every existing environment's image is identified by them.
_ENVIRONMENT_HASHES = [
    (BASE, ["jq", "curl"], {}, "9234dbed5aed4086e36e4ca18fc66c88028832873bb1b38d393875a29bebb25b"),
    (BASE, [], {}, "169222910f5df0cd876e28d4b9cd1ccbc98c5618d3efc0f299f1056bbeb85811"),
    (
        BASE,
        ["jq"],
        {"python_enabled": True, "pip_packages": ["pandas==2.2.3", "requests"]},
        "2bba46e2a851a4f210b168a4fb6dc7c3d880fb3f8eb6f5995449ed02477614c0",
    ),
    (
        "debian:bookworm-slim",
        ["git"],
        {"node_enabled": True, "npm_packages": ["lodash@4.17.21"], "allow_install_scripts": True},
        "b7064e2790c9d647fc850cc3b223401b9a96b380d05f10466b38030b500ee4a7",
    ),
    (
        BASE,
        ["jq"],
        {
            "python_enabled": True,
            "node_enabled": True,
            "pip_packages": ["a"],
            "npm_packages": ["b"],
        },
        "f8ee403b49c74938679b12344fa645a63ff440c339c2001940cd82905db85a7c",
    ),
]


@pytest.mark.parametrize(("base", "packages", "kwargs", "expected"), _ENVIRONMENT_HASHES)
def test_an_existing_environment_definition_keeps_its_hash(base, packages, kwargs, expected):
    assert image_hash(base, packages, **kwargs) == expected


def test_an_environment_row_hashes_as_before_through_the_definition_reader():
    """``definition_image_hash`` reads ``service_runtime_version`` with a
    default: an environment row (which has none) is hashed as it always was."""
    row = SimpleNamespace(
        base_image=BASE,
        packages=["jq"],
        python_enabled=True,
        node_enabled=False,
        pip_packages=["pandas==2.2.3", "requests"],
        npm_packages=[],
        allow_install_scripts=False,
    )
    assert definition_image_hash(row) == _ENVIRONMENT_HASHES[2][3]


def test_an_existing_environment_dockerfile_is_unchanged():
    assert build_dockerfile(BASE, ["jq"], python_enabled=True, pip_packages=["pandas==2.2.3"]) == (
        "FROM debian:trixie-slim\n"
        "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "--no-install-recommends -- jq python3 python3-venv && rm -rf /var/lib/apt/lists/*\n"
        'RUN ["python3", "-m", "venv", "/opt/collhive/python"]\n'
        'RUN ["/opt/collhive/python/bin/pip", "install", "--no-cache-dir", '
        '"--disable-pip-version-check", "--only-binary", ":all:", "--", "pandas==2.2.3"]\n'
        'RUN ["chmod", "-R", "a+rX,go-w", "/opt/collhive"]\n'
        "ENV PATH=/opt/collhive/python/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:"
        "/sbin:/bin\n"
    )


# --- a service image -----------------------------------------------------------------------


def _service(**overrides) -> Service:
    values = {
        "runtime": "python",
        "base_image": BASE,
        "packages": [],
        "pip_packages": [],
        "npm_packages": [],
        "allow_install_scripts": False,
    }
    values.update(overrides)
    return Service(**values)


def test_a_service_reads_as_an_image_definition_with_its_runtime_as_the_one_box():
    python, node = _service(runtime="python"), _service(runtime="node")
    assert (python.python_enabled, python.node_enabled) == (True, False)
    assert (node.python_enabled, node.node_enabled) == (False, True)
    assert python.service_runtime_version == SERVICE_RUNTIME_VERSION


def test_a_service_hash_covers_the_runtime_version_and_never_the_source():
    base = definition_image_hash(_service())
    assert base == definition_image_hash(_service(source="print('hi')"))
    # The shim's version joins the hash: the same definition without it differs.
    assert base != image_hash(BASE, [], python_enabled=True)
    assert base == image_hash(
        BASE, [], python_enabled=True, service_runtime_version=SERVICE_RUNTIME_VERSION
    )
    assert base != image_hash(
        BASE, [], python_enabled=True, service_runtime_version=SERVICE_RUNTIME_VERSION + 1
    )
    # Every image field moves it, the runtime included.
    assert base != definition_image_hash(_service(runtime="node"))
    assert base != definition_image_hash(_service(packages=["jq"]))
    assert base != definition_image_hash(_service(base_image="debian:bookworm-slim"))
    assert base != definition_image_hash(_service(pip_packages=["requests"]))
    assert base != definition_image_hash(_service(allow_install_scripts=True))
    assert definition_image_hash(_service(packages=["jq", "curl"])) == definition_image_hash(
        _service(packages=["curl", "jq"])
    )


def test_a_service_image_adds_proxychains_and_util_linux_to_the_runtime_prerequisites():
    assert SERVICE_PREREQUISITES == ("proxychains4", "util-linux")
    assert apt_packages(["jq"], python_enabled=True, service=True) == [
        "jq",
        "proxychains4",
        "python3",
        "python3-venv",
        "util-linux",
    ]
    dockerfile = build_dockerfile(BASE, ["jq"], node_enabled=True, service=True)
    assert "-- ca-certificates jq nodejs npm proxychains4 util-linux &&" in dockerfile
    # An environment's image does not get them.
    assert "proxychains4" not in build_dockerfile(BASE, ["jq"], node_enabled=True)


def test_a_python_service_image_bakes_in_only_the_python_shim():
    dockerfile = build_dockerfile(BASE, [], python_enabled=True, service=True)
    plain = build_dockerfile(BASE, ["proxychains4", "util-linux"], python_enabled=True)
    assert dockerfile != plain
    lines = dockerfile.splitlines()
    assert "COPY collhive-runtime/python/ /opt/collhive/runtime/python/" in lines
    pth = next(line for line in lines if "collhive-runtime.pth" in line)
    assert pth.startswith('RUN ["/opt/collhive/python/bin/python", "-c", ')
    assert "/opt/collhive/runtime/python" in pth
    assert not any("runtime/node" in line for line in lines)
    # Before the world-readable chmod, which is the step after the shim.
    assert lines.index(pth) + 1 == lines.index('RUN ["chmod", "-R", "a+rX,go-w", "/opt/collhive"]')
    assert list(service_context_files(python_enabled=True, node_enabled=False)) == [
        "collhive-runtime/python/collhive/__init__.py",
        "collhive-runtime/python/collhive/_context.py",
        "collhive-runtime/python/collhive/_list.py",
        "collhive-runtime/python/collhive/_run.py",
        "collhive-runtime/python/collhive/_stream.py",
        "collhive-runtime/python/collhive/_tool.py",
    ]


def test_a_node_service_image_bakes_in_only_the_node_shim():
    dockerfile = build_dockerfile(BASE, [], node_enabled=True, service=True)
    lines = dockerfile.splitlines()
    assert "COPY collhive-runtime/node/list.mjs /opt/collhive/runtime/node/list.mjs" in lines
    assert "COPY collhive-runtime/node/run.mjs /opt/collhive/runtime/node/run.mjs" in lines
    assert "COPY collhive-runtime/node/tools.mjs /opt/collhive/runtime/node/tools.mjs" in lines
    # In the global node_modules the /node_modules symlink exposes to ES `import`.
    assert (
        "COPY collhive-runtime/node/collhive/ /opt/collhive/node/lib/node_modules/collhive/"
        in lines
    )
    assert lines.index(
        'RUN ["ln", "-sfnT", "/opt/collhive/node/lib/node_modules", "/node_modules"]'
    ) < (lines.index("COPY collhive-runtime/node/list.mjs /opt/collhive/runtime/node/list.mjs"))
    assert not any("runtime/python" in line for line in lines)
    assert list(service_context_files(python_enabled=False, node_enabled=True)) == [
        "collhive-runtime/node/collhive/index.cjs",
        "collhive-runtime/node/collhive/package.json",
        "collhive-runtime/node/list.mjs",
        "collhive-runtime/node/run.mjs",
        "collhive-runtime/node/tools.mjs",
    ]


def test_an_environment_image_and_context_carry_no_shim():
    for kwargs in ({"python_enabled": True}, {"node_enabled": True}, {}):
        assert "COPY" not in build_dockerfile(BASE, ["jq"], **kwargs)
        assert "collhive-runtime" not in build_dockerfile(BASE, ["jq"], **kwargs)
    # And no shim files in the context of a build with neither or both boxes.
    assert service_context_files(python_enabled=False, node_enabled=False) == {}
    assert service_context_files(python_enabled=True, node_enabled=True) == {}


def test_the_service_node_listing_skips_the_shim_package_but_an_environments_does_not():
    service = listing_runs("a" * 16, python_enabled=False, node_enabled=True, service=True)[0]
    environment = listing_runs("a" * 16, python_enabled=False, node_enabled=True)[0]
    assert 'n===\\"collhive\\")continue' in service
    assert ")continue;try" not in environment


def test_the_shim_bytes_are_part_of_the_service_hash(monkeypatch, tmp_path):
    """An edit to a shim file changes the digest, hence the hash: it can't ship
    without a rebuild. The other runtime's files do not move it."""
    import shutil

    import backend.environments.image as image

    root = tmp_path / "service_runtime"
    shutil.copytree(
        image.SERVICE_RUNTIME_SOURCE, root, ignore=shutil.ignore_patterns("__pycache__")
    )
    monkeypatch.setattr(image, "SERVICE_RUNTIME_SOURCE", root)
    py = lambda: image.image_hash(  # noqa: E731
        BASE, [], python_enabled=True, service_runtime_version=SERVICE_RUNTIME_VERSION
    )
    node = lambda: image.image_hash(  # noqa: E731
        BASE, [], node_enabled=True, service_runtime_version=SERVICE_RUNTIME_VERSION
    )
    before_py, before_node = py(), node()
    (root / "python" / "collhive" / "_tool.py").write_text("# edited\n", encoding="utf-8")
    assert py() != before_py and node() == before_node
    (root / "node" / "list.mjs").write_text("// edited\n", encoding="utf-8")
    assert node() != before_node


def test_the_runtime_version_is_past_the_empty_hook_release():
    assert SERVICE_RUNTIME_VERSION >= 2


def test_the_name_collhive_is_reserved_for_the_shim():
    with pytest.raises(ValueError, match="reserved"):
        build_dockerfile(BASE, [], python_enabled=True, pip_packages=["CollHive==1"], service=True)
    with pytest.raises(ValueError, match="reserved"):
        build_dockerfile(BASE, [], node_enabled=True, npm_packages=["collhive@1"], service=True)
    # An environment is not a service: no shim, no reserved name.
    assert build_dockerfile(BASE, [], node_enabled=True, npm_packages=["collhive@1"])


# --- the runner re-checks the hash of a service's build request ----------------------------------


def _request(**overrides) -> dict:
    values = {
        "environment_id": "11111111-1111-1111-1111-111111111111",
        "base_image": BASE,
        "packages": [],
        "python_enabled": True,
        "service_runtime_version": SERVICE_RUNTIME_VERSION,
    }
    values.update(overrides)
    values.setdefault(
        "image_hash",
        image_hash(
            values["base_image"],
            values["packages"],
            python_enabled=values["python_enabled"],
            node_enabled=values.get("node_enabled", False),
            service_runtime_version=values["service_runtime_version"],
        ),
    )
    return values


def test_the_runner_accepts_a_service_build_whose_hash_includes_the_version():
    request = BuildImageRequest(**_request())
    assert request.service_runtime_version == SERVICE_RUNTIME_VERSION


def test_the_runner_refuses_a_service_hash_without_the_version():
    wrong = image_hash(BASE, [], python_enabled=True)
    with pytest.raises(ValueError, match="image_hash"):
        BuildImageRequest(**_request(image_hash=wrong))


def test_the_runner_refuses_a_service_build_with_both_boxes_or_none():
    with pytest.raises(ValueError, match="exactly one runtime"):
        BuildImageRequest(**_request(node_enabled=True))
    with pytest.raises(ValueError, match="exactly one runtime"):
        BuildImageRequest(**_request(python_enabled=False))


def test_the_python_pth_puts_the_shim_first_on_sys_path():
    """An appended path would let any site-packages/collhive shadow the shim."""
    lines = build_dockerfile(BASE, [], python_enabled=True, service=True).splitlines()
    pth = next(line for line in lines if "collhive-runtime.pth" in line)
    argv = json.loads(pth.removeprefix("RUN "))
    source = argv[argv.index("-c") + 1]
    assert "sys.path.insert(0, '/opt/collhive/runtime/python')" in source
    # The line the .pth ends up with is valid Python on its own.
    written = source.split('write_text("', 1)[1].rsplit('")', 1)[0].replace("\\n", "")
    ns: dict = {}
    exec(written.replace("/opt/collhive/runtime/python", "/x/shim"), ns)  # noqa: S102
    assert ns["sys"].path[0] == "/x/shim"
    ns["sys"].path.remove("/x/shim")


def test_the_shim_digest_is_cached_until_a_file_changes(monkeypatch, tmp_path):
    """The per-turn hash path must not re-read the shim files every time;
    an edit (new size or mtime) still changes the digest."""
    import shutil

    import backend.environments.image as image

    root = tmp_path / "service_runtime"
    shutil.copytree(
        image.SERVICE_RUNTIME_SOURCE, root, ignore=shutil.ignore_patterns("__pycache__")
    )
    monkeypatch.setattr(image, "SERVICE_RUNTIME_SOURCE", root)
    reads = 0
    real = image.service_context_files

    def counting(**kwargs):
        nonlocal reads
        reads += 1
        return real(**kwargs)

    monkeypatch.setattr(image, "service_context_files", counting)
    first = image.service_shim_digest(python_enabled=True, node_enabled=False)
    for _ in range(3):
        assert image.service_shim_digest(python_enabled=True, node_enabled=False) == first
    assert reads == 1
    (root / "python" / "collhive" / "_tool.py").write_text("# edited\n", encoding="utf-8")
    assert image.service_shim_digest(python_enabled=True, node_enabled=False) != first
    assert reads == 2
