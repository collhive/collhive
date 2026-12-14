"""OAuth discovery and dynamic client registration for MCP servers.

The one owner of the protocol half of "an admin gives CollHive only an MCP
server's URL": what the MCP authorization spec asks a client to fetch, and
how CollHive registers itself. No database access; the orchestration (what is
stored, what is audited, what the admin typed) lives in
``backend/services/_mcp_oauth_setup.py``.

1. **Protected-resource metadata (RFC 9728).** An unauthenticated probe of
   the server URL; a 401's ``WWW-Authenticate`` ``resource_metadata`` names
   the document. Without one, ``{origin}/.well-known/oauth-protected-resource``
   is tried, path-inserted first (``…/oauth-protected-resource/mcp``) and
   then at the root. The document's ``resource`` must be the server URL (or
   a parent path of it, on the same origin); its ``authorization_servers``
   are the only issuers CollHive will use.
2. **Authorization-server metadata (RFC 8414, OIDC discovery as fallback).**
   For each listed issuer, in order: ``/.well-known/oauth-authorization-server``
   with RFC 8414 §3.1 path insertion, then ``/.well-known/openid-configuration``
   (path-inserted, then appended, as OIDC places it). The document's
   ``issuer`` must equal the listed issuer exactly (RFC 8414 §3.3, no
   normalisation) — otherwise it is refused, so a metadata document cannot
   hand CollHive another authorization server. At most
   ``OAUTH_DISCOVERY_MAX_AUTHORIZATION_SERVERS`` listed issuers are tried.
3. **Dynamic client registration (RFC 7591)** — ``register_client``.

Security rules, all enforced here: every URL (the server URL, each metadata
URL, every endpoint) must be ``https://`` in production; each request has a
whole-request deadline and a response-size cap
(``OAUTH_DISCOVERY_TIMEOUT_SECONDS`` / ``OAUTH_DISCOVERY_MAX_RESPONSE_BYTES``);
a redirect is followed only within the same origin, at most
``OAUTH_DISCOVERY_MAX_REDIRECTS`` times, and never for a POST; nothing
secret is ever logged (a registration response is never logged at all).

**Internal addresses (SSRF), production only.** Every hop a server supplies
— the ``resource_metadata`` URL, each authorization server, its metadata
URLs, its endpoints, the registration endpoint — on a host other than the
one the admin entered (``base_url``'s) is resolved first and refused when
any address is loopback, link-local (169.254.169.254 included), private
(RFC 1918), unique-local IPv6, unspecified, multicast or reserved. The
request is then sent to the checked address (the URL's host replaced by it,
with ``Host`` and TLS SNI kept as the name, so the certificate is still
verified against the name), so a DNS answer that changes between check and
connect (rebinding) is never used. The admin's own host is not checked: an
on-premises MCP server on a private address is legitimate. Outside
production the block is off (``ssrf_guard_enabled``), like the https rule,
so development and tests reach ``localhost``. The authorize and token
endpoints are checked when discovered; the later consent and refresh
requests to the token endpoint are not pinned.

Every failure is an ``OAuthDiscoveryError`` whose message is written for
the admin and ends in what to do instead.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from backend.constants import (
    ENV_ENVIRONMENT,
    OAUTH_DCR_CLIENT_NAME,
    OAUTH_DISCOVERY_MAX_AUTHORIZATION_SERVERS,
    OAUTH_DISCOVERY_MAX_ERROR_CHARS,
    OAUTH_DISCOVERY_MAX_REDIRECTS,
    OAUTH_DISCOVERY_MAX_RESPONSE_BYTES,
    OAUTH_DISCOVERY_TIMEOUT_SECONDS,
    env_str,
)
from backend.db.constants import McpOauthClientAuthMethod
from backend.oauth.protocol import PKCE_METHOD_S256

logger = logging.getLogger(__name__)

_RESOURCE_METADATA_RE = re.compile(r'resource_metadata\s*=\s*(?:"([^"]+)"|([^\s,]+))', re.I)
_PRM_WELL_KNOWN = "/.well-known/oauth-protected-resource"
_AS_WELL_KNOWN = "/.well-known/oauth-authorization-server"
_OIDC_WELL_KNOWN = "/.well-known/openid-configuration"
_MANUAL_HINT = "enter the authorize and token URLs manually"


class OAuthDiscoveryError(Exception):
    """Discovery or registration failed; ``str(exc)`` is safe to show an admin."""


class OAuthInternalAddressError(OAuthDiscoveryError):
    """A hop resolved to an internal address (the production SSRF rule)."""


@dataclass(frozen=True)
class DiscoveredOAuth:
    """What discovery found for one MCP server. Never contains a secret."""

    resource_metadata_url: str
    # The protected resource's own identifier (RFC 9728 ``resource``) — sent
    # as the RFC 8707 ``resource`` parameter on authorize/token requests.
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    scopes_supported: list[str] | None
    pkce_s256: bool
    token_endpoint_auth_methods: list[str] | None


@dataclass(frozen=True)
class RegisteredClient:
    """An RFC 7591 registration result. ``client_secret`` is None for a public client."""

    client_id: str
    client_secret: str | None
    token_endpoint_auth_method: str


def is_production() -> bool:
    return env_str(ENV_ENVIRONMENT, "").lower() in ("production", "prod")


def check_url(url: str, what: str) -> str:
    """Refuse anything but an absolute http(s) URL — and http in production."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise OAuthDiscoveryError(f"{what} {url!r} is not an absolute http(s) URL")
    if parts.username is not None or parts.password is not None:
        # Never forward credentials embedded in a URL (nor into a Host header).
        raise OAuthDiscoveryError(f"{what} must not carry a user name or password in its URL")
    if parts.scheme != "https" and is_production():
        raise OAuthDiscoveryError(f"{what} {url} must be https:// in production")
    return url


