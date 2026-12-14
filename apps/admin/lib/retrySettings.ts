import type { ModelResponse, RetrySettingError, RetryWaitStrategy } from "@collhive/types";
import { MAX_OUTPUT_TOKENS_RANGE_TEXT } from "./maxOutputTokens";
import { MAX_TOOL_RESULT_RANGE_TEXT } from "./maxToolResultSize";
import { THINKING_BUDGET_RANGE_TEXT } from "./thinkingBudget";

/**
 * Pure helpers behind the model form's Retries tab. The server is authoritative (`backend/services/
 * llm_models.py::validate_retry_settings`, migration 0131's CHECKs); these
 * mirror its bounds so the admin sees a problem as they type, and word each
 * server refusal once, by `code` and `field` — never with the server's text,
 * as for the tool-call limits (`lib/toolCallLimits.ts`).
 */

// ── Bounds and defaults: the ONE client copy of backend/constants.py's ──
// `DEFAULT_LLM_MAX_RETRIES`, `LLM_MAX_RETRIES_MIN/MAX`,
// `DEFAULT_HONOR_RETRY_AFTER`, `DEFAULT_RETRY_AFTER_MAX_SECONDS`,
// `RETRY_AFTER_MAX_SECONDS_MIN/MAX`, `DEFAULT_RETRY_FIXED_WAIT_SECONDS`,
// `RETRY_FIXED_WAIT_SECONDS_MIN/MAX`, and `DEFAULT_LLM_OUTPUT_RETRIES`,
// `LLM_OUTPUT_RETRIES_MIN/MAX`. Change them there first.

/** Mirrors `backend/constants.py::DEFAULT_LLM_MAX_RETRIES`. */
export const DEFAULT_LLM_MAX_RETRIES = 3;
/** Mirrors `backend/constants.py::LLM_MAX_RETRIES_MIN`. */
export const LLM_MAX_RETRIES_MIN = 0;
/** Mirrors `backend/constants.py::LLM_MAX_RETRIES_MAX`. */
export const LLM_MAX_RETRIES_MAX = 20;
/** Mirrors `backend/constants.py::DEFAULT_HONOR_RETRY_AFTER`. */
export const DEFAULT_HONOR_RETRY_AFTER = true;
/** Mirrors `backend/constants.py::DEFAULT_RETRY_AFTER_MAX_SECONDS`. */
export const DEFAULT_RETRY_AFTER_MAX_SECONDS = 120;
/** Mirrors `backend/constants.py::RETRY_AFTER_MAX_SECONDS_MIN`. */
export const RETRY_AFTER_MAX_SECONDS_MIN = 1;
/** Mirrors `backend/constants.py::RETRY_AFTER_MAX_SECONDS_MAX`. */
export const RETRY_AFTER_MAX_SECONDS_MAX = 3600;
/** Mirrors the `llm_models.retry_wait_strategy` column default (`RetryWaitStrategy` in `backend/db/constants.py`). */
export const DEFAULT_RETRY_WAIT_STRATEGY: RetryWaitStrategy = "exponential_jitter";
/** Mirrors `backend/constants.py::DEFAULT_RETRY_FIXED_WAIT_SECONDS`. */
export const DEFAULT_RETRY_FIXED_WAIT_SECONDS = 5;
/** Mirrors `backend/constants.py::RETRY_FIXED_WAIT_SECONDS_MIN`. */
export const RETRY_FIXED_WAIT_SECONDS_MIN = 1;
/** Mirrors `backend/constants.py::RETRY_FIXED_WAIT_SECONDS_MAX`. */
export const RETRY_FIXED_WAIT_SECONDS_MAX = 300;

/** Mirrors `backend/constants.py::DEFAULT_LLM_OUTPUT_RETRIES`. */
export const DEFAULT_LLM_OUTPUT_RETRIES = 2;
/** Mirrors `backend/constants.py::LLM_OUTPUT_RETRIES_MIN`. */
export const LLM_OUTPUT_RETRIES_MIN = 0;
/** Mirrors `backend/constants.py::LLM_OUTPUT_RETRIES_MAX`. */
export const LLM_OUTPUT_RETRIES_MAX = 5;

/** The six settings as the API carries them. */
export type RetrySettings = Pick<
  ModelResponse,
  | "max_retries"
  | "honor_retry_after"
  | "retry_after_max_seconds"
  | "retry_wait_strategy"
  | "retry_fixed_wait_seconds"
  | "output_retries"
