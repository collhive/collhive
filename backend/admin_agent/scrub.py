"""Scrub the secret values an admin typed into the Assistant.

A tool in ``AdminTool.secret_args`` takes a value the admin pasted into the chat. The model
necessarily saw it, and the debug payloads of that turn (the request's prompt, the response's
tool call) quote it. Once the turn is over every such value is replaced by ``REDACTED``
in what the turn sends and stores - the debug trace events, the answer, and the admin's own
stored prompt - so no later turn's history, no reloaded panel and no stored trace holds it.
"""

from __future__ import annotations

from typing import Any

from backend.constants import DEBUG_TRUNCATION_CHARS  # noqa: F401  (re-exported)

REDACTED = "[secret removed]"


#: The events whose payloads carry strings a debug cut can have truncated.
_DEBUG_EVENTS = ("llm_request_payload", "llm_response_payload")


def is_debug_payload_event(event: Any) -> bool:
    return isinstance(event, dict) and event.get("event_type") in _DEBUG_EVENTS


#: A cut string ends in at least this much of a secret before it is taken for one.
_MIN_PARTIAL = 4


def scrub_text(text: str, values: list[str], *, truncated: bool = False) -> str:
    """*text* with every full *value* replaced. *truncated*: *text* is a string a debug payload
    cut, so a partial secret at its end is removed too. Never set it for ordinary text - a string
    that merely ends like the start of a secret ("...:8080") is not a leak."""
    # Longest first: a value that contains another is replaced whole.
    for value in sorted(values, key=len, reverse=True):
        if not value:
            continue
        text = text.replace(value, REDACTED)
        if truncated:
            for size in range(len(value) - 1, _MIN_PARTIAL - 1, -1):
                if text.endswith(value[:size]):
                    text = text[: len(text) - size] + REDACTED
                    break
    return text


def scrub(obj: Any, values: list[str], *, truncated_at: int | None = None) -> Any:
    """*obj* (JSON-shaped: str, list, dict) with every secret value replaced. *truncated_at*: a
    string of exactly that length is taken for a cut debug string (``DEBUG_TRUNCATION_CHARS``) and
    also loses a partial secret at its end; leave it unset everywhere but debug trace payloads."""
    if not values:
        return obj
    if isinstance(obj, str):
        return scrub_text(
            obj, values, truncated=truncated_at is not None and len(obj) == truncated_at
        )
    if isinstance(obj, list):
        return [scrub(item, values, truncated_at=truncated_at) for item in obj]
    if isinstance(obj, dict):
        return {k: scrub(v, values, truncated_at=truncated_at) for k, v in obj.items()}
    return obj
