"""Which build is running (first slice).

The three build-time variables (``RELEASE_VERSION``, ``RELEASE_COMMIT``,
``RELEASE_BUILT_AT``, set by ``backend/Dockerfile`` build arguments) are parsed
once. Unset, empty or unparseable means unknown; an unparseable value logs one
WARNING naming the variable. Nothing here ever refuses boot - a wrong label must
not take a deployment down. The backend never runs git.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from functools import cache

from backend.constants import (
    DEFAULT_ENVIRONMENT_LABEL,
    DEFAULT_RELEASE_BUILT_AT,
    DEFAULT_RELEASE_COMMIT,
    DEFAULT_RELEASE_VERSION,
    ENV_ENVIRONMENT,
    ENV_RELEASE_BUILT_AT,
    ENV_RELEASE_COMMIT,
    ENV_RELEASE_VERSION,
    env_str,
)
from backend.schemas.release_info import VersionInfo

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_COMMIT_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _warn(var: str, raw: str, expected: str) -> None:
    logger.warning("%s=%r is not %s; treating the build as unknown for it", var, raw[:80], expected)


def _read_version() -> str | None:
    raw = env_str(ENV_RELEASE_VERSION, DEFAULT_RELEASE_VERSION).strip()
    if not raw:
        return None
    if not _VERSION_RE.fullmatch(raw):
        _warn(ENV_RELEASE_VERSION, raw, "X.Y.Z")
        return None
    return raw


def _read_commit() -> str | None:
    raw = env_str(ENV_RELEASE_COMMIT, DEFAULT_RELEASE_COMMIT).strip()
    if not raw:
        return None
    if not _COMMIT_RE.fullmatch(raw):
        _warn(ENV_RELEASE_COMMIT, raw, "7-40 hex characters")
        return None
    return raw.lower()


def _read_built_at() -> datetime | None:
    raw = env_str(ENV_RELEASE_BUILT_AT, DEFAULT_RELEASE_BUILT_AT).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        _warn(ENV_RELEASE_BUILT_AT, raw, "an ISO-8601 time")
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_version_info() -> VersionInfo:
    """Read and parse the environment now (tests call this; the app calls ``get_version_info``)."""
    return VersionInfo(
        version=_read_version(),
        commit=_read_commit(),
        built_at=_read_built_at(),
        environment=env_str(ENV_ENVIRONMENT, DEFAULT_ENVIRONMENT_LABEL),
    )


@cache
def get_version_info() -> VersionInfo:
    """The running version, parsed once per process."""
    return load_version_info()
