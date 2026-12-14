"""The running version of this deployment (first slice)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class VersionInfo(BaseModel):
    version: str | None = Field(
        None, description="The release, X.Y.Z with no leading v; null for an unreleased build."
    )
    commit: str | None = Field(None, description="The git sha the image was built from, if known.")
    built_at: datetime | None = Field(None, description="When the image was built, if known.")
    environment: str = Field(description="ENVIRONMENT, or 'development' when unset.")
