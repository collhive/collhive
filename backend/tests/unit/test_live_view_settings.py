"""The settings layer of a tool's live view: the definition's ``stream`` block, its guards, the
ONE rule of which tools stream, the version hash and the build check. No database."""

from __future__ import annotations

import io
import zipfile

import pytest
import yaml

from backend.constants import (
    DEFINITION_SCHEMA_VERSIONS,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_STREAM_MIN_CONTEXT_API,
    WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA,
)
from backend.definitions.errors import DefinitionError
from backend.definitions.package import parse_definition_upload
from backend.environments.service_validation import ServiceDefinitionError, check_live_view
from backend.environments.validation import (
    EnvironmentDefinitionError,
    ToolDefinition,
    check_stream_limits,
    validate_tools,
)
from backend.orchestrator import _check_stream_tools
from backend.schemas.definitions import definition_json
from backend.schemas.service_stream import (
    ServiceStreamDefinition,
    stream_json,
    streaming_tools,
)
from backend.services.service_revisions import source_hash

SERVICE = {
    "kind": "service",
    "id": "browser",
    "name": "Browser",
    "version": "1.0.0",
    "requires": {"definition_schema": 1, "context_api": 4},
    "runtime": "python",
    "entry": "service.py",
    "stream": {"tools": ["browse"]},
}
WORKSPACE = {
    "kind": "workspace",
    "id": "shots",
    "name": "Shots",
    "version": "1.0.0",
    "requires": {"definition_schema": 2},
    "stream": {"max_fps": 5, "max_frame_bytes": 65536},
    "tools": [{"name": "watch", "argv_template": ["watch"], "live_view": True}],
}


def _zip(document: dict, code: str | None = "x = 1\n") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("definition.yaml", yaml.safe_dump(document))
        if code is not None:
            archive.writestr("service.py", code)
    return buffer.getvalue()


def _service(**changes) -> dict:
    return {**SERVICE, **changes}


def _refused(document: dict) -> DefinitionError:
    with pytest.raises(DefinitionError) as caught:
        parse_definition_upload(_zip(document, None if document["kind"] == "workspace" else "x"))
    return caught.value


def test_the_provided_context_api_covers_the_live_view():
    assert SERVICE_CONTEXT_API_VERSION >= SERVICE_STREAM_MIN_CONTEXT_API == 4
    assert DEFINITION_SCHEMA_VERSIONS == (1, 2, 3, 4, 5, 6, 7)


# --- the service's stream block ------------------------------------------------------------------


def test_a_stream_block_with_context_api_4_parses_with_the_documented_defaults():
    parsed = parse_definition_upload(_zip(SERVICE))
    stream = parsed.definition.stream
    assert (stream.tools, [str(k) for k in stream.kinds]) == (["browse"], ["video", "text"])
    assert (stream.max_fps, stream.max_frame_bytes, stream.daemon_safe) == (10, 524288, False)


@pytest.mark.parametrize("declared", [1, 2, 3])
def test_a_stream_block_without_context_api_4_is_refused(declared):
    error = _refused(_service(requires={"definition_schema": 1, "context_api": declared}))
    assert (error.code, error.field) == ("definition_invalid", "requires.context_api")
    assert "must be 4 or more for a service with a live view" in error.message


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"max_fps": 0}, "stream.max_fps"),
        ({"max_fps": 31}, "stream.max_fps"),
        ({"max_frame_bytes": 16383}, "stream.max_frame_bytes"),
        ({"max_frame_bytes": 2097153}, "stream.max_frame_bytes"),
    ],
)
def test_the_rate_and_frame_size_are_range_checked(changes, field):
    error = _refused(_service(stream={"tools": ["browse"], **changes}))
    assert (error.code, error.field) == ("definition_invalid", field)


@pytest.mark.parametrize("value", [1, 30])
def test_the_rate_bounds_themselves_are_accepted(value):
    parsed = parse_definition_upload(_zip(_service(stream={"tools": ["a"], "max_fps": value})))
    assert parsed.definition.stream.max_fps == value


