import type { ModelResponse, ProviderKindInfo } from "@collhive/types";
import { parseMaxOutputTokens } from "./maxOutputTokens";

/**
 * Pure helpers behind the model form's "Thinking budget (tokens)" field. The server is authoritative (`backend/services/llm_models.py::
 * validate_thinking_budget` / `validate_output_cap`, migration 0173's CHECK;
 * which models take a budget at all is `backend/providers/thinking_budget.py`,
 * exposed as `thinking_budget_supported` on the model and `thinking_budget` on
 * the provider kind); these mirror the bounds and the cross-field rules so the
 * admin sees a problem as they type. Empty means "send the thinking level only";
 * a number is sent in the provider's own form INSTEAD of the level.
 */

/** Mirrors `backend/constants.py::THINKING_BUDGET_TOKENS_MIN`. */
export const THINKING_BUDGET_MIN = 1;
/** Mirrors `backend/constants.py::THINKING_BUDGET_TOKENS_MAX`. */
export const THINKING_BUDGET_MAX = 1_000_000;
/** Mirrors `backend/constants.py::ANTHROPIC_THINKING_BUDGET_MIN`. */
export const ANTHROPIC_THINKING_BUDGET_MIN = 1024;

export const THINKING_BUDGET_HELPER =
  "The most tokens the model may spend thinking. When set, the provider gets this number and the thinking effort is not sent. Empty uses the thinking effort alone. It must be smaller than Max output tokens, and cannot be set while thinking is Off.";

export const THINKING_BUDGET_RANGE_TEXT = `Enter a whole number from ${THINKING_BUDGET_MIN} to ${THINKING_BUDGET_MAX.toLocaleString("en-US")}, or leave it empty.`;

export const THINKING_BUDGET_ANTHROPIC_MIN_TEXT = `An Anthropic thinking budget must be at least ${ANTHROPIC_THINKING_BUDGET_MIN} tokens.`;

export const THINKING_BUDGET_OFF_TEXT =
  "Thinking is off. Clear the thinking budget or pick a thinking level.";

/** Whether the field is live, and when not, why (the sentence shown under it). */
export type ThinkingBudgetSupport = { supported: true } | { supported: false; reason: string };

const FALLBACK_REASON = "This provider takes a thinking level only.";

/** An existing model's support, as the server reports it. A model that holds a
 * budget stays live even when it no longer takes one (a provider profile
 * changed), so the stranded value can be cleared; the server refuses to keep it. */
export function supportOfModel(
  model: Pick<
    ModelResponse,
    "thinking_budget_supported" | "thinking_budget_unsupported_reason" | "thinking_budget_tokens"
  >
): ThinkingBudgetSupport {
  return model.thinking_budget_supported || model.thinking_budget_tokens != null
    ? { supported: true }
    : { supported: false, reason: model.thinking_budget_unsupported_reason ?? FALLBACK_REASON };
}

/** A model not yet created: only the provider KIND is known. `never` is
 * disabled with the server's reason; `per_model` (Anthropic: adaptive models
 * take a level only) stays enabled and the server refuses an unsupported pick
 * with a 422 shown under the field. */
export function supportOfKind(
  kind: Pick<ProviderKindInfo, "thinking_budget" | "thinking_budget_unsupported_reason"> | undefined
): ThinkingBudgetSupport {
  if (kind?.thinking_budget === "never") {
    return { supported: false, reason: kind.thinking_budget_unsupported_reason ?? FALLBACK_REASON };
  }
  return { supported: true };
}

/** The support for the model the band is on: an existing model's own flag in
 * edit mode, the provider kind's for a model being added. */
export function thinkingBudgetSupportOf(
  mode: "add" | "edit" | null,
  target: Parameters<typeof supportOfModel>[0] | null,
  kind: Parameters<typeof supportOfKind>[0]
): ThinkingBudgetSupport {
  return mode === "edit" && target ? supportOfModel(target) : supportOfKind(kind);
}

/** The draft (the number as typed) for a stored value. */
export function thinkingBudgetDraftOf(
  model: Pick<ModelResponse, "thinking_budget_tokens">
): string {
  return model.thinking_budget_tokens != null ? String(model.thinking_budget_tokens) : "";
}

/** The number a draft means: `null` for empty, `undefined` when it is not a
 * valid whole number in range. */
export function parseThinkingBudget(draft: string): number | null | undefined {
  const text = draft.trim();
  if (text === "") return null;
  if (!/^\d+$/.test(text)) return undefined;
  const n = Number(text);
  return n >= THINKING_BUDGET_MIN && n <= THINKING_BUDGET_MAX ? n : undefined;
}

export type ThinkingBudgetContext = {
  support: ThinkingBudgetSupport;
  /** The thinking effort as picked ("off", "low", … or null). */
  thinkingLevel: string | null;
  /** The Max output tokens draft as typed. */
  maxOutputTokens: string;
  /** Whether the provider's kind is Anthropic (its own 1024 floor). */
  anthropic: boolean;
};

export type ThinkingBudgetErrors = { thinking_budget_tokens?: string; max_output_tokens?: string };

/** The inline errors for the budget field and the cap it constrains — `{}`
 * when the draft may be saved. A field that is not live is never checked. */
export function validateThinkingBudget(
  draft: string,
  ctx: ThinkingBudgetContext
): ThinkingBudgetErrors {
  if (!ctx.support.supported) return {};
  const n = parseThinkingBudget(draft);
  if (n === undefined) return { thinking_budget_tokens: THINKING_BUDGET_RANGE_TEXT };
  if (n === null) return {};
  if (ctx.anthropic && n < ANTHROPIC_THINKING_BUDGET_MIN) {
    return { thinking_budget_tokens: THINKING_BUDGET_ANTHROPIC_MIN_TEXT };
  }
  if (ctx.thinkingLevel === "off") return { thinking_budget_tokens: THINKING_BUDGET_OFF_TEXT };
  const cap = parseMaxOutputTokens(ctx.maxOutputTokens);
  if (typeof cap === "number" && cap <= n) {
    return {
      max_output_tokens: `Max output tokens (${cap}) must be larger than the thinking budget (${n}).`,
    };
  }
  return {};
}

/** For a create: the field only when it is live and a number is set. */
export function thinkingBudgetCreateBody(
  draft: string,
  support: ThinkingBudgetSupport
): { thinking_budget_tokens?: number } {
  const n = support.supported ? parseThinkingBudget(draft) : null;
  return typeof n === "number" ? { thinking_budget_tokens: n } : {};
}

/** For a patch: the field only when it changed; emptying a stored budget
 * sends an explicit `null`, which clears it. */
export function thinkingBudgetPatchBody(
  draft: string,
  stored: Pick<ModelResponse, "thinking_budget_tokens">,
  support: ThinkingBudgetSupport
): { thinking_budget_tokens?: number | null } {
  if (!support.supported) return {};
  const n = parseThinkingBudget(draft);
  if (n === undefined || n === (stored.thinking_budget_tokens ?? null)) return {};
  return { thinking_budget_tokens: n };
}
