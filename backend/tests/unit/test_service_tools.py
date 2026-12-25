"""Reading and validating a service's list-mode output:
``backend.environments.service_tools``. Pure - no database, no runner."""

from __future__ import annotations

import json
from typing import Any

import pytest

from backend.constants import (
    ENVIRONMENT_MAX_TOOLS,
    SERVICE_REVISION_ERROR_MAX_CHARS,
    SERVICE_REVISION_STDERR_TAIL_CHARS,
    SERVICE_TOOL_DESCRIPTION_MAX_CHARS,
    SERVICE_TOOL_LIST_MAX_BYTES,
)
from backend.environments.manifest import RESERVED_TOOL_NAMES
from backend.environments.service_tools import (
    ToolExtractionError,
    interpret_list_output,
    one_line,
    stderr_tail,
    validate_tools,
)


def _tool(name: str = "find_note", **overrides: Any) -> dict[str, Any]:
    tool: dict[str, Any] = {
        "name": name,
        "description": "Find a note.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "What it is about."},
                "limit": {"type": "integer", "default": 5},
                "kind": {"type": "string", "enum": ["a", "b"], "default": "a"},
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
        "read_only": True,
        "destructive": False,
    }
    tool.update(overrides)
    return tool


def _document(tools: Any, **overrides: Any) -> str:
    document = {"runtime": "python", "context_api": 1, "tools": tools}
    document.update(overrides)
    return json.dumps(document) + "\n"


def _read(stdout: str, *, exit_code: int | None = 0, stderr: str = "", runtime: str = "python"):
    return interpret_list_output(runtime=runtime, exit_code=exit_code, stdout=stdout, stderr=stderr)


def _refused(tools: Any) -> str:
    with pytest.raises(ToolExtractionError) as exc_info:
        validate_tools(tools)
    message = str(exc_info.value)
    assert "\n" not in message and len(message) <= SERVICE_REVISION_ERROR_MAX_CHARS
    return message


# --- the shim's own shape is accepted -----------------------------------------------------


def test_the_shims_documented_shape_is_accepted_as_it_is():
    tools = _read(_document([_tool(), _tool("drop_note", read_only=False, destructive=True)]))
    assert [t["name"] for t in tools] == ["find_note", "drop_note"]
    assert tools[0] == _tool()  # stored exactly as listed
    assert set(tools[0]) == {"name", "description", "input_schema", "read_only", "destructive"}


def test_a_node_document_is_read_for_its_runtime():
    tools = _read(_document([_tool()], runtime="node"), runtime="node")
    assert tools[0]["name"] == "find_note"
    with pytest.raises(ToolExtractionError, match="runtime 'node'"):
        _read(_document([_tool()], runtime="node"), runtime="python")


def test_a_string_default_or_enum_starting_with_a_dash_is_fine_for_a_service():
    schema = {
        "type": "object",
        "properties": {
            "flag": {"type": "string", "default": "-v"},
            "mode": {"type": "string", "enum": ["-a", "b"]},
        },
        "required": [],
        "additionalProperties": False,
    }
    [tool] = validate_tools([_tool(input_schema=schema)])
    assert tool["input_schema"] == schema  # the stored schema is the shim's, no keyword added


def test_a_tool_without_parameters_is_fine():
    schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    assert validate_tools([_tool(input_schema=schema)])[0]["input_schema"] == schema


# --- the document -------------------------------------------------------------------------


def test_an_error_document_is_the_failure_with_its_text():
    stdout = json.dumps({"runtime": "python", "context_api": 1, "error": "SyntaxError (line 3): x"})
    with pytest.raises(ToolExtractionError) as exc_info:
        _read(stdout, exit_code=1, stderr="Traceback ...")
    assert str(exc_info.value) == "SyntaxError (line 3): x"


def test_an_error_text_is_one_bounded_line_without_control_characters():
    noisy = "boom\n\x00line two\t" + "x" * 5000 + "\x1b[31m"
    stdout = json.dumps({"runtime": "python", "context_api": 1, "error": noisy})
    with pytest.raises(ToolExtractionError) as exc_info:
        _read(stdout, exit_code=1)
    message = str(exc_info.value)
    assert "\n" not in message and "\x00" not in message and "\x1b" not in message
    assert len(message) <= SERVICE_REVISION_ERROR_MAX_CHARS and message.endswith("…")
    assert message.startswith("boom line two ")


