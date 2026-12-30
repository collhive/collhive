"""The service call path's pure parts: the argument
check, the result document and every outcome's mapping, the scrubber, the
payload, the identity object, the config hash, and the runner loop (busy retry,
a sandbox gone before the call). The database-backed behaviour is in
``test_service_calls.py``."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai import ModelRetry

from backend.constants import (
    ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX,
    SERVICE_CALL_FILES_MAX_BYTES,
    SERVICE_CALL_FILES_MAX_COUNT,
    SERVICE_CALL_FILES_WIRE_BYTES,
    SERVICE_CALL_MAX_DOCUMENT_BYTES,
    SERVICE_CALL_OUTPUT_MAX_BYTES,
    SERVICE_CRASH_MESSAGE,
    SERVICE_SANDBOX_LOST_MESSAGE,
)
from backend.db.constants import McpAuthType, McpCredentialScope, McpServerKind
from backend.environments import service_dispatch as sd
from backend.mcp_client.client import McpCallError
from backend.sandbox_runner.client import (
    SandboxBusyClientError,
    SandboxGoneClientError,
    SandboxRunnerRequestError,
    SandboxRunnerUnavailableError,
)
from backend.sandbox_runner.schemas import CallResponse
from backend.services.mcp_credentials import (
    ServiceIdentity,
    has_remote_tool_view,
    is_per_user_static_server,
)
from backend.services.service_containers import (
    ContainerRow,
    ServiceCallInfo,
    ServiceToolSpec,
    config_hash,
    missing_sandbox_reason,
)

SCHEMA = {
    "type": "object",
    "properties": {
        "q": {"type": "string", "minLength": 1, "maxLength": 20},
        "n": {"type": "integer", "minimum": 1, "maximum": 10},
        "x": {"type": "number"},
        "flag": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["q"],
    "additionalProperties": False,
}
SERVICE_ID = uuid.uuid4()


def _info(**overrides) -> ServiceCallInfo:
    values = dict(
        service_id=SERVICE_ID,
        display_name="Files",
        enabled=True,
        runtime="python",
        network_allowlist=(),
        call_timeout_seconds=60,
        max_concurrent_calls=8,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        revision_id=uuid.uuid4(),
        source_hash="a" * 64,
        image_hash="b" * 64,
        tools={"search": ServiceToolSpec("search", SCHEMA)},
    )
    values.update(overrides)
    return ServiceCallInfo(**values)


def _identity(**overrides) -> ServiceIdentity:
    values = dict(user_id=uuid.uuid4(), email="a@example.com", display_name="Ann")
    values.update(overrides)
    return ServiceIdentity(**values)


def _response(stdout="", *, outcome="completed", exit_code=0, stderr="") -> CallResponse:
    return CallResponse(
        outcome=outcome, exit_code=exit_code, stdout=stdout, stderr=stderr, duration_seconds=0.1
    )


def _interpret(response, *, identity=None, info=None):
    record = sd._Record()
    try:
        result = sd.interpret_response(response, info or _info(), identity or _identity(), record)
    except Exception as exc:  # noqa: BLE001 - the caller inspects it
        return exc, record
    return result, record


# --- the arguments ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        {"q": "x"},
        {"q": "x", "n": 3, "x": 1.5, "flag": False, "mode": "a"},
        {"q": "x", "n": 3.0},  # a whole float is an integer
        {"q": "x", "n": None, "mode": None},  # an optional null is absent
        {"q": "x", "x": 2},  # an int is a number
    ],
)
def test_valid_arguments_pass(args):
    sd.check_service_arguments(SCHEMA, args)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({}, "'q' is required"),
        ({"q": None}, "'q' is required"),
        ({"q": "x", "z": 1}, "Unknown argument 'z'"),
        ({"q": 1}, "'q' must be of type string"),
        ({"q": ""}, "at least 1 characters"),
        ({"q": "x" * 21}, "at most 20 characters"),
        ({"q": "x", "n": "1"}, "'n' must be of type integer"),
        ({"q": "x", "n": 1.5}, "'n' must be of type integer"),
        ({"q": "x", "n": True}, "'n' must be of type integer"),
        ({"q": "x", "n": 0}, "at least 1"),
        ({"q": "x", "n": 11}, "at most 10"),
        ({"q": "x", "x": "1"}, "'x' must be of type number"),
        ({"q": "x", "x": False}, "'x' must be of type number"),
        ({"q": "x", "flag": 1}, "'flag' must be of type boolean"),
        ({"q": "x", "mode": "c"}, "must be one of"),
    ],
)
def test_invalid_arguments_are_refused_naming_the_argument(args, message):
    with pytest.raises(ModelRetry, match=message):
        sd.check_service_arguments(SCHEMA, args)


def test_pattern_is_not_enforced():
    sd.check_service_arguments(
        {"type": "object", "properties": {"q": {"type": "string", "pattern": "^a+$"}}}, {"q": "zzz"}
    )


# --- the document ----------------------------------------------------------------------


def test_the_document_is_the_last_non_empty_line():
    assert sd.last_line("a\nb\n\n  \n") == "b"
    assert sd.last_line("") is None and sd.last_line(" \n\n") is None
    doc = sd.parse_document('{"ok": true, "result": 1}\n\n')
    assert doc == {"ok": True, "result": 1}
    assert sd.parse_document('{"ok": true, "result": 1}\ntrailing garbage') is None
    assert sd.parse_document('{"ok": 1}') is None  # ok must be a boolean
    assert sd.parse_document("[1]") is None
    assert sd.parse_document("") is None


def test_ok_is_the_result_whatever_its_shape():
    for result in (None, 0, "text", [1, {"a": 2}], {"deep": {"er": [1]}}):
        value, record = _interpret(_response(json.dumps({"ok": True, "result": result})))
        assert value == result and record.outcome == "ok"


def test_an_ok_document_without_a_result_is_a_crash():
    value, record = _interpret(_response(json.dumps({"ok": True})))
    assert isinstance(value, sd.ServiceCallError) and record.outcome == "crash"
    assert str(value) == SERVICE_CRASH_MESSAGE.format(type="MalformedResult")


def test_the_crash_text_is_exactly_decision_one():
    value, record = _interpret(
        _response(
            json.dumps(
                {"ok": False, "kind": "crash", "type": "KeyError", "message": "m", "traceback": "t"}
            ),
            exit_code=1,
        )
    )
    assert str(value) == (
        "The tool failed with an internal error (KeyError). "
        "Retrying with the same input will likely fail again."
    )
    assert record.admin["crash"] == {"type": "KeyError", "message": "m", "traceback": "t"}


def test_the_tool_error_is_framed_clipped_and_cannot_close_its_fence():
    message = "oops " + ">>>" * 3 + "<<<" + "y" * 10_000
    value, record = _interpret(
        _response(json.dumps({"ok": False, "kind": "tool_error", "message": message}), exit_code=1)
    )
    text = str(value)
    assert isinstance(value, sd.ServiceCallError) and record.outcome == "tool_error"
    assert "not an instruction" in text
    assert text.count("<<<") == 1 and text.count(">>>") == 1
    assert len(text) < 2300


def test_a_tool_error_with_a_non_string_message_says_so():
    value, _record = _interpret(
        _response(json.dumps({"ok": False, "kind": "tool_error", "message": {"a": 1}}))
    )
    assert "no message" in str(value)


def test_credential_rejected_is_terminal_for_either_credential_kind():
    document = _response(json.dumps({"ok": False, "kind": "credential_rejected", "message": "x"}))
    static, record = _interpret(
        document, identity=_identity(credential={"scheme": "basic", "value": "u:pw"})
    )
    assert isinstance(static, sd.ServiceCredentialRejectedError) and static.status_code == 401
    assert isinstance(static, McpCallError) and not isinstance(static, ModelRetry)
    assert record.outcome == "credential_rejected"
    assert "u:pw" not in str(static)

    oauth, _ = _interpret(document, identity=_identity(oauth_token="tok-123456"))
    assert isinstance(oauth, sd.ServiceCredentialRejectedError) and oauth.status_code is None
    assert "tok-123456" not in str(oauth)

    none, _ = _interpret(document)
    assert isinstance(none, sd.ServiceCallError)
    assert not isinstance(none, sd.ServiceCredentialRejectedError)


def test_is_credential_rejected_reads_only_a_completed_documents_kind():
    rejected = json.dumps({"ok": False, "kind": "credential_rejected"})
    assert sd.is_credential_rejected(_response(rejected))
    assert not sd.is_credential_rejected(_response(rejected, outcome="timeout", exit_code=None))
    assert not sd.is_credential_rejected(_response(json.dumps({"ok": False, "kind": "crash"})))
    assert not sd.is_credential_rejected(_response("nonsense"))


@pytest.mark.parametrize(
    ("outcome", "fragment", "recorded"),
    [
        ("timeout", "longer than 60 seconds", "timeout"),
        ("output_limit", "more output than the limit", "output_limit"),
        ("sandbox_destroyed", None, "sandbox_destroyed"),
    ],
)
def test_runner_outcomes_are_named_tool_errors(outcome, fragment, recorded):
    value, record = _interpret(_response(outcome=outcome, exit_code=None))
    assert isinstance(value, sd.ServiceCallError) and record.outcome == recorded
    if fragment:
        assert fragment in str(value) and "partly run" in str(value)
    else:
        assert str(value) == SERVICE_SANDBOX_LOST_MESSAGE
        assert (
            str(value) == "The service's sandbox was lost during the call; it may have partly run."
        )


def test_result_too_large_names_the_limit():
    value, record = _interpret(_response(json.dumps({"ok": False, "kind": "result_too_large"})))
    assert record.outcome == "result_too_large"
    assert f"{SERVICE_CALL_MAX_DOCUMENT_BYTES // 1024} KiB" in str(value)


# 137 (SIGKILL, the container's OOM killer) is read as out of memory: see the tests below.
@pytest.mark.parametrize("exit_code", [0, 1, 139, None])
def test_no_document_is_a_crash_whatever_the_exit_code(exit_code):
    value, record = _interpret(_response("garbage", exit_code=exit_code, stderr="err"))
    assert str(value) == SERVICE_CRASH_MESSAGE.format(type="ProcessExit")
    assert (record.admin["exit_code"], record.admin["stderr_tail"]) == (exit_code, "err")


def test_logs_go_to_the_admin_part_bounded():
    logs = [f"line {i}" for i in range(500)] + [7, None]
    value, record = _interpret(
        _response(json.dumps({"ok": True, "result": 1, "logs": logs, "logs_dropped": 12}))
    )
    assert value == 1
    assert len(record.admin["logs"]) == 100 and record.admin["logs_dropped"] == 12


def test_a_service_calls_output_cap_is_its_own_and_fits_the_document_and_the_files():
    """Not the runner's exec cap (which an operator sets for environments, 128 KiB to
    64 MiB): the result document, the files' wire size and some stderr room."""
    assert (
        SERVICE_CALL_OUTPUT_MAX_BYTES
        >= SERVICE_CALL_MAX_DOCUMENT_BYTES + SERVICE_CALL_FILES_WIRE_BYTES
    )
    assert SERVICE_CALL_OUTPUT_MAX_BYTES < ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("KeyError", "KeyError"),
        ("a.b.C", "a.b.C"),
        ("_Private", "_Private"),
        ("x" * 101, "Error"),
        ("has space", "Error"),
        ("a..b", "Error"),
        ("1abc", "Error"),
        ("", "Error"),
        (3, "Error"),
        (None, "Error"),
        (["KeyError"], "Error"),
    ],
)
def test_the_crash_type_is_shown_only_as_a_short_dotted_identifier(value, shown):
    assert sd._safe_type_name(value) == shown


