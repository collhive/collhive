"""Service layer for platform-wide credential maintenance.

The two admin credential operations — bulk OAuth-token revocation and the
pgcrypto master-key rekey — moved here (behavior-preserving) out of
``backend/api/admin/credentials.py``, which is now a thin REST adapter.

Not to be confused with ``backend/services/credential_crypto.py``, the
encrypt/decrypt helper home: this module is the *operations* on stored
credentials, and it deliberately reuses ``credential_key()`` from there as
the current-key source.

**Model-cache invalidation**: ``rekey_credentials`` re-encrypts
``llm_provider_credentials`` rows, so it calls ``clear_model_cache()`` right
after its commit (see the loud comment in ``backend/providers/registry.py``).
``rotate_oauth_tokens`` only touches ``oauth_tokens`` — never cached — so it
does not clear.
"""

from __future__ import annotations

from sqlalchemy import delete, text

from backend.constants import env_str
from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.credentials import OauthToken
from backend.providers.registry import clear_model_cache
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import credential_key
from backend.services.errors import ValidationError
from backend.telemetry.writer import write_admin_action

ENV_PGCRYPTO_KEY_NEW = "PGCRYPTO_KEY_NEW"
# NOTE: this is the ONLY place PGCRYPTO_KEY_NEW is read anywhere in the backend.
# No decryption path consults it, which is why a successful rekey leaves the
# running process unable to read what it just re-encrypted until restart -- see
# The dual-key read that fixes this belongs in
# backend/services/credential_crypto.py's decrypt helpers, not here.


async def rotate_oauth_tokens(actor: Actor) -> None:
    """Delete all OAuth tokens, forcing every user to re-authenticate at next launch."""
    async with session() as db:
        await db.execute(delete(OauthToken))
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"action": "rotate_oauth_all"},
            tables_written=["oauth_tokens"],
        )


async def rekey_credentials(actor: Actor) -> None:
    """Re-encrypt all credentials under ``PGCRYPTO_KEY_NEW``.

    Raises ``ValidationError`` (HTTP 400) unless the backend is in dual-key
    mode (``PGCRYPTO_KEY_NEW`` set and non-empty). All of the re-encrypt
    statements (OAuth tokens, provider keys, MCP server secrets, service
    secrets, definition source tokens, runner tokens, notification subscriptions and the
    VAPID key) commit atomically — a failure leaves everything under the old
    key, never half-rekeyed. Key material is never logged, audited, or
    returned.
    """
    old_key = credential_key()
    new_key = env_str(ENV_PGCRYPTO_KEY_NEW, None)
    if not new_key:
        raise ValidationError(
            "Backend is not in dual-key mode: "
            f"{ENV_PGCRYPTO_KEY_NEW} environment variable is not set",
            status_code=400,
        )

    async with session() as db:
        await db.execute(
            text(
                "UPDATE oauth_tokens SET"
                " access_token = pgp_sym_encrypt(pgp_sym_decrypt(access_token, :old), :new),"
                " refresh_token = CASE WHEN refresh_token IS NOT NULL"
                "   THEN pgp_sym_encrypt(pgp_sym_decrypt(refresh_token, :old), :new)"
                "   ELSE NULL END"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE llm_provider_credentials"
                " SET api_key = pgp_sym_encrypt(pgp_sym_decrypt(api_key, :old), :new)"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE mcp_servers SET"
                " oauth_client_secret = CASE WHEN oauth_client_secret IS NOT NULL"
                "   THEN pgp_sym_encrypt(pgp_sym_decrypt(oauth_client_secret, :old), :new)"
                "   ELSE NULL END,"
                " static_api_key = CASE WHEN static_api_key IS NOT NULL"
                "   THEN pgp_sym_encrypt(pgp_sym_decrypt(static_api_key, :old), :new)"
                "   ELSE NULL END"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE service_secrets"
                " SET value = pgp_sym_encrypt(pgp_sym_decrypt(value, :old), :new)"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE definition_sources SET"
                " token = pgp_sym_encrypt(pgp_sym_decrypt(token, :old), :new)"
                " WHERE token IS NOT NULL"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE sandbox_runners SET"
                " token = pgp_sym_encrypt(pgp_sym_decrypt(token, :old), :new)"
                " WHERE token IS NOT NULL"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE push_subscriptions SET"
                " endpoint = pgp_sym_encrypt(pgp_sym_decrypt(endpoint, :old), :new),"
                " p256dh = pgp_sym_encrypt(pgp_sym_decrypt(p256dh, :old), :new),"
                " auth = pgp_sym_encrypt(pgp_sym_decrypt(auth, :old), :new)"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.execute(
            text(
                "UPDATE push_vapid_keys"
                " SET private_key = pgp_sym_encrypt(pgp_sym_decrypt(private_key, :old), :new)"
            ),
            {"old": old_key, "new": new_key},
        )
        await db.commit()
        clear_model_cache()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"action": "rekey"},
            tables_written=[
                "oauth_tokens",
                "llm_provider_credentials",
                "mcp_servers",
                "service_secrets",
                "definition_sources",
                "sandbox_runners",
                "push_subscriptions",
                "push_vapid_keys",
            ],
        )
