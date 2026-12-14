/**
 * The System page's "Conversation history limit" field:
 * `system_config.history_max_tokens`. The server is authoritative
 * (`backend/services/system_config.py::validate_history_max_tokens`, the patch
 * model's bound and migration 0165's CHECK); this mirrors its rule so the admin
 * sees a problem as they type, and Save is held back until it is fixed.
 */

/** Mirrors `backend/constants.py::HISTORY_MAX_TOKENS_MAX` (the INTEGER column's ceiling). */
export const HISTORY_LIMIT_MAX = 2_147_483_647;

export const HISTORY_LIMIT_RANGE = "Enter a whole number greater than 0.";
export const HISTORY_LIMIT_TOO_BIG = `Enter a number no larger than ${HISTORY_LIMIT_MAX.toLocaleString("en-US")}.`;

/** The inline error for a draft value, or `undefined` when it may be saved. */
export function historyLimitError(value: number | null | undefined): string | undefined {
  if (value == null || !Number.isInteger(value) || value < 1) {
    return HISTORY_LIMIT_RANGE;
  }
  if (value > HISTORY_LIMIT_MAX) return HISTORY_LIMIT_TOO_BIG;
  return undefined;
}

/** The draft value for what the number input holds (`""` while empty). */
export function historyLimitFromInput(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}
