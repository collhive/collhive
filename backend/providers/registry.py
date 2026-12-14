from __future__ import annotations

import functools
import importlib
import logging
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID

# The three SDKs every earlier provider was built with load at import, as
# they always have (the first model build — and the first GET
# /api/admin/providers/kinds — would otherwise pay ~3 s for them); every
# other kind's classes load on first use (see PROVIDER_KINDS).
import pydantic_ai.models.anthropic  # noqa: F401
import pydantic_ai.models.google  # noqa: F401
import pydantic_ai.models.openai  # noqa: F401
import pydantic_ai.providers.anthropic  # noqa: F401
import pydantic_ai.providers.google  # noqa: F401
import pydantic_ai.providers.openai  # noqa: F401
from pydantic_ai.exceptions import UserError
from pydantic_ai.models import Model

from backend.activity.tracked_model import TrackedModel
from backend.constants import MODEL_CACHE_TTL_SECONDS
from backend.db.constants import ProviderKind
from backend.providers.labels import ModelLabel, tag_model
from backend.providers.retry_policy import (
    RetryPolicy,
    RetrySettings,
    settings_from_row,
    tag_retry_policy,
)
from backend.providers.retry_transport import retrying_httpx2_client, retrying_httpx_client
from backend.providers.thinking_budget import thinking_budget_settings
from backend.providers.tool_result_limit import resolve_tool_result_limit
from backend.services import _provider_registry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ── In-process model-object cache ────────────────────────────────────────────
#
# Maps model_id (UUID) → (built Model instance, cached_at monotonic timestamp).
# A cached Model holds the pydantic-ai provider client, which in turn holds an
# httpx AsyncClient with keep-alive connection pool — this is the primary win.
# Warm turns within a conversation skip the 3-table JOIN + pgp_sym_decrypt and
# reuse the existing TCP+TLS connection to the LLM provider.
#
# INVALIDATION — every SERVICE function that mutates provider / model /
# credentials state calls clear_model_cache() immediately after its own commit
# (the call sites moved from the REST routes into backend/services/, so
# the invariant holds for every caller — REST, Admin Control tool, or CLI —
# and cannot be forgotten per-endpoint).  Any future mutating service function
# that touches llm_providers, llm_models, or llm_provider_credentials MUST do
# the same — add the call and update this list.
#
# Current invalidation list (as of 2026-08-25 — all in backend/services/):
#   providers.py  : update_provider, rotate_provider_key, enable_provider,
#                   disable_provider, delete_provider
#   llm_models.py : create_model (harmless but cheap), update_model,
#                   enable_model, disable_model, delete_model
#   credentials.py: rekey_credentials       (re-encrypts llm_provider_credentials)
#
# NOT invalidated (read-only or non-credential operations):
#   list_providers / get_provider / list_provider_summaries
#   create_provider          (a brand-new provider cannot be cached yet)
#   discover_provider_models (read-only)
#   rotate_oauth_tokens      (only touches oauth_tokens, not provider creds)
#
# SECURITY NOTE — cached Model objects hold the *decrypted* provider API key
# inside the provider client for up to MODEL_CACHE_TTL_SECONDS.  This is
# acceptable in this single-tenant backend: the process already holds the
# pgcrypto master key and constructs the same plaintext on every call; caching
# does not expand the attack surface.  Dropped references on clear_model_cache()
# are GC'd; no explicit httpx client-close choreography is needed.
#
# MULTI-WORKER NOTE — each worker process has its own cache.  Admin mutations
# that call clear_model_cache() only clear the cache in the worker that handled
# that request.  Other workers become consistent within MODEL_CACHE_TTL_SECONDS
# via TTL expiry.  This is the accepted trade-off for a single-tenant deployment;
# operators who require immediate cross-worker propagation should set
# MODEL_CACHE_TTL_SECONDS to a lower value via a code change.
# ─────────────────────────────────────────────────────────────────────────────
_model_cache: dict[UUID, tuple[Model, float]] = {}


def clear_model_cache() -> None:
    """Full clear of the in-process model cache.

    Called (after commit) by every service function that mutates provider,
    model, or credential state so that the next resolve_model() call hits
    the DB fresh.
    """
    _model_cache.clear()
    logger.info("Model cache cleared")


