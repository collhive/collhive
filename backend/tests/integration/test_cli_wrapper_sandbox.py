"""Integration tests for the CLI subprocess wrapper sandbox.

Target: backend/api_wrappers/cli_transport.py — the security-critical boundary
between an admin-declared CLI wrapper operation and a real subprocess exec.
Its module docstring enumerates four defenses; each has a dedicated section
below, with **two headline tests proving the whole point of the sandbox**:

1. `test_dispatch_cli_injection_argument_does_not_execute` — a malicious
   argument value (`; touch ...; echo $(whoami)`, backticks, `&&`, `|`)
   cannot achieve command execution, because argv is built as discrete
   tokens and the shell is never invoked (`create_subprocess_exec`, not
   `shell=True`). Proven by (a) asserting `_build_argv` keeps the payload as
   ONE literal token, and (b) running a REAL script end-to-end and asserting
   the sentinel file the payload tries to `touch` was never created.

2. `test_dispatch_cli_env_leak_end_to_end` (+ the `_build_env` unit tests) —
   a CollHive secret set in the parent process env (e.g. `PGCRYPTO_KEY`) never
   reaches the child, because `_build_env` builds the env from scratch
   (PATH + injected token + declared `cli_extra_env` only), never
   `os.environ` inheritance. Proven by monkeypatching a fake secret into the
   parent env and asserting it's absent from both `_build_env`'s result AND
   a real subprocess's dumped `os.environ`.

No database is needed: `ApiWrapper` and `CliOperation` are just plain
attribute containers here (never added to a session), and `dispatch_cli`
execs a real throwaway script written under pytest's `tmp_path` (auto
cleaned up by pytest; no manual teardown needed). Env var mutations use the
`monkeypatch` fixture, which auto-restores after each test — the box's
shared test suite is never left poisoned.
"""

import asyncio
import os
import signal
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest

import backend.api_wrappers.cli_transport as cli_transport_mod
from backend.api_wrappers.cli_transport import (
    WrapperDispatchError,
    _build_argv,
    _build_env,
    dispatch_cli,
    validate_binary_path,
)
from backend.api_wrappers.operations import CliOperation, OperationParameter
from backend.constants import ENV_CLI_BINARY_ALLOWLIST, ENV_PGCRYPTO_KEY
from backend.db.models.api_wrappers import ApiWrapper

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wrapper(
    *, token_injection: dict | None = None, cli_extra_env: dict | None = None
) -> ApiWrapper:
    """A plain (never-persisted) ApiWrapper attribute container."""
    return ApiWrapper(
        id=uuid.uuid4(),
        mcp_server_id=uuid.uuid4(),
        transport="cli_subprocess",
        base_config={},
        token_injection=token_injection if token_injection is not None else {},
        operations=[],
        cli_extra_env=cli_extra_env,
    )


def _op(**kwargs) -> CliOperation:
    defaults = {"name": "op", "subcommand": [], "parameters": []}
    defaults.update(kwargs)
    return CliOperation(**defaults)


def _write_script(tmp_path: Path, body: str, name: str = "script.py") -> str:
    """Write a real executable script with an ABSOLUTE interpreter path.

    Using `#!{sys.executable}` (the venv's own python3, absolute path) means
    the kernel execs the interpreter directly — no `/bin/sh -c`, no PATH
    lookup, no `env` shim involved anywhere in making the script runnable.
    """
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return str(path)


def _gc_script(tmp_path: Path, *, mode: str, gc_sleep: int, setsid: bool = False) -> str:
    """A CLI that forks a grandchild (pid written to tmp_path/gc.pid) inheriting
    its pipes, then floods stdout, sleeps, or exits (``mode``)."""
    return _write_script(
        tmp_path,
        f"""
        import os, sys, time
        if os.fork() == 0:
            {"os.setsid()" if setsid else "pass"}
            with open({str(tmp_path / "gc.pid")!r}, "w") as f:
                f.write(str(os.getpid()))
            time.sleep({gc_sleep})
            os._exit(0)
        pidfile = {str(tmp_path / "gc.pid")!r}
        while not os.path.exists(pidfile) or not open(pidfile).read():
            time.sleep(0.01)
        if {mode!r} == "flood":
            while True:
                sys.stdout.write("y" * 1000)
                sys.stdout.flush()
        if {mode!r} == "sleep":
            time.sleep(60)
        os._exit(0)
        """,
    )


