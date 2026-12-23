"""CLI subprocess transport for API wrapper dispatch — hardened v2.

Security model:
- argv is assembled as a list of discrete tokens; the shell is never involved.
- env starts from {} (not inherited), adds PATH, the injected token var, and
  admin-declared cli_extra_env entries only. CollHive's own env vars never leak.
- the child leads its own session/process group; kills signal the whole group.
- stdin is closed; cwd is set to CLI_WRAPPER_CWD (isolated from CollHive's cwd).
- stdout and stderr are read incrementally and concurrently; either stream
  passing CLI_MAX_OUTPUT_BYTES kills the process (memory stays bounded by the
  cap plus one chunk). Only the first CLI_MAX_STDERR_RETAIN_BYTES of stderr are kept.
- Per-operation timeout (1-300s) kills the process on expiry.
- Binary path must be absolute, executable, and (if CLI_BINARY_ALLOWLIST is set)
  present on the operator-defined allowlist.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.api_wrappers.operations import CliOperation
from backend.api_wrappers.redaction import scrub_secret
from backend.constants import (
    CLI_KILL_REAP_TIMEOUT_SECONDS,
    CLI_MAX_OUTPUT_BYTES,
    CLI_MAX_STDERR_RETAIN_BYTES,
    CLI_READ_CHUNK_BYTES,
    CLI_WRAPPER_CWD,
    DEFAULT_CLI_BINARY_ALLOWLIST,
    ENV_CLI_BINARY_ALLOWLIST,
    env_str,
)

if TYPE_CHECKING:
    from backend.db.models.api_wrappers import ApiWrapper

logger = logging.getLogger(__name__)


class WrapperDispatchError(Exception):
    """Raised when a CLI wrapper dispatch fails."""


def _ensure_cwd() -> None:
    os.makedirs(CLI_WRAPPER_CWD, exist_ok=True)


def validate_binary_path(path: str) -> None:
    """Raise WrapperDispatchError if the binary path is unusable or disallowed."""
    p = Path(path)
    if not p.is_absolute():
        raise WrapperDispatchError(f"Binary path must be absolute: {path!r}")
    if not p.is_file() or not os.access(p, os.X_OK):
        raise WrapperDispatchError(f"Binary not found or not executable: {path!r}")

    allowlist_raw = env_str(ENV_CLI_BINARY_ALLOWLIST, DEFAULT_CLI_BINARY_ALLOWLIST)
    if allowlist_raw.strip():
        allowed = {a.strip() for a in allowlist_raw.split(",") if a.strip()}
        if path not in allowed:
            raise WrapperDispatchError(
                f"Binary {path!r} is not in CLI_BINARY_ALLOWLIST. "
                "Operator must explicitly add it to allow registration."
            )


def _build_argv(operation: CliOperation, arguments: dict[str, Any]) -> list[str]:
    """Assemble argv tokens from operation spec + caller arguments.

    Every value is appended as a discrete token — the shell is never called.
    """
    argv: list[str] = list(operation.subcommand)

    for param in operation.parameters:
        value = arguments.get(param.name)

        if value is None:
            if param.required:
                raise WrapperDispatchError(f"Required parameter missing: {param.name!r}")
            continue

        if param.type == "boolean":
            bool_val = bool(value)
            if bool_val and param.argv_when_true:
                argv.extend(param.argv_when_true)
            elif not bool_val and param.argv_when_false:
                argv.extend(param.argv_when_false)
            continue

        if param.type == "array":
            if not isinstance(value, list):
                raise WrapperDispatchError(
                    f"Parameter {param.name!r} expects a list, got {type(value).__name__}"
                )
            for item in value:
                if param.flag:
                    argv.extend([param.flag, str(item)])
                else:
                    argv.append(str(item))
            continue

        # Scalar (string / integer / number / object)
        if param.flag:
            argv.extend([param.flag, str(value)])
        else:
            argv.append(str(value))

    return argv


def _build_env(wrapper: ApiWrapper, access_token: str | None) -> dict[str, str]:
    """Build the subprocess env from scratch — never inherit CollHive's full env."""
    env: dict[str, str] = {
        # Deliberately a bare os.environ.get, not env_str (see the allowlist in
        # backend/tests/unit/test_no_bare_env_reads.py):
        # PATH is INHERITED PROCESS ENVIRONMENT, not one of this app's own
        # ENV_/DEFAULT_ config vars in backend/constants.py — an
        # absent-only fallback matches how every other subprocess-env-
        # inheritance pattern treats PATH, and there is no "operator sets
        # PATH= in .env" scenario this repo's compose/deployment story
        # ever produces (unlike SETUP_TOKEN_TTL_HOURS/CORS_ALLOW_ORIGINS,
        # nothing here passes PATH through a `${PATH:-}`-shaped
        # substitution). Allowlisted in
        # backend/tests/unit/test_no_bare_env_reads.py.
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
    }

    extras: dict = wrapper.cli_extra_env or {}
    for key, val in extras.items():
        if not isinstance(val, str):
            raise WrapperDispatchError(
                f"cli_extra_env values must be strings (got {type(val).__name__} for {key!r})"
            )
        env[key] = val

    # The credential is applied last: an extra env entry can never override it.
    tok = wrapper.token_injection or {}
    if access_token and tok.get("type") == "env_var" and tok.get("name"):
        env[tok["name"]] = access_token

    return env


class _OutputTooLargeError(Exception):
    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.stream = stream


