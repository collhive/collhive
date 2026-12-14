"""Downloading from a definition source.

A source is an admin-configured base URL serving ``index.json`` and the definition files
(decisions 2026-11-03). The backend fetches it **directly**, only when an admin asks, with these
guards - all enforced here, nothing else in the product fetches a source:

- **https only**; ``http`` is allowed in the development environments only
  (``SANDBOX_RUNNER_DEV_ENVIRONMENTS``: unset, ``development``, ``dev``, ``test`` - anything else,
  a typo or staging included, counts as production and fails closed). No userinfo, query or
  fragment in the base URL.
- **No redirect to another origin** (scheme, host and port): refused, and the token is never sent
  there. A same-origin redirect is followed at most ``DEFINITION_SOURCE_MAX_REDIRECTS`` times, and
  every hop is resolved and vetted again.
- **The address guard.** The host is resolved once per hop and any address that is loopback,
  link-local (cloud metadata included), unspecified, multicast, reserved or inside
  ``DEFINITION_SOURCE_DENIED_NETWORKS`` (the metadata addresses that are not link-local and
  CollHive's own networks the backend can know) refuses the request. **Private (RFC 1918) addresses
  are allowed**: a company's internal mirror lives on one, and only an admin can add a source.
  The request is then sent to the vetted address (the URL's host replaced by it, with ``Host`` and
  TLS SNI kept as the name so the certificate is still verified against the name), so a DNS answer
  that changes between check and connect (rebinding) is never used.
- **Bounded**: a connect and a read timeout, a deadline for the whole request, and a byte cap
  enforced while streaming (a declared ``Content-Length`` over it is refused unread).
- **The token** is sent as ``Authorization: Bearer`` to the base URL's own origin only. A failure
  is a ``SourceFetchError`` whose message is one short sentence written for the admin: never a
  traceback, never the token, never a response body.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from backend.constants import (
    DEFINITION_SOURCE_CONNECT_TIMEOUT_SECONDS,
    DEFINITION_SOURCE_DENIED_NETWORKS,
    DEFINITION_SOURCE_ERROR_MAX_CHARS,
    DEFINITION_SOURCE_MAX_REDIRECTS,
    DEFINITION_SOURCE_READ_TIMEOUT_SECONDS,
    DEFINITION_SOURCE_TOTAL_TIMEOUT_SECONDS,
    DEFINITION_SOURCE_URL_MAX_LENGTH,
    ENV_ENVIRONMENT,
    SANDBOX_RUNNER_DEV_ENVIRONMENTS,
    env_str,
)

_DENIED = tuple(ipaddress.ip_network(n) for n in DEFINITION_SOURCE_DENIED_NETWORKS)
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~+@=-]+$")


@dataclass
class SourceFetchError(Exception):
    """A fetch that failed. ``code`` is a closed set the UI may map on; ``message`` is one short
    sentence for the admin (no token, no response body, no traceback)."""

    code: str
    message: str

    def __str__(self) -> str:
        return self.message


def _bounded(message: str) -> str:
    if len(message) <= DEFINITION_SOURCE_ERROR_MAX_CHARS:
        return message
    return message[: DEFINITION_SOURCE_ERROR_MAX_CHARS - 1] + "…"


def _fail(code: str, message: str) -> SourceFetchError:
    return SourceFetchError(code, _bounded(message))


def is_dev_environment() -> bool:
    return env_str(ENV_ENVIRONMENT, "").lower() in SANDBOX_RUNNER_DEV_ENVIRONMENTS


# --- the URL -------------------------------------------------------------------------------


def check_base_url(url: str) -> str:
    """The normalised base URL (no trailing slash), or a ``SourceFetchError``: ``url_invalid``
    for anything that is not an absolute http(s) URL without userinfo, query or fragment,
    ``url_scheme`` for ``http`` outside the development environments."""
    text = (url or "").strip()
    if not text or len(text) > DEFINITION_SOURCE_URL_MAX_LENGTH:
        raise _fail("url_invalid", "Enter the source's address, for example https://host/path.")
    try:
        parts = urlsplit(text)
        port = parts.port  # raises on a malformed or out-of-range port
    except ValueError as exc:
        raise _fail("url_invalid", "That is not a valid web address.") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise _fail("url_invalid", "A source address is an absolute https:// URL.")
    if parts.username is not None or parts.password is not None:
        raise _fail("url_invalid", "A source address cannot carry a user name or password.")
    if parts.query or parts.fragment:
        raise _fail("url_invalid", "A source address cannot have a query or a fragment.")
    if port == 0:
        raise _fail("url_invalid", "That is not a valid web address.")
    if parts.scheme == "http" and not is_dev_environment():
        raise _fail("url_scheme", "A source must be served over https://.")
    return text.rstrip("/")


def _origin(url: str) -> tuple[str, str, int]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise _fail(
            "redirect_invalid", "The source redirected to an address that is not valid."
        ) from exc
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, (parts.hostname or "").lower(), port or default


def _join(base_url: str, relative: str) -> str:
    """*relative* under *base_url*, which must stay under it: a plain relative path of safe
    segments (no ``..``, no empty segment, no scheme, no absolute path)."""
    segments = relative.split("/")
    if not relative or not all(_SEGMENT_RE.fullmatch(s) and s not in (".", "..") for s in segments):
        raise _fail("path_invalid", "The catalogue names a file path that is not allowed.")
    return f"{base_url.rstrip('/')}/{relative}"


def audit_url(url: str) -> str:
    """*url* as an audit row records it: scheme, host, port and path - no userinfo, no query, no
    fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return ""
    return f"{parts.scheme}://{netloc}{parts.path}"


