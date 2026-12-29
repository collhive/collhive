"""The egress proxy, without any network beyond loopback.

Two parts:

- the destination rule (`backend.egress_proxy.rules`), table-driven: every
  non-public class is refused, public addresses pass, IPv4 embedded in IPv6
  is unwrapped;
- the real `EgressProxy` on a loopback port, driven by a raw client. The
  only seams are the resolver (a stub that answers what each test needs, and
  counts its calls) and the connector (it records the address it was asked
  for and maps a "public" test address onto a local echo or origin server —
  any other address raises, so nothing ever leaves the host). The address
  rule itself is never a seam.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_network

import pytest

from backend.constants import (
    EGRESS_PROXY_ALLOWED_PORTS,
    EGRESS_PROXY_MAX_CONNECTIONS,
    EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE,
)
from backend.egress_proxy.proxy import ConnectionLog, EgressProxy, ProxyLimits
from backend.egress_proxy.refusal_report import RefusalReport
from backend.egress_proxy.rules import port_allowed, public_address, public_addresses
from backend.egress_proxy.rules_file import RulesDocument
from backend.egress_proxy.sandbox_rules import public_web_rule
from backend.telemetry.logging import JsonFormatter

# Public addresses the tests' connector maps onto local servers.
PUBLIC_A = "93.184.216.34"
PUBLIC_B = "151.101.1.69"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"

# --- the destination rule ------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        # RFC 1918
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.200",  # the compose `sandbox` network's default range
        "192.168.1.1",
        # loopback
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        # link-local, incl. cloud metadata
        "169.254.169.254",
        "169.254.0.1",
        "fe80::1",
        "fe80::1%eth0",
        # CGNAT
        "100.64.0.1",
        "100.127.255.254",
        # IPv6 ULA (incl. AWS's IPv6 metadata address)
        "fd00::1",
        "fd00:ec2::254",
        "fc00::1",
        # IPv4-mapped private / metadata
        "::ffff:10.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        # 6to4 / NAT64 / Teredo / IPv4-compatible embedding a private address
        "2002:a00:1::1",
        "2002:808:808::1",  # 6to4 is refused outright, even around a public v4
        "64:ff9b::a00:1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::a00:1",
        "2001::1",
        "::a00:1",
        "::808:808",
        # multicast, unspecified, broadcast, reserved, documentation
        "224.0.0.1",
        "239.255.255.250",
        "ff02::1",
        "ff0e::1",
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "255.255.255.255",
        "240.0.0.1",
        "192.0.2.1",
        "198.18.0.1",
        "2001:db8::1",
        # not an address at all
        "example.com",
        "",
        "10.0.0.256",
    ],
)
def test_the_rule_refuses_every_non_public_address(address):
    assert public_address(address) is None


@pytest.mark.parametrize(
    ("address", "connect_to"),
    [
        ("8.8.8.8", "8.8.8.8"),
        (PUBLIC_A, PUBLIC_A),
        ("1.1.1.1", "1.1.1.1"),
        ("2001:4860:4860::8888", "2001:4860:4860::8888"),
        (PUBLIC_V6, PUBLIC_V6),
        # IPv4-mapped: decided, and connected to, as the IPv4 address
        ("::ffff:8.8.8.8", "8.8.8.8"),
        # NAT64 well-known prefix: decided by the embedded IPv4 address
        ("64:ff9b::808:808", "64:ff9b::808:808"),
    ],
)
def test_the_rule_allows_public_addresses(address, connect_to):
    assert public_address(address) == connect_to


def test_a_mixed_answer_keeps_only_the_public_addresses_in_order():
    assert public_addresses(
        ["10.0.0.5", PUBLIC_B, "127.0.0.1", "::ffff:8.8.8.8", PUBLIC_B, "169.254.169.254"]
    ) == [PUBLIC_B, "8.8.8.8"]


@pytest.mark.parametrize("port", [80, 443])
def test_the_default_ports_are_allowed(port):
    assert port_allowed(port)


@pytest.mark.parametrize("port", [0, 22, 25, 53, 3128, 5432, 6379, 8000, 8080, 8100, 8443, 65535])
def test_other_ports_are_refused(port):
    assert not port_allowed(port)


def test_the_port_allowlist_is_exactly_80_and_443():
    assert frozenset({80, 443}) == EGRESS_PROXY_ALLOWED_PORTS


# --- the proxy -------------------------------------------------------------------


class Resolver:
    """Answers per host name; each name's answers can change per call (a
    rebinding stub). Counts every call."""

    def __init__(self, answers: dict[str, list[list[str]]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append((host, port))
        script = self.answers.get(host)
        if not script:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return script.pop(0) if len(script) > 1 else script[0]


class Connector:
    """Maps a public test address onto a local port; records every request."""

    def __init__(self, routes: dict[str, int], *, hang: bool = False) -> None:
        self.routes = routes
        self.hang = hang
        self.calls: list[tuple[str, int]] = []

    async def __call__(self, address: str, port: int):
        self.calls.append((address, port))
        if self.hang:
            await asyncio.Event().wait()
        if address not in self.routes:
            raise ConnectionRefusedError(f"test connector: no route to {address}")
        return await asyncio.open_connection("127.0.0.1", self.routes[address])


@asynccontextmanager
async def _echo_server() -> AsyncIterator[tuple[int, list[bytes]]]:
    received: list[bytes] = []

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                received.append(data)
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], received
    finally:
        server.close()
        server.abort_clients()
        await server.wait_closed()


@asynccontextmanager
async def _origin_server(response: bytes) -> AsyncIterator[tuple[int, list[bytes]]]:
    """A plain-HTTP origin: records the raw request head (+ body, if any)
    it got, answers *response* and closes."""
    requests: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        body = b""
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                body = await reader.readexactly(int(line.split(b":", 1)[1]))
        requests.append(head + body)
        writer.write(response)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], requests
    finally:
        server.close()
        server.abort_clients()
        await server.wait_closed()


class StaticRules:
    """A rules source holding one document (or none: the fail-closed state)."""

    def __init__(self, document: RulesDocument | None) -> None:
        self.document = document

    def current(self) -> RulesDocument | None:
        return self.document


def public_web_for_loopback() -> StaticRules:
    """Every test source is 127.0.0.1: the `public_web` rule, as every
    environment sandbox has."""
    return StaticRules(RulesDocument((), ((ip_network("127.0.0.0/8"), public_web_rule()),)))


@asynccontextmanager
async def _proxy(
    resolver: Resolver,
    connector: Connector,
    *,
    rules: StaticRules | None = None,
    report: RefusalReport | None = None,
    **limits: float | int,
) -> AsyncIterator[tuple[EgressProxy, int]]:
    proxy = EgressProxy(
        resolver=resolver,
        connector=connector,
        limits=ProxyLimits(**limits),
        rules=rules or public_web_for_loopback(),
        report=report,
    )
    server = await proxy.start("127.0.0.1", 0)
    try:
        yield proxy, server.sockets[0].getsockname()[1]
    finally:
        server.close()
        server.abort_clients()
        await server.wait_closed()
        await proxy.close()


async def _send(port: int, data: bytes, *, half_close: bool = True) -> bytes:
    """One connection: write *data*, half-close (so a tunnel winds down once
    the far end has answered), then read until the proxy closes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    if half_close:
        writer.write_eof()
    try:
        async with asyncio.timeout(5):
            return await reader.read()
    finally:
        writer.close()