class ModelNotFoundError(Exception):
    """No llm_models row exists for the given model_id."""


class ModelUnavailableError(Exception):
    """Model or its provider is disabled."""


async def is_model_available(model_id: UUID, db: AsyncSession) -> bool:
    """Return True only if both the model and its provider are enabled."""
    row = await _provider_registry.get_model_and_provider_enabled(db, model_id)
    if row is None:
        return False
    model_enabled, provider_enabled = row
    return bool(model_enabled and provider_enabled)


async def resolve_model(model_id: UUID, db: AsyncSession) -> Model:
    """Look up model + provider + credentials, decrypt the API key, return a PydanticAI Model.

    Results are cached in-process for MODEL_CACHE_TTL_SECONDS.  A stale entry
    falls through to a fresh DB resolve and overwrites the cache slot.  The cache
    is fully cleared by clear_model_cache() after any admin mutation to provider,
    model, or credential rows.

    The decrypted key is used only to construct the client object and is not stored
    outside the cache.
    Raises ModelNotFoundError if the model_id is unknown.
    Raises ModelUnavailableError if the model or provider is disabled, or if
    the kind's SDK refuses to BUILD it: a
    pydantic-ai ``UserError`` at construction — OpenRouter, for one, rejects
    an id without its upstream-provider prefix. Only ``UserError`` is
    wrapped: any other exception (a programming error) propagates as itself. Wrapping it
    here lets every caller's existing handling apply (a backup is skipped
    with a warning, a primary surfaces as model-unavailable) instead of a
    bare SDK error aborting the turn. Errors while CALLING the model are
    not affected — this only covers construction.
    """
    now = time.monotonic()
    cached = _model_cache.get(model_id)
    if cached is not None:
        model_obj, cached_at = cached
        if now - cached_at < MODEL_CACHE_TTL_SECONDS:
            return model_obj
        # Stale — fall through to a fresh resolve below.

    row = await _provider_registry.get_model_provider_credential_row(db, model_id)

    if row is None:
        raise ModelNotFoundError(f"No model found for id {model_id}")

    if not row.model_enabled or not row.provider_enabled:
        raise ModelUnavailableError(f"Model {model_id} or its provider is disabled")

    try:
        built = _build_model(
            model_identifier=row.model_identifier,
            kind=ProviderKind(row.provider_kind),
            base_url=row.base_url,
            api_key=row.api_key,
            thinking_level=row.thinking_level,
            max_output_tokens=row.max_output_tokens,
            thinking_budget_tokens=row.thinking_budget_tokens,
            model_id=str(model_id),
            display_name=getattr(row, "display_name", None),
            org_id=row.org_id,
            retry_settings=settings_from_row(row),
        )
    except UserError as exc:
        # The SDK refusing the stored configuration (OpenRouter's unprefixed
        # id) — anything else is a bug and propagates as itself.
        raise ModelUnavailableError(f"Model {model_id} could not be built: {exc}") from exc
    # Every resolved model counts its calls while they run. The
    # wrapper delegates all else; its label is tagged on it (below), its retry
    # policy is read through to the wrapped model (`__getattr__`).
    built = TrackedModel(built, model_id)
    # The trace rows name a model by its display name.
    tag_model(
        built,
        ModelLabel(
            display_name=getattr(row, "display_name", None) or row.model_identifier,
            identifier=row.model_identifier,
            provider=getattr(row, "provider_name", None),
            tool_result_chars=resolve_tool_result_limit(
                getattr(row, "context_window", None), getattr(row, "max_tool_result_chars", None)
            ),
            context_window=getattr(row, "context_window", None),
            max_output_tokens=row.max_output_tokens,
            model_id=str(model_id),
        ),
    )
    _model_cache[model_id] = (built, now)
    return built


