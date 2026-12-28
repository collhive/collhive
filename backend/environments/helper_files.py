"""Helper files of a workspace or a service: the one validator and the shared helpers.

A helper file is ``{path, content, executable}``: a small UTF-8 text file that belongs to a
definition (a shared script, a Python or Node module, a config). It lives in CollHive, is edited in
Studio and by the Studio Assistant, and is placed where the definition's code runs:

- a **workspace**: ``/opt/collhive/definition/<path>`` in the image (root-owned, mode 0444, or
  0555 when executable), copied in with the build context and part of the image hash;
- a **service**: beside its entry file under ``/work``, written together with the code when the
  container starts, and part of the revision's source hash.

This module imports nothing from the rest of CollHive but the constants, so the importers (zip,
source), the admin API, the Studio Assistant and the image build all use the same rules. A refusal
is a ``HelperFileError`` naming the file and the rule. The database CHECK (migration 0216) bounds
the shape and the count; the byte limits, the case-insensitive uniqueness and the folder rule are
checked here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from backend.constants import (
    DEFINITION_README_FILE,
    DEFINITION_YAML_FILE,
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    HELPER_FILES_MAX_TOTAL_BYTES,
    HELPER_FILES_MAX_WIRE_BYTES,
    HELPER_PATH_MAX_LENGTH,
    HELPER_PATH_MAX_SEGMENTS,
    SERVICE_SOURCE_FILE_NODE,
    SERVICE_SOURCE_FILE_PYTHON,
)

#: One path segment: letters, digits, ``.``, ``_`` and ``-``, not starting with a ``.`` (so no
#: ``.``, no ``..``, no hidden file, and CollHive's own ``.collhive-write-*`` files stay out).
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")

#: The names a helper may never take, at the top of the folder (compared case-insensitively):
#: the definition's own files. A service adds its entry file (``reserved_for_runtime``).
RESERVED_NAMES = (DEFINITION_YAML_FILE, DEFINITION_README_FILE)


@dataclass
class HelperFileError(ValueError):
    """A helper file the rules refuse. ``path`` is the file (None for a rule about the whole
    list), ``rule`` a short code and ``message`` one sentence naming the file and the rule."""

    path: str | None
    rule: str
    message: str

    def __str__(self) -> str:
        return self.message


def _clip(path: object) -> str:
    text = path if isinstance(path, str) else repr(path)
    return text if len(text) <= 80 else text[:79] + "…"


def _refuse(path: object, rule: str, reason: str) -> HelperFileError:
    shown = _clip(path)
    return HelperFileError(shown, rule, f"Helper file {shown!r}: {reason}")


def reserved_for_runtime(runtime: str | None) -> tuple[str, ...]:
    """The names a service's helper may not take: its entry file (a workspace has none)."""
    if runtime is None:
        return ()
    return (SERVICE_SOURCE_FILE_NODE,) if runtime == "node" else (SERVICE_SOURCE_FILE_PYTHON,)


def check_path(path: object, *, reserved: Collection[str] = ()) -> str:
    """*path* when it is a valid helper path, else a ``HelperFileError``.

    Relative and ``/``-separated; segments of ``[A-Za-z0-9._-]`` with no empty, ``.`` or ``..``
    segment and none starting with ``.``; at most ``HELPER_PATH_MAX_SEGMENTS`` segments and
    ``HELPER_PATH_MAX_LENGTH`` characters; never one of the definition's own file names (nor, for
    a service, its entry file) at the top, whatever the case."""
    if not isinstance(path, str) or not path:
        raise _refuse(path, "path_invalid", "the path is empty.")
    if len(path) > HELPER_PATH_MAX_LENGTH:
        raise _refuse(
            path, "path_invalid", f"the path is longer than {HELPER_PATH_MAX_LENGTH} characters."
        )
    if path.startswith("/"):
        raise _refuse(path, "path_invalid", "the path must be relative (no leading '/').")
    segments = path.split("/")
    if len(segments) > HELPER_PATH_MAX_SEGMENTS:
        raise _refuse(
            path,
            "path_invalid",
            f"the path has more than {HELPER_PATH_MAX_SEGMENTS} folders and file name.",
        )
    for segment in segments:
        if not segment:
            raise _refuse(
                path, "path_invalid", "the path has an empty segment ('//' or a final '/')."
            )
        if segment in (".", ".."):
            raise _refuse(path, "path_invalid", f"the path has a {segment!r} segment.")
        if segment.startswith("."):
            raise _refuse(path, "path_invalid", "a name in the path starts with '.'.")
        if not _SEGMENT_RE.fullmatch(segment):
            raise _refuse(
                path,
                "path_invalid",
                "names use only letters, digits, '.', '_' and '-' ('/' separates folders).",
            )
    # The definition's own file names only as a whole path; the service's ENTRY file also as the
    # first folder (``service.py/x.txt`` would need the entry file to be a folder: the write of
    # the helper would fail on every extraction).
    if len(segments) == 1 and path.lower() in {n.lower() for n in RESERVED_NAMES}:
        raise _refuse(path, "path_reserved", "that name belongs to the definition itself.")
    if segments[0].lower() in {n.lower() for n in reserved}:
        raise _refuse(path, "path_reserved", "that name belongs to the service's own code.")
    return path


