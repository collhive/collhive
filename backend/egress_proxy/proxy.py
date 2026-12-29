"""The egress proxy server (egress).

Plain asyncio (`asyncio.start_server`), standard library only — rule 1c: the
installed HTTP libraries are clients (httpx2, aiohttp's client) or ASGI
servers (uvicorn), and an ASGI app cannot take over the raw socket a
`CONNECT` tunnel needs, so neither would remove the parsing and piping
below while adding a framework to a process that must stay minimal.

One request per client connection:

- `CONNECT host:port HTTP/1.1` — after the destination check, the proxy
  answers `200 Connection Established` and pipes bytes both ways (HTTPS:
  the TLS session runs end to end between the sandbox and the site).
- An absolute-form plain-HTTP request (`GET http://host[:port]/path
  HTTP/1.1`) — the request head is rewritten to origin form, hop-by-hop and
  `Proxy-*` headers are removed, `Host` is set from the URL and
  `Connection: close` added; then exactly that request's body is forwarded
  (its `Content-Length`, or a chunked body up to its last chunk and
  trailers) and the response is piped back. Anything the client sends after
  the body — a pipelined second request, with its own `Proxy-Authorization`
  — is never read or forwarded. `Transfer-Encoding` is kept: it frames the
  body (`Content-Length` together with `Transfer-Encoding`, a second
  `Content-Length` or a coding other than `chunked` is refused, 400).

Which destinations are allowed is the source sandbox's rule: every new connection looks its source
address up in the shared rules
file (`rules_file`, written by the sandbox runner; no rule, or a missing /
invalid file, refuses the connection) and the rule (`sandbox_rules`) either
`public_web` — ports 80 and 443, public addresses, as always — or an
allowlist of `host`, `*.host`, `host:port` and `ip:port` entries. A
request no entry matches is refused (403) before anything is resolved.
A rule with a `report_key` (a workspace's site allowlist) also has each host it refuses on
ports 80/443 counted in `refusal_report` (`RefusalReport`), written to its own volume for the
backend to read; a rule with `public_only` grants no explicit-port or IP entry at all.
Then: a name is resolved ONCE, the answer filtered to public addresses
(or, for a port-explicit entry, to the addresses `explicit_addresses`
keeps: private allowed, loopback / link-local / the file's
`denied_networks` never), and the proxy connects only to those checked
addresses — in the resolver's order, the next one when a connection fails,
all within the connect timeout — never resolving again, so DNS rebinding
has no window. A literal IP goes through the same check. None public: 403.

Bounds (`ProxyLimits`, defaults from `backend.constants`): the request head
size and line count (431), the time to receive it (408), the resolve and
connect timeouts (504), an idle timeout and a maximum duration for the
tunnel, and caps on concurrent connections overall (503) and per source
address (429; each sandbox has its own network, so its own address).
A malformed request is a 400.

Logging (`ConnectionLog`): a JSON line per connection — source address,
destination host and port, the address connected to, the decision and the
duration — within a per-source and a total budget per window; past them,
and always for over-cap refusals, connections are counted and summarised
in one line per source when the window closes. A connection closed before
it sent anything (the healthcheck's probe) is DEBUG only. Never a path, a
header value, a body or a credential (a `Proxy-Authorization` header is
dropped, never logged).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from backend.constants import (
    EGRESS_PROXY_ALLOWED_PORTS,
    EGRESS_PROXY_CONNECT_TIMEOUT_SECONDS,
    EGRESS_PROXY_HEADER_TIMEOUT_SECONDS,
    EGRESS_PROXY_IDLE_TIMEOUT_SECONDS,
    EGRESS_PROXY_LOG_LINES_PER_SOURCE,
    EGRESS_PROXY_LOG_LINES_TOTAL,
    EGRESS_PROXY_LOG_WINDOW_SECONDS,
    EGRESS_PROXY_MAX_CONNECTIONS,
    EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE,
    EGRESS_PROXY_MAX_HEADER_BYTES,
    EGRESS_PROXY_MAX_HEADER_LINES,
    EGRESS_PROXY_MAX_TUNNEL_SECONDS,
    EGRESS_PROXY_READ_CHUNK_BYTES,
    EGRESS_PROXY_REFUSAL_LINGER_SECONDS,
    EGRESS_PROXY_RESOLVE_TIMEOUT_SECONDS,
    EGRESS_REPORT_FLUSH_SECONDS,
    EGRESS_RULES_FILE,
)
from backend.egress_proxy.refusal_report import RefusalReport
from backend.egress_proxy.rules import public_addresses
from backend.egress_proxy.rules_file import RulesFile, RulesSource
from backend.egress_proxy.sandbox_rules import (
    Access,
    Network,
    explicit_addresses,
    numeric_ipv4,
    port_refusal,
)

logger = logging.getLogger("backend.egress_proxy")

#: Resolves a host name to candidate addresses (strings), in preference order.
Resolver = Callable[[str, int], Awaitable[list[str]]]
#: Opens a TCP connection to an already-checked address.
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def system_resolve(host: str, port: int) -> list[str]:
    """`getaddrinfo` for TCP, every family, in the resolver's order."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return [info[4][0] for info in infos]


