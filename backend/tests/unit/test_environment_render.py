"""``backend/environments/render.py::render_argv``:
every rule of the 2026-10-13 argv-rendering decision, table-driven. Pure,
no database."""

from __future__ import annotations

from typing import Any

import pytest

from backend.environments.render import ArgvRenderError, format_number, render_argv
from backend.environments.validation import ALLOW_LEADING_DASH_KEYWORD

# The decision's worked example: `convert` with a required input/output, an
# optional width written inside a token, an optional quality whose flag
# must not dangle, and a boolean that adds a bare flag.
_CONVERT = {
    "type": "object",
    "properties": {
        "input": {"type": "string"},
        "output": {"type": "string"},
        "width": {"type": "integer", "default": 800},
        "quality": {"type": "integer"},
        "strip": {"type": "boolean"},
        "dpi": {"type": "number"},
    },
    "required": ["input", "output"],
}
_CONVERT_ARGV: list[Any] = [
    "convert",
    "{input}",
    "-resize",
    "{width}x",
    {"when": "quality", "tokens": ["-quality", "{quality}"]},
    {"when": "strip", "tokens": ["--strip"]},
    {"when": "dpi", "tokens": ["-density", "{dpi}"]},
    "{output}",
]

_BASE = {"input": "in.png", "output": "out.jpg"}


@pytest.mark.parametrize(
    ("label", "args", "expected"),
    [
        (
            "groups left out; an omitted optional outside a group takes its default",
            _BASE,
            ["convert", "in.png", "-resize", "800x", "out.jpg"],
        ),
        (
            "a group on an optional parameter is included when it is given",
            {**_BASE, "quality": 85},
            ["convert", "in.png", "-resize", "800x", "-quality", "85", "out.jpg"],
        ),
        (
            "a given value wins over the default",
            {**_BASE, "width": 1024},
            ["convert", "in.png", "-resize", "1024x", "out.jpg"],
        ),
        (
            "a boolean group is included when true",
            {**_BASE, "strip": True},
            ["convert", "in.png", "-resize", "800x", "--strip", "out.jpg"],
        ),
        (
            "a boolean group is left out when false",
            {**_BASE, "strip": False},
            ["convert", "in.png", "-resize", "800x", "out.jpg"],
        ),
        (
            "an explicit null is an omitted argument",
            {**_BASE, "quality": None, "width": None},
            ["convert", "in.png", "-resize", "800x", "out.jpg"],
        ),
        (
            "one item is one token: spaces and shell characters stay inside it",
            {"input": "my file; rm -rf /.png", "output": "a b|c"},
            ["convert", "my file; rm -rf /.png", "-resize", "800x", "a b|c"],
        ),
        (
            "a number renders as its shortest exact decimal",
            {**_BASE, "dpi": 1.5},
            ["convert", "in.png", "-resize", "800x", "-density", "1.5", "out.jpg"],
        ),
        (
            "a whole number given as 800.0 to an integer renders as 800",
            {**_BASE, "width": 800.0},
            ["convert", "in.png", "-resize", "800x", "out.jpg"],
        ),
        (
            "unknown arguments are not the renderer's concern",
            {**_BASE, "extra": "-x"},
            ["convert", "in.png", "-resize", "800x", "out.jpg"],
        ),
    ],
)
def test_render(label, args, expected):
    assert render_argv(_CONVERT_ARGV, _CONVERT, args) == expected


