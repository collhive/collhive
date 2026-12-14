"""A stdio MCP service as a definition: ``runtime: stdio_mcp`` with the
launch spec as the entry file. Parses, satisfies the published JSON Schema, and refuses the
package lists (the spec names the package). Pure."""

from __future__ import annotations

import json

import jsonschema
import pytest
import yaml

from backend.definitions.package import DefinitionError, parse_definition_upload
from backend.definitions.schema import SCHEMA_PATH
from backend.tests.fixtures.definitions import (
    STDIO_FIXTURES,
    fixture_files,
    fixture_zip,
    zip_files,
)


@pytest.mark.parametrize("name", STDIO_FIXTURES)
def test_the_stdio_fixture_parses_and_satisfies_the_json_schema(name):
    parsed = parse_definition_upload(fixture_zip(name))
    assert parsed.compatible
    assert parsed.definition.runtime == "stdio_mcp" and parsed.definition.entry == "launch.yaml"
    assert parsed.source == fixture_files(name)["launch.yaml"].decode()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.validate(yaml.safe_load(fixture_files(name)["definition.yaml"]), schema)


def test_package_lists_are_refused_for_a_stdio_service():
    files = fixture_files(STDIO_FIXTURES[0])
    document = yaml.safe_load(files["definition.yaml"])
    document["pip_packages"] = ["mcp-server-time==2025.7.1"]
    with pytest.raises(DefinitionError) as exc:
        parse_definition_upload(zip_files({**files, "definition.yaml": yaml.safe_dump(document)}))
    assert exc.value.code == "definition_invalid"
    assert "launch spec" in exc.value.message