def content_bytes(path: str, content: object) -> bytes:
    """The UTF-8 bytes of a helper's *content*, or a ``HelperFileError`` when it is not text
    (not a string, a NUL byte, or characters that cannot be encoded) or over the per-file cap."""
    if not isinstance(content, str):
        raise _refuse(path, "not_text", "the content must be text.")
    if "\x00" in content:
        raise _refuse(path, "not_text", "only text is allowed: the content has a NUL byte.")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _refuse(path, "not_text", "only UTF-8 text is allowed.") from exc
    if len(data) > HELPER_FILE_MAX_BYTES:
        raise _refuse(
            path,
            "file_too_large",
            f"the file is {len(data)} bytes; at most {HELPER_FILE_MAX_BYTES // 1024} KiB.",
        )
    return data


def decode_text(path: str, data: bytes) -> str:
    """The text of the bytes of a helper read from a file, or a ``HelperFileError`` naming the file
    when they are binary (a NUL byte) or not UTF-8. The size is checked too."""
    if b"\x00" in data:
        raise _refuse(path, "not_text", "only text is allowed: the file has a NUL byte (binary).")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _refuse(
            path, "not_text", "only UTF-8 text is allowed: the file is not UTF-8."
        ) from exc
    content_bytes(path, text)
    return text


def check_path_set(paths: Sequence[str], *, reserved: Collection[str] = ()) -> None:
    """Every path valid (``check_path``), unique ignoring case, and none the folder of another
    (``a`` and ``a/b``), or a ``HelperFileError``. The list's own size is not judged here."""
    seen: dict[str, str] = {}
    for path in paths:
        check_path(path, reserved=reserved)
        folded = path.lower()
        if folded in seen:
            raise _refuse(
                path,
                "duplicate",
                f"the path is already used by {seen[folded]!r} (paths are compared ignoring case).",
            )
        seen[folded] = path
    folders = {
        "/".join(parts[:i])
        for path in seen
        for parts in [path.split("/")]
        for i in range(1, len(parts))
    }
    for folded, path in seen.items():
        if folded in folders:
            raise _refuse(
                path, "folder_conflict", "the path is also a folder of another helper file."
            )


def too_many(count: int) -> HelperFileError:
    return HelperFileError(
        None,
        "too_many",
        f"At most {HELPER_FILES_MAX_COUNT} helper files are allowed ({count} given).",
    )


def too_large_in_all(total: int) -> HelperFileError:
    return HelperFileError(
        None,
        "total_too_large",
        f"The helper files hold {total} bytes in all; at most "
        f"{HELPER_FILES_MAX_TOTAL_BYTES // 1024} KiB.",
    )


def check_helpers(
    helpers: Iterable[Mapping[str, Any]], *, reserved: Collection[str] = ()
) -> list[dict[str, Any]]:
    """The helper list, validated and normalised (``path``, ``content``, ``executable``; sorted
    by path), or a ``HelperFileError``.

    At most ``HELPER_FILES_MAX_COUNT`` files and ``HELPER_FILES_MAX_TOTAL_BYTES`` in all; every
    path valid (``check_path``) and unique ignoring case; no file at the same path as another's
    folder (``a`` and ``a/b``); every content text within the per-file cap."""
    entries = list(helpers)
    if len(entries) > HELPER_FILES_MAX_COUNT:
        raise too_many(len(entries))
    out: list[dict[str, Any]] = []
    total = 0
    for entry in entries:
        path = check_path(entry.get("path"), reserved=reserved)
        executable = entry.get("executable", False)
        if not isinstance(executable, bool):
            raise _refuse(path, "executable_invalid", "executable must be true or false.")
        total += len(content_bytes(path, entry.get("content")))
        out.append({"path": path, "content": entry["content"], "executable": executable})
    check_path_set([e["path"] for e in out], reserved=reserved)
    if total > HELPER_FILES_MAX_TOTAL_BYTES:
        raise too_large_in_all(total)
    result = sorted(out, key=lambda e: e["path"])
    wire = wire_bytes(result)
    if wire > HELPER_FILES_MAX_WIRE_BYTES:
        raise HelperFileError(
            None,
            "total_too_large",
            f"The helper files take {wire} bytes once escaped for the sandbox runner; at most "
            f"{HELPER_FILES_MAX_WIRE_BYTES // 1024} KiB (control characters escape to six bytes "
            "each).",
        )
    return result


