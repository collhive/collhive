"""File-name rules for files that cross into and out of a sandbox.

Pure (no database, no I/O). A name that comes from outside the sandbox (an
employee's attachment) or from inside it (a file the model wrote to
``/work/out``) is untrusted text: it ends up as a path inside ``/work/in``
and as a stored file name the clients show and offer as a download name.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Iterable

from backend.constants import (
    ENVIRONMENT_FILENAME_MAX_BYTES,
    ENVIRONMENT_IN_DIR,
)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DOT_RUNS = re.compile(r"\.{2,}")
# Dashes (and the blanks between them) at the start: "-- -x" must not leave "-x".
_LEADING_DASHES = re.compile(r"^[\s-]+")
FALLBACK_NAME = "file"


def _cut_bytes(text: str, limit: int) -> str:
    """*text* cut to at most *limit* UTF-8 bytes, never inside a character."""
    return text.encode()[:limit].decode(errors="ignore")


def sanitize_filename(raw: str | None, *, fallback: str = FALLBACK_NAME) -> str:
    """*raw* reduced to one safe file name: the part after the last ``/`` or
    ``\\`` (so no directory), without NUL or other control characters, without
    ``..`` (runs of dots collapse to one), without leading dashes (a name
    must never read as an option to a program the model runs on it), at most
    ``ENVIRONMENT_FILENAME_MAX_BYTES`` UTF-8 bytes with the extension kept.
    ``fallback`` when nothing is left."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _CONTROL_CHARS.sub("", name)
    # Unicode format characters (category Cf: bidi overrides such as U+202E,
    # zero-width joiners) can make "gnp.exe" display as "exe.png".
    name = "".join(c for c in name if unicodedata.category(c) != "Cf")
    name = _DOT_RUNS.sub(".", name).strip()
    name = _LEADING_DASHES.sub("", name)
    if name in ("", "."):
        return fallback
    if len(name.encode()) > ENVIRONMENT_FILENAME_MAX_BYTES:
        stem, ext = posixpath.splitext(name)
        if len(ext.encode()) > ENVIRONMENT_FILENAME_MAX_BYTES // 4:
            ext = _cut_bytes(ext, ENVIRONMENT_FILENAME_MAX_BYTES // 4)
        name = _cut_bytes(stem, ENVIRONMENT_FILENAME_MAX_BYTES - len(ext.encode())) + ext
    return name


def dedupe_name(name: str, taken: Iterable[str]) -> str:
    """*name* if no name in *taken* equals it, else ``stem (2).ext``,
    ``stem (3).ext``, ... — the first free one. Case-sensitive, like the
    sandbox's filesystem."""
    used = set(taken)
    if name not in used:
        return name
    stem, ext = posixpath.splitext(name)
    counter = 2
    while True:
        candidate = f"{stem} ({counter}){ext}"
        if candidate not in used:
            return candidate
        counter += 1


def in_path(name: str) -> str:
    """The absolute path ``/work/in/<name>`` of an already sanitised *name*."""
    return f"{ENVIRONMENT_IN_DIR}/{name}"


def human_size(size: int) -> str:
    """``12 KB`` / ``1.2 MB`` — the form the model-facing notes and the
    attachment marker use."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return (
                f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}".replace(".0 ", " ")
            )
        value /= 1024
    return f"{size} B"
