"""The file bridge of a service call.

A service reads and sends files through two calls of its ``context`` object
(``backend/service_runtime/README.md``), with no callback to CollHive: everything
a call may read travels in on its stdin, and everything it sent travels out in
its result document.

**Reading.** An argument whose value is exactly an ``<attachment:N>`` token (the
same whole-string rule as the generic MCP path, ``parse_attachment_token``) names
one of the conversation's own attachments that the turn offers: this turn's
uploads, and - when a live-selected persona attaches an execution environment or a
service (``conversation_files_allowed``) - the newest
``ENVIRONMENT_EARLIER_ATTACHMENTS_LISTED`` attachments of earlier messages
(uploads and delivered files), numbered after this turn's. Unlike an MCP tool,
a service does NOT get the bytes substituted into the argument: the argument
stays the token string, and the decrypted bytes go in a files map keyed by token
(``files_payload``) that
``context.read_file(token)`` reads. The attachment is read through the same
owner- and conversation-scoped query ``import_attachment`` uses
(``environment_files.read_conversation_attachment``), after the access check, so
another employee's or another conversation's file is refused before dispatch.
It needs no running environment. An automation run has no conversation and so no
attachments.

**Sending.** The files a successful call sent are validated (``parse_sent_files``)
and delivered (``deliver``) into the turn's ``OutputCollector`` - the same
pipeline as the built-in ``download_file`` and an environment's ``/work/out`` -
so the owner of the turn stores them with the reply (chat) or the run
(automation) as ``sandbox_output`` attachments. A file is refused, and then
NOTHING is delivered, when it breaks a limit: a call's own
(``SERVICE_CALL_FILES_*``) or what is left of the turn's
(``ENVIRONMENT_OUTPUT_MAX_FILES`` / ``ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES``). The
media type is sniffed from the bytes, never taken from the service (a declared
type only refines a plain-text sniff to a passive text type).

File bytes are in no log, trace, audit row, result shown to the model or the
Admin Assistant: records carry names, sizes and types only. Pure apart from
``resolve_input_files``'s one database read.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic_ai import ModelRetry

from backend.constants import (
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_OUTPUT_MAX_FILES,
    ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES,
    SERVICE_CALL_FILE_NAME_IN_ERROR_MAX_CHARS,
    SERVICE_CALL_FILES_MAX_BYTES,
    SERVICE_CALL_FILES_MAX_COUNT,
)
from backend.conversations.attachments import (
    AttachmentRef,
    parse_attachment_token,
    unknown_token_refusal,
)
from backend.environments.context import DeliveredFile, OutputCollector
from backend.environments.files import human_size, sanitize_filename
from backend.environments.sniff import OCTET_STREAM, sniff_media_type

#: The per-file limit of a sent file: the generic limit, or the call's.
SENT_FILE_MAX_BYTES = min(ENVIRONMENT_FILE_MAX_BYTES, SERVICE_CALL_FILES_MAX_BYTES)

# Passive text types a service may name for a file the sniff only calls
# `text/plain` (a CSV is indistinguishable from any text by its bytes). Active
# types (html, svg, xml, js, css) are deliberately absent: they are only ever
# what the bytes say.
_REFINABLE_TEXT_TYPES = frozenset(
    {
        "text/csv",
        "text/markdown",
        "text/tab-separated-values",
        "application/yaml",
        "text/calendar",
        "application/sql",
        "text/x-python",
    }
)
_PLAIN = "text/plain"


class SentFilesRefused(Exception):
    """The files a call sent break a limit or are malformed; ``str()`` is the
    model-facing reason (names sanitised and clipped). Nothing is delivered."""


# --- reading ----------------------------------------------------------------------------


def _mb(size: int) -> str:
    return human_size(size)


@dataclass(frozen=True)
class InputFile:
    """One attachment a call may read: the token its argument holds and the
    decrypted bytes (never in ``repr``)."""

    token: str
    name: str
    media_type: str
    data: bytes = field(repr=False)

    @property
    def size(self) -> int:
        return len(self.data)


def token_arguments(arguments: dict[str, Any]) -> dict[str, int]:
    """The arguments whose value is exactly an ``<attachment:N>`` token:
    ``{argument name: N}``."""
    found: dict[str, int] = {}
    for name, value in arguments.items():
        index = parse_attachment_token(value)
        if index is not None:
            found[name] = index
    return found


def find_ref(key: str, token: str, refs: list[AttachmentRef] | None) -> AttachmentRef:
    """The turn's attachment *token* names, else ``ModelRetry`` with the same
    refusal the generic MCP path gives."""
    index = parse_attachment_token(token)
    for ref in refs or []:
        if ref.index == index:
            return ref
    raise ModelRetry(unknown_token_refusal(key, token, refs))


def check_input_budget(taken: list[InputFile], token: str, name: str, size: int) -> None:
    """``ModelRetry`` when reading a file of *size* bytes would take the call's
    files over ``SERVICE_CALL_FILES_MAX_BYTES``."""
    if size + sum(f.size for f in taken) > SERVICE_CALL_FILES_MAX_BYTES:
        raise ModelRetry(
            f"{token} ({_clip_name(name)}, {_mb(size)}) is over the "
            f"{_mb(SERVICE_CALL_FILES_MAX_BYTES)} of files a service tool can read in one "
            "call. Use a smaller file."
        )


async def resolve_input_files(
    arguments: dict[str, Any],
    refs: list[AttachmentRef] | None,
    *,
    conversation_id: UUID | None,
    user_id: UUID,
) -> list[InputFile]:
    """The files the call's token arguments name, in argument order, each once.
    Every refusal is a ``ModelRetry`` naming the argument (an unknown token, a
    file that is not this conversation's, a size over the call's budget).
    Called after the access check and before the call is dispatched."""
    # Imported here: the service layer pulls in the database.
    from backend.services import environment_files

    taken: list[InputFile] = []
    seen: set[str] = set()
    for key in token_arguments(arguments):
        token = arguments[key]
        if token in seen:
            continue
        ref = find_ref(key, token, refs)
        data: bytes | None = None
        name = ref.filename or "attachment"
        media_type = ref.media_type
        if ref.attachment_id is not None and conversation_id is not None:
            stored = await environment_files.read_conversation_attachment(
                conversation_id=conversation_id, user_id=user_id, attachment_id=ref.attachment_id
            )
            if stored is None:
                raise ModelRetry(
                    f"Argument {key!r} references {token!r}, which is not an attachment of this "
                    "conversation."
                )
            data, name, media_type = stored.data, stored.filename or name, stored.media_type
        elif ref.attachment_id is None and ref.data_available:
            data = ref.data
        if data is None:
            raise ModelRetry(
                f"Argument {key!r} references {token!r}, a file this tool cannot read here."
            )
        check_input_budget(taken, token, name, len(data))
        seen.add(token)
        taken.append(InputFile(token=token, name=name, media_type=media_type, data=data))
    return taken


def files_payload(files: list[InputFile]) -> dict[str, dict[str, Any]]:
    """The ``files`` map of the call's stdin document, keyed by token."""
    return {
        f.token: {
            "name": f.name,
            "content_type": f.media_type,
            "size": f.size,
            "data": base64.b64encode(f.data).decode("ascii"),
        }
        for f in files
    }


