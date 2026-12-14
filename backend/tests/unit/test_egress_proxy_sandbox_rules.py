"""The egress proxy under per-sandbox rules: the real
`EgressProxy` on a loopback port, with the same stubbed resolver / connector
as `test_egress_proxy.py`, driven by CONNECT and absolute-form HTTP under
each rule kind, a missing / invalid file and a source with no rule."""

from __future__ import annotations

import asyncio
import json
from ipaddress import ip_network

import pytest

from backend.egress_proxy.rules_file import RulesDocument, RulesFile, write_rules_file
from backend.egress_proxy.sandbox_rules import (
    EgressRule,
    allowlist_rule,
    public_web_rule,
)
from backend.tests.unit.test_egress_proxy import (
    PUBLIC_A,
    Connector,
    Resolver,
    StaticRules,
    _capture,  # noqa: F401 - autouse fixture
    _echo_server,
    _origin_server,
    _proxy,
    _send,
    _status,
)

PRIVATE_DB = "10.20.30.40"
DENIED = (ip_network("172.18.0.0/16"), ip_network("10.213.0.0/16"))
NOT_ALLOWED = b"the destination is not allowed for this sandbox"


def rules_for(rule: EgressRule | None, *, source: str = "127.0.0.0/8") -> StaticRules:
    pairs = () if rule is None else ((ip_network(source), rule),)
    return StaticRules(RulesDocument(DENIED, pairs))


async def _connect(port: int, target: str) -> bytes:
    return await _send(port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())


# -- an allowlist -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_listed_host_and_port_tunnels_to_a_private_address():
    async with _echo_server() as (echo_port, received):
        resolver = Resolver({"DB.corp": [[PRIVATE_DB]]})
        connector = Connector({PRIVATE_DB: echo_port})
        rules = rules_for(allowlist_rule(["db.corp:5432"]))
        async with _proxy(resolver, connector, rules=rules) as (_p, port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT DB.corp:5432 HTTP/1.1\r\n\r\nping")
            await writer.drain()
            async with asyncio.timeout(5):
                assert await reader.readuntil(b"\r\n\r\n") == (
                    b"HTTP/1.1 200 Connection Established\r\n\r\n"
                )
                assert await reader.readexactly(4) == b"ping"
            writer.close()
    assert connector.calls == [(PRIVATE_DB, 5432)]
    assert resolver.calls == [("DB.corp", 5432)]  # ONE lookup
    assert b"".join(received) == b"ping"


@pytest.mark.asyncio
async def test_an_unlisted_port_or_host_is_refused_before_anything_is_resolved():
    resolver = Resolver({"db.corp": [[PRIVATE_DB]], "other.corp": [[PRIVATE_DB]]})
    connector = Connector({PRIVATE_DB: 1})
    rules = rules_for(allowlist_rule(["db.corp:5432"]))
    async with _proxy(resolver, connector, rules=rules) as (_p, port):
        for target in ("db.corp:5433", "db.corp:443", "other.corp:5432", "10.20.30.40:5432"):
            response = await _connect(port, target)
            assert _status(response) == 403, target
            assert NOT_ALLOWED in response, target
    assert resolver.calls == [] and connector.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["::1"],
        ["172.18.0.5"],  # inside the file's denied_networks (a compose network)
        ["10.213.0.9"],  # the sandbox pool
        ["::ffff:172.18.0.5"],
        ["0.0.0.0"],
        ["224.0.0.1"],
    ],
)
async def test_a_listed_name_resolving_somewhere_forbidden_is_refused(answer, caplog):
    resolver = Resolver({"db.corp": [answer]})
    connector = Connector({})
    rules = rules_for(allowlist_rule(["db.corp:5432"]))
    async with _proxy(resolver, connector, rules=rules) as (_p, port):
        response = await _connect(port, "db.corp:5432")
    assert _status(response) == 403 and NOT_ALLOWED in response
    assert connector.calls == []
    assert resolver.calls == [("db.corp", 5432)]


@pytest.mark.asyncio
async def test_a_mixed_answer_connects_only_to_the_allowed_address():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"db.corp": [["172.18.0.5", "127.0.0.1", PRIVATE_DB]]})
        connector = Connector({PRIVATE_DB: echo_port})
        rules = rules_for(allowlist_rule(["db.corp:5432"]))
        async with _proxy(resolver, connector, rules=rules) as (_p, port):
            response = await _connect(port, "db.corp:5432")
    assert response.startswith(b"HTTP/1.1 200 ")
    assert connector.calls == [(PRIVATE_DB, 5432)]


