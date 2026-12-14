"""OAuth discovery (RFC 9728 + RFC 8414), registration (RFC 7591) and PKCE.

The real ``backend.oauth.discovery`` runs against ``FakeOAuthProvider`` — a
spec-compliant MCP server + authorization server behind an
``httpx.MockTransport`` installed only in that module. No database.
"""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest

import backend.oauth.discovery as discovery_module
from backend.constants import OAUTH_DISCOVERY_MAX_RESPONSE_BYTES
from backend.oauth.discovery import (
    DiscoveredOAuth,
    OAuthDiscoveryError,
    allows_public_client,
    choose_confidential_auth_method,
    choose_registration_auth_method,
    discover,
    register_client,
)
from backend.oauth.protocol import code_challenge_s256, new_code_verifier, token_client_auth
from backend.tests.fixtures.fake_oauth_provider import FakeOAuthProvider

pytestmark = pytest.mark.asyncio


PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _not_production(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)


def _dns(monkeypatch, answers: dict[str, list[str]]) -> list[str]:
    """Replace name resolution: *answers* by host, else a public address.
    Returns the hosts resolved, in order."""
    asked: list[str] = []

    async def _resolve(host: str, port: int) -> list[str]:
        asked.append(host)
        return answers.get(host, [PUBLIC_IP])

    monkeypatch.setattr(discovery_module, "_resolve", _resolve)
    return asked


# ---------------------------------------------------------------------------
# Discovery paths
# ---------------------------------------------------------------------------


async def test_discovery_via_www_authenticate_resource_metadata(monkeypatch):
    provider = FakeOAuthProvider().install(monkeypatch)

    found = await discover(provider.resource)

    assert found.resource_metadata_url == provider.header_prm_url
    assert found.issuer == provider.issuer
    assert found.authorization_endpoint == provider.authorize_url
    assert found.token_endpoint == provider.token_url
    assert found.registration_endpoint == provider.registration_url
    assert found.scopes_supported == ["files:read", "files:write"]
    assert found.pkce_s256 is True
    # The probe, the named metadata document, then the AS metadata — the
    # well-known resource URL is never needed.
    assert provider.requests == [
        ("POST", provider.resource),
        ("GET", provider.header_prm_url),
        ("GET", provider.as_metadata_url),
    ]


async def test_discovery_via_well_known_fallback_path_inserted(monkeypatch):
    provider = FakeOAuthProvider(advertise_header=False).install(monkeypatch)

    found = await discover(provider.resource)

    assert (
        found.resource_metadata_url
        == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp"
    )
    assert found.token_endpoint == provider.token_url


async def test_discovery_via_well_known_fallback_at_root(monkeypatch):
    provider = FakeOAuthProvider(advertise_header=False, prm_at_root=True).install(monkeypatch)

    found = await discover(provider.resource)

    assert (
        found.resource_metadata_url
        == "https://mcp.example.com/.well-known/oauth-protected-resource"
    )
    gets = [u for m, u in provider.requests if m == "GET"]
    # Path-inserted first (404), then the root.
    assert gets[:2] == [
        "https://mcp.example.com/.well-known/oauth-protected-resource/mcp",
        "https://mcp.example.com/.well-known/oauth-protected-resource",
    ]


async def test_issuer_with_a_path_uses_rfc8414_path_insertion(monkeypatch):
    provider = FakeOAuthProvider(issuer="https://auth.example.com/tenants/acme").install(
        monkeypatch
    )

    found = await discover(provider.resource)

    assert found.issuer == "https://auth.example.com/tenants/acme"
    assert provider.as_metadata_url == (
        "https://auth.example.com/.well-known/oauth-authorization-server/tenants/acme"
    )
    assert ("GET", provider.as_metadata_url) in provider.requests


async def test_issuer_with_a_path_falls_back_to_oidc_discovery(monkeypatch):
    provider = FakeOAuthProvider(
        issuer="https://auth.example.com/tenants/acme", oidc_only=True
    ).install(monkeypatch)

    found = await discover(provider.resource)

    assert found.token_endpoint == provider.token_url
    gets = [u for m, u in provider.requests if m == "GET"][1:]
    assert gets == [
        "https://auth.example.com/.well-known/oauth-authorization-server/tenants/acme",
        "https://auth.example.com/.well-known/openid-configuration/tenants/acme",
        "https://auth.example.com/tenants/acme/.well-known/openid-configuration",
    ]