def ssrf_guard_enabled() -> bool:
    """The internal-address block is on in production only — the explicit
    switch, matching the https rule (dev and tests use ``localhost``)."""
    return is_production()


def _bounded(message: str) -> str:
    if len(message) <= OAUTH_DISCOVERY_MAX_ERROR_CHARS:
        return message
    return message[: OAUTH_DISCOVERY_MAX_ERROR_CHARS - 1] + "…"


def is_internal_address(address: str) -> bool:
    """Loopback, link-local, private, unique-local, unspecified, multicast or reserved."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
    )


async def _resolve(host: str, port: int) -> list[str]:
    """The host's addresses (the seam tests replace)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def _checked_address(url: str, what: str) -> str:
    """Resolve *url*'s host and refuse any internal address; return the one to use."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await _resolve(host, port)
        except OSError as exc:
            raise OAuthDiscoveryError(f"could not resolve {what} host {host}") from exc
    if not addresses:
        raise OAuthDiscoveryError(f"could not resolve {what} host {host}")
    for address in addresses:
        if is_internal_address(address):
            raise OAuthInternalAddressError(
                f"{what} {url} resolves to an internal address ({address}); refused"
            )
    return addresses[0]


def _guarded(url: str, trusted_host: str | None) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return ssrf_guard_enabled() and host != (trusted_host or "").lower()


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


@dataclass(frozen=True)
class _Fetched:
    status_code: int
    headers: httpx.Headers
    body: bytes
    url: str


async def _send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    what: str,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    read_body: bool = True,
    trusted_host: str | None = None,
) -> _Fetched:
    """One bounded request: deadline, size cap, same-origin GET redirects only,
    and — in production, for a host other than *trusted_host* — an
    internal-address check pinned to the checked address."""
    try:
        async with asyncio.timeout(OAUTH_DISCOVERY_TIMEOUT_SECONDS):
            return await _send_unbounded_time(
                client,
                method,
                url,
                what=what,
                json_body=json_body,
                headers=headers,
                read_body=read_body,
                trusted_host=trusted_host,
            )
    except TimeoutError as exc:
        raise OAuthDiscoveryError(
            f"{what} at {url} did not answer within {OAUTH_DISCOVERY_TIMEOUT_SECONDS:g} s"
        ) from exc
    except httpx.HTTPError as exc:
        raise OAuthDiscoveryError(
            f"could not reach {what} at {url} ({type(exc).__name__})"
        ) from exc


async def _send_unbounded_time(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    what: str,
    json_body: dict | None,
    headers: dict[str, str] | None,
    read_body: bool,
    trusted_host: str | None,
) -> _Fetched:
    current = url
    for _ in range(OAUTH_DISCOVERY_MAX_REDIRECTS + 1):
        target_url, send_headers, extensions = current, dict(headers or {}), {}
        async with AsyncExitStack() as stack:
            use = client
            if _guarded(current, trusted_host):
                # Pin the checked address: connect to it, keep the name for
                # the Host header and TLS (SNI + certificate verification).
                address = await _checked_address(current, what)
                target_url = str(httpx.URL(current).copy_with(host=address))
                send_headers["Host"] = _host_header(current)
                extensions["sni_hostname"] = urlsplit(current).hostname or ""
                # A connection of its own: the shared client pools by the
                # URL's host — here the IP — so a pooled TLS connection made
                # for one name could otherwise carry a request for another
                # name on the same address.
                use = await stack.enter_async_context(
                    httpx.AsyncClient(
                        timeout=OAUTH_DISCOVERY_TIMEOUT_SECONDS, follow_redirects=False
                    )
                )
            resp = await stack.enter_async_context(
                use.stream(
                    method, target_url, json=json_body, headers=send_headers, extensions=extensions
                )
            )
            if resp.is_redirect and method == "GET":
                target = urljoin(current, resp.headers.get("location", ""))
                if _origin(target) != _origin(current):
                    raise OAuthDiscoveryError(
                        f"{what} at {current} redirected to another origin "
                        f"({_origin(target)}); cross-origin redirects are not followed"
                    )
                current = check_url(target, what)
                continue
            body = b""
            if read_body:
                declared = resp.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > OAUTH_DISCOVERY_MAX_RESPONSE_BYTES:
                    raise _too_large(what, current)
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > OAUTH_DISCOVERY_MAX_RESPONSE_BYTES:
                        raise _too_large(what, current)
                    chunks.append(chunk)
                body = b"".join(chunks)
            return _Fetched(resp.status_code, resp.headers, body, current)
    raise OAuthDiscoveryError(
        f"{what} at {url} redirected more than {OAUTH_DISCOVERY_MAX_REDIRECTS} times"
    )


def _host_header(url: str) -> str:
    """``Host`` for *url*: the name and an explicit port — never userinfo."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parts.port}" if parts.port else host