def wire_bytes(helpers: Iterable[Mapping[str, Any]]) -> int:
    """The size of the helper list as the runner client serialises it (JSON, compact separators,
    ``ensure_ascii=False``): what counts against the runner's request cap."""
    return len(
        json.dumps(
            [
                {"path": h["path"], "content": h["content"], "executable": h.get("executable")}
                for h in helpers
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def total_bytes(helpers: Iterable[Mapping[str, Any]]) -> int:
    return sum(len(str(h["content"]).encode("utf-8")) for h in helpers)


def sha256_of(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def helpers_payload(helpers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What a hash covers: each file's path, the sha256 of its content and its executable flag,
    sorted by path (the order a list was saved in never changes a hash)."""
    return sorted(
        (
            {
                "path": h["path"],
                "sha256": sha256_of(h["content"]),
                "executable": bool(h.get("executable", False)),
            }
            for h in helpers
        ),
        key=lambda e: e["path"],
    )


def summary(helpers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The list without the contents: path, size in bytes, sha256, executable (what a listing
    shows)."""
    return [
        {
            "path": h["path"],
            "size": len(str(h["content"]).encode("utf-8")),
            "sha256": sha256_of(h["content"]),
            "executable": bool(h.get("executable", False)),
        }
        for h in sorted(helpers, key=lambda e: e["path"])
    ]


def refusal_field(error: HelperFileError, helpers: Sequence[Mapping[str, Any]]) -> str:
    """The field a refusal names: ``helper_files[2]`` for a file in *helpers*, else
    ``helper_files``."""
    if error.path is not None:
        for index, entry in enumerate(helpers):
            if _clip(entry.get("path")) == error.path:
                return f"helper_files[{index}]"
    return "helper_files"


def refusal_code(error: HelperFileError) -> str:
    """The closed refusal code of an error (``helper_<rule>``)."""
    return f"helper_{error.rule}"


#: Every code ``refusal_code`` gives (the environments' and services' refusal code lists hold them).
REFUSAL_CODES = (
    "helper_path_invalid",
    "helper_path_reserved",
    "helper_not_text",
    "helper_file_too_large",
    "helper_total_too_large",
    "helper_too_many",
    "helper_duplicate",
    "helper_folder_conflict",
    "helper_executable_invalid",
)


def card_text(helpers: Iterable[Any]) -> str:
    """The helper list as a confirm card shows it: path, size, the first 12 characters of the
    sha256 and the executable flag of each file, never the content. *helpers*: dicts or models,
    with ``content`` (a list being written) or ``size`` and ``sha256`` (a stored summary)."""
    parts = []
    for h in helpers:

        def get(key: str, h: Any = h) -> Any:
            return h.get(key) if isinstance(h, Mapping) else getattr(h, key, None)

        content = get("content")
        size = len(content.encode("utf-8")) if content is not None else get("size")
        digest = sha256_of(content) if content is not None else get("sha256")
        parts.append(
            f"{get('path')} · {size} bytes · {str(digest)[:12]}"
            + (" · executable" if get("executable") else "")
        )
    return "; ".join(sorted(parts)) or "none"


def audit_summary(helpers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The helper list as an audit row records it: path, size, sha256 and executable flag of each
    file, never the content (up to 1 MiB of text does not belong in an audit row)."""
    return [
        {
            "path": h["path"],
            "size": len(str(h["content"]).encode("utf-8")),
            "sha256": sha256_of(h["content"]),
            "executable": bool(h.get("executable", False)),
        }
        for h in sorted(helpers, key=lambda e: e["path"])
    ]