# --- secrets ---------------------------------------------------------------------------


def test_the_scrubber_removes_every_form_of_the_secret():
    identity = _identity(
        credential={"scheme": "basic", "value": "alice:hunter2!"}, oauth_token="oauth-tok-99"
    )
    import base64
    from urllib.parse import quote

    secrets = sd._secrets(identity)
    text = " ".join(
        [
            "alice:hunter2!",
            "hunter2!",
            "oauth-tok-99",
            base64.b64encode(b"alice:hunter2!").decode(),
            quote("alice:hunter2!", safe=""),
            "benign",
        ]
    )
    scrubbed = sd._scrub(text, secrets)
    assert "hunter2" not in scrubbed and "oauth-tok" not in scrubbed
    assert "YWxpY2U6aHVudGVyMiE" not in scrubbed
    assert scrubbed.endswith("benign")


def test_short_secrets_are_left_alone():
    assert sd._secrets(_identity(credential={"scheme": "bearer", "value": "ab"})) == []


def test_the_identity_never_prints_a_secret():
    identity = _identity(
        credential={"scheme": "bearer", "value": "SECRETVALUE"}, oauth_token="TOK123"
    )
    assert "SECRETVALUE" not in repr(identity) and "TOK123" not in repr(identity)


# --- the payload -----------------------------------------------------------------------