def _read_pid(tmp_path: Path) -> int | None:
    try:
        return int((tmp_path / "gc.pid").read_text())
    except (FileNotFoundError, ValueError):
        return None


async def _gone(pid: int | None) -> bool:
    """True once *pid* no longer runs (a zombie counts as gone)."""
    assert pid is not None, "grandchild never started"
    for _ in range(40):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state == "Z":
            return True
        await asyncio.sleep(0.1)
    return False


def _spy_procs(monkeypatch) -> list:
    """Record every subprocess dispatch_cli spawns (to inspect its transport)."""
    procs: list = []
    real = asyncio.create_subprocess_exec

    async def spy(*a, **k):
        p = await real(*a, **k)
        procs.append(p)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    return procs


@pytest.fixture(autouse=True)
def _clear_allowlist(monkeypatch):
    """Default every test to 'no allowlist enforced' unless it sets one itself."""
    monkeypatch.delenv(ENV_CLI_BINARY_ALLOWLIST, raising=False)


# ---------------------------------------------------------------------------
# _build_argv — discrete tokens, required/boolean/array/scalar handling
# ---------------------------------------------------------------------------


class TestBuildArgv:
    def test_required_missing_raises(self):
        op = _op(parameters=[OperationParameter(name="q", type="string", required=True)])
        with pytest.raises(WrapperDispatchError, match="Required parameter missing"):
            _build_argv(op, {})

    def test_required_present_but_none_raises(self):
        op = _op(parameters=[OperationParameter(name="q", type="string", required=True)])
        with pytest.raises(WrapperDispatchError, match="Required parameter missing"):
            _build_argv(op, {"q": None})

    def test_optional_missing_is_skipped(self):
        op = _op(parameters=[OperationParameter(name="q", type="string", required=False)])
        assert _build_argv(op, {}) == []

    def test_boolean_true_uses_argv_when_true(self):
        op = _op(
            parameters=[
                OperationParameter(
                    name="verbose",
                    type="boolean",
                    argv_when_true=["--verbose"],
                    argv_when_false=["--quiet"],
                )
            ]
        )
        assert _build_argv(op, {"verbose": True}) == ["--verbose"]

    def test_boolean_false_uses_argv_when_false(self):
        op = _op(
            parameters=[
                OperationParameter(
                    name="verbose",
                    type="boolean",
                    argv_when_true=["--verbose"],
                    argv_when_false=["--quiet"],
                )
            ]
        )
        assert _build_argv(op, {"verbose": False}) == ["--quiet"]

    def test_boolean_true_with_no_argv_when_true_adds_nothing(self):
        op = _op(parameters=[OperationParameter(name="verbose", type="boolean")])
        assert _build_argv(op, {"verbose": True}) == []

    def test_array_flag_repetition(self):
        op = _op(
            parameters=[OperationParameter(name="tag", type="array", flag="--tag")],
        )
        assert _build_argv(op, {"tag": ["a", "b", "c"]}) == [
            "--tag",
            "a",
            "--tag",
            "b",
            "--tag",
            "c",
        ]

    def test_array_without_flag_appends_bare_tokens(self):
        op = _op(parameters=[OperationParameter(name="files", type="array")])
        assert _build_argv(op, {"files": ["a.txt", "b.txt"]}) == ["a.txt", "b.txt"]

    def test_array_non_list_raises(self):
        op = _op(parameters=[OperationParameter(name="tag", type="array", flag="--tag")])
        with pytest.raises(WrapperDispatchError, match="expects a list"):
            _build_argv(op, {"tag": "not-a-list"})

    def test_scalar_with_flag(self):
        op = _op(parameters=[OperationParameter(name="query", type="string", flag="--query")])
        assert _build_argv(op, {"query": "hello world"}) == ["--query", "hello world"]

    def test_scalar_without_flag_is_positional(self):
        op = _op(parameters=[OperationParameter(name="query", type="string")])
        assert _build_argv(op, {"query": "hello world"}) == ["hello world"]

    def test_subcommand_tokens_precede_parameters(self):
        op = _op(
            subcommand=["drive", "list"],
            parameters=[OperationParameter(name="q", type="string", flag="--q")],
        )
        assert _build_argv(op, {"q": "x"}) == ["drive", "list", "--q", "x"]


