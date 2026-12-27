"""The definition file reader: a zip or a bare yaml, bounded,
safe, and named in every refusal. Pure - no database."""

from __future__ import annotations

import hashlib
import io
import random
import string
import zipfile

import pytest

from backend.constants import (
    DEFINITION_README_MAX_BYTES,
    DEFINITION_UNPACKED_MAX_BYTES,
    DEFINITION_YAML_MAX_BYTES,
    DEFINITION_ZIP_MAX_FILES,
    HELPER_FILE_MAX_BYTES,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_SOURCE_MAX_BYTES,
)
from backend.definitions.errors import DefinitionError
from backend.definitions.package import parse_definition_upload
from backend.schemas.definitions import ServiceDefinition, WorkspaceDefinition

WORKSPACE_YAML = """\
kind: workspace
id: py-tools
name: Python tools
description: Runs python.
version: 1.2.0
requires:
  definition_schema: 1
python_enabled: true
pip_packages:
  - requests>=2
tools:
  - name: hello
    argv_template: [echo, hi]
"""

SERVICE_YAML = """\
kind: service
id: echo-svc
name: Echo
version: 0.1.0
requires:
  definition_schema: 1
  context_api: 1
runtime: python
entry: service.py
network_allowlist: [api.example.com]
secrets: [API_TOKEN]
"""
SERVICE_CODE = "print('hi')\n"


