"""Slug utilities for deriving a skill's `name` (slug) from its `display_name`.

Skills still carry a stored slug (retires it). Tool sources do NOT:
`mcp_servers.name` was dropped (the no-stored-slugs principle in
CLAUDE.md), so nothing here is used for them.

Public API
----------
slugify(label)              -> str
unique_slug(db, Model, base) -> str   (async)
"""

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# Fallback when the label slugifies to the empty string.
SLUG_FALLBACK = "item"

# Maximum number of suffix attempts before giving up (extremely unlikely in practice).
_MAX_SUFFIX = 9999


def slugify(label: str) -> str:
    """Derive a URL-safe slug from a human-readable label.

    Transformations applied in order:
    1. Strip leading/trailing whitespace.
    2. Lowercase.
    3. Replace spaces and underscores with hyphens.
    4. Remove any character that is not [a-z0-9-].
    5. Collapse consecutive hyphens to a single hyphen.
    6. Strip leading/trailing hyphens.
    7. Fall back to SLUG_FALLBACK if the result is empty.
    """
    s = label.strip().lower()
    # Spaces and underscores → hyphen
    s = re.sub(r"[ _]+", "-", s)
    # Remove anything that is not a-z, 0-9, or hyphen
    s = re.sub(r"[^a-z0-9-]", "", s)
    # Collapse multiple hyphens
    s = re.sub(r"-{2,}", "-", s)
    # Strip leading/trailing hyphens
    s = s.strip("-")
    return s or SLUG_FALLBACK


async def unique_slug(db: AsyncSession, model: type, base: str) -> str:
    """Return ``base`` if no row with that ``name`` exists, else ``base-2``, ``base-3``, …

    Args:
        db:    Async SQLAlchemy session.
        model: An ORM model class that has a ``name`` column with a UNIQUE constraint.
        base:  A pre-slugified candidate slug.

    Returns:
        A slug that does not currently exist in the ``model`` table.
    """
    # Fast path: most creates will not collide.
    existing = await db.execute(select(model).where(model.name == base))
    if existing.scalar_one_or_none() is None:
        return base

    for suffix in range(2, _MAX_SUFFIX + 1):
        candidate = f"{base}-{suffix}"
        row = await db.execute(select(model).where(model.name == candidate))
        if row.scalar_one_or_none() is None:
            return candidate

    # Astronomically unlikely; raise so the caller surfaces a 500 rather than silently looping.
    raise RuntimeError(
        f"Could not find a unique slug for base {base!r} after {_MAX_SUFFIX} attempts"
    )
