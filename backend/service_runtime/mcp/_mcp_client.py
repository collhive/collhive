"""A minimal MCP client over a child process's stdio.

Newline-delimited JSON-RPC 2.0, exactly the MCP stdio transport: the ``initialize``
handshake with NO client capabilities, then ``notifications/initialized``; after that
``tools/list`` and ``tools/call`` only. Everything the server sends that CollHive does not
use is answered or ignored without ever running its request:

- a server-to-client REQUEST (sampling, elicitation, roots, ...) gets a JSON-RPC
  ``-32601`` "Method not found" error (``ping`` gets the empty result the spec requires);
- a notification, a response to something never asked, and a line that is not JSON (a server
  logging to stdout) are ignored - a line that LOOKS like JSON but is not (a bare ``NaN``,
  a broken object) is a protocol error;
- resources and prompts are never requested.

Every wait has a deadline and every read is bounded: one line at most ``max_line`` bytes and
``max_total`` bytes in all, so a server cannot make the bridge hold unbounded memory. The
child runs in its own process group, which ``close`` kills. Imports nothing from ``backend``.
"""

from __future__ import annotations

import collections
import json
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

#: The protocol version offered; a server answers with the one it speaks (all share the
#: newline-delimited framing and the two methods used here).
PROTOCOL_VERSION = "2025-06-18"
CLIENT_NAME = "collhive"
CLIENT_VERSION = "1"
STDERR_TAIL_BYTES = 16 * 1024
#: After the server's output ended: how long to wait for it to exit, and then for the reader of
#: its stderr to have the last bytes. Generous: a host starved of CPU can take seconds, and
#: this only runs when the server is already gone.
EXIT_WAIT_SECONDS = 5.0
STDERR_JOIN_SECONDS = 3.0
MAX_NON_JSON_LINES = 200
NOT_SUPPORTED = -32601


class McpFailure(Exception):
    """A failure of the server or the exchange; ``type_name`` is the crash type the
    result document reports, ``str()`` the message (stderr tail included)."""

    type_name = "ServerError"


class ServerExited(McpFailure):
    type_name = "ServerExited"


class ServerStartTimeout(McpFailure):
    type_name = "ServerStartTimeout"


class ServerCallTimeout(McpFailure):
    type_name = "ServerCallTimeout"


class ServerOutputTooLarge(McpFailure):
    type_name = "ServerOutputTooLarge"


class ServerProtocolError(McpFailure):
    type_name = "ServerProtocolError"


class RpcError(Exception):
    """The server answered a request with a JSON-RPC error object."""

    def __init__(self, code: Any, message: Any, data: Any = None) -> None:
        super().__init__(str(message))
        self.code = code
        self.message = message if isinstance(message, str) else str(message)
        self.data = data


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


