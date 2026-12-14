"""Discovery reads the limits a provider reports.

Parser shapes are the providers' real list responses (Anthropic's Models API
since Mar 2026, Gemini ``models.list``, OpenRouter ``/api/v1/models``, vLLM's
``/v1/models``), the cost conversion and the known-models fallback."""

from decimal import Decimal

from backend.db.constants import ProviderKind
from backend.llm_discovery.known import fill_from_known_models
from backend.llm_discovery.parsers import parse_models_response
from backend.llm_discovery.schemas import DiscoveredModel
from backend.providers.known_models import known_limits


def _by_id(models: list[DiscoveredModel]) -> dict[str, DiscoveredModel]:
    return {m.id: m for m in models}


def test_anthropic_reports_context_and_output_cap():
    raw = {
        "data": [
            {
                "type": "model",
                "id": "claude-sonnet-4-6",
                "display_name": "Claude Sonnet 4.6",
                "created_at": "2026-02-17T00:00:00Z",
                "max_input_tokens": 1000000,
                "max_tokens": 64000,
                "capabilities": {"image_input": {"supported": True}},
            },
            {"type": "model", "id": "claude-old", "display_name": "Old"},
        ],
        "has_more": False,
        "first_id": "claude-sonnet-4-6",
        "last_id": "claude-old",
    }
    m = _by_id(parse_models_response(raw))
    assert m["claude-sonnet-4-6"].context_window == 1000000
    assert m["claude-sonnet-4-6"].max_output_tokens == 64000
    assert m["claude-sonnet-4-6"].display_name == "Claude Sonnet 4.6"
    assert m["claude-old"].context_window is None
    assert m["claude-old"].max_output_tokens is None


def test_gemini_reports_input_and_output_token_limits():
    raw = {
        "models": [
            {
                "name": "models/gemini-2.5-pro",
                "displayName": "Gemini 2.5 Pro",
                "inputTokenLimit": 1048576,
                "outputTokenLimit": 65536,
                "supportedGenerationMethods": ["generateContent"],
            },
            {"name": "models/embedding-001"},
        ]
    }
    m = _by_id(parse_models_response(raw))
    assert m["gemini-2.5-pro"].context_window == 1048576
    assert m["gemini-2.5-pro"].max_output_tokens == 65536
    assert m["embedding-001"].context_window is None


def test_openrouter_reports_limits_and_converts_pricing_to_per_1k():
    raw = {
        "data": [
            {
                "id": "anthropic/claude-sonnet-4",
                "name": "Anthropic: Claude Sonnet 4",
                "context_length": 200000,
                "top_provider": {"context_length": 200000, "max_completion_tokens": 64000},
                "pricing": {"prompt": "0.000003", "completion": "0.000015", "request": "0"},
            },
            {
                "id": "free/model",
                "context_length": 8192,
                "top_provider": {"max_completion_tokens": None},
                "pricing": {"prompt": "0", "completion": "0"},
            },
        ]
    }
    m = _by_id(parse_models_response(raw))
    sonnet = m["anthropic/claude-sonnet-4"]
    assert sonnet.context_window == 200000
    assert sonnet.max_output_tokens == 64000
    # USD per token x 1000 = the column's USD per 1k tokens.
    assert sonnet.cost_per_1k_input_tokens == Decimal("0.003")
    assert sonnet.cost_per_1k_output_tokens == Decimal("0.015")
    free = m["free/model"]
    assert free.max_output_tokens is None
    assert free.cost_per_1k_input_tokens == Decimal("0")


def test_openrouter_unparseable_or_negative_pricing_is_unreported():
    raw = {
        "data": [
            {
                "id": "x/y",
                "context_length": 4096,
                "pricing": {"prompt": "-1", "completion": "n/a"},
            }
        ]
    }
    (model,) = parse_models_response(raw)
    assert model.cost_per_1k_input_tokens is None
    assert model.cost_per_1k_output_tokens is None


def test_vllm_reports_max_model_len():
    raw = {
        "object": "list",
        "data": [
            {
                "id": "meta-llama/Llama-3.1-8B",
                "object": "model",
                "owned_by": "vllm",
                "max_model_len": 131072,
            }
        ],
    }
    (model,) = parse_models_response(raw)
    assert model.context_window == 131072
    assert model.max_output_tokens is None


def test_openai_reports_nothing():
    raw = {"object": "list", "data": [{"id": "gpt-4o", "object": "model", "owned_by": "openai"}]}
    (model,) = parse_models_response(raw)
    assert model.context_window is None
    assert model.max_output_tokens is None
    assert model.cost_per_1k_input_tokens is None


def test_non_integer_or_non_positive_limits_are_unreported():
    raw = {
        "data": [
            {"id": "a", "context_length": "lots"},
            {"id": "b", "context_length": 0},
            {"id": "c", "context_length": True},
        ]
    }
    m = _by_id(parse_models_response(raw))
    assert all(x.context_window is None for x in m.values())


# --- known-models fallback -------------------------------------------------


def test_known_models_cover_openai_limits_and_costs():
    k = known_limits(ProviderKind.OPENAI, "gpt-4o")
    assert k is not None
    assert k.context_window == 128000
    assert k.max_output_tokens == 16384
    assert k.cost_per_1k_input_tokens == Decimal("0.0025")


def test_known_models_match_a_dated_snapshot_by_its_base_id():
    assert known_limits(ProviderKind.OPENAI, "gpt-4o-2024-08-06") == known_limits(
        ProviderKind.OPENAI, "gpt-4o"
    )
    assert known_limits(ProviderKind.OPENAI, "gpt-4o-mini-2024-07-18") == known_limits(
        ProviderKind.OPENAI, "gpt-4o-mini"
    )


def test_known_models_do_not_guess_by_prefix():
    assert known_limits(ProviderKind.OPENAI, "gpt-4o-audio-preview") is None
    assert known_limits(ProviderKind.OPENAI, "o3-pro") is None
    assert known_limits(ProviderKind.OLLAMA, "gpt-4o") is None


def test_fallback_fills_only_what_the_provider_did_not_report():
    reported = DiscoveredModel(id="gpt-4o", context_window=64000)
    (out,) = fill_from_known_models(ProviderKind.OPENAI, [reported])
    assert out.context_window == 64000  # the provider's value wins
    assert out.max_output_tokens == 16384  # filled
    assert out.cost_per_1k_output_tokens == Decimal("0.01")
    assert out.known_fields == [
        "max_output_tokens",
        "cost_per_1k_input_tokens",
        "cost_per_1k_output_tokens",
    ]


def test_fallback_leaves_unknown_models_empty():
    (out,) = fill_from_known_models(ProviderKind.OPENAI, [DiscoveredModel(id="brand-new")])
    assert out.context_window is None
    assert out.known_fields == []
