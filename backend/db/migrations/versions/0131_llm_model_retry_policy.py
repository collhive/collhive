"""Per-model retry policy settings on ``llm_models``.

Revision ID: 0131
Revises: 0130
Create Date: 2026-10-12

each model carries its own retry policy for a temporary
failure (429, 502/503/504, overloaded, a dropped connection):

- ``max_retries`` INT NOT NULL DEFAULT 3, CHECK 0..20 — extra attempts
  before the backup walk moves on;
- ``honor_retry_after`` BOOL NOT NULL DEFAULT true — wait what the provider
  says, when it says it;
- ``retry_after_max_seconds`` INT NOT NULL DEFAULT 120, CHECK 1..3600 — the
  longest provider-requested wait to honour;
- ``retry_wait_strategy`` TEXT NOT NULL DEFAULT 'exponential_jitter', CHECK
  IN ('exponential_jitter', 'fixed') — how to wait otherwise;
- ``retry_fixed_wait_seconds`` INT NOT NULL DEFAULT 5, CHECK 1..300 — the
  wait under ``fixed`` (kept, unused, under exponential).

Every existing model takes the defaults (server defaults). This change adds
the settings only; the engine reads them.

Downgrade: drops the five columns (their CHECKs go with them).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0131"
down_revision = "0130"
branch_labels = None
depends_on = None

_TABLE = "llm_models"

# Frozen as literals (never imported from backend.constants / RetryWaitStrategy):
# a migration states the schema as it was decided, whatever the constants
# later become.
_DEFAULT_MAX_RETRIES = 3
_MAX_RETRIES_MIN, _MAX_RETRIES_MAX = 0, 20
_DEFAULT_RETRY_AFTER_MAX_SECONDS = 120
_RETRY_AFTER_MIN, _RETRY_AFTER_MAX = 1, 3600
_STRATEGIES = ("exponential_jitter", "fixed")
_DEFAULT_STRATEGY = "exponential_jitter"
_DEFAULT_FIXED_WAIT_SECONDS = 5
_FIXED_WAIT_MIN, _FIXED_WAIT_MAX = 1, 300


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "max_retries",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_DEFAULT_MAX_RETRIES)),
        ),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "honor_retry_after",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "retry_after_max_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_DEFAULT_RETRY_AFTER_MAX_SECONDS)),
        ),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "retry_wait_strategy",
            sa.Text(),
            nullable=False,
            server_default=_DEFAULT_STRATEGY,
        ),
    )
    op.add_column(
        _TABLE,
        sa.Column(
            "retry_fixed_wait_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_DEFAULT_FIXED_WAIT_SECONDS)),
        ),
    )
    op.create_check_constraint(
        "ck_llm_models_max_retries",
        _TABLE,
        f"max_retries BETWEEN {_MAX_RETRIES_MIN} AND {_MAX_RETRIES_MAX}",
    )
    op.create_check_constraint(
        "ck_llm_models_retry_after_max_seconds",
        _TABLE,
        f"retry_after_max_seconds BETWEEN {_RETRY_AFTER_MIN} AND {_RETRY_AFTER_MAX}",
    )
    strategies = ", ".join(f"'{v}'" for v in _STRATEGIES)
    op.create_check_constraint(
        "ck_llm_models_retry_wait_strategy",
        _TABLE,
        f"retry_wait_strategy IN ({strategies})",
    )
    op.create_check_constraint(
        "ck_llm_models_retry_fixed_wait_seconds",
        _TABLE,
        f"retry_fixed_wait_seconds BETWEEN {_FIXED_WAIT_MIN} AND {_FIXED_WAIT_MAX}",
    )


def downgrade() -> None:
    for name in (
        "ck_llm_models_retry_fixed_wait_seconds",
        "ck_llm_models_retry_wait_strategy",
        "ck_llm_models_retry_after_max_seconds",
        "ck_llm_models_max_retries",
    ):
        op.drop_constraint(name, _TABLE, type_="check")
    for column in (
        "retry_fixed_wait_seconds",
        "retry_wait_strategy",
        "retry_after_max_seconds",
        "honor_retry_after",
        "max_retries",
    ):
        op.drop_column(_TABLE, column)