# ── Provider kinds ──────────────────────────────────────────────
#
# A provider's ``kind`` (``llm_providers.kind``, ``ProviderKind``) picks the
# pydantic-ai provider class its models are built with, and so the default
# Base URL, the auth header and the model-name namespace. ``PROVIDER_KINDS``
# below is the ONE table that encodes it; nothing else in CollHive derives an
# SDK, a default URL or a discovery path from a provider's name or URL.
#
# The chat model class follows ``pydantic_ai.models.infer_model``'s own
# dispatch, with one deliberate exception: ``infer_model`` builds an
# ``OpenAIResponsesModel`` for ``openai``, CollHive builds ``OpenAIChatModel``
# for it like every other OpenAI-compatible kind (decision: the chat
# completions path is the one CollHive's streaming, usage audit and thinking
# settings are built and tested against).
#
# Classes are named by import path and loaded on first use (bar the three
# core SDKs imported above): five kinds pull in a vendor client library
# (groq, mistralai, cohere, huggingface_hub, xai_sdk + gRPC) that a
# deployment using none of them should not pay for at boot.


class _BaseUrlVia(StrEnum):
    """How the stored Base URL reaches the provider class — they do not all
    take a ``base_url`` argument."""

    BASE_URL = "base_url"  # ``Provider(api_key=..., base_url=...)``
    API_BASE = "api_base"  # LiteLLM's ``api_base``
    # The class has a fixed URL and no URL argument: hand it an ``AsyncOpenAI``
    # client built on the stored URL.
    OPENAI_CLIENT = "openai_client"
    COHERE_CLIENT = "cohere_client"  # same, for Cohere's ``AsyncClientV2``
    # xAI talks gRPC: only the URL's host is used (``api_host``).
    XAI_API_HOST = "xai_api_host"


class BaseUrlRule(StrEnum):
    """What the Base URL field holds for a kind — drives the admin's help
    text and the ``base_url_required`` check."""

    # The SDK appends its own versioned path to a host-only URL.
    HOST_ONLY = "host_only"
    # An OpenAI-style API root: the client appends only ``/chat/completions``.
    INCLUDE_VERSION = "include_version"
    # The SDK has no usable default: the admin must type the URL.
    REQUIRED = "required"


class DiscoveryAuth(StrEnum):
    """The model-list request's auth header."""

    ANTHROPIC = "anthropic"  # x-api-key + anthropic-version
    GOOGLE = "google"  # x-goog-api-key
    BEARER = "bearer"  # Authorization: Bearer


_BASE_URL_HELP = {
    BaseUrlRule.HOST_ONLY: (
        "Host only, as in the default — the SDK appends its own versioned path."
    ),
    BaseUrlRule.INCLUDE_VERSION: (
        "The API root as in the default, including any version segment — "
        "the client appends only /chat/completions."
    ),
    BaseUrlRule.REQUIRED: (
        "Required — this kind has no default. The server's OpenAI-compatible "
        "API root, including its version segment (usually ending in /v1); the "
        "client appends only /chat/completions."
    ),
}


@dataclass(frozen=True)
class KindSpec:
    """One row of ``PROVIDER_KINDS``."""

    label: str
    model_class_path: str  # "module:Class"
    provider_class_path: str  # "module:Class"
    base_url_via: _BaseUrlVia
    base_url_rule: BaseUrlRule
    # Appended to the Base URL for the default model-list URL; None = this
    # kind's SDK exposes no model listing over HTTP, so Discover needs an
    # explicit Model Discovery URL.
    discovery_path: str | None
    discovery_auth: DiscoveryAuth = DiscoveryAuth.BEARER
    org_id_applies: bool = False
    base_url_help: str | None = None  # overrides the rule's text

    @property
    def model_class(self) -> type[Model]:
        return _load(self.model_class_path)

    @property
    def provider_class(self) -> type[Any]:
        return _load(self.provider_class_path)

    @property
    def base_url_required(self) -> bool:
        return self.base_url_rule == BaseUrlRule.REQUIRED

    @property
    def help_text(self) -> str:
        return self.base_url_help or _BASE_URL_HELP[self.base_url_rule]


_M = "pydantic_ai.models."
_P = "pydantic_ai.providers."
_OPENAI_CHAT = _M + "openai:OpenAIChatModel"


def _openai_family(
    label: str,
    provider: str,
    *,
    model: str = _OPENAI_CHAT,
    via: _BaseUrlVia = _BaseUrlVia.OPENAI_CLIENT,
    rule: BaseUrlRule = BaseUrlRule.INCLUDE_VERSION,
    org_id_applies: bool = False,
    base_url_help: str | None = None,
) -> KindSpec:
    """A kind served over the OpenAI chat-completions API: discovery is
    ``{base}/models`` with a Bearer key (the Base URL carries the version)."""
    return KindSpec(
        label=label,
        model_class_path=model,
        provider_class_path=_P + provider,
        base_url_via=via,
        base_url_rule=rule,
        discovery_path="/models",
        org_id_applies=org_id_applies,
        base_url_help=base_url_help,
    )


