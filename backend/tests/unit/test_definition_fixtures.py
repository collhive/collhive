"""The example definitions parse, satisfy the published JSON Schema, and
feed the end-to-end conformance test's loader."""

from __future__ import annotations

import json

import jsonschema
import pytest
import yaml

from backend.definitions.package import parse_definition_upload
from backend.definitions.schema import SCHEMA_PATH
from backend.tests.fixtures.definitions import (
    SERVICE_FIXTURES,
    WORKSPACE_FIXTURES,
    fixture_files,
    fixture_zip,
)
from backend.tests.fixtures.service_targets import EXAMPLE_INTRANET, load_definition


@pytest.mark.parametrize("name", [*SERVICE_FIXTURES, *WORKSPACE_FIXTURES])
def test_a_fixture_parses_and_satisfies_the_json_schema(name):
    parsed = parse_definition_upload(fixture_zip(name))
    assert parsed.compatible
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    document = yaml.safe_load(fixture_files(name)["definition.yaml"])
    jsonschema.validate(document, schema)


def test_the_conformance_loader_reads_a_fixture_through_the_parser():
    body, source = load_definition("intranet_docs_py", {EXAMPLE_INTRANET: "10.0.0.5:9000"})
    assert body.network_allowlist == ["10.0.0.5:9000"]
    assert body.enabled is True and body.runtime == "python"
    assert source == body.source
    assert EXAMPLE_INTRANET not in source