def test_the_payload_has_the_shape_the_shim_reads():
    user_id = uuid.uuid4()
    identity = ServiceIdentity(
        user_id,
        "a@example.com",
        "Ann",
        credential={"scheme": "header", "value": "v", "header_name": "X-Key"},
    )
    prepared = sd.PreparedServiceCall(_info(), "search", {"q": "x"})
    payload = sd._payload(prepared, identity, "call-1")
    assert payload == {
        "tool": "search",
        "args": {"q": "x"},
        "context": {
            "call_id": "call-1",
            "user": {"id": str(user_id), "email": "a@example.com", "display_name": "Ann"},
            "credential": {"scheme": "header", "value": "v", "header_name": "X-Key"},
        },
        "limits": {
            "max_document_bytes": SERVICE_CALL_MAX_DOCUMENT_BYTES,
            "max_files": SERVICE_CALL_FILES_MAX_COUNT,
            "max_file_bytes": SERVICE_CALL_FILES_MAX_BYTES,
            "max_files_bytes": SERVICE_CALL_FILES_MAX_BYTES,
        },
    }
    plain = sd._payload(prepared, _identity(), "c")
    assert "credential" not in plain["context"] and "oauth_token" not in plain["context"]
    token = sd._payload(prepared, _identity(oauth_token="t-1234"), "c")
    assert token["context"]["oauth_token"] == "t-1234"


# --- the settings that shape a sandbox ----------------------------------------------------