PROVIDER_KINDS: dict[ProviderKind, KindSpec] = {
    ProviderKind.ANTHROPIC: KindSpec(
        label="Anthropic",
        model_class_path=_M + "anthropic:AnthropicModel",
        provider_class_path=_P + "anthropic:AnthropicProvider",
        base_url_via=_BaseUrlVia.BASE_URL,
        base_url_rule=BaseUrlRule.HOST_ONLY,
        discovery_path="/v1/models",
        discovery_auth=DiscoveryAuth.ANTHROPIC,
    ),
    ProviderKind.GOOGLE: KindSpec(
        label="Google (Gemini API)",
        model_class_path=_M + "google:GoogleModel",
        provider_class_path=_P + "google:GoogleProvider",
        base_url_via=_BaseUrlVia.BASE_URL,
        base_url_rule=BaseUrlRule.HOST_ONLY,
        discovery_path="/v1beta/models",
        discovery_auth=DiscoveryAuth.GOOGLE,
    ),
    ProviderKind.OPENAI: _openai_family(
        "OpenAI", "openai:OpenAIProvider", via=_BaseUrlVia.BASE_URL, org_id_applies=True
    ),
    ProviderKind.OPENROUTER: _openai_family(
        "OpenRouter", "openrouter:OpenRouterProvider", model=_M + "openrouter:OpenRouterModel"
    ),
    ProviderKind.DEEPSEEK: _openai_family("DeepSeek", "deepseek:DeepSeekProvider"),
    ProviderKind.TOGETHER: _openai_family("Together AI", "together:TogetherProvider"),
    ProviderKind.FIREWORKS: _openai_family("Fireworks AI", "fireworks:FireworksProvider"),
    ProviderKind.CEREBRAS: _openai_family(
        "Cerebras", "cerebras:CerebrasProvider", model=_M + "cerebras:CerebrasModel"
    ),
    ProviderKind.SAMBANOVA: _openai_family(
        "SambaNova", "sambanova:SambaNovaProvider", via=_BaseUrlVia.BASE_URL
    ),
    ProviderKind.NEBIUS: _openai_family("Nebius AI Studio", "nebius:NebiusProvider"),
    ProviderKind.MOONSHOTAI: _openai_family("Moonshot AI", "moonshotai:MoonshotAIProvider"),
    ProviderKind.ALIBABA: _openai_family(
        "Alibaba Cloud (DashScope)", "alibaba:AlibabaProvider", via=_BaseUrlVia.BASE_URL
    ),
    ProviderKind.ZAI: _openai_family("Z.AI", "zai:ZaiProvider", model=_M + "zai:ZaiModel"),
    ProviderKind.CRUSOE: _openai_family(
        "Crusoe", "crusoe:CrusoeProvider", model=_M + "crusoe:CrusoeModel"
    ),
    ProviderKind.OVHCLOUD: _openai_family("OVHcloud AI Endpoints", "ovhcloud:OVHcloudProvider"),
    ProviderKind.HEROKU: _openai_family(
        "Heroku Inference",
        "heroku:HerokuProvider",
        via=_BaseUrlVia.BASE_URL,
        # HerokuProvider adds /v1 itself when the URL does not end in it.
        base_url_help=(
            "The inference host as in the default — the client adds /v1 if the URL "
            "lacks it, then appends /chat/completions."
        ),
    ),
    ProviderKind.VERCEL: _openai_family("Vercel AI Gateway", "vercel:VercelProvider"),
    # LiteLLMProvider's own default is OpenAI's URL (it falls back to the
    # OpenAI client's), never a LiteLLM proxy's — so, like the generic kind,
    # the URL is required, not prefilled.
    ProviderKind.LITELLM: _openai_family(
        "LiteLLM proxy",
        "litellm:LiteLLMProvider",
        via=_BaseUrlVia.API_BASE,
        rule=BaseUrlRule.REQUIRED,
    ),
    ProviderKind.OPENAI_COMPATIBLE: _openai_family(
        "OpenAI-compatible (generic)",
        "openai:OpenAIProvider",
        via=_BaseUrlVia.BASE_URL,
        rule=BaseUrlRule.REQUIRED,
    ),
    ProviderKind.OLLAMA: _openai_family(
        "Ollama",
        "ollama:OllamaProvider",
        model=_M + "ollama:OllamaModel",
        via=_BaseUrlVia.BASE_URL,
        rule=BaseUrlRule.REQUIRED,
    ),
    ProviderKind.VLLM: _openai_family(
        "vLLM", "vllm:VLLMProvider", via=_BaseUrlVia.BASE_URL, rule=BaseUrlRule.REQUIRED
    ),
    ProviderKind.GROQ: KindSpec(
        label="Groq",
        model_class_path=_M + "groq:GroqModel",
        provider_class_path=_P + "groq:GroqProvider",
        base_url_via=_BaseUrlVia.BASE_URL,
        base_url_rule=BaseUrlRule.HOST_ONLY,
        # The groq client's own `models.list()` path.
        discovery_path="/openai/v1/models",
    ),
    ProviderKind.MISTRAL: KindSpec(
        label="Mistral AI",
        model_class_path=_M + "mistral:MistralModel",
        provider_class_path=_P + "mistral:MistralProvider",
        base_url_via=_BaseUrlVia.BASE_URL,
        base_url_rule=BaseUrlRule.HOST_ONLY,
        # The mistralai client's own `models.list()` path.
        discovery_path="/v1/models",
    ),
    ProviderKind.COHERE: KindSpec(
        label="Cohere",
        model_class_path=_M + "cohere:CohereModel",
        provider_class_path=_P + "cohere:CohereProvider",
        base_url_via=_BaseUrlVia.COHERE_CLIENT,
        base_url_rule=BaseUrlRule.HOST_ONLY,
        # The cohere client's own `models.list()` path ({"models": [{"name"}]}).
        discovery_path="/v1/models",
    ),
    ProviderKind.HUGGINGFACE: KindSpec(
        label="Hugging Face",
        model_class_path=_M + "huggingface:HuggingFaceModel",
        provider_class_path=_P + "huggingface:HuggingFaceProvider",
        base_url_via=_BaseUrlVia.BASE_URL,
        # HuggingFaceProvider has no default URL (it raises without a
        # base_url or an inference-provider name).
        base_url_rule=BaseUrlRule.REQUIRED,
        # huggingface_hub lists the Hub's catalogue, not what an endpoint
        # serves: no default model-list URL.
        discovery_path=None,
        base_url_help=(
            "Required — this kind has no default. Your Inference Endpoint URL or the "
            "Hugging Face router's OpenAI-compatible root; the client appends "
            "/v1/chat/completions unless the URL already carries /v1."
        ),
    ),
    ProviderKind.XAI: KindSpec(
        label="xAI",
        model_class_path=_M + "xai:XaiModel",
        provider_class_path=_P + "xai:XaiProvider",
        base_url_via=_BaseUrlVia.XAI_API_HOST,
        base_url_rule=BaseUrlRule.INCLUDE_VERSION,
        # Chat goes over gRPC to the URL's host; xAI's REST API lists models
        # OpenAI-style at {base}/models.
        discovery_path="/models",
        base_url_help=(
            "The REST API root as in the default — chat uses only its host "
            "(the xAI SDK talks gRPC); Discover appends /models."
        ),
    ),
}


