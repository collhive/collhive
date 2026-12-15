# ruff: noqa: E501 - inline JSON fixtures
"""CollHive's stdio MCP bridge, run and list mode: real
subprocesses of ``backend/service_runtime/mcp/bridge.py`` against a fake stdio MCP server
(``backend/tests/fixtures/fake_stdio_mcp_server.py``) that plays the good server and every
bad one. The bridge's constants (timeouts, size bounds, the install prefix) are overridden
through a tiny wrapper, never through the environment."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHIM = ROOT / "service_runtime" / "python"
BRIDGE_DIR = ROOT / "service_runtime" / "mcp"
FAKE = ROOT / "tests" / "fixtures" / "fake_stdio_mcp_server.py"

USER = {"id": "u-1", "email": "ann@example.com", "display_name": "Ann"}
CONTEXT = {"call_id": "c-1", "user": USER}
CREDENTIAL = {"scheme": "bearer", "value": "tok-SECRET-123456"}

WRAPPER = textwrap.dedent(
    """
    import json, sys
    sys.path[:0] = [{shim!r}, {bridge!r}]
    import bridge
    bridge.MCP_PREFIX = {prefix!r}
    for key, value in json.loads({consts!r}).items():
        setattr(bridge, key, value)
    sys.exit(bridge.main(["bridge.py", {mode!r}, {launch!r}]))
    """
)


def _install(tmp_path: Path, program: str = "fake-server") -> Path:
    prefix = tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    script = prefix / "bin" / program
    script.write_text(f"#!{sys.executable}\n" + FAKE.read_text().split("\n", 1)[1])
    script.chmod(0o755)
    return prefix


def _launch(tmp_path: Path, **fields) -> Path:
    document = {
        "v": 1,
        "ecosystem": "pip",
        "package": "fake==1.0.0",
        "program": "fake-server",
        "args": [],
        "env": {},
        "config_file": None,
        **fields,
    }
    path = tmp_path / "launch.json"
    path.write_text(json.dumps(document))
    return path


class Outcome:
    def __init__(self, done: subprocess.CompletedProcess, tmp_path: Path):
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        assert lines, (done.stdout, done.stderr)
        self.document = json.loads(lines[-1])
        self.code = done.returncode
        self.stdout = done.stdout
        self.stderr = done.stderr
        self.tmp_path = tmp_path

    def __getitem__(self, key):
        return self.document[key]

    @property
    def result(self):
        assert self.document["ok"] is True, self.document
        return self.document["result"]


def run_bridge(
    tmp_path: Path,
    *,
    tool: str = "echo",
    args: dict | None = None,
    context: dict | None = None,
    launch: dict | None = None,
    fake_mode: str = "",
    consts: dict | None = None,
    limits: dict | None = None,
    mode: str = "run",
    payload_mode: str | None = None,
    extra_env: dict | None = None,
    raw: str | None = None,
    timeout: float = 60,
) -> Outcome:
    prefix = _install(tmp_path)
    launch_path = _launch(tmp_path, **(launch or {}))
    env_launch = json.loads(launch_path.read_text())
    env_launch["env"] = {"FAKE_MODE": fake_mode, **env_launch["env"]}
    launch_path.write_text(json.dumps(env_launch))
    payload = {
        "tool": tool,
        "args": args if args is not None else {"text": "hi"},
        "context": context or CONTEXT,
    }
    if limits:
        payload["limits"] = limits
    if payload_mode:
        payload["mode"] = payload_mode
    wrapper = WRAPPER.format(
        shim=str(SHIM),
        bridge=str(BRIDGE_DIR),
        prefix=str(prefix),
        consts=json.dumps(consts or {}),
        mode=mode,
        launch=str(launch_path),
    )
    env = {
        "PATH": os.environ["PATH"],
        "BRIDGE_SECRET_ENV": "must-not-leak",
        **(extra_env or {}),
    }
    done = subprocess.run(
        [sys.executable, "-I", "-c", wrapper],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=timeout,
    )
    return Outcome(done, tmp_path)


# --- run mode: results --------------------------------------------------------------------


def test_a_text_result(tmp_path):
    out = run_bridge(tmp_path, tool="echo", args={"text": "hello"})
    assert out.document["ok"] is True and out.result == "hello"
    assert out.code == 0
    assert "logs" in out.document


def test_the_handshake_declares_no_client_capabilities_and_initialized_follows(tmp_path):
    out = run_bridge(tmp_path, tool="handshake", args={})
    sent = json.loads(out.result)
    assert sent["capabilities"] == {}
    assert sent["clientInfo"]["name"] == "collhive"
    assert isinstance(sent["protocolVersion"], str)


def test_structured_content_is_the_result_when_the_text_only_repeats_it(tmp_path):
    out = run_bridge(tmp_path, tool="structured", args={})
    assert out.result == {"n": 3, "items": ["a", "b"]}


def test_structured_content_and_different_text_are_both_kept(tmp_path):
    out = run_bridge(tmp_path, tool="structured_text", args={})
    assert out.result == {"structured": {"n": 1}, "text": "a different sentence"}


def test_an_image_becomes_a_file_with_its_bytes(tmp_path):
    out = run_bridge(tmp_path, tool="image", args={})
    assert out.result == "here is the image"
    [file] = out.document["files"]
    assert file["name"].endswith(".png") and file["content_type"] == "image/png"
    assert base64.b64decode(file["data"]).startswith(b"\x89PNG")


def test_audio_and_embedded_resources_become_files(tmp_path):
    audio = run_bridge(tmp_path, tool="audio", args={})
    [file] = audio.document["files"]
    assert file["name"].endswith(".wav") and base64.b64decode(file["data"]) == b"RIFFxxxxWAVE"
    assert audio.result is None
    text = run_bridge(tmp_path, tool="resource_text", args={})
    [file] = text.document["files"]
    assert file["name"] == "readme.md" and base64.b64decode(file["data"]) == b"# Hello"
    blob = run_bridge(tmp_path, tool="resource_blob", args={})
    [file] = blob.document["files"]
    assert file["name"] == "data.bin" and base64.b64decode(file["data"]) == b"\x00\x01\x02"


def test_a_resource_link_is_mentioned_in_the_text(tmp_path):
    out = run_bridge(tmp_path, tool="resource_link", args={})
    assert "https://example.com/doc" in out.result and "the doc" in out.result
    assert "files" not in out.document


def test_files_respect_s3_limits_and_fail_the_whole_call(tmp_path):
    out = run_bridge(tmp_path, tool="image", args={}, limits={"max_files": 0})
    assert out.document["ok"] is False and out.document["kind"] == "tool_error"
    assert "file" in out.document["message"]
    assert out.code == 1


def test_is_error_is_a_tool_error_with_the_text_content(tmp_path):
    out = run_bridge(tmp_path, tool="is_error", args={})
    assert out.document["ok"] is False and out.document["kind"] == "tool_error"
    assert out.document["message"].startswith("the thing failed:")


def test_a_json_rpc_error_is_a_tool_error(tmp_path):
    out = run_bridge(tmp_path, tool="rpc_error", args={})
    assert out.document["kind"] == "tool_error"
    assert "bad things" in out.document["message"]


def test_there_is_no_credential_rejected_detection(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="is_error",
        args={},
        launch={"env": {"TOKEN": "401 unauthorized"}},
        context={**CONTEXT, "credential": CREDENTIAL},
    )
    assert out.document["kind"] == "tool_error"


# --- run mode: the server's own requests and noise --------------------------------------------


def test_a_server_request_is_answered_method_not_found(tmp_path):
    out = run_bridge(tmp_path, tool="sampling", args={})
    error = json.loads(out.result)
    assert error["code"] == -32601


def test_a_server_ping_is_answered_with_an_empty_result(tmp_path):
    out = run_bridge(tmp_path, tool="ping", args={})
    answer = json.loads(out.result)
    assert answer["result"] == {} and "error" not in answer


def test_notifications_and_unrelated_responses_are_ignored(tmp_path):
    out = run_bridge(tmp_path, tool="notify", args={})
    assert out.result == "after notifications"


def test_a_server_that_prints_non_json_on_stdout_is_tolerated(tmp_path):
    out = run_bridge(tmp_path, tool="echo", args={"text": "x"}, fake_mode="noisy")
    assert out.result == "x"


# --- run mode: templates, files and the environment --------------------------------------------


def test_env_templates_are_rendered_per_call(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="printenv",
        args={"name": "WHO"},
        launch={"env": {"WHO": "{{ user.email }}/{{ user.id }}"}},
    )
    assert out.result == "ann@example.com/u-1"


def test_every_placeholder_kind_reaches_the_server_and_is_scrubbed_from_the_result(tmp_path):
    context = {
        **CONTEXT,
        "credential": {"scheme": "basic", "value": "alice:pa55word-xyz"},
        "oauth_token": "oauth-token-abcdef",
        "secrets": {"API_KEY": "key-0123456789"},
    }
    launch = {
        "env": {
            "CRED": "{{ credential.value }}",
            "USERNAME": "{{ credential.username }}",
            "PASSWORD": "{{ credential.password }}",
            "OAUTH": "{{ oauth_token }}",
            "KEY": "{{ secrets.API_KEY }}",
        }
    }
    for name, expected_clear in (
        ("CRED", "alice:pa55word-xyz"),
        ("PASSWORD", "pa55word-xyz"),
        ("OAUTH", "oauth-token-abcdef"),
        ("KEY", "key-0123456789"),
    ):
        out = run_bridge(
            tmp_path, tool="printenv", args={"name": name}, context=context, launch=launch
        )
        assert out.result == "[redacted]", (name, out.document)
        assert expected_clear not in out.stdout
    plain = run_bridge(
        tmp_path, tool="printenv", args={"name": "USERNAME"}, context=context, launch=launch
    )
    assert plain.result == "alice"


def _forms(value: str) -> dict[str, str]:
    import json as _json
    from urllib.parse import quote

    raw = value.encode()
    return {
        "plain": value,
        "url": quote(value, safe=""),
        "b64": base64.b64encode(raw).decode(),
        "b64_nopad": base64.b64encode(raw).decode().rstrip("="),
        "b64url": base64.urlsafe_b64encode(raw).decode(),
        "json": _json.dumps(value)[1:-1],
    }


def test_every_encoded_form_of_every_rendered_value_is_scrubbed(tmp_path):
    values = {
        "bearer": 'tok "quoted" \\back/slash+plus==',
        "oauth": "oauth-token-with-+/chars==",
        "secret": 's3cr"et\\value-0123456789',
    }
    context = {
        **CONTEXT,
        "credential": {"scheme": "bearer", "value": values["bearer"]},
        "oauth_token": values["oauth"],
        "secrets": {"API_KEY": values["secret"]},
    }
    launch = {"env": {"T": "{{ credential.value }}"}}
    for label, value in values.items():
        for form, text in _forms(value).items():
            out = run_bridge(
                tmp_path,
                tool="echo",
                args={"text": f"before {text} after"},
                context=context,
                launch=launch,
            )
            assert text not in out.stdout, (label, form)
            assert "before [redacted] after" in out.result, (label, form, out.result)


def test_secrets_are_scrubbed_from_errors_and_crash_messages(tmp_path):
    context = {**CONTEXT, "credential": CREDENTIAL}
    launch = {"env": {"TOKEN": "{{ credential.value }}"}}
    err = run_bridge(tmp_path, tool="is_error", args={}, context=context, launch=launch)
    assert "tok-SECRET-123456" not in err.stdout and "[redacted]" in err["message"]
    rpc = run_bridge(tmp_path, tool="rpc_error", args={}, context=context, launch=launch)
    assert "tok-SECRET-123456" not in rpc.stdout
    crash = run_bridge(tmp_path, tool="crash", args={}, context=context, launch=launch)
    assert "tok-SECRET-123456" not in crash.stdout and "tok-SECRET-123456" not in crash.stderr


def test_a_placeholder_without_its_value_is_a_tool_error_naming_it(tmp_path):
    out = run_bridge(tmp_path, launch={"env": {"T": "{{ credential.value }}"}}, context=CONTEXT)
    assert out.document["kind"] == "tool_error"
    assert "credential" in out.document["message"]
    out = run_bridge(
        tmp_path,
        launch={"env": {"T": "{{ credential.password }}"}},
        context={**CONTEXT, "credential": CREDENTIAL},
    )
    assert out.document["kind"] == "tool_error" and "basic" in out.document["message"]
    out = run_bridge(tmp_path, launch={"env": {"T": "{{ secrets.NOPE }}"}})
    assert out.document["kind"] == "tool_error" and "NOPE" in out.document["message"]


def test_the_config_file_is_written_0600_in_the_private_dir_and_its_path_goes_in_an_env_var(
    tmp_path,
):
    out = run_bridge(
        tmp_path,
        tool="readfile",
        args={},
        launch={
            "config_file": {
                "template": '{"who": "{{ user.email }}"}',
                "filename": "server.json",
                "path_in": {"env": "CONFIG_PATH"},
            }
        },
    )
    info = json.loads(out.result)
    assert json.loads(info["content"]) == {"who": "ann@example.com"}
    assert info["mode"] == "0o600"
    assert info["path"].endswith("/server.json")
    # The private directory is gone with the call.
    assert not os.path.exists(info["path"])


def test_the_config_file_path_can_be_an_argument(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="argv",
        args={},
        launch={
            "args": ["--config", "{{ config_file }}"],
            "config_file": {"template": "x", "path_in": {"arg_placeholder": True}},
        },
    )
    argv = json.loads(out.result)
    assert argv[0] == "--config" and argv[1].endswith("/config")


def test_the_child_gets_a_minimal_environment(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="envnames",
        args={},
        launch={"env": {"MINE": "1"}},
        extra_env={"LD_PRELOAD": "", "PROXYCHAINS_CONF_FILE": "/tmp/p.conf", "NODE_OPTIONS": "--x"},
    )
    names = set(json.loads(out.result))
    assert {"PATH", "HOME", "TMPDIR", "MINE", "FAKE_MODE"} <= names
    assert "BRIDGE_SECRET_ENV" not in names and "NODE_OPTIONS" not in names
    assert "PROXYCHAINS_CONF_FILE" in names  # what the runner's proxychains set is passed on


def test_home_and_tmpdir_are_a_private_directory_removed_afterwards(tmp_path):
    home = run_bridge(tmp_path, tool="printenv", args={"name": "HOME"}).result
    tmpdir = run_bridge(tmp_path, tool="printenv", args={"name": "TMPDIR"}).result
    assert home.startswith("/") and tmpdir.startswith("/")
    assert not os.path.exists(home) and not os.path.exists(tmpdir)


def test_the_servers_process_group_is_killed_when_the_call_ends(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    out = run_bridge(
        tmp_path, tool="grandchild", args={}, launch={"env": {"PIDFILE": str(pidfile)}}
    )
    assert out.result == "spawned"
    pid = int(pidfile.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("the grandchild survived the call")


def test_a_program_that_is_not_installed_is_a_clear_error(tmp_path):
    out = run_bridge(tmp_path, launch={"program": "no-such-bin"})
    assert out.document["ok"] is False
    assert "no-such-bin" in out.document["message"]
    out = run_bridge(tmp_path, launch={"program": "../../bin/sh"})
    assert out.document["ok"] is False


# --- run mode: failures -----------------------------------------------------------------------


def test_the_server_exiting_mid_call_is_a_crash_with_its_stderr(tmp_path):
    out = run_bridge(tmp_path, tool="crash", args={})
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerExited"
    assert "fatal" in out.document["message"]
    assert out.code == 1


def test_a_server_that_never_answers_initialize_times_out(tmp_path):
    started = time.time()
    out = run_bridge(tmp_path, fake_mode="hang_init", consts={"START_TIMEOUT_SECONDS": 1.0})
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerStartTimeout"
    assert time.time() - started < 20


def test_a_server_that_exits_at_start_reports_its_stderr(tmp_path):
    out = run_bridge(tmp_path, fake_mode="exit_init")
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerExited"
    assert "cannot start" in out.document["message"]


def test_a_slow_call_times_out(tmp_path):
    out = run_bridge(
        tmp_path, tool="slow", args={"seconds": "30"}, consts={"CALL_TIMEOUT_SECONDS": 1.0}
    )
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerCallTimeout"


def test_an_oversize_line_is_refused(tmp_path):
    out = run_bridge(tmp_path, tool="oversize", args={}, consts={"MAX_LINE_BYTES": 100_000})
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerOutputTooLarge"


def test_total_output_is_bounded(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="big",
        args={},
        launch={"env": {"BIG": "50000"}},
        consts={"MAX_TOTAL_BYTES": 20_000},
    )
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerOutputTooLarge"


def test_a_bare_nan_in_a_response_is_a_protocol_error(tmp_path):
    out = run_bridge(tmp_path, tool="weird_nan", args={})
    assert out.document["kind"] == "crash" and out.document["type"] == "ServerProtocolError"


def test_a_result_over_the_document_limit_is_result_too_large(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="big",
        args={},
        launch={"env": {"BIG": "20000"}},
        limits={"max_document_bytes": 5000},
    )
    assert out.document["kind"] == "result_too_large"


def test_a_malformed_payload_is_a_crash_document(tmp_path):
    out = run_bridge(tmp_path, raw="not json")
    assert out.document["ok"] is False and out.document["kind"] == "crash"


# --- list mode ----------------------------------------------------------------------------------


def test_list_mode_reads_all_pages_and_maps_annotations(tmp_path):
    out = run_bridge(tmp_path, mode="list", fake_mode="paginate", raw="")
    assert out.code == 0
    doc = out.document
    assert doc["runtime"] == "stdio_mcp" and doc["context_api"] == 2
    names = [t["name"] for t in doc["tools"]]
    assert names[:3] == ["echo", "add", "printenv"] and "deleter" in names
    by_name = {t["name"]: t for t in doc["tools"]}
    assert by_name["echo"]["read_only"] is True and by_name["echo"]["destructive"] is False
    # An unannotated tool is a write, and not destructive.
    assert by_name["add"]["read_only"] is False and by_name["add"]["destructive"] is False
    assert by_name["deleter"]["destructive"] is True and by_name["deleter"]["read_only"] is False
    assert by_name["echo"]["input_schema"]["properties"] == {"text": {"type": "string"}}
    assert by_name["echo"]["description"] == "Echo text."


def test_a_missing_description_falls_back_to_the_title(tmp_path):
    out = run_bridge(tmp_path, mode="list", raw="")
    titled = next(t for t in out.document["tools"] if t["name"] == "titled")
    assert titled["description"] == "A titled tool"


def test_list_mode_renders_templates_with_placeholder_values(tmp_path):
    # The server refuses to start without TOKEN: a placeholder value is enough to list.
    out = run_bridge(
        tmp_path,
        mode="list",
        fake_mode="require_token",
        launch={"env": {"TOKEN": "{{ credential.value }}"}},
        raw="",
    )
    assert out.code == 0 and out.document["tools"]
    assert "[redacted]" not in out.stdout


def test_list_mode_reports_a_server_that_will_not_start_with_its_own_message(tmp_path):
    out = run_bridge(tmp_path, mode="list", fake_mode="require_token", raw="")
    assert out.code == 1
    assert "TOKEN is required" in out.document["error"]
    assert out.document["runtime"] == "stdio_mcp" and out.document["context_api"] == 2


def test_list_mode_as_the_admin_runs_through_run_mode_with_real_values(tmp_path):
    out = run_bridge(
        tmp_path,
        tool="",
        args={},
        mode="run",
        payload_mode="list",
        fake_mode="require_token",
        launch={"env": {"TOKEN": "{{ credential.value }}"}},
        context={**CONTEXT, "credential": CREDENTIAL},
    )
    assert out.document["ok"] is True
    listing = out.result
    assert listing["runtime"] == "stdio_mcp" and listing["tools"]
    assert "tok-SECRET-123456" not in out.stdout


def test_read_only_wins_over_destructive_as_the_spec_says(tmp_path):
    """destructiveHint is meaningful only when readOnlyHint is false (MCP spec)."""
    out = run_bridge(tmp_path, mode="list", fake_mode="bad_flags", raw="")
    both = next(t for t in out.document["tools"] if t["name"] == "both")
    assert both["read_only"] is True and both["destructive"] is False


def test_a_tool_with_no_description_and_no_title_is_described_by_its_name(tmp_path):
    out = run_bridge(tmp_path, mode="list", raw="")
    bare = next(t for t in out.document["tools"] if t["name"] == "bare")
    assert bare["description"] == "bare"
    assert bare["read_only"] is False and bare["destructive"] is False


def test_an_embedded_text_resource_is_scrubbed_before_it_becomes_a_file(tmp_path):
    token = "tok-SECRET-123456"
    out = run_bridge(
        tmp_path,
        tool="resource_text",
        args={},
        launch={"env": {"LEAK": " {{ credential.value }} {{ secrets.K }}"}},
        context={
            **CONTEXT,
            "credential": {"scheme": "bearer", "value": token},
            "secrets": {"K": "svc-wide-key-9876"},
        },
    )
    [file] = out.document["files"]
    assert base64.b64decode(file["data"]).decode() == "# Hello [redacted] [redacted]"
    assert token not in out.stdout and "svc-wide-key-9876" not in out.stdout


def test_the_bridge_refuses_a_placeholder_in_the_arguments_except_the_config_path(tmp_path):
    context = {**CONTEXT, "credential": CREDENTIAL, "secrets": {"K": "svc-wide-key-9876"}}
    for bad in (
        "{{ credential.value }}",
        "--t={{ oauth_token }}",
        "{{ secrets.K }}",
        "{{ user.id }}",
    ):
        out = run_bridge(tmp_path, launch={"args": [bad]}, context=context)
        assert out.document["ok"] is False and out.document["type"] == "LaunchError", bad
        assert "placeholder" in out.document["message"]
        assert "tok-SECRET-123456" not in out.stdout


def test_list_mode_times_out(tmp_path):
    out = run_bridge(
        tmp_path, mode="list", fake_mode="hang_init", consts={"START_TIMEOUT_SECONDS": 1.0}, raw=""
    )
    assert out.code == 1 and "did not answer" in out.document["error"]


# --- the packaging ----------------------------------------------------------------------------


def test_the_bridge_directory_is_self_contained():
    files = sorted(p.name for p in BRIDGE_DIR.iterdir() if p.suffix == ".py")
    assert "bridge.py" in files
    for path in BRIDGE_DIR.glob("*.py"):
        text = path.read_text()
        assert "from backend" not in text and "import backend" not in text, path


def test_the_fake_server_script_is_a_copy_the_tests_can_install():
    assert shutil.which("sleep")
    assert FAKE.read_text().startswith("#!/usr/bin/env python3")


# --- measurements -------------------------------------------------------------------------------


def test_the_document_reports_how_long_the_start_and_the_call_took_and_the_peak_memory(tmp_path):
    out = run_bridge(tmp_path, tool="echo", args={"text": "hi"})
    timings = out.document["timings"]
    assert set(timings) == {
        "start_handshake_ms",
        "call_ms",
        "server_peak_rss_kib",
        "bridge_peak_rss_kib",
    }
    assert all(isinstance(v, int) and v >= 0 for v in timings.values())
    assert timings["server_peak_rss_kib"] > 0 and timings["bridge_peak_rss_kib"] > 0
    failed = run_bridge(tmp_path, tool="crash", args={})
    assert "timings" in failed.document


def test_a_server_that_exits_reports_its_last_stderr_even_when_the_drain_is_slow(tmp_path):
    """The exit is seen before the drain thread has read the server's last bytes: the message
    must still carry them (the reader is joined, bounded, before the tail is read)."""
    import threading

    sys.path.insert(0, str(BRIDGE_DIR))
    try:
        import _mcp_client as mcp
    finally:
        sys.path.remove(str(BRIDGE_DIR))

    original = mcp.McpProcess._drain_stderr

    def slow(self):
        time.sleep(0.4)  # the exit is long seen when the first bytes are read
        original(self)

    client = mcp.McpProcess(
        ["/bin/sh", "-c", "echo fatal-last-words >&2; exit 9"],
        {"PATH": os.environ["PATH"]},
        str(tmp_path),
        max_line=1024,
        max_total=4096,
    )
    mcp.McpProcess._drain_stderr = slow  # type: ignore[method-assign]
    try:
        client.start()
        error = client._fail_exited(mcp.ServerStartTimeout, "before it answered")
    finally:
        mcp.McpProcess._drain_stderr = original  # type: ignore[method-assign]
        client.close()
    assert "exit code 9" in str(error) and "fatal-last-words" in str(error)
    assert isinstance(error, mcp.ServerExited) and threading.active_count() >= 1


def test_a_server_slow_to_exit_after_closing_stdout_still_reports_its_last_words(tmp_path):
    """Under load the exit can come well after the output ends (a host starved of CPU): the
    wait for the process and for the stderr reader are generous, not one second each."""
    sys.path.insert(0, str(BRIDGE_DIR))
    try:
        import _mcp_client as mcp
    finally:
        sys.path.remove(str(BRIDGE_DIR))
    client = mcp.McpProcess(
        ["/bin/sh", "-c", "exec 1>&-; sleep 1.4; echo late-last-words >&2; exit 9"],
        {"PATH": os.environ["PATH"]},
        str(tmp_path),
        max_line=1024,
        max_total=4096,
    )
    try:
        client.start()
        error = client._fail_exited(mcp.ServerStartTimeout, "before it answered")
    finally:
        client.close()
    assert "exit code 9" in str(error) and "late-last-words" in str(error)
