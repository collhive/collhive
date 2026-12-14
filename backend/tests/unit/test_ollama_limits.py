"""Ollama's context length comes from ``POST /api/show``, one call
per model - made only for the models asked about, at most
``OLLAMA_SHOW_CONCURRENCY`` at a time, each bounded by a timeout; a failure
leaves that model's fields unchanged and says so.

Only the HTTP transport is faked (``httpx.MockTransport``)."""

import asyncio

import httpx
import pytest

from backend import constants
from backend.db.constants import ProviderKind
from backend.llm_discovery import discoverer, ollama
from backend.llm_discovery.discoverer import ProviderEndpoint, add_ollama_limits
from backend.llm_discovery.schemas import DiscoveredModel

_REAL = httpx.AsyncClient


def _install(monkeypatch, handler):
    def factory(*args, **kwargs):
        return _REAL(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ollama.httpx, "AsyncClient", factory)


def _show(arch: str, ctx: int) -> dict:
    return {"model_info": {"general.architecture": arch, f"{arch}.context_length": ctx}}


def test_show_url_sits_at_the_server_root_beside_v1():
    assert ollama.show_url("http://host:11434/v1") == "http://host:11434/api/show"
    assert ollama.show_url("http://host:11434/v1/") == "http://host:11434/api/show"
    assert ollama.show_url("http://host:11434") == "http://host:11434/api/show"


@pytest.mark.asyncio
async def test_reads_the_architecture_prefixed_context_length(monkeypatch):
    seen: list[httpx.Request] = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json=_show("llama", 131072))

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h:11434/v1", "k", ["llama3.1:8b"])
    assert got["llama3.1:8b"].context_window == 131072
    assert seen[0].url.path == "/api/show"
    assert seen[0].headers["authorization"] == "Bearer k"
    assert b'"model":"llama3.1:8b"' in seen[0].content.replace(b" ", b"")


@pytest.mark.asyncio
async def test_no_call_for_no_models(monkeypatch):
    async def handler(request):
        raise AssertionError("no call expected")

    _install(monkeypatch, handler)
    assert await ollama.fetch_ollama_limits("http://h", None, []) == {}


@pytest.mark.asyncio
async def test_at_most_four_in_flight(monkeypatch):
    assert constants.OLLAMA_SHOW_CONCURRENCY == 4
    in_flight = 0
    peak = 0

    async def handler(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return httpx.Response(200, json=_show("qwen2", 32768))

    _install(monkeypatch, handler)
    ids = [f"m{i}" for i in range(11)]
    got = await ollama.fetch_ollama_limits("http://h", None, ids)
    assert peak == 4
    assert all(got[i].context_window == 32768 for i in ids)


@pytest.mark.asyncio
async def test_a_slow_call_times_out_and_does_not_fail_the_others(monkeypatch):
    monkeypatch.setattr(constants, "OLLAMA_SHOW_TIMEOUT_SECONDS", 0.05)

    async def handler(request):
        if b"slow" in request.content:
            await asyncio.sleep(1)
        return httpx.Response(200, json=_show("llama", 8192))

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["slow", "fast"])
    assert got["slow"].context_window is None
    assert "did not answer" in got["slow"].error
    assert got["fast"].context_window == 8192
    assert got["fast"].error is None


@pytest.mark.asyncio
async def test_http_error_and_unreachable_are_reported_per_model(monkeypatch):
    async def handler(request):
        if b"missing" in request.content:
            return httpx.Response(404, json={"error": "model not found"})
        raise httpx.ConnectError("refused")

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["missing", "down"])
    assert got["missing"].error == "Ollama answered HTTP 404"
    assert "Could not reach Ollama" in got["down"].error


@pytest.mark.asyncio
async def test_an_answer_without_a_context_length_is_nothing_to_fill_not_an_error(monkeypatch):
    async def handler(request):
        return httpx.Response(200, json={"model_info": {"general.architecture": "x"}})

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["m"])
    assert got["m"].context_window is None
    assert got["m"].error is None


