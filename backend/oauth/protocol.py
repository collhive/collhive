"""Pure OAuth 2.0 protocol helpers shared by the consent flow and token refresh.

No I/O, no database. Two concerns, each with one owner here so the code
exchange (``backend/oauth/consent.py``) and the refresh
(``backend/identity/tokens.py``) cannot drift apart:

- **PKCE (RFC 7636, S256 only).** ``new_code_verifier`` /
  ``code_challenge_s256``. ``plain`` is never used: a server that advertises
  only ``plain`` is treated as not PKCE-capable.
- **Client authentication at the token endpoint** (``token_client_auth``):
  ``client_secret_post`` (the only behaviour), ``client_secret_basic``
  (RFC 6749 §2.3.1) and ``none`` (a public client — client id only; used
  only together with PKCE).
- **The token request and its reply**: ``post_token_request``
  sends every token-endpoint POST with ``Accept: application/json`` and
  reads the reply through ``parse_token_response`` — JSON, or the
  ``application/x-www-form-urlencoded`` body GitHub (and some legacy IdPs)
  answer with, an ``error`` field a failure even on HTTP 200. It does no I/O
  of its own: the caller passes the ``httpx.AsyncClient``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, quote_plus

from backend.constants import (
    OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS,
    OAUTH_TOKEN_MAX_RESPONSE_BYTES,
    PKCE_CODE_VERIFIER_BYTES,
)
from backend.db.constants import McpOauthClientAuthMethod

if TYPE_CHECKING:
    import httpx

PKCE_METHOD_S256 = "S256"


def new_code_verifier() -> str:
    """A fresh high-entropy ``code_verifier`` (RFC 7636 §4.1): base64url, no padding."""
    return (
        base64.urlsafe_b64encode(secrets.token_bytes(PKCE_CODE_VERIFIER_BYTES))
        .rstrip(b"=")
        .decode()
    )


def code_challenge_s256(verifier: str) -> str:
    """``BASE64URL(SHA256(ASCII(code_verifier)))`` without padding (RFC 7636 §4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def token_client_auth(
    method: str | None, client_id: str | None, client_secret: str | None
) -> tuple[dict[str, str], dict[str, str]]:
    """The form fields and headers that authenticate CollHive at a token endpoint.

    Returns ``(form_fields, headers)`` to merge into the token request.
    *method* ``None`` means the column default, ``client_secret_post``.
    Never raises and never logs: whether a missing secret is an error is the
    caller's decision (the code exchange refuses it up front; a refresh sends
    what is stored, exactly as, and lets the IdP answer).
    """
    resolved = method or McpOauthClientAuthMethod.CLIENT_SECRET_POST
    if resolved == McpOauthClientAuthMethod.NONE:
        return {"client_id": client_id or ""}, {}
    if resolved == McpOauthClientAuthMethod.CLIENT_SECRET_BASIC:
        # RFC 6749 §2.3.1: each part is application/x-www-form-urlencoded
        # (a space is "+") before joining.
        pair = f"{quote_plus(client_id or '')}:{quote_plus(client_secret or '')}"
        encoded = base64.b64encode(pair.encode()).decode()
        return {}, {"Authorization": f"Basic {encoded}"}
    return {"client_id": client_id or "", "client_secret": client_secret or ""}, {}


def needs_client_secret(method: str | None) -> bool:
    """Whether *method* authenticates with a client secret (everything but ``none``)."""
    return (method or McpOauthClientAuthMethod.CLIENT_SECRET_POST) != McpOauthClientAuthMethod.NONE


# ---------------------------------------------------------------------------
# The token request and its reply
# ---------------------------------------------------------------------------

# Sent on every token-endpoint POST. RFC 6749 §5.1 says the reply is JSON,
# but GitHub answers application/x-www-form-urlencoded unless asked for JSON.
TOKEN_REQUEST_HEADERS: dict[str, str] = {"Accept": "application/json"}

# Bound what an IdP's error fields can put on the callback page or in a log.
_MAX_ERROR_CODE_CHARS = 64
_MAX_ERROR_DESCRIPTION_CHARS = 300

_FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"

TokenErrorKind = Literal["idp_error", "http_status", "unreadable", "missing_access_token"]


class OAuthTokenResponseError(Exception):
    """A token-endpoint reply that yields no token.

    ``kind``:
      - ``idp_error`` — the reply carries an ``error`` field (on any HTTP
        status, 200 included: GitHub answers ``bad_verification_code`` with
        a 200); ``error`` / ``error_description`` hold it, bounded;
      - ``http_status`` — HTTP 4xx/5xx with no readable ``error`` field;
      - ``unreadable`` — neither JSON nor form-encoded (or not an object);
      - ``missing_access_token`` — a readable success with no access token.

    The message is safe to log and show: it never contains the reply body,
    which may hold tokens.
    """

    def __init__(
        self,
        kind: TokenErrorKind,
        status_code: int,
        *,
        error: str | None = None,
        error_description: str | None = None,
    ) -> None:
        self.kind = kind
        self.status_code = status_code
        self.error = error
        self.error_description = error_description
        detail = f" ({error})" if error else ""
        super().__init__(f"token endpoint reply refused: {kind}, HTTP {status_code}{detail}")


@dataclass(frozen=True)
class TokenResponse:
    """The fields CollHive reads from a successful token reply."""

    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scope: str | None


def _bounded_str(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _expires_in(value: Any) -> int | None:
    """Seconds, or None: numeric only, <= 0 ignored, absurd values capped."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, float) and value.is_integer():
        seconds = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        seconds = int(value.strip())
    else:
        return None
    if seconds <= 0:
        return None
    return min(seconds, OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS)


def split_scope(scope: str | None) -> list[str]:
    """A granted ``scope`` as a list: RFC 6749 separates with spaces, GitHub
    with commas (``repo,gist``) — split on both, empties dropped."""
    return [part for part in re.split(r"[\s,]+", scope or "") if part]


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _decode_body(content_type: str, body: bytes) -> dict[str, Any] | None:
    """The reply as a dict, or None when it is neither JSON nor form-encoded."""
    media_type = content_type.split(";", 1)[0].strip().lower()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = text.strip()
    if media_type == "application/json" or media_type.endswith("+json") or stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    # Form-encoded when it says so — or when it names no type (or plain text)
    # and parses strictly as a form. Anything else (HTML, say) is unreadable.
    if media_type not in (_FORM_CONTENT_TYPE, "", "text/plain"):
        return None
    try:
        pairs = parse_qs(stripped, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    return {key: values[0] for key, values in pairs.items()} or None


def parse_token_response(status_code: int, content_type: str, body: bytes) -> TokenResponse:
    """Read a token-endpoint reply (RFC 6749 §5.1 / §5.2), tolerantly.

    JSON when the content type or the body is JSON; otherwise
    ``application/x-www-form-urlencoded`` (single values). An ``error``
    field is a failure on ANY status, 200 included; 4xx/5xx is a failure
    whatever the body. ``expires_in`` is coerced to an int when numeric
    (a form value is always a string), else dropped; one <= 0 is dropped and
    one above ``OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS`` capped.

    Raises ``OAuthTokenResponseError``; never includes the body in it.
    """
    data = _decode_body(content_type, body)
    if data is not None and data.get("error"):
        raise OAuthTokenResponseError(
            "idp_error",
            status_code,
            error=_bounded_str(data.get("error"), _MAX_ERROR_CODE_CHARS),
            error_description=_bounded_str(
                data.get("error_description"), _MAX_ERROR_DESCRIPTION_CHARS
            ),
        )
    if status_code >= 400:
        raise OAuthTokenResponseError("http_status", status_code)
    if data is None:
        raise OAuthTokenResponseError("unreadable", status_code)
    access_token = _optional_str(data.get("access_token"))
    if access_token is None:
        raise OAuthTokenResponseError("missing_access_token", status_code)
    return TokenResponse(
        access_token=access_token,
        refresh_token=_optional_str(data.get("refresh_token")),
        expires_in=_expires_in(data.get("expires_in")),
        scope=_optional_str(data.get("scope")),
    )


async def post_token_request(
    http: httpx.AsyncClient,
    url: str,
    form: dict[str, str],
    auth_headers: dict[str, str],
) -> TokenResponse:
    """POST *form* to the token endpoint *url* and read the reply.

    The one way CollHive calls a token endpoint (the code exchange and the
    refresh): ``Accept: application/json`` always, merged with the
    client-auth headers from ``token_client_auth``; the reply is streamed and
    read up to ``OAUTH_TOKEN_MAX_RESPONSE_BYTES`` (larger is refused —
    ``unreadable``, or ``http_status`` on a 4xx/5xx). Network errors
    (``httpx.HTTPError``) propagate untouched — the caller decides whether
    they are transient. A reply that yields no token raises
    ``OAuthTokenResponseError``. Never logs.
    """
    headers = {**TOKEN_REQUEST_HEADERS, **auth_headers}
    async with http.stream("POST", url, data=form, headers=headers) as resp:
        status_code = resp.status_code
        content_type = resp.headers.get("content-type", "")
        body = await _read_bounded(resp)
    if body is None:
        # Larger than OAUTH_TOKEN_MAX_RESPONSE_BYTES: refused, never buffered.
        raise OAuthTokenResponseError(
            "http_status" if status_code >= 400 else "unreadable", status_code
        )
    return parse_token_response(status_code, content_type, body)


async def _read_bounded(resp: httpx.Response) -> bytes | None:
    """The streamed body, or None once it exceeds OAUTH_TOKEN_MAX_RESPONSE_BYTES."""
    declared = resp.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > OAUTH_TOKEN_MAX_RESPONSE_BYTES:
        return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > OAUTH_TOKEN_MAX_RESPONSE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)
