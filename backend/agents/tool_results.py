"""What a model sees of an MCP tool result (re-homed for the
persona tool loop).

A tool result may carry image/audio/blob content as base64 ``data`` blocks
(``{"content": [{"type": "image", "data": "<base64>", "mimeType":
"image/png"}]}``). Base64 is never prompt text: every model-facing form
replaces each block's ``data`` with a short placeholder. A model that
declares the image modality is additionally given the images themselves as
``BinaryContent`` (``tool_result_image_parts``) — what it needs to describe
a render rather than try to regenerate it. The raw result is untouched
everywhere else (the trace, the step row, the client's ``tool_image``
frame).
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from pydantic_ai.messages import BinaryContent

from backend.constants import (
    ALLOWED_IMAGE_MEDIA_TYPES,
    MAX_IMAGE_BYTES,
    MAX_IMAGES_PER_MESSAGE,
)


def tool_result_without_binary(tool_result: Any) -> Any:
    """*tool_result* with each content block's ``data`` replaced by a short
    placeholder (``<image omitted: image/png, N base64 chars>``); text blocks
    are kept. A result with no such block — or any shape other than a dict
    with a ``content`` list — is returned unchanged."""
    if not isinstance(tool_result, dict):
        return tool_result
    content = tool_result.get("content")
    if not isinstance(content, list):
        return tool_result
    if not any(isinstance(b, dict) and "data" in b for b in content):
        return tool_result
    sanitized_blocks: list[Any] = []
    for block in content:
        if isinstance(block, dict) and "data" in block:
            b = {k: v for k, v in block.items() if k != "data"}
            data = block.get("data")
            n = len(data) if isinstance(data, (str, bytes)) else 0
            mime = block.get("mimeType", "unknown")
            b["data"] = f"<{block.get('type', 'binary')} omitted: {mime}, {n} base64 chars>"
            sanitized_blocks.append(b)
        else:
            sanitized_blocks.append(block)
    return {**tool_result, "content": sanitized_blocks}


def tool_result_for_prompt(tool_result: Any) -> str:
    """Render a tool result as prompt text with large binary blobs omitted
    (``tool_result_without_binary``, then ``str``)."""
    return str(tool_result_without_binary(tool_result))


def extract_tool_result_images(tool_result: Any) -> list[dict[str, str]]:
    """Extract image content blocks from an MCP tool result for client rendering.

    Returns a list of {"data": <base64 str>, "media_type": <mime>} for each
    content block of type "image". Non-dict / no-list-content -> []. Does not
    validate size/type (the caller applies limits).
    """
    if not isinstance(tool_result, dict):
        return []
    content = tool_result.get("content")
    if not isinstance(content, list):
        return []
    images: list[dict[str, str]] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image":
            data = block.get("data")
            if isinstance(data, str) and data:
                images.append({"data": data, "media_type": block.get("mimeType") or "image/png"})
    return images


def tool_result_image_parts(tool_result: Any) -> list[BinaryContent]:
    """The images a vision model is given from *tool_result*: at most
    ``MAX_IMAGES_PER_MESSAGE``, each of an allowed media type, valid base64
    and at most ``MAX_IMAGE_BYTES`` decoded — the user-upload limits.
    Anything else is skipped, never an error."""
    parts: list[BinaryContent] = []
    for img in extract_tool_result_images(tool_result)[:MAX_IMAGES_PER_MESSAGE]:
        if img["media_type"] not in ALLOWED_IMAGE_MEDIA_TYPES:
            continue
        try:
            raw = base64.b64decode(img["data"], validate=True)
        except (binascii.Error, ValueError):
            continue
        if raw and len(raw) <= MAX_IMAGE_BYTES:
            parts.append(BinaryContent(data=raw, media_type=img["media_type"]))
    return parts
