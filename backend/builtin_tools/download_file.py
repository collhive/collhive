"""``download_file``: hand the user a file (decision 2026-10-20).

The model writes a file's content (text, or base64 for a binary one) and the
user gets a persistent file card under the reply, with the file stored as an
attachment of the reply (the existing encrypted store) — never a
direct push, never an automatic download. The handler only VALIDATES and
hands the file to the turn's ``OutputCollector``; the owner of the turn
stores it with the reply (chat: ``backend/api/chat.py::_store_reply_files``,
automation: ``backend/automations/runner.py``), exactly as for a file an
execution environment delivers.

Checks, in order, each a ``BuiltinToolError`` the model reads and can act on:

1. the file name and ``extension`` (allowlist, ``media_types.ALLOWED_FILE_TYPES``);
2. ``content_type``, optional, derived from the extension — a different one
   is refused, never stored;
3. ``encoding``: ``text`` (UTF-8) or ``base64`` (a binary type requires it);
4. the SIZE LIMIT (the admin setting ``max_file_mb``, default 25), measured
   on the decoded bytes and checked BEFORE a base64 body is decoded (from its
   length) and before anything is collected or stored;
5. base64 strictly valid (ASCII whitespace is dropped first; any other
   character outside the alphabet, or bad padding, is refused), and a binary
   file's bytes must really be that format;
6. the turn's file budget (``OutputCollector``: 10 files, 64 MiB in all).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.builtin_tools.media_types import ALLOWED_FILE_TYPES, normalize_media_type
from backend.constants import (
    BUILTIN_DOWNLOAD_FILENAME_MAX_CHARS,
    BUILTIN_DOWNLOAD_MAX_FILE_MB_DEFAULT,
    BUILTIN_DOWNLOAD_MAX_FILE_MB_MAX,
    BUILTIN_DOWNLOAD_MAX_FILE_MB_MIN,
    BYTES_PER_MB,
)
from backend.db.constants import BuiltinTool
from backend.environments.context import DeliveredFile
from backend.environments.files import sanitize_filename
from backend.environments.sniff import sniff_media_type

_ASCII_WHITESPACE = re.compile(r"[ \t\r\n]+")
_EXTENSION = re.compile(r"[a-z0-9]{1,10}")


class DownloadFileSettings(BaseModel):
    """The admin-editable settings of ``download_file``."""

    model_config = ConfigDict(extra="forbid")

    max_file_mb: int = Field(
        default=BUILTIN_DOWNLOAD_MAX_FILE_MB_DEFAULT,
        ge=BUILTIN_DOWNLOAD_MAX_FILE_MB_MIN,
        le=BUILTIN_DOWNLOAD_MAX_FILE_MB_MAX,
        description="The largest file the tool hands out, in MB, measured on the decoded bytes.",
    )


def _mb(size: int) -> str:
    """*size* bytes as MB with one decimal, rounded UP (so an oversize file
    never reads as equal to its limit)."""
    tenths = -(-size * 10 // BYTES_PER_MB)
    return f"{tenths / 10:.1f}"


def _too_large(size: int, limit_mb: int) -> BuiltinToolError:
    return BuiltinToolError(f"file too large: {_mb(size)} MB, limit {limit_mb} MB")


def _file_name(filename: object, extension: str) -> str:
    if not isinstance(filename, str) or not filename.strip():
        raise BuiltinToolError("filename must be a non-empty string, e.g. 'report'.")
    base = sanitize_filename(filename, fallback="")
    # The model may pass 'report.csv' as filename: the extension is its own argument.
    if base.lower().endswith(f".{extension}"):
        base = base[: -(len(extension) + 1)]
    base = base.strip(" .")
    if not base:
        raise BuiltinToolError("filename must contain a name, e.g. 'report'.")
    if len(base) > BUILTIN_DOWNLOAD_FILENAME_MAX_CHARS:
        raise BuiltinToolError(
            f"filename is too long ({len(base)} characters); use at most "
            f"{BUILTIN_DOWNLOAD_FILENAME_MAX_CHARS}."
        )
    return f"{base}.{extension}"


def _extension(value: object) -> str:
    if not isinstance(value, str):
        raise BuiltinToolError("extension must be a string, e.g. 'csv'.")
    ext = value.strip().lstrip(".").lower()
    if not _EXTENSION.fullmatch(ext):
        raise BuiltinToolError(
            "extension must be letters and digits only, without a dot, e.g. 'csv'."
        )
    if ext not in ALLOWED_FILE_TYPES:
        raise BuiltinToolError(
            f"extension {ext!r} is not supported. "
            f"Supported: {', '.join(sorted(ALLOWED_FILE_TYPES))}."
        )
    return ext


def _decode_base64(content: str, limit_bytes: int, limit_mb: int) -> bytes:
    cleaned = _ASCII_WHITESPACE.sub("", content)
    # The decoded size is known from the length alone: refuse before decoding.
    padding = len(cleaned) - len(cleaned.rstrip("="))
    estimated = len(cleaned) // 4 * 3 - min(padding, 2)
    if estimated > limit_bytes:
        raise _too_large(estimated, limit_mb)
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BuiltinToolError(
            "content is not valid base64 (standard alphabet A-Za-z0-9+/ with = padding, "
            "no data: prefix). Send the file's bytes base64-encoded, or set "
            "encoding to 'text' for a text file."
        ) from exc
    return data


async def download_file(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    settings = ctx.settings
    assert isinstance(settings, DownloadFileSettings)
    limit_mb = settings.max_file_mb
    limit_bytes = limit_mb * BYTES_PER_MB

    ext = _extension(arguments.get("extension"))
    name = _file_name(arguments.get("filename"), ext)
    file_type = ALLOWED_FILE_TYPES[ext]

    declared = arguments.get("content_type")
    if declared is not None:
        if not isinstance(declared, str):
            raise BuiltinToolError("content_type must be a string, or left out.")
        if declared.strip() and normalize_media_type(declared) != file_type.media_type:
            raise BuiltinToolError(
                f"content_type {declared!r} does not match extension {ext!r} "
                f"({file_type.media_type}). Leave content_type out, or use "
                f"{file_type.media_type}."
            )

    encoding = arguments.get("encoding", "text")
    if encoding not in ("text", "base64"):
        raise BuiltinToolError("encoding must be 'text' or 'base64'.")
    if file_type.binary and encoding != "base64":
        raise BuiltinToolError(
            f"a .{ext} file is binary: send its bytes base64-encoded with encoding 'base64'."
        )

    content = arguments.get("content")
    if not isinstance(content, str):
        raise BuiltinToolError("content must be a string.")

    if encoding == "base64":
        data = _decode_base64(content, limit_bytes, limit_mb)
    else:
        # Characters never outnumber UTF-8 bytes: a long enough string is too
        # large before it is encoded.
        if len(content) > limit_bytes:
            raise _too_large(len(content), limit_mb)
        data = content.encode("utf-8")
    if len(data) > limit_bytes:
        raise _too_large(len(data), limit_mb)
    if not data:
        raise BuiltinToolError("content is empty; there is nothing to download.")

    if file_type.binary and sniff_media_type(data) not in file_type.sniffed_as:
        raise BuiltinToolError(
            f"the decoded content is not a valid .{ext} file ({file_type.media_type}); "
            "check the bytes you encoded."
        )

    collector = ctx.collector
    if collector is None:
        raise BuiltinToolError(
            "a file cannot be handed over here (no reply to attach it to). "
            "Put the content in your answer instead."
        )
    if collector.files_left() == 0:
        raise BuiltinToolError("too many files for one answer; put the rest in one archive.")
    if len(data) > collector.bytes_left():
        raise BuiltinToolError(
            f"file too large for this answer: {_mb(len(data))} MB, "
            f"{_mb(collector.bytes_left())} MB of file space left in this answer"
        )

    collector.files.append(DeliveredFile(name=name, media_type=file_type.media_type, data=data))
    return {
        "status": "delivered",
        "filename": name,
        "media_type": file_type.media_type,
        "size_bytes": len(data),
        "note": "The user sees a download card for this file under your reply; "
        "do not paste its content again.",
    }


def audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """*arguments* without the file's ``content``: the content is the user's
    data (a CSV of salaries, say) and must not sit in plaintext in the audit
    log, the trace stream or a later prompt. What remains identifies the call:
    the name, type and encoding, plus the content's length and SHA-256."""
    content = arguments.get("content")
    out = {k: v for k, v in arguments.items() if k != "content"}
    if isinstance(content, str):
        out["content_chars"] = len(content)
        out["content_sha256"] = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
    elif "content" in arguments:
        out["content_type_of_value"] = type(content).__name__
    return out