class McpProcess:
    """The child server and the JSON-RPC exchange with it."""

    def __init__(
        self,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        *,
        max_line: int,
        max_total: int,
        scrub: Callable[[str], str] = lambda text: text,
    ) -> None:
        self._argv = argv
        self._env = env
        self._cwd = cwd
        self._max_line = max_line
        self._max_total = max_total
        self._scrub = scrub
        self._proc: subprocess.Popen | None = None
        self._buffer = bytearray()
        self._total = 0
        self._lines: collections.deque[bytes] = collections.deque()
        self._non_json = 0
        self._next_id = 0
        self._stderr = collections.deque[bytes]()
        self._stderr_size = 0
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None

    # --- the process ---------------------------------------------------------------------

    def start(self) -> None:
        self._proc = subprocess.Popen(  # noqa: S603 - argv is the spec's own, no shell
            self._argv,
            cwd=self._cwd,
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own process group: close() kills the lot
            close_fds=True,
        )
        assert self._proc.stdin is not None and self._proc.stdout is not None
        os.set_blocking(self._proc.stdin.fileno(), False)
        os.set_blocking(self._proc.stdout.fileno(), False)
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        stream = self._proc.stderr
        while True:
            chunk = stream.read1(8192)  # type: ignore[attr-defined]
            if not chunk:
                return
            with self._stderr_lock:
                self._stderr.append(chunk)
                self._stderr_size += len(chunk)
                while self._stderr_size > STDERR_TAIL_BYTES and len(self._stderr) > 1:
                    self._stderr_size -= len(self._stderr.popleft())

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def begin_request(self) -> None:
        """A kept-open session starts a request: the server's output budget is per request
        (``max_total``), and lines it wrote while idle (notifications, logs) are dropped
        by the id matching, not counted against the next request."""
        self._total = 0
        self._non_json = 0

    def stderr_tail(self) -> str:
        """The server's last stderr output, scrubbed of the call's secrets."""
        with self._stderr_lock:
            data = b"".join(self._stderr)[-STDERR_TAIL_BYTES:]
        text = data.decode("utf-8", errors="replace")
        # A cut can start inside a line (or a secret): drop the first partial line.
        if len(data) >= STDERR_TAIL_BYTES:
            text = text.partition("\n")[2]
        return self._scrub(text).strip()

    def close(self) -> None:
        """Kill the server's whole process group and reap it."""
        proc = self._proc
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    # --- the wire ------------------------------------------------------------------------

    def _fail_exited(self, timeout_type: type[McpFailure], what: str) -> McpFailure:
        assert self._proc is not None
        try:
            code = self._proc.wait(timeout=EXIT_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            code = None
        if code is not None and self._stderr_thread is not None:
            # The process is gone: its pipe ends once the reader has everything the server
            # wrote. Wait for that (bounded: a child the server left behind may hold the pipe
            # open) so the tail is not read before the server's last words are in it.
            self._stderr_thread.join(timeout=STDERR_JOIN_SECONDS)
        tail = self.stderr_tail()
        detail = f" Its error output: {tail}" if tail else ""
        shown = f" (exit code {code})" if code is not None else ""
        return ServerExited(f"The server exited{shown} {what}.{detail}")

    def _send(self, message: dict, deadline: float, timeout_type: type[McpFailure]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        data = (json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n").encode()
        fd = self._proc.stdin.fileno()
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timeout_type(self._timeout_message(timeout_type))
            _, writable, _ = select.select([], [fd], [], remaining)
            if not writable:
                continue
            try:
                view = view[os.write(fd, view) :]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                raise self._fail_exited(timeout_type, "before reading the request") from None

    def _timeout_message(self, timeout_type: type[McpFailure]) -> str:
        tail = self.stderr_tail()
        detail = f" Its error output: {tail}" if tail else ""
        if timeout_type is ServerStartTimeout:
            return f"The server did not answer the start-up handshake in time.{detail}"
        return f"The server did not answer the call in time.{detail}"

    def _read_line(self, deadline: float, timeout_type: type[McpFailure]) -> bytes:
        assert self._proc is not None and self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        while not self._lines:
            newline = self._buffer.find(b"\n")
            if newline != -1:
                self._lines.append(bytes(self._buffer[:newline]))
                del self._buffer[: newline + 1]
                break
            if len(self._buffer) > self._max_line:
                raise ServerOutputTooLarge(
                    f"The server wrote a line longer than {self._max_line} bytes."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timeout_type(self._timeout_message(timeout_type))
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                if self._buffer.strip():
                    # A last line without its newline still counts.
                    self._lines.append(bytes(self._buffer))
                    self._buffer.clear()
                    break
                raise self._fail_exited(timeout_type, "before it answered")
            self._total += len(chunk)
            if self._total > self._max_total:
                raise ServerOutputTooLarge(
                    f"The server wrote more than {self._max_total} bytes in this call."
                )
            self._buffer += chunk
        line = self._lines.popleft()
        if len(line) > self._max_line:
            raise ServerOutputTooLarge(
                f"The server wrote a line longer than {self._max_line} bytes."
            )
        return line

    def _read_message(self, deadline: float, timeout_type: type[McpFailure]) -> Any:
        while True:
            line = self._read_line(deadline, timeout_type).strip()
            if not line:
                continue
            if line[:1] not in (b"{", b"["):
                self._non_json += 1
                if self._non_json > MAX_NON_JSON_LINES:
                    raise ServerProtocolError("The server wrote too many lines that are not JSON.")
                continue
            try:
                return json.loads(line, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                raise ServerProtocolError(
                    "The server wrote a message that is not valid JSON."
                ) from None

    # --- JSON-RPC ------------------------------------------------------------------------

    def notify(self, method: str, params: dict | None, deadline: float, timeout_type) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message, deadline, timeout_type)

    def request(
        self,
        method: str,
        params: dict | None,
        deadline: float,
        timeout_type: type[McpFailure] = ServerCallTimeout,
    ) -> Any:
        """Send a request and return its ``result``. ``RpcError`` for a JSON-RPC error."""
        self._next_id += 1
        request_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message, deadline, timeout_type)
        while True:
            incoming = self._read_message(deadline, timeout_type)
            if not isinstance(incoming, dict):
                continue  # a batch: CollHive sends none and uses nothing from one
            if isinstance(incoming.get("method"), str):
                if "id" in incoming:
                    self._refuse_request(incoming, deadline, timeout_type)
                continue  # a notification
            if incoming.get("id") != request_id or isinstance(incoming.get("id"), bool):
                continue  # a response to something never asked
            error = incoming.get("error")
            if isinstance(error, dict):
                raise RpcError(error.get("code"), error.get("message", ""), error.get("data"))
            if "result" not in incoming:
                raise ServerProtocolError("The server answered with neither a result nor an error.")
            return incoming["result"]

    def _refuse_request(self, incoming: dict, deadline: float, timeout_type) -> None:
        request_id = incoming.get("id")
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            return
        if incoming.get("method") == "ping":
            answer: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "result": {}}
        else:
            answer = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": NOT_SUPPORTED,
                    "message": "Method not found: this client supports tools only",
                },
            }
        self._send(answer, deadline, timeout_type)

    def handshake(self, deadline: float) -> dict:
        """``initialize`` (no client capabilities) then ``notifications/initialized``.
        Returns the server's ``initialize`` result."""
        try:
            result = self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
                },
                deadline,
                ServerStartTimeout,
            )
        except RpcError as exc:
            raise ServerProtocolError(
                f"The server refused to initialize: {exc.message[:300]}"
            ) from None
        if not isinstance(result, dict) or not isinstance(result.get("protocolVersion"), str):
            raise ServerProtocolError("The server's initialize answer has no protocolVersion.")
        self.notify("notifications/initialized", None, deadline, ServerStartTimeout)
        return result