@pytest.mark.asyncio
async def test_add_ollama_limits_marks_a_failed_model_and_fills_the_rest(monkeypatch):
    async def handler(request):
        if b"bad" in request.content:
            return httpx.Response(500)
        return httpx.Response(200, json=_show("llama", 4096))

    _install(monkeypatch, handler)
    endpoint = ProviderEndpoint(ProviderKind.OLLAMA, "http://h:11434/v1", None)
    out = await add_ollama_limits(
        endpoint, None, [DiscoveredModel(id="good"), DiscoveredModel(id="bad")]
    )
    by = {m.id: m for m in out}
    assert by["good"].context_window == 4096
    assert by["good"].limits_error is None
    assert by["bad"].context_window is None
    assert by["bad"].limits_error == "Ollama answered HTTP 500"


@pytest.mark.asyncio
async def test_other_kinds_make_no_show_call(monkeypatch):
    async def handler(request):
        raise AssertionError("no call expected")

    _install(monkeypatch, handler)
    endpoint = ProviderEndpoint(ProviderKind.VLLM, "http://h/v1", None)
    models = [DiscoveredModel(id="m")]
    assert await add_ollama_limits(endpoint, None, models) == models
    assert discoverer.add_ollama_limits is add_ollama_limits


# --- the real client timeout, num_ctx, empty exception text ---


@pytest.mark.asyncio
async def test_a_server_that_never_answers_times_out_at_the_constant():
    """A real socket that accepts and never replies: the call ends at the
    constant (httpx's own timeout), with the readable message."""
    import time

    held: list = []

    async def accept(reader, writer):
        held.append(writer)  # never answer
        await asyncio.sleep(30)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    old = constants.OLLAMA_SHOW_TIMEOUT_SECONDS
    constants.OLLAMA_SHOW_TIMEOUT_SECONDS = 0.3
    try:
        started = time.monotonic()
        got = await ollama.fetch_ollama_limits(f"http://127.0.0.1:{port}/v1", None, ["m"])
        elapsed = time.monotonic() - started
    finally:
        constants.OLLAMA_SHOW_TIMEOUT_SECONDS = old
        server.close()
        for w in held:
            w.close()
    assert elapsed < 2
    assert got["m"].error == "Ollama did not answer within 0.3 s"


@pytest.mark.asyncio
async def test_a_timeout_exception_from_the_client_is_reported_as_a_timeout(monkeypatch):
    async def handler(request):
        raise httpx.ReadTimeout("")

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["m"])
    assert "did not answer within" in got["m"].error


@pytest.mark.asyncio
async def test_an_exception_with_no_text_is_reported_by_its_type(monkeypatch):
    async def handler(request):
        raise httpx.ConnectError("")

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["m"])
    assert got["m"].error == "Could not reach Ollama: ConnectError"


@pytest.mark.asyncio
async def test_num_ctx_in_the_parameters_wins_over_the_model_maximum(monkeypatch):
    async def handler(request):
        return httpx.Response(
            200,
            json={
                "parameters": "stop <|eot|>\nnum_ctx                        8192\n",
                "model_info": {"llama.context_length": 131072},
            },
        )

    _install(monkeypatch, handler)
    got = await ollama.fetch_ollama_limits("http://h", None, ["m"])
    assert got["m"].context_window == 8192


@pytest.mark.asyncio
async def test_the_client_is_built_with_the_timeout_constant(monkeypatch):
    seen: dict = {}

    def factory(*args, **kwargs):
        seen.update(kwargs)

        def handler(request):
            return httpx.Response(200, json=_show("llama", 4096))

        return _REAL(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ollama.httpx, "AsyncClient", factory)
    monkeypatch.setattr(constants, "OLLAMA_SHOW_TIMEOUT_SECONDS", 1.234)
    await ollama.fetch_ollama_limits("http://h", None, ["m"])
    assert seen["timeout"] == 1.234