@pytest.mark.parametrize(
    ("stdout", "exit_code", "fragment"),
    [
        ("", 1, "exited with code 1 and no error report"),
        ("", 0, "not a JSON document"),
        ("garbage", 0, "not a JSON document"),
        ("garbage", 137, "exited with code 137"),
        ("[1, 2]", 0, "not a JSON document"),
        ('{"runtime": "python", "context_api": 1, "tools": NaN}', 0, "not a JSON document"),
        (_document([_tool()], context_api=5), 0, "context API 5"),
        (json.dumps({"runtime": "python", "context_api": 1}), 0, "no 'tools' list"),
        (_document([_tool()]), None, "exited with code None"),
    ],
)
def test_unusable_output_is_a_one_line_failure(stdout, exit_code, fragment):
    with pytest.raises(ToolExtractionError) as exc_info:
        _read(stdout, exit_code=exit_code, stderr="line1\nTraceback: bad\n")
    message = str(exc_info.value)
    assert fragment in message and "\n" not in message
    if "context API" not in fragment and "no 'tools'" not in fragment:
        assert "stderr: line1 Traceback: bad" in message


def test_an_oversize_document_is_refused_before_it_is_parsed():
    huge = _document([_tool(description="d" * (SERVICE_TOOL_LIST_MAX_BYTES))])
    with pytest.raises(ToolExtractionError, match="larger than"):
        _read(huge)


def test_the_stderr_tail_is_the_end_and_bounded():
    tail = stderr_tail("start " + "x" * 5000 + " the real error")
    assert tail.startswith("…") and tail.endswith("the real error")
    assert len(tail) <= SERVICE_REVISION_STDERR_TAIL_CHARS + 1
    assert stderr_tail("") == "" and stderr_tail("short\nthing") == "short thing"


def test_one_line_collapses_and_clips():
    assert one_line("a \n\t b") == "a b"
    assert one_line("x" * 20, limit=10) == "x" * 9 + "…"


# --- the tools ------------------------------------------------------------------------------


def test_no_tools_is_a_failure_that_says_how_to_add_one():
    assert "defines no tools" in _refused([])
    assert "no 'tools' list" in _refused(None)


def test_too_many_tools():
    tools = [_tool(f"tool_{i}") for i in range(ENVIRONMENT_MAX_TOOLS + 1)]
    assert f"at most {ENVIRONMENT_MAX_TOOLS}" in _refused(tools)
    assert len(validate_tools(tools[:ENVIRONMENT_MAX_TOOLS])) == ENVIRONMENT_MAX_TOOLS


@pytest.mark.parametrize("name", ["Bad", "1abc", "has-dash", "", "a" * 65, "übung", "has space"])
def test_an_invalid_tool_name_names_the_tool_and_the_field(name):
    message = _refused([_tool(name)])
    assert message.startswith(f"tool {name!r}: name: ") and "not a valid tool name" in message


def test_a_64_character_name_is_fine():
    assert validate_tools([_tool("a" * 64)])[0]["name"] == "a" * 64


@pytest.mark.parametrize("name", sorted(RESERVED_TOOL_NAMES))
def test_a_built_in_tool_name_is_refused(name):
    assert "built-in tool name" in _refused([_tool(name)])


def test_duplicate_names():
    message = _refused([_tool("same"), _tool("same")])
    assert message.startswith("tool 'same': name: is used by another tool")


@pytest.mark.parametrize("description", ["", "   \n", None, 3])
def test_an_empty_description_is_refused(description):
    assert "description: must not be empty" in _refused([_tool(description=description)])


def test_an_overlong_description_is_refused():
    message = _refused([_tool(description="d" * (SERVICE_TOOL_DESCRIPTION_MAX_CHARS + 1))])
    assert f"longer than {SERVICE_TOOL_DESCRIPTION_MAX_CHARS}" in message


def test_read_only_and_destructive_are_never_both():
    message = _refused([_tool(read_only=True, destructive=True)])
    assert message.startswith("tool 'find_note': read_only: ")


@pytest.mark.parametrize("flag", ["read_only", "destructive"])
@pytest.mark.parametrize("value", [None, "yes", 1])
def test_the_flags_are_booleans(flag, value):
    assert f"{flag}: must be true or false" in _refused([_tool(**{flag: value})])


def test_an_unknown_field_and_a_non_object_tool_are_refused():
    assert "extra: is not a field" in _refused([_tool(extra=1)])
    assert "tool #1: tool: is not an object" in _refused(["nope"])


