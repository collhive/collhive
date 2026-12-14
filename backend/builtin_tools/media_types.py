"""The file types ``download_file`` hands out (decision 2026-10-20).

A fixed allowlist in code: extension -> media type. An extension not here is
refused, and so is a ``content_type`` that disagrees with the extension's
type, so the type the file is stored (and served) under is never the
model's free choice. Pure (no database, no I/O).

``binary`` marks the types whose bytes cannot be text: they require
``encoding: "base64"`` and their decoded bytes must really be that format
(the leading magic number, via ``backend.environments.sniff``), so a PNG
that is not one is refused rather than stored under a lying name.

How a file is SERVED does not depend on this table: the download route
(``backend/api/conversations.py::download_attachment``) serves every type
outside ``ATTACHMENT_DOWNLOAD_SAFE_MEDIA_TYPES`` as
``application/octet-stream`` with ``Content-Disposition: attachment`` and
``X-Content-Type-Options: nosniff`` — so html, svg, xml and js, which are
here because people ask for them, can never be shown or run inline.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FileType:
    media_type: str
    binary: bool
    #: ``sniff_media_type`` results that confirm the bytes (binary types only).
    sniffed_as: frozenset[str] = frozenset()


_ZIP = frozenset({"application/zip"})


def _text(media_type: str) -> FileType:
    return FileType(media_type, binary=False)


def _binary(media_type: str, sniffed_as: str | frozenset[str]) -> FileType:
    sniffed = frozenset({sniffed_as}) if isinstance(sniffed_as, str) else sniffed_as
    return FileType(media_type, binary=True, sniffed_as=sniffed)


#: extension (lower case, no dot) -> its type.
ALLOWED_FILE_TYPES: dict[str, FileType] = {
    # Text.
    "txt": _text("text/plain"),
    "log": _text("text/plain"),
    "md": _text("text/markdown"),
    "csv": _text("text/csv"),
    "tsv": _text("text/tab-separated-values"),
    "json": _text("application/json"),
    "xml": _text("application/xml"),
    "yaml": _text("application/yaml"),
    "yml": _text("application/yaml"),
    "html": _text("text/html"),
    "htm": _text("text/html"),
    "svg": _text("image/svg+xml"),
    "css": _text("text/css"),
    "js": _text("text/javascript"),
    "sql": _text("application/sql"),
    "py": _text("text/x-python"),
    "ics": _text("text/calendar"),
    # Binary (base64 only).
    "pdf": _binary("application/pdf", "application/pdf"),
    "png": _binary("image/png", "image/png"),
    "jpg": _binary("image/jpeg", "image/jpeg"),
    "jpeg": _binary("image/jpeg", "image/jpeg"),
    "gif": _binary("image/gif", "image/gif"),
    "webp": _binary("image/webp", "image/webp"),
    "zip": _binary("application/zip", _ZIP),
    "gz": _binary("application/gzip", "application/gzip"),
    "xlsx": _binary("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _ZIP),
    "docx": _binary(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document", _ZIP
    ),
    "pptx": _binary(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation", _ZIP
    ),
}


def normalize_media_type(value: str) -> str:
    """*value* lower-cased, without parameters (``text/CSV; charset=utf-8``
    -> ``text/csv``)."""
    return value.split(";", 1)[0].strip().lower()
