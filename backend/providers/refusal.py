"""Classify a permanent provider refusal.

A ``ModelHTTPError`` that survives the retry engine and the backup walk and
is not a temporary one (``LLM_TEMPORARY_HTTP_STATUSES`` / an in-stream error
classified temporary) is the provider refusing the request for good: the
credits ran out, the card is missing, the key is wrong or revoked, the model
is unknown. ``classify_model_refusal`` is the one place that sorts it, for
the chat turn, the automation runner and the Admin Assistant alike.

The provider's code is read from whichever shape the provider uses — Gemini's
``error.status`` (``RESOURCE_EXHAUSTED``), an OpenAI-compatible
``error.code`` / ``error.type`` (``insufficient_quota``,
``customer_verification_required``), Anthropic's ``error.type``
(``authentication_error``).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic_ai.exceptions import ModelHTTPError

from backend.constants import (
    LLM_TEMPORARY_HTTP_STATUSES,
    MODEL_REFUSAL_AUTH_CODE_WORDS,
    MODEL_REFUSAL_AUTH_MESSAGE_WORDS,
    MODEL_REFUSAL_BILLING_CODE_WORDS,
    MODEL_REFUSAL_BILLING_MESSAGE_WORDS,
    MODEL_REFUSAL_CATEGORY_WORDS,
    MODEL_REFUSAL_FORBIDDEN_CODE_WORDS,
    MODEL_REFUSAL_LINK_PLACEHOLDER,
    MODEL_REFUSAL_MESSAGE_MAX_CHARS,
    MODEL_REFUSAL_NOT_FOUND_CODE_WORDS,
    MODEL_REFUSAL_RESOURCE_EXHAUSTED_CODE,
    MODEL_REFUSAL_TOO_LONG_CODE_WORDS,
    MODEL_REFUSAL_TOO_LONG_MESSAGE_WORDS,
)


class RefusalCategory(StrEnum):
    BILLING = "billing"
    AUTH = "auth"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    REJECTED = "rejected"
    TOO_LONG = "too_long"


@dataclass(frozen=True)
class ModelRefusal:
    """A permanent provider refusal: the HTTP *status* (``None`` for an
    in-stream error that carried none), the provider's own *provider_code*
    (or ``None``), the *category*, and the provider's *message* (bounded)."""

    status: int | None
    provider_code: str | None
    category: RefusalCategory
    message: str

    def payload(self) -> dict[str, Any]:
        return {
            "status_code": self.status,
            "provider_code": self.provider_code,
            "category": self.category.value,
            "message": self.message,
        }

    @property
    def category_words(self) -> str:
        return MODEL_REFUSAL_CATEGORY_WORDS[self.category.value]

    def summary(self) -> str:
        """ "billing or credits problem at the provider (402 RESOURCE_EXHAUSTED)
        — <message>" — for the log and the admin socket."""
        ident = " ".join(str(v) for v in (self.status, self.provider_code) if v is not None)
        head = f"{self.category_words} ({ident})" if ident else self.category_words
        return f"{head} — {self.message}" if self.message else head


