"""Every provider kind's SDK makes NO retry of its own — CollHive
owns every retry, so each attempt is traced and counted.

Each kind's model is built by ``_build_model`` and run against a provider
that answers every request with HTTP 503 (a status every SDK retries by
default). The network seam is the httpx / httpx2 connection transport
itself (``AsyncHTTPTransport.handle_async_request``), so whichever client a
kind's SDK builds — its own, the one CollHive hands it, or Hugging Face's
global one — the count is the number of requests that reached the wire.
xAI talks gRPC: its channel is checked for ``grpc.enable_retries`` off.
"""

from __future__ import annotations

import httpx
import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError

from backend.db.constants import ProviderKind
from backend.providers.registry import _build_model
from backend.providers.retry_policy import RetrySettings, retry_policy_of
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("sdk_base_url_env_cleared"),
    pytest.mark.unattributed_model_calls("an SDK retry probe, no turn"),
]

_URL = "https://provider.example/v1"
_MODEL_ID = {"openrouter": "openai/gpt-4o", "vercel": "openai/gpt-4o"}
_ERROR_BODY = {"error": {"message": "overloaded", "type": "server_error", "code": 503}}

# Every kind but xAI (gRPC, checked separately below).
_HTTP_KINDS = [k.value for k in ProviderKind if k != ProviderKind.XAI]


@pytest.fixture
def wire(monkeypatch) -> list[str]:
    """Answer every request on the wire with a 503 and record its URL."""
    seen: list[str] = []

    async def _httpx2(self, request):  # noqa: ARG001
        seen.append(str(request.url))
        return httpx2.Response(503, json=_ERROR_BODY, request=request)

    async def _httpx(self, request):  # noqa: ARG001
        seen.append(str(request.url))
        return httpx.Response(503, json=_ERROR_BODY, request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _httpx2)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _httpx)
    return seen


def _model(kind: str, settings: RetrySettings | None = None):
    return _build_model(
        _MODEL_ID.get(kind, "some-model"),
        ProviderKind(kind),
        _URL,
        "sk-dummy",
        retry_settings=settings,
    )


@pytest.mark.parametrize("kind", _HTTP_KINDS)
@pytest.mark.asyncio
async def test_the_sdk_makes_no_retry_of_its_own(kind, wire):
    """With the model's own retries at 0, a 503 reaches the wire ONCE."""
    model = _model(kind, RetrySettings(max_retries=0))
    with pytest.raises((ModelAPIError, Exception)):
        await Agent(model).run("hi")
    assert len(wire) == 1, (kind, wire)


def test_xai_grpc_retries_are_off(monkeypatch):
    """xAI's SDK enables gRPC retries (5 attempts on UNAVAILABLE) by default;
    the client CollHive's provider builds carries ``grpc.enable_retries`` 0."""
    import pydantic_ai.providers.xai as xai_provider

    built: list[dict] = []

    class _Recorder:
        def __init__(self, **kwargs):
            built.append(kwargs)

    monkeypatch.setattr(xai_provider, "AsyncClient", _Recorder)
    model = _model("xai")
    model._provider.client  # noqa: B018 — builds the lazy client
    assert built, "the xAI client was never built"
    assert ("grpc.enable_retries", 0) in built[-1]["channel_options"]


def test_a_built_model_carries_its_settings_and_untagged_ones_default():
    settings = RetrySettings(max_retries=7, honor_retry_after=False)
    assert retry_policy_of(_model("openai", settings)).settings == settings
    assert retry_policy_of(_model("openai")).settings == RetrySettings()
    assert retry_policy_of(object()).settings == RetrySettings()