# ---------------------------------------------------------------------------
# HEADLINE TEST 1: shell metacharacters in argument VALUES are inert tokens
# ---------------------------------------------------------------------------

INJECTION_PAYLOADS = [
    "; touch /tmp/pwned; echo $(whoami)",
    "`whoami`",
    "$(whoami)",
    "foo && touch /tmp/pwned",
    "foo | touch /tmp/pwned",
    "foo; rm -rf /tmp/pwned-target",
    "$(rm -rf /)",
    "a'b\"c",
]


class TestArgvInjectionIsLiteral:
    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_malicious_value_survives_as_one_literal_token_positional(self, payload):
        op = _op(parameters=[OperationParameter(name="cmd", type="string")])
        argv = _build_argv(op, {"cmd": payload})
        # The whole payload is ONE argv element, byte-for-byte unmodified —
        # never split on whitespace/metacharacters, never shell-expanded.
        assert argv == [payload]

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_malicious_value_survives_as_one_literal_token_flagged(self, payload):
        op = _op(parameters=[OperationParameter(name="cmd", type="string", flag="--cmd")])
        argv = _build_argv(op, {"cmd": payload})
        assert argv == ["--cmd", payload]

    def test_malicious_value_in_array_stays_one_token_per_item(self):
        op = _op(parameters=[OperationParameter(name="tag", type="array", flag="--tag")])
        payload = "; touch /tmp/pwned #"
        argv = _build_argv(op, {"tag": [payload, "$(id)"]})
        assert argv == ["--tag", payload, "--tag", "$(id)"]


# ---------------------------------------------------------------------------
# validate_binary_path — absolute + executable + allowlist
# ---------------------------------------------------------------------------


class TestValidateBinaryPath:
    def test_relative_path_rejected(self):
        with pytest.raises(WrapperDispatchError, match="must be absolute"):
            validate_binary_path("bin/mycli")

    def test_nonexistent_path_rejected(self, tmp_path):
        missing = tmp_path / "does-not-exist"
        with pytest.raises(WrapperDispatchError, match="not found or not executable"):
            validate_binary_path(str(missing))

    def test_non_executable_file_rejected(self, tmp_path):
        p = tmp_path / "not_exec.sh"
        p.write_text("echo hi\n")
        p.chmod(0o644)  # no execute bit
        with pytest.raises(WrapperDispatchError, match="not found or not executable"):
            validate_binary_path(str(p))

    def test_executable_accepted_when_no_allowlist(self, tmp_path):
        script = _write_script(tmp_path, "print('hi')\n")
        validate_binary_path(script)  # must not raise

    def test_allowlist_set_path_not_on_it_rejected(self, tmp_path, monkeypatch):
        script = _write_script(tmp_path, "print('hi')\n")
        other = tmp_path / "other-binary"
        monkeypatch.setenv(ENV_CLI_BINARY_ALLOWLIST, str(other))
        with pytest.raises(WrapperDispatchError, match="not in CLI_BINARY_ALLOWLIST"):
            validate_binary_path(script)

    def test_allowlist_set_path_on_it_accepted(self, tmp_path, monkeypatch):
        script = _write_script(tmp_path, "print('hi')\n")
        other = tmp_path / "other-binary"
        monkeypatch.setenv(ENV_CLI_BINARY_ALLOWLIST, f"{other}, {script}")
        validate_binary_path(script)  # must not raise

    def test_allowlist_explicitly_empty_not_enforced(self, tmp_path, monkeypatch):
        script = _write_script(tmp_path, "print('hi')\n")
        monkeypatch.setenv(ENV_CLI_BINARY_ALLOWLIST, "")
        validate_binary_path(script)  # must not raise

    def test_allowlist_unset_not_enforced(self, tmp_path, monkeypatch):
        script = _write_script(tmp_path, "print('hi')\n")
        monkeypatch.delenv(ENV_CLI_BINARY_ALLOWLIST, raising=False)
        validate_binary_path(script)  # must not raise