@pytest.mark.parametrize(
    ("label", "schema", "template", "args", "expected"),
    [
        (
            "a boolean group with no argument takes the default true",
            {"type": "object", "properties": {"v": {"type": "boolean", "default": True}}},
            ["x", {"when": "v", "tokens": ["-v"]}],
            {},
            ["x", "-v"],
        ),
        (
            "a boolean group with no argument and no default is left out",
            {"type": "object", "properties": {"v": {"type": "boolean"}}},
            ["x", {"when": "v", "tokens": ["-v"]}],
            {},
            ["x"],
        ),
        (
            "an optional group is included only when given, never by its default",
            {"type": "object", "properties": {"q": {"type": "integer", "default": 5}}},
            ["x", {"when": "q", "tokens": ["-q", "{q}"]}],
            {},
            ["x"],
        ),
        (
            "a placeholder renders inside a token, braces escaped",
            {"type": "object", "properties": {"p": {"type": "string"}}},
            ["x", "--out={p}.{{json}}"],
            {"p": "a"},
            ["x", "--out=a.{json}"],
        ),
        (
            "a leading '-' is allowed where the parameter allows it",
            {
                "type": "object",
                "properties": {"e": {"type": "string", ALLOW_LEADING_DASH_KEYWORD: True}},
            },
            ["x", "{e}"],
            {"e": "-n"},
            ["x", "-n"],
        ),
        (
            "an empty string is still one (empty) token",
            {"type": "object", "properties": {"p": {"type": "string"}}},
            ["x", "{p}"],
            {"p": ""},
            ["x", ""],
        ),
        (
            "a negative number is a number, not a string",
            {"type": "object", "properties": {"n": {"type": "integer"}}},
            ["x", "{n}"],
            {"n": -3},
            ["x", "-3"],
        ),
    ],
)
def test_render_rules(label, schema, template, args, expected):
    assert render_argv(template, schema, args) == expected


@pytest.mark.parametrize(
    ("label", "schema", "template", "args", "code", "parameter"),
    [
        (
            "an omitted optional outside a group with no default is refused",
            _CONVERT,
            _CONVERT_ARGV + ["{quality}"],
            _BASE,
            "missing_value",
            "quality",
        ),
        (
            "an omitted required parameter is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {"input": "in.png"},
            "missing_value",
            "output",
        ),
        (
            "a group's other placeholder, omitted with no default, is refused",
            {
                "type": "object",
                "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
            },
            ["x", {"when": "a", "tokens": ["{a}", "{b}"]}],
            {"a": "1"},
            "missing_value",
            "b",
        ),
        (
            "a string starting with '-' is refused by default",
            _CONVERT,
            _CONVERT_ARGV,
            {"input": "-rf", "output": "o"},
            "leading_dash",
            "input",
        ),
        (
            "the leading-dash rule applies to the value inside a longer token",
            {"type": "object", "properties": {"p": {"type": "string"}}},
            ["x", "--out={p}"],
            {"p": "-x"},
            "leading_dash",
            "p",
        ),
        (
            "an explicit false keeps the leading-dash refusal",
            {
                "type": "object",
                "properties": {"p": {"type": "string", ALLOW_LEADING_DASH_KEYWORD: False}},
            },
            ["x", "{p}"],
            {"p": "--help"},
            "leading_dash",
            "p",
        ),
        (
            "a default starting with '-' is refused like a given value",
            {"type": "object", "properties": {"p": {"type": "string", "default": "-v"}}},
            ["x", "{p}"],
            {},
            "leading_dash",
            "p",
        ),
        (
            "a string for an integer is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "width": "800"},
            "wrong_type",
            "width",
        ),
        (
            "a fraction for an integer is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "width": 800.5},
            "wrong_type",
            "width",
        ),
        (
            "a boolean for an integer is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "width": True},
            "wrong_type",
            "width",
        ),
        (
            "a number for a string is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "input": 3},
            "wrong_type",
            "input",
        ),
        (
            "a non-finite number is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "dpi": float("inf")},
            "wrong_type",
            "dpi",
        ),
        (
            "a non-boolean group condition on a boolean is refused",
            _CONVERT,
            _CONVERT_ARGV,
            {**_BASE, "strip": "yes"},
            "wrong_type",
            "strip",
        ),
        (
            "a boolean placeholder (refused at save) is refused here too",
            {"type": "object", "properties": {"f": {"type": "boolean"}}},
            ["x", "{f}"],
            {"f": True},
            "template_invalid",
            "f",
        ),
        (
            "a placeholder naming no parameter is refused",
            {"type": "object", "properties": {}},
            ["x", "{ghost}"],
            {},
            "template_invalid",
            "ghost",
        ),
        (
            "a group as the program is refused",
            {"type": "object", "properties": {"f": {"type": "boolean"}}},
            [{"when": "f", "tokens": ["ls"]}],
            {"f": True},
            "template_invalid",
            None,
        ),
    ],
)
def test_render_refusals(label, schema, template, args, code, parameter):
    with pytest.raises(ArgvRenderError) as exc_info:
        render_argv(template, schema, args)
    assert (exc_info.value.code, exc_info.value.parameter) == (code, parameter)
    if parameter:
        assert repr(parameter) in exc_info.value.message


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (800, "800"),
        (-3, "-3"),
        (10**30, "1000000000000000000000000000000"),
        (1.5, "1.5"),
        (2.0, "2"),
        (0.0, "0"),
        (-0.0, "0"),
        (0.1, "0.1"),
        (1 / 3, "0.3333333333333333"),
        (1e20, "100000000000000000000"),
        (1e21, "1000000000000000000000"),
        (1e-7, "0.0000001"),
        (-2.5e-3, "-0.0025"),
        (123456.789, "123456.789"),
    ],
)
def test_number_format_is_the_shortest_exact_decimal_never_an_exponent(value, text):
    assert format_number(value) == text
    assert "e" not in text.lower()
    # It reads back as exactly the same value.
    assert (int(text) if isinstance(value, int) else float(text)) == value