def _too_large(what: str, url: str) -> OAuthDiscoveryError:
    limit_kib = OAUTH_DISCOVERY_MAX_RESPONSE_BYTES // 1024
    return OAuthDiscoveryError(f"{what} at {url} is larger than {limit_kib} KiB; refused")


def _json_object(fetched: _Fetched, what: str) -> dict[str, Any]:
    try:
        data = json.loads(fetched.body)
    except ValueError as exc:
        raise OAuthDiscoveryError(f"{what} at {fetched.url} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise OAuthDiscoveryError(f"{what} at {fetched.url} is not a JSON object")
    return data


async def _first_json(
    client: httpx.AsyncClient, urls: list[str], what: str, trusted_host: str
) -> tuple[str, dict[str, Any]] | None:
    """GET each candidate in order; the first 200 wins. None when none answers 200."""
    for url in urls:
        check_url(url, what)
        fetched = await _send(
            client,
            "GET",
            url,
            what=what,
            headers={"Accept": "application/json"},
            trusted_host=trusted_host,
        )
        if fetched.status_code == 200:
            return fetched.url, _json_object(fetched, what)
    return None


def _str_list(value: object) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return None


def _resource_metadata_candidates(base_url: str) -> list[str]:
    parts = urlsplit(base_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    candidates = [f"{origin}{_PRM_WELL_KNOWN}{path}"] if path else []
    candidates.append(f"{origin}{_PRM_WELL_KNOWN}")
    return candidates


def _as_metadata_candidates(issuer: str) -> list[str]:
    parts = urlsplit(issuer)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if not path:
        return [f"{origin}{_AS_WELL_KNOWN}", f"{origin}{_OIDC_WELL_KNOWN}"]
    return [
        f"{origin}{_AS_WELL_KNOWN}{path}",
        f"{origin}{_OIDC_WELL_KNOWN}{path}",
        f"{origin}{path}{_OIDC_WELL_KNOWN}",
    ]


async def _probe_resource_metadata_url(client: httpx.AsyncClient, base_url: str) -> str | None:
    """POST an unauthenticated ``initialize``; a 401 may name the metadata document.

    The body is never read — a server that does not need auth may answer
    with an open event stream.
    """
    fetched = await _send(
        client,
        "POST",
        base_url,
        what="the MCP server",
        json_body={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": OAUTH_DCR_CLIENT_NAME, "version": "1"},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
        read_body=False,
        trusted_host=urlsplit(base_url).hostname,
    )
    if fetched.status_code != 401:
        return None
    match = _RESOURCE_METADATA_RE.search(fetched.headers.get("www-authenticate", ""))
    if match is None:
        return None
    return urljoin(base_url, match.group(1) or match.group(2))


def _check_resource(resource: object, base_url: str, metadata_url: str) -> None:
    """RFC 9728 §3.3: the metadata must describe THIS server (or a parent path of it)."""
    if not isinstance(resource, str) or not resource:
        raise OAuthDiscoveryError(
            f"the protected-resource metadata at {metadata_url} names no resource; {_MANUAL_HINT}"
        )
    res, base = urlsplit(resource), urlsplit(base_url)
    res_path, base_path = res.path.rstrip("/"), base.path.rstrip("/")
    same_origin = _origin(resource) == _origin(base_url)
    covers = base_path == res_path or base_path.startswith(res_path + "/")
    if not (same_origin and covers):
        raise OAuthDiscoveryError(
            f"the protected-resource metadata at {metadata_url} describes {resource}, "
            f"not {base_url}; refusing it — {_MANUAL_HINT}"
        )


def _same_issuer(named: str, listed: str) -> bool:
    """RFC 8414 §3.3: identical — no trailing-slash or case normalisation."""
    return named == listed


async def _authorization_server_metadata(
    client: httpx.AsyncClient, issuer: str, trusted_host: str
) -> tuple[str, dict[str, Any]]:
    check_url(issuer, "the authorization server")
    parts = urlsplit(issuer)
    if parts.query or parts.fragment:
        raise OAuthDiscoveryError(
            f"authorization server {issuer} is not a valid issuer (it has a query or fragment)"
        )
    found = await _first_json(
        client, _as_metadata_candidates(issuer), "the authorization-server metadata", trusted_host
    )
    if found is None:
        raise OAuthDiscoveryError(f"authorization server {issuer} publishes no metadata")
    url, meta = found
    named = meta.get("issuer")
    if not isinstance(named, str) or not _same_issuer(named, issuer):
        raise OAuthDiscoveryError(
            f"the authorization-server metadata at {url} names issuer {named!r}, which is "
            f"not the authorization server the MCP server lists ({issuer}); refusing it"
        )
    return url, meta


async def discover(base_url: str) -> DiscoveredOAuth:
    """Run RFC 9728 + RFC 8414 discovery for the MCP server at *base_url*.

    Raises ``OAuthDiscoveryError`` with an admin-facing message on any failure.
    """
    check_url(base_url, "the MCP server URL")
    trusted_host = urlsplit(base_url).hostname or ""
    async with httpx.AsyncClient(
        timeout=OAUTH_DISCOVERY_TIMEOUT_SECONDS, follow_redirects=False
    ) as client:
        named_url = await _probe_resource_metadata_url(client, base_url)
        candidates = [named_url] if named_url else _resource_metadata_candidates(base_url)
        found = await _first_json(
            client, candidates, "the protected-resource metadata", trusted_host
        )
        if found is None:
            raise OAuthDiscoveryError(
                f"discovery found no OAuth protected-resource metadata for {base_url}; "
                f"{_MANUAL_HINT}"
            )
        prm_url, prm = found
        _check_resource(prm.get("resource"), base_url, prm_url)

        issuers = _str_list(prm.get("authorization_servers")) or []
        if not issuers:
            raise OAuthDiscoveryError(
                f"discovery found no authorization server for {base_url}; {_MANUAL_HINT}"
            )
        errors: list[str] = []
        internal = False
        for issuer in issuers[:OAUTH_DISCOVERY_MAX_AUTHORIZATION_SERVERS]:
            try:
                _, meta = await _authorization_server_metadata(client, issuer, trusted_host)
                discovered = _from_metadata(prm_url, issuer, prm, meta)
                for endpoint, what in (
                    (discovered.authorization_endpoint, "the authorization endpoint"),
                    (discovered.token_endpoint, "the token endpoint"),
                ):
                    if _guarded(endpoint, trusted_host):
                        await _checked_address(endpoint, what)
            except OAuthDiscoveryError as exc:
                errors.append(str(exc))
                internal = internal or isinstance(exc, OAuthInternalAddressError)
                continue
            logger.info(
                "OAuth discovery for %s: issuer %s, registration %s, PKCE S256 %s",
                base_url,
                discovered.issuer,
                "offered" if discovered.registration_endpoint else "not offered",
                discovered.pkce_s256,
            )
            return discovered
        error_class = OAuthInternalAddressError if internal else OAuthDiscoveryError
        raise error_class(_bounded(f"{'; '.join(errors)} — {_MANUAL_HINT}"))


def _from_metadata(
    prm_url: str, issuer: str, prm: dict[str, Any], meta: dict[str, Any]
) -> DiscoveredOAuth:
    endpoints: dict[str, str] = {}
    for key in ("authorization_endpoint", "token_endpoint"):
        value = meta.get(key)
        if not isinstance(value, str) or not value:
            raise OAuthDiscoveryError(
                f"authorization server {issuer} publishes no {key.replace('_', ' ')}"
            )
        endpoints[key] = check_url(value, f"the {key.replace('_', ' ')}")
    registration = meta.get("registration_endpoint")
    if isinstance(registration, str) and registration:
        check_url(registration, "the registration endpoint")
    else:
        registration = None
    # The resource's own scopes first (what THIS server uses), else the
    # authorization server's (which may cover every resource it protects).
    scopes = _str_list(prm.get("scopes_supported")) or _str_list(meta.get("scopes_supported"))
    methods = _str_list(meta.get("code_challenge_methods_supported")) or []
    return DiscoveredOAuth(
        resource_metadata_url=prm_url,
        resource=str(prm["resource"]),
        issuer=issuer,
        authorization_endpoint=endpoints["authorization_endpoint"],
        token_endpoint=endpoints["token_endpoint"],
        registration_endpoint=registration,
        scopes_supported=scopes or None,
        pkce_s256=PKCE_METHOD_S256 in methods,
        token_endpoint_auth_methods=_str_list(meta.get("token_endpoint_auth_methods_supported")),
    )


def choose_confidential_auth_method(offered: list[str] | None) -> str | None:
    """The secret-based method to use with *offered* (``token_endpoint_auth_methods_supported``).

    ``client_secret_post``, then ``client_secret_basic`` — RFC 8414's default
    when the list is absent. None when neither is offered.
    """
    if offered is None:
        return McpOauthClientAuthMethod.CLIENT_SECRET_BASIC
    for method in (
        McpOauthClientAuthMethod.CLIENT_SECRET_POST,
        McpOauthClientAuthMethod.CLIENT_SECRET_BASIC,
    ):
        if method in offered:
            return method
    return None


def allows_public_client(discovered: DiscoveredOAuth) -> bool:
    """A public client (``none``) needs PKCE S256 AND ``none`` offered."""
    offered = discovered.token_endpoint_auth_methods or []
    return discovered.pkce_s256 and McpOauthClientAuthMethod.NONE in offered


def choose_registration_auth_method(discovered: DiscoveredOAuth) -> str:
    """The ``token_endpoint_auth_method`` CollHive asks to be registered with.

    A confidential client when the server allows one (``client_secret_post``,
    then ``client_secret_basic`` — RFC 8414's default when the list is
    absent); a public client (``none``) only when nothing else is offered
    AND the server does PKCE S256 — never a public client without PKCE.
    """
    confidential = choose_confidential_auth_method(discovered.token_endpoint_auth_methods)
    if confidential is not None:
        return confidential
    if allows_public_client(discovered):
        return McpOauthClientAuthMethod.NONE
    raise OAuthDiscoveryError(
        f"authorization server {discovered.issuer} offers no token endpoint authentication "
        "CollHive supports — enter a Client ID and secret"
    )


async def register_client(
    registration_endpoint: str,
    *,
    redirect_uri: str,
    auth_method: str,
    trusted_host: str | None = None,
) -> RegisteredClient:
    """Register CollHive as an OAuth client (RFC 7591) for one MCP server.

    *trusted_host* is the admin-entered server URL's host (see the SSRF rule
    in the module docstring). The response is never logged — it may carry
    the client secret.
    """
    check_url(registration_endpoint, "the registration endpoint")
    async with httpx.AsyncClient(
        timeout=OAUTH_DISCOVERY_TIMEOUT_SECONDS, follow_redirects=False
    ) as client:
        fetched = await _send(
            client,
            "POST",
            registration_endpoint,
            what="the registration endpoint",
            json_body={
                "client_name": OAUTH_DCR_CLIENT_NAME,
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": auth_method,
            },
            headers={"Accept": "application/json"},
            trusted_host=trusted_host,
        )
    if fetched.status_code not in (200, 201):
        raise OAuthDiscoveryError(
            _bounded(
                f"the registration endpoint {registration_endpoint} refused to register "
                f"CollHive (HTTP {fetched.status_code}{_registration_error(fetched)}) — enter "
                "a Client ID and secret"
            )
        )
    data = _json_object(fetched, "the registration response")
    client_id = data.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthDiscoveryError(
            f"the registration endpoint {registration_endpoint} returned no client_id"
        )
    granted = data.get("token_endpoint_auth_method")
    method = granted if granted in set(McpOauthClientAuthMethod) else auth_method
    secret = data.get("client_secret")
    secret = secret if isinstance(secret, str) and secret else None
    if method != McpOauthClientAuthMethod.NONE and secret is None:
        raise OAuthDiscoveryError(
            f"the registration endpoint {registration_endpoint} registered a confidential "
            "client but returned no client secret — enter a Client ID and secret"
        )
    if method == McpOauthClientAuthMethod.NONE:
        secret = None
    return RegisteredClient(
        client_id=client_id, client_secret=secret, token_endpoint_auth_method=method
    )


def _registration_error(fetched: _Fetched) -> str:
    """RFC 7591 §3.2.2's ``error``/``error_description`` — never secret, truncated."""
    try:
        data = json.loads(fetched.body)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    parts = [str(data[k])[:200] for k in ("error", "error_description") if data.get(k)]
    return f": {' — '.join(parts)}" if parts else ""
