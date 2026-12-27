"""The one helper-file validator: every path rule, the limits, text only."""

from __future__ import annotations

import pytest

from backend.constants import (
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    HELPER_FILES_MAX_TOTAL_BYTES,
    HELPER_PATH_MAX_LENGTH,
)
from backend.environments import helper_files as rules
from backend.environments.helper_files import HelperFileError


def _file(path: str, content: str = "x", executable: bool = False) -> dict:
    return {"path": path, "content": content, "executable": executable}


def _rule(call) -> str:
    with pytest.raises(HelperFileError) as caught:
        call()
    return caught.value.rule


@pytest.mark.parametrize(
    "path",
    ["a.py", "tools/convert.py", "a/b/c/d.txt", "My-File_1.2.sh", "x" * HELPER_PATH_MAX_LENGTH],
)
def test_valid_paths(path):
    assert rules.check_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/abs.py",
        "a//b.py",
        "a/",
        "./a.py",
        "../a.py",
        "a/../b.py",
        ".hidden",
        "dir/.hidden",
        "a/b/c/d/e.py",  # five segments
        "has space.py",
        "ünï.py",
        "back\\slash.py",
        "x" * (HELPER_PATH_MAX_LENGTH + 1),
        None,
        7,
    ],
)
def test_invalid_paths(path):
    assert _rule(lambda: rules.check_path(path)) == "path_invalid"


@pytest.mark.parametrize("path", ["definition.yaml", "README.md", "Definition.YAML", "readme.md"])
def test_the_definitions_own_names_are_reserved(path):
    assert _rule(lambda: rules.check_path(path)) == "path_reserved"


def test_a_nested_path_with_a_reserved_name_is_fine():
    assert rules.check_path("docs/README.md") == "docs/README.md"


def test_a_services_entry_file_is_reserved_for_its_runtime():
    assert rules.reserved_for_runtime("python") == ("service.py",)
    assert rules.reserved_for_runtime("node") == ("service.mjs",)
    assert rules.reserved_for_runtime(None) == ()
    assert _rule(lambda: rules.check_path("service.py", reserved=("service.py",))) == (
        "path_reserved"
    )
    assert rules.check_path("service.py") == "service.py"  # a workspace may have it


def test_paths_are_unique_ignoring_case():
    assert _rule(lambda: rules.check_helpers([_file("a.py"), _file("A.PY")])) == "duplicate"


def test_no_path_is_a_folder_of_another():
    assert _rule(lambda: rules.check_helpers([_file("a"), _file("a/b.py")])) == "folder_conflict"
    assert _rule(lambda: rules.check_helpers([_file("A/b/c"), _file("a/b")])) == "folder_conflict"


def test_the_list_is_normalised_and_sorted():
    out = rules.check_helpers([{"path": "b.py", "content": "1"}, _file("a.py", "2", True)])
    assert out == [_file("a.py", "2", True), _file("b.py", "1", False)]


def test_the_count_limit():
    assert len(rules.check_helpers([_file(f"f{n}") for n in range(HELPER_FILES_MAX_COUNT)])) == 32
    over = [_file(f"f{n}") for n in range(HELPER_FILES_MAX_COUNT + 1)]
    assert _rule(lambda: rules.check_helpers(over)) == "too_many"


def test_the_per_file_limit():
    rules.check_helpers([_file("a", "x" * HELPER_FILE_MAX_BYTES)])
    assert _rule(lambda: rules.check_helpers([_file("a", "x" * (HELPER_FILE_MAX_BYTES + 1))])) == (
        "file_too_large"
    )


