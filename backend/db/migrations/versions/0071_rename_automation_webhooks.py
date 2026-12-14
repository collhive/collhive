"""Rename automation_webhooks -> automation_trigger_webhooks.

Revision ID: 0071
Revises: 0070
Create Date: 2026-07-30

Pure mechanical, reversible rename ahead of the sibling OUTBOUND
``automation_delivery_webhooks`` table landing later — leaving the
inbound table unqualified as ``automation_webhooks`` next to a
``_delivery_`` sibling would be a permanent ambiguity. Renaming now while
it's the only webhook table. Follows the ``0044`` precedent (governance
table renames): rename the table + every model-declared CHECK/UNIQUE +
every auto-named pkey/fkey, plus the explicitly-named index.

Renames:
  automation_webhooks -> automation_trigger_webhooks

No column, data, or behavior change. The INBOUND ENDPOINT URL
(``POST /api/automations/webhooks/{webhook_id}``) and the module filename
(``backend/api/automation_webhooks.py``) are NOT touched by this migration —
only the table/model/constraints.
"""

from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

_OLD_TABLE = "automation_webhooks"
_NEW_TABLE = "automation_trigger_webhooks"

# (old_constraint_name, new_constraint_name) — includes named CHECK/UNIQUE
# plus auto-named PK/FK. Renamed via ALTER TABLE ... RENAME CONSTRAINT.
_CONSTRAINT_RENAMES = [
    # auto-named PK
    ("automation_webhooks_pkey", "automation_trigger_webhooks_pkey"),
    # auto-named UNIQUE (automation_id, unique=True with no explicit name)
    ("automation_webhooks_automation_id_key", "automation_trigger_webhooks_automation_id_key"),
    # auto-named FK (automation_id -> automations.id)
    ("automation_webhooks_automation_id_fkey", "automation_trigger_webhooks_automation_id_fkey"),
    # named CHECKs (migrations 0067/0068)
    ("ck_automation_webhooks_auth_type", "ck_automation_trigger_webhooks_auth_type"),
    ("ck_automation_webhooks_auth_shape", "ck_automation_trigger_webhooks_auth_shape"),
    # named UNIQUE (webhook_id, migration 0067)
    ("uq_automation_webhooks_webhook_id", "uq_automation_trigger_webhooks_webhook_id"),
]

# (old_index_name, new_index_name) — plain (non-constraint-backing) indexes,
# renamed via ALTER INDEX ... RENAME TO (table rename does not rename these).
_INDEX_RENAMES = [
    ("ix_automation_webhooks_webhook_id", "ix_automation_trigger_webhooks_webhook_id"),
]


def upgrade() -> None:
    op.rename_table(_OLD_TABLE, _NEW_TABLE)
    for old_name, new_name in _CONSTRAINT_RENAMES:
        op.execute(f'ALTER TABLE "{_NEW_TABLE}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"')
    for old_name, new_name in _INDEX_RENAMES:
        op.execute(f'ALTER INDEX "{old_name}" RENAME TO "{new_name}"')


def downgrade() -> None:
    for old_name, new_name in _INDEX_RENAMES:
        op.execute(f'ALTER INDEX "{new_name}" RENAME TO "{old_name}"')
    for old_name, new_name in _CONSTRAINT_RENAMES:
        op.execute(f'ALTER TABLE "{_NEW_TABLE}" RENAME CONSTRAINT "{new_name}" TO "{old_name}"')
    op.rename_table(_NEW_TABLE, _OLD_TABLE)
