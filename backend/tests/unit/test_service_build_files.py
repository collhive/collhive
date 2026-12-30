"""A service's pinned build-time files: the image hash (unchanged without
files), the Dockerfile (the fetch stage first, the guard and copies last, after the shim), the
runner's request, the shared validation and the definition field. Pure."""

from __future__ import annotations

import pydantic
import pytest

from backend.constants import SERVICE_FILES_MIN_CONTEXT_API, SERVICE_RUNTIME_VERSION
from backend.db.models.services import Service
from backend.definitions.errors import DefinitionError
from backend.definitions.package import _check_files_context_api
from backend.environments.image import (
    build_dockerfile,
    definition_image_hash,
    image_hash,
    service_shim_lines,
)
from backend.environments.service_validation import ServiceDefinitionError, validate_service
from backend.sandbox_runner.schemas import BuildImageRequest
from backend.schemas.definitions import DEFINITION_ADAPTER

BASE = "debian:trixie-slim"

# What a service without files hashes to: files must not change it. They follow the shims' bytes
# and SERVICE_RUNTIME_VERSION (a change to the shims rebuilds every service image, once), so a
# shim edit re-pins them here; the line below says how.
# Print them with: image_hash(BASE, ["jq"], python_enabled=True, pip_packages=["requests==2.32.3"],
# service_runtime_version=SERVICE_RUNTIME_VERSION) (python) and the node call in the test below.
_PYTHON_SERVICE_HASH = "b7d5a5d923c39b82b4b6a69d9c8ef3cedb0863da1a835c690405954663b9b8e3"
_NODE_SERVICE_HASH = "5fd927fd4d5a7ef1720e32e3ee3413db93e9b9f93f523bc6ce3675b31bdf61fc"

_counter = iter(range(1, 10_000))


def f(**over):
    n = next(_counter)
    return {
        "url": f"https://example.com/searxng-{n}.tar.gz",
        "sha256": f"{n:064x}",
        "path": "/opt/searxng",
        "unpack": True,
        "strip_components": 1,
        **over,
    }


def _python(**kw):
    return dict(
        python_enabled=True,
        pip_packages=["requests==2.32.3"],
        service_runtime_version=SERVICE_RUNTIME_VERSION,
        **kw,
    )


# --- the hash ------------------------------------------------------------------------------


def test_a_service_without_files_keeps_its_hash():
    assert image_hash(BASE, ["jq"], **_python()) == _PYTHON_SERVICE_HASH
    assert (
        image_hash(
            BASE,
            [],
            node_enabled=True,
            npm_packages=["lodash@4.17.21"],
            service_runtime_version=SERVICE_RUNTIME_VERSION,
        )
        == _NODE_SERVICE_HASH
    )
    # an empty list is no files, through the row reader too
    assert image_hash(BASE, ["jq"], files=[], **_python()) == _PYTHON_SERVICE_HASH
    row = Service(
        runtime="python",
        base_image=BASE,
        packages=["jq"],
        pip_packages=["requests==2.32.3"],
        npm_packages=[],
        allow_install_scripts=False,
        files=[],
    )
    assert definition_image_hash(row) == _PYTHON_SERVICE_HASH


def test_files_change_a_service_hash_and_their_order_matters():
    one, two = f(), f(path="/opt/other")
    with_one = image_hash(BASE, ["jq"], files=[one], **_python())
    assert with_one != _PYTHON_SERVICE_HASH
    assert image_hash(BASE, ["jq"], files=[one, two], **_python()) != with_one
    assert image_hash(BASE, ["jq"], files=[one, two], **_python()) != image_hash(
        BASE, ["jq"], files=[two, one], **_python()
    )
    row = Service(
        runtime="python",
        base_image=BASE,
        packages=["jq"],
        pip_packages=["requests==2.32.3"],
        npm_packages=[],
        allow_install_scripts=False,
        files=[one],
    )
    assert definition_image_hash(row) == with_one


# --- the Dockerfile ------------------------------------------------------------------------