@functools.cache
def _load(path: str) -> Any:
    module, _, attr = path.partition(":")
    return getattr(importlib.import_module(module), attr)


# Never sent anywhere: the provider classes refuse to construct without a
# key, and ``default_base_url`` only reads the constructed class's URL.
_PLACEHOLDER_KEY = "placeholder-key-for-default-base-url"


@functools.cache
def default_base_url(kind: ProviderKind) -> str | None:
    """The kind's own SDK default Base URL (the provider class's
    ``base_url``, trailing slash stripped), or ``None`` for a kind whose SDK
    has no usable default (``base_url_rule`` REQUIRED). CollHive holds no URL
    literal; the admin prefills the Base URL field with this. Reads the
    class's documented environment overrides (e.g. ``GROQ_BASE_URL``) like
    the SDK itself does; cached per process."""
    spec = PROVIDER_KINDS[kind]
    if spec.base_url_required:
        return None
    provider = spec.provider_class(api_key=_PLACEHOLDER_KEY)
    return str(provider.base_url).rstrip("/")


def default_discovery_url(kind: ProviderKind, base_url: str) -> str | None:
    """The model-list URL ``discover_models`` uses when a provider has no
    ``model_discovery_url`` of its own — the one copy of this rule
    (``ProviderResponse.discovery_url_default`` carries it to the admin UI).
    ``{base_url}{discovery_path}`` for the kind (trailing slash on
    ``base_url`` ignored), or ``None`` when the kind has no default listing
    (Hugging Face)."""
    path = PROVIDER_KINDS[kind].discovery_path
    if path is None:
        return None
    return f"{base_url.rstrip('/')}{path}"


