"""Replacing a wrapper's API key in text that leaves the dispatch.

An upstream API (or a command) can echo the key it was given in an error body, a response
or stderr, and an HTTP library can quote it in an exception (``Illegal header value b'...'``).
That text goes on to the trace, the model and the test-result rows, so it is scrubbed first.

Accepted limits, stated rather than hidden: only the key's literal text (and its ``repr``
form) is replaced, so an *encoded* echo (base64, URL- or JSON-escaped, a hash) is not
recognised; and a key shorter than ``MIN_SCRUBBED_SECRET_LENGTH`` characters is not scrubbed
at all, because replacing a 2-character string would mangle the text around it.
"""

from __future__ import annotations

from typing import Any

REDACTED = "[redacted]"
#: A shorter credential is not scrubbed: replacing a 2-character string would mangle the text.
MIN_SCRUBBED_SECRET_LENGTH = 6


def _forms(secret: str) -> list[str]:
    """The literal key and its quoted form (a library repr shows control characters escaped)."""
    quoted = repr(secret)[1:-1]
    return [secret] if quoted == secret else [secret, quoted]


def scrub_secret(value: Any, secret: str | None) -> Any:
    """*value* with every occurrence of *secret* replaced, at any depth."""
    if not secret or len(secret) < MIN_SCRUBBED_SECRET_LENGTH:
        return value
    if isinstance(value, str):
        for form in _forms(secret):
            value = value.replace(form, REDACTED)
        return value
    if isinstance(value, dict):
        return {
            (scrub_secret(k, secret) if isinstance(k, str) else k): scrub_secret(v, secret)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_secret(v, secret) for v in value]
    return value
