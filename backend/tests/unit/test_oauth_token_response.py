"""The token-endpoint reply parser and request helper.

``backend.oauth.protocol.parse_token_response`` / ``post_token_request``:
JSON, the ``application/x-www-form-urlencoded`` reply GitHub sends when not
asked for JSON, an ``error`` field refused even on HTTP 200, a 4xx/5xx
refused whatever the body, and anything unreadable refused with a typed
error whose message never carries the body (it may hold tokens).
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from backend.constants import OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS, OAUTH_TOKEN_MAX_RESPONSE_BYTES
from backend.oauth.protocol import (
    TOKEN_REQUEST_HEADERS,
    OAuthTokenResponseError,
    TokenResponse,
    parse_token_response,
    post_token_request,
    split_scope,
)

JSON = "application/json"
FORM = "application/x-www-form-urlencoded; charset=utf-8"
SECRET_TOKEN = "gho_SECRETSECRETSECRET"


def _json(data: object) -> bytes:
    return json.dumps(data).encode()


def _refused(status: int, content_type: str, body: bytes) -> OAuthTokenResponseError:
    with pytest.raises(OAuthTokenResponseError) as caught:
        parse_token_response(status, content_type, body)
    return caught.value


# ---------------------------------------------------------------------------
# Success: JSON and form-encoded
# ---------------------------------------------------------------------------


def test_json_reply_is_read():
    token = parse_token_response(
        200,
        JSON,
        _json(
            {
                "access_token": "a",
                "refresh_token": "r",
                "expires_in": 3600,
                "scope": "repo user",
                "token_type": "Bearer",
            }
        ),
    )
    assert token == TokenResponse(
        access_token="a", refresh_token="r", expires_in=3600, scope="repo user"
    )


def test_json_body_without_a_json_content_type_is_read_as_json():
    token = parse_token_response(200, "text/plain", _json({"access_token": "a"}))
    assert token.access_token == "a"
    assert token.refresh_token is None
    assert token.expires_in is None


def test_github_form_reply_is_read_with_single_values_and_an_int_expiry():
    body = (
        b"access_token=ghu_abc&expires_in=28800&refresh_token=ghr_def"
        b"&refresh_token_expires_in=15897600&scope=&token_type=bearer"
    )
    token = parse_token_response(200, FORM, body)
    assert token == TokenResponse(
        access_token="ghu_abc", refresh_token="ghr_def", expires_in=28800, scope=None
    )


def test_form_reply_with_no_content_type_is_read():
    token = parse_token_response(200, "", b"access_token=a&scope=repo%2Cgist&token_type=bearer")
    assert token.access_token == "a"
    assert token.scope == "repo,gist"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (3600, 3600),
        ("3600", 3600),
        (3600.0, 3600),
        ("soon", None),
        (True, None),
        (None, None),
        # <= 0 would store an already-expired token (a
        # refresh on every tool call); absurd values overflow timedelta.
        (0, None),
        ("0", None),
        (-3600, None),
        ("-3600", None),
        (99999999999999, OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS),
        ("99999999999999", OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS),
        (1e300, OAUTH_TOKEN_MAX_EXPIRES_IN_SECONDS),
    ],
)
def test_expires_in_is_coerced_when_numeric(raw, expected):
    token = parse_token_response(200, JSON, _json({"access_token": "a", "expires_in": raw}))
    assert token.expires_in == expected


# ---------------------------------------------------------------------------
# An error field is a failure — on 200 too
# ---------------------------------------------------------------------------


def test_github_error_on_200_form_is_refused_with_code_and_description():
    body = (
        b"error=bad_verification_code&error_description=The+code+passed+is+incorrect+or+expired."
        b"&error_uri=https%3A%2F%2Fdocs.github.com"
    )
    exc = _refused(200, FORM, body)
    assert exc.kind == "idp_error"
    assert exc.status_code == 200
    assert exc.error == "bad_verification_code"
    assert exc.error_description == "The code passed is incorrect or expired."


def test_error_on_200_json_is_refused_even_with_an_access_token():
    exc = _refused(200, JSON, _json({"error": "bad_refresh_token", "access_token": SECRET_TOKEN}))
    assert exc.kind == "idp_error"
    assert exc.error == "bad_refresh_token"
    assert exc.error_description is None
    assert SECRET_TOKEN not in str(exc)


def test_error_on_400_json_is_refused_with_its_code():
    exc = _refused(400, JSON, _json({"error": "invalid_grant", "error_description": "revoked"}))
    assert (exc.kind, exc.status_code, exc.error, exc.error_description) == (
        "idp_error",
        400,
        "invalid_grant",
        "revoked",
    )


@pytest.mark.parametrize(
    ("status", "content_type", "body"),
    [
        (400, "text/html", b"<html>Bad Request</html>"),
        (401, JSON, b"not json"),
        (503, "", b""),
        (500, JSON, _json({"access_token": SECRET_TOKEN})),
    ],
)
def test_4xx_5xx_without_an_error_field_is_refused(status, content_type, body):
    exc = _refused(status, content_type, body)
    assert exc.kind == "http_status"
    assert exc.status_code == status
    assert exc.error is None
    assert SECRET_TOKEN not in str(exc)


def test_long_error_fields_are_bounded():
    exc = _refused(200, JSON, _json({"error": "x" * 500, "error_description": "y\n" * 1000}))
    assert len(exc.error) <= 64
    assert len(exc.error_description) <= 300
    assert "\n" not in exc.error_description


# ---------------------------------------------------------------------------
# Garbage: a typed error, never the body
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/html", f"<html>{SECRET_TOKEN}</html>".encode()),
        (JSON, f'{{"access_token": "{SECRET_TOKEN}"'.encode()),  # truncated JSON
        (JSON, _json([SECRET_TOKEN])),  # not an object
        ("", f"<<{SECRET_TOKEN}>>".encode()),  # neither JSON nor a strict form
        (FORM, b"\xff\xfe" + SECRET_TOKEN.encode()),  # not UTF-8
        (FORM, b""),
    ],
)
def test_unreadable_reply_is_a_typed_error_without_the_body(content_type, body):
    exc = _refused(200, content_type, body)
    assert exc.kind == "unreadable"
    assert exc.status_code == 200
    assert SECRET_TOKEN not in str(exc)
    assert SECRET_TOKEN not in repr(exc.args)


def test_readable_success_without_an_access_token_is_refused():
    exc = _refused(200, JSON, _json({"token_type": "Bearer", "refresh_token": SECRET_TOKEN}))
    assert exc.kind == "missing_access_token"
    assert SECRET_TOKEN not in str(exc)


# ---------------------------------------------------------------------------
# post_token_request: Accept: application/json, merged with client auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_token_request_sends_accept_json_and_the_client_auth_headers():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # Answers JSON only when asked — like GitHub; form otherwise.
        if request.headers.get("accept") == "application/json":
            return httpx.Response(200, json={"access_token": "a", "expires_in": 60})
        return httpx.Response(
            200, content=b"access_token=a", headers={"Content-Type": FORM.split(";")[0]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        token = await post_token_request(
            http,
            "https://idp.example.com/token",
            {"grant_type": "authorization_code", "code": "c"},
            {"Authorization": "Basic Y2xpZW50OnNlY3JldA=="},
        )

    assert token.access_token == "a"
    assert token.expires_in == 60
    request = seen[0]
    assert request.headers["accept"] == "application/json"
    assert request.headers["authorization"] == "Basic Y2xpZW50OnNlY3JldA=="
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert {k: v[0] for k, v in parse_qs(request.content.decode()).items()} == {
        "grant_type": "authorization_code",
        "code": "c",
    }
    assert TOKEN_REQUEST_HEADERS == {"Accept": "application/json"}


@pytest.mark.asyncio
async def test_post_token_request_lets_network_errors_propagate():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(httpx.ConnectError):
            await post_token_request(http, "https://idp.example.com/token", {}, {})


# ---------------------------------------------------------------------------
# Scopes split on commas too; the reply body is bounded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("repo,gist", ["repo", "gist"]),
        ("repo, gist  user", ["repo", "gist", "user"]),
        ("read write", ["read", "write"]),
        (" , ", []),
        ("", []),
        (None, []),
    ],
)
def test_split_scope_splits_on_commas_and_whitespace(scope, expected):
    assert split_scope(scope) == expected


async def _post_with(reply: httpx.Response) -> TokenResponse:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: reply)) as http:
        return await post_token_request(http, "https://idp.example.com/token", {}, {})


@pytest.mark.asyncio
async def test_a_reply_at_the_cap_is_read():
    padding = "x" * (OAUTH_TOKEN_MAX_RESPONSE_BYTES - len('{"access_token": "a", "p": ""}'))
    body = f'{{"access_token": "a", "p": "{padding}"}}'.encode()
    assert len(body) == OAUTH_TOKEN_MAX_RESPONSE_BYTES
    token = await _post_with(httpx.Response(200, content=body, headers={"Content-Type": JSON}))
    assert token.access_token == "a"


@pytest.mark.parametrize(("status", "kind"), [(200, "unreadable"), (400, "http_status")])
@pytest.mark.asyncio
async def test_an_oversized_reply_is_refused_without_the_body(status, kind):
    body = _json({"access_token": SECRET_TOKEN, "p": "x" * OAUTH_TOKEN_MAX_RESPONSE_BYTES})
    with pytest.raises(OAuthTokenResponseError) as caught:
        await _post_with(httpx.Response(status, content=body, headers={"Content-Type": JSON}))
    assert caught.value.kind == kind
    assert SECRET_TOKEN not in str(caught.value)


@pytest.mark.asyncio
async def test_an_oversized_streamed_reply_without_content_length_is_refused():
    chunk = b"a" * 8192

    async def chunks():
        for _ in range(OAUTH_TOKEN_MAX_RESPONSE_BYTES // len(chunk) + 2):
            yield chunk

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            async for part in chunks():
                yield part

    reply = httpx.Response(200, stream=_Stream(), headers={"Content-Type": FORM})
    assert "content-length" not in reply.headers
    with pytest.raises(OAuthTokenResponseError) as caught:
        await _post_with(reply)
    assert caught.value.kind == "unreadable"
