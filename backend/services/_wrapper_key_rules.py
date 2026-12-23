"""The one set of rules for an API wrapper's key authentication.

Shared by ``backend.services.api_wrappers`` (the wrapper API) and
``backend.services.mcp_servers`` (the generic server PATCH, which the Studio Assistant's
``update_mcp_server`` also reaches), so the same rules hold on both paths: what a save
must satisfy, how a typed key is cleaned, and what changing the auth type or scope does to
the keys already stored. Raises ``ValidationError`` (422, ``{code, field, message}``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select

from backend.api_wrappers.credential_place import (
    NO_CREDENTIAL_PLACE_CODE,
    NO_CREDENTIAL_PLACE_FIELD,
    credential_place_problem,
)
from backend.db.constants import McpAuthType, McpCredentialScope, WrapperTransport
from backend.db.models.credentials import OauthToken
from backend.services.credential_crypto import encrypt_value
from backend.services.errors import ValidationError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

PER_USER_KEY_REFUSED = "a per-employee key has no shared key; each employee enters their own"
KEY_NEEDS_KEY_AUTH = "an API key is only used with API key authentication"
KEY_INVALID_CHARACTERS = (
    "the key contains a control character (a line break, tab or similar); paste the key alone"
)


def refuse(message: str, *, field: str, code: str) -> ValidationError:
    """A 422 whose body names what is wrong: ``{code, field, message}``."""
    return ValidationError(
        message, status_code=422, detail={"code": code, "field": field, "message": message}
    )


def clean_credential(value: str, *, field: str) -> str:
    """A typed key without its surrounding whitespace; refused when it holds a control character.

    A key with a line break would be refused by the HTTP library with an error that quotes
    it, and could not be sent as a header or an environment variable value anyway.
    """
    cleaned = value.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise refuse(KEY_INVALID_CHARACTERS, field=field, code="credential_invalid_characters")
    return cleaned


def check_key_settings(
    *,
    auth_type: str | None,
    credential_scope: str,
    transport: str,
    token_injection: dict[str, Any] | None,
    cli_extra_env: dict[str, str] | None,
    static_api_key: str | None,
) -> tuple[str, str | None]:
    """Validate the wrapper's key settings as they WILL be saved.

    Returns ``(scope to store, cleaned typed key or None)``. Refused (422, nothing written):
    key auth whose token template has no place for a credential; a shared key sent with
    per-employee scope; a key sent with any other auth type; a key with a control
    character; a ``cli_extra_env`` entry named like the token variable (the credential
    would be overridden). Any other auth type stores the column default scope.
    """
    key = clean_credential(static_api_key, field="static_api_key") if static_api_key else None
    if transport == WrapperTransport.CLI_SUBPROCESS and auth_type in (
        McpAuthType.OAUTH,
        McpAuthType.STATIC_API_KEY,
    ):
        tok = token_injection or {}
        name = tok.get("name") if tok.get("type") == "env_var" else None
        if name and name in (cli_extra_env or {}):
            raise refuse(
                f"cli_extra_env has an entry named {name!r}, the variable the credential is "
                "passed in; remove it or rename the token variable",
                field="cli_extra_env",
                code="wrapper_env_conflict",
            )
    if auth_type != McpAuthType.STATIC_API_KEY:
        if key:
            raise refuse(KEY_NEEDS_KEY_AUTH, field="static_api_key", code="wrapper_key_unused")
        return McpCredentialScope.SHARED, None
    problem = credential_place_problem(transport, token_injection)
    if problem is not None:
        raise refuse(problem, field=NO_CREDENTIAL_PLACE_FIELD, code=NO_CREDENTIAL_PLACE_CODE)
    if key and credential_scope == McpCredentialScope.PER_USER:
        raise refuse(PER_USER_KEY_REFUSED, field="static_api_key", code="wrapper_key_per_user")
    return credential_scope, key


async def write_key(db: AsyncSession, server: McpServer, static_api_key: str | None) -> None:
    """Store a typed shared key encrypted; a per-employee wrapper holds no shared key."""
    if server.auth_type != McpAuthType.STATIC_API_KEY or (
        server.credential_scope == McpCredentialScope.PER_USER
    ):
        server.static_api_key = None
    elif static_api_key:
        server.static_api_key = await encrypt_value(db, static_api_key)


async def drop_stale_credentials(
    db: AsyncSession,
    server: McpServer,
    *,
    old_auth_type: str | None,
    old_scope: str,
) -> int:
    """After the new auth type and scope are set on *server*: clear what no longer applies.

    A per-employee wrapper's shared key (and any key once the auth type is not a key) is
    cleared, and when the auth type or scope changed
    the employees' stored credentials are deleted (an OAuth token is never read as a key,
    nor a key as a token). Returns how many employee credentials were deleted.
    """
    if (
        server.credential_scope == McpCredentialScope.PER_USER
        or server.auth_type != McpAuthType.STATIC_API_KEY
    ):
        server.static_api_key = None
    if server.auth_type == old_auth_type and server.credential_scope == old_scope:
        return 0
    count = (
        await db.scalar(
            select(func.count())
            .select_from(OauthToken)
            .where(OauthToken.mcp_server_id == server.id)
        )
        or 0
    )
    await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == server.id))
    return int(count)