>;

export type RetrySettingField = RetrySettingError["field"];

/** The form's draft: the four numbers as typed. */
export type RetryDraft = {
  max_retries: string;
  honor_retry_after: boolean;
  retry_after_max_seconds: string;
  retry_wait_strategy: RetryWaitStrategy;
  retry_fixed_wait_seconds: string;
  output_retries: string;
};

/** Inline errors, by field. */
export type RetryErrors = Partial<Record<RetrySettingField, string>>;

export const DEFAULT_RETRY_SETTINGS: RetrySettings = {
  max_retries: DEFAULT_LLM_MAX_RETRIES,
  honor_retry_after: DEFAULT_HONOR_RETRY_AFTER,
  retry_after_max_seconds: DEFAULT_RETRY_AFTER_MAX_SECONDS,
  retry_wait_strategy: DEFAULT_RETRY_WAIT_STRATEGY,
  retry_fixed_wait_seconds: DEFAULT_RETRY_FIXED_WAIT_SECONDS,
  output_retries: DEFAULT_LLM_OUTPUT_RETRIES,
};

/** The draft a model's stored settings (or the defaults) start from. */
export function retryDraftOf(s: RetrySettings = DEFAULT_RETRY_SETTINGS): RetryDraft {
  return {
    max_retries: String(s.max_retries),
    honor_retry_after: s.honor_retry_after,
    retry_after_max_seconds: String(s.retry_after_max_seconds),
    retry_wait_strategy: s.retry_wait_strategy,
    retry_fixed_wait_seconds: String(s.retry_fixed_wait_seconds),
    output_retries: String(s.output_retries),
  };
}

export const DEFAULT_RETRY_DRAFT: RetryDraft = retryDraftOf();

export type NumberField =
  | "max_retries"
  | "retry_after_max_seconds"
  | "retry_fixed_wait_seconds"
  | "output_retries";

const BOUNDS: Record<NumberField, { min: number; max: number }> = {
  max_retries: { min: LLM_MAX_RETRIES_MIN, max: LLM_MAX_RETRIES_MAX },
  retry_after_max_seconds: { min: RETRY_AFTER_MAX_SECONDS_MIN, max: RETRY_AFTER_MAX_SECONDS_MAX },
  retry_fixed_wait_seconds: {
    min: RETRY_FIXED_WAIT_SECONDS_MIN,
    max: RETRY_FIXED_WAIT_SECONDS_MAX,
  },
  output_retries: { min: LLM_OUTPUT_RETRIES_MIN, max: LLM_OUTPUT_RETRIES_MAX },
};

const NUMBER_FIELDS = Object.keys(BOUNDS) as NumberField[];

/** The `min`/`max` an input renders with. */
export function retryBounds(field: NumberField): { min: number; max: number } {
  return BOUNDS[field];
}

function rangeText(field: NumberField): string {
  const { min, max } = BOUNDS[field];
  return `Enter a whole number from ${min} to ${max}.`;
}

const CHOICE_TEXT = "Choose an option.";

function wholeNumber(text: string): number | null {
  const trimmed = text.trim();
  return /^\d+$/.test(trimmed) ? Number(trimmed) : null;
}

function inRange(field: NumberField, text: string): boolean {
  const n = wholeNumber(text);
  return n !== null && n >= BOUNDS[field].min && n <= BOUNDS[field].max;
}

/** Whether a field's input is live: the longest wait only while Retry-After
 * is honoured, the fixed wait only under `fixed`. A disabled field is never
 * checked and never blocks a save. */
export function retryFieldEnabled(draft: RetryDraft, field: RetrySettingField): boolean {
  if (field === "retry_after_max_seconds") return draft.honor_retry_after;
  if (field === "retry_fixed_wait_seconds") return draft.retry_wait_strategy === "fixed";
  return true;
}

/** The problems with a draft, by field — `{}` when it may be saved. */
export function validateRetryDraft(draft: RetryDraft): RetryErrors {
  const errors: RetryErrors = {};
  for (const field of NUMBER_FIELDS) {
    if (retryFieldEnabled(draft, field) && !inRange(field, draft[field])) {
      errors[field] = rangeText(field);
    }
  }
  return errors;
}

/** The value a field saves. A disabled number field the admin left out of
 * range falls back to `base` (the stored value, or the default on create) —
 * it is kept but unused, so it never blocks the save. */