def test_a_service_dockerfile_fetches_first_and_lands_the_files_after_the_shim():
    entries = [f(), f(path="/usr/local/share/models/m.bin", unpack=False, strip_components=0)]
    text = build_dockerfile(
        BASE,
        ["jq"],
        python_enabled=True,
        pip_packages=["requests==2.32.3"],
        service=True,
        files=entries,
        listing_token="a" * 32,
    )
    lines = text.splitlines()
    assert lines[0].startswith("FROM ") and lines[0].endswith(" AS collhive-files")
    assert lines[4] == f"FROM {BASE}"
    # the guard, then one copy per top-level entry, are the last lines: nothing runs after them
    copies = [i for i, line in enumerate(lines) if line.startswith("COPY --from=collhive-files")]
    assert len(copies) == len(entries)
    assert copies == list(range(len(lines) - len(entries), len(lines)))
    guard_at = copies[0] - 1
    assert lines[guard_at].startswith('RUN ["/bin/sh", "-c", ')
    assert service_shim_lines(python_enabled=True, node_enabled=False)
    for marker in ("venv", "pip", "COPY collhive-runtime", "chmod", "ENV PATH"):
        positions = [i for i, line in enumerate(lines[5:], 5) if marker in line]
        assert positions, marker
        assert max(positions) < guard_at, marker
    # nothing of the fetch reaches the final image
    final = "\n".join(lines[4:])
    for leftover in ("fetch.py", "files.json", "curl", "wget"):
        assert leftover not in final


def test_a_service_dockerfile_without_files_is_what_it_was():
    plain = build_dockerfile(
        BASE, ["jq"], python_enabled=True, pip_packages=["requests==2.32.3"], service=True
    )
    assert "collhive-files" not in plain and "AS " not in plain
    assert plain == build_dockerfile(
        BASE, ["jq"], python_enabled=True, pip_packages=["requests==2.32.3"], service=True, files=[]
    )


def test_a_service_file_under_the_shim_folder_is_refused():
    with pytest.raises(ValueError, match=r"files\[0\]"):
        build_dockerfile(
            BASE, [], python_enabled=True, service=True, files=[f(path="/opt/collhive/x")]
        )


# --- the runner's request ------------------------------------------------------------------


def _request(files, **over):
    values = dict(
        base_image=BASE,
        packages=["jq"],
        python_enabled=True,
        pip_packages=["requests==2.32.3"],
        service_runtime_version=SERVICE_RUNTIME_VERSION,
        **over,
    )
    return BuildImageRequest(
        environment_id="11111111-1111-1111-1111-111111111111",
        image_hash=image_hash(
            values["base_image"],
            values["packages"],
            python_enabled=True,
            pip_packages=values["pip_packages"],
            service_runtime_version=SERVICE_RUNTIME_VERSION,
            files=files,
        ),
        files=files,
        **values,
    )


def test_the_runner_accepts_a_service_build_with_files_and_re_checks_the_hash():
    request = _request([f()])
    assert [e.path for e in request.files] == ["/opt/searxng"]
    with pytest.raises(pydantic.ValidationError, match="image_hash"):
        BuildImageRequest(
            environment_id="11111111-1111-1111-1111-111111111111",
            image_hash=_PYTHON_SERVICE_HASH,
            files=[f()],
            base_image=BASE,
            packages=["jq"],
            python_enabled=True,
            pip_packages=["requests==2.32.3"],
            service_runtime_version=SERVICE_RUNTIME_VERSION,
        )


# --- the validation (the environments' own) -----------------------------------------------


_STDIO = 'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n'


def _validate(files, runtime="python"):
    stdio = runtime == "stdio_mcp"
    return validate_service(
        display_name="s",
        runtime=runtime,
        source=_STDIO if stdio else "x = 1\n",
        base_image=BASE,
        packages=[],
        pip_packages=["mcp-server-time==2025.7.1"] if stdio else [],
        npm_packages=[],
        network_allowlist=[],
        call_timeout_seconds=60,
        max_concurrent_calls=5,
        files=files,
    )


def test_valid_files_pass():
    _validate([f(), f(path="/usr/local/share/data/x.bin", unpack=False, strip_components=0)])