async def test_resource_scopes_win_over_the_authorization_servers(monkeypatch):
    provider = FakeOAuthProvider(as_scopes=["openid", "everything"]).install(monkeypatch)
    assert (await discover(provider.resource)).scopes_supported == ["files:read", "files:write"]


async def test_authorization_server_scopes_when_the_resource_lists_none(monkeypatch):
    provider = FakeOAuthProvider(prm_scopes=[], as_scopes=["read"]).install(monkeypatch)
    assert (await discover(provider.resource)).scopes_supported == ["read"]


async def test_no_pkce_when_s256_is_not_advertised(monkeypatch):
    provider = FakeOAuthProvider(pkce_methods=["plain"]).install(monkeypatch)
    assert (await discover(provider.resource)).pkce_s256 is False


# ---------------------------------------------------------------------------
# Security: issuer binding, resource binding, https, bounds, redirects
# ---------------------------------------------------------------------------


async def test_issuer_not_listed_in_the_resource_metadata_is_refused(monkeypatch):
    """The AS metadata names another issuer than the one the resource lists."""
    provider = FakeOAuthProvider(issuer_claim="https://evil.example.com").install(monkeypatch)

    with pytest.raises(
        OAuthDiscoveryError, match="not the authorization server the MCP server lists"
    ):
        await discover(provider.resource)


async def test_resource_metadata_for_another_resource_is_refused(monkeypatch):
    provider = FakeOAuthProvider()
    provider.overrides[provider.header_prm_url] = httpx.Response(
        200,
        json={
            "resource": "https://other.example.com/mcp",
            "authorization_servers": [provider.issuer],
        },
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="describes https://other.example.com/mcp"):
        await discover(provider.resource)


async def test_no_authorization_server_is_a_clear_error(monkeypatch):
    provider = FakeOAuthProvider(authorization_servers=[]).install(monkeypatch)

    with pytest.raises(
        OAuthDiscoveryError,
        match="discovery found no authorization server .* enter the authorize and token URLs",
    ):
        await discover(provider.resource)


async def test_no_resource_metadata_is_a_clear_error(monkeypatch):
    provider = FakeOAuthProvider(advertise_header=False)
    provider.overrides[provider.wellknown_prm_url] = httpx.Response(404)
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="no OAuth protected-resource metadata"):
        await discover(provider.resource)


async def test_http_is_refused_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    provider = FakeOAuthProvider(resource="http://mcp.example.com/mcp").install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="must be https:// in production"):
        await discover(provider.resource)
    assert provider.requests == []


async def test_http_endpoint_from_metadata_is_refused_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {})
    provider = FakeOAuthProvider()
    doc = provider.as_document()
    doc["token_endpoint"] = "http://auth.example.com/token"
    provider.overrides[provider.as_metadata_url] = httpx.Response(200, json=doc)
    provider.install(monkeypatch)

    with pytest.raises(
        OAuthDiscoveryError, match="token endpoint http://auth.example.com/token must be https"
    ):
        await discover(provider.resource)


async def test_http_is_allowed_outside_production(monkeypatch):
    provider = FakeOAuthProvider(
        resource="http://localhost:9000/mcp", issuer="http://localhost:9001"
    ).install(monkeypatch)
    assert (await discover(provider.resource)).issuer == "http://localhost:9001"


async def test_oversized_metadata_is_refused(monkeypatch):
    provider = FakeOAuthProvider()
    provider.overrides[provider.header_prm_url] = httpx.Response(
        200, content=b" " * (OAUTH_DISCOVERY_MAX_RESPONSE_BYTES + 1)
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="larger than 64 KiB"):
        await discover(provider.resource)


async def test_oversized_chunked_metadata_without_content_length_is_refused(monkeypatch):
    async def _chunks():
        for _ in range(100):
            yield b" " * 4096  # 400 KiB in total, never announced

    provider = FakeOAuthProvider()
    provider.overrides[provider.header_prm_url] = lambda _req: httpx.Response(
        200, content=_chunks()
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="larger than 64 KiB"):
        await discover(provider.resource)


