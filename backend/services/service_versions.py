"""Version diffs for services: a bounded unified diff of two
sources, for the audit row of a save or a publish and for the Versions tab.

Pure. A diff is bounded by ``SERVICE_DIFF_MAX_LINES`` / ``SERVICE_DIFF_MAX_CHARS``
(a source is up to 256 KiB; an audit row must stay small): ``bounded_diff`` says
whether it was cut. The source text is the admin's own code - it can hold a
credential the admin pasted into it, which is exactly why secrets have their own
write-only store; a diff is audited as the admin wrote it.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass

from backend.constants import SERVICE_DIFF_MAX_CHARS, SERVICE_DIFF_MAX_LINES


@dataclass(frozen=True)
class BoundedDiff:
    text: str
    truncated: bool


def bounded_diff(
    old: str | None, new: str, *, old_label: str = "previous", new_label: str = "new"
) -> BoundedDiff | None:
    """A unified diff of *old* -> *new*, or None when they are equal or there is
    no *old* to compare with (the first version). Cut to the module's bounds."""
    if old is None or old == new:
        return None
    lines = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=old_label,
            tofile=new_label,
            lineterm="",
            n=2,
        )
    )
    truncated = len(lines) > SERVICE_DIFF_MAX_LINES
    text = "\n".join(lines[:SERVICE_DIFF_MAX_LINES])
    if len(text) > SERVICE_DIFF_MAX_CHARS:
        text, truncated = text[:SERVICE_DIFF_MAX_CHARS], True
    return BoundedDiff(text=text, truncated=truncated)
