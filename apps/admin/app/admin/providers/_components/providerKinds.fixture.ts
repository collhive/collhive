import type { ProviderKindInfo } from "@collhive/types";

/**
 * Test fixture: a subset of `GET /api/admin/providers/kinds`,
 * copied from the backend's real answer (`backend.services.providers.
 * list_provider_kinds`) — one kind per shape the admin UI branches on:
 * host-only (anthropic, google, groq), OpenAI-style with Org ID (openai),
 * Base URL required with no default (openai_compatible, ollama), and no
 * default model list (huggingface).
 */
export const PROVIDER_KINDS_FIXTURE: ProviderKindInfo[] = [
  {
    kind: "anthropic",
    label: "Anthropic",
    default_base_url: "https://api.anthropic.com",
    base_url_required: false,
    base_url_help: "Host only, as in the default — the SDK appends its own versioned path.",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/v1/models",
    thinking_budget: "per_model",
    thinking_budget_unsupported_reason: null,
  },
  {
    kind: "google",
    label: "Google (Gemini API)",
    default_base_url: "https://generativelanguage.googleapis.com",
    base_url_required: false,
    base_url_help: "Host only, as in the default — the SDK appends its own versioned path.",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/v1beta/models",
    thinking_budget: "always",
    thinking_budget_unsupported_reason: null,
  },
  {
    kind: "openai",
    label: "OpenAI",
    default_base_url: "https://api.openai.com/v1",
    base_url_required: false,
    base_url_help:
      "The API root as in the default, including any version segment — the client appends only /chat/completions.",
    org_id_applies: true,
    discovery_available: true,
    discovery_path: "/models",
    thinking_budget: "never",
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
  },
  {
    kind: "groq",
    label: "Groq",
    default_base_url: "https://api.groq.com",
    base_url_required: false,
    base_url_help: "Host only, as in the default — the SDK appends its own versioned path.",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/openai/v1/models",
    thinking_budget: "never",
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
  },
  {
    kind: "openai_compatible",
    label: "OpenAI-compatible (generic)",
    default_base_url: null,
    base_url_required: true,
    base_url_help:
      "Required — this kind has no default. The server's OpenAI-compatible API root, including its version segment (usually ending in /v1); the client appends only /chat/completions.",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/models",
    thinking_budget: "never",
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
  },
  {
    kind: "ollama",
    label: "Ollama",
    default_base_url: null,
    base_url_required: true,
    base_url_help:
      "Required — this kind has no default. The server's OpenAI-compatible API root, including its version segment (usually ending in /v1); the client appends only /chat/completions.",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/models",
    thinking_budget: "never",
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
  },
  {
    kind: "huggingface",
    label: "Hugging Face",
    default_base_url: null,
    base_url_required: true,
    base_url_help:
      "Required — this kind has no default. Your Inference Endpoint URL or the Hugging Face router's OpenAI-compatible root; the client appends /v1/chat/completions unless the URL already carries /v1.",
    org_id_applies: false,
    discovery_available: false,
    discovery_path: null,
    thinking_budget: "never",
    thinking_budget_unsupported_reason: "This provider takes a thinking level only.",
  },
];