async def test_slow_metadata_is_bounded_by_the_deadline(monkeypatch):
    monkeypatch.setattr(discovery_module, "OAUTH_DISCOVERY_TIMEOUT_SECONDS", 0.2)

    async def _slow(_request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    provider = FakeOAuthProvider()
    provider.overrides[provider.as_metadata_url] = _slow
    provider.install(monkeypatch)

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(OAuthDiscoveryError, match="did not answer within 0.2 s"):
        await discover(provider.resource)
    assert loop.time() - started < 2


async def test_cross_origin_redirect_is_not_followed(monkeypatch):
    provider = FakeOAuthProvider()
    provider.overrides[provider.header_prm_url] = httpx.Response(
        302, headers={"Location": "https://attacker.example.net/prm"}
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="cross-origin redirects are not followed"):
        await discover(provider.resource)
    assert all("attacker" not in url for _, url in provider.requests)


async def test_same_origin_redirect_is_followed(monkeypatch):
    provider = FakeOAuthProvider()
    moved = f"{provider.resource_origin}/moved/prm"
    provider.overrides[provider.header_prm_url] = httpx.Response(
        302, headers={"Location": "/moved/prm"}
    )
    provider.overrides[moved] = httpx.Response(200, json=provider.prm_document())
    provider.install(monkeypatch)

    found = await discover(provider.resource)

    assert found.resource_metadata_url == moved


# ---------------------------------------------------------------------------
# Dynamic client registration
# ---------------------------------------------------------------------------


def _found(**overrides) -> DiscoveredOAuth:
    fields = dict(
        resource_metadata_url="https://mcp.example.com/meta/prm",
        resource="https://mcp.example.com/mcp",
        issuer="https://auth.example.com",
        authorization_endpoint="https://auth.example.com/authorize",
        token_endpoint="https://auth.example.com/token",
        registration_endpoint="https://auth.example.com/register",
        scopes_supported=None,
        pkce_s256=True,
        token_endpoint_auth_methods=["client_secret_post", "none"],
    )
    fields.update(overrides)
    return DiscoveredOAuth(**fields)


@pytest.mark.parametrize(
    ("methods", "pkce", "expected"),
    [
        (["client_secret_post", "none"], True, "client_secret_post"),
        (["client_secret_basic"], True, "client_secret_basic"),
        (None, True, "client_secret_basic"),  # RFC 8414's default
        (["none"], True, "none"),
    ],
)
async def test_registration_auth_method_choice(methods, pkce, expected):
    assert (
        choose_registration_auth_method(_found(token_endpoint_auth_methods=methods, pkce_s256=pkce))
        == expected
    )


async def test_public_client_is_never_chosen_without_pkce():
    with pytest.raises(OAuthDiscoveryError, match="enter a Client ID and secret"):
        choose_registration_auth_method(
            _found(token_endpoint_auth_methods=["none"], pkce_s256=False)
        )


async def test_register_client_sends_rfc7591_metadata(monkeypatch):
    provider = FakeOAuthProvider().install(monkeypatch)

    client = await register_client(
        provider.registration_url,
        redirect_uri="https://collhive.example.com/api/oauth/mcp/abc/callback",
        auth_method="client_secret_post",
    )

    assert client.client_id == "dcr-client-1"
    assert client.client_secret == "dcr-secret-xyz"
    assert client.token_endpoint_auth_method == "client_secret_post"
    assert provider.registrations == [
        {
            "client_name": "CollHive",
            "redirect_uris": ["https://collhive.example.com/api/oauth/mcp/abc/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        }
    ]


async def test_register_public_client_has_no_secret(monkeypatch):
    provider = FakeOAuthProvider().install(monkeypatch)
    client = await register_client(
        provider.registration_url, redirect_uri="https://m/cb", auth_method="none"
    )
    assert client.client_secret is None
    assert client.token_endpoint_auth_method == "none"


async def test_registration_refusal_surfaces_the_rfc7591_error(monkeypatch):
    provider = FakeOAuthProvider()
    provider.overrides[provider.registration_url] = httpx.Response(
        400, json={"error": "invalid_redirect_uri", "error_description": "not allowed"}
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="HTTP 400: invalid_redirect_uri — not allowed"):
        await register_client(
            provider.registration_url, redirect_uri="https://m/cb", auth_method="none"
        )


async def test_confidential_registration_without_a_secret_is_refused(monkeypatch):
    provider = FakeOAuthProvider()
    provider.overrides[provider.registration_url] = httpx.Response(
        201, json={"client_id": "c", "token_endpoint_auth_method": "client_secret_post"}
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="returned no client secret"):
        await register_client(
            provider.registration_url, redirect_uri="https://m/cb", auth_method="client_secret_post"
        )


# ---------------------------------------------------------------------------
# PKCE + token-endpoint client auth
# ---------------------------------------------------------------------------


async def test_pkce_s256_matches_the_rfc7636_appendix_b_vector():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert code_challenge_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


async def test_code_verifier_is_rfc7636_shaped_and_fresh():
    first, second = new_code_verifier(), new_code_verifier()
    assert first != second
    assert 43 <= len(first) <= 128
    assert set(first) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


async def test_token_client_auth_per_method():
    assert token_client_auth("client_secret_post", "id", "s") == (
        {"client_id": "id", "client_secret": "s"},
        {},
    )
    assert token_client_auth(None, "id", "s")[0]["client_secret"] == "s"
    assert token_client_auth("none", "id", None) == ({"client_id": "id"}, {})
    fields, headers = token_client_auth("client_secret_basic", "id:x", "s&y")
    assert fields == {}
    assert (
        base64.b64decode(headers["Authorization"].removeprefix("Basic ")).decode() == "id%3Ax:s%26y"
    )


# ---------------------------------------------------------------------------
# Exact issuer, the issuer cap, the resource, auth-method choice
# ---------------------------------------------------------------------------


async def test_issuer_equality_is_exact_no_trailing_slash_normalisation(monkeypatch):
    provider = FakeOAuthProvider(issuer_claim="https://auth.example.com/").install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="names issuer 'https://auth.example.com/'"):
        await discover(provider.resource)


async def test_at_most_three_authorization_servers_are_tried(monkeypatch):
    listed = [f"https://as{i}.example.com" for i in range(200)]
    provider = FakeOAuthProvider(authorization_servers=listed).install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError) as caught:
        await discover(provider.resource)

    hosts = {url.split("/")[2] for method, url in provider.requests if method == "GET"}
    hosts.discard("mcp.example.com")
    assert hosts == {"as0.example.com", "as1.example.com", "as2.example.com"}
    assert len(str(caught.value)) <= 1000


async def test_discovered_resource_is_the_metadata_resource(monkeypatch):
    provider = FakeOAuthProvider().install(monkeypatch)
    assert (await discover(provider.resource)).resource == provider.resource


@pytest.mark.parametrize(
    ("offered", "expected"),
    [
        (["client_secret_post", "client_secret_basic"], "client_secret_post"),
        (["client_secret_basic"], "client_secret_basic"),
        (None, "client_secret_basic"),
        (["none"], None),
    ],
)
async def test_confidential_auth_method_choice(offered, expected):
    assert choose_confidential_auth_method(offered) == expected


async def test_public_client_needs_pkce_and_none_offered():
    assert allows_public_client(_found(token_endpoint_auth_methods=["none"]))
    assert not allows_public_client(_found(token_endpoint_auth_methods=["client_secret_basic"]))
    assert not allows_public_client(_found(token_endpoint_auth_methods=["none"], pkce_s256=False))


# ---------------------------------------------------------------------------
# Internal addresses (SSRF) — production only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "::1",
        "169.254.169.254",  # link-local (cloud metadata)
        "fe80::1",
        "10.0.0.5",  # RFC 1918
        "172.16.3.4",
        "192.168.1.1",
        "fd00::1",  # unique-local IPv6
        "0.0.0.0",  # unspecified  # noqa: S104
        "::",
        "224.0.0.1",  # multicast
        "ff02::1",
        "::ffff:10.0.0.1",  # IPv4-mapped private
    ],
)
async def test_authorization_server_resolving_to_an_internal_address_is_refused(
    monkeypatch, address
):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {"auth.example.com": [address]})
    provider = FakeOAuthProvider().install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="resolves to an internal address"):
        await discover(provider.resource)
    assert all("auth.example.com" not in url for _, url in provider.requests)