@pytest.mark.parametrize("kinds", [["audio"], [], ["video", "video"], ["Video"]])
def test_kinds_are_a_closed_non_empty_set(kinds):
    error = _refused(_service(stream={"tools": ["a"], "kinds": kinds}))
    assert error.code == "definition_invalid" and error.field.startswith("stream.kinds")


def test_an_unknown_stream_field_is_refused_by_name():
    error = _refused(_service(stream={"tools": ["a"], "fps": 3}))
    assert (error.code, error.field) == ("unknown_field", "stream.fps")


DAEMONS = [{"name": "chrome", "command": ["chrome"]}]


def test_stream_with_daemons_needs_the_statement():
    error = _refused(_service(stream={"tools": ["browse"]}, daemons=DAEMONS))
    assert (error.code, error.field) == ("definition_invalid", "stream.daemon_safe")
    ok = parse_definition_upload(
        _zip(_service(stream={"tools": ["browse"], "daemon_safe": True}, daemons=DAEMONS))
    )
    assert ok.definition.stream.daemon_safe is True


def test_an_empty_tool_list_streams_nothing_so_daemons_need_no_statement():
    parse_definition_upload(_zip(_service(stream={"tools": []}, daemons=DAEMONS)))


def test_a_service_may_declare_only_definition_schema_1():
    error = _refused(_service(requires={"definition_schema": 2, "context_api": 4}))
    assert error.code == "definition_schema_unsupported"


# --- the workspace's live view -----------------------------------------------------------------


def test_a_workspace_with_a_live_view_tool_needs_definition_schema_2():
    parsed = parse_definition_upload(_zip(WORKSPACE, None))
    assert parsed.definition.tools[0].live_view is True
    assert parsed.definition.stream.max_fps == 5
    error = _refused({**WORKSPACE, "requires": {"definition_schema": 1}})
    assert (error.code, error.field) == ("definition_invalid", "requires.definition_schema")
    only_limits = {k: v for k, v in WORKSPACE.items() if k != "tools"}
    assert (
        _refused({**only_limits, "requires": {"definition_schema": 1}}).code == "definition_invalid"
    )


def test_a_workspace_without_a_live_view_is_still_schema_1_and_may_also_say_2():
    plain = {**WORKSPACE, "requires": {"definition_schema": 1}, "tools": [WORKSPACE["tools"][0]]}
    plain["tools"] = [{"name": "watch", "argv_template": ["watch"]}]
    del plain["stream"]
    assert parse_definition_upload(_zip(plain, None)).definition.tools[0].live_view is False
    plain["requires"] = {"definition_schema": 2}
    parse_definition_upload(_zip(plain, None))
    assert WORKSPACE_LIVE_VIEW_MIN_DEFINITION_SCHEMA == 2


def test_a_workspace_stream_limit_out_of_range_is_refused():
    error = _refused({**WORKSPACE, "stream": {"max_fps": 99}})
    assert (error.code, error.field) == ("definition_invalid", "stream.max_fps")


def test_the_export_form_leaves_every_live_view_key_out_while_off():
    parsed = parse_definition_upload(
        _zip(
            {
                **WORKSPACE,
                "requires": {"definition_schema": 2},
                "tools": [{"name": "watch", "argv_template": ["watch"]}],
                "stream": {"max_fps": 5},
            },
            None,
        )
    )
    body = definition_json(parsed.definition)
    assert "stream" not in body and "live_view" not in body["tools"][0]
    streaming = definition_json(parse_definition_upload(_zip(WORKSPACE, None)).definition)
    assert streaming["tools"][0]["live_view"] is True and streaming["stream"]["max_fps"] == 5
    service = definition_json(
        parse_definition_upload(_zip(_service(stream={"tools": []}))).definition
    )
    assert "stream" not in service


# --- the one rule, the stored form, the hash ---------------------------------------------------


