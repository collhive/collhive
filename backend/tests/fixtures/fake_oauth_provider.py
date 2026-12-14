"""A fake spec-compliant MCP server + OAuth authorization server.

The real discovery, registration, consent and refresh code runs; only its
HTTP transport is fake (``httpx.MockTransport``), installed only inside the
modules named — any other ``httpx`` client in the process is untouched (the
``fake_tools_list.py`` pattern).

    provider = FakeOAuthProvider().install(monkeypatch)
    found = await discover(provider.resource)

What it serves, by default:

- ``POST {resource}`` (the unauthenticated probe) → 401 with
  ``WWW-Authenticate: Bearer resource_metadata="{origin}/meta/prm"``
  (``advertise_header=False``: a bare ``Bearer`` challenge, so discovery
  falls back to the well-known URLs);
- the protected-resource metadata at that URL, or (fallback) at
  ``/.well-known/oauth-protected-resource{path}`` (``prm_at_root=True``: at
  the root instead), listing ``authorization_servers``;
- the authorization-server metadata at the RFC 8414 path-inserted URL for
  ``issuer`` (``oidc_only=True``: only at OIDC's appended location);
- ``POST {as}/register`` (when ``registration``) → 201 with a client; the
  issued method echoes the request unless ``registered_method`` is set;
- ``POST {as}/token`` → a token response; every form body is recorded in
  ``token_forms`` and every request's headers in ``token_headers``.

The token endpoint's reply shape, ``token_format``:

- ``"json"`` (default) — RFC 6749 §5.1, JSON whatever was asked;
- ``"form"`` — always ``application/x-www-form-urlencoded`` (a legacy IdP);
- ``"github"`` — like GitHub's: JSON only when the request sends
  ``Accept: application/json``, form-encoded otherwise; GitHub's real field
  set (``scope`` empty, ``token_type=bearer``, ``refresh_token_expires_in``).

``token_error=(error, description)`` makes it refuse instead — with HTTP
``token_error_status`` (200 by default, GitHub's way), in the same format —
for every grant, or only for ``token_error_grant`` (e.g. ``"refresh_token"``).
``token_reply_types`` records the content type of every reply it sent.

``overrides`` maps a full URL to an ``httpx.Response`` or an (async)
callable taking the request, replacing whatever the route would answer.
``requests`` records ``(method, url)`` for every request, in order. A
request pinned to a checked address (production's SSRF rule) is routed by
its ``Host`` header and also recorded in ``pinned``.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from backend.tests.fixtures.fake_tools_list import _HttpxWithFakeTransport


class FakeOAuthProvider:
    def __init__(
        self,
        *,
        resource: str = "https://mcp.example.com/mcp",
        issuer: str = "https://auth.example.com",
        advertise_header: bool = True,
        prm_at_root: bool = False,
        authorization_servers: list[str] | None = None,
        issuer_claim: str | None = None,
        oidc_only: bool = False,
        registration: bool = True,
        pkce_methods: list[str] | None = None,
        auth_methods: list[str] | None = None,
        prm_scopes: list[str] | None = None,
        as_scopes: list[str] | None = None,
        registered_method: str | None = None,
        registered_secret: str = "dcr-secret-xyz",
        access_token: str = "provider-access-tok",
        refresh_token: str = "provider-refresh-tok",
        token_format: Literal["json", "form", "github"] = "json",
        token_error: tuple[str, str] | None = None,
        token_error_status: int = 200,
        token_error_grant: str | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> None:
        self.resource = resource
        self.issuer = issuer
        self.advertise_header = advertise_header
        self.prm_at_root = prm_at_root
        self.authorization_servers = (
            authorization_servers if authorization_servers is not None else [issuer]
        )
        self.issuer_claim = issuer_claim if issuer_claim is not None else issuer
        self.oidc_only = oidc_only
        self.registration = registration
        self.pkce_methods = pkce_methods if pkce_methods is not None else ["S256"]
        self.auth_methods = (
            auth_methods if auth_methods is not None else ["client_secret_post", "none"]
        )
        self.prm_scopes = prm_scopes if prm_scopes is not None else ["files:read", "files:write"]
        self.as_scopes = as_scopes
        self.registered_method = registered_method
        self.registered_secret = registered_secret
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.token_format = token_format
        self.token_error = token_error
        self.token_error_status = token_error_status
        self.token_error_grant = token_error_grant
        self.token_reply_types: list[str] = []
        self.overrides = overrides or {}
        self.requests: list[tuple[str, str]] = []
        # (connected address, Host header, extensions) of every pinned request.
        self.pinned: list[tuple[str, str, dict]] = []
        self.registrations: list[dict] = []
        self.token_forms: list[dict] = []
        self.token_headers: list[dict] = []
        self._client_counter = 0

    # -- derived URLs -----------------------------------------------------

    @property
    def resource_origin(self) -> str:
        parts = urlsplit(self.resource)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def as_origin(self) -> str:
        parts = urlsplit(self.issuer)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def header_prm_url(self) -> str:
        return f"{self.resource_origin}/meta/prm"

    @property
    def wellknown_prm_url(self) -> str:
        path = urlsplit(self.resource).path.rstrip("/")
        if self.prm_at_root or not path:
            return f"{self.resource_origin}/.well-known/oauth-protected-resource"
        return f"{self.resource_origin}/.well-known/oauth-protected-resource{path}"

    @property
    def as_metadata_url(self) -> str:
        path = urlsplit(self.issuer).path.rstrip("/")
        if self.oidc_only:
            return f"{self.as_origin}{path}/.well-known/openid-configuration"
        return f"{self.as_origin}/.well-known/oauth-authorization-server{path}"

    @property
    def authorize_url(self) -> str:
        return f"{self.as_origin}/authorize"

    @property
    def token_url(self) -> str:
        return f"{self.as_origin}/token"

    @property
    def registration_url(self) -> str:
        return f"{self.as_origin}/register"

    # -- documents --------------------------------------------------------

    def prm_document(self) -> dict:
        return {
            "resource": self.resource,
            "authorization_servers": self.authorization_servers,
            "scopes_supported": self.prm_scopes,
        }

    def as_document(self) -> dict:
        doc: dict[str, Any] = {
            "issuer": self.issuer_claim,
            "authorization_endpoint": self.authorize_url,
            "token_endpoint": self.token_url,
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": self.pkce_methods,
            "token_endpoint_auth_methods_supported": self.auth_methods,
        }
        if self.registration:
            doc["registration_endpoint"] = self.registration_url
        if self.as_scopes is not None:
            doc["scopes_supported"] = self.as_scopes
        return doc

    # -- transport --------------------------------------------------------

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        try:
            ipaddress.ip_address(request.url.host)
            pinned = True
        except ValueError:
            pinned = False
        named = request.headers.get("host", "").split(":")[0]
        if pinned and named and named.strip("[]") != request.url.host:
            # A production-mode request pinned to a checked address (the SSRF
            # rule): route it by the name it carries in Host.
            self.pinned.append(
                (request.url.host, request.headers["host"], dict(request.extensions))
            )
            url = str(request.url.copy_with(host=request.headers["host"].split(":")[0]))
        self.requests.append((request.method, url))
        override = self.overrides.get(url)
        if override is not None:
            if isinstance(override, httpx.Response):
                return override
            result = override(request)
            if inspect.isawaitable(result):
                result = await result
            return result
        return self._route(request, url)

    def _route(self, request: httpx.Request, url: str) -> httpx.Response:
        if request.method == "POST" and url == self.resource:
            challenge = (
                f'Bearer resource_metadata="{self.header_prm_url}"'
                if self.advertise_header
                else 'Bearer realm="mcp"'
            )
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        if request.method == "GET":
            if (self.advertise_header and url == self.header_prm_url) or (
                not self.advertise_header and url == self.wellknown_prm_url
            ):
                return httpx.Response(200, json=self.prm_document())
            if url == self.as_metadata_url:
                return httpx.Response(200, json=self.as_document())
        if request.method == "POST" and url == self.registration_url and self.registration:
            body = json.loads(request.content)
            self.registrations.append(body)
            self._client_counter += 1
            method = self.registered_method or body.get("token_endpoint_auth_method")
            answer = {
                "client_id": f"dcr-client-{self._client_counter}",
                "client_name": body.get("client_name"),
                "redirect_uris": body.get("redirect_uris"),
                "token_endpoint_auth_method": method,
            }
            if method != "none":
                answer["client_secret"] = self.registered_secret
            return httpx.Response(201, json=answer)
        if request.method == "POST" and url == self.token_url:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            self.token_headers.append(dict(request.headers))
            return self._token_reply(request, form)
        return httpx.Response(404, json={"error": "not found"})

    def _token_reply(self, request: httpx.Request, form: dict) -> httpx.Response:
        if self.token_format == "github":
            answer_json = "application/json" in request.headers.get("accept", "")
            fields: dict[str, Any] = {
                "access_token": self.access_token,
                "expires_in": 28800,
                "refresh_token": self.refresh_token,
                "refresh_token_expires_in": 15897600,
                "scope": "",
                "token_type": "bearer",
            }
        else:
            answer_json = self.token_format == "json"
            fields = {
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        status = 200
        refuse = self.token_error is not None and (
            self.token_error_grant is None or form.get("grant_type") == self.token_error_grant
        )
        if refuse:
            error, description = self.token_error
            fields = {"error": error, "error_description": description}
            if self.token_format == "github":
                fields["error_uri"] = "https://docs.github.com/apps/troubleshooting"
            status = self.token_error_status
        if answer_json:
            self.token_reply_types.append("application/json")
            return httpx.Response(status, json=fields)
        content_type = "application/x-www-form-urlencoded; charset=utf-8"
        self.token_reply_types.append(content_type)
        return httpx.Response(
            status,
            content=urlencode({k: str(v) for k, v in fields.items()}).encode(),
            headers={"Content-Type": content_type},
        )

    def install(self, monkeypatch, *modules: Any) -> FakeOAuthProvider:
        """Install the fake inside discovery (always) and each of *modules*."""
        import backend.oauth.discovery as discovery_module

        fake = _HttpxWithFakeTransport(httpx.MockTransport(self._handle))
        for module in (discovery_module, *modules):
            monkeypatch.setattr(module, "httpx", fake)
        return self