function settingsOf(draft: RetryDraft, base: RetrySettings): RetrySettings {
  const num = (field: NumberField) =>
    inRange(field, draft[field]) ? Number(draft[field].trim()) : base[field];
  return {
    max_retries: num("max_retries"),
    honor_retry_after: draft.honor_retry_after,
    retry_after_max_seconds: num("retry_after_max_seconds"),
    retry_wait_strategy: draft.retry_wait_strategy,
    retry_fixed_wait_seconds: num("retry_fixed_wait_seconds"),
    output_retries: num("output_retries"),
  };
}

/** All six, for a create. */
export function retryCreateBody(draft: RetryDraft): RetrySettings {
  return settingsOf(draft, DEFAULT_RETRY_SETTINGS);
}

/** Only the fields that differ from the model's stored settings, for a patch. */
export function retryPatchBody(draft: RetryDraft, stored: RetrySettings): Partial<RetrySettings> {
  const next = settingsOf(draft, stored);
  const body: Partial<RetrySettings> = {};
  for (const key of Object.keys(next) as (keyof RetrySettings)[]) {
    if (next[key] !== stored[key]) Object.assign(body, { [key]: next[key] });
  }
  return body;
}

function refusalText(
  code: RetrySettingError["code"],
  field: RetrySettingField,
  message?: unknown
): string {
  if (field === "max_output_tokens") {
    // The server's sentence names the actual rule broken (range,
    // context window, thinking budget); fall back to the range text.
    return typeof message === "string" && message ? message : MAX_OUTPUT_TOKENS_RANGE_TEXT;
  }
  if (field === "max_tool_result_chars") {
    // The same — the server names the rule (range or context window).
    return typeof message === "string" && message ? message : MAX_TOOL_RESULT_RANGE_TEXT;
  }
  if (field === "thinking_budget_tokens") {
    // The server's sentence names the rule (unsupported model,
    // thinking off, the Anthropic minimum, the range); fall back to the range.
    return typeof message === "string" && message ? message : THINKING_BUDGET_RANGE_TEXT;
  }
  if (field === "honor_retry_after" || field === "retry_wait_strategy") return CHOICE_TEXT;
  if (code === "required") return `${rangeText(field)} It cannot be empty.`;
  return rangeText(field);
}

const KNOWN_CODES: readonly string[] = [
  "out_of_range",
  "required",
  "thinking_budget_unsupported",
  "thinking_off",
];
const KNOWN_FIELDS: readonly string[] = [
  "max_retries",
  "honor_retry_after",
  "retry_after_max_seconds",
  "retry_wait_strategy",
  "retry_fixed_wait_seconds",
  "output_retries",
  "max_output_tokens",
  "max_tool_result_chars",
  "thinking_budget_tokens",
];

/** A failed save's retry-setting refusal — a 422 whose `detail` is an
 * OBJECT, `RetrySettingError {code, field, message}` — as an inline error
 * under the input `field` names, or null for anything else. Told apart from
 * FastAPI's list-shaped 422 by shape (`isUnreadable422`). */
export function retrySettingErrorOf(e: unknown): RetryErrors | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const { code, field, message } = detail as {
    code?: unknown;
    field?: unknown;
    message?: unknown;
  };
  if (typeof code !== "string" || !KNOWN_CODES.includes(code)) return null;
  if (typeof field !== "string" || !KNOWN_FIELDS.includes(field)) return null;
  const f = field as RetrySettingField;
  return { [f]: refusalText(code as RetrySettingError["code"], f, message) };
}

/** Any other structured 422 on the model form: FastAPI's own (a wrong type
 * or an unknown enum value), whose `detail` is a LIST, or an object
 * `detail` that `retrySettingErrorOf` does not recognise. Shown as one
 * generic line, never as "API error 422: [object Object]". */
export function isUnreadable422(e: unknown): boolean {
  if (!e || typeof e !== "object") return false;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  return status === 422 && detail !== null && typeof detail === "object";
}

/** The one wording of an unreadable 422 on the model form. */
export const VALIDATION_LIST_TEXT =
  "The server could not accept these values. Check the fields and try again.";

/** "3 retries" / "1 retry" / "No retries" — the model list's column. */
export function retryCountLabel(n: number): string {
  if (n === 0) return "No retries";
  return `${n} ${n === 1 ? "retry" : "retries"}`;
}
