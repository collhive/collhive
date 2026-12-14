"""ai_step Source modes: library_skill | free_prompt.

Revision ID: 0084
Revises: 0083
Create Date: 2026-08-28

Today an ``action/ai_step`` block has exactly one behaviour-bearing field —
``config.prompt_template`` — rendered and handed straight to
``Supervisor.run``, which gives it full routing AND tool access. Under the
persona model, an ai_step has exactly two Source modes,
and neither is "a free prompt with tools":

  library_skill — dispatches exactly one named library skill
                   (``source_skill_id``), narrowed to that skill's own
                   declared tool set. Tool access flows ONLY through skills.
  free_prompt    — a pure, tool-less model step over the context envelope.

This migration adds the two columns; the runner-side branch (which
actually stops calling ``Supervisor.run`` for ai_step) lands in the same
change, in application code.

New columns on ``automation_blocks``
--------------------------------------
  source            TEXT NULL — the AiStepSource value. Nullable, mirroring
                     ``max_autonomy``'s own treatment: both are meaningful
                     only for ``kind=action, subtype=ai_step`` and NEITHER
                     is enforced by a kind/subtype-scoped DB CHECK — that
                     pairing is validated at the app layer instead (see
                     ``backend.schemas.automations.validate_ai_step_source_pairing``,
                     called from both ``BlockCreate`` (parse-time, kind+
                     subtype are both already present) and
                     ``update_automation_block`` (effective-state, post-
                     patch — the same discipline ``validate_kind_subtype_pair``
                     already uses)). A DB CHECK scoped to `(kind, subtype)`
                     would need to reference TWO other columns just to
                     validate a THIRD, and ``max_autonomy`` already
                     establishes that this repo does that validation in
                     the service layer, not the schema, for exactly this
                     shape of "meaningful only for one (kind, subtype)
                     pair" constraint.
  source_skill_id   UUID NULL, FK -> skills.id ON DELETE RESTRICT — the
                     skill a ``library_skill`` block dispatches. RESTRICT
                     (not SET NULL, unlike the pre-existing
                     ``required_skill_id`` — a purely cosmetic VISIBILITY
                     filter that degrading to "always visible" on skill
                     deletion is harmless): a block whose entire behaviour
                     IS a specific skill must not silently start doing
                     nothing (source='library_skill', source_skill_id=NULL
                     is exactly the illegal state the pairing CHECK below
                     forbids) just because an admin deleted that skill out
                     from under it. Deliberately NOT
                     ``required_skill_id`` repurposed — that column is a
                     visibility gate consulted by the block PICKER
                     (``backend/services/_automations_shared.py``), never
                     by the runner; ``source_skill_id`` is consulted by the
                     RUNNER (``backend/automations/graph_runner.py`` via
                     ``backend/automations/ai_step_dispatch.py``) and never
                     by the picker. Conflating the two would make a
                     picker-visibility change silently change what a block
                     DOES, or vice versa.

Two new CHECKs
--------------
  ck_automation_blocks_source            — source IS NULL or a valid
                                            AiStepSource value (mirrors
                                            ck_automation_blocks_max_autonomy's
                                            shape exactly).
  ck_automation_blocks_source_skill_pairing
                                          — enforces the (source,
                                            source_skill_id) pairing the
                                            task spec requires:
                                              library_skill  -> source_skill_id NOT NULL
                                              free_prompt    -> source_skill_id NULL
                                              source IS NULL -> source_skill_id NULL
                                            (an unset source with a skill id
                                            set makes no sense either — the
                                            skill id is only meaningful
                                            attached to a source that says
                                            what to do with it.)
                                            Implemented as a CASE, not an
                                            OR-chain of `(source = 'x' AND
                                            ...)` terms — see the CHECK
                                            expression's own inline comment
                                            below for why the OR-chain form
                                            is a genuine correctness bug,
                                            not just a style choice.

No backward compatibility (explicit, per the maintainer — the automations work has used this
posture throughout, e.g. migration 0083's drop of the legacy skills tool
columns; ARCHITECTURE.md:1330)
------------------------------------------------------------------------
CollHive has not been distributed; there is no compatibility window to
preserve. Every EXISTING ``action/ai_step`` row (today, only the seeded
"Daily Digest" block on a from-scratch deployment, or any admin-authored
ai_step block on the one real dev/demo deployment) is currently a bare
prompt-with-tools with no Source assigned at all — there is no historical
value to backfill into the new NOT-yet-meaningful column, and no
"library_skill" mapping can be inferred from a free-text prompt. Rather
than inventing a fake default (silently reinterpreting every existing
ai_step as one Source or the other, which could reintroduce tool access
where an admin never asked for it, or silently strip tool access from a
block whose whole point was calling a tool), this migration WIPES every
existing ``action/ai_step`` row's ``config`` (an ai_step's prompt is void
of meaning under the new model without a Source) and leaves ``source``/
``source_skill_id`` NULL — an ai_step block in that state is inert and
FAILS THE RUN LOUDLY rather than silently: ``graph_runner.py``'s
``_default_step_executor`` raises ``RuntimeError`` when an ai_step block's
``config`` has no ``prompt_template`` (the state THIS migration produces —
fixed alongside this migration, after an earlier
version of this change left that guard as warn-and-skip, which made a
stale post-migration row silently no-op forever instead of failing); a
block that somehow reaches dispatch with a non-empty template but a NULL
``source`` is caught separately by ``runner.py``'s ``_execute_ai_step``,
which raises ``ValueError`` naming the block. Both paths propagate through
``run_graph``'s existing generic-exception handling into
``status='error'`` — the SAME discipline already established for an
unhandled block kind/subtype (ARCHITECTURE.md's Runner paragraph). Every deployment reachable by this
migration is dev/demo — but **a reseed does NOT repair an existing one**:
``seed_automation_blocks`` matches by ``(kind, subtype, display_name)`` and
guards with ``if existing_ai_step is None`` (idempotent-by-existence), so
on a database that already has a "Daily Digest" row, that row SURVIVES
this migration's wipe (now ``source=NULL``, ``config={}``) and the seed
silently skips it rather than replacing it — it stays inert forever,
failing loudly on every run, and re-running ``seed_automation_blocks``
changes nothing. It cannot be deleted out from under a referencing
automation either (``automation_steps.block_id`` is ``ON DELETE
RESTRICT``). Recovery on an existing deployment is therefore either
dropping the database (explicitly authorised by the maintainer — the only real
deployment today is dev/demo and reseedable from empty) or an admin
manually setting a Source on the surviving row via the admin API/UI. The
accompanying seed change (``backend/db/seed.py``, same commit) rewrites
"Daily Digest" as a genuine ``free_prompt`` example so a **fresh, empty**
database's seed produces a working block — this migration deliberately
adds NO repair/backfill logic for an existing one, since that is exactly
the compatibility shim the automations work has decided against throughout.

Reversible: downgrade drops both CHECKs, the FK, and both columns.  Nothing
round-trips (the config wipe above is a one-way data loss, consistent with
the no-backward-compatibility posture) — up -> down -> up is clean at the
SCHEMA level (verified in
backend/tests/contracts/test_migrations_part*.py), which is what this repo's
downgrade paths guarantee, not full data preservation (see migration
0083's downgrade for the same documented posture).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None

_BLOCKS = "automation_blocks"
_SOURCE_COLUMN = "source"
_SOURCE_SKILL_COLUMN = "source_skill_id"
_FK_NAME = "fk_automation_blocks_source_skill_id"
_SOURCE_CHECK = "ck_automation_blocks_source"
_PAIRING_CHECK = "ck_automation_blocks_source_skill_pairing"

_SOURCE_CHECK_EXPR = "source IS NULL OR source IN ('library_skill', 'free_prompt')"
# A CASE, not a chain of `(source = 'x' AND ...) OR ...` — Postgres's
# three-valued logic makes the naive OR-chain form silently ACCEPT the
# `source IS NULL, source_skill_id IS NOT NULL` illegal state: when source
# IS NULL, `source = 'library_skill'` evaluates to NULL (not FALSE), so
# `NULL AND source_skill_id IS NOT NULL` is NULL, and `NULL OR FALSE OR
# FALSE` is NULL — and a CHECK constraint treats a NULL result as
# SATISFIED, not violated. `source IS NULL`/`source = 'x'` inside a CASE
# WHEN never hits that trap: each WHEN's condition itself is TRUE/FALSE
# (never NULL-from-a-NULL-source), so the ELSE branch is reached exactly
# when source is NULL or an unrecognised value, and its result
# (`source_skill_id IS NULL`) is itself the real answer for the "no source"
# case — proven by test_ai_step_source_pairing_check_rejects_skill_id_with_no_source
# in backend/tests/contracts/test_migrations_part*.py, which failed against the
# OR-chain form during development.
_PAIRING_CHECK_EXPR = (
    "CASE "
    "WHEN source = 'library_skill' THEN source_skill_id IS NOT NULL "
    "WHEN source = 'free_prompt' THEN source_skill_id IS NULL "
    "ELSE source_skill_id IS NULL "
    "END"
)


def upgrade() -> None:
    op.add_column(_BLOCKS, sa.Column(_SOURCE_COLUMN, sa.Text(), nullable=True))
    op.add_column(
        _BLOCKS,
        sa.Column(
            _SOURCE_SKILL_COLUMN,
            UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="RESTRICT", name=_FK_NAME),
            nullable=True,
        ),
    )
    op.create_check_constraint(_SOURCE_CHECK, _BLOCKS, _SOURCE_CHECK_EXPR)
    op.create_check_constraint(_PAIRING_CHECK, _BLOCKS, _PAIRING_CHECK_EXPR)

    # No-backward-compatibility data pass — see module docstring. Every
    # existing action/ai_step row's config is void of meaning under the new
    # Source model; wipe it rather than fabricate a Source. source/
    # source_skill_id are already NULL for every row (freshly-added
    # columns), so there's nothing to touch there.
    op.execute(
        "UPDATE automation_blocks SET config = '{}'::jsonb WHERE kind = 'action' AND subtype = 'ai_step'"
    )


def downgrade() -> None:
    op.drop_constraint(_PAIRING_CHECK, _BLOCKS, type_="check")
    op.drop_constraint(_SOURCE_CHECK, _BLOCKS, type_="check")
    op.drop_constraint(_FK_NAME, _BLOCKS, type_="foreignkey")
    op.drop_column(_BLOCKS, _SOURCE_SKILL_COLUMN)
    op.drop_column(_BLOCKS, _SOURCE_COLUMN)
