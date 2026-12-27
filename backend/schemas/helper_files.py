"""The helper files of a workspace or a service: request and response models.

A helper file is a small UTF-8 text file that ships with the definition (see
``backend/environments/helper_files.py`` for the rules and ``ARCHITECTURE.md`` for the model). The
environment and service responses carry only the summary (path, size, executable); the content is
read one file at a time. The create and update bodies carry the whole list.

These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline - never hand-edit the
generated output.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from backend.constants import (
    HELPER_FILE_MAX_BYTES,
    HELPER_FILES_MAX_COUNT,
    HELPER_FILES_MAX_TOTAL_BYTES,
    HELPER_PATH_MAX_LENGTH,
    HELPER_PATH_MAX_SEGMENTS,
)


class HelperFileBody(BaseModel):
    """One helper file as a request carries it."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "Relative, '/'-separated: up to "
            f"{HELPER_PATH_MAX_SEGMENTS} names of letters, digits, '.', '_' and '-' (none "
            f"starting with '.'), at most {HELPER_PATH_MAX_LENGTH} characters, unique ignoring "
            "case."
        )
    )
    content: str = Field(description="UTF-8 text with no NUL byte.")
    executable: bool = Field(
        default=False, description="Placed executable (0555) instead of read-only (0444)."
    )


class HelperFileSummary(BaseModel):
    """What a listing shows of a helper file: never its content."""

    path: str
    size: int = Field(description="The content's size in bytes (UTF-8).")
    sha256: str = Field(description="The SHA-256 of the content's UTF-8 bytes.")
    executable: bool


class HelperFileRead(HelperFileSummary):
    content: str


class HelperFileWrite(BaseModel):
    """Create a helper file, or replace one (``PUT``): the content, the executable flag and,
    to rename, ``rename_to`` (the file's new path)."""

    model_config = ConfigDict(extra="forbid")

    content: str
    executable: bool = False
    rename_to: str | None = Field(
        default=None, description="Move the file to this path (its content is the one sent)."
    )


class HelperFileCreate(HelperFileWrite):
    """Add a NEW helper file (``POST``): the path, the content and the executable flag. A file at
    that path already (compared ignoring case) is a 409, never a silent replace."""

    path: str
    rename_to: None = None  # a create never renames


class HelperFilesResponse(BaseModel):
    """The helper files of a workspace or service draft, with the limits."""

    files: list[HelperFileSummary]
    total_bytes: int
    max_files: int = HELPER_FILES_MAX_COUNT
    max_file_bytes: int = HELPER_FILE_MAX_BYTES
    max_total_bytes: int = HELPER_FILES_MAX_TOTAL_BYTES
    # Where the files are placed, for the page's hint.
    placed_at: str
