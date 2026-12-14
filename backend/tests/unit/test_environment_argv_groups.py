"""Structured argv templates: the save-time rules
for tokens and "only when" groups, and the per-parameter
``x-collhive-allow-leading-dash`` keyword (``backend/environments/
validation.py``) — pure, no database.

``backend/tests/fixtures/argv_template_cases.json`` is the client-server
differential: the same cases run here through ``validate_tools`` and in
``apps/admin/lib/executionEnvironments.test.ts`` through the client mirror,
and both sides must refuse each at the same field (or both accept it).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from backend.constants import ENVIRONMENT_ARGV_MAX_TOKENS
from backend.environments.validation import (
    ALLOW_LEADING_DASH_KEYWORD,
    EnvironmentDefinitionError,
    ToolDefinition,
    argv_program,
    argv_token_count,
    validate_tools,
)

_CASES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "argv_template_cases.json"
_CASES: list[dict[str, Any]] = json.loads(_CASES_PATH.read_text())["cases"]


def _tool(input_schema: Any, argv_template: Any) -> ToolDefinition:
    return ToolDefinition(
        name="t",
        description="",
        input_schema=input_schema,
        argv_template=argv_template,
        timeout_seconds=60,
        read_only=False,
        destructive=False,
    )


def _error(input_schema: Any, argv_template: Any) -> EnvironmentDefinitionError:
    with pytest.raises(EnvironmentDefinitionError) as exc_info:
        validate_tools([_tool(input_schema, argv_template)])
    return exc_info.value


@pytest.mark.parametrize("case", _CASES, ids=[c["label"] for c in _CASES])
def test_shared_cases_refused_at_the_same_field_as_the_client(case):
    if case["error"] is None:
        validate_tools([_tool(case["input_schema"], case["argv_template"])])
        return
    err = _error(case["input_schema"], case["argv_template"])
    assert (err.code, err.field) == (case["error"]["code"], case["error"]["field"])


def test_the_shared_cases_cover_every_new_refusal_code():
    codes = {c["error"]["code"] for c in _CASES if c["error"]}
    assert {
        "argv_program_templated",
        "argv_group_invalid",
        "argv_group_condition_unknown",
        "argv_group_condition_required",
        "argv_boolean_placeholder",
        "argv_parameter_unused",
        "argv_template_invalid",
    } <= codes


_FLAG = {"type": "object", "properties": {"f": {"type": "boolean"}}}


@pytest.mark.parametrize(
    "group",
    [
        {"when": "f"},  # no tokens
        {"tokens": ["-v"]},  # no condition
        {"when": "f", "tokens": "-v"},  # tokens not a list
        {"when": "f", "tokens": ["-v", 3]},  # a non-string token
        {"when": 1, "tokens": ["-v"]},  # a non-string condition
        {"when": "f", "tokens": ["-v"], "if_true": False},  # an unknown key
        {"when": "f", "tokens": [{"when": "f", "tokens": ["-v"]}]},  # nested
    ],
)
def test_a_malformed_or_nested_group_is_refused(group):
    err = _error(_FLAG, ["x", group])
    assert (err.code, err.field) == ("argv_group_invalid", "tools[0].argv_template[1]")


@pytest.mark.parametrize("item", [3, None, ["a"], True])
def test_an_item_that_is_neither_a_token_nor_a_group_is_refused(item):
    err = _error(_FLAG, ["x", item, {"when": "f", "tokens": ["-v"]}])
    assert (err.code, err.field) == ("argv_template_invalid", "tools[0].argv_template")


def test_a_group_never_stands_first_even_when_well_formed():
    err = _error(_FLAG, [{"when": "f", "tokens": ["ls"]}])
    assert (err.code, err.field) == ("argv_program_templated", "tools[0].argv_template[0]")


def test_the_token_bound_counts_group_tokens():
    half = ENVIRONMENT_ARGV_MAX_TOKENS // 2
    fits = ["x", *["a"] * (half - 1), {"when": "f", "tokens": ["b"] * half}]
    assert argv_token_count(fits) == ENVIRONMENT_ARGV_MAX_TOKENS
    validate_tools([_tool(_FLAG, fits)])
    over = [*fits[:-1], {"when": "f", "tokens": ["b"] * (half + 1)}]
    err = _error(_FLAG, over)
    assert (err.code, err.field) == ("argv_template_invalid", "tools[0].argv_template")
    assert str(ENVIRONMENT_ARGV_MAX_TOKENS + 1) in err.message


def test_a_boolean_used_as_a_condition_counts_as_used():
    validate_tools([_tool(_FLAG, ["x", {"when": "f", "tokens": ["--flag"]}])])
    err = _error(_FLAG, ["x"])
    assert (err.code, err.field) == ("argv_parameter_unused", "tools[0].argv_template")
    assert "group" in err.message


def test_a_boolean_placeholder_is_refused_naming_the_parameter():
    err = _error(_FLAG, ["x", "--flag={f}"])
    assert err.code == "argv_boolean_placeholder"
    assert "'f'" in err.message


def test_a_condition_on_a_required_string_is_refused_but_on_a_required_boolean_is_not():
    schema = {
        "type": "object",
        "properties": {"s": {"type": "string"}, "b": {"type": "boolean"}},
        "required": ["s", "b"],
    }
    validate_tools([_tool(schema, ["x", "{s}", {"when": "b", "tokens": ["-b"]}])])
    err = _error(
        schema, ["x", "{s}", {"when": "s", "tokens": ["-s"]}, {"when": "b", "tokens": ["-b"]}]
    )
    assert (err.code, err.field) == (
        "argv_group_condition_required",
        "tools[0].argv_template[2].when",
    )


def test_argv_program_reads_the_first_token():
    assert argv_program(["jq", {"when": "f", "tokens": ["-r"]}]) == "jq"
    for bad in ([], [{"when": "f", "tokens": ["jq"]}]):
        with pytest.raises(ValueError):
            argv_program(bad)


# ---------------------------------------------------------------------------
# x-collhive-allow-leading-dash
# ---------------------------------------------------------------------------


def _schema_with(prop: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": {"p": prop}}


@pytest.mark.parametrize("value", [True, False])
def test_allow_leading_dash_is_accepted_on_a_string(value):
    validate_tools(
        [_tool(_schema_with({"type": "string", ALLOW_LEADING_DASH_KEYWORD: value}), ["x", "{p}"])]
    )


@pytest.mark.parametrize(
    ("prop", "message_part"),
    [
        ({"type": "string", ALLOW_LEADING_DASH_KEYWORD: "yes"}, "not true or false"),
        ({"type": "string", ALLOW_LEADING_DASH_KEYWORD: 1}, "not true or false"),
        ({"type": "integer", ALLOW_LEADING_DASH_KEYWORD: True}, "strings only"),
        ({"type": "number", ALLOW_LEADING_DASH_KEYWORD: False}, "strings only"),
    ],
)
def test_allow_leading_dash_must_be_a_boolean_on_a_string(prop, message_part):
    argv = ["x", "{p}"]
    err = _error(_schema_with(prop), argv)
    assert (err.code, err.field) == (
        "input_schema_property_invalid",
        "tools[0].input_schema.properties.p",
    )
    assert message_part in err.message


def test_allow_leading_dash_on_a_boolean_is_refused():
    err = _error(
        _schema_with({"type": "boolean", ALLOW_LEADING_DASH_KEYWORD: True}),
        ["x", {"when": "p", "tokens": ["-p"]}],
    )
    assert err.code == "input_schema_property_invalid"


# ---------------------------------------------------------------------------
# Dashed defaults / allowed values, and the model's schema
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "string", "default": "-v"},
        {"type": "string", "enum": ["a", "-b"]},
        {"type": "string", "enum": ["--x"], ALLOW_LEADING_DASH_KEYWORD: False},
    ],
)
def test_a_dashed_default_or_allowed_value_needs_the_keyword(prop):
    err = _error(_schema_with(prop), ["x", "{p}"])
    assert (err.code, err.field) == (
        "input_schema_value_leading_dash",
        "tools[0].input_schema.properties.p",
    )
    assert ALLOW_LEADING_DASH_KEYWORD in err.message
    validate_tools([_tool(_schema_with({**prop, ALLOW_LEADING_DASH_KEYWORD: True}), ["x", "{p}"])])


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "integer", "default": -1, "enum": [-1, 2]},
        {"type": "number", "default": -0.5},
        {"type": "string", "default": "a-b", "enum": ["a-b", " -x"]},
    ],
)
def test_the_dash_rule_is_strings_only_and_looks_at_the_first_character(prop):
    validate_tools([_tool(_schema_with(prop), ["x", "{p}"])])


def test_the_model_never_sees_collhive_keywords_but_they_stay_stored():
    from dataclasses import dataclass

    from backend.environments.manifest import environment_manifest

    schema = {
        "type": "object",
        "x-collhive-future": 1,
        "properties": {
            "p": {"type": "string", ALLOW_LEADING_DASH_KEYWORD: True, "description": "d"},
            "q": {"type": "integer"},
        },
        "required": ["p"],
    }

    @dataclass
    class _Declared:
        name: str = "t"
        description: str = ""
        input_schema: dict = None  # type: ignore[assignment]
        read_only: bool = False
        destructive: bool = False
        position: int = 0

    stored = json.loads(json.dumps(schema))
    manifest = environment_manifest(
        display_name="E", exec_tool_enabled=False, tools=[_Declared(input_schema=stored)]
    )
    [entry] = [t for t in manifest["tools"] if t["name"] == "t"]
    assert entry["inputSchema"] == {
        "type": "object",
        "properties": {"p": {"type": "string", "description": "d"}, "q": {"type": "integer"}},
        "required": ["p"],
    }
    assert stored == schema  # the stored schema is untouched
