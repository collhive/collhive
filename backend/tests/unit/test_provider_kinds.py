"""``backend.providers.registry``'s provider-kind table: the
explicit ``llm_providers.kind`` — never the provider's name — picks the
pydantic-ai model and provider classes, the SDK default Base URL and the
default model-list URL.

Replaces ``test_provider_sdk.py`` (its name rule, retired with it).
No network: building a model constructs its client, it sends nothing.
"""

import uuid
from datetime import UTC, datetime

import pytest

from backend.db.constants import ProviderKind
from backend.providers.registry import (
    PROVIDER_KINDS,
    _build_model,
    default_base_url,
    default_discovery_url,
)
from backend.schemas.providers import ProviderResponse
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401

# The pinned defaults below must not depend on the host's environment
# (e.g. ANTHROPIC_BASE_URL), nor leak a cached value to other tests.
pytestmark = pytest.mark.usefixtures("sdk_base_url_env_cleared")

# kind -> (model class name, SDK default Base URL or None). The URLs are the
# pinned pydantic-ai's own provider-class defaults (trailing slash
# stripped); a pydantic-ai upgrade that moves one fails here, on purpose.
_EXPECTED = {
    "anthropic": ("AnthropicModel", "https://api.anthropic.com"),
    "google": ("GoogleModel", "https://generativelanguage.googleapis.com"),
    "openai": ("OpenAIChatModel", "https://api.openai.com/v1"),
    "openrouter": ("OpenRouterModel", "https://openrouter.ai/api/v1"),
    "deepseek": ("OpenAIChatModel", "https://api.deepseek.com"),
    "together": ("OpenAIChatModel", "https://api.together.xyz/v1"),
    "fireworks": ("OpenAIChatModel", "https://api.fireworks.ai/inference/v1"),
    "cerebras": ("CerebrasModel", "https://api.cerebras.ai/v1"),
    "sambanova": ("OpenAIChatModel", "https://api.sambanova.ai/v1"),
    "nebius": ("OpenAIChatModel", "https://api.studio.nebius.com/v1"),
    "moonshotai": ("OpenAIChatModel", "https://api.moonshot.ai/v1"),
    "alibaba": ("OpenAIChatModel", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    "zai": ("ZaiModel", "https://api.z.ai/api/paas/v4"),
    "crusoe": ("CrusoeModel", "https://api.inference.crusoecloud.com/v1"),
    "ovhcloud": ("OpenAIChatModel", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"),
    "heroku": ("OpenAIChatModel", "https://us.inference.heroku.com/v1"),
    "vercel": ("OpenAIChatModel", "https://ai-gateway.vercel.sh/v1"),
    "litellm": ("OpenAIChatModel", None),
    "openai_compatible": ("OpenAIChatModel", None),
    "ollama": ("OllamaModel", None),
    "vllm": ("OpenAIChatModel", None),
    "groq": ("GroqModel", "https://api.groq.com"),
    "mistral": ("MistralModel", "https://api.mistral.ai"),
    "cohere": ("CohereModel", "https://api.cohere.com"),
    "huggingface": ("HuggingFaceModel", None),
    "xai": ("XaiModel", "https://api.x.ai/v1"),
}

# The SDK's model-name namespace: OpenRouter refuses an unprefixed id at
# construction; Vercel's gateway expects "vendor/model" ids too (not
# enforced at construction — prefixed here for realism).
_MODEL_ID = {"openrouter": "openai/gpt-4o", "vercel": "openai/gpt-4o"}

_CUSTOM_URL = "https://proxy.example/custom/v1"


def _model_id(kind: str) -> str:
    return _MODEL_ID.get(kind, "some-model")


def _effective_url(kind: str, model) -> str:
    """Where the built client actually sends requests."""
    provider = model._provider
    if kind == "mistral":
        return provider.client.sdk_configuration.server_url
    if kind == "cohere":
        return provider.client._client_wrapper.get_base_url()
    if kind == "huggingface":
        return provider.client.model
    if kind == "google":
        return provider.base_url
    if kind == "xai":
        return provider.api_host  # gRPC: the host only
    return str(provider.client.base_url)


def test_the_table_covers_exactly_the_26_kinds():
    assert set(PROVIDER_KINDS) == set(ProviderKind)
    assert len(ProviderKind) == 26
    assert set(_EXPECTED) == {k.value for k in ProviderKind}


@pytest.mark.parametrize("kind", [k.value for k in ProviderKind])
def test_every_kind_builds_its_model_class_with_a_dummy_key(kind):
    """Each of the 26 kinds builds with a dummy key — the SDK default URL,
    or a URL for the kinds without one — and gets the infer_model class."""
    url = default_base_url(ProviderKind(kind)) or _CUSTOM_URL
    model = _build_model(_model_id(kind), ProviderKind(kind), url, "sk-dummy")
    assert type(model).__name__ == _EXPECTED[kind][0]
    assert type(model) is PROVIDER_KINDS[ProviderKind(kind)].model_class


@pytest.mark.parametrize("kind", [k.value for k in ProviderKind])
def test_the_stored_base_url_is_where_the_client_sends(kind):
    """The stored Base URL wins over the SDK default for every kind, whether
    the class takes ``base_url``, ``api_base``, a prebuilt client, or (xAI)
    a gRPC host."""
    model = _build_model(_model_id(kind), ProviderKind(kind), _CUSTOM_URL, "sk-dummy")
    expected = "proxy.example" if kind == "xai" else _CUSTOM_URL
    assert _effective_url(kind, model).rstrip("/") == expected


@pytest.mark.parametrize("kind", [k.value for k in ProviderKind])
def test_default_base_url_per_kind(kind):
    assert default_base_url(ProviderKind(kind)) == _EXPECTED[kind][1]


@pytest.mark.parametrize(
    ("kind", "base_url", "expected"),
    [
        ("openai", "https://api.openai.com/v1", "https://api.openai.com/v1/models"),
        ("openai_compatible", "http://localhost:4000/v1/", "http://localhost:4000/v1/models"),
        ("anthropic", "https://api.anthropic.com", "https://api.anthropic.com/v1/models"),
        ("anthropic", "https://api.anthropic.com/", "https://api.anthropic.com/v1/models"),
        (
            "google",
            "https://generativelanguage.googleapis.com",
            "https://generativelanguage.googleapis.com/v1beta/models",
        ),
        ("groq", "https://api.groq.com", "https://api.groq.com/openai/v1/models"),
        ("mistral", "https://api.mistral.ai", "https://api.mistral.ai/v1/models"),
        ("cohere", "https://api.cohere.com", "https://api.cohere.com/v1/models"),
        ("xai", "https://api.x.ai/v1", "https://api.x.ai/v1/models"),
        ("ollama", "http://ollama:11434/v1", "http://ollama:11434/v1/models"),
        ("huggingface", "https://endpoint.example", None),
    ],
)
def test_default_discovery_url(kind, base_url, expected):
    assert default_discovery_url(ProviderKind(kind), base_url) == expected


@pytest.mark.parametrize(
    ("name", "kind", "base_url", "expected_default"),
    [
        ("OpenAI", "openai", "https://api.openai.com/v1", "https://api.openai.com/v1/models"),
        (
            "Anthropic (prod)",
            "anthropic",
            "https://api.anthropic.com",
            "https://api.anthropic.com/v1/models",
        ),
        ("my endpoint", "huggingface", "https://endpoint.example", None),
    ],
)
def test_provider_response_carries_the_stored_kind_and_discovery_default(
    name, kind, base_url, expected_default
):
    resp = ProviderResponse(
        id=uuid.uuid4(),
        name=name,
        kind=kind,
        base_url=base_url,
        org_id=None,
        default_params=None,
        model_discovery_url=None,
        enabled=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    dumped = resp.model_dump(mode="json")
    assert dumped["kind"] == kind
    assert "sdk" not in dumped
    assert dumped["discovery_url_default"] == expected_default


def test_org_id_reaches_the_client_for_kind_openai_only(monkeypatch):
    """Org ID is shown for kind openai — and is
    sent, as the OpenAI client's ``organization`` (OpenAI-Organization
    header), with the stored Base URL kept."""
    monkeypatch.delenv("OPENAI_ORG_ID", raising=False)  # the client's own fallback
    openai = _build_model("gpt-4o", ProviderKind.OPENAI, _CUSTOM_URL, "k", org_id="org-9")
    assert openai._provider.client.organization == "org-9"
    assert str(openai._provider.client.base_url).rstrip("/") == _CUSTOM_URL

    no_org = _build_model("gpt-4o", ProviderKind.OPENAI, _CUSTOM_URL, "k", org_id=None)
    assert no_org._provider.client.organization is None

    # A kind Org ID does not apply to never sends one, even if stored
    # (backfilled rows are openai_compatible: unchanged).
    for kind in (ProviderKind.OPENAI_COMPATIBLE, ProviderKind.DEEPSEEK):
        other = _build_model("m", kind, _CUSTOM_URL, "k", org_id="org-9")
        assert other._provider.client.organization is None, kind


def test_the_heroku_help_says_the_client_adds_v1():
    """HerokuProvider appends /v1 when the URL lacks it — the help says so."""
    help_text = PROVIDER_KINDS[ProviderKind.HEROKU].help_text
    assert "adds /v1" in help_text
    model = _build_model("m", ProviderKind.HEROKU, "https://h.example", "k")
    assert str(model._provider.client.base_url).rstrip("/") == "https://h.example/v1"