async def _pump(
    stream: asyncio.StreamReader | None,
    buf: bytearray,
    kill_limit: int,
    name: str,
    *,
    retain_limit: int | None = None,
) -> None:
    """Read *stream* in chunks into *buf* until EOF.

    Memory stays bounded: at most ``retain_limit`` (default ``kill_limit``)
    bytes are kept, and no more than one chunk is held besides. Once the
    running total passes ``kill_limit`` the pump raises, and the caller kills
    the process. Bytes past ``retain_limit`` (stderr only) are drained and
    dropped so the child never blocks on a full pipe.
    """
    if stream is None:
        return
    keep = kill_limit if retain_limit is None else retain_limit
    total = 0
    while True:
        chunk = await stream.read(CLI_READ_CHUNK_BYTES)
        if not chunk:
            return
        total += len(chunk)
        if total > kill_limit:
            raise _OutputTooLargeError(name)
        room = keep - len(buf)
        if room > 0:
            buf.extend(chunk[:room])


async def _discard(stream: asyncio.StreamReader | None) -> None:
    if stream is None:
        return
    while await stream.read(CLI_READ_CHUNK_BYTES):
        pass


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL the child's whole process group (it leads its own session).

    A CLI may fork helpers that inherit its pipes; killing only the direct
    child would leave them holding the pipes open. Never raises on a dead one.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


def _format_size(n: int) -> str:
    """A byte cap in the largest whole unit, so a cap under 1 MB never reads "0 MB"."""
    for unit, size in (("MB", 1024 * 1024), ("KB", 1024)):
        if n >= size and n % size == 0:
            return f"{n // size} {unit}"
    return f"{n} bytes"


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """Kill *proc*'s process group and reap it; never raises, never hangs.

    The pipes are drained (and discarded) while waiting: asyncio only reports a
    child as exited once its paused, full pipe has been read again. A helper
    that escaped the group (``setsid``) can still hold the pipes, so the wait
    is bounded by CLI_KILL_REAP_TIMEOUT_SECONDS, after which the transport is
    closed and we stop waiting.
    """
    drains = [
        asyncio.ensure_future(_discard(proc.stdout)),
        asyncio.ensure_future(_discard(proc.stderr)),
    ]
    try:
        _kill_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), CLI_KILL_REAP_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning("CLI process %s did not release its pipes after kill", proc.pid)
    finally:
        # Also on cancellation mid-wait: never leave the pipe transports (and
        # their fds) open for a helper that escaped the group to hold.
        transport = getattr(proc, "_transport", None)
        if transport is not None and not transport.is_closing():
            transport.close()
        for t in drains:
            t.cancel()
        await asyncio.gather(*drains, return_exceptions=True)


async def _reap(proc: asyncio.subprocess.Process, readers: list[asyncio.Future]) -> None:
    """Terminate the child and stop the reader tasks; run exactly once per dispatch."""
    try:
        await _terminate(proc)
    finally:
        for t in readers:
            t.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


async def dispatch_cli(
    wrapper: ApiWrapper,
    operation: CliOperation,
    arguments: dict[str, Any],
    access_token: str | None,
) -> Any:
    """Execute a CLI subprocess wrapper operation.

    Returns parsed JSON if stdout is valid JSON; otherwise returns {"output": <text>}.
    Raises WrapperDispatchError on validation failure, timeout, or non-zero exit.
    """
    binary = wrapper.base_config.get("binary_path", "")
    validate_binary_path(binary)
    _ensure_cwd()

    argv = [binary] + _build_argv(operation, arguments)
    env = _build_env(wrapper, access_token)
    timeout = operation.timeout_s

    logger.debug(
        "CLI dispatch: binary=%r subcommand=%r timeout=%ds",
        binary,
        operation.subcommand,
        timeout,
    )

    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        cwd=CLI_WRAPPER_CWD,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    out_buf = bytearray()
    err_buf = bytearray()
    readers = [
        asyncio.ensure_future(_pump(proc.stdout, out_buf, CLI_MAX_OUTPUT_BYTES, "stdout")),
        asyncio.ensure_future(
            _pump(
                proc.stderr,
                err_buf,
                CLI_MAX_OUTPUT_BYTES,
                "stderr",
                retain_limit=CLI_MAX_STDERR_RETAIN_BYTES,
            )
        ),
        asyncio.ensure_future(proc.wait()),
    ]
    error: WrapperDispatchError | BaseException | None = None
    try:
        done, pending = await asyncio.wait(
            readers, timeout=timeout, return_when=asyncio.FIRST_EXCEPTION
        )
        failure = next((t.exception() for t in done if t.exception() is not None), None)
        if isinstance(failure, _OutputTooLargeError):
            error = WrapperDispatchError(
                f"Operation {failure.stream} exceeded the "
                f"{_format_size(CLI_MAX_OUTPUT_BYTES)} limit"
            )
        elif failure is not None:
            error = failure
        elif pending:
            error = WrapperDispatchError(f"Operation timed out after {timeout}s")
    except BaseException:
        # Cancellation of the caller (or anything unexpected).
        await _reap(proc, readers)
        raise
    if error is not None:
        await _reap(proc, readers)
        raise error from None
    stdout_bytes = bytes(out_buf)
    stderr_bytes = bytes(err_buf)

    if proc.returncode != 0:
        # Scrubbed before truncating, so a key cut in half by the limit is not left behind.
        stderr_excerpt = scrub_secret(stderr_bytes.decode("utf-8", errors="replace"), access_token)[
            :500
        ]
        raise WrapperDispatchError(f"CLI exited with code {proc.returncode}: {stderr_excerpt}")

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    if not stdout.strip():
        return {}
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"output": stdout}
