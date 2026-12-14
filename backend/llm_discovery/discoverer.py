"""Discover models from an LLM provider's model-list endpoint."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from backend import constants
from backend.db.constants import ProviderKind
from backend.llm_discovery.known import fill_from_known_models
from backend.llm_discovery.ollama import fetch_ollama_limits
from backend.llm_discovery.parsers import parse_models_response
from backend.llm_discovery.schemas import DiscoveredModel, DiscoveryResult
from backend.providers.registry import PROVIDER_KINDS, DiscoveryAuth, default_discovery_url
from backend.services import _llm_discovery

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.providers import LlmProvider

logger = logging.getLogger(__name__)


def _auth_headers(kind: ProviderKind, api_key: str) -> dict[str, str]:
    """The model-list auth header for the provider's kind
    (``PROVIDER_KINDS[kind].discovery_auth``) — never derived
    from the provider's name or the discovery URL's host."""
    auth = PROVIDER_KINDS[kind].discovery_auth
    if auth == DiscoveryAuth.ANTHROPIC:
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    if auth == DiscoveryAuth.GOOGLE:
        return {"x-goog-api-key": api_key}
    return {"Authorization": f"Bearer {api_key}"}


@dataclass(frozen=True)
class ProviderEndpoint:
    """What a model-list request needs from a provider row, copied out so the
    caller can release its DB session before the network call."""

    kind: ProviderKind
    base_url: str
    model_discovery_url: str | None


def endpoint_of(provider: LlmProvider) -> ProviderEndpoint:
    return ProviderEndpoint(
        kind=ProviderKind(provider.kind),
        base_url=provider.base_url,
        model_discovery_url=provider.model_discovery_url,
    )


async def fetch_models(endpoint: ProviderEndpoint, api_key: str) -> DiscoveryResult:
    """GET the provider's model list and parse it, the limits it reports
     included; a field it does not report is filled from the known-models table.
    No database."""
    kind = endpoint.kind
    discovery_url = endpoint.model_discovery_url or default_discovery_url(kind, endpoint.base_url)
    if discovery_url is None:
        return DiscoveryResult.fail(
            "unavailable",
            f"{PROVIDER_KINDS[kind].label} has no default model list — "
            "set a Model Discovery URL on the provider",
        )

    models: list[DiscoveredModel] = []
    seen: set[str] = set()
    params: dict[str, str] = _first_page_params(kind)
    truncated = False
    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            for page in range(constants.DISCOVERY_MAX_PAGES):
                resp = await http.get(
                    discovery_url, headers=_auth_headers(kind, api_key), params=params or None
                )
                failure = _http_failure(resp, discovery_url)
                if failure is not None:
                    return failure
                try:
                    raw = resp.json()
                except Exception:
                    return DiscoveryResult.fail("parse", "Provider returned non-JSON response")
                parsed = parse_models_response(raw)
                if parsed is None:
                    if page == 0:
                        return DiscoveryResult.fail(
                            "shape_unrecognised",
                            "Response shape from discovery service not detected",
                        )
                    break
                for m in parsed:
                    if m.id not in seen:
                        seen.add(m.id)
                        models.append(m)
                params = _next_page_params(kind, raw)
                if not params:
                    break
            else:
                truncated = True
    except httpx.RequestError as exc:
        return DiscoveryResult.fail("network", f"Could not reach {discovery_url}: {exc}")

    result = DiscoveryResult.success(fill_from_known_models(kind, models))
    result.truncated = truncated
    return result


def _first_page_params(kind: ProviderKind) -> dict[str, str]:
    """Ask for the largest page where the provider paginates its list."""
    if kind == ProviderKind.ANTHROPIC:
        return {"limit": str(constants.DISCOVERY_PAGE_SIZE)}
    if kind == ProviderKind.GOOGLE:
        return {"pageSize": str(constants.DISCOVERY_PAGE_SIZE)}
    return {}


def _next_page_params(kind: ProviderKind, raw: object) -> dict[str, str]:
    """The query for the next page, or empty when the list ended."""
    if not isinstance(raw, dict):
        return {}
    if kind == ProviderKind.ANTHROPIC and raw.get("has_more") is True and raw.get("last_id"):
        return {"limit": str(constants.DISCOVERY_PAGE_SIZE), "after_id": str(raw["last_id"])}
    if kind == ProviderKind.GOOGLE and raw.get("nextPageToken"):
        return {
            "pageSize": str(constants.DISCOVERY_PAGE_SIZE),
            "pageToken": str(raw["nextPageToken"]),
        }
    return {}


def _http_failure(resp: httpx.Response, discovery_url: str) -> DiscoveryResult | None:
    if resp.status_code in (401, 403):
        return DiscoveryResult.fail(
            "auth", f"HTTP {resp.status_code} from provider — check credentials"
        )
    if resp.status_code == 404:
        return DiscoveryResult.fail("not_found", f"Discovery URL not found ({discovery_url})")
    if resp.status_code >= 400:
        return DiscoveryResult.fail("http", f"HTTP {resp.status_code}: {resp.text[:200]}")
    return None


async def add_ollama_limits(
    endpoint: ProviderEndpoint, api_key: str | None, models: list[DiscoveredModel]
) -> list[DiscoveredModel]:
    """For an Ollama provider, ask ``/api/show`` for each of ``models`` (the
    one being added, or the saved ones being refreshed — never the whole list)
    and fill the context window it reports. A failed call leaves that model
    unchanged and sets ``limits_error``. Other kinds: returned as is."""
    if endpoint.kind != ProviderKind.OLLAMA:
        return models
    found = await fetch_ollama_limits(endpoint.base_url, api_key, [m.id for m in models])
    out: list[DiscoveredModel] = []
    for m in models:
        got = found[m.id]
        if got.error is not None:
            out.append(m.model_copy(update={"limits_error": got.error}))
        elif got.context_window is not None:
            out.append(m.model_copy(update={"context_window": got.context_window}))
        else:
            out.append(m)
    return out


def annotate_discovery(result: DiscoveryResult, existing_ids: set[str]) -> DiscoveryResult:
    """Mark the models the provider already has saved."""
    if result.models is None:
        return result
    out = DiscoveryResult.success(
        [m.model_copy(update={"already_added": m.id in existing_ids}) for m in result.models]
    )
    out.truncated = result.truncated
    return out


async def discover_models_detached(
    endpoint: ProviderEndpoint, api_key: str | None, existing_ids: set[str]
) -> DiscoveryResult:
    """``discover_models`` without a DB session: the caller read the key and
    the saved ids, closed its session, and calls this."""
    if api_key is None:
        # The URL problem comes first: the admin fixes the config before the key.
        if (
            endpoint.model_discovery_url or default_discovery_url(endpoint.kind, endpoint.base_url)
        ) is None:
            return await fetch_models(endpoint, "")
        return DiscoveryResult.fail("missing_credentials", "No credentials on this provider")
    return annotate_discovery(await fetch_models(endpoint, api_key), existing_ids)


async def discover_models(provider: LlmProvider, db: AsyncSession) -> DiscoveryResult:
    row = await _llm_discovery.get_decrypted_credential(db, provider.id)
    existing_ids = await _llm_discovery.existing_model_identifiers(db, provider.id)
    return await discover_models_detached(
        endpoint_of(provider), row.api_key if row is not None else None, existing_ids
    )
