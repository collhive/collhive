"""Single home for platform-credential encryption.

``PGCRYPTO_KEY`` protects the credentials the *platform* holds — OAuth access
and refresh tokens, LLM provider API keys, MCP server secrets, automation
webhook secrets. One shared key, used directly as a pgcrypto passphrase (unlike
``MESSAGE_ENCRYPTION_KEY``, which derives a per-user DEK — see
``backend/services/_conversations_crypto.py``).

**Why this module exists.** Before it, ``PGCRYPTO_KEY`` was read in **15 places
across 11 files**, each inlining its own ``pgp_sym_encrypt``/``pgp_sym_decrypt``
SQL, with no shared helper anywhere. ``MESSAGE_ENCRYPTION_KEY``, by contrast,
has always had exactly one reader. This closes that asymmetry.

**The reason it is worth doing now, rather than as tidying:** it is what makes
the dual-key read affordable.

``rekey`` re-encrypts every credential under ``PGCRYPTO_KEY_NEW``, but nothing
in the product ever *reads* that variable, so a successful rekey leaves the
running backend unable to decrypt anything until it is restarted. The proper
fix is a dual-key read — try one key, fall back to the other. Spread across 11
files, that means getting 11 edits right in the credential-decryption path, and
a single miss leaves one credential type silently broken after a rekey.

Concentrated here, most of it is one change to ``decrypt_column`` and
``decrypt_value``.

**Read this before starting the consolidation is not total.** Five of the
eight decrypt sites now route through these helpers and are covered by changing
them alone:

``identity/proxy.py``, ``providers/registry.py``, ``llm_discovery/discoverer.py``
(via ``decrypt_column``), and ``api/automation_webhooks.py``,
``automations/delivery_webhook.py`` (via ``decrypt_value``).

**Three do not**, because their decrypt is embedded in multi-column raw SQL with
joins, and one decrypts two columns in a single statement:

``identity/tokens.py`` (2 sites) and ``oauth/consent.py`` (1 site).

Those still bind ``credential_key()`` into their own SQL. A dual-key read cannot
be expressed as a different key *value* there — ``pgp_sym_decrypt`` **raises** on
a wrong key rather than returning NULL, so the fallback has to wrap the statement
execution and retry. The dual-key read must handle those three explicitly; changing the two
helpers below will not reach them.

**Encrypt and decrypt are deliberately asymmetric.** Encryption only ever needs
the *current* key, so encrypt sites can keep binding the key themselves. Only
**decryption** needs a fallback — which is why the decrypt helpers matter and
the encrypt helpers are a convenience.
"""

from __future__ import annotations

from sqlalchemy import func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY, env_str


def credential_key() -> str:
    """The one place ``PGCRYPTO_KEY`` is read.

    Read at call time, never cached at import — an operator changing the
    environment must not need a code reload for it to take effect, and the
    tests depend on being able to monkeypatch it.
    """
    return env_str(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)


# ---------------------------------------------------------------------------
# Decryption — the side that will grow a dual-key fallback
# ---------------------------------------------------------------------------


def decrypt_column(column: ColumnElement) -> ColumnElement:
    """SQLAlchemy expression decrypting an encrypted BYTEA column.

    For use inside a larger ``select()``:

        select(decrypt_column(OauthToken.access_token).label("plaintext"))

    When the dual-key read lands, it lands here.
    """
    return func.pgp_sym_decrypt(column, credential_key())


async def decrypt_value(db: AsyncSession, ciphertext: bytes | None) -> str | None:
    """Decrypt a standalone encrypted value already loaded into Python.

    ``None`` in, ``None`` out — several encrypted columns are nullable
    (``refresh_token``, ``oauth_client_secret``, ``static_api_key``) and passing
    NULL to ``pgp_sym_decrypt`` is an error, not a no-op.

    When the dual-key read lands, it lands here too.
    """
    if ciphertext is None:
        return None
    return (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:ciphertext, :key)"),
            {"ciphertext": ciphertext, "key": credential_key()},
        )
    ).scalar_one()


# ---------------------------------------------------------------------------
# Encryption — only ever needs the current key
# ---------------------------------------------------------------------------


def encrypt_column(value: ColumnElement | str) -> ColumnElement:
    """SQLAlchemy expression encrypting a value into BYTEA."""
    return func.pgp_sym_encrypt(value, credential_key())


async def encrypt_value(db: AsyncSession, plaintext: str | None) -> bytes | None:
    """Encrypt a standalone value. ``None`` in, ``None`` out — see ``decrypt_value``."""
    if plaintext is None:
        return None
    return (
        await db.execute(
            text("SELECT pgp_sym_encrypt(:plaintext, :key)"),
            {"plaintext": plaintext, "key": credential_key()},
        )
    ).scalar_one()
