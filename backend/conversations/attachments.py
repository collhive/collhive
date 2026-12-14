"""Server-side helpers for message attachments: media-type classification,
the ``<attachment:N>`` token and the per-turn ``AttachmentRef``.  Dependency-free
(no DB, no I/O).  Size and type limits of an upload are enforced by the upload
route (``backend/api/conversations.py``)."""

import re
from dataclasses import dataclass
from uuid import UUID

from backend.constants import (
    ALLOWED_DOCUMENT_MEDIA_TYPES,
    ALLOWED_IMAGE_MEDIA_TYPES,
    ATTACHMENT_TOKEN_FORMAT,
)
from backend.db.constants import Modality


def modality_for_media_type(media_type: str) -> Modality | None:
    """Return the :class:`~backend.db.constants.Modality` for a given MIME type.

    ``image/*`` types → :attr:`Modality.IMAGE`.
    Types in :data:`ALLOWED_DOCUMENT_MEDIA_TYPES` → :attr:`Modality.DOCUMENT`.
    Anything else → ``None`` (unsupported / unknown).
    """
    if media_type in ALLOWED_IMAGE_MEDIA_TYPES:
        return Modality.IMAGE
    if media_type in ALLOWED_DOCUMENT_MEDIA_TYPES:
        return Modality.DOCUMENT
    return None


_TOKEN_RE = re.compile(
    "^" + re.escape(ATTACHMENT_TOKEN_FORMAT).replace(re.escape("{}"), r"(\d+)") + "$"
)


def parse_attachment_token(value: object) -> int | None:
    """The index in *value* when it is EXACTLY an ``<attachment:N>`` token
    (a whole-string match, like the substitution into an MCP argument), else
    None."""
    if not isinstance(value, str):
        return None
    match = _TOKEN_RE.match(value)
    return int(match.group(1)) if match else None


def unknown_token_refusal(key: str, value: str, refs: "list[AttachmentRef] | None") -> str:
    """The model-facing refusal of an argument whose ``<attachment:N>`` token
    names no attachment of this turn. One text for every tool kind (the generic
    MCP substitution and a service's file bridge)."""
    by_index = {ref.index: ref for ref in (refs or [])}
    if by_index:
        valid = ", ".join(ATTACHMENT_TOKEN_FORMAT.format(i) for i in sorted(by_index))
        detail = f"Valid tokens for this turn: {valid}."
    else:
        detail = (
            "No attachments were provided with this turn — do not invent "
            "a file path or attachment token."
        )
    return (
        f"Argument {key!r} references {value!r}, which is not a valid "
        f"attachment for this turn. {detail}"
    )


def is_sandbox_only_media_type(media_type: str) -> bool:
    """True for a media type the model cannot read at all:
    outside the image and document sets. Such a file is stored and shown to
    the model by name, size and token only, never by content, and it is
    accepted only for a conversation whose persona attaches an execution
    environment (it is useful only there)."""
    return modality_for_media_type(media_type) is None


@dataclass(frozen=True)
class AttachmentRef:
    """One current-turn attachment's metadata + plaintext bytes.

    "Attachment -> tool argument binding". Built once per turn in
    ``backend/api/chat.py`` from the same decoded ``(bytes, media_type,
    filename)`` tuples used to build the answering call's ``BinaryContent``
    list, and threaded — as a plain data structure, NEVER as LLM prompt
    content — through ``Supervisor.run`` -> ``PersonaSubagent.run`` -> the
    per-skill tool wrapper. There, an argument whose value is EXACTLY an
    ``<attachment:N>`` token (see ``ATTACHMENT_TOKEN_FORMAT`` in
    ``backend/constants.py``) is substituted with ``base64(data)``
    immediately before MCP dispatch.

    ``index`` is the attachment's position in the turn's attachment list —
    the same index the ``<attachment:N>`` token refers to.
    """

    index: int
    media_type: str
    data: bytes
    filename: str | None = None
    # ``attachment_id`` is the stored row (what an
    # environment copies into its sandbox). ``data_available`` is False for
    # a ref whose bytes are NOT held here: a sandbox-only file (the model
    # never receives its bytes) and an attachment of an EARLIER turn (named
    # so ``import_attachment`` can copy it); substitution into an MCP tool
    # argument refuses such a ref. ``byte_size`` is the plaintext size.
    attachment_id: UUID | None = None
    data_available: bool = True
    byte_size: int | None = None
    sandbox_only: bool = False
    earlier_turn: bool = False


class AttachmentValidationError(ValueError):
    """A file named in a chat frame's ``attachment_ids`` cannot be sent."""