@pytest.mark.asyncio
async def test_a_port_less_entry_is_80_and_443_and_public_addresses_only():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver(
            {"api.example.com": [[PUBLIC_A]], "intranet.example.com": [[PRIVATE_DB]]}
        )
        connector = Connector({PUBLIC_A: echo_port, PRIVATE_DB: echo_port})
        rules = rules_for(allowlist_rule(["api.example.com", "*.example.com"]))
        async with _proxy(resolver, connector, rules=rules) as (_p, port):
            assert (await _connect(port, "api.example.com:443")).startswith(b"HTTP/1.1 200 ")
            assert _status(await _connect(port, "api.example.com:22")) == 403
            # A wildcard match that resolves to a private address: today's refusal text.
            private = await _connect(port, "intranet.example.com:443")
            assert _status(private) == 403
            assert b"the destination is not a public address" in private
            assert _status(await _connect(port, "example.com:443")) == 403  # not the apex
    assert connector.calls == [(PUBLIC_A, 443)]


@pytest.mark.asyncio
async def test_a_hostname_entry_never_admits_an_ip_literal_and_the_reverse():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"db.corp": [[PRIVATE_DB]]})
        connector = Connector({PRIVATE_DB: echo_port})
        by_name = rules_for(allowlist_rule(["db.corp:5432"]))
        async with _proxy(resolver, connector, rules=by_name) as (_p, port):
            assert _status(await _connect(port, f"{PRIVATE_DB}:5432")) == 403
        by_ip = rules_for(allowlist_rule([f"{PRIVATE_DB}:5432"]))
        async with _proxy(resolver, connector, rules=by_ip) as (_p, port):
            assert _status(await _connect(port, "db.corp:5432")) == 403
            assert (await _connect(port, f"{PRIVATE_DB}:5432")).startswith(b"HTTP/1.1 200 ")
    assert resolver.calls == []  # an IP literal and an unmatched name resolve nothing
    assert connector.calls == [(PRIVATE_DB, 5432)]


@pytest.mark.asyncio
async def test_an_ip_entry_cannot_reach_loopback_or_a_denied_network():
    connector = Connector({})
    rules = rules_for(
        allowlist_rule(["127.0.0.1:5432", "169.254.169.254:80", "[::1]:80", "172.18.0.5:5432"])
    )
    async with _proxy(Resolver({}), connector, rules=rules) as (_p, port):
        for target in ("127.0.0.1:5432", "169.254.169.254:80", "[::1]:80", "172.18.0.5:5432"):
            response = await _connect(port, target)
            assert _status(response) == 403 and NOT_ALLOWED in response, target
    assert connector.calls == []


@pytest.mark.asyncio
async def test_plain_http_follows_the_same_rule():
    async with _origin_server(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi") as (op, seen):
        resolver = Resolver({"db.corp": [[PRIVATE_DB]], "web.example.com": [[PUBLIC_A]]})
        connector = Connector({PRIVATE_DB: op, PUBLIC_A: op})
        rules = rules_for(allowlist_rule(["db.corp:8080", "web.example.com"]))
        async with _proxy(resolver, connector, rules=rules) as (_p, port):
            ok = await _send(port, b"GET http://db.corp:8080/x HTTP/1.1\r\nHost: db.corp\r\n\r\n")
            assert ok.startswith(b"HTTP/1.1 200 ") and ok.endswith(b"hi")
            default_port = await _send(
                port, b"GET http://web.example.com/ HTTP/1.1\r\nHost: web.example.com\r\n\r\n"
            )
            assert default_port.startswith(b"HTTP/1.1 200 ")  # port 80 by default
            for url in ("http://db.corp/x", "http://db.corp:8081/x", "http://nope.corp:8080/x"):
                refused = await _send(port, f"GET {url} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                assert _status(refused) == 403 and NOT_ALLOWED in refused, url
    assert connector.calls == [(PRIVATE_DB, 8080), (PUBLIC_A, 80)]
    assert len(seen) == 2


# -- public_web, as before ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_web_keeps_ports_80_443_and_public_addresses():
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"example.test": [[PUBLIC_A]], "private.test": [[PRIVATE_DB]]})
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector, rules=rules_for(public_web_rule())) as (_p, port):
            assert (await _connect(port, "example.test:443")).startswith(b"HTTP/1.1 200 ")
            blocked = await _connect(port, "private.test:443")
            assert _status(blocked) == 403
            assert b"the destination is not a public address" in blocked
            port_refused = await _connect(port, "example.test:5432")
            assert _status(port_refused) == 403 and b"port 5432 is not allowed" in port_refused
    assert connector.calls == [(PUBLIC_A, 443)]


