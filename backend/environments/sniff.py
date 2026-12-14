"""Media-type sniffing for files a sandbox hands back.

A file the model wrote to ``/work/out`` has whatever name the model chose, so
its extension says nothing about what it is. The media type recorded with the
stored file, and so the headers the download route sends, comes from the
file's **bytes** only. Pure (no I/O); no sniffing library is a dependency of
this repo, so this is a small magic-number table for the common types, with
``application/octet-stream`` as the fallback.

Two helpers decide how a type may be shown:

- ``INLINE_SAFE_MEDIA_TYPES`` — the raster images a browser can show inline
  without running anything. SVG, HTML and every other active format are
  deliberately NOT in it: the download route serves them as an attachment.
- ``is_inline_safe`` — membership in that set.
"""

from __future__ import annotations

import json

OCTET_STREAM = "application/octet-stream"

#: Raster images shown inline (png, jpeg, webp, gif). Nothing else is ever
#: served inline: SVG and HTML can run script, PDF viewers differ per client.
INLINE_SAFE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)

# (offset, magic bytes, media type), checked in order.
_MAGIC: tuple[tuple[int, bytes, str], ...] = (
    (0, b"\x89PNG\r\n\x1a\n", "image/png"),
    (0, b"\xff\xd8\xff", "image/jpeg"),
    (0, b"GIF87a", "image/gif"),
    (0, b"GIF89a", "image/gif"),
    (0, b"%PDF-", "application/pdf"),
    (0, b"PK\x03\x04", "application/zip"),
    (0, b"PK\x05\x06", "application/zip"),
    (0, b"\x1f\x8b", "application/gzip"),
    (0, b"BZh", "application/x-bzip2"),
    (0, b"\xfd7zXZ\x00", "application/x-xz"),
    (0, b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed"),
    (0, b"Rar!\x1a\x07", "application/vnd.rar"),
    (0, b"BM", "image/bmp"),
    (0, b"II*\x00", "image/tiff"),
    (0, b"MM\x00*", "image/tiff"),
    (0, b"\x00\x00\x01\x00", "image/vnd.microsoft.icon"),
    (0, b"OggS", "audio/ogg"),
    (0, b"fLaC", "audio/flac"),
    (0, b"ID3", "audio/mpeg"),
    (0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/x-ole-storage"),
    (0, b"SQLite format 3\x00", "application/vnd.sqlite3"),
    (0, b"glTF", "model/gltf-binary"),
    (0, b"AC10", "image/vnd.dwg"),
    (0, b"{\\rtf", "application/rtf"),
    (0, b"\x7fELF", "application/x-executable"),
    (257, b"ustar", "application/x-tar"),
    (4, b"ftyp", "video/mp4"),
)

_TEXT_PROBE_BYTES = 8192
# Only a small file is parsed to tell JSON from other text.
_JSON_PROBE_MAX_BYTES = 1024 * 1024


def _looks_like_text(head: bytes) -> bool:
    if not head or b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A multi-byte character cut by the probe's end is still text.
        if exc.start < len(head) - 4:
            return False
    return True


def sniff_media_type(data: bytes) -> str:
    """The media type of *data*, from its bytes alone.

    Binary formats are matched by their magic numbers; RIFF containers by
    their form type (webp, wav, avi); text by what it starts with (SVG, HTML,
    XML, JSON) and otherwise ``text/plain`` when it decodes as UTF-8 with no
    NUL byte; anything else is ``application/octet-stream``. An SVG or HTML
    file is reported as exactly that — the point is that the download route
    then refuses to show it inline.
    """
    head = data[:_TEXT_PROBE_BYTES]
    if head[:4] == b"RIFF" and len(head) >= 12:
        form = head[8:12]
        if form == b"WEBP":
            return "image/webp"
        if form == b"WAVE":
            return "audio/wav"
        if form == b"AVI ":
            return "video/x-msvideo"
    for offset, magic, media_type in _MAGIC:
        if head[offset : offset + len(magic)] == magic:
            return media_type
    if _looks_like_text(head):
        text = head.decode("utf-8", errors="ignore").lstrip("﻿ \t\r\n").lower()
        if text.startswith("<svg") or ("<svg" in text[:1024] and text.startswith("<?xml")):
            return "image/svg+xml"
        if text.startswith(("<!doctype html", "<html")) or "<html" in text[:1024]:
            return "text/html"
        if text.startswith("<?xml"):
            return "application/xml"
        if text.startswith(("{", "[")) and len(data) <= _JSON_PROBE_MAX_BYTES:
            try:
                json.loads(data.decode("utf-8"))
                return "application/json"
            except (ValueError, UnicodeDecodeError):
                pass
        return "text/plain"
    return OCTET_STREAM


def is_inline_safe(media_type: str) -> bool:
    """Whether a download of this type may be shown inline (raster images only)."""
    return media_type in INLINE_SAFE_MEDIA_TYPES