def test_the_limit_counts_bytes_not_characters():
    # 'é' is two bytes: 131072 of them are exactly 256 KiB, one more is over.
    rules.check_helpers([_file("a", "é" * (HELPER_FILE_MAX_BYTES // 2))])
    over = "é" * (HELPER_FILE_MAX_BYTES // 2) + "x"
    assert _rule(lambda: rules.check_helpers([_file("a", over)])) == "file_too_large"


def test_the_total_limit():
    each = HELPER_FILES_MAX_TOTAL_BYTES // 4
    rules.check_helpers([_file(f"f{n}", "x" * each) for n in range(4)])
    over = [_file(f"f{n}", "x" * each) for n in range(4)] + [_file("one-more")]
    assert _rule(lambda: rules.check_helpers(over)) == "total_too_large"


@pytest.mark.parametrize("content", ["a\x00b", b"bytes", None, 5])
def test_only_text_content(content):
    assert _rule(lambda: rules.check_helpers([_file("a", content)])) == "not_text"


def test_binary_bytes_are_refused_naming_the_file():
    with pytest.raises(HelperFileError) as caught:
        rules.decode_text("img/logo.png", b"\x89PNG\r\n\x1a\n\x00\x00")
    assert caught.value.rule == "not_text"
    assert "img/logo.png" in caught.value.message
    with pytest.raises(HelperFileError) as caught:
        rules.decode_text("bad.txt", b"\xff\xfe not utf8")
    assert caught.value.rule == "not_text"


def test_decode_text_reads_utf8():
    assert rules.decode_text("a.txt", "héllo\n".encode()) == "héllo\n"


def test_executable_must_be_a_boolean():
    bad = [{"path": "a", "content": "x", "executable": "yes"}]
    assert _rule(lambda: rules.check_helpers(bad)) == "executable_invalid"


def test_the_refusal_names_the_file_and_maps_to_a_field_and_code():
    files = [_file("ok.py"), _file(".bad")]
    with pytest.raises(HelperFileError) as caught:
        rules.check_helpers(files)
    error = caught.value
    assert ".bad" in error.message
    assert rules.refusal_field(error, files) == "helper_files[1]"
    assert rules.refusal_code(error) == "helper_path_invalid"
    assert rules.refusal_code(error) in rules.REFUSAL_CODES


def test_payload_and_summary_never_depend_on_order_and_hold_no_content():
    a, b = _file("a.py", "1"), _file("b.py", "2", True)
    assert rules.helpers_payload([a, b]) == rules.helpers_payload([b, a])
    payload = rules.helpers_payload([a, b])
    assert payload[1] == {"path": "b.py", "sha256": rules.sha256_of("2"), "executable": True}
    for view in (rules.summary([a, b]), rules.audit_summary([a, b])):
        assert all("content" not in entry for entry in view)
        assert [e["size"] for e in view] == [1, 1]


def test_the_entry_file_is_reserved_as_a_first_folder_too():
    # ``service.py/x.txt`` would need the entry file to be a folder: refused for that runtime.
    reserved = rules.reserved_for_runtime("python")
    assert _rule(lambda: rules.check_path("service.py/x.txt", reserved=reserved)) == "path_reserved"
    assert _rule(lambda: rules.check_path("Service.PY/a/b", reserved=reserved)) == "path_reserved"
    assert rules.check_path("sub/service.py", reserved=reserved) == "sub/service.py"
    assert rules.check_path("service.py/x.txt") == "service.py/x.txt"  # a workspace has no entry
    # The definition's own names stay reserved only as a whole path.
    assert rules.check_path("README.md/x.txt") == "README.md/x.txt"


@pytest.mark.parametrize("char", ["\x01", "\x08", "\x0b", "\x0c", "\x1b", "\x1f", "\x7f"])
def test_control_characters_are_not_text(char):
    # They JSON-escape to six bytes each: 1 MiB of them would overrun the runner's request cap.
    with pytest.raises(HelperFileError) as caught:
        rules.check_helpers([_file("a.txt", f"ok{char}ok")])
    assert caught.value.rule == "not_text" and "a.txt" in caught.value.message
    assert "control character" in caught.value.message


def test_tab_newline_and_carriage_return_are_text():
    assert rules.check_helpers([_file("a.txt", "a\tb\r\nc\n")])[0]["content"] == "a\tb\r\nc\n"


def test_a_full_list_of_allowed_text_stays_under_the_runners_request_cap():
    import json

    from backend.constants import SANDBOX_RUNNER_MAX_JSON_BYTES

    worst = '"' * (HELPER_FILE_MAX_BYTES // 4)  # quotes escape to two bytes each
    files = [_file(f"f{n}", worst) for n in range(4)]
    rules.check_helpers(files)
    assert len(json.dumps(files)) < SANDBOX_RUNNER_MAX_JSON_BYTES
