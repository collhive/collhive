"""Automations: drop persona_tools — every AI step runs as its persona.

Revision ID: 0118
Revises: 0117
Create Date: 2026-10-05

a declared breaking change (decision
2026-10-05): the per-blueprint opt-in that migration 0116 added is gone, and
with it the legacy run path. Every AI step of every automation runs as a
persona with that persona's tools, under the autonomy ceiling, the
persona's own model writing the output:

  - an admin blueprint, as the persona through which the owner reaches it
    (``persona_automations``) — what ``persona_tools = true`` meant;
  - an employee-composed automation, as the owner's first connected,
    usable persona offering the step's skill (today's pick), now with that
    persona's tools too.

Upgrade drops the column — every admin blueprint now behaves as
``persona_tools = true`` did. No refusal and no data gate: a blueprint
whose persona does not offer a step's skill refuses at run start with
``persona_does_not_offer_skill`` and shows under "Needs attention" in the
admin portal until an admin attaches the skill.

It also rewrites the seeded "Daily Digest" block's ``description`` and
``config.prompt_template`` — which said the step has no tools, no longer
true of a persona run — to the seed's new wording, but only where each
still equals the old seeded text byte for byte: an admin's edit is left
alone. Downgrade reverses that the same way (only a row still carrying the
new seeded text).

Downgrade restores the column ``NOT NULL DEFAULT false`` and sets it true
on every admin blueprint (``user_id IS NULL``) — the run shape they have
here — so a release that still reads the flag runs them as personas.
Employee-composed automations read false, the only value they ever had.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0118"
down_revision = "0117"
branch_labels = None
depends_on = None

_TABLE = "automations"
_COLUMN = "persona_tools"


# The seeded "Daily Digest" block's texts before and after this migration
# (``backend/db/seed.py``) — compared byte for byte, so an admin's edit is
# never overwritten.
_DIGEST_NAME = "Daily Digest"
OLD_DIGEST_DESCRIPTION = (
    "Drafts a concise digest from the context this step's trigger "
    "supplies. A genuine free_prompt example: "
    "no tools, no routing — a pure summarise/draft step. Supports a "
    "{focus} placeholder to customise the topic."
)
NEW_DIGEST_DESCRIPTION = (
    "Drafts a concise digest from the context this step's trigger "
    "supplies. A genuine free_prompt example: "
    "no skill, no routing — a pure summarise/draft step. Supports a "
    "{focus} placeholder to customise the topic."
)
OLD_DIGEST_PROMPT = (
    "Draft a concise, actionable daily digest using only the "
    "information below — you have no tools and cannot look "
    "anything up. {focus}"
)
NEW_DIGEST_PROMPT = (
    "Draft a concise, actionable daily digest using only the "
    "information below — do not look anything up or take any "
    "action. {focus}"
)


def _rewrite_digest(old_description: str, new_description: str, old_prompt: str, new_prompt: str):
    where = (
        "display_name = :name AND kind = 'action' AND subtype = 'ai_step' "
        "AND source = 'free_prompt'"
    )
    op.execute(
        sa.text(
            f"UPDATE automation_blocks SET description = :new WHERE {where} AND description = :old"
        ).bindparams(name=_DIGEST_NAME, old=old_description, new=new_description)
    )
    op.execute(
        sa.text(
            "UPDATE automation_blocks SET config = jsonb_set(config, '{prompt_template}', "
            f"to_jsonb(CAST(:new AS text))) WHERE {where} "
            "AND config->>'prompt_template' = :old"
        ).bindparams(name=_DIGEST_NAME, old=old_prompt, new=new_prompt)
    )


def upgrade() -> None:
    op.drop_column(_TABLE, _COLUMN)
    _rewrite_digest(
        OLD_DIGEST_DESCRIPTION, NEW_DIGEST_DESCRIPTION, OLD_DIGEST_PROMPT, NEW_DIGEST_PROMPT
    )


def downgrade() -> None:
    _rewrite_digest(
        NEW_DIGEST_DESCRIPTION, OLD_DIGEST_DESCRIPTION, NEW_DIGEST_PROMPT, OLD_DIGEST_PROMPT
    )
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(sa.text("UPDATE automations SET persona_tools = true WHERE user_id IS NULL"))