def test_the_input_schema_goes_through_the_environment_validator():
    bad_type = {
        "type": "object",
        "properties": {"items": {"type": "array"}},
        "required": [],
        "additionalProperties": False,
    }
    message = _refused([_tool(input_schema=bad_type)])
    assert message.startswith("tool 'find_note': input_schema.properties.items: ")
    assert "must have a simple type" in message
    assert "must be an object" in _refused([_tool(input_schema="x")])
    assert "JSON-Schema object" in _refused([_tool(input_schema={"type": "array"})])
    required_missing = {
        "type": "object",
        "properties": {},
        "required": ["ghost"],
        "additionalProperties": False,
    }
    assert "'required' must list only its own properties" in _refused(
        [_tool(input_schema=required_missing)]
    )


def test_an_oversize_schema_is_refused():
    props = {f"p{i}": {"type": "string", "description": "d" * 400} for i in range(100)}
    schema = {"type": "object", "properties": props, "required": [], "additionalProperties": False}
    assert "input_schema: is larger than" in _refused([_tool(input_schema=schema)])


def test_text_postgres_cannot_store_is_refused_not_a_500():
    assert "NUL" in _refused([_tool(description="a\x00b")])
    assert "invalid Unicode" in _refused([_tool(description="a\ud800b")])


def test_the_first_violation_wins_in_tool_order():
    message = _refused([_tool("ok_one"), _tool("Bad"), _tool("also bad")])
    assert message.startswith("tool 'Bad': name:")


def test_only_the_last_non_empty_stdout_line_is_the_document():
    """Noise an author's code (or a child holding fd 1) wrote before the
    shim's final line does not make the listing unreadable."""
    noise = 'stray line\n{"not": "the document"}\n\n'
    tools = _read(noise + _document([_tool()]) + "\n\n")
    assert [t["name"] for t in tools] == ["find_note"]
    # And noise AFTER the document is not mistaken for it (it is not JSON).
    with pytest.raises(ToolExtractionError, match="not a JSON document"):
        _read(_document([_tool()]) + "trailing noise\n")


def test_a_literal_backslash_u0000_in_text_is_not_a_nul():
    """The NUL check looks at the strings, not at their JSON spelling."""
    stored = validate_tools([_tool(description="the escape \\u0000 is spelled out")])
    assert stored[0]["description"] == "the escape \\u0000 is spelled out"
    assert "NUL" in _refused([_tool(description="a\x00b")])
    schema = {
        "type": "object",
        "properties": {"q": {"type": "string", "description": "x\x00"}},
        "required": [],
        "additionalProperties": False,
    }
    assert "NUL" in _refused([_tool(input_schema=schema)])


def test_a_very_deeply_nested_schema_is_a_named_error_not_the_generic_one():
    deep: Any = {"type": "string"}
    for _ in range(3000):
        deep = {"a": deep}
    schema = {
        "type": "object",
        "properties": {"q": deep},
        "required": [],
        "additionalProperties": False,
    }
    message = _refused([_tool(input_schema=schema)])
    assert message == "tool 'find_note': input_schema: is nested too deeply."
    # The same document arriving as text is named too, not "not a JSON document".
    text = "[" * 100000 + "]" * 100000
    with pytest.raises(ToolExtractionError, match="nested too deeply"):
        _read(text)


def test_a_refused_tool_names_the_line_it_is_defined_on():
    with pytest.raises(ToolExtractionError) as err:
        validate_tools([_tool("Bad Name", line=12)])
    assert str(err.value).endswith("(line 12)")
    with pytest.raises(ToolExtractionError) as err:
        validate_tools([_tool(description="", line=40)])
    assert str(err.value).endswith("(line 40)")
    with pytest.raises(ToolExtractionError) as err:
        validate_tools([_tool("a", line=3), _tool("a", line=9)])
    assert "used by another tool" in str(err.value) and str(err.value).endswith("(line 9)")


@pytest.mark.parametrize("line", [None, 0, -4, True, "7", 1.5])
def test_a_missing_or_nonsense_line_adds_nothing(line):
    with pytest.raises(ToolExtractionError) as err:
        validate_tools([_tool("Bad Name", line=line)])
    assert "(line" not in str(err.value)


def test_the_line_is_not_stored_with_the_tool():
    stored = validate_tools([_tool(line=5)])
    assert "line" not in stored[0]


# --- the attachment marker -------------------------------------------------


def _with_property(prop: dict[str, Any]) -> dict[str, Any]:
    tool = _tool()
    tool["input_schema"]["properties"]["file"] = prop
    return tool


def test_an_attachment_marked_string_is_stored_with_its_marker():
    stored = validate_tools(
        [
            _with_property(
                {"type": "string", "x-collhive-attachment": True, "description": "A file."}
            )
        ]
    )
    assert stored[0]["input_schema"]["properties"]["file"]["x-collhive-attachment"] is True