def files_read_summary(files: list[InputFile]) -> list[dict[str, Any]]:
    """What a record may hold about the files a call could read: the token, the
    name and the size."""
    return [{"token": f.token, "name": f.name, "size": f.size} for f in files]


# --- sending ----------------------------------------------------------------------------


def _clip_name(name: object) -> str:
    text = sanitize_filename(name if isinstance(name, str) else "", fallback="file")
    if len(text) > SERVICE_CALL_FILE_NAME_IN_ERROR_MAX_CHARS:
        text = text[: SERVICE_CALL_FILE_NAME_IN_ERROR_MAX_CHARS - 1] + "…"
    return text


def _refused(name: object, reason: str) -> SentFilesRefused:
    return SentFilesRefused(f"{_clip_name(name)!r}: {reason}")


def _decoded_size_estimate(encoded: str) -> int:
    padding = len(encoded) - len(encoded.rstrip("="))
    return len(encoded) // 4 * 3 - min(padding, 2)


def _stored_media_type(data: bytes, declared: str | None) -> str:
    sniffed = sniff_media_type(data)
    if sniffed == _PLAIN and declared:
        base = declared.split(";", 1)[0].strip().lower()
        if base in _REFINABLE_TEXT_TYPES:
            return base
    return sniffed or OCTET_STREAM


