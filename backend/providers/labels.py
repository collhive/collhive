"""Who a built model is, for Detailed view.

``resolve_model`` tags every model it builds with a ``ModelLabel`` — the
admin-facing display name (``llm_models.display_name``), the provider's model
identifier and the provider's name — so the trace rows the fallback engine
writes (``backend.agents.llm``) can name a model by its display name with no
query. A model built anywhere else (a test's ``TestModel``/``FunctionModel``)
has no tag: ``model_label`` then falls back to the provider identifier
(``model.model_name``), the name the trace rows carried.

No database or pydantic-ai import: a leaf module both sides can use.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_ATTR = "_collhive_label"


@dataclass(frozen=True)
class ModelLabel:
    display_name: str
    identifier: str
    provider: str | None = None
    #: Characters of one tool result sent to this model,
    #: resolved from its context window and its "Max tool result size".
    #: ``None`` on a model the registry did not build (a test double): the
    #: loop then uses the no-window default.
    tool_result_chars: int | None = None
    #: The model's context window in tokens (``llm_models.context_window``)
    #: - what the history is fitted to on each attempt. ``None``
    #: when not recorded (or a test double): the history cap alone bounds it.
    context_window: int | None = None
    #: The model's "max output tokens" (``llm_models.max_output_tokens``): the
    #: room a call keeps for its answer. ``None``: ``ANSWER_RESERVE_TOKENS``.
    max_output_tokens: int | None = None
    #: ``llm_models.id`` as text, for the ``history_fit`` trace row.
    model_id: str | None = None


def tag_model(model: Any, label: ModelLabel) -> None:
    """Attach *label* to *model* (best effort — never raises)."""
    try:
        setattr(model, _ATTR, label)
    except Exception:  # noqa: BLE001 — a model that refuses attributes stays untagged
        pass


def model_identifier(model: Any) -> str:
    """The provider's model identifier — ``model.model_name`` when it is a
    string, else the model's class name (a test double)."""
    name = getattr(model, "model_name", None)
    return name if isinstance(name, str) else type(model).__name__


def model_label(model: Any) -> ModelLabel:
    """*model*'s tag, else a label naming it by its identifier."""
    label = getattr(model, _ATTR, None)
    if isinstance(label, ModelLabel):
        return label
    identifier = model_identifier(model)
    return ModelLabel(display_name=identifier, identifier=identifier)
