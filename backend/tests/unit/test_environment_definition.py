"""Execution environments: the definition rules
(``backend/environments/validation.py``) and the synthesised manifest
(``backend/environments/manifest.py``) — pure, no database."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from backend.constants import (
    ENVIRONMENT_ARGV_MAX_TOKENS,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_MAX_INSTANCES_MAX,
    ENVIRONMENT_MAX_INSTANCES_MIN,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_TOOLS,
    ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
)
from backend.db.constants import EnvironmentBuiltinTool
from backend.environments.manifest import (
    BUILTIN_TOOL_SPECS,
    RESERVED_TOOL_NAMES,
    environment_manifest,
)
from backend.environments.validation import (
    EnvironmentDefinitionError,
    Placeholder,
    ToolDefinition,
    parse_argv_token,
    validate_settings,
    validate_tools,
)
from backend.mcp_client.mutating import _mutating_from_annotations

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

_OK_SETTINGS: dict[str, Any] = {
    "display_name": "Python sandbox",
    "base_image": "debian:trixie-slim",
    "packages": ["python3", "libreoffice-core", "g++", "python3.12", "lib32z1"],
    "idle_timeout_seconds": 900,
    "max_lifetime_seconds": 7200,
    "max_instances": 3,
}


def _settings_error(**overrides: Any) -> EnvironmentDefinitionError:
    with pytest.raises(EnvironmentDefinitionError) as exc_info:
        validate_settings(**{**_OK_SETTINGS, **overrides})
    return exc_info.value


def test_valid_settings_pass():
    validate_settings(**_OK_SETTINGS)


@pytest.mark.parametrize(
    "image",
    [
        "debian:trixie-slim",
        "debian",
        "docker.io/library/debian:12",
        "registry.example.com:5000/team/image:v1.2",
        "debian@sha256:" + "a" * 64,
    ],
)
def test_image_references_accepted(image):
    validate_settings(**{**_OK_SETTINGS, "base_image": image})


@pytest.mark.parametrize("image", ["", " ", "Debian:12", "debian:trixie slim", "debian::12"])
def test_bad_image_reference_refused(image):
    err = _settings_error(base_image=image)
    assert (err.code, err.field) == ("base_image_invalid", "base_image")


@pytest.mark.parametrize("package", ["a", "Python3", "-python", "py thon", "pkg;rm", "pkg=1.0", ""])
def test_bad_package_name_refused_naming_its_index(package):
    err = _settings_error(packages=["curl", package])
    assert (err.code, err.field) == ("package_name_invalid", "packages[1]")


def test_duplicate_package_refused():
    err = _settings_error(packages=["curl", "git", "curl"])
    assert (err.code, err.field) == ("package_duplicate", "packages[2]")


def test_too_many_packages_refused():
    packages = [f"pkg{i}" for i in range(ENVIRONMENT_MAX_PACKAGES + 1)]
    assert _settings_error(packages=packages).code == "too_many_packages"
    validate_settings(**{**_OK_SETTINGS, "packages": packages[:-1]})


def test_blank_display_name_refused():
    assert _settings_error(display_name="  ").code == "display_name_blank"


@pytest.mark.parametrize(
    ("field_name", "low", "high", "code"),
    [
        (
            "idle_timeout_seconds",
            ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
            ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
            "idle_timeout_out_of_range",
        ),
        (
            "max_lifetime_seconds",
            ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
            ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
            "max_lifetime_out_of_range",
        ),
        (
            "max_instances",
            ENVIRONMENT_MAX_INSTANCES_MIN,
            ENVIRONMENT_MAX_INSTANCES_MAX,
            "max_instances_out_of_range",
        ),
    ],
)
def test_bounds_are_inclusive_and_refused_outside(field_name, low, high, code):
    # Keep idle <= lifetime whatever the bound under test.
    base = {**_OK_SETTINGS, "idle_timeout_seconds": 60, "max_lifetime_seconds": 86400}
    for value in (low, high):
        validate_settings(**{**base, field_name: value} | _consistent(field_name, value))
    for value in (low - 1, high + 1):
        with pytest.raises(EnvironmentDefinitionError) as exc_info:
            validate_settings(**{**base, field_name: value} | _consistent(field_name, value))
        assert (exc_info.value.code, exc_info.value.field) == (code, field_name)


def _consistent(field_name: str, value: int) -> dict[str, int]:
    """Lifetime/idle partners that keep the idle<=lifetime rule out of the way."""
    if field_name == "idle_timeout_seconds":
        return {"max_lifetime_seconds": ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS}
    if field_name == "max_lifetime_seconds":
        return {"idle_timeout_seconds": ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS}
    return {}


def test_idle_timeout_may_not_exceed_lifetime():
    validate_settings(**{**_OK_SETTINGS, "idle_timeout_seconds": 600, "max_lifetime_seconds": 600})
    err = _settings_error(idle_timeout_seconds=601, max_lifetime_seconds=600)
    assert (err.code, err.field) == ("idle_timeout_exceeds_lifetime", "idle_timeout_seconds")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def _tool(**overrides: Any) -> ToolDefinition:
    values: dict[str, Any] = {
        "name": "render",
        "description": "Render a scene",
        "input_schema": {
            "type": "object",
            "properties": {
                "scene": {"type": "string", "description": "the .blend file"},
                "frame": {"type": "integer", "minimum": 1},
            },
            "required": ["scene"],
            "additionalProperties": False,
        },
        "argv_template": ["blender", "-b", "{scene}", "--render-frame={frame}"],
        "timeout_seconds": 600,
        "read_only": False,
        "destructive": False,
    }
    values.update(overrides)
    return ToolDefinition(**values)


def _tools_error(*tools: ToolDefinition) -> EnvironmentDefinitionError:
    with pytest.raises(EnvironmentDefinitionError) as exc_info:
        validate_tools(list(tools))
    return exc_info.value


def test_valid_tools_pass():
    validate_tools(
        [
            _tool(),
            _tool(
                name="list_files",
                input_schema={"type": "object", "properties": {}},
                argv_template=["ls", "-la", "{{literal}}", "a|b;c"],
                read_only=True,
            ),
        ]
    )


@pytest.mark.parametrize("name", sorted(RESERVED_TOOL_NAMES))
def test_reserved_name_refused(name):
    err = _tools_error(_tool(name=name))
    assert (err.code, err.field) == ("tool_name_reserved", "tools[0].name")


def test_exec_is_reserved_even_though_it_is_optional():
    assert "exec" in RESERVED_TOOL_NAMES


@pytest.mark.parametrize("name", ["", "Render", "1render", "ren-der", "r" * 65, "render tool"])
def test_invalid_tool_name_refused(name):
    assert _tools_error(_tool(name=name)).code == "tool_name_invalid"


def test_duplicate_tool_name_refused():
    err = _tools_error(_tool(), _tool())
    assert (err.code, err.field) == ("tool_name_duplicate", "tools[1].name")


def test_too_many_tools_refused():
    tools = [_tool(name=f"t{i}") for i in range(ENVIRONMENT_MAX_TOOLS + 1)]
    assert _tools_error(*tools).code == "too_many_tools"
    validate_tools(tools[:-1])


@pytest.mark.parametrize(
    "schema",
    [
        None,
        [],
        {"properties": {}},
        {"type": "array", "items": {"type": "string"}},
        {"type": "object", "properties": []},
        {"type": "object", "properties": {}, "$ref": "#/x"},
        {"type": "object", "properties": {}, "additionalProperties": {"type": "string"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
        {"type": "object", "properties": {}, "required": "a"},
    ],
)
def test_input_schema_that_is_not_a_simple_object_schema_is_refused(schema):
    err = _tools_error(_tool(input_schema=schema, argv_template=["true"]))
    assert (err.code, err.field) == ("input_schema_invalid", "tools[0].input_schema")


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "object", "properties": {}},
        {"type": "array", "items": {"type": "string"}},
        {"type": "null"},
        {"description": "no type"},
        {"type": ["string", "null"]},
        {"type": "string", "items": {}},
        {"type": "string", "enum": []},
        {"type": "string", "enum": [{"a": 1}]},
        "string",
    ],
)
def test_non_simple_property_is_refused(prop):
    err = _tools_error(
        _tool(
            input_schema={"type": "object", "properties": {"x": prop}},
            argv_template=["echo", "{x}"],
        )
    )
    assert (err.code, err.field) == (
        "input_schema_property_invalid",
        "tools[0].input_schema.properties.x",
    )


def test_bad_property_name_is_refused():
    err = _tools_error(
        _tool(
            input_schema={"type": "object", "properties": {"my-param": {"type": "string"}}},
            argv_template=["echo"],
        )
    )
    assert err.code == "input_schema_property_invalid"


def test_placeholder_naming_an_unknown_parameter_is_refused():
    err = _tools_error(_tool(argv_template=["blender", "{scene}", "--frame={frmae}"]))
    assert (err.code, err.field) == ("argv_placeholder_unknown", "tools[0].argv_template[2]")
    assert "frmae" in err.message


def test_declared_parameter_never_used_is_refused():
    err = _tools_error(_tool(argv_template=["blender", "-b", "{scene}"]))
    assert (err.code, err.field) == ("argv_parameter_unused", "tools[0].argv_template")
    assert "frame" in err.message


def test_program_must_be_a_literal():
    for template in (["{scene}", "{frame}"], ["/usr/bin/{scene}", "{frame}"], ["", "{scene}"]):
        err = _tools_error(_tool(argv_template=[*template, "{scene}", "{frame}"]))
        assert (err.code, err.field) == ("argv_program_templated", "tools[0].argv_template[0]")


@pytest.mark.parametrize("program", ["-rf", "--help", "-"])
def test_program_must_not_look_like_an_option(program):
    """A program starting with '-' is refused."""
    err = _tools_error(_tool(argv_template=[program, "{scene}", "{frame}"]))
    assert (err.code, err.field) == ("argv_program_templated", "tools[0].argv_template[0]")


@pytest.mark.parametrize(
    "template",
    [
        [],
        "blender {scene}",
        ["blender", 3],
        ["blender", "{scene", "{frame}"],
        ["blender", "scene}", "{scene}", "{frame}"],
        ["blender", "{}", "{scene}", "{frame}"],
        ["blender", "{sc ene}", "{scene}", "{frame}"],
        ["blender", "a\x00b", "{scene}", "{frame}"],
        ["blender", *["x"] * ENVIRONMENT_ARGV_MAX_TOKENS],
    ],
)
def test_malformed_argv_template_refused(template):
    assert _tools_error(_tool(argv_template=template)).code == "argv_template_invalid"


def test_tool_timeout_bounds():
    for value in (ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS, ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS):
        validate_tools([_tool(timeout_seconds=value)])
    for value in (
        ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS - 1,
        ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS + 1,
    ):
        err = _tools_error(_tool(timeout_seconds=value))
        assert (err.code, err.field) == ("tool_timeout_out_of_range", "tools[0].timeout_seconds")


def test_read_only_and_destructive_together_refused():
    assert _tools_error(_tool(read_only=True, destructive=True)).code == "tool_hints_conflict"


def test_parse_argv_token():
    assert parse_argv_token("--out={path}.png") == ["--out=", Placeholder("path"), ".png"]
    assert parse_argv_token("{a}{b}") == [Placeholder("a"), Placeholder("b")]
    assert parse_argv_token("{{x}}") == ["{x}"]
    assert parse_argv_token("plain") == ["plain"]
    assert parse_argv_token("") == []


# ---------------------------------------------------------------------------
# The synthesised manifest
# ---------------------------------------------------------------------------


@dataclass
class _Declared:
    name: str
    position: int
    read_only: bool = False
    destructive: bool = False
    description: str = "d"
    input_schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})


def _names(manifest: dict) -> list[str]:
    return [t["name"] for t in manifest["tools"]]


def test_manifest_without_exec():
    tools = [_Declared("second", 1), _Declared("first", 0, read_only=True)]
    manifest = environment_manifest(
        display_name="Python sandbox", exec_tool_enabled=False, tools=tools
    )
    assert _names(manifest) == [
        "session_start",
        "session_end",
        "first",
        "second",
        "read_file",
        "write_file",
        "import_attachment",
    ]


def test_manifest_with_exec():
    manifest = environment_manifest(
        display_name="Python sandbox", exec_tool_enabled=True, tools=[_Declared("first", 0)]
    )
    assert _names(manifest) == [
        "session_start",
        "session_end",
        "first",
        "exec",
        "read_file",
        "write_file",
        "import_attachment",
    ]


def test_every_entry_carries_both_hints_and_classifies():
    manifest = environment_manifest(
        display_name="Python sandbox",
        exec_tool_enabled=True,
        tools=[
            _Declared("reader", 0, read_only=True),
            _Declared("writer", 1),
            _Declared("wiper", 2, destructive=True),
        ],
    )
    by_name = {t["name"]: t for t in manifest["tools"]}
    for entry in manifest["tools"]:
        assert set(entry["annotations"]) == {"readOnlyHint", "destructiveHint"}
        assert entry["inputSchema"]["type"] == "object"
    mutating = {name: _mutating_from_annotations(t) for name, t in by_name.items()}
    assert mutating == {
        "session_start": False,
        "session_end": True,
        "read_file": False,
        "write_file": True,
        "import_attachment": True,
        "exec": True,
        "reader": False,
        "writer": True,
        "wiper": True,
    }
    # Maintainer's decision: exec and session_end are writes, not destructive - they
    # cannot touch anything outside the sandbox, so "Destructive tools only" skips them.
    assert by_name["exec"]["annotations"] == {"readOnlyHint": False, "destructiveHint": False}
    assert by_name["session_end"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
    }
    assert by_name["write_file"]["annotations"]["destructiveHint"] is True
    assert by_name["wiper"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True}


def test_builtins_are_defined_once_for_every_reserved_name():
    assert set(BUILTIN_TOOL_SPECS) == set(EnvironmentBuiltinTool)
    assert {str(n) for n in EnvironmentBuiltinTool} == RESERVED_TOOL_NAMES
    exec_schema = BUILTIN_TOOL_SPECS[EnvironmentBuiltinTool.EXEC][1]
    assert exec_schema["required"] == ["command"]
    write_schema = BUILTIN_TOOL_SPECS[EnvironmentBuiltinTool.WRITE_FILE][1]
    assert write_schema["required"] == ["path", "content"]


def test_every_builtin_description_names_the_environment():
    manifest = environment_manifest(
        display_name="Blender {lab}", exec_tool_enabled=True, tools=[_Declared("render", 0)]
    )
    by_name = {t["name"]: t for t in manifest["tools"]}
    for name in RESERVED_TOOL_NAMES:
        assert "«Blender {lab}»" in by_name[name]["description"], name
    assert by_name["render"]["description"] == "d"  # a declared tool keeps its own


# ---------------------------------------------------------------------------
# Anchoring (a trailing newline) and the cheaper rules
# ---------------------------------------------------------------------------


def test_trailing_newline_is_refused_by_every_pattern():
    assert _settings_error(packages=["curl\n"]).code == "package_name_invalid"
    assert _settings_error(base_image="debian:trixie-slim\n").code == "base_image_invalid"
    assert _tools_error(_tool(name="render\n")).code == "tool_name_invalid"
    err = _tools_error(
        _tool(
            input_schema={"type": "object", "properties": {"url\n": {"type": "string"}}},
            argv_template=["shot"],
        )
    )
    assert err.code == "input_schema_property_invalid"
    with pytest.raises(ValueError):
        parse_argv_token("{url\n}")


@pytest.mark.parametrize("package", ["curl-", "lib+-", "x-"])
def test_package_ending_in_the_apt_remove_modifier_is_refused(package):
    assert _settings_error(packages=[package]).code == "package_name_invalid"


def test_package_ending_in_plus_dot_or_digit_is_accepted():
    # "g++" is a real package; apt reads an exact name before a '+' modifier.
    validate_settings(**{**_OK_SETTINGS, "packages": ["g++", "c++.", "python3", "libc6"]})


@pytest.mark.parametrize(
    "image",
    [
        "-debian",
        "debian/-x",
        "-registry.example.com/debian",
        "registry.-example.com/debian",
        "debian:-tag",
        "debian:.tag",
        "_debian",
    ],
)
def test_image_component_starting_with_a_non_alphanumeric_is_refused(image):
    assert _settings_error(base_image=image).code == "base_image_invalid"


@pytest.mark.parametrize(
    ("prop", "message_part"),
    [
        ({"type": "string", "enum": ["a", 1]}, "'enum'"),
        ({"type": "integer", "enum": [1, 2.5]}, "'enum'"),
        ({"type": "integer", "enum": [True]}, "'enum'"),
        ({"type": "boolean", "enum": [1]}, "'enum'"),
        ({"type": "string", "default": 3}, "'default'"),
        ({"type": "number", "default": "1"}, "'default'"),
        ({"type": "number", "default": False}, "'default'"),
        ({"type": "integer", "default": True}, "'default'"),
        ({"type": "integer", "default": 1.5}, "'default'"),
        ({"type": "boolean", "default": "true"}, "'default'"),
        ({"type": "string", "pattern": 5}, "'pattern'"),
        ({"type": "integer", "pattern": "^1$"}, "'pattern'"),
        ({"type": "integer", "minLength": 1}, "'minLength'"),
        ({"type": "boolean", "maxLength": 1}, "'maxLength'"),
        ({"type": "string", "minLength": -1}, "'minLength'"),
        ({"type": "string", "maxLength": 2.5}, "'maxLength'"),
        ({"type": "string", "maxLength": "3"}, "'maxLength'"),
        ({"type": "string", "minLength": True}, "'minLength'"),
        ({"type": "string", "minimum": 1}, "'minimum'"),
        ({"type": "boolean", "maximum": 1}, "'maximum'"),
        ({"type": "integer", "minimum": "0"}, "'minimum'"),
        ({"type": "number", "maximum": False}, "'maximum'"),
        ({"type": "string", "description": 3}, "'description'"),
        ({"type": "string", "title": ["t"]}, "'title'"),
    ],
)
def test_enum_default_and_pattern_must_fit_the_property(prop, message_part):
    err = _tools_error(
        _tool(
            input_schema={"type": "object", "properties": {"x": prop}}, argv_template=["e", "{x}"]
        )
    )
    assert (err.code, err.field) == (
        "input_schema_property_invalid",
        "tools[0].input_schema.properties.x",
    )
    assert message_part in err.message


def test_well_typed_enum_default_and_pattern_pass():
    validate_tools(
        [
            _tool(
                input_schema={
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["a", "b"], "default": "a"},
                        "n": {"type": "integer", "enum": [1, 2], "default": 1},
                        "x": {"type": "number", "default": 1},
                        "flag": {"type": "boolean", "default": False},
                        "s": {"type": "string", "pattern": "^[a-z]+$"},
                        # ECMA-262 patterns Python's re cannot compile: not
                        # compiled here (values are validated elsewhere).
                        "letters": {"type": "string", "pattern": "^\\p{L}+$"},
                        "year": {"type": "string", "pattern": "(?<y>\\d{4})"},
                        "count": {
                            "type": "integer",
                            "default": 1.0,  # JSON Schema: an integer
                            "minimum": 0,
                            "maximum": 10.5,
                            "description": "how many",
                            "title": "Count",
                        },
                        "word": {"type": "string", "minLength": 0, "maxLength": 8.0},
                    },
                },
                argv_template=[
                    "e",
                    "{mode}",
                    "{n}",
                    "{x}",
                    # A boolean is only a group's condition.
                    {"when": "flag", "tokens": ["--flag"]},
                    "{s}",
                    "{letters}",
                    "{year}",
                    "{count}",
                    "{word}",
                ],
            )
        ]
    )