# -- fail closed ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_source_with_no_rule_is_refused():
    resolver = Resolver({"example.test": [[PUBLIC_A]]})
    connector = Connector({})
    other_subnet = rules_for(public_web_rule(), source="10.213.0.8/29")
    async with _proxy(resolver, connector, rules=other_subnet) as (_p, port):
        response = await _connect(port, "example.test:443")
    assert _status(response) == 403 and b"no egress rule for this sandbox" in response
    assert resolver.calls == [] and connector.calls == []


@pytest.mark.asyncio
async def test_without_a_usable_rules_document_every_connection_is_refused():
    resolver = Resolver({"example.test": [[PUBLIC_A]]})
    connector = Connector({})
    async with _proxy(resolver, connector, rules=StaticRules(None)) as (_p, port):
        response = await _connect(port, "example.test:443")
        plain = await _send(port, b"GET http://example.test/ HTTP/1.1\r\nHost: x\r\n\r\n")
    assert _status(response) == 503 and b"the egress rules are not available" in response
    assert _status(plain) == 503
    assert resolver.calls == [] and connector.calls == []


@pytest.mark.asyncio
async def test_the_proxy_follows_the_real_file_and_forgets_removed_rules(tmp_path, caplog):
    path = tmp_path / "rules.json"
    resolver = Resolver({"example.test": [[PUBLIC_A]]})
    async with _echo_server() as (echo_port, _received):
        connector = Connector({PUBLIC_A: echo_port})
        async with _proxy(resolver, connector, rules=RulesFile(path)) as (_p, port):
            assert _status(await _connect(port, "example.test:443")) == 503  # no file yet

            def publish(rules: dict[str, EgressRule]) -> None:
                body = {
                    "version": 1,
                    "denied_networks": [],
                    "rules": {subnet: rule.to_json() for subnet, rule in rules.items()},
                }
                write_rules_file(path, json.dumps(body).encode())

            publish({"127.0.0.0/8": public_web_rule()})
            assert (await _connect(port, "example.test:443")).startswith(b"HTTP/1.1 200 ")
            publish({})  # the sandbox was removed: its rule is gone at once
            assert _status(await _connect(port, "example.test:443")) == 403
            publish({"127.0.0.0/8": allowlist_rule(["other.test"])})
            assert _status(await _connect(port, "example.test:443")) == 403
            path.write_bytes(b"{broken")
            assert _status(await _connect(port, "example.test:443")) == 503  # no stale copy
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2  # missing, then invalid: one per change of state


@pytest.mark.asyncio
async def test_a_numeric_looking_host_is_an_ip_literal_in_its_dotted_form():
    """`0xa.0x14.0x1e.0x28` is 10.20.30.40 to the system resolver: it matches
    IP entries only, is never resolved, and is address-checked like an IP."""
    async with _echo_server() as (echo_port, _received):
        resolver = Resolver({"0xa.0x14.0x1e.0x28": [["127.0.0.1"]]})
        connector = Connector({PRIVATE_DB: echo_port})
        by_ip = rules_for(allowlist_rule([f"{PRIVATE_DB}:5432"]))
        async with _proxy(resolver, connector, rules=by_ip) as (_p, port):
            assert (await _connect(port, "0xa.0x14.0x1e.0x28:5432")).startswith(b"HTTP/1.1 200 ")
        by_name = rules_for(allowlist_rule(["db.corp:5432"]))
        async with _proxy(resolver, connector, rules=by_name) as (_p, port):
            assert _status(await _connect(port, "0xa.0x14.0x1e.0x28:5432")) == 403
        # A numeric spelling of loopback is refused by the address check.
        loop_rules = rules_for(allowlist_rule(["127.0.0.1:5432"]))
        async with _proxy(resolver, connector, rules=loop_rules) as (_p, port):
            assert _status(await _connect(port, "0x7f.1:5432")) == 403
        async with _proxy(resolver, connector, rules=rules_for(public_web_rule())) as (_p, port):
            assert _status(await _connect(port, "0x7f.1:443")) == 403
    assert resolver.calls == [] and connector.calls == [(PRIVATE_DB, 5432)]
