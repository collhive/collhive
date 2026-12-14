"""Retire the admin agent tool-calling toggle.

Revision ID: 0075
Revises: 0074
Create Date: 2026-08-12

Drops ``system_config.admin_agent_tools_enabled`` (added in migration 0073).
The draft-and-Save path it gated (``AdminAgent._run_without_tools``) is
retired — the native pydantic-ai tool loop over the Admin Control tool
registry is now the ONLY behavior of ``AdminAgent.run``. Fresh deployments
no longer default to the earlier structured-output-only path.

Reversible: downgrade re-adds the column with its original default (``false``).
"""

import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

_SYSTEM_CONFIG = "system_config"
_COLUMN = "admin_agent_tools_enabled"


def upgrade() -> None:
    op.drop_column(_SYSTEM_CONFIG, _COLUMN)


def downgrade() -> None:
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column(
            _COLUMN,
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
