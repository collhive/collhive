"""Scrubbing a service's secrets out of text that reaches an admin, a row or the model: the one
list of the forms a secret may take, and the replacement, shared by a call's stderr tail
(``service_dispatch``) and a daemon's log (``services.service_daemon_status``)."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from urllib.parse import quote

from backend.constants import SERVICE_SECRET_SCRUB_MIN_CHARS


def scrub_forms(plain: Iterable[str], *, any_length: Iterable[str] = ()) -> list[str]:
    """Every form of the *plain* secrets that must never appear in text: the value, its URL-encoded,
    base64 and JSON-escaped forms. Only strings of at least ``SERVICE_SECRET_SCRUB_MIN_CHARS``
    characters (a shorter one would mangle ordinary text), longest first. *any_length*: values the
    employee typed this turn, scrubbed whatever their length (a short code or password is still
    one; the false positives are accepted)."""
    forms: set[str] = set()
    for secret in [*plain, *any_length]:
        if not secret:
            continue
        if len(secret) < SERVICE_SECRET_SCRUB_MIN_CHARS and secret not in set(any_length):
            continue
        forms.add(secret)
        forms.add(quote(secret, safe=""))
        forms.add(base64.b64encode(secret.encode()).decode())
        forms.add(base64.urlsafe_b64encode(secret.encode()).decode())
        forms.add(json.dumps(secret)[1:-1])
    return sorted(forms, key=len, reverse=True)


def scrub_text(text: str, secrets: list[str]) -> str:
    """*text* with every one of *secrets* (``scrub_forms``) replaced by ``[redacted]``."""
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text
