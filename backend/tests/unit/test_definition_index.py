"""``index.json`` v1: the catalogue a source serves."""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from backend.constants import DEFINITION_SCHEMA_VERSIONS, SERVICE_CONTEXT_API_VERSION
from backend.definitions.index import (
    CatalogIndexError,
    compare_versions,
    compatibility,
    compatible_versions,
    newer_than,
    parse_index,
    sort_newest_first,
)

SHA = hashlib.sha256(b"x").hexdigest()


def version(v="1.0.0", **kw):
    return {
        "version": v,
        "requires": {"definition_schema": 1, "context_api": 1},
        "path": f"services/smb/{v}",
        "files": [
            {"path": "definition.yaml", "sha256": SHA, "size": 10},
            {"path": "service.py", "sha256": SHA, "size": 20},
        ],
        **kw,
    }


def index(**kw):
    return {
        "index_schema": 1,
        "definitions": [
            {
                "id": "smb",
                "kind": "service",
                "name": "SMB",
                "summary": "s",
                "versions": [version()],
            }
        ],
        **kw,
    }


def parse(doc) -> object:
    return parse_index(json.dumps(doc).encode())


def test_a_valid_index_parses():
    parsed = parse(index())
    assert parsed.definitions[0].versions[0].files[1].path == "service.py"


def test_unknown_fields_are_ignored_for_forward_compatibility():
    doc = index(future_field=1)
    doc["definitions"][0]["versions"][0]["new"] = "x"
    assert parse(doc)


@pytest.mark.parametrize("schema", [2, 0, "1", None, True])
def test_unknown_index_schema_is_refused_by_name(schema):
    with pytest.raises(CatalogIndexError) as err:
        parse(index(index_schema=schema))
    assert err.value.code == "index_schema_unsupported"


def test_not_json_and_not_an_object():
    for data in (b"{", b"[]", b"\xff\xfe", b"null"):
        with pytest.raises(CatalogIndexError) as err:
            parse_index(data)
        assert err.value.code == "index_invalid"


def test_deeply_nested_json_is_a_refusal_not_a_crash():
    with pytest.raises(CatalogIndexError):
        parse_index(b"[" * 100000)


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "a/../b",
        "/abs",
        "a//b",
        "./a",
        "https://evil.example/x",
        "a\\b",
        "a/%2e%2e/b",
        "",
        "a/",
        "x" * 300,
        "a b",
    ],
)
def test_bad_version_paths_are_refused(path):
    doc = index()
    doc["definitions"][0]["versions"][0]["path"] = path
    with pytest.raises(CatalogIndexError) as err:
        parse(doc)
    assert err.value.code == "index_invalid"


@pytest.mark.parametrize("name", ["../service.py", "a/b.py", "/etc/passwd", ".hidden", ""])
def test_bad_file_names_are_refused(name):
    doc = index()
    doc["definitions"][0]["versions"][0]["files"][1]["path"] = name
    with pytest.raises(CatalogIndexError):
        parse(doc)


@pytest.mark.parametrize("sha", ["", "abc", "A" * 64, "g" * 64, SHA + "0", SHA.upper()])
def test_bad_hashes_are_refused(sha):
    doc = index()
    doc["definitions"][0]["versions"][0]["files"][0]["sha256"] = sha
    with pytest.raises(CatalogIndexError):
        parse(doc)


def test_sizes_are_bounded():
    for size in (-1, 10**9):
        doc = index()
        doc["definitions"][0]["versions"][0]["files"][0]["size"] = size
        with pytest.raises(CatalogIndexError):
            parse(doc)
    doc = index()
    doc["definitions"][0]["versions"][0]["files"][0]["size"] = 200 * 1024  # > definition.yaml cap
    with pytest.raises(CatalogIndexError):
        parse(doc)


