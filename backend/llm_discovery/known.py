"""Fill a listing's unreported limits from the known-models table."""

from __future__ import annotations

from backend.db.constants import ProviderKind
from backend.llm_discovery.schemas import REFRESH_FIELDS, DiscoveredModel
from backend.providers.known_models import known_limits


def fill_from_known_models(
    kind: ProviderKind, models: list[DiscoveredModel]
) -> list[DiscoveredModel]:
    """Each field the provider did not report is taken from the known-models
    table when it has a value (and named in ``known_fields``); a reported
    value is never replaced; no entry means the field stays empty."""
    out: list[DiscoveredModel] = []
    for m in models:
        known = known_limits(kind, m.id)
        if known is None:
            out.append(m)
            continue
        updates: dict[str, object] = {}
        filled: list[str] = []
        for field in REFRESH_FIELDS:
            if getattr(m, field) is None and getattr(known, field) is not None:
                updates[field] = getattr(known, field)
                filled.append(field)
        out.append(m.model_copy(update={**updates, "known_fields": [*m.known_fields, *filled]}))
    return out
