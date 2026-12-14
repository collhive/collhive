"""The image of a stdio MCP service: the hash, the Dockerfile that
installs the one pinned package under /opt/collhive/mcp and checks the program is one of its
bins, the context files (the Python shim and CollHive's bridge) and the runner's build request.
Pure; the real build is ``test_service_mcp_docker.py``."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from backend.constants import SERVICE_RUNTIME_VERSION
from backend.db.models.services import Service
from backend.environments import image as image_module
from backend.environments.image import (
    build_dockerfile,
    definition_image_hash,
    image_hash,
    service_context_files,
    service_shim_digest,
)
from backend.environments.install_output import InstalledCollector, describe_install_failure
from backend.sandbox_runner.schemas import BuildImageRequest

BASE = "debian:trixie-slim"
NPM_SPEC = """package: "@scope/server-thing@1.2.3"
command: ["server-thing", "--stdio"]
env: {TOKEN: "{{ credential.value }}"}
"""
PIP_SPEC = """package: "mcp-server-time==2025.7.1"
command: ["mcp-server-time"]
"""


def _service(source: str = NPM_SPEC, **overrides) -> Service:
    ecosystem = {"npm_packages": ["@scope/server-thing@1.2.3"]}
    if "mcp-server-time" in source:
        ecosystem = {"pip_packages": ["mcp-server-time==2025.7.1"]}
    values = {
        "runtime": "stdio_mcp",
        "source": source,
        "base_image": BASE,
        "packages": [],
        "pip_packages": [],
        "npm_packages": [],
        "allow_install_scripts": False,
        **ecosystem,
    }
    values.update(overrides)
    return Service(**values)


def test_a_stdio_service_always_has_python_and_node_only_for_an_npm_package():
    npm, pip = _service(NPM_SPEC), _service(PIP_SPEC)
    assert (npm.python_enabled, npm.node_enabled) == (True, True)
    assert (pip.python_enabled, pip.node_enabled) == (True, False)
    assert npm.mcp_program == "server-thing" and pip.mcp_program == "mcp-server-time"
    assert npm.service_runtime_version == SERVICE_RUNTIME_VERSION


def test_a_code_service_has_no_program():
    assert Service(runtime="python", source="").mcp_program is None


def test_the_hash_covers_the_package_the_program_and_the_install_scripts_setting():
    base = definition_image_hash(_service(NPM_SPEC))
    # Only the program and the package matter for the image; the env and arguments do not.
    assert base == definition_image_hash(
        _service(NPM_SPEC.replace("--stdio", "--other").replace("TOKEN", "OTHER"))
    )
    assert base != definition_image_hash(
        _service(NPM_SPEC.replace('server-thing",', 'other-bin",'))
    )
    assert base != definition_image_hash(
        _service(NPM_SPEC.replace("1.2.3", "1.2.4"), npm_packages=["@scope/server-thing@1.2.4"])
    )
    assert base != definition_image_hash(_service(NPM_SPEC, allow_install_scripts=True))
    assert base != definition_image_hash(_service(NPM_SPEC, base_image="debian:bookworm-slim"))


def test_a_stdio_service_never_hashes_like_a_code_service_with_the_same_lists():
    stdio = _service(PIP_SPEC)
    code = Service(
        runtime="python",
        source="",
        base_image=BASE,
        packages=[],
        pip_packages=["mcp-server-time==2025.7.1"],
        npm_packages=[],
        allow_install_scripts=False,
    )
    assert definition_image_hash(stdio) != definition_image_hash(code)


def test_the_hash_function_takes_the_program_explicitly():
    with_program = image_hash(
        BASE,
        [],
        python_enabled=True,
        pip_packages=["a==1"],
        service_runtime_version=SERVICE_RUNTIME_VERSION,
        mcp_program="a",
    )
    without = image_hash(
        BASE,
        [],
        python_enabled=True,
        pip_packages=["a==1"],
        service_runtime_version=SERVICE_RUNTIME_VERSION,
    )
    assert with_program != without


# --- the context files and the digest -------------------------------------------------------


def test_the_context_has_the_python_shim_and_the_bridge_and_no_node_files():
    files = service_context_files(python_enabled=True, node_enabled=True, stdio_mcp=True)
    names = set(files)
    assert "collhive-runtime/mcp/bridge.py" in names
    assert (
        "collhive-runtime/mcp/_mcp_client.py" in names
        and "collhive-runtime/mcp/_render.py" in names
    )
    assert "collhive-runtime/python/collhive/_run.py" in names
    assert not any(n.startswith("collhive-runtime/node/") for n in names)
    assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)


def test_a_code_service_context_is_unchanged_by_the_bridge():
    python = service_context_files(python_enabled=True, node_enabled=False)
    assert not any("/mcp/" in n for n in python)
    node = service_context_files(python_enabled=False, node_enabled=True)
    assert not any("/mcp/" in n for n in node)


def test_the_digest_follows_an_edit_of_a_bridge_file(tmp_path, monkeypatch):
    root = tmp_path / "service_runtime"
    shutil.copytree(
        image_module.SERVICE_RUNTIME_SOURCE,
        root,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    monkeypatch.setattr(image_module, "SERVICE_RUNTIME_SOURCE", root)
    before = service_shim_digest(python_enabled=True, node_enabled=False, stdio_mcp=True)
    code_before = service_shim_digest(python_enabled=True, node_enabled=False)
    bridge = root / "mcp" / "bridge.py"
    bridge.write_text(bridge.read_text() + "\n# edited\n")
    assert service_shim_digest(python_enabled=True, node_enabled=False, stdio_mcp=True) != before
    # A code service's digest does not include the bridge.
    assert service_shim_digest(python_enabled=True, node_enabled=False) == code_before


# --- the Dockerfile -------------------------------------------------------------------------

_TOKEN = "a" * 32


def _dockerfile(source: str = PIP_SPEC, **overrides) -> str:
    service = _service(source, **overrides)
    return build_dockerfile(
        service.base_image,
        service.packages,
        python_enabled=service.python_enabled,
        node_enabled=service.node_enabled,
        pip_packages=service.pip_packages,
        npm_packages=service.npm_packages,
        allow_install_scripts=service.allow_install_scripts,
        listing_token=_TOKEN,
        service=True,
        mcp_program=service.mcp_program,
    )


def _runs(dockerfile: str) -> list[list[str]]:
    return [json.loads(line[4:]) for line in dockerfile.splitlines() if line.startswith("RUN [")]


def test_a_pip_package_goes_into_its_own_venv_with_wheels_only_and_bytecode_compiled():
    text = _dockerfile(PIP_SPEC)
    runs = _runs(text)
    assert ["python3", "-m", "venv", "/opt/collhive/mcp"] in runs
    install = next(r for r in runs if r[:2] == ["/opt/collhive/mcp/bin/pip", "install"])
    assert "--only-binary" in install and install[-2:] == ["--", "mcp-server-time==2025.7.1"]
    assert any(r[:2] == ["/bin/sh", "-c"] and "compileall -q" in r[2] for r in runs)
    # The shim's own venv has no packages, and no npm tree exists.
    assert ["python3", "-m", "venv", "/opt/collhive/python"] in runs
    assert "npm install" not in text and "nodejs" not in text
    assert "COPY collhive-runtime/mcp/ /opt/collhive/runtime/mcp/" in text
    assert "COPY collhive-runtime/python/ /opt/collhive/runtime/python/" in text


def test_install_scripts_lift_the_wheels_only_rule():
    install = next(
        r
        for r in _runs(_dockerfile(PIP_SPEC, allow_install_scripts=True))
        if r[:2] == ["/opt/collhive/mcp/bin/pip", "install"]
    )
    assert "--only-binary" not in install


def test_an_npm_package_goes_under_the_mcp_prefix_with_scripts_off():
    text = _dockerfile(NPM_SPEC)
    assert "nodejs" in text and "npm" in text
    script = next(r for r in _runs(text) if r[:2] == ["/bin/sh", "-c"])
    assert "--global --prefix /opt/collhive/mcp" in script[2] and "--ignore-scripts" in script[2]
    assert script[-1] == "@scope/server-thing@1.2.3"
    # Nothing of a code service's node layout: no /node_modules link, no NODE_PATH.
    assert not any(r[:1] == ["ln"] for r in _runs(text))
    assert "NODE_PATH" not in text and "/opt/collhive/node" not in text
    scripts_on = _dockerfile(NPM_SPEC, allow_install_scripts=True)
    assert "--ignore-scripts" not in scripts_on


def test_the_programs_membership_in_the_package_is_checked_at_build_and_recorded():
    runs = _runs(_dockerfile(NPM_SPEC))
    check = next(
        r for r in runs if r[:4] == ["/usr/bin/python3", "-I", "-S", "-c"] and "mcpbin" in r[4]
    )
    assert check[5:] == [
        "server-thing",
        "npm",
        "@scope/server-thing",
        "@scope/server-thing@1.2.3",
        _TOKEN,
    ]
    # The check runs after the package is installed and before PATH changes.
    text = _dockerfile(NPM_SPEC)
    assert text.index("npm install") < text.index("mcpbin") < text.index("ENV PATH")


def test_the_final_path_is_the_shims_not_the_servers():
    text = _dockerfile(NPM_SPEC)
    assert "ENV PATH=/opt/collhive/python/bin:" in text
    assert "/opt/collhive/mcp/bin:" not in text.split("ENV PATH=")[1]


def test_a_dockerfile_refuses_a_program_that_is_not_a_plain_name_or_a_missing_package():
    kwargs = {
        "python_enabled": True,
        "node_enabled": False,
        "pip_packages": ["a==1.0.0"],
        "service": True,
    }
    with pytest.raises(ValueError, match="program"):
        build_dockerfile(BASE, [], mcp_program="../x", **kwargs)
    with pytest.raises(ValueError, match="package"):
        build_dockerfile(BASE, [], mcp_program="x", **{**kwargs, "pip_packages": []})
    with pytest.raises(ValueError, match="one package"):
        build_dockerfile(
            BASE, [], mcp_program="x", **{**kwargs, "pip_packages": ["a==1.0.0", "b==1.0.0"]}
        )
    with pytest.raises(ValueError, match="service"):
        build_dockerfile(BASE, [], mcp_program="x", **{**kwargs, "service": False})


def test_a_code_service_dockerfile_is_unchanged():
    code = build_dockerfile(BASE, [], python_enabled=True, pip_packages=["requests"], service=True)
    assert "/opt/collhive/mcp" not in code and "mcpbin" not in code


# --- the runner's build request ---------------------------------------------------------------


def _request(**overrides) -> dict:
    service = _service(PIP_SPEC)
    values = {
        "environment_id": "11111111-1111-1111-1111-111111111111",
        "image_hash": definition_image_hash(service),
        "base_image": BASE,
        "packages": [],
        "python_enabled": True,
        "node_enabled": False,
        "pip_packages": ["mcp-server-time==2025.7.1"],
        "service_runtime_version": SERVICE_RUNTIME_VERSION,
        "mcp_program": "mcp-server-time",
    }
    values.update(overrides)
    return values


def test_the_build_request_accepts_a_stdio_service_whose_hash_matches():
    request = BuildImageRequest(**_request())
    assert request.mcp_program == "mcp-server-time"


def test_the_build_request_checks_the_hash_includes_the_program():
    with pytest.raises(ValueError, match="image_hash"):
        BuildImageRequest(**_request(mcp_program="other-bin"))
    with pytest.raises(ValueError, match="image_hash"):
        BuildImageRequest(**_request(mcp_program=None))


def test_the_build_request_refuses_a_malformed_stdio_definition():
    with pytest.raises(ValueError):
        BuildImageRequest(**_request(mcp_program="../x"))
    with pytest.raises(ValueError):
        BuildImageRequest(**_request(python_enabled=False))
    with pytest.raises(ValueError):
        BuildImageRequest(**_request(service_runtime_version=None))
    with pytest.raises(ValueError):
        BuildImageRequest(**_request(pip_packages=[], npm_packages=[]))


def test_the_build_request_accepts_an_npm_stdio_service_with_both_boxes():
    service = _service(NPM_SPEC)
    request = BuildImageRequest(
        **_request(
            image_hash=definition_image_hash(service),
            python_enabled=True,
            node_enabled=True,
            pip_packages=[],
            npm_packages=["@scope/server-thing@1.2.3"],
            mcp_program="server-thing",
        )
    )
    assert request.node_enabled and request.python_enabled


# --- reading the build ------------------------------------------------------------------------


def test_the_collector_reads_the_recorded_bin_line():
    collector = InstalledCollector(_TOKEN)
    collector.feed(f"{_TOKEN} pip mcp-server-time 2025.7.1\n")
    collector.feed(f"{_TOKEN} mcpbin /opt/collhive/mcp/bin/mcp-server-time\n")
    # A line from an earlier step that does not know the token is ignored.
    collector.feed("zzz mcpbin /opt/collhive/mcp/bin/evil\n")
    result = collector.result()
    assert result.mcp_bin == "/opt/collhive/mcp/bin/mcp-server-time"
    assert result.to_json()["mcp_bin"] == "/opt/collhive/mcp/bin/mcp-server-time"
    assert [p.name for p in result.pip] == ["mcp-server-time"]


def test_the_collector_refuses_a_bin_outside_the_prefix_and_odd_names():
    collector = InstalledCollector(_TOKEN)
    collector.feed(f"{_TOKEN} mcpbin /usr/bin/sh\n")
    collector.feed(f"{_TOKEN} mcpbin /opt/collhive/mcp/bin/../../../bin/sh\n")
    collector.feed(f"{_TOKEN} mcpbin /opt/collhive/mcp/bin/a b\n")
    assert collector.result().mcp_bin is None


def test_installed_json_without_a_bin_is_what_it_always_was():
    collector = InstalledCollector(_TOKEN)
    collector.feed(f"{_TOKEN} pip requests 2.0\n")
    assert collector.result().to_json() == {"pip": [["requests", "2.0"]], "npm": []}


def test_a_failed_bin_check_is_named_in_one_line():
    log = (
        "Step 9/12 : RUN check\n"
        "MCP_BIN_ERROR: 'wrong' is not a bin of mcp-server-time; its bins: mcp-server-time\n"
    )
    line = describe_install_failure(log)
    assert line is not None and "wrong" in line and "mcp-server-time" in line


def test_the_runtime_dir_exists():
    assert (Path(image_module.SERVICE_RUNTIME_SOURCE) / "mcp" / "bridge.py").is_file()


def test_the_runners_build_response_carries_the_recorded_bin():
    """Found on a real daemon: the response model typed `installed` as lists only."""
    from backend.environments.install_output import InstalledPackage, InstalledPackages
    from backend.sandbox_runner.schemas import BuildImageResponse

    installed = InstalledPackages(
        pip=(InstalledPackage("mcp-server-time", "2025.7.1"),),
        mcp_bin="/opt/collhive/mcp/bin/mcp-server-time",
    )
    response = BuildImageResponse(
        outcome="succeeded", image="collhive-env/x:y", log_tail="", installed=installed.to_json()
    )
    assert InstalledPackages.from_json(response.installed) == installed
