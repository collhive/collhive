import type { ModelResponse } from "@collhive/types";

/**
 * Pure helpers behind the model form's "Max output tokens" field. The server is authoritative (`backend/services/llm_models.py::
 * validate_retry_settings`, migration 0148's CHECK); these mirror its bounds
 * so the admin sees a problem as they type. Empty means "send no limit — the
 * provider's default"; a number is sent to the provider as `max_tokens` on
 * every call to the model.
 */

/** Mirrors `backend/constants.py::MAX_OUTPUT_TOKENS_MIN`. */
export const MAX_OUTPUT_TOKENS_MIN = 1;
/** Mirrors `backend/constants.py::MAX_OUTPUT_TOKENS_MAX`. */
export const MAX_OUTPUT_TOKENS_MAX = 1_000_000;

export const MAX_OUTPUT_TOKENS_HELPER =
  "The most tokens one reply may use, thinking included. Empty uses the provider's default. Raise it if this model stops with “ran out of room”. It must be smaller than the model's context window, and larger than the thinking budget when one is set (an Anthropic model's thinking effort has a budget of its own).";

export const MAX_OUTPUT_TOKENS_RANGE_TEXT = `Enter a whole number from ${MAX_OUTPUT_TOKENS_MIN} to ${MAX_OUTPUT_TOKENS_MAX.toLocaleString("en-US")}, or leave it empty.`;

/** The draft (the number as typed) for a stored value. */
export function maxOutputTokensDraftOf(model: Pick<ModelResponse, "max_output_tokens">): string {
  return model.max_output_tokens != null ? String(model.max_output_tokens) : "";
}

/** The number a draft means: `null` for empty, `undefined` when it is not a
 * valid whole number in range. */
export function parseMaxOutputTokens(draft: string): number | null | undefined {
  const text = draft.trim();
  if (text === "") return null;
  if (!/^\d+$/.test(text)) return undefined;
  const n = Number(text);
  return n >= MAX_OUTPUT_TOKENS_MIN && n <= MAX_OUTPUT_TOKENS_MAX ? n : undefined;
}

/** The inline error for a draft, or undefined when it may be saved. */
export function validateMaxOutputTokens(draft: string): string | undefined {
  return parseMaxOutputTokens(draft) === undefined ? MAX_OUTPUT_TOKENS_RANGE_TEXT : undefined;
}

/** For a create: the field only when a number is set (empty = omit). */
export function maxOutputTokensCreateBody(draft: string): { max_output_tokens?: number } {
  const n = parseMaxOutputTokens(draft);
  return typeof n === "number" ? { max_output_tokens: n } : {};
}

/** For a patch: the field only when it changed; emptying a stored cap sends
 * an explicit `null`, which clears it. */
export function maxOutputTokensPatchBody(
  draft: string,
  stored: Pick<ModelResponse, "max_output_tokens">
): { max_output_tokens?: number | null } {
  const n = parseMaxOutputTokens(draft);
  if (n === undefined || n === (stored.max_output_tokens ?? null)) return {};
  return { max_output_tokens: n };
}
