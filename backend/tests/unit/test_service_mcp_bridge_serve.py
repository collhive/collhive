# ruff: noqa: E501 - inline JSON fixtures
"""The bridge's serve mode: a REAL subprocess of
``backend/service_runtime/mcp/bridge.py serve`` kept open, one request line in, one document
line out, against the same fake stdio MCP server as the run-mode tests. What it shows: the
server is started and initialized once and answers many calls (its own counter and pid prove
it), every document is the one run mode writes (scrubbed, capped, files mapped, ``timings``
with the start only on the first), a tool error leaves the session open, a dead or broken
server ends it after the failing request's document, a request carrying other values than the
first's is refused, and end of stdin kills the server's process group."""

from __future__ import annotations

import base64
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.tests.unit.test_service_mcp_bridge import (
    BRIDGE_DIR,
    CONTEXT,
    CREDENTIAL,
    SHIM,
    WRAPPER,
    _install,
    _launch,
    run_bridge,
)


class Serving:
    """The bridge in serve mode as a long-lived child."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        launch: dict | None = None,
        fake_mode: str = "",
        consts: dict | None = None,
    ) -> None:
        prefix = _install(tmp_path)
        launch_path = _launch(tmp_path, **(launch or {}))
        document = json.loads(launch_path.read_text())
        document["env"] = {"FAKE_MODE": fake_mode, **document["env"]}
        launch_path.write_text(json.dumps(document))
        wrapper = WRAPPER.format(
            shim=str(SHIM),
            bridge=str(BRIDGE_DIR),
            prefix=str(prefix),
            consts=json.dumps(consts or {}),
            mode="serve",
            launch=str(launch_path),
        )
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-c", wrapper],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": os.environ["PATH"], "BRIDGE_SECRET_ENV": "must-not-leak"},
            cwd=tmp_path,
        )
        self._buffer = b""

    def send(self, tool: str, args: dict | None = None, **fields) -> None:
        payload = {
            "tool": tool,
            "args": args if args is not None else {},
            "context": CONTEXT,
            **fields,
        }
        self.send_raw(json.dumps(payload))

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text.encode() + b"\n")
        self.proc.stdin.flush()

    def read(self, timeout: float = 30) -> dict | None:
        """The next document line, or None at EOF."""
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "no document in time"
            if not select.select([fd], [], [], remaining)[0]:
                continue
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                return None
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return json.loads(line)

    def ask(self, tool: str, args: dict | None = None, **fields) -> dict:
        self.send(tool, args, **fields)
        document = self.read()
        assert document is not None, self.stderr()
        return document

    def exited(self, timeout: float = 10) -> bool:
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True

    def stderr(self) -> str:
        assert self.proc.stderr is not None
        return "" if self.proc.poll() is None else self.proc.stderr.read().decode(errors="replace")

    def close(self) -> None:
        if self.proc.poll() is None:
            assert self.proc.stdin is not None
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            if not self.exited():
                self.proc.kill()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture
def serving(tmp_path):
    made: list[Serving] = []

    def make(**kwargs) -> Serving:
        instance = Serving(tmp_path, **kwargs)
        made.append(instance)
        return instance

    yield make
    for instance in made:
        instance.close()


def _counter(document: dict) -> dict:
    assert document["ok"] is True, document
    return json.loads(document["result"])


def test_one_server_answers_many_calls_and_is_initialized_once(serving):
    bridge = serving()
    reports = [_counter(bridge.ask("counter")) for _ in range(4)]
    assert [r["n"] for r in reports] == [1, 2, 3, 4]
    assert len({r["pid"] for r in reports}) == 1
    assert {r["initialized"] for r in reports} == {1}


def test_every_document_is_the_one_run_mode_writes(serving, tmp_path):
    bridge = serving()
    served = bridge.ask("echo", {"text": "hello"})
    (tmp_path / "run").mkdir()
    ran = run_bridge(tmp_path / "run", tool="echo", args={"text": "hello"})
    assert served["ok"] is True and served["result"] == "hello" == ran.result
    assert set(served) == set(ran.document)  # ok, result, logs, timings
    assert "logs" in served and isinstance(served["timings"], dict)


def test_timings_show_the_start_only_on_the_first_request(serving):
    bridge = serving()
    first = bridge.ask("echo", {"text": "a"})["timings"]
    second = bridge.ask("echo", {"text": "b"})["timings"]
    assert first["start_handshake_ms"] > 0 and "start_handshake_ms" not in second
    assert "call_ms" in first and "call_ms" in second
    assert first["server_peak_rss_kib"] > 0 and second["server_peak_rss_kib"] > 0
    assert first["bridge_peak_rss_kib"] > 0


def test_a_tool_error_and_a_json_rpc_error_leave_the_session_open(serving):
    bridge = serving(launch={"env": {"TOKEN": "tok-in-error-1234"}})
    assert _counter(bridge.ask("counter"))["n"] == 1
    failed = bridge.ask("is_error")
    assert failed["ok"] is False and failed["kind"] == "tool_error"
    rpc = bridge.ask("rpc_error")
    assert rpc["kind"] == "tool_error"
    assert _counter(bridge.ask("counter"))["n"] == 2  # the same server, still counting
    assert bridge.proc.poll() is None


def test_what_was_rendered_is_scrubbed_from_every_document_of_the_session(serving):
    bridge = serving(launch={"env": {"TOKEN": "{{ credential.value }}"}})
    context = {**CONTEXT, "credential": CREDENTIAL}
    for _ in range(2):
        shown = bridge.ask("counter", context=context)
        assert shown["ok"] is True and "tok-SECRET-123456" not in json.dumps(shown)
        assert json.loads(shown["result"])["token"] == "[redacted]"
        failed = bridge.ask("is_error", context=context)
        assert "tok-SECRET-123456" not in json.dumps(failed) and "[redacted]" in failed["message"]


def test_files_travel_with_their_own_request_only(serving):
    bridge = serving()
    first = bridge.ask("image")
    assert [f["name"] for f in first["files"]] == ["image-1.png"]
    assert base64.b64decode(first["files"][0]["data"]).startswith(b"\x89PNG")
    second = bridge.ask("echo", {"text": "no file"})
    assert "files" not in second
    refused = bridge.ask("image", limits={"max_files": 0})
    assert refused["kind"] == "tool_error" and "file" in refused["message"]
    again = bridge.ask("image")
    assert [f["name"] for f in again["files"]] == ["image-1.png"]  # counters are per request


def test_a_result_over_the_limit_fails_that_request_and_the_session_goes_on(serving):
    bridge = serving(launch={"env": {"BIG": "50000"}})
    over = bridge.ask("big", limits={"max_document_bytes": 10_000})
    assert over["ok"] is False and over["kind"] == "result_too_large"
    assert _counter(bridge.ask("counter"))["n"] == 1
    assert bridge.proc.poll() is None


def test_the_output_budget_is_per_request_not_per_session(serving):
    bridge = serving(launch={"env": {"BIG": "200000"}}, consts={"MAX_TOTAL_BYTES": 300_000})
    for _ in range(3):  # 600 KB in all, over the 300 KB budget of one request
        assert bridge.ask("big")["ok"] is True


def test_notifications_and_noise_between_calls_do_not_confuse_the_next(serving):
    bridge = serving(fake_mode="noisy")
    assert bridge.ask("notify")["result"] == "after notifications"
    assert _counter(bridge.ask("counter"))["n"] == 1
    assert bridge.ask("sampling")["ok"] is True  # a server request: answered "not supported"


def test_the_server_dying_mid_session_ends_it_after_that_requests_document(serving):
    bridge = serving(launch={"env": {"TOKEN": "{{ credential.value }}"}})
    context = {**CONTEXT, "credential": CREDENTIAL}
    assert _counter(bridge.ask("counter", context=context))["n"] == 1
    crashed = bridge.ask("crash", context=context)
    assert (
        crashed["ok"] is False and crashed["kind"] == "crash" and crashed["type"] == "ServerExited"
    )
    assert "tok-SECRET-123456" not in json.dumps(crashed) and "[redacted]" in crashed["message"]
    assert bridge.read() is None  # nothing more: the bridge has ended
    assert bridge.exited() and bridge.proc.returncode == 0


def test_a_server_that_exits_between_calls_is_a_crash_of_the_next_request(serving):
    bridge = serving()
    pid = _counter(bridge.ask("counter"))["pid"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.2)
    crashed = bridge.ask("counter")
    assert crashed["kind"] == "crash" and crashed["type"] == "ServerExited"
    assert bridge.read() is None and bridge.exited()


def test_a_server_that_will_not_start_ends_the_session_with_its_message(serving):
    bridge = serving(fake_mode="exit_init", launch={"env": {"TOKEN": "tok-in-error-1234"}})
    failed = bridge.ask("echo", {"text": "x"})
    assert failed["ok"] is False and failed["kind"] == "crash"
    assert bridge.read() is None and bridge.exited()


def test_a_template_that_cannot_render_ends_the_session(serving):
    bridge = serving(launch={"env": {"TOKEN": "{{ credential.value }}"}})
    failed = bridge.ask("echo", {"text": "x"})  # CONTEXT has no credential
    assert failed["ok"] is False and failed["kind"] == "tool_error"
    assert "credential" in failed["message"]
    assert bridge.read() is None and bridge.exited()


def test_a_request_with_other_values_than_the_first_is_refused_and_ends_the_session(serving):
    bridge = serving(launch={"env": {"TOKEN": "{{ credential.value }}"}})
    mine = {**CONTEXT, "credential": CREDENTIAL}
    assert _counter(bridge.ask("counter", context=mine))["n"] == 1
    other = {**CONTEXT, "credential": {"scheme": "bearer", "value": "tok-OTHER-employee-99"}}
    refused = bridge.ask("counter", context=other)
    assert refused["ok"] is False and refused["type"] == "SessionMismatch"
    assert "tok-OTHER-employee-99" not in json.dumps(refused)
    assert bridge.read() is None and bridge.exited()
    # Another user id is another value too.
    second = serving(launch={"env": {"WHO": "{{ user.id }}"}})
    assert second.ask("counter")["ok"] is True
    other_user = {**CONTEXT, "user": {**CONTEXT["user"], "id": "u-2"}}
    assert second.ask("counter", context=other_user)["type"] == "SessionMismatch"


def test_a_list_request_and_a_malformed_one_are_answered_without_killing_a_tool_error_session(
    serving,
):
    bridge = serving()
    assert _counter(bridge.ask("counter"))["n"] == 1
    refused = bridge.ask("counter", mode="list")
    assert refused["kind"] == "tool_error" and "tool calls only" in refused["message"]
    assert _counter(bridge.ask("counter"))["n"] == 2
    bridge.send_raw("{not json")
    broken = bridge.read()
    assert broken is not None and broken["ok"] is False


def test_end_of_input_ends_the_session_and_kills_the_servers_whole_process_group(serving, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    bridge = serving(launch={"env": {"PIDFILE": str(pidfile)}})
    server = _counter(bridge.ask("counter"))["pid"]
    assert bridge.ask("grandchild")["result"] == "spawned"
    child = int(pidfile.read_text())
    assert bridge.proc.stdin is not None
    bridge.proc.stdin.close()
    assert bridge.exited()
    deadline = time.time() + 5
    alive = {server, child}
    while alive and time.time() < deadline:
        for pid in list(alive):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive.discard(pid)
        time.sleep(0.05)
    for pid in alive:
        os.kill(pid, signal.SIGKILL)
    assert not alive, f"survived the session: {alive}"


def test_the_private_directory_lives_for_the_session_and_is_removed_at_its_end(serving, tmp_path):
    bridge = serving(launch={"env": {"WHERE": "x"}})
    assert bridge.ask("printenv", {"name": "TMPDIR"})["ok"] is True
    private = bridge.ask("printenv", {"name": "TMPDIR"})["result"]
    assert os.path.isdir(private)
    assert bridge.proc.stdin is not None
    bridge.proc.stdin.close()
    assert bridge.exited()
    assert not os.path.exists(private)


def test_the_environment_is_rendered_once_so_a_changed_env_template_needs_a_new_session(serving):
    bridge = serving(launch={"env": {"WHO": "{{ user.email }}"}})
    assert bridge.ask("printenv", {"name": "WHO"})["result"] == "ann@example.com"
    assert bridge.ask("printenv", {"name": "WHO"})["result"] == "ann@example.com"


def test_per_call_mode_is_unchanged(tmp_path):
    out = run_bridge(tmp_path, tool="counter", args={})
    assert json.loads(out.result)["n"] == 1 and out.code == 0
    assert "start_handshake_ms" in out.document["timings"]


def test_the_first_requests_values_bind_the_session_even_when_it_never_started_the_server(serving):
    """A first request that fails before the server starts (a list request) still fixes whose
    session this is: another employee's next request must not become "the first"."""
    bridge = serving(launch={"env": {"TOKEN": "{{ credential.value }}"}})
    mine = {**CONTEXT, "credential": CREDENTIAL}
    first = bridge.ask("counter", context=mine, mode="list")
    assert first["kind"] == "tool_error"
    other = {
        **CONTEXT,
        "user": {**CONTEXT["user"], "id": "u-OTHER"},
        "credential": {"scheme": "bearer", "value": "tok-OTHER-employee-99"},
    }
    refused = bridge.ask("counter", context=other)
    assert refused["ok"] is False and refused["type"] == "SessionMismatch"
    assert "tok-OTHER-employee-99" not in json.dumps(refused)
    assert bridge.read() is None and bridge.exited()
