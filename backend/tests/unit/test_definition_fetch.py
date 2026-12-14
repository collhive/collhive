"""The guarded fetcher of a definition source.

No network: the resolver and the HTTP transport are the two seams tests replace. The
address the connection is pinned to is checked on the request the transport receives.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.definitions import fetch
from backend.definitions.fetch import SourceFetchError

pytestmark = pytest.mark.asyncio

TOKEN = "tok-SECRET-123"
BASE = "https://defs.example.test/pub"


class Server:
    """A fake origin: records every request, answers by path."""

    def __init__(self, routes: dict[str, httpx.Response | callable] | None = None):
        self.routes = routes or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(request.url.path)
        if route is None:
            return httpx.Response(404)
        return route(request) if callable(route) else route


@pytest.fixture
def net(monkeypatch):
    """Resolver answering a private address; transport = the Server under test."""
    state = {"addresses": ["10.1.2.3"], "server": Server()}

    async def resolve(host: str, port: int) -> list[str]:
        state.setdefault("resolved", []).append(host)
        return list(state["addresses"])

    monkeypatch.setattr(fetch, "_resolve", resolve)
    monkeypatch.setattr(fetch, "_transport_factory", lambda: httpx.MockTransport(state["server"]))
    monkeypatch.setenv("ENVIRONMENT", "production")
    return state


async def test_fetches_and_pins_to_the_vetted_address(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(200, content=b'{"a":1}')
    body = await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=1000)
    assert body == b'{"a":1}'
    request = net["server"].requests[0]
    # Connected to the checked address, the name kept for Host and TLS.
    assert request.url.host == "10.1.2.3"
    assert request.headers["host"] == "defs.example.test"
    assert request.extensions["sni_hostname"] == "defs.example.test"
    assert net["resolved"] == ["defs.example.test"]  # resolved once


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "169.254.10.10",
        "fe80::1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::ffff:127.0.0.1",
        "fd00:ec2::254",
        "168.63.129.16",
        "100.100.100.200",
        "fd20:ce::254",  # GCP's IPv6 metadata address
        "2002:0a00:0001::1",  # 6to4
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "10.213.4.5",  # CollHive's sandbox pool
        "172.31.255.130",  # the egress network
    ],
)
async def test_refuses_internal_and_metadata_addresses(net, address):
    net["addresses"] = [address]
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=1000)
    assert err.value.code == "blocked_address"
    assert net["server"].requests == []  # nothing was sent


async def test_one_bad_address_among_good_ones_refuses(net):
    net["addresses"] = ["10.1.2.3", "127.0.0.1"]
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=1000)
    assert err.value.code == "blocked_address"


@pytest.mark.parametrize("address", ["10.0.0.5", "192.168.1.9", "172.16.4.4", "203.0.113.7"])
async def test_allows_private_and_public_addresses(net, address):
    net["addresses"] = [address]
    net["server"].routes["/pub/index.json"] = httpx.Response(200, content=b"{}")
    assert await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=10) == b"{}"


async def test_ip_literal_host_is_checked_too(net):
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes("https://169.254.169.254/latest", None, "index.json", 100)
    assert err.value.code == "blocked_address"


async def test_token_is_sent_to_the_sources_origin_only(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(200, content=b"{}")
    await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=10)
    assert net["server"].requests[0].headers["authorization"] == f"Bearer {TOKEN}"


async def test_no_token_means_no_authorization_header(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(200, content=b"{}")
    await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=10)
    assert "authorization" not in net["server"].requests[0].headers


async def test_cross_origin_redirect_is_refused_and_the_token_not_sent(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(
        302, headers={"location": "https://evil.example.test/steal"}
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=100)
    assert err.value.code == "redirect_cross_origin"
    assert TOKEN not in err.value.message
    assert [r.url.path for r in net["server"].requests] == ["/pub/index.json"]
    assert "evil.example.test" not in net["resolved"]


async def test_scheme_downgrade_redirect_is_refused(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(
        302, headers={"location": "http://defs.example.test/pub/index.json"}
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=100)
    assert err.value.code == "redirect_cross_origin"


async def test_same_origin_redirect_is_followed_and_bounded(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(
        302, headers={"location": "/pub/v2/index.json"}
    )
    net["server"].routes["/pub/v2/index.json"] = httpx.Response(200, content=b"{}")
    assert await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=10) == b"{}"
    # The token follows a same-origin hop.
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in net["server"].requests)

    net["server"].routes["/pub/index.json"] = httpx.Response(
        302, headers={"location": "/pub/index.json"}
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=10)
    assert err.value.code == "too_many_redirects"


async def test_a_same_origin_redirect_is_vetted_again(net, monkeypatch):
    """Each hop is resolved and checked: a name that now resolves inward is refused."""
    calls = {"n": 0}

    async def resolve(host, port):
        calls["n"] += 1
        return ["10.1.2.3"] if calls["n"] == 1 else ["127.0.0.1"]

    net["server"].routes["/pub/index.json"] = httpx.Response(302, headers={"location": "/x"})
    monkeypatch.setattr(fetch, "_resolve", resolve)
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=10)
    assert err.value.code == "blocked_address"


async def test_oversize_body_is_cut_off_while_streaming(net):
    pulled = {"n": 0}

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                pulled["n"] += 1
                if pulled["n"] > 1000:  # a regression fails here instead of hanging
                    raise AssertionError("the body was drained past the cap")
                yield b"x" * 1024
                await asyncio.sleep(0)

    net["server"].routes["/pub/index.json"] = httpx.Response(200, stream=Endless())
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=4096)
    assert err.value.code == "too_large"
    assert pulled["n"] <= 6  # stopped just past the cap, did not drain


async def test_declared_content_length_over_the_cap_is_refused_unread(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(
        200, headers={"content-length": "999999"}, content=b"x"
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=100)
    assert err.value.code == "too_large"


async def test_status_errors_are_short_and_carry_no_token(net):
    for status, code in ((401, "unauthorized"), (403, "unauthorized"), (404, "not_found")):
        net["server"].routes["/pub/index.json"] = httpx.Response(status, content=TOKEN.encode())
        with pytest.raises(SourceFetchError) as err:
            await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=100)
        assert err.value.code == code
        assert TOKEN not in err.value.message
    net["server"].routes["/pub/index.json"] = httpx.Response(500)
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=100)
    assert err.value.code == "http_status"


async def test_transport_errors_become_a_short_message(net):
    def boom(request):
        raise httpx.ConnectError(f"connect failed with {TOKEN} in it")

    net["server"].routes["/pub/index.json"] = boom
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=100)
    assert err.value.code == "unreachable"
    assert TOKEN not in err.value.message and len(err.value.message) <= 300


async def test_timeout_is_a_named_error(net, monkeypatch):
    import asyncio

    monkeypatch.setattr(fetch, "DEFINITION_SOURCE_TOTAL_TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200)

    monkeypatch.setattr(fetch, "_transport_factory", lambda: httpx.MockTransport(slow))
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=100)
    assert err.value.code == "timeout"


@pytest.mark.parametrize("relative", ["../x", "a/../../x", "/abs", "https://evil/x", "a//b", ""])
async def test_relative_path_cannot_leave_the_base(net, relative):
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, relative, max_bytes=100)
    assert err.value.code == "path_invalid"
    assert net["server"].requests == []


async def test_check_base_url_rules(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert fetch.check_base_url("https://defs.example.test/pub/") == "https://defs.example.test/pub"
    for bad, code in (
        ("http://defs.example.test/", "url_scheme"),
        ("ftp://defs.example.test/", "url_invalid"),
        ("https://user:pw@defs.example.test/", "url_invalid"),
        ("https://defs.example.test/?a=1", "url_invalid"),
        ("https://defs.example.test/#x", "url_invalid"),
        ("https:///nohost", "url_invalid"),
        ("not a url", "url_invalid"),
        ("https://defs.example.test:99999/", "url_invalid"),
    ):
        with pytest.raises(SourceFetchError) as err:
            fetch.check_base_url(bad)
        assert err.value.code == code, bad
    for dev in ("", "development", "dev", "test"):
        monkeypatch.setenv("ENVIRONMENT", dev)
        assert fetch.check_base_url("http://mirror.lan:8080/d") == "http://mirror.lan:8080/d"
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with pytest.raises(SourceFetchError):
        fetch.check_base_url("http://mirror.lan/d")


@pytest.mark.parametrize(
    "location",
    ["https://defs.example.test:99999/x", "https://[::1/x", "http://defs.example.test:abc/x"],
)
async def test_a_malformed_redirect_is_a_named_refusal_not_a_crash(net, location):
    net["server"].routes["/pub/index.json"] = httpx.Response(302, headers={"location": location})
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, TOKEN, "index.json", max_bytes=100)
    assert err.value.code in ("redirect_invalid", "redirect_cross_origin", "unreachable")
    assert TOKEN not in err.value.message


async def test_a_malformed_same_origin_location_is_redirect_invalid(net):
    net["server"].routes["/pub/index.json"] = httpx.Response(
        302, headers={"location": "https://defs.example.test:99999/x"}
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=100)
    assert err.value.code == "redirect_invalid"


async def test_the_cap_applies_to_decoded_bytes_without_decoding_past_it(net):
    """A compressed body is never decompressed: identity is asked for, a response that still
    declares an encoding is refused, and the raw bytes are what the cap counts."""
    import gzip

    bomb = gzip.compress(b"\0" * (50 * 1024 * 1024))
    pulled = {"n": 0}

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(bomb), 1024):
                pulled["n"] += 1
                yield bomb[i : i + 1024]
                await asyncio.sleep(0)

    net["server"].routes["/pub/index.json"] = httpx.Response(
        200, headers={"content-encoding": "gzip"}, stream=Chunks()
    )
    with pytest.raises(SourceFetchError) as err:
        await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=4096)
    assert err.value.code in ("encoding_unsupported", "too_large")
    assert pulled["n"] <= 6
    assert net["server"].requests[0].headers["accept-encoding"] == "identity"


async def test_raw_bytes_are_returned_as_sent_when_no_encoding_is_declared(net):
    import gzip

    payload = gzip.compress(b"hello")  # a file that merely IS gzip data
    net["server"].routes["/pub/index.json"] = httpx.Response(200, content=payload)
    assert await fetch.fetch_bytes(BASE, None, "index.json", max_bytes=1000) == payload
