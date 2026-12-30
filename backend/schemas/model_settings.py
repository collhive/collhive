"""Model settings — one shape for every "ordered model list" (the whole
setting).

Every model setting — the Supervisor, the Admin Assistant, the title
generator, the chat-policy guard (``system_config``), each persona, and each
skill's model override — is ONE ordered list whose entries are each a single
model OR a named chain (``model_chains``). Entry 1 is the first choice; a
chain expands to its members, in order, at runtime, then the rest of the
list follows.

- ``ModelListEntry`` is the one entry type every API carries: exactly one of
  ``{"model_id": …}`` / ``{"chain_id": …}`` (each variant forbids the
  other key, so a mixed or empty object is a 422 at the schema layer).
- The owner APIs carry the list as ``models`` on a persona and a skill and
  ``<setting>_models`` on the system config and ``check_models`` on a persona's
  Answer check list (see the owners' schemas); the
  one value ``backend.services.model_settings`` validates, persists and
  expands is a plain ``list[ModelListEntry]``.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline — never hand-edit the generated output.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ModelListModelEntry(BaseModel):
    """A list entry naming one model."""

    model_config = ConfigDict(extra="forbid")

    model_id: UUID


class ModelListChainEntry(BaseModel):
    """A list entry naming a chain — expanded to its members, in order, at
    runtime."""

    model_config = ConfigDict(extra="forbid")

    chain_id: UUID


#: One list entry: a model or a chain, never both, never neither.
ModelListEntry = ModelListModelEntry | ModelListChainEntry


#: Which kind of owner a setting belongs to — one model-entry table each.
ModelSettingOwnerKind = Literal["persona", "persona_check", "skill", "system"]


#: Why a model setting was refused —
#: the client maps a refusal by this code, never by its text.
#: ``empty_list``: a setting that must have a model (a
#: persona) was sent an empty list.
ModelSettingErrorCode = Literal[
    "empty_list",
    "duplicate_model",
    "duplicate_chain",
    "unknown_model",
    "unknown_chain",
]


class ModelSettingError(BaseModel):
    """A refused model setting — the 422 ``detail`` of every API that
    writes one. ``setting`` names the owner's list field the refusal is
    about (``models`` on a persona and a skill, ``<setting>_models`` on the
    system config), so a page with several settings shows it under the
    right one; ``None`` where the caller named none. ``message`` is the
    sentence for a human (and the Admin Assistant's refusal text)."""

    code: ModelSettingErrorCode
    setting: str | None = None
    message: str


class ModelSettingErrorResponse(BaseModel):
    """The full 422 body (FastAPI wraps it in ``detail``) — declared on the
    routes that write a model setting so codegen emits the shape."""

    detail: ModelSettingError


#: ``responses=`` for a route that writes a model setting.
MODEL_SETTING_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {"model": ModelSettingErrorResponse, "description": "A model setting was refused."}
}