def test_render_is_pure_and_never_mutates_its_inputs():
    import copy

    template, schema, args = (
        copy.deepcopy(_CONVERT_ARGV),
        copy.deepcopy(_CONVERT),
        {**_BASE, "quality": 85},
    )
    before = copy.deepcopy((template, schema, args))
    first = render_argv(template, schema, args)
    assert render_argv(template, schema, args) == first
    assert (template, schema, args) == before


# --- huge integers and a stored template's shape -----------------


@pytest.mark.parametrize("json_type", ["integer", "number"])
def test_a_huge_integer_renders_exactly_never_through_a_float(json_type):
    schema = {"type": "object", "properties": {"n": {"type": json_type}}}
    assert render_argv(["x", "{n}"], schema, {"n": 10**400}) == ["x", "1" + "0" * 400]
    assert render_argv(["x", "{n}"], schema, {"n": -(2**64) - 1}) == ["x", "-18446744073709551617"]


@pytest.mark.parametrize("json_type", ["integer", "number"])
def test_an_integer_too_large_to_format_is_a_typed_refusal(json_type):
    """Python refuses ``str()`` of an int past its digit limit (4300 by
    default) with a ValueError; the renderer maps it to ``wrong_type``."""
    schema = {"type": "object", "properties": {"n": {"type": json_type}}}
    with pytest.raises(ArgvRenderError) as exc_info:
        render_argv(["x", "{n}"], schema, {"n": 10**5000})
    assert (exc_info.value.code, exc_info.value.parameter) == ("wrong_type", "n")
    assert len(exc_info.value.message) < 200  # never the value itself


@pytest.mark.parametrize(
    "item",
    [
        {"when": "a", "tokens": "abc"},  # would render as three tokens
        {"foo": 1},  # would raise KeyError
        {"when": "a"},
        {"when": "a", "tokens": []},
        {"when": "a", "tokens": ["-v", 3]},
        {"when": "a", "tokens": [{"when": "a", "tokens": ["-v"]}]},
        {"when": "a", "tokens": ["-v"], "extra": True},
        {"when": 1, "tokens": ["-v"]},
        3,
        None,
        ["a"],
    ],
)
def test_a_malformed_stored_item_is_refused_not_trusted(item):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(ArgvRenderError) as exc_info:
        render_argv(["x", item], schema, {"a": "1"})
    assert (exc_info.value.code, exc_info.value.parameter) == ("template_invalid", None)


def test_a_template_that_is_not_a_list_is_refused():
    with pytest.raises(ArgvRenderError) as exc_info:
        render_argv("ls -la", {"type": "object", "properties": {}}, {})
    assert exc_info.value.code == "template_invalid"