async def test_any_internal_answer_among_several_is_refused(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {"auth.example.com": [PUBLIC_IP, "10.9.9.9"]})
    provider = FakeOAuthProvider().install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match=r"internal address \(10\.9\.9\.9\)"):
        await discover(provider.resource)


async def test_literal_internal_issuer_is_refused(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    asked = _dns(monkeypatch, {})
    provider = FakeOAuthProvider(authorization_servers=["https://169.254.169.254"]).install(
        monkeypatch
    )

    with pytest.raises(OAuthDiscoveryError, match="internal address \\(169.254.169.254\\)"):
        await discover(provider.resource)
    assert "169.254.169.254" not in asked  # a literal is checked, never resolved


async def test_resource_metadata_on_an_internal_host_is_refused(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {"internal.corp.example": ["10.1.2.3"]})
    provider = FakeOAuthProvider()
    provider.overrides[provider.resource] = httpx.Response(
        401,
        headers={
            "WWW-Authenticate": 'Bearer resource_metadata="https://internal.corp.example/prm"'
        },
    )
    provider.install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="resolves to an internal address"):
        await discover(provider.resource)


async def test_internal_registration_endpoint_is_refused(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {"auth.example.com": ["192.168.0.10"]})
    provider = FakeOAuthProvider().install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="resolves to an internal address"):
        await register_client(
            provider.registration_url,
            redirect_uri="https://m/cb",
            auth_method="none",
            trusted_host="mcp.example.com",
        )
    assert provider.registrations == []


