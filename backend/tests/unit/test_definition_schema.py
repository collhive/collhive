"""The committed JSON Schema of a definition is the one the Pydantic models generate.
Regenerate with ``make definition-schema``."""

from __future__ import annotations

import json

import jsonschema
import yaml

from backend.definitions.schema import SCHEMA_PATH, schema_text
from backend.tests.unit.test_definition_package import SERVICE_YAML, WORKSPACE_YAML


def test_the_committed_schema_is_up_to_date():
    assert SCHEMA_PATH.read_text(encoding="utf-8") == schema_text(), (
        "backend/definitions/definition.v1.json is out of date: run `make definition-schema`"
    )


def test_the_schema_accepts_the_documents_the_parser_accepts_and_refuses_the_rest():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    for text in (WORKSPACE_YAML, SERVICE_YAML):
        assert not list(validator.iter_errors(yaml.safe_load(text)))
    bad = yaml.safe_load(SERVICE_YAML)
    bad["oauth_client_secret"] = "x"
    assert list(validator.iter_errors(bad))
    bad = yaml.safe_load(WORKSPACE_YAML)
    bad["version"] = "1.2"
    assert list(validator.iter_errors(bad))
    bad = yaml.safe_load(WORKSPACE_YAML)
    bad["kind"] = "widget"
    assert list(validator.iter_errors(bad))