# --- the address guard -----------------------------------------------------------------------


def is_refused_address(address: str) -> bool:
    """Loopback, link-local (metadata included), unspecified, multicast, reserved, or inside a
    denied network. A private address is **not** refused."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local and not ip.is_private)
    ):
        return True
    return any(ip.version == net.version and ip in net for net in _DENIED)


async def _resolve(host: str, port: int) -> list[str]:
    """The host's addresses (the seam tests replace)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def _vetted_address(url: str) -> str:
    """Resolve *url*'s host once and return the address to connect to, or raise
    ``blocked_address`` when any address it resolves to is refused."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await _resolve(host, port)
        except (OSError, UnicodeError) as exc:
            raise _fail("unresolvable", f"Could not look up the host {host}.") from exc
    if not addresses:
        raise _fail("unresolvable", f"Could not look up the host {host}.")
    for address in addresses:
        if is_refused_address(address):
            raise _fail(
                "blocked_address",
                f"The host {host} resolves to an address CollHive does not connect to "
                "(loopback, link-local, metadata or one of CollHive's own networks).",
            )
    return addresses[0]


# --- the request -----------------------------------------------------------------------------


def _default_transport() -> httpx.AsyncBaseTransport | None:
    return None  # httpx's own


#: The transport factory (the seam tests replace); None means httpx's real transport.
_transport_factory: Callable[[], httpx.AsyncBaseTransport | None] = _default_transport


def _host_header(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parts.port}" if parts.port else host


async def fetch_bytes(base_url: str, token: str | None, relative: str, max_bytes: int) -> bytes:
    """GET *relative* under *base_url* and return the body, at most *max_bytes*.

    Raises ``SourceFetchError`` (``path_invalid``, ``blocked_address``, ``unresolvable``,
    ``redirect_cross_origin``, ``too_many_redirects``, ``unauthorized``, ``not_found``,
    ``http_status``, ``too_large``, ``timeout``, ``unreachable``)."""
    base = check_base_url(base_url)
    url = _join(base, relative)
    try:
        async with asyncio.timeout(DEFINITION_SOURCE_TOTAL_TIMEOUT_SECONDS):
            return await _get(base, token, url, max_bytes)
    except TimeoutError as exc:
        raise _fail("timeout", "The source did not answer in time.") from exc
    except SourceFetchError:
        raise
    except (ValueError, httpx.InvalidURL) as exc:
        # A malformed address (a redirect's Location, a port out of range): never a traceback.
        raise _fail(
            "redirect_invalid", "The source redirected to an address that is not valid."
        ) from exc
    except httpx.HTTPError as exc:
        # The class name only: an exception's text can carry a URL or a header.
        raise _fail("unreachable", f"Could not reach the source ({type(exc).__name__}).") from exc


async def _get(base: str, token: str | None, url: str, max_bytes: int) -> bytes:
    origin = _origin(base)
    current = url
    for _ in range(DEFINITION_SOURCE_MAX_REDIRECTS + 1):
        if _origin(current) != origin:
            raise _fail(
                "redirect_cross_origin",
                "The source redirected to another address; redirects to another origin "
                "are not followed.",
            )
        address = await _vetted_address(current)
        # identity: a compressed body would be decompressed before the byte cap could count it.
        headers = {
            "Host": _host_header(current),
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        if token:
            # Only ever the source's own origin: every hop was just checked against it.
            headers["Authorization"] = f"Bearer {token}"
        target = str(httpx.URL(current).copy_with(host=address))
        async with AsyncExitStack() as stack:
            # A connection of its own per hop: the pool keys on the URL's host (the IP here).
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=_transport_factory(),
                    timeout=httpx.Timeout(
                        DEFINITION_SOURCE_READ_TIMEOUT_SECONDS,
                        connect=DEFINITION_SOURCE_CONNECT_TIMEOUT_SECONDS,
                    ),
                    follow_redirects=False,
                    trust_env=False,
                )
            )
            resp = await stack.enter_async_context(
                client.stream(
                    "GET",
                    target,
                    headers=headers,
                    extensions={"sni_hostname": urlsplit(current).hostname or ""},
                )
            )
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                current = urljoin(current, location)
                continue
            if resp.status_code in (401, 403):
                raise _fail(
                    "unauthorized",
                    "The source refused the request; check the token it needs.",
                )
            if resp.status_code == 404:
                raise _fail("not_found", "The source has no such file.")
            if resp.status_code != 200:
                raise _fail("http_status", f"The source answered {resp.status_code}.")
            encoding = resp.headers.get("content-encoding", "identity").strip().lower()
            if encoding not in ("", "identity"):
                raise _fail("encoding_unsupported", "The source sent a compressed file; refused.")
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise _fail("too_large", f"A file is larger than {max_bytes // 1024} KiB.")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise _fail("too_large", f"A file is larger than {max_bytes // 1024} KiB.")
                chunks.append(chunk)
            return b"".join(chunks)
    raise _fail("too_many_redirects", "The source redirected too many times.")