# The HTTP client each kind's SDK takes, carrying
# the model's retrying transport (``backend.providers.retry_transport``).
# Groq's and Cohere's SDKs still need a legacy ``httpx`` client; Hugging
# Face's takes none (its SDK builds its own from a process-wide factory) and
# xAI talks gRPC — those two retry at the engine's loop level only.
_LEGACY_HTTPX_KINDS = frozenset({ProviderKind.GROQ, ProviderKind.COHERE})
_NO_HTTP_CLIENT_KINDS = frozenset({ProviderKind.HUGGINGFACE, ProviderKind.XAI})


def _http_client_for(kind: ProviderKind, policy: RetryPolicy) -> Any:
    if kind in _NO_HTTP_CLIENT_KINDS:
        return None
    if kind in _LEGACY_HTTPX_KINDS:
        return retrying_httpx_client(policy)
    return retrying_httpx2_client(policy)


def _make_provider(
    kind: ProviderKind,
    base_url: str,
    api_key: str,
    org_id: str | None = None,
    policy: RetryPolicy | None = None,
) -> Any:
    """The pydantic-ai provider for one model.

    Its SDK's own retries are OFF — CollHive owns every retry, so each attempt
    is traced and counted: the OpenAI family, Anthropic and Groq clients'
    ``max_retries`` is 0; Cohere's ``AsyncClientV2`` is built with
    ``max_retries=0``; Google's genai client gets one attempt
    (``HttpRetryOptions(attempts=1)``); xAI's gRPC channel has
    ``grpc.enable_retries`` off. Mistral and Hugging Face retry nothing
    unless asked to (a test pins each kind).

    Its HTTP client instead retries a failed request in its transport, per
    *policy* — the model's own settings (``_http_client_for``)."""
    spec = PROVIDER_KINDS[kind]
    cls = spec.provider_class
    via = spec.base_url_via
    http_client = _http_client_for(kind, policy if policy is not None else RetryPolicy())
    if spec.org_id_applies and org_id:
        # The provider class takes no organization: hand it an AsyncOpenAI
        # client carrying one (sent as the OpenAI-Organization header).
        from openai import AsyncOpenAI

        return cls(
            openai_client=AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                organization=org_id,
                max_retries=0,
                http_client=http_client,
            )
        )
    if via == _BaseUrlVia.BASE_URL:
        extra: dict[str, Any] = {}
        if http_client is not None:
            extra["http_client"] = http_client
        if kind == ProviderKind.GOOGLE:
            from google.genai.types import HttpRetryOptions

            extra["retry_options"] = HttpRetryOptions(attempts=1)
        provider = cls(api_key=api_key, base_url=base_url, **extra)
    elif via == _BaseUrlVia.API_BASE:
        provider = cls(api_key=api_key, api_base=base_url, http_client=http_client)
    elif via == _BaseUrlVia.OPENAI_CLIENT:
        from openai import AsyncOpenAI

        return cls(
            openai_client=AsyncOpenAI(
                base_url=base_url, api_key=api_key, max_retries=0, http_client=http_client
            )
        )
    elif via == _BaseUrlVia.COHERE_CLIENT:
        from cohere import AsyncClientV2

        return cls(
            cohere_client=AsyncClientV2(
                api_key=api_key, base_url=base_url, max_retries=0, httpx_client=http_client
            )
        )
    else:  # XAI_API_HOST
        provider = cls(api_key=api_key, api_host=urlsplit(base_url).netloc or base_url)
        _xai_retries_off(provider)
        return provider
    _sdk_retries_off(provider)
    return provider


