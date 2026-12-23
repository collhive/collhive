"""Where a wrapper's API key goes, and whether its token template has a place for one.

A wrapper's own token template decides where a credential is sent: a templated
header for HTTP, an environment variable for a command. ``mcp_servers.credential_header``
and ``credential_scheme`` are never used for a wrapper, so one header never has two
sources. This module is the single check both the save path (refuse a key wrapper whose
template has no place for it) and the dispatch path (never go out without the key it
has) share.
"""

from __future__ import annotations

from typing import Any

from backend.db.constants import WrapperTransport

#: Machine-readable code of the 422 a save is refused with.
NO_CREDENTIAL_PLACE_CODE = "wrapper_key_no_place"
#: The field the refusal points at in the wrapper form.
NO_CREDENTIAL_PLACE_FIELD = "token_injection"
#: The placeholder an HTTP header template puts the key at.
TOKEN_PLACEHOLDER = "{token}"
#: The header template used when none is given (the same default the transport applies).
DEFAULT_HEADER_TEMPLATE = "Bearer {token}"


def credential_place_problem(transport: str, token_injection: dict[str, Any] | None) -> str | None:
    """Why *token_injection* has no place for a credential on *transport*, or ``None``.

    HTTP needs ``{"type": "header", "name": <header>}`` and a value template that
    contains ``{token}`` (absent = ``Bearer {token}``); a command needs
    ``{"type": "env_var", "name": <variable>}``.
    """
    tok = token_injection or {}
    name = tok.get("name")
    has_name = isinstance(name, str) and bool(name.strip())
    if transport == WrapperTransport.HTTP:
        if tok.get("type") != "header" or not has_name:
            return (
                "API key authentication needs a header to carry the key: set the token "
                "injection header name (and a value template such as 'Bearer {token}')."
            )
        template = tok.get("value_template", DEFAULT_HEADER_TEMPLATE)
        if not isinstance(template, str) or TOKEN_PLACEHOLDER not in template:
            return (
                "The header value template has no {token} placeholder, so the key would "
                "never be sent. Use a template such as 'Bearer {token}' or '{token}'."
            )
        return None
    if tok.get("type") != "env_var" or not has_name:
        return (
            "API key authentication needs an environment variable to carry the key: set "
            "the token env var name."
        )
    return None