def test_the_admin_switch_overrides_the_definition_both_ways():
    named = ["browse", "search"]
    assert streaming_tools(named, {}) == {"browse", "search"}
    assert streaming_tools(named, {"browse": False}) == {"search"}
    assert streaming_tools(named, {"other": True}) == {"browse", "search", "other"}
    assert streaming_tools(named, {"browse": None, "other": None}) == {"browse", "search"}
    assert streaming_tools([], {"other": False}) == set()


def test_an_empty_or_absent_stream_is_stored_as_none():
    assert stream_json(None) is None
    assert stream_json(ServiceStreamDefinition(tools=[])) is None
    stored = stream_json(ServiceStreamDefinition(tools=["a"], kinds=["text"]))
    assert stored == {"tools": ["a"], "kinds": ["text"]}
    assert stream_json(stored) == stored


def test_the_source_hash_is_unchanged_without_a_stream_and_moves_with_one():
    plain = source_hash("x = 1\n")
    assert source_hash("x = 1\n", None, None) == plain
    assert source_hash("x = 1\n", None, {"tools": [], "kinds": ["video"]}) == plain
    with_a = source_hash("x = 1\n", None, {"tools": ["a"], "kinds": ["video"]})
    with_b = source_hash("x = 1\n", None, {"tools": ["b"], "kinds": ["video"]})
    assert len({plain, with_a, with_b}) == 3
    # A draft that differs only in the kinds is another version too.
    assert with_a != source_hash("x = 1\n", None, {"tools": ["a"], "kinds": ["text"]})


# --- the build check, the validators -----------------------------------------------------------


def test_stream_tools_must_be_tools_the_code_defines():
    _check_stream_tools(["a"], [{"name": "a"}, {"name": "b"}])
    _check_stream_tools([], [])
    with pytest.raises(Exception) as caught:
        _check_stream_tools(["a", "typo"], [{"name": "a"}])
    assert "'typo'" in str(caught.value) and "stream.tools" in str(caught.value)
    assert "'a'," not in str(caught.value).split("which")[0]


def test_a_live_view_with_daemons_needs_the_statement_and_a_stdio_service_has_none():
    check_live_view(runtime="python", streams=False, has_daemons=True, daemon_safe=False)
    check_live_view(runtime="python", streams=True, has_daemons=False, daemon_safe=False)
    check_live_view(runtime="python", streams=True, has_daemons=True, daemon_safe=True)
    with pytest.raises(ServiceDefinitionError) as caught:
        check_live_view(runtime="python", streams=True, has_daemons=True, daemon_safe=False)
    assert (caught.value.code, caught.value.field) == (
        "stream_daemons_unsafe",
        "stream_daemon_safe",
    )
    with pytest.raises(ServiceDefinitionError) as caught:
        check_live_view(runtime="stdio_mcp", streams=True, has_daemons=False, daemon_safe=True)
    assert caught.value.code == "live_view_unsupported"


@pytest.mark.parametrize(
    ("fps", "size", "code"),
    [
        (0, 524288, "stream_max_fps_out_of_range"),
        (31, 524288, "stream_max_fps_out_of_range"),
        (True, 524288, "stream_max_fps_out_of_range"),
        (10, 16383, "stream_max_frame_bytes_out_of_range"),
        (10, 2097153, "stream_max_frame_bytes_out_of_range"),
    ],
)
def test_the_limits_are_range_checked_for_a_service_and_an_environment(fps, size, code):
    for error in (EnvironmentDefinitionError, ServiceDefinitionError):
        with pytest.raises(error) as caught:
            check_stream_limits(fps, size, error)
        assert caught.value.code == code
    check_stream_limits(1, 16384, EnvironmentDefinitionError)
    check_stream_limits(30, 2097152, EnvironmentDefinitionError)


def test_the_exec_tool_cannot_be_declared_so_it_never_has_a_live_view():
    exec_tool = ToolDefinition(
        name="exec",
        description="",
        input_schema={"type": "object", "properties": {}},
        argv_template=["sh"],
        timeout_seconds=30,
        read_only=False,
        destructive=False,
    )
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_tools([exec_tool])
    assert caught.value.code == "tool_name_reserved"