@pytest.mark.parametrize(
    ("entry", "code", "field"),
    [
        ({"url": "http://example.com/a.tar.gz"}, "file_url_invalid", "files[0].url"),
        ({"url": "https://user:pw@example.com/a.tar.gz"}, "file_url_invalid", "files[0].url"),
        ({"sha256": "abc"}, "file_sha256_invalid", "files[0].sha256"),
        ({"sha256": "A" * 64}, "file_sha256_invalid", "files[0].sha256"),
        ({"path": "/etc/passwd"}, "file_path_invalid", "files[0].path"),
        ({"path": "/opt/../etc"}, "file_path_invalid", "files[0].path"),
        ({"path": "/opt/collhive/x"}, "file_path_invalid", "files[0].path"),
        ({"path": "/opt/a b"}, "file_path_invalid", "files[0].path"),
        (
            {"unpack": False, "strip_components": 1},
            "file_strip_invalid",
            "files[0].strip_components",
        ),
        ({"strip_components": 4}, "file_strip_invalid", "files[0].strip_components"),
        (
            {"unpack": "yes"},
            "file_unpack_invalid",
            "files[0].unpack",
        ),
    ],
)
def test_a_bad_file_is_refused_with_the_environments_codes(entry, code, field):
    with pytest.raises(ServiceDefinitionError) as caught:
        _validate([f(**entry)])
    assert (caught.value.code, caught.value.field) == (code, field)


def test_a_duplicate_url_or_path_and_too_many_files_are_refused():
    one = f()
    with pytest.raises(ServiceDefinitionError) as caught:
        _validate([one, f(url=one["url"], path="/opt/b")])
    assert caught.value.code == "file_url_duplicate"
    with pytest.raises(ServiceDefinitionError) as caught:
        _validate([one, f(path=one["path"])])
    assert caught.value.code == "file_path_duplicate"
    with pytest.raises(ServiceDefinitionError) as caught:
        _validate([f(path=f"/opt/f{i}") for i in range(33)])
    assert caught.value.code == "too_many_files"


def test_a_stdio_mcp_service_takes_no_files():
    with pytest.raises(ServiceDefinitionError) as caught:
        _validate([f()], runtime="stdio_mcp")
    assert caught.value.code == "files_need_code_service"


# --- the definition field and its context API ---------------------------------------------


def _definition(context_api, **extra):
    return DEFINITION_ADAPTER.validate_python(
        {
            "kind": "service",
            "id": "svc",
            "name": "svc",
            "version": "1.0.0",
            "requires": {"definition_schema": 1, "context_api": context_api},
            "runtime": "python",
            "entry": "service.py",
            **extra,
        }
    )


def test_files_are_absent_by_default_and_parsed_when_stated():
    assert _definition(1).files == []
    parsed = _definition(3, files=[f()])
    assert parsed.files[0].path == "/opt/searxng" and parsed.files[0].strip_components == 1
    with pytest.raises(pydantic.ValidationError):
        _definition(3, files=[{**f(), "mode": "0777"}])
    with pytest.raises(pydantic.ValidationError):
        _definition(3, files=[f(path=f"/opt/f{i}") for i in range(33)])
    with pytest.raises(pydantic.ValidationError, match="build-time files"):
        DEFINITION_ADAPTER.validate_python(
            {
                "kind": "service",
                "id": "svc",
                "name": "svc",
                "version": "1.0.0",
                "requires": {"definition_schema": 1, "context_api": 3},
                "runtime": "stdio_mcp",
                "entry": "spec.yaml",
                "files": [f()],
            }
        )


def test_files_need_context_api_3():
    assert SERVICE_FILES_MIN_CONTEXT_API == 3
    for declared in (1, 2):
        with pytest.raises(DefinitionError) as caught:
            _check_files_context_api(_definition(declared, files=[f()]))
        assert caught.value.field == "requires.context_api"
    _check_files_context_api(_definition(3, files=[f()]))
    _check_files_context_api(_definition(1))


# --- an older runner -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        "Value error, image_hash is not the hash of this definition",
        "Value error, a service image has no build-time files",
    ],
)
async def test_an_older_runners_refusal_of_service_files_names_the_version_mismatch(refusal):
    from types import SimpleNamespace

    from backend import orchestrator
    from backend.sandbox_runner.client import SandboxRunnerRequestError

    claimed = SimpleNamespace(files=(f(),), helper_files=(), runner_id=None)
    text = await orchestrator._runner_error_text(claimed, SandboxRunnerRequestError(422, refusal))
    assert "runs a different CollHive version" in text
    # a build without files keeps the runner's own words
    plain = SimpleNamespace(files=(), helper_files=(), runner_id=None)
    assert "different CollHive" not in await orchestrator._runner_error_text(
        plain, SandboxRunnerRequestError(422, refusal)
    )