DOWNLOAD_FILE_SPEC = BuiltinToolSpec(
    name=BuiltinTool.DOWNLOAD_FILE,
    description=(
        "Give the user a file to download: write the file's full content and it appears as a "
        "download card under your reply (name, type, size, a Download button), stored with the "
        "conversation. Use it when the user asked for a file (a CSV, a report, a document) "
        "instead of pasting long content into the chat. 'filename' is the base name without "
        "the extension (e.g. 'report'), 'extension' one of the supported types "
        f"({', '.join(sorted(ALLOWED_FILE_TYPES))}). 'content_type' is optional: it is derived "
        "from the extension, and a different one is refused. Text files take the text as "
        "'content'; binary files (pdf, png, jpg, gif, webp, zip, gz, xlsx, docx, pptx) must "
        "set encoding 'base64' and send the bytes base64-encoded. A file over the admin's size "
        "limit is refused. The user must click the card to download; nothing downloads by itself."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": "The base name, without the extension (e.g. 'report').",
            },
            "extension": {
                "type": "string",
                "description": "The file type, without a dot (e.g. 'csv').",
            },
            "content": {
                "type": "string",
                "description": "The file's full content: text, or base64 if encoding is 'base64'.",
            },
            "content_type": {
                "type": "string",
                "description": "Optional media type; derived from the extension when left out.",
            },
            "encoding": {
                "type": "string",
                "enum": ["text", "base64"],
                "description": "How 'content' is encoded; defaults to 'text'.",
            },
        },
        "required": ["filename", "extension", "content"],
        "additionalProperties": False,
    },
    # Read-only: it only produces an artifact for the calling user.
    read_only=True,
    handler=download_file,
    settings_model=DownloadFileSettings,
    audit_arguments=audit_arguments,
)