def _error_object(body: object) -> dict[str, Any]:
    """The provider's error object: *body* (a dict, or a JSON string of one)
    with the ``{"error": {…}}`` envelope unwrapped; ``{}`` for anything else."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return {}
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and not value.strip().isdigit():
        return value.strip()
    return None


def _provider_code(fields: dict[str, Any]) -> str | None:
    # Gemini `status`, then an OpenAI-compatible `code`, then `type`
    # (Vercel's gateway, Anthropic's). A numeric `code` is a status, not a name.
    for key in ("status", "code", "type"):
        found = _text(fields.get(key))
        if found:
            return found
    return None


def _bounded(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= MODEL_REFUSAL_MESSAGE_MAX_CHARS:
        return text
    return text[: MODEL_REFUSAL_MESSAGE_MAX_CHARS - 1] + "…"


def _message(exc: ModelHTTPError, fields: dict[str, Any]) -> str:
    found = _text(fields.get("message"))
    if found is None and isinstance(exc.body, str):
        found = _text(exc.body) if not exc.body.lstrip().startswith(("{", "[")) else None
    return _bounded(found or "")


def _contains(text: str, words: tuple[str, ...]) -> bool:
    """Whether *text* holds any of *words* as whole tokens (a word may span
    underscores: ``insufficient_quota``) — ``author_field_missing`` is not
    ``auth``."""
    return any(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) for word in words)


def _mentions(text: str, phrases: tuple[str, ...]) -> bool:
    """Whether the (lower-cased) message holds any of the *phrases*."""
    return any(phrase in text for phrase in phrases)


_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


def without_links(text: str) -> str:
    """*text* with every URL replaced by ``[link]`` (a closing punctuation
    mark stuck to the URL stays) — what the trace row carries."""

    def _swap(match: re.Match[str]) -> str:
        url = match.group(0)
        tail = url[len(url.rstrip(".,;:!?)>]}\"'")) :]
        return MODEL_REFUSAL_LINK_PLACEHOLDER + tail

    return _URL.sub(_swap, text)


def _category(status: int | None, code: str, message: str) -> RefusalCategory:
    if (
        status == 413
        or _contains(code, MODEL_REFUSAL_TOO_LONG_CODE_WORDS)
        or _mentions(message, MODEL_REFUSAL_TOO_LONG_MESSAGE_WORDS)
    ):
        return RefusalCategory.TOO_LONG
    if (
        status == 402
        or _contains(code, MODEL_REFUSAL_BILLING_CODE_WORDS)
        or (
            MODEL_REFUSAL_RESOURCE_EXHAUSTED_CODE in code
            and _mentions(message, MODEL_REFUSAL_BILLING_MESSAGE_WORDS)
        )
    ):
        return RefusalCategory.BILLING
    if (
        status == 401
        or _contains(code, MODEL_REFUSAL_AUTH_CODE_WORDS)
        or _mentions(message, MODEL_REFUSAL_AUTH_MESSAGE_WORDS)
    ):
        return RefusalCategory.AUTH
    if status == 403 or _contains(code, MODEL_REFUSAL_FORBIDDEN_CODE_WORDS):
        return RefusalCategory.FORBIDDEN
    if status == 404 or _contains(code, MODEL_REFUSAL_NOT_FOUND_CODE_WORDS):
        return RefusalCategory.NOT_FOUND
    return RefusalCategory.REJECTED


def classify_model_refusal(exc: BaseException) -> ModelRefusal | None:
    """*exc* as a permanent provider refusal, or ``None`` when it is not one:
    not a ``ModelHTTPError``, a temporary status (429 and the 5xx the retry
    engine handles — an ``insufficient_quota`` 429 stays temporary), an
    in-stream error classified temporary, or any other 5xx."""
    if not isinstance(exc, ModelHTTPError):
        return None
    # `ProviderStreamError` carries its own verdict.
    if getattr(exc, "transient", False):
        return None
    status = exc.status_code if isinstance(exc.status_code, int) else None
    if status is not None and (status in LLM_TEMPORARY_HTTP_STATUSES or status >= 500):
        return None
    # An in-stream error normalised by the retry engine keeps the provider's own
    # error object beside its bounded message body.
    source = getattr(exc, "source_body", None)
    fields = _error_object(source if isinstance(source, dict) else exc.body)
    code = _provider_code(fields)
    message = _message(exc, fields)
    # An in-stream error names its kind when it has no code.
    named = (code or getattr(exc, "error_kind", None) or "").lower()
    category = _category(status, named, message.lower())
    return ModelRefusal(status=status, provider_code=code, category=category, message=message)


def log_model_refusal(
    log: logging.Logger, subject: str, exc: BaseException, refusal: ModelRefusal
) -> None:
    """The ONE WARNING line (no traceback) for a refusal that ended *subject*
    (``"Chat turn for user <id>"``): the model, status, provider code,
    category and the provider's bounded message."""
    log.warning(
        "%s: model refused the request: model=%s status=%s provider_code=%s category=%s message=%s",
        subject,
        getattr(exc, "model_display_name", None) or getattr(exc, "model_name", None),
        refusal.status,
        refusal.provider_code,
        refusal.category.value,
        refusal.message,
    )