async def test_public_host_is_allowed_and_pinned_to_the_checked_address(monkeypatch):
    """The request connects to the address that was checked (no second
    lookup a rebinding DNS could answer differently); Host and TLS SNI keep
    the name, so the certificate is still verified against it."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    asked = _dns(monkeypatch, {})
    provider = FakeOAuthProvider().install(monkeypatch)

    found = await discover(provider.resource)

    assert found.token_endpoint == provider.token_url
    assert "auth.example.com" in asked
    assert "mcp.example.com" not in asked  # the admin's own host is not checked
    as_requests = [p for p in provider.pinned if p[1] == "auth.example.com"]
    assert as_requests
    for connected, _host, extensions in as_requests:
        assert connected == PUBLIC_IP
        assert extensions["sni_hostname"] == "auth.example.com"


async def test_admins_own_host_on_a_private_address_is_allowed(monkeypatch):
    """An on-premises MCP server on a private address is legitimate."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    asked = _dns(monkeypatch, {"mcp.example.com": ["10.0.0.7"]})
    provider = FakeOAuthProvider().install(monkeypatch)

    await discover(provider.resource)
    assert "mcp.example.com" not in asked


async def test_internal_addresses_are_allowed_outside_production(monkeypatch):
    async def _never(host, port):
        raise AssertionError("no resolution outside production")

    monkeypatch.setattr(discovery_module, "_resolve", _never)
    provider = FakeOAuthProvider(issuer="http://127.0.0.1:9001").install(monkeypatch)

    assert (await discover(provider.resource)).issuer == "http://127.0.0.1:9001"
    assert provider.pinned == []


# ---------------------------------------------------------------------------
# Userinfo, Host header, one connection per hostname
# ---------------------------------------------------------------------------


async def test_a_url_with_userinfo_is_refused(monkeypatch):
    provider = FakeOAuthProvider(
        authorization_servers=["https://user:pass@auth.example.com"]
    ).install(monkeypatch)

    with pytest.raises(OAuthDiscoveryError, match="must not carry a user name or password"):
        await discover(provider.resource)
    assert all("auth.example.com" not in url for _, url in provider.requests)


async def test_pinned_host_header_is_the_name_and_port_only(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {})
    provider = FakeOAuthProvider(issuer="https://auth.example.com:8443").install(monkeypatch)

    await discover(provider.resource)

    hosts = {host for _, host, _ in provider.pinned}
    assert hosts == {"auth.example.com:8443"}


async def test_pinned_requests_never_share_a_connection_across_hostnames(monkeypatch):
    """Two names on the same address: each pinned request gets a client of its
    own, so a pooled TLS connection (SNI) made for one name never carries a
    request for the other."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    _dns(monkeypatch, {})  # every name resolves to the same public address
    provider = FakeOAuthProvider(
        authorization_servers=["https://other-as.example.com", "https://auth.example.com"]
    ).install(monkeypatch)
    served: list[tuple[int, str]] = []
    fake = discovery_module.httpx

    class _Counting:
        def __getattr__(self, name):
            return getattr(fake, name)

        def AsyncClient(self, *args, **kwargs):  # noqa: N802 - mirrors httpx
            index = len(clients)
            clients.append(index)

            async def _tagged(request: httpx.Request) -> httpx.Response:
                served.append((index, request.headers.get("host", "")))
                return await provider._handle(request)

            kwargs["transport"] = httpx.MockTransport(_tagged)
            return httpx.AsyncClient(*args, **kwargs)

    clients: list[int] = []
    monkeypatch.setattr(discovery_module, "httpx", _Counting())

    await discover(provider.resource)

    pinned = [(i, host) for i, host in served if host.endswith("as.example.com") or "auth." in host]
    by_client: dict[int, set[str]] = {}
    for index, host in pinned:
        by_client.setdefault(index, set()).add(host)
    assert {"other-as.example.com", "auth.example.com"} <= {h for _, h in pinned}
    assert all(len(hosts) == 1 for hosts in by_client.values())
    shared = served[0][0]  # the probe ran on the shared client
    assert all(index != shared for index, _ in pinned)
