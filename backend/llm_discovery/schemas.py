from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class DiscoveredModel(BaseModel):
    id: str
    display_name: str | None = None
    already_added: bool = False
    # The limits the provider reports (or, for a field it does
    # not report, the known-models table: see ``known_fields``). Units match
    # the ``llm_models`` columns: tokens, and USD per 1k tokens.
    context_window: int | None = None
    max_output_tokens: int | None = None
    cost_per_1k_input_tokens: Decimal | None = None
    cost_per_1k_output_tokens: Decimal | None = None
    # The fields above that came from the known-models table, not the provider.
    known_fields: list[str] = []
    # Set when a per-model lookup (Ollama's /api/show) failed: the limits
    # above are then unreported, and this says why.
    limits_error: str | None = None


class DiscoveryError(BaseModel):
    code: str
    message: str


class DiscoveryResult(BaseModel):
    models: list[DiscoveredModel] | None = None
    error: DiscoveryError | None = None
    # The list was longer than DISCOVERY_MAX_PAGES pages: models past it are
    # not in ``models``.
    truncated: bool = False

    @classmethod
    def success(cls, models: list[DiscoveredModel]) -> "DiscoveryResult":
        return cls(models=models)

    @classmethod
    def fail(cls, code: str, message: str) -> "DiscoveryResult":
        return cls(error=DiscoveryError(code=code, message=message))


class ModelLimitsRequest(BaseModel):
    """Body of ``POST /api/admin/providers/{id}/model-limits``:
    the limits for ONE model the admin picked in the Add-model dropdown."""

    model_identifier: str


#: The ``llm_models`` columns a provider refresh can change.
RefreshField = Literal[
    "context_window",
    "max_output_tokens",
    "cost_per_1k_input_tokens",
    "cost_per_1k_output_tokens",
]
REFRESH_FIELDS: tuple[RefreshField, ...] = (
    "context_window",
    "max_output_tokens",
    "cost_per_1k_input_tokens",
    "cost_per_1k_output_tokens",
)


class RefreshFieldDiff(BaseModel):
    """One field whose provider value differs from the saved one."""

    field: RefreshField
    current: Decimal | int | None
    provider: Decimal | int
    # ``provider`` = the provider reported it; ``known_models`` = it did not,
    # and the in-code known-models table did.
    source: Literal["provider", "known_models"]


class ModelRefreshEntry(BaseModel):
    model_id: str
    model_identifier: str
    display_name: str
    # ``changes``: at least one field differs. ``up_to_date``: nothing differs.
    # ``not_found``: the provider no longer lists it (left unchanged).
    # ``not_checked``: the provider's list was too long to read in full and this
    # model was not in the part read (left unchanged, NOT "not found").
    # ``error``: the lookup failed (Ollama), left unchanged; ``message`` says why.
    status: Literal["changes", "up_to_date", "not_found", "not_checked", "error"]
    message: str | None = None
    fields: list[RefreshFieldDiff] = []


class ModelRefreshPreview(BaseModel):
    provider_id: str
    models: list[ModelRefreshEntry]


class RefreshFieldChoice(BaseModel):
    """One ticked field and the provider value the admin saw for it. Applied
    only if the provider still reports that same value."""

    field: RefreshField
    value: Decimal | int


class ModelRefreshSelection(BaseModel):
    model_id: UUID
    fields: list[RefreshFieldChoice]


class ModelRefreshApplyRequest(BaseModel):
    """What the admin confirmed: per model, the ticked fields with the
    previewed provider values. The server re-reads the provider and writes a
    field only if it still reports that value."""

    models: list[ModelRefreshSelection]


class ModelRefreshPreviewRequest(BaseModel):
    """``model_ids`` omitted/null = every saved model of the provider."""

    model_ids: list[UUID] | None = None


class ModelRefreshOutcome(BaseModel):
    model_id: str
    model_identifier: str
    # ``applied``; ``unchanged`` (nothing selected still differs, or not
    # found/error at the provider); ``refused`` (a model rule rejected it).
    status: Literal["applied", "unchanged", "refused"]
    applied_fields: list[RefreshField] = []
    # Ticked fields not written because the provider's value is no longer the
    # one previewed ("changed since preview, not applied").
    skipped_fields: list[RefreshField] = []
    message: str | None = None


class ModelRefreshResult(BaseModel):
    provider_id: str
    models: list[ModelRefreshOutcome]