def test_structure_rules():
    base = index()
    cases = []
    d = copy.deepcopy(base)
    d["definitions"][0]["versions"][0]["files"] = d["definitions"][0]["versions"][0]["files"][1:]
    cases.append(d)  # no definition.yaml
    d = copy.deepcopy(base)
    d["definitions"][0]["versions"][0]["files"].append(
        d["definitions"][0]["versions"][0]["files"][0]
    )
    cases.append(d)  # a file twice
    d = copy.deepcopy(base)
    d["definitions"][0]["versions"].append(version())
    cases.append(d)  # a version twice
    d = copy.deepcopy(base)
    d["definitions"].append(d["definitions"][0])
    cases.append(d)  # a definition twice
    d = copy.deepcopy(base)
    d["definitions"][0]["versions"][0]["version"] = "1.0"
    cases.append(d)  # not semver
    d = copy.deepcopy(base)
    d["definitions"][0]["kind"] = "skill"
    cases.append(d)
    d = copy.deepcopy(base)
    d["definitions"][0]["id"] = "Bad ID"
    cases.append(d)
    d = copy.deepcopy(base)
    d["definitions"][0]["versions"] = []
    cases.append(d)
    for doc in cases:
        with pytest.raises(CatalogIndexError):
            parse(doc)


def test_error_message_never_echoes_the_value():
    doc = index()
    doc["definitions"][0]["versions"][0]["path"] = "../SECRET-VALUE"
    with pytest.raises(CatalogIndexError) as err:
        parse(doc)
    assert "SECRET-VALUE" not in err.value.message


def test_compatibility_by_schema_and_context_api():
    parsed = parse(index())
    v = parsed.definitions[0].versions[0]
    assert compatibility(v) is None
    v.requires.context_api = SERVICE_CONTEXT_API_VERSION + 1
    assert compatibility(v) == "context_api_unsupported"
    v.requires.context_api = None
    v.requires.definition_schema = max(DEFINITION_SCHEMA_VERSIONS) + 1
    assert compatibility(v) == "definition_schema_unsupported"


def test_compatible_versions_are_newest_first_and_skip_incompatible():
    doc = index()
    doc["definitions"][0]["versions"] = [
        version("1.0.0"),
        version("1.2.0"),
        version("2.0.0", requires={"definition_schema": 1, "context_api": 99}),
        version("1.10.0"),
    ]
    got = [v.version for v in compatible_versions(parse(doc).definitions[0])]
    assert got == ["1.10.0", "1.2.0", "1.0.0"]


@pytest.mark.parametrize(
    "a,b,expected",
    [
        ("1.0.0", "1.0.0", 0),
        ("1.0.1", "1.0.0", 1),
        ("1.10.0", "1.9.0", 1),
        ("2.0.0", "10.0.0", -1),
        ("1.0.0-rc.1", "1.0.0", -1),
        ("1.0.0-alpha", "1.0.0-beta", -1),
        ("1.0.0-alpha.2", "1.0.0-alpha.10", -1),
        ("1.0.0-1", "1.0.0-alpha", -1),
        ("1.0.0+build1", "1.0.0+build2", 0),
    ],
)
def test_semver_precedence(a, b, expected):
    assert compare_versions(a, b) == expected
    assert compare_versions(b, a) == -expected


def test_sorting_and_what_counts_as_an_update():
    assert sort_newest_first(["1.0.0", "1.10.0", "1.2.0-rc.1", "1.2.0"]) == [
        "1.10.0",
        "1.2.0",
        "1.2.0-rc.1",
        "1.0.0",
    ]
    assert newer_than("1.1.0", "1.0.0")
    assert not newer_than("1.0.0", "1.0.0")
    assert not newer_than("0.9.0", "1.0.0")
    # A pre-release is not offered over a release...
    assert not newer_than("2.0.0-rc.1", "1.0.0")
    # ...but is over another pre-release.
    assert newer_than("1.0.0-rc.2", "1.0.0-rc.1")


def test_an_older_collhive_marks_a_context_api_2_definition_as_needing_a_newer_one(monkeypatch):
    v = parse(index()).definitions[0].versions[0]
    v.requires.context_api = 2
    assert compatibility(v) is None  # this CollHive provides 2
    monkeypatch.setattr("backend.definitions.index.SERVICE_CONTEXT_API_VERSION", 1)
    assert compatibility(v) == "context_api_unsupported"
    v.requires.context_api = 1
    assert compatibility(v) is None


def test_a_service_entry_at_definition_schema_2_is_not_compatible_but_a_workspace_is():
    v = parse(index()).definitions[0].versions[0]
    v.requires.definition_schema = 2
    assert compatibility(v) is None
    assert compatibility(v, "workspace") is None
    assert compatibility(v, "service") == "definition_schema_unsupported"
