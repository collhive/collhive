"""A host-independent view of the provider kinds' SDK defaults.

``backend.providers.registry.default_base_url`` reads each provider class's
own default, and several classes — or the vendor clients they build — honour
an environment override for it. A test asserting the literal defaults would
otherwise fail on a box with, say, ``ANTHROPIC_BASE_URL`` set, and the
per-process cache would carry that value into later tests.

Import the fixture into a test module (``from backend.tests.fixtures.
provider_kinds import sdk_base_url_env_cleared``) and request it.
"""

import pytest

from backend.providers.registry import default_base_url

# Every Base URL override the pinned pydantic-ai provider classes, or the
# vendor clients they construct, read (grepped from the installed packages).
SDK_BASE_URL_ENV_VARS = (
    "ANTHROPIC_BASE_URL",  # anthropic.AsyncAnthropic
    "OPENAI_BASE_URL",  # openai.AsyncOpenAI / OpenAIProvider
    "GROQ_BASE_URL",  # GroqProvider / groq.AsyncGroq
    "GOOGLE_GEMINI_BASE_URL",  # google.genai
    "GOOGLE_VERTEX_BASE_URL",  # google.genai
    "CO_BASE_URL",  # CohereProvider
    "HEROKU_INFERENCE_URL",  # HerokuProvider
    "SAMBANOVA_BASE_URL",  # SambaNovaProvider
    "OLLAMA_BASE_URL",  # OllamaProvider
    "VLLM_BASE_URL",  # VLLMProvider
)


@pytest.fixture
def sdk_base_url_env_cleared(monkeypatch):
    """Unset every SDK Base URL override and empty ``default_base_url``'s
    cache before the test and after it, so neither the host's environment
    nor another test's cached value leaks in or out."""
    for var in SDK_BASE_URL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    default_base_url.cache_clear()
    yield
    default_base_url.cache_clear()
