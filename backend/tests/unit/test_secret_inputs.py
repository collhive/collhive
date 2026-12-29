"""Secret questions and secret inputs, the parts that need no database: the swap's scrub and
refusals' shape, the question's rules, the declaration (validation, version gates, service
listings), the runner's per-call environment on the wire, and the shims' declaration."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest
import yaml
from pydantic import ValidationError
from pydantic_ai import ModelRetry

from backend.agents.resume import (
    ChoiceReply,
    PendingChoice,
    SecretQuestion,
    SecretTool,
    user_choice_record,
    user_choice_result,
    validate_secret_value,
)
from backend.builtin_tools.ask_user import normalise_origin, normalise_secret_question
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    ASK_USER_SECRET_MAX_CHARS,
    SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES,
    SECRET_SCRUB_MARKER,
)
from backend.definitions.errors import DefinitionError
from backend.definitions.package import parse_definition_upload
from backend.environments import secret_inputs
from backend.environments.manifest import (
    declared_secret_inputs,
    environment_manifest,
    model_input_schema,
    takes_secrets,
)
from backend.environments.service_tools import ToolExtractionError, interpret_list
from backend.environments.validation import (
    EnvironmentDefinitionError,
    validate_argv_template,
    validate_input_schema,
    validate_secret_workspace,
)
from backend.sandbox_runner.client import (
    SandboxRunnerClient,
    SandboxRunnerPredatesSecretStdinClientError,
)
from backend.sandbox_runner.schemas import ExecRequest
from backend.tests.unit.test_definition_package import WORKSPACE_YAML, make_zip

SERVER = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"


def _schema(**props) -> dict:
    return {
        "type": "object",
        "properties": {
            name: {"type": "string", "x-collhive-secret": True} if secret else {"type": "string"}
            for name, secret in props.items()
        },
        "required": list(props),
    }


# --- the scrub ---


def _swap(*values: str) -> secret_inputs.SecretSwap:
    return secret_inputs.SecretSwap(arguments={}, values=tuple(values))


def test_scrub_replaces_every_exact_occurrence_in_nested_results():
    swap = _swap("hunter2")
    result = {
        "stdout": "login hunter2 ok hunter2",
        "items": ["a", {"k": "x hunter2"}, ("hunter2",)],
        "hunter2": "key",
        "n": 3,
    }
    out = swap.scrub(result)
    assert "hunter2" not in json.dumps(out)
    assert out["stdout"] == f"login {SECRET_SCRUB_MARKER} ok {SECRET_SCRUB_MARKER}"
    assert out["n"] == 3
    # The original is untouched.
    assert "hunter2" in result["stdout"]


def test_scrub_covers_a_value_shorter_than_four_characters():
    assert _swap("ab").scrub("xxabxx") == f"xx{SECRET_SCRUB_MARKER}xx"


def test_scrub_covers_the_json_escaped_form():
    swap = _swap('pa"ss\\word')
    assert "pa" + '\\"' + "ss" not in swap.scrub('{"v": "pa\\"ss\\\\word"}')
    assert 'pa"ss' not in swap.scrub('pa"ss\\word')


def test_scrub_without_a_delivered_value_returns_the_value_as_it_is():
    payload = {"a": ["b"]}
    assert _swap().scrub(payload) is payload


def test_scrub_exception_takes_the_value_out_of_args_message_and_cause():
    swap = _swap("hunter2")
    cause = RuntimeError("connection to hunter2 failed")
    exc = ModelRetry("bad hunter2")
    exc.__cause__ = cause
    swap.scrub_exception(exc)
    assert "hunter2" not in str(exc) and "hunter2" not in str(cause)
    assert "hunter2" not in exc.message


def test_the_swap_never_prints_its_values():
    swap = secret_inputs.SecretSwap(
        arguments={}, stdin=b'{"inputs":{"p":{"value":"hunter2"}}}', values=("hunter2",)
    )
    assert "hunter2" not in repr(swap)


# --- placeholders ---


@pytest.mark.asyncio
async def test_a_call_with_no_placeholder_and_no_declared_input_is_untouched():
    swap = await secret_inputs.prepare(
        mcp_server_id=SERVER,
        tool="t",
        declared=[],
        arguments={"a": "plain", "b": 1},
        user_id=SERVER,
        conversation_id=None,
        prompt_id=None,
        deliver="stdin",
    )
    assert swap.arguments == {"a": "plain", "b": 1} and swap.stdin is None and not swap.values


@pytest.mark.asyncio
async def test_a_literal_in_a_declared_input_is_refused():
    with pytest.raises(ModelRetry, match="takes only a secret the user gave through ask_user"):
        await secret_inputs.prepare(
            mcp_server_id=SERVER,
            tool="t",
            declared=["password"],
            arguments={"password": "hunter2"},
            user_id=SERVER,
            conversation_id=None,
            prompt_id=None,
            deliver="stdin",
        )


@pytest.mark.asyncio
async def test_a_placeholder_among_other_text_is_a_literal_not_a_swap():
    # Not the whole value: a substring is never swapped (and is refused in a declared input).
    with pytest.raises(ModelRetry):
        await secret_inputs.prepare(
            mcp_server_id=SERVER,
            tool="t",
            declared=["password"],
            arguments={"password": "pre secret:1"},
            user_id=SERVER,
            conversation_id=None,
            prompt_id=None,
            deliver="stdin",
        )


@pytest.mark.asyncio
async def test_an_absent_conversation_holds_no_secret_so_a_placeholder_is_gone():
    with pytest.raises(ModelRetry, match="no longer available"):
        await secret_inputs.prepare(
            mcp_server_id=SERVER,
            tool="t",
            declared=["password"],
            arguments={"password": "secret:1"},
            user_id=SERVER,
            conversation_id=None,
            prompt_id=None,
            deliver="stdin",
        )


# --- the question's rules ---


TOOL = SecretTool(
    model_name="browser_type",
    tool="browser_type",
    server_id=__import__("uuid").UUID(SERVER),
    server_name="Browser workspace",
    inputs=("password",),
)
RUN_TOOLS = {"browser_type": TOOL}


def _ask(**over):
    return {
        "question": "I need the password.",
        "secret": {"label": "Password", "tool": "browser_type", **over.pop("secret", {})},
        **over,
    }


def test_a_valid_secret_question_has_no_options_and_names_the_tool():
    choice = normalise_secret_question(
        _ask(secret={"origin": "https://Example.com:8443"}), RUN_TOOLS
    )
    assert choice.options == () and choice.secret is not None
    assert choice.secret.origin == "https://example.com:8443"
    assert choice.secret.tool_label == "Browser workspace · browser_type"


@pytest.mark.parametrize("extra", [{"options": []}, {"multiple": False}, {"allow_other": False}])
def test_options_multiple_and_allow_other_are_refused_with_a_secret(extra):
    with pytest.raises(BuiltinToolError, match="takes only question and secret"):
        normalise_secret_question({**_ask(), **extra}, RUN_TOOLS)


@pytest.mark.parametrize(
    "secret",
    [
        {"label": ""},
        {"label": "x" * 81},
        {"tool": "nope"},
        {"tool": None},
        {"origin": "http://example.com"},
        {"origin": "https://example.com/login"},
        {"origin": "https://user:pw@example.com"},
        {"origin": "https://example.com?x=1"},
        {"origin": "example.com"},
        {"origin": "https://example.com/"},
        {"extra": 1},
    ],
)
def test_a_bad_secret_object_is_refused_with_a_sentence(secret):
    with pytest.raises(BuiltinToolError):
        normalise_secret_question(_ask(secret=secret), RUN_TOOLS)


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("https://example.com", "https://example.com"),
        ("https://example.com:8443", "https://example.com:8443"),
        ("http://localhost:3000", "http://localhost:3000"),
        (None, None),
    ],
)
def test_origin_normalising(origin, expected):
    assert normalise_origin(origin) == expected


def test_a_label_is_one_line():
    choice = normalise_secret_question(_ask(secret={"label": "Pass\nword"}), RUN_TOOLS)
    assert choice.secret is not None and "\n" not in choice.secret.label


@pytest.mark.parametrize(
    ("value", "ok"),
    [("x", True), ("x" * ASK_USER_SECRET_MAX_CHARS, True), ("", False), (None, False), (5, False)],
)
def test_the_typed_value_is_one_non_empty_string_within_the_limit(value, ok):
    assert (validate_secret_value(value) is not None) is ok
    assert validate_secret_value("x" * (ASK_USER_SECRET_MAX_CHARS + 1)) is None


def _pending() -> PendingChoice:
    return normalise_secret_question(_ask(secret={"origin": "https://example.com"}), RUN_TOOLS)


def test_the_models_result_is_a_placeholder_never_a_value():
    reply = ChoiceReply(secret_id=3)
    assert user_choice_result("answered", reply, _pending()) == {
        "secret": "secret:3",
        "origin": "https://example.com",
        "tool": "browser_type",
    }
    assert user_choice_result("skipped", None, _pending()) == {"declined": True}


def test_the_stored_record_names_what_it_was_for_and_nothing_else():
    record = user_choice_record(_pending(), "answered", ChoiceReply(secret_id=3))
    assert record["secret"] is True and record["label"] == "Password"
    assert record["tool"] == "Browser workspace · browser_type"
    assert record["answer"] == [] and record["other_text"] is None


def test_the_pending_secret_question_round_trips_the_checkpoint():
    choice = _pending()
    assert PendingChoice.from_json(choice.to_json()).secret == choice.secret
    assert isinstance(choice.secret, SecretQuestion)


# --- the declaration ---


def test_a_secret_must_be_a_string():
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_input_schema(
            {"type": "object", "properties": {"n": {"type": "integer", "x-collhive-secret": True}}},
            "input_schema",
        )
    assert caught.value.code == "secret_input_invalid"


@pytest.mark.parametrize("extra", [{"default": "x"}, {"enum": ["a"]}])
def test_a_secret_takes_no_default_and_no_allowed_values(extra):
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_input_schema(
            {
                "type": "object",
                "properties": {"p": {"type": "string", "x-collhive-secret": True, **extra}},
            },
            "input_schema",
        )
    assert caught.value.code == "secret_input_invalid"


def test_at_most_two_secrets_per_tool():
    validate_input_schema(_schema(a=True, b=True), "input_schema")
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_input_schema(_schema(a=True, b=True, c=True), "input_schema")
    assert caught.value.code == "too_many_secret_inputs"


def test_a_secret_may_not_be_a_placeholder_of_the_argv():
    schema = _schema(user=False, password=True)
    validate_input_schema(schema, "input_schema")
    validate_argv_template(["login", "{user}"], schema, "argv_template")
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_argv_template(["login", "{user}", "{password}"], schema, "argv_template")
    assert caught.value.code == "secret_input_in_argv"


def test_a_secret_is_not_an_unused_parameter():
    schema = _schema(password=True)
    validate_input_schema(schema, "input_schema")
    validate_argv_template(["login"], schema, "argv_template")


def test_the_model_never_sees_the_keyword_and_the_run_knows_which_inputs():
    schema = _schema(user=False, password=True)
    assert "x-collhive-secret" not in json.dumps(model_input_schema(schema))
    assert declared_secret_inputs(schema) == ["password"]


class _Tool:
    name = "login"
    description = "Log in"
    input_schema = _schema(user=False, password=True)
    read_only = False
    destructive = False
    live_view = False
    position = 0

    def __init__(self, schema=None):
        if schema is not None:
            self.input_schema = schema


def test_the_manifest_entry_lists_secret_inputs_only_when_there_are_some():
    secret = environment_manifest(display_name="Env", exec_tool_enabled=False, tools=[_Tool()])[
        "tools"
    ]
    plain = environment_manifest(
        display_name="Env", exec_tool_enabled=False, tools=[_Tool(_schema(user=False))]
    )["tools"]
    [login] = [t for t in secret if t["name"] == "login"]
    assert login["x-collhive-secret-inputs"] == ["password"]
    [other] = [t for t in plain if t["name"] == "login"]
    assert "x-collhive-secret-inputs" not in other


# --- a workspace that takes secrets offers no model-written code ---


def _names(tools):
    return [t["name"] for t in tools]


def test_takes_secrets_is_one_function_over_the_tools_input_schemas():
    assert takes_secrets([_schema(user=False, password=True)])
    assert takes_secrets([_schema(user=False), _schema(password=True)])
    assert not takes_secrets([_schema(user=False)])
    assert not takes_secrets([])


def test_a_workspace_that_takes_secrets_has_no_exec_and_no_write_file_in_its_manifest():
    secret = environment_manifest(display_name="Env", exec_tool_enabled=True, tools=[_Tool()])
    names = _names(secret["tools"])
    assert "exec" not in names and "write_file" not in names
    # What stays: the session tools, the declared tool, read_file and import_attachment.
    assert {"login", "read_file", "import_attachment", "session_start", "session_end"} <= set(names)


def test_a_workspace_that_takes_no_secret_keeps_exec_and_write_file():
    plain = environment_manifest(
        display_name="Env", exec_tool_enabled=True, tools=[_Tool(_schema(user=False))]
    )
    assert {"exec", "write_file"} <= set(_names(plain["tools"]))


def test_turning_exec_on_in_a_workspace_that_takes_secrets_is_refused_with_the_rule():
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_secret_workspace(
            exec_tool_enabled=True, input_schemas=[_schema(user=False, password=True)]
        )
    assert caught.value.code == "workspace_takes_secrets"
    assert caught.value.field == "exec_tool_enabled"
    assert (
        caught.value.message == "This workspace takes secrets, so the command tool must stay off."
    )
    validate_secret_workspace(exec_tool_enabled=False, input_schemas=[_schema(password=True)])
    validate_secret_workspace(exec_tool_enabled=True, input_schemas=[_schema(user=False)])


# --- definitions: the version gates ---


def _workspace(schema: int, tool_schema: dict | None):
    document = yaml.safe_load(WORKSPACE_YAML)
    document["requires"]["definition_schema"] = schema
    if tool_schema is not None:
        document["tools"] = [
            {
                "name": "login",
                "input_schema": tool_schema,
                "argv_template": ["login"],
            }
        ]
    return parse_definition_upload(make_zip({"definition.yaml": yaml.safe_dump(document)}))


@pytest.mark.parametrize("schema", [1, 2, 3, 4, 5])
def test_a_workspace_with_a_secret_input_needs_schema_6(schema):
    with pytest.raises(DefinitionError) as caught:
        _workspace(schema, _schema(password=True))
    assert caught.value.field == "requires.definition_schema"


def test_schema_6_accepts_a_secret_input_and_an_older_one_without_secrets_is_unchanged():
    assert _workspace(6, _schema(password=True)).definition.tools[0].name == "login"
    assert _workspace(1, None).definition.tools[0].name == "hello"


# --- service listings ---


def _listing(schema: dict, *, context_api: int = 7, runtime: str = "python") -> str:
    return json.dumps(
        {
            "runtime": runtime,
            "context_api": context_api,
            "tools": [
                {
                    "name": "login",
                    "description": "d",
                    "input_schema": schema,
                    "read_only": False,
                    "destructive": False,
                }
            ],
        }
    )


def test_a_service_listing_with_a_secret_needs_context_api_7():
    tools = interpret_list(
        runtime="python", exit_code=0, stdout=_listing(_schema(password=True)), stderr=""
    ).tools
    assert declared_secret_inputs(tools[0]["input_schema"]) == ["password"]
    with pytest.raises(ToolExtractionError, match="needs context API 7"):
        interpret_list(
            runtime="python",
            exit_code=0,
            stdout=_listing(_schema(password=True), context_api=6),
            stderr="",
        )


def test_a_stdio_mcp_server_takes_no_secret():
    with pytest.raises(ToolExtractionError, match="stdio MCP"):
        interpret_list(
            runtime="stdio_mcp",
            exit_code=0,
            stdout=_listing(_schema(password=True), context_api=2, runtime="stdio_mcp"),
            stderr="",
        )


def test_a_service_with_no_secret_lists_as_before():
    tools = interpret_list(
        runtime="python",
        exit_code=0,
        stdout=_listing(_schema(user=False), context_api=6),
        stderr="",
    ).tools
    assert declared_secret_inputs(tools[0]["input_schema"]) == []


# --- the runner's stdin for a call ---


def _exec(**fields) -> ExecRequest:
    return ExecRequest(argv=["x"], timeout=5, **fields)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_the_exec_request_takes_stdin_only_as_base64_within_the_limit():
    assert _exec(stdin=_b64(b"abc")).stdin == _b64(b"abc")
    assert _exec().stdin is None
    for bad in (
        "not base64!",
        _b64(b""),
        _b64(b"x" * (SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES + 1)),
    ):
        with pytest.raises(ValidationError):
            _exec(stdin=bad)
    assert _exec(stdin=_b64(b"x" * SANDBOX_RUNNER_EXEC_STDIN_MAX_BYTES))


def test_a_refused_stdin_never_prints_the_value():
    value = _b64(b"hunter2" * 20000)
    with pytest.raises(ValidationError) as caught:
        _exec(stdin=value)
    assert "hunter2" not in str(caught.value) and value[:40] not in str(caught.value)


def test_the_stdin_document_is_one_json_object_with_a_version():
    swap_stdin = secret_inputs.stdin_document(
        {"password": {"value": "p\u00e4ss", "origin": "https://example.com"}}
    )
    assert json.loads(swap_stdin) == {
        "collhive_stdin": 1,
        "inputs": {"password": {"value": "p\u00e4ss", "origin": "https://example.com"}},
    }


def _client(handler) -> SandboxRunnerClient:
    return SandboxRunnerClient("http://runner", "t", transport=httpx2.MockTransport(handler))


def _ok(request: httpx2.Request, seen: list[bytes]) -> httpx2.Response:
    seen.append(request.content)
    return httpx2.Response(
        200, json={"outcome": "completed", "exit_code": 0, "stdout": "", "stderr": ""}
    )


@pytest.mark.asyncio
async def test_an_exec_without_stdin_sends_the_body_it_always_did():
    seen: list[bytes] = []
    client = _client(lambda r: _ok(r, seen))
    await client.exec("sb", ["echo"], 5.0, declared=True)
    body = json.loads(seen[0])
    assert "stdin" not in body
    assert set(body) == {"argv", "timeout", "declared"}


@pytest.mark.asyncio
async def test_an_exec_with_stdin_sends_it_and_a_predating_runner_is_named():
    seen: list[bytes] = []
    client = _client(lambda r: _ok(r, seen))
    await client.exec("sb", ["echo"], 5.0, declared=True, stdin=b"hunter2")
    assert base64.b64decode(json.loads(seen[0])["stdin"]) == b"hunter2"

    def old_runner(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            422,
            json={"detail": [{"type": "extra_forbidden", "loc": ["body", "stdin"], "msg": "x"}]},
        )

    with pytest.raises(SandboxRunnerPredatesSecretStdinClientError) as caught:
        await _client(old_runner).exec("sb", ["echo"], 5.0, declared=True, stdin=b"hunter2")
    assert "update the sandbox runner" in str(caught.value)
    assert "hunter2" not in str(caught.value) and "hunter2" not in repr(caught.value)


# --- the shims' declaration ---

SHIM = Path(__file__).resolve().parents[2] / "service_runtime" / "python"
PY_SERVICE = '''
from collhive import tool, Secret

@tool
def sign_in(context, user: str, password: Secret):
    """Sign in."""
    return {"origin": context.secret_origin("password"), "len": len(password)}
'''


def _python(module: str, service: Path, **kw):
    return subprocess.run(
        [sys.executable, "-m", module, str(service)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        cwd=service.parent,
        timeout=60,
        **kw,
    )


def test_the_python_shim_declares_a_secret_parameter_and_gives_the_tool_its_origin(tmp_path):
    service = tmp_path / "service.py"
    service.write_text(PY_SERVICE)
    listed = json.loads(_python("collhive._list", service).stdout)
    assert listed["context_api"] == 7
    props = listed["tools"][0]["input_schema"]["properties"]
    assert props["password"]["x-collhive-secret"] is True
    assert "x-collhive-secret" not in props["user"]
    payload = json.dumps(
        {
            "tool": "sign_in",
            "args": {"user": "u", "password": "hunter2"},
            "context": {
                "call_id": "c",
                "user": {"id": "1"},
                "secret_origins": {"password": "https://example.com"},
            },
        }
    )
    done = _python("collhive._run", service, input=payload)
    document = json.loads(done.stdout.strip().splitlines()[-1])
    assert document["result"] == {"origin": "https://example.com", "len": 7}


# --- review follow-ups ---


@pytest.mark.parametrize("keyword,value", [("minLength", 3), ("maxLength", 9), ("pattern", "^a")])
def test_a_secret_takes_no_length_or_pattern_constraint(keyword, value):
    # A validation error would quote or hint at what was typed.
    with pytest.raises(EnvironmentDefinitionError) as caught:
        validate_input_schema(
            {
                "type": "object",
                "properties": {"p": {"type": "string", "x-collhive-secret": True, keyword: value}},
            },
            "input_schema",
        )
    assert caught.value.code == "secret_input_invalid"
    assert keyword in str(caught.value)


def test_a_service_listing_refuses_a_constraint_on_a_secret():
    schema = _schema(password=True)
    schema["properties"]["password"]["maxLength"] = 5
    with pytest.raises(ToolExtractionError, match="maxLength"):
        interpret_list(runtime="python", exit_code=0, stdout=_listing(schema), stderr="")


@pytest.mark.asyncio
async def test_a_consulted_run_can_neither_deliver_nor_use_a_placeholder(monkeypatch):
    held = {
        1: secret_inputs.TurnSecret(
            id=1, value="hunter2hunter2", tool="t", server_id=SERVER, origin=None, call_id="c"
        )
    }

    async def read(*_a):
        return held

    monkeypatch.setattr(secret_inputs.turn_secrets, "read", read)
    common = {
        "mcp_server_id": SERVER,
        "tool": "t",
        "user_id": SERVER,
        "conversation_id": SERVER,
        "prompt_id": SERVER,
        "deliver": "stdin",
        "nested": True,
    }
    with pytest.raises(ModelRetry, match="consulted"):
        await secret_inputs.prepare(declared=["pw"], arguments={"pw": "secret:1"}, **common)
    with pytest.raises(ModelRetry, match="consulted"):
        await secret_inputs.prepare(declared=[], arguments={"x": "secret:1"}, **common)


@pytest.mark.asyncio
async def test_every_value_the_turn_holds_is_scrubbed_even_when_the_call_delivers_none(
    monkeypatch,
):
    held = {
        1: secret_inputs.TurnSecret(
            id=1, value="hunter2hunter2", tool="t", server_id=SERVER, origin=None, call_id="c"
        )
    }

    async def read(*_a):
        return held

    monkeypatch.setattr(secret_inputs.turn_secrets, "read", read)
    swap = await secret_inputs.prepare(
        mcp_server_id=SERVER,
        tool="read_file",
        declared=[],
        arguments={"path": "state.txt"},
        user_id=SERVER,
        conversation_id=SERVER,
        prompt_id=SERVER,
        deliver="stdin",
    )
    assert swap.stdin is None and swap.delivered == ()
    assert swap.scrub({"text": "saved hunter2hunter2"}) == {"text": f"saved {SECRET_SCRUB_MARKER}"}


def test_a_native_mcp_servers_own_manifest_cannot_declare_a_secret():
    from backend.mcp_client.tool_resolver import _secret_meta

    entry = {"name": "login", "x-collhive-secret-inputs": ["pw"]}

    class Server:
        def __init__(self, kind):
            self.kind = kind

    assert _secret_meta(Server("native_mcp"), entry) == {}
    assert _secret_meta(Server("wrapper"), entry) == {}
    assert _secret_meta(Server("environment"), entry) == {"secret_inputs": ["pw"]}
    assert _secret_meta(Server("service"), entry) == {"secret_inputs": ["pw"]}


def test_a_service_scrubs_a_typed_value_of_any_length_but_its_own_secrets_only_from_four():
    from backend.environments.service_scrub import scrub_forms, scrub_text

    forms = scrub_forms(["ab", "abcd"], any_length=["12"])
    cleaned = scrub_text("ab abcd 12", forms)
    assert "12" not in cleaned and "abcd" not in cleaned and "ab " in cleaned


def test_the_service_shim_scrubs_the_calls_typed_values_in_its_logs_and_live_view_lines():
    code = (
        "from collhive import _context\n"
        "logs = _context.LogBuffer()\n"
        "context = _context.Context.from_payload({'typed_values': ['42']}, logs)\n"
        "_context.set_secrets(context.scrub_list())\n"
        "context.log('the code is 42')\n"
        "print(logs.lines, _context.scrub_text('status: 42'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SHIM)},
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert "42" not in done.stdout and done.stdout.count("[redacted]") == 2


def test_a_typed_value_is_past_its_age_after_the_cap():
    from datetime import UTC, datetime, timedelta

    from backend.constants import ASK_USER_SECRET_MAX_AGE_SECONDS
    from backend.services.turn_secrets import TurnSecret

    now = datetime.now(UTC)
    fresh = TurnSecret(1, "v", "t", "s", None, "c", now.isoformat())
    old = TurnSecret(
        1,
        "v",
        "t",
        "s",
        None,
        "c",
        (now - timedelta(seconds=ASK_USER_SECRET_MAX_AGE_SECONDS + 5)).isoformat(),
    )
    assert not fresh.too_old() and old.too_old()
    assert TurnSecret(1, "v", "t", "s", None, "c").too_old()  # no stamp: not trusted


def test_the_docker_tests_tool_template_passes_the_real_validation():
    # The CI-only Docker test builds this tool: its command must be a valid argv template (a
    # literal '{' is refused), and the probe's pattern must not match its own command line.
    import re

    from backend.tests.fixtures import secret_docker_tool as docker_test

    spec = docker_test._sign_in()
    validate_input_schema(spec.input_schema, "input_schema")
    validate_argv_template(spec.argv_template, spec.input_schema, "argv_template")
    assert docker_test.PASSWORD not in docker_test._PROBE
    assert docker_test.PASSWORD not in docker_test._TOOL_RUNNING
    assert re.search(docker_test._PATTERN, docker_test.PASSWORD)
    assert not re.search(docker_test._PATTERN, docker_test._PROBE)


def test_the_own_uid_probe_proves_what_it_can_read_and_finds_a_planted_value(tmp_path):
    # The Docker test's probe, run here against a fake tool process: it prints a marker for what it
    # could read, and (only then) names any file holding the value.
    import re
    import time

    from backend.tests.fixtures import secret_docker_tool as probe

    marker_dir = tmp_path / "work"
    marker_dir.mkdir()
    tool = subprocess.Popen(["sh", "-c", "sleep 8; :"], env={**os.environ, "X": "1"})
    try:
        time.sleep(0.5)
        script = probe._OWN_PROBE.replace("/work", str(marker_dir))
        clean = subprocess.run(["sh", "-c", script], capture_output=True, text=True).stdout
        assert {"environ-readable", "work-readable", "probe-done"} <= set(clean.split())
        assert not re.search(r"/(work|tmp)/|/proc/", clean)
        (marker_dir / "leak.txt").write_text(probe.PASSWORD)
        leaked = subprocess.run(["sh", "-c", script], capture_output=True, text=True).stdout
        assert str(marker_dir / "leak.txt") in leaked
    finally:
        tool.kill()
