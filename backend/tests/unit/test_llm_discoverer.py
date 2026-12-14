"""``discover_models``: with no ``model_discovery_url`` it
GETs ``default_discovery_url`` for the provider's KIND, and picks the auth
header by the kind (``PROVIDER_KINDS[kind].discovery_auth``) — never by the
provider's name or the URL's host.

External seams faked: the HTTP transport (``httpx.MockTransport``, injected
into the ``httpx.AsyncClient`` the discoverer builds) and the two DB reads
on ``backend.services._llm_discovery`` (patched where the discoverer
imports that module).
"""

import uuid
from types import SimpleNamespace

import httpx
import pytest

from backend.db.constants import ProviderKind
from backend.llm_discovery import discoverer

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture
def captured(monkeypatch):
    """Route the discoverer's HTTP through a MockTransport; return the
    requests it made. Responds with an OpenAI-shaped list, or a Google-shaped
    one for a ``/v1beta/models`` URL."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/v1beta/models"):
            return httpx.Response(
                200, json={"models": [{"name": "models/gemini-x", "displayName": "Gemini X"}]}
            )
        return httpx.Response(200, json={"data": [{"id": "model-x"}]})

    def client_factory(*args, **kwargs):
        return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(handler), **kwargs)

    async def fake_credential(db, provider_id):
        return SimpleNamespace(api_key="sk-test")

    async def fake_existing(db, provider_id):
        return set()

    monkeypatch.setattr(discoverer.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(discoverer._llm_discovery, "get_decrypted_credential", fake_credential)
    monkeypatch.setattr(discoverer._llm_discovery, "existing_model_identifiers", fake_existing)
    return requests


def _provider(kind: str, base_url: str, model_discovery_url: str | None = None, name="p"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        kind=kind,
        base_url=base_url,
        model_discovery_url=model_discovery_url,
    )


_BEARER = {"authorization": "Bearer sk-test"}
_ANTHROPIC = {"x-api-key": "sk-test", "anthropic-version": "2023-06-01"}
_GOOGLE = {"x-goog-api-key": "sk-test"}

# kind -> (model-list path appended to the Base URL, auth headers)
_EXPECTED = {
    "anthropic": ("/v1/models", _ANTHROPIC),
    "google": ("/v1beta/models", _GOOGLE),
    "groq": ("/openai/v1/models", _BEARER),
    "mistral": ("/v1/models", _BEARER),
    "cohere": ("/v1/models", _BEARER),
    "xai": ("/models", _BEARER),
    **{
        k: ("/models", _BEARER)
        for k in (
            "openai",
            "openrouter",
            "deepseek",
            "together",
            "fireworks",
            "cerebras",
            "sambanova",
            "nebius",
            "moonshotai",
            "alibaba",
            "zai",
            "crusoe",
            "ovhcloud",
            "heroku",
            "vercel",
            "litellm",
            "openai_compatible",
            "ollama",
            "vllm",
        )
    },
}


def test_every_kind_but_huggingface_has_an_expectation():
    assert set(_EXPECTED) | {"huggingface"} == {k.value for k in ProviderKind}


@pytest.mark.parametrize("kind", sorted(_EXPECTED))
@pytest.mark.asyncio
async def test_default_url_and_header_per_kind(captured, kind):
    path, headers = _EXPECTED[kind]
    base_url = "https://h.example/base/"
    result = await discoverer.discover_models(_provider(kind, base_url), db=None)

    assert result.error is None, result
    assert [m.id for m in result.models] == ["gemini-x" if kind == "google" else "model-x"]
    assert len(captured) == 1
    assert str(captured[0].url.copy_with(query=None)) == f"https://h.example/base{path}"
    for header, value in headers.items():
        assert captured[0].headers[header] == value
    other = {"authorization", "x-api-key", "x-goog-api-key"} - set(headers)
    assert not other & set(captured[0].headers.keys())


@pytest.mark.parametrize(
    ("name", "kind", "headers"),
    [
        # The header follows the KIND, not the name or the host.
        ("anthropic", "openai_compatible", _BEARER),
        ("Claude via proxy", "anthropic", _ANTHROPIC),
        ("OpenAI", "google", _GOOGLE),
    ],
)
@pytest.mark.asyncio
async def test_the_kind_not_the_name_picks_the_header(captured, name, kind, headers):
    await discoverer.discover_models(
        _provider(kind, "https://proxy.anthropic.example/v1", name=name), db=None
    )
    for header, value in headers.items():
        assert captured[0].headers[header] == value


@pytest.mark.asyncio
async def test_an_explicit_discovery_url_wins(captured):
    await discoverer.discover_models(
        _provider("openai", "https://api.openai.com/v1", "https://custom.example/list"), db=None
    )
    assert str(captured[0].url) == "https://custom.example/list"


@pytest.mark.asyncio
async def test_huggingface_without_a_discovery_url_is_unavailable(captured):
    result = await discoverer.discover_models(
        _provider("huggingface", "https://endpoint.example"), db=None
    )
    assert result.models is None
    assert result.error.code == "unavailable"
    assert "Model Discovery URL" in result.error.message
    assert captured == []


@pytest.mark.asyncio
async def test_huggingface_with_a_discovery_url_uses_it_with_a_bearer_key(captured):
    result = await discoverer.discover_models(
        _provider("huggingface", "https://endpoint.example", "https://router.example/v1/models"),
        db=None,
    )
    assert result.error is None
    assert str(captured[0].url) == "https://router.example/v1/models"
    assert captured[0].headers["authorization"] == "Bearer sk-test"