@pytest.mark.parametrize(
    "prop, fragment",
    [
        ({"type": "integer", "x-collhive-attachment": True}, "strings only"),
        ({"type": "string", "x-collhive-attachment": "yes"}, "true or false"),
    ],
)
def test_the_attachment_marker_must_be_a_boolean_on_a_string(prop, fragment):
    assert fragment in _refused([_with_property(prop)])


def test_the_attachment_marker_is_not_in_what_the_model_is_shown():
    from backend.environments.service_manifest import service_manifest

    stored = validate_tools([_with_property({"type": "string", "x-collhive-attachment": True})])
    shown = service_manifest(stored)["tools"][0]["inputSchema"]["properties"]["file"]
    assert shown == {"type": "string"}


# --- a stdio MCP service's tools -----------------------------------


def _mcp(name="echo", **over):
    tool = {
        "name": name,
        "description": "Echo.",
        "input_schema": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "object"}}},
        },
        "read_only": False,
        "destructive": False,
    }
    tool.update(over)
    return tool


@pytest.mark.parametrize(
    "name", ["getTinyImage", "get-tiny-image", "read_file", "session_start", "exec", "A", "a" * 64]
)
def test_an_mcp_tool_name_is_letters_digits_underscore_and_hyphen_and_may_be_a_builtin_name(name):
    (tool,) = validate_tools([_mcp(name)], mcp=True)
    assert tool["name"] == name


@pytest.mark.parametrize("name", ["", "a" * 65, "has space", "dot.ted", "slash/ed", "naïve", "a$"])
def test_an_mcp_tool_name_outside_the_grammar_is_refused(name):
    with pytest.raises(ToolExtractionError, match="name"):
        validate_tools([_mcp(name)], mcp=True)


def test_a_code_service_keeps_the_strict_rules():
    code_schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    for name in ("getTinyImage", "get-tiny", "read_file"):
        with pytest.raises(ToolExtractionError):
            validate_tools([_mcp(name, input_schema=code_schema)])
    with pytest.raises(ToolExtractionError, match="input_schema"):
        validate_tools([_mcp("ok_name")])  # $schema, arrays: the code dialect refuses them
    with pytest.raises(ToolExtractionError, match="2000"):
        validate_tools([_mcp("ok_name", description="d" * 2001, input_schema=code_schema)])
    # ...and a code service's tool at the limit is fine.
    validate_tools([_mcp("ok_name", description="d" * 2000, input_schema=code_schema)])


def test_an_mcp_description_may_be_8000_characters_and_no_more():
    (tool,) = validate_tools([_mcp(description="d" * 8000)], mcp=True)
    assert len(tool["description"]) == 8000
    with pytest.raises(ToolExtractionError, match="8000"):
        validate_tools([_mcp(description="d" * 8001)], mcp=True)


# --- hooks (the shims' ``forget_user``) ---------------------------------------------------


def test_the_hooks_a_shim_lists_are_read_beside_the_tools_and_are_never_tools():
    from backend.environments.service_tools import interpret_list

    listed = interpret_list(
        runtime="python",
        exit_code=0,
        stdout=_document([_tool()], hooks=["forget_user"]),
        stderr="",
    )
    assert listed.hooks == ["forget_user"]
    assert [t["name"] for t in listed.tools] == ["find_note"]
    # A shim from before hooks lists none.
    assert (
        interpret_list(runtime="python", exit_code=0, stdout=_document([_tool()]), stderr="").hooks
        == []
    )


@pytest.mark.parametrize(
    "hooks, fragment",
    [
        ("forget_user", "list"),
        (["forget_user", "forget_user"], "distinct"),
        ([3], "list"),
        (["wipe_everything"], "unknown hook"),
    ],
)
def test_a_bad_hooks_list_is_refused_in_one_line(hooks, fragment):
    with pytest.raises(ToolExtractionError, match=fragment) as caught:
        _read(_document([_tool()], hooks=hooks))
    assert "\n" not in str(caught.value)


def test_a_stdio_mcp_service_has_no_hooks_whatever_its_listing_says():
    from backend.environments.service_tools import interpret_list

    listed = interpret_list(
        runtime="stdio_mcp",
        exit_code=0,
        stdout=_document([_tool()], runtime="stdio_mcp", hooks=["forget_user"]),
        stderr="",
    )
    assert listed.hooks == []


@pytest.mark.parametrize("context_api", [1, 2, 3])
def test_a_listing_of_the_previous_context_api_is_accepted(context_api):
    # An image built before the upgrade (its shim reports 1) can still extract a revision that was
    # queued before it.
    listed = _read(_document([_tool()], context_api=context_api))
    assert [t["name"] for t in listed] == [_tool()["name"]]