def _status(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


def _records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "egress connection"]


async def _settled(caplog, count: int) -> list[logging.LogRecord]:
    """The connection log lines, once *count* of them have been written."""
    async with asyncio.timeout(5):
        while len(_records(caplog)) < count:
            await asyncio.sleep(0.01)
    return _records(caplog)


@pytest.fixture(autouse=True)
def _capture(caplog):
    caplog.set_level(logging.DEBUG, logger="backend.egress_proxy")


# -- tunnelling ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_tunnels_bytes_both_ways_to_the_checked_address(caplog):
    async with _echo_server() as (echo_port, received):
        resolver = Resolver({"example.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector) as (_proxy_obj, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            # The first payload rides in the same write as the request head
            # (what a TLS client does after CONNECT): it must reach the far end.
            writer.write(
                b"CONNECT example.test:443 HTTP/1.1\r\nHost: example.test:443\r\n\r\nhello"
            )
            await writer.drain()
            async with asyncio.timeout(5):
                assert await reader.readuntil(b"\r\n\r\n") == (
                    b"HTTP/1.1 200 Connection Established\r\n\r\n"
                )
                assert await reader.readexactly(5) == b"hello"
                writer.write(b" world")
                await writer.drain()
                assert await reader.readexactly(6) == b" world"
            writer.close()
            [record] = await _settled(caplog, 1)
    assert b"".join(received) == b"hello world"
    assert connector.calls == [(PUBLIC_A, 443)]
    assert resolver.calls == [("example.test", 443)]
    assert record.host == "example.test" and record.port == 443
    assert record.ip == PUBLIC_A and record.kind == "connect"
    assert record.decision == "allowed_closed"
    assert record.source_ip == "127.0.0.1" and isinstance(record.duration_ms, int)


@pytest.mark.asyncio
async def test_a_mixed_answer_connects_only_to_the_public_address():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver(
            {"mixed.test": [["10.1.2.3", "127.0.0.1", PUBLIC_B, "169.254.169.254", "fd00::1"]]}
        )
        connector = Connector({PUBLIC_B: echo_port})
        async with _proxy(resolver, connector) as (_p, port):
            response = await _send(port, b"CONNECT mixed.test:443 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 200 ")
    assert connector.calls == [(PUBLIC_B, 443)]


@pytest.mark.asyncio
async def test_rebinding_cannot_move_the_connection_to_a_private_address():
    """First answer public, every later one private: the proxy resolves
    once and connects to the address it checked — never asks again."""
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"rebind.test": [[PUBLIC_A], ["10.0.0.1"], ["127.0.0.1"]]})
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector) as (_p, port):
            response = await _send(port, b"CONNECT rebind.test:443 HTTP/1.1\r\n\r\n")
    assert response.startswith(b"HTTP/1.1 200 ")
    assert resolver.calls == [("rebind.test", 443)]
    assert connector.calls == [(PUBLIC_A, 443)]