def make_zip(files: dict[str, bytes | str], *, symlinks: tuple[str, ...] = ()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if name in symlinks:
                info.external_attr = 0o120777 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def refused(data: bytes) -> DefinitionError:
    with pytest.raises(DefinitionError) as caught:
        parse_definition_upload(data)
    return caught.value


def test_a_bare_workspace_yaml_parses():
    parsed = parse_definition_upload(WORKSPACE_YAML.encode())
    assert isinstance(parsed.definition, WorkspaceDefinition)
    assert parsed.definition.id == "py-tools"
    assert parsed.definition.tools[0].name == "hello"
    assert [f.path for f in parsed.files] == ["definition.yaml"]
    assert parsed.files[0].sha256 == hashlib.sha256(WORKSPACE_YAML.encode()).hexdigest()
    assert parsed.source is None and parsed.compatible


def test_a_service_zip_parses_with_its_source_and_readme():
    data = make_zip(
        {"definition.yaml": SERVICE_YAML, "service.py": SERVICE_CODE, "README.md": "# Echo\n"}
    )
    parsed = parse_definition_upload(data)
    assert isinstance(parsed.definition, ServiceDefinition)
    assert parsed.source == SERVICE_CODE
    assert sorted(f.path for f in parsed.files) == ["README.md", "definition.yaml", "service.py"]
    assert {f.path: f.size for f in parsed.files}["service.py"] == len(SERVICE_CODE)


def test_a_workspace_zip_with_only_its_yaml_parses():
    parsed = parse_definition_upload(make_zip({"definition.yaml": WORKSPACE_YAML}))
    assert isinstance(parsed.definition, WorkspaceDefinition)


def test_a_bare_service_yaml_is_refused_naming_the_entry_file():
    error = refused(SERVICE_YAML.encode())
    assert (error.code, error.field) == ("entry_file_missing", "entry")
    assert "service.py" in error.message


def test_a_service_zip_without_its_entry_file_is_refused():
    error = refused(make_zip({"definition.yaml": SERVICE_YAML}))
    assert (error.code, error.field) == ("entry_file_missing", "entry")
    assert "service.py" in error.message


def test_a_zip_without_a_definition_is_refused():
    error = refused(make_zip({"service.py": SERVICE_CODE}))
    assert error.code == "definition_file_missing"


def test_a_workspace_zip_with_a_code_file_is_refused():
    error = refused(make_zip({"definition.yaml": WORKSPACE_YAML, "service.py": "x"}))
    assert error.code == "zip_unknown_file"


@pytest.mark.parametrize("name", ["../evil.py", "/abs.py", "a/../../b", "..\\evil.py", "c:\\x.py"])
def test_a_path_that_escapes_is_refused(name):
    error = refused(make_zip({"definition.yaml": SERVICE_YAML, name: "x"}))
    assert error.code == "zip_unsafe_path"


@pytest.mark.parametrize("name", ["sub/service.py", "sub/"])
def test_a_directory_or_nested_file_is_refused(name):
    error = refused(make_zip({"definition.yaml": SERVICE_YAML, name: ""}))
    assert error.code == "zip_directory_entry"


def test_a_symlink_is_refused():
    data = make_zip(
        {"definition.yaml": SERVICE_YAML, "service.py": "/etc/passwd"}, symlinks=("service.py",)
    )
    assert refused(data).code == "zip_symlink"


def test_an_unknown_file_is_refused():
    data = make_zip({"definition.yaml": SERVICE_YAML, "service.py": "x", "extra.sh": "x"})
    error = refused(data)
    assert (error.code, error.field) == ("zip_unknown_file", "extra.sh")


def test_a_duplicate_name_is_refused():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("definition.yaml", SERVICE_YAML)
        with pytest.warns(UserWarning):
            archive.writestr("definition.yaml", SERVICE_YAML)
    assert refused(buffer.getvalue()).code == "zip_duplicate_file"


def test_too_many_files_is_refused():
    files = {f"f{i}.txt": "x" for i in range(DEFINITION_ZIP_MAX_FILES + 1)}
    assert refused(make_zip({"definition.yaml": SERVICE_YAML, **files})).code == (
        "zip_too_many_files"
    )


def test_an_oversize_entry_file_is_refused_on_the_bytes_read():
    big = "a" * (SERVICE_SOURCE_MAX_BYTES + 1)
    error = refused(make_zip({"definition.yaml": SERVICE_YAML, "service.py": big}))
    assert (error.code, error.field) == ("zip_too_large", "service.py")


def test_an_oversize_yaml_is_refused():
    big = "# " + "x" * DEFINITION_YAML_MAX_BYTES
    assert refused((WORKSPACE_YAML + big).encode()).code == "yaml_too_large"
    assert refused(make_zip({"definition.yaml": WORKSPACE_YAML + big})).code == "zip_too_large"


def test_an_oversize_readme_is_refused():
    big = "x" * (DEFINITION_README_MAX_BYTES + 1)
    data = make_zip({"definition.yaml": SERVICE_YAML, "service.py": "x", "README.md": big})
    assert refused(data).code == "zip_too_large"


def test_the_total_unpacked_size_is_bounded():
    # Each file within its own bound (incompressible text, so no ratio), together over the total.
    rng = random.Random(1)

    def noise(size: int) -> str:
        return "".join(rng.choices(string.ascii_letters, k=size))

    files = {
        "definition.yaml": "# " + noise(DEFINITION_YAML_MAX_BYTES - 2),
        "service.py": noise(SERVICE_SOURCE_MAX_BYTES),
        "README.md": noise(DEFINITION_README_MAX_BYTES),
        # The helper files at their own limits (4 x 256 KiB) are part of the total too.
        **{f"helpers/h{n}.txt": noise(HELPER_FILE_MAX_BYTES) for n in range(4)},
    }
    assert sum(len(v) for v in files.values()) > DEFINITION_UNPACKED_MAX_BYTES
    assert refused(make_zip(files)).code == "zip_too_large"


def test_a_compression_bomb_is_refused_by_the_ratio_not_the_declared_size():
    # 200 KiB of a single byte deflates to a few hundred bytes: ratio far over the bound,
    # every size within its limit.
    data = make_zip({"definition.yaml": SERVICE_YAML, "service.py": "a" * 200_000})
    assert len(data) < 2_000
    assert refused(data).code == "zip_ratio_too_high"


def test_not_a_zip_and_not_yaml_is_refused():
    assert refused(b"PK\x03\x04garbage").code == "not_a_zip"
    assert refused(b"").code == "file_missing"
    assert refused(b"\xff\xfe\x00bad").code == "file_not_utf8"


def test_an_encrypted_member_is_refused():
    data = bytearray(make_zip({"definition.yaml": WORKSPACE_YAML}))
    # Set the encryption bit in both the local and central headers.
    for marker in (b"PK\x03\x04", b"PK\x01\x02"):
        at = data.index(marker)
        offset = 6 if marker == b"PK\x03\x04" else 8
        data[at + offset] |= 0x01
    assert refused(bytes(data)).code == "zip_encrypted"


def test_invalid_yaml_and_a_non_mapping_are_refused():
    assert refused(b"a: [unclosed").code == "yaml_invalid"
    assert refused(b"- just\n- a list\n").code == "definition_invalid"


def test_yaml_aliases_and_duplicate_keys_are_refused():
    bomb = "a: &a [1,2,3]\nb: *a\n"
    assert refused(bomb.encode()).code == "yaml_aliases_unsupported"
    assert refused((WORKSPACE_YAML + "id: other\n").encode()).code == "yaml_invalid"


def test_python_object_tags_are_not_constructed():
    error = refused(b"kind: !!python/object/apply:os.system ['echo hi']\n")
    assert error.code == "yaml_invalid"


def test_an_unknown_definition_schema_is_refused():
    text = WORKSPACE_YAML.replace("definition_schema: 1", "definition_schema: 4")
    error = refused(text.encode())
    assert (error.code, error.field) == (
        "definition_schema_unsupported",
        "requires.definition_schema",
    )


def test_a_service_reads_only_definition_schema_1():
    # Schema 2 is a workspace with a live view; a service declares its newer features through
    # its context API.
    text = SERVICE_YAML.replace("definition_schema: 1", "definition_schema: 2")
    error = refused(make_zip({"definition.yaml": text, "service.py": SERVICE_CODE}))
    assert (error.code, error.field) == (
        "definition_schema_unsupported",
        "requires.definition_schema",
    )


def test_a_newer_context_api_parses_but_is_incompatible():
    text = SERVICE_YAML.replace("context_api: 1", f"context_api: {SERVICE_CONTEXT_API_VERSION + 1}")
    parsed = parse_definition_upload(make_zip({"definition.yaml": text, "service.py": "x"}))
    assert not parsed.compatible
    assert parsed.incompatible.code == "context_api_unsupported"
    assert parsed.incompatible.field == "requires.context_api"


@pytest.mark.parametrize(
    "extra",
    [
        "oauth_client_secret: abc\n",
        "oauth_client_id: abc\n",
        "api_key: abc\n",
        "static_api_key: abc\n",
        "enabled: true\n",
    ],
)
def test_a_field_a_definition_never_holds_is_refused_by_name(extra):
    error = refused(make_zip({"definition.yaml": SERVICE_YAML + extra, "service.py": "x"}))
    assert error.code == "forbidden_field"
    assert error.field == extra.split(":")[0]
    assert "abc" not in error.message


def test_secret_values_are_refused_and_never_echoed():
    text = SERVICE_YAML.replace("secrets: [API_TOKEN]", "secrets:\n  API_TOKEN: hunter2")
    error = refused(make_zip({"definition.yaml": text, "service.py": "x"}))
    assert (error.code, error.field) == ("forbidden_field", "secrets")
    assert "hunter2" not in error.message


def test_an_unknown_field_and_a_bad_value_name_their_path():
    error = refused((WORKSPACE_YAML + "surprise: 1\n").encode())
    assert (error.code, error.field) == ("unknown_field", "surprise")
    error = refused(WORKSPACE_YAML.replace("name: hello", "name: hello\n    wat: 1").encode())
    assert (error.code, error.field) == ("unknown_field", "tools[0].wat")
    error = refused(WORKSPACE_YAML.replace("version: 1.2.0", "version: 1.2").encode())
    assert (error.code, error.field) == ("definition_invalid", "version")
    error = refused(WORKSPACE_YAML.replace("kind: workspace", "kind: widget").encode())
    assert (error.code, error.field) == ("definition_invalid", "kind")
    error = refused(
        WORKSPACE_YAML.replace("argv_template: [echo, hi]", "argv_template: 5").encode()
    )
    assert error.field == "tools[0].argv_template"


def test_a_workspace_with_a_context_api_and_a_service_without_are_refused():
    text = WORKSPACE_YAML.replace("definition_schema: 1", "definition_schema: 1\n  context_api: 1")
    assert refused(text.encode()).field == "requires"
    text = SERVICE_YAML.replace("  context_api: 1\n", "")
    assert refused(make_zip({"definition.yaml": text, "service.py": "x"})).field == "requires"


def test_a_secret_name_that_is_not_a_name_is_refused():
    text = SERVICE_YAML.replace("secrets: [API_TOKEN]", "secrets: [lower_case]")
    error = refused(make_zip({"definition.yaml": text, "service.py": "x"}))
    assert (error.code, error.field) == ("definition_invalid", "secrets[0]")


def test_a_reserved_or_unsafe_entry_name_is_refused():
    for entry in ("definition.yaml", "README.md", "../x.py", "a/b.py"):
        text = SERVICE_YAML.replace("entry: service.py", f"entry: {entry}")
        error = refused(make_zip({"definition.yaml": text, "service.py": "x"}))
        assert error.field == "entry", entry


def test_a_huge_integer_is_a_named_refusal_not_a_crash():
    huge = "9" * 5000
    for text in (
        WORKSPACE_YAML + f"max_instances: {huge}\n",
        WORKSPACE_YAML.replace("definition_schema: 1", f"definition_schema: {huge}"),
    ):
        error = refused(text.encode())
        assert error.code == "yaml_invalid"
        assert "9999" not in error.message


def test_dates_are_plain_strings_and_an_invalid_one_is_not_a_crash():
    for value in ("2020-13-45", "2020-01-02", "2020-01-02 10:00:00"):
        parsed = parse_definition_upload(
            WORKSPACE_YAML.replace("description: Runs python.", f"description: {value}").encode()
        )
        assert parsed.definition.description == value


# --- a data folder needs context API 2 -------------------------------------------------------

STORAGE_BLOCK = "storage:\n  enabled: true\n  size_mb: 64\n"


def _with_storage(context_api: int, block: str = STORAGE_BLOCK) -> bytes:
    text = SERVICE_YAML.replace("context_api: 1", f"context_api: {context_api}") + block
    return make_zip({"definition.yaml": text, "service.py": SERVICE_CODE})


@pytest.mark.parametrize("block", [STORAGE_BLOCK, "storage:\n  enabled: false\n"])
def test_a_service_with_storage_that_requires_context_api_1_is_refused(block):
    with pytest.raises(DefinitionError) as refused_error:
        parse_definition_upload(_with_storage(1, block))
    error = refused_error.value
    assert (error.code, error.field) == ("definition_invalid", "requires.context_api")
    assert "must be 2 or more for a service with storage" in error.message


def test_a_service_with_storage_that_requires_context_api_2_is_accepted():
    parsed = parse_definition_upload(_with_storage(2))
    assert parsed.compatible and parsed.definition.storage.enabled is True


def test_a_service_without_storage_may_still_require_context_api_1():
    parsed = parse_definition_upload(
        make_zip({"definition.yaml": SERVICE_YAML, "service.py": SERVICE_CODE})
    )
    assert parsed.compatible and parsed.definition.storage is None
