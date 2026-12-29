"""The admin API's shapes for a workspace's or a service's settings.

``GET`` returns the declaration with each setting's value and state; ``PATCH`` sets or resets the
ordinary ones; a secret has its own routes and is never returned: only whether it is set and when.
These schemas are serialised to OpenAPI / TypeScript by the codegen pipeline - never hand-edit the
generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr

from backend.environments.definition_settings import SettingDeclaration


class SettingView(BaseModel):
    """One declared setting, as Studio shows it."""

    declaration: SettingDeclaration
    # The ordinary setting's value now (the stored one, else the default); None for a secret.
    value: Any = None
    # Whether an admin set a value that differs from the default ("Changed from the default").
    changed: bool = False
    # A secret setting: whether a value is stored, and when it was set. Never the value.
    is_set: bool | None = None
    updated_at: datetime | None = None
    # A required setting that is not set yet: the tool cannot work until an admin sets it.
    needs_setup: bool = False


class SettingNotice(BaseModel):
    """A setting an update reset to its default because its value no longer fit."""

    name: str
    reason: str
    created_at: datetime


class UndeclaredSecret(BaseModel):
    """A service secret the definition does not declare: it keeps working."""

    name: str
    updated_at: datetime


class SettingsResponse(BaseModel):
    """``GET /api/admin/tools/{environments|services}/{id}/settings``."""

    kind: Literal["environment", "service"]
    # In declared order. For a workspace the live declaration; for a service the published
    # version's (the draft's when nothing is published yet).
    settings: list[SettingView]
    # A service only: the settings the DRAFT declares and the published version does not, which an
    # admin may set before publishing (employees' calls ignore them until then).
    draft_settings: list[SettingView] = []
    # The names of the required settings that are not set.
    needs_setup: list[str]
    notices: list[SettingNotice] = []
    # A service only: its secrets the definition does not declare.
    undeclared_secrets: list[UndeclaredSecret] = []
    # It declares daemons (a service: in the published version), which read their values when
    # they start.
    has_daemons: bool = False
    # A workspace only: it has a secret setting, so it offers no command tool, file writing or
    # helpers.
    takes_secrets: bool = False


class SettingsPatch(BaseModel):
    """``PATCH``: set ordinary settings (a name maps to its new value; null resets it to the
    default), and dismiss the notices of an update's resets."""

    values: dict[str, Any] = Field(default_factory=dict)
    dismiss_notices: list[str] = []


class SettingSecretBody(BaseModel):
    """``PUT .../secrets/{name}``: the value of a secret setting. Write-only."""

    value: SecretStr


class SettingSecretStatus(BaseModel):
    """What the API says of a secret after setting it: that it is set, and when."""

    name: str
    updated_at: datetime
