"""conversation_personas: server-authoritative conversation persona selection.

Revision ID: 0089
Revises: 0088
Create Date: 2026-09-03

⚠️ Numbering note, UPDATED (supersedes this
migration's original numbering note, kept below for the audit trail): this
migration was originally cut as 0088 with ``down_revision = "0086"``,
anticipating that one of two sibling branches
(``0087_persona_group_invariant_and_grant_actions``) or the
``0087_skill_unavailable`` branch (at the time, since renumbered) — would land
first and claim 0087. Both landed ahead of this one: the persona-invariant migration kept **0087**,
the skill-unavailable branch became **0088**. This migration is RENUMBERED to **0089**
with ``down_revision = "0088"`` accordingly — no
other content in this migration changed because of the renumbering itself
(the ``position`` column added below is a separate, unrelated fix).

New table
---------

``conversation_personas`` — an ATTACHMENT join (not ownership), the same
shape as migration 0085's ``persona_skills``: a conversation selects zero,
one, or several personas; a persona is selected by any number of
conversations.

  id                UUID PK
  conversation_id   UUID NOT NULL, FK -> conversations.id ON DELETE CASCADE
  persona_id        UUID NOT NULL, FK -> personas.id ON DELETE CASCADE
  position          SMALLINT NOT NULL
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
  UNIQUE(conversation_id, persona_id)

``position`` (added in this same migration, not a
follow-up, since the table has no production data yet to backfill): every
row inserted by one ``persist_conversation_personas`` call shares a single
transaction-constant ``created_at`` (Postgres's ``now()`` is stable within
a transaction), so ``ORDER BY created_at`` cannot recover the client's
selection order — and a UUIDv4 ``id`` carries no ordering either.
``position`` is set from the client's own list index at persist time and is
the only column every reader (``conversation_persona_group_ids``,
``personas_by_conversation``) can actually order by.

Meaning of the selection (see ``backend/agents/supervisor.py``'s "Selection
modes" for the runtime side): an EMPTY selection is "Automatic" — the
Supervisor routes every message across all the user's accessible groups,
byte-identical to today (the compatibility guarantee). A
selection of exactly ONE persona PINS the conversation to that persona's
backing skill group — the Supervisor's own routing call
(``Supervisor._route``) is skipped entirely; RBAC (``check_group_access``)
still runs on the pinned group as defence in depth, so a grant revoked
after pinning still ends in a clean ``rbac_denied`` rather than an
uncontrolled dispatch. A selection of SEVERAL personas SCOPES routing —
the routing enum built for that turn's ``_route`` call is restricted to
just the selected personas' groups, instead of every enabled group.

Design decisions
-----------------
- **Both FKs ``ON DELETE CASCADE``** — a maintainer decision
  (2026-09-03, picked over blocking persona delete while
  referenced, and over tombstoning the conversation). Deleting a persona
  silently removes it from every conversation's selection; if a
  conversation's selection becomes empty as a result, that conversation
  degrades to Automatic — the same fallback story an unselected
  conversation already has, so nothing new needs building to handle it.
  Deleting a conversation removes its own selection rows, mirroring every
  other ``conversation_id``-owned child table (``messages``).
- **``UNIQUE(conversation_id, persona_id)``** rejects selecting the same
  persona twice for the same conversation; it does not limit how many
  DIFFERENT personas one conversation may select (the "several" / scoped
  case), nor how many DIFFERENT conversations may select the same persona.
- **No column mirrors ``skills.group_id``/``check_group_access`` here.**
  This table stores WHICH personas were selected; the mapping from a
  selected persona to the skill group it actually routes to is resolved at
  read time (``personas.skill_group_id``, migration 0085) — the interim
  1:1 promotion the persona backfill established. A later re-key
  that lets one persona route to more than one group, or personas replace
  skill_group entirely, changes nothing about the shape of THIS table.

No backfill: this table has no historical equivalent — no conversation was
ever pinned to a persona before this migration exists, so every row starts
with zero selections (Automatic), matching today's actual behaviour exactly
before any application code changes.

Downgrade — drops the table. It has no data-migration burden (nothing else
reads or writes ``conversation_personas`` before this migration exists);
consistent with the established "schema round-trips, data may not"
posture. Verified up -> down -> up clean.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None

_CONVERSATION_PERSONAS = "conversation_personas"

_FK_CONVERSATION = "fk_conversation_personas_conversation_id"
_FK_PERSONA = "fk_conversation_personas_persona_id"
_UQ_CONVERSATION_PERSONA = "uq_conversation_personas_conversation_persona"


def upgrade() -> None:
    op.create_table(
        _CONVERSATION_PERSONAS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("conversations.id", ondelete="CASCADE", name=_FK_CONVERSATION),
            nullable=False,
        ),
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE", name=_FK_PERSONA),
            nullable=False,
        ),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("conversation_id", "persona_id", name=_UQ_CONVERSATION_PERSONA),
    )
    op.create_index(
        "ix_conversation_personas_conversation_id",
        _CONVERSATION_PERSONAS,
        ["conversation_id"],
    )
    op.create_index(
        "ix_conversation_personas_persona_id",
        _CONVERSATION_PERSONAS,
        ["persona_id"],
    )


def downgrade() -> None:
    op.drop_table(_CONVERSATION_PERSONAS)