# ---------------------------------------------------------------------------
# HEADLINE TEST 2: _build_env never inherits CollHive's own env
# ---------------------------------------------------------------------------


class TestBuildEnv:
    def test_only_path_when_no_token_and_no_extras(self, monkeypatch):
        monkeypatch.setenv(ENV_PGCRYPTO_KEY, "fake-pgcrypto-secret")
        wrapper = _wrapper()
        env = _build_env(wrapper, access_token=None)
        assert set(env.keys()) == {"PATH"}
        assert ENV_PGCRYPTO_KEY not in env

    def test_token_injected_under_declared_name(self):
        wrapper = _wrapper(token_injection={"type": "env_var", "name": "API_TOKEN"})
        env = _build_env(wrapper, access_token="secret-access-token")
        assert env["API_TOKEN"] == "secret-access-token"
        assert set(env.keys()) == {"PATH", "API_TOKEN"}

    def test_no_access_token_skips_injection_even_if_declared(self):
        wrapper = _wrapper(token_injection={"type": "env_var", "name": "API_TOKEN"})
        env = _build_env(wrapper, access_token=None)
        assert "API_TOKEN" not in env
        assert set(env.keys()) == {"PATH"}

    def test_non_env_var_injection_type_ignored(self):
        wrapper = _wrapper(token_injection={"type": "header", "name": "Authorization"})
        env = _build_env(wrapper, access_token="secret-access-token")
        assert "Authorization" not in env
        assert set(env.keys()) == {"PATH"}

    def test_cli_extra_env_merged(self):
        wrapper = _wrapper(cli_extra_env={"FOO": "bar", "BAZ": "qux"})
        env = _build_env(wrapper, access_token=None)
        assert env["FOO"] == "bar"
        assert env["BAZ"] == "qux"
        assert set(env.keys()) == {"PATH", "FOO", "BAZ"}

    def test_cli_extra_env_non_string_value_rejected(self):
        wrapper = _wrapper(cli_extra_env={"FOO": 123})
        with pytest.raises(WrapperDispatchError, match="must be strings"):
            _build_env(wrapper, access_token=None)

    def test_collhive_secrets_absent_even_with_token_and_extras(self, monkeypatch):
        """The headline _build_env assertion: a real CollHive secret in the
        parent process env is invisible to the child env dict, regardless
        of what else is configured (token injection + extras present)."""
        monkeypatch.setenv(ENV_PGCRYPTO_KEY, "fake-pgcrypto-secret-value")
        monkeypatch.setenv("WEB_SESSION_SIGNING_KEY", "fake-session-signing-key")
        wrapper = _wrapper(
            token_injection={"type": "env_var", "name": "API_TOKEN"},
            cli_extra_env={"FOO": "bar"},
        )
        env = _build_env(wrapper, access_token="tok-123")

        # Exactly the declared surface — nothing else.
        assert set(env.keys()) == {"PATH", "API_TOKEN", "FOO"}
        # The two CollHive secrets are ABSENT: not as keys, not as values.
        assert ENV_PGCRYPTO_KEY not in env
        assert "WEB_SESSION_SIGNING_KEY" not in env
        assert "fake-pgcrypto-secret-value" not in env.values()
        assert "fake-session-signing-key" not in env.values()


