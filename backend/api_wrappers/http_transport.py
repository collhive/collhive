"""HTTP transport for API wrapper dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from backend.api_wrappers.credential_place import DEFAULT_HEADER_TEMPLATE, TOKEN_PLACEHOLDER
from backend.api_wrappers.operations import HttpOperation
from backend.api_wrappers.redaction import scrub_secret

if TYPE_CHECKING:
    from backend.db.models.api_wrappers import ApiWrapper


class WrapperDispatchError(Exception):
    """Raised when an API wrapper dispatch fails."""


def _norm_key(s: str) -> str:
    """Normalise a parameter name for fuzzy matching.

    Strips case and separator characters so that, for example,
    ``calendar_id``, ``calendarId``, and ``CALENDAR-ID`` all map to
    the same canonical form (``calendarid``).  Used to tolerate the
    common case where an LLM emits snake_case keys for camelCase params.
    """
    return s.lower().replace("_", "").replace("-", "")


async def dispatch_http(
    wrapper: ApiWrapper,
    operation: HttpOperation,
    arguments: dict[str, Any],
    access_token: str | None,
) -> Any:
    """Execute an HTTP wrapper operation.

    Substitutes path params, builds query/body dicts, injects the auth token,
    makes the request, and returns the parsed response.
    Raises WrapperDispatchError on HTTP errors.
    """
    base_url = wrapper.base_config.get("base_url", "").rstrip("/")
    path = operation.path
    headers: dict[str, str] = {}
    query: dict[str, Any] = {}
    body: dict[str, Any] = {}

    # Build a normalised index once so the per-param lookup is O(1).
    # If two caller-supplied keys normalise to the same string (e.g.
    # "calendarId" and "calendar_id" both present), the first one wins
    # so we never silently overwrite an already-resolved entry.
    norm_args: dict[str, Any] = {}
    for k, v in arguments.items():
        nk = _norm_key(k)
        if nk not in norm_args:
            norm_args[nk] = v

    for param in operation.parameters:
        value = arguments.get(param.name)
        if value is None:
            value = norm_args.get(_norm_key(param.name))
        if value is None:
            continue
        if param.param_in == "path":
            path = path.replace(f"{{{param.name}}}", str(value))
        elif param.param_in == "query":
            query[param.name] = value
        elif param.param_in == "header":
            headers[param.name] = str(value)
        elif param.param_in == "body":
            body[param.name] = value

    tok = wrapper.token_injection or {}
    if access_token and tok.get("type") == "header":
        template = tok.get("value_template", DEFAULT_HEADER_TEMPLATE)
        # Not str.format: a template (or a key) holding other braces must not raise.
        headers[tok["name"]] = template.replace(TOKEN_PLACEHOLDER, access_token)

    url = f"{base_url}{path}"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(
                operation.method,
                url,
                params=query or None,
                json=body if body else None,
                headers=headers,
            )
    except Exception as exc:
        raise WrapperDispatchError(
            f"HTTP request failed: {scrub_secret(str(exc), access_token)}"
        ) from exc

    if resp.status_code >= 400:
        # Scrubbed BEFORE truncating: a cut through the middle of an echoed key would
        # leave a fragment the scrub no longer recognises.
        excerpt = scrub_secret(resp.text, access_token)[:300]
        raise WrapperDispatchError(f"HTTP {resp.status_code} from {url}: {excerpt}")

    if not resp.text:
        return {}
    try:
        return resp.json()
    except Exception:
        return {"output": resp.text}
