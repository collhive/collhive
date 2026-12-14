"""llm_providers.kind: an explicit, required provider kind.

Revision ID: 0113
Revises: 0112
Create Date: 2026-10-01

Decision (maintainer, 2026-10-01): the pydantic-ai
provider class a provider's models are built with — and so the default
Base URL, the auth header and the model-name namespace — is chosen by an
explicit ``kind`` column, one of 26 values (``ProviderKind``,
``backend/db/constants.py``), instead of being derived from the provider's
NAME. The name becomes a free label.

Upgrade:

  - adds ``kind TEXT`` (nullable for the backfill);
  - backfills every existing row from its name with exactly the rule the
    registry applied until now (``sdk_for_provider_name``, case-insensitive,
    on the untrimmed name): exactly ``anthropic`` -> ``anthropic``;
    containing ``google``, or exactly ``gemini`` -> ``google``; anything
    else -> ``openai_compatible``. Nothing changes behaviour on upgrade:
    those are the three SDKs the name rule could select, and
    ``openai_compatible`` builds the same ``OpenAIChatModel`` +
    ``OpenAIProvider`` pair as before;
  - sets ``kind`` NOT NULL and adds ``ck_llm_providers_kind``.

The 26 values are frozen here as literals, not imported from
``ProviderKind``: a later change to the enum must arrive through its own
migration.

Downgrade drops the CHECK and the column; the SDK is then derived from the
name again by the code of that revision.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0113"
down_revision = "0112"
branch_labels = None
depends_on = None

_TABLE = "llm_providers"
_CHECK = "ck_llm_providers_kind"
_VALUES = (
    "anthropic",
    "google",
    "openai",
    "openrouter",
    "deepseek",
    "together",
    "fireworks",
    "cerebras",
    "sambanova",
    "nebius",
    "moonshotai",
    "alibaba",
    "zai",
    "crusoe",
    "ovhcloud",
    "heroku",
    "vercel",
    "litellm",
    "openai_compatible",
    "ollama",
    "vllm",
    "groq",
    "mistral",
    "cohere",
    "huggingface",
    "xai",
)


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("kind", sa.Text(), nullable=True))
    # strpos, not LIKE: a name may carry '%' or '_', which LIKE would read
    # as wildcards; the old rule was a plain substring test.
    op.execute(
        f"UPDATE {_TABLE} SET kind = CASE "
        "WHEN lower(name) = 'anthropic' THEN 'anthropic' "
        "WHEN strpos(lower(name), 'google') > 0 OR lower(name) = 'gemini' THEN 'google' "
        "ELSE 'openai_compatible' END"
    )
    op.alter_column(_TABLE, "kind", nullable=False)
    quoted = ", ".join(f"'{v}'" for v in _VALUES)
    op.create_check_constraint(_CHECK, _TABLE, f"kind IN ({quoted})")


def downgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "kind")