@pytest.mark.asyncio
async def test_a_name_resolving_only_to_private_addresses_is_403_and_never_connected(caplog):
    resolver = Resolver({"internal.test": [["10.0.0.1", "192.168.0.1", "::1", "169.254.169.254"]]})
    connector = Connector({})
    async with _proxy(resolver, connector) as (_p, port):
        response = await _send(port, b"CONNECT internal.test:443 HTTP/1.1\r\n\r\n")
        [record] = await _settled(caplog, 1)
    assert _status(response) == 403
    assert b"not a public address" in response
    assert connector.calls == []
    assert record.decision == "refused_address" and record.ip is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "10.0.0.1:443",
        "127.0.0.1:443",
        "169.254.169.254:80",
        "100.64.0.1:443",
        "0.0.0.0:443",
        "[::1]:443",
        "[::ffff:10.0.0.1]:443",
        "[fd00:ec2::254]:80",
        "[64:ff9b::a9fe:a9fe]:80",
    ],
)
async def test_a_private_ip_literal_goes_through_the_same_rule(target):
    resolver = Resolver({})
    connector = Connector({})
    async with _proxy(resolver, connector) as (_p, port):
        response = await _send(port, f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    assert _status(response) == 403
    assert connector.calls == [] and resolver.calls == []


@pytest.mark.asyncio
async def test_a_public_ip_literal_is_connected_without_resolving():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({})
        connector = Connector({PUBLIC_A: echo_port, PUBLIC_V6: echo_port})
        async with _proxy(resolver, connector) as (_p, port):
            v4 = await _send(port, f"CONNECT {PUBLIC_A}:443 HTTP/1.1\r\n\r\n".encode())
            v6 = await _send(port, f"CONNECT [{PUBLIC_V6}]:443 HTTP/1.1\r\n\r\n".encode())
    assert v4.startswith(b"HTTP/1.1 200 ") and v6.startswith(b"HTTP/1.1 200 ")
    assert resolver.calls == []
    assert connector.calls == [(PUBLIC_A, 443), (PUBLIC_V6, 443)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_line",
    [
        "CONNECT example.test:22 HTTP/1.1",
        "CONNECT example.test:8443 HTTP/1.1",
        f"CONNECT {PUBLIC_A}:25 HTTP/1.1",
        "GET http://example.test:8080/ HTTP/1.1",
        "GET http://example.test:3128/ HTTP/1.1",
    ],
)
async def test_ports_outside_the_allowlist_are_refused_before_resolving(request_line):
    resolver = Resolver({"example.test": [[PUBLIC_A]]})
    connector = Connector({})
    async with _proxy(resolver, connector) as (_p, port):
        response = await _send(port, f"{request_line}\r\n\r\n".encode())
    assert _status(response) == 403
    assert b"is not allowed" in response
    assert resolver.calls == [] and connector.calls == []


# -- plain HTTP ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_plain_http_is_forwarded_in_origin_form_without_hop_by_hop_or_proxy_headers(caplog):
    response_bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    async with _origin_server(response_bytes) as (origin_port, requests):
        resolver = Resolver({"site.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: origin_port})
        async with _proxy(resolver, connector) as (_p, port):
            response = await _send(
                port,
                b"POST http://site.test/a/b?token=sekrit-query HTTP/1.1\r\n"
                b"Host: elsewhere.test\r\n"
                b"Proxy-Authorization: Basic c2VrcmV0OnBhc3M=\r\n"
                b"Proxy-Connection: keep-alive\r\n"
                b"Connection: keep-alive, X-Hop\r\n"
                b"X-Hop: drop-me\r\n"
                b"Keep-Alive: timeout=5\r\n"
                b"TE: trailers\r\n"
                b"Upgrade: websocket\r\n"
                b"User-Agent: collhive-test\r\n"
                b"Content-Length: 4\r\n"
                b"\r\n"
                b"body",
            )
            [record] = await _settled(caplog, 1)
    assert response == response_bytes
    [forwarded] = requests
    lines = forwarded.split(b"\r\n")
    assert lines[0] == b"POST /a/b?token=sekrit-query HTTP/1.1"
    headers = [line.split(b":", 1)[0].lower() for line in lines[1:] if b":" in line]
    assert b"host: site.test" in [line.lower() for line in lines]
    assert b"user-agent" in headers and b"content-length" in headers
    for dropped in (
        b"proxy-authorization",
        b"proxy-connection",
        b"x-hop",
        b"keep-alive",
        b"te",
        b"upgrade",
    ):
        assert dropped not in headers, dropped
    assert headers.count(b"connection") == 1 and b"Connection: close" in lines
    assert forwarded.endswith(b"\r\n\r\nbody")
    assert connector.calls == [(PUBLIC_A, 80)]
    # The log line names the destination, never the path, a header or a body.
    assert (record.kind, record.host, record.port, record.ip) == ("http", "site.test", 80, PUBLIC_A)
    line = JsonFormatter().format(record)
    for secret in ("sekrit", "c2VrcmV0", "/a/b", "body", "collhive-test"):
        assert secret not in line
    assert json.loads(line)["decision"] == "allowed_closed"


@pytest.mark.asyncio
async def test_plain_http_keeps_chunked_framing_and_an_explicit_port():
    response_bytes = b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
    async with _origin_server(response_bytes) as (origin_port, requests):
        resolver = Resolver({"site.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: origin_port})
        async with _proxy(resolver, connector) as (_p, port):
            await _send(
                port,
                b"PUT http://site.test:80/up HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
                b"0\r\n\r\n",
            )
    [forwarded] = requests
    assert forwarded.startswith(b"PUT /up HTTP/1.1\r\nHost: site.test:80\r\n")
    assert b"Transfer-Encoding: chunked" in forwarded


# -- malformed requests -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b"GARBAGE\r\n\r\n",
        b"\r\n\r\n",
        b"CONNECT example.test HTTP/1.1\r\n\r\n",
        b"CONNECT example.test:https HTTP/1.1\r\n\r\n",
        b"CONNECT example.test:99999 HTTP/1.1\r\n\r\n",
        "CONNECT example.test:44\u00b2 HTTP/1.1\r\n\r\n".encode("latin-1"),
        "POST http://example.test/ HTTP/1.1\r\nContent-Length: 1\u00b9\r\n\r\n".encode("latin-1"),
        b"CONNECT :443 HTTP/1.1\r\n\r\n",
        b"CONNECT [::1:443 HTTP/1.1\r\n\r\n",
        b"CONNECT exa mple.test:443 HTTP/1.1\r\n\r\n",
        b"CONNECT bad_host!.test:443 HTTP/1.1\r\n\r\n",
        b"CONNECT example.test:443 HTTP/2.0\r\n\r\n",
        b"CONNECT example.test:443 HTTP/1.1\r\nNoColonHere\r\n\r\n",
        b"CONNECT example.test:443 HTTP/1.1\r\nX-A: 1\r\n folded\r\n\r\n",
        b"CONNECT example.test:443 HTTP/1.1\r\nBad Name: 1\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: example.test\r\n\r\n",
        b"GET https://example.test/ HTTP/1.1\r\n\r\n",
        b"GET ftp://example.test/ HTTP/1.1\r\n\r\n",
        b"GET http://user:pass@example.test/ HTTP/1.1\r\n\r\n",
        b"GET http://example.test:abc/ HTTP/1.1\r\n\r\n",
        b"POST http://example.test/ HTTP/1.1\r\nContent-Length: 1\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n",
        b"POST http://example.test/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
        b"POST http://example.test/ HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
        b"POST http://example.test/ HTTP/1.1\r\nTransfer-Encoding: gzip, chunked\r\n\r\n",
    ],
)
async def test_malformed_requests_are_400(raw):
    resolver = Resolver({"example.test": [[PUBLIC_A]]})
    connector = Connector({})
    async with _proxy(resolver, connector) as (_p, port):
        response = await _send(port, raw)
    assert _status(response) == 400, response
    assert connector.calls == [] and resolver.calls == []


# -- bounds -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_head_over_the_size_bound_is_431():
    async with _proxy(Resolver({}), Connector({}), max_header_bytes=1024) as (_p, port):
        response = await _send(
            port, b"CONNECT example.test:443 HTTP/1.1\r\nX-Big: " + b"a" * 4096 + b"\r\n\r\n"
        )
    assert _status(response) == 431


@pytest.mark.asyncio
async def test_too_many_header_lines_is_431():
    head = b"CONNECT example.test:443 HTTP/1.1\r\n" + b"X-A: 1\r\n" * 11 + b"\r\n"
    async with _proxy(Resolver({}), Connector({}), max_header_lines=10) as (_p, port):
        assert _status(await _send(port, head)) == 431


@pytest.mark.asyncio
async def test_a_head_not_received_in_time_is_408(caplog):
    async with _proxy(Resolver({}), Connector({}), header_timeout=0.2) as (_p, port):
        response = await _send(port, b"CONNECT example.test:443 HTTP/1.1\r\n", half_close=False)
        [record] = await _settled(caplog, 1)
    assert _status(response) == 408
    assert record.decision == "header_timeout"


@pytest.mark.asyncio
async def test_a_destination_that_does_not_answer_is_504():
    resolver = Resolver({"slow.test": [[PUBLIC_A]]})
    async with _proxy(resolver, Connector({}, hang=True), connect_timeout=0.2) as (_p, port):
        response = await _send(port, b"CONNECT slow.test:443 HTTP/1.1\r\n\r\n")
    assert _status(response) == 504


@pytest.mark.asyncio
async def test_a_refused_destination_is_502_and_an_unknown_name_is_502():
    resolver = Resolver({"down.test": [[PUBLIC_A]]})
    async with _proxy(resolver, Connector({})) as (_p, port):
        refused = await _send(port, b"CONNECT down.test:443 HTTP/1.1\r\n\r\n")
        unknown = await _send(port, b"CONNECT nxdomain.test:443 HTTP/1.1\r\n\r\n")
    assert _status(refused) == 502 and _status(unknown) == 502


@pytest.mark.asyncio
async def test_an_idle_tunnel_is_closed(caplog):
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"idle.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector, idle_timeout=0.3) as (_p, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT idle.test:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            async with asyncio.timeout(5):
                await reader.readuntil(b"\r\n\r\n")
                # Nothing is sent: the proxy closes the tunnel by itself.
                assert await reader.read() == b""
            writer.close()
            [record] = await _settled(caplog, 1)
    assert record.decision == "allowed_idle_timeout"


@pytest.mark.asyncio
async def test_a_busy_tunnel_is_closed_at_the_maximum_duration(caplog):
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"busy.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})
        limits = {"idle_timeout": 5.0, "max_tunnel_seconds": 0.4}
        async with _proxy(resolver, connector, **limits) as (_p, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT busy.test:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            closed = False
            async with asyncio.timeout(5):
                while not closed:
                    try:
                        writer.write(b"x")
                        await writer.drain()
                    except ConnectionError:
                        break
                    closed = await reader.read(1) == b""
                    await asyncio.sleep(0.05)
            writer.close()
            [record] = await _settled(caplog, 1)
    assert record.decision == "allowed_max_duration"


@asynccontextmanager
async def _open_tunnels(port: int, count: int) -> AsyncIterator[None]:
    writers = []
    try:
        for _ in range(count):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT hold.test:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            writers.append(writer)
        yield
    finally:
        for writer in writers:
            writer.close()


@pytest.mark.asyncio
async def test_connections_beyond_the_per_source_cap_are_429():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"hold.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})
        limits = {"max_connections_per_source": 2, "max_connections": 10}
        async with _proxy(resolver, connector, **limits) as (proxy, port):
            async with _open_tunnels(port, 2):
                refused = await _send(port, b"CONNECT hold.test:443 HTTP/1.1\r\n\r\n")
                assert proxy.per_source["127.0.0.1"] == 2
            assert _status(refused) == 429
            # The slots free up when the tunnels close.
            async with asyncio.timeout(5):
                while proxy.active:
                    await asyncio.sleep(0.01)
            again = await _send(port, b"CONNECT hold.test:443 HTTP/1.1\r\n\r\n")
    assert again.startswith(b"HTTP/1.1 200 ")


@pytest.mark.asyncio
async def test_connections_beyond_the_global_cap_are_503():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"hold.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})
        limits = {"max_connections_per_source": 10, "max_connections": 2}
        async with _proxy(resolver, connector, **limits) as (_proxy_obj, port):
            async with _open_tunnels(port, 2):
                refused = await _send(port, b"CONNECT hold.test:443 HTTP/1.1\r\n\r\n")
    assert _status(refused) == 503


@pytest.mark.asyncio
async def test_a_connection_that_sends_nothing_is_logged_at_debug_only(caplog):
    async with _proxy(Resolver({}), Connector({})) as (_p, port):
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        [record] = await _settled(caplog, 1)
    assert record.levelno == logging.DEBUG and record.decision == "client_closed"


# -- the bounded log ------------------------------------------------------


def _summaries(caplog) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.getMessage() == "egress connections not logged one by one"
    ]


@pytest.mark.asyncio
async def test_a_flood_of_refusals_writes_a_bounded_number_of_records(caplog):
    """One source looping on refused CONNECTs."""
    limits = {"log_lines_per_source": 5, "log_lines_total": 100, "log_window": 3600.0}
    async with _proxy(Resolver({}), Connector({}), **limits) as (_p, port):

        async def one() -> None:
            await _send(port, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")

        for _ in range(20):  # 10 at a time: under the per-source connection cap
            await asyncio.gather(*(one() for _ in range(10)))
        await _settled(caplog, 5)
    # The proxy closed (`close` flushed the window): 5 lines, then 1 summary.
    assert len(_records(caplog)) == 5
    [summary] = _summaries(caplog)
    assert summary.source_ip == "127.0.0.1"
    assert summary.connections == 195
    assert summary.decisions == {"refused_address": 195}
    assert summary.window_seconds == 3600.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _rec(source: str, decision: str = "refused_address") -> dict[str, object]:
    return {"source_ip": source, "kind": "connect", "decision": decision}


def test_the_total_budget_bounds_many_sources_and_the_window_resets(caplog):
    clock = _Clock()
    log = ConnectionLog(
        ProxyLimits(log_lines_per_source=3, log_lines_total=5, log_window=60.0), clock
    )
    for source in ("10.213.0.2", "10.213.0.10", "10.213.0.18"):
        for _ in range(4):
            log.record(_rec(source))
    assert len(_records(caplog)) == 5  # 3 from the first source, 2 from the second
    assert _summaries(caplog) == []  # the window is still open
    clock.now = 60.0
    log.record(_rec("10.213.0.2", "allowed_closed"))  # rolls the window first
    summaries = {r.source_ip: r.decisions for r in _summaries(caplog)}
    assert summaries == {
        "10.213.0.2": {"refused_address": 1},
        "10.213.0.10": {"refused_address": 2},
        "10.213.0.18": {"refused_address": 4},
    }
    # The new window's budget is fresh: that record got its own line.
    assert len(_records(caplog)) == 6


@pytest.mark.parametrize("decision", ["refused_capacity", "refused_source_cap"])
def test_over_cap_refusals_are_never_logged_one_by_one(caplog, decision):
    log = ConnectionLog(ProxyLimits(log_window=60.0), _Clock())
    for _ in range(3):
        log.record(_rec("10.213.0.2", decision))
    log.flush()
    assert _records(caplog) == []
    [summary] = _summaries(caplog)
    assert summary.decisions == {decision: 3}


@pytest.mark.asyncio
async def test_the_flusher_writes_a_closed_windows_summary_without_new_traffic(caplog):
    limits = {"log_lines_per_source": 1, "log_window": 0.2}
    async with _proxy(Resolver({}), Connector({}), **limits) as (_p, port):
        for _ in range(3):
            await _send(port, b"CONNECT 10.0.0.1:443 HTTP/1.1\r\n\r\n")
        async with asyncio.timeout(5):
            while not _summaries(caplog):
                await asyncio.sleep(0.02)
    assert _summaries(caplog)[0].connections == 2


def test_the_connection_caps_are_what_the_docs_say():
    assert (EGRESS_PROXY_MAX_CONNECTIONS, EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE) == (2048, 16)
    # 128 sandboxes, each at its own cap, fill the global cap.
    assert EGRESS_PROXY_MAX_CONNECTIONS // EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE == 128
    assert ProxyLimits().max_connections == EGRESS_PROXY_MAX_CONNECTIONS
    assert ProxyLimits().max_connections_per_source == EGRESS_PROXY_MAX_CONNECTIONS_PER_SOURCE


# -- one request per plain-HTTP connection ------------------------------------


@asynccontextmanager
async def _recording_origin() -> AsyncIterator[tuple[int, bytearray]]:
    """An origin that waits for pipelined bytes to arrive, records
    everything it receives, answers once and closes."""
    received = bytearray()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.3)
        received.extend(await reader.read(65536))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], received
    finally:
        server.close()
        server.abort_clients()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "body"),
    [
        (b"GET http://site.test/ HTTP/1.1\r\n\r\n", b""),
        (b"POST http://site.test/ HTTP/1.1\r\nContent-Length: 4\r\n\r\nbody", b"body"),
        (
            b"POST http://site.test/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"4;ext=1\r\nbody\r\n0\r\nX-Trailer: t\r\n\r\n",
            b"4;ext=1\r\nbody\r\n0\r\nX-Trailer: t\r\n\r\n",
        ),
    ],
)
async def test_a_pipelined_second_request_is_never_forwarded(first, body):
    """The second request (with its own
    Proxy-Authorization) must not reach the origin."""
    second = (
        b"GET http://other.test/admin HTTP/1.1\r\nHost: other.test\r\n"
        b"Proxy-Authorization: Basic c2VjcmV0\r\n\r\n"
    )
    async with _recording_origin() as (origin_port, received):
        resolver = Resolver({"site.test": [[PUBLIC_A]], "other.test": [[PUBLIC_B]]})
        connector = Connector({PUBLIC_A: origin_port, PUBLIC_B: origin_port})
        async with _proxy(resolver, connector) as (_p, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(first + second)
            await writer.drain()
            async with asyncio.timeout(5):
                assert (await reader.readline()).startswith(b"HTTP/1.1 200")
                await reader.read()
            writer.close()
    assert received.endswith(b"Connection: close\r\n\r\n" + body), bytes(received)
    assert b"other.test" not in received and b"c2VjcmV0" not in received
    assert connector.calls == [(PUBLIC_A, 80)]


# -- the next checked address on a failed connect -------------------------------


@pytest.mark.asyncio
async def test_a_failed_connect_tries_the_next_checked_address_without_resolving_again(caplog):
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"multi.test": [["10.0.0.9", PUBLIC_B, "127.0.0.1", PUBLIC_A]]})
        connector = Connector({PUBLIC_A: echo_port})  # PUBLIC_B refuses
        async with _proxy(resolver, connector) as (_p, port):
            response = await _send(port, b"CONNECT multi.test:443 HTTP/1.1\r\n\r\n")
            [record] = await _settled(caplog, 1)
    assert response.startswith(b"HTTP/1.1 200 ")
    assert connector.calls == [(PUBLIC_B, 443), (PUBLIC_A, 443)]  # never a private one
    assert resolver.calls == [("multi.test", 443)]
    assert record.ip == PUBLIC_A


