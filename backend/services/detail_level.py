"""Validation of an answer detail level set by an admin, shared by the user and group setters."""

from __future__ import annotations

from backend.db.constants import DetailLevel
from backend.services.errors import ValidationError


def check_detail_level(level: DetailLevel | str | None) -> str | None:
    """*level* as its stored value (``plain | balanced | technical``), ``None`` for "not set".
    ``ValidationError`` (422) for anything else - the REST body is validated by its schema
    already, so this guards the service itself (the Admin Assistant's tools share it)."""
    if level is None:
        return None
    try:
        return DetailLevel(level).value
    except ValueError:
        allowed = ", ".join(v.value for v in DetailLevel)
        raise ValidationError(f"detail_level must be one of {allowed}, or null") from None