def parse_sent_files(raw: Any) -> list[DeliveredFile]:
    """The ``files`` part of an ``ok`` result document as ``DeliveredFile``s:
    each entry an object with a string ``name``, a base64 ``data`` (and
    optionally a string ``content_type``), within the call's own limits - at
    most ``SERVICE_CALL_FILES_MAX_COUNT`` files, ``SENT_FILE_MAX_BYTES`` each and
    ``SERVICE_CALL_FILES_MAX_BYTES`` in all. The document is written by the
    service's code, so nothing in it is trusted. ``SentFilesRefused`` otherwise."""
    if not isinstance(raw, list):
        raise SentFilesRefused("the files of the result are not a list.")
    if len(raw) > SERVICE_CALL_FILES_MAX_COUNT:
        raise SentFilesRefused(
            f"a call can send at most {SERVICE_CALL_FILES_MAX_COUNT} files, "
            f"this one sent {len(raw)}."
        )
    out: list[DeliveredFile] = []
    total = 0
    for entry in raw:
        if not isinstance(entry, dict):
            raise SentFilesRefused("a file of the result is not an object.")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SentFilesRefused("a file has no name.")
        encoded = entry.get("data")
        if not isinstance(encoded, str):
            raise _refused(name, "its data is not base64 text.")
        declared = entry.get("content_type")
        if declared is not None and not isinstance(declared, str):
            raise _refused(name, "its content_type is not a string.")
        estimate = _decoded_size_estimate(encoded)
        if estimate > SENT_FILE_MAX_BYTES:
            raise _refused(
                name,
                f"over the {_mb(SENT_FILE_MAX_BYTES)} limit for one file (about {_mb(estimate)}).",
            )
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise _refused(name, "its data is not valid base64.") from None
        if len(data) > SENT_FILE_MAX_BYTES:
            raise _refused(name, f"over the {_mb(SENT_FILE_MAX_BYTES)} limit for one file.")
        total += len(data)
        if total > SERVICE_CALL_FILES_MAX_BYTES:
            raise _refused(
                name, f"takes the call's files over the {_mb(SERVICE_CALL_FILES_MAX_BYTES)} limit."
            )
        out.append(
            DeliveredFile(
                name=sanitize_filename(name),
                media_type=_stored_media_type(data, declared),
                data=data,
            )
        )
    return out


def deliver(files: list[DeliveredFile], collector: OutputCollector | None) -> list[DeliveredFile]:
    """Add *files* to the turn's *collector*, all or none: ``SentFilesRefused``
    naming the first file that does not fit what is left of the turn's budget
    (files, bytes), or when there is no collector (a call outside a turn or an
    automation step has nowhere to put a file). Returns *files*."""
    if not files:
        return []
    if collector is None:
        raise SentFilesRefused("there is nowhere to deliver files in this call.")
    files_left = collector.files_left()
    bytes_left = collector.bytes_left()
    for index, f in enumerate(files):
        if index >= files_left:
            raise _refused(f.name, f"no more than {ENVIRONMENT_OUTPUT_MAX_FILES} files per answer.")
        if f.size > bytes_left:
            raise _refused(
                f.name, f"over the {_mb(ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES)} total per answer."
            )
        bytes_left -= f.size
    collector.files.extend(files)
    return files


def sent_summary(files: list[DeliveredFile]) -> list[dict[str, Any]]:
    """What a record may hold about the files a call sent: name, size and type."""
    return [{"name": f.name, "size": f.size, "content_type": f.media_type} for f in files]


def delivery_note(files: list[DeliveredFile]) -> str:
    """The sentence the model reads after a call whose files were delivered."""
    listed = ", ".join(f"{f.name} ({human_size(f.size)})" for f in files)
    return f"Delivered to the user with your answer: {listed}."
