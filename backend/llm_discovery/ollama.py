"""Ollama's per-model limits.

Ollama's model list gives ids only; a model's context length is in
``POST /api/show`` (``model_info.<architecture>.context_length``), one call per
model. So discovery lists ids as before and this runs ONLY for the model being
added or the saved models being refreshed: at most ``OLLAMA_SHOW_CONCURRENCY``
at a time, each call bounded by ``OLLAMA_SHOW_TIMEOUT_SECONDS``. A failure
leaves that model's fields unchanged and says so; it never fails the rest.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

import httpx

from backend import constants


@dataclass(frozen=True)
class OllamaLimits:
    context_window: int | None = None
    error: str | None = None


def show_url(base_url: str) -> str:
    """``/api/show`` lives at the server root, beside the OpenAI-compatible
    ``/v1`` the stored Base URL usually ends in."""
    root = base_url.rstrip("/")
    root = root.removesuffix("/v1")
    return f"{root}/api/show"


_NUM_CTX = re.compile(r"^\s*num_ctx\s+(\d+)\s*$", re.MULTILINE)


def _context_length(payload: object) -> int | None:
    """The context window Ollama runs the model with: ``num_ctx`` when the
    model's parameters set it (what a request really gets), else the model's
    own maximum, ``model_info.<architecture>.context_length``."""
    if isinstance(payload, dict) and isinstance(payload.get("parameters"), str):
        m = _NUM_CTX.search(payload["parameters"])
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    info = payload.get("model_info") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        return None
    for key, value in info.items():
        if (
            isinstance(key, str)
            and key.endswith(".context_length")
            and isinstance(value, int)
            and not isinstance(value, bool)
            and value > 0
        ):
            return value
    return None


async def _show_one(
    http: httpx.AsyncClient, url: str, headers: dict[str, str], model_id: str
) -> OllamaLimits:
    try:
        async with asyncio.timeout(constants.OLLAMA_SHOW_TIMEOUT_SECONDS):
            resp = await http.post(url, json={"model": model_id}, headers=headers)
    except (TimeoutError, httpx.TimeoutException):
        return OllamaLimits(
            error=f"Ollama did not answer within {constants.OLLAMA_SHOW_TIMEOUT_SECONDS:g} s"
        )
    except httpx.RequestError as exc:
        return OllamaLimits(error=f"Could not reach Ollama: {str(exc) or type(exc).__name__}")
    if resp.status_code >= 400:
        return OllamaLimits(error=f"Ollama answered HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError:
        return OllamaLimits(error="Ollama returned a non-JSON answer")
    context = _context_length(payload)
    if context is None:
        # Reachable and answered, but reports no context length: nothing to
        # fill, nothing wrong.
        return OllamaLimits()
    return OllamaLimits(context_window=context)


async def fetch_ollama_limits(
    base_url: str, api_key: str | None, model_ids: list[str]
) -> dict[str, OllamaLimits]:
    """The limits of ``model_ids`` (and only those), bounded as described in
    the module docstring."""
    if not model_ids:
        return {}
    url = show_url(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    gate = asyncio.Semaphore(constants.OLLAMA_SHOW_CONCURRENCY)

    async def bounded(http: httpx.AsyncClient, model_id: str) -> OllamaLimits:
        async with gate:
            return await _show_one(http, url, headers, model_id)

    async with httpx.AsyncClient(timeout=constants.OLLAMA_SHOW_TIMEOUT_SECONDS) as http:
        results = await asyncio.gather(*(bounded(http, m) for m in model_ids))
    return dict(zip(model_ids, results, strict=True))
