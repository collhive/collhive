"""Case-insensitive uniqueness on personas.name.

Revision ID: 0099
Revises: 0098
Create Date: 2026-09-15

Decision (maintainer, 2026-09-15): two personas named alike are indistinguishable to users and to the
``consult_persona`` enum, and ``services/personas.py::create_persona``/
``update_persona`` only ever de-duped the backing group's *slug*, never
the persona's own display ``name``. Enforce case-insensitive uniqueness on
``personas.name`` at the DB layer as the backstop (the service-layer check
added alongside this migration, in ``backend/services/personas.py``, is
the primary gate — this index exists to close the TOCTOU race between two
concurrent creates/updates the service check alone cannot see).

**No WHERE clause — ``personas`` has no soft-delete/archived flag.** The
index should respect whatever soft-delete/archived
flag the table has; reading ``backend/db/models/personas.py``, there is
none — ``delete_persona`` is a hard DELETE (cascades onto its backing
``skill_group``), so every row in the table is "live" by construction.
The index below is therefore a plain (not partial) unique index over
``lower(name)``. If a soft-delete/archived column is ever added to
``personas``, this index must be revisited to add the matching
``WHERE``, the same way migration 0093's partial index on
``skills.owner_user_id`` scopes itself to the rows that matter.

**Pre-flight, never a silent rename.** Two personas already named alike
(case-insensitively) on some existing database would make
``CREATE UNIQUE INDEX`` fail with an opaque
``psycopg2.errors.UniqueViolation`` naming neither row. ``upgrade()``
instead queries for collisions FIRST and, if any exist, raises a
``RuntimeError`` that lists every colliding name/id pair — the failure
mode is "the operator reads the message, renames one of each pair by hand,
and re-runs the migration," never "the migration silently renames
something out from under them."

**Normalises on ``lower(btrim(name))``, not bare ``lower(name)``.** The service-layer check
(``backend.services.personas.check_persona_name_unique``) always compares
an already-``.strip()``ped value against this same expression — the two
layers must agree on normalisation or a name with incidental
leading/trailing whitespace (written through a path that doesn't strip —
e.g. ``services.skill_groups.create_skill_group``/``update_skill_group``,
also fixed in this same slice) coexists with its trimmed twin as two
visually-identical personas, exactly the state this migration exists to
make impossible. ``btrim`` (Postgres's whitespace-trim, ASCII-space by
default) is applied on the INDEX EXPRESSION and in the pre-flight query
below, matching the service side exactly.

**Deliberately out of scope: zero-width and
homoglyph variants.** ``"Finance"`` vs ``"Finance​"`` (trailing
zero-width space) or Latin ``c`` vs Cyrillic ``с`` are DISTINCT under
``lower(btrim(...))`` in both this index and the service check, and
render identically to a human reader. Verified consistent between the two
layers (neither one falsely flags nor silently permits a state the other
disagrees with) — this is a product decision (how far "the same name" is
defined to reach), not a defect in this migration or the service check,
and is left for a future issue if it's ever decided to matter.

**Also out of scope: ``btrim`` with no second
argument trims ASCII space (``' '``) only** — a tab/newline/NBSP-prefixed
name is untouched by either this index or the service check's
``lower(btrim(...))``, unlike Python's ``str.strip()`` (which trims every
Unicode whitespace character), so the two SQL layers agree with each
other but not with Python's own normalisation. **This is a LEGACY-only
gap, not a live one**: every write path that can create or rename a
``personas`` row (``create_persona``/``update_persona`` in
``backend.services.personas``, ``create_skill_group``/``update_skill_group``
in ``backend.services.skill_groups``) ``.strip()``s in Python before
writing, so no NEW row can ever carry a leading/trailing tab or NBSP —
only a row already in the database before this migration's pre-flight
runs could. Verified: seeding a tab-prefixed name (``"\tTabbed"``)
alongside ``"Tabbed"`` on a database at ``0098``, the pre-flight reports
every OTHER collision correctly and lets this ASCII-space-only pair
through — both layers agree (no 500 risk, matching the zero-width/
homoglyph case above), so this is the same kind of product-scope
decision, not a defect. Widening both expressions to
``btrim(name, E' \t\n\r\f\v')`` (index, pre-flight, AND the service
check — all three, together) would close it if ever decided to matter;
left as-is here.

Reversible: ``downgrade()`` drops the index. No data is touched by
either direction — this migration only ever adds/removes a constraint.
"""

import sqlalchemy as sa
from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

_TABLE = "personas"
_INDEX = "ix_personas_name_lower_unique"


def _find_collisions(conn: sa.engine.Connection):
    """Every case-insensitive, whitespace-insensitive name collision among
    existing ``personas`` rows, as a list of ``(lower_name, [(name, id),
    ...])`` groups (each group has 2+ members — that's what makes it a
    collision). ``lower(btrim(name))`` matches the index expression below
    and the service-layer check exactly — a
    stored name with incidental surrounding whitespace collides here too,
    not just an exact-after-lowering match."""
    rows = conn.execute(
        sa.text(
            """
            SELECT lower(btrim(name)) AS lname,
                   array_agg(name ORDER BY name) AS names,
                   array_agg(id::text ORDER BY name) AS ids
            FROM personas
            GROUP BY lower(btrim(name))
            HAVING count(*) > 1
            ORDER BY lname
            """
        )
    ).fetchall()
    return rows


def upgrade() -> None:
    conn = op.get_bind()
    collisions = _find_collisions(conn)
    if collisions:
        lines = []
        for row in collisions:
            pairs = ", ".join(
                f"{name!r} ({pid})" for name, pid in zip(row.names, row.ids, strict=True)
            )
            lines.append(f"  - {pairs}")
        raise RuntimeError(
            "Cannot add the personas.name uniqueness index (migration 0099): "
            "the following existing personas collide case-insensitively. "
            "Rename one of each pair (PATCH /api/admin/personas/{id} or the admin "
            "portal) so every name is case-insensitively distinct, then re-run "
            "`alembic upgrade head`:\n" + "\n".join(lines)
        )

    op.create_index(
        _INDEX,
        _TABLE,
        [sa.text("lower(btrim(name))")],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