# ---------------------------------------------------------------------------
# dispatch_cli — end-to-end with a real throwaway script
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchCliRuntime:
    async def test_json_stdout_parsed(self, tmp_path):
        script = _write_script(
            tmp_path,
            """
            import json
            print(json.dumps({"status": "ok", "count": 3}))
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        result = await dispatch_cli(wrapper, op, {}, access_token=None)
        assert result == {"status": "ok", "count": 3}

    async def test_non_json_stdout_wrapped_as_output(self, tmp_path):
        script = _write_script(
            tmp_path,
            """
            print("plain text, not json")
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        result = await dispatch_cli(wrapper, op, {}, access_token=None)
        assert result == {"output": "plain text, not json\n"}

    async def test_empty_stdout_returns_empty_dict(self, tmp_path):
        script = _write_script(tmp_path, "pass\n")
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        result = await dispatch_cli(wrapper, op, {}, access_token=None)
        assert result == {}

    async def test_non_zero_exit_raises_with_stderr_excerpt(self, tmp_path):
        script = _write_script(
            tmp_path,
            """
            import sys
            sys.stderr.write("boom: something went wrong\\n")
            sys.exit(3)
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        with pytest.raises(WrapperDispatchError, match="exited with code 3.*boom"):
            await dispatch_cli(wrapper, op, {}, access_token=None)

    async def test_timeout_kills_process_and_raises(self, tmp_path):
        script = _write_script(
            tmp_path,
            """
            import time
            time.sleep(30)
            print("should never get here")
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=1)
        with pytest.raises(WrapperDispatchError, match="timed out after 1s"):
            await dispatch_cli(wrapper, op, {}, access_token=None)

    async def test_output_over_cap_kills_and_raises(self, tmp_path, monkeypatch):
        """A CLI that prints > cap bytes then exits raises WrapperDispatchError
        never a bare ProcessLookupError."""
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", 10)
        script = _write_script(
            tmp_path,
            """
            print("this output is way more than ten bytes long")
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        with pytest.raises(WrapperDispatchError, match="stdout exceeded"):
            await dispatch_cli(wrapper, op, {}, access_token=None)

    async def test_endless_output_killed_early_and_bounded(self, tmp_path, monkeypatch):
        """A CLI that keeps printing is killed at the cap, long before its timeout,
        and the buffer never holds more than the cap (+ one chunk at most)."""
        cap, chunk = 1000, 100
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", cap)
        monkeypatch.setattr(cli_transport_mod, "CLI_READ_CHUNK_BYTES", chunk)
        script = _write_script(
            tmp_path,
            """
            import sys
            line = "y" * 99 + "\\n"
            while True:
                sys.stdout.write(line)
                sys.stdout.flush()
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=20)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(WrapperDispatchError, match="stdout exceeded"):
            await asyncio.wait_for(dispatch_cli(wrapper, op, {}, access_token=None), 8)
        assert loop.time() - started < 8

    async def test_pump_buffer_never_exceeds_cap_plus_chunk(self, tmp_path, monkeypatch):
        cap, chunk = 1000, 100
        monkeypatch.setattr(cli_transport_mod, "CLI_READ_CHUNK_BYTES", chunk)
        proc = await asyncio.create_subprocess_exec(
            "yes", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        buf = bytearray()
        try:
            with pytest.raises(cli_transport_mod._OutputTooLargeError):
                await asyncio.wait_for(cli_transport_mod._pump(proc.stdout, buf, cap, "stdout"), 5)
        finally:
            await asyncio.wait_for(cli_transport_mod._terminate(proc), 5)
        assert len(buf) <= cap + chunk

    async def test_stderr_flood_is_bounded(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", 2000)
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_STDERR_RETAIN_BYTES", 100)
        monkeypatch.setattr(cli_transport_mod, "CLI_READ_CHUNK_BYTES", 100)
        script = _write_script(
            tmp_path,
            """
            import sys
            while True:
                sys.stderr.write("e" * 99 + "\\n")
                sys.stderr.flush()
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=20)
        with pytest.raises(WrapperDispatchError, match="stderr exceeded"):
            await asyncio.wait_for(dispatch_cli(wrapper, op, {}, access_token=None), 8)

    async def test_stderr_excerpt_retained_within_bound_on_failure(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_STDERR_RETAIN_BYTES", 50)
        script = _write_script(
            tmp_path,
            """
            import sys
            sys.stderr.write("boom " + "x" * 5000)
            sys.exit(2)
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)
        with pytest.raises(WrapperDispatchError, match="exited with code 2: boom x") as ei:
            await dispatch_cli(wrapper, op, {}, access_token=None)
        assert len(str(ei.value)) < 150

    async def test_terminate_on_already_exited_process_is_safe(self, tmp_path):
        proc = await asyncio.create_subprocess_exec("true")
        await proc.wait()
        await cli_transport_mod._terminate(proc)  # no ProcessLookupError

    async def test_timeout_with_already_exited_process_raises_dispatch_error(self, tmp_path):
        """The process exits on its own but a grandchild keeps the pipes open: the
        timeout still raises WrapperDispatchError, and the grandchild is killed."""
        script = _gc_script(tmp_path, mode="exit", gc_sleep=30)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        with pytest.raises(WrapperDispatchError, match="timed out after 1s"):
            await asyncio.wait_for(
                dispatch_cli(wrapper, _op(timeout_s=1), {}, access_token=None), 8
            )
        assert await _gone(_read_pid(tmp_path))

    async def test_over_cap_with_grandchild_returns_fast_and_kills_it(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", 5000)
        script = _gc_script(tmp_path, mode="flood", gc_sleep=30)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        started = time.monotonic()
        with pytest.raises(WrapperDispatchError, match="stdout exceeded the 5000 bytes limit"):
            await asyncio.wait_for(
                dispatch_cli(wrapper, _op(timeout_s=20), {}, access_token=None), 8
            )
        assert time.monotonic() - started < 4
        assert await _gone(_read_pid(tmp_path))

    async def test_timeout_with_grandchild_returns_fast_and_kills_it(self, tmp_path):
        script = _gc_script(tmp_path, mode="sleep", gc_sleep=30)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        started = time.monotonic()
        with pytest.raises(WrapperDispatchError, match="timed out after 1s"):
            await asyncio.wait_for(
                dispatch_cli(wrapper, _op(timeout_s=1), {}, access_token=None), 8
            )
        assert time.monotonic() - started < 4
        assert await _gone(_read_pid(tmp_path))

    async def test_cancellation_reaps_child_and_grandchild_without_leaks(self, tmp_path):
        script = _gc_script(tmp_path, mode="sleep", gc_sleep=30)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(
            dispatch_cli(wrapper, _op(timeout_s=60), {}, access_token=None)
        )
        for _ in range(100):  # wait until the grandchild exists
            if (tmp_path / "gc.pid").exists() and (tmp_path / "gc.pid").read_text():
                break
            await asyncio.sleep(0.05)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 8)
        assert time.monotonic() - started < 4
        assert await _gone(_read_pid(tmp_path))
        await asyncio.sleep(0)
        leaked = asyncio.all_tasks() - before - {asyncio.current_task()}
        assert not leaked

    async def test_setsid_escaped_grandchild_cannot_hold_dispatch_open(self, tmp_path, monkeypatch):
        """A helper that leaves the process group (setsid) survives the group kill
        and keeps the pipes; dispatch_cli must still return within the bound."""
        script = _gc_script(tmp_path, mode="sleep", gc_sleep=12, setsid=True)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        procs = _spy_procs(monkeypatch)
        started = time.monotonic()
        try:
            with pytest.raises(WrapperDispatchError, match="timed out after 1s"):
                await asyncio.wait_for(
                    dispatch_cli(wrapper, _op(timeout_s=1), {}, access_token=None), 8
                )
            assert time.monotonic() - started < 5
            assert procs[-1]._transport.is_closing()
        finally:
            pid = _read_pid(tmp_path)
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    async def test_cancel_during_bounded_reap_still_closes_transport(self, tmp_path, monkeypatch):
        """Cancelled while _terminate waits on a child that has not exited: the
        pipe transport must still be closed, not leaked until the helper exits.

        Since CPython gh-119710 ``proc.wait()`` returns as soon as the process
        exits, even if a ``setsid`` helper still holds its pipes, so on a current
        interpreter the reap never blocks on its own. The test makes
        the wait real instead: the group kill is withheld, so ``proc.wait()``
        blocks exactly as a stuck reap would, and the test waits on a signal that
        the reap has started rather than on a sleep."""
        monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", 5000)
        script = _gc_script(tmp_path, mode="flood", gc_sleep=12, setsid=True)
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        procs = _spy_procs(monkeypatch)
        reap_started = asyncio.Event()
        real_kill = cli_transport_mod._kill_group

        def withheld_kill(proc):
            reap_started.set()  # the kill is skipped: the child keeps running

        monkeypatch.setattr(cli_transport_mod, "_kill_group", withheld_kill)
        task = asyncio.ensure_future(
            dispatch_cli(wrapper, _op(timeout_s=20), {}, access_token=None)
        )
        try:
            await asyncio.wait_for(reap_started.wait(), 10)
            assert not task.done()
            helper = _read_pid(tmp_path)
            assert helper is not None and Path(f"/proc/{helper}").exists()  # still holds the pipes
            assert not procs[-1]._transport.is_closing()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert procs[-1]._transport.is_closing()
        finally:
            if procs:
                real_kill(procs[-1])
            pid = _read_pid(tmp_path)
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    @pytest.mark.parametrize("case", ["over_cap", "timeout"])
    async def test_terminate_runs_once_per_dispatch(self, tmp_path, monkeypatch, case):
        calls = []
        real = cli_transport_mod._terminate

        async def counting(proc):
            calls.append(proc.pid)
            await real(proc)

        monkeypatch.setattr(cli_transport_mod, "_terminate", counting)
        if case == "over_cap":
            monkeypatch.setattr(cli_transport_mod, "CLI_MAX_OUTPUT_BYTES", 10)
            script = _write_script(tmp_path, 'print("x" * 100)\n')
            match = "stdout exceeded"
        else:
            script = _write_script(tmp_path, "import time\ntime.sleep(30)\n")
            match = "timed out after 1s"
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        with pytest.raises(WrapperDispatchError, match=match):
            await asyncio.wait_for(
                dispatch_cli(wrapper, _op(timeout_s=1), {}, access_token=None), 8
            )
        assert len(calls) == 1

    async def test_under_cap_output_unchanged(self, tmp_path):
        script = _write_script(
            tmp_path,
            """
            import json
            print(json.dumps({"blob": "z" * 200000}))
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        result = await dispatch_cli(wrapper, _op(timeout_s=5), {}, access_token=None)
        assert result == {"blob": "z" * 200000}

    async def test_concurrent_stdout_stderr_no_deadlock(self, tmp_path):
        """Both pipes fill well past the OS pipe buffer while neither is drained
        first: sequential reading would deadlock."""
        script = _write_script(
            tmp_path,
            """
            import sys
            for _ in range(200):
                sys.stderr.write("e" * 1000 + "\\n")
                sys.stdout.write("o" * 1000 + "\\n")
            sys.stdout.flush()
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        result = await dispatch_cli(wrapper, _op(timeout_s=10), {}, access_token=None)
        assert result["output"].count("o") == 200 * 1000


# ---------------------------------------------------------------------------
# HEADLINE end-to-end tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestHeadlineSecurity:
    async def test_dispatch_cli_injection_argument_does_not_execute(self, tmp_path):
        """THE test proving no shell injection.

        The script just echoes its argv back as JSON — it never touches the
        filesystem itself. The malicious argument value tries to `touch` a
        sentinel file via `;`, backticks, `&&`, and `$(...)`. If the sandbox
        ever ran this through a shell, the sentinel file would appear. It
        must not, because create_subprocess_exec(*argv) never involves a
        shell and the payload is passed as one literal argv token.
        """
        sentinel = tmp_path / f"pwned_{uuid.uuid4().hex}"
        payload = f"; touch {sentinel}; echo $(whoami) && touch {sentinel} | cat `whoami`"

        script = _write_script(
            tmp_path,
            """
            import sys, json
            print(json.dumps({"argv": sys.argv[1:]}))
            """,
        )
        wrapper = _wrapper()
        wrapper.base_config = {"binary_path": script}
        op = _op(parameters=[OperationParameter(name="cmd", type="string", required=True)])

        result = await dispatch_cli(wrapper, op, {"cmd": payload}, access_token=None)

        # Proof #1: the payload arrived as exactly one literal argv token,
        # byte-for-byte, never split/expanded by anything in the pipeline.
        assert result == {"argv": [payload]}
        # Proof #2: the injected `touch` never ran — no shell ever
        # interpreted the payload, so the sentinel file does not exist.
        assert not sentinel.exists()

    async def test_dispatch_cli_env_leak_end_to_end(self, tmp_path, monkeypatch):
        """THE test proving CollHive secrets never reach the child process.

        The script dumps its entire os.environ as JSON. A fake CollHive
        secret set in the parent (this test process) env must be absent —
        not just unused, genuinely absent — from what the child observed.
        """
        secret_value = f"pgcrypto-secret-{uuid.uuid4().hex}"
        monkeypatch.setenv(ENV_PGCRYPTO_KEY, secret_value)

        script = _write_script(
            tmp_path,
            """
            import os, json
            print(json.dumps(dict(os.environ)))
            """,
        )
        wrapper = _wrapper(
            token_injection={"type": "env_var", "name": "API_TOKEN"},
            cli_extra_env={"EXTRA_VAR": "extra-value"},
        )
        wrapper.base_config = {"binary_path": script}
        op = _op(timeout_s=5)

        child_env = await dispatch_cli(wrapper, op, {}, access_token="the-access-token")

        # The secret key is not present at all in the child's env...
        assert ENV_PGCRYPTO_KEY not in child_env
        # ...and its value doesn't show up anywhere in the child's env values.
        assert secret_value not in child_env.values()
        # Only the declared surface made it through. (`LC_CTYPE` is allowed:
        # CPython's own C-locale coercion, PEP 538/540, adds it to
        # os.environ *inside the child interpreter at startup* whenever no
        # LANG/LC_ALL/LC_CTYPE was passed in — verified directly against a
        # non-Python child (`/usr/bin/env` with the same from-scratch env)
        # to confirm it is emitted by the child itself, not inherited from
        # the parent or leaked from anywhere.)
        assert child_env.get("API_TOKEN") == "the-access-token"
        assert child_env.get("EXTRA_VAR") == "extra-value"
        assert "PATH" in child_env
        assert set(child_env.keys()) - {"LC_CTYPE"} == {"PATH", "API_TOKEN", "EXTRA_VAR"}


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (5000, "5000 bytes"),
        (2048, "2 KB"),
        (10 * 1024 * 1024, "10 MB"),
        (1536, "1536 bytes"),
    ],
)
def test_cap_wording_names_the_real_size(n, text):
    assert cli_transport_mod._format_size(n) == text
