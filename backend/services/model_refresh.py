"""Refresh saved models from what their provider reports.

Two steps, shared by the REST routes and the Admin Control tools:

``preview_refresh`` fetches the provider's model list ONCE (Ollama: plus one
``/api/show`` per model being refreshed, bounded — see
``backend.llm_discovery.ollama``), matches the saved models by
``model_identifier`` and returns the diff — field, current value, provider
value. It writes nothing.

``apply_refresh`` writes the fields the admin ticked, per model, through
``llm_models.update_model`` — so the model rules (output cap below the context
window, the tool-result limit) and the ``MODEL_UPDATED`` audit row are the
ones every model update has. Provider values are re-read at apply time, never
taken from the client.

Rules (maintainer, 2026-10-28): a field the provider does not report is never
cleared — it falls back to the known-models table, else stays unchanged; a
saved model the provider no longer lists is "not found" and left unchanged;
a failed Ollama lookup leaves that model unchanged and says so.

The DB session is released before any network call.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select

from backend.db.models.providers import LlmModel
from backend.llm_discovery.discoverer import (
    ProviderEndpoint,
    add_ollama_limits,
    endpoint_of,
    fetch_models,
)
from backend.llm_discovery.schemas import (
    REFRESH_FIELDS,
    DiscoveredModel,
    ModelRefreshEntry,
    ModelRefreshOutcome,
    ModelRefreshPreview,
    ModelRefreshResult,
    ModelRefreshSelection,
    RefreshField,
    RefreshFieldChoice,
    RefreshFieldDiff,
)
from backend.schemas.llm_models import ModelPatch
from backend.services import _llm_discovery
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails
from backend.services.errors import NotFoundError, ValidationError
from backend.services.llm_models import _get_provider_or_404, update_model


@dataclass(frozen=True)
class _Saved:
    id: UUID
    model_identifier: str
    display_name: str
    values: dict[str, Decimal | int | None]


def _same(a: Decimal | int | None, b: Decimal | int | None) -> bool:
    return a is not None and b is not None and Decimal(a) == Decimal(b)


async def _load(
    provider_id: UUID, model_ids: list[UUID] | None
) -> tuple[ProviderEndpoint, str | None, list[_Saved]]:
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        endpoint = endpoint_of(provider)
        row = await _llm_discovery.get_decrypted_credential(db, provider_id)
        api_key = row.api_key if row is not None else None
        stmt = select(LlmModel).where(LlmModel.provider_id == provider_id)
        if model_ids is not None:
            stmt = stmt.where(LlmModel.id.in_(model_ids))
        stmt = stmt.order_by(LlmModel.display_name, LlmModel.model_identifier)
        rows = list((await db.execute(stmt)).scalars())
        if model_ids is not None and {r.id for r in rows} != set(model_ids):
            raise NotFoundError("Model not found")
        saved = [
            _Saved(
                id=r.id,
                model_identifier=r.model_identifier,
                display_name=r.display_name,
                values={f: getattr(r, f) for f in REFRESH_FIELDS},
            )
            for r in rows
        ]
    return endpoint, api_key, saved


async def _provider_view(
    endpoint: ProviderEndpoint, api_key: str | None, saved: list[_Saved]
) -> tuple[dict[str, DiscoveredModel], bool]:
    """The provider's view of the saved models, keyed by model_identifier
    (absent = not listed). One list fetch; Ollama adds its bounded per-model
    calls for the saved models only."""
    if api_key is None:
        raise ValidationError("No credentials on this provider", status_code=409)
    result = await fetch_models(endpoint, api_key)
    if result.models is None:
        msg = result.error.message if result.error else "Model list unavailable"
        raise ValidationError(f"Could not read the provider's model list: {msg}", status_code=502)
    listed = {m.id: m for m in result.models}
    wanted = [listed[s.model_identifier] for s in saved if s.model_identifier in listed]
    enriched = await add_ollama_limits(endpoint, api_key, wanted)
    return {m.id: m for m in enriched}, result.truncated


def _entry(saved: _Saved, found: DiscoveredModel | None, truncated: bool) -> ModelRefreshEntry:
    base = {
        "model_id": str(saved.id),
        "model_identifier": saved.model_identifier,
        "display_name": saved.display_name,
    }
    if found is None and truncated:
        return ModelRefreshEntry(
            **base,
            status="not_checked",
            message=(
                "Not checked: the provider's model list was too long to read in full — "
                "left unchanged."
            ),
        )
    if found is None:
        return ModelRefreshEntry(
            **base, status="not_found", message="Not found at the provider — left unchanged."
        )
    fields: list[RefreshFieldDiff] = []
    for f in REFRESH_FIELDS:
        provider_value = getattr(found, f)
        if provider_value is None or _same(saved.values[f], provider_value):
            continue  # unreported: never cleared. Equal: nothing to change.
        fields.append(
            RefreshFieldDiff(
                field=f,
                current=saved.values[f],
                provider=provider_value,
                source="known_models" if f in found.known_fields else "provider",
            )
        )
    if found.limits_error is not None:
        return ModelRefreshEntry(
            **base,
            status="error",
            message=f"{found.limits_error} — its limits are left unchanged.",
            fields=fields,
        )
    return ModelRefreshEntry(**base, status="changes" if fields else "up_to_date", fields=fields)


async def preview_refresh(provider_id: UUID, model_ids: list[UUID] | None) -> ModelRefreshPreview:
    """The diff for ``model_ids`` (``None`` = every saved model of the
    provider). Writes nothing."""
    endpoint, api_key, saved = await _load(provider_id, model_ids)
    view, truncated = await _provider_view(endpoint, api_key, saved) if saved else ({}, False)
    return ModelRefreshPreview(
        provider_id=str(provider_id),
        models=[_entry(s, view.get(s.model_identifier), truncated) for s in saved],
    )


def selections_from_preview(
    preview: ModelRefreshPreview, fields: list[RefreshField] | None
) -> list[ModelRefreshSelection]:
    """What a refresh would write, from a preview. ``fields`` omitted: only
    the rows the provider itself reported - a known-models-table row (the
    provider reported nothing) is applied only when its field is NAMED in
    ``fields``. Models with nothing to write are left out."""
    out: list[ModelRefreshSelection] = []
    for e in preview.models:
        choices = [
            RefreshFieldChoice(field=d.field, value=d.provider)
            for d in e.fields
            if (d.field in fields if fields is not None else d.source == "provider")
        ]
        if choices:
            out.append(ModelRefreshSelection(model_id=UUID(e.model_id), fields=choices))
    return out


def _fmt(v: Decimal | int | None) -> str:
    if v is None:
        return "—"
    if isinstance(v, Decimal):
        n = v.normalize()
        return format(n.quantize(Decimal(1)) if n.as_tuple().exponent > 0 else n, "f")
    return str(v)


_FIELD_LABELS: dict[str, str] = {
    "context_window": "Context window",
    "max_output_tokens": "Max output tokens",
    "cost_per_1k_input_tokens": "Cost / 1k input ($)",
    "cost_per_1k_output_tokens": "Cost / 1k output ($)",
}


def confirm_details_for(
    preview: ModelRefreshPreview, selections: list[ModelRefreshSelection]
) -> ConfirmDetails:
    """The confirm card for ``selections``: one row per field to write
    (model, field, current, provider value, source) plus a note per model that
    was not found, not checked or failed, and per row left out. ``payload``
    is the selections, so the approved call writes exactly these values."""
    chosen = {(str(sel.model_id), c.field): c.value for sel in selections for c in sel.fields}
    rows: list[list[str]] = []
    notes: list[str] = []
    left_out = 0
    for e in preview.models:
        for d in e.fields:
            if (e.model_id, d.field) in chosen:
                rows.append(
                    [
                        e.model_identifier,
                        _FIELD_LABELS[d.field],
                        _fmt(d.current),  # type: ignore[arg-type]
                        _fmt(d.provider),  # type: ignore[arg-type]
                        "provider" if d.source == "provider" else "known value",
                    ]
                )
            else:
                left_out += 1
        if e.status == "not_found":
            notes.append(f"{e.model_identifier}: not found at the provider — left unchanged.")
        elif e.status == "not_checked":
            notes.append(
                f"{e.model_identifier}: not checked (the provider's list was too long to "
                "read in full) — left unchanged."
            )
        elif e.status == "error":
            notes.append(f"{e.model_identifier}: {e.message}")
    if left_out:
        notes.append(
            f"{left_out} other difference(s) are not applied (known-table values apply only "
            "when their field is named)."
        )
    return ConfirmDetails(
        columns=["Model", "Field", "Current", "Provider", "Source"],
        rows=rows,
        notes=notes,
        payload=selections,
    )


async def _apply(
    actor: Actor,
    provider_id: UUID,
    endpoint: ProviderEndpoint,
    api_key: str | None,
    saved: list[_Saved],
    choices_by_id: dict[str, dict[RefreshField, Decimal | int]],
) -> ModelRefreshResult:
    view, truncated = await _provider_view(endpoint, api_key, saved) if saved else ({}, False)
    outcomes: list[ModelRefreshOutcome] = []
    for s in saved:
        base = {"model_id": str(s.id), "model_identifier": s.model_identifier}
        entry = _entry(s, view.get(s.model_identifier), truncated)
        wanted = choices_by_id[str(s.id)]
        if entry.status in ("not_found", "not_checked", "error"):
            outcomes.append(ModelRefreshOutcome(**base, status="unchanged", message=entry.message))
            continue
        now = {d.field: d for d in entry.fields}
        todo: list[RefreshFieldDiff] = []
        skipped: list[RefreshField] = []
        for field, previewed in wanted.items():
            d = now.get(field)
            # Written only if the provider still reports the value that was
            # shown; anything else changed since the preview.
            if d is not None and Decimal(d.provider) == Decimal(previewed):
                todo.append(d)
            else:
                skipped.append(field)
        notes = []
        if skipped:
            notes.append(
                "Changed since preview, not applied: "
                + ", ".join(_FIELD_LABELS[f] for f in skipped)
                + "."
            )
        if not todo:
            outcomes.append(
                ModelRefreshOutcome(
                    **base,
                    status="unchanged",
                    skipped_fields=skipped,
                    message=" ".join(notes) or entry.message or "Nothing selected differs.",
                )
            )
            continue
        patch = ModelPatch(**{d.field: d.provider for d in todo})
        try:
            await update_model(actor, provider_id, s.id, patch)
        except ValidationError as exc:
            outcomes.append(ModelRefreshOutcome(**base, status="refused", message=str(exc)))
            continue
        outcomes.append(
            ModelRefreshOutcome(
                **base,
                status="applied",
                applied_fields=[d.field for d in todo],
                skipped_fields=skipped,
                message=" ".join(notes) or None,
            )
        )
    return ModelRefreshResult(provider_id=str(provider_id), models=outcomes)


async def apply_refresh(
    actor: Actor, provider_id: UUID, selections: list[ModelRefreshSelection]
) -> ModelRefreshResult:
    """Write each model's ticked fields - each only if the provider still
    reports the value the admin saw (``RefreshFieldChoice.value``)."""
    wanted: dict[str, dict[RefreshField, Decimal | int]] = {}
    for sel in selections:
        wanted.setdefault(str(sel.model_id), {}).update({c.field: c.value for c in sel.fields})
    endpoint, api_key, saved = await _load(provider_id, [UUID(i) for i in wanted])
    return await _apply(actor, provider_id, endpoint, api_key, saved, wanted)
