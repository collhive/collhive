from dataclasses import dataclass
from decimal import Decimal

from backend.db.constants import ProviderKind


@dataclass(frozen=True)
class CanonicalModel:
    model_identifier: str
    display_name: str
    context_window: int | None = None
    cost_per_1k_input_tokens: Decimal | None = None
    cost_per_1k_output_tokens: Decimal | None = None


# The starter models a new provider is seeded with, keyed by its KIND — never its name, a free
# label: the model ids are in
# the kind's SDK namespace, so seeding OpenAI ids under an OpenRouter
# provider called "openai" would add models that cannot be built. Every
# kind not listed here seeds nothing.
CANONICAL_MODELS: dict[ProviderKind, list[CanonicalModel]] = {
    ProviderKind.ANTHROPIC: [
        CanonicalModel(
            model_identifier="claude-opus-4-7",
            display_name="Claude Opus 4.7",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.015"),
            cost_per_1k_output_tokens=Decimal("0.075"),
        ),
        CanonicalModel(
            model_identifier="claude-sonnet-4-6",
            display_name="Claude Sonnet 4.6",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.003"),
            cost_per_1k_output_tokens=Decimal("0.015"),
        ),
        CanonicalModel(
            model_identifier="claude-haiku-4-5-20251001",
            display_name="Claude Haiku 4.5",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.0008"),
            cost_per_1k_output_tokens=Decimal("0.004"),
        ),
        CanonicalModel(
            model_identifier="claude-3-5-sonnet-20241022",
            display_name="Claude 3.5 Sonnet",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.003"),
            cost_per_1k_output_tokens=Decimal("0.015"),
        ),
        CanonicalModel(
            model_identifier="claude-3-5-haiku-20241022",
            display_name="Claude 3.5 Haiku",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.0008"),
            cost_per_1k_output_tokens=Decimal("0.004"),
        ),
    ],
    ProviderKind.OPENAI: [
        CanonicalModel(
            model_identifier="gpt-4o",
            display_name="GPT-4o",
            context_window=128000,
            cost_per_1k_input_tokens=Decimal("0.0025"),
            cost_per_1k_output_tokens=Decimal("0.01"),
        ),
        CanonicalModel(
            model_identifier="gpt-4o-mini",
            display_name="GPT-4o mini",
            context_window=128000,
            cost_per_1k_input_tokens=Decimal("0.00015"),
            cost_per_1k_output_tokens=Decimal("0.0006"),
        ),
        CanonicalModel(
            model_identifier="o3",
            display_name="o3",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.002"),
            cost_per_1k_output_tokens=Decimal("0.008"),
        ),
        CanonicalModel(
            model_identifier="o3-mini",
            display_name="o3-mini",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.00115"),
            cost_per_1k_output_tokens=Decimal("0.0046"),
        ),
        CanonicalModel(
            model_identifier="o4-mini",
            display_name="o4-mini",
            context_window=200000,
            cost_per_1k_input_tokens=Decimal("0.0011"),
            cost_per_1k_output_tokens=Decimal("0.0044"),
        ),
    ],
    ProviderKind.GOOGLE: [
        CanonicalModel(
            model_identifier="gemini-2.0-flash",
            display_name="Gemini 2.0 Flash",
            context_window=1048576,
            cost_per_1k_input_tokens=Decimal("0.0001"),
            cost_per_1k_output_tokens=Decimal("0.0004"),
        ),
        CanonicalModel(
            model_identifier="gemini-2.5-flash",
            display_name="Gemini 2.5 Flash",
            context_window=1048576,
            cost_per_1k_input_tokens=Decimal("0.00015"),
            cost_per_1k_output_tokens=Decimal("0.0006"),
        ),
        CanonicalModel(
            model_identifier="gemini-2.5-pro",
            display_name="Gemini 2.5 Pro",
            context_window=1048576,
            cost_per_1k_input_tokens=Decimal("0.00125"),
            cost_per_1k_output_tokens=Decimal("0.005"),
        ),
        CanonicalModel(
            model_identifier="gemini-1.5-pro",
            display_name="Gemini 1.5 Pro",
            context_window=2097152,
            cost_per_1k_input_tokens=Decimal("0.00125"),
            cost_per_1k_output_tokens=Decimal("0.005"),
        ),
        CanonicalModel(
            model_identifier="gemini-1.5-flash",
            display_name="Gemini 1.5 Flash",
            context_window=1048576,
            cost_per_1k_input_tokens=Decimal("0.0000375"),
            cost_per_1k_output_tokens=Decimal("0.00015"),
        ),
    ],
}


def lookup_canonical_models(kind: ProviderKind) -> list[CanonicalModel]:
    """Return the canonical models for a provider kind; empty for a kind
    with none. The provider's name plays no part."""
    return CANONICAL_MODELS.get(kind, [])