async def open_tcp(address: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to *address* — an IP literal, so nothing is resolved here."""
    return await asyncio.open_connection(address, port)


@dataclass(frozen=True)
class ProxyLimits:
    max_header_bytes: int = EGRESS_PROXY_MAX_HEADER_BYTES
    max_header_lines: int = EGRESS_PROXY_MAX_HEADER_LINES
    header_timeout: float = EGRESS_PROXY_HEADER_TIMEOUT_SECONDS
    resolve_timeout: float = EGRESS_PROXY_RESOLVE_TIMEOUT_SECONDS
    connect_timeout: float = EGRESS_PROXY_CONNECT_TIMEOUT_SECONDS
    idle_timeout: float = EGRESS_PROXY_IDLE_TIMEOUT_SECONDS
    max_tunnel_seconds: float = EGRESS_PROXY_MAX_TUNNEL_SECONDS
    max_connections: int = EGRESS_PROXY_MAX_CONNECTIONS
    max_connections_per_source: int = EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE
    log_window: float = EGRESS_PROXY_LOG_WINDOW_SECONDS
    log_lines_per_source: int = EGRESS_PROXY_LOG_LINES_PER_SOURCE
    log_lines_total: int = EGRESS_PROXY_LOG_LINES_TOTAL


# Refusals that never get a line of their own: they come in floods by nature.
_OVER_CAP = frozenset({"refused_capacity", "refused_source_cap"})


class ConnectionLog:
    """The bounded connection log. Within each window, a
    connection gets its own INFO line ("egress connection") while its source
    and the window's total are under their budgets; otherwise — and always
    for an over-cap refusal — it is only counted, by decision. When the
    window closes (`roll`, called on every connection and by the proxy's
    flusher), each source with counted connections gets ONE INFO line,
    "egress connections not logged one by one", with the counts. So a window
    writes at most `log_lines_total` + one line per source, however many
    connections arrive."""

    def __init__(self, limits: ProxyLimits, clock: Callable[[], float] = time.monotonic) -> None:
        self._limits = limits
        self._clock = clock
        self._window_start = clock()
        self._lines: Counter[str] = Counter()
        self._total = 0
        self._counted: dict[str, Counter[str]] = {}

    def record(self, record: dict[str, object]) -> None:
        self.roll()
        source = str(record["source_ip"])
        decision = str(record["decision"])
        if (
            decision not in _OVER_CAP
            and self._lines[source] < self._limits.log_lines_per_source
            and self._total < self._limits.log_lines_total
        ):
            self._lines[source] += 1
            self._total += 1
            logger.info("egress connection", extra=record)
            return
        self._counted.setdefault(source, Counter())[decision] += 1

    def roll(self) -> None:
        """Close the window if it is over: one summary line per source."""
        if self._clock() - self._window_start < self._limits.log_window:
            return
        self.flush()

    def flush(self) -> None:
        for source, counts in self._counted.items():
            logger.info(
                "egress connections not logged one by one",
                extra={
                    "source_ip": source,
                    "window_seconds": self._limits.log_window,
                    "connections": sum(counts.values()),
                    "decisions": dict(counts),
                },
            )
        self._counted = {}
        self._lines = Counter()
        self._total = 0
        self._window_start = self._clock()


class _Refusal(Exception):
    """Answer the client with *status* and a short *reason*, then close."""

    def __init__(self, status: int, reason: str, decision: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.decision = decision


_STATUS_TEXT = {
    400: "Bad Request",
    403: "Forbidden",
    408: "Request Timeout",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}

_NOT_ALLOWED = "the destination is not allowed for this sandbox"

_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_HOST_NAME = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?\.?$")
_VERSIONS = ("HTTP/1.0", "HTTP/1.1")
# ASCII digits only (`str.isdigit` also accepts "²" and other digits).
_PORT = re.compile(r"[0-9]{1,5}")
_DIGITS = re.compile(r"[0-9]{1,18}")
# Removed from a forwarded request: hop-by-hop headers (RFC 9110 §7.6.1),
# every `Proxy-*` header (credentials for this proxy never travel on), and
# `Host`, which is set from the URL. `Transfer-Encoding` stays: it frames the
# body piped through unchanged.
_DROPPED = frozenset({"connection", "keep-alive", "te", "trailer", "upgrade", "host"})


@dataclass
class _Request:
    method: str
    target: str
    version: str
    headers: list[tuple[str, str]]


def _parse_head(head: bytes, limits: ProxyLimits) -> _Request:
    try:
        text = head.decode("latin-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - latin-1 decodes anything
        raise _Refusal(400, "malformed request", "malformed") from exc
    lines = text[: -len("\r\n\r\n")].split("\r\n")
    if len(lines) - 1 > limits.max_header_lines:
        raise _Refusal(431, "too many header lines", "header_too_large")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise _Refusal(400, "malformed request line", "malformed")
    method, target, version = parts
    if not _TOKEN.match(method) or not target or version not in _VERSIONS:
        raise _Refusal(400, "malformed request line", "malformed")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        # No obsolete line folding, no whitespace before the colon, no bare
        # CR or LF anywhere (each would let two parsers disagree).
        if not sep or not _TOKEN.match(name) or "\r" in value or "\n" in value:
            raise _Refusal(400, "malformed header", "malformed")
        headers.append((name, value.strip()))
    return _Request(method=method, target=target, version=version, headers=headers)


def _host_port(host: str, port_raw: str | int | None, default_port: int) -> tuple[str, int]:
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if port_raw in (None, ""):
        port = default_port
    elif isinstance(port_raw, int):
        port = port_raw
    elif _PORT.fullmatch(port_raw):
        port = int(port_raw)
    else:
        raise _Refusal(400, "malformed port", "malformed")
    if not 1 <= port <= 65535:
        raise _Refusal(400, "malformed port", "malformed")
    if not host:
        raise _Refusal(400, "missing host", "malformed")
    if not _is_ip_literal(host):
        # A name the system resolver would read as a number (`0x7f.1`, octal,
        # short forms) is an IP literal in its dotted form, so it is matched
        # against IP entries and address-checked like one.
        numeric = numeric_ipv4(host)
        if numeric is not None:
            host = str(numeric)
        elif not _HOST_NAME.match(host):
            raise _Refusal(400, "malformed host", "malformed")
    return host, port


def _is_ip_literal(host: str) -> bool:
    try:
        socket.inet_pton(socket.AF_INET6 if ":" in host else socket.AF_INET, host.split("%")[0])
    except OSError:
        return False
    return True


def _connect_target(target: str) -> tuple[str, int]:
    """`host:port` of a CONNECT (authority form; IPv6 in brackets)."""
    if target.startswith("["):
        end = target.find("]")
        if end < 0 or target[end + 1 : end + 2] != ":":
            raise _Refusal(400, "malformed CONNECT target", "malformed")
        return _host_port(target[: end + 1], target[end + 2 :], 0)
    host, sep, port = target.rpartition(":")
    if not sep or ":" in host:
        raise _Refusal(400, "malformed CONNECT target", "malformed")
    return _host_port(host, port, 0)


def _forward_head(request: _Request) -> tuple[str, int, bytes, int | None]:
    """The destination of an absolute-form request, the head to send it and
    its body's framing: the Content-Length, or None for a chunked body (no
    body at all is a length of 0)."""
    if not request.target.lower().startswith("http://"):
        # Origin form ("GET /"), https:// URLs (a client uses CONNECT for
        # those) and anything else: this is a forward proxy for http only.
        raise _Refusal(400, "only CONNECT and absolute http:// requests", "malformed")
    try:
        url = urlsplit(request.target)
        port_value = url.port
    except ValueError as exc:
        raise _Refusal(400, "malformed URL", "malformed") from exc
    if "@" in url.netloc:
        raise _Refusal(400, "credentials in the URL are not supported", "malformed")
    host, port = _host_port(url.hostname or "", port_value, 80)
    lengths = {value for name, value in request.headers if name.lower() == "content-length"}
    codings = [value for name, value in request.headers if name.lower() == "transfer-encoding"]
    if (
        len(lengths) > 1
        or (lengths and codings)
        or any(not _DIGITS.fullmatch(value) for value in lengths)
        or any(value.strip().lower() != "chunked" for value in codings)
        or len(codings) > 1
    ):
        raise _Refusal(400, "ambiguous request body framing", "malformed")
    listed = {
        token.strip().lower()
        for name, value in request.headers
        if name.lower() == "connection"
        for token in value.split(",")
    }
    path = url.path or "/"
    if url.query:
        path = f"{path}?{url.query}"
    authority = f"[{host}]" if ":" in host else host
    if port_value is not None:
        authority = f"{authority}:{port}"
    lines = [f"{request.method} {path} HTTP/1.1", f"Host: {authority}"]
    for name, value in request.headers:
        lower = name.lower()
        if lower in _DROPPED or lower.startswith("proxy-") or lower in listed:
            continue
        lines.append(f"{name}: {value}")
    lines.append("Connection: close")
    framing = None if codings else int(next(iter(lengths), "0"))
    return host, port, ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"), framing


# What ends forwarding a request body early: the client went away...
_BODY_ENDS = (ConnectionError, RuntimeError, OSError, asyncio.IncompleteReadError)
# ...or sent a malformed or oversized chunk line: the connection then ends at
# once (a 400 when no response byte was sent yet), never idling on a slot.
_BODY_MALFORMED = (ValueError, asyncio.LimitOverrunError)
_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")


async def _forward_chunked(
    reader: asyncio.StreamReader, forward: Callable[[bytes], Awaitable[None]]
) -> None:
    """Forward one chunked body (RFC 9112 §7.1): chunks up to the zero-size
    one, then the trailer section up to its empty line — and not one byte
    more. A malformed size line raises ValueError (the body stops there)."""
    while True:
        line = await reader.readuntil(b"\r\n")
        size_text = line[:-2].split(b";", 1)[0].strip()
        if not _CHUNK_SIZE.fullmatch(size_text):
            raise ValueError("malformed chunk size")
        await forward(line)
        size = int(size_text, 16)
        if size == 0:
            break
        remaining = size + 2  # the data and its CRLF
        while remaining > 0:
            data = await reader.readexactly(min(remaining, EGRESS_PROXY_READ_CHUNK_BYTES))
            remaining -= len(data)
            await forward(data)
    while True:  # trailers, then the empty line that ends the message
        line = await reader.readuntil(b"\r\n")
        await forward(line)
        if line == b"\r\n":
            return


class EgressProxy:
    """The proxy's connection handler (`handle`, for `asyncio.start_server`).

    *resolver* and *connector* are the test seams: production uses
    `system_resolve` and `open_tcp`. The address rule is never a seam."""

    def __init__(
        self,
        *,
        resolver: Resolver = system_resolve,
        connector: Connector = open_tcp,
        limits: ProxyLimits | None = None,
        rules: RulesSource | None = None,
        report: RefusalReport | None = None,
    ) -> None:
        self._rules: RulesSource = rules or RulesFile(Path(EGRESS_RULES_FILE))
        # The refused destinations of a rule with a report key, written for the backend to read.
        self.report = report or RefusalReport()
        self._reporter: asyncio.Task | None = None
        self._resolve = resolver
        self._connect = connector
        self.limits = limits or ProxyLimits()
        self.active = 0
        self.per_source: Counter[str] = Counter()
        self.log = ConnectionLog(self.limits)
        self._flusher: asyncio.Task | None = None

    async def start(self, host: str, port: int) -> asyncio.Server:
        """Listen on *host*:*port*; the stream limit bounds the request head.
        Also starts the log flusher, so a window's summary lines are written
        even when no further connection arrives (`close` stops it)."""
        server = await asyncio.start_server(
            self.handle, host, port, limit=self.limits.max_header_bytes, reuse_address=True
        )
        self._flusher = asyncio.create_task(self._flush_forever(), name="egress-log-flusher")
        self._reporter = asyncio.create_task(self._report_forever(), name="egress-report-writer")
        return server

    async def _report_forever(self) -> None:
        while True:
            await asyncio.sleep(EGRESS_REPORT_FLUSH_SECONDS)
            await asyncio.to_thread(self.report.flush)

    async def _flush_forever(self) -> None:
        while True:
            await asyncio.sleep(self.limits.log_window / 4)
            self.log.roll()

    async def close(self) -> None:
        """Stop the flusher and write the last window's summaries."""
        if self._flusher is not None:
            self._flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flusher
            self._flusher = None
        if self._reporter is not None:
            self._reporter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reporter
            self._reporter = None
        self.report.flush()
        self.log.flush()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        started = time.monotonic()
        peer = writer.get_extra_info("peername")
        source = str(peer[0]) if peer else "unknown"
        record: dict[str, object] = {
            "source_ip": source,
            "kind": None,
            "host": None,
            "port": None,
            "ip": None,
            "decision": None,
        }
        counted = False
        try:
            if self.active >= self.limits.max_connections:
                raise _Refusal(503, "too many connections", "refused_capacity")
            if self.per_source[source] >= self.limits.max_connections_per_source:
                raise _Refusal(429, "too many connections from this sandbox", "refused_source_cap")
            self.active += 1
            self.per_source[source] += 1
            counted = True
            record["decision"] = await self._serve(reader, writer, record)
        except _Refusal as refusal:
            record["decision"] = refusal.decision
            await self._reply(writer, refusal.status, refusal.reason)
            await self._linger(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            record["decision"] = record["decision"] or "client_closed"
        except Exception:  # noqa: BLE001 - one connection must never take the proxy down
            record["decision"] = "error"
            logger.warning("egress proxy: unexpected error on a connection", exc_info=True)
        finally:
            if counted:
                self.active -= 1
                self.per_source[source] -= 1
                if self.per_source[source] <= 0:
                    del self.per_source[source]
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            record["duration_ms"] = round((time.monotonic() - started) * 1000)
            # A connection closed before sending anything (the compose
            # healthcheck's TCP probe) is DEBUG only; everything else goes
            # through the bounded log.
            if record["kind"] is None and record["decision"] == "client_closed":
                logger.debug("egress connection", extra=record)
            else:
                self.log.record(record)

    async def _reply(self, writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        body = f"{reason}\n".encode()
        head = (
            f"HTTP/1.1 {status} {_STATUS_TEXT[status]}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        with contextlib.suppress(ConnectionError, RuntimeError):
            writer.write(head + body)
            await writer.drain()

    async def _linger(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """After a refusal: end our side, then read (and drop) what the client
        already sent, briefly — closing a socket with unread data resets the
        connection, and the reset can destroy the answer before it is read."""
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()
            async with asyncio.timeout(EGRESS_PROXY_REFUSAL_LINGER_SECONDS):
                await reader.read(self.limits.max_header_bytes)

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes:
        try:
            async with asyncio.timeout(self.limits.header_timeout):
                return await reader.readuntil(b"\r\n\r\n")
        except TimeoutError as exc:
            raise _Refusal(408, "request head not received in time", "header_timeout") from exc
        except asyncio.LimitOverrunError as exc:
            raise _Refusal(431, "request head too large", "header_too_large") from exc

    async def _serve(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        record: dict[str, object],
    ) -> str:
        request = _parse_head(await self._read_head(reader), self.limits)
        framing: int | None = None
        if request.method == "CONNECT":
            record["kind"] = "connect"
            host, port = _connect_target(request.target)
            head = None
        else:
            record["kind"] = "http"
            host, port, head, framing = _forward_head(request)
        record["host"], record["port"] = host, port
        # The rule of the sandbox this connection comes from. A missing or
        # invalid file, or a source with no rule, refuses everything.
        document = self._rules.current()
        if document is None:
            raise _Refusal(503, "the egress rules are not available", "refused_no_rules")
        rule = document.rule_for(str(record["source_ip"]))
        if rule is None:
            raise _Refusal(403, "no egress rule for this sandbox", "refused_no_rule")
        if port_refusal(rule, port):
            raise _Refusal(403, f"port {port} is not allowed", "refused_port")
        access = rule.access(host, port)
        if access is None:
            # A name the rule's list did not name, on a port it could have named it on: what the
            # report is for (a name on another port would not be fixed by listing it).
            if rule.report_key is not None and port in EGRESS_PROXY_ALLOWED_PORTS:
                self.report.record(rule.report_key, host)
            raise _Refusal(403, _NOT_ALLOWED, "refused_destination")
        chosen = await self._choose(host, port, access, document.denied_networks)
        address, up_reader, up_writer = await self._open(chosen, port)
        record["ip"] = address
        try:
            if head is None:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                outcome = await self._pipe(reader, writer, up_reader, up_writer)
            else:
                up_writer.write(head)
                await up_writer.drain()
                outcome = await self._pipe(
                    reader, writer, up_reader, up_writer, request_body=framing
                )
        finally:
            up_writer.close()
            with contextlib.suppress(Exception):
                await up_writer.wait_closed()
        if outcome == "malformed_body":
            return "refused_malformed_body"
        return f"allowed_{outcome}"

    async def _choose(
        self, host: str, port: int, access: Access, denied: tuple[Network, ...]
    ) -> list[str]:
        """The checked addresses, in the resolver's order, from ONE lookup —
        public ones, or (a port-explicit entry) any `explicit_addresses`
        keeps — or a 403/502/504 refusal."""
        if _is_ip_literal(host):
            candidates = [host]
        else:
            try:
                async with asyncio.timeout(self.limits.resolve_timeout):
                    candidates = await self._resolve(host, port)
            except TimeoutError as exc:
                raise _Refusal(504, "the name did not resolve in time", "resolve_timeout") from exc
            except OSError as exc:
                raise _Refusal(502, "the name could not be resolved", "resolve_failed") from exc
        if access.public_only:
            allowed = public_addresses(candidates)
            if not allowed:
                raise _Refusal(403, "the destination is not a public address", "refused_address")
        else:
            allowed = explicit_addresses(candidates, denied)
            if not allowed:
                raise _Refusal(403, _NOT_ALLOWED, "refused_address")
        return allowed

    async def _open(
        self, addresses: list[str], port: int
    ) -> tuple[str, asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to the first of the checked *addresses* that accepts, in
        order, within the connect timeout overall. Never resolves again."""
        try:
            async with asyncio.timeout(self.limits.connect_timeout):
                failure: OSError | None = None
                for address in addresses:
                    try:
                        up_reader, up_writer = await self._connect(address, port)
                    except OSError as exc:
                        failure = exc
                        continue
                    return address, up_reader, up_writer
                assert failure is not None
                raise failure
        except TimeoutError as exc:
            raise _Refusal(
                504, "the destination did not answer in time", "connect_timeout"
            ) from exc
        except OSError as exc:
            raise _Refusal(502, "the destination refused the connection", "connect_failed") from exc

    async def _pipe(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
        *,
        request_body: int | None | bool = True,
    ) -> str:
        """Pipe both ways until both sides close, nothing moves for the idle
        timeout, or the maximum duration passes. Returns how it ended.

        *request_body* `True` (a CONNECT tunnel) pipes every client byte.
        Otherwise (plain HTTP) only the first request's body goes upstream —
        exactly *request_body* bytes, or a chunked body (None) up to its last
        chunk and trailers — and anything the client sends after it (a
        pipelined second request, its headers included) is never read or
        forwarded; the upstream is not half-closed (some servers abort a
        response when the client's side closes)."""
        loop = asyncio.get_running_loop()
        started = last = loop.time()

        def touch() -> None:
            nonlocal last
            last = loop.time()

        async def forward(data: bytes) -> None:
            touch()
            up_writer.write(data)
            await up_writer.drain()
            touch()

        async def body() -> str | None:
            try:
                if request_body is None:
                    await _forward_chunked(client_reader, forward)
                else:
                    remaining = int(request_body)
                    while remaining > 0:
                        data = await client_reader.read(
                            min(remaining, EGRESS_PROXY_READ_CHUNK_BYTES)
                        )
                        if not data:
                            return
                        remaining -= len(data)
                        await forward(data)
            except _BODY_MALFORMED:
                return "malformed"
            except _BODY_ENDS:
                return None
            return None

        responded = False

        async def pump(
            source: asyncio.StreamReader, sink: asyncio.StreamWriter, *, response: bool = False
        ) -> None:
            nonlocal last, responded
            try:
                while data := await source.read(EGRESS_PROXY_READ_CHUNK_BYTES):
                    responded = responded or response
                    last = loop.time()
                    sink.write(data)
                    await sink.drain()
                    last = loop.time()
                if sink.can_write_eof():
                    sink.write_eof()
            except (ConnectionError, RuntimeError, OSError):
                return

        upstream = asyncio.create_task(
            pump(client_reader, up_writer) if request_body is True else body()
        )
        pending = {upstream, asyncio.create_task(pump(up_reader, client_writer, response=True))}
        outcome = "closed"
        try:
            while pending:
                now = loop.time()
                idle_at = last + self.limits.idle_timeout
                end_at = started + self.limits.max_tunnel_seconds
                if now >= end_at:
                    outcome = "max_duration"
                    break
                if now >= idle_at:
                    outcome = "idle_timeout"
                    break
                done, pending = await asyncio.wait(
                    pending, timeout=min(idle_at, end_at) - now, return_when=asyncio.FIRST_COMPLETED
                )
                if upstream in done and upstream.result() == "malformed":
                    outcome = "malformed_body"
                    break
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if outcome == "malformed_body" and not responded:
            await self._reply(client_writer, 400, "malformed chunked body")
        return outcome
