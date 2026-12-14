"""The helper library's pure rules (decisions 2026-10-21).

A helper is a script the model saved for itself, private per user x persona x
environment (``backend/services/environment_helpers.py`` stores it). This
module holds what needs no database and no sandbox: the name rule, where a
helper lives in a sandbox, the digest that tells a session whether its
``/work/helpers`` is current, the "last used" detection and the text that
lists a user's helpers in an environment tool's description.

**Name.** A plain file name: a letter, digit or underscore first, then
letters, digits, ``_``, ``.`` and ``-``, at most
``ENVIRONMENT_HELPER_NAME_MAX_CHARS`` characters, never ``..``. No path
separator, no leading dot or dash (a name must never read as an option to a
program), an extension allowed. Uniqueness is case-insensitive.

**Last used (best-effort).** A helper counts as used when a command the model
ran in the sandbox (an ``exec`` command, a declared tool's rendered argv, a
``read_file`` path) names it by path: ``/work/helpers/<name>`` or
``helpers/<name>``, the path starting at a segment boundary (``/work/out/helpers/<name>``
does not count). Running it after a ``cd /work/helpers`` is not seen.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from backend.constants import (
    ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS,
    ENVIRONMENT_HELPER_LISTING_MAX_CHARS,
    ENVIRONMENT_HELPER_NAME_MAX_CHARS,
    ENVIRONMENT_HELPERS_DIR,
)

_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class HelperRuleError(ValueError):
    """A helper's name or description breaks a rule; the message is what the
    model (or the caller) is told."""


def validate_helper_name(raw: object) -> str:
    """*raw* as a helper name, or ``HelperRuleError``. Not trimmed: a name
    with a blank at either end is refused rather than silently changed."""
    if not isinstance(raw, str) or not raw:
        raise HelperRuleError("name is required: a plain file name such as 'parse_dxf.py'.")
    if len(raw) > ENVIRONMENT_HELPER_NAME_MAX_CHARS:
        raise HelperRuleError(
            f"name is too long ({len(raw)} characters); use at most "
            f"{ENVIRONMENT_HELPER_NAME_MAX_CHARS}."
        )
    if "/" in raw or "\\" in raw:
        raise HelperRuleError(
            "name must be a plain file name, not a path: no '/' or '\\'. Helpers all live "
            f"directly in {ENVIRONMENT_HELPERS_DIR}."
        )
    if ".." in raw:
        raise HelperRuleError("name must not contain '..'.")
    if not _NAME_RE.fullmatch(raw):
        raise HelperRuleError(
            "name may use only letters, digits, '_', '.' and '-', and must start with a "
            "letter, digit or '_' (for example 'parse_dxf.py')."
        )
    return raw


def validate_helper_description(raw: object) -> str:
    """The one-line description, trimmed; refused when blank, too long or
    spread over several lines."""
    if not isinstance(raw, str) or not raw.strip():
        raise HelperRuleError("description is required: one line saying what the helper does.")
    text = raw.strip()
    if any(c in text for c in "\r\n\x00  "):
        raise HelperRuleError("description must be one line.")
    if len(text) > ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS:
        raise HelperRuleError(
            f"description is too long ({len(text)} characters); use at most "
            f"{ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS}."
        )
    return text


def helper_path(name: str) -> str:
    """Where a helper lives inside a sandbox."""
    return f"{ENVIRONMENT_HELPERS_DIR}/{name}"


class _Versioned(Protocol):
    id: UUID
    updated_at: datetime


def helpers_digest(helpers: Iterable[_Versioned]) -> str:
    """A short digest of a scope's helpers (ids and last-change times, in id
    order): equal digests mean a sandbox holding them is current. The empty
    scope has a digest too."""
    parts = sorted(f"{h.id}:{h.updated_at.isoformat()}" for h in helpers)
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def referenced_helper_names(names: Iterable[str], *texts: str) -> set[str]:
    """The *names* some text in *texts* refers to by path (see the module
    docstring's last-used rule)."""
    haystack = "\n".join(texts)
    if "helpers/" not in haystack:
        return set()
    found: set[str] = set()
    for name in names:
        pattern = (
            r"(?:(?<![\w./-])|(?<=/work/)|(?<=\./))helpers/"
            + re.escape(name)
            + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
        )
        if re.search(pattern, haystack):
            found.add(name)
    return found


@dataclass(frozen=True)
class ListedHelper:
    name: str
    description: str


def listing_text(helpers: Sequence[ListedHelper], frame: Callable[[str], str] | None = None) -> str:
    """The block appended to an environment tool's description: the user's
    saved helpers for the run's persona, by path and one-line description.
    ``""`` when there are none. Per-user text: it must only ever be built for
    the run it describes (never cached across users or personas).

    *frame* wraps each description as employee/model-written content (the
    caller passes ``frame_employee_written``: a helper's description is text a
    model wrote, so it must not read as the prompt's own instruction). The
    block is capped at ``ENVIRONMENT_HELPER_LISTING_MAX_CHARS``; the lines
    past it collapse into one "... and N more helpers" line."""
    if not helpers:
        return ""
    frame = frame or (lambda text: text)
    ordered = sorted(helpers, key=lambda h: h.name.lower())
    header = (
        f"\n\nSaved helper scripts (this user's, kept for you on this persona; read-only "
        f"copies in {ENVIRONMENT_HELPERS_DIR}; run them instead of rewriting the code):\n"
    )
    lines: list[str] = []
    used = len(header)
    for index, h in enumerate(ordered):
        line = f"- {helper_path(h.name)}: {frame(' '.join(h.description.split()))}"
        if used + len(line) + 1 > ENVIRONMENT_HELPER_LISTING_MAX_CHARS:
            more = len(ordered) - index
            lines.append(f"- ... and {more} more helpers in {ENVIRONMENT_HELPERS_DIR}")
            break
        lines.append(line)
        used += len(line) + 1
    return header + "\n".join(lines)