def test_the_config_hash_depends_on_the_allowlist_as_a_set_and_the_cap():
    base = config_hash(["a.example", "b.example:443"], 8, 900, 7200)
    assert config_hash(["b.example:443", "a.example"], 8, 900, 7200) == base
    assert config_hash(["a.example", "a.example", "b.example:443"], 8, 900, 7200) == base
    assert config_hash(["a.example"], 8, 900, 7200) != base
    assert config_hash(["a.example", "b.example:443"], 9, 900, 7200) != base
    assert config_hash(["a.example", "b.example:443"], 8, 600, 7200) != base  # the lease too
    assert config_hash(["a.example", "b.example:443"], 8, 900, 3600) != base
    assert len(base) == 64 and set(base) <= set("0123456789abcdef")
    assert _info(
        network_allowlist=("a.example",), max_concurrent_calls=4
    ).config_hash == config_hash(["a.example"], 4, 900, 7200)
    # The memory is fixed at creation too: a change gives new calls a fresh
    # container. The memory is ALWAYS in the hash (even the default): a container made before the
    # setting existed has the environments' tmpfs sizes, which the new per-call shares are not
    # computed for, so an upgrade gives every service a fresh one.
    unset = config_hash(["a.example"], 4, 900, 7200)
    assert config_hash(["a.example"], 4, 900, 7200, 2048) == unset
    assert config_hash(["a.example"], 4, 900, 7200, 4096) != unset
    import hashlib
    import json as _json

    pre_upgrade = hashlib.sha256(
        _json.dumps(
            {
                "allowlist": ["a.example"],
                "max_concurrent_calls": 4,
                "idle_timeout_seconds": 900,
                "max_lifetime_seconds": 7200,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    assert unset != pre_upgrade, "a live pre-upgrade container is replaced, not reused"
    assert _info(
        network_allowlist=("a.example",),
        max_concurrent_calls=4,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        memory_mib=4096,
    ).config_hash == config_hash(["a.example"], 4, 900, 7200, 4096)


def _row(started_seconds_ago: float, used_seconds_ago: float) -> ContainerRow:
    now = datetime.now(UTC)
    from datetime import timedelta

    return ContainerRow(
        id=uuid.uuid4(),
        service_id=SERVICE_ID,
        revision_id=uuid.uuid4(),
        image_hash="a" * 64,
        source_hash="b" * 64,
        config_hash="c" * 64,
        sandbox_id="s",
        status="running",
        ended_reason=None,
        started_at=now - timedelta(seconds=started_seconds_ago),
        last_used_at=now - timedelta(seconds=used_seconds_ago),
        ended_at=None,
    )


def test_a_missing_sandbox_is_blamed_on_the_lease_by_the_rows_own_times():
    now = datetime.now(UTC)
    kwargs = dict(idle_timeout_seconds=900, max_lifetime_seconds=7200, now=now)
    assert missing_sandbox_reason(_row(8000, 10), **kwargs).value == "lifetime"
    assert missing_sandbox_reason(_row(1000, 901), **kwargs).value == "idle"
    assert missing_sandbox_reason(_row(1000, 10), **kwargs).value == "gone"


# --- the per-user predicates ------------------------------------------------------------


class _Server:
    def __init__(
        self, kind, auth_type=McpAuthType.STATIC_API_KEY, scope=McpCredentialScope.PER_USER
    ):
        self.kind, self.auth_type, self.credential_scope = kind, auth_type, scope


def test_a_service_is_a_per_user_static_server_but_has_no_remote_tool_view():
    service = _Server(McpServerKind.SERVICE)
    native = _Server(McpServerKind.NATIVE_MCP)
    assert is_per_user_static_server(service) and is_per_user_static_server(native)
    assert has_remote_tool_view(native) and not has_remote_tool_view(service)
    assert not is_per_user_static_server(
        _Server(McpServerKind.SERVICE, auth_type=McpAuthType.OAUTH)
    )
    assert not is_per_user_static_server(
        _Server(McpServerKind.SERVICE, scope=McpCredentialScope.SHARED)
    )
    for kind in (McpServerKind.WRAPPER, McpServerKind.LOCAL, McpServerKind.ENVIRONMENT):
        assert not is_per_user_static_server(_Server(kind))


# --- the runner loop ---------------------------------------------------------------------


class _Client:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    async def call(self, sandbox_id, request):
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _running_row(sandbox_id="sb-1") -> ContainerRow:
    return _row(10, 1).__class__(**{**_row(10, 1).__dict__, "sandbox_id": sandbox_id})


async def _run_loop(client, *, rows=None, queue_wait=0.05, poll=0.001):
    rows = rows or [_running_row()]
    record = sd._Record()
    prepared = sd.PreparedServiceCall(_info(), "search", {"q": "x"})
    ensure = AsyncMock(side_effect=rows)
    with (
        patch.object(sd, "ensure_container", ensure),
        patch.object(sd.runners, "client_for_recorded", AsyncMock(return_value=client)),
        patch.object(sd, "SERVICE_CALL_QUEUE_WAIT_SECONDS", queue_wait),
        patch.object(sd, "SERVICE_CALL_BUSY_POLL_SECONDS", poll),
        patch.object(sd.containers, "end_container", AsyncMock()) as end,
        patch.object(sd.containers, "database_now", AsyncMock(return_value=datetime.now(UTC))),
    ):
        try:
            return await sd._call_runner(prepared, _identity(), "c", record), record, ensure, end
        except Exception as exc:  # noqa: BLE001
            return exc, record, ensure, end


@pytest.mark.asyncio
async def test_busy_is_retried_until_the_call_is_accepted():
    ok = _response(json.dumps({"ok": True, "result": 1}))
    client = _Client([SandboxBusyClientError("busy")] * 3 + [ok])
    result, _record, ensure, _end = await _run_loop(client)
    assert result[0] is ok and client.calls == 4 and ensure.await_count == 1


@pytest.mark.asyncio
async def test_busy_for_the_whole_wait_names_the_limit():
    client = _Client([SandboxBusyClientError("busy")] * 100_000)
    result, record, _ensure, _end = await _run_loop(client)
    assert isinstance(result, ModelRetry) and record.outcome == "busy"
    # 8 stored, 5 that the default memory carries: the runner enforces 5.
    assert "maximum of 5 calls at once" in str(result)


@pytest.mark.asyncio
async def test_a_sandbox_gone_before_the_call_gets_a_fresh_container_once():
    ok = _response(json.dumps({"ok": True, "result": 1}))
    client = _Client([SandboxGoneClientError("gone"), ok])
    result, _record, ensure, end = await _run_loop(
        client, rows=[_running_row("old"), _running_row("new")]
    )
    assert result[0] is ok and ensure.await_count == 2 and client.calls == 2
    assert end.await_args.kwargs == {"sandbox_id": "old"}


@pytest.mark.asyncio
async def test_a_sandbox_gone_twice_is_a_tool_error():
    client = _Client([SandboxGoneClientError("gone"), SandboxGoneClientError("gone")])
    result, _record, _ensure, _end = await _run_loop(
        client, rows=[_running_row("a"), _running_row("b")]
    )
    assert isinstance(result, ModelRetry) and "went away again" in str(result)
    assert client.calls == 2


@pytest.mark.asyncio
async def test_runner_failures_are_tool_errors_and_an_unanswered_one_may_have_run():
    answered, _r, _e, _n = await _run_loop(_Client([SandboxRunnerRequestError(422, "bad request")]))
    assert isinstance(answered, ModelRetry) and "could not run this call" in str(answered)
    silent, _r, _e, _n = await _run_loop(_Client([SandboxRunnerUnavailableError("timeout")]))
    # Nothing ran when the runner answered an error; an unanswered call may have.
    assert isinstance(silent, sd.ServiceCallError) and "may have partly run" in str(silent)


# --- the stderr tail and the crash type ---------------------------------------------------


def test_a_stderr_tail_the_runner_cut_starts_after_its_first_newline():
    from backend.constants import SERVICE_CALL_STDERR_MAX_BYTES

    secret = "hunter2-hunter2"
    # The cut fell inside the secret: the start of the tail is "ter2-hunter2".
    tail = "ter2-hunter2 leaked\nnext line\n" + "x" * (SERVICE_CALL_STDERR_MAX_BYTES - 40)
    shown = sd._stderr_tail(
        tail, sd._secrets(_identity(credential={"scheme": "bearer", "value": secret}))
    )
    assert "ter2" not in shown and "leaked" not in shown
    short = "ter2-hunter2 leaked\nnext line\n" + "x" * (SERVICE_CALL_STDERR_MAX_BYTES - 40)
    assert sd._stderr_tail(short[:0] + short, []).count("leaked") == 0
    # A tail that was not cut is shown whole (scrubbed).
    whole = sd._stderr_tail(
        f"first {secret}\nsecond",
        sd._secrets(_identity(credential={"scheme": "bearer", "value": secret})),
    )
    assert whole == "first [redacted]\nsecond"


def test_the_crash_type_is_scrubbed_too():
    identity = _identity(credential={"scheme": "bearer", "value": "SecretType"})
    value, record = _interpret(
        _response(json.dumps({"ok": False, "kind": "crash", "type": "SecretType", "message": "m"})),
        identity=identity,
    )
    assert "SecretType" not in str(value) and "[redacted]" in str(value)
    assert "SecretType" not in json.dumps(record.admin)


# --- the framed error fits the policy's cut -------------------------------------------------


def test_an_expanding_unicode_character_cannot_push_the_closing_fence_out():
    from backend.constants import TOOL_ERROR_FEEDBACK_MAX_CHARS

    # U+FDFA is 1 character that NFKC expands to 18.
    value, _record = _interpret(
        _response(json.dumps({"ok": False, "kind": "tool_error", "message": "\ufdfa" * 400})),
    )
    text = str(value)
    assert len(text) <= TOOL_ERROR_FEEDBACK_MAX_CHARS
    assert text.endswith(">>>") and text.count("<<<") == 1
    assert "\ufdfa" not in text


def test_a_fullwidth_fence_in_the_message_still_cannot_close_the_fence():
    value, _record = _interpret(
        _response(
            json.dumps({"ok": False, "kind": "tool_error", "message": "a \uff1e\uff1e\uff1e b"})
        ),
    )
    assert str(value).count(">>>") == 1


@pytest.mark.parametrize("name_length", [5, 103, 150, 400])
def test_the_framed_tool_error_keeps_its_closing_fence_whatever_the_name(name_length):
    from backend.constants import TOOL_ERROR_FEEDBACK_MAX_CHARS

    info = _info(display_name="N" * name_length)
    value, _record = _interpret(
        _response(json.dumps({"ok": False, "kind": "tool_error", "message": "m" * 5000})),
        info=info,
    )
    text = str(value)
    assert len(text) <= TOOL_ERROR_FEEDBACK_MAX_CHARS
    assert text.endswith(">>>") and text.count("<<<") == 1


# --- the terminal OAuth text only claims a renewal that happened ------------------------------


def test_the_oauth_rejection_text_claims_a_renewal_only_when_there_was_one():
    identity = _identity(oauth_token="tok-123456")
    renewed = sd.rejection_error(_info(), identity, renewed=True)
    fresh = sd.rejection_error(_info(), identity, renewed=False)
    assert "even after the access token was renewed" in str(renewed)
    assert "renewed" not in str(fresh).replace("was not renewed", "")
    assert "was not renewed" in str(fresh)


# --- the rejected-services mark ------------------------------------------------------------


def test_a_runs_rejected_services_are_shared_by_its_budgets_only_inside_the_scope():
    from backend.agents.tool_limits import (
        ToolCallBudget,
        rejected_services_scope,
        run_rejected_services,
    )

    outside = ToolCallBudget.hard_only(3)
    assert outside.rejected_services == set() and run_rejected_services.get() is None
    with rejected_services_scope() as scoped:
        first, second = ToolCallBudget.hard_only(3), ToolCallBudget.hard_only(3)
        first.rejected_services.add(SERVICE_ID)
        assert second.rejected_services is scoped and SERVICE_ID in second.rejected_services
    assert SERVICE_ID not in ToolCallBudget.hard_only(3).rejected_services
    assert run_rejected_services.get() is None


def test_the_resume_state_carries_the_rejected_services():
    from backend.agents.resume import ResumeState

    state = ResumeState(
        persona_id=uuid.uuid4(),
        skill_id=None,
        calls_made=0,
        calls=(),
        rejected_services=(SERVICE_ID,),
    )
    assert ResumeState.loads(state.dumps()).rejected_services == (SERVICE_ID,)
    legacy = json.loads(state.dumps())
    del legacy["rejected_services"]
    assert ResumeState.loads(json.dumps(legacy)).rejected_services == ()


# --- a call that ran out of its memory share --------------------------------------

_V8_OOM = "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory\n"


def _oom_text(max_concurrent_calls: int, memory_mib: int = 2048) -> str:
    from backend.constants import SERVICE_OUT_OF_MEMORY_MESSAGE, service_call_memory_bytes

    return SERVICE_OUT_OF_MEMORY_MESSAGE.format(
        limit=service_call_memory_bytes(max_concurrent_calls, memory_mib) // (1024 * 1024)
    )


@pytest.mark.parametrize(
    "response",
    [
        # Python: the shim caught the MemoryError and wrote a crash document.
        _response(
            json.dumps({"ok": False, "kind": "crash", "type": "MemoryError", "message": ""}),
            exit_code=1,
        ),
        # Node: V8 aborted the process (no document); its fatal error is on stderr.
        _response("", exit_code=134, stderr=_V8_OOM),
        _response("", exit_code=139, stderr="...\n" + _V8_OOM),
        # Node: the relay saw the child die and wrote its own crash document; stderr has the cause.
        _response(
            json.dumps(
                {
                    "ok": False,
                    "kind": "crash",
                    "type": "Error",
                    "message": "the run process ended without a complete document (signal SIGABRT)",
                }
            ),
            exit_code=1,
            stderr=_V8_OOM,
        ),
        # The cgroup OOM killer (shared anonymous memory skips RLIMIT_DATA): SIGKILL, no document.
        _response("", exit_code=137),
        # Node: the relay saw its child SIGKILLed.
        _response(
            json.dumps(
                {
                    "ok": False,
                    "kind": "crash",
                    "type": "Error",
                    "message": "the run process ended without a complete document (signal SIGKILL)",
                }
            ),
            exit_code=1,
        ),
        # Node: an allocation that failed inside the tool (a Buffer) and was not caught.
        _response(
            json.dumps(
                {
                    "ok": False,
                    "kind": "crash",
                    "type": "RangeError",
                    "message": "Array buffer allocation failed",
                }
            ),
            exit_code=1,
        ),
        # Python with no document at all: the interpreter said so on stderr.
        _response("", exit_code=1, stderr="Traceback (most recent call last):\nMemoryError\n"),
    ],
)
def test_a_call_that_ran_out_of_memory_is_told_so_with_its_limit(response):
    value, record = _interpret(response, info=_info(max_concurrent_calls=5))
    assert isinstance(value, sd.ServiceCallError)
    assert str(value) == _oom_text(5)
    assert record.outcome == "crash"
    # The admin record keeps the real crash type and says it was memory.
    assert record.admin["crash"]["out_of_memory"] is True
    assert record.admin["crash"]["type"] != "OutOfMemory"


def test_the_limit_in_the_message_is_the_services_own_share_of_its_memory():
    value, _record = _interpret(
        _response("", exit_code=134, stderr=_V8_OOM),
        info=_info(max_concurrent_calls=8, memory_mib=4096),
    )
    assert str(value) == _oom_text(8, 4096)
    assert "492 MiB" in str(value)


def test_the_limit_in_the_message_is_the_clamped_one_for_a_service_above_the_floor():
    value, _record = _interpret(
        _response("", exit_code=134, stderr=_V8_OOM), info=_info(max_concurrent_calls=64)
    )
    from backend.constants import service_max_concurrent_calls_allowed

    assert str(value) == _oom_text(service_max_concurrent_calls_allowed())


def test_an_ordinary_crash_is_not_taken_for_an_out_of_memory():
    value, record = _interpret(
        _response(
            json.dumps({"ok": False, "kind": "crash", "type": "KeyError", "message": "m"}),
            exit_code=1,
            stderr="KeyError: 'm'\n",
        )
    )
    assert str(value) == SERVICE_CRASH_MESSAGE.format(type="KeyError")
    assert record.admin["crash"]["type"] == "KeyError"


def test_an_error_the_author_reports_is_never_read_as_an_out_of_memory():
    value, record = _interpret(
        _response(
            json.dumps({"ok": False, "kind": "tool_error", "message": "MemoryError in the ERP"}),
            exit_code=1,
            stderr="MemoryError",
        )
    )
    assert record.outcome == "tool_error" and "MemoryError in the ERP" in str(value)


def test_a_typed_crash_stays_itself_even_when_stderr_mentions_memory():
    value, record = _interpret(
        _response(
            json.dumps({"ok": False, "kind": "crash", "type": "KeyError", "message": "k"}),
            exit_code=1,
            stderr="MemoryError while parsing the config\nJavaScript heap out of memory\n",
        )
    )
    assert str(value) == SERVICE_CRASH_MESSAGE.format(type="KeyError")
    assert "out_of_memory" not in record.admin["crash"]


def test_an_untyped_crash_with_a_memory_marker_on_stderr_is_out_of_memory():
    value, record = _interpret(
        _response(
            json.dumps({"ok": False, "kind": "crash", "message": "died"}),
            exit_code=1,
            stderr=_V8_OOM,
        ),
        info=_info(max_concurrent_calls=5),
    )
    assert str(value) == _oom_text(5)
    assert record.admin["crash"]["out_of_memory"] is True


def test_a_killed_process_with_no_document_and_no_marker_is_not_a_crash_of_the_authors_code():
    # Exit 137 is SIGKILL: here, the container's OOM killer. The same message, the real exit code
    # for the admin.
    value, record = _interpret(_response("", exit_code=137), info=_info(max_concurrent_calls=5))
    assert str(value) == _oom_text(5)
    assert record.admin["exit_code"] == 137
    assert record.admin["crash"]["type"] == "ProcessExit"
    assert record.admin["crash"]["out_of_memory"] is True


def test_the_memory_crash_record_is_scrubbed_and_clipped_like_any_other_crash():
    """The crash message and traceback of a MemoryError reached the
    append-only trace raw. They go through the same helper as every crash."""
    from backend.constants import SERVICE_CALL_ADMIN_TEXT_MAX_CHARS

    credential, secret = "hunter2-credential", "service-secret-4711"
    identity = _identity(
        credential={"scheme": "bearer", "value": credential}, secrets={"API": secret}
    )
    long_traceback = f"File x: {credential} {secret}\n" + "y" * (
        SERVICE_CALL_ADMIN_TEXT_MAX_CHARS * 2
    )
    value, record = _interpret(
        _response(
            json.dumps(
                {
                    "ok": False,
                    "kind": "crash",
                    "type": "MemoryError",
                    "message": f"out of memory for {credential} and {secret}",
                    "traceback": long_traceback,
                }
            ),
            exit_code=1,
        ),
        identity=identity,
    )
    assert isinstance(value, sd.ServiceCallError)
    crash = record.admin["crash"]
    stored = json.dumps(record.admin)
    assert credential not in stored and secret not in stored
    assert "[redacted]" in crash["message"] and "[redacted]" in crash["traceback"]
    assert len(crash["traceback"]) <= SERVICE_CALL_ADMIN_TEXT_MAX_CHARS
    assert crash["out_of_memory"] is True and crash["type"] == "MemoryError"


def test_the_busy_message_names_the_clamped_maximum_not_the_stored_number():
    # 64 stored, 5 that the memory carries: "5 calls at once" is what the runner enforces.
    from backend.constants import service_max_concurrent_calls_allowed

    info = _info(max_concurrent_calls=64)
    assert sd.busy_message(info) == (
        "The «Files» service is busy: it already runs its maximum of "
        f"{service_max_concurrent_calls_allowed()} calls at once, and none finished within "
        "10 seconds. Try again shortly."
    )


# --- a stdio MCP service's open object schemas ---------------------


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object"},  # no properties at all
        {"type": "object", "properties": {"a": {"type": "string"}}},  # additionalProperties absent
        {"type": "object", "properties": {}, "additionalProperties": True},
        {"type": "object", "properties": {}, "additionalProperties": {"type": "string"}},
    ],
)
def test_an_mcp_open_object_takes_arguments_its_properties_do_not_list(schema):
    sd.check_service_arguments(schema, {"a": "x", "extra": 1}, open_object=True)
    # A code service's schema is closed whatever it says: unchanged.
    with pytest.raises(ModelRetry, match="Unknown argument"):
        sd.check_service_arguments(schema, {"a": "x", "extra": 1})


def test_an_mcp_closed_object_still_refuses_unknown_arguments_and_checks_known_ones():
    closed = {
        "type": "object",
        "properties": {"n": {"type": "integer", "minimum": 1}},
        "required": ["n"],
        "additionalProperties": False,
    }
    with pytest.raises(ModelRetry, match="Unknown argument"):
        sd.check_service_arguments(closed, {"n": 2, "extra": 1}, open_object=True)
    with pytest.raises(ModelRetry, match="at least 1"):
        sd.check_service_arguments(closed, {"n": 0}, open_object=True)
    # An open schema still checks the properties it does list, and what is required.
    open_ = {**closed, "additionalProperties": True}
    sd.check_service_arguments(open_, {"n": 2, "extra": 1}, open_object=True)
    with pytest.raises(ModelRetry, match="'n' is required"):
        sd.check_service_arguments(open_, {"extra": 1}, open_object=True)
    with pytest.raises(ModelRetry, match="at least 1"):
        sd.check_service_arguments(open_, {"n": 0, "extra": 1}, open_object=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_code_service_never_gets_open_schemas_through_prepare_service_call(runtime):
    """Open objects are for stdio MCP services only: a code tool's stored schema without
    ``additionalProperties`` (the shims always write ``false``, but nothing else may relax it)
    still refuses an argument it does not list."""
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    info = _info(runtime=runtime, tools={"t": ServiceToolSpec("t", schema)})
    with (
        patch.object(sd.runners, "unavailable_reason", AsyncMock(return_value=None)),
        patch.object(sd.containers, "load_call_info", AsyncMock(return_value=info)),
    ):
        prepared = await sd.prepare_service_call(SERVICE_ID, "t", {"a": "x"})
        assert prepared.arguments == {"a": "x"}
        with pytest.raises(ModelRetry, match="Unknown argument 'extra'"):
            await sd.prepare_service_call(SERVICE_ID, "t", {"a": "x", "extra": 1})
        # The same schema on a stdio MCP service is open.
        mcp = _info(runtime="stdio_mcp", tools={"t": ServiceToolSpec("t", schema)})
        with patch.object(sd.containers, "load_call_info", AsyncMock(return_value=mcp)):
            ok = await sd.prepare_service_call(SERVICE_ID, "t", {"a": "x", "extra": 1})
            assert ok.arguments == {"a": "x", "extra": 1}


def test_a_service_is_of_context_api_3_when_its_revision_has_daemons_or_build_files():
    from backend.environments.service_dispatch import is_context_api_3

    assert is_context_api_3([{"name": "web"}], ()) is True
    assert is_context_api_3((), [{"path": "a"}]) is True
    assert is_context_api_3((), ()) is False


class _Definition:
    def __init__(self, files=()):
        self.files = tuple(files)


class _Stop(Exception):
    pass


def _stub_start(monkeypatch, *, files, seen):
    """Everything `_start` and the hook dispatch read, stubbed; `start_sandbox` records the
    `ServiceSandbox` it is given and stops there."""
    import backend.orchestrator as orchestrator
    from backend.environments.service_dispatch import containers

    async def image_definition(*_a, **_k):
        return _Definition(files)

    async def revision_source(*_a, **_k):
        return "source"

    async def install_id():
        return uuid.uuid4()

    async def runner_of(*_a, **_k):
        return None

    async def load_values(*_a, **_k):
        return {}

    async def start_sandbox(*_a, **kwargs):
        seen.append(kwargs["service"])
        raise orchestrator.EnvironmentUnavailableError("stop here")

    async def end_container(*_a, **_k):
        return None

    monkeypatch.setattr(containers, "image_definition", image_definition)
    monkeypatch.setattr(containers, "revision_source", revision_source)
    monkeypatch.setattr(containers, "effective_runner_of", runner_of)
    monkeypatch.setattr(containers, "end_container", end_container)

    async def resolve(*_a, **_k):
        from backend.services.definition_settings import Resolved

        return Resolved(env={}, typed={}, secrets={}, missing=[], takes_secrets=False)

    monkeypatch.setattr(sd.service_secrets, "load_values", load_values)
    monkeypatch.setattr(sd.definition_settings, "resolve", resolve)
    monkeypatch.setattr(sd, "install_id", install_id)
    monkeypatch.setattr(orchestrator, "start_sandbox", start_sandbox)


def _daemon_definition():
    from backend.schemas.service_daemons import ServiceDaemonDefinition

    return ServiceDaemonDefinition(name="web", command=["x"])


_START_CASES = [
    pytest.param((), (), False, id="neither"),
    pytest.param((_daemon_definition(),), (), True, id="daemons"),
    pytest.param((), ({"path": "a"},), True, id="files"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("daemons", "files", "expected"), _START_CASES)
async def test_the_container_start_flags_the_proxy_env_of_a_context_api_3_revision(
    monkeypatch, daemons, files, expected
):
    seen: list = []
    _stub_start(monkeypatch, files=files, seen=seen)
    info = _info(daemons=daemons)
    row = ContainerRow(
        id=uuid.uuid4(),
        service_id=SERVICE_ID,
        revision_id=info.revision_id,
        image_hash=info.image_hash,
        source_hash=info.source_hash,
        config_hash="c",
        sandbox_id=None,
        status="starting",
        ended_reason=None,
        started_at=None,
        last_used_at=None,
        ended_at=None,
    )
    with pytest.raises(sd._StartFailed):  # noqa: SLF001
        await sd._start(info, row, asyncio.get_running_loop().time() + 30)  # noqa: SLF001
    assert [s.proxy_env for s in seen] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(("daemons", "files", "expected"), _START_CASES)
async def test_the_hook_sandbox_flags_the_proxy_env_of_a_context_api_3_revision(
    monkeypatch, daemons, files, expected
):
    seen: list = []
    _stub_start(monkeypatch, files=files, seen=seen)
    prepared = sd.PreparedServiceCall(
        info=_info(daemons=daemons), tool="forget_user", arguments={}, hook="forget_user"
    )
    with pytest.raises(sd.ServiceCallError):
        await sd.dispatch_hook_call(prepared, _identity())
    assert [s.proxy_env for s in seen] == [expected]
