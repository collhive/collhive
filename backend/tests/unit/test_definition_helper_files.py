"""Helper files in a definition: the listing, the zip layout, what import refuses, the version
gates, and the round trip through export."""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest
import yaml

from backend.constants import (
    HELPER_FILE_MAX_BYTES,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_HELPERS_MIN_CONTEXT_API,
    WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA,
)
from backend.definitions.package import build_definition_zip, parse_definition_upload
from backend.schemas.definition_sources import IndexFile
from backend.tests.unit.test_definition_package import (
    SERVICE_CODE,
    SERVICE_YAML,
    WORKSPACE_YAML,
    make_zip,
    refused,
)


def _listing(files: dict[str, bytes]) -> list[dict]:
    return [
        {"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
        for p, d in files.items()
    ]


def _workspace(
    helpers: dict[str, bytes], schema: int = 3, **listing_over
) -> dict[str, bytes | str]:
    document = yaml.safe_load(WORKSPACE_YAML)
    document["requires"]["definition_schema"] = schema
    document["helpers"] = [{**e, **listing_over} for e in _listing(helpers)]
    return {
        "definition.yaml": yaml.safe_dump(document),
        **{f"helpers/{p}": d for p, d in helpers.items()},
    }


def _service(helpers: dict[str, bytes], context_api: int = 6) -> dict[str, bytes | str]:
    document = yaml.safe_load(SERVICE_YAML)
    document["requires"]["context_api"] = context_api
    document["helpers"] = _listing(helpers)
    return {
        "definition.yaml": yaml.safe_dump(document),
        "service.py": SERVICE_CODE,
        **{f"helpers/{p}": d for p, d in helpers.items()},
    }


HELPERS = {"tools/run.sh": b"echo hi\n", "lib.py": b"X = 1\n"}


def test_a_workspace_with_helpers_parses_and_reads_their_text():
    parsed = parse_definition_upload(make_zip(_workspace(HELPERS)))
    assert parsed.compatible
    assert parsed.helper_contents == {"tools/run.sh": "echo hi\n", "lib.py": "X = 1\n"}
    assert {h.path for h in parsed.definition.helpers} == set(HELPERS)
    assert {f.path for f in parsed.files} >= {"helpers/tools/run.sh", "helpers/lib.py"}


def test_a_service_with_helpers_parses():
    parsed = parse_definition_upload(make_zip(_service(HELPERS)))
    assert parsed.compatible and parsed.helper_contents["lib.py"] == "X = 1\n"


def test_a_listed_helper_missing_from_the_zip_is_refused_naming_it():
    files = _workspace(HELPERS)
    del files["helpers/lib.py"]
    error = refused(make_zip(files))
    assert (error.code, error.field) == ("helper_file_missing", "helpers/lib.py")
    assert "helpers/lib.py" in error.message


def test_an_unlisted_extra_file_is_refused():
    files = _workspace(HELPERS)
    files["helpers/extra.txt"] = b"smuggled"
    error = refused(make_zip(files))
    assert error.code == "zip_unknown_file"
    assert "extra.txt" in error.message


def test_an_unlisted_extra_file_outside_helpers_is_refused_too():
    files = _workspace(HELPERS)
    files["notes.txt"] = b"x"
    assert refused(make_zip(files)).code == "zip_unknown_file"


def test_a_changed_file_is_refused_by_its_sha256():
    files = _workspace(HELPERS)
    files["helpers/lib.py"] = b"X = 2\n"  # same size, different bytes
    error = refused(make_zip(files))
    assert (error.code, error.field) == ("helper_file_mismatch", "helpers/lib.py")


def test_a_different_size_is_refused():
    files = _workspace(HELPERS)
    files["helpers/lib.py"] = b"X = 10\n"
    assert refused(make_zip(files)).code == "helper_file_mismatch"


def test_a_binary_helper_is_refused_naming_the_file():
    binary = {"img/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00"}
    error = refused(make_zip(_workspace(binary)))
    assert (error.code, error.field) == ("helper_file_invalid", "helpers/img/logo.png")
    assert "img/logo.png" in error.message


def test_an_over_limit_helper_is_refused():
    big = {"big.txt": b"x" * (HELPER_FILE_MAX_BYTES + 1)}
    error = refused(make_zip(_workspace(big)))
    assert error.code in ("helper_file_invalid", "zip_too_large")


@pytest.mark.parametrize(
    "path", [".hidden", "../up.txt", "a//b", "definition.yaml", "README.md", "a/b/c/d/e.txt"]
)
def test_an_invalid_listed_path_is_refused_before_anything_is_read(path):
    document = yaml.safe_load(WORKSPACE_YAML)
    document["requires"]["definition_schema"] = 3
    document["helpers"] = [{"path": path, "sha256": "0" * 64, "size": 1}]
    error = refused(yaml.safe_dump(document).encode())
    assert error.code in ("definition_invalid", "helper_file_invalid")


def test_a_service_helper_may_not_take_the_entry_file_name():
    files = _service({"service.py": b"x"})
    assert refused(make_zip(files)).code in ("definition_invalid", "helper_file_invalid")


def test_the_version_gates_in_both_directions():
    # A workspace with helpers needs definition schema 3 ...
    error = refused(make_zip(_workspace(HELPERS, schema=2)))
    assert (error.code, error.field) == ("definition_invalid", "requires.definition_schema")
    assert str(WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA) in error.message
    # ... a service context API 6 ...
    error = refused(make_zip(_service(HELPERS, context_api=5)))
    assert (error.code, error.field) == ("definition_invalid", "requires.context_api")
    assert str(SERVICE_HELPERS_MIN_CONTEXT_API) in error.message
    # ... and a definition without helpers may still declare the old versions.
    assert parse_definition_upload(make_zip({"definition.yaml": WORKSPACE_YAML})).compatible
    assert parse_definition_upload(
        make_zip({"definition.yaml": SERVICE_YAML, "service.py": SERVICE_CODE})
    ).compatible
    # The newest this CollHive reads is accepted, one more is "needs a newer CollHive".
    assert SERVICE_CONTEXT_API_VERSION >= SERVICE_HELPERS_MIN_CONTEXT_API
    newer = _service(HELPERS, context_api=SERVICE_CONTEXT_API_VERSION + 1)
    assert parse_definition_upload(make_zip(newer)).compatible is False


def test_export_then_import_gives_the_same_helpers():
    parsed = parse_definition_upload(make_zip(_workspace(HELPERS)))
    data, files = build_definition_zip(parsed.definition, None, parsed.helper_contents)
    assert {f.path for f in files} >= {"helpers/tools/run.sh", "helpers/lib.py"}
    again = parse_definition_upload(data)
    assert again.helper_contents == parsed.helper_contents
    assert [h.model_dump() for h in again.definition.helpers] == [
        h.model_dump() for h in parsed.definition.helpers
    ]
    # And the export is deterministic.
    assert build_definition_zip(again.definition, None, again.helper_contents)[0] == data


def test_a_service_round_trip_keeps_code_and_helpers():
    parsed = parse_definition_upload(make_zip(_service(HELPERS)))
    data, _ = build_definition_zip(parsed.definition, parsed.source, parsed.helper_contents)
    again = parse_definition_upload(data)
    assert again.source == SERVICE_CODE and again.helper_contents == parsed.helper_contents


def test_a_definition_without_helpers_writes_no_helpers_key():
    parsed = parse_definition_upload(make_zip({"definition.yaml": WORKSPACE_YAML}))
    data, files = build_definition_zip(parsed.definition, None, None)
    assert [f.path for f in files] == ["definition.yaml"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert "helpers" not in yaml.safe_load(archive.read("definition.yaml"))


@pytest.mark.parametrize("name", ["helpers/a.py", "helpers/dir/a.py", "helpers/a/b/c/d.py"])
def test_the_catalogue_index_may_pin_a_helper(name):
    assert IndexFile(path=name, sha256="a" * 64, size=3).path == name


@pytest.mark.parametrize("name", ["helpers/", "helpers/../x", "helpers/a/b/c/d/e.py", "other/a.py"])
def test_the_catalogue_index_refuses_other_folders(name):
    with pytest.raises(ValueError):
        IndexFile(path=name, sha256="a" * 64, size=3)