def _sdk_retries_off(provider: Any) -> None:
    """Turn off the retries of a Stainless-generated client (OpenAI,
    Anthropic, Groq) that the provider class built itself: its
    ``max_retries`` attribute is read on every request."""
    client = getattr(provider, "_client", None)
    if client is not None and isinstance(getattr(client, "max_retries", None), int):
        client.max_retries = 0


# xAI's SDK enables gRPC retries (5 attempts on UNAVAILABLE) unless the
# channel says otherwise; a channel option of the caller's wins.
_XAI_NO_RETRIES = ("grpc.enable_retries", 0)


def _xai_retries_off(provider: Any) -> None:
    """Hand xAI's lazily built ``AsyncClient`` the channel option that turns
    gRPC retries off (``XaiProvider`` takes no channel options itself)."""
    lazy = getattr(provider, "_lazy_client", None)
    kwargs = getattr(lazy, "_kwargs", None)
    if not isinstance(kwargs, dict):  # pragma: no cover — pinned by a unit test
        logger.warning("xAI provider: could not turn the SDK's own gRPC retries off")
        return
    options = [o for o in kwargs.get("channel_options", []) if o[0] != _XAI_NO_RETRIES[0]]
    kwargs["channel_options"] = [*options, _XAI_NO_RETRIES]


def _build_model(
    model_identifier: str,
    kind: ProviderKind,
    base_url: str,
    api_key: str,
    thinking_level: str | None = None,
    org_id: str | None = None,
    retry_settings: RetrySettings | None = None,
    max_output_tokens: int | None = None,
    thinking_budget_tokens: int | None = None,
    model_id: str | None = None,
    display_name: str | None = None,
) -> Model:
    """Build the pydantic-ai chat model for one ``llm_models`` row: the
    model and provider classes come from the provider's ``kind``
    (``PROVIDER_KINDS``), never its name. ``org_id`` reaches the client only
    for a kind it applies to (``openai``).

    the model carries its row's retry settings
    (``retry_policy_of``; the column defaults when none are given), and its
    SDK's own retries are off (``_make_provider``)."""
    policy = RetryPolicy(retry_settings if retry_settings is not None else RetrySettings())
    # Build the optional settings kwarg.  When thinking_level is NULL we omit
    # the kwarg entirely so the call is byte-identical to the pre-feature
    # behaviour.  "off" maps to settings={"thinking": False} (provider-dialect
    # for "disable thinking"); any other level passes the string value through.
    model_settings: dict[str, Any] = {}
    # A thinking budget (tokens) goes in the provider's own form and
    # the level is NOT sent. A model that takes no budget (never reached through
    # the API, which refuses the save) keeps its level.
    budget_settings = (
        thinking_budget_settings(kind.value, model_identifier, thinking_budget_tokens)
        if thinking_budget_tokens is not None
        else None
    )
    if thinking_budget_tokens is not None and budget_settings is None:
        # Names the model only: no identifier, budget or other content.
        logger.warning(
            "Model %s (%s) holds a thinking budget it no longer supports; "
            "the budget is ignored and its thinking level is sent.",
            model_id,
            display_name,
        )
    if budget_settings is not None:
        model_settings.update(budget_settings)
    elif thinking_level is not None:
        thinking_value: bool | str = False if thinking_level == "off" else thinking_level
        model_settings["thinking"] = thinking_value
    # The model's own output cap. Set on the MODEL (pydantic-ai's
    # lowest-precedence settings layer, merged under the agent's and the run's),
    # so every call to this model object sends it — the primary, each backup
    # (built by its own `resolve_model`), the tools-free synthesis — and never
    # another model's value. Omitted when unset: the provider's default.
    if max_output_tokens is not None:
        model_settings["max_tokens"] = max_output_tokens
    settings_kwargs: dict = {"settings": model_settings} if model_settings else {}

    model = PROVIDER_KINDS[kind].model_class(
        model_identifier,
        provider=_make_provider(kind, base_url, api_key, org_id, policy),
        **settings_kwargs,
    )
    tag_retry_policy(model, policy)
    return model
