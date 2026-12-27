"""Helper files in a workspace image: the hash, the Dockerfile and the build context. Pure."""

from __future__ import annotations

import tarfile

import pytest

from backend.constants import SERVICE_RUNTIME_VERSION, WORKSPACE_HELPERS_DIR
from backend.environments.image import (
    build_dockerfile,
    helper_context_files,
    helper_context_modes,
    image_hash,
)
from backend.sandbox_runner.images import _context

BASE = "debian:trixie-slim"


def _h(path="tools/run.sh", content="echo hi\n", executable=False):
    return {"path": path, "content": content, "executable": executable}


def _hash(helpers=(), **kw):
    return image_hash(BASE, ["jq"], python_enabled=True, helpers=helpers, **kw)


def test_no_helpers_do_not_move_any_existing_hash():
    # The payload gains a key only when there are helpers: the hash is the one from before.
    assert _hash([]) == image_hash(BASE, ["jq"], python_enabled=True)
    assert _hash(()) == _hash()
    assert image_hash(BASE, []) == image_hash(BASE, [], helpers=[])


def test_the_hash_changes_with_content_path_and_the_executable_flag():
    base = _hash([_h()])
    assert base != _hash([])
    assert base != _hash([_h(content="echo ho\n")])
    assert base != _hash([_h(path="tools/other.sh")])
    assert base != _hash([_h(executable=True)])


def test_the_hash_ignores_the_order_the_list_was_saved_in():
    a, b = _h("a.sh"), _h("b.sh", "2")
    assert _hash([a, b]) == _hash([b, a])


def test_a_service_image_takes_no_helpers():
    with pytest.raises(ValueError):
        image_hash(
            BASE,
            [],
            python_enabled=True,
            service_runtime_version=SERVICE_RUNTIME_VERSION,
            helpers=[_h()],
        )


def test_the_dockerfile_copies_the_helpers_last_and_only_when_present():
    plain = build_dockerfile(BASE, ["jq"])
    assert "collhive-helpers" not in plain
    with_helpers = build_dockerfile(BASE, ["jq"], helpers=[_h()])
    lines = with_helpers.rstrip("\n").splitlines()
    assert lines[-1] == f'COPY ["collhive-helpers/", "{WORKSPACE_HELPERS_DIR}/"]'
    # Nothing from a helper ever runs while the image is built: only that one COPY is added.
    assert [x for x in lines if x not in plain.splitlines()] == [lines[-1]]


def test_a_service_image_refuses_helpers():
    with pytest.raises(ValueError):
        build_dockerfile(BASE, [], python_enabled=True, service=True, helpers=[_h()])


def test_the_context_carries_each_file_with_its_mode_and_its_folders():
    helpers = [_h("tools/run.sh", "x", True), _h("conf/a.json", "{}", False)]
    files = helper_context_files(helpers)
    assert files == {"collhive-helpers/tools/run.sh": b"x", "collhive-helpers/conf/a.json": b"{}"}
    modes = helper_context_modes(helpers)
    assert modes["collhive-helpers/tools/run.sh"] == 0o555
    assert modes["collhive-helpers/conf/a.json"] == 0o444
    assert modes["collhive-helpers/"] == 0o755 and modes["collhive-helpers/tools/"] == 0o755
    with tarfile.open(fileobj=_context("FROM x\n", files, modes)) as archive:
        members = {m.name: m for m in archive.getmembers()}
    assert members["collhive-helpers/tools/run.sh"].mode == 0o555
    assert members["collhive-helpers/conf/a.json"].mode == 0o444
    assert (
        members["collhive-helpers/tools"].isdir()
        and members["collhive-helpers/tools"].mode == 0o755
    )
    assert members["Dockerfile"].mode == 0o644
    assert {m.uid for m in members.values()} == {0}