@pytest.mark.asyncio
async def test_every_checked_address_failing_is_502():
    resolver = Resolver({"down.test": [[PUBLIC_B, PUBLIC_A]]})
    connector = Connector({})
    async with _proxy(resolver, connector) as (_p, port):
        response = await _send(port, b"CONNECT down.test:443 HTTP/1.1\r\n\r\n")
    assert _status(response) == 502
    assert connector.calls == [(PUBLIC_B, 443), (PUBLIC_A, 443)]


@pytest.mark.asyncio
async def test_the_connect_timeout_bounds_all_attempts_together():
    resolver = Resolver({"slow.test": [[PUBLIC_B, PUBLIC_A]]})
    connector = Connector({}, hang=True)
    async with _proxy(resolver, connector, connect_timeout=0.3) as (_p, port):
        started = asyncio.get_running_loop().time()
        response = await _send(port, b"CONNECT slow.test:443 HTTP/1.1\r\n\r\n")
        elapsed = asyncio.get_running_loop().time() - started
    assert _status(response) == 504
    assert connector.calls == [(PUBLIC_B, 443)]  # the first hung past the overall bound
    assert elapsed < 0.3 + 1.5  # the bound, plus the refusal linger


# -- a malformed chunked body ends the connection at once ------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [b"5\nhello\r\n0\r\n\r\n", b"-5\r\nhello\r\n0\r\n\r\n", b"zz\r\n"],
    ids=["bare-LF", "negative", "not-hex"],
)
async def test_a_malformed_chunked_body_is_400_and_releases_the_slot(caplog, chunks):
    async with _recording_origin() as (origin_port, received):
        resolver = Resolver({"site.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: origin_port})
        async with _proxy(resolver, connector, idle_timeout=30.0) as (proxy, port):
            started = asyncio.get_running_loop().time()
            response = await _send(
                port,
                b"POST http://site.test/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks,
                half_close=False,
            )
            elapsed = asyncio.get_running_loop().time() - started
            [record] = await _settled(caplog, 1)
            assert proxy.active == 0 and not proxy.per_source
    assert _status(response) == 400 and b"malformed chunked body" in response
    assert elapsed < 5  # never the idle timeout
    assert record.decision == "refused_malformed_body"
    assert b"hello" not in received


@pytest.mark.asyncio
async def test_a_malformed_chunk_after_the_response_started_closes_at_once(caplog):
    """The origin answered before the body arrived: no 400 can follow its
    response, so the connection just closes, right away."""

    async def eager(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\npartial")
        await writer.drain()
        await asyncio.sleep(30)  # never finishes on its own

    origin = await asyncio.start_server(eager, "127.0.0.1", 0)
    try:
        resolver = Resolver({"site.test": [[PUBLIC_A]]})
        connector = Connector({PUBLIC_A: origin.sockets[0].getsockname()[1]})
        async with _proxy(resolver, connector, idle_timeout=30.0) as (_p, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"POST http://site.test/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
            async with asyncio.timeout(5):
                assert (await reader.readuntil(b"partial")).startswith(b"HTTP/1.1 200 OK")
                writer.write(b"-5\r\nhello\r\n")
                await writer.drain()
                rest = await reader.read()  # EOF promptly, not after 30 s
            writer.close()
            [record] = await _settled(caplog, 1)
    finally:
        origin.close()
        origin.abort_clients()
        await origin.wait_closed()
    assert b"400" not in rest
    assert record.decision == "refused_malformed_body"
